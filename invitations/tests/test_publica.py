"""Tests de la invitación pública: datos enmascarados, OTP, permiso, respuesta, completar datos desde
la invitación y límite por IP (ThrottlePorIpTests también cubre el del login)."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from rest_framework.test import APIClient

from api.models import Evento, Invitado, EstadoInvitado, CodigoVerificacion, Pase, RespuestaInvitado
from common.pruebas import IP_CF, IP_CF_2, IP_DIRECTA, IP_RAILWAY, IP_VISITANTE
from invitations.pruebas import OTP_FIJO, config_de_prueba, evento_de_prueba
from security.services import auth_service


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("invitations.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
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
        config_de_prueba(correo_obligatorio=False)  # sin correo y sin pedírselo
        Invitado.objects.filter(pk=self.invitado.pk).update(correo="")
        res = self.responder(permiso, canal_confirmacion="whatsapp", **self.SI)
        self.assertEqual(res.data["confirmacion"], {"canal": "whatsapp", "enviada": False})

    def test_canal_confirmacion_invalido_o_sin_dato_400_sin_gastar_permiso(self, *mocks):
        permiso = self.verificar()["token"]
        res = self.responder(permiso, canal_confirmacion="sms", **self.SI)
        self.assertEqual(res.status_code, 400)
        self.assertIn("canal_confirmacion", res.data["errores"])
        config_de_prueba(correo_obligatorio=False)  # sin correo y sin pedírselo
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
        otro = Invitado.objects.create(evento=evento_de_prueba(), nombres="Otro", telefono="+51911111111")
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
        from common.services.utilidades import enmascarar_correo
        self.assertEqual(enmascarar_correo("maria.perez@correo.com"), "ma*********@correo.com")
        self.assertIsNone(enmascarar_correo(""))


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("invitations.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class OtpPorCanalYPasesExtraTests(TestCase):
    """La espera de 30 s es por canal; el tope por hora suma ambos. `pases_extra` solo tras verificar."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.invitado = Invitado.objects.create(
            evento=evento_de_prueba(),
            nombres="María", ap_paterno="Pérez", ap_materno="Soto", documento="45678912",
            telefono="+51987654321", correo="maria@correo.com",
        )
        self.base = f"/api/invitacion/{self.invitado.token}/"
        _, auth, secret = auth_service.crear_cliente("invitacion")
        bearer = self.client.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer.data['access_token']}")

    def pedir(self, canal):
        return self.client.post(self.base + "otp/", {"canal": canal}, format="json")

    def verificar(self, canal):
        return self.client.post(self.base + "otp/verificar/", {"canal": canal, "otp": OTP_FIJO}, format="json")

    def test_cambiar_de_canal_no_espera(self, *_):
        self.assertEqual(self.pedir("whatsapp").status_code, 200)
        res = self.pedir("correo")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data, {"reenviar_en": 30, "expira_en": 300})

    def test_mismo_canal_antes_de_30_s_429_espera_reenvio(self, *_):
        for canal in ("whatsapp", "correo"):
            with self.subTest(canal=canal):
                CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(minutes=2))
                self.assertEqual(self.pedir(canal).status_code, 200)
                res = self.pedir(canal)
                self.assertEqual(res.status_code, 429)
                self.assertEqual(res.data["motivo"], "espera_reenvio")
                self.assertGreater(res.data["reenviar_en"], 0)
                self.assertIn("error", res.data)

    def test_whatsapp_falla_502_y_correo_enseguida(self, mock_otp, *_):
        mock_otp.return_value = {"success": False, "error": "Meta caído"}
        self.assertEqual(self.pedir("whatsapp").status_code, 502)
        self.assertEqual(self.pedir("correo").status_code, 200)
        # El envío fallido sigue contando para la espera de su propio canal
        res = self.pedir("whatsapp")
        self.assertEqual((res.status_code, res.data["motivo"]), (429, "espera_reenvio"))

    def test_tope_por_hora_suma_ambos_canales(self, *_):
        for canal in ("whatsapp", "correo", "whatsapp", "correo", "whatsapp"):
            CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(minutes=2))
            self.assertEqual(self.pedir(canal).status_code, 200)
        CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(minutes=2))
        for canal in ("whatsapp", "correo"):
            with self.subTest(canal=canal):
                res = self.pedir(canal)
                self.assertEqual(res.status_code, 429)
                self.assertEqual(res.data["motivo"], "limite_envios")
                self.assertGreater(res.data["reenviar_en"], 0)

    def test_codigo_nuevo_por_otro_canal_anula_el_anterior(self, *_):
        self.pedir("whatsapp")
        self.assertEqual(self.pedir("correo").status_code, 200)
        self.assertEqual(self.verificar("whatsapp").status_code, 410)
        self.assertEqual(self.verificar("correo").status_code, 200)

    def test_pases_extra_tras_verificar_y_en_datos(self, *_):
        for pases in (0, 3):
            with self.subTest(pases=pases):
                cache.clear()
                Invitado.objects.filter(pk=self.invitado.pk).update(pases_asignados=pases)
                CodigoVerificacion.objects.update(creado=timezone.now() - timedelta(minutes=2))
                self.pedir("whatsapp")
                res = self.verificar("whatsapp")
                self.assertEqual(res.status_code, 200, res.data)
                self.assertEqual(res.data["pases_extra"], pases)
                datos = APIClient().post(self.base + "datos/", {}, format="json",
                                         HTTP_AUTHORIZATION=f"Bearer {res.data['token']}")
                self.assertEqual(datos.status_code, 200, datos.data)
                self.assertEqual(datos.data["pases_extra"], pases)

    def test_pases_extra_no_va_en_el_get_publico(self, *_):
        Invitado.objects.filter(pk=self.invitado.pk).update(pases_asignados=2)
        res = self.client.get(self.base)
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("pases_extra", res.data)


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("invitations.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class CompletarDatosPublicoTests(TestCase):
    """Fase 2: el invitado completa desde la invitación los datos obligatorios que le faltan."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        # Registrado sin DNI cuando no era obligatorio; hoy lo es (configuración por defecto)
        self.invitado = Invitado.objects.create(evento=evento_de_prueba(),
                                                nombres="María", ap_paterno="Pérez", ap_materno="Soto",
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


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("invitations.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class NoAsistiraSinFaltantesPublicoTests(TestCase):
    """En la invitación: "no" → nada que completar; un "sí" posterior vuelve a exigir lo que falta."""

    def setUp(self):
        cache.clear()
        self.invitado = Invitado.objects.create(evento=evento_de_prueba(),
                                                nombres="María", ap_paterno="Pérez", ap_materno="Soto",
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
        from invitations.views.publica import InvitacionPublicaBaseView
        from common.throttling import ThrottlePorIp
        self.assertEqual(InvitacionPublicaBaseView.throttle_classes, [ThrottlePorIp])
