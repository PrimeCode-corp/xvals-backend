"""Tests de los participantes en el panel: confirmación por token, lista, borrado lógico, Excel e
historial de respuestas."""
from datetime import date, timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from rest_framework.test import APIClient

from api.models import Evento, Invitado, EstadoInvitado, CodigoVerificacion, ConfiguracionPanel, Pase, RespuestaInvitado
from invitations.pruebas import OTP_FIJO, con_inscripcion
from invitations.services import invitacion_service
from invitations.services.confirmacion_service import calcular_edad
from security.services import auth_service


@override_settings(API_REQUIERE_TOKEN=False)
class ConfirmacionInvitadoTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.evento = Evento.objects.create(slug="xv-test", nombre_quinceanera="Amanda")
        # Ya inscrito: confirmar desde aquí lo exige (409 `sin_inscripcion`, ver test_inscripcion)
        self.invitado = con_inscripcion(Invitado.objects.create(
            evento=self.evento, nombre_completo="Juan Perez", pases_asignados=2, documento="12345678"
        ))  # 2 extra = 3 en total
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
        inv = con_inscripcion(
            Invitado.objects.create(evento=self.evento, nombre_completo="Solo Uno", documento="11112222"))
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


@override_settings(API_REQUIERE_TOKEN=False)
class ExportarExcelTests(TestCase):
    def test_exporta_las_columnas_pedidas(self):
        from io import BytesIO
        from openpyxl import load_workbook
        Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", ap_materno="Paz", documento="01234567",
                                correo="ana@test.com", telefono="+51987654321", pases_asignados=3)
        Invitado.objects.create(nombres="Luis", ap_paterno="Soto", documento="7654321", correo="l@test.com",
                                telefono="+51911111111")
        res = APIClient().get("/api/invitados/exportar/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("spreadsheetml", res["Content-Type"])
        self.assertIn("attachment", res["Content-Disposition"])
        hoja = load_workbook(BytesIO(res.content)).active
        filas = [list(f) for f in hoja.iter_rows(values_only=True)]
        self.assertEqual(filas[0], ["DNI", "NOMBRE", "APELLIDO PATERNO", "APELLIDO MATERNO", "CORREO", "TELEFONO",
                                    "PASES EXTRA"])
        self.assertEqual(filas[1], ["01234567", "Ana", "Ruiz", "Paz", "ana@test.com", "+51987654321", 3])
        self.assertEqual(filas[2][3], None)  # sin apellido materno
        self.assertEqual(filas[2][6], 0)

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

    CON_PASES = ["DNI", "NOMBRE", "APELLIDO PATERNO", "CORREO", "PASES EXTRA"]

    def pases(self):
        return dict(Invitado.objects.values_list("nombres", "pases_asignados"))

    def test_pases_extra_validos(self):
        res = self.subir([
            [None, "Ana", "Ruiz", "ana@test.com", 2],
            [None, "Luis", "Soto", "luis@test.com", 2.0],
            [None, "Eva", "Paz", "eva@test.com", "19"],
            [None, "Beto", "Diaz", "beto@test.com", None],    # vacía: 0
            [None, "Caro", "Vega", "caro@test.com", 0],
            [None, None, None, None, 0],                      # solo pases: no hay participante, se salta
        ], encabezado=self.CON_PASES)
        self.assertEqual((res.data["total"], res.data["importados"]), (5, 5), res.data)
        self.assertEqual(self.pases(), {"Ana": 2, "Luis": 2, "Eva": 19, "Beto": 0, "Caro": 0})

    def test_pases_extra_float_de_excel(self):
        # openpyxl puede reescribir 2.0 como 2 al guardar el archivo de prueba: se prueba también la lectura sola
        from invitations.services.importacion_service import _texto_celda
        self.assertEqual(_texto_celda(2.0, "pases_asignados"), "2")
        self.assertEqual(_texto_celda(2.5, "pases_asignados"), "2.5")

    def test_pases_extra_encabezados(self):
        for encabezado, esperado in (("Pases adicionales", 4), ("pases_extra", 4), ("PASES", 0)):
            Invitado.todos.all().delete()
            self.subir([["Ana", "ana@test.com", 4]], encabezado=["NOMBRE", "CORREO", encabezado])
            self.assertEqual(self.pases(), {"Ana": esperado}, encabezado)

    def test_pases_extra_invalidos(self):
        malos = ["dos", 2.5, -1, 20, 99999]
        res = self.subir([[None, f"N{i}", "Ruiz", f"n{i}@test.com", malo] for i, malo in enumerate(malos)],
                         encabezado=self.CON_PASES)
        self.assertEqual((res.data["importados"], Invitado.objects.count()), (0, 0))
        for error, malo in zip(res.data["errores"], malos, strict=True):
            self.assertEqual(error["errores"],
                             {"pases_asignados": "Los pases extra deben ser un número entero de 0 a 19."})
            self.assertEqual(error["datos"]["pases_asignados"], str(malo))  # texto, como vino

    def test_pases_extra_reintento_json(self):
        filas = [{"nombres": f"N{i}", "correo": f"n{i}@test.com", **extra} for i, extra in enumerate([
            {"pases_asignados": "3"}, {"pases_asignados": 3}, {"pases_asignados": ""}, {"pases_asignados": 0},
            {"pases_asignados": None}, {}, {"pases_asignados": "dos"}, {"pases_asignados": True}])]
        res = APIClient().post(self.URL, {"filas": filas}, format="json")
        self.assertEqual(self.pases(), {"N0": 3, "N1": 3, "N2": 0, "N3": 0, "N4": 0, "N5": 0})
        self.assertEqual([e["fila"] for e in res.data["errores"]], [7, 8])

    def test_pases_extra_no_tocan_al_ya_registrado(self):
        """Ni al importar (se omite) ni al completar (la columna se ignora, aunque sea inválida)."""
        Invitado.objects.create(nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com")
        fila = {"nombres": "Ana", "ap_paterno": "Ruiz", "correo": "ana@test.com", "pases_asignados": 5}
        res = APIClient().post(self.URL, {"filas": [fila]}, format="json")
        self.assertEqual(res.data["omitidos"][0]["datos"]["pases_asignados"], "5")
        for pases, dni in ((5, ""), ("dos", "45678912")):
            res = APIClient().post(self.URL, {"modo": "completar", "filas": [
                {**fila, "pases_asignados": pases, "dni": dni}]}, format="json")
            self.assertEqual(res.data["errores"], [])
        self.assertEqual(res.data["completados"][0]["campos"], ["dni"])
        self.assertEqual(self.pases(), {"Ana": 0})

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


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="")
@patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("invitations.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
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
