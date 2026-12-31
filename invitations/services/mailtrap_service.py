"""
Composición de los correos de invitación, de confirmación y de avisos (plantillas `emails/…`, registro en `Envio`).
El transporte (credenciales y llamada a Mailtrap) está en `messaging/services/correo_transporte.py`.
"""
from django.conf import settings
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.utils import timezone

from api.models import Envio, EstadoEnvio, Canal
from messaging.services.correo_transporte import ESPERA, _mensaje_error, _post_mailtrap, obtener_credenciales
from invitations.services.enlaces import enlace_invitacion
from invitations.services.salida import bloqueo_de_salida


# Solo si un evento quedara sin nombre (la API lo exige): "XV de la quinceañera"
NOMBRE_QUINCEANERA_DEFECTO = "la quinceañera"


def _registrar_fallo(invitado, destino: str, codigo: str, detalle: str) -> dict:
    envio = Envio.objects.create(
        invitado=invitado,
        canal=Canal.CORREO,
        destino=destino or "Sin correo",
        estado=EstadoEnvio.FALLIDO,
        error_codigo=codigo,
        error_detalle=detalle,
        intentos=1,
    )
    return {"success": False, "envio_id": envio.id, "error": detalle, "code": codigo}


# Ancho útil del título en el correo (tarjeta de 542 px menos márgenes) y en un celular de 320 px
ANCHO_TITULO_PX = 470
ANCHO_TITULO_MOVIL_PX = 250
# Ancho promedio de una letra en "em". Pinyon Script es angosta, pero si el cliente no carga la fuente
# usa Georgia, que es más ancha: con 0.52 cabe en una línea con cualquiera de las dos.
ANCHO_LETRA_EM = 0.52


def tamano_nombre(nombre: str) -> tuple[int, int]:
    """
    Tamaño (px) del nombre de la quinceañera para que siempre quepa en UNA línea:
    (escritorio, celular). Los correos no admiten JavaScript ni CSS de "ajustar al ancho",
    así que se calcula aquí según la cantidad de letras.
    """
    letras = max(len((nombre or "").strip()), 1)
    escritorio = int(ANCHO_TITULO_PX / (ANCHO_LETRA_EM * letras))
    movil = int(ANCHO_TITULO_MOVIL_PX / (ANCHO_LETRA_EM * letras))
    # Mínimos bajos para que incluso un nombre muy largo quepa (hasta ~45 letras)
    return max(14, min(42, escritorio)), max(11, min(36, movil))


def construir_contenido_invitacion(invitado, base_url: str | None = None) -> dict:
    """Arma asunto, HTML y texto plano de la invitación (plantillas emails/invitacion.*)."""
    evento = invitado.evento
    contexto = {
        "invitado": invitado,
        "evento": evento,
        "nombre_quinceanera": (evento.nombre_quinceanera if evento else None) or NOMBRE_QUINCEANERA_DEFECTO,
        "enlace_confirmacion": enlace_invitacion(invitado, base_url),
        "imagen_cabecera": settings.CORREO_IMAGEN_CABECERA_URL,
    }
    contexto["nombre_px"], contexto["nombre_px_movil"] = tamano_nombre(contexto["nombre_quinceanera"])
    return {
        "subject": f"{contexto['nombre_quinceanera']} 👑 te invita a sus XV años ✨",
        "html": render_to_string("emails/invitacion.html", contexto),
        "text": render_to_string("emails/invitacion.txt", contexto),
    }


def construir_contenido_confirmacion(invitado, resumen: dict) -> dict:
    """Correo de confirmación con el diseño de la invitación y los datos registrados (`resumen_respuesta`)."""
    quinceanera = resumen.get("quinceanera") or NOMBRE_QUINCEANERA_DEFECTO
    nombre_px, nombre_px_movil = tamano_nombre(quinceanera)
    asiste = resumen.get("asiste", False)
    contexto = {
        "invitado": invitado,
        "nombre_quinceanera": quinceanera,
        "nombre_px": nombre_px,
        "nombre_px_movil": nombre_px_movil,
        "asiste": asiste,
        "titulo": "Asistencia confirmada" if asiste else "Tu respuesta",
        "mensaje_principal": resumen.get("mensaje_principal", ""),
        "datos": resumen.get("datos", []),
        "aviso_pases": resumen.get("cierre", ""),
        "enlace_invitacion": resumen.get("enlace") or enlace_invitacion(invitado),
    }
    asunto = (f"✨ Asistencia confirmada — XV de {quinceanera}" if asiste
              else f"Tu respuesta — XV de {quinceanera}")
    return {
        "subject": asunto,
        "html": render_to_string("emails/confirmacion.html", contexto),
        "text": render_to_string("emails/confirmacion.txt", contexto),
    }


