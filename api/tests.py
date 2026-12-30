"""Tests de integración que cruzan apps: matriz de permisos por rol, acceso de los clientes de la API y
diagnóstico de red. Los de cada dominio están en su app."""
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from rest_framework.test import APIClient

from api.models import Invitado
from common.pruebas import IP_CF, IP_DIRECTA, IP_RAILWAY, IP_VISITANTE
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service
from invitations.pruebas import evento_de_prueba


@override_settings(API_REQUIERE_TOKEN=True)
class ClienteApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.cliente, self.auth, self.secret = auth_service.crear_cliente("invitacion")
        self.inv = Invitado.objects.create(evento=evento_de_prueba(), nombres="Ana", ap_paterno="Ruiz")

    def test_canje_y_secret_hasheado(self):
        from api.models import ClienteApi
        res = self.client.post("/api/auth/token", {"auth_token": self.auth, "secret_token": self.secret}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["token_type"], "Bearer")
        self.assertNotIn(self.secret, str(ClienteApi.objects.values()))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
        self.assertEqual(self.client.get(f"/api/invitacion/{self.inv.token}/").status_code, 200)

    def test_secret_incorrecto_y_revocado(self):
        res = self.client.post("/api/auth/token", {"auth_token": self.auth, "secret_token": "malo"}, format="json")
        self.assertEqual(res.status_code, 401)
        bearer = self.client.post("/api/auth/token", {"auth_token": self.auth, "secret_token": self.secret},
                                  format="json").data["access_token"]
        self.cliente.activo = False
        self.cliente.save()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer}")
        self.assertEqual(self.client.get(f"/api/invitacion/{self.inv.token}/").status_code, 401)

    def test_rutas_abiertas_sin_bearer(self):
        self.assertEqual(self.client.get("/api/salud/").status_code, 200)
        self.assertEqual(self.client.get("/api/status/").status_code, 401)


@override_settings(API_REQUIERE_TOKEN=True)
class AccesoClienteTests(TestCase):
    def setUp(self):
        evento_de_prueba()

    def bearer(self, acceso):
        cache.clear()
        _, auth, secret = auth_service.crear_cliente(f"front-{acceso}", acceso)
        c = APIClient()
        res = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.assertEqual(res.data["acceso"], acceso)
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
        return c

    def test_acceso_panel_usa_endpoints_sin_credenciales(self):
        c = self.bearer("panel")
        self.assertEqual(c.get("/api/invitados/").status_code, 200)
        self.assertEqual(c.get("/api/envios/").status_code, 200)
        inv = Invitado.objects.create(evento=evento_de_prueba(), nombres="Ana", ap_paterno="Ruiz")
        self.assertEqual(c.get(f"/api/invitacion/{inv.token}/").status_code, 200)
        # Las credenciales de WABA / Mailtrap siempre piden usuario
        self.assertEqual(c.get("/api/waba/config/").status_code, 403)
        self.assertEqual(c.get("/api/correo/config/").status_code, 403)
        self.assertEqual(c.post("/api/waba/test/", {}, format="json").status_code, 403)

    def test_acceso_invitacion_no_entra_al_panel(self):
        c = self.bearer("invitacion")
        self.assertEqual(c.get("/api/invitados/").status_code, 403)

    def test_bajar_el_acceso_surte_efecto_al_instante(self):
        from api.models import ClienteApi
        c = self.bearer("panel")
        ClienteApi.objects.filter(nombre="front-panel").update(acceso="invitacion")
        self.assertEqual(c.get("/api/invitados/").status_code, 403)


