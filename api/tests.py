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
            {"asistencia": "si", "edad": "25", "ap_materno": "Gómez"},                          # falta consentimiento
            {"asistencia": "si", "edad": "12", "ap_materno": "Gómez", "consentimiento": "on"},  # menor sin tutor
            {"asistencia": "si", "edad": "25", "ap_materno": "G0mez", "consentimiento": "on"},
            {"asistencia": "si", "edad": "25", "ap_materno": "Gómez", "consentimiento": "on", "alergias": "x" * 121},
        ]
        for caso in casos:
            self.assertEqual(self.responder(permiso, **caso).status_code, 400, caso)

    def test_no_exige_apellido_materno_opcional(self, *mocks):
        # El materno no es obligatorio por defecto: el "sí" no lo exige (ya no hay regla "si falta")
        res = self.responder(self.verificar()["token"], asistencia="si", edad="25", consentimiento="on")
        self.assertEqual(res.status_code, 201, res.data)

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
        # Lo único que exige el panel es un contacto (lo obligatorio de Ajustes lo pide el formulario público)
        self.assertEqual(set(res.data), {"correo", "telefono"})

    def test_editar_no_deja_vaciar(self):
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="a@b.com", telefono="+51900000000",
                                      documento="12345678")
        # El panel no exige el DNI ni un contacto concreto: con el celular se puede vaciar el correo
        res = APIClient().patch(f"/api/invitados/{inv.pk}/", {"correo": "", "dni": ""}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        # Pero no el último contacto
        res = APIClient().patch(f"/api/invitados/{inv.pk}/", {"telefono": ""}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(set(res.data), {"correo", "telefono"})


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
            {"ap_materno_activo": True, "ap_materno_obligatorio": False,
             "dni_activo": True, "dni_obligatorio": True,
             "correo_obligatorio": True, "telefono_obligatorio": True,
             # Campos de la respuesta: como siempre, activos y opcionales
             "alergias_activo": True, "alergias_obligatorio": False,
             "mensaje_activo": True, "mensaje_obligatorio": False},
        )
        # Solo Activo y Obligatorio: ni modos, ni columna Formulario, ni nombre ni apellido paterno configurables
        self.assertFalse([k for k in data if k.endswith("_formulario") or k.startswith(("nombres_", "ap_paterno_"))])

    def test_claves_viejas_se_ignoran(self):
        data = self.configurar(modo_formulario=True, nombres_obligatorio=False, dni_formulario=False,
                               ap_paterno_activo=False, ap_paterno_obligatorio=False)
        self.assertFalse([k for k in data if k.endswith("_formulario") or k.startswith(("nombres_", "ap_paterno_"))])
        self.assertTrue(data["dni_obligatorio"])

    def test_apellido_paterno_siempre_activo_y_obligatorio(self):
        # No se puede desactivar ni volver opcional; el panel no lo exige (lo completa el invitado)
        base = {"nombres": "Ana", "correo": "a@b.com", "telefono": "987654321", "dni": "12345678"}
        res = self.client.post("/api/invitados/", base, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        from api.services.invitacion_service import datos_publicos
        self.assertEqual(datos_publicos(Invitado.objects.get(pk=res.data["id"]))["datos_faltantes"], ["ap_paterno"])

        inv = Invitado.objects.create(nombres="Luz", ap_paterno="Paz", ap_materno="Rey", correo="l@b.com",
                                      telefono="+51911111111", documento="33333333")
        detalle = self.client.get(f"/api/invitados/{inv.pk}/").data
        self.assertEqual((detalle["ap_paterno"], detalle["nombre_completo"]), ("Paz", "Luz Paz Rey"))
        self.assertEqual([i["id"] for i in self.client.get("/api/invitados/?search=Paz").data], [inv.pk])
        from api.services.invitacion_service import datos_publicos
        publico = datos_publicos(inv)
        self.assertEqual((publico["invitado"]["ap_paterno"], publico["campos"]["ap_paterno"]), ("Paz", True))
        from io import BytesIO
        from openpyxl import load_workbook
        hoja = load_workbook(BytesIO(self.client.get("/api/invitados/exportar/").content)).active
        self.assertIn("APELLIDO PATERNO", [c.value for c in hoja[1]])

    def test_sin_apellido_paterno_guardado_figura_como_faltante(self):
        inv = Invitado.objects.create(nombres="Sol", correo="s@b.com", telefono="+51911111112",
                                      documento="44444444", estado="confirmado")
        self.assertEqual(self.client.get(f"/api/invitados/{inv.pk}/").data["datos_faltantes"], ["ap_paterno"])

    def test_contacto_en_las_cuatro_combinaciones(self):
        """
        `correo_obligatorio` / `telefono_obligatorio` no tienen efecto (`CAMPOS_CONTACTO`): en las 4 combinaciones
        cada invitado necesita correo o celular, ninguno en concreto, y el contacto nunca es un dato faltante.
        """
        from itertools import product
        n = 0
        for correo_obl, tel_obl in product((False, True), repeat=2):
            with self.subTest(correo=correo_obl, telefono=tel_obl):
                self.configurar(correo_obligatorio=correo_obl, telefono_obligatorio=tel_obl)
                n += 1
                base = {**self.BASE, "dni": f"{n:08d}"}
                # Crear sin ningún contacto: 400 en ambas claves, siempre con el mensaje conjunto
                res = self.client.post("/api/invitados/", base, format="json")
                self.assertEqual(res.status_code, 400)
                self.assertEqual(set(res.data), {"correo", "telefono"}, res.data)
                for campo in ("correo", "telefono"):
                    self.assertEqual(str(res.data[campo][0]), "Ingresa el correo o el celular (al menos uno).")
                # Crear con solo el celular: siempre válido
                res = self.client.post("/api/invitados/", {**base, "telefono": f"9{n:08d}"}, format="json")
                self.assertEqual(res.status_code, 201, res.data)
                inv = Invitado.objects.get(pk=res.data["id"])
                # Editar quitando el único contacto: 400 en ambas claves
                res = self.client.patch(f"/api/invitados/{inv.pk}/", {"telefono": ""}, format="json")
                self.assertEqual(set(res.data) >= {"correo", "telefono"}, True, res.data)
                # Faltantes: el contacto nunca figura, ni confirmado
                Invitado.objects.filter(pk=inv.pk).update(estado="confirmado")
                faltan = self.client.get(f"/api/invitados/{inv.pk}/").data["datos_faltantes"]
                self.assertNotIn("correo", faltan)
                self.assertNotIn("telefono", faltan)
                # Importar una fila sin contacto: error en ambas claves
                res = self.client.post("/api/invitados/importar/", {"filas": [
                    {"fila": 2, **self.BASE, "dni": f"7{n:07d}"}]}, format="json")
                self.assertEqual(set(res.data["errores"][0]["errores"]) >= {"correo", "telefono"}, True, res.data)

    def test_ambos_opcionales_ya_no_da_400(self):
        data = self.configurar(correo_obligatorio=False, telefono_obligatorio=False)
        self.assertEqual((data["correo_obligatorio"], data["telefono_obligatorio"]), (False, False))
        # Con ambos opcionales, quien tiene solo uno no tiene faltantes de contacto
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", telefono="+51987654321",
                                      documento="12345678", estado="confirmado")
        self.assertEqual(self.client.get(f"/api/invitados/{inv.pk}/").data["datos_faltantes"], [])
        self.assertEqual(self.client.get("/api/configuracion/").data["faltantes"]["total"], 0)

    def test_editar_un_invitado_antiguo_sin_contacto_exige_agregar_uno(self):
        # Caso hipotético (hoy no hay ninguno en QA): un registro sin correo ni celular
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", documento="12345678")
        res = self.client.patch(f"/api/invitados/{inv.pk}/", {"notas_internas": "x"}, format="json")
        self.assertEqual(set(res.data), {"correo", "telefono"})
        res = self.client.patch(f"/api/invitados/{inv.pk}/", {"telefono": "987654321"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)

    def test_correo_y_celular_no_se_pueden_desactivar(self):
        data = self.configurar(correo_activo=False, telefono_activo=False)  # se ignoran
        self.assertNotIn("correo_activo", data)
        inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
                                      telefono="+51987654321", documento="12345678")
        detalle = self.client.get(f"/api/invitados/{inv.pk}/").data
        self.assertEqual((detalle["correo"], detalle["telefono"]), ("ana@test.com", "+51987654321"))

    def test_obligatorios_segun_configuracion(self):
        # "Obligatorio" rige el formulario público, no el panel: el panel solo exige un contacto
        self.configurar(ap_materno_obligatorio=True, dni_obligatorio=False)
        res = self.client.post("/api/invitados/", {**self.BASE, "telefono": "987654321"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        from api.services.invitacion_service import datos_publicos
        publico = datos_publicos(Invitado.objects.get(pk=res.data["id"]))
        self.assertEqual(publico["datos_faltantes_si_asiste"], ["ap_materno"])  # el "sí" lo exigirá
        self.assertEqual(publico["datos_opcionales"], ["dni"])
        res = self.client.post("/api/invitados/", {**self.BASE, "ap_materno": "Soto"}, format="json")
        self.assertEqual(set(res.data), {"telefono", "correo"})  # ningún contacto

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
        # El panel no lo exige (solo un contacto); lo pide el formulario público al confirmar
        res = self.client.post("/api/invitados/", self.DATOS, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        from api.services.invitacion_service import datos_publicos
        self.assertEqual(datos_publicos(Invitado.objects.get(pk=res.data["id"]))["datos_faltantes_si_asiste"],
                         ["dni"])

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
    """
    Participantes registrados cuando un campo no era obligatorio: aviso, filtro y completar por Excel.
    (Correo y celular nunca faltan, `CAMPOS_CONTACTO`: el caso se arma con el DNI.)
    """

    def setUp(self):
        self.client = APIClient()
        # DNI opcional → confirman sin DNI → el DNI vuelve a ser obligatorio. El aviso es solo para confirmados
        # (al pendiente se le pide todo al confirmar, `Q_SIN_AVISO`)
        self.client.patch("/api/configuracion/", {"dni_obligatorio": False}, format="json")
        crear = lambda nombres, correo: self.client.post("/api/invitados/", {
            "nombres": nombres, "ap_paterno": "Ruiz", "correo": correo, "dni": ""}, format="json")
        self.sin_dni = [crear("Ana", "ana@test.com").data["id"], crear("Beto", "beto@test.com").data["id"]]
        Invitado.objects.filter(pk__in=self.sin_dni).update(estado="confirmado")
        self.completo = Invitado.objects.create(nombres="Caro", ap_paterno="Paz", correo="caro@test.com",
                                                telefono="+51911111111", documento="11111111",
                                                estado="confirmado")

    def reactivar(self):
        return self.client.patch("/api/configuracion/", {"dni_obligatorio": True}, format="json")

    def test_al_reactivar_avisa_cuantos_faltan(self):
        res = self.reactivar()
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["faltantes"]["dni"], 2)
        self.assertEqual(res.data["faltantes"]["total"], 2)
        self.assertNotIn("telefono", res.data["faltantes"])  # el contacto nunca se cuenta
        self.assertEqual(self.client.get("/api/configuracion/").data["faltantes"]["total"], 2)

    def test_datos_faltantes_y_filtro_incompletos(self):
        self.reactivar()
        lista = {i["id"]: i["datos_faltantes"] for i in self.client.get("/api/invitados/").data}
        self.assertEqual(lista[self.sin_dni[0]], ["dni"])
        self.assertEqual(lista[self.completo.id], [])
        incompletos = [i["id"] for i in self.client.get("/api/invitados/?incompletos=1").data]
        self.assertEqual(sorted(incompletos), sorted(self.sin_dni))
        # Mientras el DNI era opcional no faltaba nada
        self.client.patch("/api/configuracion/", {"dni_obligatorio": False}, format="json")
        self.assertEqual(self.client.get("/api/invitados/?incompletos=1").data, [])

    def test_editar_exige_el_dato_faltante_solo_si_llega(self):
        self.reactivar()
        res = self.client.patch(f"/api/invitados/{self.sin_dni[0]}/", {"notas_internas": "x"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)  # no bloquea otras ediciones
        # El panel no exige el dato (vacío pasa), pero si llega se valida su formato
        res = self.client.patch(f"/api/invitados/{self.sin_dni[0]}/", {"dni": ""}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        res = self.client.patch(f"/api/invitados/{self.sin_dni[0]}/", {"dni": "123"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("dni", res.data)

    def test_exportar_incompletos_y_completar_por_excel(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.reactivar()
        hoja = load_workbook(BytesIO(self.client.get("/api/invitados/exportar/?incompletos=1").content)).active
        filas = [list(f) for f in hoja.iter_rows(values_only=True)]
        self.assertEqual(len(filas), 3)  # encabezado + 2 sin DNI
        col_dni = filas[0].index("DNI")
        for fila in filas[1:]:
            fila[col_dni] = "87654321" if fila[1] == "Ana" else "87654322"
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
        self.assertEqual(res.data["completados"][0]["campos"], ["dni"])
        # La fila de Ana cambió el correo: no se la reconoce y, en modo completar, no se crea un duplicado
        self.assertEqual([o["fila"] for o in res.data["omitidos"]], [next(
            i + 1 for i, f in enumerate(filas) if f[1] == "Ana")])
        self.assertIn("No se encontró", res.data["omitidos"][0]["motivo"])
        self.assertEqual(Invitado.objects.filter(nombres="Ana").count(), 1)
        beto = Invitado.objects.get(nombres="Beto")
        self.assertEqual(beto.documento, "87654322")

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
        self.assertEqual(Invitado.objects.get(pk=self.sin_dni[0]).telefono, "")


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
        # Se puede pedir varias veces en un test: se simula que pasó el tiempo entre códigos
        cache.clear()
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(hours=2))
        self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["token"]

    def test_verificar_dice_que_falta(self, *_):
        self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.data["datos_faltantes"], ["dni"])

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

    def test_si_exige_el_faltante_sin_gastar_el_permiso(self, *_):
        permiso = self.permiso()
        res = self.responder(permiso, **self.SI)
        self.assertEqual(res.status_code, 400)
        self.assertIn("dni", res.data["errores"])
        res = self.responder(permiso, **self.SI, dni="12345678")
        self.assertEqual(res.status_code, 201, res.data)
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.documento, "12345678")
        self.assertEqual(self.invitado.pases.get(numero=1).dni, "12345678")

    def test_no_exige_lo_opcional(self, *_):
        # Con todo lo obligatorio, el "sí" no exige lo opcional (el apellido materno no es obligatorio)
        Invitado.objects.filter(pk=self.invitado.pk).update(ap_materno="", documento="12345678")
        res = self.responder(self.permiso(), **self.SI)
        self.assertEqual(res.status_code, 201, res.data)
        self.invitado.refresh_from_db()
        self.assertEqual((self.invitado.estado, self.invitado.ap_materno), ("confirmado", ""))

    def test_pendiente_con_faltante_no_queda_bloqueada_pero_el_si_lo_exige(self, *_):
        # Pendiente sin DNI (obligatorio): sin aviso ni bloqueo (`Q_SIN_AVISO`); se le pide al confirmar
        with override_settings(API_REQUIERE_TOKEN=False):
            detalle = APIClient().get(f"/api/invitados/{self.invitado.pk}/").data
        self.assertEqual((detalle["datos_faltantes"], detalle["invitacion_bloqueada"]), ([], False))
        publico = self.client.get(self.base).data
        self.assertEqual((publico["bloqueada"], publico["motivo_bloqueo"], publico["datos_faltantes"]),
                         (False, None, ["dni"]))
        permiso = self.permiso()
        res = self.responder(permiso, **self.SI)  # el "sí" sin el dato: lo exige el formulario (400)
        self.assertEqual((res.status_code, set(res.data["errores"])), (400, {"dni"}))
        self.assertEqual(RespuestaInvitado.objects.count(), 0)  # el permiso no se consumió
        # Si el propio "sí" trae el dato, se acepta
        self.assertEqual(self.responder(permiso, **self.SI, dni="12345678").status_code, 201)

    def test_confirmado_con_faltante_queda_bloqueada(self, *_):
        # Confirmó y después se vació un obligatorio (p. ej. el DNI se volvió obligatorio): aviso y bloqueo
        Invitado.objects.filter(pk=self.invitado.pk).update(estado="confirmado")
        with override_settings(API_REQUIERE_TOKEN=False):
            detalle = APIClient().get(f"/api/invitados/{self.invitado.pk}/").data
        self.assertEqual((detalle["datos_faltantes"], detalle["invitacion_bloqueada"]), (["dni"], True))
        publico = self.client.get(self.base).data
        self.assertEqual((publico["bloqueada"], publico["motivo_bloqueo"]), (True, "datos_incompletos"))
        permiso = self.permiso()  # el código funciona aunque esté bloqueada (lo usa /datos)
        res = self.responder(permiso, asistencia="no")
        self.assertEqual(res.status_code, 409, res.data)
        self.assertEqual(res.data, {"motivo": "datos_incompletos",
                                    "error": "Tu invitación aún no está lista: primero completa tus datos.",
                                    "datos_faltantes": ["dni"]})
        self.assertEqual(RespuestaInvitado.objects.count(), 0)  # el permiso no se consumió
        # Un "no" que trae el dato lo completa y se acepta
        res = self.responder(permiso, asistencia="no", dni="12345678")
        self.assertEqual(res.status_code, 201, res.data)
        self.invitado.refresh_from_db()
        self.assertEqual((self.invitado.estado, self.invitado.documento), ("rechazado", "12345678"))

    def test_ciclo_bloqueada_completa_por_datos_y_responde(self, *_):
        permiso = self.permiso()
        res = self.completar(permiso)  # /datos/ sigue exigiendo lo que falta
        self.assertEqual((res.status_code, set(res.data["errores"])), (400, {"dni"}))
        res = self.completar(permiso, dni="12345678")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["bloqueada"], res.data["motivo_bloqueo"]), (False, None))  # datos_completos
        self.assertFalse(self.client.get(self.base).data["bloqueada"])
        self.assertEqual(self.responder(permiso, **self.SI).status_code, 201)

    def test_acepta_datos_si_llegan(self, *_):
        res = self.responder(self.permiso(), **self.SI, dni="12345678", ap_materno="Ríos")
        self.assertEqual(res.status_code, 201, res.data)
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.documento, "12345678")
        res = self.responder(self.permiso(), asistencia="no")
        self.assertEqual(res.status_code, 201)
        res = self.responder(self.permiso(), **self.SI, dni="1")  # ya tiene DNI: se ignora
        self.assertEqual(res.status_code, 201, res.data)

    def test_pendiente_sin_nombre_no_esta_bloqueado_y_puede_decir_que_no(self, *_):
        # Solo le falta lo que completa al confirmar (nombres, apellido paterno): sin aviso ni bloqueo
        Invitado.objects.filter(pk=self.invitado.pk).update(nombres="", ap_paterno="", documento="12345678")
        publico = self.client.get(self.base).data
        self.assertEqual((publico["bloqueada"], set(publico["datos_faltantes"])), (False, {"nombres", "ap_paterno"}))
        res = self.responder(self.permiso(), asistencia="no")
        self.assertEqual(res.status_code, 201, res.data)


@override_settings(API_REQUIERE_TOKEN=False)
class PedirDatosFaltantesTests(TestCase):
    """Fase 2: el panel pide los datos faltantes por correo (propio) o WhatsApp (plantilla de invitación)."""
    URL = "/api/invitados/pedir-datos/"

    def setUp(self):
        # Confirmados: el aviso "Faltan datos" (y "pedir datos") es solo para ellos (`Q_SIN_AVISO`). El contacto
        # nunca falta (`CAMPOS_CONTACTO`): a los dos les falta el DNI
        crear = lambda **kw: Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", estado="confirmado", **kw)
        self.con_correo = crear(correo="a@test.com", telefono="+51911111111")         # falta DNI
        self.solo_celular = crear(telefono="+51922222222")                           # falta DNI, sin correo
        self.completo = crear(correo="c@test.com", telefono="+51933333333", documento="33333333")

    @patch("api.services.pedir_datos_service.enviar_invitacion_waba", return_value={"success": True})
    @patch("api.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
    def test_auto_correo_si_lo_tiene_si_no_whatsapp(self, mock_correo, mock_waba):
        res = APIClient().post(self.URL, {}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        canales = {d["invitado_id"]: (d["canal"], d["faltantes"]) for d in res.data["detalles"]}
        self.assertEqual(canales, {self.con_correo.id: ("correo", ["dni"]),
                                   self.solo_celular.id: ("whatsapp", ["dni"])})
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


@override_settings(API_REQUIERE_TOKEN=False)
class DatosGuardadosNuncaFaltanTests(TestCase):
    """
    Regresión: un dato que ya está guardado nunca figura como faltante, con cualquier combinación de
    `_activo` / `_obligatorio`.
    """
    # campo de la configuración → (clave en la respuesta del invitado, valor guardado)
    GUARDADO = {"nombres": ("nombres", "Ana María"), "ap_paterno": ("ap_paterno", "Ruiz"),
                "ap_materno": ("ap_materno", "Soto"), "dni": ("dni", "12345678"),
                "correo": ("correo", "ana@test.com"), "telefono": ("telefono", "+51987654321")}

    def setUp(self):
        from itertools import product
        self.product = product
        self.client = APIClient()
        # Registrado con todos sus datos, como en el panel
        res = self.client.post("/api/invitados/", {
            "nombres": "Ana María", "ap_paterno": "Ruiz", "ap_materno": "Soto", "dni": "12345678",
            "correo": "ana@test.com", "telefono": "987654321"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.completo = res.data["id"]

    def configurar(self, **campos):
        res = self.client.patch("/api/configuracion/", campos, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def comprobar_sin_faltantes(self, config, inactivos=()):
        """El invitado completo no falta en ningún lado y sus datos guardados se siguen devolviendo."""
        self.assertEqual({k: v for k, v in config["faltantes"].items() if v}, {}, config["faltantes"])
        self.assertEqual(self.client.get("/api/configuracion/").data["faltantes"], config["faltantes"])
        detalle = self.client.get(f"/api/invitados/{self.completo}/").data
        lista = next(i for i in self.client.get("/api/invitados/").data if i["id"] == self.completo)
        for data in (detalle, lista):
            self.assertEqual(data["datos_faltantes"], [])
            for campo, (clave, valor) in self.GUARDADO.items():
                # Un campo inactivo sale en null (sigue guardado); los demás, con su valor
                self.assertEqual(data[clave], None if campo in inactivos else valor, clave)
        incompletos = [i["id"] for i in self.client.get("/api/invitados/?incompletos=1").data]
        self.assertNotIn(self.completo, incompletos)
        invitado = Invitado.objects.get(pk=self.completo)  # nada se borra de la BD
        self.assertEqual((invitado.nombres, invitado.ap_paterno, invitado.ap_materno, invitado.documento,
                          invitado.correo, invitado.telefono),
                         ("Ana María", "Ruiz", "Soto", "12345678", "ana@test.com", "+51987654321"))

    def test_con_la_configuracion_por_defecto_no_falta_nada(self):
        self.comprobar_sin_faltantes(self.client.get("/api/configuracion/").data)

    def test_campos_activables_en_todas_las_combinaciones(self):
        for campo in ConfiguracionPanel.CAMPOS_ACTIVABLES:
            for activo, obligatorio in self.product((True, False), repeat=2):
                with self.subTest(campo=campo, activo=activo, obligatorio=obligatorio):
                    config = self.configurar(**{f"{campo}_activo": activo, f"{campo}_obligatorio": obligatorio})
                    self.comprobar_sin_faltantes(config, inactivos=() if activo else (campo,))
            self.configurar(**{f"{campo}_activo": True})

    def test_todos_los_apellidos_y_dni_inactivos_a_la_vez(self):
        config = self.configurar(ap_materno_activo=False, dni_activo=False)
        self.comprobar_sin_faltantes(config, inactivos=("ap_materno", "dni"))

    def test_correo_y_celular_en_todas_las_combinaciones(self):
        for correo, telefono in self.product((True, False), repeat=2):
            with self.subTest(correo=correo, telefono=telefono):
                self.comprobar_sin_faltantes(self.configurar(correo_obligatorio=correo,
                                                             telefono_obligatorio=telefono))

    def test_solo_figura_lo_obligatorio_que_de_verdad_esta_vacio(self):
        # Sin materno ni DNI (los dos opcionales al registrarlo)
        self.configurar(dni_obligatorio=False)
        sin_materno = self.client.post("/api/invitados/", {
            "nombres": "Beto", "ap_paterno": "Paz", "correo": "beto@test.com", "telefono": "987654322"},
            format="json").data["id"]
        # Confirmó así (el aviso del panel es solo para confirmados, `Q_SIN_AVISO`)
        Invitado.objects.filter(pk=sin_materno).update(estado="confirmado")
        self.assertEqual(self.client.get(f"/api/invitados/{sin_materno}/").data["datos_faltantes"], [])
        config = self.configurar(ap_materno_obligatorio=True, dni_obligatorio=True)
        self.assertEqual(self.client.get(f"/api/invitados/{sin_materno}/").data["datos_faltantes"],
                         ["ap_materno", "dni"])
        # El contacto nunca se cuenta (`CAMPOS_CONTACTO`)
        self.assertEqual(config["faltantes"], {"nombres": 0, "ap_paterno": 0, "ap_materno": 1, "dni": 1,
                                               "total": 1})
        self.assertEqual([i["id"] for i in self.client.get("/api/invitados/?incompletos=1").data], [sin_materno])

    def test_documento_que_no_es_dni_no_falta(self):
        # Pasaporte o carné: `dni` sale vacío por compatibilidad, pero el documento está guardado y no falta
        from api.models import TipoDocumento
        otro = next(t for t in TipoDocumento.values if t != TipoDocumento.DNI)
        Invitado.objects.filter(pk=self.completo).update(tipo_doc=otro, documento="AB123456")
        config = self.configurar(dni_obligatorio=True)
        data = self.client.get(f"/api/invitados/{self.completo}/").data
        self.assertEqual((data["datos_faltantes"], data["dni"], data["documento"]), ([], "", "AB123456"))
        self.assertEqual(config["faltantes"]["total"], 0)

    def test_exportar_completar_y_pedir_datos_no_lo_incluyen(self):
        from io import BytesIO
        from openpyxl import load_workbook
        hoja = load_workbook(BytesIO(self.client.get("/api/invitados/exportar/?incompletos=1").content)).active
        self.assertEqual(len(list(hoja.iter_rows(values_only=True))), 1)  # solo el encabezado
        with patch("api.services.pedir_datos_service.enviar_correo_simple") as correo, \
                patch("api.services.pedir_datos_service.enviar_invitacion_waba") as waba:
            res = self.client.post("/api/invitados/pedir-datos/", {"invitado_ids": [self.completo]}, format="json")
        self.assertEqual(res.data["total_procesados"], 0, res.data)
        correo.assert_not_called()
        waba.assert_not_called()
        # Completar por Excel nunca pisa lo guardado
        res = self.client.post("/api/invitados/importar/", {"modo": "completar", "filas": [{
            "fila": 2, "dni": "12345678", "nombres": "Otra", "ap_paterno": "Otro", "ap_materno": "Distinto",
            "correo": "otro@test.com", "telefono": "911111111"}]}, format="json")
        self.assertEqual((res.data["completados"], len(res.data["omitidos"])), ([], 1), res.data)
        self.assertEqual(Invitado.objects.get(pk=self.completo).ap_materno, "Soto")

    def test_invitacion_publica_no_pide_lo_guardado(self):
        from api.services.invitacion_service import datos_completos, datos_publicos
        invitado = Invitado.objects.get(pk=self.completo)
        publicos = datos_publicos(invitado)
        self.assertEqual(publicos["datos_faltantes"], [])
        self.assertEqual(publicos["invitado"]["ap_materno"], "Soto")
        self.assertEqual(datos_completos(invitado)["datos_faltantes"], [])


@override_settings(API_REQUIERE_TOKEN=False)
class NoAsistiraSinFaltantesPanelTests(TestCase):
    """Quien respondió que no asistirá (estado "rechazado") no tiene datos faltantes en el panel."""

    def setUp(self):
        self.client = APIClient()
        # Sin DNI: le falta con la configuración por defecto. Pendiente: el panel no lo avisa (`Q_SIN_AVISO`),
        # pero la invitación pública sí se lo pide
        self.inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
                                           telefono="+51987654321")
        self.otro = Invitado.objects.create(nombres="Beto", ap_paterno="Paz", correo="beto@test.com",
                                            telefono="+51987654322", estado="confirmado")  # también sin DNI

    def responder_desde_panel(self, estado):
        datos = {"estado": estado}
        if estado == "confirmado":
            datos.update(fecha_nacimiento="1990-01-01", consentimiento=True)
        res = self.client.post(f"/api/invitados/token/{self.inv.token}/", datos, format="json")
        self.assertEqual(res.status_code, 200, res.data)

    def faltantes(self, invitado):
        return self.client.get(f"/api/invitados/{invitado.pk}/").data["datos_faltantes"]

    def incompletos(self):
        return sorted(i["id"] for i in self.client.get("/api/invitados/?incompletos=1").data)

    def comprobar(self, no_asiste: bool):
        self.assertEqual(self.faltantes(self.inv) == [], no_asiste)
        self.assertNotEqual(self.faltantes(self.otro), [])  # el otro (confirmado) no cambia
        esperados = sorted([self.otro.id] + ([] if no_asiste else [self.inv.id]))
        self.assertEqual(self.incompletos(), esperados)
        self.assertEqual(self.client.get("/api/configuracion/").data["faltantes"]["total"], len(esperados))
        from io import BytesIO
        from openpyxl import load_workbook
        hoja = load_workbook(BytesIO(self.client.get("/api/invitados/exportar/?incompletos=1").content)).active
        self.assertEqual(len(list(hoja.iter_rows(values_only=True))) - 1, len(esperados))
        from api.services.invitacion_service import datos_completos, datos_publicos
        self.inv.refresh_from_db()
        self.assertEqual(datos_publicos(self.inv)["datos_faltantes"] == [], no_asiste)
        self.assertEqual(datos_completos(self.inv)["datos_faltantes"] == [], no_asiste)

    def ciclo(self):
        self.comprobar(no_asiste=False)
        self.responder_desde_panel("rechazado")
        self.comprobar(no_asiste=True)
        self.responder_desde_panel("confirmado")  # vuelve a aplicar
        self.comprobar(no_asiste=False)
        self.responder_desde_panel("rechazado")
        self.comprobar(no_asiste=True)

    def test_ciclo_desde_pendiente(self):
        from api.services.invitacion_service import datos_publicos
        # Pendiente: sin aviso en el panel, pero la invitación pública le pide el DNI
        self.assertEqual((self.faltantes(self.inv), self.incompletos()), ([], [self.otro.id]))
        self.assertEqual(datos_publicos(self.inv)["datos_faltantes"], ["dni"])
        self.responder_desde_panel("rechazado")
        self.comprobar(no_asiste=True)
        self.responder_desde_panel("confirmado")  # vuelve a aplicar
        self.comprobar(no_asiste=False)
        self.responder_desde_panel("rechazado")
        self.comprobar(no_asiste=True)

    def test_ciclo_desde_confirmado(self):
        Invitado.objects.filter(pk=self.inv.pk).update(estado="confirmado")
        self.ciclo()

    def test_cambio_manual_de_estado_tambien_cuenta(self):
        self.client.patch(f"/api/invitados/{self.inv.pk}/", {"estado": "rechazado"}, format="json")
        self.assertEqual(self.faltantes(self.inv), [])

    @patch("api.services.pedir_datos_service.enviar_invitacion_waba", return_value={"success": True})
    @patch("api.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
    def test_pedir_datos_no_le_envia_nada(self, mock_correo, mock_waba):
        self.responder_desde_panel("rechazado")
        res = self.client.post("/api/invitados/pedir-datos/", {"invitado_ids": [self.inv.id]}, format="json")
        self.assertEqual((res.data["total_procesados"], res.data["omitidos_no_asistiran"]), (0, 1), res.data)
        mock_correo.assert_not_called()
        mock_waba.assert_not_called()
        res = self.client.post("/api/invitados/pedir-datos/", {}, format="json")  # todos
        self.assertEqual([d["invitado_id"] for d in res.data["detalles"]], [self.otro.id])
        self.assertEqual(res.data["omitidos_no_asistiran"], 1)

    def test_completar_por_excel_sigue_funcionando(self):
        self.responder_desde_panel("rechazado")
        res = self.client.post("/api/invitados/importar/", {"modo": "completar", "filas": [{
            "fila": 2, "nombres": "Ana", "ap_paterno": "Ruiz", "correo": "ana@test.com", "dni": "12345678"}]},
            format="json")
        self.assertEqual(res.data["completados"], [{"fila": 2, "id": self.inv.id, "campos": ["dni"]}], res.data)


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("api.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("api.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class NoAsistiraSinFaltantesPublicoTests(TestCase):
    """En la invitación: "no" → nada que completar; un "sí" posterior vuelve a exigir lo que falta."""

    def setUp(self):
        cache.clear()
        self.invitado = Invitado.objects.create(nombres="María", ap_paterno="Pérez", ap_materno="Soto",
                                                telefono="+51987654321", correo="maria@correo.com")  # sin DNI
        self.base = f"/api/invitacion/{self.invitado.token}/"
        _, auth, secret = auth_service.crear_cliente("invitacion")
        self.client = APIClient()
        bearer = self.client.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer.data['access_token']}")

    def verificar(self) -> dict:
        cache.clear()
        # Cada paso del ciclo pide un código: se simula que pasó más de una hora (límite de 5 por hora)
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(hours=2))
        self.assertEqual(self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json").status_code, 200)
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data

    def permiso(self):
        return self.verificar()["token"]

    def responder(self, **datos):
        return APIClient().post("/api/respuestas/", {"codigo": self.invitado.token, **datos}, format="json",
                                HTTP_AUTHORIZATION=f"Bearer {self.permiso()}")

    SI = {"asistencia": "si", "edad": "25", "consentimiento": "on"}

    def no_y_luego_le_borran_el_dni(self):
        """Responde "no" con sus datos completos y después el panel le borra el DNI (un faltante)."""
        Invitado.objects.filter(pk=self.invitado.pk).update(documento="11112222")
        self.assertEqual(self.responder(asistencia="no").status_code, 201)
        Invitado.objects.filter(pk=self.invitado.pk).update(documento="")

    def ciclo(self):
        self.assertEqual(self.client.get(self.base).data["datos_faltantes_si_asiste"], ["dni"])
        self.no_y_luego_le_borran_el_dni()
        publico = self.client.get(self.base).data
        # Tras el "no": nada faltante (ni bloqueo), pero la lista real de lo que se exigirá si cambia a "sí"
        self.assertEqual((publico["datos_faltantes"], publico["datos_faltantes_si_asiste"]), ([], ["dni"]))
        self.assertFalse(publico["bloqueada"])
        verificado = self.verificar()  # datos_completos también lo trae
        self.assertEqual((verificado["datos_faltantes"], verificado["datos_faltantes_si_asiste"]), ([], ["dni"]))
        # /datos/: no exige nada (200 sin completar)
        res = APIClient().post(self.base + "datos/", {}, format="json",
                               HTTP_AUTHORIZATION=f"Bearer {self.permiso()}")
        self.assertEqual((res.status_code, res.data["completados"], res.data["datos_faltantes"]), (200, [], []))
        # Un "sí" sin el DNI no pasa: el formulario lo exige (400)
        res = self.responder(**self.SI)
        self.assertEqual(res.status_code, 400)
        self.assertIn("dni", res.data["errores"])
        self.assertEqual(self.responder(**self.SI, dni="12345678").status_code, 201)
        publico = self.client.get(self.base).data
        self.assertEqual((publico["datos_faltantes"], publico["datos_faltantes_si_asiste"]), ([], []))
        # Y otra vez "no", y el panel le vuelve a borrar el DNI: de nuevo nada faltante
        self.no_y_luego_le_borran_el_dni()
        publico = self.client.get(self.base).data
        self.assertEqual((publico["datos_faltantes"], publico["datos_faltantes_si_asiste"]), ([], ["dni"]))

    def test_ciclo(self, *_):
        self.ciclo()

    def test_pendiente_ambas_listas_coinciden(self, *_):
        publico = self.client.get(self.base).data
        self.assertEqual(publico["datos_faltantes"], publico["datos_faltantes_si_asiste"])
        self.assertNotIn("datos_faltantes_si_asiste", APIClient().get(f"/api/invitados/{self.invitado.pk}/").data)

    def test_quien_no_asiste_puede_completar_si_quiere(self, *_):
        self.no_y_luego_le_borran_el_dni()
        res = APIClient().post(self.base + "datos/", {"dni": "12345678"}, format="json",
                               HTTP_AUTHORIZATION=f"Bearer {self.permiso()}")
        self.assertEqual((res.status_code, res.data["completados"]), (200, ["dni"]))
        res = APIClient().post(self.base + "datos/", {"dni": "1"}, format="json",
                               HTTP_AUTHORIZATION=f"Bearer {self.permiso()}")
        self.assertEqual(res.status_code, 200)  # ya no le falta: se ignora


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="catering@test.com")
@patch("api.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("api.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class CamposRespuestaConfigurablesTests(TestCase):
    """Alergias y palabras para la quinceañera: Activo y Obligatorio en Ajustes."""

    def setUp(self):
        cache.clear()
        self.invitado = Invitado.objects.create(
            nombres="María", ap_paterno="Pérez", ap_materno="Soto", telefono="+51987654321",
            correo="maria@correo.com", documento="45678912",
            restricciones_alimentarias="Maní", mensaje_para_quinceanera="¡Felicidades!")
        self.base = f"/api/invitacion/{self.invitado.token}/"
        _, auth, secret = auth_service.crear_cliente("invitacion")
        self.client = APIClient()
        bearer = self.client.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer.data['access_token']}")

    def configurar(self, **campos):
        config, _ = ConfiguracionPanel.objects.get_or_create(pk=1)
        for campo, valor in campos.items():
            setattr(config, campo, valor)
        config.save()

    def responder(self, **datos):
        cache.clear()
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(hours=2))
        self.client.post(self.base + "otp/", {"canal": "correo"}, format="json")
        permiso = self.client.post(self.base + "otp/verificar/", {"canal": "correo", "otp": OTP_FIJO},
                                   format="json").data["token"]
        return APIClient().post("/api/respuestas/", {"codigo": self.invitado.token, **datos}, format="json",
                                HTTP_AUTHORIZATION=f"Bearer {permiso}")

    SI = {"asistencia": "si", "edad": "25", "consentimiento": "on"}

    def test_por_defecto_activos_y_opcionales(self, *_):
        config = ConfiguracionPanel.actual()
        self.assertEqual((config.alergias_activo, config.alergias_obligatorio, config.mensaje_activo,
                          config.mensaje_obligatorio), (True, False, True, False))
        publico = self.client.get(self.base).data
        self.assertEqual(publico["campos"], {"ap_paterno": True, "ap_materno": True,
                                             "alergias": True, "mensaje": True})
        self.assertEqual(publico["campos_obligatorios"], {"alergias": False, "mensaje": False})
        self.assertEqual(self.responder(**self.SI).status_code, 201)  # sin alergias ni mensaje: como siempre

    def test_obligatorios_exigidos_solo_en_el_si_con_formulario(self, *_):
        self.configurar(alergias_obligatorio=True, mensaje_obligatorio=True)
        self.assertEqual(self.client.get(self.base).data["campos_obligatorios"], {"alergias": True, "mensaje": True})
        res = self.responder(**self.SI)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(set(res.data["errores"]), {"alergias"})  # el primero que falta
        self.assertEqual(RespuestaInvitado.objects.count(), 0)  # no consumió el permiso
        res = self.responder(**self.SI, alergias="Ninguna")
        self.assertEqual(set(res.data["errores"]), {"mensaje"})
        self.assertEqual(self.responder(**self.SI, alergias="Ninguna", mensaje="¡Bravo!").status_code, 201)
        # El "no" y el "sí" que reutiliza la confirmación anterior no los exigen
        self.assertEqual(self.responder(asistencia="no").status_code, 201)
        self.assertEqual(self.responder(asistencia="si").status_code, 201)

    def test_inactivo_se_ignora_no_se_borra_y_no_va_al_catering(self, mock_otp, mock_correo, *_):
        self.configurar(alergias_activo=False, alergias_obligatorio=True, mensaje_activo=False)
        publico = self.client.get(self.base).data
        self.assertEqual((publico["campos"]["alergias"], publico["campos"]["mensaje"]), (False, False))
        self.assertEqual(publico["campos_obligatorios"], {"alergias": False, "mensaje": False})  # sin activo
        mock_correo.reset_mock()
        res = self.responder(**self.SI, alergias="Gluten", mensaje="Hola", canal_confirmacion="correo")
        self.assertEqual(res.status_code, 201, res.data)
        self.invitado.refresh_from_db()
        self.assertEqual((self.invitado.restricciones_alimentarias, self.invitado.mensaje_para_quinceanera),
                         ("Maní", "¡Felicidades!"))  # lo guardado no se borra ni se pisa
        r = RespuestaInvitado.objects.get()
        self.assertEqual((r.alergias, r.mensaje), ("", ""))
        destinos = [c.args[0] for c in mock_correo.call_args_list]
        self.assertNotIn("catering@test.com", destinos)
        texto = mock_correo.call_args_list[-1].args[2]  # confirmación por correo: sin esas filas
        self.assertNotIn("Alergias", texto)
        self.assertNotIn("Mensaje para la quinceañera", texto)

    def test_panel_y_datos_completos_lo_ocultan(self, *_):
        from api.services.invitacion_service import datos_completos
        self.invitado.estado = "confirmado"
        self.invitado.save()
        self.configurar(alergias_activo=False)
        panel = APIClient()
        with override_settings(API_REQUIERE_TOKEN=False):
            detalle = panel.get(f"/api/invitados/{self.invitado.pk}/").data
            por_token = panel.get(f"/api/invitados/token/{self.invitado.token}/").data
            # Editar con el campo vacío (estado del formulario) no lo borra
            panel.patch(f"/api/invitados/{self.invitado.pk}/", {"restricciones_alimentarias": ""}, format="json")
        self.assertEqual((detalle["restricciones_alimentarias"], detalle["mensaje_para_quinceanera"]),
                         (None, "¡Felicidades!"))
        self.assertIsNone(por_token["restricciones_alimentarias"])
        self.assertIsNone(datos_completos(self.invitado)["respuesta"]["alergias"])
        self.invitado.refresh_from_db()
        self.assertEqual(self.invitado.restricciones_alimentarias, "Maní")

    def test_no_entran_en_datos_faltantes(self, *_):
        self.configurar(alergias_obligatorio=True, mensaje_obligatorio=True)
        Invitado.objects.filter(pk=self.invitado.pk).update(restricciones_alimentarias="", mensaje_para_quinceanera="",
                                                            estado="confirmado")
        self.invitado.refresh_from_db()
        self.assertEqual(ConfiguracionPanel.actual().datos_faltantes(self.invitado), [])
        self.assertEqual(ConfiguracionPanel.actual().conteo_faltantes()["total"], 0)


@override_settings(API_REQUIERE_TOKEN=False)
class GarantiasFormularioPanelTests(TestCase):
    """Lo que el panel da por hecho al editar e importar."""

    def setUp(self):
        self.client = APIClient()
        # Todo obligatorio (también el materno) y le faltan datos: sin DNI ni materno (lo exige el formulario
        # público, no el panel)
        self.client.patch("/api/configuracion/", {"ap_materno_obligatorio": True}, format="json")
        self.inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
                                           telefono="+51911111111")

    def patch(self, datos):
        return self.client.patch(f"/api/invitados/{self.inv.pk}/", datos, format="json")

    def test_no_exige_lo_obligatorio_de_ajustes(self):
        # "Obligatorio" rige el formulario público: el panel acepta vacíos el DNI y el materno
        for clave in ("ap_materno", "dni"):
            with self.subTest(clave=clave):
                self.assertEqual(self.patch({clave: ""}).status_code, 200)
        # Del contacto, solo que quede uno
        self.assertEqual(self.patch({"correo": ""}).status_code, 200)
        res = self.patch({"telefono": ""})
        self.assertEqual((res.status_code, set(res.data)), (400, {"correo", "telefono"}))

    def test_nombres_y_paterno_nunca_se_exigen_en_el_panel(self):
        # Los completa el invitado al confirmar
        for clave in ("nombres", "ap_paterno"):
            with self.subTest(clave=clave):
                self.assertEqual(self.patch({clave: ""}).status_code, 200)

    def test_lo_que_no_llega_no_se_exige(self):
        # Cambio rápido de estado: solo estado y pases_confirmados, aunque le falten DNI y materno
        res = self.patch({"estado": "confirmado", "pases_confirmados": 1})
        self.assertEqual(res.status_code, 200, res.data)

    def test_no_puede_quedar_sin_contacto(self):
        self.client.patch("/api/configuracion/", {"correo_obligatorio": False, "telefono_obligatorio": False},
                          format="json")
        self.assertEqual(self.patch({"correo": ""}).status_code, 200)  # le queda el celular
        res = self.patch({"telefono": ""})
        self.assertEqual(set(res.data), {"correo", "telefono"})

    def test_datos_inactivos_ausentes_no_rompen_nada(self):
        self.client.patch("/api/configuracion/", {"dni_activo": False, "ap_materno_activo": False}, format="json")
        res = self.client.post("/api/invitados/", {"nombres": "Beto", "ap_paterno": "Paz",
                                                   "correo": "b@t.com", "telefono": "922222222"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(self.patch({"notas_internas": "x"}).status_code, 200)
        res = self.client.post("/api/invitados/importar/", {"filas": [
            {"fila": 2, "nombres": "Caro", "ap_paterno": "Luna", "correo": "c@t.com", "telefono": "933333333"}]},
            format="json")
        self.assertEqual(res.data["importados"], 1, res.data)

    def excel(self, encabezado, fila):
        from io import BytesIO
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        libro = Workbook()
        libro.active.append(encabezado)
        libro.active.append(fila)
        salida = BytesIO()
        libro.save(salida)
        return SimpleUploadedFile("c.xlsx", salida.getvalue())

    def completar_excel(self, encabezado, fila):
        return self.client.post("/api/invitados/importar/", {
            "archivo": self.excel(encabezado, fila), "modo": "completar"}, format="multipart")

    def test_completar_sin_columnas_del_alta(self):
        # Ninguna columna mínima: basta lo que identifica (aquí el DNI) y lo que se llena
        Invitado.objects.filter(pk=self.inv.pk).update(documento="12345678")
        res = self.completar_excel(["DNI", "APELLIDO MATERNO"], ["12345678", "Soto"])
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["completados"], [{"fila": 2, "id": self.inv.pk, "campos": ["ap_materno"]}])

    def test_importar_al_registrar_sin_nombre(self):
        # NOMBRE y APELLIDO PATERNO ya no son columnas obligatorias: basta lo que exige el panel y un contacto
        res = self.client.post("/api/invitados/importar/", {
            "archivo": self.excel(["DNI", "APELLIDO MATERNO", "CORREO", "TELEFONO"],
                                  ["22222222", "Soto", "x@t.com", "922222222"])}, format="multipart")
        self.assertEqual((res.status_code, res.data["importados"]), (200, 1), res.data)
        nuevo = Invitado.objects.get(documento="22222222")
        self.assertEqual((nuevo.nombres, nuevo.ap_paterno), ("", ""))
        # Una fila sin nombre ni DNI que repite el contacto de otro sin nombre: repetida por contacto
        self.client.patch("/api/configuracion/", {"dni_obligatorio": False}, format="json")
        res = self.client.post("/api/invitados/importar/", {"filas": [
            {"fila": 2, "ap_materno": "Rey", "correo": "x@t.com"}]}, format="json")
        self.assertEqual(len(res.data["omitidos"]), 1, res.data)

    def test_completar_reintento_json_solo_con_nombre_y_lo_que_se_llena(self):
        # Formato de lo que se llena: un DNI inválido es error de la fila (no se guarda)
        res = self.client.post("/api/invitados/importar/", {"modo": "completar", "filas": [
            {"fila": 2, "nombres": "Ana", "ap_paterno": "Ruiz", "correo": "ana@test.com", "dni": "123"}]},
            format="json")
        self.assertEqual(res.data["errores"][0]["errores"], {"dni": "El DNI debe tener 8 dígitos."}, res.data)
        # Sin ninguna otra columna del alta (ni celular ni materno obligatorio): solo identifica y llena
        res = self.client.post("/api/invitados/importar/", {"modo": "completar", "filas": [
            {"fila": 2, "nombres": "Ana", "ap_paterno": "Ruiz", "correo": "ana@test.com", "dni": "12345678"}]},
            format="json")
        self.assertEqual(res.data["completados"], [{"fila": 2, "id": self.inv.pk, "campos": ["dni"]}], res.data)


@override_settings(API_REQUIERE_TOKEN=False)
class InvitacionBloqueadaPanelTests(TestCase):
    """Con el aviso "Faltan datos", no se le envían invitaciones (sí "Pedir datos") y el panel lo marca."""

    def setUp(self):
        self.client = APIClient()
        self.completo = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
                                                telefono="+51911111111", documento="11111111")
        # Confirmado: el aviso "Faltan datos" no aplica a quien aún no responde (da sus datos al confirmar)
        self.sin_dni = Invitado.objects.create(nombres="Beto", ap_paterno="Paz", correo="beto@test.com",
                                               telefono="+51922222222", estado="confirmado")

    def bloqueada(self, invitado):
        return self.client.get(f"/api/invitados/{invitado.pk}/").data["invitacion_bloqueada"]

    def test_panel_marca_bloqueada(self):
        self.assertEqual((self.bloqueada(self.completo), self.bloqueada(self.sin_dni)), (False, True))
        lista = {i["id"]: i["invitacion_bloqueada"] for i in self.client.get("/api/invitados/").data}
        self.assertEqual(lista, {self.completo.pk: False, self.sin_dni.pk: True})
        # La vista previa por token del panel no se bloquea (el anfitrión puede responder por él)
        res = self.client.get(f"/api/invitados/token/{self.sin_dni.token}/")
        self.assertEqual(res.status_code, 200)

    # Con `return_value`: si el bloqueo no frena el envío, la vista responde con un dict y el test falla en el
    # 409. Un MagicMock pelado dentro de `Response` hace que el JSON de DRF lo expanda sin fin (agota la RAM).
    @patch("api.views.enviar_invitacion_correo", return_value={"success": True})
    @patch("api.views.enviar_invitacion_waba", return_value={"success": True})
    def test_envio_individual_409_sin_envio(self, mock_waba, mock_correo):
        for ruta in ("enviar-waba", "enviar-correo"):
            res = self.client.post(f"/api/invitados/{self.sin_dni.pk}/{ruta}/", {}, format="json")
            self.assertEqual(res.status_code, 409, ruta)
            self.assertEqual(res.data, {"motivo": "datos_incompletos",
                                        "error": "Tu invitación aún no está lista: primero completa tus datos.",
                                        "datos_faltantes": ["dni"]})
        mock_waba.assert_not_called()
        mock_correo.assert_not_called()
        self.assertFalse(Envio.objects.exists())

    def test_envio_masivo_los_omite_tambien_con_ids(self):
        for ruta, mock_ruta in (("enviar-masivo-waba", "api.views.enviar_invitacion_waba"),
                                ("enviar-masivo-correo", "api.views.enviar_invitacion_correo")):
            for cuerpo in ({}, {"invitado_ids": [self.completo.pk, self.sin_dni.pk]}):
                with self.subTest(ruta=ruta, cuerpo=cuerpo), \
                        patch(mock_ruta, return_value={"success": True}) as mock:
                    res = self.client.post(f"/api/invitados/{ruta}/", cuerpo, format="json")
                    self.assertEqual({c.kwargs["invitado"].pk for c in mock.call_args_list}, {self.completo.pk})
                    self.assertEqual(res.data["omitidos_datos_incompletos"], 1)
                    self.assertEqual(res.data["filtros"]["omitidos_datos_incompletos"], 1)

    @patch("api.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
    def test_pedir_datos_si_les_envia(self, mock_correo):
        res = self.client.post("/api/invitados/pedir-datos/", {}, format="json")
        self.assertEqual([d["invitado_id"] for d in res.data["detalles"]], [self.sin_dni.pk])

    def test_exenciones_no_bloquean(self):
        Invitado.objects.filter(pk=self.sin_dni.pk).update(estado="rechazado")
        self.assertFalse(self.bloqueada(self.sin_dni))  # no asistirá
        # Pendiente al que solo le falta lo que da al confirmar (nombres, apellido paterno): sin bloqueo
        Invitado.objects.filter(pk=self.sin_dni.pk).update(estado="pendiente", documento="22222222",
                                                           nombres="", ap_paterno="")
        self.assertFalse(self.bloqueada(self.sin_dni))
        # El mismo, ya confirmado: sí cuenta
        Invitado.objects.filter(pk=self.sin_dni.pk).update(estado="confirmado")
        self.assertTrue(self.bloqueada(self.sin_dni))

    def test_volver_obligatorio_un_campo_bloquea_al_instante_incluso_a_confirmados(self):
        Invitado.objects.filter(pk=self.completo.pk).update(estado="confirmado")
        self.assertFalse(self.bloqueada(self.completo))
        self.client.patch("/api/configuracion/", {"ap_materno_obligatorio": True}, format="json")
        self.assertTrue(self.bloqueada(self.completo))  # le falta el materno: bloqueada aunque confirmó
        self.client.patch("/api/configuracion/", {"ap_materno_obligatorio": False}, format="json")
        self.assertFalse(self.bloqueada(self.completo))


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("api.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("api.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class ReglaUnicaTests(TestCase):
    """
    Una sola regla: el panel solo exige un contacto (correo o celular) y el formulario público pide lo
    obligatorio vacío y pregunta como opcional lo opcional vacío (nunca correo ni celular, `CAMPOS_CONTACTO`).
    """

    def setUp(self):
        cache.clear()
        # DNI y materno opcionales (`correo_obligatorio` no tiene efecto: se deja como en el escenario original)
        ConfiguracionPanel.objects.create(pk=1, dni_obligatorio=False, correo_obligatorio=False)
        self.panel = APIClient()
        self.client = APIClient()
        _, auth, secret = auth_service.crear_cliente("invitacion")
        bearer = self.client.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer.data['access_token']}")

    def registrar(self, **datos):
        with override_settings(API_REQUIERE_TOKEN=False):
            return self.panel.post("/api/invitados/", datos, format="json")

    def permiso(self, invitado):
        cache.clear()
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(hours=2))
        base = f"/api/invitacion/{invitado.token}/"
        self.client.post(base + "otp/", {"canal": "whatsapp"}, format="json")
        return self.client.post(base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO},
                                format="json").data["token"]

    def responder(self, invitado, **datos):
        return APIClient().post("/api/respuestas/", {"codigo": invitado.token, **datos}, format="json",
                                HTTP_AUTHORIZATION=f"Bearer {self.permiso(invitado)}")

    SI = {"asistencia": "si", "edad": "30", "consentimiento": "on"}

    def test_registrado_solo_con_celular_recibe_su_invitacion_y_completa_al_confirmar(self, *_):
        res = self.registrar(telefono="987654321")
        self.assertEqual(res.status_code, 201, res.data)
        # Sin aviso ni bloqueo: lo que falta (nombres, apellido paterno) lo da al confirmar
        self.assertEqual((res.data["datos_faltantes"], res.data["invitacion_bloqueada"]), ([], False))
        inv = Invitado.objects.get(pk=res.data["id"])
        with override_settings(API_REQUIERE_TOKEN=False), \
                patch("api.views.enviar_invitacion_waba", return_value={"success": True}) as mock_waba:
            res = self.panel.post("/api/invitados/enviar-masivo-waba/", {}, format="json")
        self.assertEqual([c.kwargs["invitado"].pk for c in mock_waba.call_args_list], [inv.pk])
        self.assertEqual(res.data["omitidos_datos_incompletos"], 0)
        # La invitación pública: obligatorios y opcionales vacíos, y compatibilidad `modo_formulario: true`
        publico = self.client.get(f"/api/invitacion/{inv.token}/").data
        self.assertEqual(publico["datos_faltantes"], ["nombres", "ap_paterno"])
        self.assertEqual(publico["datos_faltantes_si_asiste"], ["nombres", "ap_paterno"])
        self.assertEqual(publico["datos_opcionales"], ["ap_materno", "dni"])  # nunca el contacto
        self.assertTrue(publico["modo_formulario"])
        self.assertFalse(publico["bloqueada"])
        # El "sí" exige nombres y apellido paterno; los opcionales no
        res = self.responder(inv, **self.SI)
        self.assertEqual((res.status_code, set(res.data["errores"])), (400, {"nombres", "ap_paterno"}))
        res = self.responder(inv, **self.SI, nombres="Rosa", ap_paterno="Díaz")
        self.assertEqual(res.status_code, 201, res.data)
        inv.refresh_from_db()
        self.assertEqual((inv.nombres, inv.ap_paterno, inv.documento, inv.correo), ("Rosa", "Díaz", "", ""))

    def test_opcionales_se_aceptan_si_llegan_con_formato(self, *_):
        inv = Invitado.objects.get(pk=self.registrar(telefono="987654321").data["id"])
        res = self.responder(inv, **self.SI, nombres="Rosa", ap_paterno="Díaz", dni="123")
        self.assertEqual((res.status_code, set(res.data["errores"])), (400, {"dni"}))  # formato
        res = self.responder(inv, **self.SI, nombres="Rosa", ap_paterno="Díaz", dni="12345678",
                             correo="Rosa@C.com", ap_materno="Ríos")
        self.assertEqual(res.status_code, 201, res.data)
        inv.refresh_from_db()
        # El correo que llega por la invitación pública se ignora (el contacto lo registra el anfitrión)
        self.assertEqual((inv.documento, inv.correo, inv.ap_materno), ("12345678", "", "Ríos"))
        publico = self.client.get(f"/api/invitacion/{inv.token}/").data
        self.assertEqual((publico["datos_faltantes"], publico["datos_opcionales"]), ([], []))

    def test_pagina_de_datos_exige_obligatorios_y_acepta_opcionales(self, *_):
        inv = Invitado.objects.get(pk=self.registrar(telefono="987654321").data["id"])
        Invitado.objects.filter(pk=inv.pk).update(estado="confirmado")  # confirmado sin nombre: aviso y bloqueo
        base = f"/api/invitacion/{inv.token}/"
        self.assertTrue(self.client.get(base).data["bloqueada"])
        permiso = self.permiso(inv)
        res = APIClient().post(base + "datos/", {"dni": "12345678"}, format="json",
                               HTTP_AUTHORIZATION=f"Bearer {permiso}")
        self.assertEqual((res.status_code, set(res.data["errores"])), (400, {"nombres", "ap_paterno"}))
        res = APIClient().post(base + "datos/", {"nombres": "Rosa", "ap_paterno": "Díaz", "dni": "12345678"},
                               format="json", HTTP_AUTHORIZATION=f"Bearer {permiso}")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((set(res.data["completados"]), res.data["bloqueada"]),
                         ({"nombres", "ap_paterno", "dni"}, False))
        self.assertEqual(res.data["datos_opcionales"], ["ap_materno"])  # nunca el contacto

    def test_panel_no_exige_lo_de_ajustes_ni_el_nombre(self, *_):
        ConfiguracionPanel.objects.filter(pk=1).update(dni_obligatorio=True)
        # Obligatorio en Ajustes, pero lo pide el formulario público: el panel solo exige un contacto
        res = self.registrar(telefono="987654321")
        self.assertEqual(res.status_code, 201, res.data)  # sin DNI, nombre ni apellido paterno
        res = self.registrar(dni="12345678")
        self.assertEqual(set(res.data), {"correo", "telefono"})

    def test_pedir_datos_omite_a_los_pendientes(self, *_):
        sin_nombre = Invitado.objects.get(pk=self.registrar(telefono="987654321").data["id"])
        ConfiguracionPanel.objects.filter(pk=1).update(dni_obligatorio=True)  # ahora le falta también el DNI
        otro = Invitado.objects.create(nombres="Luz", ap_paterno="Paz", telefono="+51911111111")
        pedir = lambda: self.panel.post("/api/invitados/pedir-datos/", {}, format="json")
        with override_settings(API_REQUIERE_TOKEN=False), \
                patch("api.services.pedir_datos_service.enviar_invitacion_waba", return_value={"success": True}):
            res = pedir()
            # Pendientes: todo lo vacío se les pide al confirmar (`Q_SIN_AVISO`), aunque falte el DNI
            self.assertEqual((res.data["total_procesados"], res.data["omitidos_sin_responder"]), (0, 2))
            # Confirmado sin DNI: tiene el aviso y se le pide
            Invitado.objects.filter(pk=otro.pk).update(estado="confirmado")
            res = pedir()
        self.assertEqual([d["invitado_id"] for d in res.data["detalles"]], [otro.pk])
        self.assertEqual(res.data["omitidos_sin_responder"], 1)
        self.assertNotIn(sin_nombre.pk, [d["invitado_id"] for d in res.data["detalles"]])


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
        # Formato de DNI y correo. Sin error de contacto: llegó un correo (inválido), y el nombre lo completa
        # el invitado
        self.assertEqual(set(errores[6]), {"dni", "correo"})
        self.assertEqual(res.data["errores"][1]["datos"]["ap_paterno"], "Mal")

    def test_reintenta_filas_corregidas_en_json(self):
        # El panel no exige el DNI, pero si llega se valida su formato
        res = self.subir([["4567", "Ana", "Ruiz", "", "ana@test.com", "987654321"]])
        self.assertEqual(res.data["importados"], 0)
        self.assertEqual(set(res.data["errores"][0]["errores"]), {"dni"})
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
        from itertools import count
        dni = count(10000001)  # datos completos: ninguno queda bloqueado por "Faltan datos"
        crear = lambda n, **kw: Invitado.objects.create(
            nombre_completo=n, correo=f"{n.split()[0].lower()}@example.com", telefono="+51987654321",
            documento=str(next(dni)), **kw)
        self.pendiente = crear("Ana Pendiente")
        self.enviado = crear("Beto Enviado")
        self.confirmado = crear("Carla Confirmada", estado=EstadoInvitado.CONFIRMADO)
        self.rechazado = crear("Dino Rechazado", estado=EstadoInvitado.RECHAZADO)
        self.cancelado = crear("Eva Cancelada", estado=EstadoInvitado.CANCELADO)
        self.anulado = crear("Fito Anulado", activa=False)
        self.sin_correo = Invitado.objects.create(nombre_completo="Gino Sincorreo", telefono="+51987654322",
                                                  documento="10000099")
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
                         {"destinatarios": "todos", "omitir_enviados": True, "omitidos_sin_dato": 1,
                          "omitidos_datos_incompletos": 0})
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
        # Correo opcional: a Gino no le falta nada (con el correo obligatorio estaría bloqueado, ver abajo)
        ConfiguracionPanel.objects.create(pk=1, correo_obligatorio=False)
        with patch("api.views.enviar_invitacion_waba", return_value={"success": True}) as mock:
            res = self.client.post("/api/invitados/enviar-masivo-waba/", {"destinatarios": "pendientes"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual({c.kwargs["invitado"].id for c in mock.call_args_list},
                         {self.pendiente.id, self.sin_correo.id})

    def test_ignora_a_quien_no_tiene_el_dato_del_canal(self):
        sin_celular = Invitado.objects.create(nombre_completo="Hugo Sincelular", correo="hugo@example.com",
                                              documento="10000098")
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


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("api.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("api.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("api.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class HistorialRespuestasTests(TestCase):
    """
    El historial es la fuente de verdad (`respuestas_service`): la respuesta que cuenta es
    `Invitado.respuesta_vigente`; el panel la limpia, la revierte a la anterior o restaura cualquiera.
    """

    def setUp(self):
        cache.clear()
        self.inv = Invitado.objects.create(
            nombres="María", ap_paterno="Pérez", ap_materno="Soto", documento="12345678",
            telefono="+51987654321", correo="maria@correo.com", pases_asignados=2, notas_internas="mesa 4")
        self.base = f"/api/invitacion/{self.inv.token}/"
        self.client = APIClient()
        _, auth, secret = auth_service.crear_cliente("invitacion")
        bearer = self.client.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer.data['access_token']}")

    SI = {"asistencia": "si", "edad": "25", "consentimiento": "on", "alergias": "Maní", "mensaje": "¡Felices XV!",
          "canal_confirmacion": "correo"}
    REGISTRO = ("nombres", "ap_paterno", "ap_materno", "documento", "correo", "telefono", "pases_asignados",
                "notas_internas")

    def permiso(self):
        cache.clear()
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(hours=2))
        self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")
        res = self.client.post(self.base + "otp/verificar/", {"canal": "whatsapp", "otp": OTP_FIJO}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["token"]

    def responder(self, permiso=None, **datos):
        res = APIClient().post("/api/respuestas/", {"codigo": self.inv.token, **datos}, format="json",
                               HTTP_AUTHORIZATION=f"Bearer {permiso or self.permiso()}")
        self.inv.refresh_from_db()
        return res

    def panel(self, ruta, metodo="post"):
        with override_settings(API_REQUIERE_TOKEN=False):
            res = getattr(APIClient(), metodo)(f"/api/invitados/{self.inv.pk}/{ruta}", {}, format="json")
        self.inv.refresh_from_db()
        return res

    def registro(self, data):
        return tuple(data[c] for c in self.REGISTRO)

    def tres_respuestas(self):
        """si (25) → no → si sin formulario (reutiliza la primera). Devuelve las tres filas, de la más antigua."""
        self.assertEqual(self.responder(**self.SI).status_code, 201)
        self.assertEqual(self.responder(asistencia="no", mensaje="No podré").status_code, 201)
        self.assertEqual(self.responder(asistencia="si").status_code, 201)
        return list(RespuestaInvitado.objects.filter(invitado=self.inv).order_by("creado_en", "id"))

    def test_la_nueva_respuesta_es_la_vigente_y_cada_fila_basta_sola(self, *_):
        primera, no, reutilizada = self.tres_respuestas()
        self.assertEqual(self.inv.respuesta_vigente_id, reutilizada.id)
        # El "sí" sin formulario copió los datos que reutilizó
        self.assertEqual((reutilizada.edad, reutilizada.alergias, reutilizada.consentimiento),
                         (25, "Maní", "on"))
        detalle = self.panel("", "get").data
        self.assertEqual((detalle["respuesta_vigente_id"], detalle["ultima_respuesta"]["id"],
                          detalle["total_respuestas"], detalle["puede_revertir"]),
                         (reutilizada.id, reutilizada.id, 3, True))

    def test_historial_ordenado_con_la_vigente_marcada(self, *_):
        primera, no, reutilizada = self.tres_respuestas()
        res = self.panel("respuestas/", "get")
        self.assertEqual(res.status_code, 200)
        self.assertEqual([(r["id"], r["asistencia"], r["vigente"]) for r in res.data],
                         [(reutilizada.id, "si", True), (no.id, "no", False), (primera.id, "si", False)])
        self.assertEqual((res.data[2]["edad"], res.data[2]["alergias"], res.data[2]["mensaje"],
                          res.data[2]["verificado_por"]), (25, "Maní", "¡Felices XV!", "whatsapp"))

    def test_limpiar_deja_pendiente_y_conserva_el_registro(self, *_):
        self.assertEqual(self.responder(**self.SI).status_code, 201)
        antes = self.registro(self.panel("", "get").data)
        res = self.panel("limpiar-respuesta/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["estado"], res.data["edad"], res.data["restricciones_alimentarias"],
                          res.data["mensaje_para_quinceanera"], res.data["respondido_en"], res.data["canal_preferido"],
                          res.data["pases_confirmados"], res.data["pases"], res.data["tutor"],
                          res.data["consentimiento"], res.data["ultima_respuesta"], res.data["respuesta_vigente_id"]),
                         ("pendiente", None, "", "", None, None, 0, [], None, False, None, None))
        self.assertEqual((res.data["total_respuestas"], res.data["puede_revertir"]), (1, True))
        self.assertEqual(self.registro(res.data), antes)
        self.assertEqual(RespuestaInvitado.objects.count(), 1)  # nada se borra
        # La invitación pública: como si no hubiera contestado
        publico = self.client.get(self.base).data
        self.assertEqual((publico["respuesta"], publico["datos_registrados"], publico["canal_preferido"]),
                         (None, False, None))
        # El "sí" sin formulario ya no tiene qué reutilizar
        res = self.responder(asistencia="si")
        self.assertEqual((res.status_code, set(res.data["errores"])), (400, {"edad"}))

    def test_responder_tras_limpiar_reemplaza(self, *_):
        self.assertEqual(self.responder(**self.SI).status_code, 201)
        self.panel("limpiar-respuesta/")
        res = self.responder(asistencia="si", edad="30", consentimiento="on", alergias="", mensaje="Otra vez")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual((self.inv.estado, self.inv.edad, self.inv.restricciones_alimentarias,
                          self.inv.mensaje_para_quinceanera, self.inv.canal_preferido),
                         ("confirmado", 30, "", "Otra vez", None))  # no eligió medio: nada del anterior
        self.assertEqual(self.inv.respuesta_vigente, RespuestaInvitado.objects.order_by("-id").first())

    def test_revertir_vuelve_a_la_anterior_y_tras_limpiar_a_la_mas_reciente(self, *_):
        primera, no, reutilizada = self.tres_respuestas()
        res = self.panel("revertir-respuesta/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["respuesta_vigente_id"], res.data["estado"], res.data["edad"],
                          res.data["pases"], res.data["tutor"], res.data["mensaje_para_quinceanera"]),
                         (no.id, "rechazado", None, [], None, "No podré"))
        self.assertTrue(self.client.get(self.base).data["datos_registrados"])  # un "no" posterior no lo borra
        res = self.panel("revertir-respuesta/")
        self.assertEqual((res.data["respuesta_vigente_id"], res.data["estado"], res.data["puede_revertir"]),
                         (primera.id, "confirmado", False))
        self.assertEqual(self.panel("revertir-respuesta/").data["motivo"], "sin_anterior")
        # Tras limpiar, "Revertir" vuelve a la más reciente
        self.panel("limpiar-respuesta/")
        res = self.panel("revertir-respuesta/")
        self.assertEqual((res.data["respuesta_vigente_id"], res.data["estado"]), (reutilizada.id, "confirmado"))

    def test_restaurar_cualquiera_recalcula_tutor_y_pase_1(self, *_):
        primera, no, reutilizada = self.tres_respuestas()
        # Acompañantes del panel: restaurar un "no" desde el panel los quita y deja pases_confirmados en 0
        Pase.objects.create(invitado=self.inv, numero=2, nombre_completo="Acompañante")
        Invitado.objects.filter(pk=self.inv.pk).update(pases_confirmados=2)
        self.panel(f"respuestas/{no.id}/restaurar/")
        self.assertEqual((self.inv.estado, self.inv.pases.count(), self.inv.pases_confirmados), ("rechazado", 0, 0))
        res = self.panel(f"respuestas/{primera.id}/restaurar/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data["estado"], res.data["edad"], res.data["restricciones_alimentarias"],
                          res.data["mensaje_para_quinceanera"], res.data["canal_preferido"],
                          res.data["respondido_en"] is not None),
                         ("confirmado", 25, "Maní", "¡Felices XV!", "correo", True))
        self.assertEqual((res.data["tutor"]["consentimiento"], res.data["consentimiento"]), (True, True))
        self.assertEqual([(p["numero"], p["es_titular"], p["dni"]) for p in res.data["pases"]],
                         [(1, True, "12345678")])
        res = self.panel(f"respuestas/{primera.id}/restaurar/")
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "ya_vigente"))
        otro = Invitado.objects.create(nombres="Luz", correo="l@c.com")
        ajena = RespuestaInvitado.objects.create(invitado=otro, asistencia="si", edad=20, verificado_por="correo")
        self.assertEqual(self.panel(f"respuestas/{ajena.id}/restaurar/").status_code, 404)

    def test_acciones_del_panel_invalidan_codigos_y_permisos_anteriores(self, *_):
        self.assertEqual(self.responder(**self.SI).status_code, 201)
        permiso = self.permiso()  # emitido antes de limpiar
        cache.clear()
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(hours=2))
        self.client.post(self.base + "otp/", {"canal": "whatsapp"}, format="json")  # código pendiente
        self.panel("limpiar-respuesta/")
        self.assertFalse(CodigoVerificacion.objects.filter(invitado=self.inv, usado=False).exists())
        res = self.responder(permiso, asistencia="no")
        self.assertEqual((res.status_code, res.data["motivo"], res.data["pedir_otp"]), (401, "permiso_vencido", True))
        self.assertEqual(APIClient().get(self.base + "permiso/", HTTP_AUTHORIZATION=f"Bearer {permiso}").status_code,
                         401)
        self.assertEqual(self.responder(asistencia="no").status_code, 201)  # con un OTP nuevo sí

    def test_errores_409(self, *_):
        res = self.panel("limpiar-respuesta/")  # nunca respondió
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "sin_respuesta"))
        self.assertEqual(self.panel("revertir-respuesta/").data["motivo"], "sin_anterior")
        self.assertEqual(self.responder(**self.SI).status_code, 201)
        # Ya ingresó: no se le puede dejar sin respuesta ni como "no"
        self.inv.pases.filter(numero=1).update(ingreso_en=timezone.now())
        res = self.panel("limpiar-respuesta/")
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "ingreso_registrado"))
        self.assertEqual(self.inv.estado, "confirmado")
        self.inv.pases.update(ingreso_en=None)
        Invitado.objects.filter(pk=self.inv.pk).update(estado="cancelado")
        res = self.panel("limpiar-respuesta/")
        self.assertEqual((res.status_code, res.data["motivo"]), (409, "cancelado"))

    def test_estado_manual_vale_hasta_la_siguiente_accion(self, *_):
        self.assertEqual(self.responder(**self.SI).status_code, 201)
        with override_settings(API_REQUIERE_TOKEN=False):
            APIClient().patch(f"/api/invitados/{self.inv.pk}/", {"estado": "pendiente"}, format="json")
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.estado, "pendiente")
        # "Revertir a pendiente" manual: puede volver a confirmar, y la nueva pasa a ser la vigente
        res = self.responder(asistencia="si", edad="40", consentimiento="on")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual((self.inv.estado, self.inv.edad), ("confirmado", 40))
        # Restaurar la primera deja el estado coherente con ella
        primera = RespuestaInvitado.objects.order_by("id").first()
        self.panel(f"respuestas/{primera.id}/restaurar/")
        self.assertEqual((self.inv.estado, self.inv.edad), ("confirmado", 25))

    @staticmethod
    def sin_bloqueo_con_join():
        """
        SQLite ignora FOR UPDATE: este guardia falla si se compila un select_for_update con select_related sin
        `of=` (PostgreSQL rechaza bloquear el lado nullable de un LEFT JOIN, p. ej. `respuesta_vigente`).
        """
        from django.db.models.sql.compiler import SQLCompiler
        original = SQLCompiler.as_sql

        def as_sql(compilador, *args, **kwargs):
            q = compilador.query
            if q.select_for_update and q.select_related and not q.select_for_update_of:
                raise AssertionError("select_for_update + select_related sin of=: falla en PostgreSQL")
            return original(compilador, *args, **kwargs)
        return patch.object(SQLCompiler, "as_sql", as_sql)

    def test_bloqueos_compatibles_con_postgresql(self, *_):
        # El guardia detecta el patrón (la consulta que daba 500 en PostgreSQL)
        with self.sin_bloqueo_con_join(), self.assertRaises(AssertionError):
            Invitado.objects.select_for_update().select_related("respuesta_vigente").get(pk=self.inv.pk)
        # Ningún flujo del historial lo usa: respuesta pública, limpiar, revertir y restaurar
        with self.sin_bloqueo_con_join():
            primera, no, reutilizada = self.tres_respuestas()
            self.assertEqual(self.panel("limpiar-respuesta/").status_code, 200)
            self.assertEqual(self.panel("revertir-respuesta/").status_code, 200)
            self.assertEqual(self.panel(f"respuestas/{primera.id}/restaurar/").status_code, 200)

    def test_201_trae_la_respuesta_registrada(self, *_):
        res = self.responder(**self.SI)
        self.assertEqual(res.data, {"success": True, "otp_vigente": False,
                                    "confirmacion": {"canal": "correo", "enviada": True},
                                    "respuesta": {"asistencia": "si", "edad": "25", "alergias": "Maní",
                                                  "mensaje": "¡Felices XV!"}})
        res = self.responder(asistencia="no", mensaje="No podré")
        self.assertEqual(res.data["respuesta"], {"asistencia": "no", "edad": None, "alergias": None,
                                                 "mensaje": "No podré"})
        # "Sí" sin formulario: trae lo que reutilizó de la confirmación anterior
        res = self.responder(asistencia="si")
        self.assertEqual((res.status_code, res.data["respuesta"]),
                         (201, {"asistencia": "si", "edad": "25", "alergias": "Maní", "mensaje": "¡Felices XV!"}))
        # Igual que lo que da `datos_completos` al volver a verificar
        self.assertEqual(res.data["respuesta"], invitacion_service.datos_completos(self.inv)["respuesta"])

    def test_409_ya_confirmada_trae_la_respuesta(self, *_):
        self.assertEqual(self.responder(**self.SI).status_code, 201)
        res = self.responder(asistencia="si")  # p. ej. desde otro dispositivo
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data, {"error": "Tu asistencia ya está confirmada.",
                                    "respuesta": {"asistencia": "si", "edad": "25", "alergias": "Maní",
                                                  "mensaje": "¡Felices XV!"}})

    def test_respuesta_con_campos_inactivos_en_null(self, *_):
        self.assertEqual(self.responder(**self.SI).status_code, 201)
        ConfiguracionPanel.objects.update_or_create(pk=1, defaults={"alergias_activo": False,
                                                                    "mensaje_activo": False})
        res = self.responder(asistencia="no", mensaje="No podré")
        self.assertEqual(res.data["respuesta"], {"asistencia": "no", "edad": None, "alergias": None,
                                                 "mensaje": None})
        res = self.responder(asistencia="si")
        self.assertEqual(res.data["respuesta"], {"asistencia": "si", "edad": "25", "alergias": None,
                                                 "mensaje": None})
        self.assertEqual(self.responder(asistencia="si").data["respuesta"]["alergias"], None)  # 409

    def test_lista_del_panel(self, *_):
        self.assertEqual(self.responder(asistencia="no", mensaje="No podré").status_code, 201)
        self.panel("limpiar-respuesta/")
        with override_settings(API_REQUIERE_TOKEN=False):
            fila = next(i for i in APIClient().get("/api/invitados/").data if i["id"] == self.inv.pk)
        self.assertEqual((fila["estado"], fila["ultima_respuesta"], fila["respuesta_vigente_id"],
                          fila["total_respuestas"], fila["puede_revertir"]), ("pendiente", None, None, 1, True))


