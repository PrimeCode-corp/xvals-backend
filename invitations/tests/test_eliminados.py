"""Tests de los invitados eliminados: quién los eliminó, verlos y restaurarlos (`eliminados_service`)."""
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.core import signing
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import QuerySet
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import (
    CodigoVerificacion, Envio, Evento, InvitacionManual, Invitado, LoteEnvio, Mesa, MensajeLote, Pase, Tutor,
    configuracion_panel,
)
from invitations.pruebas import con_inscripcion, config_de_prueba, en_otro_hilo, esperar_bloqueo
from invitations.services import eliminados_service, eventos_service, invitacion_service, lotes_service
from invitations.tests.test_eventos import _evento, _invitado
from invitations.tests.test_roles import BaseRoles
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service

ELIMINAR, ELIMINADOS, RESTAURAR = (f"/api/invitados/{r}/" for r in ("eliminar", "eliminados", "restaurar"))
AVISO = "invitations.services.avisos_service.enviar_correo_simple"


class EliminadosTests(BaseRoles):
    def setUp(self):
        super().setUp()
        self.evento = _evento("e", planner=self.planner, anfitrion=self.anfitrion)
        self.ana = self.nuevo("Ana", "10000001")

    def nuevo(self, nombres, documento="", **campos):
        return _invitado(self.evento, nombres, telefono="+51987654321", documento=documento, **campos)

    def ruta(self, base, evento=None):
        return f"{base}?evento={(evento or self.evento).pk}"

    def eliminar(self, *invitados, c=None, **cuerpo):
        res = self.pedir(c or self.c_admin, "post", self.ruta(ELIMINAR), {"ids": [i.pk for i in invitados], **cuerpo})
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def lista(self):
        res = self.c_admin.get(self.ruta(ELIMINADOS))
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["invitados"]

    def restaurar(self, *invitados, c=None, **cuerpo):
        ids = [getattr(i, "pk", i) for i in invitados]
        res = self.pedir(c or self.c_admin, "post", self.ruta(RESTAURAR), {"ids": ids, **cuerpo})
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def motivos(self, res):
        return [(f["id"], f["motivo"]) for f in res["no_restaurados"]]

    def test_quien_lo_elimino_por_cada_camino(self):
        app = self.aplicacion()
        c_super = (_usuario_con_rol("sa", "superadmin"), _cliente_http("sa")[0])[1]
        for n, (c, tipo, nombre) in enumerate(((self.c_planner, "usuario", "Pía"), (self.c_anfitrion, "usuario", "fam"),
                                               (self.c_admin, "usuario", "admin"), (c_super, "usuario", "sa"),
                                               (app, "aplicacion", None))):
            uno, varios = self.nuevo(f"Uno{n}"), self.nuevo(f"Varios{n}")
            self.assertEqual(c.delete(f"/api/invitados/{uno.pk}/").status_code, 204)
            self.eliminar(varios, c=c)
            esperado = {uno.pk, varios.pk}
            if c is not self.c_anfitrion:  # no puede avisar
                avisado = self.nuevo(f"Avisado{n}")
                self.eliminar(avisado, c=c, avisar=True)
                esperado.add(avisado.pk)
            filas = [f for f in self.lista() if f["id"] in esperado]
            self.assertEqual(len(filas), len(esperado))
            for f in filas:
                self.assertEqual((f["eliminado_por_tipo"], f["eliminado_por"] and f["eliminado_por"]["name"]), (tipo, nombre))

    def test_los_de_antes_salen_como_desconocido(self):
        Invitado.todos.filter(pk=self.ana.pk).update(registro_activo=False, eliminado_en=timezone.now())
        fila, = self.lista()
        self.assertEqual((fila["eliminado_por"], fila["eliminado_por_tipo"], fila["mesa_anterior"]),
                         (None, "desconocido", None))
        self.assertEqual(len(self.restaurar(self.ana)["restaurados"]), 1)

    def test_volver_a_eliminarlo_no_cambia_quien_fue(self):
        self.eliminar(self.ana, c=self.c_planner)
        self.assertEqual(self.eliminar(self.ana)["eliminados"], 0)
        self.assertEqual(self.c_admin.delete(f"/api/invitados/{self.ana.pk}/").status_code, 404)
        self.assertEqual(self.lista()[0]["eliminado_por"]["name"], "Pía")

    def test_lista(self):
        beto = self.nuevo("Beto", "10000002", estado="rechazado", pases_asignados=2)
        self.nuevo("Vigente")
        _invitado(self.ajeno, "Otra").eliminar()
        self.eliminar(self.ana)
        self.eliminar(beto)
        res = self.c_admin.get(self.ruta(ELIMINADOS)).data
        self.assertEqual((res["total"], [f["id"] for f in res["invitados"]]), (2, [beto.pk, self.ana.pk]))
        fila = res["invitados"][0]
        self.assertEqual(set(fila), {"id", "nombre_completo", "correo", "telefono", "tipo_doc", "documento", "estado",
                                     "activa", "pases_asignados", "eliminado_en", "eliminado_por", "eliminado_por_tipo",
                                     "mesa_anterior", "aviso_cancelacion", "anonimizado", "referencia"})
        self.assertEqual((fila["nombre_completo"], fila["documento"], fila["estado"], fila["pases_asignados"]),
                         ("Beto Ruiz", "10000002", "rechazado", 2))
        with patch.object(eliminados_service, "MAX_ELIMINADOS", 1):
            res = self.c_admin.get(self.ruta(ELIMINADOS)).data
        self.assertEqual((res["total"], [f["id"] for f in res["invitados"]]), (2, [beto.pk]))

    def test_la_lista_no_consulta_por_fila(self):
        for n in range(4):
            self.nuevo(f"I{n}", mesa=Mesa.objects.create(evento=self.evento, numero=n + 1)).eliminar(self.planner)
        with self.assertNumQueries(4):  # invitados y quién, configuración, avisos, lotes sin terminar
            self.assertEqual(len(eliminados_service.listar(self.evento)["invitados"]), 4)

    def test_vuelve_como_estaba(self):
        con_inscripcion(self.ana)
        Invitado.objects.filter(pk=self.ana.pk).update(estado="confirmado", pases_asignados=2, pases_confirmados=1, edad=30,
                                                       restricciones_alimentarias="maní", notas_internas="tía")
        Tutor.objects.create(invitado=self.ana, consentimiento=True)
        Pase.objects.create(invitado=self.ana, numero=1, es_titular=True, ingreso_en=timezone.now())
        Pase.objects.create(invitado=self.ana, numero=2, nombre_completo="Luz Paz", apellidos="Paz")
        Invitado.objects.filter(pk=self.ana.pk).update(mesa=Mesa.objects.create(evento=self.evento, numero=4))
        detalle = f"/api/invitados/{self.ana.pk}/"
        antes, fila = self.c_admin.get(detalle).data, Invitado.todos.filter(pk=self.ana.pk).values().get()
        self.eliminar(self.ana)
        self.assertEqual(self.lista()[0]["mesa_anterior"], 4)
        res = self.restaurar(self.ana)
        self.assertEqual(res, {"no_restaurados": [], "restaurados": [{
            "id": self.ana.pk, "nombre_completo": "Ana Ruiz", "estado": "confirmado", "mesa_anterior": 4,
            "aviso_cancelacion": None, "envios_pendientes": []}]})
        self.assertEqual(self.c_admin.get(detalle).data, {**antes, "mesa": None})
        cambian = {"mesa_id": None, "actualizado_en": None, "respuesta_cambiada_en": None}
        self.assertEqual({**Invitado.todos.filter(pk=self.ana.pk).values().get(), **cambian}, {**fila, **cambian})
        self.assertEqual((self.lista(), self.motivos(self.restaurar(self.ana))), ([], [(self.ana.pk, "no_eliminado")]))

    def test_un_cancelado_vuelve_cancelado(self):
        self.pedir(self.c_admin, "post", f"/api/invitados/{self.ana.pk}/cancelar/")
        self.eliminar(self.ana)
        self.assertEqual((self.lista()[0]["estado"], self.lista()[0]["activa"]), ("cancelado", False))
        self.assertEqual(self.restaurar(self.ana)["restaurados"][0]["estado"], "cancelado")
        res = self.pedir(self.c_admin, "post", f"/api/invitados/{self.ana.pk}/reactivar/")
        self.assertEqual((res.status_code, res.data["estado"]), (200, "pendiente"))

    def test_duplicados(self):
        """Con uno vigente o entre los que se restauran juntos; confirmado, entra. Los demás entran igual."""
        documento, solo = self.nuevo("Beto", "10000002"), self.nuevo("Sola", "10000003")
        self.eliminar(self.ana, documento, solo)
        igual = self.nuevo("ana ", "", correo="ANA@correo.com")
        mismo_documento = self.nuevo("Carla", "10000002")
        res = self.restaurar(self.ana, documento, solo)
        self.assertEqual([r["id"] for r in res["restaurados"]], [solo.pk])
        self.assertEqual([(f["id"], f["motivo"], f["duplicados"]) for f in res["no_restaurados"]], [
            (self.ana.pk, "posible_duplicado", [{"id": igual.pk, "nombre": "ana  Ruiz", "coincide": "datos"}]),
            (documento.pk, "posible_duplicado", [{"id": mismo_documento.pk, "nombre": "Carla Ruiz", "coincide": "documento"}])])
        self.assertEqual({f["id"] for f in self.lista()}, {self.ana.pk, documento.pk})
        config_de_prueba()  # con el documento inactivo en Ajustes no se compara ni se muestra
        config = configuracion_panel(self.evento.pk)
        config.dni_activo = False
        config.save()
        self.assertEqual({f["documento"] for f in self.lista()}, {None})
        self.assertEqual(len(self.restaurar(documento)["restaurados"]), 1)
        self.assertEqual(len(self.restaurar(self.ana, confirmar_duplicado=True)["restaurados"]), 1)
        # Dos eliminados iguales: entra el primero que se pide
        self.eliminar(self.ana, igual)
        res = self.restaurar(igual, self.ana)
        self.assertEqual(([r["id"] for r in res["restaurados"]], self.motivos(res)),
                         ([igual.pk], [(self.ana.pk, "posible_duplicado")]))

    def test_los_que_no_son_de_aqui(self):
        otra = _invitado(self.ajeno, "Otra")
        otra.eliminar()
        res = self.restaurar(self.ana, otra, 999999, -1, 10 ** 30, 999999)
        self.assertEqual(self.motivos(res), [(self.ana.pk, "no_eliminado"), (otra.pk, "no_encontrado"),
                                             (999999, "no_encontrado"), (-1, "no_encontrado"), (10 ** 30, "no_encontrado")])
        self.assertEqual([f["nombre_completo"] for f in res["no_restaurados"][:2]], ["Ana Ruiz", None])
        self.assertFalse(Invitado.objects.filter(pk=otra.pk).exists())
        for malo in (None, [], "1", ["1"], [True], [1.5], {"a": 1}, list(range(1, 2002))):
            self.assert_error(self.pedir(self.c_admin, "post", self.ruta(RESTAURAR), {"ids": malo}), 400, campo="ids")

    def test_quien_puede(self):
        _usuario_con_rol("sa", "superadmin")
        _usuario_con_rol("cli", "cliente")
        _, auth, secret = auth_service.crear_cliente("publica", "invitacion")
        publica = APIClient()
        token = publica.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
        publica.credentials(HTTP_AUTHORIZATION=f"Bearer {token['access_token']}")
        self.eliminar(self.ana)

        def probar(c, status):
            self.assertEqual(c.get(self.ruta(ELIMINADOS)).status_code, status)
            res = self.pedir(c, "post", self.ruta(RESTAURAR), {"ids": [self.ana.pk]})
            self.assertEqual(res.status_code, status)
            self.assertEqual(Invitado.objects.filter(pk=self.ana.pk).exists(), status == 200)

        c_super, c_cliente = _cliente_http("sa")[0], _cliente_http("cli")[0]
        for c in (self.c_planner, self.c_anfitrion, c_cliente, self.aplicacion(), publica):
            probar(c, 403)
        probar(APIClient(), 401)
        self.assertFalse(self.c_planner.get(f"/api/eventos/{self.evento.pk}/").data["permisos"]["restaurar_invitados"])
        Evento.objects.filter(pk=self.evento.pk).update(planner=None)
        probar(self.c_anfitrion, 403)  # tampoco sin planner
        self.assertFalse(self.c_anfitrion.get(f"/api/eventos/{self.evento.pk}/").data["permisos"]["restaurar_invitados"])
        for c in (self.c_admin, c_super):
            self.assertTrue(c.get(f"/api/eventos/{self.evento.pk}/").data["permisos"]["restaurar_invitados"])
            probar(c, 200)
            self.eliminar(self.ana)

    def test_evento_eliminado_o_finalizado(self):
        self.eliminar(self.ana)
        eventos_service.eliminar(self.admin, self.evento)
        for res in (self.c_admin.get(self.ruta(ELIMINADOS)),
                    self.pedir(self.c_admin, "post", self.ruta(RESTAURAR), {"ids": [self.ana.pk]})):
            self.assert_error(res, 404, "evento_no_encontrado")
        self.pedir(self.c_admin, "post", f"/api/eventos/{self.evento.pk}/restaurar/")
        Evento.objects.filter(pk=self.evento.pk).update(estado="finalizado")
        self.assertEqual(len(self.restaurar(self.ana)["restaurados"]), 1)
        self.assert_error(self.c_admin.get(ELIMINADOS), 400, "evento_requerido")

    def test_su_enlace_vuelve_y_lo_de_antes_no_sirve(self):
        ruta = f"/api/invitacion/{self.ana.token}/"
        codigo = CodigoVerificacion.objects.create(invitado=self.ana, canal="correo", hash="x",
                                                   expira=timezone.now() + timedelta(minutes=5))
        ahora = timezone.now().timestamp()
        permiso = signing.TimestampSigner(salt=invitacion_service.SALT_PERMISO).sign_object(
            {"i": self.ana.pk, "c": "correo", "t": self.ana.token, "e": int(ahora) + 600, "n": "a", "o": ahora})
        self.assertEqual(invitacion_service.validar_permiso(permiso, self.ana.token)[0], self.ana)
        self.assertEqual(self.c_admin.get(ruta).status_code, 200)
        self.eliminar(self.ana)
        self.assertEqual(self.c_admin.get(ruta).status_code, 404)
        self.restaurar(self.ana)
        self.assertEqual(self.c_admin.get(ruta).status_code, 200)
        codigo.refresh_from_db()
        self.assertTrue(codigo.usado)
        with self.assertRaises(invitacion_service.InvitacionError) as e:
            invitacion_service.validar_permiso(permiso, self.ana.token)
        self.assertEqual(e.exception.data["motivo"], "permiso_vencido")


