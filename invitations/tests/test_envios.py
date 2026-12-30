"""Tests de envíos: masivos, pedir datos faltantes, enlaces públicos y correo (Mailtrap, credenciales y
confirmación)."""
from unittest.mock import patch, MagicMock

from django.test import TestCase, override_settings

from rest_framework.test import APIClient

from api.models import (
    Evento, Invitado, Envio, Canal, EstadoEnvio, EstadoInvitado, RespuestaInvitado,
)
from invitations.services.mailtrap_service import enviar_invitacion_correo
from invitations.pruebas import config_de_prueba, evento_de_prueba


@override_settings(
    MAILTRAP_API_TOKEN="test-token",
    MAILTRAP_SENDER_EMAIL="invitaciones@example.com",
    MAILTRAP_USE_SANDBOX=True,
    MAILTRAP_INBOX_ID="123",
)
class MailtrapServiceTests(TestCase):
    def setUp(self):
        self.invitado = Invitado.objects.create(
            evento=evento_de_prueba(),
            nombre_completo="Juan Perez", correo="juan@example.com", pases_asignados=2
        )

    @patch("messaging.services.correo_transporte.requests.post")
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
        from invitations.services.mailtrap_service import tamano_nombre, ANCHO_TITULO_PX, ANCHO_TITULO_MOVIL_PX
        corto, _ = tamano_nombre("Amanda")
        self.assertEqual(corto, 42)  # nombres cortos: tamaño máximo
        for nombre in ("Amanda", "Tamara Sangama Juruntu", "María de los Ángeles Fernández Quispe"):
            escritorio, movil = tamano_nombre(nombre)
            # con el ancho de letra estimado, el nombre entra en el ancho disponible
            self.assertLessEqual(len(nombre) * 0.52 * escritorio, ANCHO_TITULO_PX)
            self.assertLessEqual(len(nombre) * 0.52 * movil, ANCHO_TITULO_MOVIL_PX)
        self.assertLess(tamano_nombre("Tamara Sangama Juruntu")[0], 42)


    @patch("messaging.services.correo_transporte.requests.post")
    def test_error_de_mailtrap(self, mock_post):
        mock_post.return_value = MagicMock(status_code=401, json=lambda: {"success": False, "errors": ["Unauthorized"]})
        res = enviar_invitacion_correo(self.invitado)
        self.assertFalse(res["success"])
        envio = Envio.objects.get()
        self.assertEqual(envio.estado, EstadoEnvio.FALLIDO)
        self.assertEqual(envio.error_detalle, "Unauthorized")

    @patch("messaging.services.correo_transporte.requests.post")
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

    @patch("messaging.services.correo_transporte.requests.post")
    def test_config_del_panel_tiene_prioridad(self, mock_post):
        self.guardar()
        mock_post.return_value = MagicMock(status_code=200, json=lambda: {"success": True, "message_ids": ["m1"]})
        invitado = Invitado.objects.create(evento=evento_de_prueba(), nombre_completo="Ana", correo="ana@example.com")
        enviar_invitacion_correo(invitado)
        self.assertEqual(mock_post.call_args.args[0], "https://send.api.mailtrap.io/api/send")
        self.assertEqual(mock_post.call_args.kwargs["headers"]["Authorization"], "Bearer panel-token-123456")
        self.assertEqual(mock_post.call_args.kwargs["json"]["from"]["email"], "panel@example.com")

    @patch("messaging.services.correo_transporte.requests.post")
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


class EnlacesInvitacionTests(TestCase):
    def test_siempre_https_con_el_dominio_de_la_invitacion(self):
        from invitations.services.enlaces import enlace_invitacion
        with self.settings(INVITACION_BASE_URL="https://xvals.net"):
            self.assertEqual(enlace_invitacion(Invitado(token="abc")), "https://xvals.net/i/abc")
        with self.settings(INVITACION_BASE_URL="http://xvals.net/"):
            self.assertEqual(enlace_invitacion(Invitado(token="abc")), "https://xvals.net/i/abc")   # http → https
        with self.settings(INVITACION_BASE_URL="xvals.net"):
            self.assertEqual(enlace_invitacion(Invitado(token="abc")), "https://xvals.net/i/abc")
        with self.settings(INVITACION_BASE_URL="http://localhost:5173"):
            self.assertEqual(enlace_invitacion(Invitado(token="abc")), "http://localhost:5173/i/abc")  # desarrollo

    @override_settings(API_REQUIERE_TOKEN=False, INVITACION_BASE_URL="https://xvals.net")
    def test_el_panel_recibe_el_enlace_completo(self):
        inv = Invitado.objects.create(evento=evento_de_prueba(), nombres="Ana", ap_paterno="Ruiz")
        res = APIClient().get(f"/api/invitados/{inv.pk}/")
        self.assertEqual(res.data["enlace_invitacion"], f"https://xvals.net/i/{inv.token}")