# --------------------------------------------------------------------------- Login seguro del panel

def _codigo_enviado(mock_correo):
    """Código de 6 dígitos del último correo 2FA enviado (va en el asunto)."""
    import re
    return re.search(r"(\d{6})", mock_correo.call_args.args[1]).group(1)


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False, AUTH_BLOQUEO_INTENTOS=3, AUTH_BLOQUEO_MINUTOS=15)
class BloqueoLoginTests(TestCase):
    def setUp(self):
        cache.clear()
        from django.contrib.auth.models import User
        User.objects.create_user("admin", email="admin@correo.com", password="clave-segura-123")
        self.client = APIClient()

    def login(self, username="admin", password="clave-segura-123"):
        return self.client.post("/api/auth/login", {"username": username, "password": password}, format="json")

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
        with patch("rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES", {"login": "1/min"}):
            self.client.post("/api/auth/token", {"auth_token": "x", "secret_token": "y"}, format="json")
            res = self.client.post("/api/auth/token", {"auth_token": "x", "secret_token": "y"}, format="json")
        self.assertEqual(res.status_code, 429)
        self.assertIn("detail", res.data)
        self.assertEqual(res.data["motivo"], "demasiadas_solicitudes")


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=True)
@patch("api.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
class Login2FATests(TestCase):
    def setUp(self):
        cache.clear()
        from django.contrib.auth.models import User
        self.user = User.objects.create_user("admin", email="maria@correo.com", password="clave-segura-123")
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
        with patch("api.services.login_service._nuevo_codigo", return_value=nuevo):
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
        with self.assertLogs("api.services.login_service", level="WARNING"):
            res = self.login()
        self.assertEqual(res.status_code, 502)
        self.assertEqual(res.data["motivo"], "envio_fallido")
        self.assertTrue(DesafioLogin.objects.get().usado)

    def test_usuario_sin_correo_entra_sin_2fa(self, correo):
        self.user.email = ""
        self.user.save()
        with self.assertLogs("api.services.login_service", level="WARNING"):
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
@patch("api.services.login_service._en_segundo_plano", new=lambda funcion, *args: funcion(*args))
@patch("api.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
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
        from api.services.mailtrap_service import CredencialesMailtrap
        with patch("api.services.login_service._en_segundo_plano", return_value=None) as lanzar:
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
        with patch("api.services.login_service._en_segundo_plano", new=_EN_SEGUNDO_PLANO_REAL):
            self.assertEqual(self.olvide("admin").status_code, 200)
        self.assertTrue(hecho.wait(5))

    def test_fallo_de_envio_sigue_respondiendo_200(self, correo):
        correo.return_value = {"success": False, "error": "x", "code": "CONFIG_MISSING"}
        with self.assertLogs("api.services.login_service", level="WARNING"):
            res = self.olvide("admin")
        self.assertEqual(res.status_code, 200)


from api.services.login_service import _en_segundo_plano as _EN_SEGUNDO_PLANO_REAL  # noqa: E402  (antes de parchear)


# --------------------------------------------------------------------------- Mi cuenta / Seguridad

UA_CHROME_WINDOWS = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/131.0.0.0 Safari/537.36")
UA_SAFARI_IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                    "Version/17.5 Mobile/15E148 Safari/604.1")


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
        from api.services.cuenta_service import MENSAJE_EMAIL_DOS_PASOS_ACTIVO, MENSAJE_EMAIL_DOS_PASOS_OBLIGATORIO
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
@patch("api.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
class CuentaPasswordTests(CuentaBase):
    def test_cambia_password_y_cierra_las_demas_sesiones(self, correo):
        from api.models import RecuperacionPassword, SesionPanel
        otra = self.iniciar(UA_SAFARI_IPHONE)
        with patch("api.services.login_service._en_segundo_plano", new=lambda f, *a: f(*a)):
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
@patch("api.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
@patch("api.services.cuenta_service.enviar_correo_simple", return_value={"success": True, "message_id": "m2"})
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
        with self.assertLogs("api.services.cuenta_service", level="WARNING"):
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
        from api.services.cuenta_service import describir_dispositivo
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


# --------------------------------------------------------------------------- Roles y usuarios del panel

def _usuario_con_rol(username, rol, creado_por=None, **extra):
    from django.contrib.auth.models import User
    from api.models import perfil_seguridad_de
    if rol == "superadmin":
        return User.objects.create_superuser(username, email=extra.pop("email", f"{username}@correo.com"),
                                             password="clave-segura-123", **extra)
    user = User.objects.create_user(username, email=extra.pop("email", f"{username}@correo.com"),
                                    password="clave-segura-123", **extra)
    perfil = perfil_seguridad_de(user)
    perfil.rol, perfil.creado_por = rol, creado_por
    perfil.save()
    return user


def _cliente_http(username):
    c = APIClient()
    res = c.post("/api/auth/login", {"username": username, "password": "clave-segura-123"}, format="json")
    assert res.status_code == 200, res.data
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
    return c, res.data


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False)
class RolesPermisosTests(TestCase):
    def setUp(self):
        cache.clear()
        self.inv = Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@correo.com")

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
                    "/api/envios/", "/api/configuracion/", "/api/status/", f"/api/invitados/token/{self.inv.token}/",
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
            ("post", "/api/invitados/enviar-masivo-correo/", {}),
            ("post", "/api/invitados/pedir-datos/", {}),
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
        with patch("api.services.invitacion_service.enviar_correo_simple", return_value={"success": True}) as envio:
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


@override_settings(API_REQUIERE_TOKEN=True, AUTH_2FA_ACTIVO=False, PANEL_BASE_URL="https://panel.test",
                   AUTH_INVITACION_HORAS=72)
@patch("api.services.login_service._en_segundo_plano", new=lambda funcion, *args: funcion(*args))
@patch("api.services.login_service.enviar_correo_simple", return_value={"success": True, "message_id": "m1"})
@patch("api.services.usuarios_service.enviar_correo_simple", return_value={"success": True, "message_id": "m2"})
class UsuariosPanelTests(TestCase):
    def setUp(self):
        cache.clear()
        self.prime = _usuario_con_rol("prime", "superadmin", first_name="Prime", last_name="Code")
        self.c, self.sesion = _cliente_http("prime")

    def crear(self, cliente=None, **datos):
        base = {"username": "maria", "nombres": "María", "apellidos": "Paz", "email": "maria@correo.com",
                "rol": "cliente"}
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
        with self.assertLogs("api.services.usuarios_service", level="WARNING"):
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

    def test_administrador_solo_sus_clientes(self, correo, correo_login):
        empresa = _usuario_con_rol("empresa", "administrador")
        otra = _usuario_con_rol("otra", "administrador")
        ajeno = _usuario_con_rol("ajeno", "cliente", creado_por=otra)
        c, _ = _cliente_http("empresa")
        res = self.crear(cliente=c, rol="administrador")
        self.assertEqual((res.status_code, res.data["motivo"]), (403, "rol_no_permitido"))
        res = self.crear(cliente=c)
        self.assertEqual(res.status_code, 201, res.data)
        propio = res.data["id"]
        self.assertEqual([u["id"] for u in c.get("/api/usuarios/").data], [propio])
        self.assertEqual(c.patch(f"/api/usuarios/{ajeno.pk}/", {"nombres": "X"}, format="json").status_code, 404)
        self.assertEqual(c.patch(f"/api/usuarios/{self.prime.pk}/", {"nombres": "X"}, format="json").status_code, 404)
        self.assertEqual(c.patch(f"/api/usuarios/{empresa.pk}/", {"nombres": "X"}, format="json").status_code, 404)
        res = c.patch(f"/api/usuarios/{propio}/", {"rol": "administrador"}, format="json")
        self.assertEqual((res.status_code, res.data["motivo"]), (403, "rol_no_permitido"))
        res = c.patch(f"/api/usuarios/{propio}/", {"nombres": "Mari", "rol": "cliente"}, format="json")
        self.assertEqual((res.status_code, res.data["nombres"]), (200, "Mari"))
        # El superadmin los ve a todos
        self.assertEqual(len(self.c.get("/api/usuarios/").data), 5)

    def test_propio_usuario_y_ultimo_superadmin(self, correo, correo_login):
        from api.services import usuarios_service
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
        res = self.c.patch(f"/api/usuarios/{empresa.pk}/", {"rol": "cliente"}, format="json")
        self.assertEqual(res.data["rol"], "cliente")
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
        self._anonimo_401("post", "/api/usuarios/", {"username": "x", "email": "x@correo.com", "rol": "cliente"})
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


def _cliente_http_con(username, password):
    c = APIClient()
    res = c.post("/api/auth/login", {"username": username, "password": password}, format="json")
    assert res.status_code == 200, res.data
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
    return c, res.data


# --------------------------------------------------------------------------- Webhook de WhatsApp (Meta)

import hashlib  # noqa: E402
import hmac  # noqa: E402
import json  # noqa: E402

from api.models import WebhookWhatsapp  # noqa: E402

SECRETO_META_TEST = "secreto-app-meta-test"
TOKEN_VERIFICACION_TEST = "token-verificacion-test"


def _firma_meta(cuerpo, secreto=SECRETO_META_TEST):
    return "sha256=" + hmac.new(secreto.encode(), cuerpo, hashlib.sha256).hexdigest()


@override_settings(META_WEBHOOK_ACTIVO=True, META_APP_SECRET=SECRETO_META_TEST,
                   META_WEBHOOK_VERIFY_TOKEN=TOKEN_VERIFICACION_TEST)
class MetaWebhookTests(TestCase):
    URL = "/api/webhook/whatsapp/"
    CUERPO = json.dumps({"object": "whatsapp_business_account", "entry": [{"id": "1"}]}).encode()

    def _post(self, cuerpo=None, firma=None):
        extra = {"HTTP_X_HUB_SIGNATURE_256": firma} if firma is not None else {}
        return self.client.post(self.URL, data=cuerpo if cuerpo is not None else self.CUERPO,
                                content_type="application/json", **extra)

    # POST de eventos
    def test_post_firma_valida_guarda(self):
        res = self._post(firma=_firma_meta(self.CUERPO))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(WebhookWhatsapp.objects.count(), 1)
        self.assertEqual(WebhookWhatsapp.objects.get().payload["object"], "whatsapp_business_account")

    def test_post_firma_incorrecta_403(self):
        res = self._post(firma=_firma_meta(self.CUERPO, "otro-secreto"))
        self.assertEqual(res.status_code, 403)
        self.assertEqual(WebhookWhatsapp.objects.count(), 0)

    def test_post_firma_de_otro_cuerpo_403(self):
        res = self._post(firma=_firma_meta(b'{"object": "otro"}'))
        self.assertEqual(res.status_code, 403)
        self.assertEqual(WebhookWhatsapp.objects.count(), 0)

    def test_post_sin_firma_403(self):
        res = self._post()
        self.assertEqual(res.status_code, 403)
        self.assertEqual(WebhookWhatsapp.objects.count(), 0)

    def test_post_firma_sin_prefijo_403(self):
        res = self._post(firma=_firma_meta(self.CUERPO)[len("sha256="):])
        self.assertEqual(res.status_code, 403)
        self.assertEqual(WebhookWhatsapp.objects.count(), 0)

    @override_settings(META_APP_SECRET="", DEBUG=False)
    def test_post_secreto_vacio_produccion_403(self):
        with self.assertLogs("api.views", level="ERROR"):
            res = self._post(firma=_firma_meta(self.CUERPO))
        self.assertEqual(res.status_code, 403)
        self.assertEqual(WebhookWhatsapp.objects.count(), 0)

    @override_settings(META_APP_SECRET="", DEBUG=True)
    def test_post_secreto_vacio_desarrollo_acepta(self):
        res = self._post()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(WebhookWhatsapp.objects.count(), 1)

    def test_post_rechazo_se_registra_sin_cuerpo(self):
        with self.assertLogs("api.views", level="WARNING") as logs:
            self._post(firma="sha256=" + "0" * 64)
        texto = "\n".join(logs.output)
        self.assertIn("ip=", texto)
        self.assertNotIn("whatsapp_business_account", texto)
        self.assertNotIn("0" * 64, texto)

    # GET de verificación de suscripción
    def _get(self, token, modo="subscribe"):
        return self.client.get(self.URL, {"hub.mode": modo, "hub.verify_token": token, "hub.challenge": "12345"})

    def test_get_token_correcto_devuelve_challenge(self):
        res = self._get(TOKEN_VERIFICACION_TEST)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, b"12345")

    def test_get_token_incorrecto_403(self):
        self.assertEqual(self._get("otro").status_code, 403)

    def test_get_modo_incorrecto_403(self):
        self.assertEqual(self._get(TOKEN_VERIFICACION_TEST, modo="unsubscribe").status_code, 403)

    @override_settings(META_WEBHOOK_VERIFY_TOKEN="")
    def test_get_token_vacio_en_settings_403(self):
        self.assertEqual(self._get("").status_code, 403)
        self.assertEqual(self._get("xvals_webhook_secret_2026").status_code, 403)

    # Interruptor apagado: cerrado, gana a cualquier firma o token
    def _assert_desactivado(self, res):
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.json(), {"error": "Webhook desactivado.", "motivo": "webhook_desactivado"})

    @override_settings(META_WEBHOOK_ACTIVO=False)
    def test_apagado_get_404(self):
        self._assert_desactivado(self._get(TOKEN_VERIFICACION_TEST))

    @override_settings(META_WEBHOOK_ACTIVO=False)
    def test_apagado_post_sin_firma_404_sin_fila(self):
        self._assert_desactivado(self._post())
        self.assertEqual(WebhookWhatsapp.objects.count(), 0)

    @override_settings(META_WEBHOOK_ACTIVO=False)
    def test_apagado_post_firma_valida_404_sin_fila(self):
        self._assert_desactivado(self._post(firma=_firma_meta(self.CUERPO)))
        self.assertEqual(WebhookWhatsapp.objects.count(), 0)

    @override_settings(META_WEBHOOK_ACTIVO=False, META_APP_SECRET="", DEBUG=True)
    def test_apagado_gana_a_debug_sin_secreto(self):
        self._assert_desactivado(self._post())
        self.assertEqual(WebhookWhatsapp.objects.count(), 0)

    @override_settings(META_WEBHOOK_ACTIVO=False, META_APP_SECRET="", DEBUG=False)
    def test_apagado_no_registra_warning_ni_error(self):
        with self.assertNoLogs("api.views", level="WARNING"):
            self._post()
            self._get("otro")


