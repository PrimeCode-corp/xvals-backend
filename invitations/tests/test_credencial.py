"""Tests de la credencial de API de cada quinceaños (`credencial_service`), de lo que su tarjeta puede leer
(`GET /api/tarjeta/`) y del estado de su invitación web, que decide si se puede invitar."""
from datetime import date, time
from unittest import skipUnless
from unittest.mock import patch

from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from api.models import ClienteApi, Envio, Evento, FormatoEnlace, LoteEnvio, MensajeLote, RespuestaInvitado
from invitations.pruebas import OTP_FIJO, en_otro_hilo, esperar_bloqueo
from invitations.services import credencial_service, lotes_service
from invitations.services.eventos_service import APLICACION, EventoError
from invitations.tests.test_eventos import _evento, _invitado
from invitations.tests.test_roles import URL, BaseRoles
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service

PUBLICAS = (("get", ""), ("post", "otp/"), ("post", "otp/verificar/"))  # las que llevan la credencial


class BaseCredencial(BaseRoles):
    def setUp(self):
        super().setUp()
        self.evento = _evento("e", planner=self.planner, anfitrion=self.anfitrion, formato_enlace=FormatoEnlace.UUID,
                              fecha=date(2099, 5, 1), hora=time(20), lugar_nombre="Casa Lía",
                              lugar_direccion="Av. Secreta 123", lugar_maps_url="https://maps.example/x",
                              padres="Rosa Paz", yape_numero="987654321", regalo_texto="Sobres")
        self.otro = _evento("otro", formato_enlace=FormatoEnlace.UUID)
        self.inv, self.de_otro = _invitado(self.evento, "Ana"), _invitado(self.otro, "Eva")
        self.ruta = f"{URL}{self.evento.pk}/"

    def generar(self, evento=None):
        res = self.pedir(self.c_admin, "post", f"{URL}{(evento or self.evento).pk}/credencial/")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["credencial"]["auth_token"], res.data["secret_token"]

    def canjear(self, auth, secret):
        cache.clear()  # el límite por IP
        return self.pedir(APIClient(), "post", "/api/auth/token", {"auth_token": auth, "secret_token": secret})

    def con(self, auth, secret):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {self.canjear(auth, secret).data['access_token']}")
        return c

    def web(self, estado, evento=None, c=None):
        return self.pedir(c or self.c_admin, "post", f"{URL}{(evento or self.evento).pk}/invitacion-web/", {"estado": estado})

    def publica(self, c, inv, metodo="get", resto="", cuerpo=None):
        cache.clear()
        return self.pedir(c, metodo, f"/api/invitacion/{inv.token}/{resto}?evento={inv.evento.uuid_publico}", cuerpo)

    def quienes(self):
        """`(quién, cliente, status si solo entra el equipo)`: uno por tipo de llamante."""
        _usuario_con_rol("sa", "superadmin")
        _usuario_con_rol("cli", "cliente")
        _, auth, secret = auth_service.crear_cliente("global")
        return (("superadmin", _cliente_http("sa")[0], 200), ("administrador", self.c_admin, 200),
                ("planner", self.c_planner, 403), ("anfitrion", self.c_anfitrion, 403),
                ("cliente", _cliente_http("cli")[0], 403), ("app panel", self.aplicacion(), 403),
                ("app invitacion", self.con(auth, secret), 403), ("sin bearer", APIClient(), 401))


