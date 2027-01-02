"""Tests de la referencia corta del invitado y del quinceaños (`ConReferencia`): cómo se genera, dónde sale y que no sirve para abrir ni cambiar nada."""
import re
from importlib import import_module
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from openpyxl import load_workbook

from api.models import ALFABETO_REFERENCIA, INTENTOS_REFERENCIA, Envio, Evento, Invitado, generar_referencia
from invitations.services import (
    anonimizacion_service, eliminados_service, importacion_service, invitacion_service, mailtrap_service,
)
from invitations.serializers import InvitadoSerializer
from invitations.tests.test_eventos import _evento, _invitado
from invitations.tests.test_roles import BaseRoles
from security.permissions import APLICACION
from security.pruebas import _cliente_http, _usuario_con_rol

FORMA = re.compile(r"[23456789BCDFGHJKMNPQRSTVWXYZ]{4}")
GENERADOR = "api.models.generar_referencia"
CONTACTO = {"correo": "nueva@correo.com", "telefono": "987654321"}


class BaseReferencia(BaseRoles):
    def setUp(self):
        super().setUp()
        self.evento = _evento("mio", planner=self.planner, anfitrion=self.anfitrion)
        with patch(GENERADOR, return_value="4F2K"):
            self.ana = _invitado(self.evento, "Ana")

    def en(self, metodo, ruta, cuerpo=None, c=None, **params):
        consulta = "&".join(f"{k}={v}" for k, v in {"evento": self.evento.pk, **params}.items())
        return self.pedir(c or self.c_admin, metodo, f"/api/{ruta}?{consulta}", cuerpo)

    def referencia(self, invitado):
        return Invitado.todos.values_list("referencia", flat=True).get(pk=invitado.pk)


class GenerarReferenciaTests(BaseReferencia):
    def test_alfabeto_y_forma(self):
        self.assertEqual(len(set(ALFABETO_REFERENCIA)), 28)
        self.assertFalse(set(ALFABETO_REFERENCIA) & set("01ILOAEU"))
        for _ in range(200):
            self.assertRegex(generar_referencia(), FORMA)

    def test_si_choca_prueba_con_otra(self):
        with patch(GENERADOR, side_effect=["4F2K", "4F2K", "9XYZ"]):
            beto = _invitado(self.evento, "Beto")
        self.assertEqual((beto.referencia, self.referencia(beto)), ("9XYZ", "9XYZ"))

    def test_choca_tambien_con_un_eliminado(self):
        self.ana.eliminar()
        with patch(GENERADOR, side_effect=["4F2K", "9XYZ"]):
            self.assertEqual(_invitado(self.evento, "Beto").referencia, "9XYZ")

    def test_se_puede_repetir_en_otro_quinceanos(self):
        with patch(GENERADOR, return_value="4F2K"):
            self.assertEqual(_invitado(self.ajeno, "Otra").referencia, "4F2K")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Invitado.todos.filter(pk=_invitado(self.evento, "Beto").pk).update(referencia="4F2K")

    def test_deja_de_intentar(self):
        with patch(GENERADOR, return_value="4F2K") as generar, self.assertRaises(IntegrityError):
            _invitado(self.evento, "Beto")
        self.assertEqual(generar.call_count, INTENTOS_REFERENCIA)

    def test_otro_error_de_la_base_no_se_reintenta(self):
        with patch(GENERADOR, return_value="9XYZ") as generar, self.assertRaises(IntegrityError):
            _invitado(self.evento, "Beto", token=self.ana.token)
        self.assertEqual(generar.call_count, 1)

    def test_no_cambia_al_guardar_y_la_recibe_quien_no_tiene(self):
        self.ana.nombres = "Anita"
        self.ana.save()
        self.assertEqual(self.referencia(self.ana), "4F2K")
        Invitado.todos.filter(pk=self.ana.pk).update(referencia=None)  # lo creó la versión anterior del código
        self.assertEqual(self.en("get", f"invitados/{self.ana.pk}/").json()["referencia"], "")
        self.assertEqual(self.en("patch", f"invitados/{self.ana.pk}/", {"nombres": "Ana"}).status_code, 200)
        self.assertRegex(self.referencia(self.ana), FORMA)

    def test_relleno_de_la_migracion(self):
        beto, otra = _invitado(self.evento, "Beto"), _invitado(self.ajeno, "Otra")
        eliminados = [_invitado(self.evento, f"E{n}") for n in range(3)]
        Invitado.objects.eliminar([i.pk for i in eliminados])
        Invitado.todos.exclude(pk=self.ana.pk).update(referencia=None)
        Evento.todos.filter(pk=self.evento.pk).update(referencia="KX7M", eliminado_en=timezone.now())
        Evento.todos.filter(pk=self.ajeno.pk).update(referencia=None)
        modulo = import_module("api.migrations.0047_referencia_corta")
        # Quinceaños: KX7M ya es del eliminado. Invitados: 4F2K es la de Ana, pero en el otro quinceaños sí vale
        candidatas = iter("KX7M" + "4F2K" + "4F2K" + "9XYZ" + "4F2K" + "".join(f"BBB{n}" for n in (2, 3, 4)))
        with patch.object(modulo.secrets, "choice", side_effect=lambda _: next(candidatas)):
            modulo.rellenar(apps, SimpleNamespace(connection=connection))
        self.assertEqual([self.referencia(i) for i in (self.ana, beto, otra, *eliminados)],
                         ["4F2K", "9XYZ", "4F2K", "BBB2", "BBB3", "BBB4"])
        self.assertEqual(list(Evento.todos.order_by("pk").values_list("pk", "referencia")),
                         [(self.ajeno.pk, "4F2K"), (self.evento.pk, "KX7M")])


