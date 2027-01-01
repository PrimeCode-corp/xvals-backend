"""
Importación de participantes desde Excel (.xlsx) con el mismo formato que la exportación
(`exportacion_service.COLUMNAS`): DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO,
PASES EXTRA.

Las filas válidas se registran de inmediato (cada una por separado: una fila con error no frena a las
demás). Las que fallan vuelven con sus datos y el error por campo para corregirlas en el panel y
reenviarlas como JSON (`importar_filas`). Las reglas son las del registro manual (`InvitadoSerializer`)
con la configuración del panel (`ConfiguracionPanel`):

- Columnas obligatorias: CORREO y TELEFONO (como en el panel, lo único obligatorio es el contacto; los
  "obligatorios" de Ajustes los pide el formulario público). Un campo inactivo se ignora aunque venga.
- Repetidos: un DNI ya registrado se omite (no se duplica ni se sobrescribe). Si la fila no trae DNI (o el
  DNI está inactivo), se reconoce por nombres + apellido paterno + correo o celular; y un invitado SIN nombre,
  por su correo o celular (aunque la fila traiga nombre).
- PASES EXTRA (`pases_asignados`): columna opcional, entero de 0 a 19; vacía o ausente = 0. No identifica a nadie
  (no cuenta para reconocer repetidos) y al completar datos se ignora.
"""
import unicodedata
from io import BytesIO

from django.db import transaction
from openpyxl import load_workbook

from api.models import ConfiguracionPanel, Invitado, OrigenInvitado, configuracion_panel
from invitations.serializers import InvitadoSerializer
from common.services.utilidades import normalizar_telefono_e164
from invitations.services.exportacion_service import COLUMNAS

MAX_FILAS = 2000
MAX_BYTES = 5 * 1024 * 1024
CAMPOS = ["dni", "nombres", "ap_paterno", "ap_materno", "correo", "telefono", "pases_asignados"]
MENSAJE_PASES = "Los pases extra deben ser un número entero de 0 a 19."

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
    # "PASES" a secas no se acepta: podría ser el total (con el del titular)
    "PASES EXTRA": "pases_asignados",
    "PASES ADICIONALES": "pases_asignados",
}


class ImportacionError(Exception):
    """Archivo que no se puede leer: la view responde 400 con `mensaje`."""

    def __init__(self, mensaje: str):
        super().__init__(mensaje)
        self.mensaje = mensaje


def campos_activos(config: ConfiguracionPanel) -> list:
    """Campos de la importación/exportación que aplican con esta configuración (en el orden de COLUMNAS)."""
    return [c for c in CAMPOS if config.activo(c)]


def _normalizar_encabezado(valor) -> str:
    texto = unicodedata.normalize("NFKD", str(valor or "")).encode("ascii", "ignore").decode()
    return " ".join(texto.upper().replace("_", " ").split())


def _texto_celda(valor, campo: str) -> str:
    """Excel guarda DNI, teléfono y pases como número (a veces 2.0): se recuperan como texto."""
    if valor is None:
        return ""
    if isinstance(valor, float) and valor.is_integer():
        valor = int(valor)
    texto = str(valor).strip()
    if campo == "dni" and isinstance(valor, int) and len(texto) < 8:
        texto = texto.zfill(8)  # 01234567 guardado como número pierde el cero
    return texto


def leer_excel(contenido: bytes, config: ConfiguracionPanel, completar: bool = False) -> list:
    """
    Filas del .xlsx como `[{"fila": n, "dni": ..., ...}]` (n = fila en Excel). Salta las filas vacías.
    Al registrar exige las columnas CORREO y TELEFONO. Para completar datos (`completar`) ninguna: el archivo
    puede traer solo las columnas que identifican (DNI, o NOMBRE + APELLIDO PATERNO + CORREO o TELEFONO, o solo
    CORREO / TELEFONO) y las que se llenan.
    """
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
    # Al registrar, cada invitado necesita correo y celular. Para completar no: el invitado ya existe y se le reconoce
    # también por DNI; una fila que no corresponda a nadie se omite.
    ausentes = [c for c in ("correo", "telefono") if c not in indices]
    if not completar and ausentes:
        libro.close()
        formato = [COLUMNAS[CAMPOS.index(c)] for c in campos_activos(config)]
        raise ImportacionError(
            f"Al archivo le faltan columnas: {' y '.join(c.upper() for c in ausentes)}. Usa el formato de la exportación: "
            f"{', '.join(formato)}."
        )

    resultado = []
    for numero, fila in enumerate(filas, start=2):
        datos = {
            campo: _texto_celda(fila[i] if i < len(fila) else None, campo) for campo, i in indices.items()
        }
        # Solo con pases extra (p. ej. la columna rellenada con 0 hasta abajo) no hay participante: fila vacía
        if not any(v for c, v in datos.items() if c != "pases_asignados"):
            continue
        resultado.append({"fila": numero, **{c: datos.get(c, "") for c in CAMPOS}})
        if len(resultado) > MAX_FILAS:
            libro.close()
            raise ImportacionError(f"El archivo tiene más de {MAX_FILAS} participantes. Divídelo en varios.")
    libro.close()
    if not resultado:
        raise ImportacionError("El archivo no tiene participantes debajo del encabezado.")
    return resultado


