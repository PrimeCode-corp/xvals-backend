"""
Búsqueda de soporte: de una referencia (`ConReferencia`) al quinceaños y al invitado, entre todos los quinceaños (pedido del
dueño). Solo superadmin y administrador, que los ven todos; lo exige la vista.

- Cada búsqueda queda en `BusquedaSoporte` antes de responder, también la que no encuentra nada.
- Los eliminados salen, marcados: suelen ser el motivo de la consulta. De un anonimizado no sale ningún dato personal.
- Lo que devuelve es una lista cerrada: nunca el token, el enlace, el correo, el celular ni una credencial.
"""
import re

from api.models import ALFABETO_REFERENCIA, LARGO_REFERENCIA, BusquedaSoporte, Evento, Invitado, configuracion_panel
from invitations.services.anonimizacion_service import NOMBRE as NOMBRE_ANONIMIZADO
from invitations.services.eventos_service import EventoError

MENSAJE_FORMA = "Escribe la referencia completa, como KX7M-4F2K, o los 4 caracteres del quinceaños."
_PARTE = f"([{ALFABETO_REFERENCIA}]{{{LARGO_REFERENCIA}}})"
_FORMA = re.compile(f"{_PARTE}(?:-?{_PARTE})?")
_GUIONES = re.compile(r"[\u2010-\u2015\u2212]")  # los que ponen los teclados y los procesadores de texto en vez de "-"


def normalizar(texto: str) -> str | None:
    """`KX7M-4F2K`, o `KX7M` si es solo la del quinceaños. None si no tiene la forma de una referencia entera."""
    partes = _FORMA.fullmatch(_GUIONES.sub("-", "".join(texto.split())).upper())
    return "-".join(p for p in partes.groups() if p) if partes else None


def buscar(usuario, referencia: str) -> dict:
    """
    `referencia`: la de `normalizar`. Solo con la del quinceaños, `invitado` es null. 404 `referencia_no_encontrada`, igual
    si no existe el quinceaños que si no existe el invitado.
    """
    del_evento, _, del_invitado = referencia.partition("-")
    evento = Evento.todos.filter(referencia=del_evento).first()
    invitado = (Invitado.todos.filter(evento=evento, referencia=del_invitado).first()
                if evento and del_invitado else None)
    encontrada = bool(invitado if del_invitado else evento)
    BusquedaSoporte.objects.create(usuario=usuario, referencia=referencia, encontrada=encontrada)
    if not encontrada:
        raise EventoError(404, {"motivo": "referencia_no_encontrada", "error": "No encontramos nada con esa referencia."})
    return {"referencia": referencia, "evento": _evento(evento), "invitado": _invitado(invitado) if invitado else None}


def _evento(evento) -> dict:
    return {"id": evento.pk, "referencia": evento.referencia, "nombre_quinceanera": evento.nombre_quinceanera,
            "fecha": evento.fecha, "eliminado": evento.eliminado_en is not None}


def _invitado(invitado) -> dict:
    anonimizado = invitado.anonimizado_en is not None
    return {"id": invitado.pk, "referencia": invitado.referencia,
            # Fijo: si alguien volvió a escribirle un nombre, tampoco sale
            "nombre_completo": NOMBRE_ANONIMIZADO if anonimizado
            else configuracion_panel(invitado.evento_id).nombre_visible(invitado),
            "eliminado": not invitado.registro_activo, "anonimizado": anonimizado}