@override_settings(API_REQUIERE_TOKEN=False)
class PedirDatosFaltantesTests(TestCase):
    """Fase 2: el panel pide los datos faltantes por correo (propio) o WhatsApp (plantilla de invitación)."""
    URL = "/api/invitados/pedir-datos/"

    def setUp(self):
        # Confirmados: el aviso "Faltan datos" (y "pedir datos") es solo para ellos (`Q_SIN_AVISO`). El contacto
        # nunca falta (`CAMPOS_CONTACTO`): a los dos les falta el DNI
        crear = lambda **kw: Invitado.objects.create(evento=evento_de_prueba(),
                                                     nombres="Ana", ap_paterno="Ruiz", estado="confirmado", **kw)
        self.con_correo = crear(correo="a@test.com", telefono="+51911111111")         # falta DNI
        self.solo_celular = crear(telefono="+51922222222")                           # falta DNI, sin correo
        self.completo = crear(correo="c@test.com", telefono="+51933333333", documento="33333333")

    @patch("invitations.services.pedir_datos_service.enviar_invitacion_waba", return_value={"success": True})
    @patch("invitations.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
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

    @patch("invitations.services.pedir_datos_service.enviar_invitacion_waba", return_value={"success": True})
    @patch("invitations.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
    def test_solo_un_canal_omite_a_quien_no_lo_tiene(self, mock_correo, mock_waba):
        res = APIClient().post(self.URL, {"canal": "correo"}, format="json")
        self.assertEqual((res.data["total_procesados"], res.data["omitidos_sin_contacto"]), (1, 1))
        mock_waba.assert_not_called()
        res = APIClient().post(self.URL, {"canal": "x"}, format="json")
        self.assertEqual(res.status_code, 400)

    @patch("invitations.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
    def test_ids_explicitos_solo_si_les_falta_algo(self, mock_correo):
        res = APIClient().post(self.URL, {"invitado_ids": [self.completo.id, self.con_correo.id]}, format="json")
        self.assertEqual([d["invitado_id"] for d in res.data["detalles"]], [self.con_correo.id])

    def test_boton_de_whatsapp_lleva_al_formulario_de_datos(self):
        from invitations.services.waba_service import componentes_invitacion
        boton = componentes_invitacion(self.con_correo, "https://x/i/t/datos", "corona", "/datos")[-1]
        self.assertEqual(boton["parameters"][0]["text"], f"{self.con_correo.token}/datos")


class CorreoConfirmacionTests(TestCase):
    def test_correo_con_diseno_y_datos_registrados(self):
        from invitations.services.invitacion_service import resumen_respuesta
        from invitations.services.mailtrap_service import construir_contenido_confirmacion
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


class EnlaceRespaldoCorreoTests(TestCase):
    """Todo correo con botón muestra también el enlace escrito (clicable y visible) por si el botón no funciona."""
    FRASE = "Si el botón no funciona, copia este enlace en tu navegador:"
    ENLACE = "https://www.xvals.net/i/tok-123/datos"

    def assertEnlaceDeRespaldo(self, html, texto, enlace=ENLACE):
        self.assertIn(self.FRASE, html)
        self.assertIn(f'href="{enlace}"', html)
        self.assertIn(f">{enlace}</a>", html)  # visible como texto, no solo en el href
        self.assertLess(html.index(self.FRASE), html.index("<!-- Pie -->"))
        self.assertIn(enlace, texto)

    def test_plantillas_con_boton(self):
        from django.template.loader import render_to_string
        for plantilla, variable in (("invitacion", "enlace_confirmacion"), ("confirmacion", "enlace_invitacion"),
                                    ("datos_faltantes", "enlace")):
            with self.subTest(plantilla=plantilla):
                contexto = {variable: self.ENLACE, "nombre_quinceanera": "Amanda", "asiste": True}
                self.assertEnlaceDeRespaldo(render_to_string(f"emails/{plantilla}.html", contexto),
                                            render_to_string(f"emails/{plantilla}.txt", contexto))

    def test_correos_reales_de_confirmacion_y_datos_faltantes(self):
        from invitations.services.invitacion_service import resumen_respuesta
        from invitations.services.mailtrap_service import construir_contenido_confirmacion
        from invitations.services.pedir_datos_service import contenido_correo
        from invitations.services.enlaces import enlace_confirmar, enlace_completar_datos
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Lucía", ap_paterno="Torres", correo="lucia@example.com")
        r = RespuestaInvitado(invitado=inv, asistencia="si", edad=20, consentimiento="on", verificado_por="correo")
        c = construir_contenido_confirmacion(inv, resumen_respuesta(inv, r))
        self.assertEnlaceDeRespaldo(c["html"], c["text"], enlace_confirmar(inv))
        c = contenido_correo(inv, ["dni"])
        self.assertEnlaceDeRespaldo(c["html"], c["texto"], enlace_completar_datos(inv))

    def test_correos_de_codigo_no_tienen_boton(self):
        from django.template.loader import render_to_string
        html = render_to_string("emails/codigo_otp.html", {"codigo": "123456", "minutos": 5})
        self.assertNotIn("href=", html)


@override_settings(API_REQUIERE_TOKEN=False)
class EnvioMasivoTests(TestCase):
    """Filtros del envío masivo: destinatarios (todos|pendientes) y omitir_enviados."""

    def setUp(self):
        self.client = APIClient()
        from itertools import count
        dni = count(10000001)  # datos completos: ninguno queda bloqueado por "Faltan datos"
        crear = lambda n, **kw: Invitado.objects.create(
            evento=evento_de_prueba(),
            nombre_completo=n, correo=f"{n.split()[0].lower()}@example.com", telefono="+51987654321",
            documento=str(next(dni)), **kw)
        self.pendiente = crear("Ana Pendiente")
        self.enviado = crear("Beto Enviado")
        self.confirmado = crear("Carla Confirmada", estado=EstadoInvitado.CONFIRMADO)
        self.rechazado = crear("Dino Rechazado", estado=EstadoInvitado.RECHAZADO)
        self.cancelado = crear("Eva Cancelada", estado=EstadoInvitado.CANCELADO)
        self.anulado = crear("Fito Anulado", activa=False)
        self.sin_correo = Invitado.objects.create(evento=evento_de_prueba(),
                                                  nombre_completo="Gino Sincorreo", telefono="+51987654322",
                                                  documento="10000099")
        for canal in (Canal.CORREO, Canal.WHATSAPP):
            Envio.objects.create(invitado=self.enviado, canal=canal, destino="x", estado=EstadoEnvio.ENVIADO)

    def correo(self, **body):
        with patch("invitations.views.envios.enviar_invitacion_correo", return_value={"success": True}) as mock:
            res = self.client.post("/api/invitados/enviar-masivo-correo/", body, format="json")
        return res, {c.kwargs["invitado"].id for c in mock.call_args_list}

    def test_por_defecto_todos_sin_reenviar(self):
        res, ids = self.correo()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(ids, {self.pendiente.id, self.confirmado.id, self.rechazado.id})
        self.assertEqual(res.data["filtros"],
                         {"destinatarios": "todos", "omitir_enviados": True, "omitidos_sin_dato": 1,
                          "omitidos_datos_incompletos": 0, "omitidos_cancelados": 0})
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
        config_de_prueba(correo_obligatorio=False)
        with patch("invitations.views.envios.enviar_invitacion_waba", return_value={"success": True}) as mock:
            res = self.client.post("/api/invitados/enviar-masivo-waba/", {"destinatarios": "pendientes"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual({c.kwargs["invitado"].id for c in mock.call_args_list},
                         {self.pendiente.id, self.sin_correo.id})

    def test_ignora_a_quien_no_tiene_el_dato_del_canal(self):
        sin_celular = Invitado.objects.create(evento=evento_de_prueba(),
                                              nombre_completo="Hugo Sincelular", correo="hugo@example.com",
                                              documento="10000098")
        with patch("invitations.views.envios.enviar_invitacion_waba", return_value={"success": True}) as mock:
            res = self.client.post("/api/invitados/enviar-masivo-waba/", {}, format="json")
        enviados = {c.kwargs["invitado"].id for c in mock.call_args_list}
        self.assertNotIn(sin_celular.id, enviados)
        self.assertEqual(res.data["omitidos_sin_dato"], 1)
        self.assertFalse(Envio.objects.filter(invitado=sin_celular).exists())  # ni un Envio fallido

        # También con ids explícitos
        _, ids = self.correo(invitado_ids=[self.pendiente.id, self.sin_correo.id])
        self.assertEqual(ids, {self.pendiente.id})
        with patch("invitations.views.envios.enviar_invitacion_waba", return_value={"success": True}) as mock:
            res = self.client.post("/api/invitados/enviar-masivo-waba/",
                                   {"invitado_ids": [self.pendiente.id, sin_celular.id]}, format="json")
        self.assertEqual({c.kwargs["invitado"].id for c in mock.call_args_list}, {self.pendiente.id})
        self.assertEqual(res.data["omitidos_sin_dato"], 1)
