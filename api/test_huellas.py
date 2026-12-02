"""
HUELLAS TEMPORALES del refactor a apps por dominio (andamiaje: se decide en la fase 7 cuáles se quedan).

Comparan el estado actual contra JSON guardados en `api/huellas_datos/`. Ninguna depende de la ruta de un módulo
ni del `app_label`, así que mover código entre apps no las rompe; sí las rompe cambiar el contrato HTTP, el
esquema o perder un test.

- URLs bajo /api/: ruta, name, métodos, clases de permiso/autenticación/throttle (por nombre), flags, scope.
- Modelos del proyecto, por tabla: campos y columnas, tipos, null/unique/índices, defaults, FK (tabla y columna
  destino), índices y constraints con nombre, managers, ordering.
- Esquema de una base nueva (solo SQLite: se salta con otro motor).
- Inventario de tests "Clase.método": falla solo si desaparece alguno; los nuevos no lo rompen.

Regenerar a propósito (escribe los JSON y no compara):
    $env:USE_SQLITE='True'; $env:REGENERAR_HUELLAS='1'; python manage.py test api.test_huellas
    Remove-Item Env:REGENERAR_HUELLAS
"""

import json
import os
import re
import unittest
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.db import connection, models
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver

CARPETA = Path(__file__).resolve().parent / "huellas_datos"
REGENERAR = os.getenv("REGENERAR_HUELLAS", "").lower() in ("1", "true", "t", "si")


def _nombres(clases):
    return [c.__name__ for c in clases or []]


# --------------------------------------------------------------------------- URLs

def _recorrer(patrones, prefijo=""):
    for patron in patrones:
        ruta = prefijo + str(patron.pattern)
        if isinstance(patron, URLResolver):
            yield from _recorrer(patron.url_patterns, ruta)
        elif isinstance(patron, URLPattern):
            yield ruta, patron


def huella_urls() -> list:
    filas = []
    for ruta, patron in _recorrer(get_resolver().url_patterns):
        if not ruta.lstrip("^").startswith("api/"):
            continue
        vista = getattr(patron.callback, "cls", None) or getattr(patron.callback, "view_class", None)
        fila = {"ruta": ruta, "name": patron.name}
        if vista is not None:
            metodos = sorted(m.upper() for m in vista.http_method_names if m != "options" and hasattr(vista, m))
            fila.update({
                "vista": vista.__name__,
                "metodos": metodos,
                "permisos": _nombres(getattr(vista, "permission_classes", None)),
                "autenticacion": _nombres(getattr(vista, "authentication_classes", None)),
                "throttles": _nombres(getattr(vista, "throttle_classes", None)),
                "throttle_scope": getattr(vista, "throttle_scope", None),
                "solo_superadmin": bool(getattr(vista, "solo_superadmin", False)),
                "solo_usuarios": bool(getattr(vista, "solo_usuarios", False)),
                "lectura_cliente": bool(getattr(vista, "lectura_cliente", False)),
            })
        else:
            fila["vista"] = getattr(patron.callback, "__name__", repr(patron.callback))
        filas.append(fila)
    return filas


# --------------------------------------------------------------------------- Modelos

def modelos_del_proyecto():
    """Modelos concretos que no son de Django ni de terceros (sin mirar el app_label)."""
    raiz = str(settings.BASE_DIR)
    for modelo in apps.get_models():
        modulo = __import__(modelo.__module__, fromlist=["_"])
        archivo = str(getattr(modulo, "__file__", "") or "")
        if archivo.startswith(raiz) and "site-packages" not in archivo and not modelo._meta.abstract:
            yield modelo


def _valor_default(campo):
    if campo.default is models.NOT_PROVIDED:
        return None
    if callable(campo.default):
        return f"callable:{getattr(campo.default, '__name__', type(campo.default).__name__)}"
    return repr(campo.default)


