"""
Exportación de participantes a Excel (.xlsx) para el panel.
Columnas: DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO, PASES EXTRA.
"""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

COLUMNAS = ["DNI", "NOMBRE", "APELLIDO PATERNO", "APELLIDO MATERNO", "CORREO", "TELEFONO", "PASES EXTRA"]
CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _fila(invitado) -> list:
    return [
        invitado.documento or "",
        invitado.nombres or "",
        invitado.ap_paterno or "",
        invitado.ap_materno or "",
        invitado.correo or "",
        invitado.telefono or "",
        invitado.pases_asignados or 0,
    ]


def excel_invitados(invitados, columnas: list = None) -> bytes:
    """
    Devuelve el .xlsx. DNI y teléfono van como texto para no perder ceros ni el '+'; los pases extra, como número.
    `columnas`: las que salen (subconjunto de COLUMNAS en su orden); las de campos inactivos en el panel no.
    """
    columnas = [c for c in COLUMNAS if c in columnas] if columnas else list(COLUMNAS)
    indices = [COLUMNAS.index(c) for c in columnas]
    libro = Workbook()
    hoja = libro.active
    hoja.title = "Participantes"

    hoja.append(columnas)
    for celda in hoja[1]:
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill("solid", fgColor="4A1D3F")
        celda.alignment = Alignment(horizontal="center", vertical="center")

    for invitado in invitados:
        fila = _fila(invitado)
        hoja.append([fila[i] for i in indices])

    texto = [columnas.index(c) for c in ("DNI", "TELEFONO") if c in columnas]
    for fila in hoja.iter_rows(min_row=2):
        for indice in texto:
            fila[indice].number_format = "@"

    for indice, titulo in enumerate(columnas, start=1):
        letra = get_column_letter(indice)
        ancho = max([len(titulo)] + [len(str(c.value or "")) for c in hoja[letra]])
        hoja.column_dimensions[letra].width = min(ancho + 2, 50)

    hoja.freeze_panes = "A2"
    hoja.auto_filter.ref = hoja.dimensions

    salida = BytesIO()
    libro.save(salida)
    return salida.getvalue()
