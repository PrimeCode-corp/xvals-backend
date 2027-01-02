"""
Runner de tests sin red (`TEST_RUNNER` en core/settings.py).

Durante los tests ninguna llamada HTTP real puede salir: si a un test le falta su `patch` (Meta, Mailtrap,
Prime Code…), la llamada lanza `LlamadaHttpEnTests` en vez de llegar al proveedor. Se bloquea en tres puntos:
- `requests.adapters.HTTPAdapter.send` (todo `requests`, el que usan los servicios);
- `urllib.request.urlopen`;
- `http.client.HTTPConnection.connect` (cubre también HTTPSConnection).
Los `patch` de los tests sobre `requests.post` interceptan antes de llegar al adaptador, así que no les afecta.
No se bloquean sockets: la base de datos de tests (PostgreSQL) los usa.

Entorno fijo: los ajustes de `ENTORNO_FIJO` y los límites por IP de `LIMITES_FIJOS` valen lo mismo en toda
máquina, diga lo que diga su `.env` (con `AUTH_2FA_ACTIVO=True` o un límite bajo fallaban más de cien tests que
no fijaban el valor). Un test que necesita otro valor lo sigue fijando con `override_settings` / `self.settings`
o con un `patch` de `ScopedRateThrottle.THROTTLE_RATES`, y al salir vuelve al valor de aquí.

Registro: el handler de consola de `LOGGING` se calla durante los tests (ningún nivel sale por stderr), para que
la salida sea solo la del runner. `assertLogs` / `assertNoLogs` no dependen de ese handler y siguen funcionando;
un error 500 inesperado no se pierde, porque el cliente de tests relanza la excepción de la vista.
"""

import http.client
import logging
import sys
import traceback
import urllib.request

import requests.adapters
from django.conf import settings
from django.test.runner import DiscoverRunner
from django.test.utils import override_settings
from rest_framework.throttling import SimpleRateThrottle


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


# Ajustes que los tests dan por hechos (son los valores por defecto del código)
ENTORNO_FIJO = {
    "AUTH_2FA_ACTIVO": False,
    "AUTH_BLOQUEO_INTENTOS": 5,
    "PERMISO_INVITACION_SEGUNDOS": 30 * 60,
    "MAILTRAP_REPLY_TO": "",
    "WABA_OTP_IDIOMA": "es_PE",
    "OTP_MAX_WHATSAPP_HORA": 2,
    "CHAT_ACTIVO": True,  # apagado por defecto: sus tests siguen corriendo
}
LIMITES_FIJOS = {"invitacion": "30/min", "login": "10/min", "credencial": "30/min", "recuperacion": "10/min",
                 "soporte": "60/hour"}
HANDLER_CONSOLA = "consola"  # nombre del handler en `LOGGING`
SIN_SALIDA = logging.CRITICAL + 1


class RunnerSinRed(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        self._originales = [(objeto, nombre, getattr(objeto, nombre)) for objeto, nombre in _PUNTOS]
        for objeto, nombre in _PUNTOS:
            setattr(objeto, nombre, _bloqueada)
        self._fijar_entorno()
        self._callar_consola()

    def teardown_test_environment(self, **kwargs):
        for handler, nivel in getattr(self, "_niveles_consola", []):
            handler.setLevel(nivel)
        if getattr(self, "_entorno", None):
            SimpleRateThrottle.THROTTLE_RATES = self._limites_originales
            self._entorno.disable()
            self._entorno = None
        for objeto, nombre, original in getattr(self, "_originales", []):
            setattr(objeto, nombre, original)
        reales = intentos_reales()
        if reales:
            sys.stderr.write(f"\nATENCIÓN: {len(reales)} llamada(s) HTTP real(es) bloqueada(s) en tests:\n")
            for intento in reales:
                sys.stderr.write(f"  - {intento}\n")
        super().teardown_test_environment(**kwargs)

    def _fijar_entorno(self):
        rest_framework = {**settings.REST_FRAMEWORK, "DEFAULT_THROTTLE_RATES": dict(LIMITES_FIJOS)}
        self._entorno = override_settings(**ENTORNO_FIJO, REST_FRAMEWORK=rest_framework)
        self._entorno.enable()
        # DRF copia los límites al importar `rest_framework.throttling`: cambiar el ajuste no basta, hay que
        # cambiar el atributo que leen las clases (`ThrottlePorIp` lo hereda)
        self._limites_originales = SimpleRateThrottle.THROTTLE_RATES
        SimpleRateThrottle.THROTTLE_RATES = dict(LIMITES_FIJOS)

    def _callar_consola(self):
        handlers = {id(h): h for nombre in ("", "django") for h in logging.getLogger(nombre).handlers
                    if h.get_name() == HANDLER_CONSOLA}
        self._niveles_consola = [(h, h.level) for h in handlers.values()]
        for handler in handlers.values():
            handler.setLevel(SIN_SALIDA)

    def suite_result(self, suite, result, **kwargs):
        # Una llamada bloqueada cuenta como fallo aunque el código la haya atrapado (p. ej. `except Exception`)
        # y el test haya pasado: la suite termina con código de salida distinto de cero.
        return super().suite_result(suite, result, **kwargs) + len(intentos_reales())


def intentos_reales() -> list:
    """Intentos bloqueados que no son los intencionales de `api.test_guardas` (comprueban el bloqueo)."""
    return [i for i in INTENTOS if "test_guardas" not in i]
