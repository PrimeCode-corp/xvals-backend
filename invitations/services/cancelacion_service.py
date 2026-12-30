"""
Cancelar, reactivar y eliminar invitados desde el panel, con aviso opcional al invitado (`avisos_service`).

- `cancelar`: `estado=cancelado` + `activa=False` (el enlace público responde 404). Invalida los OTP y permisos
  pendientes. Conserva respuestas, pases y acompañantes: `reactivar` los recupera. 409 si ya ingresó a la fiesta.
- `reactivar`: `activa=True` y el estado que tenía antes de cancelar. Nunca toca pases, tutor ni `pases_confirmados`.
- `eliminar`: borrado lógico de varios; sus avisos van por tandas (`lotes_service`). Lo deshace `eliminados_service`.

Los avisos salen después del commit, sin bloqueo de fila: un fallo de envío nunca revierte la acción.
"""
from django.db import transaction
from django.utils import timezone

from api.models import Asistencia, CodigoVerificacion, EstadoInvitado, Invitado, TipoLote
from invitations.services import avisos_service, lotes_service
from invitations.services.respuestas_service import RespuestasError, _bloquear
from security.permissions import APLICACION

MENSAJE_YA_CANCELADO = "La invitación ya está cancelada."
MENSAJE_NO_CANCELADO = "La invitación no está cancelada."
MENSAJE_INGRESO = "El invitado ya registró su ingreso a la fiesta: no se puede cancelar su invitación."


def cancelar(invitado: Invitado, avisar: bool = False) -> tuple:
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
    aviso = avisos_service.avisar_cancelacion(invitado) if avisar else None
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


def autor(actor) -> dict:
    """Quién elimina, como lo guarda `Invitado.eliminar`. `actor`: el de `eventos_service`."""
    return {"aplicacion": True} if actor is APLICACION else {"usuario": actor}


def eliminar(evento, ids: list, avisar: bool = False, clave=None, actor=None) -> tuple:
    """
    Devuelve `(eliminados, aviso | None)`. Los de otro evento se ignoran. Solo se avisa a los que se eliminan en esta
    llamada, y no a los que ya estaban cancelados (`omitidos_cancelados`). Todos se eliminan ahora; `aviso` es la primera
    tanda. Repetir la misma petición retoma los avisos que faltaban.
    """
    if not avisar:
        return Invitado.objects.eliminar(list(Invitado.objects.filter(evento=evento, pk__in=ids)
                                              .values_list("pk", flat=True)), **autor(actor)), None
    clave = lotes_service.validar_clave(clave)
    with transaction.atomic():
        # El lote se guarda con la eliminación: si el proceso muere aquí, o están las dos cosas o ninguna
        def congelar():
            # Bloqueo: dos peticiones simultáneas no avisan dos veces al mismo invitado
            invitados = list(Invitado.objects.filter(evento=evento, pk__in=ids).select_for_update().order_by("id"))
            por_avisar = [i for i in invitados if i.activa or i.estado != EstadoInvitado.CANCELADO]
            destinatarios = avisos_service.enterados(por_avisar)
            return {"destinatarios": [i.pk for i in destinatarios],
                    "omitidos": {"omitidos_sin_invitacion": len(por_avisar) - len(destinatarios),
                                 "omitidos_cancelados": len(invitados) - len(por_avisar)}}

        lote, retomado = lotes_service.abrir(evento, TipoLote.CANCELACION, {"ids": sorted(set(ids))}, clave, congelar)
        eliminados = Invitado.objects.eliminar(list(Invitado.objects.filter(evento=evento, pk__in=ids)
                                                    .values_list("pk", flat=True)), **autor(actor))
    return eliminados, lotes_service.enviar_tanda(lote, retomado)
