"""Tests del enlace por quinceaños (`uuid_publico`, `formato_enlace`) y de su borrado lógico (`eventos_service.eliminar` /
`restaurar`)."""
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from api.models import Canal, Envio, Evento, FormatoEnlace, Invitado, Mesa, RespuestaInvitado
from invitations.pruebas import OTP_FIJO
from invitations.services import avisos_service, enlaces, eventos_service, invitacion_service, pedir_datos_service
from invitations.services.invitacion_service import InvitacionError
from invitations.services.mailtrap_service import enviar_invitacion_correo
from invitations.services.waba_service import enviar_mensaje_texto_directo
from invitations.tests.test_eventos import SeparacionDeEventosTests as Rutas
from invitations.tests.test_eventos import _evento, _invitado
from invitations.tests.test_roles import URL, BaseRoles
from messaging.services.correo_transporte import CredencialesMailtrap
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services.usuarios_service import convertir_clientes

DEL_EVENTO, DEL_RECURSO, CUERPO = Rutas.DEL_EVENTO, Rutas.DEL_RECURSO, Rutas.CUERPO
del Rutas  # sin esto, sus tests correrían también aquí


@override_settings(INVITACION_BASE_URL="https://www.xvals.net")
class EnlacePorEventoTests(BaseRoles):
    def setUp(self):
        super().setUp()
        self.viejo = _evento("viejo")
        self.nuevo = Evento.objects.get(pk=self.pedir(self.c_admin, "post", URL, {
            "nombre_quinceanera": "Lía", "uuid_publico": str(uuid4()), "formato_enlace": "token"}).data["id"])
        self.iv, self.inu = _invitado(self.viejo, "Ana"), _invitado(self.nuevo, "Eva")

    def publica(self, inv, evento=None, metodo="get", resto="", cuerpo=None):
        ruta = f"/api/invitacion/{inv.token}/{resto}" + (f"?evento={evento}" if evento is not None else "")
        return self.pedir(self.c_admin, metodo, ruta, cuerpo)

    def test_formato_y_uuid(self):
        """El que ya existía conserva su formato; el creado por la API usa el nuevo. Ninguno se cambia por la API."""
        self.assertEqual((self.viejo.formato_enlace, self.nuevo.formato_enlace), ("token", "uuid"))
        for evento, disponible in ((self.viejo, True), (self.nuevo, False)):
            res = self.pedir(self.c_admin, "patch", f"{URL}{evento.pk}/",
                             {"uuid_publico": str(uuid4()), "formato_enlace": "uuid", "enlace_disponible": True})
            self.assertEqual((res.data["uuid_publico"], res.data["formato_enlace"], res.data["enlace_disponible"]),
                             (str(evento.uuid_publico), evento.formato_enlace, disponible))
        self.assertNotEqual(self.viejo.uuid_publico, self.nuevo.uuid_publico)

    def test_todos_los_enlaces(self):
        base = "https://www.xvals.net"
        for inv, raiz in ((self.iv, f"{base}/i/{self.iv.token}"),
                          (self.inu, f"{base}/{self.nuevo.uuid_publico}/i/{self.inu.token}")):
            self.assertEqual((enlaces.enlace_invitacion(inv), enlaces.enlace_confirmar(inv),
                              enlaces.enlace_completar_datos(inv)), (raiz, f"{raiz}/confirmar", f"{raiz}/datos"))
            self.assertEqual(self.c_admin.get(f"/api/invitados/{inv.pk}/").data["enlace_invitacion"], raiz)
            self.assertEqual(self.c_admin.get(f"/api/invitados/?evento={inv.evento_id}").data[0]["enlace_invitacion"], raiz)
            self.assertEqual(avisos_service.resumen_aviso(inv)["enlace"], f"{raiz}/confirmar")
            self.assertIn(raiz, pedir_datos_service.contenido_correo(inv, [])["html"])
        res = self.pedir(self.c_admin, "post", f"/api/chat/?evento={self.nuevo.pk}", {"message": "plantilla"})
        self.assertIn(f"{base}/{self.nuevo.uuid_publico}/i/[token]", str(res.data))

    def test_la_lista_no_consulta_el_evento_por_fila(self):
        def consultas():
            with CaptureQueriesContext(connection) as c:
                self.c_admin.get(f"/api/invitados/?evento={self.nuevo.pk}")
            return sum('FROM "evento"' in q["sql"] for q in c)
        antes = consultas()
        for n in range(4):
            _invitado(self.nuevo, f"Inv{n}")
        self.assertEqual(consultas(), antes)

    def test_la_llamada_publica_dice_de_que_evento_es(self):
        uv, un = self.viejo.uuid_publico, self.nuevo.uuid_publico
        inexistente = self.pedir(self.c_admin, "get", "/api/invitacion/no-existe/")
        self.assertEqual(inexistente.status_code, 404)
        for inv, evento, abre in ((self.iv, None, True), (self.iv, uv, True), (self.iv, un, False), (self.iv, "x", False),
                                  (self.iv, "", False), (self.inu, un, True), (self.inu, str(un).upper(), True),
                                  (self.inu, None, False), (self.inu, uv, False), (self.inu, "", False)):
            for metodo, resto in (("get", ""), ("post", "otp/"), ("post", "otp/verificar/"), ("get", "permiso/"),
                                  ("post", "datos/")):
                cache.clear()  # el límite por IP
                res = self.publica(inv, evento, metodo, resto)
                caso = (inv.nombres, evento, resto)
                if abre:
                    self.assertNotEqual(res.status_code, 404, caso)
                else:
                    self.assertEqual((res.status_code, res.data), (404, inexistente.data), caso)

    def test_responder_en_un_evento_con_uuid(self):
        """De punta a punta: `POST /api/respuestas/` no lleva el UUID, su permiso ya es del invitado."""
        un = self.nuevo.uuid_publico
        with patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True}) as correo, \
                patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO)):
            self.assertEqual(self.publica(self.inu, un, "post", "otp/", {"canal": "correo"}).status_code, 200)
            permiso = self.publica(self.inu, un, "post", "otp/verificar/", {"canal": "correo", "otp": OTP_FIJO}).data
            clave = next(v for v in permiso.values() if isinstance(v, str) and ":" in v and len(v) > 60)
            c = APIClient()
            c.credentials(HTTP_AUTHORIZATION=f"Bearer {clave}")
            res = c.post("/api/respuestas/", {"codigo": self.inu.token, "asistencia": "no"}, format="json")
            self.assertEqual(res.status_code, 201, res.data)
            self.assertIn(enlaces.enlace_confirmar(self.inu), correo.call_args.kwargs["html"])


