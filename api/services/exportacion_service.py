"""
Exportación de participantes a Excel (.xlsx) para el panel.
Columnas: DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO.
"""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

COLUMNAS = ["DNI", "NOMBRE", "APELLIDO PATERNO", "APELLIDO MATERNO", "CORREO", "TELEFONO"]
CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _fila(invitado) -> list:
    return [
        invitado.documento or "",
        invitado.nombres or "",
        invitado.ap_paterno or "",
        invitado.ap_materno or "",
        invitado.correo or "",
        invitado.telefono or "",
    ]


def excel_invitados(invitados, incluir_dni: bool = True) -> bytes:
    """
    Devuelve el .xlsx. DNI y teléfono van como texto para no perder ceros ni el '+'.
    Con el DNI desactivado en el panel (`incluir_dni=False`) la columna DNI no sale.
    """
    inicio = 0 if incluir_dni else 1
    columnas = COLUMNAS[inicio:]
    libro = Workbook()
    hoja = libro.active
    hoja.title = "Participantes"

    hoja.append(columnas)
    for celda in hoja[1]:
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill("solid", fgColor="4A1D3F")
        celda.alignment = Alignment(horizontal="center", vertical="center")

    for invitado in invitados:
        hoja.append(_fila(invitado)[inicio:])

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
