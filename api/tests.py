from datetime import date
from unittest.mock import patch, MagicMock

from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from api.models import Evento, Invitado, Envio, Canal, EstadoEnvio, EstadoInvitado
from api.services.confirmacion_service import calcular_edad
from api.services.mailtrap_service import enviar_invitacion_correo


@override_settings(API_REQUIERE_TOKEN=False)
class ConfirmacionInvitadoTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.evento = Evento.objects.create(slug="xv-test", nombre_quinceanera="Amanda")
        self.invitado = Invitado.objects.create(
            evento=self.evento, nombre_completo="Juan Perez", pases_asignados=2, documento="12345678"
        )  # 2 extra = 3 en total
        self.url = f"/api/invitados/token/{self.invitado.token}/"

    def payload(self, **extra):
        data = {
            "estado": "confirmado",
            "pases_confirmados": 2,
            "fecha_nacimiento": "1990-05-20",
            "consentimiento": True,
            "acompanantes": [{"nombre_completo": "Ana Perez", "dni": "87654321", "fecha_nacimiento": "2012-01-15"}],
        }
        data.update(extra)
        return data

    def test_confirmacion_guarda_datos_y_pases(self):
        res = self.client.post(self.url, self.payload(), format="json")
        self.assertEqual(res.status_code, 200, res.data)

        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.estado, EstadoInvitado.CONFIRMADO)
        self.assertEqual(self.invitado.pases_confirmados, 2)
        self.assertEqual(self.invitado.dni, "12345678")  # el que cargó el anfitrión
        self.assertEqual(self.invitado.edad, calcular_edad(date(1990, 5, 20)))
        self.assertTrue(self.invitado.tutor.consentimiento)
        self.assertIsNotNone(self.invitado.tutor.consentimiento_en)

        pases = list(self.invitado.pases.order_by("numero"))
        self.assertEqual(len(pases), 2)
        self.assertTrue(pases[0].es_titular)
        self.assertEqual(pases[0].dni, "12345678")
        self.assertEqual(pases[1].nombre_completo, "Ana Perez")
        self.assertEqual(pases[1].dni, "87654321")

    def test_reducir_pases_elimina_sobrantes(self):
        self.client.post(self.url, self.payload(), format="json")
        self.client.post(self.url, self.payload(pases_confirmados=1, acompanantes=[]), format="json")
        self.assertEqual(self.invitado.pases.count(), 1)

    def test_confirmar_requiere_fecha_y_consentimiento_pero_no_dni(self):
        res = self.client.post(self.url, {"estado": "confirmado"}, format="json")
        self.assertEqual(res.status_code, 400)
        for campo in ("fecha_nacimiento", "consentimiento"):
            self.assertIn(campo, res.data["errores"])
        self.assertNotIn("dni", res.data["errores"])

    def test_dni_enviado_no_reemplaza_el_del_anfitrion(self):
        res = self.client.post(self.url, self.payload(dni="99999999"), format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.documento, "12345678")

    def test_dni_invalido(self):
        acomp = [{"nombre_completo": "Ana Perez", "dni": "1234", "fecha_nacimiento": None}]
        res = self.client.post(self.url, self.payload(acompanantes=acomp), format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("acompanantes", res.data["errores"])

    def test_panel_registra_y_edita_dni(self):
        res = self.client.post("/api/invitados/", {"nombre_completo": "Rosa Diaz", "telefono": "987654321",
                                                   "correo": "rosa@correo.com", "dni": "45678912"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual((res.data["dni"], res.data["tipo_doc"]), ("45678912", "DNI"))
        res = self.client.post("/api/invitados/", {"nombre_completo": "X", "dni": "123"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("dni", res.data)

        pasaporte = Invitado.objects.create(nombres="Ana", tipo_doc="Pasaporte", documento="PE1234567")
        res = self.client.patch(f"/api/invitados/{pasaporte.pk}/", {"dni": "", "correo": "a@b.com"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        pasaporte.refresh_from_db()
        self.assertEqual((pasaporte.tipo_doc, pasaporte.documento), ("Pasaporte", "PE1234567"))

    def test_no_excede_pases_asignados(self):
        res = self.client.post(self.url, self.payload(pases_confirmados=4), format="json")
        self.assertEqual(res.status_code, 400)
        res = self.client.post(self.url, self.payload(pases_confirmados=3), format="json")
        self.assertEqual(res.status_code, 200, res.data)

    def test_sin_pases_extra_el_registro_ya_da_un_pase(self):
        inv = Invitado.objects.create(evento=self.evento, nombre_completo="Solo Uno", documento="11112222")
        self.assertEqual((inv.pases_asignados, inv.pases_totales), (0, 1))
        url = f"/api/invitados/token/{inv.token}/"
        sin_pases = self.payload(acompanantes=[])
        sin_pases.pop("pases_confirmados")
        res = self.client.post(url, sin_pases, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["pases_confirmados"], 1)
        res = self.client.post(url, self.payload(pases_confirmados=2), format="json")
        self.assertEqual(res.status_code, 400)

    def test_panel_pases_extra(self):
        datos = {"nombres": "Rosa", "ap_paterno": "Diaz", "telefono": "987654321",
                 "correo": "rosa@correo.com", "dni": "45678912"}
        res = self.client.post("/api/invitados/", datos, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual((res.data["pases_asignados"], res.data["pases_totales"]), (0, 1))
        res = self.client.patch(f"/api/invitados/{res.data['id']}/", {"pases_asignados": 2}, format="json")
        self.assertEqual((res.data["pases_asignados"], res.data["pases_totales"]), (2, 3))
        for malo in (-1, 20):
            res = self.client.post("/api/invitados/", {**datos, "dni": "45678913", "pases_asignados": malo},
                                   format="json")
            self.assertEqual(res.status_code, 400)
            self.assertIn("pases_asignados", res.data)

    def test_rechazo_no_requiere_datos(self):
        res = self.client.post(self.url, {"estado": "rechazado"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.pases_confirmados, 0)


@override_settings(
    MAILTRAP_API_TOKEN="test-token",
    MAILTRAP_SENDER_EMAIL="invitaciones@example.com",
    MAILTRAP_USE_SANDBOX=True,
    MAILTRAP_INBOX_ID="123",
)
class MailtrapServiceTests(TestCase):
    def setUp(self):
        self.invitado = Invitado.objects.create(
            nombre_completo="Juan Perez", correo="juan@example.com", pases_asignados=2
        )

    @patch("api.services.mailtrap_service.requests.post")
    def test_envio_exitoso_registra_envio(self, mock_post):
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"success": True, "message_ids": ["abc-123"]})

        res = enviar_invitacion_correo(self.invitado, base_url="https://xvals.test")

        self.assertTrue(res["success"])
        url = mock_post.call_args.args[0]
        self.assertEqual(url, "https://sandbox.api.mailtrap.io/api/send/123")
        body = mock_post.call_args.kwargs["json"]
        self.assertEqual(body["to"][0]["email"], "juan@example.com")
        self.assertIn(f"https://xvals.test/i/{self.invitado.token}", body["html"])
        self.assertEqual(body["subject"], "Amanda Claribel 👑 te invita a sus XV años ✨")
        self.assertEqual(body["reply_to"], {"email": "invitaciones@example.com"})
        self.assertNotIn("fonts.googleapis.com", body["html"])
        self.assertNotIn("&#847;", body["html"])
        self.assertIn("Hola, Juan Perez", body["html"])
        self.assertIn("ABRIR MI INVITACIÓN", body["html"])
        self.assertIn("Hola, Juan Perez", body["text"])
        self.assertIn("white-space:nowrap", body["html"])

        envio = Envio.objects.get()
        self.assertEqual(envio.canal, Canal.CORREO)
        self.assertEqual(envio.estado, EstadoEnvio.ENVIADO)
        self.assertEqual(envio.proveedor_id, "abc-123")

    def test_nombre_de_la_quinceanera_en_una_linea(self):
        from api.services.mailtrap_service import tamano_nombre, ANCHO_TITULO_PX, ANCHO_TITULO_MOVIL_PX
        corto, _ = tamano_nombre("Amanda")
        self.assertEqual(corto, 42)  # nombres cortos: tamaño máximo
        for nombre in ("Amanda", "Tamara Sangama Juruntu", "María de los Ángeles Fernández Quispe"):
            escritorio, movil = tamano_nombre(nombre)
            # con el ancho de letra estimado, el nombre entra en el ancho disponible
            self.assertLessEqual(len(nombre) * 0.52 * escritorio, ANCHO_TITULO_PX)
            self.assertLessEqual(len(nombre) * 0.52 * movil, ANCHO_TITULO_MOVIL_PX)
        self.assertLess(tamano_nombre("Tamara Sangama Juruntu")[0], 42)


    @patch("api.services.mailtrap_service.requests.post")
    def test_error_de_mailtrap(self, mock_post):
        mock_post.return_value = MagicMock(status_code=401, json=lambda: {"success": False, "errors": ["Unauthorized"]})
        res = enviar_invitacion_correo(self.invitado)
        self.assertFalse(res["success"])
        envio = Envio.objects.get()
        self.assertEqual(envio.estado, EstadoEnvio.FALLIDO)
        self.assertEqual(envio.error_detalle, "Unauthorized")

    @patch("api.services.mailtrap_service.requests.post")
    def test_correo_invalido_no_llama_api(self, mock_post):
        self.invitado.correo = ""
        res = enviar_invitacion_correo(self.invitado)
        self.assertFalse(res["success"])
        self.assertEqual(res["code"], "INVALID_EMAIL")
        mock_post.assert_not_called()

    @override_settings(MAILTRAP_API_TOKEN="")
    def test_sin_configuracion(self):
        res = enviar_invitacion_correo(self.invitado)
        self.assertEqual(res["code"], "CONFIG_MISSING")


@override_settings(
    MAILTRAP_API_TOKEN="env-token",
    MAILTRAP_SENDER_EMAIL="env@example.com",
    MAILTRAP_USE_SANDBOX=True,
    MAILTRAP_INBOX_ID="111",
)
@override_settings(API_REQUIERE_TOKEN=False)
class ConfiguracionCorreoTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def guardar(self, **extra):
        data = {
            "api_token": "panel-token-123456",
            "sender_email": "panel@example.com",
            "sender_name": "XV Amanda",
            "use_sandbox": False,
            "inbox_id": "",
        }
        data.update(extra)
        return self.client.post("/api/correo/config/", data, format="json")

    def test_get_sin_config_usa_env(self):
        res = self.client.get("/api/correo/config/")
        self.assertIsNone(res.data["config"])
        self.assertEqual(res.data["estado"]["source"], "env")
        self.assertTrue(res.data["estado"]["configured"])

    def test_guardar_no_expone_token(self):
        res = self.guardar()
        self.assertEqual(res.status_code, 200, res.data)
        self.assertNotIn("api_token", res.data["config"])
        self.assertTrue(res.data["config"]["has_token"])
        self.assertNotIn("panel-token-123456", str(res.data))
        self.assertEqual(res.data["estado"]["source"], "panel")

    def test_token_vacio_conserva_el_anterior(self):
        self.guardar()
        res = self.guardar(api_token="", sender_name="Otro nombre")
        self.assertEqual(res.status_code, 200, res.data)
        from api.models import ConfiguracionCorreo
        self.assertEqual(ConfiguracionCorreo.objects.get(pk=1).api_token, "panel-token-123456")

    def test_sandbox_requiere_inbox(self):
        res = self.guardar(use_sandbox=True, inbox_id="")
        self.assertEqual(res.status_code, 400)
        self.assertIn("inbox_id", res.data)

    @patch("api.services.mailtrap_service.requests.post")
    def test_config_del_panel_tiene_prioridad(self, mock_post):
        self.guardar()
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"success": True, "message_ids": ["m1"]})
        invitado = Invitado.objects.create(nombre_completo="Ana", correo="ana@example.com")
        enviar_invitacion_correo(invitado)
        self.assertEqual(mock_post.call_args.args[0], "https://send.api.mailtrap.io/api/send")
        self.assertEqual(mock_post.call_args.kwargs["headers"]["Authorization"], "Bearer panel-token-123456")
        self.assertEqual(mock_post.call_args.kwargs["json"]["from"]["email"], "panel@example.com")

    @patch("api.services.mailtrap_service.requests.post")
    def test_correo_de_prueba_marca_verificado(self, mock_post):
        self.guardar()
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"success": True, "message_ids": ["m1"]})
        res = self.client.post("/api/correo/test/", {"destino": "yo@example.com"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data["estado"]["verified"])

    def test_borrar_vuelve_al_env(self):
        self.guardar()
        res = self.client.delete("/api/correo/config/")
        self.assertEqual(res.data["estado"]["source"], "env")


# --------------------------------------------------------------------------- Invitación pública (OTP)

from datetime import timedelta
from django.core.cache import cache
from django.utils import timezone

from api.models import CodigoVerificacion, ConfiguracionPanel, Pase, RespuestaInvitado
from api.services import auth_service, invitacion_service

OTP_FIJO = "123456"


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("api.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("api.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class InvitacionPublicaTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.evento = Evento.objects.create(slug="xv-test", nombre_quinceanera="Amanda")
        self.invitado = Invitado.objects.create(
            evento=self.evento, nombres="María", ap_paterno="Pérez", telefono="+51987654321",
            correo="maria@correo.com", documento="45678912",
        )
        self.base = f"/api/invitacion/{self.invitado.token}/"
        # Toda petición lleva Bearer: la invitación usa el de un cliente de la API
        _, auth, secret = auth_service.crear_cliente("invitacion")
        bearer = self.client.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer.data['access_token']}")

    def verificar(self, canal="whatsapp"):
        self.assertEqual(self.client.post(self.base + "otp/", {"canal": canal}, format="json").status_code, 200)
        res = self.client.post(self.base + "otp/verificar/", {"canal": canal, "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def otp_nuevo(self):
        """Pide y verifica otro OTP (saltando la espera de 30 s entre envíos)."""
        cache.clear()
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(minutes=2))
        return self.verificar()["token"]

    def responder(self, permiso, **datos):
        cuerpo = {"codigo": self.invitado.token, **datos}
        # Cliente aparte: en /respuestas/ el único Bearer es el permiso del OTP
        return APIClient().post("/api/respuestas/", cuerpo, format="json", HTTP_AUTHORIZATION=f"Bearer {permiso}")

    SI = {"asistencia": "si", "edad": "25", "ap_materno": "Sánchez", "consentimiento": "on"}

    def test_canal_confirmacion_elegido_y_guardado_como_preferido(self, mock_otp, mock_correo, mock_waba, _):
        permiso = self.verificar("whatsapp")["token"]
        res = self.responder(permiso, canal_confirmacion="correo", **self.SI)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["confirmacion"], {"canal": "correo", "enviada": True})
        mock_waba.assert_not_called()
        self.assertIn("no incluye pases adicionales", mock_correo.call_args.args[2])
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.canal_preferido, "correo")
        r = RespuestaInvitado.objects.get()
        self.assertEqual((r.verificado_por, r.canal_confirmacion, r.confirmacion_enviada), ("whatsapp", "correo", True))

    def test_sin_canal_usa_el_preferido_y_no_lo_cambia(self, mock_otp, mock_correo, mock_waba, _):
        self.invitado.canal_preferido = "correo"
        self.invitado.save()
        res = self.responder(self.verificar("whatsapp")["token"], asistencia="no")
        self.assertEqual(res.data["confirmacion"], {"canal": "correo", "enviada": True})
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.canal_preferido, "correo")

    def test_sin_canal_ni_preferido_usa_el_del_codigo(self, mock_otp, mock_correo, mock_waba, _):
        res = self.responder(self.verificar("whatsapp")["token"], asistencia="no")
        self.assertEqual(res.data["confirmacion"], {"canal": "whatsapp", "enviada": True})
        self.assertIn("no podrás asistir", mock_waba.call_args.args[1]["mensaje_principal"])
        self.invitado.refresh_from_db()
        self.assertIsNone(self.invitado.canal_preferido)

    def canal_al_abrir(self):
        res = self.client.get(self.base)
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["canal_preferido"]

    def test_canal_preferido_null_si_aun_no_responde(self, *_):
        self.invitado.canal_preferido = "correo"  # p. ej. puesto desde el panel
        self.invitado.save()
        self.assertIsNone(self.canal_al_abrir())

    def test_canal_preferido_al_abrir_es_el_ultimo_elegido(self, *_):
        self.responder(self.verificar("whatsapp")["token"], canal_confirmacion="correo", **self.SI)
        self.assertEqual(self.canal_al_abrir(), "correo")
        # Un "no" con canal_confirmacion también lo cambia
        res = self.responder(self.otp_nuevo(), asistencia="no", canal_confirmacion="whatsapp")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.canal_al_abrir(), "whatsapp")

    def test_canal_preferido_sin_preferencia_usa_el_verificado(self, *_):
        self.responder(self.verificar("correo")["token"], asistencia="no")
        self.invitado.refresh_from_db()
        self.assertIsNone(self.invitado.canal_preferido)
        self.assertEqual(self.canal_al_abrir(), "correo")

    def test_canal_preferido_nunca_un_medio_sin_dato(self, *_):
        self.responder(self.verificar("whatsapp")["token"], canal_confirmacion="correo", **self.SI)
        Invitado.objects.filter(pk=self.invitado.pk).update(correo="")
        self.assertEqual(self.canal_al_abrir(), "whatsapp")
        Invitado.objects.filter(pk=self.invitado.pk).update(telefono="")
        self.assertIsNone(self.canal_al_abrir())

    def test_datos_registrados_y_si_sin_formulario_reutiliza_la_confirmacion(self, *_):
        self.assertFalse(self.client.get(self.base).data["datos_registrados"])
        datos = {**self.SI, "edad": "31", "alergias": "Mariscos", "mensaje": "¡Felices quince!"}
        self.assertEqual(self.responder(self.verificar()["token"], **datos).status_code, 201)
        self.assertTrue(self.client.get(self.base).data["datos_registrados"])
        self.assertEqual(self.responder(self.otp_nuevo(), asistencia="no").status_code, 201)
        self.assertTrue(self.client.get(self.base).data["datos_registrados"])  # el "no" no los borra
        res = self.responder(self.otp_nuevo(), asistencia="si")  # "¡Sí podré asistir!" sin formulario
        self.assertEqual(res.status_code, 201, res.data)
        r = RespuestaInvitado.objects.first()
        self.assertEqual((r.asistencia, r.edad, r.alergias, r.mensaje, r.consentimiento),
                         ("si", 31, "Mariscos", "¡Felices quince!", "on"))
        self.invitado.refresh_from_db()
        self.assertEqual((self.invitado.estado, self.invitado.edad), ("confirmado", 31))

    def test_si_sin_datos_ni_confirmacion_anterior_es_400(self, *_):
        self.responder(self.verificar()["token"], asistencia="no")
        res = self.responder(self.otp_nuevo(), asistencia="si")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(RespuestaInvitado.objects.count(), 1)

    def test_confirmar_con_otro_apellido_materno_lo_actualiza(self, *_):
        self.invitado.ap_materno = "Sánchez"
        self.invitado.save()
        res = self.responder(self.verificar()["token"], **{**self.SI, "ap_materno": "Salazar"})
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.client.get(self.base).data["invitado"]["ap_materno"], "Salazar")
    def test_si_whatsapp_falla_sale_por_correo(self, mock_otp, mock_correo, mock_waba, _):
        mock_waba.return_value = {"success": False, "error": "x"}
        res = self.responder(self.verificar()["token"], canal_confirmacion="whatsapp", **self.SI)
        self.assertEqual(res.data["confirmacion"], {"canal": "correo", "enviada": True})
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.canal_preferido, "whatsapp")  # la preferencia no cambia por el respaldo

    def test_si_ningun_canal_sale_enviada_false(self, mock_otp, mock_correo, mock_waba, _):
        mock_waba.return_value = {"success": False, "error": "x"}
        permiso = self.verificar()["token"]
        ConfiguracionPanel.objects.create(pk=1, correo_obligatorio=False)  # sin correo y sin pedírselo
        Invitado.objects.filter(pk=self.invitado.pk).update(correo="")
        res = self.responder(permiso, canal_confirmacion="whatsapp", **self.SI)
        self.assertEqual(res.data["confirmacion"], {"canal": "whatsapp", "enviada": False})

    def test_canal_confirmacion_invalido_o_sin_dato_400_sin_gastar_permiso(self, *mocks):
        permiso = self.verificar()["token"]
        res = self.responder(permiso, canal_confirmacion="sms", **self.SI)
        self.assertEqual(res.status_code, 400)
        self.assertIn("canal_confirmacion", res.data["errores"])
        ConfiguracionPanel.objects.create(pk=1, correo_obligatorio=False)  # sin correo y sin pedírselo
        Invitado.objects.filter(pk=self.invitado.pk).update(correo="")
        res = self.responder(permiso, canal_confirmacion="correo", **self.SI)
        self.assertEqual(res.status_code, 400)
        self.assertIn("canal_confirmacion", res.data["errores"])
        self.assertEqual(self.responder(permiso, **self.SI).status_code, 201)

    def test_get_publico_sin_datos_sensibles(self, *mocks):
        res = self.client.get(self.base)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["invitado"], {"nombres": "María", "ap_paterno": "Pérez", "ap_materno": None})
        self.assertEqual(res.data["contacto"], {"whatsapp": "*** *** 321", "correo": "ma***@correo.com"})
        self.assertIsNone(res.data["respuesta"])
        self.assertNotIn("45678912", str(res.data))
        self.assertNotIn("987654321", str(res.data))

    def test_anulada_404_y_vencida_410(self, *mocks):
        self.assertEqual(self.client.get("/api/invitacion/no-existe/").status_code, 404)
        self.invitado.vence = timezone.now() - timedelta(minutes=1)
        self.invitado.save()
        self.assertEqual(self.client.get(self.base).status_code, 410)
        self.invitado.activa = False
        self.invitado.save()
        self.assertEqual(self.client.get(self.base).status_code, 404)

    def test_otp_hasheado_y_reenvio_429(self, *mocks):
        res = self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")
        self.assertEqual(res.data, {"reenviar_en": 30, "expira_en": 300})
        self.assertNotEqual(CodigoVerificacion.objects.get().hash, OTP_FIJO)
        res = self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")
        self.assertEqual(res.status_code, 429)
        self.assertGreater(res.data["reenviar_en"], 0)

    def test_canal_sin_dato_400(self, *mocks):
        self.invitado.correo = ""
        self.invitado.save()
        self.assertEqual(self.client.post(self.base + "otp/", {"canal": "correo"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(self.base + "otp/", {"canal": "sms"}, format="json").status_code, 400)

    def test_verificar_devuelve_permiso_y_datos(self, *mocks):
        data = self.verificar()
        self.assertEqual(data["expira_en"], 1800)
        self.assertEqual(data["datos"], {
            "tipo_doc": "DNI", "documento": "45678912", "correo": "maria@correo.com", "telefono": "987654321",
        })
        self.assertIsNone(data["respuesta"])
        self.assertTrue(CodigoVerificacion.objects.get().usado)

    def test_otp_incorrecto_cuenta_intentos_y_bloquea(self, *mocks):
        self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")
        for restantes in (4, 3, 2, 1):
            res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": "000000"}, format="json")
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.data["intentos_restantes"], restantes)
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": "000000"}, format="json")
        self.assertEqual(res.status_code, 429)
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.status_code, 410)

    def test_otp_vencido_410(self, *mocks):
        self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")
        CodigoVerificacion.objects.update(expira=timezone.now() - timedelta(seconds=1))
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.status_code, 410)

    def test_respuesta_sin_permiso_401(self, *mocks):
        self.assertEqual(self.responder("falso", asistencia="no").status_code, 401)
        otro = Invitado.objects.create(nombres="Otro", telefono="+51911111111")
        permiso = self.verificar()["token"]
        res = APIClient().post("/api/respuestas/", {"codigo": otro.token, "asistencia": "no"}, format="json",
                               HTTP_AUTHORIZATION=f"Bearer {permiso}")
        self.assertEqual(res.status_code, 401)

    def test_confirmar_solo_toca_pase_titular(self, *mocks):
        Pase.objects.create(invitado=self.invitado, numero=2, nombre_completo="Acompañante")
        permiso = self.verificar()["token"]
        res = self.responder(permiso, asistencia="si", edad="25", ap_materno="Gómez",
                             alergias="Vegetariana", consentimiento="on", mensaje="¡Felicidades!")
        self.assertEqual(res.status_code, 201, res.data)

        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.estado, EstadoInvitado.CONFIRMADO)
        self.assertEqual(self.invitado.ap_materno, "Gómez")
        self.assertEqual(self.invitado.edad, 25)
        self.assertEqual(self.invitado.pases_confirmados, 0)  # lo calcula el panel
        self.assertEqual(sorted(self.invitado.pases.values_list("numero", flat=True)), [1, 2])
        self.assertTrue(self.invitado.pases.get(numero=1).es_titular)
        r = RespuestaInvitado.objects.get()
        self.assertEqual((r.verificado_por, r.consentimiento), ("whatsapp", "on"))

        # Con un OTP nuevo: volver a confirmar → 409; rechazar → solo borra el pase 1
        permiso = self.otp_nuevo()
        self.assertEqual(self.responder(permiso, asistencia="si", edad="25", consentimiento="on").status_code, 409)
        self.assertEqual(self.responder(permiso, asistencia="no").status_code, 201)
        self.assertEqual(list(self.invitado.pases.values_list("numero", flat=True)), [2])
        self.assertEqual(RespuestaInvitado.objects.count(), 2)

        res = self.client.get(self.base)
        self.assertEqual(res.data["respuesta"]["asistencia"], "no")

    def test_validaciones_de_respuesta(self, *mocks):
        permiso = self.verificar()["token"]
        casos = [
            {"asistencia": "si", "consentimiento": "on", "ap_materno": "Gómez"},                # falta edad
            {"asistencia": "si", "edad": "25", "consentimiento": "on"},                         # falta ap_materno
            {"asistencia": "si", "edad": "25", "ap_materno": "Gómez"},                          # falta consentimiento
            {"asistencia": "si", "edad": "12", "ap_materno": "Gómez", "consentimiento": "on"},  # menor sin tutor
            {"asistencia": "si", "edad": "25", "ap_materno": "G0mez", "consentimiento": "on"},
            {"asistencia": "si", "edad": "25", "ap_materno": "Gómez", "consentimiento": "on", "alergias": "x" * 121},
        ]
        for caso in casos:
            self.assertEqual(self.responder(permiso, **caso).status_code, 400, caso)

    def test_menor_con_tutor(self, *mocks):
        permiso = self.verificar()["token"]
        res = self.responder(permiso, asistencia="si", edad="12", ap_materno="Gómez", consentimiento="tutor",
                             tutor_parentesco="Madre", tutor_nombre="Rosa Gómez", tutor_dni="12345678")
        self.assertEqual(res.status_code, 201, res.data)
        self.invitado.refresh_from_db()
        tutor = self.invitado.tutor
        self.assertEqual((tutor.parentesco, tutor.nombre, tutor.dni), ("Madre", "Rosa Gómez", "12345678"))
        self.assertTrue(tutor.consentimiento)

    def test_panel_protegido(self, *mocks):
        # El Bearer de cliente no alcanza para el panel (403); sin Bearer, 401
        self.assertEqual(self.client.get("/api/invitados/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/invitados/token/{self.invitado.token}/").status_code, 403)
        self.client.credentials()
        self.assertEqual(self.client.get("/api/invitados/").status_code, 401)

    def test_invitacion_sin_bearer_401(self, *mocks):
        self.client.credentials()
        self.assertEqual(self.client.get(self.base).status_code, 401)
        self.assertEqual(self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json").status_code, 401)
        self.client.credentials(HTTP_AUTHORIZATION="Bearer inventado")
        self.assertEqual(self.client.get(self.base).status_code, 401)

    def test_otp_usado_no_sirve_otra_vez(self, *mocks):
        self.verificar()
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.status_code, 410)

    def test_permiso_vencido_en_asistire_y_no_asistire(self, *mocks):
        import time as _time
        permiso = self.verificar()["token"]
        mas_tarde = _time.time() + 1801  # el permiso dura 30 min
        with patch("django.core.signing.time.time", return_value=mas_tarde):
            for datos in ({"asistencia": "si", "edad": "25", "ap_materno": "Gómez", "consentimiento": "on"},
                          {"asistencia": "no"}):
                res = self.responder(permiso, **datos)
                self.assertEqual(res.status_code, 401, datos)
                self.assertEqual(res.data["motivo"], "permiso_vencido")
                self.assertEqual(res.data["advertencia"], "Tu código OTP ya venció. Pide uno nuevo para enviar tu respuesta.")
                self.assertTrue(res.data["pedir_otp"])
                self.assertEqual(res.data["contacto"]["whatsapp"], "*** *** 321")
        self.assertFalse(RespuestaInvitado.objects.exists())  # no se guardó nada

        # Con un OTP nuevo vuelve a funcionar
        nuevo = self.otp_nuevo()
        self.assertEqual(self.responder(nuevo, asistencia="no").status_code, 201)

    def test_el_otp_vence_al_enviar_la_respuesta(self, *mocks):
        permiso = self.verificar()["token"]
        res = self.responder(permiso, asistencia="no", mensaje="¡Felicidades!")
        self.assertEqual(res.status_code, 201)
        self.assertFalse(res.data["otp_vigente"])

        # El mismo permiso ya no sirve, ni para "si" ni para "no"
        for datos in ({"asistencia": "no"},
                      {"asistencia": "si", "edad": "25", "ap_materno": "Gómez", "consentimiento": "on"}):
            res = self.responder(permiso, **datos)
            self.assertEqual(res.status_code, 401, datos)
            self.assertEqual(res.data["motivo"], "permiso_usado")
            self.assertTrue(res.data["pedir_otp"])
        self.assertEqual(RespuestaInvitado.objects.count(), 1)

        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {permiso}")
        self.assertEqual(c.get(self.base + "permiso/").data["motivo"], "permiso_usado")

        # Con un OTP nuevo puede cambiar su respuesta
        nuevo = self.otp_nuevo()
        res = self.responder(nuevo, asistencia="si", edad="25", ap_materno="Gómez", consentimiento="on")
        self.assertEqual(res.status_code, 201, res.data)

    def test_error_de_validacion_no_gasta_el_otp(self, *mocks):
        permiso = self.verificar()["token"]
        self.assertEqual(self.responder(permiso, asistencia="si").status_code, 400)  # falta edad, etc.
        res = self.responder(permiso, asistencia="si", edad="25", ap_materno="Gómez", consentimiento="on")
        self.assertEqual(res.status_code, 201, res.data)

    def test_motivos_de_permiso(self, *mocks):
        self.assertEqual(self.responder("", asistencia="no").data["motivo"], "permiso_falta")
        self.assertEqual(self.responder("abc:def", asistencia="no").data["motivo"], "permiso_invalido")

    def test_consultar_permiso_antes_de_enviar(self, *mocks):
        import time as _time
        permiso = self.verificar()["token"]
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {permiso}")
        res = c.get(self.base + "permiso/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["valido"], res.data["canal"]), (True, "whatsapp"))
        self.assertGreater(res.data["expira_en"], 1790)
        with patch("django.core.signing.time.time", return_value=_time.time() + 1801):
            res = c.get(self.base + "permiso/")
        self.assertEqual((res.status_code, res.data["motivo"]), (401, "permiso_vencido"))

    def test_respuesta_guarda_consentimiento_en_tutor(self, *mocks):
        permiso = self.verificar()["token"]
        self.responder(permiso, asistencia="si", edad="25", ap_materno="Gómez", consentimiento="on")
        tutor = self.invitado.tutor
        self.assertTrue(tutor.consentimiento)
        self.assertEqual((tutor.dni, tutor.nombre, tutor.parentesco), ("", "", ""))

    def test_enmascarado(self, *mocks):
        self.assertEqual(invitacion_service.enmascarar_correo("maria.perez@correo.com"), "ma*********@correo.com")
        self.assertIsNone(invitacion_service.enmascarar_correo(""))


@override_settings(API_REQUIERE_TOKEN=True)
class LoginPanelTests(TestCase):
    def setUp(self):
        cache.clear()
        from django.contrib.auth.models import User
        User.objects.create_user("admin", password="clave-segura-123")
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


@override_settings(API_REQUIERE_TOKEN=True)
class ClienteApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.cliente, self.auth, self.secret = auth_service.crear_cliente("invitacion")
        self.inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz")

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


@override_settings(WHATSAPP_API_URL="https://api-whatsapp.test", WHATSAPP_API_KEY="clave",
                   WHATSAPP_INSTANCE="inst123", WHATSAPP_OTP_APP="XVals")
class WhatsAppOtpTests(TestCase):
    @patch("api.services.waba_service.requests.post")
    def test_envia_por_api_prime_code(self, mock_post):
        import json as _json
        from api.services.waba_service import enviar_codigo_otp_waba
        mock_post.return_value = MagicMock(status_code=201, json=lambda: {"key": {"id": "ABC"}, "status": "PENDING"})
        inv = Invitado(nombres="Ana", telefono="+51901981127")
        res = enviar_codigo_otp_waba(inv, "735581", timezone.now() + timedelta(minutes=5))

        self.assertEqual(res, {"success": True, "wamid": "ABC"})
        self.assertEqual(mock_post.call_args.args[0], "https://api-whatsapp.test/message/sendText/inst123")
        self.assertEqual(mock_post.call_args.kwargs["headers"]["apiKey"], "clave")
        body = _json.loads(mock_post.call_args.kwargs["data"].decode("utf-8"))
        self.assertEqual(body["number"], "51901981127")
        self.assertIn("*735581*", body["text"])
        self.assertIn("Vence en *5 minutos*", body["text"])
        self.assertIn("*XVals*", body["text"])

    @patch("api.services.waba_service.requests.post")
    def test_error_de_la_api(self, mock_post):
        from api.services.waba_service import enviar_codigo_otp_waba
        mock_post.return_value = MagicMock(
            status_code=400, json=lambda: {"status": 400, "error": "Bad Request", "response": {"message": ["no existe"]}})
        res = enviar_codigo_otp_waba(Invitado(telefono="+51901981127"), "1", timezone.now() + timedelta(minutes=5))
        self.assertEqual((res["success"], res["code"], res["error"]), (False, "400", "no existe"))

    @override_settings(WHATSAPP_API_KEY="")
    def test_sin_configurar(self):
        from api.services.waba_service import enviar_codigo_otp_waba
        res = enviar_codigo_otp_waba(Invitado(telefono="+51901981127"), "1", timezone.now())
        self.assertEqual(res["code"], "CONFIG_MISSING")


@override_settings(API_REQUIERE_TOKEN=False)
class ObligatoriosTests(TestCase):
    def test_registro_exige_campos(self):
        res = APIClient().post("/api/invitados/", {"nombres": "Ana"}, format="json")
        self.assertEqual(res.status_code, 400)
        for campo in ("ap_paterno", "documento", "correo", "telefono"):  # correo/telefono: falta al menos uno
            self.assertIn(campo, res.data)

    def test_editar_no_deja_vaciar(self):
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="a@b.com", telefono="+51900000000",
                                      documento="12345678")
        res = APIClient().patch(f"/api/invitados/{inv.pk}/", {"correo": "", "dni": ""}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("correo", res.data)
        self.assertIn("dni", res.data)


@override_settings(API_REQUIERE_TOKEN=False)
class ConfiguracionCamposTests(TestCase):
    """`/api/configuracion/`: activar y marcar como obligatorios DNI, apellido materno, correo y celular."""
    BASE = {"nombres": "Ana", "ap_paterno": "Ruiz"}

    def setUp(self):
        self.client = APIClient()

    def configurar(self, **campos):
        res = self.client.patch("/api/configuracion/", campos, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def test_por_defecto(self):
        data = self.client.get("/api/configuracion/").data
        self.assertEqual(
            {k: v for k, v in data.items() if k.endswith(("_activo", "_obligatorio"))},
            {"dni_activo": True, "dni_obligatorio": True, "ap_materno_activo": True,
             "ap_materno_obligatorio": False, "correo_obligatorio": True, "telefono_obligatorio": True},
        )

    def test_correo_o_celular_al_menos_uno_obligatorio(self):
        res = self.client.patch("/api/configuracion/", {"correo_obligatorio": False, "telefono_obligatorio": False},
                                format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("contacto", res.data)
        # Válidas: solo celular obligatorio, solo correo obligatorio, o los dos
        self.configurar(correo_obligatorio=False, telefono_obligatorio=True)
        self.configurar(correo_obligatorio=True, telefono_obligatorio=False)
        self.configurar(correo_obligatorio=True, telefono_obligatorio=True)

    def test_correo_y_celular_no_se_pueden_desactivar(self):
        data = self.configurar(correo_activo=False, telefono_activo=False)  # se ignoran
        self.assertNotIn("correo_activo", data)
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
                                      telefono="+51987654321", documento="12345678")
        detalle = self.client.get(f"/api/invitados/{inv.pk}/").data
        self.assertEqual((detalle["correo"], detalle["telefono"]), ("ana@test.com", "+51987654321"))

    def test_obligatorios_segun_configuracion(self):
        self.configurar(correo_obligatorio=False, ap_materno_obligatorio=True, dni_obligatorio=False)
        res = self.client.post("/api/invitados/", {**self.BASE, "telefono": "987654321"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(set(res.data), {"ap_materno"})  # DNI y correo opcionales; materno obligatorio
        res = self.client.post("/api/invitados/", {**self.BASE, "telefono": "987654321", "ap_materno": "Soto"},
                               format="json")
        self.assertEqual(res.status_code, 201, res.data)
        res = self.client.post("/api/invitados/", {**self.BASE, "ap_materno": "Soto"}, format="json")
        self.assertEqual(set(res.data), {"telefono"})

    def test_campo_inactivo_se_oculta_se_ignora_y_no_se_borra(self):
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", ap_materno="Soto", correo="ana@test.com",
                                      telefono="+51987654321", documento="12345678")
        self.configurar(dni_activo=False, ap_materno_activo=False)
        detalle = self.client.get(f"/api/invitados/{inv.pk}/").data
        self.assertEqual((detalle["dni"], detalle["ap_materno"], detalle["nombre_completo"]),
                         (None, None, "Ana Ruiz"))
        self.assertEqual(self.client.get("/api/invitados/?search=12345678").data, [])
        self.assertEqual(self.client.get("/api/invitados/?search=Soto").data, [])
        # Lo que llegue se ignora, aunque sea inválido o vacío
        res = self.client.patch(f"/api/invitados/{inv.pk}/", {"dni": "123", "ap_materno": ""}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        inv.refresh_from_db()
        self.assertEqual((inv.documento, inv.ap_materno), ("12345678", "Soto"))
        # Al reactivar vuelve a verse
        self.configurar(dni_activo=True, ap_materno_activo=True)
        detalle = self.client.get(f"/api/invitados/{inv.pk}/").data
        self.assertEqual((detalle["dni"], detalle["ap_materno"]), ("12345678", "Soto"))

    def test_obligatorio_se_recupera_al_reactivar(self):
        self.configurar(dni_activo=False)
        self.assertTrue(self.client.get("/api/configuracion/").data["dni_obligatorio"])  # guardado, sin efecto
        res = self.client.post("/api/invitados/", {**self.BASE, "correo": "a@b.com", "telefono": "987654321"},
                               format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.configurar(dni_activo=True)
        res = self.client.post("/api/invitados/", {**self.BASE, "correo": "c@d.com", "telefono": "987654322"},
                               format="json")
        self.assertIn("documento", res.data)

    def test_importar_y_exportar_segun_configuracion(self):
        from io import BytesIO
        from openpyxl import load_workbook
        self.configurar(dni_activo=False, ap_materno_activo=False, telefono_obligatorio=False)
        hoja = load_workbook(BytesIO(self.client.get("/api/invitados/exportar/").content)).active
        self.assertEqual([c.value for c in hoja[1]], ["NOMBRE", "APELLIDO PATERNO", "CORREO", "TELEFONO"])
        filas = [{"fila": 2, **self.BASE, "correo": "a@b.com", "dni": "12345678", "ap_materno": "X"}]
        res = self.client.post("/api/invitados/importar/", {"filas": filas}, format="json")
        self.assertEqual(res.data["importados"], 1, res.data)
        inv = Invitado.objects.get()
        self.assertEqual((inv.documento, inv.ap_materno), ("", ""))  # inactivos: no se guardan
        res = self.client.post("/api/invitados/importar/", {"filas": filas}, format="json")
        self.assertEqual(len(res.data["omitidos"]), 1)  # mismo nombre y correo


@override_settings(API_REQUIERE_TOKEN=True)
class AccesoClienteTests(TestCase):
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
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz")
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


@override_settings(API_REQUIERE_TOKEN=True)
class BearerLargoTests(TestCase):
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


class EnlacesInvitacionTests(TestCase):
    def test_siempre_https_con_el_dominio_de_la_invitacion(self):
        from api.services.enlaces import enlace_invitacion
        with self.settings(INVITACION_BASE_URL="https://xvals.net"):
            self.assertEqual(enlace_invitacion("abc"), "https://xvals.net/i/abc")
        with self.settings(INVITACION_BASE_URL="http://xvals.net/"):
            self.assertEqual(enlace_invitacion("abc"), "https://xvals.net/i/abc")   # http → https
        with self.settings(INVITACION_BASE_URL="xvals.net"):
            self.assertEqual(enlace_invitacion("abc"), "https://xvals.net/i/abc")
        with self.settings(INVITACION_BASE_URL="http://localhost:5173"):
            self.assertEqual(enlace_invitacion("abc"), "http://localhost:5173/i/abc")  # desarrollo

    @override_settings(API_REQUIERE_TOKEN=False, INVITACION_BASE_URL="https://xvals.net")
    def test_el_panel_recibe_el_enlace_completo(self):
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz")
        res = APIClient().get(f"/api/invitados/{inv.pk}/")
        self.assertEqual(res.data["enlace_invitacion"], f"https://xvals.net/i/{inv.token}")


@override_settings(INVITACION_BASE_URL="https://xvals.net", WABA_IMAGEN_CABECERA_URL="https://cdn.test/wsp.jpg")
class PlantillaWhatsAppTests(TestCase):
    def setUp(self):
        from datetime import date, time as hora
        from api.models import ConfiguracionWABA
        ConfiguracionWABA.objects.create(phone_number_id="111", access_token="tok", template_name="invitacion_xv",
                                         language_code="es")
        evento = Evento.objects.create(slug="xv-amanda", nombre_quinceanera="Amanda Claribel",
                                       fecha=date(2026, 12, 20), hora=hora(17, 0),
                                       lugar_nombre="Villa Paliperro", lugar_direccion="Tarapoto",
                                       codigo_vestimenta="Elegante")
        self.inv = Invitado.objects.create(evento=evento, nombres="Jhosep Marcelo", ap_paterno="Gómez",
                                           telefono="+51965938082")

    @patch("api.services.waba_service.requests.post")
    def test_envia_las_6_variables_y_el_boton_con_el_token(self, mock_post):
        from api.services.waba_service import enviar_invitacion_waba
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "wamid.X"}]})
        # el base_url que manda el panel ya no cambia el dominio
        res = enviar_invitacion_waba(self.inv)
        self.assertTrue(res["success"], res)

        plantilla = mock_post.call_args.kwargs["json"]["template"]
        self.assertEqual((plantilla["name"], plantilla["language"]["code"]), ("invitacion_xv", "es"))
        cabecera, cuerpo, boton = plantilla["components"]
        self.assertEqual(cabecera["parameters"][0]["image"]["link"], "https://cdn.test/wsp.jpg")
        self.assertEqual([p["text"] for p in cuerpo["parameters"]], [
            "Jhosep Gómez",
            "Amanda Claribel",
            "domingo 20 de diciembre de 2026, 5:00 p. m.",
            "Villa Paliperro, Tarapoto",
            "Elegante",
            f"https://xvals.net/i/{self.inv.token}",
        ])
        self.assertEqual((boton["type"], boton["sub_type"], boton["index"]), ("button", "url", "0"))
        self.assertEqual(boton["parameters"][0]["text"], self.inv.token)

    @patch("api.services.waba_service.requests.post")
    def test_sin_datos_del_evento_no_manda_variables_vacias(self, mock_post):
        from api.services.waba_service import enviar_invitacion_waba
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "wamid.X"}]})
        evento = self.inv.evento
        evento.fecha = None
        evento.lugar_nombre = ""
        evento.lugar_direccion = ""
        evento.codigo_vestimenta = "  Elegante\n sport  "
        evento.save()
        enviar_invitacion_waba(self.inv)
        textos = [p["text"] for p in mock_post.call_args.kwargs["json"]["template"]["components"][1]["parameters"]]
        self.assertEqual(textos[2:5], ["Por confirmar", "Por confirmar", "Elegante sport"])
        self.assertTrue(all(t and "\n" not in t for t in textos))