def _plano(errores) -> dict:
    """Errores del serializer → `{campo: "mensaje"}` (el primero de cada campo)."""
    plano = {}
    for campo, mensajes in errores.items():
        mensaje = mensajes[0] if isinstance(mensajes, (list, tuple)) and mensajes else mensajes
        plano["general" if campo == "non_field_errors" else campo] = str(mensaje)
    if "pases_asignados" in plano:  # un solo mensaje: texto, decimal, negativo o mayor que 19
        plano["pases_asignados"] = MENSAJE_PASES
    return plano


def _normalizar(valor) -> str:
    return " ".join(str(valor or "").lower().split())


def claves_persona(nombres, ap_paterno, correo, telefono, config: ConfiguracionPanel) -> set:
    """
    Sin DNI, un participante se reconoce por nombres + apellido paterno + un medio de contacto.
    Se da una clave por cada medio que tenga (correo y celular normalizado a E.164, como se guarda): así se le
    encuentra aunque le falte justo el dato que se quiere completar.
    """
    # Sin nombre (lo completa el invitado al confirmar) se le reconoce solo por su contacto
    nombre = (_normalizar(nombres), _normalizar(ap_paterno))
    claves = set()
    if config.activo("correo") and _normalizar(correo):
        claves.add(("correo", *nombre, _normalizar(correo)))
    if config.activo("telefono") and str(telefono or "").strip():
        claves.add(("telefono", *nombre, normalizar_telefono_e164(str(telefono).strip())))
    return claves


def identidad(nombres, ap_paterno, ap_materno, correo, telefono) -> tuple:
    """Lo que hace iguales a dos invitados al crear uno a mano (`identicos`) y al restaurar (`eliminados_service`)."""
    return *(_normalizar(p) for p in (nombres, ap_paterno, ap_materno, correo)), telefono or ""


def identicos(evento, datos: dict) -> list:
    """
    Los ya registrados en el evento con los mismos nombres, apellidos, correo y celular que `datos` (validados por
    `InvitadoSerializer`), para avisar al crear uno a mano. Más estricto que la importación a propósito: en una familia es
    normal compartir correo o celular. Un anonimizado no se parece a nadie.
    """
    campos = ("nombres", "ap_paterno", "ap_materno", "correo", "telefono")
    buscado = identidad(*(datos.get(c) for c in campos))
    mismos = Invitado.objects.filter(evento=evento, correo__iexact=datos["correo"], telefono=datos["telefono"],
                                     anonimizado_en=None)
    return [i for i in mismos.order_by("id") if identidad(*(getattr(i, c) for c in campos)) == buscado]


class _Registrados:
    """Participantes ya registrados en el evento, por DNI y por nombre + contacto (se actualiza al importar)."""

    def __init__(self, evento, config: ConfiguracionPanel):
        self.config = config
        self.por_dni, self.por_persona = {}, {}
        for invitado in Invitado.objects.filter(evento=evento, anonimizado_en=None):
            self.agregar(invitado)

    def agregar(self, invitado):
        if invitado.documento:
            self.por_dni[invitado.documento] = invitado
        for clave in claves_persona(invitado.nombres, invitado.ap_paterno, invitado.correo, invitado.telefono,
                                    self.config):
            self.por_persona[clave] = invitado

    def buscar(self, datos: dict):
        """(invitado, "dni"|"persona") del participante que corresponde a la fila, o (None, None)."""
        if datos["dni"] and datos["dni"] in self.por_dni:
            return self.por_dni[datos["dni"]], "dni"
        for clave in claves_persona(datos["nombres"], datos["ap_paterno"], datos["correo"], datos["telefono"],
                                    self.config):
            invitado = self.por_persona.get(clave)
            # Mismo nombre y contacto pero otro DNI: es otra persona
            if invitado and not (datos["dni"] and invitado.documento and invitado.documento != datos["dni"]):
                return invitado, "persona"
        # Un invitado registrado SIN nombre (lo da al confirmar) coincide con la fila por su correo o celular,
        # aunque la fila traiga nombre. Uno con otro nombre sigue siendo otra persona (su clave lleva el nombre).
        for clave in claves_persona("", "", datos["correo"], datos["telefono"], self.config):
            invitado = self.por_persona.get(clave)
            if invitado and not invitado.nombres.strip() and not (
                    datos["dni"] and invitado.documento and invitado.documento != datos["dni"]):
                return invitado, "persona"
        return None, None