class CredencialTests(BaseCredencial):
    def test_quien_la_gestiona(self):
        quienes = self.quienes()
        for quien, c, esperado in quienes:
            ClienteApi.objects.filter(evento=self.evento).delete()
            codigos = [self.pedir(c, m, f"{self.ruta}{r}").status_code for m, r in (
                ("get", "credencial/"), ("post", "credencial/"), ("post", "credencial/rotar/"),
                ("post", "credencial/revocar/"))]
            self.assertEqual(codigos, [200, 201, 200, 200] if esperado == 200 else [esperado] * 4, quien)
            self.assertEqual(ClienteApi.objects.filter(evento=self.evento).exists(), esperado == 200, quien)
        for c, puede in ((self.c_admin, True), (self.c_planner, False), (self.c_anfitrion, False)):
            permisos = c.get(self.ruta).data["permisos"]
            self.assertEqual((permisos["gestionar_credencial"], permisos["gestionar_invitacion_web"]), (puede, puede))

    def test_tampoco_el_anfitrion_sin_planner(self):
        """El anfitrión que administra solo su quinceaños tampoco: es del equipo."""
        Evento.objects.filter(pk=self.evento.pk).update(planner=None)
        self.assert_error(self.pedir(self.c_anfitrion, "post", f"{self.ruta}credencial/"), 403, "sin_permiso")
        self.assert_error(self.web("publicada", c=self.c_anfitrion), 403, "sin_permiso")

    def test_ciclo(self):
        ruta = f"{self.ruta}credencial/"
        self.assertEqual(self.c_admin.get(ruta).data, {"credencial": None})
        for accion in ("rotar/", "revocar/"):
            self.assert_error(self.pedir(self.c_admin, "post", ruta + accion), 409, "sin_credencial")
        auth, secret = self.generar()
        ver = self.c_admin.get(ruta)
        self.assertEqual(set(ver.data["credencial"]), {"auth_token", "activa", "creada_en", "rotada_en", "ultimo_uso"})
        self.assertNotIn(secret, str(ver.data))
        self.assertFalse(ClienteApi.objects.filter(secret_hash=secret).exists())
        self.assert_error(self.pedir(self.c_admin, "post", ruta), 409, "credencial_existente")
        c = self.con(auth, secret)
        self.assertEqual(c.get("/api/tarjeta/").status_code, 200)

        res = self.pedir(self.c_admin, "post", ruta + "rotar/")
        nuevo = res.data["secret_token"]
        self.assertEqual((res.status_code, res.data["credencial"]["auth_token"]), (200, auth))
        self.assertNotEqual(nuevo, secret)
        self.assertEqual((c.get("/api/tarjeta/").status_code, self.canjear(auth, secret).status_code), (401, 401))
        c = self.con(auth, nuevo)

        res = self.pedir(self.c_admin, "post", ruta + "revocar/")
        self.assertEqual((res.status_code, res.data["credencial"]["activa"], set(res.data)), (200, False, {"credencial"}))
        self.assertEqual((c.get("/api/tarjeta/").status_code, self.canjear(auth, nuevo).status_code), (401, 401))
        self.assert_error(self.pedir(self.c_admin, "post", ruta + "rotar/"), 409, "sin_credencial")
        otra = self.generar()  # revocada, se puede generar otra: la anterior no revive
        self.assertNotEqual(otra[0], auth)
        self.assertEqual((c.get("/api/tarjeta/").status_code, self.canjear(auth, nuevo).status_code), (401, 401))
        self.assertEqual(ClienteApi.objects.filter(evento=self.evento).count(), 1)

    def test_solo_alcanza_a_sus_invitados(self):
        c = self.con(*self.generar())
        inexistente = self.publica(c, type("I", (), {"token": "no-existe", "evento": self.evento}))
        self.assertEqual(self.publica(c, self.inv).status_code, 200)
        self.assertEqual(self.publica(self.con(*auth_service.crear_cliente("global")[1:]), self.de_otro).status_code, 200)
        with patch("invitations.services.invitacion_service.enviar_correo_simple",
                   return_value={"success": True}) as correo:
            for metodo, resto in PUBLICAS:
                res = self.publica(c, self.de_otro, metodo, resto, {"canal": "correo", "otp": OTP_FIJO})
                self.assertEqual((res.status_code, res.data), (404, inexistente.data), resto)
            correo.assert_not_called()
        viejo = _invitado(_evento("viejo"), "Iris")  # formato `token`: no pide `?evento=`, y tampoco lo alcanza
        self.assertEqual(c.get(f"/api/invitacion/{viejo.token}/").status_code, 404)

    def test_no_abre_el_panel_ni_revela_ids(self):
        auth, secret = self.generar()
        canje = self.canjear(auth, secret).data
        self.assertEqual((canje["acceso"], canje["cliente"]), ("invitacion", f"tarjeta-{self.evento.uuid_publico}"))
        c = self.con(auth, secret)
        for ruta in ("/api/invitados/", "/api/eventos/", self.ruta, f"{self.ruta}credencial/", "/api/status/"):
            self.assertEqual(c.get(ruta).status_code, 403, ruta)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ClienteApi.objects.filter(evento=self.evento).update(acceso="panel")

    def test_el_canje_tiene_su_propio_limite(self):
        """30 por minuto por IP, como la invitación, y sin gastar el del login del panel (ni al revés)."""
        cache.clear()
        c, malo = APIClient(), {"auth_token": "x", "secret_token": "y"}
        codigos = [self.pedir(c, "post", "/api/auth/token", malo).status_code for _ in range(31)]
        self.assertEqual((set(codigos[:30]), codigos[30]), ({401}, 429))
        entrar = {"username": "admin", "password": "clave-segura-123"}
        self.assertEqual(self.pedir(c, "post", "/api/auth/login", entrar).status_code, 200)
        cache.clear()
        codigos = [self.pedir(c, "post", "/api/auth/refresh", {"refresh_token": "x"}).status_code for _ in range(11)]
        self.assertEqual(codigos[10], 429)
        self.assertEqual(self.pedir(c, "post", "/api/auth/login", entrar).status_code, 429)  # ese sigue compartido
        self.assertEqual(self.pedir(c, "post", "/api/auth/token", malo).status_code, 401)

    def test_responder_de_punta_a_punta(self):
        c = self.con(*self.generar())
        with patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True}), \
                patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO)):
            self.assertEqual(self.publica(c, self.inv, "post", "otp/", {}).status_code, 200)
            permiso = self.publica(c, self.inv, "post", "otp/verificar/", {"canal": "correo", "otp": OTP_FIJO}).data["token"]
            invitado = APIClient()
            invitado.credentials(HTTP_AUTHORIZATION=f"Bearer {permiso}")
            self.assertEqual(self.publica(invitado, self.inv, resto="permiso/").status_code, 200)
            res = self.pedir(invitado, "post", "/api/respuestas/", {"codigo": self.inv.token, "asistencia": "no"})
            self.assertEqual(res.status_code, 201, res.data)

    def test_eliminar_y_restaurar_el_evento(self):
        par = self.generar()
        c = self.con(*par)
        self.assertEqual(self.c_admin.delete(self.ruta).status_code, 204)
        self.assertEqual((c.get("/api/tarjeta/").status_code, self.publica(c, self.inv).status_code), (404, 404))
        self.assertEqual(self.canjear(*par).status_code, 200)  # sigue siendo la misma, pero no alcanza a nada
        for metodo, resto in (("get", ""), ("post", ""), ("post", "rotar/"), ("post", "revocar/")):
            self.assert_error(self.pedir(self.c_admin, metodo, f"{self.ruta}credencial/{resto}"), 404, "evento_no_encontrado")
        self.assertEqual(self.pedir(self.c_admin, "post", f"{self.ruta}restaurar/").status_code, 200)
        self.assertEqual((c.get("/api/tarjeta/").status_code, self.publica(c, self.inv).status_code), (200, 200))