class DefinicionPlantillaWabaTests(TestCase):
    @override_settings(INVITACION_BASE_URL="https://xvals.net")
    def test_boton_dinamico_y_reglas_de_meta(self):
        import re
        from api.management.commands.plantilla_waba import definicion_plantilla
        d = definicion_plantilla("HANDLE")
        cabecera, cuerpo, pie, botones = d["components"]
        self.assertEqual((d["name"], d["language"], d["category"]), ("invitacion_xv", "es", "MARKETING"))
        self.assertNotIn("código", cuerpo["text"])  # Meta lo toma como AUTHENTICATION y lo rechaza
        self.assertEqual(cabecera["example"]["header_handle"], ["HANDLE"])
        boton = botones["buttons"][0]
        self.assertEqual(boton["url"], "https://xvals.net/i/{{1}}")
        self.assertTrue(boton["example"][0].startswith("https://xvals.net/i/"))
        self.assertEqual(boton["text"], "Confirmar asistencia")
        # 6 variables en orden; el cuerpo no empieza ni termina con una variable; límites de Meta
        self.assertEqual(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"]), ["1", "2", "3", "4", "5", "6"])
        self.assertFalse(cuerpo["text"].startswith("{{") or cuerpo["text"].endswith("}}"))
        self.assertLessEqual(len(cuerpo["text"]), 1024)
        self.assertLessEqual(len(pie["text"]), 60)
        self.assertLessEqual(len(boton["text"]), 25)
        self.assertEqual(len(cuerpo["example"]["body_text"][0]), 6)


@override_settings(INVITACION_BASE_URL="https://xvals.net", WABA_IMAGEN_CABECERA_URL="https://cdn.test/wsp.jpg")
class PlantillaBreveTests(TestCase):
    def test_definicion_sin_fecha_lugar_ni_vestimenta(self):
        import re
        from api.management.commands.plantilla_waba import definicion_plantilla
        d = definicion_plantilla("H", "invitacion_xv_breve", formato="breve")
        cuerpo = d["components"][1]
        self.assertEqual(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"]), ["1", "2", "3"])
        for palabra in ("Cuándo", "Dónde", "Vestimenta", "código"):
            self.assertNotIn(palabra, cuerpo["text"])
        self.assertFalse(cuerpo["text"].endswith("}}"))
        self.assertEqual(len(cuerpo["example"]["body_text"][0]), 3)
        self.assertEqual(d["components"][3]["buttons"][0]["url"], "https://xvals.net/i/{{1}}")

    @patch("api.services.waba_service.requests.post")
    def test_envio_con_la_breve_manda_3_variables(self, mock_post):
        from api.models import ConfiguracionWABA
        from api.services.waba_service import enviar_invitacion_waba
        ConfiguracionWABA.objects.create(phone_number_id="1", access_token="t",
                                         template_name="invitacion_xv_breve", language_code="es")
        evento = Evento.objects.create(slug="xv", nombre_quinceanera="Amanda Claribel")
        inv = Invitado.objects.create(evento=evento, nombres="Jhosep Marcelo", ap_paterno="Gómez",
                                      telefono="+51965938082")
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "w"}]})
        self.assertTrue(enviar_invitacion_waba(inv)["success"])
        plantilla = mock_post.call_args.kwargs["json"]["template"]
        self.assertEqual(plantilla["name"], "invitacion_xv_breve")
        self.assertEqual([p["text"] for p in plantilla["components"][1]["parameters"]],
                         ["Jhosep Gómez", "Amanda Claribel", f"https://xvals.net/i/{inv.token}"])
        self.assertEqual(plantilla["components"][2]["parameters"][0]["text"], inv.token)
        chat = inv.mensajes_chat.get().texto
        self.assertNotIn("Cuándo", chat)