# --------------------------------------------------------------------------- Caché compartida de los límites por IP

import os  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import warnings  # noqa: E402

from django.conf import settings as django_settings  # noqa: E402
from django.core.cache import caches  # noqa: E402
from django.core.cache.backends.filebased import FileBasedCache  # noqa: E402

from core import settings as modulo_settings  # noqa: E402


class CacheCompartidaThrottleTests(TestCase):
    """Producción usa FileBasedCache (compartida entre workers); aquí en una carpeta temporal en el disco del repo."""

    def setUp(self):
        # Carpeta en el mismo disco que el proyecto (no en C:, que suele estar lleno); se borra al terminar
        self.carpeta = tempfile.mkdtemp(prefix=".cache-test-", dir=django_settings.BASE_DIR)
        self.addCleanup(shutil.rmtree, self.carpeta, ignore_errors=True)

    def _caches(self):
        return {"default": {
            "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
            "LOCATION": self.carpeta,
            "OPTIONS": {"MAX_ENTRIES": 5000},
        }}

    def test_throttle_login_429_con_cache_en_disco(self):
        with override_settings(CACHES=self._caches()):
            self.assertIsInstance(caches["default"], FileBasedCache)
            cliente = APIClient()
            with patch("rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES", {"login": "2/min"}):
                for _ in range(2):
                    res = cliente.post("/api/auth/login", {"username": "nadie", "password": "x"}, format="json")
                    self.assertNotEqual(res.status_code, 429)
                res = cliente.post("/api/auth/login", {"username": "nadie", "password": "x"}, format="json")
            self.assertEqual(res.status_code, 429)
            self.assertEqual(res.data["motivo"], "demasiadas_solicitudes")
            # El contador vive en disco: otro "proceso" (otra instancia del backend) lo ve
            otra = FileBasedCache(self.carpeta, {"OPTIONS": {"MAX_ENTRIES": 5000}})
            self.assertEqual(len(otra.get("throttle_login_127.0.0.1")), 2)

    def test_seleccion_carpeta_escribible(self):
        with patch.dict(os.environ, {"CACHE_DIR": self.carpeta}):
            config = modulo_settings._cache_en_disco()
        self.assertEqual(config["BACKEND"], "django.core.cache.backends.filebased.FileBasedCache")
        self.assertEqual(config["LOCATION"], self.carpeta)
        self.assertEqual(config["OPTIONS"], {"MAX_ENTRIES": 5000})
        self.assertEqual(os.listdir(self.carpeta), [])  # la prueba de escritura no deja archivos

    def test_seleccion_carpeta_no_escribible_vuelve_a_locmem(self):
        archivo = os.path.join(self.carpeta, "no-es-carpeta")
        open(archivo, "w").close()
        with patch.dict(os.environ, {"CACHE_DIR": os.path.join(archivo, "sub")}), \
                warnings.catch_warnings(record=True) as avisos:
            warnings.simplefilter("always")
            self.assertIsNone(modulo_settings._cache_en_disco())
        self.assertTrue(any("LocMemCache" in str(a.message) for a in avisos))


