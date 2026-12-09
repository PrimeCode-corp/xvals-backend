"""
Inscripción manual desde el panel (pedido del dueño): el anfitrión llena el formulario del "sí" por un invitado que
no puede recibir el código de verificación (p. ej. no tiene acceso a su celular).

- `datos_formulario` (`GET /api/invitados/<id>/inscripcion/`): lo que el formulario necesita, con las mismas claves
  que la invitación pública (`invitacion_service.datos_publicos`).
- `inscribir` (`POST …/inscribir/`): crea la respuesta en el historial como la pública (`guardar_respuesta`: solo el
  pase 1, nunca toca acompañantes), sin OTP ni permiso. La evidencia (Ley 29733) queda en la fila:
  `verificado_por="panel"`, `registrado_por` (usuario del panel), su IP y su navegador.

Los datos llegan ya validados por `InscripcionPanelSerializer` (las reglas del "sí" público; los menores de 14 no se
inscriben aquí). Como toda acción del panel sobre la respuesta vigente, invalida los OTP y permisos pendientes.
"Marcar como confirmado" a mano exige esta inscripción: `respuestas_service.exigir_inscripcion`.
"""
import logging

from django.db import transaction
from django.utils import timezone

from api.models import (
    EDAD_CONSENTIMIENTO_PROPIO, CodigoVerificacion, EstadoInvitado, Invitado, VerificadoPor, configuracion_panel,
)
from invitations.services import avisos_service, invitacion_service, respuestas_service
from invitations.services.respuestas_service import (
    MENSAJE_CANCELADO, MENSAJE_YA_INSCRITO, RespuestasError, _bloquear,
)

logger = logging.getLogger(__name__)


def datos_formulario(invitado: Invitado) -> dict:
    config = configuracion_panel()
    return {
        "invitado": {
            "nombres": invitado.nombres or None,
            "ap_paterno": invitado.ap_paterno or None,
            "ap_materno": (invitado.ap_materno or None) if config.activo("ap_materno") else None,
        },
        "campos": {"ap_paterno": True, "ap_materno": config.activo("ap_materno"),
                   "alergias": config.respuesta_activo("alergias"), "mensaje": config.respuesta_activo("mensaje")},
        "campos_obligatorios": {c: config.respuesta_obligatorio(c) for c in config.CAMPOS_RESPUESTA},
        "datos_faltantes_si_asiste": config.datos_faltantes_si_asiste(invitado),
        "datos_opcionales": config.datos_opcionales(invitado),
        "edad_minima": EDAD_CONSENTIMIENTO_PROPIO,
        "inscripcion_registrada": respuestas_service.inscripcion_registrada(invitado),
        "puede_inscribir": respuestas_service.puede_inscribir(invitado),
    }


def inscribir(invitado: Invitado, datos: dict, usuario=None, ip=None, user_agent: str = "", avisar: bool = False,
              canal: str = avisos_service.AUTO) -> tuple:
    """
    Devuelve `(invitado, confirmacion)`. `confirmacion`: `{"canal", "enviada", "error"}` o None si no se intentó
    (sin `avisar`, sin dato del canal pedido o invitación anulada: su enlace no abre). 409 `cancelado` (hay que
    reactivarla antes) o `ya_inscrito`. `usuario`: el del panel, o None si llama un cliente de la API.
    """
    with transaction.atomic():
        invitado = _bloquear(invitado)
        if invitado.estado == EstadoInvitado.CANCELADO:
            raise RespuestasError(409, {"motivo": "cancelado", "error": MENSAJE_CANCELADO})
        if respuestas_service.ya_inscrito(invitado):
            raise RespuestasError(409, {"motivo": "ya_inscrito", "error": MENSAJE_YA_INSCRITO})
        invitado.respuesta_cambiada_en = timezone.now()  # los permisos emitidos antes ya no sirven
        respuesta = invitacion_service.guardar_respuesta(
            invitado, datos, VerificadoPor.PANEL, ip=ip, user_agent=user_agent, registrado_por=usuario)
        CodigoVerificacion.objects.filter(invitado=invitado, usado=False).update(usado=True)
    logger.info("Inscripción manual del invitado %s (respuesta %s) por el usuario %s desde %s",
                invitado.pk, respuesta.pk, getattr(usuario, "pk", None), ip)

    # Ya confirmada la transacción: un fallo de envío no revierte la inscripción
    confirmacion = None
    if avisar and invitado.activa:
        confirmacion = invitacion_service.confirmar_al_invitado(
            invitado, respuesta, avisos_service.canales_aviso(invitado, canal))
    invitacion_service.avisar_al_catering(invitado, respuesta)  # no es un aviso al invitado: sale siempre
    return Invitado.objects.get(pk=invitado.pk), confirmacion  # sin el `tutor` en caché
