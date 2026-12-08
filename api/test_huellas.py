"""
HUELLAS TEMPORALES del refactor a apps por dominio (andamiaje: se decide en la fase 7 cuáles se quedan).

Comparan el estado actual contra JSON guardados en `api/huellas_datos/`. Ninguna depende de la ruta de un módulo
ni del `app_label`, así que mover código entre apps no las rompe; sí las rompe cambiar el contrato HTTP, el
esquema o perder un test.

- URLs bajo /api/: ruta, name, métodos, clases de permiso/autenticación/throttle (por nombre), flags, scope.
- Modelos del proyecto, por tabla: campos y columnas, tipos, null/unique/índices, defaults, FK (tabla y columna
  destino), índices y constraints con nombre, managers, ordering.
- Esquema de una base nueva (solo SQLite: se salta con otro motor).
- Inventario de tests "Clase.método": falla solo si desaparece alguno; los nuevos no lo rompen. La clave no lleva
  módulo (mover un test no la cambia), así que un mismo "Clase.método" en dos módulos también falla, incluso al
  regenerar: compartirían la entrada y perder uno de los dos no se notaría.
- Módulos de tests que no se pueden importar (un error de sintaxis, un import roto): fallan con el nombre del
  módulo y el error, y regenerar así no escribe la huella (se guardaría sin sus tests). Nunca son claves.
- Tests tapados en su propio archivo (`ast`, sin importar nada): una clase definida dos veces o un método de test
  repetido en una clase. Python se queda con la última definición y el loader no ve la primera.

Regenerar a propósito (escribe los JSON y no compara):
    $env:USE_SQLITE='True'; $env:REGENERAR_HUELLAS='1'; python manage.py test api.test_huellas
    Remove-Item Env:REGENERAR_HUELLAS
"""

import ast
import json
import os
import re
import sys
import unittest
from fnmatch import fnmatch
from pathlib import Path
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.db import connection, models
from django.test import SimpleTestCase, TestCase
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

PATRON_TESTS = "test*.py"


def _aplanar(suite):
    for elemento in suite:
        if isinstance(elemento, unittest.TestSuite):
            yield from _aplanar(elemento)
        else:
            yield elemento


def separar_tests(casos) -> tuple:
    """
    `(ids, rotos)`: los ids completos (`módulo.Clase.método`) y, aparte, un mensaje por cada módulo que el loader
    no pudo importar. El loader los devuelve como un test de relleno (`_FailedTest`, cuyo "método" es el nombre
    del módulo): no son tests y nunca entran al inventario.
    """
    ids, rotos = set(), set()
    for caso in casos:
        if isinstance(caso, unittest.loader._FailedTest):
            lineas = [linea.strip() for linea in str(caso._exception).splitlines() if linea.strip()]
            rotos.add(f"{caso._testMethodName} no se pudo importar: {lineas[-1] if lineas else 'sin detalle'}")
        else:
            ids.add(caso.id())
    return sorted(ids), sorted(rotos)


def tests_descubiertos() -> tuple:
    """`(ids, rotos)` de todos los tests del proyecto (ver `separar_tests`)."""
    suite = unittest.defaultTestLoader.discover(
        start_dir=str(settings.BASE_DIR), pattern=PATRON_TESTS, top_level_dir=str(settings.BASE_DIR))
    return separar_tests(_aplanar(suite))


def modulos_por_test(ids) -> dict:
    """`{"Clase.método": [módulos donde está definido]}`. La clave de la huella es solo "Clase.método"."""
    mapa = {}
    for id_test in ids:
        partes = id_test.split(".")
        mapa.setdefault(".".join(partes[-2:]), set()).add(".".join(partes[:-2]))
    return {clave: sorted(modulos) for clave, modulos in sorted(mapa.items())}


def tests_repetidos(mapa: dict) -> list:
    """Un mensaje por cada "Clase.método" definido en más de un módulo (su clave sería ambigua)."""
    return [f"{clave} está en {' y '.join(modulos)}" for clave, modulos in mapa.items() if len(modulos) > 1]


