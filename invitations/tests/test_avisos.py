"""Tests de los avisos al invitado: invitación cancelada y datos actualizados (WhatsApp por Meta y correo)."""
import re
from unittest.mock import MagicMock, patch

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from api.models import Canal, ConfiguracionWABA, Envio, EstadoEnvio, Evento, Invitado, TipoDocumento
from invitations.services import avisos_service
from invitations.services.mailtrap_service import (
    construir_contenido_datos_actualizados, construir_contenido_invitacion_cancelada,
)
from invitations.pruebas import config_de_prueba

POST_META = "messaging.services.whatsapp_transporte.requests.post"
CORREO = "invitations.services.avisos_service.enviar_correo_simple"


def meta_ok():
    return MagicMock(status_code=200, json=lambda: {"messages": [{"id": "w"}]})


def meta_error():
    return MagicMock(status_code=404, json=lambda: {"error": {"code": 132001, "message": "Template does not exist"}})


@override_settings(INVITACION_BASE_URL="https://www.xvals.net")
class AvisosBase(TestCase):
    def setUp(self):
        # language_code distinto a propósito: los avisos usan su propio idioma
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


class AvisosWhatsAppTests(AvisosBase):
    @patch(POST_META)
    def test_cancelada_solo_cuerpo_sin_boton_ni_enlace(self, mock_post):
        mock_post.return_value = meta_ok()
        self.assertEqual(avisos_service.avisar_cancelacion([self.inv]), {
            "total_procesados": 1, "enviados_exitosos": 1, "fallidos": 0, "omitidos_sin_contacto": 0,
            "omitidos_sin_invitacion": 0, "omitidos_cancelados": 0, "canal": "auto",
            "detalles": [{"invitado_id": self.inv.pk, "nombre": "Raul Jesús Quispe Sánchez", "canal": "whatsapp",
                          "resultado": {"success": True, "wamid": "w"}}]})
        plantilla = mock_post.call_args.kwargs["json"]["template"]
        self.assertEqual((plantilla["name"], plantilla["language"]), ("invitacion_cancelada_xv", {"code": "es"}))
        self.assertEqual([c["type"] for c in plantilla["components"]], ["body"])
        self.assertEqual([p["text"] for p in plantilla["components"][0]["parameters"]],
                         ["Amanda Claribel", "Raul Jesús Quispe", "Amanda Claribel"])
        self.assertEqual(Envio.objects.count(), 1)  # solo el de la invitación (setUp)

    @patch(POST_META)
    def test_datos_actualizados_con_boton_a_confirmar(self, mock_post):
        mock_post.return_value = meta_ok()
        self.assertEqual(avisos_service.avisar_datos(self.evento, [self.inv.pk])["enviados_exitosos"], 1)
        plantilla = mock_post.call_args.kwargs["json"]["template"]
        self.assertEqual((plantilla["name"], plantilla["language"]), ("datos_actualizados_xv", {"code": "es"}))
        cuerpo, boton = plantilla["components"]
        self.assertEqual([p["text"] for p in cuerpo["parameters"]], [
            "Amanda Claribel", "Raul Jesús Quispe", "Amanda Claribel", "Raul Jesús Quispe Sánchez", "4567****",
            "+51 987 654 321", "raul@correo.com", "2", f"https://www.xvals.net/i/{self.inv.token}/confirmar"])
        self.assertEqual(boton["parameters"][0]["text"], f"{self.inv.token}/confirmar")
        self.assertEqual(Envio.objects.count(), 1)  # solo el de la invitación (setUp)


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
@patch(POST_META)
class AvisosCanalTests(AvisosBase):
    def _canal(self, aviso):
        return aviso["detalles"][0]["canal"], aviso["detalles"][0]["resultado"]["success"]

    def _avisos(self, inv, canal="auto"):
        return (avisos_service.avisar_cancelacion([inv], canal), avisos_service.avisar_datos(self.evento, [inv.pk], canal))

    def test_auto_si_meta_falla_va_por_correo(self, mock_post, mock_correo):
        mock_post.return_value = meta_error()
        for aviso in self._avisos(self.inv):
            self.assertEqual(self._canal(aviso), (Canal.CORREO, True))
        self.assertEqual([c.kwargs["categoria"] for c in mock_correo.call_args_list],
                         ["invitacion_cancelada", "datos_actualizados"])

    def test_auto_usa_el_preferido(self, mock_post, mock_correo):
        Invitado.objects.filter(pk=self.inv.pk).update(canal_preferido=Canal.CORREO)
        self.inv.refresh_from_db()
        for aviso in self._avisos(self.inv):
            self.assertEqual(self._canal(aviso), (Canal.CORREO, True))
        mock_post.assert_not_called()

    def test_canal_elegido_no_tiene_alternativa(self, mock_post, mock_correo):
        mock_post.return_value = meta_error()
        for aviso in self._avisos(self.inv, "whatsapp"):
            self.assertEqual(self._canal(aviso), (Canal.WHATSAPP, False))
            self.assertEqual((aviso["fallidos"], aviso["canal"]), (1, "whatsapp"))
        mock_correo.assert_not_called()

    def test_canal_elegido_sin_el_dato(self, mock_post, mock_correo):
        inv = self._invitado(telefono="")
        for aviso in self._avisos(inv, "whatsapp"):
            self.assertEqual((aviso["omitidos_sin_contacto"], aviso["total_procesados"]), (1, 0))
        mock_post.assert_not_called()

    def test_excepcion_en_un_canal_sigue_con_el_otro(self, mock_post, mock_correo):
        mock_post.return_value = meta_ok()
        mock_correo.side_effect = RuntimeError("x")
        self.inv.canal_preferido = Canal.CORREO
        with self.assertLogs("invitations.services.avisos_service", "ERROR"):
            self.assertEqual(self._canal(avisos_service.avisar_cancelacion([self.inv])), (Canal.WHATSAPP, True))

    def _lento(self, segundos, respuesta):
        """Reloj parcheado que avanza `segundos` en cada llamada a Meta. Devuelve el side_effect del envío."""
        ahora = [1000.0]
        parche = patch("invitations.services.avisos_service.monotonic", side_effect=lambda: ahora[0])
        parche.start()
        self.addCleanup(parche.stop)

        def enviar(*args, **kwargs):
            ahora[0] += segundos
            return respuesta
        return enviar

    def test_los_que_no_caben_en_el_tiempo_no_se_intentan(self, mock_post, mock_correo):
        mock_post.side_effect = self._lento(13, meta_ok())
        invs = [self.inv, self._invitado(), self._invitado(), self._invitado()]
        for avisar in (lambda: avisos_service.avisar_cancelacion(invs),
                       lambda: avisos_service.avisar_datos(self.evento, [i.pk for i in invs])):
            mock_post.reset_mock()
            aviso = avisar()  # empiezan en 0 y 13 s; en 26 s ya no
            self.assertEqual(mock_post.call_count, 2)
            self.assertEqual((aviso["total_procesados"], aviso["enviados_exitosos"], aviso["fallidos"]), (4, 2, 2))
            for detalle in aviso["detalles"][2:]:
                self.assertEqual((detalle["canal"], detalle["resultado"]), ("whatsapp", avisos_service.SIN_TIEMPO))
        mock_correo.assert_not_called()

    def test_sin_tiempo_para_el_segundo_canal_queda_el_error_del_primero(self, mock_post, mock_correo):
        mock_post.side_effect = self._lento(30, meta_error())
        detalle = avisos_service.avisar_cancelacion([self.inv])["detalles"][0]
        self.assertEqual((detalle["canal"], detalle["resultado"]["code"]), ("whatsapp", "132001"))
        mock_correo.assert_not_called()

    def test_fallan_los_dos_devuelve_el_ultimo(self, mock_post, mock_correo):
        mock_post.return_value = meta_error()
        mock_correo.return_value = {"success": False, "error": "x"}
        for aviso in self._avisos(self.inv):
            self.assertEqual(self._canal(aviso), (Canal.CORREO, False))
            self.assertEqual((aviso["total_procesados"], aviso["enviados_exitosos"], aviso["fallidos"]), (1, 0, 1))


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