class TarjetaTests(BaseCredencial):
    def test_solo_lo_que_puede_ver_cualquiera(self):
        """Lista cerrada: la credencial es pública, así que nunca el lugar, los dueños ni un id."""
        c = self.con(*self.generar())
        self.assertEqual(c.get("/api/tarjeta/").json(), {
            "uuid_publico": str(self.evento.uuid_publico), "invitacion_web": "sin_tarjeta",
            "evento": {"nombre_quinceanera": "E", "fecha": "2099-05-01", "hora": "20:00:00", "zona_horaria": "America/Lima",
                       "codigo_vestimenta": "Elegante"}})
        # El lugar lo ve el invitado, con su token
        self.assertEqual(self.publica(c, self.inv).data["evento"]["lugar_direccion"], "Av. Secreta 123")

    def test_quien_la_lee(self):
        for quien, c, _ in self.quienes():
            cache.clear()
            res = c.get("/api/tarjeta/")
            if quien == "sin bearer":
                self.assertEqual(res.status_code, 401)
            else:
                self.assert_error(res, 403, "credencial_sin_evento")
        with self.settings(API_REQUIERE_TOKEN=False):
            self.assertIn(APIClient().get("/api/tarjeta/").status_code, (401, 403))

    def test_limite_por_ip(self):
        c = self.con(*self.generar())
        cache.clear()
        codigos = [c.get("/api/tarjeta/").status_code for _ in range(31)]
        self.assertEqual((set(codigos[:30]), codigos[30]), ({200}, 429))


