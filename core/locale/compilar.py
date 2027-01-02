"""Compila `es/LC_MESSAGES/django.po` a `.mo` sin GNU gettext (`compilemessages` lo exige y no siempre está instalado).

    python core/locale/compilar.py

Solo entiende lo que usa ese archivo: `msgid` y `msgstr` de una línea, sin plurales ni contextos.
"""
import ast
import struct
from pathlib import Path

PO = Path(__file__).parent / "es" / "LC_MESSAGES" / "django.po"
MO = PO.with_suffix(".mo")


def leer(ruta=PO) -> dict:
    """`{msgid: msgstr}`, con la cabecera en la clave vacía."""
    textos, msgid = {}, None
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        if not linea.strip() or linea.startswith("#"):
            continue
        clave, _, valor = linea.partition(" ")
        if clave == "msgid":
            msgid = ast.literal_eval(valor)
        elif clave == "msgstr" and msgid is not None and msgid not in textos:
            textos[msgid] = ast.literal_eval(valor)
        else:
            raise ValueError(f"Línea no admitida o msgid repetido: {linea}")
    return textos


def compilar(textos: dict) -> bytes:
    """Formato .mo: cabecera, tabla de originales, tabla de traducciones y los textos terminados en NUL."""
    pares = sorted((k.encode(), v.encode()) for k, v in textos.items())
    n = len(pares)
    posicion, tablas, datos = 28 + 16 * n, b"", b""
    for columna in (0, 1):
        for par in pares:
            tablas += struct.pack("<II", len(par[columna]), posicion + len(datos))
            datos += par[columna] + b"\0"
    return struct.pack("<7I", 0x950412DE, 0, n, 28, 28 + 8 * n, 0, 28 + 16 * n) + tablas + datos


if __name__ == "__main__":
    MO.write_bytes(compilar(leer()))
    print(f"{MO}: {len(leer()) - 1} textos")
