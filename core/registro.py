"""
Formato del registro (logging) a consola (`LOGGING` en core/settings.py).

Todo lo que sale por consola pasa por `FormatoConsola`, que recorta de cada línea (mensaje y traza) lo que el
proyecto no registra:

- El token del invitado y los enlaces de un solo uso que van en una ruta: Django escribe la ruta de cada petición
  que termina en 4xx o 5xx (`django.request`). Se deja el inicio para poder seguir un caso.
- Los valores que cita PostgreSQL en sus errores: `Key (columna)=(valor)` de una clave única o foránea y
  `Failing row contains (…)` de una restricción; ahí puede venir un documento, un correo o la fila entera.
- Los correos electrónicos (el texto de error de un proveedor puede citar al destinatario), con el mismo criterio
  que se le muestra al invitado (`enmascarar_correo`).

No se enmascaran números sueltos: esconderían los ids de proveedor y los de la base, que hacen falta para depurar.
Una ruta nueva que lleve un token debe añadirse a `_TOKEN_EN_RUTA`.
"""

import logging
import re

from common.services.utilidades import enmascarar_correo

VISIBLES = 4
OCULTO = "***"

# /api/invitacion/<token>/…, /api/invitados/token/<token>/, enlaces {…}/i/<token> y {…}/restablecer/<token>
_TOKEN_EN_RUTA = re.compile(
    r"(/(?:invitacion|invitados/token|i|restablecer)/)([A-Za-z0-9_-]{%d})[A-Za-z0-9_-]{4,}" % VISIBLES
)
# "Key (documento)=(45678912) already exists." / "Key (a, b)=(1, 2) is not present in table …". El valor puede
# traer paréntesis: se recorta hasta el último de la línea
_CLAVE_POSTGRESQL = re.compile(r"(Key \(.*?\)=)\(.*\)")
# "Failing row contains (57, Ana (hija), null, …)." La fila trae comas y paréntesis: hasta el final de la línea
_FILA_POSTGRESQL = re.compile(r"(Failing row contains )\(.*")
_CORREO = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


def _correo_enmascarado(coincidencia) -> str:
    return enmascarar_correo(coincidencia.group()) or OCULTO


def enmascarar_tokens(texto: str) -> str:
    return _TOKEN_EN_RUTA.sub(r"\1\2" + OCULTO, texto)


def enmascarar(texto: str) -> str:
    """Una línea de registro (o varias: mensaje más traza) sin tokens, sin valores de PostgreSQL y sin correos."""
    if "Key (" in texto:
        texto = _CLAVE_POSTGRESQL.sub(r"\1(%s)" % OCULTO, texto)
    if "Failing row contains" in texto:
        texto = _FILA_POSTGRESQL.sub(r"\1(%s)" % OCULTO, texto)
    if "@" in texto:
        texto = _CORREO.sub(_correo_enmascarado, texto)
    if "/" in texto:
        texto = enmascarar_tokens(texto)
    return texto


class FormatoConsola(logging.Formatter):
    def format(self, record):
        return enmascarar(super().format(record))
