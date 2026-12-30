"""
Lo que sale por WhatsApp con la API oficial de Meta: el código de respaldo (OTP) y el chat directo (`MensajeChat`, apagado
con `CHAT_ACTIVO`). Todo lo demás va por correo (pedido del dueño). Los cuerpos de las plantillas de invitación,
confirmación y avisos siguen aquí porque los usa el comando `plantilla_waba`; ya no se envían. El transporte está en
`messaging/services/whatsapp_transporte.py`; `enviar_mensaje_texto_directo` hace su propio `requests.post` a Meta.
"""
import logging

import requests
from django.conf import settings
from api.models import ConfiguracionWABA, EstadoEnvio, MensajeChat, RemitenteMensaje
from invitations.services.salida import bloqueo_de_salida
from messaging.services.whatsapp_transporte import META_GRAPH_URL, _enviar_plantilla
from common.services.utilidades import normalizar_telefono_e164

logger = logging.getLogger(__name__)


def nombre_saludo(invitado) -> str:
    """Primer nombre + apellido paterno: 'Jhosep Gómez' (o un saludo genérico si aún no tiene nombre)."""
    primero = (invitado.nombres or "").split()
    nombre = " ".join(p for p in ((primero[0] if primero else ""), invitado.ap_paterno or "") if p)
    return nombre or invitado.saludo


# Diseño actual de la invitación (el que definió el cliente: 👑 … ✨ 👑🌸).
# Sin mencionar el código de verificación: Meta lo clasifica como AUTHENTICATION (INCORRECT_CATEGORY).
CUERPO_INVITACION_CORONA = (
    "👑 XV de {{1}} — Invitación Oficial 👑\n\n"
    "Hola, {{2}} ✨\n\n"
    "{{3}} está por cumplir quince años y quiere que seas parte de su cuento. 👑🌸\n\n"
    "Toca *Confirmar asistencia* para que reservemos tu lugar en su gran noche.\n\n"
    "Si el botón no funciona, abre este enlace:\n{{4}}\n\n"
    "_Este enlace es personal: por favor, no lo compartas._"
)


def enviar_mensaje_texto_directo(invitado, texto: str, config=None) -> dict:
    """
    Envía un mensaje de texto libre directamente al WhatsApp del participante vía Meta Cloud API.
    Endpoint: POST https://graph.facebook.com/v21.0/{phone_number_id}/messages
    """
    bloqueo = bloqueo_de_salida(invitado)
    if bloqueo:
        return bloqueo
    if not config:
        config = ConfiguracionWABA.objects.first()

    if not config or not config.phone_number_id or not config.access_token:
        msg = MensajeChat.objects.create(
            invitado=invitado,
            remitente=RemitenteMensaje.ANFITRION,
            texto=texto,
            tipo="texto",
            estado=EstadoEnvio.FALLIDO,
            error_detalle="WABA no configurado."
        )
        return {
            "success": False,
            "error": "Credenciales de Meta WABA no configuradas.",
            "mensaje_id": msg.id,
            "mensaje": {
                "id": msg.id,
                "remitente": msg.remitente,
                "texto": msg.texto,
                "estado": msg.estado,
                "error_detalle": msg.error_detalle,
                "creado_en": msg.creado_en.isoformat()
            }
        }

    telefono_e164 = normalizar_telefono_e164(invitado.telefono)
    if not telefono_e164:
        msg = MensajeChat.objects.create(
            invitado=invitado,
            remitente=RemitenteMensaje.ANFITRION,
            texto=texto,
            tipo="texto",
            estado=EstadoEnvio.FALLIDO,
            error_detalle="Número de teléfono no válido."
        )
        return {
            "success": False,
            "error": "Número de teléfono no válido para WhatsApp.",
            "mensaje_id": msg.id,
            "mensaje": {
                "id": msg.id,
                "remitente": msg.remitente,
                "texto": msg.texto,
                "estado": msg.estado,
                "error_detalle": msg.error_detalle,
                "creado_en": msg.creado_en.isoformat()
            }
        }

    url = f"{META_GRAPH_URL}/{config.phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {config.access_token}",
        "Content-Type": "application/json"
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": telefono_e164,
        "type": "text",
        "text": {
            "preview_url": True,
            "body": texto
        }
    }

    try:
        response = requests.post(url, headers=headers, json=payload, timeout=15)
        res_data = response.json()

        if response.status_code in (200, 201) and "messages" in res_data:
            wamid = res_data["messages"][0]["id"]
            msg = MensajeChat.objects.create(
                invitado=invitado,
                remitente=RemitenteMensaje.ANFITRION,
                texto=texto,
                tipo="texto",
                proveedor_id=wamid,
                estado=EstadoEnvio.ENVIADO
            )
            return {
                "success": True,
                "wamid": wamid,
                "mensaje_id": msg.id,
                "mensaje": {
                    "id": msg.id,
                    "remitente": msg.remitente,
                    "texto": msg.texto,
                    "proveedor_id": msg.proveedor_id,
                    "estado": msg.estado,
                    "creado_en": msg.creado_en.isoformat()
                }
            }
        else:
            err = res_data.get("error", {})
            msg = MensajeChat.objects.create(
                invitado=invitado,
                remitente=RemitenteMensaje.ANFITRION,
                texto=texto,
                tipo="texto",
                estado=EstadoEnvio.FALLIDO,
                error_detalle=err.get("message", response.text)
            )
            return {
                "success": False,
                "mensaje_id": msg.id,
                "error": err.get("message", "Error devuelto por Meta"),
                "raw": res_data,
                "mensaje": {
                    "id": msg.id,
                    "remitente": msg.remitente,
                    "texto": msg.texto,
                    "estado": msg.estado,
                    "error_detalle": msg.error_detalle,
                    "creado_en": msg.creado_en.isoformat()
                }
            }
    except requests.exceptions.RequestException as e:
        msg = MensajeChat.objects.create(
            invitado=invitado,
            remitente=RemitenteMensaje.ANFITRION,
            texto=texto,
            tipo="texto",
            estado=EstadoEnvio.FALLIDO,
            error_detalle=str(e)
        )
        return {
            "success": False,
            "mensaje_id": msg.id,
            "error": f"Error de red: {str(e)}",
            "mensaje": {
                "id": msg.id,
                "remitente": msg.remitente,
                "texto": msg.texto,
                "estado": msg.estado,
                "error_detalle": msg.error_detalle,
                "creado_en": msg.creado_en.isoformat()
            }
        }


