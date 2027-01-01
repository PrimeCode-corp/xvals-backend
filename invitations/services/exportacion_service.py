"""
Exportación de participantes a Excel (.xlsx) para el panel.
Columnas: DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO, PASES EXTRA. El superadmin
(Prime Code) recibe además, a continuación, las informativas (`CATALOGO`): la importación las ignora, así que el
archivo completo también se puede volver a subir. Quien exporta puede elegir solo algunas de las suyas
(`elegir_columnas`). Si entre ellas está PASES EXTRA, el libro trae una segunda hoja, "Balance" (`_hoja_balance`).
"""
from collections.abc import Callable
from datetime import date, datetime
from io import BytesIO
from typing import NamedTuple

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from api.models import Canal, ConfiguracionPanel, EstadoInvitado, Rol
from invitations.services.enlaces import enlace_invitacion

CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# Estado por el que se puede filtrar → cómo se nombra en el archivo
ARCHIVO_POR_ESTADO = {
    EstadoInvitado.PENDIENTE: "pendientes",
    EstadoInvitado.CONFIRMADO: "confirmados",
    EstadoInvitado.RECHAZADO: "no_asistiran",
    EstadoInvitado.CANCELADO: "cancelados",
}
# Hoja "Balance": cada estado como lo rotula el panel, en el orden en que sale. Los cancelados no suman en el total
ETIQUETAS_BALANCE = {
    EstadoInvitado.CONFIRMADO: "Confirmados",
    EstadoInvitado.PENDIENTE: "Pendientes",
    EstadoInvitado.RECHAZADO: "No asistirán",
    EstadoInvitado.CANCELADO: "Cancelados",
}
ENCABEZADO_BALANCE = ["ESTADO", "INVITADOS", "PASES EXTRA", "PASES TOTALES"]
ROLES_INFORMATIVAS = (Rol.SUPERADMIN,)  # quién puede exportar las columnas informativas (única definición)
NOMBRES_CAMPO = {"nombres": "Nombres", "ap_paterno": "Apellido paterno", "ap_materno": "Apellido materno",
                 "dni": "DNI", "correo": "Correo", "telefono": "Celular"}


class ExportacionError(Exception):
    """Pedido de exportación que no se puede atender: la view responde 400 con `data`."""

    def __init__(self, data: dict):
        super().__init__(data["error"])
        self.data = data


class ColumnasInvalidas(ExportacionError):
    def __init__(self, detalles: list):
        super().__init__({
            "error": "No se pudo exportar con las columnas elegidas. Vuelve a elegirlas e inténtalo de nuevo.",
            "motivo": "columnas_invalidas",
            "errores": {"columnas": detalles},
        })


class EstadoInvalido(ExportacionError):
    def __init__(self, detalle: str):
        super().__init__({
            "error": "No se pudo exportar: el estado elegido no es válido.",
            "motivo": "estado_invalido",
            "errores": {"estado": [detalle]},
        })


def _si_no(valor) -> str:
    return "Sí" if valor else "No"


def _referencia(invitado) -> str:
    """La completa, `KX7M-4F2K` (`ConReferencia`): fuera del panel no se sabe de qué quinceaños es. Vacía si falta una."""
    partes = (invitado.evento.referencia if invitado.evento else None, invitado.referencia)
    return "-".join(partes) if all(partes) else ""


def _tutor(invitado, campo: str):
    return getattr(invitado.tutor_o_none, campo, None)


def _verificado_por(invitado) -> str:
    respuesta = invitado.respuesta_vigente
    return respuesta.get_verificado_por_display() if respuesta else ""


def _registrado_por(invitado) -> str:
    """Usuario del panel que lo inscribió (vacío si respondió el propio invitado)."""
    usuario = invitado.respuesta_vigente.registrado_por if invitado.respuesta_vigente else None
    return (usuario.get_full_name() or usuario.username) if usuario else ""


def _ultimo_envio(invitado, canal: str):
    """Último envío por ese canal (usa el prefetch de `con_datos_informativos`), o None."""
    return max((e for e in invitado.envios.all() if e.canal == canal), key=lambda e: (e.creado_en, e.id), default=None)