class AvisosYLotesTests(BaseRoles):
    """Lo que ya se le envió y lo que tenía a medias cuando lo eliminaron."""

    def setUp(self):
        super().setUp()
        self.evento = _evento("e", planner=self.planner, anfitrion=self.anfitrion)
        self.ana, self.beto = (_invitado(self.evento, n, telefono=f"+5198765432{i}", respondido_en=timezone.now())
                               for i, n in enumerate(("Ana", "Beto")))

    eliminar, restaurar, ruta, lista = (vars(EliminadosTests)[m] for m in ("eliminar", "restaurar", "ruta", "lista"))

    def avisos(self):
        return {f["id"]: f["aviso_cancelacion"] for f in self.lista()}

    def a_medias(self, *invitados):
        """Elimina con aviso sin que salga ninguno. El id del lote."""
        with patch.object(lotes_service, "SEGUNDOS_POR_TANDA", -1):
            return self.eliminar(*invitados, avisar=True)["aviso"]["lote"]

    def test_sabe_si_se_le_aviso(self):
        with patch(AVISO, side_effect=[{"success": True}, {"success": False, "dudoso": True}]):
            self.eliminar(self.ana, self.beto, avisar=True)
        self.assertEqual(self.avisos(), {self.ana.pk: "enviado", self.beto.pk: "dudoso"})
        with patch(AVISO) as correo:
            res = self.restaurar(self.ana, self.beto)
        correo.assert_not_called()  # restaurar no escribe a nadie
        self.assertEqual([r["aviso_cancelacion"] for r in res["restaurados"]], ["enviado", "dudoso"])
        self.eliminar(self.ana, self.beto)  # sin avisar: siguen creyendo que se canceló
        self.assertEqual(self.avisos(), {self.ana.pk: "enviado", self.beto.pk: "dudoso"})
        Envio.objects.create(invitado=self.ana, canal="correo", estado="enviado")  # se le volvió a invitar
        InvitacionManual.objects.create(invitado=self.beto)
        self.assertEqual(self.avisos(), {self.ana.pk: None, self.beto.pk: None})

    def test_si_fallo_o_no_se_pidio_no_cuenta(self):
        with patch(AVISO, return_value={"success": False, "error": "rebotó", "code": "422"}):
            self.eliminar(self.ana, avisar=True)
        self.eliminar(self.beto)
        self.assertEqual(self.avisos(), {self.ana.pk: None, self.beto.pk: None})

    def test_el_aviso_que_esperaba_ya_no_sale(self):
        lote = self.a_medias(self.ana, self.beto)
        self.assertEqual(self.avisos(), {self.ana.pk: "pendiente", self.beto.pk: "pendiente"})
        fila, = self.restaurar(self.ana)["restaurados"]
        self.assertEqual((fila["aviso_cancelacion"], fila["envios_pendientes"]), (None, []))
        self.eliminar(self.ana)  # otra vez, ahora sin avisar: el lote viejo no lo recoge
        self.assertEqual(self.avisos(), {self.ana.pk: None, self.beto.pk: "pendiente"})
        with patch(AVISO, return_value={"success": True}) as correo:
            res = self.pedir(self.c_admin, "post", f"/api/envios/lotes/{lote}/continuar/").data
        self.assertEqual((res["terminado"], correo.call_count, correo.call_args.args[0]), (True, 1, "beto@correo.com"))

    def test_repetir_la_eliminacion_con_aviso_avisa(self):
        """El lote anterior seguía abierto con los mismos ids: no se retoma, que ya no incluye al restaurado."""
        viejo = self.a_medias(self.ana)
        self.restaurar(self.ana)
        with patch(AVISO, return_value={"success": True}) as correo:
            aviso = self.eliminar(self.ana, avisar=True)["aviso"]
        self.assertNotEqual(aviso["lote"], viejo)
        self.assertEqual((aviso["retomado"], correo.call_count), (False, 1))

    def test_restaurado_en_mitad_de_la_tanda(self):
        """La tanda ya había leído su lista: al reservarlo ve que lo restauraron."""
        lote = LoteEnvio.objects.get(pk=self.a_medias(self.ana, self.beto))

        def enviar(correo, *args, **kwargs):
            eliminados_service.restaurar(self.admin, self.evento, [self.beto.pk])
            return {"success": True}
        with patch(AVISO, side_effect=enviar) as correo:
            lotes_service.enviar_tanda(lote)
        self.assertEqual(correo.call_count, 1)
        self.assertEqual(list(MensajeLote.objects.values_list("invitado", flat=True)), [self.ana.pk])

    def test_envios_a_medias_que_lo_incluyen(self):
        ids = [self.ana.pk, self.beto.pk]
        abrir = {"evento": self.evento, "pedido": {"invitado_ids": ids, "omitir_enviados": True}}
        lote, _ = lotes_service.abrir(tipo="avisar_datos", **abrir)
        invitacion, _ = lotes_service.abrir(self.evento, "invitacion",
                                            lotes_service.TIPOS["invitacion"].pedido({"invitado_ids": ids}))
        MensajeLote.objects.create(lote=lote, invitado=self.beto, estado="enviado")
        self.eliminar(self.ana, self.beto)
        self.assertEqual(lotes_service.pendientes(lote), set())
        self.assertEqual([r["envios_pendientes"] for r in self.restaurar(self.ana, self.beto)["restaurados"]],
                         [["avisar_datos", "invitacion"], ["invitacion"]])
        self.assertEqual((lotes_service.pendientes(lote), lotes_service.pendientes(invitacion)), ({self.ana.pk}, set(ids)))
        self.eliminar(self.ana)
        LoteEnvio.objects.update(estado="completado")  # uno terminado no se reabre
        self.assertEqual(self.restaurar(self.ana)["restaurados"][0]["envios_pendientes"], [])


