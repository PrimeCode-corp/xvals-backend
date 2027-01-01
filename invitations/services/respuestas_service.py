"""
Historial de respuestas como fuente de verdad (pedido del dueño). La respuesta que cuenta es
`Invitado.respuesta_vigente`; los campos de respuesta del invitado (estado, edad, alergias, mensaje, respondido_en,
canal_preferido, `Tutor`, pases) se recalculan desde ella con `aplicar_respuesta_vigente`, que usan la respuesta
pública (la nueva pasa a ser la vigente) y las acciones del panel:

- `limpiar` (`POST /api/invitados/<id>/limpiar-respuesta/`): sin vigente → pendiente, como si no hubiera contestado.
- `revertir` (`POST …/revertir-respuesta/`): la inmediatamente anterior a la vigente (por `creado_en`); sin vigente
  (recién limpiada), la más reciente.
- `restaurar` (`POST …/respuestas/<rid>/restaurar/`): cualquiera del historial.

Nada se borra del historial. Lo del registro (nombres, apellidos, documento, contacto, pases_asignados, notas,
fecha_nacimiento) y lo que el invitado completó en esos campos nunca se toca. Las acciones del panel invalidan los
OTP pendientes y los permisos emitidos antes (`respuesta_cambiada_en`, ver `invitacion_service.validar_permiso`).
Los cambios manuales de estado del panel (PATCH `estado`) no crean respuestas: valen hasta
la siguiente respuesta o acción sobre el historial, que deja el estado otra vez coherente con la vigente. Pasar a
`confirmado` a mano exige que haya inscripción (`exigir_inscripcion`).
"""
from django.db import transaction
from django.utils import timezone

from api.models import (
    Asistencia, CodigoVerificacion, EstadoInvitado, Invitado, Pase, RespuestaInvitado, Tutor, configuracion_panel,
)

MENSAJE_SIN_RESPUESTA = "Este invitado no tiene una respuesta vigente: no hay nada que limpiar."
MENSAJE_CANCELADO = "La invitación está cancelada: reactívala antes de cambiar su respuesta."
MENSAJE_INGRESO = ("El invitado ya registró su ingreso a la fiesta: no se puede dejar sin respuesta ni como "
                   "\"no asistirá\".")
MENSAJE_SIN_ANTERIOR = "No hay una respuesta anterior a la que volver."
MENSAJE_YA_VIGENTE = "Esa respuesta ya es la vigente."


class RespuestasError(Exception):
    def __init__(self, status: int, data: dict):
        super().__init__(str(data))
        self.status = status
        self.data = data


def _orden(respuesta):
    return (respuesta.creado_en, respuesta.id)


def historial(invitado: Invitado, con_autor: bool = False) -> list:
    """
    Todas sus respuestas, de la más reciente a la más antigua (usa el prefetch de `respuestas` si lo hay).
    `con_autor`: trae en la misma consulta al usuario del panel que registró cada una (`registrado_por`).
    """
    respuestas = invitado.respuestas.select_related("registrado_por") if con_autor else invitado.respuestas.all()
    return sorted(respuestas, key=_orden, reverse=True)


def anterior_para_revertir(invitado: Invitado, respuestas: list = None):
    """La que dejaría "Revertir": la anterior a la vigente o, sin vigente, la más reciente. None si no hay."""
    respuestas = historial(invitado) if respuestas is None else respuestas
    vigente_id = invitado.respuesta_vigente_id
    if vigente_id is None:
        return respuestas[0] if respuestas else None
    vigente = next((r for r in respuestas if r.id == vigente_id), None)
    if vigente is None:
        return None
    return next((r for r in respuestas if _orden(r) < _orden(vigente)), None)


def confirmacion_reutilizable(invitado: Invitado):
    """
    El último "sí" con datos (edad) hasta la vigente incluida: lo que reutiliza un "sí" sin formulario y lo que
    dice `datos_registrados`. None sin vigente (limpiada o sin responder). Un "no" posterior no lo borra.
    """
    respuestas, vigente = _historial_y_vigente(invitado)
    if vigente is None:
        return None
    return next((r for r in respuestas
                 if _orden(r) <= _orden(vigente) and r.asistencia == Asistencia.SI and r.edad is not None), None)


