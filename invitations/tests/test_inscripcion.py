"""Tests de la inscripción manual desde el panel (`inscripcion_service`) y de "marcar como confirmado", que la exige."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import (
    Asistencia, Canal, CodigoVerificacion, Evento, Invitado, Pase, RespuestaInvitado,
)
from invitations.services import invitacion_service
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service
from invitations.pruebas import config_de_prueba

WABA = "invitations.services.invitacion_service.enviar_confirmacion_waba"
CORREO = "invitations.services.invitacion_service.enviar_correo_simple"
SI = {"edad": "25", "consentimiento": "on"}


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="", INVITACION_BASE_URL="https://www.xvals.net")
class BaseInscripcion(TestCase):
    def setUp(self):
        cache.clear()
        for ruta, nombre in ((WABA, "m_waba"), (CORREO, "m_correo")):
            parche = patch(ruta, return_value={"success": True})
            setattr(self, nombre, parche.start())
            self.addCleanup(parche.stop)
        self.usuario = _usuario_con_rol("empresa", "administrador", first_name="Elena", last_name="Rojas")
        self.c, _ = _cliente_http("empresa")
        self.evento = Evento.objects.create(slug="xv-test", nombre_quinceanera="Amanda")
        self.inv = self.crear("Ana")

    def crear(self, nombres, **campos):
        return Invitado.objects.create(**{"evento": self.evento, "nombres": nombres, "ap_paterno": "Ruiz",
                                          "documento": "45678912", "telefono": "+51987654321",
                                          "correo": "a@correo.com", **campos})

    def responder(self, inv, asistencia, **campos):
        """Fila del historial como la deja la invitación pública, ya vigente."""
        edad = {"edad": 25} if asistencia == Asistencia.SI else {}
        r = RespuestaInvitado.objects.create(**{"invitado": inv, "asistencia": asistencia,
                                                "verificado_por": Canal.WHATSAPP, **edad, **campos})
        Invitado.objects.filter(pk=inv.pk).update(
            respuesta_vigente=r, estado="confirmado" if asistencia == Asistencia.SI else "rechazado")
        return r

    def inscribir(self, inv=None, cliente=None, **datos):
        return (cliente or self.c).post(f"/api/invitados/{(inv or self.inv).pk}/inscribir/", datos, format="json",
                                        HTTP_USER_AGENT="Navegador del panel")

    def configurar(self, **campos):
        config_de_prueba(**campos)

    def filas(self, inv=None):
        return RespuestaInvitado.objects.filter(invitado=inv or self.inv)


class InscribirTests(BaseInscripcion):
    def test_inscribe_a_un_pendiente_sin_codigo(self):
        res = self.inscribir(**SI)
        self.assertEqual((res.status_code, set(res.data), res.data["confirmacion"]),
                         (200, {"invitado", "confirmacion"}, None), res.data)
        inv = res.data["invitado"]
        self.assertEqual((inv["estado"], inv["edad"], inv["inscripcion_registrada"], inv["puede_inscribir"]),
                         ("confirmado", 25, True, False))
        self.assertTrue(inv["consentimiento"])
        fila = self.filas().get()
        self.assertEqual((fila.asistencia, fila.edad, fila.consentimiento, fila.permiso_id), ("si", 25, "on", None))
        self.assertEqual(inv["respuesta_vigente_id"], fila.id)
        self.assertEqual(Pase.objects.filter(invitado=self.inv).values_list("numero", "es_titular").get(), (1, True))
        self.m_waba.assert_not_called()
        self.m_correo.assert_not_called()

    def test_evidencia_quien_la_registro(self):
        self.inscribir(**SI)
        fila = self.filas().get()
        self.assertEqual((fila.verificado_por, fila.registrado_por, fila.ip, fila.user_agent),
                         ("panel", self.usuario, "127.0.0.1", "Navegador del panel"))
        historial = self.c.get(f"/api/invitados/{self.inv.pk}/respuestas/").data
        self.assertEqual((historial[0]["verificado_por"], historial[0]["registrado_por"]), ("panel", "Elena Rojas"))
        detalle = self.c.get(f"/api/invitados/{self.inv.pk}/").data
        self.assertEqual(detalle["ultima_respuesta"]["verificado_por"], "panel")

    def test_historial_registrado_por_null_en_respuestas_del_invitado_y_username_sin_nombre(self):
        self.responder(self.inv, Asistencia.NO)
        _usuario_con_rol("prime", "superadmin")
        self.inscribir(cliente=_cliente_http("prime")[0], **SI)
        otro = self.crear("Otro")  # dos filas del invitado, sin autor
        self.responder(otro, Asistencia.SI)
        self.responder(otro, Asistencia.NO)
        with CaptureQueriesContext(connection) as sin_autor:
            self.c.get(f"/api/invitados/{otro.pk}/respuestas/")
        with CaptureQueriesContext(connection) as con_autor:  # el autor llega en la consulta del historial
            historial = self.c.get(f"/api/invitados/{self.inv.pk}/respuestas/").data
        self.assertEqual([h["registrado_por"] for h in historial], ["prime", None])
        self.assertEqual(len(con_autor), len(sin_autor))

    def test_cliente_de_la_api_inscribe_sin_registrado_por(self):
        _, auth, secret = auth_service.crear_cliente("integracion", "panel")
        c = APIClient()
        bearer = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
        self.assertEqual(self.inscribir(cliente=c, **SI).status_code, 200)
        fila = self.filas().get()
        self.assertEqual((fila.verificado_por, fila.registrado_por), ("panel", None))

    def test_exige_lo_obligatorio_de_ajustes_con_textos_neutros(self):
        self.configurar(dni_obligatorio=True, alergias_obligatorio=True)
        inv = self.crear("", ap_paterno="", documento="")
        res = self.inscribir(inv, **SI)
        self.assertEqual((res.status_code, res.data["error"]), (400, "Revisa los datos del formulario."))
        self.assertEqual({c: [str(m) for m in ms] for c, ms in res.data["errores"].items()},
                         {"nombres": ["Ingresa los nombres."], "ap_paterno": ["Ingresa el apellido paterno."],
                          "dni": ["Ingresa el DNI."]})
        completos = {**SI, "nombres": "Beto", "ap_paterno": "Soto", "dni": "11112222"}
        res = self.inscribir(inv, **completos)
        self.assertIn("no tiene", str(res.data["errores"]["alergias"][0]))  # "si no tiene", no "si no tienes"
        self.assertEqual(self.filas(inv).count(), 0)
        res = self.inscribir(inv, alergias="Maní", **completos)
        self.assertEqual(res.status_code, 200, res.data)
        inv.refresh_from_db()
        self.assertEqual((inv.nombres, inv.ap_paterno, inv.documento, inv.restricciones_alimentarias),
                         ("Beto", "Soto", "11112222", "Maní"))

    def test_formato_y_consentimiento(self):
        for datos, campo in (({"edad": "0", "consentimiento": "on"}, "edad"),
                             ({"edad": "abc", "consentimiento": "on"}, "edad"),
                             ({"edad": "25"}, "consentimiento"),
                             ({"edad": "25", "consentimiento": "tutor"}, "consentimiento"),
                             ({"edad": "25", "consentimiento": "on", "ap_materno": "X1"}, "ap_materno")):
            res = self.inscribir(**datos)
            self.assertEqual((res.status_code, list(res.data["errores"])), (400, [campo]), datos)
        self.assertEqual(str(self.inscribir(edad="25").data["errores"]["consentimiento"][0]),
                         "Marca que el invitado acepta el tratamiento de sus datos personales.")
        self.assertEqual(self.filas().count(), 0)

    def test_nombres_ya_puestos_se_ignoran_y_el_materno_vacio_conserva_el_guardado(self):
        Invitado.objects.filter(pk=self.inv.pk).update(ap_materno="Soto")
        res = self.inscribir(nombres="Otra", ap_paterno="Persona", ap_materno="", correo="x@x.com",
                             telefono="999999999", **SI)
        self.assertEqual(res.status_code, 200, res.data)
        self.inv.refresh_from_db()
        self.assertEqual((self.inv.nombres, self.inv.ap_paterno, self.inv.ap_materno, self.inv.correo,
                          self.inv.telefono), ("Ana", "Ruiz", "Soto", "a@correo.com", "+51987654321"))

    def test_menor_de_14_no_se_inscribe_desde_el_panel(self):
        tutor = {"tutor_parentesco": "Madre", "tutor_nombre": "Rosa Ruiz", "tutor_dni": "12345678"}
        for datos in ({"edad": "13", "consentimiento": "on"}, {"edad": "13", "consentimiento": "tutor", **tutor}):
            res = self.inscribir(**datos)
            self.assertEqual((res.status_code, list(res.data["errores"])), (400, ["edad"]), datos)
            self.assertIn("menores de 14 años no se pueden inscribir desde el panel", str(res.data["errores"]["edad"][0]))
        self.assertEqual(self.filas().count(), 0)
        self.assertEqual(Invitado.objects.get(pk=self.inv.pk).estado, "pendiente")
        res = self.inscribir(edad="14", consentimiento="on", **tutor)  # los datos del tutor se ignoran
        self.assertEqual(res.status_code, 200, res.data)
        fila = self.filas().get()
        self.assertEqual((fila.edad, fila.consentimiento, fila.tutor_parentesco, fila.tutor_nombre, fila.tutor_dni),
                         (14, "on", "", "", ""))
        self.assertIsNone(res.data["invitado"]["tutor"]["parentesco"] or None)

    def test_el_publico_sigue_aceptando_menores_con_tutor(self):
        from invitations.serializers import RespuestaInvitacionSerializer
        s = RespuestaInvitacionSerializer(context={"invitado": self.inv}, data={
            "codigo": self.inv.token, "asistencia": "si", "edad": "13", "consentimiento": "tutor",
            "tutor_parentesco": "Madre", "tutor_nombre": "Rosa Ruiz", "tutor_dni": "12345678"})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertEqual((s.validated_data["consentimiento"], s.validated_data["tutor_nombre"]), ("tutor", "Rosa Ruiz"))

    def test_siempre_con_formulario_nunca_reutiliza_la_confirmacion_anterior(self):
        self.responder(self.inv, Asistencia.SI)
        self.responder(self.inv, Asistencia.NO)
        res = self.inscribir()  # el público aceptaría este "sí" sin formulario
        self.assertEqual((res.status_code, list(res.data["errores"])), (400, ["edad"]))
        self.assertEqual(self.filas().count(), 2)

    def test_409_cancelado(self):
        Invitado.objects.filter(pk=self.inv.pk).update(estado="cancelado", activa=False)
        res = self.inscribir(**SI)
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "cancelado"))
        self.assertIn("reactívala", res.data["error"])
        self.assertEqual(self.filas().count(), 0)

    def test_409_ya_inscrito(self):
        self.assertEqual(self.inscribir(**SI).status_code, 200)
        res = self.inscribir(**SI)
        self.assertEqual((res.status_code, set(res.data), res.data["motivo"]), (409, {"motivo", "error"}, "ya_inscrito"))
        self.assertEqual(self.filas().count(), 1)

    def test_se_permite_a_rechazado_confirmado_a_mano_y_anulado(self):
        rechazado, a_mano, anulado = self.crear("Beto"), self.crear("Carla", estado="confirmado"), \
            self.crear("Dina", activa=False)
        self.responder(rechazado, Asistencia.NO)
        for inv in (rechazado, a_mano, anulado):
            res = self.inscribir(inv, **SI)
            self.assertEqual((res.status_code, res.data["invitado"]["estado"]), (200, "confirmado"), inv.nombres)
        self.assertFalse(Invitado.objects.get(pk=anulado.pk).activa)  # inscribir no reabre el enlace

    def test_confirmado_a_mano_cuya_vigente_es_un_no_se_puede_inscribir(self):
        self.responder(self.inv, Asistencia.NO)
        Invitado.objects.filter(pk=self.inv.pk).update(estado="confirmado")
        self.assertEqual(self.inscribir(**SI).status_code, 200)

    def test_invalida_otp_y_permisos_pendientes(self):
        codigo = CodigoVerificacion.objects.create(invitado=self.inv, canal=Canal.WHATSAPP, hash="x",
                                                   expira=timezone.now() + timedelta(minutes=5))
        antes = timezone.now()
        self.inscribir(**SI)
        codigo.refresh_from_db()
        self.assertTrue(codigo.usado)
        self.assertGreaterEqual(Invitado.objects.get(pk=self.inv.pk).respuesta_cambiada_en, antes)

    def test_solo_el_pase_del_titular_no_toca_acompanantes(self):
        Invitado.objects.filter(pk=self.inv.pk).update(estado="confirmado", pases_asignados=1, pases_confirmados=2)
        Pase.objects.create(invitado=self.inv, numero=2, nombre_completo="Acompañante")
        res = self.inscribir(**SI)
        self.assertEqual((res.status_code, res.data["invitado"]["pases_confirmados"]), (200, 2))
        self.assertEqual(sorted(Pase.objects.filter(invitado=self.inv).values_list("numero", flat=True)), [1, 2])

    def test_conserva_el_canal_preferido_del_invitado(self):
        Invitado.objects.filter(pk=self.inv.pk).update(canal_preferido="correo")
        self.inscribir(avisar=True, canal="whatsapp", **SI)
        self.assertEqual(Invitado.objects.get(pk=self.inv.pk).canal_preferido, "correo")

    def test_no_existe_404(self):
        self.assertEqual(self.c.post("/api/invitados/999999/inscribir/", SI, format="json").status_code, 404)


class InscribirConAvisoTests(BaseInscripcion):
    def test_auto_sale_por_whatsapp_y_queda_en_la_fila(self):
        res = self.inscribir(avisar=True, **SI)
        self.assertEqual(res.data["confirmacion"], {"canal": "whatsapp", "enviada": True, "error": None})
        self.m_waba.assert_called_once()
        self.m_correo.assert_not_called()
        fila = self.filas().get()
        self.assertEqual((fila.canal_confirmacion, fila.confirmacion_enviada), ("whatsapp", True))

    def test_auto_usa_el_preferido_y_despues_el_otro(self):
        Invitado.objects.filter(pk=self.inv.pk).update(canal_preferido="correo")
        self.m_correo.return_value = {"success": False, "error": "Buzón lleno"}
        res = self.inscribir(avisar=True, **SI)
        self.assertEqual(res.data["confirmacion"], {"canal": "whatsapp", "enviada": True, "error": None})
        self.assertEqual((self.m_correo.call_count, self.m_waba.call_count), (1, 1))

    def test_canal_elegido_va_solo(self):
        self.m_correo.return_value = {"success": False, "error": "Buzón lleno"}
        res = self.inscribir(avisar=True, canal="correo", **SI)
        self.assertEqual(res.data["confirmacion"], {"canal": "correo", "enviada": False, "error": "Buzón lleno"})
        self.m_waba.assert_not_called()

    def test_envio_fallido_es_200_y_no_revierte(self):
        self.m_waba.return_value = {"success": False, "error": "Meta no respondió"}
        self.m_correo.return_value = {"success": False, "error": "Buzón lleno"}
        res = self.inscribir(avisar=True, **SI)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["confirmacion"], {"canal": "whatsapp", "enviada": False, "error": "Buzón lleno"})
        self.assertEqual(res.data["invitado"]["estado"], "confirmado")
        fila = self.filas().get()
        self.assertEqual((fila.canal_confirmacion, fila.confirmacion_enviada), ("whatsapp", False))

    def test_un_emisor_que_lanza_no_tumba_la_inscripcion(self):
        self.m_waba.side_effect = RuntimeError("sin red")
        res = self.inscribir(avisar=True, **SI)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["confirmacion"],
                         {"canal": "whatsapp", "enviada": False, "error": invitacion_service.ERROR_CONFIRMACION})

    def test_sin_dato_del_canal_pedido_no_se_intenta(self):
        Invitado.objects.filter(pk=self.inv.pk).update(correo="")
        res = self.inscribir(avisar=True, canal="correo", **SI)
        self.assertEqual((res.status_code, res.data["confirmacion"]), (200, None))
        self.m_waba.assert_not_called()
        self.m_correo.assert_not_called()

    def test_anulado_se_inscribe_sin_confirmacion(self):
        Invitado.objects.filter(pk=self.inv.pk).update(activa=False)
        res = self.inscribir(avisar=True, **SI)
        self.assertEqual((res.status_code, res.data["confirmacion"]), (200, None))
        self.m_waba.assert_not_called()

    def test_canal_no_valido_400_sin_inscribir(self):
        res = self.inscribir(avisar=True, canal="sms", **SI)
        self.assertEqual((res.status_code, set(res.data), list(res.data["errores"])), (400, {"error", "errores"}, ["canal"]))
        res = self.inscribir(canal="sms", edad="")  # junto con los errores del formulario
        self.assertEqual(set(res.data["errores"]), {"canal", "edad"})
        self.assertEqual(self.filas().count(), 0)

    def test_la_confirmacion_lleva_los_datos_inscritos(self):
        self.inscribir(avisar=True, **SI)
        invitado, resumen = self.m_waba.call_args.args
        self.assertEqual((invitado.pk, resumen["asiste"], resumen["edad"]), (self.inv.pk, True, "25 años"))
        self.assertTrue(resumen["enlace"].endswith(f"/i/{self.inv.token}/confirmar"))

    @override_settings(CATERING_CORREO="catering@correo.com")
    def test_alergias_al_catering_con_o_sin_avisar(self):
        self.inscribir(alergias="Maní", **SI)
        self.m_waba.assert_not_called()
        self.m_correo.assert_called_once()
        self.assertEqual((self.m_correo.call_args.args[0], self.m_correo.call_args.kwargs["categoria"]),
                         ("catering@correo.com", "catering"))


class VerificadoPorPanelTests(BaseInscripcion):
    """`verificado_por="panel"` no es un medio de contacto: nunca se devuelve ni se usa como canal."""

    def setUp(self):
        super().setUp()
        self.inscribir(**SI)
        self.inv = Invitado.objects.get(pk=self.inv.pk)

    def test_canales_caen_en_whatsapp_o_en_el_preferido(self):
        self.assertEqual(self.inv.respuesta_vigente.verificado_por, "panel")
        self.assertEqual(invitacion_service.canales_para_invitado(self.inv), ["whatsapp", "correo"])
        self.assertEqual(invitacion_service.canales_para_invitado(self.inv, verificado_por="panel"),
                         ["whatsapp", "correo"])
        self.assertEqual(invitacion_service.canal_preferido_publico(self.inv), "whatsapp")
        self.inv.canal_preferido = "correo"
        self.assertEqual(invitacion_service.canal_preferido_publico(self.inv), "correo")

    def test_con_un_solo_medio_devuelve_ese(self):
        self.inv.telefono, self.inv.canal_preferido = "", None
        self.assertEqual(invitacion_service.canales_para_invitado(self.inv), ["correo"])
        self.assertEqual(invitacion_service.canal_preferido_publico(self.inv), "correo")
        self.inv.telefono, self.inv.correo = "+51987654321", ""
        self.assertEqual(invitacion_service.canal_preferido_publico(self.inv), "whatsapp")

    def test_la_invitacion_publica_abre_con_un_canal_real(self):
        _, auth, secret = auth_service.crear_cliente("invitacion")
        c = APIClient()
        bearer = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
        res = c.get(f"/api/invitacion/{self.inv.token}/", HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["canal_preferido"], res.data["datos_registrados"], res.data["respuesta"]["asistencia"]),
                         ("whatsapp", True, "si"))


class FormularioInscripcionTests(BaseInscripcion):
    def formulario(self, inv=None):
        return self.c.get(f"/api/invitados/{(inv or self.inv).pk}/inscripcion/")

    def test_claves_y_reglas_de_ajustes(self):
        self.configurar(ap_materno_obligatorio=True, dni_obligatorio=False, alergias_obligatorio=True,
                        mensaje_activo=False)
        inv = self.crear("Beto", documento="")
        res = self.formulario(inv)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data, {
            "invitado": {"nombres": "Beto", "ap_paterno": "Ruiz", "ap_materno": None},
            "campos": {"ap_paterno": True, "ap_materno": True, "alergias": True, "mensaje": False},
            "campos_obligatorios": {"alergias": True, "mensaje": False},
            "datos_faltantes_si_asiste": ["ap_materno"],
            "datos_opcionales": ["dni"],
            "edad_minima": 14,
            "inscripcion_registrada": False,
            "puede_inscribir": True,
        })

    def test_mismas_listas_que_la_invitacion_publica(self):
        inv = self.crear("", ap_paterno="", documento="")
        publicos = invitacion_service.datos_publicos(inv)
        datos = self.formulario(inv).data
        for clave in ("invitado", "campos", "campos_obligatorios", "datos_faltantes_si_asiste", "datos_opcionales"):
            self.assertEqual(datos[clave], publicos[clave], clave)

    def test_200_siempre_con_lo_que_responderia_inscribir(self):
        cancelado = self.crear("Beto", estado="cancelado", activa=False)
        self.assertEqual((self.formulario(cancelado).status_code, self.formulario(cancelado).data["puede_inscribir"]),
                         (200, False))
        self.inscribir(**SI)
        datos = self.formulario().data
        self.assertEqual((datos["inscripcion_registrada"], datos["puede_inscribir"]), (True, False))
        self.assertEqual(self.c.get("/api/invitados/999999/inscripcion/").status_code, 404)


class ClavesDeInscripcionEnInvitadosTests(BaseInscripcion):
    """`inscripcion_registrada` y `puede_inscribir` en `/api/invitados/` (lista y detalle)."""

    def claves(self, inv):
        d = self.c.get(f"/api/invitados/{inv.pk}/").data
        return d["inscripcion_registrada"], d["puede_inscribir"]

    def test_valores_por_caso(self):
        pendiente, a_mano = self.inv, self.crear("Beto", estado="confirmado")
        si, si_luego_no, no = self.crear("Carla"), self.crear("Dina"), self.crear("Eva")
        limpiada, cancelado = self.crear("Fany"), self.crear("Gina")
        self.responder(si, Asistencia.SI)
        self.responder(si_luego_no, Asistencia.SI)
        self.responder(si_luego_no, Asistencia.NO)
        self.responder(no, Asistencia.NO)
        self.responder(limpiada, Asistencia.SI)
        Invitado.objects.filter(pk=limpiada.pk).update(respuesta_vigente=None, estado="pendiente")
        self.responder(cancelado, Asistencia.SI)
        Invitado.objects.filter(pk=cancelado.pk).update(estado="cancelado", activa=False)
        esperado = {pendiente: (False, True), a_mano: (False, True), si: (True, False), si_luego_no: (True, True),
                    no: (False, True), limpiada: (False, True), cancelado: (True, False)}
        for inv, valores in esperado.items():
            self.assertEqual(self.claves(inv), valores, inv.nombres)
        lista = {d["id"]: (d["inscripcion_registrada"], d["puede_inscribir"]) for d in self.c.get("/api/invitados/").data}
        self.assertEqual(lista, {inv.pk: valores for inv, valores in esperado.items()})

    def _consultas_de_la_lista(self):
        with CaptureQueriesContext(connection) as consultas:
            self.assertEqual(self.c.get("/api/invitados/").status_code, 200)
        return len(consultas)

    def test_la_lista_no_consulta_por_fila_para_estas_claves(self):
        invitados = [self.inv, self.crear("Beto"), self.crear("Carla")]
        sin_respuestas = self._consultas_de_la_lista()
        for inv in invitados:  # con historial y vigente: mismas consultas
            self.responder(inv, Asistencia.SI)
            self.responder(inv, Asistencia.NO)
        self.assertEqual(self._consultas_de_la_lista(), sin_respuestas)
        # Fijo para 3 invitados: sesión, perfil (permiso y alcance), evento, ajustes, invitados, pases,
        # respuestas, y 2 por fila del
        # último envío de cada canal (`_resumen_envio`, anterior a este cambio)
        with self.assertNumQueries(8 + 2 * len(invitados)):
            self.c.get("/api/invitados/")


class MarcarComoConfirmadoTests(BaseInscripcion):
    """Pasar a `confirmado` a mano exige la inscripción: 409 `sin_inscripcion` (`respuestas_service.exigir_inscripcion`)."""

    def patch_(self, inv, **datos):
        return self.c.patch(f"/api/invitados/{inv.pk}/", datos, format="json")

    def por_token(self, inv, **datos):
        cuerpo = {"estado": "confirmado", "pases_confirmados": 1, "fecha_nacimiento": "1990-05-20",
                  "consentimiento": True, **datos}
        return self.c.post(f"/api/invitados/token/{inv.token}/", cuerpo, format="json")

    def assert_sin_inscripcion(self, res):
        self.assertEqual((res.status_code, set(res.data), res.data["motivo"]),
                         (409, {"motivo", "error"}, "sin_inscripcion"), res.data)

    def test_patch_a_confirmado_sin_inscripcion_409_y_no_guarda_nada(self):
        self.assert_sin_inscripcion(self.patch_(self.inv, estado="confirmado", telefono="+51911111111"))
        self.inv.refresh_from_db()
        self.assertEqual((self.inv.estado, self.inv.telefono), ("pendiente", "+51987654321"))
        self.responder(self.inv, Asistencia.NO)
        self.assert_sin_inscripcion(self.patch_(self.inv, estado="confirmado"))

    def test_editar_a_un_confirmado_a_mano_enviando_su_estado_200(self):
        # El diálogo "Editar participante" envía siempre `estado` y `pases_confirmados`. No es retroactivo
        Invitado.objects.filter(pk=self.inv.pk).update(estado="confirmado", pases_confirmados=1)
        res = self.patch_(self.inv, estado="confirmado", pases_confirmados=1, telefono="+51911111111")
        self.assertEqual((res.status_code, res.data["estado"], res.data["telefono"], res.data["inscripcion_registrada"]),
                         (200, "confirmado", "+51911111111", False))

    def test_patch_que_no_lleva_a_confirmado_no_cambia(self):
        for estado in ("pendiente", "rechazado"):
            self.assertEqual(self.patch_(self.inv, estado=estado, notas_internas="x").status_code, 200, estado)
        self.assertEqual(self.patch_(self.inv, notas_internas="y").status_code, 200)

    def test_si_con_datos_y_despues_no_se_puede_marcar_confirmado(self):
        self.responder(self.inv, Asistencia.SI)
        self.responder(self.inv, Asistencia.NO)
        res = self.patch_(self.inv, estado="confirmado")
        self.assertEqual((res.status_code, res.data["estado"], res.data["inscripcion_registrada"]),
                         (200, "confirmado", True))

    def test_tras_inscribir_se_puede_quitar_y_volver_a_marcar(self):
        self.inscribir(**SI)
        self.assertEqual(self.patch_(self.inv, estado="rechazado").status_code, 200)
        self.assertEqual(self.patch_(self.inv, estado="confirmado").data["estado"], "confirmado")

    def test_respuesta_limpiada_vuelve_a_exigirla(self):
        self.inscribir(**SI)
        self.assertEqual(self.c.post(f"/api/invitados/{self.inv.pk}/limpiar-respuesta/").status_code, 200)
        self.assert_sin_inscripcion(self.patch_(self.inv, estado="confirmado"))

    def test_patch_de_un_cancelado_sigue_ignorando_el_estado(self):
        Invitado.objects.filter(pk=self.inv.pk).update(estado="cancelado", activa=False)
        res = self.patch_(self.inv, estado="confirmado", notas_internas="x")
        self.assertEqual((res.status_code, res.data["estado"]), (200, "cancelado"))

    def test_confirmacion_por_token(self):
        self.assert_sin_inscripcion(self.por_token(self.inv))
        self.inv.refresh_from_db()
        self.assertEqual((self.inv.estado, self.inv.fecha_nacimiento, self.inv.pases.count()), ("pendiente", None, 0))
        # "No asistirá" no la exige
        self.assertEqual(self.por_token(self.inv, estado="rechazado").status_code, 200)
        # Ya confirmado a mano: se le siguen editando pases y acompañantes
        a_mano = self.crear("Beto", estado="confirmado", pases_asignados=1)
        res = self.por_token(a_mano, pases_confirmados=2, acompanantes=[{"nombre_completo": "Acompañante"}])
        self.assertEqual((res.status_code, res.data["pases_confirmados"]), (200, 2))
        # Con inscripción (dijo sí con datos y después no): se confirma
        self.responder(self.inv, Asistencia.SI)
        self.responder(self.inv, Asistencia.NO)
        self.assertEqual(self.por_token(self.inv).data["estado"], "confirmado")

    def test_crear_ya_confirmado_409_y_no_se_crea(self):
        datos = {"nombres": "Nuevo", "ap_paterno": "Soto", "telefono": "+51922222222"}
        self.assert_sin_inscripcion(self.c.post("/api/invitados/", {**datos, "estado": "confirmado"}, format="json"))
        self.assertFalse(Invitado.objects.filter(nombres="Nuevo").exists())
        res = self.c.post("/api/invitados/", {**datos, "estado": "pendiente"}, format="json")
        self.assertEqual((res.status_code, res.data["estado"], res.data["puede_inscribir"]), (201, "pendiente", True))

    def test_simular_respuesta_guarda_el_mensaje_y_solo_confirma_con_inscripcion(self):
        simular = lambda inv: self.c.post(f"/api/invitados/{inv.pk}/simular-respuesta/", {"texto": "Sí voy, confirmo"},
                                          format="json")
        self.assertEqual(simular(self.inv).status_code, 201)
        self.assertEqual((Invitado.objects.get(pk=self.inv.pk).estado, self.inv.mensajes_chat.count()), ("pendiente", 1))
        self.responder(self.inv, Asistencia.SI)
        self.responder(self.inv, Asistencia.NO)
        self.assertEqual(simular(self.inv).status_code, 201)
        self.assertEqual(Invitado.objects.get(pk=self.inv.pk).estado, "confirmado")

    def test_reactivar_devuelve_el_confirmado_a_mano(self):
        Invitado.objects.filter(pk=self.inv.pk).update(estado="confirmado")
        self.assertEqual(self.c.post(f"/api/invitados/{self.inv.pk}/cancelar/").status_code, 200)
        res = self.c.post(f"/api/invitados/{self.inv.pk}/reactivar/")
        self.assertEqual((res.status_code, res.data["estado"]), (200, "confirmado"))


class CorregirEdadTests(BaseInscripcion):
    """`PATCH /api/invitados/<id>/ {edad}`: el panel corrige la edad de un confirmado (`inscripcion_service.corregir_edad`)."""

    def patch_(self, inv=None, cliente=None, **datos):
        return (cliente or self.c).patch(f"/api/invitados/{(inv or self.inv).pk}/", datos, format="json",
                                         HTTP_USER_AGENT="Navegador del panel")

    def assert_no_editable(self, res):
        self.assertEqual((res.status_code, set(res.data), res.data["motivo"]),
                         (409, {"motivo", "error"}, "edad_no_editable"), res.data)

    def test_corrige_la_edad_en_la_respuesta_vigente_sin_agregar_otra_al_historial(self):
        fila = self.responder(self.inv, Asistencia.SI, alergias="Maní", mensaje="¡Felices XV!", consentimiento="on",
                              ip="10.0.0.7", user_agent="Celular del invitado")
        Invitado.objects.filter(pk=self.inv.pk).update(edad=25, respondido_en=fila.creado_en)
        Pase.objects.create(invitado=self.inv, numero=1, es_titular=True, edad=25)
        antes = Invitado.objects.get(pk=self.inv.pk)
        res = self.patch_(edad=31)
        self.assertEqual((res.status_code, res.data["edad"], res.data["estado"], res.data["puede_editar_edad"],
                          res.data["total_respuestas"], res.data["puede_revertir"], res.data["respuesta_vigente_id"]),
                         (200, 31, "confirmado", True, 1, False, fila.id), res.data)
        self.assertEqual(res.data["ultima_respuesta"]["verificado_por"], "whatsapp")
        fila = self.filas().get()  # la misma fila: solo cambió la edad
        self.assertEqual((fila.edad, fila.alergias, fila.mensaje, fila.consentimiento, fila.verificado_por,
                          fila.registrado_por, fila.ip, fila.user_agent),
                         (31, "Maní", "¡Felices XV!", "on", "whatsapp", None, "10.0.0.7", "Celular del invitado"))
        self.inv.refresh_from_db()
        self.assertEqual((self.inv.edad, self.inv.pases.get(numero=1).edad, self.inv.respondido_en,
                          self.inv.respuesta_cambiada_en), (31, 31, antes.respondido_en, antes.respuesta_cambiada_en))
        historial = self.c.get(f"/api/invitados/{self.inv.pk}/respuestas/").data
        self.assertEqual([(h["edad"], h["vigente"]) for h in historial], [(31, True)])
        self.m_waba.assert_not_called()
        self.m_correo.assert_not_called()

    def test_la_edad_corregida_sobrevive_a_las_acciones_del_historial(self):
        self.inscribir(**SI)
        si = self.filas().get()
        self.assertEqual(self.patch_(edad=31).data["edad"], 31)
        self.assertEqual(self.c.post(f"/api/invitados/{self.inv.pk}/limpiar-respuesta/").data["edad"], None)
        res = self.c.post(f"/api/invitados/{self.inv.pk}/respuestas/{si.pk}/restaurar/")
        self.assertEqual((res.status_code, res.data["edad"], res.data["estado"]), (200, 31, "confirmado"))
        self.assertEqual(Pase.objects.get(invitado=self.inv, numero=1).edad, 31)

    def test_guarda_el_resto_de_la_edicion_en_la_misma_peticion(self):
        self.inscribir(**SI)
        res = self.patch_(edad=40, telefono="+51911111111", estado="confirmado", pases_confirmados=1, notas_internas="x")
        self.assertEqual((res.status_code, res.data["edad"], res.data["telefono"], res.data["notas_internas"],
                          res.data["pases_confirmados"]), (200, 40, "+51911111111", "x", 1), res.data)
        # Un cambio manual de estado en la misma edición queda encima; la edad se corrigió igual
        res = self.patch_(edad=41, estado="pendiente")
        self.assertEqual((res.status_code, res.data["estado"], res.data["edad"], res.data["puede_editar_edad"]),
                         (200, "pendiente", 41, False), res.data)
        self.assertEqual(self.filas().get().edad, 41)

    def test_la_misma_edad_o_null_no_cambia_nada(self):
        self.inscribir(**SI)
        with self.assertNoLogs("invitations.services.inscripcion_service", level="INFO"):
            for cuerpo in ({"edad": 25}, {"edad": "25"}, {"edad": None}, {"notas_internas": "x"}):
                res = self.patch_(**cuerpo)
                self.assertEqual((res.status_code, res.data["edad"]), (200, 25), cuerpo)
        self.assertEqual(self.filas().get().edad, 25)
        with self.assertLogs("invitations.services.inscripcion_service", level="INFO") as registro:
            self.patch_(edad=26)
        self.assertIn(f"25 → 26) por el usuario {self.usuario.pk}", registro.output[0])  # quién la corrigió

    def test_solo_a_un_confirmado_con_inscripcion_409_y_no_guarda_nada(self):
        a_mano, si_luego_no, cancelado = self.crear("Beto", estado="confirmado"), self.crear("Dina"), self.crear("Gina")
        self.responder(si_luego_no, Asistencia.SI)
        self.responder(si_luego_no, Asistencia.NO)
        self.responder(cancelado, Asistencia.SI)
        Invitado.objects.filter(pk=cancelado.pk).update(estado="cancelado", activa=False)
        for inv in (self.inv, a_mano, si_luego_no, cancelado):
            filas = self.filas(inv).count()
            self.assert_no_editable(self.patch_(inv, edad=30, telefono="+51911111111"))
            inv.refresh_from_db()
            self.assertEqual((inv.edad, inv.telefono, self.filas(inv).count()), (None, "+51987654321", filas), inv.nombres)
        # Marcarlo confirmado y darle la edad en la misma edición tampoco: la edad la da la inscripción
        self.assert_no_editable(self.patch_(si_luego_no, edad=30, estado="confirmado"))
        self.assertEqual(Invitado.objects.get(pk=si_luego_no.pk).estado, "rechazado")

    def test_menor_de_14_solo_si_la_confirmacion_la_autorizo_un_tutor(self):
        self.inscribir(**SI)
        res = self.patch_(edad=13, notas_internas="x")
        self.assertEqual((res.status_code, list(res.data)), (400, ["edad"]), res.data)
        self.assertIn("autorización de su madre, padre o tutor", str(res.data["edad"][0]))
        self.inv.refresh_from_db()
        self.assertEqual((self.inv.edad, self.inv.notas_internas, self.filas().count()), (25, "", 1))
        self.assertEqual(self.patch_(edad=14).data["edad"], 14)
        menor = self.crear("Hugo")
        self.responder(menor, Asistencia.SI, edad=12, consentimiento="tutor", tutor_parentesco="Madre",
                       tutor_nombre="Rosa Ruiz", tutor_dni="40404040")
        res = self.patch_(menor, edad=13)
        self.assertEqual((res.status_code, res.data["edad"]), (200, 13), res.data)
        fila = self.filas(menor).get()  # conserva a quien autorizó
        self.assertEqual((fila.edad, fila.consentimiento, fila.tutor_parentesco, fila.tutor_nombre, fila.tutor_dni),
                         (13, "tutor", "Madre", "Rosa Ruiz", "40404040"))
        self.assertEqual(self.patch_(menor, edad=15).data["edad"], 15)

    def test_formato(self):
        self.inscribir(**SI)
        for edad in (0, 121, "abc", -3, 99999):
            res = self.patch_(edad=edad)
            self.assertEqual((res.status_code, list(res.data), str(res.data["edad"][0])),
                             (400, ["edad"], "Ingresa una edad entre 1 y 120."), edad)
        self.assertEqual(self.filas().get().edad, 25)

    def test_no_anula_codigos_ni_permisos_pendientes(self):
        # La respuesta vigente sigue siendo la misma: no hay nada que invalidar
        self.inscribir(**SI)
        Invitado.objects.filter(pk=self.inv.pk).update(respuesta_cambiada_en=None)
        codigo = CodigoVerificacion.objects.create(invitado=self.inv, canal=Canal.WHATSAPP, hash="x",
                                                   expira=timezone.now() + timedelta(minutes=5))
        self.assertEqual(self.patch_(edad=30).status_code, 200)
        codigo.refresh_from_db()
        self.inv.refresh_from_db()
        self.assertFalse(codigo.usado)
        self.assertIsNone(self.inv.respuesta_cambiada_en)

    def test_al_crear_la_edad_se_ignora(self):
        res = self.c.post("/api/invitados/", {"nombres": "Nuevo", "telefono": "+51922222222", "edad": 30}, format="json")
        self.assertEqual((res.status_code, res.data["edad"], res.data["puede_editar_edad"]), (201, None, False), res.data)

    def test_puede_editar_edad_en_lista_y_detalle(self):
        confirmado, a_mano = self.crear("Carla"), self.crear("Beto", estado="confirmado")
        self.responder(confirmado, Asistencia.SI)
        esperado = {self.inv.pk: False, a_mano.pk: False, confirmado.pk: True}
        self.assertEqual({d["id"]: d["puede_editar_edad"] for d in self.c.get("/api/invitados/").data}, esperado)
        for pk, valor in esperado.items():
            self.assertEqual(self.c.get(f"/api/invitados/{pk}/").data["puede_editar_edad"], valor)

    def test_quien_puede_corregirla(self):
        _usuario_con_rol("lucia", "cliente")
        self.inscribir(**SI)
        self.assertEqual(self.patch_(cliente=_cliente_http("lucia")[0], edad=30).status_code, 403)
        self.assertEqual(self.patch_(cliente=APIClient(), edad=30).status_code, 401)
        self.assertEqual(self.filas().get().edad, 25)
        _, auth, secret = auth_service.crear_cliente("integracion", "panel")
        c = APIClient()
        bearer = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
        self.assertEqual(self.patch_(cliente=c, edad=30).data["edad"], 30)
        self.assertEqual(self.filas().get().edad, 30)


class PermisosInscripcionTests(BaseInscripcion):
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

    def test_inscribir(self):
        for nombre, c, esperado in self._llamantes():
            inv = self.crear("X")
            res = c.post(f"/api/invitados/{inv.pk}/inscribir/", SI, format="json")
            self.assertEqual(res.status_code, esperado, nombre)
            if esperado != 200:
                self.assertEqual((Invitado.objects.get(pk=inv.pk).estado, self.filas(inv).count()), ("pendiente", 0), nombre)

    def test_formulario(self):
        for nombre, c, esperado in self._llamantes():
            res = c.get(f"/api/invitados/{self.inv.pk}/inscripcion/")
            self.assertEqual(res.status_code, esperado, nombre)
