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

- `editar` (`PATCH /api/invitados/<id>/`): la edición del panel. Con `edad`, `corregir_edad` corrige la de quien ya está
  confirmado con su inscripción, sobre su respuesta vigente (no agrega una entrada al historial).
"""
import logging

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone

from api.models import (
    EDAD_CONSENTIMIENTO_PROPIO, CodigoVerificacion, EstadoInvitado, Invitado, Pase, VerificadoPor,
    configuracion_panel,
)
from invitations.serializers import InvitadoSerializer
from invitations.services import invitacion_service, respuestas_service
from invitations.services.anonimizacion_service import CLAVES_PERSONALES, exigir_con_datos
from invitations.services.respuestas_service import (
    MENSAJE_CANCELADO, MENSAJE_YA_INSCRITO, RespuestasError, _bloquear,
)

logger = logging.getLogger(__name__)


def datos_formulario(invitado: Invitado) -> dict:
    config = configuracion_panel(invitado.evento_id)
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


def inscribir(invitado: Invitado, datos: dict, usuario=None, ip=None, user_agent: str = "", avisar: bool = False) -> tuple:
    """
    Devuelve `(invitado, confirmacion)`. `confirmacion`: `{"canal", "enviada", "error"}` o None si no se intentó
    (sin `avisar`, sin correo o invitación anulada: su enlace no abre). 409 `cancelado` (hay que
    reactivarla antes), `ya_inscrito` o `invitado_anonimizado`. `usuario`: el del panel, o None si llama un cliente de la API.
    """
    with transaction.atomic():
        invitado = _bloquear(invitado)
        exigir_con_datos(invitado)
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
        confirmacion = invitacion_service.confirmar_al_invitado(invitado, respuesta)
    invitacion_service.avisar_al_catering(invitado, respuesta)  # no es un aviso al invitado: sale siempre
    return Invitado.objects.get(pk=invitado.pk), confirmacion  # sin el `tutor` en caché


def mensaje_edad_sin_tutor() -> str:
    return (f"No se puede dejar en menos de {EDAD_CONSENTIMIENTO_PROPIO} años: su confirmación no tiene la "
            "autorización de su madre, padre o tutor. Limpia su respuesta para que confirme de nuevo desde su "
            "invitación.")


def corregir_edad(invitado: Invitado, edad: int, usuario=None, ip=None) -> Invitado:
    """
    Corrige la edad de un invitado confirmado (pedido del dueño: desde "Editar participante", sin dejar una entrada
    en el historial). Es la única escritura sobre una respuesta ya registrada: cambia la `edad` de la respuesta
    vigente (así la conservan "Revertir", "Restaurar" y el "sí" sin formulario) y la de lo que se deriva de ella
    (`Invitado.edad` y el pase 1). No crea una fila, no cambia `respondido_en` ni el consentimiento, no anula
    códigos ni permisos y no envía nada. Quién la corrigió queda solo en el log.
    Dentro de una transacción (`editar`). Devuelve el invitado bloqueado.
    409 `edad_no_editable`: no está confirmado con un "sí" con edad vigente (`respuestas_service.puede_editar_edad`).
    400 `{edad}`: menos de 14 años cuando la confirmación no la autorizó un tutor (no hay a quién atribuírsela).
    """
    invitado = _bloquear(invitado)
    if not respuestas_service.puede_editar_edad(invitado):
        raise RespuestasError(409, {"motivo": "edad_no_editable",
                                    "error": respuestas_service.MENSAJE_EDAD_NO_EDITABLE})
    vigente = invitado.respuesta_vigente
    if edad < EDAD_CONSENTIMIENTO_PROPIO and vigente.consentimiento != "tutor":
        raise RespuestasError(400, {"edad": [mensaje_edad_sin_tutor()]})
    anterior = vigente.edad
    vigente.edad = edad
    vigente.save(update_fields=["edad"])
    invitado.edad = edad
    invitado.save(update_fields=["edad", "actualizado_en"])
    Pase.objects.filter(invitado=invitado, numero=1).update(edad=edad)
    logger.info("Corrección de la edad del invitado %s (respuesta %s: %s → %s) por el usuario %s desde %s",
                invitado.pk, vigente.pk, anterior, edad, getattr(usuario, "pk", None), ip)
    return invitado


@transaction.atomic
def editar(invitados, pk: int, datos, usuario=None, ip=None) -> Invitado:
    """
    Edición del panel (`PATCH /api/invitados/<id>/`), todo o nada. `invitados`: los que puede tocar quien llama; fuera
    de ellos, 404. Se bloquea la fila antes de leerla porque guardar la reescribe entera: con una copia anterior,
    devolvería a la lista (y a su mesa) a quien otro acaba de eliminar.
    400 con los errores por campo; 409 `sin_inscripcion`: "marcar como confirmado" la exige (el panel envía `estado`
    en cada edición). Una edad distinta de la guardada se corrige (`corregir_edad`) con el estado que el invitado tiene
    guardado, antes de aplicar lo demás (un `estado` en la misma edición es el cambio manual de siempre y queda encima).
    409 `invitado_anonimizado` si trae alguna de `CLAVES_PERSONALES`, aunque sea con el mismo valor: se rechaza entera.
    """
    invitado = get_object_or_404(invitados.select_for_update(), pk=pk)
    if hasattr(datos, "keys") and CLAVES_PERSONALES & set(datos):
        exigir_con_datos(invitado)
    serializer = InvitadoSerializer(invitado, data=datos, partial=True)
    if not serializer.is_valid():
        raise RespuestasError(400, serializer.errors)
    edad = serializer.validated_data.pop("edad", None)
    respuestas_service.exigir_inscripcion(serializer.instance, serializer.validated_data.get("estado"))
    if edad is not None:
        serializer.instance = corregir_edad(serializer.instance, edad, usuario=usuario, ip=ip)
    serializer.save()
    return Invitado.objects.get(pk=pk)  # sin el `tutor` en caché