@override_settings(CHAT_ACTIVO=False)
class InvitacionWebTests(BaseCredencial):
    def test_quien_la_cambia(self):
        for quien, c, esperado in self.quienes():
            Evento.objects.filter(pk=self.evento.pk).update(invitacion_web="sin_tarjeta")
            res = self.web("publicada", c=c)
            self.evento.refresh_from_db()
            self.assertEqual((res.status_code, self.evento.invitacion_web),
                             (esperado, "publicada" if esperado == 200 else "sin_tarjeta"), quien)
        self.assert_error(self.pedir(self.c_admin, "post", f"{URL}999999/invitacion-web/", {"estado": "publicada"}), 404,
                          "evento_no_encontrado")

    def test_estados_y_enlace_disponible(self):
        viejo = _evento("viejo")
        for estado, uuid, token in (("publicada", True, True), ("retirada", False, False), ("sin_tarjeta", False, True)):
            for evento, disponible in ((self.evento, uuid), (viejo, token)):
                res = self.web(estado, evento)
                self.assertEqual((res.status_code, res.data["invitacion_web"], res.data["enlace_disponible"]),
                                 (200, estado, disponible))
        for malo in ("otro", None, ""):
            self.assert_error(self.web(malo), 400, campo="estado")
        # Editar el evento no la cambia
        res = self.pedir(self.c_planner, "patch", self.ruta, {"invitacion_web": "publicada"})
        self.assertEqual((res.status_code, res.data["invitacion_web"]), (200, "sin_tarjeta"))

    def test_retirada_cierra_la_api_publica(self):
        c = self.con(*self.generar())
        with patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True}) as correo, \
                patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO)):
            self.publica(c, self.inv, "post", "otp/", {})
            permiso = self.publica(c, self.inv, "post", "otp/verificar/", {"canal": "correo", "otp": OTP_FIJO}).data["token"]
            self.web("retirada")
            correo.reset_mock()
            for metodo, resto in PUBLICAS:
                self.assert_error(self.publica(c, self.inv, metodo, resto, {"canal": "correo", "otp": OTP_FIJO}), 410,
                                  "invitacion_retirada")
            invitado = APIClient()
            invitado.credentials(HTTP_AUTHORIZATION=f"Bearer {permiso}")  # ni con un permiso de antes
            for metodo, ruta in (("get", "permiso/"), ("post", "datos/")):
                self.assert_error(self.publica(invitado, self.inv, metodo, ruta), 410, "invitacion_retirada")
            self.assert_error(self.pedir(invitado, "post", "/api/respuestas/", {
                "codigo": self.inv.token, "asistencia": "no"}), 410, "invitacion_retirada")
            correo.assert_not_called()
        self.assertFalse(RespuestaInvitado.objects.exists())
        cache.clear()
        self.assertEqual(c.get("/api/tarjeta/").json(), {"uuid_publico": str(self.evento.uuid_publico),
                                                         "invitacion_web": "retirada", "evento": None})
        self.assertEqual(self.publica(c, self.de_otro).status_code, 404)  # la de otro sigue sin existir
        self.web("publicada")
        self.assertEqual(self.publica(c, self.inv).status_code, 200)

    def test_sin_enlace_no_se_invita(self):
        i, e = self.inv.pk, f"?evento={self.evento.pk}"
        rutas = (("post", f"/api/invitados/{i}/enviar-correo/", {}), ("get", f"/api/invitados/{i}/invitacion-manual/", None),
                 ("post", f"/api/invitados/{i}/invitacion-manual/", {}), ("post", f"/api/invitados/enviar-masivo-correo/{e}", {}),
                 ("post", f"/api/invitados/pedir-datos/{e}", {}),
                 ("post", f"/api/invitados/avisar-datos/{e}", {"invitado_ids": [i]}))
        type(self.inv).objects.filter(pk=i).update(telefono="+51987654321")
        with patch("invitations.views.envios.enviar_invitacion_correo", return_value={"success": True}) as uno, \
                patch("invitations.services.envio_masivo_service.enviar_invitacion_correo", return_value={"success": True}):
            for estado, dice in (("sin_tarjeta", "todavía no está publicada"), ("retirada", "fue retirada")):
                self.web(estado)
                for metodo, ruta, cuerpo in rutas:
                    res = self.pedir(self.c_planner, metodo, ruta, cuerpo)
                    self.assert_error(res, 409, "enlace_no_disponible")
                    self.assertIn(dice, res.data["error"])
            uno.assert_not_called()
            self.assertFalse(Envio.objects.exists() or LoteEnvio.objects.exists())
            self.web("publicada")
            for metodo, ruta, cuerpo in rutas:
                self.assertEqual(self.pedir(self.c_planner, metodo, ruta, cuerpo).status_code, 200, ruta)

    def test_lo_que_no_lleva_a_la_invitacion_si_sale(self):
        """La cancelación avisa aunque la tarjeta esté retirada."""
        RespuestaInvitado.objects.create(invitado=self.inv, asistencia="no")
        self.web("retirada")
        res = self.pedir(self.c_planner, "post", f"/api/invitados/{self.inv.pk}/cancelar/", {"avisar": True})
        self.assertEqual((res.status_code, res.data["aviso"]["enviados_exitosos"]), (200, 1))

    def test_retirarla_detiene_un_envio_a_medias(self):
        """Los que faltan siguen pendientes, y salen si se vuelve a publicar."""
        self.web("publicada")
        lote, _ = lotes_service.abrir(self.evento, "invitacion", lotes_service.TIPOS["invitacion"].pedido({}))
        self.web("retirada")
        ruta = f"/api/envios/lotes/{lote.pk}/continuar/"
        res = self.pedir(self.c_planner, "post", ruta)
        self.assertEqual((res.status_code, res.data["detenido"]["motivo"], res.data["pendientes"], res.data["terminado"]),
                         (200, "enlace_no_disponible", 1, False))
        self.assertFalse(MensajeLote.objects.exists() or Envio.objects.exists())
        self.web("publicada")
        with patch("invitations.services.envio_masivo_service.enviar_invitacion_correo", return_value={"success": True}):
            self.assertTrue(self.pedir(self.c_planner, "post", ruta).data["terminado"])


@skipUnless(connection.vendor == "postgresql", "Bloqueos reales: solo con PostgreSQL")
class CredencialSimultaneaTests(TransactionTestCase):
    def test_dos_generan_a_la_vez(self):
        """Una sola vale: la otra recibe 409 en vez de un error de la base."""
        evento = _evento("e")
        hilo, resultados = en_otro_hilo(lambda: credencial_service.generar(APLICACION, evento.pk))
        with transaction.atomic():
            credencial_service.generar(APLICACION, evento.pk)
            hilo.start()
            esperar_bloqueo(hilo)
        hilo.join(15)
        self.assertIsInstance(resultados[0], EventoError)
        self.assertEqual(resultados[0].data["motivo"], "credencial_existente")
        self.assertEqual(ClienteApi.objects.filter(evento=evento).count(), 1)