@override_settings(INVITACION_BASE_URL="https://www.xvals.net", WABA_IMAGEN_CABECERA_URL="https://cdn.test/wsp.jpg")
class PlantillaOficialTests(TestCase):
    def test_definicion_empieza_con_invitacion_oficial(self):
        import re
        from api.management.commands.plantilla_waba import definicion_plantilla
        d = definicion_plantilla("H", "invitacion_xv_oficial", formato="oficial")
        cuerpo = d["components"][1]
        self.assertTrue(cuerpo["text"].startswith("✨ Invitación Oficial — XV de {{1}} ✨"))
        self.assertEqual(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"]), ["1", "2", "3"])
        for palabra in ("Cuándo", "Dónde", "Vestimenta", "código", "pase"):
            self.assertNotIn(palabra, cuerpo["text"])
        self.assertEqual(len(cuerpo["example"]["body_text"][0]), 3)
        self.assertEqual(d["components"][3]["buttons"][0]["url"], "https://www.xvals.net/i/{{1}}")

    @patch("api.services.waba_service.requests.post")
    def test_envio_con_la_oficial(self, mock_post):
        from api.models import ConfiguracionWABA
        from api.services.waba_service import enviar_invitacion_waba
        ConfiguracionWABA.objects.create(phone_number_id="1", access_token="t",
                                         template_name="invitacion_xv_oficial", language_code="es")
        evento = Evento.objects.create(slug="xv", nombre_quinceanera="Amanda Claribel")
        inv = Invitado.objects.create(evento=evento, nombres="Jhosep Marcelo", ap_paterno="Gómez",
                                      telefono="+51965938082")
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "w"}]})
        self.assertTrue(enviar_invitacion_waba(inv)["success"])
        plantilla = mock_post.call_args.kwargs["json"]["template"]
        self.assertEqual([p["text"] for p in plantilla["components"][1]["parameters"]],
                         ["Amanda Claribel", "Jhosep Gómez", f"https://www.xvals.net/i/{inv.token}"])
        self.assertTrue(inv.mensajes_chat.get().texto.startswith("✨ Invitación Oficial — XV de Amanda Claribel ✨"))