class BorradoLogicoTests(BaseRoles):
    def setUp(self):
        super().setUp()
        self.evento = _evento("e", planner=self.planner, anfitrion=self.anfitrion)
        self.inv = _invitado(self.evento, "Ana")
        self.mesa = Mesa.objects.create(evento=self.evento, numero=1)
        self.ruta = f"{URL}{self.evento.pk}/"

    def eliminar(self, c=None, evento=None):
        res = (c or self.c_planner).delete(f"{URL}{(evento or self.evento).pk}/")
        self.assertEqual(res.status_code, 204)

    def restaurar(self, cuerpo=None, c=None, evento=None):
        return self.pedir(c or self.c_admin, "post", f"{URL}{(evento or self.evento).pk}/restaurar/", cuerpo)

    def test_no_borra_nada(self):
        antes = Invitado.todos.filter(pk=self.inv.pk).values().get()
        self.eliminar()
        self.assertEqual(Invitado.todos.filter(pk=self.inv.pk).values().get(), antes)
        self.assertTrue(Mesa.objects.filter(pk=self.mesa.pk).exists())
        e = Evento.todos.get(pk=self.evento.pk)
        self.assertEqual((e.eliminado_por, e.planner, e.anfitrion, e.anfitrion_al_eliminar, e.uuid_publico),
                         (self.planner, self.planner, None, self.anfitrion, self.evento.uuid_publico))
        self.assertEqual(self.c_planner.delete(self.ruta).status_code, 404)  # ya no existe para nadie

    def test_no_existe_para_nadie(self):
        lote = self.evento.lotes.create(tipo="invitacion", estado="en_curso", parametros={"invitado_ids": []})
        _usuario_con_rol("sa", "superadmin")
        self.eliminar()
        for c in (self.c_planner, self.c_anfitrion, self.c_admin, _cliente_http("sa")[0], self.aplicacion()):
            self.assertNotIn(self.evento.pk, [e["id"] for e in c.get(URL).data])
            self.assert_error(c.get(self.ruta), 404, "evento_no_encontrado")
            self.assert_error(self.pedir(c, "patch", self.ruta, {"nombre_quinceanera": "X"}), 404, "evento_no_encontrado")
        for metodo, ruta in DEL_EVENTO:
            res = self.pedir(self.c_admin, metodo, f"{ruta}?evento={self.evento.pk}", {**CUERPO, "ids": [self.inv.pk], "invitado_ids": [self.inv.pk], "mesa": None})
            self.assertEqual((res.status_code, res.data.get("motivo")), (404, "evento_no_encontrado"), ruta)
        for metodo, ruta in DEL_RECURSO:
            ruta = ruta.format(i=self.inv.pk, t=self.inv.token, m=self.mesa.pk, l=lote.pk)
            self.assertEqual(self.pedir(self.c_admin, metodo, ruta, CUERPO).status_code, 404, (metodo, ruta))

    def test_el_cliente_anterior_no_pasa_a_ver_otro(self):
        Evento.todos.all().delete()
        suyo, _ = _evento("suyo"), _evento("otro")
        _usuario_con_rol("cli", "cliente")
        c = _cliente_http("cli")[0]
        self.assertEqual([e["id"] for e in c.get(URL).data], [suyo.pk])
        self.eliminar(self.c_admin, suyo)
        self.assertEqual(c.get(URL).data, [])
        self.assertFalse(convertir_clientes(True)["convertido"])

    @override_settings(EVENTOS_POR_PLANNER=1)
    def test_libera_cupo_y_anfitrion(self):
        self.assertEqual(self.c_planner.get("/api/cuenta/").data["eventos"]["motivo"], "limite_eventos")
        self.eliminar()
        self.assertEqual(self.c_planner.get("/api/cuenta/").data["eventos"],
                         {"puede_crear": True, "motivo": None, "total": 0, "limite": 1})
        for c in (self.c_planner, self.c_anfitrion):
            self.assertEqual(self.pedir(c, "post", URL, {"nombre_quinceanera": "Otro"}).status_code, 201)
        # Ya no le cabe a ninguno de los dos
        self.assert_error(self.restaurar(), 409, "limite_eventos")
        self.assert_error(self.restaurar({"planner_id": None}), 409, "anfitrion_con_evento")
        self.assertIsNotNone(Evento.todos.get(pk=self.evento.pk).eliminado_en)
        res = self.restaurar({"planner_id": None, "anfitrion_id": None})
        self.assertEqual((res.status_code, res.data["planner"], res.data["anfitrion"]), (200, None, None))

    def test_restaurar_lo_deja_como_estaba(self):
        antes = self.c_planner.get(self.ruta).data
        self.eliminar()
        res = self.restaurar()
        self.assertEqual(res.status_code, 200, res.data)
        despues = self.c_planner.get(self.ruta).data
        self.assertEqual({**despues, "actualizado_en": None}, {**antes, "actualizado_en": None})
        self.assertEqual(self.c_anfitrion.get(URL).data[0]["id"], self.evento.pk)
        self.assertEqual(self.c_admin.get(f"{URL}eliminados/").data, [])
        self.assert_error(self.restaurar(), 404, "evento_no_encontrado")

    def test_restaurar_con_otras_personas(self):
        otro = _usuario_con_rol("p2", "planner")
        self.eliminar()
        for cuerpo, campo in (({"planner_id": self.anfitrion.pk}, "planner_id"), ({"anfitrion_id": 999999}, "anfitrion_id"),
                              ({"planner_id": "x"}, "planner_id")):
            self.assert_error(self.restaurar(cuerpo), 400, campo=campo)
        res = self.restaurar({"planner_id": str(otro.pk)})
        self.assertEqual((res.data["planner"]["id"], res.data["anfitrion"]["id"]), (str(otro.pk), str(self.anfitrion.pk)))

    def test_restaurar_cuando_la_cuenta_ya_no_sirve(self):
        self.eliminar()
        for user, motivo in ((self.planner, "planner_no_disponible"), (self.anfitrion, "anfitrion_no_disponible")):
            type(user).objects.filter(pk=user.pk).update(is_active=False)
            self.assert_error(self.restaurar(), 409, motivo)
            type(user).objects.filter(pk=user.pk).update(is_active=True)
        self.assertEqual(self.restaurar().status_code, 200)

    def test_quien_los_ve_y_restaura(self):
        self.eliminar()
        _usuario_con_rol("sa", "superadmin")
        _usuario_con_rol("cli", "cliente")
        fila = self.c_admin.get(f"{URL}eliminados/").data[0]
        self.assertEqual(set(fila), {"id", "uuid_publico", "referencia", "nombre_quinceanera", "fecha", "estado", "total_invitados",
                                     "planner", "anfitrion", "eliminado_en", "eliminado_por"})
        self.assertEqual((fila["total_invitados"], fila["planner"]["id"], fila["anfitrion"]["id"], fila["eliminado_por"]["id"]),
                         (1, str(self.planner.pk), str(self.anfitrion.pk), str(self.planner.pk)))
        for c, puede in ((self.c_planner, False), (self.c_anfitrion, False), (_cliente_http("cli")[0], False),
                         (self.aplicacion(), False), (self.c_admin, True), (_cliente_http("sa")[0], True)):
            self.assertEqual(c.get(f"{URL}eliminados/").status_code, 200 if puede else 403)
            if not puede:
                self.assertEqual(self.restaurar(c=c).status_code, 403)
        self.assertEqual(APIClient().get(f"{URL}eliminados/").status_code, 401)
        self.assertEqual((self.c_admin.get("/api/cuenta/").data["puede_restaurar_eventos"],
                          self.c_planner.get("/api/cuenta/").data["puede_restaurar_eventos"]), (True, False))
        self.assertEqual(self.restaurar(c=_cliente_http("sa")[0]).status_code, 200)

    def test_anfitrion_con_planner_no_elimina_y_una_aplicacion_queda_sin_nombre(self):
        self.assert_error(self.c_anfitrion.delete(self.ruta), 403, "evento_con_planner")
        self.eliminar(self.aplicacion())
        self.assertIsNone(self.c_admin.get(f"{URL}eliminados/").data[0]["eliminado_por"])

    def test_la_lista_no_consulta_por_fila(self):
        for n in range(3):
            self.eliminar(self.c_admin, _evento(f"x{n}", planner=self.planner))
        with self.assertNumQueries(1):
            [(e.planner, e.anfitrion_al_eliminar, e.eliminado_por) for e in eventos_service.listar_eliminados()]

    def test_enlaces_de_sus_invitados(self):
        ruta = f"/api/invitacion/{self.inv.token}/"
        self.assertEqual(self.c_admin.get(ruta).status_code, 200)
        self.eliminar()
        res = self.c_admin.get(ruta)
        self.assertEqual((res.status_code, res.data), (404, {"error": "La invitación no existe o fue anulada."}))
        self.assertNotIn("contacto", self.c_admin.get(f"{ruta}permiso/").data)
        # Con el permiso validado justo antes de que lo eliminaran
        for accion in (lambda: invitacion_service.registrar_respuesta_publica(self.inv, {"asistencia": "no"}, "correo"),
                       lambda: invitacion_service.completar_datos(self.inv, {"nombres": "Eva"})):
            with self.assertRaises(InvitacionError) as e:
                accion()
            self.assertEqual(e.exception.status, 404)
        self.assertEqual(RespuestaInvitado.objects.count(), 0)
        self.restaurar()
        self.assertEqual(self.c_admin.get(ruta).status_code, 200)

    @override_settings(CATERING_CORREO="catering@prueba.invalid")
    def test_nada_sale_de_un_evento_eliminado(self):
        """Lo que ya estaba en curso: cada mensaje lo comprueba antes de salir (los tests cortan cualquier HTTP real)."""
        inv = Invitado.objects.select_related("evento").get(pk=self.inv.pk)
        respuesta = RespuestaInvitado.objects.create(invitado=inv, asistencia="si", edad=30, alergias="maní",
                                                     verificado_por="correo")
        self.eliminar()
        for envia in (enviar_invitacion_correo, lambda i: enviar_mensaje_texto_directo(i, "hola"),
                      lambda i: invitacion_service._enviar_codigo(i, Canal.CORREO, "123456"),
                      lambda i: invitacion_service._enviar_codigo(i, Canal.WHATSAPP, "123456")):
            self.assertEqual(envia(inv)["code"], "EVENTO_ELIMINADO")
        with patch("invitations.services.invitacion_service.enviar_correo_simple") as correo:
            invitacion_service.avisar_al_catering(inv, respuesta)
            self.assertFalse(invitacion_service.confirmar_al_invitado(inv, respuesta)["enviada"])
        correo.assert_not_called()
        aviso = avisos_service.avisar_cancelacion(inv)
        self.assertEqual((aviso["enviados_exitosos"], aviso["detalles"][0]["resultado"]["code"]), (0, "EVENTO_ELIMINADO"))
        self.assertEqual((Envio.objects.count(), inv.mensajes_chat.count()), (0, 0))

    def test_un_lote_en_curso_se_corta(self):
        _invitado(self.evento, "Eva")
        enviados = []

        def envia(cred, payload, espera):
            enviados.append(payload)
            Evento.objects.filter(pk=self.evento.pk).update(eliminado_en="2026-12-29T00:00:00Z")
            return {"success": True, "message_id": "m"}

        with patch("invitations.services.mailtrap_service.obtener_credenciales") as cred, \
                patch("invitations.services.mailtrap_service._post_mailtrap", side_effect=envia):
            # Nunca un MagicMock suelto: al llegar al JSON se expande sin fin
            cred.return_value = CredencialesMailtrap("t", "a@b.co", "X", False, "", "env")
            res = self.pedir(self.c_admin, "post", f"/api/invitados/enviar-masivo-correo/?evento={self.evento.pk}")
        self.assertEqual((len(enviados), res.data["enviados_exitosos"], res.data["fallidos"]), (1, 1, 0))
        self.assertEqual((res.data["detenido"]["motivo"], res.data["terminado"], res.data["pendientes"]),
                         ("evento_eliminado", False, 1))

    def test_formato_por_defecto(self):
        self.assertEqual(self.evento.formato_enlace, FormatoEnlace.TOKEN)
