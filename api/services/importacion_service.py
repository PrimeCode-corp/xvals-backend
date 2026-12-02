"""
Importación de participantes desde Excel (.xlsx) con el mismo formato que la exportación
(`exportacion_service.COLUMNAS`): DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO.

Las filas válidas se registran de inmediato (cada una por separado: una fila con error no frena a las
demás). Las que fallan vuelven con sus datos y el error por campo para corregirlas en el panel y
reenviarlas como JSON (`importar_filas`). Las reglas son las del registro manual (`InvitadoSerializer`)
con la configuración del panel (`ConfiguracionPanel`):

- NOMBRE y APELLIDO PATERNO siempre son columnas obligatorias; DNI, APELLIDO MATERNO, CORREO y TELEFONO
  lo son solo si el panel marca ese campo como obligatorio. Un campo inactivo se ignora aunque venga.
- Repetidos: un DNI ya registrado se omite (no se duplica ni se sobrescribe). Si la fila no trae DNI (o el
  DNI está inactivo), se reconoce por nombres + apellido paterno + correo (o celular si no hay correo).
"""
import unicodedata
from io import BytesIO

from django.db import transaction
from openpyxl import load_workbook

from api.models import ConfiguracionPanel, Evento, Invitado, OrigenInvitado
from api.serializers import CAMPOS_CONFIGURABLES, InvitadoSerializer, obligatorios_segun
from api.services.waba_service import normalizar_telefono_e164
from api.services.exportacion_service import COLUMNAS

MAX_FILAS = 2000
MAX_BYTES = 5 * 1024 * 1024
CAMPOS = ["dni", "nombres", "ap_paterno", "ap_materno", "correo", "telefono"]
CAMPOS_FIJOS = ("nombres", "ap_paterno")  # siempre se piden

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


def campos_activos(config: ConfiguracionPanel) -> list:
    """Campos de la importación/exportación que aplican con esta configuración (en el orden de COLUMNAS)."""
    return [c for c in CAMPOS if c in CAMPOS_FIJOS or config.activo(c)]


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


def leer_excel(contenido: bytes, config: ConfiguracionPanel = None) -> list:
    """
    Filas del .xlsx como `[{"fila": n, "dni": ..., ...}]` (n = fila en Excel). Salta las filas vacías.
    Exige las columnas de los campos obligatorios según el panel.
    """
    config = config or ConfiguracionPanel.actual()
    requeridas = set(CAMPOS_FIJOS) | {c for c in CAMPOS_CONFIGURABLES if config.obligatorio(c)}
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
    if faltan:
        libro.close()
        formato = [COLUMNAS[CAMPOS.index(c)] for c in campos_activos(config)]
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


def _errores_fila(errores, datos: dict, config: ConfiguracionPanel) -> dict:
    """
    Errores del serializer → `{campo: "mensaje"}` (uno por campo). DRF no revisa los obligatorios si
    otro campo ya falló, así que se agregan aquí para mostrar todo lo que hay que corregir de una vez.
    """
    plano = {}
    for campo, mensajes in errores.items():
        mensaje = mensajes[0] if isinstance(mensajes, (list, tuple)) and mensajes else mensajes
        plano["general" if campo == "non_field_errors" else campo] = str(mensaje)
    for campo, mensaje in obligatorios_segun(config).items():
        clave = "dni" if campo == "documento" else campo
        if not datos.get(clave):
            plano.setdefault(clave, mensaje)
    return plano


def _clave_persona(nombres, ap_paterno, correo, telefono) -> tuple:
    """
    Sin DNI, un participante se reconoce por nombres + apellido paterno + su contacto: el correo o,
    si no tiene, el celular (normalizado a E.164, como se guarda).
    """
    contacto = correo or (normalizar_telefono_e164(telefono) if telefono else "")
    return tuple(" ".join(str(v or "").lower().split()) for v in (nombres, ap_paterno, contacto))


def importar_filas(filas: list, config: ConfiguracionPanel = None) -> dict:
    """
    Registra cada fila con las reglas del panel. Devuelve el resumen:
    `{total, importados, omitidos: [{fila, datos, motivo}], errores: [{fila, datos, errores: {campo: msg}}]}`.
    """
    if len(filas) > MAX_FILAS:
        raise ImportacionError(f"Se pueden importar hasta {MAX_FILAS} participantes por vez.")
    config = config or ConfiguracionPanel.actual()
    activos = campos_activos(config)
    evento = evento_por_defecto()

    def clave_persona(nombres, ap_paterno, correo, telefono):
        clave = _clave_persona(nombres, ap_paterno,
                               correo if config.activo("correo") else "",
                               telefono if config.activo("telefono") else "")
        return clave if all(clave) else None

    dnis = set(Invitado.objects.exclude(documento="").values_list("documento", flat=True))
    personas = {clave_persona(*v) for v in Invitado.objects.values_list("nombres", "ap_paterno", "correo", "telefono")}
    vistos = {}
    importados, omitidos, errores = [], [], []

    for posicion, fila in enumerate(filas, start=1):
        numero = fila.get("fila") or posicion
        # Los campos inactivos en el panel se ignoran aunque vengan en el archivo
        datos = {c: (str(fila.get(c) or "").strip() if c in activos else "") for c in CAMPOS}
        if datos["dni"]:
            clave, registrados = ("dni", datos["dni"]), dnis
            campo_error, repetido = "dni", "DNI repetido"
            ya_registrado = "Ya hay un participante con este DNI."
        else:
            persona = clave_persona(datos["nombres"], datos["ap_paterno"], datos["correo"], datos["telefono"])
            clave, registrados = (("persona", persona) if persona else None), personas
            campo_error, repetido = "general", "Participante repetido (mismo nombre y correo o celular)"
            ya_registrado = "Ya hay un participante con este nombre y correo o celular."

        if clave and clave in vistos:
            errores.append({"fila": numero, "datos": datos,
                            "errores": {campo_error: f"{repetido} en la fila {vistos[clave]} del archivo."}})
            continue
        if clave and clave[1] in registrados:
            omitidos.append({"fila": numero, "datos": datos, "motivo": ya_registrado})
            continue

        envio = {c: v for c, v in datos.items() if c in activos}
        serializer = InvitadoSerializer(data=envio, context={"config": config})
        if not serializer.is_valid():
            errores.append({"fila": numero, "datos": datos,
                            "errores": _errores_fila(serializer.errors, datos, config)})
            continue
        with transaction.atomic():
            invitado = serializer.save(evento=evento, origen=OrigenInvitado.IMPORTACION)
        if clave:
            vistos[clave] = numero
        if invitado.documento:
            dnis.add(invitado.documento)
        persona = clave_persona(invitado.nombres, invitado.ap_paterno, invitado.correo, invitado.telefono)
        if persona:
            personas.add(persona)
        importados.append(invitado.id)

    return {
        "total": len(filas),
        "importados": len(importados),
        "ids_importados": importados,
        "omitidos": omitidos,
        "errores": errores,
    }
