"""
Guardas permanentes del proyecto (no dependen de dónde vive el código):
- los tests no salen a la red (runner `core.pruebas.RunnerSinRed`);
- los tests corren con el mismo entorno en toda máquina, sin depender del `.env` (mismo runner);
- los modelos y las migraciones no están desfasados (`makemigrations --check`);
- cada plantilla `emails/…` existe en una sola app (con APP_DIRS ganaría en silencio la primera app instalada).
"""

import io
import logging
import unittest
import urllib.request
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

import requests
from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django.template.loader import get_template
from django.test import SimpleTestCase, TestCase

from common.throttling import ThrottlePorIp
from core.pruebas import ENTORNO_FIJO, LIMITES_FIJOS, LlamadaHttpEnTests, RunnerSinRed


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


class EntornoFijoTests(SimpleTestCase):
    """El runner fija los ajustes de los que dependen los tests: no cambian con el `.env` de la máquina."""

    def test_ajustes_fijos(self):
        self.assertEqual({nombre: getattr(settings, nombre) for nombre in ENTORNO_FIJO}, ENTORNO_FIJO)
        self.assertEqual(settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"], LIMITES_FIJOS)

    def test_los_limites_por_ip_que_aplican_las_vistas_son_los_fijos(self):
        # DRF copia los límites al importar sus clases: se comprueba lo que de verdad usa un throttle
        for scope, limite in LIMITES_FIJOS.items():
            throttle = ThrottlePorIp()
            throttle.scope = scope
            self.assertEqual(throttle.get_rate(), limite)

    def test_un_test_puede_fijar_otro_valor_y_al_salir_vuelve_el_fijo(self):
        with self.settings(AUTH_2FA_ACTIVO=True, AUTH_BLOQUEO_INTENTOS=2):
            self.assertTrue(settings.AUTH_2FA_ACTIVO)
            self.assertEqual(settings.AUTH_BLOQUEO_INTENTOS, 2)
        self.assertFalse(settings.AUTH_2FA_ACTIVO)
        self.assertEqual(settings.AUTH_BLOQUEO_INTENTOS, 5)
        with patch("rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES", {"login": "2/min"}):
            self.assertEqual(ThrottlePorIp.THROTTLE_RATES, {"login": "2/min"})
        self.assertEqual(ThrottlePorIp.THROTTLE_RATES, LIMITES_FIJOS)

    def test_la_consola_no_escribe_durante_los_tests(self):
        consola = [h for nombre in ("", "django") for h in logging.getLogger(nombre).handlers
                   if h.get_name() == "consola"]
        self.assertEqual(len(consola), 2)  # el mismo handler, en el logger raíz y en `django`
        for handler in consola:
            self.assertGreater(handler.level, logging.CRITICAL)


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
