"""
Importación de participantes desde Excel (.xlsx) con el mismo formato que la exportación
(`exportacion_service.COLUMNAS`): DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO.

Las filas válidas se registran de inmediato (cada una por separado: una fila con error no frena a las
demás). Las que fallan vuelven con sus datos y el error por campo para corregirlas en el panel y
reenviarlas como JSON (`importar_filas`). Las reglas son las del registro manual (`InvitadoSerializer`)
con la configuración del panel (`ConfiguracionPanel`):

- Columnas obligatorias: las de lo que el anfitrión debe dar al registrar (registro interno: NOMBRE y los campos
  obligatorios; con `modo_formulario`, solo CORREO o TELEFONO). Un campo inactivo se ignora aunque venga.
- Repetidos: un DNI ya registrado se omite (no se duplica ni se sobrescribe). Si la fila no trae DNI (o el
  DNI está inactivo), se reconoce por nombres + apellido paterno + correo o celular.
"""
import unicodedata
from io import BytesIO

from django.db import transaction
from openpyxl import load_workbook

from api.models import ConfiguracionPanel, Evento, Invitado, OrigenInvitado
from api.serializers import CAMPOS_CONFIGURABLES, MENSAJE_CONTACTO, InvitadoSerializer, obligatorios_segun
from api.services.waba_service import normalizar_telefono_e164
from api.services.exportacion_service import COLUMNAS

MAX_FILAS = 2000
MAX_BYTES = 5 * 1024 * 1024
CAMPOS = ["dni", "nombres", "ap_paterno", "ap_materno", "correo", "telefono"]
CAMPOS_FIJOS = ("nombres",)  # siempre se pide; el resto según el panel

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


def leer_excel(contenido: bytes, config: ConfiguracionPanel = None, completar: bool = False) -> list:
    """
    Filas del .xlsx como `[{"fila": n, "dni": ..., ...}]` (n = fila en Excel). Salta las filas vacías.
    Al registrar exige las columnas de lo que el anfitrión debe dar y CORREO o TELEFONO. Para completar datos
    (`completar`) solo exige NOMBRE en registro interno y ninguna en registro externo: el archivo puede traer
    solo las columnas que identifican (DNI, o NOMBRE + APELLIDO PATERNO + CORREO o TELEFONO) y las que se llenan.
    """
    config = config or ConfiguracionPanel.actual()
    # Columnas de lo que el anfitrión debe dar (`requerido_al_registrar`; ninguna con modo_formulario, donde
    # basta CORREO o TELEFONO). Para completar datos basta con identificar a la persona.
    requeridas = set() if config.modo_formulario else set(CAMPOS_FIJOS)
    if not completar:
        requeridas |= {c for c in CAMPOS_CONFIGURABLES if config.requerido_al_registrar(c)}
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
    # Al registrar, cada invitado necesita correo o celular. Para completar no: el invitado ya existe (ya tiene
    # uno) y se le reconoce también por DNI; una fila que no corresponda a nadie se omite.
    if not completar and config.contacto_por_invitado and not {"correo", "telefono"} & indices.keys():
        faltan.append("CORREO o TELEFONO")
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


def _plano(errores) -> dict:
    """Errores del serializer → `{campo: "mensaje"}` (el primero de cada campo)."""
    plano = {}
    for campo, mensajes in errores.items():
        mensaje = mensajes[0] if isinstance(mensajes, (list, tuple)) and mensajes else mensajes
        plano["general" if campo == "non_field_errors" else campo] = str(mensaje)
    return plano


def _errores_fila(errores, datos: dict, config: ConfiguracionPanel) -> dict:
    """
    Errores del serializer → `{campo: "mensaje"}` (uno por campo). DRF no revisa los obligatorios si
    otro campo ya falló, así que se agregan aquí para mostrar todo lo que hay que corregir de una vez.
    """
    plano = _plano(errores)
    for campo, mensaje in obligatorios_segun(config).items():
        clave = "dni" if campo == "documento" else campo
        if not datos.get(clave):
            plano.setdefault(clave, mensaje)
    if config.contacto_por_invitado and not (datos.get("correo") or datos.get("telefono")):
        for campo in ("correo", "telefono"):
            plano.setdefault(campo, MENSAJE_CONTACTO)
    return plano


