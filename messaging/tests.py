"""Tests de `messaging`: credenciales de correo (BIMI) y webhook de Meta.

ConfiguracionCorreoTests sigue en `api/tests.py`: uno de sus tests envía una invitación por correo
(`invitations.services.mailtrap_service`, composición de invitaciones) y messaging no puede importar de ahí.
"""
import hashlib
import hmac
import json

from django.test import TestCase, override_settings

from api.models import WebhookWhatsapp


@override_settings(API_REQUIERE_TOKEN=False)
class FotoPerfilCorreoTests(TestCase):
    def test_genera_el_registro_bimi(self):
        from api.models import ConfiguracionCorreo
        from messaging.serializers import ConfiguracionCorreoSerializer
        c = ConfiguracionCorreo(sender_email="hola@xvals.net", foto_perfil_url="https://cdn.test/logo.svg")
        bimi = ConfiguracionCorreoSerializer(c).data["foto_perfil_bimi"]
        self.assertEqual(bimi["registro"], {"tipo": "TXT", "nombre": "default._bimi.xvals.net",
                                            "valor": "v=BIMI1; l=https://cdn.test/logo.svg;"})
        self.assertEqual(bimi["avisos"], [])
        c.foto_perfil_url = "https://cdn.test/logo.png"
        self.assertTrue(ConfiguracionCorreoSerializer(c).data["foto_perfil_bimi"]["avisos"])

    def test_exige_https(self):
        from messaging.serializers import ConfiguracionCorreoSerializer
        s = ConfiguracionCorreoSerializer(data={"foto_perfil_url": "http://cdn.test/logo.svg"})
        self.assertFalse(s.is_valid())
        self.assertIn("foto_perfil_url", s.errors)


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
        with self.assertLogs("messaging.views", level="ERROR"):
            res = self._post(firma=_firma_meta(self.CUERPO))
        self.assertEqual(res.status_code, 403)
        self.assertEqual(WebhookWhatsapp.objects.count(), 0)

    @override_settings(META_APP_SECRET="", DEBUG=True)
    def test_post_secreto_vacio_desarrollo_acepta(self):
        res = self._post()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(WebhookWhatsapp.objects.count(), 1)

    def test_post_rechazo_se_registra_sin_cuerpo(self):
        with self.assertLogs("messaging.views", level="WARNING") as logs:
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
        with self.assertNoLogs("messaging.views", level="WARNING"):
            self._post()
            self._get("otro")