# --------------------------------------------------------------------------- Roles y usuarios del panel


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class RolesPermisosTests(TestCase):
    def setUp(self):
        cache.clear()
        self.inv = Invitado.objects.create(evento=evento_de_prueba(),
                                           nombres="Ana", ap_paterno="Ruiz", correo="ana@correo.com")

    def test_rol_en_login_y_cuenta(self):
        _usuario_con_rol("lucia", "cliente")
        _usuario_con_rol("prime", "superadmin")
        _usuario_con_rol("empresa", "administrador")
        for username, rol in (("lucia", "cliente"), ("prime", "superadmin"), ("empresa", "administrador")):
            c, sesion = _cliente_http(username)
            self.assertEqual(sesion["user"]["rol"], rol)
            self.assertEqual(c.get("/api/cuenta/").data["rol"], rol)
            res = APIClient().post("/api/auth/refresh", {"refresh_token": sesion["refresh_token"]}, format="json")
            self.assertEqual(res.data["user"]["rol"], rol)

    def test_cliente_solo_lectura_de_lo_esencial(self):
        _usuario_con_rol("lucia", "cliente")
        c, _ = _cliente_http("lucia")
        for url in ("/api/invitados/", f"/api/invitados/{self.inv.pk}/", f"/api/invitados/{self.inv.pk}/respuestas/",
                    "/api/envios/", "/api/configuracion/", "/api/status/",
                    "/api/cuenta/", "/api/cuenta/sesiones/", "/api/salud/"):
            self.assertEqual(c.get(url).status_code, 200, url)
        # Los datos son los mismos que ve un administrador
        self.assertEqual(c.get(f"/api/invitados/{self.inv.pk}/").data["correo"], "ana@correo.com")
        denegados = [
            ("post", "/api/invitados/", {"nombres": "X", "correo": "x@correo.com"}),
            ("patch", f"/api/invitados/{self.inv.pk}/", {"nombres": "Otra"}),
            ("delete", f"/api/invitados/{self.inv.pk}/", None),
            ("post", "/api/invitados/eliminar/", {"ids": [self.inv.pk]}),
            ("get", "/api/invitados/exportar/", None),
            ("post", "/api/invitados/importar/", {"filas": []}),
            ("post", f"/api/invitados/{self.inv.pk}/enviar-waba/", {}),
            ("post", f"/api/invitados/{self.inv.pk}/enviar-correo/", {}),
            ("post", "/api/invitados/enviar-masivo-waba/", {}),
            ("get", f"/api/invitados/{self.inv.pk}/invitacion-manual/", None),
            ("post", f"/api/invitados/{self.inv.pk}/invitacion-manual/", {}),
            ("post", "/api/invitados/enviar-masivo-correo/", {}),
            ("post", "/api/invitados/pedir-datos/", {}),
            ("get", "/api/envios/lotes/", None),
            ("post", "/api/envios/lotes/1/continuar/", {}),
            ("post", f"/api/eventos/{self.inv.evento_id}/desvincular/", {"conserva": "planner"}),
            ("post", f"/api/eventos/{self.inv.evento_id}/solicitar-desvinculacion/", {}),
            ("post", f"/api/eventos/{self.inv.evento_id}/rechazar-desvinculacion/", {"respuesta": "No"}),
            ("post", f"/api/eventos/{self.inv.evento_id}/reportar-desvinculacion/", {}),
            ("post", f"/api/invitados/{self.inv.pk}/limpiar-respuesta/", {}),
            ("get", f"/api/invitados/{self.inv.pk}/mensajes/", None),
            ("post", f"/api/invitados/{self.inv.pk}/mensajes/", {"texto": "hola"}),
            ("post", "/api/chat/", {"mensaje": "hola"}),
            ("patch", "/api/configuracion/", {"dni_activo": False}),
            ("post", f"/api/invitados/token/{self.inv.token}/", {"estado": "confirmado"}),
            ("get", "/api/waba/config/", None),
            ("get", "/api/correo/config/", None),
            ("get", "/api/usuarios/", None),
            ("post", "/api/usuarios/", {"username": "x", "email": "x@c.com", "rol": "cliente"}),
        ]
        for metodo, url, datos in denegados:
            res = getattr(c, metodo)(url, datos, format="json")
            self.assertEqual(res.status_code, 403, f"{metodo} {url}")
            self.assertEqual(res.data["motivo"], "sin_permiso", f"{metodo} {url}")
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.nombres, "Ana")

    def test_administrador_opera_pero_sin_credenciales(self):
        _usuario_con_rol("empresa", "administrador")
        c, _ = _cliente_http("empresa")
        self.assertEqual(c.get("/api/invitados/exportar/").status_code, 200)
        self.assertEqual(c.patch(f"/api/invitados/{self.inv.pk}/", {"nombres": "Anita"}, format="json").status_code,
                         200)
        self.assertEqual(c.get("/api/usuarios/").status_code, 200)
        for metodo, url in (("get", "/api/waba/config/"), ("post", "/api/waba/test/"), ("get", "/api/correo/config/"),
                            ("post", "/api/correo/test/"), ("delete", "/api/correo/config/")):
            res = getattr(c, metodo)(url, {}, format="json")
            self.assertEqual((res.status_code, res.data["motivo"]), (403, "sin_permiso"), url)

    def test_superadmin_todo(self):
        _usuario_con_rol("prime", "superadmin")
        c, _ = _cliente_http("prime")
        self.assertEqual(c.get("/api/waba/config/").status_code, 200)
        self.assertEqual(c.get("/api/correo/config/").status_code, 200)
        self.assertEqual(c.get("/api/usuarios/").status_code, 200)

    def test_cliente_api_no_gestiona_usuarios(self):
        _, auth, secret = auth_service.crear_cliente("front-panel", "panel")
        c = APIClient()
        bearer = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
        self.assertEqual(c.get("/api/invitados/").status_code, 200)  # como hoy
        self.assertEqual(c.get("/api/usuarios/").status_code, 403)
        self.assertEqual(c.get("/api/waba/config/").status_code, 403)

    def test_invitacion_publica_sin_rol_cliente(self):
        _usuario_con_rol("lucia", "cliente")
        _usuario_con_rol("empresa", "administrador")
        c, _ = _cliente_http("lucia")
        with patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True}) as envio:
            for metodo, url, datos in (
                ("get", f"/api/invitacion/{self.inv.token}/", None),
                ("post", f"/api/invitacion/{self.inv.token}/otp/", {"canal": "correo"}),
                ("post", f"/api/invitacion/{self.inv.token}/otp/verificar/", {"canal": "correo", "otp": "123456"}),
            ):
                res = getattr(c, metodo)(url, datos, format="json")
                self.assertEqual((res.status_code, res.data["motivo"]), (403, "sin_permiso"), url)
            envio.assert_not_called()
            # Administrador y ClienteApi siguen como antes
            admin, _ = _cliente_http("empresa")
            self.assertEqual(admin.get(f"/api/invitacion/{self.inv.token}/").status_code, 200)
            _, auth, secret = auth_service.crear_cliente("front-invitacion")
            api = APIClient()
            bearer = api.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
            api.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
            self.assertEqual(api.get(f"/api/invitacion/{self.inv.token}/").status_code, 200)

    def test_status_para_cliente_sin_identificadores(self):
        from api.models import ConfiguracionWABA
        ConfiguracionWABA.objects.create(phone_number_id="123456789", access_token="tok", template_name="invitacion_xv")
        _usuario_con_rol("lucia", "cliente")
        _usuario_con_rol("empresa", "administrador")
        c, _ = _cliente_http("lucia")
        d = c.get("/api/status/").data
        self.assertEqual(set(d), {"status", "project", "message", "timestamp", "database", "waba", "correo", "stats"})
        self.assertEqual((d["database"]["engine"], d["database"]["name"], d["database"]["connected"]), (None, None, True))
        self.assertEqual(d["waba"], {"configured": True, "verified": False, "phone_number_id": None,
                                     "template_name": None})
        self.assertEqual(set(d["correo"]), {"configured", "verified", "sandbox", "sender_email", "source", "missing"})
        self.assertEqual((d["correo"]["sender_email"], d["correo"]["source"], d["correo"]["missing"]), (None, None, []))
        self.assertEqual(d["stats"]["total_invitados"], 1)
        self.assertNotIn("123456789", str(d))
        # El administrador sigue recibiendo todo
        admin, _ = _cliente_http("empresa")
        self.assertEqual(admin.get("/api/status/").data["waba"]["phone_number_id"], "123456789")

    def test_cambio_de_rol_surte_efecto_al_instante(self):
        from api.models import perfil_seguridad_de
        user = _usuario_con_rol("empresa", "administrador")
        c, _ = _cliente_http("empresa")
        self.assertEqual(c.get("/api/invitados/exportar/").status_code, 200)
        perfil = perfil_seguridad_de(user)
        perfil.rol = "cliente"
        perfil.save()
        self.assertEqual(c.get("/api/invitados/exportar/").status_code, 403)


