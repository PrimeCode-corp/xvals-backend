"""
Importación de participantes desde Excel (.xlsx) con el mismo formato que la exportación
(`exportacion_service.COLUMNAS`): DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO.

Las filas válidas se registran de inmediato (cada una por separado: una fila con error no frena a las
demás). Las que fallan vuelven con sus datos y el error por campo para corregirlas en el panel y
reenviarlas como JSON (`importar_filas`). Las reglas son las del registro manual (`InvitadoSerializer`);
el apellido materno es opcional. Un DNI que ya está registrado se omite (no se duplica ni se sobrescribe).
"""
import unicodedata
from io import BytesIO

from django.db import transaction
from openpyxl import load_workbook

from api.models import Evento, Invitado, OrigenInvitado
from api.serializers import CAMPOS_OBLIGATORIOS, InvitadoSerializer
from api.services.exportacion_service import COLUMNAS

MAX_FILAS = 2000
MAX_BYTES = 5 * 1024 * 1024
CAMPOS = ["dni", "nombres", "ap_paterno", "ap_materno", "correo", "telefono"]

# Encabezado (sin tildes ni espacios extra, en mayúsculas) → campo
ENCABEZADOS = {
    "DNI": "dni",
    "DOCUMENTO": "dni",
    "NOMBRE": "nombres",
    "NOMBRES": "nombres",
    "APELLIDO PATERNO": "ap_paterno",
    "APELLIDO MATERNO": "ap_materno",
    "CORREO": "correo",
    "CORREO ELECTRONICO": "correo",
    "EMAIL": "correo",
    "TELEFONO": "telefono",
    "CELULAR": "telefono",
}
# Columnas que deben estar en el archivo (el apellido materno puede faltar)
COLUMNAS_REQUERIDAS = {"dni", "nombres", "ap_paterno", "correo", "telefono"}


class ImportacionError(Exception):
    """Archivo que no se puede leer: la view responde 400 con `mensaje`."""

    def __init__(self, mensaje: str):
        super().__init__(mensaje)
        self.mensaje = mensaje


def evento_por_defecto() -> Evento:
    """Evento al que se asignan los invitados nuevos (se crea si aún no hay ninguno)."""
    evento = Evento.objects.first()
    if not evento:
        evento = Evento.objects.create(slug="xv-amanda", nombre_quinceanera="Amanda", lugar_nombre="Local Principal")
    return evento


def _normalizar_encabezado(valor) -> str:
    texto = unicodedata.normalize("NFKD", str(valor or "")).encode("ascii", "ignore").decode()
    return " ".join(texto.upper().replace("_", " ").split())


def _texto_celda(valor, campo: str) -> str:
    """Excel guarda DNI y teléfono como número si no tienen formato de texto: se recuperan como texto."""
    if valor is None:
        return ""
    if isinstance(valor, float) and valor.is_integer():
        valor = int(valor)
    texto = str(valor).strip()
    if campo == "dni" and isinstance(valor, int) and len(texto) < 8:
        texto = texto.zfill(8)  # 01234567 guardado como número pierde el cero
    return texto


def leer_excel(contenido: bytes) -> list:
    """Filas del .xlsx como `[{"fila": n, "dni": ..., ...}]` (n = fila en Excel). Salta las filas vacías."""
    if len(contenido) > MAX_BYTES:
        raise ImportacionError("El archivo pesa más de 5 MB.")
    try:
        libro = load_workbook(BytesIO(contenido), read_only=True, data_only=True)
    except Exception:  # zip dañado, otro formato, etc.
        raise ImportacionError("No se pudo leer el archivo. Sube un Excel .xlsx como el que se exporta.")
    hoja = libro.active
    filas = hoja.iter_rows(values_only=True)
    encabezado = next(filas, None) or ()
    indices = {}
    for indice, valor in enumerate(encabezado):
        campo = ENCABEZADOS.get(_normalizar_encabezado(valor))
        if campo and campo not in indices:
            indices[campo] = indice
    faltan = [COLUMNAS[CAMPOS.index(c)] for c in CAMPOS if c in COLUMNAS_REQUERIDAS and c not in indices]
    if faltan:
        libro.close()
        raise ImportacionError(
            f"Al archivo le faltan columnas: {', '.join(faltan)}. Usa el formato de la exportación: "
            f"{', '.join(COLUMNAS)}."
        )

    resultado = []
    for numero, fila in enumerate(filas, start=2):
        datos = {
            campo: _texto_celda(fila[i] if i < len(fila) else None, campo) for campo, i in indices.items()
        }
        if not any(datos.values()):
            continue
        resultado.append({"fila": numero, **{c: datos.get(c, "") for c in CAMPOS}})
        if len(resultado) > MAX_FILAS:
            libro.close()
            raise ImportacionError(f"El archivo tiene más de {MAX_FILAS} participantes. Divídelo en varios.")
    libro.close()
    if not resultado:
        raise ImportacionError("El archivo no tiene participantes debajo del encabezado.")
    return resultado


def _errores_fila(errores, datos: dict) -> dict:
    """
    Errores del serializer → `{campo: "mensaje"}` (uno por campo). DRF no revisa los obligatorios si
    otro campo ya falló, así que se agregan aquí para mostrar todo lo que hay que corregir de una vez.
    """
    plano = {}
    for campo, mensajes in errores.items():
        mensaje = mensajes[0] if isinstance(mensajes, (list, tuple)) and mensajes else mensajes
        plano["general" if campo == "non_field_errors" else campo] = str(mensaje)
    for campo, mensaje in CAMPOS_OBLIGATORIOS.items():
        clave = "dni" if campo == "documento" else campo
        if not datos.get(clave):
            plano.setdefault(clave, mensaje)
    return plano


def importar_filas(filas: list) -> dict:
    """
    Registra cada fila con las reglas del panel. Devuelve el resumen:
    `{total, importados, omitidos: [{fila, datos, motivo}], errores: [{fila, datos, errores: {campo: msg}}]}`.
    """
    if len(filas) > MAX_FILAS:
        raise ImportacionError(f"Se pueden importar hasta {MAX_FILAS} participantes por vez.")
    evento = evento_por_defecto()
    existentes = set(Invitado.objects.exclude(documento="").values_list("documento", flat=True))
    vistos = {}
    importados, omitidos, errores = [], [], []

    for posicion, fila in enumerate(filas, start=1):
        numero = fila.get("fila") or posicion
        datos = {c: str(fila.get(c) or "").strip() for c in CAMPOS}
        dni = datos["dni"]

        if dni and dni in vistos:
            errores.append({"fila": numero, "datos": datos,
                            "errores": {"dni": f"DNI repetido en la fila {vistos[dni]} del archivo."}})
            continue
        if dni and dni in existentes:
            omitidos.append({"fila": numero, "datos": datos, "motivo": "Ya hay un participante con este DNI."})
            continue

        serializer = InvitadoSerializer(data=datos)
        if not serializer.is_valid():
            errores.append({"fila": numero, "datos": datos, "errores": _errores_fila(serializer.errors, datos)})
            continue
        with transaction.atomic():
            invitado = serializer.save(evento=evento, origen=OrigenInvitado.IMPORTACION)
        if dni:
            vistos[dni] = numero
            existentes.add(invitado.documento)
        importados.append(invitado.id)

    return {
        "total": len(filas),
        "importados": len(importados),
        "ids_importados": importados,
        "omitidos": omitidos,
        "errores": errores,
    }
