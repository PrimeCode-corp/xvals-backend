"""Tests de la búsqueda de soporte por referencia (`soporte_service`)."""
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle

from api.models import BusquedaSoporte, ConfiguracionPanel, Evento, Invitado
from invitations.tests.test_eventos import _evento, _invitado
from invitations.tests.test_roles import BaseRoles
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service

RUTA = "/api/soporte/buscar-referencia/"


class BuscarReferenciaTests(BaseRoles):
    def setUp(self):
        super().setUp()
        self.evento = _evento("mio", planner=self.planner, anfitrion=self.anfitrion, fecha="2027-05-08")
        self.ana = _invitado(self.evento, "Ana", telefono="+51987654321", documento="12345678")
        Evento.todos.filter(pk=self.evento.pk).update(referencia="KX7M")
        Invitado.todos.filter(pk=self.ana.pk).update(referencia="4F2K")
        # El mismo código de invitado en otro quinceaños: no se confunden
        Evento.todos.filter(pk=self.ajeno.pk).update(referencia="9XYZ")
        self.otra = _invitado(self.ajeno, "Otra")
        Invitado.todos.filter(pk=self.otra.pk).update(referencia="4F2K")

    def buscar(self, referencia, c=None):
        return self.pedir(c or self.c_admin, "post", RUTA, {"referencia": referencia})

    def registro(self):
        return list(BusquedaSoporte.objects.order_by("pk").values_list("usuario", "referencia", "encontrada"))

    def test_encuentra_con_la_respuesta_minima(self):
        """Igualdad completa: una clave nueva (token, enlace, correo…) hace fallar este test."""
        res = self.buscar("KX7M-4F2K")
        self.assertEqual((res.status_code, res.json()), (200, {
            "referencia": "KX7M-4F2K",
            "evento": {"id": self.evento.pk, "referencia": "KX7M", "nombre_quinceanera": "Mio", "fecha": "2027-05-08",
                       "eliminado": False},
            "invitado": {"id": self.ana.pk, "referencia": "4F2K", "nombre_completo": "Ana Ruiz", "eliminado": False,
                         "anonimizado": False}}))
        self.assertEqual(self.buscar("9XYZ-4F2K").json()["invitado"]["id"], self.otra.pk)
        superadmin = _cliente_http(_usuario_con_rol("sa", "superadmin").username)[0]
        self.assertEqual(self.buscar("KX7M-4F2K", superadmin).status_code, 200)

    def test_normaliza(self):
        for texto in ("kx7m-4f2k", "  KX7M - 4F2K ", "KX7M\u20134F2K", "KX7M\u22124f2k", "KX7M 4F2K", "kx7m4f2k"):
            res = self.buscar(texto)
            self.assertEqual((res.status_code, res.data.get("referencia")), (200, "KX7M-4F2K"), texto)

    def test_solo_la_del_quinceanos(self):
        res = self.buscar("kx7m")
        self.assertEqual((res.status_code, res.data["evento"]["id"], res.data["invitado"]), (200, self.evento.pk, None))
        self.assertEqual(self.registro(), [(self.admin.pk, "KX7M", True)])

    def test_sin_la_forma_de_una_referencia_400(self):
        """Ni por partes ni con comodines. No se busca, así que no queda registro."""
        for texto in ("", "KX7", "KX7M-4F2", "KX7M-", "-4F2K", "KX7M--4F2K", "KX7M-4F2K-9XYZ", "KX7M-4F0K", "%%%%", "____",
                      self.ana.token, "Ana", None, ["KX7M"], {"a": 1}, "K" * 500):
            self.assert_error(self.buscar(texto), 400, campo="referencia")
        self.assert_error(self.pedir(self.c_admin, "post", RUTA), 400, campo="referencia")
        self.assertEqual(self.pedir(self.c_admin, "post", RUTA, ["KX7M"]).status_code, 400)
        self.assertEqual(self.registro(), [])

    def test_lo_que_no_existe_responde_siempre_igual(self):
        """No dice si al menos el quinceaños existe; y queda registrado."""
        respuestas = [self.buscar(r) for r in ("KX7M-BBBB", "BBBB-4F2K", "BBBB")]
        for res in respuestas:
            self.assert_error(res, 404, "referencia_no_encontrada")
            self.assertEqual(res.content, respuestas[0].content)
        self.assertEqual(self.registro(), [(self.admin.pk, r, False) for r in ("KX7M-BBBB", "BBBB-4F2K", "BBBB")])

    def test_registra_quien_busco(self):
        antes = timezone.now()
        self.buscar("kx7m 4f2k")
        self.assertEqual(self.registro(), [(self.admin.pk, "KX7M-4F2K", True)])
        self.assertGreaterEqual(BusquedaSoporte.objects.get().creado_en, antes)

    def test_sin_registro_no_hay_respuesta(self):
        with patch.object(BusquedaSoporte.objects, "create", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.buscar("KX7M-4F2K")

    def test_eliminados_marcados(self):
        self.ana.eliminar()
        res = self.buscar("KX7M-4F2K").data
        self.assertEqual((res["evento"]["eliminado"], res["invitado"]["eliminado"]), (False, True))
        Evento.todos.filter(pk=self.evento.pk).update(eliminado_en=timezone.now())
        self.assertTrue(self.buscar("KX7M-4F2K").data["evento"]["eliminado"])
        self.assertTrue(self.buscar("KX7M").data["evento"]["eliminado"])

    def test_anonimizado_sin_su_nombre(self):
        """Aunque la fila conserve un nombre, no sale."""
        Invitado.todos.filter(pk=self.ana.pk).update(anonimizado_en=timezone.now())
        res = self.buscar("KX7M-4F2K")
        self.assertEqual((res.data["invitado"]["nombre_completo"], res.data["invitado"]["anonimizado"]),
                         ("Invitado anonimizado", True))
        self.assertNotIn("Ruiz", res.content.decode())

    def test_respeta_el_apellido_inactivo(self):
        Invitado.todos.filter(pk=self.ana.pk).update(ap_materno="Soto")
        self.assertEqual(self.buscar("KX7M-4F2K").data["invitado"]["nombre_completo"], "Ana Ruiz Soto")
        ConfiguracionPanel.objects.update_or_create(evento=self.evento, defaults={"ap_materno_activo": False})
        self.assertEqual(self.buscar("KX7M-4F2K").data["invitado"]["nombre_completo"], "Ana Ruiz")

    def test_solo_el_equipo_con_su_usuario(self):
        """Ni el planner ni el anfitrión de ese quinceaños, ni una aplicación, ni la credencial de una tarjeta."""
        _usuario_con_rol("cli", "cliente")
        for c in (self.c_planner, self.c_anfitrion, _cliente_http("cli")[0]):
            self.assert_error(self.buscar("KX7M-4F2K", c), 403, "sin_permiso")
        _, auth, secret = auth_service.crear_cliente("web", "invitacion")
        web = APIClient()
        token = web.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data["access_token"]
        web.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        for c in (self.aplicacion(), web):
            res = self.buscar("KX7M-4F2K", c)
            self.assertEqual((res.status_code, res.data), (403, c.get("/api/usuarios/").data))
        self.assertEqual(self.buscar("KX7M-4F2K", APIClient()).status_code, 401)
        with override_settings(API_REQUIERE_TOKEN=False):
            self.assertEqual(self.buscar("KX7M-4F2K", APIClient()).status_code, 401)
        self.assertEqual(self.registro(), [])

    def test_limite_por_usuario(self):
        """Lo gastan también las que no encuentran nada; no lo comparten dos usuarios de la misma IP."""
        otro = _cliente_http(_usuario_con_rol("admin2", "administrador").username)[0]
        with patch.dict(SimpleRateThrottle.THROTTLE_RATES, {"soporte": "2/hour"}):
            self.assertEqual([self.buscar(r).status_code for r in ("BBBB", "KX7M")], [404, 200])
            with self.assertLogs("invitations.views.soporte", "WARNING") as registro:
                res = self.buscar("KX7M")
            self.assert_error(res, 429, "demasiadas_solicitudes")
            self.assertTrue(0 < res.data["reintentar_en"] <= 3600)
            self.assertEqual(res["Retry-After"], str(res.data["reintentar_en"]))
            self.assertIn(f"usuario {self.admin.pk}", registro.output[0])
            self.assertEqual(self.buscar("KX7M", otro).status_code, 200)
        self.assertEqual(len(self.registro()), 3)
