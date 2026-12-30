"""Tests de invitar a mano desde el WhatsApp de quien opera el panel, y del chat por WhatsApp apagado (`CHAT_ACTIVO`)."""
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from api.models import Envio, InvitacionManual, MensajeChat
from invitations.tests.test_eventos import _evento, _invitado
from invitations.tests.test_roles import BaseRoles
from security.pruebas import _cliente_http, _usuario_con_rol


@override_settings(INVITACION_BASE_URL="https://www.xvals.net")
class InvitacionManualTests(BaseRoles):
    def setUp(self):
        super().setUp()
        self.evento = _evento("ana", planner=self.planner, anfitrion=self.anfitrion)
        self.inv = _invitado(self.evento, "Luz", telefono="+51987654321")
        self.url = f"/api/invitados/{self.inv.pk}/invitacion-manual/"

    def test_mensaje_listo_para_whatsapp_sin_registrar(self):
        res = self.c_planner.get(self.url)
        self.assertEqual((res.status_code, set(res.data)), (200, {"telefono", "texto", "enlace", "url"}))
        self.assertEqual((res.data["telefono"], res.data["enlace"]),
                         ("51987654321", f"https://www.xvals.net/i/{self.inv.token}"))
        for parte in ("Luz Ruiz", self.evento.nombre_quinceanera, res.data["enlace"]):
            self.assertIn(parte, res.data["texto"])
        url = urlsplit(res.data["url"])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "wa.me", "/51987654321"))
        self.assertEqual(parse_qs(url.query), {"text": [res.data["texto"]]})
        self.assertNotIn("+", url.query)  # wa.me mostraría los espacios como "+"
        self.assertFalse(InvitacionManual.objects.exists())

    def test_registrar_deja_la_marca_y_no_un_envio(self):
        self.assertIsNone(self.c_planner.get(f"/api/invitados/{self.inv.pk}/").data["invitacion_manual"])
        res = self.pedir(self.c_planner, "post", self.url)
        self.assertEqual((res.status_code, res.data["id"], res.data["invitacion_manual"]["total"],
                          res.data["invitacion_manual"]["registrada_por"]), (200, self.inv.pk, 1, "Pía"))
        marca = self.pedir(self.c_anfitrion, "post", self.url).data["invitacion_manual"]
        self.assertEqual((marca["total"], marca["registrada_por"]), (2, "fam"))  # la última
        self.assertIsNotNone(marca["registrada_en"])
        self.assertFalse(Envio.objects.exists())
        self.assertEqual(self.c_planner.get("/api/status/").data["stats"]["envios_realizados"], 0)

    def test_a_quien_no_se_puede_invitar(self):
        casos = (("cancelado", {"estado": "cancelado"}), ("cancelado", {"activa": False}),
                 ("datos_incompletos", {"estado": "confirmado"}), ("sin_telefono", {"telefono": ""}))
        for motivo, campos in casos:
            inv = _invitado(self.evento, "Eva", **{"telefono": "+51987654321", **campos})
            for metodo in ("get", "post"):
                with self.subTest(campos=campos, metodo=metodo):
                    res = self.pedir(self.c_planner, metodo, f"/api/invitados/{inv.pk}/invitacion-manual/")
                    self.assert_error(res, 409, motivo)
                    if motivo == "datos_incompletos":  # le habla a quien opera el panel, no al invitado
                        self.assertEqual((res.data["error"], bool(res.data["datos_faltantes"])), (
                            "Al invitado le faltan datos: no se le puede invitar hasta que estén completos.", True))
        self.assertFalse(InvitacionManual.objects.exists())

    def test_quien_puede(self):
        for rol in ("superadmin", "cliente"):
            _usuario_con_rol(f"u-{rol}", rol)
        casos = ((_cliente_http("u-superadmin")[0], 200), (self.c_admin, 200), (self.c_planner, 200),
                 (self.c_anfitrion, 200), (self.aplicacion(), 200), (_cliente_http("u-cliente")[0], 403),
                 (APIClient(), 401))
        for n, (c, esperado) in enumerate(casos):
            for metodo in ("get", "post"):
                self.assertEqual(self.pedir(c, metodo, self.url).status_code, esperado, (n, metodo))
        self.assertEqual(InvitacionManual.objects.count(), 5)
        self.assertEqual(InvitacionManual.objects.filter(registrada_por=None).count(), 1)  # la aplicación

    def test_ajeno_404(self):
        ajeno = _invitado(self.ajeno, "Iris", telefono="+51987654321")
        for metodo in ("get", "post"):
            res = self.pedir(self.c_planner, metodo, f"/api/invitados/{ajeno.pk}/invitacion-manual/")
            self.assertEqual(res.status_code, 404)

    def test_la_lista_no_consulta_por_marca(self):
        def consultas():
            with CaptureQueriesContext(connection) as q:
                self.assertEqual(self.c_planner.get("/api/invitados/").status_code, 200)
            return sum("invitacion_manual" in c["sql"] for c in q)

        _invitado(self.evento, "Eva")
        for inv in self.evento.invitados.all():
            for usuario in (self.planner, self.anfitrion):
                InvitacionManual.objects.create(invitado=inv, registrada_por=usuario)
        self.assertEqual(consultas(), 1)


class ChatApagadoTests(BaseRoles):
    def setUp(self):
        super().setUp()
        self.evento = _evento("ana", planner=self.planner, anfitrion=self.anfitrion)
        self.inv = _invitado(self.evento, "Luz", telefono="+51987654321")
        self.rutas = (("get", "mensajes"), ("post", "mensajes"), ("post", "simular-respuesta"))

    def permisos(self):
        return (self.c_planner.get("/api/cuenta/").data["chat_activo"],
                self.c_planner.get(f"/api/eventos/{self.evento.pk}/").data["permisos"]["chat"])

    def sugerencias(self, mensaje):
        res = self.c_planner.post("/api/chat/", {"message": mensaje}, format="json")
        self.assertEqual(res.status_code, 200)
        return " ".join([res.data["reply"], *res.data["suggestions"]])

    @override_settings(CHAT_ACTIVO=False)
    def test_apagado(self):
        MensajeChat.objects.create(invitado=self.inv, remitente="invitado", texto="hola")
        with patch("invitations.views.envios.enviar_mensaje_texto_directo", return_value={"success": True}) as envia:
            for metodo, ruta in self.rutas:
                url = f"/api/invitados/{self.inv.pk}/{ruta}/"
                self.assert_error(self.pedir(self.c_planner, metodo, url, {"texto": "hola"}), 409, "chat_desactivado")
                self.assert_error(self.pedir(self.c_anfitrion, metodo, url, {"texto": "hola"}), 403, "sin_permiso")
        envia.assert_not_called()
        self.assertEqual(MensajeChat.objects.count(), 1)  # el historial se conserva y no crece
        self.assertEqual(self.permisos(), (False, False))
        for mensaje in ("", "resumen", "hola", "xyz", "whatsapp"):
            self.assertNotRegex(self.sugerencias(mensaje).lower(), "simular|chat", mensaje)
        self.assertNotIn("Vista previa", self.sugerencias("Simular mensaje"))

    def test_encendido(self):
        with patch("invitations.views.envios.enviar_mensaje_texto_directo", return_value={"success": True}):
            for metodo, ruta in self.rutas:
                res = self.pedir(self.c_planner, metodo, f"/api/invitados/{self.inv.pk}/{ruta}/", {"texto": "hola"})
                self.assertIn(res.status_code, (200, 201))
        self.assertEqual(self.permisos(), (True, True))
        self.assertIn("Simular mensaje de WhatsApp", self.sugerencias("resumen"))
