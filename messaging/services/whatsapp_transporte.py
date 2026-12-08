"""
Transporte de WhatsApp: credenciales y llamadas a los proveedores, sin conocer invitados, envíos ni chat.

- Meta WhatsApp Cloud API (`ConfiguracionWABA`): prueba de credenciales y envío de una plantilla aprobada
  (invitación, confirmación y código OTP).
- API de WhatsApp de Prime Code (`WHATSAPP_API_*`): mensaje de texto libre. Sin uso desde que el OTP va por la
  plantilla de autenticación de Meta (`waba_service.enviar_codigo_otp_waba`).

La composición (plantillas, textos, `Envio`, `MensajeChat`) está en `invitations/services/waba_service.py`.
"""
import json

import requests
from django.conf import settings

from api.models import ConfiguracionWABA
from common.services.utilidades import normalizar_telefono_e164


META_GRAPH_API_VERSION = "v21.0"
META_GRAPH_URL = f"https://graph.facebook.com/{META_GRAPH_API_VERSION}"

def test_waba_credentials(phone_number_id: str, access_token: str) -> dict:
    """
    Verifica las credenciales de WABA consultando el Phone Number ID en Meta Graph API.
    Endpoint: GET https://graph.facebook.com/v21.0/{phone_number_id}
    """
    if not phone_number_id or not access_token:
        return {
            "success": False,
            "error": "Debe proporcionar el Phone Number ID y el Access Token."
        }
        
    url = f"{META_GRAPH_URL}/{phone_number_id}"
    headers = {
        "Authorization": f"Bearer {access_token}"
    }
    
    try:
        response = requests.get(url, headers=headers, timeout=12)
        data = response.json()
        
        if response.status_code == 200:
            return {
                "success": True,
                "data": {
                    "verified_name": data.get("verified_name", "Sin nombre verificado"),
                    "display_phone_number": data.get("display_phone_number", "Número detectado"),
                    "quality_rating": data.get("quality_rating", "UNKNOWN"),
                    "id": data.get("id")
                },
                "message": "Credenciales validadas exitosamente con Meta Graph API."
            }
        else:
            err = data.get("error", {})
            return {
                "success": False,
                "error": err.get("message", "Error devuelto por Meta"),
                "code": err.get("code"),
                "subcode": err.get("error_subcode"),
                "raw": data
            }
    except requests.exceptions.RequestException as e:
        return {
            "success": False,
            "error": f"Error de red o conexión al contactar a Meta: {str(e)}"
        }


def _enviar_plantilla(telefono: str, plantilla: str, components: list, config=None, idioma: str = "") -> dict:
    """
    Envía una plantilla aprobada a un número sin registrar `Envio` (OTP y confirmaciones
    no son invitaciones: no deben contar como "ya enviado" en el panel).
    `idioma` es el de la plantilla en Meta cuando no es el de la invitación (`config.language_code`):
    Meta responde 132001 si el idioma no coincide con el que se aprobó.
    Devuelve {"success", "wamid"} o {"success": False, "error", "code"}.
    """
    config = config or ConfiguracionWABA.objects.first()
    if not config or not config.phone_number_id or not config.access_token:
        return {"success": False, "error": "Credenciales de WABA no configuradas en el sistema.", "code": "CONFIG_MISSING"}

    telefono_e164 = normalizar_telefono_e164(telefono)
    if not telefono_e164:
        return {"success": False, "error": "El invitado no tiene un número válido para WhatsApp.", "code": "INVALID_PHONE"}

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": telefono_e164,
        "type": "template",
        "template": {
            "name": plantilla,
            "language": {"code": (idioma or config.language_code or "es").strip()},
            "components": components,
        },
    }
    headers = {"Authorization": f"Bearer {config.access_token}", "Content-Type": "application/json"}
    try:
        response = requests.post(
            f"{META_GRAPH_URL}/{config.phone_number_id}/messages", headers=headers, json=payload, timeout=15
        )
        res_data = response.json()
    except (requests.exceptions.RequestException, ValueError) as e:
        return {"success": False, "error": f"Error de comunicación con Meta: {e}", "code": "NETWORK_ERROR"}

    if response.status_code in (200, 201) and "messages" in res_data:
        return {"success": True, "wamid": res_data["messages"][0]["id"]}

    err = res_data.get("error", {})
    return {
        "success": False,
        "error": err.get("message", "Error devuelto por la API de Meta"),
        "code": str(err.get("code", response.status_code)),
        "subcode": err.get("error_subcode"),
    }


def enviar_texto_whatsapp(telefono: str, texto: str) -> dict:
    """
    Mensaje de texto libre por la API de WhatsApp de Prime Code
    (`POST {WHATSAPP_API_URL}/message/sendText/{WHATSAPP_INSTANCE}`, cabecera `apiKey`).
    Ver `.agents/skills/cambios-backend/WHATSAPP-OTP.md`. No usa Meta WABA ni registra `Envio`.
    Devuelve {"success", "wamid"} o {"success": False, "error", "code"}.
    """
    url_base = (getattr(settings, "WHATSAPP_API_URL", "") or "").rstrip("/")
    api_key = getattr(settings, "WHATSAPP_API_KEY", "")
    instancia = getattr(settings, "WHATSAPP_INSTANCE", "")
    if not (url_base and api_key and instancia):
        return {"success": False, "error": "La API de WhatsApp (Prime Code) no está configurada.", "code": "CONFIG_MISSING"}

    telefono_e164 = normalizar_telefono_e164(telefono)
    if not telefono_e164:
        return {"success": False, "error": "El invitado no tiene un número válido para WhatsApp.", "code": "INVALID_PHONE"}

    try:
        response = requests.post(
            f"{url_base}/message/sendText/{instancia}",
            headers={"apiKey": api_key, "Content-Type": "application/json; charset=utf-8"},
            # Sin "+" ni espacios; UTF-8 explícito para que lleguen tildes y emojis
            data=json.dumps({"number": telefono_e164.lstrip("+"), "text": texto}, ensure_ascii=False).encode("utf-8"),
            timeout=15,
        )
    except requests.exceptions.RequestException as e:
        return {"success": False, "error": f"Error de comunicación con la API de WhatsApp: {e}", "code": "NETWORK_ERROR"}

    try:
        data = response.json()
    except ValueError:
        data = {}

    if 200 <= response.status_code < 300:
        return {"success": True, "wamid": (data.get("key") or {}).get("id") if isinstance(data, dict) else None}

    mensajes = (data.get("response") or {}).get("message") if isinstance(data, dict) else None
    detalle = "; ".join(str(m) for m in mensajes) if isinstance(mensajes, list) else (data.get("error") if isinstance(data, dict) else "")
    return {
        "success": False,
        "error": detalle or f"La API de WhatsApp respondió {response.status_code}.",
        "code": str(response.status_code),
    }