def _estado_envio(invitado, canal: str) -> str:
    envio = _ultimo_envio(invitado, canal)
    return envio.get_estado_display() if envio else ""


def _fecha_envio(invitado, canal: str):
    envio = _ultimo_envio(invitado, canal)
    return envio.enviado_en if envio else None


def _acompanantes(invitado) -> str:
    return ", ".join(p.nombre_completo for p in invitado.pases.all() if not p.es_titular and p.nombre_completo)


def _ingreso(invitado):
    return next((p.ingreso_en for p in invitado.pases.all() if p.es_titular), None)


class Columna(NamedTuple):
    """Una columna del Excel. `clave` es el identificador público (API): no se renombra."""
    clave: str
    titulo: str  # encabezado en el Excel
    etiqueta: str  # texto del check en el panel
    grupo: str  # sección del panel donde va el check
    valor: Callable  # valor(invitado, config)
    preseleccionada: bool = False  # check marcado al abrir el diálogo
    informativa: bool = True  # False: las del formato de importación
    texto: bool = False  # formato texto en Excel: no pierde ceros ni el '+'
    activa: Callable = lambda c: True  # activa(config): las de campos inactivos en Ajustes no salen


DATOS, RESPUESTA = "Datos del participante", "Respuesta"
TUTOR, ENVIOS, OTROS = "Tutor y consentimiento", "Envíos", "Otros"


def _importable(clave, titulo, etiqueta, valor, texto=False) -> Columna:
    """Columna del formato de importación: `clave` es su campo en `importacion_service.CAMPOS` (mismo orden)."""
    return Columna(clave, titulo, etiqueta, DATOS, valor, preseleccionada=True, informativa=False, texto=texto,
                   activa=lambda c: c.activo(clave))