def _historial_y_vigente(invitado: Invitado) -> tuple:
    """`(historial, vigente | None)`. La vigente se busca en el historial: con el prefetch de la lista no consulta."""
    if invitado.respuesta_vigente_id is None:
        return [], None
    respuestas = historial(invitado)
    return respuestas, next((r for r in respuestas if r.id == invitado.respuesta_vigente_id), None)


# --- Inscripción: el "sí" con los datos del formulario (edad, consentimiento…), lo registre el invitado en su
# invitación o el anfitrión en el panel (`inscripcion_service`)

MENSAJE_SIN_INSCRIPCION = ("Este invitado aún no tiene su inscripción: regístrala con «Inscribir» antes de marcarlo "
                           "como confirmado.")
MENSAJE_YA_INSCRITO = "Este invitado ya está confirmado con su inscripción registrada."


def inscripcion_registrada(invitado: Invitado) -> bool:
    """Tiene una confirmación con datos que vale hoy (`confirmacion_reutilizable`): se le puede marcar confirmado."""
    return confirmacion_reutilizable(invitado) is not None


def ya_inscrito(invitado: Invitado) -> bool:
    """Confirmado y su respuesta vigente es un "sí" con datos: no hay nada que inscribir."""
    _, vigente = _historial_y_vigente(invitado)
    return (invitado.estado == EstadoInvitado.CONFIRMADO and vigente is not None
            and vigente.asistencia == Asistencia.SI and vigente.edad is not None)


def puede_inscribir(invitado: Invitado) -> bool:
    """`POST …/inscribir/` no respondería 409 (`cancelado` | `ya_inscrito` | `invitado_anonimizado`)."""
    return (invitado.estado != EstadoInvitado.CANCELADO and not invitado.anonimizado_en
            and not ya_inscrito(invitado))


MENSAJE_EDAD_NO_EDITABLE = ("La edad solo se puede corregir a un invitado confirmado con su inscripción registrada: "
                            "regístrala con «Inscribir».")


def puede_editar_edad(invitado: Invitado) -> bool:
    """
    El panel puede corregirle la edad (`PATCH /api/invitados/<id>/ {edad}`, `inscripcion_service.corregir_edad`):
    solo a quien está confirmado y su respuesta vigente es un "sí" con edad. A los demás la edad se la da la
    inscripción o su propia respuesta.
    """
    return ya_inscrito(invitado)


def exigir_inscripcion(invitado, estado_nuevo) -> None:
    """
    "Marcar como confirmado" a mano exige la inscripción (pedido del dueño): 409 `sin_inscripcion` si el cambio
    lleva a `confirmado` a alguien que no lo estaba y no tiene inscripción. `invitado=None`: se está creando.
    No es retroactivo: quien ya está confirmado se puede seguir editando.
    """
    if estado_nuevo != EstadoInvitado.CONFIRMADO:
        return
    if invitado is not None and (invitado.estado == EstadoInvitado.CONFIRMADO or inscripcion_registrada(invitado)):
        return
    raise RespuestasError(409, {"motivo": "sin_inscripcion", "error": MENSAJE_SIN_INSCRIPCION})