def _campo(campo) -> dict:
    datos = {
        "nombre": campo.name,
        "columna": campo.column,
        "tipo": campo.get_internal_type(),
        "null": campo.null,
        "unique": campo.unique,
        "primary_key": campo.primary_key,
        "db_index": campo.db_index,
        "max_length": getattr(campo, "max_length", None),
        "default": _valor_default(campo),
        "db_default": None if campo.db_default is models.NOT_PROVIDED else repr(campo.db_default),
    }
    for extra in ("max_digits", "decimal_places", "auto_now", "auto_now_add"):
        if hasattr(campo, extra):
            datos[extra] = getattr(campo, extra)
    if campo.is_relation and campo.remote_field:
        destino = campo.remote_field.model._meta
        datos.update({
            "fk_tabla": destino.db_table,
            "fk_columna": campo.target_field.column,
            "on_delete": campo.remote_field.on_delete.__name__,
            "related_name": campo.remote_field.related_name,
        })
    return datos


def huella_modelos() -> dict:
    huella = {}
    for modelo in modelos_del_proyecto():
        meta = modelo._meta
        huella[meta.db_table] = {
            "modelo": modelo.__name__,
            "campos": [_campo(c) for c in meta.local_concrete_fields],
            "m2m": [c.name for c in meta.local_many_to_many],
            "indices": sorted([{"name": i.name, "fields": list(i.fields)} for i in meta.indexes],
                              key=lambda i: i["name"]),
            "constraints": sorted([{"name": c.name, "tipo": type(c).__name__,
                                    "fields": list(getattr(c, "fields", ()) or ())} for c in meta.constraints],
                                  key=lambda c: c["name"]),
            "unique_together": sorted(list(t) for t in meta.unique_together),
            "managers": [m.name for m in meta.managers],
            "default_manager": meta.default_manager.name,
            "base_manager_name": meta.base_manager_name,
            "ordering": list(meta.ordering or []),
        }
    return dict(sorted(huella.items()))


# --------------------------------------------------------------------------- Esquema (SQLite)

def huella_esquema_sqlite() -> list:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
        filas = cursor.fetchall()
    return [{"type": t, "name": n, "tabla": tb, "sql": re.sub(r"\s+", " ", s or "").strip()} for t, n, tb, s in filas]


# --------------------------------------------------------------------------- Inventario de tests

def inventario_tests() -> list:
    suite = unittest.defaultTestLoader.discover(
        start_dir=str(settings.BASE_DIR), pattern="test*.py", top_level_dir=str(settings.BASE_DIR))
    ids = set()

    def aplanar(elemento):
        if isinstance(elemento, unittest.TestSuite):
            for hijo in elemento:
                aplanar(hijo)
        else:
            partes = elemento.id().split(".")
            ids.add(".".join(partes[-2:]))  # Clase.método, sin módulo

    aplanar(suite)
    return sorted(ids)


# --------------------------------------------------------------------------- Comparación

def _ruta(nombre):
    return CARPETA / f"{nombre}.json"


def _guardar(nombre, datos):
    CARPETA.mkdir(exist_ok=True)
    _ruta(nombre).write_text(json.dumps(datos, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                             encoding="utf-8")


def _cargar(nombre):
    return json.loads(_ruta(nombre).read_text(encoding="utf-8"))


class HuellasRefactorTests(TestCase):
    maxDiff = None

    def _comparar(self, nombre, actual):
        if REGENERAR:
            _guardar(nombre, actual)
            return
        guardada = _cargar(nombre)
        # Normaliza tipos (tuplas → listas) igual que el JSON guardado
        self.assertEqual(json.loads(json.dumps(actual, ensure_ascii=False, sort_keys=True)), guardada,
                         f"La huella '{nombre}' cambió (si es a propósito, regenérala: ver docstring)")

    def test_huella_urls(self):
        self._comparar("urls", huella_urls())

    def test_huella_modelos(self):
        self._comparar("modelos", huella_modelos())

    def test_huella_esquema_base_nueva(self):
        if connection.vendor != "sqlite":
            self.skipTest("La huella de esquema es de SQLite (USE_SQLITE=True).")
        self._comparar("esquema_sqlite", huella_esquema_sqlite())

    def test_inventario_tests_no_pierde_ninguno(self):
        actual = inventario_tests()
        if REGENERAR:
            _guardar("tests", actual)
            return
        faltan = sorted(set(_cargar("tests")) - set(actual))
        self.assertEqual(faltan, [], f"Desaparecieron {len(faltan)} test(s)")
