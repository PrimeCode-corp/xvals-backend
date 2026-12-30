"""
Cancelar, reactivar y eliminar invitados desde el panel, con aviso opcional al invitado (`avisos_service`).

- `cancelar`: `estado=cancelado` + `activa=False` (el enlace público responde 404). Invalida los OTP y permisos
  pendientes. Conserva respuestas, pases y acompañantes: `reactivar` los recupera. 409 si ya ingresó a la fiesta.
- `reactivar`: `activa=True` y el estado que tenía antes de cancelar. Nunca toca pases, tutor ni `pases_confirmados`.
- `eliminar`: borrado lógico de varios.

Los avisos salen después del commit, sin bloqueo de fila: un fallo de envío nunca revierte la acción.
"""
from django.db import transaction
from django.utils import timezone

from api.models import Asistencia, CodigoVerificacion, EstadoInvitado, Invitado
from invitations.services import avisos_service
from invitations.services.respuestas_service import RespuestasError, _bloquear

MENSAJE_YA_CANCELADO = "La invitación ya está cancelada."
MENSAJE_NO_CANCELADO = "La invitación no está cancelada."
MENSAJE_INGRESO = "El invitado ya registró su ingreso a la fiesta: no se puede cancelar su invitación."


def cancelar(invitado: Invitado, avisar: bool = False, canal: str = avisos_service.AUTO) -> tuple:
    """Devuelve `(invitado, aviso | None)`."""
    with transaction.atomic():
        invitado = _bloquear(invitado)
        if invitado.estado == EstadoInvitado.CANCELADO and not invitado.activa:
            raise RespuestasError(409, {"motivo": "ya_cancelado", "error": MENSAJE_YA_CANCELADO})
        if invitado.pases.filter(ingreso_en__isnull=False).exists():
            raise RespuestasError(409, {"motivo": "ingreso_registrado", "error": MENSAJE_INGRESO})
        if invitado.estado != EstadoInvitado.CANCELADO:
            invitado.estado_antes_de_cancelar = invitado.estado
        invitado.estado = EstadoInvitado.CANCELADO
        invitado.activa = False
        invitado.respuesta_cambiada_en = timezone.now()  # los permisos emitidos antes ya no sirven
        invitado.save(update_fields=["estado", "estado_antes_de_cancelar", "activa", "respuesta_cambiada_en",
                                     "actualizado_en"])
        CodigoVerificacion.objects.filter(invitado=invitado, usado=False).update(usado=True)
    aviso = avisos_service.avisar_cancelacion([invitado], canal) if avisar else None
    return invitado, aviso


def _estado_de_la_vigente(invitado: Invitado) -> str:
    vigente = invitado.respuesta_vigente
    if vigente is None:
        return EstadoInvitado.PENDIENTE
    return EstadoInvitado.CONFIRMADO if vigente.asistencia == Asistencia.SI else EstadoInvitado.RECHAZADO


@transaction.atomic
def reactivar(invitado: Invitado) -> Invitado:
    invitado = _bloquear(invitado)
    if invitado.estado != EstadoInvitado.CANCELADO and invitado.activa:
        raise RespuestasError(409, {"motivo": "no_cancelado", "error": MENSAJE_NO_CANCELADO})
    if invitado.estado_antes_de_cancelar:
        invitado.estado = invitado.estado_antes_de_cancelar
    elif invitado.estado == EstadoInvitado.CANCELADO:  # cancelado sin estado previo guardado
        invitado.estado = _estado_de_la_vigente(invitado)
    invitado.estado_antes_de_cancelar = None
    invitado.activa = True
    invitado.save(update_fields=["estado", "estado_antes_de_cancelar", "activa", "actualizado_en"])
    return invitado


def eliminar(evento, ids: list, avisar: bool = False, canal: str = avisos_service.AUTO) -> tuple:
    """
    Devuelve `(eliminados, aviso | None)`. Los de otro evento se ignoran. Solo se avisa a los que se eliminan en esta
    llamada, y no a los que ya estaban cancelados (`omitidos_cancelados`).
    """
    with transaction.atomic():
        # Bloqueo: dos peticiones simultáneas no avisan dos veces al mismo invitado
        elegidos = Invitado.objects.filter(evento=evento, pk__in=ids)
        invitados = list(elegidos.select_for_update().order_by("id")) if avisar else []
        eliminados = Invitado.objects.eliminar(list(elegidos.values_list("pk", flat=True)))
    if not avisar:
        return eliminados, None
    por_avisar = [i for i in invitados if i.activa or i.estado != EstadoInvitado.CANCELADO]
    return eliminados, avisos_service.avisar_cancelacion(por_avisar, canal, len(invitados) - len(por_avisar))