# En el orden en que salen. Ningún título informativo puede coincidir con un encabezado de la importación
# (`importacion_service.ENCABEZADOS`)
CATALOGO = (
    _importable("dni", "DNI", "DNI", lambda i, c: i.documento or "", texto=True),
    _importable("nombres", "NOMBRE", "Nombres", lambda i, c: i.nombres or ""),
    _importable("ap_paterno", "APELLIDO PATERNO", "Apellido paterno", lambda i, c: i.ap_paterno or ""),
    _importable("ap_materno", "APELLIDO MATERNO", "Apellido materno", lambda i, c: i.ap_materno or ""),
    _importable("correo", "CORREO", "Correo", lambda i, c: i.correo or ""),
    _importable("telefono", "TELEFONO", "Celular", lambda i, c: i.telefono or "", texto=True),
    _importable("pases_asignados", "PASES EXTRA", "Pases extra", lambda i, c: i.pases_asignados or 0),
    Columna("tipo_documento", "TIPO DE DOCUMENTO", "Tipo de documento", DATOS,
            lambda i, c: i.get_tipo_doc_display() if i.documento else "", activa=lambda c: c.activo("dni")),
    # La que se dicta en soporte; al importar se ignora: cada alta genera la suya
    Columna("referencia", "REFERENCIA", "Referencia", DATOS, lambda i, c: _referencia(i)),
    # Número de la mesa donde se sienta (vacío sin mesa). No es del formato de importación
    Columna("mesa", "MESA", "Mesa", DATOS, lambda i, c: i.mesa.numero if i.mesa_id else None, preseleccionada=True),
    Columna("estado", "ESTADO", "Estado", RESPUESTA, lambda i, c: i.get_estado_display(), preseleccionada=True),
    Columna("pases_totales", "PASES TOTALES", "Pases totales", RESPUESTA, lambda i, c: i.pases_totales),
    Columna("pases_confirmados", "PASES CONFIRMADOS", "Pases confirmados", RESPUESTA,
            lambda i, c: i.pases_confirmados),
    Columna("acompanantes", "ACOMPAÑANTES", "Acompañantes", RESPUESTA, lambda i, c: _acompanantes(i),
            preseleccionada=True),
    Columna("edad", "EDAD", "Edad", RESPUESTA, lambda i, c: i.edad, preseleccionada=True),
    Columna("fecha_nacimiento", "FECHA DE NACIMIENTO", "Fecha de nacimiento", DATOS,
            lambda i, c: i.fecha_nacimiento),
    Columna("alergias", "ALERGIAS O RESTRICCIONES", "Alergias o restricciones", RESPUESTA,
            lambda i, c: i.restricciones_alimentarias, activa=lambda c: c.respuesta_activo("alergias")),
    Columna("mensaje", "PALABRAS PARA LA QUINCEAÑERA", "Palabras para la quinceañera", RESPUESTA,
            lambda i, c: i.mensaje_para_quinceanera, preseleccionada=True,
            activa=lambda c: c.respuesta_activo("mensaje")),
    Columna("respondido_en", "RESPONDIDO EN", "Fecha de respuesta", RESPUESTA, lambda i, c: i.respondido_en),
    Columna("verificado_por", "RESPUESTA VERIFICADA POR", "Respuesta verificada por", RESPUESTA,
            lambda i, c: _verificado_por(i)),
    Columna("inscrito_por", "INSCRITO POR", "Inscrito por", RESPUESTA, lambda i, c: _registrado_por(i)),
    Columna("canal_preferido", "CANAL PREFERIDO", "Canal preferido", RESPUESTA,
            lambda i, c: i.get_canal_preferido_display() or ""),
    Columna("consentimiento", "CONSENTIMIENTO", "Consentimiento", TUTOR,
            lambda i, c: _si_no(_tutor(i, "consentimiento")), preseleccionada=True),
    Columna("consentimiento_en", "FECHA DEL CONSENTIMIENTO", "Fecha del consentimiento", TUTOR,
            lambda i, c: _tutor(i, "consentimiento_en")),
    Columna("tutor_nombre", "NOMBRE DEL TUTOR", "Nombre del tutor", TUTOR, lambda i, c: _tutor(i, "nombre"),
            preseleccionada=True),
    Columna("tutor_parentesco", "PARENTESCO DEL TUTOR", "Parentesco del tutor", TUTOR,
            lambda i, c: _tutor(i, "parentesco"), preseleccionada=True),
    Columna("tutor_dni", "DNI DEL TUTOR", "DNI del tutor", TUTOR, lambda i, c: _tutor(i, "dni"),
            preseleccionada=True, texto=True),
    Columna("datos_faltantes", "DATOS FALTANTES", "Datos faltantes", OTROS,
            lambda i, c: ", ".join(NOMBRES_CAMPO[d] for d in c.datos_faltantes_panel(i))),
    Columna("invitacion_bloqueada", "INVITACION BLOQUEADA", "Invitación bloqueada", OTROS,
            lambda i, c: _si_no(c.invitacion_bloqueada(i))),
    Columna("envio_whatsapp", "ULTIMO ENVIO WHATSAPP", "Último envío por WhatsApp", ENVIOS,
            lambda i, c: _estado_envio(i, Canal.WHATSAPP)),
    Columna("envio_whatsapp_en", "FECHA ENVIO WHATSAPP", "Fecha del último envío por WhatsApp", ENVIOS,
            lambda i, c: _fecha_envio(i, Canal.WHATSAPP)),
    Columna("envio_correo", "ULTIMO ENVIO CORREO", "Último envío por correo", ENVIOS,
            lambda i, c: _estado_envio(i, Canal.CORREO)),
    Columna("envio_correo_en", "FECHA ENVIO CORREO", "Fecha del último envío por correo", ENVIOS,
            lambda i, c: _fecha_envio(i, Canal.CORREO)),
    Columna("ingreso_en", "INGRESO AL EVENTO", "Ingreso al evento", OTROS, lambda i, c: _ingreso(i)),
    Columna("enlace", "ENLACE DE INVITACION", "Enlace de invitación", OTROS, lambda i, c: enlace_invitacion(i)),
    Columna("notas_internas", "NOTAS INTERNAS", "Notas internas", OTROS, lambda i, c: i.notas_internas),
    Columna("origen", "ORIGEN", "Origen del registro", OTROS, lambda i, c: i.get_origen_display()),
    Columna("creado_en", "FECHA DE REGISTRO", "Fecha de registro", OTROS, lambda i, c: i.creado_en),
)
COLUMNAS = [c.titulo for c in CATALOGO if not c.informativa]  # encabezados del formato de importación