@transaction.atomic
def _completar(pk: int, datos: dict, activos: list, config: ConfiguracionPanel):
    """
    Llena solo los datos vacíos del participante con los de la fila. Devuelve (invitado, campos completados, errores):
    sin campos ni errores si no había nada que completar; `(None, [], None)` si lo eliminaron o anonimizaron desde que se leyó la
    lista (se vuelve a leer, bloqueado: guardar reescribe la fila entera y lo devolvería).
    Los pases extra no entran: 0 es un valor válido, no un vacío.
    """
    invitado = Invitado.objects.select_for_update().filter(pk=pk, anonimizado_en=None).first()
    if invitado is None:
        return None, [], None
    vacios = {}
    for campo in ("nombres", "ap_paterno", "ap_materno", "dni", "correo", "telefono"):
        actual = invitado.documento if campo == "dni" else getattr(invitado, campo)
        if campo in activos and datos[campo] and not str(actual or "").strip():
            vacios[campo] = datos[campo]
    if not vacios:
        return invitado, [], None
    serializer = InvitadoSerializer(invitado, data=vacios, partial=True, context={"config": config})
    if not serializer.is_valid():
        return invitado, [], _plano(serializer.errors)  # solo errores de formato (DNI, correo o celular inválidos)
    serializer.save()
    return invitado, list(vacios), None


def importar_filas(evento, filas: list, completar: bool = False) -> dict:
    """
    Registra cada fila en el evento con las reglas del panel; los repetidos se buscan solo en él. Devuelve el resumen:
    `{total, importados, completados: [{fila, id, campos}], omitidos: [{fila, datos, motivo}],
    errores: [{fila, datos, errores: {campo: msg}}]}`.
    `completar=True`: solo completa. Si el participante ya existe (por DNI, o nombre + correo/celular), se le
    llenan solo los datos vacíos con los de la fila (nunca se sobrescribe lo que ya tiene); una fila que no
    corresponde a nadie se omite ("No se encontró al participante"), no se registra.
    """
    if len(filas) > MAX_FILAS:
        raise ImportacionError(f"Se pueden importar hasta {MAX_FILAS} participantes por vez.")
    config = configuracion_panel(evento.pk)
    activos = campos_activos(config)
    registrados = _Registrados(evento, config)
    vistos = {}  # clave → fila del archivo donde apareció primero
    importados, completados, omitidos, errores = [], [], [], []

    for posicion, fila in enumerate(filas, start=1):
        numero = fila.get("fila") or posicion
        # Los campos inactivos en el panel se ignoran aunque vengan en el archivo
        datos = {c: (str(fila.get(c) or "").strip() if c in activos else "") for c in CAMPOS}
        # El JSON los puede traer como número (0 incluido)
        datos["pases_asignados"] = _texto_celda(fila.get("pases_asignados"), "pases_asignados")
        claves = ({("dni", datos["dni"])} if datos["dni"] else set()) | claves_persona(
            datos["nombres"], datos["ap_paterno"], datos["correo"], datos["telefono"], config)

        repetida = next((vistos[c] for c in claves if c in vistos), None)
        if repetida:
            campo, motivo = ("dni", "DNI repetido") if ("dni", datos["dni"]) in vistos else \
                ("general", "Participante repetido (mismo nombre y correo o celular)")
            errores.append({"fila": numero, "datos": datos,
                            "errores": {campo: f"{motivo} en la fila {repetida} del archivo."}})
            continue

        existente, por = registrados.buscar(datos)
        campos = error = None
        if existente and completar:
            existente, campos, error = _completar(existente.pk, datos, activos, config)
        if existente:
            if completar:
                if error:
                    errores.append({"fila": numero, "datos": datos, "errores": error})
                    continue
                if campos:
                    completados.append({"fila": numero, "id": existente.id, "campos": campos})
                    registrados.agregar(existente)
                else:
                    omitidos.append({"fila": numero, "datos": datos,
                                     "motivo": "Ya está registrado y no le falta ningún dato del archivo."})
            else:
                omitidos.append({"fila": numero, "datos": datos, "motivo":
                                 "Ya hay un participante con este DNI." if por == "dni"
                                 else "Ya hay un participante con este nombre y correo o celular."})
            vistos.update({c: numero for c in claves})
            continue
        if completar:
            # Solo completa: una fila que no es de nadie no se registra (podría ser alguien con el correo
            # cambiado en el archivo). Los nuevos se suben con la importación normal.
            omitidos.append({"fila": numero, "datos": datos, "motivo":
                             "No se encontró al participante (por DNI, o nombre y correo o celular)."})
            continue

        envio = {c: v for c, v in datos.items() if c in activos}
        envio["pases_asignados"] = datos["pases_asignados"] or "0"
        serializer = InvitadoSerializer(data=envio, context={"config": config})
        if not serializer.is_valid():
            errores.append({"fila": numero, "datos": datos,
                            "errores": _plano(serializer.errors)})
            continue
        with transaction.atomic():
            invitado = serializer.save(evento=evento, origen=OrigenInvitado.IMPORTACION)
        vistos.update({c: numero for c in claves})
        registrados.agregar(invitado)
        importados.append(invitado.id)

    return {
        "total": len(filas),
        "importados": len(importados),
        "ids_importados": importados,
        "completados": completados,
        "omitidos": omitidos,
        "errores": errores,
    }