def _escrituras_tardias(prueba, invitado, evento):
    """Las que guardaban la fila entera sin bloquearla: `(cómo se llama, qué recibe si lo eliminaron a la vez)`."""
    base = f"/api/invitados/{invitado.pk}/"
    completar = {"modo": "completar", "filas": [{"nombres": invitado.nombres, "ap_paterno": "Ruiz", "dni": "12345678",
                                                 "correo": invitado.correo, "telefono": invitado.telefono}]}
    return {
        "editar": (lambda: prueba.c.patch(base, {"notas_internas": "tarde"}, format="json"), 404),
        "editar_edad": (lambda: prueba.c.patch(base, {"edad": 41}, format="json"), 404),
        "simular": (lambda: prueba.c.post(f"{base}simular-respuesta/", {"texto": "confirmo"}, format="json"), 404),
        "completar": (lambda: prueba.c.post(f"/api/invitados/importar/?evento={evento.pk}", completar, format="json"), 200),
    }


# Las que ya bloqueaban la fila y daban 500: `(método, ruta, cuerpo)`. `{r}`: una respuesta suya
INSCRIPCION = {"edad": 25, "consentimiento": "on", "dni": "12345678"}
BLOQUEAN = {
    "cancelar": ("post", "cancelar/", {}),
    "reactivar": ("post", "reactivar/", {}),
    "limpiar": ("post", "limpiar-respuesta/", {}),
    "revertir": ("post", "revertir-respuesta/", {}),
    "restaurar_respuesta": ("post", "respuestas/{r}/restaurar/", {}),
    "inscribir": ("post", "inscribir/", INSCRIPCION),
    "acompanantes": ("put", "acompanantes/", {"acompanantes": [{"nombres": "Luz", "apellidos": "Paz"}]}),
    "publica_si": ("post", "/api/respuestas/", {"asistencia": "si", **INSCRIPCION}),
    "publica_no": ("post", "/api/respuestas/", {"asistencia": "no"}),
    "publica_datos": ("post", "/api/invitacion/{t}/datos/", {"dni": "12345678"}),
}