# --------------------------------------------------------------------------- IP real del visitante (Cloudflare)

from api.services.ip_cliente import ip_del_cliente, par_inmediato  # noqa: E402
from api.throttling import ip_de_meta  # noqa: E402

IP_CF = "198.41.230.142"        # rango 198.41.128.0/17 de Cloudflare
IP_CF_2 = "162.158.10.20"       # rango 162.158.0.0/15 de Cloudflare
IP_VISITANTE = "38.250.151.184"
IP_DIRECTA = "203.0.113.5"      # no es Cloudflare: alguien que entra directo a *.up.railway.app
IP_RAILWAY = "46.151.194.130"   # salto propio de Railway visto al final de X-Forwarded-For en QA


class IpClienteTests(TestCase):
    def test_par_cloudflare_usa_cf_connecting_ip(self):
        self.assertEqual(ip_del_cliente("10.0.0.1", "", IP_VISITANTE, x_real_ip=IP_CF), IP_VISITANTE)
        self.assertEqual(ip_del_cliente("10.0.0.1", IP_CF, IP_VISITANTE), IP_VISITANTE)

    def test_caso_qa_x_real_ip_cloudflare_y_salto_de_railway(self):
        # Lo observado en QA: XFF "<CF>, <Railway>"; la última entrada NO es el par
        self.assertEqual(ip_del_cliente("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", IP_VISITANTE, x_real_ip=IP_CF),
                         IP_VISITANTE)
        self.assertEqual(ip_del_cliente("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", IP_VISITANTE), IP_VISITANTE)

    def test_par_no_cloudflare_ignora_cf_connecting_ip(self):
        self.assertEqual(ip_del_cliente("10.0.0.1", IP_DIRECTA, "1.2.3.4"), IP_DIRECTA)
        self.assertEqual(ip_del_cliente("10.0.0.1", IP_CF, "1.2.3.4", x_real_ip=IP_DIRECTA), IP_DIRECTA)

    def test_cf_connecting_ip_basura_usa_el_par(self):
        for basura in ("", "no-es-ip", "1.2.3.4, 5.6.7.8", "999.1.1.1"):
            self.assertEqual(ip_del_cliente("10.0.0.1", "", basura, x_real_ip=IP_CF), IP_CF)

    def test_orden_del_par_x_real_ip_luego_primera_de_xff_luego_remote_addr(self):
        self.assertEqual(str(par_inmediato("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", IP_DIRECTA)), IP_DIRECTA)
        self.assertEqual(str(par_inmediato("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", "")), IP_CF)
        self.assertEqual(str(par_inmediato("10.0.0.1", "", "")), "10.0.0.1")

    def test_x_real_ip_basura_usa_primera_de_xff(self):
        self.assertEqual(ip_del_cliente("10.0.0.1", f"{IP_CF}, {IP_RAILWAY}", IP_VISITANTE, x_real_ip="basura"),
                         IP_VISITANTE)
        self.assertEqual(str(par_inmediato("10.0.0.1", f"{IP_DIRECTA}, {IP_CF}", "no-ip")), IP_DIRECTA)

    def test_primera_de_xff_invalida_usa_remote_addr(self):
        self.assertEqual(ip_del_cliente(IP_DIRECTA, f"basura, {IP_CF}", IP_VISITANTE), IP_DIRECTA)

    def test_sin_cabeceras_usa_remote_addr(self):
        self.assertEqual(ip_del_cliente(IP_DIRECTA), IP_DIRECTA)
        self.assertEqual(ip_del_cliente(IP_CF, "", IP_VISITANTE), IP_VISITANTE)  # par Cloudflare por REMOTE_ADDR
        self.assertIsNone(ip_del_cliente("", "", ""))

    def test_ipv6(self):
        self.assertEqual(ip_del_cliente("", "", "2001:db8::5", x_real_ip="2606:4700::6810:1"), "2001:db8::5")
        self.assertEqual(ip_del_cliente("", "", "2001:db8::5", x_real_ip="2001:db8::1"), "2001:db8::1")
        self.assertEqual(ip_del_cliente("", IP_CF, "2803:a3e0:11eb:3870::1"), "2803:a3e0:11eb:3870::1")
        # IPv4 mapeada en IPv6 se trata como IPv4 (también para el rango de Cloudflare)
        self.assertEqual(ip_del_cliente(f"::ffff:{IP_CF}", "", IP_VISITANTE), IP_VISITANTE)

    def test_proxies_confiables(self):
        self.assertEqual(ip_del_cliente("", "10.1.2.3", IP_VISITANTE), "10.1.2.3")
        self.assertEqual(ip_del_cliente("", "10.1.2.3", IP_VISITANTE, ("10.0.0.0/8",)), IP_VISITANTE)
        # Un rango inválido se ignora sin romper el resto
        self.assertEqual(ip_del_cliente("", "10.1.2.3", IP_VISITANTE, ("no-es-cidr", "10.0.0.0/8")), IP_VISITANTE)

    @override_settings(PROXIES_CONFIABLES=("10.0.0.0/8",))
    def test_proxies_confiables_desde_settings(self):
        meta = {"REMOTE_ADDR": "1.1.1.1", "HTTP_X_REAL_IP": "10.1.2.3", "HTTP_X_FORWARDED_FOR": IP_DIRECTA,
                "HTTP_CF_CONNECTING_IP": IP_VISITANTE}
        self.assertEqual(ip_de_meta(meta), IP_VISITANTE)


