"""
La solicitud del anfitrión para separarse de su planner (pedido del dueño): él no puede desvincular, lo pide.

- `solicitar` avisa al planner, que desvincula (`eventos_service.desvincular`, cierra la solicitud) o la rechaza con un
  motivo. Si desvincula, el quinceaños es para el anfitrión (`eventos_service.solicitud_viva`).
- `reportar` la pasa a los administradores: en cualquier momento si sigue pendiente, o si el planner la rechazó. Una vez
  por solicitud. Desde entonces solo el equipo puede rechazarla; desvincular pueden los dos.
- Una abierta a la vez. Rechazada, se puede pedir otra.

Quién puede cada cosa: `eventos_service.permisos_desvinculacion`. Todo se hace con el evento bloqueado; los correos salen
después (`desvinculacion_avisos`).
"""
from django.db import transaction
from django.utils import timezone

from api.models import EstadoSolicitud, SolicitudDesvinculacion
from invitations.services import desvinculacion_avisos
from invitations.services.eventos_service import (
    EventoError, bloquear_visible, permisos_desvinculacion, rol_de, solicitud_vigente,
)
from security.permissions import DUENOS_EDITABLES, SIN_PERMISO


def _abrir(actor, evento_id, accion: str, permiso: str):
    """`(evento, solicitud vigente o None, si puede)`. 404 si no lo ve; 403 si su rol nunca puede."""
    evento, rol = bloquear_visible(actor, evento_id), rol_de(actor)
    if accion not in DUENOS_EDITABLES.get(rol, ()):
        raise EventoError(403, SIN_PERMISO)
    solicitud = solicitud_vigente(evento)
    return evento, solicitud, permisos_desvinculacion(rol, evento, solicitud)[permiso]


def _sin_solicitud() -> EventoError:
    return EventoError(409, {"error": "No hay una solicitud de desvinculación por atender.", "motivo": "sin_solicitud"})


@transaction.atomic
def solicitar(actor, evento_id, motivo: str = "") -> None:
    """409 `sin_vinculo` si su quinceaños no tiene planner; `solicitud_abierta` si ya hay una sin resolver."""
    evento, _, puede = _abrir(actor, evento_id, "solicitar_desvinculacion", "solicitar_desvinculacion")
    if evento.planner_id is None:
        raise EventoError(409, {"error": "Tu quinceaños no tiene un planner del que desvincularte.",
                                "motivo": "sin_vinculo"})
    if not puede:
        raise EventoError(409, {"error": "Ya enviaste una solicitud y sigue sin resolverse.",
                                "motivo": "solicitud_abierta"})
    solicitud = SolicitudDesvinculacion.objects.create(evento=evento, anfitrion_id=evento.anfitrion_id,
                                                       planner_id=evento.planner_id, motivo=motivo)
    desvinculacion_avisos.solicitada(solicitud)


@transaction.atomic
def rechazar(actor, evento_id, respuesta: str) -> None:
    """409 `sin_solicitud`; `solicitud_reportada` al planner si ya la decide el equipo, `solicitud_sin_reportar` al revés."""
    _, solicitud, puede = _abrir(actor, evento_id, "desvincular", "rechazar_desvinculacion")
    if not puede:
        if solicitud is not None and solicitud.estado == EstadoSolicitud.REPORTADA:
            raise EventoError(409, {"error": "El anfitrión la reportó: ahora la deciden los administradores.",
                                    "motivo": "solicitud_reportada"})
        if solicitud is not None and solicitud.estado == EstadoSolicitud.PENDIENTE:
            raise EventoError(409, {"error": "Le toca responder al planner: el anfitrión no la ha reportado.",
                                    "motivo": "solicitud_sin_reportar"})
        raise _sin_solicitud()
    # La del equipo no pisa la del planner: es lo que el anfitrión reportó
    campo = "respuesta_equipo" if solicitud.estado == EstadoSolicitud.REPORTADA else "respuesta"
    setattr(solicitud, campo, respuesta)
    solicitud.estado, solicitud.respondida_por = EstadoSolicitud.RECHAZADA, actor
    solicitud.respondida_en = timezone.now()
    solicitud.save(update_fields=[campo, "estado", "respondida_por", "respondida_en"])
    desvinculacion_avisos.rechazada(solicitud, respuesta)


@transaction.atomic
def reportar(actor, evento_id, reporte: str = "") -> None:
    """409 `sin_solicitud` | `ya_reportada`."""
    _, solicitud, puede = _abrir(actor, evento_id, "solicitar_desvinculacion", "reportar_desvinculacion")
    if solicitud is None:
        raise _sin_solicitud()
    if not puede:
        raise EventoError(409, {"error": "Ya reportaste esta solicitud a los administradores.", "motivo": "ya_reportada"})
    solicitud.estado, solicitud.reporte, solicitud.reportada_en = EstadoSolicitud.REPORTADA, reporte, timezone.now()
    solicitud.save(update_fields=["estado", "reporte", "reportada_en"])
    desvinculacion_avisos.reportada(solicitud)