class _SigueEliminado:
    """Editar a un invitado mientras otro lo elimina no lo devuelve a la lista ni a su mesa."""

    def preparar(self):
        cache.clear()
        self.admin = _usuario_con_rol("admin", "administrador")
        self.c = _cliente_http("admin")[0]
        self.evento = _evento("e")
        self.mesa = Mesa.objects.create(evento=self.evento, numero=1)

    def nuevo(self, clave):
        inv = _invitado(self.evento, f"Ana{clave}", telefono="+51987654321", mesa=self.mesa)
        con_inscripcion(inv)
        return inv

    def accion(self, clave, inv):
        """La llamada de `BLOQUEAN`; las públicas, con el permiso que da el código."""
        metodo, ruta, cuerpo = BLOQUEAN[clave]
        if not ruta.startswith("/"):
            url = f"/api/invitados/{inv.pk}/" + ruta.format(r=inv.respuestas.get().pk)
            self.c.raise_request_exception = False
            return lambda: getattr(self.c, metodo)(url, cuerpo, format="json")
        ahora = timezone.now().timestamp()
        permiso = signing.TimestampSigner(salt=invitacion_service.SALT_PERMISO).sign_object(
            {"i": inv.pk, "c": "correo", "t": inv.token, "e": int(ahora) + 600, "n": f"permiso-{inv.pk}", "o": ahora})
        return lambda: APIClient(raise_request_exception=False).post(
            ruta.format(t=inv.token), {**cuerpo, "codigo": inv.token}, format="json", HTTP_AUTHORIZATION=f"Bearer {permiso}")

    def como_eliminado(self, clave, inv, res, repetir):
        """404 con el cuerpo que da cualquier eliminado, sin escribir nada (ni gastar el permiso)."""
        self.assertEqual(res.status_code, 404, (clave, getattr(res, "data", None)))
        ahora = Invitado.todos.get(pk=inv.pk)
        self.assertEqual((ahora.estado, ahora.documento, ahora.respuestas.count(), ahora.pases.count(),
                          ahora.respuesta_vigente.edad), ("pendiente", "", 1, 0, 30), clave)
        inv.eliminar(usuario=self.admin)
        despues = repetir()
        self.assertEqual((despues.status_code, despues.data), (404, res.data), clave)

    def comprobar(self, clave, inv, res, esperado):
        self.assertEqual(res.status_code, esperado, (clave, getattr(res, "data", None)))
        if clave == "completar":
            self.assertEqual((res.data["completados"], len(res.data["omitidos"])), ([], 1), res.data)
        ahora = Invitado.todos.get(pk=inv.pk)
        self.assertEqual((ahora.registro_activo, ahora.mesa_id, ahora.mesa_al_eliminar, ahora.eliminado_por_id,
                          ahora.notas_internas, ahora.documento, ahora.mensajes_chat.count()),
                         (False, None, 1, self.admin.pk, "", "", 0), clave)
        self.assertIsNotNone(ahora.eliminado_en)


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False, CHAT_ACTIVO=True)
class EdicionTardiaTests(_SigueEliminado, TestCase):
    """
    Sin hilos: lo eliminan justo antes de que la escritura bloquee la fila. Aquí la eliminación va en la misma
    transacción, así que un 404 también la deshace: el estado final lo comprueba `CarrerasDeEdicionTests`.
    """

    def test_no_lo_devuelve(self):
        self.preparar()
        original = QuerySet.select_for_update
        for clave in ("editar", "editar_edad", "simular", "completar"):
            inv = self.nuevo(clave)
            accion, esperado = _escrituras_tardias(self, inv, self.evento)[clave]
            pendiente = [inv]

            def bloquear(qs, *a, **k):
                if pendiente:
                    pendiente.pop().eliminar(usuario=self.admin)
                return original(qs, *a, **k)
            with self.subTest(clave), patch.object(QuerySet, "select_for_update", bloquear):
                res = accion()
                self.assertEqual(pendiente, [], "No bloqueó la fila")
                if esperado == 200:
                    self.comprobar(clave, inv, res, esperado)
                    continue
                ahora = Invitado.todos.get(pk=inv.pk)
                self.assertEqual((res.status_code, ahora.notas_internas, ahora.respuesta_vigente.edad, ahora.estado,
                                  ahora.mensajes_chat.count()), (404, "", 30, "pendiente", 0))

    def test_las_demas_tambien_dan_404(self):
        self.preparar()
        original = QuerySet.select_for_update
        for clave in BLOQUEAN:
            inv = self.nuevo(clave)
            accion, pendiente = self.accion(clave, inv), [inv]

            def bloquear(qs, *a, **k):
                if pendiente:
                    pendiente.pop().eliminar(usuario=self.admin)
                return original(qs, *a, **k)
            with self.subTest(clave):
                with patch.object(QuerySet, "select_for_update", bloquear):
                    res = accion()
                self.assertEqual(pendiente, [], "No bloqueó la fila")
                self.como_eliminado(clave, inv, res, accion)


