"""Tests de los avisos al invitado: invitación cancelada y datos actualizados (solo por correo)."""
import re
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from api.models import (
    Canal, ConfiguracionWABA, Envio, EstadoEnvio, Evento, InvitacionManual, Invitado, TipoDocumento,
)
from invitations.services import avisos_service
from invitations.services.mailtrap_service import (
    construir_contenido_datos_actualizados, construir_contenido_invitacion_cancelada,
)
from invitations.pruebas import config_de_prueba

CORREO = "invitations.services.avisos_service.enviar_correo_simple"


@override_settings(INVITACION_BASE_URL="https://www.xvals.net")
class AvisosBase(TestCase):
    def setUp(self):
        ConfiguracionWABA.objects.create(phone_number_id="1", access_token="t", language_code="es_PE")
        self.evento = Evento.objects.create(slug="xv-avisos", nombre_quinceanera="Amanda Claribel")
        self.inv = self._invitado()

    def _invitado(self, **campos):
        datos = {"evento": self.evento, "nombres": "Raul Jesús", "ap_paterno": "Quispe", "ap_materno": "Sánchez",
                 "documento": "45678912", "telefono": "+51987654321", "correo": "raul@correo.com",
                 "pases_asignados": 2, **campos}
        inv = Invitado.objects.create(**datos)
        Envio.objects.create(invitado=inv, canal=Canal.WHATSAPP, estado=EstadoEnvio.ENTREGADO)
        return inv


class ResumenAvisoTests(AvisosBase):
    def test_vacios_salen_con_raya(self):
        inv = self._invitado(nombres="", ap_paterno="", ap_materno="", documento="", correo="", pases_asignados=0)
        r = avisos_service.resumen_aviso(inv)
        self.assertEqual((r["nombre_completo"], r["dni"], r["correo"], r["pases_extra"]), ("—", "—", "—", "0"))
        self.assertEqual(r["saludo"], inv.saludo)

    def test_campos_inactivos_no_se_muestran(self):
        config = config_de_prueba()
        config.dni_activo = config.ap_materno_activo = False
        config.save()
        r = avisos_service.resumen_aviso(self.inv)
        self.assertEqual((r["nombre_completo"], r["dni"]), ("Raul Jesús Quispe", "—"))

    def test_otro_documento_y_celular_extranjero(self):
        otro = next(t for t in TipoDocumento.values if t != TipoDocumento.DNI)
        inv = self._invitado(tipo_doc=otro, documento="AB1234567", telefono="+34600111222")
        r = avisos_service.resumen_aviso(inv)
        self.assertEqual((r["dni"], r["celular"]), ("AB12*****", "+34600111222"))
        self.assertIn(("Documento", "AB12*****"), r["datos"])


@patch(CORREO, return_value={"success": True})
class AvisosEnvioTests(AvisosBase):
    def _avisos(self, inv):
        return avisos_service.avisar_cancelacion([inv]), avisos_service.avisar_datos(self.evento, [inv.pk])

    def test_salen_por_correo_y_no_crean_envio(self, mock_correo):
        for aviso in self._avisos(self.inv):
            self.assertEqual(aviso, {
                "total_procesados": 1, "enviados_exitosos": 1, "fallidos": 0, "omitidos_sin_contacto": 0,
                "omitidos_sin_invitacion": 0, "omitidos_cancelados": 0, "canal": "correo",
                "detalles": [{"invitado_id": self.inv.pk, "nombre": "Raul Jesús Quispe Sánchez", "canal": "correo",
                              "resultado": {"success": True}}]})
        self.assertEqual([c.args[0] for c in mock_correo.call_args_list], ["raul@correo.com"] * 2)
        self.assertEqual([c.kwargs["categoria"] for c in mock_correo.call_args_list],
                         ["invitacion_cancelada", "datos_actualizados"])
        self.assertEqual(Envio.objects.count(), 1)  # solo el de la invitación (setUp)

    def test_sin_correo_se_omite(self, mock_correo):
        for aviso in self._avisos(self._invitado(correo="")):
            self.assertEqual((aviso["omitidos_sin_contacto"], aviso["total_procesados"]), (1, 0))
        mock_correo.assert_not_called()

    def test_la_cancelacion_llega_a_quien_se_invito_a_mano(self, mock_correo):
        inv = self._invitado()
        inv.envios.all().delete()
        self.assertEqual(avisos_service.avisar_cancelacion([inv])["omitidos_sin_invitacion"], 1)
        InvitacionManual.objects.create(invitado=inv)
        self.assertEqual(avisos_service.avisar_cancelacion([inv])["enviados_exitosos"], 1)

    def test_fallos_y_excepciones_cuentan_como_fallidos(self, mock_correo):
        mock_correo.return_value = {"success": False, "error": "x"}
        for aviso in self._avisos(self.inv):
            self.assertEqual((aviso["total_procesados"], aviso["enviados_exitosos"], aviso["fallidos"]), (1, 0, 1))
        mock_correo.side_effect = RuntimeError("x")
        with self.assertLogs("invitations.services.avisos_service", "ERROR"):
            self.assertEqual(avisos_service.avisar_cancelacion([self.inv])["fallidos"], 1)

    def test_los_que_no_caben_en_el_tiempo_no_se_intentan(self, mock_correo):
        ahora = [1000.0]

        def enviar(*args, **kwargs):
            ahora[0] += 13
            return {"success": True}
        mock_correo.side_effect = enviar
        invs = [self.inv, self._invitado(), self._invitado(), self._invitado()]
        with patch("invitations.services.avisos_service.monotonic", side_effect=lambda: ahora[0]):
            for avisar in (lambda: avisos_service.avisar_cancelacion(invs),
                           lambda: avisos_service.avisar_datos(self.evento, [i.pk for i in invs])):
                mock_correo.reset_mock()
                aviso = avisar()  # empiezan en 0 y 13 s; en 26 s ya no
                self.assertEqual(mock_correo.call_count, 2)
                self.assertEqual((aviso["total_procesados"], aviso["enviados_exitosos"], aviso["fallidos"]), (4, 2, 2))
                self.assertEqual([d["resultado"] for d in aviso["detalles"][2:]], [avisos_service.SIN_TIEMPO] * 2)


