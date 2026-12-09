"""Datos de prueba de la invitación (no es un módulo de tests: el descubrimiento no lo registra). Código OTP
fijo que devuelven los tests al parchear `invitacion_service.secrets.randbelow`."""

OTP_FIJO = "123456"


def con_inscripcion(invitado):
    """
    Le deja al invitado una inscripción (un "sí" con edad como respuesta vigente) sin cambiar su estado: lo que
    exige "marcar como confirmado" (`respuestas_service.exigir_inscripcion`). Devuelve el invitado.
    """
    from api.models import Invitado, RespuestaInvitado
    respuesta = RespuestaInvitado.objects.create(invitado=invitado, asistencia="si", edad=30, consentimiento="on",
                                                 verificado_por="panel")
    Invitado.objects.filter(pk=invitado.pk).update(respuesta_vigente=respuesta)
    return invitado
