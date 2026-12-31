"""
La credencial de API de cada quinceaños (`/api/eventos/<id>/credencial/`): un `ClienteApi` con acceso `invitacion` atado a
ese evento, que usa su tarjeta en el sitio de invitaciones (pedido del dueño).

La tarjeta es estática: cualquiera puede leer sus dos tokens. No protegen nada por sí solos; lo que protege es que solo
alcanzan a ese evento, más el token del invitado, el código y los límites. Por eso no abren el panel (lo impide la base) ni
devuelven el lugar de la fiesta (`invitacion_service.tarjeta`).

Eliminar el evento no la toca: mientras tanto toda llamada da 404, y al restaurarlo vuelve a servir la misma. Rotarla o
revocarla deja sin servicio a la tarjeta publicada hasta que se despliegue con la nueva.
"""
import logging

from django.db import transaction

from api.models import ClienteApi
from invitations.services.eventos_service import EventoError, _quien, bloquear_visible, resolver_evento
from security.services import auth_service

logger = logging.getLogger(__name__)


def _de(evento):
    return ClienteApi.objects.filter(evento=evento).first()


def _datos(cliente) -> dict | None:
    return cliente and {"auth_token": cliente.auth_token, "activa": cliente.activo, "creada_en": cliente.creado,
                        "rotada_en": cliente.tokens_validos_desde, "ultimo_uso": cliente.ultimo_uso}


def _activa(evento) -> ClienteApi:
    cliente = _de(evento)
    if cliente is None or not cliente.activo:
        raise EventoError(409, {"error": "Este quinceaños no tiene una credencial activa: genera una.",
                                "motivo": "sin_credencial"})
    return cliente


def ver(actor, evento_id) -> dict:
    """`{credencial}`: null si nunca se generó. El secret no se puede volver a ver."""
    return {"credencial": _datos(_de(resolver_evento(actor, evento_id)))}


@transaction.atomic
def generar(actor, evento_id) -> dict:
    """`{credencial, secret_token}`. 409 `credencial_existente` si ya hay una activa. Reemplaza a la revocada."""
    evento = bloquear_visible(actor, evento_id)
    anterior = _de(evento)
    if anterior and anterior.activo:
        raise EventoError(409, {"error": "Este quinceaños ya tiene una credencial: rótala si necesitas otro secret.",
                                "motivo": "credencial_existente"})
    if anterior:
        anterior.delete()
    # El nombre sale al canjearla: lleva el UUID público, nunca el id
    cliente, _, secret_token = auth_service.crear_cliente(f"tarjeta-{evento.uuid_publico}", evento=evento)
    logger.info("Credencial del evento %s generada por %s", evento.pk, _quien(actor))
    return {"credencial": _datos(cliente), "secret_token": secret_token}


@transaction.atomic
def rotar(actor, evento_id) -> dict:
    """`{credencial, secret_token}`: mismo AUTH TOKEN y otro SECRET; lo emitido con el anterior deja de servir."""
    evento = bloquear_visible(actor, evento_id)
    cliente = _activa(evento)
    secret_token = auth_service.rotar_secret(cliente)
    logger.info("Credencial del evento %s rotada por %s", evento.pk, _quien(actor))
    return {"credencial": _datos(cliente), "secret_token": secret_token}


@transaction.atomic
def revocar(actor, evento_id) -> dict:
    """`{credencial}`, ya inactiva. Sus Bearer dejan de servir al instante."""
    evento = bloquear_visible(actor, evento_id)
    cliente = _activa(evento)
    cliente.activo = False
    cliente.save(update_fields=["activo"])
    logger.info("Credencial del evento %s revocada por %s", evento.pk, _quien(actor))
    return {"credencial": _datos(cliente)}