class AvisosCorreoTests(AvisosBase):
    def test_cancelada_sin_ningun_enlace(self):
        contenido = construir_contenido_invitacion_cancelada(avisos_service.resumen_aviso(self.inv))
        self.assertEqual(contenido["subject"], "Invitación cancelada — XV de Amanda Claribel")
        for parte in (contenido["html"], contenido["text"]):
            self.assertIn("Hola, Raul Jesús Quispe", parte)
            self.assertIn("ha sido cancelada", parte)
            for enlace in ("<a ", "<a>", "<img", "href", "://", "www.", "xvals.net", "mailto", self.inv.token,
                           "enlace", "{{", "{%"):
                self.assertNotIn(enlace, parte)

    def test_datos_actualizados_con_datos_y_enlace(self):
        contenido = construir_contenido_datos_actualizados(avisos_service.resumen_aviso(self.inv))
        self.assertEqual(contenido["subject"], "Datos actualizados — XV de Amanda Claribel")
        for parte in (contenido["html"], contenido["text"]):
            for dato in ("Raul Jesús Quispe Sánchez", "4567****", "+51 987 654 321", "raul@correo.com", "Pases extra",
                         f"https://www.xvals.net/i/{self.inv.token}/confirmar"):
                self.assertIn(dato, parte)
            self.assertNotIn("45678912", parte)
            self.assertNotIn("{%", parte)

    def test_html_escapa_el_nombre(self):
        self.inv.nombres = "<b>Raul</b>"
        resumen = avisos_service.resumen_aviso(self.inv)
        for construir in (construir_contenido_invitacion_cancelada, construir_contenido_datos_actualizados):
            self.assertNotIn("<b>Raul", construir(resumen)["html"])


class PlantillaWabaAvisosTests(AvisosBase):
    def test_definiciones_para_meta(self):
        from invitations.management.commands.plantilla_waba import definicion_plantilla
        for formato, total, tipos in (("invitacion_cancelada", 3, ["BODY", "FOOTER"]),
                                      ("datos_actualizados", 9, ["BODY", "FOOTER", "BUTTONS"])):
            definicion = definicion_plantilla("", f"{formato}_xv", "UTILITY", formato)
            self.assertEqual([c["type"] for c in definicion["components"]], tipos)
            cuerpo = definicion["components"][0]
            self.assertEqual(re.findall(r"\{\{(\d+)\}\}", cuerpo["text"]), [str(i) for i in range(1, total + 1)])
            self.assertEqual(len(cuerpo["example"]["body_text"][0]), total)

    @patch("invitations.management.commands.plantilla_waba.requests.get")
    def test_no_se_pueden_activar_como_plantilla_de_invitacion(self, mock_get):
        antes = ConfiguracionWABA.objects.get().template_name
        for nombre in ("invitacion_cancelada_xv", "datos_actualizados_xv"):
            with self.assertRaises(CommandError):
                call_command("plantilla_waba", "activar", waba_id="9", nombre=nombre)  # sin --formato
        mock_get.assert_not_called()
        self.assertEqual(ConfiguracionWABA.objects.get().template_name, antes)
