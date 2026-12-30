"""Tests de los campos configurables (`ConfiguracionPanel`): obligatorios, activos, datos faltantes,
"no asistirá", campos de respuesta e invitación bloqueada."""
from datetime import date, timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from rest_framework.test import APIClient

from api.models import Invitado, Envio, CodigoVerificacion, ConfiguracionPanel, Pase, RespuestaInvitado
from invitations.pruebas import OTP_FIJO, con_inscripcion, config_de_prueba, evento_de_prueba
from security.services import auth_service


@override_settings(API_REQUIERE_TOKEN=False)
class ObligatoriosTests(TestCase):
    def test_registro_exige_campos(self):
        evento_de_prueba()
        res = APIClient().post("/api/invitados/", {"nombres": "Ana"}, format="json")
        self.assertEqual(res.status_code, 400)
        # Lo único que exige el panel es un contacto (lo obligatorio de Ajustes lo pide el formulario público)
        self.assertEqual(set(res.data), {"correo", "telefono"})

    def test_editar_no_deja_vaciar(self):
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Ana", ap_paterno="Ruiz", correo="a@b.com", telefono="+51900000000",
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
        evento_de_prueba()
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
        from invitations.services.invitacion_service import datos_publicos
        self.assertEqual(datos_publicos(Invitado.objects.get(pk=res.data["id"]))["datos_faltantes"], ["ap_paterno"])

        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Luz", ap_paterno="Paz", ap_materno="Rey", correo="l@b.com",
                                      telefono="+51911111111", documento="33333333")
        detalle = self.client.get(f"/api/invitados/{inv.pk}/").data
        self.assertEqual((detalle["ap_paterno"], detalle["nombre_completo"]), ("Paz", "Luz Paz Rey"))
        self.assertEqual([i["id"] for i in self.client.get("/api/invitados/?search=Paz").data], [inv.pk])
        from invitations.services.invitacion_service import datos_publicos
        publico = datos_publicos(inv)
        self.assertEqual((publico["invitado"]["ap_paterno"], publico["campos"]["ap_paterno"]), ("Paz", True))
        from io import BytesIO
        from openpyxl import load_workbook
        hoja = load_workbook(BytesIO(self.client.get("/api/invitados/exportar/").content)).active
        self.assertIn("APELLIDO PATERNO", [c.value for c in hoja[1]])

    def test_sin_apellido_paterno_guardado_figura_como_faltante(self):
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Sol", correo="s@b.com", telefono="+51911111112",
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
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Ana", ap_paterno="Ruiz", telefono="+51987654321",
                                      documento="12345678", estado="confirmado")
        self.assertEqual(self.client.get(f"/api/invitados/{inv.pk}/").data["datos_faltantes"], [])
        self.assertEqual(self.client.get("/api/configuracion/").data["faltantes"]["total"], 0)

    def test_editar_un_invitado_antiguo_sin_contacto_exige_agregar_uno(self):
        # Caso hipotético (hoy no hay ninguno en QA): un registro sin correo ni celular
        inv = Invitado.objects.create(evento=evento_de_prueba(), nombres="Ana", ap_paterno="Ruiz", documento="12345678")
        res = self.client.patch(f"/api/invitados/{inv.pk}/", {"notas_internas": "x"}, format="json")
        self.assertEqual(set(res.data), {"correo", "telefono"})
        res = self.client.patch(f"/api/invitados/{inv.pk}/", {"telefono": "987654321"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)

    def test_correo_y_celular_no_se_pueden_desactivar(self):
        data = self.configurar(correo_activo=False, telefono_activo=False)  # se ignoran
        self.assertNotIn("correo_activo", data)
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
                                      telefono="+51987654321", documento="12345678")
        detalle = self.client.get(f"/api/invitados/{inv.pk}/").data
        self.assertEqual((detalle["correo"], detalle["telefono"]), ("ana@test.com", "+51987654321"))

    def test_obligatorios_segun_configuracion(self):
        # "Obligatorio" rige el formulario público, no el panel: el panel solo exige un contacto
        self.configurar(ap_materno_obligatorio=True, dni_obligatorio=False)
        res = self.client.post("/api/invitados/", {**self.BASE, "telefono": "987654321"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        from invitations.services.invitacion_service import datos_publicos
        publico = datos_publicos(Invitado.objects.get(pk=res.data["id"]))
        self.assertEqual(publico["datos_faltantes_si_asiste"], ["ap_materno"])  # el "sí" lo exigirá
        self.assertEqual(publico["datos_opcionales"], ["dni"])
        res = self.client.post("/api/invitados/", {**self.BASE, "ap_materno": "Soto"}, format="json")
        self.assertEqual(set(res.data), {"telefono", "correo"})  # ningún contacto

    def test_campo_inactivo_se_oculta_se_ignora_y_no_se_borra(self):
        inv = Invitado.objects.create(evento=evento_de_prueba(),
                                      nombres="Ana", ap_paterno="Ruiz", ap_materno="Soto", correo="ana@test.com",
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
        self.assertEqual([c.value for c in hoja[1]], ["NOMBRE", "APELLIDO PATERNO", "CORREO", "TELEFONO", "PASES EXTRA"])
        filas = [{"fila": 2, **self.BASE, "correo": "a@b.com", "dni": "12345678", "ap_materno": "X"}]
        res = self.client.post("/api/invitados/importar/", {"filas": filas}, format="json")
        self.assertEqual(res.data["importados"], 1, res.data)
        inv = Invitado.objects.get()
        self.assertEqual((inv.documento, inv.ap_materno), ("", ""))  # inactivos: no se guardan
        res = self.client.post("/api/invitados/importar/", {"filas": filas}, format="json")
        self.assertEqual(len(res.data["omitidos"]), 1)  # mismo nombre y correo


@override_settings(API_REQUIERE_TOKEN=False)
class DniOpcionalTests(TestCase):
    """`ConfiguracionPanel.solicitar_dni`: el panel decide si el DNI se pide; desactivarlo no lo borra."""
    DATOS = {"nombres": "Rosa", "ap_paterno": "Diaz", "telefono": "987654321", "correo": "rosa@correo.com"}

    def setUp(self):
        self.client = APIClient()
        self.con_dni = Invitado.objects.create(evento=evento_de_prueba(),
                                               nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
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
        from invitations.services.invitacion_service import datos_publicos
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
                         ["NOMBRE", "APELLIDO PATERNO", "APELLIDO MATERNO", "CORREO", "TELEFONO", "PASES EXTRA"])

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
        from invitations.services.invitacion_service import datos_completos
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
        evento_de_prueba()
        # DNI opcional → confirman sin DNI → el DNI vuelve a ser obligatorio. El aviso es solo para confirmados
        # (al pendiente se le pide todo al confirmar, `Q_SIN_AVISO`)
        self.client.patch("/api/configuracion/", {"dni_obligatorio": False}, format="json")
        crear = lambda nombres, correo: self.client.post("/api/invitados/", {
            "nombres": nombres, "ap_paterno": "Ruiz", "correo": correo, "dni": ""}, format="json")
        self.sin_dni = [crear("Ana", "ana@test.com").data["id"], crear("Beto", "beto@test.com").data["id"]]
        Invitado.objects.filter(pk__in=self.sin_dni).update(estado="confirmado")
        self.completo = Invitado.objects.create(evento=evento_de_prueba(),
                                                nombres="Caro", ap_paterno="Paz", correo="caro@test.com",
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
        evento_de_prueba()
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
        with patch("invitations.services.pedir_datos_service.enviar_correo_simple") as correo, \
                patch("invitations.services.pedir_datos_service.enviar_invitacion_waba") as waba:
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
        from invitations.services.invitacion_service import datos_completos, datos_publicos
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
        # pero la invitación pública sí se lo pide. Con inscripción: el panel puede marcarlo confirmado
        self.inv = con_inscripcion(Invitado.objects.create(evento=evento_de_prueba(),
                                                           nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
                                                           telefono="+51987654321"))
        self.otro = Invitado.objects.create(evento=evento_de_prueba(),
                                            nombres="Beto", ap_paterno="Paz", correo="beto@test.com",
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
        from invitations.services.invitacion_service import datos_completos, datos_publicos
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
        from invitations.services.invitacion_service import datos_publicos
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

    @patch("invitations.services.pedir_datos_service.enviar_invitacion_waba", return_value={"success": True})
    @patch("invitations.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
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


@override_settings(API_REQUIERE_TOKEN=True, CATERING_CORREO="catering@test.com")
@patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("invitations.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class CamposRespuestaConfigurablesTests(TestCase):
    """Alergias y palabras para la quinceañera: Activo y Obligatorio en Ajustes."""

    def setUp(self):
        cache.clear()
        self.invitado = Invitado.objects.create(
            evento=evento_de_prueba(),
            nombres="María", ap_paterno="Pérez", ap_materno="Soto", telefono="+51987654321",
            correo="maria@correo.com", documento="45678912",
            restricciones_alimentarias="Maní", mensaje_para_quinceanera="¡Felicidades!")
        self.base = f"/api/invitacion/{self.invitado.token}/"
        _, auth, secret = auth_service.crear_cliente("invitacion")
        self.client = APIClient()
        bearer = self.client.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {bearer.data['access_token']}")

    def configurar(self, **campos):
        config_de_prueba(**campos)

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
        config = config_de_prueba()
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
        from invitations.services.invitacion_service import datos_completos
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
        self.assertEqual(config_de_prueba().datos_faltantes(self.invitado), [])
        self.assertEqual(config_de_prueba().conteo_faltantes()["total"], 0)


@override_settings(API_REQUIERE_TOKEN=False)
class GarantiasFormularioPanelTests(TestCase):
    """Lo que el panel da por hecho al editar e importar."""

    def setUp(self):
        self.client = APIClient()
        # Todo obligatorio (también el materno) y le faltan datos: sin DNI ni materno (lo exige el formulario
        # público, no el panel)
        self.client.patch("/api/configuracion/", {"ap_materno_obligatorio": True}, format="json")
        self.inv = Invitado.objects.create(evento=evento_de_prueba(),
                                           nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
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
        # Cambio rápido de estado: solo estado y pases_confirmados, aunque le falten DNI y materno (confirmar
        # solo exige que ya tenga su inscripción)
        con_inscripcion(self.inv)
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
        self.completo = Invitado.objects.create(evento=evento_de_prueba(),
                                                nombres="Ana", ap_paterno="Ruiz", correo="ana@test.com",
                                                telefono="+51911111111", documento="11111111")
        # Confirmado: el aviso "Faltan datos" no aplica a quien aún no responde (da sus datos al confirmar)
        self.sin_dni = Invitado.objects.create(evento=evento_de_prueba(),
                                               nombres="Beto", ap_paterno="Paz", correo="beto@test.com",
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
    @patch("invitations.views.envios.enviar_invitacion_correo", return_value={"success": True})
    @patch("invitations.views.envios.enviar_invitacion_waba", return_value={"success": True})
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
        for ruta, mock_ruta in (("enviar-masivo-waba", "invitations.views.envios.enviar_invitacion_waba"),
                                ("enviar-masivo-correo", "invitations.views.envios.enviar_invitacion_correo")):
            for cuerpo in ({}, {"invitado_ids": [self.completo.pk, self.sin_dni.pk]}):
                with self.subTest(ruta=ruta, cuerpo=cuerpo), \
                        patch(mock_ruta, return_value={"success": True}) as mock:
                    res = self.client.post(f"/api/invitados/{ruta}/", cuerpo, format="json")
                    self.assertEqual({c.kwargs["invitado"].pk for c in mock.call_args_list}, {self.completo.pk})
                    self.assertEqual(res.data["omitidos_datos_incompletos"], 1)
                    self.assertEqual(res.data["filtros"]["omitidos_datos_incompletos"], 1)

    @patch("invitations.services.pedir_datos_service.enviar_correo_simple", return_value={"success": True})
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
@patch("invitations.services.invitacion_service.secrets.randbelow", return_value=int(OTP_FIJO))
@patch("invitations.services.invitacion_service.enviar_confirmacion_waba", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_correo_simple", return_value={"success": True})
@patch("invitations.services.invitacion_service.enviar_codigo_otp_waba", return_value={"success": True})
class ReglaUnicaTests(TestCase):
    """
    Una sola regla: el panel solo exige un contacto (correo o celular) y el formulario público pide lo
    obligatorio vacío y pregunta como opcional lo opcional vacío (nunca correo ni celular, `CAMPOS_CONTACTO`).
    """

    def setUp(self):
        cache.clear()
        # DNI y materno opcionales (`correo_obligatorio` no tiene efecto: se deja como en el escenario original)
        config_de_prueba(dni_obligatorio=False, correo_obligatorio=False)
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
                patch("invitations.views.envios.enviar_invitacion_waba", return_value={"success": True}) as mock_waba:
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
        config_de_prueba(dni_obligatorio=True)
        # Obligatorio en Ajustes, pero lo pide el formulario público: el panel solo exige un contacto
        res = self.registrar(telefono="987654321")
        self.assertEqual(res.status_code, 201, res.data)  # sin DNI, nombre ni apellido paterno
        res = self.registrar(dni="12345678")
        self.assertEqual(set(res.data), {"correo", "telefono"})

    def test_pedir_datos_omite_a_los_pendientes(self, *_):
        sin_nombre = Invitado.objects.get(pk=self.registrar(telefono="987654321").data["id"])
        config_de_prueba(dni_obligatorio=True)  # ahora le falta también el DNI
        otro = Invitado.objects.create(evento=evento_de_prueba(),
                                       nombres="Luz", ap_paterno="Paz", telefono="+51911111111")
        pedir = lambda: self.panel.post("/api/invitados/pedir-datos/", {}, format="json")
        with override_settings(API_REQUIERE_TOKEN=False), \
                patch("invitations.services.pedir_datos_service.enviar_invitacion_waba", return_value={"success": True}):
            res = pedir()
            # Pendientes: todo lo vacío se les pide al confirmar (`Q_SIN_AVISO`), aunque falte el DNI
            self.assertEqual((res.data["total_procesados"], res.data["omitidos_sin_responder"]), (0, 2))
            # Confirmado sin DNI: tiene el aviso y se le pide
            Invitado.objects.filter(pk=otro.pk).update(estado="confirmado")
            res = pedir()
        self.assertEqual([d["invitado_id"] for d in res.data["detalles"]], [otro.pk])
        self.assertEqual(res.data["omitidos_sin_responder"], 1)
        self.assertNotIn(sin_nombre.pk, [d["invitado_id"] for d in res.data["detalles"]])


@override_settings(API_REQUIERE_TOKEN=True)
class ConfiguracionNombreQuinceaneraTests(TestCase):
    """`GET /api/configuracion/` trae `nombre_quinceanera` y `fecha_evento` (de `Evento`) para el panel."""

    def setUp(self):
        cache.clear()

    def bearer_cliente_api(self, acceso):
        _, auth, secret = auth_service.crear_cliente(f"front-{acceso}", acceso)
        c = APIClient()
        res = c.post("/api/auth/token", {"auth_token": auth, "secret_token": secret}, format="json")
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {res.data['access_token']}")
        return c

    def test_nombre_del_evento_y_respaldo(self):
        from api.models import Evento
        from invitations.services.mailtrap_service import NOMBRE_QUINCEANERA_DEFECTO
        from security.pruebas import _cliente_http, _usuario_con_rol
        _usuario_con_rol("admin", "administrador")
        c, _ = _cliente_http("admin")
        # Sin evento no hay configuración que mostrar
        res = c.get("/api/configuracion/")
        self.assertEqual((res.status_code, res.data["motivo"]), (404, "sin_evento"))
        evento = Evento.objects.create(slug="xv-panel", nombre_quinceanera="Amanda Claribel")
        res = c.get("/api/configuracion/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["nombre_quinceanera"], "Amanda Claribel")
        self.assertIsNone(res.data["fecha_evento"])  # evento sin fecha
        Evento.objects.filter(pk=evento.pk).update(fecha=date(2026, 12, 21))
        self.assertEqual(c.get("/api/configuracion/").data["fecha_evento"], "2026-12-21")
        Evento.objects.filter(pk=evento.pk).update(nombre_quinceanera="  ")
        self.assertEqual(c.get("/api/configuracion/").data["nombre_quinceanera"], NOMBRE_QUINCEANERA_DEFECTO)
        # Solo lectura: el PATCH lo devuelve pero no lo cambia
        Evento.objects.filter(pk=evento.pk).update(nombre_quinceanera="Amanda Claribel")
        res = c.patch("/api/configuracion/", {"nombre_quinceanera": "Otra", "fecha_evento": "2030-01-01"},
                      format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["nombre_quinceanera"], "Amanda Claribel")
        self.assertEqual(res.data["fecha_evento"], "2026-12-21")
        evento.refresh_from_db()
        self.assertEqual((evento.nombre_quinceanera, evento.fecha), ("Amanda Claribel", date(2026, 12, 21)))

    def test_acceso_por_rol(self):
        from api.models import Evento
        from security.pruebas import _cliente_http, _usuario_con_rol
        Evento.objects.create(slug="xv-panel", nombre_quinceanera="Amanda Claribel", fecha=date(2026, 12, 21))
        self.assertEqual(APIClient().get("/api/configuracion/").status_code, 401)
        for username, rol in (("sa", "superadmin"), ("admin", "administrador"), ("lucia", "cliente")):
            _usuario_con_rol(username, rol)
            c, _ = _cliente_http(username)
            res = c.get("/api/configuracion/")
            self.assertEqual(res.status_code, 200, rol)
            self.assertEqual(res.data["nombre_quinceanera"], "Amanda Claribel", rol)
            self.assertEqual(res.data["fecha_evento"], "2026-12-21", rol)
        res = self.bearer_cliente_api("panel").get("/api/configuracion/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["nombre_quinceanera"], "Amanda Claribel")
        self.assertEqual(res.data["fecha_evento"], "2026-12-21")
        self.assertEqual(self.bearer_cliente_api("invitacion").get("/api/configuracion/").status_code, 403)
