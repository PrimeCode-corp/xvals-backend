"""Tests de `security`: login, bloqueo, dos pasos, recuperación, Bearer de cliente, Mi cuenta, usuarios e IP de
la sesión. La matriz de permisos por rol (RolesPermisosTests) y los tests que cruzan con la invitación pública
siguen en `api/tests.py`."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from common.pruebas import IP_CF, IP_DIRECTA, IP_RAILWAY, IP_VISITANTE
from invitations.pruebas import evento_de_prueba
from security.pruebas import (
    UA_CHROME_WINDOWS, UA_SAFARI_IPHONE, _cliente_http, _cliente_http_con, _codigo_enviado, _usuario_con_rol,
)
from security.services import auth_service
from security.services.login_service import _en_segundo_plano as _EN_SEGUNDO_PLANO_REAL  # antes de parchear


@override_settings(API_REQUIERE_TOKEN=True)
class LoginPanelTests(TestCase):
    def setUp(self):
        evento_de_prueba()
        cache.clear()
        _usuario_con_rol("admin", "administrador", email="")
        self.client = APIClient()

    def test_login_y_acceso(self):
        res = self.client.post("/api/auth/login", {"username": "admin", "password": "clave-segura-123"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['token']}")
        self.assertEqual(self.client.get("/api/invitados/").status_code, 200)

    def test_login_incorrecto(self):
        res = self.client.post("/api/auth/login/", {"username": "admin", "password": "mala"}, format="json")
        self.assertEqual(res.status_code, 401)

    def test_token_desconocido(self):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer mock-token")
        self.assertEqual(self.client.get("/api/invitados/").status_code, 401)
        with self.settings(API_REQUIERE_TOKEN=False):
            # Login emulado del panel: el token falso no debe cerrar la sesión
            self.assertEqual(self.client.get("/api/invitados/").status_code, 200)

    def login(self):
        res = self.client.post("/api/auth/login", {"username": "admin", "password": "clave-segura-123"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def test_tokens_jwt_y_refresh_hasheado(self):
        import jwt
        from django.conf import settings
        from api.models import SesionPanel
        data = self.login()
        self.assertEqual(data["token_type"], "Bearer")
        self.assertEqual(data["token"], data["access_token"])
        payload = jwt.decode(data["access_token"], settings.JWT_SECRET, algorithms=["HS256"])
        self.assertEqual(payload["type"], "access")
        sesion = SesionPanel.objects.get()
        self.assertNotEqual(sesion.refresh_hash, data["refresh_token"])
        self.assertNotIn(data["refresh_token"], str(SesionPanel.objects.values()))

    def test_token_firmado_con_otro_secreto_o_vencido(self):
        import jwt
        from django.conf import settings
        data = self.login()
        payload = jwt.decode(data["access_token"], settings.JWT_SECRET, algorithms=["HS256"])
        falso = jwt.encode(payload, "otro-secreto", algorithm="HS256")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {falso}")
        self.assertEqual(self.client.get("/api/invitados/").status_code, 401)
        vencido = jwt.encode({**payload, "exp": payload["iat"] - 10}, settings.JWT_SECRET, algorithm="HS256")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {vencido}")
        self.assertEqual(self.client.get("/api/invitados/").status_code, 401)

    def test_refresh_rota_y_logout_revoca(self):
        data = self.login()
        res = self.client.post("/api/auth/refresh", {"refresh_token": data["refresh_token"]}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        nuevo = res.data
        # El refresh anterior ya no sirve
        res = self.client.post("/api/auth/refresh", {"refresh_token": data["refresh_token"]}, format="json")
        self.assertEqual(res.status_code, 401)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {nuevo['access_token']}")
        self.assertEqual(self.client.get("/api/invitados/").status_code, 200)
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 204)
        # Tras el logout, el access token y el refresh token dejan de servir
        self.assertEqual(self.client.get("/api/invitados/").status_code, 401)
        self.client.credentials()
        res = self.client.post("/api/auth/refresh", {"refresh_token": nuevo["refresh_token"]}, format="json")
        self.assertEqual(res.status_code, 401)

    def test_logout_con_bearer_vencido_revoca_por_refresh(self):
        import jwt
        from django.conf import settings
        from api.models import SesionPanel
        data = self.login()
        payload = jwt.decode(data["access_token"], settings.JWT_SECRET, algorithms=["HS256"])
        vencido = jwt.encode({**payload, "exp": payload["iat"] - 10}, settings.JWT_SECRET, algorithm="HS256")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {vencido}")
        res = self.client.post("/api/auth/logout", {"refresh_token": data["refresh_token"]}, format="json")
        self.assertEqual(res.status_code, 204)
        self.assertIsNotNone(SesionPanel.objects.get().revocado)
        self.client.credentials()
        res = self.client.post("/api/auth/refresh", {"refresh_token": data["refresh_token"]}, format="json")
        self.assertEqual(res.status_code, 401)

    def test_logout_sin_nada_o_con_basura_responde_204(self):
        from api.models import SesionPanel
        data = self.login()
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 204)
        self.client.credentials(HTTP_AUTHORIZATION="Bearer basura")
        res = self.client.post("/api/auth/logout", {"refresh_token": "no-existe"}, format="json")
        self.assertEqual(res.status_code, 204)
        self.assertIsNone(SesionPanel.objects.get().revocado)  # nada se revocó por error
        # Bearer válido sin refresh: revoca por sid, como antes
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access_token']}")
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 204)
        self.assertIsNotNone(SesionPanel.objects.get().revocado)


@override_settings(API_REQUIERE_TOKEN=True)
class BearerLargoTests(TestCase):
    def setUp(self):
        evento_de_prueba()

    def test_bearer_de_un_anio_y_revocable(self):
        import jwt
        from io import StringIO
        from django.conf import settings
        from django.core.management import call_command
        cliente, auth, secret = auth_service.crear_cliente("front-externo", "panel")
        out = StringIO()
        call_command("cliente_api", "bearer", "--auth", auth, "--secret", secret, "--dias", "365", stdout=out)
        bearer = out.getvalue().split("BEARER=")[1].strip()
        payload = jwt.decode(bearer, settings.JWT_SECRET, algorithms=["HS256"])
        self.assertAlmostEqual(payload["exp"] - payload["iat"], 365 * 86400, delta=5)

        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer}")
        self.assertEqual(c.get("/api/invitados/").status_code, 200)
        cliente.activo = False
        cliente.save()
        self.assertEqual(c.get("/api/invitados/").status_code, 401)

    def test_secret_no_depende_de_jwt_secret(self):
        # Un cliente creado con un JWT_SECRET sigue sirviendo con otro (local → producción)
        _, auth, secret = auth_service.crear_cliente("portable", "panel")
        with self.settings(JWT_SECRET="otro-secreto-de-produccion"):
            res = APIClient().post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.assertEqual(res.status_code, 200, res.data)

    def test_rotar_invalida_los_bearer_emitidos(self):
        from io import StringIO
        from django.core.management import call_command
        cliente, auth, secret = auth_service.crear_cliente("rotable", "panel")
        out = StringIO()
        call_command("cliente_api", "bearer", "--auth", auth, "--secret", secret, "--dias", "365", stdout=out)
        viejo = out.getvalue().split("BEARER=")[1].strip()
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {viejo}")
        self.assertEqual(c.get("/api/invitados/").status_code, 200)

        nuevo_secret = auth_service.rotar_secret(cliente)
        self.assertEqual(c.get("/api/invitados/").status_code, 401)  # el Bearer de un año ya no sirve
        # El secret viejo tampoco; el nuevo sí, y su Bearer funciona al instante
        self.assertEqual(APIClient().post("/api/auth/token", {"auth_token": auth, "secret_token": secret},
                                          format="json").status_code, 401)
        r = APIClient().post("/api/auth/token", {"auth_token": auth, "secret_token": nuevo_secret}, format="json")
        self.assertEqual(r.status_code, 200)
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {r.data['access_token']}")
        self.assertEqual(c.get("/api/invitados/").status_code, 200)

    def test_bearer_con_secret_incorrecto(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        _, auth, _ = auth_service.crear_cliente("x", "panel")
        with self.assertRaises(CommandError):
            call_command("cliente_api", "bearer", "--auth", auth, "--secret", "malo")


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False, AUTH_BLOQUEO_INTENTOS=3, AUTH_BLOQUEO_MINUTOS=15)
class BloqueoLoginTests(TestCase):
    def setUp(self):
        cache.clear()
        from django.contrib.auth.models import User
        User.objects.create_user("admin", email="admin@correo.com", password="clave-segura-123")
        self.client = APIClient()

    def login(self, username="admin", password="clave-segura-123"):
        return self.client.post("/api/auth/login", {"username": username, "password": password}, format="json")

    def bloquear(self, username):
        """Agota los intentos de esa clave y devuelve la línea que quedó en el registro."""
        with self.assertLogs("security.services.login_service", level="WARNING") as registro:
            for _ in range(3):
                res = self.client.post("/api/auth/login", {"username": username, "password": "mala"},
                                       format="json", HTTP_X_REAL_IP="190.235.10.7")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(len(registro.output), 1)
        return registro.output[0]

    def test_el_bloqueo_de_un_usuario_real_registra_su_id_y_no_lo_tecleado(self):
        from django.contrib.auth.models import User
        linea = self.bloquear("  ADMIN ")
        self.assertIn(f"Bloqueo temporal (login): usuario {User.objects.get(username='admin').pk}, "
                      f"ip 190.235.10.7.", linea)
        self.assertNotIn("admin", linea.lower())

    def test_el_bloqueo_de_una_clave_sin_cuenta_registra_una_huella_estable(self):
        from api.models import BloqueoLogin
        tecleado = "MiContraseña-Secreta#2026"  # alguien escribe su contraseña en el campo usuario
        linea = self.bloquear(tecleado)
        self.assertRegex(linea, r"Bloqueo temporal \(login\): clave sin cuenta \(huella [0-9a-f]{8}\), "
                                r"ip 190\.235\.10\.7\.$")
        huella = linea.split("huella ")[1][:8]
        for trozo in (tecleado, tecleado.lower(), "micontra", "secreta", "2026"):
            self.assertNotIn(trozo, linea.lower())
        # La misma clave da la misma huella (se puede contar "bloqueada N veces"); otra clave, otra huella
        BloqueoLogin.objects.all().delete()
        self.assertIn(f"huella {huella}", self.bloquear(tecleado))
        otra = self.bloquear("otra-clave-distinta")
        self.assertNotIn(huella, otra)
        self.assertNotIn("otra-clave", otra)

    def test_el_bloqueo_cuesta_las_mismas_consultas_exista_o_no_la_cuenta(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def consultas_del_bloqueo(username):
            for _ in range(2):
                self.login(username=username, password="mala")
            with CaptureQueriesContext(connection) as consultas, \
                    self.assertLogs("security.services.login_service", level="WARNING"):
                self.assertEqual(self.login(username=username, password="mala").status_code, 429)
            return len(consultas)

        self.assertEqual(consultas_del_bloqueo("admin"), consultas_del_bloqueo("nadie-con-ese-nombre"))

    def test_intentos_restantes_y_bloqueo_aun_con_clave_correcta(self):
        res = self.login(password="mala")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.data, {"error": "Usuario o contraseña incorrectos.", "intentos_restantes": 2})
        self.assertEqual(self.login(password="mala").data["intentos_restantes"], 1)
        res = self.login(password="mala")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data["motivo"], "cuenta_bloqueada")
        self.assertIsInstance(res.data["reintentar_en"], int)
        self.assertGreater(res.data["reintentar_en"], 14 * 60)
        # Bloqueada: 429 aunque la contraseña sea correcta, y con otra capitalización/espacios
        self.assertEqual(self.login().status_code, 429)
        self.assertEqual(self.login(username="  ADMIN ").status_code, 429)

    def test_login_correcto_reinicia_el_contador(self):
        self.login(password="mala")
        self.login(password="mala")
        self.assertEqual(self.login().status_code, 200)
        self.assertEqual(self.login(password="mala").data["intentos_restantes"], 2)

    def test_bloqueo_vence(self):
        from api.models import BloqueoLogin
        for _ in range(3):
            self.login(password="mala")
        BloqueoLogin.objects.update(bloqueado_hasta=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.login().status_code, 200)

    def test_usuario_inexistente_igual_que_existente(self):
        res = self.login(username="nadie", password="mala")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.data, {"error": "Usuario o contraseña incorrectos.", "intentos_restantes": 2})
        self.login(username="nadie", password="mala")
        res = self.login(username="nadie", password="mala")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data["motivo"], "cuenta_bloqueada")
        self.assertEqual(self.login().status_code, 200)  # otra clave: no le afecta

    def test_throttle_por_ip_con_motivo(self):
        with patch("rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES", {"login": "2/min"}):
            self.login(password="mala")
            self.login(password="mala")
            res = self.login()
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data["motivo"], "demasiadas_solicitudes")
        self.assertIsInstance(res.data["reintentar_en"], int)
        self.assertIn("detail", res.data)
        self.assertIn("Retry-After", res.headers)

    def test_token_cliente_429_conserva_detail(self):
        with patch("rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES", {"credencial": "1/min"}):
            self.client.post("/api/auth/token", {"auth_token": "x", "secret_token": "y"}, format="json")
            res = self.client.post("/api/auth/token", {"auth_token": "x", "secret_token": "y"}, format="json")
        self.assertEqual(res.status_code, 429)
        self.assertIn("detail", res.data)
        self.assertEqual(res.data["motivo"], "demasiadas_solicitudes")


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=True)
@patch("security.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
class Login2FATests(TestCase):
    def setUp(self):
        evento_de_prueba()
        cache.clear()
        self.user = _usuario_con_rol("admin", "administrador", email="maria@correo.com")
        self.client = APIClient()

    def login(self):
        return self.client.post("/api/auth/login", {"username": "admin", "password": "clave-segura-123"},
                                format="json")

    def verificar(self, desafio, codigo):
        return self.client.post("/api/auth/2fa/verificar", {"desafio": desafio, "codigo": codigo}, format="json")

    def test_login_pide_codigo_y_verificar_emite_sesion(self, correo):
        from api.models import DesafioLogin, SesionPanel
        res = self.login()
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data["requiere_2fa"])
        self.assertEqual(res.data["canal"], "correo")
        self.assertEqual(res.data["destino"], "ma***@correo.com")
        self.assertEqual(res.data["reenviar_en"], 30)
        self.assertNotIn("access_token", res.data)
        self.assertFalse(SesionPanel.objects.exists())
        codigo = _codigo_enviado(correo)
        self.assertEqual(correo.call_args.args[0], "maria@correo.com")
        # Ni el código ni el desafío se guardan en claro
        guardado = str(list(DesafioLogin.objects.values()))
        self.assertNotIn(codigo, guardado)
        self.assertNotIn(res.data["desafio"], guardado)

        ok = self.verificar(res.data["desafio"], codigo)
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual(ok.data["token_type"], "Bearer")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {ok.data['access_token']}")
        self.assertEqual(self.client.get("/api/invitados/").status_code, 200)
        # Un solo uso
        self.client.credentials()
        self.assertEqual(self.verificar(res.data["desafio"], codigo).data["motivo"], "desafio_vencido")

    @override_settings(AUTH_BLOQUEO_INTENTOS=20)
    def test_codigo_incorrecto_y_agotado(self, correo):
        desafio = self.login().data["desafio"]
        codigo = _codigo_enviado(correo)
        malo = "000000" if codigo != "000000" else "111111"
        for restantes in (4, 3, 2, 1):
            res = self.verificar(desafio, malo)
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.data["motivo"], "codigo_incorrecto")
            self.assertEqual(res.data["intentos_restantes"], restantes)
        res = self.verificar(desafio, malo)
        self.assertEqual(res.status_code, 410)
        self.assertEqual(res.data["motivo"], "desafio_vencido")
        self.assertEqual(self.verificar(desafio, codigo).status_code, 410)

    def test_desafio_vencido_o_desconocido(self, correo):
        from api.models import DesafioLogin
        self.assertEqual(self.verificar("inventado", "123456").status_code, 410)
        desafio = self.login().data["desafio"]
        DesafioLogin.objects.update(expira=timezone.now() - timedelta(seconds=1))
        res = self.verificar(desafio, _codigo_enviado(correo))
        self.assertEqual(res.status_code, 410)
        self.assertTrue(DesafioLogin.objects.get().usado)

    def test_reenviar_espera_y_cambia_codigo(self, correo):
        from api.models import DesafioLogin
        desafio = self.login().data["desafio"]
        primero = _codigo_enviado(correo)
        res = self.client.post("/api/auth/2fa/reenviar", {"desafio": desafio}, format="json")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data["motivo"], "demasiadas_solicitudes")
        self.assertGreater(res.data["reintentar_en"], 0)
        d = DesafioLogin.objects.get()
        DesafioLogin.objects.update(enviado_en=d.enviado_en - timedelta(seconds=31))
        nuevo = "654321" if primero != "654321" else "123456"
        with patch("security.services.login_service._nuevo_codigo", return_value=nuevo):
            res = self.client.post("/api/auth/2fa/reenviar", {"desafio": desafio}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(set(res.data), {"expira_en", "reenviar_en"})
        self.assertEqual(_codigo_enviado(correo), nuevo)
        self.assertEqual(self.verificar(desafio, primero).status_code, 400)  # el anterior ya no sirve
        self.assertEqual(self.verificar(desafio, nuevo).status_code, 200)
        self.assertEqual(self.client.post("/api/auth/2fa/reenviar", {"desafio": desafio},
                                          format="json").status_code, 410)

    def test_envio_fallido_502_y_desafio_anulado(self, correo):
        from api.models import DesafioLogin
        correo.return_value = {"success": False, "error": "x", "code": "CONFIG_MISSING"}
        with self.assertLogs("security.services.login_service", level="WARNING"):
            res = self.login()
        self.assertEqual(res.status_code, 502)
        self.assertEqual(res.data["motivo"], "envio_fallido")
        self.assertTrue(DesafioLogin.objects.get().usado)

    def test_usuario_sin_correo_entra_sin_2fa(self, correo):
        self.user.email = ""
        self.user.save()
        with self.assertLogs("security.services.login_service", level="WARNING"):
            res = self.login()
        self.assertEqual(res.status_code, 200)
        self.assertIn("access_token", res.data)
        correo.assert_not_called()

    def test_codigos_incorrectos_bloquean_la_cuenta_aun_con_varios_desafios(self, correo):
        """Con la contraseña robada: como mucho AUTH_BLOQUEO_INTENTOS códigos malos por cuenta, en cualquier desafío."""
        from api.models import DesafioLogin
        with self.settings(AUTH_BLOQUEO_INTENTOS=3):
            d1 = self.login().data["desafio"]
            malo = lambda: "000000" if _codigo_enviado(correo) != "000000" else "111111"
            res = self.verificar(d1, malo())
            self.assertEqual((res.status_code, res.data["intentos_restantes"]), (400, 2))
            d2 = self.login().data["desafio"]  # contraseña correcta: NO limpia el contador
            res = self.verificar(d2, malo())
            self.assertEqual((res.status_code, res.data["intentos_restantes"]), (400, 1))
            d3 = self.login().data["desafio"]
            res = self.verificar(d3, malo())
            self.assertEqual(res.status_code, 429)
            self.assertEqual(res.data["motivo"], "cuenta_bloqueada")
            self.assertGreater(res.data["reintentar_en"], 0)
            self.assertFalse(DesafioLogin.objects.filter(usado=False).exists())  # todos anulados
            # Bloqueada: el login ya no da desafíos ni manda correos
            enviados = correo.call_count
            res = self.login()
            self.assertEqual((res.status_code, res.data["motivo"]), (429, "cuenta_bloqueada"))
            self.assertEqual(correo.call_count, enviados)

    def test_cuenta_bloqueada_rechaza_verificar_y_reenviar(self, correo):
        from api.models import BloqueoLogin, DesafioLogin
        desafio = self.login().data["desafio"]
        codigo = _codigo_enviado(correo)
        # Bloqueada por otra vía (p. ej. contraseñas malas desde otra IP) con el desafío aún vivo
        BloqueoLogin.objects.update_or_create(clave="admin", defaults={
            "bloqueado_hasta": timezone.now() + timedelta(minutes=10)})
        res = self.verificar(desafio, codigo)  # aun con el código correcto
        self.assertEqual((res.status_code, res.data["motivo"]), (429, "cuenta_bloqueada"))
        DesafioLogin.objects.update(enviado_en=timezone.now() - timedelta(seconds=31))
        res = self.client.post("/api/auth/2fa/reenviar", {"desafio": desafio}, format="json")
        self.assertEqual((res.status_code, res.data["motivo"]), (429, "cuenta_bloqueada"))

    def test_2fa_correcto_limpia_el_contador(self, correo):
        from api.models import BloqueoLogin
        self.client.post("/api/auth/login", {"username": "admin", "password": "mala"}, format="json")
        desafio = self.login().data["desafio"]
        self.assertEqual(BloqueoLogin.objects.get(clave="admin").fallos, 1)  # la contraseña sola no limpia
        self.assertEqual(self.verificar(desafio, _codigo_enviado(correo)).status_code, 200)
        self.assertFalse(BloqueoLogin.objects.filter(clave="admin").exists())

    def test_bloqueo_antes_del_2fa(self, correo):
        with self.settings(AUTH_BLOQUEO_INTENTOS=2):
            self.client.post("/api/auth/login", {"username": "admin", "password": "mala"}, format="json")
            self.client.post("/api/auth/login", {"username": "admin", "password": "mala"}, format="json")
            res = self.login()
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data["motivo"], "cuenta_bloqueada")
        correo.assert_not_called()


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False, PANEL_BASE_URL="https://panel.test",
                   AUTH_BLOQUEO_INTENTOS=2)
@patch("security.services.login_service._en_segundo_plano", new=lambda funcion, *args: funcion(*args))
@patch("security.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
class RecuperacionPasswordTests(TestCase):
    def setUp(self):
        cache.clear()
        from django.contrib.auth.models import User
        self.user = User.objects.create_user("admin", email="admin@correo.com", password="clave-segura-123")
        self.client = APIClient()

    def olvide(self, identificador):
        return self.client.post("/api/auth/password/olvide", {"identificador": identificador}, format="json")

    def token_enviado(self, correo):
        import re
        texto = correo.call_args.kwargs["texto"]
        self.assertIn("https://panel.test/restablecer/", texto)
        return re.search(r"/restablecer/(\S+)", texto).group(1)

    def validar(self, token):
        return self.client.post("/api/auth/password/validar", {"token": token}, format="json")

    def test_respuesta_generica_sin_enumeracion(self, correo):
        a = self.olvide("admin")
        b = self.olvide("nadie")
        c = self.olvide("otro@correo.com")
        self.assertEqual(a.status_code, 200)
        self.assertEqual(a.data, b.data)
        self.assertEqual(a.data, c.data)
        self.assertEqual(correo.call_count, 1)

    def test_por_correo_validar_y_restablecer(self, correo):
        from api.models import BloqueoLogin, RecuperacionPassword, SesionPanel
        sesion = self.client.post("/api/auth/login", {"username": "admin", "password": "clave-segura-123"},
                                  format="json").data
        # Cuenta bloqueada: restablecer la desbloquea
        self.client.post("/api/auth/login", {"username": "admin", "password": "mala"}, format="json")
        self.client.post("/api/auth/login", {"username": "admin", "password": "mala"}, format="json")
        self.assertTrue(BloqueoLogin.objects.filter(clave="admin").exists())

        self.olvide("ADMIN@correo.com")
        token = self.token_enviado(correo)
        self.assertNotIn(token, str(list(RecuperacionPassword.objects.values())))
        self.assertEqual(self.validar(token).data, {"valido": True, "tipo": "recuperacion", "username": "admin"})

        res = self.client.post("/api/auth/password/restablecer", {"token": token, "password": "123"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("password", res.data["errores"])
        self.assertEqual(self.validar(token).status_code, 200)  # el 400 no consume el enlace
        res = self.client.post("/api/auth/password/restablecer", {"token": token, "password": "Nueva-clave-2026"},
                               format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(SesionPanel.objects.filter(revocado__isnull=True).exists())
        self.assertFalse(BloqueoLogin.objects.exists())
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {sesion['access_token']}")
        self.assertEqual(self.client.get("/api/invitados/").status_code, 401)
        self.client.credentials()
        # Un solo uso
        res = self.client.post("/api/auth/password/restablecer", {"token": token, "password": "Otra-clave-2026"},
                               format="json")
        self.assertEqual(res.status_code, 410)
        self.assertEqual(res.data["motivo"], "enlace_vencido")
        self.assertEqual(self.validar(token).status_code, 410)
        res = self.client.post("/api/auth/login", {"username": "admin", "password": "Nueva-clave-2026"}, format="json")
        self.assertEqual(res.status_code, 200)

    def test_enlace_vencido_y_reemplazado(self, correo):
        from api.models import RecuperacionPassword
        self.olvide("admin")
        primero = self.token_enviado(correo)
        # Antes de un minuto no se manda otro enlace
        self.olvide("admin")
        self.assertEqual(correo.call_count, 1)
        RecuperacionPassword.objects.update(creado=timezone.now() - timedelta(minutes=2))
        self.olvide("admin")
        segundo = self.token_enviado(correo)
        self.assertEqual(self.validar(primero).status_code, 410)
        self.assertEqual(self.validar(segundo).status_code, 200)
        RecuperacionPassword.objects.update(expira=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.validar(segundo).status_code, 410)
        self.assertEqual(self.validar("inventado").status_code, 410)

    def test_envio_en_segundo_plano_sin_bd(self, correo):
        """El envío va en un hilo (la respuesta no espera a Mailtrap) y recibe las credenciales ya leídas."""
        from messaging.services.correo_transporte import CredencialesMailtrap
        with patch("security.services.login_service._en_segundo_plano", return_value=None) as lanzar:
            self.assertEqual(self.olvide("admin").status_code, 200)
            self.assertEqual(self.olvide("nadie").status_code, 200)
        lanzar.assert_called_once()
        correo.assert_not_called()  # no se envió dentro de la petición
        funcion, usuario_id, envio = lanzar.call_args.args
        self.assertEqual(usuario_id, self.user.pk)
        self.assertIsInstance(envio["credenciales"], CredencialesMailtrap)
        funcion(usuario_id, envio)
        self.assertEqual(correo.call_args.kwargs["destino"], "admin@correo.com")

    def test_hilo_real_envia(self, correo):
        import threading
        hecho = threading.Event()
        correo.side_effect = lambda **kw: (hecho.set(), {"success": True})[1]
        with patch("security.services.login_service._en_segundo_plano", new=_EN_SEGUNDO_PLANO_REAL):
            self.assertEqual(self.olvide("admin").status_code, 200)
        self.assertTrue(hecho.wait(5))

    def test_fallo_de_envio_sigue_respondiendo_200(self, correo):
        correo.return_value = {"success": False, "error": "x", "code": "CONFIG_MISSING"}
        with self.assertLogs("security.services.login_service", level="WARNING"):
            res = self.olvide("admin")
        self.assertEqual(res.status_code, 200)


class CuentaBase(TestCase):
    """Usuario con sesión iniciada (sin 2FA) y helpers para /api/cuenta/."""
    password = "clave-segura-123"

    def setUp(self):
        cache.clear()
        from django.contrib.auth.models import User
        self.user = User.objects.create_user("ana", email="ana.ruiz@gmail.com", password=self.password,
                                             first_name="Ana", last_name="Ruiz")
        self.client = APIClient()
        self.sesion = self.iniciar(UA_CHROME_WINDOWS)
        self.usar(self.sesion)

    def iniciar(self, user_agent=""):
        res = APIClient().post("/api/auth/login", {"username": "ana", "password": self.password}, format="json",
                               HTTP_USER_AGENT=user_agent)
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def usar(self, sesion):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {sesion['access_token']}")


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False, AUTH_BLOQUEO_INTENTOS=3)
class CuentaDatosTests(CuentaBase):
    def test_get_cuenta(self):
        res = self.client.get("/api/cuenta/")
        self.assertEqual(res.status_code, 200, res.data)
        d = res.data
        self.assertEqual((d["id"], d["username"], d["nombres"], d["apellidos"], d["name"], d["email"]),
                         (str(self.user.pk), "ana", "Ana", "Ruiz", "Ana Ruiz", "ana.ruiz@gmail.com"))
        self.assertFalse(d["es_superusuario"])
        self.assertIsNotNone(d["ultimo_acceso"])  # el login por JWT registra last_login
        self.assertIsNone(d["password_cambiada_en"])
        self.assertEqual(d["dos_pasos"], {"activo": False, "obligatorio": False, "disponible": True,
                                          "canal": "correo", "destino": "an******@gmail.com"})
        self.assertEqual(self.client.get("/api/cuenta").status_code, 200)  # barra final opcional

    def test_solo_bearer_de_usuario(self):
        self.client.credentials()
        self.assertEqual(self.client.get("/api/cuenta/").status_code, 401)
        cliente, auth, secret = auth_service.crear_cliente("panel-x", acceso="panel")
        bearer = APIClient().post("/api/auth/token", {"auth_token": auth, "secret_token": secret},
                                  format="json").data["access_token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer}")
        self.assertEqual(self.client.get("/api/cuenta/").status_code, 403)
        self.assertEqual(self.client.get("/api/cuenta/sesiones/").status_code, 403)

    def test_patch_nombres_y_email(self):
        res = self.client.patch("/api/cuenta/", {"nombres": " Ana María "}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["nombres"], "Ana María")
        # Cambiar el email exige la contraseña actual
        res = self.client.patch("/api/cuenta/", {"email": "nueva@correo.com"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("password_actual", res.data["errores"])
        self.assertEqual(res.data["intentos_restantes"], 2)
        res = self.client.patch("/api/cuenta/", {"email": "nueva@correo.com", "password_actual": self.password},
                                format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["email"], "nueva@correo.com")

    def test_email_unico_valido_y_no_vacio_con_dos_pasos(self):
        from django.contrib.auth.models import User
        from api.models import perfil_seguridad_de
        User.objects.create_user("otro", email="Otro@Correo.com", password="x")
        res = self.client.patch("/api/cuenta/", {"email": "otro@correo.COM", "password_actual": self.password},
                                format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("email", res.data["errores"])
        res = self.client.patch("/api/cuenta/", {"email": "no-es-correo", "password_actual": self.password},
                                format="json")
        self.assertIn("email", res.data["errores"])
        self.assertTrue(self.client.get("/api/cuenta/").data["email_editable"])

    def test_con_dos_pasos_activo_el_email_no_se_cambia(self):
        from api.models import BloqueoLogin, perfil_seguridad_de
        from security.services.cuenta_service import MENSAJE_EMAIL_DOS_PASOS_ACTIVO, MENSAJE_EMAIL_DOS_PASOS_OBLIGATORIO
        perfil = perfil_seguridad_de(self.user)
        perfil.dos_pasos_activo = True
        perfil.save()
        self.assertFalse(self.client.get("/api/cuenta/").data["email_editable"])
        for email in ("nueva@correo.com", ""):
            # Ni con la contraseña correcta ni con una mala (que además no suma al contador)
            for password in (self.password, "mala"):
                res = self.client.patch("/api/cuenta/", {"email": email, "password_actual": password}, format="json")
                self.assertEqual(res.status_code, 400)
                self.assertEqual(res.data["errores"], {"email": [MENSAJE_EMAIL_DOS_PASOS_ACTIVO]})
        self.assertFalse(BloqueoLogin.objects.exists())
        # El mismo email y los nombres sí se aceptan
        res = self.client.patch("/api/cuenta/", {"email": "ana.ruiz@gmail.com", "nombres": "Anita"}, format="json")
        self.assertEqual((res.status_code, res.data["nombres"]), (200, "Anita"))
        # Impuesto por el entorno
        perfil.dos_pasos_activo = False
        perfil.save()
        with self.settings(AUTH_2FA_ACTIVO=True):
            self.assertFalse(self.client.get("/api/cuenta/").data["email_editable"])
            res = self.client.patch("/api/cuenta/", {"email": "nueva@correo.com", "password_actual": self.password},
                                    format="json")
            self.assertEqual(res.data["errores"], {"email": [MENSAJE_EMAIL_DOS_PASOS_OBLIGATORIO]})
        # Desactivado: se cambia con la contraseña
        res = self.client.patch("/api/cuenta/", {"email": "nueva@correo.com", "password_actual": self.password},
                                format="json")
        self.assertEqual((res.status_code, res.data["email"]), (200, "nueva@correo.com"))

    def test_el_bloqueo_de_mi_cuenta_registra_el_id_y_la_ip_desde_cualquiera_de_sus_tres_entradas(self):
        from api.models import BloqueoLogin
        ip = {"HTTP_X_REAL_IP": "190.235.10.7"}
        entradas = (
            lambda: self.client.patch("/api/cuenta/", {"email": "otra@correo.com", "password_actual": "mala"},
                                      format="json", **ip),
            lambda: self.client.post("/api/cuenta/password/", {"password_actual": "mala", "password_nueva": "x"},
                                     format="json", **ip),
            lambda: self.client.post("/api/cuenta/2fa/desactivar/", {"password_actual": "mala"}, format="json", **ip),
        )
        for entrada in entradas:  # el fallo que bloquea llega por cada una de las tres
            BloqueoLogin.objects.all().delete()
            with self.assertLogs("security.services.login_service", level="WARNING") as registro:
                for _ in range(3):
                    res = entrada()
            self.assertEqual(res.status_code, 429)
            self.assertEqual(registro.output, [
                f"WARNING:security.services.login_service:Bloqueo temporal (cuenta): usuario {self.user.pk}, "
                f"ip 190.235.10.7."])

    def test_limite_password_actual_propio_de_la_cuenta(self):
        for restantes in (2, 1):
            res = self.client.post("/api/cuenta/2fa/desactivar/", {"password_actual": "mala"}, format="json")
            self.assertEqual((res.status_code, res.data["intentos_restantes"]), (400, restantes))
        res = self.client.post("/api/cuenta/password/", {"password_actual": "mala", "password_nueva": "Otra-2026!"},
                               format="json")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data["motivo"], "demasiadas_solicitudes")
        self.assertIsInstance(res.data["reintentar_en"], int)
        # Bloqueado: 429 aun con la contraseña correcta
        res = self.client.post("/api/cuenta/2fa/desactivar/", {"password_actual": self.password}, format="json")
        self.assertEqual(res.status_code, 429)
        # Contador separado: el login del dueño sigue funcionando
        self.iniciar()

    def test_el_login_no_puede_bloquear_la_cuenta(self):
        """Lo que se escriba como username en el login nunca produce la clave del contador de "Mi cuenta"."""
        for username in (str(self.user.pk), f"cuenta:{self.user.pk}"):
            for _ in range(3):
                APIClient().post("/api/auth/login", {"username": username, "password": "x"}, format="json")
        res = self.client.post("/api/cuenta/2fa/desactivar/", {"password_actual": self.password}, format="json")
        self.assertEqual(res.status_code, 200, res.data)

    def test_ultimo_acceso_es_el_ultimo_login(self):
        from django.contrib.auth.models import User
        User.objects.filter(pk=self.user.pk).update(last_login=None)
        self.iniciar()
        self.assertIsNotNone(self.client.get("/api/cuenta/").data["ultimo_acceso"])


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
@patch("security.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
class CuentaPasswordTests(CuentaBase):
    def test_cambia_password_y_cierra_las_demas_sesiones(self, correo):
        from api.models import RecuperacionPassword, SesionPanel
        otra = self.iniciar(UA_SAFARI_IPHONE)
        with patch("security.services.login_service._en_segundo_plano", new=lambda f, *a: f(*a)):
            APIClient().post("/api/auth/password/olvide", {"identificador": "ana"}, format="json")
        res = self.client.post("/api/cuenta/password/", {"password_actual": self.password,
                                                         "password_nueva": "Nueva-clave-2026"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["sesiones_cerradas"], 1)
        self.assertIn("mensaje", res.data)
        # La actual sigue viva; la otra no
        self.assertEqual(self.client.get("/api/cuenta/").status_code, 200)
        self.assertIsNotNone(self.client.get("/api/cuenta/").data["password_cambiada_en"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {otra['access_token']}")
        self.assertEqual(self.client.get("/api/cuenta/").status_code, 401)
        self.assertEqual(SesionPanel.objects.filter(revocado__isnull=True).count(), 1)
        self.assertFalse(RecuperacionPassword.objects.filter(usado__isnull=True).exists())
        # Entra con la nueva
        res = APIClient().post("/api/auth/login", {"username": "ana", "password": "Nueva-clave-2026"}, format="json")
        self.assertEqual(res.status_code, 200)

    def test_errores_de_password(self, correo):
        res = self.client.post("/api/cuenta/password/", {"password_actual": "mala", "password_nueva": "Nueva-2026!x"},
                               format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(list(res.data["errores"]), ["password_actual"])
        res = self.client.post("/api/cuenta/password/", {"password_actual": self.password,
                                                         "password_nueva": self.password}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("password_nueva", res.data["errores"])
        res = self.client.post("/api/cuenta/password/", {"password_actual": self.password, "password_nueva": "123"},
                               format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("password_nueva", res.data["errores"])


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
@patch("security.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
@patch("security.services.cuenta_service.enviar_correo_simple", return_value={"success": True, "message_id": "m2"})
class CuentaDosPasosTests(CuentaBase):
    def solicitar(self):
        return self.client.post("/api/cuenta/2fa/solicitar/", {}, format="json")

    def confirmar(self, codigo):
        return self.client.post("/api/cuenta/2fa/confirmar/", {"codigo": codigo}, format="json")

    def test_activar_y_el_login_pide_codigo(self, correo, correo_login):
        from api.models import CodigoDosPasos
        res = self.solicitar()
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data, {"destino": "an******@gmail.com", "expira_en": 300, "reenviar_en": 30})
        codigo = _codigo_enviado(correo)
        self.assertEqual(correo.call_args.args[0], "ana.ruiz@gmail.com")
        self.assertNotIn(codigo, str(list(CodigoDosPasos.objects.values())))
        res = self.confirmar(codigo)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data["dos_pasos"]["activo"])
        self.assertFalse(res.data["dos_pasos"]["obligatorio"])
        # Ahora el login de este usuario pide el segundo paso aunque el entorno no lo imponga
        res = APIClient().post("/api/auth/login", {"username": "ana", "password": self.password}, format="json")
        self.assertTrue(res.data["requiere_2fa"])
        self.assertEqual(self.solicitar().data["motivo"], "ya_activo")
        # Desactivar exige la contraseña
        res = self.client.post("/api/cuenta/2fa/desactivar/", {"password_actual": "mala"}, format="json")
        self.assertIn("password_actual", res.data["errores"])
        res = self.client.post("/api/cuenta/2fa/desactivar/", {"password_actual": self.password}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(res.data["dos_pasos"]["activo"])
        res = APIClient().post("/api/auth/login", {"username": "ana", "password": self.password}, format="json")
        self.assertIn("access_token", res.data)

    def test_codigo_incorrecto_agotado_y_nunca_pedido(self, correo, correo_login):
        res = self.confirmar("123456")
        self.assertEqual((res.status_code, res.data["motivo"]), (410, "codigo_vencido"))
        self.solicitar()
        codigo = _codigo_enviado(correo)
        malo = "000000" if codigo != "000000" else "111111"
        for restantes in (4, 3, 2, 1):
            res = self.confirmar(malo)
            self.assertEqual((res.status_code, res.data["motivo"], res.data["intentos_restantes"]),
                             (400, "codigo_incorrecto", restantes))
        res = self.confirmar(malo)
        self.assertEqual((res.status_code, res.data["motivo"], res.data["intentos_restantes"]),
                         (410, "codigo_vencido", 0))
        self.assertEqual(self.confirmar(codigo).status_code, 410)

    def test_vencido_o_correo_cambiado(self, correo, correo_login):
        from api.models import CodigoDosPasos
        self.solicitar()
        codigo = _codigo_enviado(correo)
        CodigoDosPasos.objects.update(expira=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.confirmar(codigo).data["motivo"], "codigo_vencido")
        CodigoDosPasos.objects.all().delete()
        self.solicitar()
        codigo = _codigo_enviado(correo)
        self.client.patch("/api/cuenta/", {"email": "otra@correo.com", "password_actual": self.password},
                          format="json")
        self.assertEqual(self.confirmar(codigo).data["motivo"], "codigo_vencido")

    def test_limites_de_envio_y_errores(self, correo, correo_login):
        from api.models import CodigoDosPasos
        self.assertEqual(self.solicitar().status_code, 200)
        res = self.solicitar()
        self.assertEqual((res.status_code, res.data["motivo"]), (429, "demasiadas_solicitudes"))
        self.assertGreater(res.data["reintentar_en"], 0)
        for _ in range(4):
            CodigoDosPasos.objects.update(creado=timezone.now() - timedelta(seconds=40))
            self.assertEqual(self.solicitar().status_code, 200)
        CodigoDosPasos.objects.update(creado=timezone.now() - timedelta(seconds=40))
        res = self.solicitar()  # 5 en la última hora
        self.assertEqual((res.status_code, res.data["motivo"]), (429, "demasiadas_solicitudes"))
        # Fallo de envío → 502 y el código queda anulado
        CodigoDosPasos.objects.all().delete()
        correo.return_value = {"success": False, "error": "x", "code": "CONFIG_MISSING"}
        with self.assertLogs("security.services.cuenta_service", level="WARNING"):
            res = self.solicitar()
        self.assertEqual((res.status_code, res.data["motivo"]), (502, "envio_fallido"))
        self.assertFalse(CodigoDosPasos.objects.filter(usado=False).exists())
        # Sin correo
        self.user.email = ""
        self.user.save()
        res = self.solicitar()
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "sin_correo"))
        self.assertEqual(self.client.get("/api/cuenta/").data["dos_pasos"],
                         {"activo": False, "obligatorio": False, "disponible": False, "canal": "correo",
                          "destino": None})

    def test_obligatorio_por_entorno(self, correo, correo_login):
        with self.settings(AUTH_2FA_ACTIVO=True):
            d = self.client.get("/api/cuenta/").data["dos_pasos"]
            self.assertEqual((d["activo"], d["obligatorio"]), (True, True))
            res = self.client.post("/api/cuenta/2fa/desactivar/", {"password_actual": self.password}, format="json")
            self.assertEqual((res.status_code, res.data["motivo"]), (409, "obligatorio"))
            self.assertEqual(self.solicitar().data["motivo"], "ya_activo")


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class CuentaSesionesTests(CuentaBase):
    def test_listar_la_actual_primero(self):
        from api.models import SesionPanel
        otra = self.iniciar(UA_SAFARI_IPHONE)
        vieja = self.iniciar("curl/8.0")
        APIClient().post("/api/auth/logout", {"refresh_token": vieja["refresh_token"]}, format="json")
        res = self.client.get("/api/cuenta/sesiones/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.data), 2)  # la cerrada no aparece
        actual, segunda = res.data
        self.assertTrue(actual["actual"])
        self.assertFalse(segunda["actual"])
        self.assertEqual(actual["dispositivo"], "Chrome en Windows")
        self.assertEqual(segunda["dispositivo"], "Safari en iPhone")
        self.assertEqual(set(actual), {"id", "actual", "creada", "ultima_actividad", "expira", "ip", "dispositivo",
                                       "user_agent"})
        self.assertIsInstance(actual["id"], int)
        self.assertIsNone(segunda["ultima_actividad"])
        APIClient().post("/api/auth/refresh", {"refresh_token": otra["refresh_token"]}, format="json")
        segunda = self.client.get("/api/cuenta/sesiones/").data[1]
        self.assertIsNotNone(segunda["ultima_actividad"])

    def test_cerrar_una_y_las_demas(self):
        from django.contrib.auth.models import User
        from api.models import SesionPanel
        self.iniciar()
        self.iniciar()
        ids = [s["id"] for s in self.client.get("/api/cuenta/sesiones/").data]
        actual_id, otra_id = ids[0], ids[1]
        res = self.client.delete(f"/api/cuenta/sesiones/{actual_id}/")
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "sesion_actual"))
        self.assertEqual(self.client.delete(f"/api/cuenta/sesiones/{otra_id}/").status_code, 204)
        self.assertEqual(self.client.delete(f"/api/cuenta/sesiones/{otra_id}").status_code, 404)  # ya cerrada
        # Sesión de otro usuario → 404
        ajena = SesionPanel.objects.create(usuario=User.objects.create_user("beto", password="x"),
                                           refresh_hash="h" * 64, expira=timezone.now() + timedelta(days=1))
        self.assertEqual(self.client.delete(f"/api/cuenta/sesiones/{ajena.pk}/").status_code, 404)
        self.assertIsNone(SesionPanel.objects.get(pk=ajena.pk).revocado)
        res = self.client.post("/api/cuenta/sesiones/cerrar-otras/", {}, format="json")
        self.assertEqual(res.data, {"cerradas": 1})
        self.assertEqual([s["actual"] for s in self.client.get("/api/cuenta/sesiones/").data], [True])

    def test_describir_dispositivo(self):
        from security.services.cuenta_service import describir_dispositivo
        casos = {
            UA_CHROME_WINDOWS: "Chrome en Windows",
            UA_SAFARI_IPHONE: "Safari en iPhone",
            "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 Edg/131.0": "Edge en Windows",
            "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0": "Firefox en Linux",
            "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36": "Chrome en Android",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.1 Safari/605.1.15":
                "Safari en macOS",
            "curl/8.0": "Navegador desconocido",
            "": "Navegador desconocido",
        }
        for ua, esperado in casos.items():
            self.assertEqual(describir_dispositivo(ua), esperado, ua)


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False, PANEL_BASE_URL="https://panel.test",
                   AUTH_INVITACION_HORAS=72)
@patch("security.services.login_service._en_segundo_plano", new=lambda funcion, *args: funcion(*args))
@patch("security.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
@patch("security.services.usuarios_service.enviar_correo_simple", return_value={"success": True, "message_id": "m2"})
class UsuariosPanelTests(TestCase):
    def setUp(self):
        cache.clear()
        self.prime = _usuario_con_rol("prime", "superadmin", first_name="Prime", last_name="Code")
        self.c, self.sesion = _cliente_http("prime")

    def crear(self, cliente=None, **datos):
        base = {"username": "maria", "nombres": "María", "apellidos": "Paz", "email": "maria@correo.com",
                "rol": "anfitrion"}
        base.update(datos)
        return (cliente or self.c).post("/api/usuarios/", base, format="json")

    def token_de(self, correo):
        import re
        return re.search(r"/restablecer/(\S+)", correo.call_args.args[2]).group(1)

    def test_alta_por_invitacion_hasta_activo(self, correo, correo_login):
        from datetime import timedelta as td
        from api.models import RecuperacionPassword
        res = self.crear(rol="administrador")
        self.assertEqual(res.status_code, 201, res.data)
        u = res.data
        self.assertEqual((u["rol"], u["estado"], u["activo"], u["es_yo"], u["puede_editar"]),
                         ("administrador", "invitado", True, False, True))
        self.assertEqual(u["creado_por"], {"id": str(self.prime.pk), "name": "Prime Code"})
        self.assertEqual(u["invitacion"], {"enviada": True, "destino": "ma***@correo.com"})
        self.assertEqual(correo.call_args.args[0], "maria@correo.com")
        self.assertIn("Prime Code", correo.call_args.args[2])
        token = self.token_de(correo)
        enlace = RecuperacionPassword.objects.get(usuario_id=int(u["id"]))
        self.assertEqual(enlace.tipo, "invitacion")
        self.assertGreater(enlace.expira - timezone.now(), td(hours=71))
        res = APIClient().post("/api/auth/password/validar", {"token": token}, format="json")
        self.assertEqual(res.data, {"valido": True, "tipo": "invitacion", "username": "maria"})
        # Sin contraseña todavía: no puede entrar
        res = APIClient().post("/api/auth/login", {"username": "maria", "password": ""}, format="json")
        self.assertEqual(res.status_code, 401)
        res = APIClient().post("/api/auth/password/restablecer", {"token": token, "password": "Maria-clave-2026"},
                               format="json")
        self.assertEqual(res.status_code, 200, res.data)
        fila = next(x for x in self.c.get("/api/usuarios/").data if x["username"] == "maria")
        self.assertEqual(fila["estado"], "activo")
        c, sesion = _cliente_http_con("maria", "Maria-clave-2026")
        self.assertEqual(sesion["user"]["rol"], "administrador")

    def test_validaciones_de_alta(self, correo, correo_login):
        _usuario_con_rol("otro", "administrador", email="Ocupado@Correo.com")
        res = self.crear(username="OTRO", email="ocupado@correo.COM")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(set(res.data["errores"]), {"username", "email"})
        res = self.crear(username="con espacio", email="", rol="jefe")
        self.assertEqual(set(res.data["errores"]), {"username", "email", "rol"})

    def test_envio_fallido_crea_igual(self, correo, correo_login):
        correo.return_value = {"success": False, "error": "x", "code": "CONFIG_MISSING"}
        with self.assertLogs("security.services.usuarios_service", level="WARNING"):
            res = self.crear()
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["invitacion"]["enviada"], False)
        self.assertEqual(res.data["estado"], "invitado")

    def test_reenviar_invitacion(self, correo, correo_login):
        from api.models import RecuperacionPassword
        uid = self.crear().data["id"]
        primero = self.token_de(correo)
        res = self.c.post(f"/api/usuarios/{uid}/reenviar-invitacion/", {}, format="json")
        self.assertEqual((res.status_code, res.data["motivo"]), (429, "demasiadas_solicitudes"))
        self.assertIsInstance(res.data["reintentar_en"], int)
        RecuperacionPassword.objects.update(creado=timezone.now() - timedelta(minutes=2))
        res = self.c.post(f"/api/usuarios/{uid}/reenviar-invitacion/", {}, format="json")
        self.assertEqual(res.data, {"enviada": True, "destino": "ma***@correo.com"})
        segundo = self.token_de(correo)
        validar = lambda t: APIClient().post("/api/auth/password/validar", {"token": t}, format="json").status_code
        self.assertEqual((validar(primero), validar(segundo)), (410, 200))
        # Cambiar el email de un invitado invalida la invitación
        self.c.patch(f"/api/usuarios/{uid}/", {"email": "maria2@correo.com"}, format="json")
        self.assertEqual(validar(segundo), 410)
        # Activo → 409 ya_activo
        res = self.c.post(f"/api/usuarios/{self.prime.pk}/reenviar-invitacion/", {}, format="json")
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "ya_activo"))

    def test_administrador_ve_y_crea_planners_y_anfitriones(self, correo, correo_login):
        empresa = _usuario_con_rol("empresa", "administrador")
        otra = _usuario_con_rol("otra", "administrador")
        de_otra = _usuario_con_rol("pia", "planner", creado_por=otra)
        antiguo = _usuario_con_rol("antiguo", "cliente")
        c, _ = _cliente_http("empresa")
        for rol in ("administrador", "superadmin"):
            res = self.crear(cliente=c, rol=rol)
            self.assertEqual((res.status_code, res.data["motivo"]), (403, "rol_no_permitido"), rol)
        self.assertEqual(set(self.crear(cliente=c, rol="cliente").data["errores"]), {"rol"})  # ya no se asigna
        res = self.crear(cliente=c)
        self.assertEqual(res.status_code, 201, res.data)
        propio = res.data["id"]
        self.assertEqual({u["id"] for u in c.get("/api/usuarios/").data}, {propio, str(de_otra.pk), str(antiguo.pk)})
        self.assertEqual(c.patch(f"/api/usuarios/{de_otra.pk}/", {"nombres": "X"}, format="json").status_code, 200)
        # Un cliente antiguo se edita sin tocar su rol, aunque el panel lo reenvíe
        res = c.patch(f"/api/usuarios/{antiguo.pk}/", {"nombres": "X", "rol": "cliente"}, format="json")
        self.assertEqual((res.status_code, res.data["rol"]), (200, "cliente"))
        self.assertEqual(c.patch(f"/api/usuarios/{otra.pk}/", {"nombres": "X"}, format="json").status_code, 404)
        self.assertEqual(c.patch(f"/api/usuarios/{self.prime.pk}/", {"nombres": "X"}, format="json").status_code, 404)
        self.assertEqual(c.patch(f"/api/usuarios/{empresa.pk}/", {"nombres": "X"}, format="json").status_code, 404)
        res = c.patch(f"/api/usuarios/{propio}/", {"rol": "administrador"}, format="json")
        self.assertEqual((res.status_code, res.data["motivo"]), (403, "rol_no_permitido"))
        res = c.patch(f"/api/usuarios/{propio}/", {"nombres": "Mari", "rol": "anfitrion"}, format="json")
        self.assertEqual((res.status_code, res.data["nombres"]), (200, "Mari"))
        # El superadmin los ve a todos
        self.assertEqual(len(self.c.get("/api/usuarios/").data), 6)

    def test_propio_usuario_y_ultimo_superadmin(self, correo, correo_login):
        from security.services import usuarios_service
        yo = f"/api/usuarios/{self.prime.pk}/"
        for datos in ({"rol": "administrador"}, {"activo": False}, {"email": "nuevo@correo.com"}):
            res = self.c.patch(yo, datos, format="json")
            self.assertEqual((res.status_code, res.data["motivo"]), (409, "propio_usuario"), datos)
        res = self.c.patch(yo, {"nombres": "Primo"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data["es_yo"])
        self.assertFalse(res.data["puede_editar"])
        # Último superadmin activo: no se puede quitar (otro superadmin, el actor ya desactivado)
        segundo = _usuario_con_rol("prime2", "superadmin")
        type(self.prime).objects.filter(pk=self.prime.pk).update(is_active=False)
        self.prime.refresh_from_db()
        with self.assertRaises(usuarios_service.UsuarioError) as ctx:
            usuarios_service.actualizar(self.prime, segundo.pk, {"rol": "administrador"})
        self.assertEqual(ctx.exception.data["motivo"], "ultimo_superadmin")

    def test_desactivar_revoca_y_bloquea_todo(self, correo, correo_login):
        from api.models import SesionPanel
        empresa = _usuario_con_rol("empresa", "administrador")
        c, sesion = _cliente_http("empresa")
        _cliente_http("empresa")
        res = self.c.patch(f"/api/usuarios/{empresa.pk}/", {"activo": False}, format="json")
        self.assertEqual((res.status_code, res.data["estado"], res.data["activo"]), (200, "desactivado", False))
        self.assertFalse(SesionPanel.objects.filter(usuario=empresa, revocado__isnull=True).exists())
        self.assertEqual(c.get("/api/invitados/").status_code, 401)
        res = APIClient().post("/api/auth/refresh", {"refresh_token": sesion["refresh_token"]}, format="json")
        self.assertEqual(res.status_code, 401)
        res = APIClient().post("/api/auth/login", {"username": "empresa", "password": "clave-segura-123"},
                               format="json")
        self.assertEqual(res.status_code, 401)
        correo_login.reset_mock()
        APIClient().post("/api/auth/password/olvide", {"identificador": "empresa"}, format="json")
        correo_login.assert_not_called()
        # Reactivar
        res = self.c.patch(f"/api/usuarios/{empresa.pk}/", {"activo": True}, format="json")
        self.assertEqual(res.data["estado"], "activo")

    def test_cambiar_rol_revoca_y_cerrar_sesiones(self, correo, correo_login):
        from django.contrib.auth.models import User
        empresa = _usuario_con_rol("empresa", "administrador")
        c, _ = _cliente_http("empresa")
        res = self.c.patch(f"/api/usuarios/{empresa.pk}/", {"rol": "superadmin"}, format="json")
        self.assertEqual(res.data["rol"], "superadmin")
        self.assertTrue(User.objects.get(pk=empresa.pk).is_superuser)
        self.assertEqual(c.get("/api/invitados/").status_code, 401)
        res = self.c.patch(f"/api/usuarios/{empresa.pk}/", {"rol": "anfitrion"}, format="json")
        self.assertEqual(res.data["rol"], "anfitrion")
        self.assertFalse(User.objects.get(pk=empresa.pk).is_superuser)
        _cliente_http("empresa")
        _cliente_http("empresa")
        res = self.c.post(f"/api/usuarios/{empresa.pk}/cerrar-sesiones/", {}, format="json")
        self.assertEqual(res.data, {"cerradas": 2})
        # Las propias: todas menos la actual
        _cliente_http("prime")
        res = self.c.post(f"/api/usuarios/{self.prime.pk}/cerrar-sesiones/", {}, format="json")
        self.assertEqual(res.data, {"cerradas": 1})
        self.assertEqual(self.c.get("/api/usuarios/").status_code, 200)

    # API abierta (API_REQUIERE_TOKEN=False) sin Bearer: como "Mi cuenta", el anónimo recibe 401 (nunca 500)
    # y no se crea ningún PerfilSeguridad para él
    def _anonimo_401(self, metodo, url, datos=None):
        from api.models import PerfilSeguridad
        perfiles = PerfilSeguridad.objects.count()
        with override_settings(API_REQUIERE_TOKEN=False):
            res = getattr(APIClient(), metodo)(url, datos or {}, format="json")
        self.assertEqual(res.status_code, 401, f"{metodo} {url}")
        self.assertIn("WWW-Authenticate", res.headers)
        self.assertEqual(PerfilSeguridad.objects.count(), perfiles)

    def test_api_abierta_anonimo_listar_401(self, correo, correo_login):
        self._anonimo_401("get", "/api/usuarios/")

    def test_api_abierta_anonimo_crear_401(self, correo, correo_login):
        self._anonimo_401("post", "/api/usuarios/", {"username": "x", "email": "x@correo.com", "rol": "planner"})
        correo.assert_not_called()

    def test_api_abierta_anonimo_actualizar_401(self, correo, correo_login):
        self._anonimo_401("patch", f"/api/usuarios/{self.prime.pk}/", {"nombres": "Otro"})
        self.prime.refresh_from_db()
        self.assertEqual(self.prime.first_name, "Prime")

    def test_api_abierta_anonimo_reenviar_invitacion_401(self, correo, correo_login):
        self._anonimo_401("post", f"/api/usuarios/{self.prime.pk}/reenviar-invitacion/")
        correo.assert_not_called()

    def test_api_abierta_anonimo_cerrar_sesiones_401(self, correo, correo_login):
        from api.models import SesionPanel
        self._anonimo_401("post", f"/api/usuarios/{self.prime.pk}/cerrar-sesiones/")
        self.assertTrue(SesionPanel.objects.filter(usuario=self.prime, revocado__isnull=True).exists())

    def test_cliente_api_403_y_sin_bearer_401(self, correo, correo_login):
        for acceso in ("panel", "invitacion"):
            _, auth, secret = auth_service.crear_cliente(f"usuarios-{acceso}", acceso)
            c = APIClient()
            res = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
            c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
            self.assertEqual(c.get("/api/usuarios/").status_code, 403, acceso)
        self.assertEqual(APIClient().get("/api/usuarios/").status_code, 401)

    def test_rol_y_perfil_de_anonimo(self, correo, correo_login):
        from django.contrib.auth.models import AnonymousUser
        from api.models import PerfilSeguridad, perfil_seguridad_de, rol_usuario
        perfiles = PerfilSeguridad.objects.count()
        self.assertEqual(rol_usuario(AnonymousUser()), "")
        self.assertEqual(rol_usuario(None), "")
        with self.assertRaises(ValueError):
            perfil_seguridad_de(AnonymousUser())
        self.assertEqual(PerfilSeguridad.objects.count(), perfiles)
        self.assertEqual(rol_usuario(self.prime), "superadmin")  # usuarios reales: sin cambios


@override_settings(API_REQUIERE_TOKEN=True)
class IpSesionLoginTests(TestCase):
    def setUp(self):
        cache.clear()
        from django.contrib.auth.models import User
        User.objects.create_user("admin", email="admin@correo.com", password="clave-segura-123")

    def _login(self, **extra):
        return APIClient().post("/api/auth/login", {"username": "admin", "password": "clave-segura-123"},
                                format="json", **extra)

    def test_sesion_guarda_ip_del_visitante_tras_cloudflare(self):
        from api.models import SesionPanel
        res = self._login(HTTP_X_REAL_IP=IP_CF, HTTP_X_FORWARDED_FOR=f"{IP_CF}, {IP_RAILWAY}",
                          HTTP_CF_CONNECTING_IP=IP_VISITANTE)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(SesionPanel.objects.get().ip, IP_VISITANTE)

    def test_sesion_sin_cloudflare_ignora_cf_connecting_ip(self):
        from api.models import SesionPanel
        self._login(HTTP_X_REAL_IP=IP_DIRECTA, HTTP_X_FORWARDED_FOR=f"{IP_DIRECTA}, {IP_RAILWAY}",
                    HTTP_CF_CONNECTING_IP="9.9.9.9")
        self.assertEqual(SesionPanel.objects.get().ip, IP_DIRECTA)


class EnlaceRespaldoCorreoPanelTests(TestCase):
    """Los correos del panel con botón muestran también el enlace escrito (clicable y visible)."""
    FRASE = "Si el botón no funciona, copia este enlace en tu navegador:"
    ENLACE = "https://panel.xvals.net/restablecer/tok-123"

    def test_plantillas_con_boton(self):
        from django.template.loader import render_to_string
        for plantilla in ("invitacion_panel", "restablecer_password"):
            with self.subTest(plantilla=plantilla):
                html = render_to_string(f"emails/{plantilla}.html", {"enlace": self.ENLACE})
                self.assertIn(self.FRASE, html)
                self.assertIn(f'href="{self.ENLACE}"', html)
                self.assertIn(f">{self.ENLACE}</a>", html)  # visible como texto, no solo en el href
                self.assertIn(self.ENLACE, render_to_string(f"emails/{plantilla}.txt", {"enlace": self.ENLACE}))

    def test_correos_de_codigo_no_tienen_boton(self):
        from django.template.loader import render_to_string
        for plantilla in ("codigo_login", "codigo_dos_pasos"):
            with self.subTest(plantilla=plantilla):
                self.assertNotIn("href=", render_to_string(f"emails/{plantilla}.html", {"codigo": "123456"}))
