"""Si se le puede escribir a un invitado. Todo mensaje (WhatsApp, correo, código, chat) pregunta aquí justo antes de salir."""
from api.models import Evento

EVENTO_ELIMINADO = {"success": False, "code": "EVENTO_ELIMINADO",
                    "error": "El quinceaños fue eliminado: no se envió el mensaje."}


def bloqueo_de_salida(invitado) -> dict | None:
    """
    None si puede salir; si no, el resultado fallido que devuelve quien envía (sin crear `Envio`). Consulta la base en
    cada mensaje: un lote en curso se corta si eliminan el evento a la mitad.
    """
    if invitado.evento_id and not Evento.objects.filter(pk=invitado.evento_id).exists():
        return dict(EVENTO_ELIMINADO)
    return None