@skipUnless(connection.vendor == "postgresql", "SQLite no bloquea filas: la simultaneidad real solo se prueba en PostgreSQL")
@override_settings(API_REQUIERE_TOKEN=True)
class CarrerasEliminadosTests(TransactionTestCase):
    RONDAS = 10

    def setUp(self):
        cache.clear()
        self.admin = _usuario_con_rol("admin", "administrador")
        self.c = _cliente_http("admin")[0]
        self.evento = _evento("e")
        self.mesa = Mesa.objects.create(evento=self.evento, numero=1)
        self.ids = [_invitado(self.evento, f"I{n}", telefono="+51987654321").pk for n in range(4)]

    def restaurar(self):
        return self.c.post(f"{RESTAURAR}?evento={self.evento.pk}", {"ids": self.ids}, format="json")

    def coherentes(self):
        """Vigente sin rastro de la eliminación, o eliminado con quién y sin mesa."""
        for i in Invitado.todos.all():
            rastro = (i.eliminado_en is not None, i.eliminado_por_id == self.admin.pk)
            self.assertEqual(rastro, (not i.registro_activo,) * 2)
            self.assertFalse(i.mesa_id and not i.registro_activo)

    def test_dos_restauran_a_la_vez(self):
        for _ in range(self.RONDAS):
            Invitado.objects.eliminar(self.ids, self.admin)
            hilo, respuestas = en_otro_hilo(self.restaurar)
            with transaction.atomic():
                primera = eliminados_service.restaurar(self.admin, self.evento, self.ids)
                hilo.start()
                esperar_bloqueo(hilo)
            hilo.join(30)
            segunda = respuestas[0].data
            self.assertEqual((len(primera["restaurados"]), segunda["restaurados"]), (4, []))
            self.assertEqual({f["motivo"] for f in segunda["no_restaurados"]}, {"no_eliminado"})
            self.coherentes()

    def test_restaurar_mientras_eliminan_el_evento(self):
        Invitado.objects.eliminar(self.ids, self.admin)
        hilo, respuestas = en_otro_hilo(self.restaurar)
        with transaction.atomic():
            eventos_service.eliminar(self.admin, self.evento)
            hilo.start()
            esperar_bloqueo(hilo)
        hilo.join(30)
        self.assertEqual((respuestas[0].status_code, respuestas[0].data["motivo"]), (404, "evento_no_encontrado"))
        self.assertEqual(Invitado.objects.count(), 0)

    def test_restaurar_mientras_otro_elimina(self):
        """Sin orden forzado: ni errores ni interbloqueos, y cada invitado acaba en uno de los dos estados."""
        for ronda in range(self.RONDAS * 3):
            Invitado.todos.update(registro_activo=True, eliminado_en=None, eliminado_por=None, mesa=self.mesa)
            Invitado.objects.eliminar(self.ids[:2], self.admin)
            cuerpo = {"ids": self.ids[::-1], "avisar": ronda % 2 == 1}
            hilos = [en_otro_hilo(f) for f in (self.restaurar, self.restaurar, lambda: self.c.post(
                f"{ELIMINAR}?evento={self.evento.pk}", cuerpo, format="json"))]
            for h, _ in hilos:
                h.start()
            for h, _ in hilos:
                h.join(30)
            self.assertEqual([getattr(r[0], "status_code", r[0]) for _, r in hilos], [200] * 3)
            self.coherentes()


