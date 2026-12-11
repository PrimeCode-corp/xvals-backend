"""Tests de la fecha límite para responder la invitación pública (`plazo_service`, `fecha_limite_respuesta`)."""
from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import CodigoVerificacion, ConfiguracionPanel, Evento, Invitado, RespuestaInvitado
from invitations.pruebas import OTP_FIJO, con_inscripcion
from invitations.services import invitacion_service, plazo_service
from security.pruebas import _cliente_http, _usuario_con_rol
from security.services import auth_service

URL = "/api/configuracion/"
LIMITE = "2026-12-20T18:00:00-05:00"
LIMITE_UTC = datetime(2026, 12, 20, 23, 0, tzinfo=tz.utc)


def fijar_limite(valor):
    ConfiguracionPanel.objects.update_or_create(pk=1, defaults={"fecha_limite_respuesta": valor})


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class FechaLimiteConfiguracionTests(TestCase):
    """`GET/PATCH /api/configuracion/`: `fecha_limite_respuesta` en la hora del evento y `zona_horaria`."""

    def setUp(self):
        cache.clear()
        self.evento = Evento.objects.create(slug="xv-test", nombre_quinceanera="Amanda")
        _usuario_con_rol("empresa", "administrador")
        self.c = _cliente_http("empresa")[0]

    def guardar(self, valor, c=None):
        return (c or self.c).patch(URL, {"fecha_limite_respuesta": valor}, format="json")

    def test_sin_fecha_por_defecto(self):
        data = self.c.get(URL).data
        self.assertEqual((data["fecha_limite_respuesta"], data["zona_horaria"]), (None, "America/Lima"))

    def test_guardar_con_desfase(self):
        res = self.guardar(LIMITE)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["fecha_limite_respuesta"], LIMITE)
        self.assertEqual(ConfiguracionPanel.actual().fecha_limite_respuesta, LIMITE_UTC)
        self.assertEqual(self.c.get(URL).data["fecha_limite_respuesta"], LIMITE)

    def test_otro_desfase_sale_en_la_zona_del_evento(self):
        self.assertEqual(self.guardar("2026-12-20T23:00:00Z").data["fecha_limite_respuesta"], LIMITE)

    def test_sin_desfase_se_interpreta_en_la_zona_del_evento(self):
        self.assertEqual(self.guardar("2026-12-20T18:00").data["fecha_limite_respuesta"], LIMITE)
        self.assertEqual(ConfiguracionPanel.actual().fecha_limite_respuesta, LIMITE_UTC)
        Evento.objects.update(zona_horaria="America/Mexico_City")  # -06:00 en diciembre
        data = self.guardar("2026-12-20T18:00").data
        self.assertEqual((data["fecha_limite_respuesta"], data["zona_horaria"]),
                         ("2026-12-20T18:00:00-06:00", "America/Mexico_City"))
        self.assertEqual(ConfiguracionPanel.actual().fecha_limite_respuesta, LIMITE_UTC + timedelta(hours=1))

    def test_null_quita_el_limite(self):
        self.guardar(LIMITE)
        res = self.guardar(None)
        self.assertEqual((res.status_code, res.data["fecha_limite_respuesta"]), (200, None))
        self.assertIsNone(ConfiguracionPanel.actual().fecha_limite_respuesta)

    def test_fecha_pasada_se_acepta(self):
        res = self.guardar("2020-01-01T08:00")
        self.assertEqual((res.status_code, res.data["fecha_limite_respuesta"]), (200, "2020-01-01T08:00:00-05:00"))

    def test_formato_invalido(self):
        self.guardar(LIMITE)
        for valor in ("mañana", "2026-12-20", "2026-13-01T10:00", "", 20261220, True, "20/12/2026 18:00"):
            res = self.guardar(valor)
            self.assertEqual(res.status_code, 400, valor)
            self.assertIn("fecha_limite_respuesta", res.data["errores"], valor)
            self.assertIn("fecha_limite_respuesta", res.data, valor)  # como siempre, también en la raíz
        self.assertEqual(ConfiguracionPanel.actual().fecha_limite_respuesta, LIMITE_UTC)  # no cambió

    def test_por_rol(self):
        _usuario_con_rol("prime", "superadmin")
        _usuario_con_rol("lucia", "cliente")

        def cliente_api(acceso):
            _, auth, secret = auth_service.crear_cliente(f"front-{acceso}", acceso)
            c = APIClient()
            bearer = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json").data
            c.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer['access_token']}")
            return c

        for c, lee, escribe in (
            (_cliente_http("prime")[0], 200, 200), (self.c, 200, 200), (_cliente_http("lucia")[0], 200, 403),
            (cliente_api("panel"), 200, 200), (cliente_api("invitacion"), 403, 403), (APIClient(), 401, 401),
        ):
            fijar_limite(LIMITE_UTC)
            res = c.get(URL)
            self.assertEqual(res.status_code, lee)
            if lee == 200:
                self.assertEqual(res.data["fecha_limite_respuesta"], LIMITE)
            self.assertEqual(self.guardar(None, c).status_code, escribe)


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("invitations.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class FechaLimitePublicaTests(TestCase):
    """La invitación pública pasada la fecha límite: se ve, pero no se responde."""
    SI = {"asistencia": "si", "edad": "25", "consentimiento": "on"}

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.evento = Evento.objects.create(slug="xv-test", nombre_quinceanera="Amanda")
        self.invitado = Invitado.objects.create(evento=self.evento, nombres="María", ap_paterno="Pérez",
                                                telefono="+51987654321", correo="maria@correo.com",
                                                documento="45678912")
        self.base = f"/api/invitacion/{self.invitado.token}/"
        _, auth, secret = auth_service.crear_cliente("invitacion")
        bearer = self.client.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer.data['access_token']}")

    def pedir_otp(self):
        cache.clear()
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(minutes=2))
        return self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")

    def verificar(self):
        self.assertEqual(self.pedir_otp().status_code, 200)
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def responder(self, permiso, **datos):
        return APIClient().post("/api/respuestas/", {"codigo": self.invitado.token, **datos}, format="json",
                                HTTP_AUTHORIZATION=f"Bearer {permiso}")

    def cerrar(self):
        fijar_limite(timezone.now() - timedelta(minutes=1))

    def assert_plazo_vencido(self, res):
        self.assertEqual(res.status_code, 410, res.data)
        self.assertEqual(set(res.data), {"motivo", "error", "fecha_limite_respuesta"})
        self.assertEqual(res.data["motivo"], "plazo_vencido")
        self.assertTrue(res.data["error"].startswith("El plazo para responder esta invitación venció el "))

    def test_sin_fecha_todo_como_hoy(self, *mocks):
        data = self.client.get(self.base).data
        self.assertEqual((data["fecha_limite_respuesta"], data["respuestas_cerradas"]), (None, False))
        permiso = self.verificar()
        self.assertEqual((permiso["fecha_limite_respuesta"], permiso["respuestas_cerradas"]), (None, False))
        self.assertEqual(self.responder(permiso["token"], **self.SI).status_code, 201)

    def test_get_antes_y_despues(self, *mocks):
        fijar_limite(LIMITE_UTC)
        with patch.object(plazo_service.timezone, "now", return_value=LIMITE_UTC - timedelta(seconds=1)):
            res = self.client.get(self.base)
        self.assertEqual((res.status_code, res.data["fecha_limite_respuesta"], res.data["respuestas_cerradas"]),
                         (200, LIMITE, False))
        with patch.object(plazo_service.timezone, "now", return_value=LIMITE_UTC):
            res = self.client.get(self.base)
        self.assertEqual((res.status_code, res.data["respuestas_cerradas"]), (200, True))

    def test_si_y_no_despues_410_sin_guardar_ni_enviar(self, mock_otp, mock_correo, mock_waba, _):
        permiso = self.verificar()["token"]
        self.cerrar()
        mock_otp.reset_mock()
        for datos in (self.SI, {"asistencia": "no"}, {"asistencia": "si"}, {"asistencia": "si", "edad": "abc"}):
            self.assert_plazo_vencido(self.responder(permiso, **datos))
        self.assertFalse(RespuestaInvitado.objects.exists())
        for mock in (mock_correo, mock_waba):
            mock.assert_not_called()
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.estado, "pendiente")

    def test_confirmado_tampoco_cambia_su_respuesta(self, *mocks):
        permiso = self.verificar()["token"]
        self.assertEqual(self.responder(permiso, **self.SI).status_code, 201)
        self.cerrar()
        data = self.client.get(self.base).data
        self.assertEqual((data["respuestas_cerradas"], data["respuesta"]["asistencia"]), (True, "si"))
        permiso = self.verificar()  # con respuesta vigente sí recibe código y ve sus datos
        self.assertTrue(permiso["respuestas_cerradas"])
        self.assertEqual(permiso["respuesta"]["edad"], "25")
        for datos in ({"asistencia": "no"}, {"asistencia": "si"}):
            self.assert_plazo_vencido(self.responder(permiso["token"], **datos))
        self.assertEqual(RespuestaInvitado.objects.count(), 1)

    def test_justo_antes_funciona(self, *mocks):
        permiso = self.verificar()["token"]
        fijar_limite(timezone.now() + timedelta(minutes=1))
        self.assertEqual(self.responder(permiso, **self.SI).status_code, 201)

    def test_se_revisa_al_guardar(self, *mocks):
        """Un formulario que pasó la vista justo antes de la hora y se guarda después no entra."""
        permiso = self.verificar()["token"]
        fijar_limite(timezone.now() + timedelta(minutes=1))
        original = invitacion_service.registrar_respuesta_publica

        def guardar_mas_tarde(*args, **kwargs):
            self.cerrar()
            return original(*args, **kwargs)
        with patch.object(invitacion_service, "registrar_respuesta_publica", side_effect=guardar_mas_tarde):
            self.assert_plazo_vencido(self.responder(permiso, **self.SI))
        self.assertFalse(RespuestaInvitado.objects.exists())

    def test_cuerpo_del_410(self, *mocks):
        permiso = self.verificar()["token"]
        fijar_limite(LIMITE_UTC)
        with patch.object(plazo_service.timezone, "now", return_value=LIMITE_UTC):
            res = self.responder(permiso, **self.SI)
        self.assertEqual((res.status_code, res.data), (410, {
            "motivo": "plazo_vencido", "fecha_limite_respuesta": LIMITE,
            "error": "El plazo para responder esta invitación venció el domingo 20 de diciembre de 2026 a las "
                     "6:00 p. m.",
        }))

    def test_otp_pendiente_410_sin_enviar(self, mock_otp, *mocks):
        self.cerrar()
        self.assert_plazo_vencido(self.pedir_otp())
        mock_otp.assert_not_called()
        self.assertFalse(CodigoVerificacion.objects.exists())

    def test_otp_tras_limpiar_respuesta_tambien_410(self, mock_otp, *mocks):
        """Sin respuesta vigente (el panel la limpió) es como no haber respondido."""
        self.assertEqual(self.responder(self.verificar()["token"], asistencia="no").status_code, 201)
        Invitado.objects.filter(pk=self.invitado.pk).update(respuesta_vigente=None, estado="pendiente")
        self.cerrar()
        mock_otp.reset_mock()
        self.assert_plazo_vencido(self.pedir_otp())
        mock_otp.assert_not_called()

    def test_vence_del_invitado_sigue_siendo_410_sin_motivo(self, *mocks):
        self.cerrar()
        Invitado.objects.filter(pk=self.invitado.pk).update(vence=timezone.now() - timedelta(minutes=1))
        res = self.client.get(self.base)
        self.assertEqual((res.status_code, res.data), (410, {"error": "La invitación ya venció."}))


