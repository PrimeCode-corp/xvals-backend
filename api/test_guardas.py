"""
Guardas permanentes del proyecto (no dependen de dónde vive el código):
- los tests no salen a la red (runner `core.pruebas.RunnerSinRed`);
- los modelos y las migraciones no están desfasados (`makemigrations --check`);
- cada plantilla `emails/…` existe en una sola app (con APP_DIRS ganaría en silencio la primera app instalada).
"""

import io
import unittest
import urllib.request
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

import requests
from django.apps import apps
from django.core.management import call_command
from django.template.loader import get_template
from django.test import SimpleTestCase, TestCase

from core.pruebas import LlamadaHttpEnTests, RunnerSinRed


class TestsSinRedTests(SimpleTestCase):
    def test_requests_bloqueado(self):
        with self.assertRaises(LlamadaHttpEnTests):
            requests.get("https://example.com", timeout=1)
        with self.assertRaises(LlamadaHttpEnTests):
            requests.post("https://graph.facebook.com/v21.0/x/messages", json={}, timeout=1)

    def test_urllib_bloqueado(self):
        with self.assertRaises(LlamadaHttpEnTests):
            urllib.request.urlopen("https://example.com", timeout=1)

    def test_intento_atrapado_hace_fallar_la_suite(self):
        # Aunque el código atrape la excepción y el test pase, el runner suma el intento a los fallos
        resultado = unittest.TestResult()
        runner = RunnerSinRed(verbosity=0)
        with patch("core.pruebas.INTENTOS", []):
            self.assertEqual(runner.suite_result(unittest.TestSuite(), resultado), 0)
        with patch("core.pruebas.INTENTOS", ["invitaciones/x.py:10 enviar <- tests.py:5 test_algo"]):
            self.assertEqual(runner.suite_result(unittest.TestSuite(), resultado), 1)
        with patch("core.pruebas.INTENTOS", ["api/test_guardas.py:20 test_requests_bloqueado"]):
            self.assertEqual(runner.suite_result(unittest.TestSuite(), resultado), 0)


class MigracionesAlDiaTests(TestCase):
    def test_makemigrations_check_sin_cambios(self):
        salida = io.StringIO()
        try:
            call_command("makemigrations", "--check", "--dry-run", stdout=salida, stderr=salida)
        except SystemExit:
            self.fail(f"Hay cambios de modelos sin migración:\n{salida.getvalue()}")


def plantillas_de_correo() -> dict:
    """{"emails/x.html": [rutas de cada app que la define]} de las apps del proyecto."""
    encontradas = defaultdict(list)
    for config in apps.get_app_configs():
        carpeta = Path(config.path) / "templates"
        if not (carpeta / "emails").is_dir():
            continue
        for archivo in sorted((carpeta / "emails").iterdir()):
            if archivo.is_file():
                encontradas[f"emails/{archivo.name}"].append(str(archivo))
    return encontradas


class PlantillasUnicasTests(SimpleTestCase):
    def test_cada_plantilla_de_correo_en_una_sola_app(self):
        plantillas = plantillas_de_correo()
        self.assertTrue(plantillas, "No se encontró ninguna plantilla emails/…")
        duplicadas = {nombre: rutas for nombre, rutas in plantillas.items() if len(rutas) > 1}
        self.assertEqual(duplicadas, {})
        for nombre in plantillas:
            get_template(nombre)  # resuelve y compila