@skipUnless(connection.vendor == "postgresql", "Los bloqueos de fila solo existen en PostgreSQL")
@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False, CHAT_ACTIVO=True)
class CarrerasDeEdicionTests(_SigueEliminado, TransactionTestCase):
    """Con hilos: la eliminación ya está hecha, sin confirmar, cuando llega la escritura; esta espera y no lo devuelve."""

    def test_no_lo_devuelve(self):
        self.preparar()
        for clave in ("editar", "editar_edad", "simular", "completar"):
            for ronda in range(5):
                inv = self.nuevo(f"{clave}{ronda}")
                accion, esperado = _escrituras_tardias(self, inv, self.evento)[clave]
                hilo, respuestas = en_otro_hilo(accion)
                with self.subTest(clave, ronda=ronda):
                    with transaction.atomic():
                        inv.eliminar(usuario=self.admin)
                        hilo.start()
                        esperar_bloqueo(hilo)
                    hilo.join(30)
                    self.comprobar(clave, inv, respuestas[0], esperado)

    def test_las_demas_tambien_dan_404(self):
        self.preparar()
        for clave in BLOQUEAN:
            inv = self.nuevo(clave)
            accion = self.accion(clave, inv)
            hilo, respuestas = en_otro_hilo(accion)
            with self.subTest(clave):
                with transaction.atomic():
                    inv.eliminar(usuario=self.admin)
                    hilo.start()
                    esperar_bloqueo(hilo)
                hilo.join(30)
                self.como_eliminado(clave, inv, respuestas[0], accion)

    def test_sentar_no_cuenta_a_quien_eliminaron(self):
        self.preparar()
        otra = Mesa.objects.create(evento=self.evento, numero=2)
        ana, beto, ya = (self.nuevo(n) for n in "ABC")
        Invitado.objects.filter(pk=ya.pk).update(mesa=otra)
        hilo, respuestas = en_otro_hilo(lambda: self.c.post(
            f"/api/mesas/asignar/?evento={self.evento.pk}",
            {"mesa": otra.pk, "invitado_ids": [ana.pk, beto.pk, ya.pk]}, format="json"))
        with transaction.atomic():
            ana.eliminar(usuario=self.admin)
            hilo.start()
            esperar_bloqueo(hilo)
        hilo.join(30)
        self.assertEqual((respuestas[0].status_code, respuestas[0].data),
                         (200, {"mesa": otra.pk, "asignados": 1, "movidos": 1, "sin_cambio": 1}))
        self.assertEqual(set(otra.invitados.values_list("pk", flat=True)), {beto.pk, ya.pk})
        self.assertIsNone(Invitado.todos.get(pk=ana.pk).mesa_id)


del BaseRoles  # sin esto, el descubrimiento la cargaría también aquí