# --------------------------------------------------------------------------- Diagnóstico de red (solo superadmin)

@override_settings(API_REQUIERE_TOKEN=True)
class DiagnosticoRedTests(TestCase):
    URL = "/api/diagnostico/red/"

    def setUp(self):
        cache.clear()

    def test_superadmin_200_con_las_claves(self):
        _usuario_con_rol("prime", "superadmin")
        c, _ = _cliente_http("prime")
        res = c.get(self.URL, HTTP_X_REAL_IP=IP_CF, HTTP_X_FORWARDED_FOR=f"{IP_CF}, {IP_RAILWAY}",
                    HTTP_CF_CONNECTING_IP=IP_VISITANTE, HTTP_CF_RAY="abc123-LIM", HTTP_X_RAILWAY_EDGE="railway/us-east4",
                    HTTP_COOKIE="sesion=secreta")
        self.assertEqual(res.status_code, 200)
        datos = res.json()
        self.assertEqual(set(datos), {"ip_resuelta", "par", "par_es_proxy_confiable", "cabeceras", "cache"})
        self.assertEqual(datos["ip_resuelta"], IP_VISITANTE)
        self.assertEqual(datos["par"], IP_CF)
        self.assertIs(datos["par_es_proxy_confiable"], True)
        self.assertEqual(datos["cabeceras"], {
            "remote_addr": "127.0.0.1", "x_forwarded_for": f"{IP_CF}, {IP_RAILWAY}", "x_real_ip": IP_CF,
            "cf_connecting_ip": IP_VISITANTE, "cf_ray": "abc123-LIM", "x_railway_edge": "railway/us-east4",
        })
        # Nada de Authorization ni cookies en la respuesta
        self.assertNotIn("Bearer", res.content.decode())
        self.assertNotIn("secreta", res.content.decode())
        self.assertEqual(set(datos["cache"]), {"backend", "pid", "pids_vistos"})
        self.assertIn(datos["cache"]["pid"], datos["cache"]["pids_vistos"])
        self.assertTrue(datos["cache"]["backend"].endswith("LocMemCache"))

    def test_pids_vistos_acumula_en_la_cache(self):
        from django.core.cache import caches as _caches
        from common.services.diagnostico_service import CLAVE_PIDS
        _caches["default"].set(CLAVE_PIDS, [1], 600)  # otro worker que ya respondió
        _usuario_con_rol("prime", "superadmin")
        c, _ = _cliente_http("prime")
        pid = c.get(self.URL).json()["cache"]["pid"]
        self.assertEqual(c.get(self.URL).json()["cache"]["pids_vistos"], sorted([1, pid]))

    def test_sin_cloudflare_par_no_confiable(self):
        _usuario_con_rol("prime", "superadmin")
        c, _ = _cliente_http("prime")
        datos = c.get(self.URL, HTTP_X_REAL_IP=IP_DIRECTA, HTTP_CF_CONNECTING_IP="9.9.9.9").json()
        self.assertEqual((datos["ip_resuelta"], datos["par"], datos["par_es_proxy_confiable"]),
                         (IP_DIRECTA, IP_DIRECTA, False))

    def test_administrador_y_cliente_403(self):
        for username, rol in (("empresa", "administrador"), ("lucia", "cliente")):
            _usuario_con_rol(username, rol)
            c, _ = _cliente_http(username)
            res = c.get(self.URL)
            self.assertEqual((res.status_code, res.data["motivo"]), (403, "sin_permiso"), rol)

    def test_cliente_api_403(self):
        for acceso in ("panel", "invitacion"):
            _, auth, secret = auth_service.crear_cliente(f"diag-{acceso}", acceso)
            c = APIClient()
            res = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
            c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
            self.assertEqual(c.get(self.URL).status_code, 403, acceso)

    def test_sin_bearer_401(self):
        self.assertEqual(APIClient().get(self.URL).status_code, 401)