def aplicar_respuesta_vigente(invitado: Invitado, desde_panel: bool = True) -> Invitado:
    """
    Recalcula desde `respuesta_vigente` los campos de respuesta del invitado (ya bloqueado con select_for_update),
    su `Tutor` y sus pases, y guarda. "sí" → confirmado, tutor y pase 1 del titular; "no" o sin vigente →
    rechazado / pendiente, sin tutor ni pase 1 (sin ingreso). Un campo de respuesta inactivo en Ajustes (alergias,
    mensaje) no se toca. `canal_preferido` = el canal por el que salió la confirmación de la vigente (la respuesta
    pública lo ajusta a lo que eligió el invitado).
    Acompañantes (pases 2..N) y `pases_confirmados` los gestiona el panel: con "sí" quedan como estaban; con "no"
    o sin vigente, las acciones del panel (`desde_panel`) los dejan en 0 y sin pases (salvo los que ya ingresaron),
    mientras que la respuesta pública, como siempre, solo quita el pase 1.
    """
    vigente = invitado.respuesta_vigente
    config = configuracion_panel(invitado.evento_id)
    asiste = vigente is not None and vigente.asistencia == Asistencia.SI

    if vigente is None:
        invitado.estado = EstadoInvitado.PENDIENTE
    else:
        invitado.estado = EstadoInvitado.CONFIRMADO if asiste else EstadoInvitado.RECHAZADO
    invitado.edad = vigente.edad if asiste else None
    if config.respuesta_activo("alergias"):
        invitado.restricciones_alimentarias = vigente.alergias if asiste else ""
    if config.respuesta_activo("mensaje"):
        invitado.mensaje_para_quinceanera = vigente.mensaje if vigente else ""
    invitado.respondido_en = vigente.creado_en if vigente else None
    invitado.canal_preferido = vigente.canal_confirmacion if vigente else None
    if not asiste and desde_panel:
        invitado.pases_confirmados = 0
    invitado.save()

    if asiste:
        Tutor.objects.update_or_create(invitado=invitado, defaults={
            "consentimiento": True, "consentimiento_en": vigente.creado_en,
            "parentesco": vigente.tutor_parentesco, "nombre": vigente.tutor_nombre, "dni": vigente.tutor_dni,
        })
        Pase.objects.update_or_create(invitado=invitado, numero=1, defaults={
            "es_titular": True, "nombre_completo": invitado.nombre_completo, "dni": invitado.dni,
            "edad": invitado.edad,
        })
    else:
        Tutor.objects.filter(invitado=invitado).delete()
        pases = invitado.pases.filter(ingreso_en__isnull=True)
        (pases if desde_panel else pases.filter(numero=1)).delete()
    return invitado


def _cambiar_vigente(invitado: Invitado, nueva) -> Invitado:
    """Pone `nueva` (o None) como vigente desde el panel, recalcula e invalida OTP y permisos anteriores."""
    if invitado.estado == EstadoInvitado.CANCELADO:
        raise RespuestasError(409, {"motivo": "cancelado", "error": MENSAJE_CANCELADO})
    asiste = nueva is not None and nueva.asistencia == Asistencia.SI
    if not asiste and invitado.pases.filter(ingreso_en__isnull=False).exists():
        raise RespuestasError(409, {"motivo": "ingreso_registrado", "error": MENSAJE_INGRESO})
    invitado.respuesta_vigente = nueva
    invitado.respuesta_cambiada_en = timezone.now()
    aplicar_respuesta_vigente(invitado)
    CodigoVerificacion.objects.filter(invitado=invitado, usado=False).update(usado=True)
    return Invitado.objects.get(pk=invitado.pk)  # sin el `tutor` en caché


def _bloquear(invitado: Invitado) -> Invitado:
    # Sin select_related: `respuesta_vigente` es nullable (LEFT JOIN) y PostgreSQL no admite FOR UPDATE sobre ese lado
    return Invitado.objects.select_for_update().get(pk=invitado.pk)


@transaction.atomic
def limpiar(invitado: Invitado) -> Invitado:
    invitado = _bloquear(invitado)
    if invitado.respuesta_vigente_id is None:
        raise RespuestasError(409, {"motivo": "sin_respuesta", "error": MENSAJE_SIN_RESPUESTA})
    return _cambiar_vigente(invitado, None)


@transaction.atomic
def revertir(invitado: Invitado) -> Invitado:
    invitado = _bloquear(invitado)
    anterior = anterior_para_revertir(invitado)
    if anterior is None:
        raise RespuestasError(409, {"motivo": "sin_anterior", "error": MENSAJE_SIN_ANTERIOR})
    return _cambiar_vigente(invitado, anterior)


@transaction.atomic
def restaurar(invitado: Invitado, respuesta_id: int) -> Invitado:
    invitado = _bloquear(invitado)
    respuesta = RespuestaInvitado.objects.filter(invitado=invitado, pk=respuesta_id).first()
    if respuesta is None:
        raise RespuestasError(404, {"error": "La respuesta no existe o no es de este invitado."})
    if invitado.respuesta_vigente_id == respuesta.id:
        raise RespuestasError(409, {"motivo": "ya_vigente", "error": MENSAJE_YA_VIGENTE})
    return _cambiar_vigente(invitado, respuesta)
