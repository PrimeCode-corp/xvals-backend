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

from api.models import Evento, Invitado, OrigenInvitado, dni_solicitado
from api.serializers import CAMPOS_CONTACTO, CAMPOS_OBLIGATORIOS, MENSAJE_CONTACTO, InvitadoSerializer
from api.services.waba_service import normalizar_telefono_e164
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
# Columnas que deben estar en el archivo (el apellido materno puede faltar; de CORREO y TELEFONO basta una)
COLUMNAS_REQUERIDAS = {"dni", "nombres", "ap_paterno"}
COLUMNAS_CONTACTO = {"correo", "telefono"}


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


def leer_excel(contenido: bytes, solicitar_dni: bool = True) -> list:
    """
    Filas del .xlsx como `[{"fila": n, "dni": ..., ...}]` (n = fila en Excel). Salta las filas vacías.
    Con el DNI desactivado en el panel la columna DNI no es obligatoria.
    """
    requeridas = COLUMNAS_REQUERIDAS if solicitar_dni else COLUMNAS_REQUERIDAS - {"dni"}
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
    faltan = [COLUMNAS[CAMPOS.index(c)] for c in CAMPOS if c in requeridas and c not in indices]
    if not COLUMNAS_CONTACTO & indices.keys():
        faltan.append("CORREO o TELEFONO")
    if faltan:
        libro.close()
        formato = COLUMNAS if solicitar_dni else COLUMNAS[1:]
        raise ImportacionError(
            f"Al archivo le faltan columnas: {', '.join(faltan)}. Usa el formato de la exportación: "
            f"{', '.join(formato)}."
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


def _errores_fila(errores, datos: dict, solicitar_dni: bool = True) -> dict:
    """
    Errores del serializer → `{campo: "mensaje"}` (uno por campo). DRF no revisa los obligatorios si
    otro campo ya falló, así que se agregan aquí para mostrar todo lo que hay que corregir de una vez.
    """
    plano = {}
    for campo, mensajes in errores.items():
        mensaje = mensajes[0] if isinstance(mensajes, (list, tuple)) and mensajes else mensajes
        plano["general" if campo == "non_field_errors" else campo] = str(mensaje)
    for campo, mensaje in CAMPOS_OBLIGATORIOS.items():
        if campo == "documento" and not solicitar_dni:
            continue
        clave = "dni" if campo == "documento" else campo
        if not datos.get(clave):
            plano.setdefault(clave, mensaje)
    if not any(datos.get(c) for c in CAMPOS_CONTACTO):
        for campo in CAMPOS_CONTACTO:
            plano.setdefault(campo, MENSAJE_CONTACTO)
    return plano


def _clave_persona(nombres, ap_paterno, correo, telefono) -> tuple:
    """
    Sin DNI, un participante se reconoce por nombres + apellido paterno + su contacto: el correo o,
    si no tiene, el celular (normalizado a E.164, como se guarda).
    """
    contacto = correo or (normalizar_telefono_e164(telefono) if telefono else "")
    return tuple(" ".join(str(v or "").lower().split()) for v in (nombres, ap_paterno, contacto))


def importar_filas(filas: list, solicitar_dni: bool = None) -> dict:
    """
    Registra cada fila con las reglas del panel. Devuelve el resumen:
    `{total, importados, omitidos: [{fila, datos, motivo}], errores: [{fila, datos, errores: {campo: msg}}]}`.
    Con el DNI activo, un DNI ya registrado se omite. Con el DNI desactivado en el panel, el DNI de la fila
    se ignora y se omite quien ya esté registrado con los mismos nombres, apellido paterno y correo.
    """
    if len(filas) > MAX_FILAS:
        raise ImportacionError(f"Se pueden importar hasta {MAX_FILAS} participantes por vez.")
    if solicitar_dni is None:
        solicitar_dni = dni_solicitado()
    evento = evento_por_defecto()
    if solicitar_dni:
        existentes = set(Invitado.objects.exclude(documento="").values_list("documento", flat=True))
    else:
        existentes = {
            _clave_persona(*v) for v in Invitado.objects.values_list("nombres", "ap_paterno", "correo", "telefono")
        }
    vistos = {}
    importados, omitidos, errores = [], [], []

    for posicion, fila in enumerate(filas, start=1):
        numero = fila.get("fila") or posicion
        datos = {c: str(fila.get(c) or "").strip() for c in CAMPOS}
        if solicitar_dni:
            clave = datos["dni"]
            repetido, ya_registrado = "DNI repetido", "Ya hay un participante con este DNI."
            campo_error = "dni"
        else:
            datos["dni"] = ""
            clave = _clave_persona(datos["nombres"], datos["ap_paterno"], datos["correo"], datos["telefono"])
            clave = clave if all(clave) else None
            repetido = "Participante repetido (mismo nombre y correo o celular)"
            ya_registrado = "Ya hay un participante con este nombre y correo o celular."
            campo_error = "general"

        if clave and clave in vistos:
            errores.append({"fila": numero, "datos": datos,
                            "errores": {campo_error: f"{repetido} en la fila {vistos[clave]} del archivo."}})
            continue
        if clave and clave in existentes:
            omitidos.append({"fila": numero, "datos": datos, "motivo": ya_registrado})
            continue

        serializer = InvitadoSerializer(data=datos, context={"solicitar_dni": solicitar_dni})
        if not serializer.is_valid():
            errores.append({"fila": numero, "datos": datos,
                            "errores": _errores_fila(serializer.errors, datos, solicitar_dni)})
            continue
        with transaction.atomic():
            invitado = serializer.save(evento=evento, origen=OrigenInvitado.IMPORTACION)
        if clave:
            vistos[clave] = numero
            existentes.add(clave)
        importados.append(invitado.id)

    return {
        "total": len(filas),
        "importados": len(importados),
        "ids_importados": importados,
        "omitidos": omitidos,
        "errores": errores,
    }