def columnas_de(rol: str, config: ConfiguracionPanel) -> list:
    """Las que ese rol puede exportar hoy ("" = `ClienteApi`), sin las de campos inactivos en Ajustes."""
    return [c for c in CATALOGO if c.activa(config) and (not c.informativa or rol in ROLES_INFORMATIVAS)]


def catalogo_publico(rol: str, config: ConfiguracionPanel) -> list:
    """Las de `columnas_de` como las recibe el panel para armar los checks."""
    return [{"clave": c.clave, "etiqueta": c.etiqueta, "titulo": c.titulo, "grupo": c.grupo,
             "preseleccionada": c.preseleccionada} for c in columnas_de(rol, config)]


def elegir_columnas(rol: str, config: ConfiguracionPanel, seleccion: str = None) -> list:
    """
    Columnas del Excel, siempre en el orden del catálogo. `seleccion`: claves separadas por coma; None = todas las
    de ese rol. Vacía o con una clave que no puede exportar → `ColumnasInvalidas` (nunca se ignora en silencio: el
    archivo sería distinto del pedido, y no se distingue si la clave no existe, está inactiva o es de otro rol).
    """
    disponibles = columnas_de(rol, config)
    if seleccion is None:
        return disponibles
    claves = list(dict.fromkeys(c.strip() for c in seleccion.split(",") if c.strip()))
    if not claves:
        raise ColumnasInvalidas(["Elige al menos una columna."])
    permitidas = {c.clave for c in disponibles}
    invalidas = [c for c in claves if c not in permitidas]
    if invalidas:
        raise ColumnasInvalidas([f"La columna «{c[:50]}» no está disponible." for c in invalidas])
    return [c for c in disponibles if c.clave in claves]


def filtrar_por_estado(queryset, estado: str = None):
    """
    Solo los invitados con ese estado; None = todos (cancelados incluidos). Vacío o desconocido →
    `EstadoInvalido` (nunca se ignora en silencio: saldría la lista completa cuando se pidió una parte).
    """
    if estado is None:
        return queryset
    if estado not in ARCHIVO_POR_ESTADO:
        raise EstadoInvalido(f"El estado «{estado[:50]}» no existe." if estado.strip() else "Elige un estado.")
    return queryset.filter(estado=estado)


def nombre_archivo(estado: str = None) -> str:
    """`participantes_<fecha>.xlsx`, o `participantes_confirmados_<fecha>.xlsx` si se filtró por estado."""
    parte = f"{ARCHIVO_POR_ESTADO[estado]}_" if estado else ""
    return f"participantes_{parte}{timezone.localdate():%Y-%m-%d}.xlsx"


def con_datos_informativos(queryset):
    """Precarga las relaciones que leen las columnas informativas (sin una consulta por invitado)."""
    return queryset.select_related("evento", "tutor", "mesa", "respuesta_vigente__registrado_por") \
        .prefetch_related("pases", "envios")


def _valor_celda(valor):
    """Excel no admite zona horaria (las fechas van en hora local) ni caracteres de control en los textos."""
    if isinstance(valor, datetime):
        return timezone.localtime(valor).replace(tzinfo=None) if timezone.is_aware(valor) else valor
    if isinstance(valor, str):
        return ILLEGAL_CHARACTERS_RE.sub("", valor)
    return valor


def _estilo_encabezado(fila) -> None:
    for celda in fila:
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill("solid", fgColor="4A1D3F")
        celda.alignment = Alignment(horizontal="center", vertical="center")


def _aviso_parcial(incompletos: bool, search: str) -> str:
    """Qué filtros dejaron gente fuera del archivo ("" = ninguno): un balance parcial no es el del evento."""
    partes = []
    if incompletos:
        partes.append("solo participantes con datos faltantes")
    if search:
        partes.append(f"filtrado por búsqueda «{' '.join(_valor_celda(search).split())[:50]}»")
    return f"Balance parcial: {'; '.join(partes)}." if partes else ""


