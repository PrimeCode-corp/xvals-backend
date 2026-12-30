"""
"Pedir datos faltantes" (`POST /api/invitados/pedir-datos/`): a los participantes con el aviso "Faltan datos"
(`filtro_incompletos`) se les envía el enlace a `/i/<token>/datos`, donde lo completan tras verificar su
código. Por cada participante sale un correo "Completa tus datos" (`emails/datos_faltantes.*`), sin `Envio`; quien no
tiene correo se omite (`omitidos_sin_contacto`). Sin `invitado_ids` van todos los incompletos con invitación vigente. Quien respondió
que no asistirá nunca recibe nada (tampoco por `invitado_ids`): se cuenta en `omitidos_no_asistiran`. El
pendiente tampoco (`Q_SIN_AVISO`: todo lo vacío se le pide al confirmar): `omitidos_sin_responder`. Solo se
envía a confirmados con algún obligatorio vacío.
"""
from django.template.loader import render_to_string

from api.models import Canal, EstadoInvitado, Invitado, configuracion_panel
from invitations.serializers import ETIQUETAS_CAMPO
from invitations.services.salida import bloqueo_de_salida, validar_canal
from invitations.services.enlaces import enlace_completar_datos
from messaging.services.correo_transporte import enviar_correo_simple
from invitations.services.envio_masivo_service import Q_CANCELADOS
from invitations.services.mailtrap_service import NOMBRE_QUINCEANERA_DEFECTO, tamano_nombre

def contenido_correo(invitado, faltantes: list) -> dict:
    evento = invitado.evento
    quinceanera = (evento.nombre_quinceanera if evento else None) or NOMBRE_QUINCEANERA_DEFECTO
    contexto = {
        "invitado": invitado,
        "nombre_quinceanera": quinceanera,
        "faltantes": [ETIQUETAS_CAMPO[c] for c in faltantes],
        "enlace": enlace_completar_datos(invitado),
    }
    contexto["nombre_px"], contexto["nombre_px_movil"] = tamano_nombre(quinceanera)
    return {
        "asunto": f"Completa tus datos — XV de {quinceanera}",
        "html": render_to_string("emails/datos_faltantes.html", contexto),
        "texto": render_to_string("emails/datos_faltantes.txt", contexto),
    }


def pedir_datos_faltantes(evento, datos) -> dict:
    """400 (`salida.CanalNoDisponible`) si piden otro canal."""
    validar_canal(datos.get("canal"))
    config = configuracion_panel(evento.pk)

    ids = datos.get("invitado_ids") or []
    if ids:
        pedidos = Invitado.objects.filter(evento=evento, id__in=ids)
        cancelados = pedidos.filter(Q_CANCELADOS).count()
        seleccion = pedidos.exclude(Q_CANCELADOS)
    else:
        cancelados = 0
        seleccion = Invitado.objects.filter(evento=evento).exclude(Q_CANCELADOS)
    invitados = seleccion.filter(config.filtro_incompletos())
    # Quien tiene obligatorios vacíos pero no el aviso del panel no recibe nada (aunque venga en `invitado_ids`) y
    # se cuenta aparte: quien no asistirá y el pendiente (todo lo vacío se le pide al confirmar)
    con_vacios = seleccion.filter(config.filtro_vacios()).exclude(config.filtro_incompletos())
    no_asistiran = con_vacios.filter(config.Q_NO_ASISTIRA).count()
    sin_responder = con_vacios.filter(estado=EstadoInvitado.PENDIENTE).count()

    detalles, enviados, fallidos, sin_contacto = [], 0, 0, 0
    for invitado in invitados.select_related("evento").order_by("id"):
        faltantes = config.datos_faltantes(invitado)
        if not (invitado.correo or "").strip():
            sin_contacto += 1
            continue
        bloqueo = bloqueo_de_salida(invitado)
        if bloqueo:
            resultado = bloqueo
        else:
            contenido = contenido_correo(invitado, faltantes)
            resultado = enviar_correo_simple(invitado.correo, contenido["asunto"], contenido["texto"],
                                             html=contenido["html"], nombre=invitado.nombre_completo,
                                             categoria="datos_faltantes")
        ok = bool(resultado.get("success"))
        enviados += ok
        fallidos += not ok
        detalles.append({"invitado_id": invitado.id, "nombre": invitado.nombre_completo, "canal": Canal.CORREO,
                         "faltantes": faltantes, "resultado": resultado})

    return {
        "total_procesados": len(detalles),
        "enviados_exitosos": enviados,
        "fallidos": fallidos,
        "omitidos_sin_contacto": sin_contacto,
        "omitidos_no_asistiran": no_asistiran,  # siempre presente (0 si no hay): faltan datos, pero no asistirán
        "omitidos_sin_responder": sin_responder,  # siempre presente: pendiente con vacíos (los da al confirmar)
        "omitidos_cancelados": cancelados,  # siempre presente: cancelados o anulados en `invitado_ids`
        "canal": Canal.CORREO,
        "detalles": detalles,
    }
