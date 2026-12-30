"""Tests de WhatsApp: OTP por la plantilla de autenticación de Meta, plantillas de invitación (completa, breve, oficial, corona) y
de confirmación."""
from unittest.mock import patch, MagicMock

from django.test import TestCase, override_settings

from api.models import Invitado, Canal, RespuestaInvitado
from invitations.services import invitacion_service
from invitations.pruebas import evento_de_prueba


@override_settings(WHATSAPP_API_URL="https://api-whatsapp.test", WHATSAPP_API_KEY="clave",
                   WHATSAPP_INSTANCE="inst123")


class WhatsAppOtpTests(TestCase):
    """El OTP va por la API oficial de Meta con la plantilla de autenticación `codigo_verificacion` (es_PE)."""

    def _config(self, **campos):
        from api.models import ConfiguracionWABA
        # language_code es el de la invitación: el OTP no lo usa
        return ConfiguracionWABA.objects.create(phone_number_id="222", access_token="tok", language_code="es", **campos)

    @patch("messaging.services.whatsapp_transporte.requests.post")
    def test_envia_la_plantilla_de_autenticacion_de_meta(self, mock_post):
        from invitations.services.waba_service import enviar_codigo_otp_waba
        self._config()
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "wamid.OTP"}]})
        res = enviar_codigo_otp_waba(Invitado(nombres="Ana", telefono="901981127"), "735581")

        self.assertEqual(res, {"success": True, "wamid": "wamid.OTP"})
        self.assertEqual(mock_post.call_count, 1)  # nunca por Prime Code
        self.assertEqual(mock_post.call_args.args[0], "https://graph.facebook.com/v21.0/222/messages")
        self.assertEqual(mock_post.call_args.kwargs["headers"]["Authorization"], "Bearer tok")
        cuerpo = mock_post.call_args.kwargs["json"]
        self.assertEqual((cuerpo["to"], cuerpo["type"]), ("+51901981127", "template"))
        plantilla = cuerpo["template"]
        self.assertEqual((plantilla["name"], plantilla["language"]["code"]), ("codigo_verificacion", "es_PE"))
        # Estructura aprobada en Meta: {{1}} del cuerpo y {{1}} del botón "Copiar código" = el código
        self.assertEqual(plantilla["components"], [
            {"type": "body", "parameters": [{"type": "text", "text": "735581"}]},
            {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": "735581"}]},
        ])

    @override_settings(WABA_OTP_IDIOMA="es")
    @patch("messaging.services.whatsapp_transporte.requests.post")
    def test_plantilla_e_idioma_configurables(self, mock_post):
        from invitations.services.waba_service import enviar_codigo_otp_waba
        self._config(plantilla_otp="otro_codigo")
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"messages": [{"id": "w"}]})
        enviar_codigo_otp_waba(Invitado(telefono="+51901981127"), "000123")
        plantilla = mock_post.call_args.kwargs["json"]["template"]
        self.assertEqual((plantilla["name"], plantilla["language"]["code"]), ("otro_codigo", "es"))
        self.assertEqual(plantilla["components"][0]["parameters"][0]["text"], "000123")  # conserva los ceros

    @patch("messaging.services.whatsapp_transporte.requests.post")
    def test_error_de_meta_no_registra_el_codigo(self, mock_post):
        from invitations.services.waba_service import enviar_codigo_otp_waba
        self._config()
        mock_post.return_value = MagicMock(
            status_code=404, json=lambda: {"error": {"message": "Template name does not exist", "code": 132001}})
        with self.assertLogs("invitations.services.waba_service", level="INFO") as logs:
            res = enviar_codigo_otp_waba(Invitado(telefono="+51901981127"), "735581")
        self.assertEqual((res["success"], res["code"]), (False, "132001"))
        self.assertEqual(mock_post.call_count, 1)  # sin reintento por Prime Code
        self.assertNotIn("735581", " ".join(logs.output))

    def test_sin_credenciales_de_meta(self):
        from invitations.services.waba_service import enviar_codigo_otp_waba
        res = enviar_codigo_otp_waba(Invitado(telefono="+51901981127"), "1")
        self.assertEqual(res["code"], "CONFIG_MISSING")

    def test_sin_telefono_valido(self):
        from invitations.services.waba_service import enviar_codigo_otp_waba
        self._config()
        res = enviar_codigo_otp_waba(Invitado(telefono=""), "1")
        self.assertEqual(res["code"], "INVALID_PHONE")

    @patch("invitations.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
    def test_solicitar_otp_por_whatsapp_usa_esa_funcion(self, mock_otp):
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Ana", ap_paterno="Ruiz", telefono="+51901981127")
        invitacion_service.solicitar_otp(inv, Canal.WHATSAPP)
        invitado, codigo = mock_otp.call_args.args
        self.assertEqual(invitado.pk, inv.pk)
        self.assertRegex(codigo, r"^\d{6}$")


class DefinicionPlantillaWabaTests(TestCase):
    @override_settings(INVITACION_BASE_URL="https://xvals.net")
    def test_boton_dinamico_y_reglas_de_meta(self):
        import re
        from invitations.management.commands.plantilla_waba import definicion_plantilla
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
        from invitations.management.commands.plantilla_waba import definicion_plantilla
        d = definicion_plantilla("H", "invitacion_xv_breve", formato="breve")
        cuerpo = d["components"][1]
        self.assertEqual(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"]), ["1", "2", "3"])
        for palabra in ("Cuándo", "Dónde", "Vestimenta", "código"):
            self.assertNotIn(palabra, cuerpo["text"])
        self.assertFalse(cuerpo["text"].endswith("}}"))
        self.assertEqual(len(cuerpo["example"]["body_text"][0]), 3)
        self.assertEqual(d["components"][3]["buttons"][0]["url"], "https://xvals.net/i/{{1}}")

@override_settings(INVITACION_BASE_URL="https://www.xvals.net", WABA_IMAGEN_CABECERA_URL="https://cdn.test/wsp.jpg")
class PlantillaOficialTests(TestCase):
    def test_definicion_empieza_con_invitacion_oficial(self):
        import re
        from invitations.management.commands.plantilla_waba import definicion_plantilla
        d = definicion_plantilla("H", "invitacion_xv_oficial", formato="oficial")
        cuerpo = d["components"][1]
        self.assertTrue(cuerpo["text"].startswith("✨ Invitación Oficial — XV de {{1}} ✨"))
        self.assertEqual(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"]), ["1", "2", "3"])
        for palabra in ("Cuándo", "Dónde", "Vestimenta", "código", "pase"):
            self.assertNotIn(palabra, cuerpo["text"])
        self.assertEqual(len(cuerpo["example"]["body_text"][0]), 3)
        self.assertEqual(d["components"][3]["buttons"][0]["url"], "https://www.xvals.net/i/{{1}}")

class ConfirmacionSinPasesExtraTests(TestCase):
    @patch("invitations.services.invitacion_service.enviar_correo_simple")
    def test_correo_de_confirmacion_avisa_que_no_hay_pases_extra(self, mock_correo):
        from api.models import Asistencia
        mock_correo.return_value = {"success": True}
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com")
        invitacion_service.confirmar_al_invitado(inv, MagicMock(asistencia=Asistencia.SI))
        texto = mock_correo.call_args.args[2]
        self.assertIn("no incluye pases adicionales", texto)

    @patch("invitations.services.invitacion_service.enviar_correo_simple")
    def test_con_pases_extra_el_correo_los_menciona(self, mock_correo):
        from api.models import Asistencia
        mock_correo.return_value = {"success": True}
        # pases_asignados son los extra: 2 acompañantes
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com", pases_asignados=2)
        invitacion_service.confirmar_al_invitado(inv, MagicMock(asistencia=Asistencia.SI))
        texto = mock_correo.call_args.args[2]
        self.assertNotIn("no incluye pases adicionales", texto)
        self.assertIn("Tu invitación incluye tu pase y 2 pases extra.", texto)

    @patch("invitations.services.invitacion_service.enviar_correo_simple")
    def test_un_pase_extra_lo_menciona(self, mock_correo):
        from api.models import Asistencia
        mock_correo.return_value = {"success": True}
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com", pases_asignados=1)
        invitacion_service.confirmar_al_invitado(inv, MagicMock(asistencia=Asistencia.SI))
        self.assertIn("Tu invitación incluye tu pase y 1 pase extra.", mock_correo.call_args.args[2])

    @patch("invitations.services.invitacion_service.enviar_correo_simple")
    def test_la_tabla_del_correo_lleva_la_fila_pases_extra(self, mock_correo):
        """La fila sale en texto y en HTML cuando asiste (también con 0) y no sale cuando no asiste."""
        from api.models import Asistencia
        mock_correo.return_value = {"success": True}
        for pases in (0, 2):
            inv = Invitado.objects.create(evento=evento_de_prueba(),
                                          nombres="Ana", ap_paterno="Ruiz", correo=f"ana{pases}@test.com",
                                          pases_asignados=pases)
            invitacion_service.confirmar_al_invitado(inv, MagicMock(asistencia=Asistencia.SI))
            self.assertIn(f"- Pases extra: {pases}\n", mock_correo.call_args.args[2])
            self.assertIn("Pases extra", mock_correo.call_args.kwargs["html"])
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Luz", ap_paterno="Ruiz", correo="luz@test.com", pases_asignados=2)
        invitacion_service.confirmar_al_invitado(inv, MagicMock(asistencia=Asistencia.NO))
        self.assertNotIn("Pases extra", mock_correo.call_args.args[2])
        self.assertNotIn("Pases extra", mock_correo.call_args.kwargs["html"])


class ConfirmacionWhatsAppTests(TestCase):
    def test_definicion_de_la_plantilla_de_confirmacion(self):
        import re
        from invitations.management.commands.plantilla_waba import definicion_plantilla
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

    def texto(self, nombre, formato, valores):
        """El cuerpo que `plantilla_waba` manda a Meta, con los valores puestos y sin * ni _."""
        from invitations.management.commands.plantilla_waba import definicion_plantilla
        partes = definicion_plantilla("H", nombre, "UTILITY", formato=formato)["components"]
        texto = next(p["text"] for p in partes if p["type"] == "BODY")
        for i, valor in enumerate(valores, 1):
            texto = texto.replace("{{%d}}" % i, valor)
        return texto.replace("*", "").replace("_", "")

    def test_texto_de_la_invitacion_igual_al_del_cliente(self):
        self.assertEqual(self.texto("invitacion_xv_corona", "corona", [
            "Amanda Claribel", "Jhosep Gómez", "Amanda Claribel", "https://www.xvals.net/i/tok"]), (
            "👑 XV de Amanda Claribel — Invitación Oficial 👑\n\n"
            "Hola, Jhosep Gómez ✨\n\n"
            "Amanda Claribel está por cumplir quince años y quiere que seas parte de su cuento. 👑🌸\n\n"
            "Toca Confirmar asistencia para que reservemos tu lugar en su gran noche.\n\n"
            "Si el botón no funciona, abre este enlace:\n"
            "https://www.xvals.net/i/tok\n\n"
            "Este enlace es personal: por favor, no lo compartas."
        ))

    def test_texto_de_confirmacion_cambia_segun_la_respuesta(self):
        # Idénticos a los mensajes que definió el cliente (al copiar de WhatsApp se pierden * y _)
        self.assertEqual(self.texto("confirmacion_si_pases_xv", "confirmacion_asiste", [
            "Amanda Claribel", "Raul Quispe", "Amanda Claribel", "Raul Quispe Sánchez", "0", "23 años", "Mariscos",
            "ggggg"]), (
            "👑 XV de Amanda Claribel — Confirmación 👑\n\n"
            "Hola, Raul Quispe ✨\n\n"
            "Registramos tu asistencia a los XV de Amanda Claribel. ¡Te esperamos!\n"
            "👑🌸\n\n"
            "Tus datos registrados\n"
            "👤 Nombre: Raul Quispe Sánchez\n"
            "📝 Respuesta: Asistiré\n"
            "🎟️ Pases extra: 0\n"
            "🎂 Edad: 23 años\n"
            "🍽️ Alergias o restricciones: Mariscos\n"
            "💌 Mensaje para la quinceañera: ggggg\n\n"
            "Tu invitación es personal y válida solo para ti: no incluye pases adicionales ni acompañantes.\n\n"
            "Si necesitas corregir algún dato, vuelve a abrir tu invitación con el botón de abajo."
        ))
        self.assertEqual(self.texto("confirmacion_no_pases_xv", "confirmacion_no_asiste", [
            "Amanda Claribel", "Jhosep Gómez", "Amanda Claribel", "Jhosep Marcelo Gómez", ":("]), (
            "👑 XV de Amanda Claribel — Confirmación 👑\n\n"
            "Hola, Jhosep Gómez ✨\n\n"
            "Registramos que no podrás asistir a los XV de Amanda Claribel. ¡Gracias por avisarnos!\n\n"
            "Tus datos registrados\n"
            "👤 Nombre: Jhosep Marcelo Gómez\n"
            "📝 Respuesta: No podré asistir\n"
            "🎟️ Pases extra: —\n"
            "🎂 Edad: —\n"
            "🍽️ Alergias o restricciones: —\n"
            "💌 Mensaje para la quinceañera: :(\n\n"
            "Si cambias de opinión, vuelve a abrir tu invitación para actualizar tu respuesta.\n\n"
            "Si necesitas corregir algún dato, vuelve a abrir tu invitación con el botón de abajo."
        ))
    @override_settings(INVITACION_BASE_URL="https://www.xvals.net")
    def test_enlace_de_la_confirmacion_termina_en_confirmar(self):
        from api.models import Asistencia
        from invitations.services.invitacion_service import resumen_respuesta
        inv = Invitado.objects.create(evento=evento_de_prueba(), nombres="Ana", ap_paterno="Ruiz")
        resumen = resumen_respuesta(inv, RespuestaInvitado(invitado=inv, asistencia=Asistencia.NO))
        self.assertEqual(resumen["enlace"], f"https://www.xvals.net/i/{inv.token}/confirmar")

    def test_definiciones_validas_para_meta(self):
        import re
        from invitations.management.commands.plantilla_waba import definicion_plantilla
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

class ConfirmacionNombresApellidosTests(TestCase):
    """Diseño confirmacion_si_nombres_xv / confirmacion_no_nombres_xv: Nombre y Apellidos separados."""

    def test_definiciones_para_meta(self):
        import re
        from invitations.management.commands.plantilla_waba import definicion_plantilla
        for nombre, formato, total in (("confirmacion_si_nombres_xv", "confirmacion_asiste", 8),
                                       ("confirmacion_no_nombres_xv", "confirmacion_no_asiste", 5)):
            cuerpo = definicion_plantilla("", nombre, "UTILITY", formato)["components"][0]
            self.assertEqual(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"]), [str(i) for i in range(1, total + 1)])
            self.assertEqual(len(cuerpo["example"]["body_text"][0]), total)
            for fuera in ("Edad", "Respuesta", "Mensaje para la quinceañera"):
                self.assertNotIn(fuera, cuerpo["text"])
            self.assertIn("Apellidos: {{5}}", cuerpo["text"])


@override_settings(INVITACION_BASE_URL="https://www.xvals.net")  # el `.env` local puede traer otro dominio
class ConfirmacionResumenTests(TestCase):
    """Diseño confirmacion_si_enlace_xv / confirmacion_no_enlace_xv: Nombre completo, Respuesta, Edad, Pases extra."""

    def test_definiciones_para_meta(self):
        import re
        from invitations.management.commands.plantilla_waba import definicion_plantilla
        for nombre, formato, total in (("confirmacion_si_enlace_xv", "confirmacion_asiste", 8),
                                       ("confirmacion_no_enlace_xv", "confirmacion_no_asiste", 5)):
            cuerpo = definicion_plantilla("", nombre, "UTILITY", formato)["components"][0]
            self.assertEqual(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"]), [str(i) for i in range(1, total + 1)])
            self.assertEqual(len(cuerpo["example"]["body_text"][0]), total)
            for fuera in ("Alergias", "Mensaje para la quinceañera", "código"):
                self.assertNotIn(fuera, cuerpo["text"])
            # Edad y pases extra solo en la de "asistiré"
            self.assertEqual("Edad" in cuerpo["text"], "_si_" in nombre)
            self.assertEqual("🎟️ Pases extra: {{6}}" in cuerpo["text"], "_si_" in nombre)
            self.assertEqual("Pases extra" in cuerpo["text"], "_si_" in nombre)
            # Enlace escrito por si el botón no funciona; Meta no acepta un cuerpo que termine en variable
            self.assertIn("Si el botón no funciona, abre este enlace:\n{{%d}}\n\n" % total, cuerpo["text"])
            self.assertFalse(cuerpo["text"].endswith("}}"))
            self.assertTrue(cuerpo["example"]["body_text"][0][-1].endswith("/confirmar"))