class InstantesTests(TestCase):
    """Se comparan instantes: un límite 18:00 -05:00 con el servidor en UTC."""

    def test_limite_en_hora_peruana_servidor_utc(self):
        config = ConfiguracionPanel(fecha_limite_respuesta=datetime.fromisoformat(LIMITE))
        self.assertFalse(plazo_service.plazo_vencido(config, ahora=datetime(2026, 12, 20, 22, 59, 59, tzinfo=tz.utc)))
        self.assertTrue(plazo_service.plazo_vencido(config, ahora=datetime(2026, 12, 20, 23, 0, tzinfo=tz.utc)))
        self.assertFalse(plazo_service.plazo_vencido(ConfiguracionPanel(), ahora=datetime(2099, 1, 1, tzinfo=tz.utc)))

    def test_texto_en_hora_del_evento(self):
        zona = plazo_service.zona_de(Evento(zona_horaria="America/Lima"))
        self.assertEqual(plazo_service.texto_fecha(LIMITE_UTC, zona), "domingo 20 de diciembre de 2026 a las 6:00 p. m.")
        self.assertEqual(plazo_service.iso(LIMITE_UTC, zona), LIMITE)
        self.assertEqual(plazo_service.zona_de(Evento(zona_horaria="Nada/Inventada")).key, "America/Lima")


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False, CATERING_CORREO="")
@patch("invitations.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
class FechaLimitePanelTests(TestCase):
    """Pasada la fecha límite el panel no se cierra (pedido del dueño: inscripciones manuales)."""

    def setUp(self):
        cache.clear()
        _usuario_con_rol("empresa", "administrador")
        self.c = _cliente_http("empresa")[0]
        self.evento = Evento.objects.create(slug="xv-test", nombre_quinceanera="Amanda")
        self.inv = Invitado.objects.create(evento=self.evento, nombres="Ana", ap_paterno="Ruiz",
                                           documento="45678912", telefono="+51987654321", correo="a@correo.com")
        fijar_limite(timezone.now() - timedelta(days=1))

    def test_inscribir(self, *mocks):
        res = self.c.post(f"/api/invitados/{self.inv.pk}/inscribir/", {"edad": "25", "consentimiento": "on"},
                          format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.inv.refresh_from_db()
        self.assertEqual((self.inv.estado, self.inv.respuesta_vigente.verificado_por), ("confirmado", "panel"))

    def test_patch_de_estado(self, *mocks):
        con_inscripcion(self.inv)
        res = self.c.patch(f"/api/invitados/{self.inv.pk}/", {"estado": "confirmado"}, format="json")
        self.assertEqual((res.status_code, res.data["estado"]), (200, "confirmado"))
        res = self.c.patch(f"/api/invitados/{self.inv.pk}/", {"estado": "rechazado"}, format="json")
        self.assertEqual((res.status_code, res.data["estado"]), (200, "rechazado"))

    def test_confirmacion_por_token(self, *mocks):
        con_inscripcion(self.inv)
        res = self.c.post(f"/api/invitados/token/{self.inv.token}/",
                          {"estado": "confirmado", "pases_confirmados": 1, "consentimiento": True,
                           "fecha_nacimiento": "1990-05-20"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.estado, "confirmado")

    def test_limpiar_respuesta(self, *mocks):
        con_inscripcion(self.inv)
        res = self.c.post(f"/api/invitados/{self.inv.pk}/limpiar-respuesta/", {}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