# Plantilla de autenticación del código OTP, creada en WhatsApp Manager (no con `plantilla_waba`). Estructura
# leída de Meta el 2026-12-07 (`GET {waba_id}/message_templates?name=codigo_verificacion`): AUTHENTICATION,
# idioma es_PE, vigencia del mensaje 600 s.
#   BODY    "Tu código de verificación es *{{1}}*. Por tu seguridad, no lo compartas."   {{1}} = código
#   BUTTONS URL "Copiar código" → https://www.whatsapp.com/otp/code/?otp_type=COPY_CODE&code=otp{{1}}   {{1}} = código
PLANTILLA_OTP_DEFECTO = "codigo_verificacion"
IDIOMA_OTP_DEFECTO = "es_PE"


def componentes_otp(codigo: str) -> list:
    """Componentes de la plantilla de autenticación: el código va en el cuerpo y en el botón "Copiar código"."""
    return [
        {"type": "body", "parameters": [{"type": "text", "text": codigo}]},
        {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": codigo}]},
    ]


def enviar_codigo_otp_waba(invitado, codigo: str, config=None) -> dict:
    """
    Envía el código OTP por WhatsApp con la API oficial de Meta: plantilla de autenticación
    `ConfiguracionWABA.plantilla_otp` (`codigo_verificacion`) en el idioma `WABA_OTP_IDIOMA` (es_PE; no es el
    `language_code` de la invitación). No usa la API de Prime Code ni registra `Envio`.
    Devuelve {"success", "wamid"} o {"success": False, "error", "code"}. El código nunca se registra en logs.
    """
    config = config or ConfiguracionWABA.objects.first()
    plantilla = ((config.plantilla_otp if config else "") or "").strip() or PLANTILLA_OTP_DEFECTO
    idioma = (getattr(settings, "WABA_OTP_IDIOMA", "") or "").strip() or IDIOMA_OTP_DEFECTO
    resultado = _enviar_plantilla(invitado.telefono, plantilla, componentes_otp(codigo), config, idioma=idioma)
    if not resultado.get("success"):
        logger.info("Meta rechazó el OTP (%s, %s, %s)", plantilla, idioma, resultado.get("code"))
    return resultado


# Plantilla de confirmación de respuesta (la crea `plantilla_waba crear --formato confirmacion`).
# Cuerpo: {{1}} quinceañera, {{2}} saludo, {{3}} mensaje principal, {{4}} nombre, {{5}} respuesta, {{6}} edad,
# {{7}} alergias, {{8}} mensaje para la quinceañera, {{9}} cierre (aviso de pases / agradecimiento).
# Botón URL dinámico {{1}} = token (Ver mi invitación). Sin "código": Meta lo clasifica como AUTHENTICATION.
CUERPO_CONFIRMACION = (
    "✨ Confirmación — XV de {{1}} ✨\n\n"
    "Hola, {{2}} 👑\n\n"
    "{{3}}\n\n"
    "*Tus datos registrados*\n"
    "👤 Nombre: {{4}}\n"
    "📝 Respuesta: {{5}}\n"
    "🎂 Edad: {{6}}\n"
    "🍽️ Alergias o restricciones: {{7}}\n"
    "💌 Mensaje para la quinceañera: {{8}}\n\n"
    "{{9}}\n\n"
    "Si necesitas corregir algún dato, vuelve a abrir tu invitación con el botón de abajo."
)


PIE_WHATSAPP = "XVals · Tus quince, a tu ritmo"
AVISO_PASES_WHATSAPP = "Tu invitación es personal y válida solo para ti: no incluye pases adicionales ni acompañantes."

# Diseño actual de la confirmación (el que definió el cliente: 👑 … ✨ 👤 📝 🎂 🍽️ 💌). Meta no admite líneas
# condicionales ni saltos de línea en los parámetros, y la de "asistiré" lleva la línea 👑🌸 y el aviso de pases,
# así que "Asistiré" y "No podré asistir" son dos plantillas hermanas. La API de texto de Prime Code usa estos
# mismos cuerpos y cambia "con el botón de abajo." por "aquí:" + el enlace.
CUERPO_CONFIRMACION_ASISTE = (
    "👑 XV de {{1}} — Confirmación 👑\n\n"
    "Hola, {{2}} ✨\n\n"
    "Registramos tu asistencia a los XV de {{3}}. ¡Te esperamos!\n"
    "👑🌸\n\n"
    "*Tus datos registrados*\n"
    "👤 Nombre: {{4}}\n"
    "📝 Respuesta: Asistiré\n"
    "🎟️ Pases extra: {{5}}\n"
    "🎂 Edad: {{6}}\n"
    "🍽️ Alergias o restricciones: {{7}}\n"
    "💌 Mensaje para la quinceañera: {{8}}\n\n"
    f"{AVISO_PASES_WHATSAPP}\n\n"
    "Si necesitas corregir algún dato, vuelve a abrir tu invitación con el botón de abajo."
)
CAMPOS_CONFIRMACION_ASISTE = ("quinceanera", "saludo", "quinceanera", "nombre", "pases_extra", "edad", "alergias",
                              "mensaje")

CUERPO_CONFIRMACION_NO_ASISTE = (
    "👑 XV de {{1}} — Confirmación 👑\n\n"
    "Hola, {{2}} ✨\n\n"
    "Registramos que no podrás asistir a los XV de {{3}}. ¡Gracias por avisarnos!\n\n"
    "*Tus datos registrados*\n"
    "👤 Nombre: {{4}}\n"
    "📝 Respuesta: No podré asistir\n"
    "🎟️ Pases extra: —\n"
    "🎂 Edad: —\n"
    "🍽️ Alergias o restricciones: —\n"
    "💌 Mensaje para la quinceañera: {{5}}\n\n"
    "Si cambias de opinión, vuelve a abrir tu invitación para actualizar tu respuesta.\n\n"
    "Si necesitas corregir algún dato, vuelve a abrir tu invitación con el botón de abajo."
)
CAMPOS_CONFIRMACION_NO_ASISTE = ("quinceanera", "saludo", "quinceanera", "nombre", "mensaje")

# Versión anterior, sin "Pases extra" (aprobada en Meta como confirmacion_si_xv / confirmacion_no_xv)
CUERPO_CONFIRMACION_ASISTE_V1 = (CUERPO_CONFIRMACION_ASISTE.replace("🎟️ Pases extra: {{5}}\n", "")
                                 .replace("{{6}}", "{{5}}").replace("{{7}}", "{{6}}").replace("{{8}}", "{{7}}"))
CAMPOS_CONFIRMACION_ASISTE_V1 = ("quinceanera", "saludo", "quinceanera", "nombre", "edad", "alergias", "mensaje")
CUERPO_CONFIRMACION_NO_ASISTE_V1 = CUERPO_CONFIRMACION_NO_ASISTE.replace("🎟️ Pases extra: —\n", "")

# Diseño con nombre y apellidos separados (pedido del dueño): sin Respuesta, Edad ni Mensaje para la quinceañera.
# El aviso de pases es una variable ({{8}} = `cierre`): con pases extra dice cuántos, sin ellos que es personal
# (el texto fijo AVISO_PASES_WHATSAPP contradecía "Pases extra: 2").
CUERPO_CONFIRMACION_ASISTE_NOMBRES = (
    "👑 XV de {{1}} — Confirmación 👑\n\n"
    "Hola, {{2}} ✨\n\n"
    "Registramos tu asistencia a los XV de {{3}}. ¡Te esperamos!\n"
    "👑🌸\n\n"
    "*Tus datos registrados*\n"
    "👤 Nombre: {{4}}\n"
    "👤 Apellidos: {{5}}\n"
    "🎟️ Pases extra: {{6}}\n"
    "🍽️ Alergias o restricciones: {{7}}\n\n"
    "{{8}}\n\n"
    "Si necesitas corregir algún dato, vuelve a abrir tu invitación con el botón de abajo."
)
CAMPOS_CONFIRMACION_ASISTE_NOMBRES = ("quinceanera", "saludo", "quinceanera", "nombres", "apellidos", "pases_extra",
                                      "alergias", "cierre")
CUERPO_CONFIRMACION_NO_ASISTE_NOMBRES = (
    "👑 XV de {{1}} — Confirmación 👑\n\n"
    "Hola, {{2}} ✨\n\n"
    "Registramos que no podrás asistir a los XV de {{3}}. ¡Gracias por avisarnos!\n\n"
    "*Tus datos registrados*\n"
    "👤 Nombre: {{4}}\n"
    "👤 Apellidos: {{5}}\n"
    "🎟️ Pases extra: —\n"
    "🍽️ Alergias o restricciones: —\n\n"
    "Si cambias de opinión, vuelve a abrir tu invitación para actualizar tu respuesta.\n\n"
    "Si necesitas corregir algún dato, vuelve a abrir tu invitación con el botón de abajo."
)
CAMPOS_CONFIRMACION_NO_ASISTE_NOMBRES = ("quinceanera", "saludo", "quinceanera", "nombres", "apellidos")

# Diseño "resumen" (ejemplo del dueño, 2026-12-07): Nombre completo, Respuesta, Edad y Pases extra (0 a n); sin
# alergias ni mensaje. El aviso final es variable ({{7}} = `cierre`) para no contradecir "Pases extra: 2".
CUERPO_CONFIRMACION_ASISTE_RESUMEN = (
    "👑 XV de {{1}} — Confirmación 👑\n\n"
    "Hola, {{2}} ✨\n\n"
    "Registramos tu asistencia a los XV de {{3}}. ¡Te esperamos!\n"
    "👑🌸\n\n"
    "*Tus datos registrados*\n"
    "👤 Nombre: {{4}}\n"
    "📝 Respuesta: Asistiré\n"
    "🎂 Edad: {{5}}\n"
    "🎟️ Pases extra: {{6}}\n\n"
    "{{7}}\n\n"
    "Si necesitas corregir algún dato, vuelve a abrir tu invitación con el botón de abajo.\n\n"
    "Si el botón no funciona, abre este enlace:\n{{8}}\n\n"
    "_Este enlace es personal: por favor, no lo compartas._"
)
CAMPOS_CONFIRMACION_ASISTE_RESUMEN = ("quinceanera", "saludo", "quinceanera", "nombre_completo", "edad",
                                      "pases_extra", "cierre", "enlace")
CUERPO_CONFIRMACION_NO_ASISTE_RESUMEN = (
    "👑 XV de {{1}} — Confirmación 👑\n\n"
    "Hola, {{2}} ✨\n\n"
    "Registramos que no podrás asistir a los XV de {{3}}. ¡Gracias por avisarnos!\n\n"
    "*Tus datos registrados*\n"
    "👤 Nombre: {{4}}\n"
    "📝 Respuesta: No podré asistir\n\n"
    "Si cambias de opinión, vuelve a abrir tu invitación para actualizar tu respuesta.\n\n"
    "Si necesitas corregir algún dato, vuelve a abrir tu invitación con el botón de abajo.\n\n"
    "Si el botón no funciona, abre este enlace:\n{{5}}\n\n"
    "_Este enlace es personal: por favor, no lo compartas._"
)
# Sin líneas de edad ni de pases extra: solo van en la de "asistiré" (pedido del dueño, 2026-12-07). Las dos llevan el enlace
# escrito (…/i/<token>/confirmar) por si el botón no funciona.
CAMPOS_CONFIRMACION_NO_ASISTE_RESUMEN = ("quinceanera", "saludo", "quinceanera", "nombre_completo", "enlace")

# Plantilla de "asistiré" (la que se activa en `ConfiguracionWABA.plantilla_confirmacion`) → su hermana de "no"
PAREJAS_CONFIRMACION = {"confirmacion_si_enlace_xv": "confirmacion_no_enlace_xv",
                        "confirmacion_si_nombres_xv": "confirmacion_no_nombres_xv",
                        "confirmacion_si_pases_xv": "confirmacion_no_pases_xv",
                        "confirmacion_si_xv": "confirmacion_no_xv"}
# Cuerpo y campos ({{1}}, {{2}}, … en orden) de cada plantilla de confirmación aprobada
DISENOS_CONFIRMACION = {
    "confirmacion_si_enlace_xv": (CUERPO_CONFIRMACION_ASISTE_RESUMEN, CAMPOS_CONFIRMACION_ASISTE_RESUMEN),
    "confirmacion_no_enlace_xv": (CUERPO_CONFIRMACION_NO_ASISTE_RESUMEN, CAMPOS_CONFIRMACION_NO_ASISTE_RESUMEN),
    "confirmacion_si_nombres_xv": (CUERPO_CONFIRMACION_ASISTE_NOMBRES, CAMPOS_CONFIRMACION_ASISTE_NOMBRES),
    "confirmacion_no_nombres_xv": (CUERPO_CONFIRMACION_NO_ASISTE_NOMBRES, CAMPOS_CONFIRMACION_NO_ASISTE_NOMBRES),
    "confirmacion_si_pases_xv": (CUERPO_CONFIRMACION_ASISTE, CAMPOS_CONFIRMACION_ASISTE),
    "confirmacion_no_pases_xv": (CUERPO_CONFIRMACION_NO_ASISTE, CAMPOS_CONFIRMACION_NO_ASISTE),
    "confirmacion_si_xv": (CUERPO_CONFIRMACION_ASISTE_V1, CAMPOS_CONFIRMACION_ASISTE_V1),
    "confirmacion_no_xv": (CUERPO_CONFIRMACION_NO_ASISTE_V1, CAMPOS_CONFIRMACION_NO_ASISTE),
}


# Avisos del panel al invitado (aprobados en Meta, UTILITY, idioma es; cuerpos leídos de Meta el 2026-12-08). Se usan
# por nombre, sin `plantilla_waba activar`. El idioma es el de estas plantillas, no el `language_code` de la invitación.
IDIOMA_AVISOS = "es"
PLANTILLA_INVITACION_CANCELADA = "invitacion_cancelada_xv"
PLANTILLA_DATOS_ACTUALIZADOS = "datos_actualizados_xv"

# Sin botón y sin ningún enlace (pedido del dueño)
CUERPO_INVITACION_CANCELADA = (
    "👑 XV de {{1}} — Invitación cancelada 👑\n\n"
    "Hola, {{2}} ✨\n\n"
    "Te informamos que tu invitación a los XV de {{3}} ha sido cancelada.\n\n"
    "Si crees que se trata de un error, comunícate con los organizadores.\n\n"
    "_Gracias por tu comprensión._"
)
CAMPOS_INVITACION_CANCELADA = ("quinceanera", "saludo", "quinceanera")

CUERPO_DATOS_ACTUALIZADOS = (
    "👑 XV de {{1}} — Datos actualizados 👑\n\n"
    "Hola, {{2}} ✨\n\n"
    "Actualizamos los datos de tu invitación a los XV de {{3}}. 👑🌸\n\n"
    "*Tus datos registrados*\n"
    "👤 Nombre: {{4}}\n"
    "🪪 DNI: {{5}}\n"
    "📱 Celular: {{6}}\n"
    "✉️ Correo: {{7}}\n"
    "🎟️ Pases extra: {{8}}\n\n"
    "Si algún dato no es correcto, revísalo en tu invitación con el botón de abajo.\n\n"
    "Si el botón no funciona, abre este enlace:\n{{9}}\n\n"
    "_Este enlace es personal: por favor, no lo compartas._"
)
CAMPOS_DATOS_ACTUALIZADOS = ("quinceanera", "saludo", "quinceanera", "nombre_completo", "dni", "celular", "correo",
                             "pases_extra", "enlace")