class ReferenciaEnElPanelTests(BaseReferencia):
    def test_en_lista_detalle_y_eliminados(self):
        self.assertEqual([i["referencia"] for i in self.en("get", "invitados/").json()], ["4F2K"])
        self.assertEqual(self.en("get", f"invitados/{self.ana.pk}/").json()["referencia"], "4F2K")
        self.ana.eliminar()
        self.assertEqual(self.en("get", "invitados/eliminados/").json()["invitados"][0]["referencia"], "4F2K")

    def test_no_se_puede_escribir(self):
        res = self.en("post", "invitados/", {"nombres": "Eva", "referencia": "4F2K", **CONTACTO})
        self.assertEqual(res.status_code, 201)
        self.assertRegex(res.json()["referencia"], FORMA)
        self.assertNotEqual(res.json()["referencia"], "4F2K")
        res = self.en("patch", f"invitados/{self.ana.pk}/", {"referencia": "9XYZ", "nombres": "Anita"})
        self.assertEqual((res.status_code, res.json()["referencia"], res.json()["nombres"]), (200, "4F2K", "Anita"))

    def test_la_restriccion_no_toca_el_evento_al_editar(self):
        """Con `referencia` como campo del modelo, DRF le pondría a `evento` null por defecto."""
        from rest_framework.fields import empty
        self.assertIs(InvitadoSerializer().fields["evento"].default, empty)
        self.en("patch", f"invitados/{self.ana.pk}/", {"nombres": "Anita"})
        self.ana.refresh_from_db()
        self.assertEqual(self.ana.evento_id, self.evento.pk)

    def test_buscar(self):
        with patch(GENERADOR, return_value="9XYZ"):
            beto = _invitado(self.evento, "Beto")
        with patch(GENERADOR, return_value="4F2K"):
            _invitado(self.ajeno, "Otra")
        for texto, esperados in (("4F2K", [self.ana.pk]), ("4f2k", [self.ana.pk]), ("9xyz", [beto.pk]), ("4F2", []),
                                 ("ana", [self.ana.pk]), ("BBBB", [])):
            res = self.en("get", "invitados/", search=texto)
            self.assertEqual([i["id"] for i in res.json()], esperados, texto)

    def test_exportar(self):
        Evento.todos.filter(pk=self.evento.pk).update(referencia="KX7M")
        superadmin = _cliente_http(_usuario_con_rol("sa", "superadmin").username)[0]
        res = self.en("get", "invitados/exportar/", c=superadmin, columnas="nombres,referencia", search="4f2k")
        filas = list(load_workbook(BytesIO(res.content)).active.values)
        self.assertEqual(filas, [("NOMBRE", "REFERENCIA"), ("Ana", "KX7M-4F2K")])
        # Es informativa: solo la exporta el superadmin, y la importación no la reconoce
        self.assertEqual(self.en("get", "invitados/exportar/", columnas="referencia").status_code, 400)
        self.assertNotIn("REFERENCIA", importacion_service.ENCABEZADOS)

    def test_en_asistencia(self):
        """También en la fila que devuelve el ingreso."""
        Invitado.objects.filter(pk=self.ana.pk).update(estado="confirmado")
        self.assertEqual([i["referencia"] for i in self.en("get", "asistencia/").json()["invitados"]], ["4F2K"])
        res = self.en("post", f"invitados/{self.ana.pk}/ingreso/", {"ingreso": True})
        self.assertEqual((res.status_code, res.json()["referencia"]), (200, "4F2K"))
        Invitado.objects.filter(pk=self.ana.pk).update(referencia=None)
        self.assertEqual(self.en("get", "asistencia/").json()["invitados"][0]["referencia"], "")

    def test_en_el_historial_de_envios_sin_consultas_por_fila(self):
        def consultas():
            with CaptureQueriesContext(connection) as c:
                self.filas = self.en("get", "envios/").json()
            return len(c)
        Envio.objects.create(invitado=self.ana, canal="correo", destino="ana@correo.com", estado="enviado")
        con_uno = consultas()
        self.assertEqual([(e["invitado_nombre"], e["invitado_referencia"]) for e in self.filas], [("Ana Ruiz", "4F2K")])
        for n in range(3):
            Envio.objects.create(invitado=_invitado(self.evento, f"I{n}"), canal="correo", destino="x@x.com", estado="enviado")
        self.assertEqual((consultas(), len(self.filas)), (con_uno, 4))
        Invitado.objects.filter(pk=self.ana.pk).update(referencia=None)
        consultas()
        self.assertEqual({e["invitado_referencia"] for e in self.filas if e["invitado"] == self.ana.pk}, {""})

    def test_importar_genera_una_nueva(self):
        res = self.en("post", "invitados/importar/", {"filas": [{"nombres": "Eva", "referencia": "9XYZ", **CONTACTO}]})
        eva = Invitado.objects.get(pk=res.json()["ids_importados"][0])
        self.assertRegex(eva.referencia, FORMA)
        self.assertNotEqual(eva.referencia, "9XYZ")

    def test_la_conservan_restaurar_y_anonimizar(self):
        self.ana.eliminar()
        eliminados_service.restaurar(APLICACION, self.evento, [self.ana.pk])
        self.assertEqual(self.referencia(self.ana), "4F2K")
        type(self.evento).objects.filter(pk=self.evento.pk).update(fecha="2020-01-01")
        anonimizacion_service.anonimizar(self.evento.pk, "test")
        self.ana.refresh_from_db()
        self.assertEqual((self.ana.referencia, self.ana.anonimizado_en is not None), ("4F2K", True))