def _normalizar(valor) -> str:
    return " ".join(str(valor or "").lower().split())


def claves_persona(nombres, ap_paterno, correo, telefono, config: ConfiguracionPanel) -> set:
    """
    Sin DNI, un participante se reconoce por nombres + apellido paterno + un medio de contacto.
    Se da una clave por cada medio que tenga (correo y celular normalizado a E.164, como se guarda): así se le
    encuentra aunque le falte justo el dato que se quiere completar.
    """
    # Sin nombre (registro externo: lo completa el invitado) se le reconoce solo por su contacto
    nombre = (_normalizar(nombres), _normalizar(ap_paterno))
    if not nombre[0] and not config.modo_formulario:
        return set()
    claves = set()
    if config.activo("correo") and _normalizar(correo):
        claves.add(("correo", *nombre, _normalizar(correo)))
    if config.activo("telefono") and str(telefono or "").strip():
        claves.add(("telefono", *nombre, normalizar_telefono_e164(str(telefono).strip())))
    return claves


class _Registrados:
    """Participantes ya registrados, por DNI y por nombre + contacto (se actualiza al importar)."""

    def __init__(self, config: ConfiguracionPanel):
        self.config = config
        self.por_dni, self.por_persona = {}, {}
        for invitado in Invitado.objects.all():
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
        return None, None


def _completar(invitado, datos: dict, activos: list, config: ConfiguracionPanel):
    """
    Llena solo los datos vacíos del participante con los de la fila. Devuelve (campos completados, errores):
    `([], None)` si no había nada que completar.
    """
    vacios = {}
    for campo in ("nombres", "ap_paterno", "ap_materno", "dni", "correo", "telefono"):
        actual = invitado.documento if campo == "dni" else getattr(invitado, campo)
        if campo in activos and datos[campo] and not str(actual or "").strip():
            vacios[campo] = datos[campo]
    if not vacios:
        return [], None
    serializer = InvitadoSerializer(invitado, data=vacios, partial=True, context={"config": config})
    if not serializer.is_valid():
        return [], _plano(serializer.errors)  # solo errores de formato (DNI, correo o celular inválidos)
    with transaction.atomic():
        serializer.save()
    return list(vacios), None


def importar_filas(filas: list, config: ConfiguracionPanel = None, completar: bool = False) -> dict:
    """
    Registra cada fila con las reglas del panel. Devuelve el resumen:
    `{total, importados, completados: [{fila, id, campos}], omitidos: [{fila, datos, motivo}],
    errores: [{fila, datos, errores: {campo: msg}}]}`.
    `completar=True`: solo completa. Si el participante ya existe (por DNI, o nombre + correo/celular), se le
    llenan solo los datos vacíos con los de la fila (nunca se sobrescribe lo que ya tiene); una fila que no
    corresponde a nadie se omite ("No se encontró al participante"), no se registra.
    """
    if len(filas) > MAX_FILAS:
        raise ImportacionError(f"Se pueden importar hasta {MAX_FILAS} participantes por vez.")
    config = config or ConfiguracionPanel.actual()
    activos = campos_activos(config)
    evento = evento_por_defecto()
    registrados = _Registrados(config)
    vistos = {}  # clave → fila del archivo donde apareció primero
    importados, completados, omitidos, errores = [], [], [], []

    for posicion, fila in enumerate(filas, start=1):
        numero = fila.get("fila") or posicion
        # Los campos inactivos en el panel se ignoran aunque vengan en el archivo
        datos = {c: (str(fila.get(c) or "").strip() if c in activos else "") for c in CAMPOS}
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
        if existente:
            if completar:
                campos, error = _completar(existente, datos, activos, config)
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
        serializer = InvitadoSerializer(data=envio, context={"config": config})
        if not serializer.is_valid():
            errores.append({"fila": numero, "datos": datos,
                            "errores": _errores_fila(serializer.errors, datos, config)})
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