def _construir_aviso(plantilla: str, asunto: str, resumen: dict) -> dict:
    nombre_px, nombre_px_movil = tamano_nombre(resumen["quinceanera"])
    contexto = {**resumen, "nombre_quinceanera": resumen["quinceanera"], "nombre_px": nombre_px,
                "nombre_px_movil": nombre_px_movil}
    return {
        "subject": f"{asunto} — XV de {resumen['quinceanera']}",
        "html": render_to_string(f"emails/{plantilla}.html", contexto),
        "text": render_to_string(f"emails/{plantilla}.txt", contexto),
    }


def construir_contenido_invitacion_cancelada(resumen: dict) -> dict:
    """Aviso "invitación cancelada" (`avisos_service.resumen_aviso`). Sin ningún enlace (pedido del dueño)."""
    return _construir_aviso("invitacion_cancelada", "Invitación cancelada", resumen)


def construir_contenido_datos_actualizados(resumen: dict) -> dict:
    """Aviso "datos actualizados" (`avisos_service.resumen_aviso`), con los datos y el enlace."""
    return _construir_aviso("datos_actualizados", "Datos actualizados", resumen)


def enviar_invitacion_correo(invitado, base_url: str | None = None, lote=None, espera=ESPERA) -> dict:
    """
    Envía la invitación al correo del participante y registra el intento en `Envio`
    (canal=correo; el message_id de Mailtrap queda en `proveedor_id`). Si no se sabe si salió (`dudoso`), el `Envio` se
    queda `en_cola` con su error.
    """
    bloqueo = bloqueo_de_salida(invitado, con_enlace=True)
    if bloqueo:
        return bloqueo
    correo = (invitado.correo or "").strip()

    cred = obtener_credenciales()
    if cred.faltantes:
        return _registrar_fallo(invitado, correo, "CONFIG_MISSING", _mensaje_error(cred))

    try:
        validate_email(correo)
    except ValidationError:
        return _registrar_fallo(
            invitado, correo, "INVALID_EMAIL",
            "El participante no tiene un correo electrónico válido."
        )

    contenido = construir_contenido_invitacion(invitado, base_url)
    payload = {
        "from": {"email": cred.sender_email, "name": cred.sender_name},
        # Sin nombre (lo completa el invitado al confirmar) no se manda `name` vacío
        "to": [{"email": correo, **({"name": invitado.nombre_completo} if invitado.nombre_completo else {})}],
        "subject": contenido["subject"],
        "html": contenido["html"],
        "text": contenido["text"],
        "category": "invitacion",
    }

    envio = Envio.objects.create(
        invitado=invitado,
        canal=Canal.CORREO,
        destino=correo,
        lote=lote,
        estado=EstadoEnvio.EN_COLA,
        intentos=1,
    )

    resultado = _post_mailtrap(cred, payload, espera)
    if resultado["success"]:
        envio.estado = EstadoEnvio.ENVIADO
        envio.proveedor_id = resultado["message_id"]
        envio.enviado_en = timezone.now()
        envio.save()
        return {
            "success": True,
            "envio_id": envio.id,
            "message_id": resultado["message_id"],
            "sandbox": cred.use_sandbox,
            "message": f"Correo enviado a {correo}",
        }

    dudoso = bool(resultado.get("dudoso"))
    envio.estado = EstadoEnvio.EN_COLA if dudoso else EstadoEnvio.FALLIDO
    envio.error_codigo = resultado["code"]
    envio.error_detalle = resultado["error"]
    envio.save()
    return {**resultado, "envio_id": envio.id}