class ReferenciaDelQuinceanosTests(BaseReferencia):
    def setUp(self):
        super().setUp()
        Evento.todos.filter(pk=self.evento.pk).update(referencia="KX7M")

    def test_es_unica_entre_todos_tambien_los_eliminados(self):
        Evento.todos.filter(pk=self.evento.pk).update(eliminado_en=timezone.now())
        with patch(GENERADOR, side_effect=["KX7M", "9XYZ"]):
            self.assertEqual(_evento("nuevo").referencia, "9XYZ")
        with patch(GENERADOR, return_value="KX7M") as generar, self.assertRaises(IntegrityError), transaction.atomic():
            _evento("otro-nuevo")
        self.assertEqual(generar.call_count, INTENTOS_REFERENCIA)

    def test_en_lista_detalle_y_eliminados(self):
        for c in (self.c_admin, self.c_planner, self.c_anfitrion):
            self.assertIn("KX7M", [e["referencia"] for e in c.get("/api/eventos/").json()])
        self.assertEqual(self.c_admin.get(f"/api/eventos/{self.evento.pk}/").json()["referencia"], "KX7M")
        self.assertEqual(self.c_admin.delete(f"/api/eventos/{self.evento.pk}/").status_code, 204)
        self.assertEqual(self.c_admin.get("/api/eventos/eliminados/").json()[0]["referencia"], "KX7M")
        res = self.pedir(self.c_admin, "post", f"/api/eventos/{self.evento.pk}/restaurar/")
        self.assertEqual((res.status_code, res.json()["referencia"]), (200, "KX7M"))

    def test_no_se_puede_escribir(self):
        res = self.pedir(self.c_admin, "post", "/api/eventos/", {"nombre_quinceanera": "Lía", "referencia": "KX7M"})
        self.assertEqual(res.status_code, 201)
        self.assertRegex(res.json()["referencia"], FORMA)
        self.assertNotEqual(res.json()["referencia"], "KX7M")
        res = self.pedir(self.c_admin, "patch", f"/api/eventos/{self.evento.pk}/", {"referencia": "9XYZ", "padres": "Eva"})
        self.assertEqual((res.status_code, res.json()["referencia"], res.json()["padres"]), (200, "KX7M", "Eva"))

    def test_la_recibe_al_guardarse_quien_no_tiene(self):
        Evento.todos.filter(pk=self.evento.pk).update(referencia=None)
        ruta = f"/api/eventos/{self.evento.pk}/"
        self.assertEqual(self.c_admin.get(ruta).json()["referencia"], "")
        self.assertEqual(self.pedir(self.c_admin, "patch", ruta, {"padres": "Eva"}).status_code, 200)
        self.assertRegex(self.c_admin.get(ruta).json()["referencia"], FORMA)

    def test_no_elige_ni_abre_el_quinceanos(self):
        for ruta in ("eventos/KX7M/", "invitados/?evento=KX7M", "eventos/KX7M-4F2K/", "invitacion/KX7M-4F2K/"):
            self.assertEqual(self.c_admin.get(f"/api/{ruta}").status_code, 404, ruta)