def archivos_de_tests(ids=()) -> list:
    """
    Los archivos que recorre el loader: los `test*.py` de la raíz y de sus paquetes (carpetas con `__init__.py`),
    más los módulos donde están definidos los tests de `ids`. No sale de los ids solos: un archivo cuya única
    clase quedó tapada por otra sin tests no aporta ninguno.
    """
    raiz = Path(settings.BASE_DIR).resolve()
    archivos, pendientes = set(), [raiz]
    while pendientes:
        for hijo in pendientes.pop().iterdir():
            if hijo.is_dir():
                if (hijo / "__init__.py").is_file():
                    pendientes.append(hijo)
            elif fnmatch(hijo.name, PATRON_TESTS):
                archivos.add(hijo)
    for modulo in {".".join(id_test.split(".")[:-2]) for id_test in ids}:
        archivo = getattr(sys.modules.get(modulo), "__file__", None)
        if archivo and Path(archivo).resolve().is_relative_to(raiz):
            archivos.add(Path(archivo).resolve())
    return sorted(archivos)


def tests_tapados(fuente: str, archivo: str) -> list:
    """
    Un mensaje por cada definición que otra posterior tapa en el mismo archivo: una clase definida dos veces, o
    un método de test repetido en una clase. Python se queda con la última y los tests de la primera no existen
    para el loader. Solo mira las clases de primer nivel del módulo y los `def` directos de cada clase: lo
    anidado o condicional (`if`, `try`) no cuenta.
    """
    avisos, clases = [], {}
    for nodo in ast.parse(fuente).body:
        if not isinstance(nodo, ast.ClassDef):
            continue
        if nodo.name in clases:
            avisos.append(f"{archivo}: la clase {nodo.name} está definida dos veces "
                          f"(líneas {clases[nodo.name]} y {nodo.lineno})")
        clases[nodo.name] = nodo.lineno
        metodos = {}
        for sub in nodo.body:
            if not isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) or \
                    not sub.name.startswith(unittest.defaultTestLoader.testMethodPrefix):
                continue
            if sub.name in metodos:
                avisos.append(f"{archivo}: {nodo.name}.{sub.name} está definido dos veces "
                              f"(líneas {metodos[sub.name]} y {sub.lineno})")
            metodos[sub.name] = sub.lineno
    return avisos


# --------------------------------------------------------------------------- Comparación

MENSAJE_REPETIDOS = ('El mismo "Clase.método" está en más de un módulo: la huella de tests no los distingue '
                     "(renombra una de las clases)")
MENSAJE_ROTOS = "Hay módulos de tests que no se pueden importar: sus tests no se ven (no regeneres así la huella)"
MENSAJE_TAPADOS = "Hay tests tapados por otra definición con el mismo nombre en su archivo (nunca se ejecutan)"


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
        ids, rotos = tests_descubiertos()
        mapa = modulos_por_test(ids)
        actual = sorted(mapa)
        if REGENERAR:
            # Regenerar no tapa un módulo roto ni una colisión, aunque se corra solo este test: no se escribe
            self.assertEqual(rotos, [], MENSAJE_ROTOS)
            self.assertEqual(tests_repetidos(mapa), [], MENSAJE_REPETIDOS)
            _guardar("tests", actual)
            return
        faltan = sorted(set(_cargar("tests")) - set(actual))
        self.assertEqual(faltan, [], f"Desaparecieron {len(faltan)} test(s)")

    # Las tres guardas siguientes corren siempre, también con REGENERAR_HUELLAS

    def test_inventario_tests_sin_nombres_repetidos(self):
        self.assertEqual(tests_repetidos(modulos_por_test(tests_descubiertos()[0])), [], MENSAJE_REPETIDOS)

    def test_inventario_tests_sin_modulos_rotos(self):
        self.assertEqual(tests_descubiertos()[1], [], MENSAJE_ROTOS)

    def test_ningun_test_tapado_en_su_archivo(self):
        avisos = []
        for archivo in archivos_de_tests(tests_descubiertos()[0]):
            relativo = archivo.relative_to(Path(settings.BASE_DIR).resolve()).as_posix()
            avisos += tests_tapados(archivo.read_text(encoding="utf-8"), relativo)
        self.assertEqual(avisos, [], MENSAJE_TAPADOS)


