"""
Si se le puede escribir a un invitado y por dónde. Todo mensaje (correo, código, chat) pregunta a `bloqueo_de_salida`
justo antes de salir. Lo que manda el sistema va solo por correo (pedido del dueño: WhatsApp cuesta); por WhatsApp quedan
el código de respaldo (`invitacion_service.solicitar_otp`) y el chat.
"""
from api.models import Canal, Evento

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


class CanalNoDisponible(Exception):
    """Pidieron un canal que no es correo (400)."""

    def __init__(self, mensaje: str, motivo: str):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.data = {"error": mensaje, "motivo": motivo, "canal": mensaje}


def validar_canal(valor) -> None:
    """El `canal` de avisos, confirmación y pedir datos: vacío, `auto` o `correo`, que son lo mismo."""
    canal = str(valor or "auto").strip().lower()
    if canal == Canal.WHATSAPP:
        raise CanalNoDisponible("Este mensaje solo se envía por correo.", "canal_no_disponible")
    if canal not in ("auto", Canal.CORREO):
        raise CanalNoDisponible("Valor no válido. Usa: auto, correo.", "canal_no_valido")
