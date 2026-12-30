"""Tests de cancelar / reactivar / eliminar con aviso y de `avisar-datos` (endpoints del panel)."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import (
    Asistencia, Canal, CodigoVerificacion, EstadoEnvio, Envio, Invitado, Pase, RespuestaInvitado,
)
from invitations.services import invitacion_service
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service
from invitations.pruebas import evento_de_prueba

CANCELADA = "invitations.services.avisos_service.enviar_invitacion_cancelada_waba"
DATOS = "invitations.services.avisos_service.enviar_datos_actualizados_waba"
CORREO = "invitations.services.avisos_service.enviar_correo_simple"
CLAVES_AVISO = {"total_procesados", "enviados_exitosos", "fallidos", "omitidos_sin_contacto",
                "omitidos_sin_invitacion", "omitidos_cancelados", "canal", "detalles"}


@override_settings(API_REQUIERE_TOKEN=True, INVITACION_BASE_URL="https://www.xvals.net")
class BasePanel(TestCase):
    def setUp(self):
        cache.clear()
        for ruta, nombre in ((CANCELADA, "m_cancelada"), (DATOS, "m_datos"), (CORREO, "m_correo")):
            parche = patch(ruta, return_value={"success": True})
            setattr(self, nombre, parche.start())
            self.addCleanup(parche.stop)
        _usuario_con_rol("empresa", "administrador")
        self.c, _ = _cliente_http("empresa")
        self.inv = self.crear("Ana")

    def crear(self, nombres, invitado=True, **campos):
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      **{"nombres": nombres, "ap_paterno": "Ruiz", "documento": "45678912",
                                         "telefono": "+51987654321", "correo": "a@correo.com", **campos})
        if invitado:
            Envio.objects.create(invitado=inv, canal=Canal.WHATSAPP, estado=EstadoEnvio.ENVIADO)
        return inv

    def responder(self, inv, asistencia):
        r = RespuestaInvitado.objects.create(invitado=inv, asistencia=asistencia, edad=25,
                                             verificado_por=Canal.WHATSAPP)
        Invitado.objects.filter(pk=inv.pk).update(
            respuesta_vigente=r, estado="confirmado" if asistencia == Asistencia.SI else "rechazado")

    def post(self, ruta, datos=None):
        return self.c.post(f"/api/invitados/{ruta}/", datos or {}, format="json")

    def cancelar(self, inv=None, **datos):
        return self.post(f"{(inv or self.inv).pk}/cancelar", datos)


class CancelarTests(BasePanel):
    def test_cancela_sin_avisar(self):
        res = self.cancelar()
        self.assertEqual((res.status_code, set(res.data), res.data["aviso"]), (200, {"invitado", "aviso"}, None))
        self.assertEqual((res.data["invitado"]["estado"], res.data["invitado"]["activa"]), ("cancelado", False))
        with self.assertRaises(invitacion_service.InvitacionError) as e:
            invitacion_service.obtener_invitacion(self.inv.token)
        self.assertEqual(e.exception.status, 404)
        self.m_cancelada.assert_not_called()
        self.m_correo.assert_not_called()

    def test_avisa_cuando_ya_esta_cancelada(self):
        estados = []
        self.m_cancelada.side_effect = lambda inv, resumen: (
            estados.append(Invitado.objects.get(pk=inv.pk).estado) or {"success": True})
        aviso = self.cancelar(avisar=True).data["aviso"]
        self.assertEqual(set(aviso), CLAVES_AVISO)
        self.assertEqual((aviso["enviados_exitosos"], estados), (1, ["cancelado"]))

    def test_envio_fallido_es_200_y_no_revierte(self):
        self.m_cancelada.return_value = self.m_correo.return_value = {"success": False, "error": "x"}
        res = self.cancelar(avisar=True)
        self.assertEqual((res.status_code, res.data["aviso"]["fallidos"]), (200, 1))
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.estado, "cancelado")

    def test_no_avisa_a_quien_nunca_supo_de_la_invitacion(self):
        inv = self.crear("Beto", invitado=False)
        Envio.objects.create(invitado=inv, canal=Canal.CORREO, estado=EstadoEnvio.FALLIDO)
        aviso = self.cancelar(inv, avisar=True).data["aviso"]
        self.assertEqual((aviso["omitidos_sin_invitacion"], aviso["total_procesados"]), (1, 0))
        # Sin envíos, pero respondió (p. ej. le pasaron el enlace): sí
        otro = self.crear("Carla", invitado=False)
        self.responder(otro, Asistencia.NO)
        self.assertEqual(self.cancelar(otro, avisar=True).data["aviso"]["enviados_exitosos"], 1)

    def test_canal_no_valido_no_cancela(self):
        res = self.cancelar(avisar=True, canal="fax")
        self.assertEqual((res.status_code, set(res.data)), (400, {"canal"}))
        self.inv.refresh_from_db()
        self.assertEqual((self.inv.estado, self.inv.activa), ("pendiente", True))

    def test_ya_cancelado_409_y_no_avisa(self):
        self.cancelar()
        res = self.cancelar(avisar=True)
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "ya_cancelado"))
        self.m_cancelada.assert_not_called()

    def test_estado_cancelado_con_enlace_abierto_se_puede_cancelar(self):
        Invitado.objects.filter(pk=self.inv.pk).update(estado="cancelado")
        self.assertFalse(self.cancelar().data["invitado"]["activa"])

    def test_ingreso_registrado_409(self):
        Pase.objects.create(invitado=self.inv, numero=1, es_titular=True, ingreso_en=timezone.now())
        res = self.cancelar(avisar=True)
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "ingreso_registrado"))
        self.m_cancelada.assert_not_called()

    def test_invalida_otp_pendiente(self):
        CodigoVerificacion.objects.create(invitado=self.inv, canal=Canal.WHATSAPP, hash="x",
                                          expira=timezone.now() + timedelta(minutes=5))
        self.cancelar()
        self.assertFalse(CodigoVerificacion.objects.filter(usado=False).exists())

    def test_respuesta_en_curso_no_revive_la_invitacion(self):
        viejo = Invitado.objects.get(pk=self.inv.pk)  # validado antes de cancelar
        self.cancelar()
        with self.assertRaises(invitacion_service.InvitacionError) as e:
            invitacion_service.registrar_respuesta_publica(viejo, {"asistencia": Asistencia.NO}, Canal.WHATSAPP)
        self.assertEqual(e.exception.status, 404)
        self.assertFalse(RespuestaInvitado.objects.exists())

    def test_no_existe_404(self):
        self.assertEqual(self.post("99999/cancelar").status_code, 404)


class ReactivarTests(BasePanel):
    def test_vuelve_a_la_respuesta_vigente_con_sus_pases(self):
        self.responder(self.inv, Asistencia.SI)
        Invitado.objects.filter(pk=self.inv.pk).update(pases_confirmados=2, pases_asignados=1)
        Pase.objects.create(invitado=self.inv, numero=1, es_titular=True)
        Pase.objects.create(invitado=self.inv, numero=2, nombre_completo="Acompañante")
        self.cancelar()
        res = self.post(f"{self.inv.pk}/reactivar")
        self.assertEqual((res.status_code, res.data["estado"], res.data["activa"]), (200, "confirmado", True))
        self.assertEqual(res.data["pases_confirmados"], 2)
        self.assertEqual({p["numero"] for p in res.data["pases"]}, {1, 2})
        self.m_cancelada.assert_not_called()
        self.m_datos.assert_not_called()

    def test_sin_respuesta_queda_pendiente_y_con_no_rechazado(self):
        self.cancelar()
        self.assertEqual(self.post(f"{self.inv.pk}/reactivar").data["estado"], "pendiente")
        self.responder(self.inv, Asistencia.NO)
        self.cancelar()
        self.assertEqual(self.post(f"{self.inv.pk}/reactivar").data["estado"], "rechazado")

    def test_conserva_la_confirmacion_hecha_en_el_panel(self):
        # Sin fila de respuesta: confirmado a mano, con acompañante
        Invitado.objects.filter(pk=self.inv.pk).update(estado="confirmado", pases_confirmados=2, pases_asignados=1)
        for numero in (1, 2):
            Pase.objects.create(invitado=self.inv, numero=numero, es_titular=numero == 1, nombre_completo=f"P{numero}")
        self.cancelar()
        self.assertEqual(Invitado.objects.get(pk=self.inv.pk).estado_antes_de_cancelar, "confirmado")
        res = self.post(f"{self.inv.pk}/reactivar")
        self.assertEqual((res.data["estado"], res.data["activa"], res.data["pases_confirmados"]),
                         ("confirmado", True, 2))
        self.assertEqual([p["nombre_completo"] for p in sorted(res.data["pases"], key=lambda p: p["numero"])],
                         ["P1", "P2"])
        self.assertNotIn("estado_antes_de_cancelar", res.data)
        self.assertIsNone(Invitado.objects.get(pk=self.inv.pk).estado_antes_de_cancelar)

    def test_cancelado_antiguo_se_deriva_de_la_respuesta_sin_borrar_pases(self):
        for asistencia, estado in ((Asistencia.SI, "confirmado"), (Asistencia.NO, "rechazado"), (None, "pendiente")):
            inv = self.crear("Beto")
            if asistencia:
                self.responder(inv, asistencia)
            Pase.objects.create(invitado=inv, numero=2, nombre_completo="Acompañante")
            Invitado.objects.filter(pk=inv.pk).update(estado="cancelado", pases_confirmados=2)
            self.cancelar(inv)  # el enlace seguía abierto: "cancelado" no se guarda como estado previo
            self.assertIsNone(Invitado.objects.get(pk=inv.pk).estado_antes_de_cancelar)
            res = self.post(f"{inv.pk}/reactivar")
            self.assertEqual((res.data["estado"], res.data["activa"], res.data["pases_confirmados"],
                              len(res.data["pases"])), (estado, True, 2, 1))

    def test_anulado_conserva_su_estado(self):
        Invitado.objects.filter(pk=self.inv.pk).update(estado="confirmado", activa=False)
        res = self.post(f"{self.inv.pk}/reactivar")
        self.assertEqual((res.data["estado"], res.data["activa"]), ("confirmado", True))

    def test_confirmar_por_token_un_cancelado_409(self):
        self.cancelar()
        res = self.c.post(f"/api/invitados/token/{self.inv.token}/", {"estado": "rechazado"}, format="json")
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "cancelado"))
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.estado, "cancelado")

    def test_simular_respuesta_no_confirma_a_un_cancelado(self):
        self.cancelar()
        self.post(f"{self.inv.pk}/simular-respuesta", {"texto": "confirmo"})
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.estado, "cancelado")

    def test_no_cancelado_409(self):
        res = self.post(f"{self.inv.pk}/reactivar")
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "no_cancelado"))

    def test_editar_un_cancelado_no_lo_reactiva(self):
        self.cancelar()
        res = self.c.patch(f"/api/invitados/{self.inv.pk}/",
                           {"nombres": "Anita", "estado": "pendiente", "activa": True}, format="json")
        self.assertEqual((res.status_code, res.data["nombres"], res.data["estado"], res.data["activa"]),
                         (200, "Anita", "cancelado", False))

    def test_editar_el_estado_de_los_demas_sigue_igual(self):
        res = self.c.patch(f"/api/invitados/{self.inv.pk}/", {"estado": "rechazado"}, format="json")
        self.assertEqual(res.data["estado"], "rechazado")


class EliminarConAvisoTests(BasePanel):
    def test_sin_avisar(self):
        res = self.post("eliminar", {"ids": [self.inv.pk]})
        self.assertEqual((res.status_code, res.data["eliminados"], res.data["aviso"]), (200, 1, None))
        self.m_cancelada.assert_not_called()

    def test_avisa_solo_a_los_eliminados_ahora(self):
        sin_invitacion = self.crear("Beto", invitado=False)
        ids = [self.inv.pk, sin_invitacion.pk]
        res = self.post("eliminar", {"ids": ids, "avisar": True})
        self.assertEqual((res.data["eliminados"], set(res.data["aviso"])), (2, CLAVES_AVISO))
        self.assertEqual((res.data["aviso"]["enviados_exitosos"], res.data["aviso"]["omitidos_sin_invitacion"]), (1, 1))
        self.assertFalse(Invitado.objects.filter(pk__in=ids).exists())
        self.m_cancelada.reset_mock()
        self.assertEqual(self.post("eliminar", {"ids": ids, "avisar": True}).data["eliminados"], 0)
        self.m_cancelada.assert_not_called()

    def test_no_avisa_otra_vez_al_ya_cancelado(self):
        self.cancelar()
        otro = self.crear("Beto")
        res = self.post("eliminar", {"ids": [self.inv.pk, otro.pk], "avisar": True})
        self.assertEqual((res.data["eliminados"], res.data["aviso"]["omitidos_cancelados"],
                          res.data["aviso"]["enviados_exitosos"]), (2, 1, 1))
        self.assertEqual([c.args[0].pk for c in self.m_cancelada.call_args_list], [otro.pk])

    def test_canal_no_valido_no_elimina(self):
        res = self.post("eliminar", {"ids": [self.inv.pk], "avisar": True, "canal": "fax"})
        self.assertEqual((res.status_code, set(res.data)), (400, {"canal"}))
        self.assertTrue(Invitado.objects.filter(pk=self.inv.pk).exists())

    def test_delete_individual_no_avisa(self):
        self.assertEqual(self.c.delete(f"/api/invitados/{self.inv.pk}/").status_code, 204)
        self.m_cancelada.assert_not_called()


class AvisarDatosTests(BasePanel):
    def test_envia_y_omite_cancelados_y_anulados(self):
        ids = [self.inv.pk, self.crear("Beto", estado="cancelado").pk, self.crear("Carla", activa=False).pk]
        res = self.post("avisar-datos", {"invitado_ids": ids})
        self.assertEqual((res.status_code, set(res.data)), (200, CLAVES_AVISO))
        self.assertEqual((res.data["enviados_exitosos"], res.data["omitidos_cancelados"]), (1, 2))
        resumen = self.m_datos.call_args.args[1]
        self.assertEqual((resumen["enlace"], resumen["sufijo"]),
                         (f"https://www.xvals.net/i/{self.inv.token}/confirmar", "/confirmar"))

    def test_bloqueada_va_a_datos(self):
        inv = self.crear("Beto", documento="", estado="confirmado")
        self.post("avisar-datos", {"invitado_ids": [inv.pk]})
        resumen = self.m_datos.call_args.args[1]
        self.assertEqual((resumen["enlace"], resumen["sufijo"]),
                         (f"https://www.xvals.net/i/{inv.token}/datos", "/datos"))

    def test_validacion(self):
        for ids in (None, [], "1", ["1"], [True]):
            res = self.post("avisar-datos", {"invitado_ids": ids})
            self.assertEqual((res.status_code, set(res.data)), (400, {"invitado_ids"}), ids)
        res = self.post("avisar-datos", {"invitado_ids": [self.inv.pk], "canal": "fax"})
        self.assertEqual((res.status_code, set(res.data)), (400, {"canal"}))
        self.m_datos.assert_not_called()


@patch("invitations.views.envios.enviar_invitacion_correo", return_value={"success": True})
@patch("invitations.views.envios.enviar_invitacion_waba", return_value={"success": True})
class EnviosACanceladosTests(BasePanel):
    def setUp(self):
        super().setUp()
        self.cancelado = self.crear("Beto", estado="cancelado")
        self.anulado = self.crear("Carla", activa=False)
        self.ids = [self.inv.pk, self.cancelado.pk, self.anulado.pk]

    def test_individual_409(self, waba, correo):
        envios = Envio.objects.count()
        for inv in (self.cancelado, self.anulado):
            for ruta in ("enviar-waba", "enviar-correo"):
                res = self.post(f"{inv.pk}/{ruta}")
                self.assertEqual((res.status_code, res.data["motivo"]), (409, "cancelado"))
        waba.assert_not_called()
        correo.assert_not_called()
        self.assertEqual(Envio.objects.count(), envios)
        self.assertEqual(self.post(f"{self.inv.pk}/enviar-waba").status_code, 200)

    def test_masivo_con_ids(self, waba, correo):
        for ruta, mock in (("enviar-masivo-waba", waba), ("enviar-masivo-correo", correo)):
            res = self.post(ruta, {"invitado_ids": self.ids})
            self.assertEqual((res.data["omitidos_cancelados"], res.data["filtros"]["omitidos_cancelados"]), (2, 2))
            self.assertEqual([c.kwargs["invitado"].pk for c in mock.call_args_list], [self.inv.pk])

    @patch("invitations.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
    def test_pedir_datos_con_ids(self, mock_correo, waba, correo):
        Invitado.objects.filter(pk__in=self.ids).update(documento="")
        Invitado.objects.filter(pk__in=[self.inv.pk, self.anulado.pk]).update(estado="confirmado")
        res = self.post("pedir-datos", {"invitado_ids": self.ids})
        self.assertEqual((res.data["omitidos_cancelados"], res.data["total_procesados"]), (2, 1))
        self.assertEqual(res.data["detalles"][0]["invitado_id"], self.inv.pk)


class CanceladosFueraDeConteosTests(BasePanel):
    def test_faltan_datos(self):
        Invitado.objects.filter(pk=self.inv.pk).update(documento="", estado="confirmado")

        def aviso():
            detalle = self.c.get(f"/api/invitados/{self.inv.pk}/").data
            faltantes = self.c.get("/api/configuracion/").data["faltantes"]
            return (detalle["datos_faltantes"], detalle["invitacion_bloqueada"],
                    [i["id"] for i in self.c.get("/api/invitados/?incompletos=1").data],
                    faltantes["dni"], faltantes["total"])

        con_aviso = (["dni"], True, [self.inv.pk], 1, 1)
        self.assertEqual(aviso(), con_aviso)
        self.cancelar()
        self.assertEqual(aviso(), ([], False, [], 0, 0))
        self.post(f"{self.inv.pk}/reactivar")
        self.assertEqual(aviso(), con_aviso)

    def test_anulado_con_otro_estado_conserva_el_aviso(self):
        Invitado.objects.filter(pk=self.inv.pk).update(documento="", estado="confirmado", activa=False)
        self.assertEqual(self.c.get(f"/api/invitados/{self.inv.pk}/").data["datos_faltantes"], ["dni"])

    def test_status_y_chat(self):
        self.crear("Beto", pases_asignados=2)
        self.assertEqual(self.c.get("/api/status/").data["stats"]["total_invitados"], 2)
        self.cancelar()
        self.assertEqual(self.c.get("/api/status/").data["stats"]["total_invitados"], 1)
        reply = self.c.post("/api/chat/", {"message": "resumen"}, format="json").data["reply"]
        self.assertIn("registrados:** 1\n", reply)
        self.assertIn("asignados:** 3\n", reply)


class PermisosTests(BasePanel):
    def _llamantes(self):
        _usuario_con_rol("prime", "superadmin")
        _usuario_con_rol("lucia", "cliente")
        yield "superadmin", _cliente_http("prime")[0], 200
        yield "administrador", self.c, 200
        yield "cliente", _cliente_http("lucia")[0], 403
        for acceso, esperado in (("panel", 200), ("invitacion", 403)):
            _, auth, secret = auth_service.crear_cliente(f"x-{acceso}", acceso)
            c = APIClient()
            bearer = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
            c.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
            yield f"ClienteApi {acceso}", c, esperado
        yield "sin Bearer", APIClient(), 401

    def _probar(self, ruta, datos=None, **campos):
        for nombre, c, esperado in self._llamantes():
            inv = self.crear("X", **campos)
            res = c.post(f"/api/invitados/{ruta.format(inv.pk)}/", datos(inv) if datos else {}, format="json")
            self.assertEqual(res.status_code, esperado, nombre)
            if esperado != 200:
                despues = Invitado.todos.get(pk=inv.pk)
                self.assertEqual((despues.estado, despues.activa, despues.registro_activo),
                                 (inv.estado, inv.activa, True), nombre)

    def test_cancelar(self):
        self._probar("{}/cancelar")

    def test_reactivar(self):
        self._probar("{}/reactivar", estado="cancelado", activa=False)

    def test_eliminar(self):
        self._probar("eliminar", lambda inv: {"ids": [inv.pk], "avisar": True})
        self.assertEqual(self.m_cancelada.call_count, 3)

    def test_avisar_datos(self):
        self._probar("avisar-datos", lambda inv: {"invitado_ids": [inv.pk]})
        self.assertEqual(self.m_datos.call_count, 3)