class InventarioTestsRepetidosTests(SimpleTestCase):
    """La guarda de nombres repetidos, con ids sintéticos (sin crear archivos de test duplicados)."""
    EN_DOS_MODULOS = [
        "invitations.tests.test_cancelacion.PermisosTests.test_cancelar",
        "security.tests.PermisosTests.test_cancelar",
        "security.tests.PermisosTests.test_roles",
    ]

    def test_el_mismo_test_en_dos_modulos_se_avisa_con_clave_y_modulos(self):
        self.assertEqual(tests_repetidos(modulos_por_test(self.EN_DOS_MODULOS)), [
            "PermisosTests.test_cancelar está en invitations.tests.test_cancelacion y security.tests"])

    def test_sin_repetidos(self):
        ids = [
            "security.tests.PermisosTests.test_cancelar",
            "security.tests.PermisosTests.test_cancelar",  # la misma clase cargada dos veces no es una colisión
            "security.tests.PermisosTests.test_roles",
            "invitations.tests.test_panel.OtraClaseTests.test_cancelar",  # mismo método en otra clase
        ]
        self.assertEqual(tests_repetidos(modulos_por_test(ids)), [])

    def test_mover_un_test_de_modulo_no_cambia_la_clave(self):
        antes = modulos_por_test(["api.tests.PermisosTests.test_roles"])
        despues = modulos_por_test(["security.tests.test_permisos.PermisosTests.test_roles"])
        self.assertEqual((sorted(antes), sorted(despues)), (["PermisosTests.test_roles"],) * 2)

    def test_regenerar_con_repetidos_falla_y_no_escribe_la_huella(self):
        caso = HuellasRefactorTests("test_inventario_tests_no_pierde_ninguno")
        with patch(f"{__name__}.REGENERAR", True), patch(f"{__name__}._guardar") as guardar, \
                patch(f"{__name__}.tests_descubiertos", return_value=(self.EN_DOS_MODULOS, [])):
            with self.assertRaisesRegex(AssertionError, "PermisosTests.test_cancelar está en"):
                caso.test_inventario_tests_no_pierde_ninguno()
        guardar.assert_not_called()

    def test_el_test_propio_falla_con_repetidos(self):
        caso = HuellasRefactorTests("test_inventario_tests_sin_nombres_repetidos")
        with patch(f"{__name__}.tests_descubiertos", return_value=(self.EN_DOS_MODULOS, [])):
            with self.assertRaisesRegex(AssertionError, "security.tests"):
                caso.test_inventario_tests_sin_nombres_repetidos()


class InventarioModulosRotosTests(SimpleTestCase):
    """La guarda de módulos que no se pueden importar, con entradas del loader hechas a mano."""
    ROTO = "invitations.tests.test_roto no se pudo importar: SyntaxError: unterminated string literal"

    def _roto(self):
        # Lo mismo que devuelve `discover` ante un archivo con un error de sintaxis
        return unittest.loader._FailedTest("invitations.tests.test_roto", ImportError(
            "Failed to import test module: invitations.tests.test_roto\nTraceback (most recent call last):\n"
            '  File "test_roto.py", line 339\n    self.assertIn("registrados:** 1\n'
            "SyntaxError: unterminated string literal\n"))

    def test_el_modulo_roto_se_avisa_y_no_es_una_clave(self):
        sano = HuellasRefactorTests("test_huella_urls")
        ids, rotos = separar_tests([sano, self._roto(), self._roto()])
        self.assertEqual((ids, rotos), ([sano.id()], [self.ROTO]))
        self.assertEqual(sorted(modulos_por_test(ids)), ["HuellasRefactorTests.test_huella_urls"])

    def test_reconoce_la_entrada_real_del_loader(self):
        # Sin archivos rotos: el loader público fabrica la misma entrada para un módulo que no existe
        suite = unittest.TestLoader().loadTestsFromName("modulo_de_tests_que_no_existe")
        ids, rotos = separar_tests(_aplanar(suite))
        self.assertEqual((ids, len(rotos)), ([], 1))
        self.assertRegex(rotos[0], r"^modulo_de_tests_que_no_existe no se pudo importar: ModuleNotFoundError")

    def test_regenerar_con_un_modulo_roto_falla_y_no_escribe_la_huella(self):
        caso = HuellasRefactorTests("test_inventario_tests_no_pierde_ninguno")
        with patch(f"{__name__}.REGENERAR", True), patch(f"{__name__}._guardar") as guardar, \
                patch(f"{__name__}.tests_descubiertos", return_value=(["api.tests.XTests.test_a"], [self.ROTO])):
            with self.assertRaisesRegex(AssertionError, "invitations.tests.test_roto no se pudo importar"):
                caso.test_inventario_tests_no_pierde_ninguno()
        guardar.assert_not_called()

    def test_el_test_propio_falla_con_un_modulo_roto(self):
        caso = HuellasRefactorTests("test_inventario_tests_sin_modulos_rotos")
        with patch(f"{__name__}.tests_descubiertos", return_value=([], [self.ROTO])):
            with self.assertRaisesRegex(AssertionError, "SyntaxError: unterminated string literal"):
                caso.test_inventario_tests_sin_modulos_rotos()


