"""
Runner de tests sin red (`TEST_RUNNER` en core/settings.py).

Durante los tests ninguna llamada HTTP real puede salir: si a un test le falta su `patch` (Meta, Mailtrap,
Prime Code…), la llamada lanza `LlamadaHttpEnTests` en vez de llegar al proveedor. Se bloquea en tres puntos:
- `requests.adapters.HTTPAdapter.send` (todo `requests`, el que usan los servicios);
- `urllib.request.urlopen`;
- `http.client.HTTPConnection.connect` (cubre también HTTPSConnection).
Los `patch` de los tests sobre `requests.post` interceptan antes de llegar al adaptador, así que no les afecta.
No se bloquean sockets: la base de datos de tests (PostgreSQL) los usa.
"""

import http.client
import sys
import traceback
import urllib.request

import requests.adapters
from django.test.runner import DiscoverRunner


class LlamadaHttpEnTests(RuntimeError):
    """Un test intentó una llamada HTTP real: falta un `patch`."""


# Intentos bloqueados (aunque el código que llamó atrape la excepción): se listan al terminar la suite
INTENTOS = []


def _bloqueada(*args, **kwargs):
    pila = [f"{f.filename}:{f.lineno} {f.name}" for f in traceback.extract_stack()[:-1]
            if "site-packages" not in f.filename and "\\lib\\" not in f.filename.lower()]
    INTENTOS.append(" <- ".join(reversed(pila[-4:])))
    raise LlamadaHttpEnTests("HTTP real en tests: falta un patch (Meta, Mailtrap, Prime Code…).")


_PUNTOS = (
    (requests.adapters.HTTPAdapter, "send"),
    (urllib.request, "urlopen"),
    (http.client.HTTPConnection, "connect"),
)


class RunnerSinRed(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._originales = [(objeto, nombre, getattr(objeto, nombre)) for objeto, nombre in _PUNTOS]
        for objeto, nombre in _PUNTOS:
            setattr(objeto, nombre, _bloqueada)

    def teardown_test_environment(self, **kwargs):
        for objeto, nombre, original in getattr(self, "_originales", []):
            setattr(objeto, nombre, original)
        reales = intentos_reales()
        if reales:
            sys.stderr.write(f"\nATENCIÓN: {len(reales)} llamada(s) HTTP real(es) bloqueada(s) en tests:\n")
            for intento in reales:
                sys.stderr.write(f"  - {intento}\n")
        super().teardown_test_environment(**kwargs)

    def suite_result(self, suite, result, **kwargs):
        # Una llamada bloqueada cuenta como fallo aunque el código la haya atrapado (p. ej. `except Exception`)
        # y el test haya pasado: la suite termina con código de salida distinto de cero.
        return super().suite_result(suite, result, **kwargs) + len(intentos_reales())


def intentos_reales() -> list:
    """Intentos bloqueados que no son los intencionales de `api.test_guardas` (comprueban el bloqueo)."""
    return [i for i in INTENTOS if "test_guardas" not in i]
