"""
Registro de la respuesta de un invitado **desde el panel** (RF-026, RF-027, RF-028): sincroniza
todos los pases. Los datos llegan ya validados por `ConfirmacionInvitadoSerializer`.
La invitación pública usa `invitacion_service.registrar_respuesta_publica`, que solo toca el
pase del titular y nunca borra acompañantes.
"""
from datetime import date

from django.db import transaction
from django.utils import timezone

from api.models import Invitado, Pase, EstadoInvitado, Tutor
from invitations.services.respuestas_service import MENSAJE_CANCELADO, RespuestasError, exigir_inscripcion


def calcular_edad(fecha_nacimiento, hoy=None):
    if not fecha_nacimiento:
        return None
    hoy = hoy or date.today()
    return hoy.year - fecha_nacimiento.year - (
        (hoy.month, hoy.day) < (fecha_nacimiento.month, fecha_nacimiento.day)
    )


@transaction.atomic
def registrar_respuesta_invitado(invitado: Invitado, datos: dict) -> Invitado:
    """
    Guarda la respuesta (confirmado / rechazado) y sincroniza los pases:
    el titular ocupa el pase 1 y los acompañantes los pases 2..N.
    Nunca se confirman más pases que el del titular + los extra (`pases_totales`). 409 si está cancelado, o si
    pasaría a confirmado sin tener su inscripción (`sin_inscripcion`; a quien ya está confirmado se le sigue
    editando).
    """
    invitado = Invitado.objects.select_for_update().get(pk=invitado.pk)
    if invitado.estado == EstadoInvitado.CANCELADO:
        raise RespuestasError(409, {"motivo": "cancelado", "error": MENSAJE_CANCELADO})
    exigir_inscripcion(invitado, datos["estado"])
    ahora = timezone.now()

    invitado.estado = datos["estado"]
    invitado.respondido_en = ahora
    mensaje = (datos.get("mensaje") or "").strip()
    if mensaje:
        invitado.mensaje_para_quinceanera = mensaje

    if datos["estado"] == EstadoInvitado.RECHAZADO:
        invitado.pases_confirmados = 0
        invitado.save()
        invitado.pases.filter(ingreso_en__isnull=True).delete()
        return invitado

    pases = min(datos["pases_confirmados"], invitado.pases_totales)
    invitado.pases_confirmados = pases
    # El documento del titular lo registra el anfitrión: la confirmación no lo cambia
    invitado.fecha_nacimiento = datos["fecha_nacimiento"]
    invitado.edad = calcular_edad(datos["fecha_nacimiento"])
    invitado.restricciones_alimentarias = (datos.get("restricciones_alimentarias") or "").strip()
    invitado.save()
    tutor, _ = Tutor.objects.get_or_create(invitado=invitado)
    if not tutor.consentimiento:
        tutor.consentimiento = True
        tutor.consentimiento_en = ahora
        tutor.save(update_fields=["consentimiento", "consentimiento_en"])

    # Pase 1: titular
    Pase.objects.update_or_create(
        invitado=invitado, numero=1,
        defaults={
            "es_titular": True,
            "nombre_completo": invitado.nombre_completo,
            "dni": invitado.dni,
            "fecha_nacimiento": invitado.fecha_nacimiento,
            "edad": invitado.edad,
        },
    )

    # Pases 2..N: acompañantes (datos opcionales)
    acompanantes = (datos.get("acompanantes") or [])[: pases - 1]
    for indice in range(pases - 1):
        acomp = acompanantes[indice] if indice < len(acompanantes) else {}
        fecha_nac = acomp.get("fecha_nacimiento")
        defaults = {
            "es_titular": False,
            "nombre_completo": (acomp.get("nombre_completo") or "").strip(),
            "dni": acomp.get("dni") or "",
            "fecha_nacimiento": fecha_nac,
            "edad": calcular_edad(fecha_nac) if fecha_nac else acomp.get("edad"),
        }
        if acomp.get("dni") is None and "dni" in acomp:
            # DNI desactivado en el panel (el serializer lo deja en None): se conserva el que ya tenía
            del defaults["dni"]
        Pase.objects.update_or_create(invitado=invitado, numero=indice + 2, defaults=defaults)

    # Si redujo la cantidad de pases, liberar los sobrantes (sin tocar los ya usados en puerta)
    invitado.pases.filter(numero__gt=pases, ingreso_en__isnull=True).delete()
    return invitado