class TestsTapadosTests(SimpleTestCase):
    """La guarda de definiciones tapadas, con código fuente en una cadena (sin archivos duplicados)."""

    def test_clase_definida_dos_veces(self):
        fuente = (
            "class PermisosTests(TestCase):\n"
            "    def test_roles(self): pass\n"
            "\n"
            "class OtraTests(TestCase):\n"
            "    def test_a(self): pass\n"
            "\n"
            "class PermisosTests(TestCase):\n"
            "    def test_otro(self): pass\n"
        )
        self.assertEqual(tests_tapados(fuente, "security/tests.py"), [
            "security/tests.py: la clase PermisosTests está definida dos veces (líneas 1 y 7)"])

    def test_metodo_repetido_en_una_clase(self):
        fuente = (
            "class PermisosTests(TestCase):\n"
            "    def test_roles(self): pass\n"
            "    def setUp(self): pass\n"
            "    async def test_roles(self): pass\n"
            "    def setUp(self): pass\n"  # no es un test: no cuenta
        )
        self.assertEqual(tests_tapados(fuente, "security/tests.py"), [
            "security/tests.py: PermisosTests.test_roles está definido dos veces (líneas 2 y 4)"])

    def test_sin_falsos_positivos(self):
        fuente = (
            "import sys\n"
            "def test_suelta(): pass\n"
            "def test_suelta(): pass\n"            # función de módulo: el loader no la carga
            "class ATests(TestCase):\n"
            "    def test_x(self): pass\n"          # mismo método que en BTests: otra clase
            "    class Meta:\n"
            "        pass\n"
            "    if sys.platform == 'win32':\n"
            "        def test_y(self): pass\n"
            "    else:\n"
            "        def test_y(self): pass\n"      # condicional: solo existe una
            "class BTests(TestCase):\n"
            "    def test_x(self): pass\n"
            "    class Meta:\n"                     # clase anidada con el nombre de otra anidada
            "        pass\n"
            "    def ayuda(self):\n"
            "        class ATests: pass\n"          # clase local con el nombre de una de primer nivel
            "        def test_x(): pass\n"
            "if sys.platform == 'win32':\n"
            "    class CTests(TestCase): pass\n"
            "else:\n"
            "    class CTests(TestCase): pass\n"    # condicional de módulo
            "try:\n"
            "    class DTests(TestCase): pass\n"
            "except ImportError:\n"
            "    class DTests(TestCase): pass\n"
        )
        self.assertEqual(tests_tapados(fuente, "x/tests.py"), [])

    def test_el_test_propio_falla_y_nombra_archivo_clase_y_metodo(self):
        caso = HuellasRefactorTests("test_ningun_test_tapado_en_su_archivo")
        fuente = "class ATests(TestCase):\n    def test_x(self): pass\n    def test_x(self): pass\n"
        with patch(f"{__name__}.tests_descubiertos", return_value=([], [])), \
                patch(f"{__name__}.archivos_de_tests", return_value=[Path(__file__).resolve()]), \
                patch.object(Path, "read_text", return_value=fuente):
            with self.assertRaisesRegex(AssertionError, r"test_huellas\.py: ATests\.test_x está definido dos veces"):
                caso.test_ningun_test_tapado_en_su_archivo()

    def test_recorre_los_archivos_del_loader(self):
        archivos = archivos_de_tests()
        self.assertIn(Path(__file__).resolve(), archivos)
        self.assertEqual([a for a in archivos if "site-packages" in a.parts or not fnmatch(a.name, PATRON_TESTS)], [])