class NoEsUnaCredencialTests(BaseReferencia):
    def test_no_abre_nada(self):
        c = self.aplicacion()
        self.assertEqual(self.pedir(c, "get", f"/api/invitacion/{self.ana.token}/").status_code, 200)
        for referencia in ("4F2K", "4f2k"):
            for metodo, ruta in (("get", "invitacion/{}/"), ("post", "invitacion/{}/otp/"),
                                 ("post", "invitacion/{}/otp/verificar/"), ("get", "invitados/{}/"),
                                 ("patch", "invitados/{}/"), ("delete", "invitados/{}/")):
                res = self.pedir(c, metodo, f"/api/{ruta.format(referencia)}?evento={self.evento.pk}", {"canal": "correo"})
                self.assertEqual(res.status_code, 404, (metodo, ruta))

    def test_el_invitado_ve_la_suya_en_su_invitacion(self):
        """Solo en la respuesta de un invitado (`referencia_soporte`), nunca en la de la tarjeta."""
        Evento.todos.filter(pk=self.evento.pk).update(referencia="KX7M")
        ruta = f"/api/invitacion/{self.ana.token}/"
        res = self.pedir(self.aplicacion(), "get", ruta)
        self.assertEqual(res.json()["referencia_soporte"], "KX7M-4F2K")
        self.assertNotIn("referencia", set(res.json()) | set(res.json()["evento"]))
        self.assertNotIn("KX7M", str(invitacion_service.tarjeta(self.evento.pk)))
        for modelo, pk in ((Invitado, self.ana.pk), (Evento, self.evento.pk)):
            modelo.todos.filter(pk=pk).update(referencia=None)
            self.assertIsNone(self.c_admin.get(ruta).json()["referencia_soporte"])
            modelo.todos.filter(pk=pk).update(referencia="9XYZ")

    def test_el_correo_de_invitacion_no_la_lleva(self):
        Evento.todos.filter(pk=self.evento.pk).update(referencia="KX7M")
        ana = Invitado.objects.select_related("evento").get(pk=self.ana.pk)
        self.assertNotIn(ana.referencia_soporte, str(mailtrap_service.construir_contenido_invitacion(ana)))