@override_settings(API_REQUIERE_TOKEN=True)
class ThrottlePorIpTests(TestCase):
    """El contador va por visitante real. Las peticiones simulan lo que deja el borde de Railway: X-Real-IP y la
    primera entrada de X-Forwarded-For = quien se conectó (Cloudflare o un cliente directo)."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def login(self, par, cf="", xff_resto=IP_RAILWAY):
        extra = {"HTTP_X_REAL_IP": par, "HTTP_X_FORWARDED_FOR": f"{par}, {xff_resto}"}
        if cf:
            extra["HTTP_CF_CONNECTING_IP"] = cf
        return self.client.post("/api/auth/login", {"username": "nadie", "password": "x"}, format="json", **extra)

    def test_visitantes_distintos_tras_el_mismo_cloudflare_no_comparten(self):
        with patch("rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES", {"login": "2/min"}):
            self.login(IP_CF, IP_VISITANTE)
            self.login(IP_CF, IP_VISITANTE)
            self.assertEqual(self.login(IP_CF, IP_VISITANTE).status_code, 429)
            self.assertNotEqual(self.login(IP_CF, "38.250.151.185").status_code, 429)

    def test_mismo_visitante_por_dos_cloudflare_y_saltos_de_railway_distintos_comparte(self):
        with patch("rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES", {"login": "2/min"}):
            self.login(IP_CF, IP_VISITANTE, xff_resto="46.151.194.130")
            self.login(IP_CF_2, IP_VISITANTE, xff_resto="46.151.194.131")
            self.assertEqual(self.login(IP_CF, IP_VISITANTE, xff_resto="46.151.194.132").status_code, 429)

    def test_fuera_de_cloudflare_cambiar_cf_connecting_ip_no_evade(self):
        with patch("rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES", {"login": "2/min"}):
            self.login(IP_DIRECTA, "1.1.1.1")
            self.login(IP_DIRECTA, "2.2.2.2")
            res = self.login(IP_DIRECTA, "3.3.3.3")
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data["motivo"], "demasiadas_solicitudes")

    def test_invitacion_publica_cuenta_por_visitante(self):
        from api.views import InvitacionPublicaBaseView
        from api.throttling import ThrottlePorIp
        self.assertEqual(InvitacionPublicaBaseView.throttle_classes, [ThrottlePorIp])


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
        from api.services.diagnostico_service import CLAVE_PIDS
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