class ConfirmacionSinPasesExtraTests(TestCase):
    @patch("api.services.invitacion_service.enviar_correo_simple")
    def test_correo_de_confirmacion_avisa_que_no_hay_pases_extra(self, mock_correo):
        from api.models import Asistencia
        mock_correo.return_value = {"success": True}
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com")
        invitacion_service._confirmar_al_invitado(inv, MagicMock(asistencia=Asistencia.SI), Canal.CORREO)
        texto = mock_correo.call_args.args[2]
        self.assertIn("no incluye pases adicionales", texto)

    @patch("api.services.invitacion_service.enviar_correo_simple")
    def test_con_pases_extra_el_correo_los_menciona(self, mock_correo):
        from api.models import Asistencia
        mock_correo.return_value = {"success": True}
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com", pases_asignados=2)
        invitacion_service._confirmar_al_invitado(inv, MagicMock(asistencia=Asistencia.SI), Canal.CORREO)
        texto = mock_correo.call_args.args[2]
        self.assertNotIn("no incluye pases adicionales", texto)
        self.assertIn("2 pase(s) adicional(es)", texto)


@override_settings(API_REQUIERE_TOKEN=False)
class DniOpcionalTests(TestCase):
    """`ConfiguracionPanel.solicitar_dni`: el panel decide si el DNI se pide; desactivarlo no lo borra."""
    DATOS = {"nombres": "Rosa", "ap_paterno": "Diaz", "telefono": "987654321", "correo": "rosa@correo.com"}

    def setUp(self):
        self.client = APIClient()
        self.con_dni = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
                                               documento="12345678")
        Pase = self.con_dni.pases.model
        Pase.objects.create(invitado=self.con_dni, numero=1, es_titular=True, dni="12345678")

    def desactivar(self):
        res = self.client.patch("/api/configuracion/", {"solicitar_dni": False}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(res.data["solicitar_dni"])

    def test_por_defecto_se_pide(self):
        self.assertTrue(self.client.get("/api/configuracion/").data["solicitar_dni"])
        res = self.client.post("/api/invitados/", self.DATOS, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("documento", res.data)

    def test_desactivado_no_se_pide_ni_se_muestra_pero_no_se_borra(self):
        self.desactivar()
        res = self.client.post("/api/invitados/", {**self.DATOS, "dni": "123"}, format="json")  # se ignora
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Invitado.objects.get(pk=res.data["id"]).documento, "")

        detalle = self.client.get(f"/api/invitados/{self.con_dni.pk}/").data
        self.assertEqual((detalle["dni"], detalle["documento"], detalle["tipo_doc"]), (None, None, None))
        self.assertIsNone(detalle["pases"][0]["dni"])
        lista = self.client.get("/api/invitados/").data
        self.assertTrue(all(i["dni"] is None for i in lista))
        self.assertEqual(self.client.get("/api/invitados/?search=12345678").data, [])  # no busca por DNI

        # Editar con dni vacío (estado del formulario) no borra el guardado
        res = self.client.patch(f"/api/invitados/{self.con_dni.pk}/", {"dni": "", "ap_materno": "Soto"},
                                format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.con_dni.refresh_from_db()
        self.assertEqual(self.con_dni.documento, "12345678")

        porToken = self.client.get(f"/api/invitados/token/{self.con_dni.token}/").data
        self.assertEqual((porToken["solicitar_dni"], porToken["dni"]), (False, None))

        # Al reactivarlo vuelve a verse
        self.client.patch("/api/configuracion/", {"solicitar_dni": True}, format="json")
        self.assertTrue(self.client.get(f"/api/invitados/token/{self.con_dni.token}/").data["solicitar_dni"])
        self.assertEqual(self.client.get(f"/api/invitados/{self.con_dni.pk}/").data["dni"], "12345678")

    def test_exportar_sin_columna_dni(self):
        from io import BytesIO
        from openpyxl import load_workbook
        self.desactivar()
        res = self.client.get("/api/invitados/exportar/")
        hoja = load_workbook(BytesIO(res.content)).active
        self.assertEqual([c.value for c in hoja[1]],
                         ["NOMBRE", "APELLIDO PATERNO", "APELLIDO MATERNO", "CORREO", "TELEFONO"])

    def test_importar_sin_dni_omite_repetidos_por_nombre_y_correo(self):
        self.desactivar()
        filas = [
            {"fila": 2, **self.DATOS},
            {"fila": 3, **self.DATOS},  # repetida en el archivo
            {"fila": 4, "nombres": "Ana", "ap_paterno": "Ruiz", "correo": "ANA@test.com", "telefono": "987654322"},
        ]
        res = self.client.post("/api/invitados/importar/", {"filas": filas}, format="json")
        self.assertEqual(res.data["importados"], 1, res.data)
        self.assertEqual(res.data["errores"][0]["fila"], 3)
        self.assertEqual(res.data["omitidos"][0]["fila"], 4)

    def test_invitacion_publica_oculta_el_documento(self):
        from api.services.invitacion_service import datos_completos
        self.assertEqual(datos_completos(self.con_dni)["datos"]["documento"], "12345678")
        self.desactivar()
        self.assertIsNone(datos_completos(self.con_dni)["datos"]["documento"])


@override_settings(API_REQUIERE_TOKEN=False)
class DatosFaltantesTests(TestCase):
    """Participantes registrados cuando un campo no era obligatorio: aviso, filtro y completar por Excel."""

    def setUp(self):
        self.client = APIClient()
        # El caso del usuario: celular obligatorio → opcional → se registran sin celular → obligatorio otra vez
        self.client.patch("/api/configuracion/", {"telefono_obligatorio": False}, format="json")
        crear = lambda nombres, correo: self.client.post("/api/invitados/", {
            "nombres": nombres, "ap_paterno": "Ruiz", "correo": correo, "dni": ""}, format="json")
        self.client.patch("/api/configuracion/", {"dni_obligatorio": False}, format="json")
        self.sin_cel = [crear("Ana", "ana@test.com").data["id"], crear("Beto", "beto@test.com").data["id"]]
        self.completo = Invitado.objects.create(nombres="Caro", ap_paterno="Paz", correo="caro@test.com",
                                                telefono="+51911111111", documento="11111111")

    def reactivar(self):
        return self.client.patch("/api/configuracion/", {"telefono_obligatorio": True}, format="json")

    def test_al_reactivar_avisa_cuantos_faltan(self):
        res = self.reactivar()
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["faltantes"]["telefono"], 2)
        self.assertEqual(res.data["faltantes"]["total"], 2)
        self.assertEqual(self.client.get("/api/configuracion/").data["faltantes"]["total"], 2)

    def test_datos_faltantes_y_filtro_incompletos(self):
        self.reactivar()
        lista = {i["id"]: i["datos_faltantes"] for i in self.client.get("/api/invitados/").data}
        self.assertEqual(lista[self.sin_cel[0]], ["telefono"])
        self.assertEqual(lista[self.completo.id], [])
        incompletos = [i["id"] for i in self.client.get("/api/invitados/?incompletos=1").data]
        self.assertEqual(sorted(incompletos), sorted(self.sin_cel))
        # Mientras el celular era opcional no faltaba nada
        self.client.patch("/api/configuracion/", {"telefono_obligatorio": False}, format="json")
        self.assertEqual(self.client.get("/api/invitados/?incompletos=1").data, [])

    def test_editar_exige_el_dato_faltante_solo_si_llega(self):
        self.reactivar()
        res = self.client.patch(f"/api/invitados/{self.sin_cel[0]}/", {"notas_internas": "x"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)  # no bloquea otras ediciones
        res = self.client.patch(f"/api/invitados/{self.sin_cel[0]}/", {"telefono": ""}, format="json")
        self.assertIn("telefono", res.data)

    def test_exportar_incompletos_y_completar_por_excel(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.reactivar()
        hoja = load_workbook(BytesIO(self.client.get("/api/invitados/exportar/?incompletos=1").content)).active
        filas = [list(f) for f in hoja.iter_rows(values_only=True)]
        self.assertEqual(len(filas), 3)  # encabezado + 2 sin celular
        tel = filas[0].index("TELEFONO")
        for fila in filas[1:]:
            fila[tel] = "987654321" if fila[1] == "Ana" else "987654322"
        fila_ana = next(f for f in filas[1:] if f[1] == "Ana")
        fila_ana[filas[0].index("CORREO")] = "otro@test.com"  # nunca sobrescribe lo que ya tiene

        from openpyxl import Workbook
        libro = Workbook()
        for fila in filas:
            libro.active.append(fila)
        salida = BytesIO()
        libro.save(salida)
        res = self.client.post("/api/invitados/importar/",
                               {"archivo": SimpleUploadedFile("c.xlsx", salida.getvalue()), "modo": "completar"},
                               format="multipart")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["importados"], len(res.data["completados"])), (0, 1), res.data)
        self.assertEqual(res.data["completados"][0]["campos"], ["telefono"])
        # La fila de Ana cambió el correo: no se la reconoce y, en modo completar, no se crea un duplicado
        self.assertEqual([o["fila"] for o in res.data["omitidos"]], [next(
            i + 1 for i, f in enumerate(filas) if f[1] == "Ana")])
        self.assertIn("No se encontró", res.data["omitidos"][0]["motivo"])
        self.assertEqual(Invitado.objects.filter(nombres="Ana").count(), 1)
        beto = Invitado.objects.get(nombres="Beto")
        self.assertEqual(beto.telefono, "+51987654322")

    def test_completar_no_sobrescribe_y_valida_formato(self):
        self.reactivar()
        filas = [
            {"fila": 2, "nombres": "Ana", "ap_paterno": "Ruiz", "correo": "ana@test.com", "telefono": "123"},
            {"fila": 3, "nombres": "Caro", "ap_paterno": "Paz", "correo": "caro@test.com",
             "telefono": "999999999", "dni": "11111111"},
        ]
        res = self.client.post("/api/invitados/importar/", {"filas": filas, "modo": "completar"}, format="json")
        self.assertEqual(res.data["errores"][0]["errores"], {"telefono": "Número de celular no válido."})
        self.assertEqual(res.data["omitidos"][0]["fila"], 3)  # Caro no tenía nada vacío
        self.completo.refresh_from_db()
        self.assertEqual(self.completo.telefono, "+51911111111")

    def test_sin_modo_completar_sigue_omitiendo(self):
        self.reactivar()
        filas = [{"fila": 2, "nombres": "Ana", "ap_paterno": "Ruiz", "correo": "ana@test.com",
                  "telefono": "987654321"}]
        res = self.client.post("/api/invitados/importar/", {"filas": filas}, format="json")
        self.assertEqual(len(res.data["omitidos"]), 1)
        self.assertEqual(Invitado.objects.get(pk=self.sin_cel[0]).telefono, "")


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("api.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("api.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class CompletarDatosPublicoTests(TestCase):
    """Fase 2: el invitado completa desde la invitación los datos obligatorios que le faltan."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        # Registrado sin DNI cuando no era obligatorio; hoy lo es (configuración por defecto)
        self.invitado = Invitado.objects.create(nombres="María", ap_paterno="Pérez", ap_materno="Soto",
                                                telefono="+51987654321", correo="maria@correo.com")
        self.base = f"/api/invitacion/{self.invitado.token}/"
        _, auth, secret = auth_service.crear_cliente("invitacion")
        bearer = self.client.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer.data['access_token']}")

    def permiso(self):
        self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.data["datos_faltantes"], ["dni"])
        return res.data["token"]

    def completar(self, permiso, **datos):
        return APIClient().post(self.base + "datos/", datos, format="json", HTTP_AUTHORIZATION=f"Bearer {permiso}")

    def responder(self, permiso, **datos):
        return APIClient().post("/api/respuestas/", {"codigo": self.invitado.token, **datos}, format="json",
                                HTTP_AUTHORIZATION=f"Bearer {permiso}")

    SI = {"asistencia": "si", "edad": "25", "consentimiento": "on"}

    def test_get_publico_dice_que_falta(self, *_):
        self.assertEqual(self.client.get(self.base).data["datos_faltantes"], ["dni"])

    def test_completar_valida_exige_y_no_consume_el_permiso(self, *_):
        permiso = self.permiso()
        self.assertEqual(self.completar("")
                         .status_code, 401)
        res = self.completar(permiso)
        self.assertEqual((res.status_code, res.data["errores"]), (400, {"dni": ["Ingresa tu DNI."]}))
        self.assertEqual(self.completar(permiso, dni="123").status_code, 400)
        res = self.completar(permiso, dni="12345678", correo="otro@correo.com")  # el correo ya existe: se ignora
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["completados"], res.data["datos_faltantes"]), (["dni"], []))
        self.invitado.refresh_from_db()
        self.assertEqual((self.invitado.tipo_doc, self.invitado.documento, self.invitado.correo),
                         ("DNI", "12345678", "maria@correo.com"))
        # El mismo permiso sirve después para responder
        self.assertEqual(self.responder(permiso, **self.SI).status_code, 201)

    def test_quien_ya_confirmo_puede_completar(self, *_):
        self.assertEqual(self.responder(self.permiso(), **self.SI, dni="11112222").status_code, 201)
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.documento, "11112222")
        # Después se vuelve obligatorio el apellido materno… que ya tiene; y se borra el DNI en el panel
        Invitado.objects.filter(pk=self.invitado.pk).update(documento="")
        cache.clear()
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(minutes=2))
        res = self.completar(self.permiso(), dni="33334444")
        self.assertEqual(res.status_code, 200, res.data)  # sin 409: no cambia su respuesta

    def test_confirmar_exige_el_faltante_sin_gastar_el_permiso(self, *_):
        permiso = self.permiso()
        res = self.responder(permiso, **self.SI)
        self.assertEqual(res.status_code, 400)
        self.assertIn("dni", res.data["errores"])
        res = self.responder(permiso, **self.SI, dni="12345678")
        self.assertEqual(res.status_code, 201, res.data)
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.documento, "12345678")
        self.assertEqual(self.invitado.pases.get(numero=1).dni, "12345678")

    def test_no_asistir_no_exige_el_faltante(self, *_):
        res = self.responder(self.permiso(), asistencia="no")
        self.assertEqual(res.status_code, 201, res.data)
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.documento, "")


@override_settings(API_REQUIERE_TOKEN=False)
class PedirDatosFaltantesTests(TestCase):
    """Fase 2: el panel pide los datos faltantes por correo (propio) o WhatsApp (plantilla de invitación)."""
    URL = "/api/invitados/pedir-datos/"

    def setUp(self):
        crear = lambda **kw: Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", **kw)
        self.con_correo = crear(correo="a@test.com", telefono="+51911111111")         # falta DNI
        self.solo_celular = crear(telefono="+51922222222", documento="22222222")     # falta correo
        self.completo = crear(correo="c@test.com", telefono="+51933333333", documento="33333333")

    @patch("api.services.pedir_datos_service.enviar_invitacion_waba", return_value={"success": True})
    @patch("api.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
    def test_auto_correo_si_lo_tiene_si_no_whatsapp(self, mock_correo, mock_waba):
        res = APIClient().post(self.URL, {}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        canales = {d["invitado_id"]: (d["canal"], d["faltantes"]) for d in res.data["detalles"]}
        self.assertEqual(canales, {self.con_correo.id: ("correo", ["dni"]),
                                   self.solo_celular.id: ("whatsapp", ["correo"])})
        self.assertEqual(res.data["enviados_exitosos"], 2)
        asunto, texto = mock_correo.call_args.args[1:3]
        self.assertTrue(asunto.startswith("Completa tus datos"))
        self.assertIn(f"/i/{self.con_correo.token}/datos", texto)
        self.assertIn("- DNI", texto)
        self.assertEqual(mock_waba.call_args.kwargs["sufijo"], "/datos")

    @patch("api.services.pedir_datos_service.enviar_invitacion_waba", return_value={"success": True})
    @patch("api.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
    def test_solo_un_canal_omite_a_quien_no_lo_tiene(self, mock_correo, mock_waba):
        res = APIClient().post(self.URL, {"canal": "correo"}, format="json")
        self.assertEqual((res.data["total_procesados"], res.data["omitidos_sin_contacto"]), (1, 1))
        mock_waba.assert_not_called()
        res = APIClient().post(self.URL, {"canal": "x"}, format="json")
        self.assertEqual(res.status_code, 400)

    @patch("api.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
    def test_ids_explicitos_solo_si_les_falta_algo(self, mock_correo):
        res = APIClient().post(self.URL, {"invitado_ids": [self.completo.id, self.con_correo.id]}, format="json")
        self.assertEqual([d["invitado_id"] for d in res.data["detalles"]], [self.con_correo.id])

    def test_boton_de_whatsapp_lleva_al_formulario_de_datos(self):
        from api.services.waba_service import componentes_invitacion
        boton = componentes_invitacion(self.con_correo, "https://x/i/t/datos", "corona", "/datos")[-1]
        self.assertEqual(boton["parameters"][0]["text"], f"{self.con_correo.token}/datos")


class ProteccionBdProduccionTests(TestCase):
    """`manage.py` frena los comandos que escriben en la base de producción desde fuera de Railway."""
    PROD = {"HOST": "viaduct.proxy.rlwy.net", "PORT": "19968"}
    QA = {"HOST": "roundhouse.proxy.rlwy.net", "PORT": "16940"}

    def setUp(self):
        from core import proteccion_bd
        self.p = proteccion_bd
        for var in ("RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME", "RAILWAY_PROJECT_ID", "BD_HOSTS_PRODUCCION"):
            patcher = patch.dict("os.environ", {var: ""})
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_qa_y_comandos_seguros_pasan_sin_preguntar(self):
        self.assertEqual(self.p.confirmar_si_produccion(["manage.py", "migrate"], db=self.QA), ["manage.py", "migrate"])
        for comando in ("showmigrations", "check", "makemigrations"):
            self.p.confirmar_si_produccion(["manage.py", comando], db=self.PROD, interactivo=False)
        self.p.confirmar_si_produccion(["manage.py", "migrate", "--help"], db=self.PROD, interactivo=False)

    def test_produccion_sin_terminal_se_cancela(self):
        with self.assertRaises(SystemExit):
            self.p.confirmar_si_produccion(["manage.py", "migrate"], db=self.PROD, interactivo=False)

    def test_produccion_con_bandera_continua_y_la_quita(self):
        argv = self.p.confirmar_si_produccion(["manage.py", "migrate", "--prod"], db=self.PROD, interactivo=False)
        self.assertEqual(argv, ["manage.py", "migrate"])

    def test_produccion_confirmando_en_terminal(self):
        argv = self.p.confirmar_si_produccion(["manage.py", "shell"], db=self.PROD, interactivo=True,
                                              entrada=lambda _: "sí")
        self.assertEqual(argv, ["manage.py", "shell"])
        with self.assertRaises(SystemExit):
            self.p.confirmar_si_produccion(["manage.py", "shell"], db=self.PROD, interactivo=True,
                                           entrada=lambda _: "no")

    def test_en_railway_no_pregunta(self):
        with patch.dict("os.environ", {"RAILWAY_ENVIRONMENT": "production"}):
            self.p.confirmar_si_produccion(["manage.py", "migrate"], db=self.PROD, interactivo=False)

    def test_hosts_configurables(self):
        with patch.dict("os.environ", {"BD_HOSTS_PRODUCCION": "otro.host:5432"}):
            self.p.confirmar_si_produccion(["manage.py", "migrate"], db=self.PROD, interactivo=False)
            with self.assertRaises(SystemExit):
                self.p.confirmar_si_produccion(["manage.py", "migrate"], db={"HOST": "otro.host", "PORT": 5432},
                                               interactivo=False)


@override_settings(API_REQUIERE_TOKEN=False)
class ExportarExcelTests(TestCase):
    def test_exporta_las_columnas_pedidas(self):
        from io import BytesIO
        from openpyxl import load_workbook
        Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", ap_materno="Paz", documento="01234567",
                                correo="ana@test.com", telefono="+51987654321")
        Invitado.objects.create(nombres="Luis", ap_paterno="Soto", documento="7654321", correo="l@test.com",
                                telefono="+51911111111")
        res = APIClient().get("/api/invitados/exportar/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("spreadsheetml", res["Content-Type"])
        self.assertIn("attachment", res["Content-Disposition"])
        hoja = load_workbook(BytesIO(res.content)).active
        filas = [list(f) for f in hoja.iter_rows(values_only=True)]
        self.assertEqual(filas[0], ["DNI", "NOMBRE", "APELLIDO PATERNO", "APELLIDO MATERNO", "CORREO", "TELEFONO"])
        self.assertEqual(filas[1], ["01234567", "Ana", "Ruiz", "Paz", "ana@test.com", "+51987654321"])
        self.assertEqual(filas[2][3], None)  # sin apellido materno

    def test_filtra_con_search(self):
        from io import BytesIO
        from openpyxl import load_workbook
        Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", documento="1")
        Invitado.objects.create(nombres="Luis", ap_paterno="Soto", documento="2")
        res = APIClient().get("/api/invitados/exportar/?search=soto")
        self.assertEqual(load_workbook(BytesIO(res.content)).active.max_row, 2)

    @override_settings(API_REQUIERE_TOKEN=True)
    def test_requiere_bearer(self):
        self.assertEqual(APIClient().get("/api/invitados/exportar/").status_code, 401)


@override_settings(API_REQUIERE_TOKEN=False)
class ImportarExcelTests(TestCase):
    URL = "/api/invitados/importar/"

    def excel(self, filas, encabezado=None):
        from io import BytesIO
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        libro = Workbook()
        hoja = libro.active
        hoja.append(encabezado or ["DNI", "NOMBRE", "APELLIDO PATERNO", "APELLIDO MATERNO", "CORREO", "TELEFONO"])
        for fila in filas:
            hoja.append(fila)
        salida = BytesIO()
        libro.save(salida)
        return SimpleUploadedFile("p.xlsx", salida.getvalue())

    def subir(self, filas, **kw):
        return APIClient().post(self.URL, {"archivo": self.excel(filas, **kw)}, format="multipart")

    def test_importa_filas_validas_y_resume_errores(self):
        Invitado.objects.create(nombres="Ya", ap_paterno="Existe", documento="11111111")
        res = self.subir([
            ["01234567", "Ana", "Ruiz", None, "ana@test.com", "987654321"],      # sin materno: OK
            [1234568, "Luis", "Soto", "Paz", "luis@test.com", 911111111],      # números de Excel: OK
            ["11111111", "Ya", "Existe", None, "ya@test.com", "922222222"],     # ya registrado: omitido
            ["01234567", "Otra", "Vez", None, "o@test.com", "933333333"],       # repetido en el archivo
            ["123", "", "Mal", None, "no-es-correo", ""],                       # varios errores
            [None, None, None, None, None, None],                               # fila vacía: se salta
        ])
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["total"], res.data["importados"]), (5, 2))
        ana = Invitado.objects.get(documento="01234567")
        self.assertEqual((ana.ap_materno, ana.telefono, ana.origen), ("", "+51987654321", "importacion"))
        self.assertEqual(Invitado.objects.get(documento="01234568").telefono, "+51911111111")
        self.assertEqual([o["fila"] for o in res.data["omitidos"]], [4])
        errores = {e["fila"]: e["errores"] for e in res.data["errores"]}
        self.assertIn("repetido", errores[5]["dni"])
        self.assertEqual(set(errores[6]), {"dni", "nombres", "correo", "telefono"})
        self.assertEqual(res.data["errores"][1]["datos"]["ap_paterno"], "Mal")

    def test_reintenta_filas_corregidas_en_json(self):
        res = self.subir([["", "Ana", "Ruiz", "", "ana@test.com", "987654321"]])
        self.assertEqual(res.data["importados"], 0)
        fila = {**res.data["errores"][0]["datos"], "fila": res.data["errores"][0]["fila"], "dni": "45678912"}
        res = APIClient().post(self.URL, {"filas": [fila]}, format="json")
        self.assertEqual((res.status_code, res.data["importados"], res.data["errores"]), (200, 1, []))
        self.assertTrue(Invitado.objects.filter(documento="45678912", nombres="Ana").exists())

    def test_reimportar_lo_exportado_no_duplica(self):
        Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", documento="01234567", correo="a@test.com",
                                telefono="+51987654321")
        exportado = APIClient().get("/api/invitados/exportar/").content
        from django.core.files.uploadedfile import SimpleUploadedFile
        res = APIClient().post(self.URL, {"archivo": SimpleUploadedFile("e.xlsx", exportado)}, format="multipart")
        self.assertEqual((res.data["importados"], len(res.data["omitidos"])), (0, 1))
        self.assertEqual(Invitado.objects.count(), 1)

    def test_archivo_sin_formato(self):
        res = self.subir([["x"]], encabezado=["DNI", "NOMBRE"])
        self.assertEqual(res.status_code, 400)
        self.assertIn("APELLIDO PATERNO", res.data["error"])
        from django.core.files.uploadedfile import SimpleUploadedFile
        res = APIClient().post(self.URL, {"archivo": SimpleUploadedFile("a.xlsx", b"no es excel")}, format="multipart")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(APIClient().post(self.URL, {}, format="json").status_code, 400)

    def test_encabezados_con_tildes_y_sin_materno(self):
        res = self.subir([["45678912", "Ana", "Ruiz", "ana@test.com", "987654321"]],
                         encabezado=["DNI", "Nombres", "Apellido paterno", "Correo", "Teléfono"])
        self.assertEqual(res.data["importados"], 1, res.data)

    @override_settings(API_REQUIERE_TOKEN=True)
    def test_requiere_bearer(self):
        self.assertEqual(APIClient().post(self.URL, {}, format="json").status_code, 401)


@override_settings(API_REQUIERE_TOKEN=False)
class EliminarInvitadosTests(TestCase):
    def setUp(self):
        self.ana = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", documento="11111111")
        self.luis = Invitado.objects.create(nombres="Luis", ap_paterno="Soto", documento="22222222")
        self.eva = Invitado.objects.create(nombres="Eva", ap_paterno="Paz", documento="33333333")

    def ids_listados(self):
        return {i["id"] for i in APIClient().get("/api/invitados/").data}

    def test_eliminar_es_logico(self):
        res = APIClient().delete(f"/api/invitados/{self.ana.pk}/")
        self.assertEqual(res.status_code, 204)
        ana = Invitado.todos.get(pk=self.ana.pk)
        self.assertFalse(ana.registro_activo)
        self.assertIsNotNone(ana.eliminado_en)
        self.assertTrue(ana.activa)  # el campo de la invitación no se toca
        self.assertEqual(self.ids_listados(), {self.luis.pk, self.eva.pk})
        self.assertEqual(APIClient().get(f"/api/invitados/{self.ana.pk}/").status_code, 404)
        self.assertEqual(APIClient().get("/api/status/").data["stats"]["total_invitados"], 2)

    def test_eliminar_varios(self):
        res = APIClient().post("/api/invitados/eliminar/", {"ids": [self.ana.pk, self.luis.pk, 999]}, format="json")
        self.assertEqual((res.status_code, res.data["eliminados"]), (200, 2))
        self.assertEqual(self.ids_listados(), {self.eva.pk})
        self.assertEqual(Invitado.todos.count(), 3)  # nada se borró físicamente
        res = APIClient().post("/api/invitados/eliminar/", {"ids": [self.ana.pk]}, format="json")
        self.assertEqual(res.data["eliminados"], 0)  # ya estaba eliminado

    def test_eliminar_varios_valida_ids(self):
        for cuerpo in ({}, {"ids": []}, {"ids": "1"}, {"ids": ["a"]}, {"ids": [True]}):
            self.assertEqual(APIClient().post("/api/invitados/eliminar/", cuerpo, format="json").status_code, 400)

    def test_eliminado_no_se_exporta_y_su_invitacion_da_404(self):
        self.ana.eliminar()
        from io import BytesIO
        from openpyxl import load_workbook
        hoja = load_workbook(BytesIO(APIClient().get("/api/invitados/exportar/").content)).active
        self.assertEqual(hoja.max_row, 3)
        self.assertEqual(APIClient().get(f"/api/invitacion/{self.ana.token}/").status_code, 404)

    def test_reimportar_un_eliminado_lo_registra_de_nuevo(self):
        self.ana.eliminar()
        res = APIClient().post("/api/invitados/importar/", {"filas": [
            {"fila": 2, "dni": "11111111", "nombres": "Ana", "ap_paterno": "Ruiz", "ap_materno": "",
             "correo": "ana@test.com", "telefono": "987654321"}]}, format="json")
        self.assertEqual(res.data["importados"], 1, res.data)

    @override_settings(API_REQUIERE_TOKEN=True)
    def test_requiere_bearer(self):
        self.assertEqual(APIClient().post("/api/invitados/eliminar/", {"ids": [1]}, format="json").status_code, 401)


@override_settings(API_REQUIERE_TOKEN=False)
class FormatoListaInvitadosTests(TestCase):
    """El formato de `Formatos/` (Nombres, Apellido Paterno, DNI, Correo, Celular) se importa tal cual."""

    def test_columnas_del_formato(self):
        from io import BytesIO
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        libro = Workbook()
        hoja = libro.active
        hoja.append(["Nombres", "Apellido Paterno", "DNI", "Correo", "Celular"])
        hoja.append(["Lucía", "Quispe", "70123451", "lucia@example.com", "900000001"])
        salida = BytesIO()
        libro.save(salida)
        res = APIClient().post("/api/invitados/importar/",
                               {"archivo": SimpleUploadedFile("f.xlsx", salida.getvalue())}, format="multipart")
        self.assertEqual(res.data["importados"], 1, res.data)


class ConfirmacionWhatsAppTests(TestCase):
    RESUMEN = {"quinceanera": "Amanda Claribel", "saludo": "Ana Ruiz", "mensaje_principal": "Registramos tu asistencia.",
               "nombre": "Ana Ruiz Paz", "respuesta": "Asistiré", "edad": "25 años", "alergias": "Ninguna",
               "mensaje": "—", "cierre": "No incluye pases adicionales.", "enlace": "https://www.xvals.net/i/tok"}

    @override_settings(WHATSAPP_API_URL="https://api.test", WHATSAPP_API_KEY="k", WHATSAPP_INSTANCE="inst")
    @patch("api.services.waba_service.requests.post")
    def test_sin_plantilla_en_el_panel_usa_las_aprobadas_de_meta(self, mock_post):
        from api.models import ConfiguracionWABA
        from api.services.waba_service import enviar_confirmacion_waba
        ConfiguracionWABA.objects.create(phone_number_id="1", access_token="t", language_code="es")
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "w"}]})
        inv = Invitado(nombres="Ana", telefono="+51987654321", token="tok")
        self.assertTrue(enviar_confirmacion_waba(inv, self.RESUMEN)["success"])
        self.assertIn("graph.facebook.com", mock_post.call_args.args[0])
        self.assertEqual(mock_post.call_args.kwargs["json"]["template"]["name"], "confirmacion_si_xv")
        enviar_confirmacion_waba(inv, {**self.RESUMEN, "respuesta": "No podré asistir"})
        self.assertEqual(mock_post.call_args.kwargs["json"]["template"]["name"], "confirmacion_no_xv")
        for llamada in mock_post.call_args_list:
            self.assertNotIn("api.test", llamada.args[0])  # nunca por Prime Code

    @override_settings(WHATSAPP_API_URL="https://api.test", WHATSAPP_API_KEY="k", WHATSAPP_INSTANCE="inst")
    @patch("api.services.waba_service.requests.post")
    def test_si_meta_falla_no_usa_prime_code(self, mock_post):
        from api.models import ConfiguracionWABA
        from api.services.waba_service import enviar_confirmacion_waba
        ConfiguracionWABA.objects.create(phone_number_id="1", access_token="t", language_code="es")
        mock_post.return_value = MagicMock(status_code=400, json=lambda: {"error": {"message": "x", "code": 132001}})
        res = enviar_confirmacion_waba(Invitado(telefono="+51987654321", token="tok"), self.RESUMEN)
        self.assertFalse(res["success"])
        self.assertEqual(mock_post.call_count, 1)
        self.assertIn("graph.facebook.com", mock_post.call_args.args[0])

    def test_sin_credenciales_de_meta_no_envia(self):
        from api.services.waba_service import enviar_confirmacion_waba
        res = enviar_confirmacion_waba(Invitado(telefono="+51987654321", token="tok"), self.RESUMEN)
        self.assertEqual(res["code"], "CONFIG_MISSING")

    @patch("api.services.waba_service.requests.post")
    def test_con_plantilla_confirmacion_xv_manda_9_parametros_y_el_boton(self, mock_post):
        from api.models import ConfiguracionWABA
        from api.services.waba_service import enviar_confirmacion_waba
        ConfiguracionWABA.objects.create(phone_number_id="1", access_token="t", language_code="es",
                                         plantilla_confirmacion="confirmacion_xv")
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "w"}]})
        self.assertTrue(enviar_confirmacion_waba(Invitado(telefono="+51987654321", token="tok"), self.RESUMEN)["success"])
        plantilla = mock_post.call_args.kwargs["json"]["template"]
        self.assertEqual(plantilla["name"], "confirmacion_xv")
        cuerpo, boton = plantilla["components"]
        self.assertEqual(len(cuerpo["parameters"]), 9)
        self.assertEqual(cuerpo["parameters"][3]["text"], "Ana Ruiz Paz")
        self.assertEqual(boton["parameters"][0]["text"], "tok")

    def test_definicion_de_la_plantilla_de_confirmacion(self):
        import re
        from api.management.commands.plantilla_waba import definicion_plantilla
        with self.settings(INVITACION_BASE_URL="https://www.xvals.net"):
            d = definicion_plantilla("", "confirmacion_xv", "UTILITY", formato="confirmacion")
        cuerpo = d["components"][0]
        self.assertEqual(d["category"], "UTILITY")
        self.assertEqual(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"]), [str(i) for i in range(1, 10)])
        self.assertEqual(len(cuerpo["example"]["body_text"][0]), 9)
        self.assertNotIn("código", cuerpo["text"])
        self.assertFalse(cuerpo["text"].startswith("{{") or cuerpo["text"].endswith("}}"))
        self.assertEqual(d["components"][2]["buttons"][0]["url"], "https://www.xvals.net/i/{{1}}")


class DisenoWhatsAppTests(TestCase):
    """Diseño actual: invitación `invitacion_xv_corona` y confirmación en dos plantillas hermanas."""
    RESUMEN_SI = {"asiste": True, "quinceanera": "Amanda Claribel", "saludo": "Raul Quispe",
                  "nombre": "Raul Quispe Sánchez", "respuesta": "Asistiré", "edad": "23 años",
                  "alergias": "Mariscos", "mensaje": "ggggg", "enlace": "https://www.xvals.net/i/tok"}
    RESUMEN_NO = {"asiste": False, "quinceanera": "Amanda Claribel", "saludo": "Jhosep Gómez",
                  "nombre": "Jhosep Marcelo Gómez", "respuesta": "No podré asistir", "edad": "—",
                  "alergias": "—", "mensaje": ":(", "enlace": "https://www.xvals.net/i/tok"}

    def test_texto_de_confirmacion_cambia_segun_la_respuesta(self):
        from api.services.waba_service import texto_confirmacion_whatsapp
        si = texto_confirmacion_whatsapp(self.RESUMEN_SI, "https://www.xvals.net/i/tok")
        no = texto_confirmacion_whatsapp(self.RESUMEN_NO, "https://www.xvals.net/i/tok")
        # Idénticos a los mensajes que definió el cliente (al copiar de WhatsApp se pierden * y _)
        plano = lambda texto: texto.replace("*", "").replace("_", "")  # noqa: E731
        self.assertEqual(plano(si), (
            "👑 XV de Amanda Claribel — Confirmación 👑\n\n"
            "Hola, Raul Quispe ✨\n\n"
            "Registramos tu asistencia a los XV de Amanda Claribel. ¡Te esperamos!\n"
            "👑🌸\n\n"
            "Tus datos registrados\n"
            "👤 Nombre: Raul Quispe Sánchez\n"
            "📝 Respuesta: Asistiré\n"
            "🎂 Edad: 23 años\n"
            "🍽️ Alergias o restricciones: Mariscos\n"
            "💌 Mensaje para la quinceañera: ggggg\n\n"
            "Tu invitación es personal y válida solo para ti: no incluye pases adicionales ni acompañantes.\n\n"
            "Si necesitas corregir algún dato, vuelve a abrir tu invitación aquí:\n"
            "https://www.xvals.net/i/tok\n\n"
            "XVals · Tus quince, a tu ritmo"
        ))
        self.assertEqual(plano(no), (
            "👑 XV de Amanda Claribel — Confirmación 👑\n\n"
            "Hola, Jhosep Gómez ✨\n\n"
            "Registramos que no podrás asistir a los XV de Amanda Claribel. ¡Gracias por avisarnos!\n\n"
            "Tus datos registrados\n"
            "👤 Nombre: Jhosep Marcelo Gómez\n"
            "📝 Respuesta: No podré asistir\n"
            "🎂 Edad: —\n"
            "🍽️ Alergias o restricciones: —\n"
            "💌 Mensaje para la quinceañera: :(\n\n"
            "Si cambias de opinión, vuelve a abrir tu invitación para actualizar tu respuesta.\n\n"
            "Si necesitas corregir algún dato, vuelve a abrir tu invitación aquí:\n"
            "https://www.xvals.net/i/tok\n\n"
            "XVals · Tus quince, a tu ritmo"
        ))

    @override_settings(INVITACION_BASE_URL="https://www.xvals.net")
    def test_enlace_de_la_confirmacion_termina_en_confirmar(self):
        from api.models import Asistencia
        from api.services.invitacion_service import resumen_respuesta
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz")
        resumen = resumen_respuesta(inv, RespuestaInvitado(invitado=inv, asistencia=Asistencia.NO))
        self.assertEqual(resumen["enlace"], f"https://www.xvals.net/i/{inv.token}/confirmar")

    def test_texto_de_la_invitacion_igual_al_del_cliente(self):
        from api.services.waba_service import texto_invitacion_corona
        texto = texto_invitacion_corona("Amanda Claribel", "Jhosep Gómez", "https://www.xvals.net/i/tok")
        self.assertEqual(texto.replace("*", "").replace("_", ""), (
            "👑 XV de Amanda Claribel — Invitación Oficial 👑\n\n"
            "Hola, Jhosep Gómez ✨\n\n"
            "Amanda Claribel está por cumplir quince años y quiere que seas parte de su cuento. 👑🌸\n\n"
            "Toca Confirmar asistencia para que reservemos tu lugar en su gran noche.\n\n"
            "Si el botón no funciona, abre este enlace:\n"
            "https://www.xvals.net/i/tok\n\n"
            "Este enlace es personal: por favor, no lo compartas."
        ))

    @patch("api.services.waba_service.requests.post")
    def test_con_las_plantillas_hermanas_elige_segun_la_respuesta(self, mock_post):
        from api.models import ConfiguracionWABA
        from api.services.waba_service import enviar_confirmacion_waba
        ConfiguracionWABA.objects.create(phone_number_id="1", access_token="t", language_code="es",
                                         plantilla_confirmacion="confirmacion_si_xv")
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "w"}]})
        inv = Invitado(telefono="+51987654321", token="tok")
        enviar_confirmacion_waba(inv, self.RESUMEN_SI)
        plantilla = mock_post.call_args.kwargs["json"]["template"]
        self.assertEqual(plantilla["name"], "confirmacion_si_xv")
        self.assertEqual([p["text"] for p in plantilla["components"][0]["parameters"]],
                         ["Amanda Claribel", "Raul Quispe", "Amanda Claribel", "Raul Quispe Sánchez", "23 años",
                          "Mariscos", "ggggg"])
        enviar_confirmacion_waba(inv, self.RESUMEN_NO)
        plantilla = mock_post.call_args.kwargs["json"]["template"]
        self.assertEqual(plantilla["name"], "confirmacion_no_xv")
        self.assertEqual(len(plantilla["components"][0]["parameters"]), 5)
        self.assertEqual(plantilla["components"][1]["parameters"][0]["text"], "tok/confirmar")

    def test_definiciones_validas_para_meta(self):
        import re
        from api.management.commands.plantilla_waba import definicion_plantilla
        casos = [("invitacion_xv_corona", "MARKETING", "corona", 1, 4, "https://www.xvals.net/i/{{1}}"),
                 ("confirmacion_si_xv", "UTILITY", "confirmacion_asiste", 0, 7, "https://www.xvals.net/i/{{1}}"),
                 ("confirmacion_no_xv", "UTILITY", "confirmacion_no_asiste", 0, 5,
                  "https://www.xvals.net/i/{{1}}")]
        with self.settings(INVITACION_BASE_URL="https://www.xvals.net"):
            for nombre, categoria, formato, i_cuerpo, n, url in casos:
                d = definicion_plantilla("H", nombre, categoria, formato=formato)
                cuerpo = d["components"][i_cuerpo]
                self.assertEqual(cuerpo["type"], "BODY")
                self.assertEqual(sorted(set(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"])), key=int),
                                 [str(i) for i in range(1, n + 1)], nombre)
                self.assertEqual(len(cuerpo["example"]["body_text"][0]), n, nombre)
                self.assertNotIn("código", cuerpo["text"])
                self.assertFalse(cuerpo["text"].startswith("{{") or cuerpo["text"].endswith("}}"), nombre)
                self.assertEqual(d["components"][-1]["buttons"][0]["url"], url)

    @override_settings(INVITACION_BASE_URL="https://www.xvals.net", WABA_IMAGEN_CABECERA_URL="https://cdn.test/w.jpg")
    @patch("api.services.waba_service.requests.post")
    def test_envio_de_la_invitacion_corona(self, mock_post):
        from api.models import ConfiguracionWABA
        from api.services.waba_service import enviar_invitacion_waba
        ConfiguracionWABA.objects.create(phone_number_id="1", access_token="t",
                                         template_name="invitacion_xv_corona", language_code="es")
        evento = Evento.objects.create(slug="xv", nombre_quinceanera="Amanda Claribel")
        inv = Invitado.objects.create(evento=evento, nombres="Jhosep Marcelo", ap_paterno="Gómez",
                                      telefono="+51965938082")
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "w"}]})
        self.assertTrue(enviar_invitacion_waba(inv)["success"])
        plantilla = mock_post.call_args.kwargs["json"]["template"]
        enlace = f"https://www.xvals.net/i/{inv.token}"
        self.assertEqual([p["text"] for p in plantilla["components"][1]["parameters"]],
                         ["Amanda Claribel", "Jhosep Gómez", "Amanda Claribel", enlace])
        texto = inv.mensajes_chat.get().texto
        self.assertTrue(texto.startswith("👑 XV de Amanda Claribel — Invitación Oficial 👑\n\nHola, Jhosep Gómez ✨\n\n"
                                        "Amanda Claribel está por cumplir quince años"))
        self.assertIn("👑🌸", texto)
        self.assertIn(enlace, texto)


class CorreoConfirmacionTests(TestCase):
    def test_correo_con_diseno_y_datos_registrados(self):
        from api.services.invitacion_service import resumen_respuesta
        from api.services.mailtrap_service import construir_contenido_confirmacion
        evento = Evento.objects.create(slug="xv", nombre_quinceanera="Amanda Claribel")
        inv = Invitado.objects.create(evento=evento, nombres="Lucía", ap_paterno="Torres", ap_materno="Paz")
        r = RespuestaInvitado(invitado=inv, asistencia="si", edad=12, alergias="Maní", mensaje="¡Felicidades!",
                              consentimiento="tutor", tutor_parentesco="Madre", tutor_nombre="Rosa Paz",
                              verificado_por="correo")
        c = construir_contenido_confirmacion(inv, resumen_respuesta(inv, r))
        self.assertEqual(c["subject"], "✨ Asistencia confirmada — XV de Amanda Claribel")
        for valor in ("Lucía Torres Paz", "12 años", "Maní", "¡Felicidades!", "Rosa Paz", "ASISTENCIA CONFIRMADA",
                      "no incluye pases adicionales", "#F6BFD0", "white-space:nowrap"):
            self.assertIn(valor, c["html"])
        self.assertIn("TUS DATOS REGISTRADOS", c["text"])

    def test_otp_con_fondo_blanco(self):
        from django.template.loader import render_to_string
        html = render_to_string("emails/codigo_otp.html", {"codigo": "123456", "minutos": 5, "nombres": "Ana",
                                                           "nombre_quinceanera": "Amanda"})
        self.assertNotIn("#FBF6EF", html)
        self.assertIn('<body bgcolor="#ffffff"', html)


@override_settings(API_REQUIERE_TOKEN=False)
class FotoPerfilCorreoTests(TestCase):
    def test_genera_el_registro_bimi(self):
        from api.models import ConfiguracionCorreo
        from api.serializers import ConfiguracionCorreoSerializer
        c = ConfiguracionCorreo(sender_email="hola@xvals.net", foto_perfil_url="https://cdn.test/logo.svg")
        bimi = ConfiguracionCorreoSerializer(c).data["foto_perfil_bimi"]
        self.assertEqual(bimi["registro"], {"tipo": "TXT", "nombre": "default._bimi.xvals.net",
                                            "valor": "v=BIMI1; l=https://cdn.test/logo.svg;"})
        self.assertEqual(bimi["avisos"], [])
        c.foto_perfil_url = "https://cdn.test/logo.png"
        self.assertTrue(ConfiguracionCorreoSerializer(c).data["foto_perfil_bimi"]["avisos"])

    def test_exige_https(self):
        from api.serializers import ConfiguracionCorreoSerializer
        s = ConfiguracionCorreoSerializer(data={"foto_perfil_url": "http://cdn.test/logo.svg"})
        self.assertFalse(s.is_valid())
        self.assertIn("foto_perfil_url", s.errors)


@override_settings(API_REQUIERE_TOKEN=False)
class EnvioMasivoTests(TestCase):
    """Filtros del envío masivo: destinatarios (todos|pendientes) y omitir_enviados."""

    def setUp(self):
        self.client = APIClient()
        crear = lambda n, **kw: Invitado.objects.create(
            nombre_completo=n, correo=f"{n.split()[0].lower()}@example.com", telefono="+51987654321", **kw)
        self.pendiente = crear("Ana Pendiente")
        self.enviado = crear("Beto Enviado")
        self.confirmado = crear("Carla Confirmada", estado=EstadoInvitado.CONFIRMADO)
        self.rechazado = crear("Dino Rechazado", estado=EstadoInvitado.RECHAZADO)
        self.cancelado = crear("Eva Cancelada", estado=EstadoInvitado.CANCELADO)
        self.anulado = crear("Fito Anulado", activa=False)
        self.sin_correo = Invitado.objects.create(nombre_completo="Gino Sincorreo", telefono="+51987654322")
        for canal in (Canal.CORREO, Canal.WHATSAPP):
            Envio.objects.create(invitado=self.enviado, canal=canal, destino="x", estado=EstadoEnvio.ENVIADO)

    def correo(self, **body):
        with patch("api.views.enviar_invitacion_correo", return_value={"success": True}) as mock:
            res = self.client.post("/api/invitados/enviar-masivo-correo/", body, format="json")
        return res, {c.kwargs["invitado"].id for c in mock.call_args_list}

    def test_por_defecto_todos_sin_reenviar(self):
        res, ids = self.correo()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(ids, {self.pendiente.id, self.confirmado.id, self.rechazado.id})
        self.assertEqual(res.data["filtros"],
                         {"destinatarios": "todos", "omitir_enviados": True, "omitidos_sin_dato": 1})
        self.assertEqual(res.data["omitidos_sin_dato"], 1)  # Gino no tiene correo

    def test_solo_pendientes(self):
        _, ids = self.correo(destinatarios="pendientes")
        self.assertEqual(ids, {self.pendiente.id})

    def test_pendientes_reenviando(self):
        _, ids = self.correo(destinatarios="pendientes", omitir_enviados=False)
        self.assertEqual(ids, {self.pendiente.id, self.enviado.id})

    def test_todos_reenviando_excluye_cancelados_y_anulados(self):
        _, ids = self.correo(destinatarios="todos", omitir_enviados="false")
        self.assertEqual(ids, {self.pendiente.id, self.enviado.id, self.confirmado.id, self.rechazado.id})

    def test_ids_explicitos_ignoran_filtros(self):
        _, ids = self.correo(invitado_ids=[self.confirmado.id], destinatarios="pendientes")
        self.assertEqual(ids, {self.confirmado.id})

    def test_destinatarios_invalido_400(self):
        res, ids = self.correo(destinatarios="confirmados")
        self.assertEqual(res.status_code, 400)
        self.assertIn("destinatarios", res.data)
        self.assertEqual(ids, set())

    def test_whatsapp_pendientes_incluye_sin_correo(self):
        with patch("api.views.enviar_invitacion_waba", return_value={"success": True}) as mock:
            res = self.client.post("/api/invitados/enviar-masivo-waba/", {"destinatarios": "pendientes"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual({c.kwargs["invitado"].id for c in mock.call_args_list},
                         {self.pendiente.id, self.sin_correo.id})

    def test_ignora_a_quien_no_tiene_el_dato_del_canal(self):
        sin_celular = Invitado.objects.create(nombre_completo="Hugo Sincelular", correo="hugo@example.com")
        with patch("api.views.enviar_invitacion_waba", return_value={"success": True}) as mock:
            res = self.client.post("/api/invitados/enviar-masivo-waba/", {}, format="json")
        enviados = {c.kwargs["invitado"].id for c in mock.call_args_list}
        self.assertNotIn(sin_celular.id, enviados)
        self.assertEqual(res.data["omitidos_sin_dato"], 1)
        self.assertFalse(Envio.objects.filter(invitado=sin_celular).exists())  # ni un Envio fallido

        # También con ids explícitos
        _, ids = self.correo(invitado_ids=[self.pendiente.id, self.sin_correo.id])
        self.assertEqual(ids, {self.pendiente.id})
        with patch("api.views.enviar_invitacion_waba", return_value={"success": True}) as mock:
            res = self.client.post("/api/invitados/enviar-masivo-waba/",
                                   {"invitado_ids": [self.pendiente.id, sin_celular.id]}, format="json")
        self.assertEqual({c.kwargs["invitado"].id for c in mock.call_args_list}, {self.pendiente.id})
        self.assertEqual(res.data["omitidos_sin_dato"], 1)