def _hoja_balance(libro, conteo: dict, estado: str, aviso: str) -> None:
    """
    Agrega la hoja "Balance" con `conteo` ({estado: [invitados, pases extra]}). Va aparte, y no como filas de total
    en "Participantes", porque la importación leería esas filas como invitados. Filtrado por `estado` sale solo su
    fila: las demás en 0 parecerían estados sin gente.
    """
    def fila(etiqueta, invitados, extra):
        return [etiqueta, invitados, extra, invitados + extra]

    hoja = libro.create_sheet("Balance")
    if aviso:
        hoja.append([aviso])
        hoja["A1"].font = Font(italic=True)
    hoja.append(ENCABEZADO_BALANCE)
    _estilo_encabezado(hoja[hoja.max_row])
    if estado:
        hoja.append(fila(ETIQUETAS_BALANCE[estado], *conteo[estado]))
    else:
        suman = [e for e in ETIQUETAS_BALANCE if e != EstadoInvitado.CANCELADO]
        for e in suman:
            hoja.append(fila(ETIQUETAS_BALANCE[e], *conteo[e]))
        hoja.append(fila("Total", *(sum(conteo[e][i] for e in suman) for i in (0, 1))))
        for celda in hoja[hoja.max_row]:
            celda.font = Font(bold=True)
        hoja.append(fila(f"{ETIQUETAS_BALANCE[EstadoInvitado.CANCELADO]} (no suman en el total)",
                         *conteo[EstadoInvitado.CANCELADO]))
    for letra, ancho in zip("ABCD", (36, 14, 14, 16)):
        hoja.column_dimensions[letra].width = ancho


def excel_invitados(invitados, columnas: list, config: ConfiguracionPanel, estado: str = None,
                    incompletos: bool = False, search: str = "") -> bytes:
    """
    Devuelve el .xlsx con esas columnas (`elegir_columnas`) de los invitados del queryset. DNI y teléfono van como
    texto para no perder ceros ni el '+'; los pases extra, como número. `estado`, `incompletos` y `search` son los
    filtros que el queryset ya trae aplicados: aquí solo los rotula la hoja "Balance", que sale si se exporta la
    columna `pases_asignados`.
    """
    if any(c.informativa for c in columnas):
        invitados = con_datos_informativos(invitados)
    libro = Workbook()
    hoja = libro.active
    hoja.title = "Participantes"

    hoja.append([c.titulo for c in columnas])
    _estilo_encabezado(hoja[1])

    conteo = {e: [0, 0] for e in ETIQUETAS_BALANCE}  # {estado: [invitados, pases extra]}
    for invitado in invitados:
        conteo[invitado.estado][0] += 1
        conteo[invitado.estado][1] += invitado.pases_asignados or 0
        hoja.append([_valor_celda(c.valor(invitado, config)) for c in columnas])

    texto = [indice for indice, c in enumerate(columnas) if c.texto]
    for fila in hoja.iter_rows(min_row=2):
        for celda in fila:
            if isinstance(celda.value, datetime):
                celda.number_format = "dd/mm/yyyy hh:mm"
            elif isinstance(celda.value, date):
                celda.number_format = "dd/mm/yyyy"
            elif isinstance(celda.value, str):
                celda.data_type = "s"  # un texto que empieza con "=" (lo escribe el invitado) nunca es una fórmula
        for indice in texto:
            fila[indice].number_format = "@"

    for indice, columna in enumerate(columnas, start=1):
        letra = get_column_letter(indice)
        ancho = max([len(columna.titulo)] + [len(str(c.value or "")) for c in hoja[letra]])
        hoja.column_dimensions[letra].width = min(ancho + 2, 50)

    hoja.freeze_panes = "A2"
    hoja.auto_filter.ref = hoja.dimensions

    if any(c.clave == "pases_asignados" for c in columnas):
        _hoja_balance(libro, conteo, estado, _aviso_parcial(incompletos, search))

    salida = BytesIO()
    libro.save(salida)
    return salida.getvalue()
