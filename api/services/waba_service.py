import json
import re
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.utils import timezone
from api.models import ConfiguracionWABA, Envio, EstadoEnvio, Canal, MensajeChat, RemitenteMensaje

META_GRAPH_API_VERSION = "v21.0"
META_GRAPH_URL = f"https://graph.facebook.com/{META_GRAPH_API_VERSION}"

def normalizar_telefono_e164(telefono: str, codigo_pais_defecto: str = "51") -> str:
    """
    Normaliza un número al formato internacional E.164 (ej. +51987654321).
    """
    if not telefono:
        return ""
    limpio = re.sub(r"[^\d+]", "", telefono.strip())
    
    if limpio.startswith("+"):
        return limpio
    
    # Celular Perú (9 dígitos)
    if len(limpio) == 9 and limpio.startswith("9"):
        return f"+{codigo_pais_defecto}{limpio}"
    
    # Con 51 delante pero sin +
    if len(limpio) == 11 and limpio.startswith("51"):
        return f"+{limpio}"
        
    return f"+{limpio}"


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


def enviar_invitacion_waba(invitado, config=None, use_text_fallback=False, base_url="http://localhost:5173") -> dict:
    """
    Envía la plantilla de invitación oficial al participante por Meta WhatsApp Cloud API.
    Endpoint: POST https://graph.facebook.com/v21.0/{phone_number_id}/messages
    """
    if not config:
        config = ConfiguracionWABA.objects.first()
        
    if not config or not config.phone_number_id or not config.access_token:
        envio = Envio.objects.create(
            invitado=invitado,
            canal=Canal.WHATSAPP,
            destino=invitado.telefono or "Sin teléfono",
            estado=EstadoEnvio.FALLIDO,
            error_codigo="CONFIG_MISSING",
            error_detalle="No se han configurado las credenciales de Meta WABA (Phone Number ID o Token)."
        )
        return {
            "success": False,
            "envio_id": envio.id,
            "error": "Credenciales de WABA no configuradas en el sistema."
        }
        
    telefono_e164 = normalizar_telefono_e164(invitado.telefono)
    if not telefono_e164:
        envio = Envio.objects.create(
            invitado=invitado,
            canal=Canal.WHATSAPP,
            destino=invitado.telefono or "Vacío",
            estado=EstadoEnvio.FALLIDO,
            error_codigo="INVALID_PHONE",
            error_detalle="El participante no tiene un número de teléfono válido para WhatsApp."
        )
        return {
            "success": False,
            "envio_id": envio.id,
            "error": "El participante no cuenta con número telefónico válido."
        }
        
    url = f"{META_GRAPH_URL}/{config.phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {config.access_token}",
        "Content-Type": "application/json"
    }
    
    nombre_quinceanera = invitado.evento.nombre_quinceanera if (invitado.evento and invitado.evento.nombre_quinceanera) else "Tamara Sangama Juruntu"
    enlace_confirmacion = f"{base_url}/i/{invitado.token}"
    
    cuerpo_texto = (
        f"✨ *Invitación Oficial — XV de {nombre_quinceanera}* ✨\n\n"
        f"Hola *{invitado.nombre_completo}*, estás cordialmente invitado(a) a celebrar este momento especial.\n\n"
        f"🎟️ *Pases Asignados:* {invitado.pases_asignados}\n"
        f"🔗 *Enlace de Confirmación:* {enlace_confirmacion}\n\n"
        f"Esperamos tu confirmación."
    )

    if use_text_fallback:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": telefono_e164,
            "type": "text",
            "text": {
                "preview_url": True,
                "body": cuerpo_texto
            }
        }
    else:
        plantilla_nombre = (config.template_name or "invitacion_cumpleaos").strip()
        codigo_idioma = (config.language_code or "es_PE").strip()
        imagen_header_url = getattr(config, 'header_image_url', None) or "https://res.cloudinary.com/dtg0w0v8v/image/upload/v1795647159/unnamed_igk5l2.jpg"

        # Estructura de componentes según la plantilla:
        # Header: Imagen
        # Body: 4 variables ({{1}} = Nombre quinceañera, {{2}} = Nombre invitado, {{3}} = Pases, {{4}} = Enlace)
        components = []

        if imagen_header_url:
            components.append({
                "type": "header",
                "parameters": [
                    {
                        "type": "image",
                        "image": {
                            "link": imagen_header_url
                        }
                    }
                ]
            })

        components.append({
            "type": "body",
            "parameters": [
                {"type": "text", "text": str(nombre_quinceanera)},
                {"type": "text", "text": str(invitado.nombre_completo)},
                {"type": "text", "text": str(invitado.pases_asignados)},
                {"type": "text", "text": str(enlace_confirmacion)}
            ]
        })

        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": telefono_e164,
            "type": "template",
            "template": {
                "name": plantilla_nombre,
                "language": {
                    "code": codigo_idioma
                },
                "components": components
            }
        }
        
    envio = Envio.objects.create(
        invitado=invitado,
        canal=Canal.WHATSAPP,
        destino=telefono_e164,
        estado=EstadoEnvio.EN_COLA
    )
    
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=15)
        res_data = response.json()
        
        if response.status_code in (200, 201) and "messages" in res_data:
            wamid = res_data["messages"][0]["id"]
            envio.estado = EstadoEnvio.ENVIADO
            envio.proveedor_id = wamid
            envio.enviado_en = timezone.now()
            envio.save()

            # Guardar en el historial de chat con el participante
            MensajeChat.objects.create(
                invitado=invitado,
                remitente=RemitenteMensaje.ANFITRION,
                texto=cuerpo_texto,
                tipo="plantilla" if not use_text_fallback else "texto",
                proveedor_id=wamid,
                estado=EstadoEnvio.ENVIADO
            )

            return {
                "success": True,
                "wamid": wamid,
                "envio_id": envio.id,
                "message": f"Mensaje enviado exitosamente a {telefono_e164}"
            }
        else:
            err = res_data.get("error", {})
            envio.estado = EstadoEnvio.FALLIDO
            envio.error_codigo = str(err.get("code", response.status_code))
            envio.error_detalle = err.get("message", response.text)
            envio.save()

            MensajeChat.objects.create(
                invitado=invitado,
                remitente=RemitenteMensaje.ANFITRION,
                texto=cuerpo_texto,
                tipo="plantilla" if not use_text_fallback else "texto",
                estado=EstadoEnvio.FALLIDO,
                error_detalle=err.get("message", response.text)
            )

            return {
                "success": False,
                "envio_id": envio.id,
                "error": err.get("message", "Error devuelto por la API de Meta"),
                "code": err.get("code"),
                "raw": res_data
            }
    except requests.exceptions.RequestException as e:
        envio.estado = EstadoEnvio.FALLIDO
        envio.error_codigo = "NETWORK_ERROR"
        envio.error_detalle = str(e)
        envio.save()
        return {
            "success": False,
            "envio_id": envio.id,
            "error": f"Error de comunicación de red: {str(e)}"
        }


def enviar_mensaje_texto_directo(invitado, texto: str, config=None) -> dict:
    """
    Envía un mensaje de texto libre directamente al WhatsApp del participante vía Meta Cloud API.
    Endpoint: POST https://graph.facebook.com/v21.0/{phone_number_id}/messages
    """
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


def _enviar_plantilla(telefono: str, plantilla: str, components: list, config=None) -> dict:
    """
    Envía una plantilla aprobada a un número sin registrar `Envio` (OTP y confirmaciones
    no son invitaciones: no deben contar como "ya enviado" en el panel).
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
            "language": {"code": (config.language_code or "es").strip()},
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


def enviar_codigo_otp_waba(invitado, codigo: str, expira) -> dict:
    """
    Envía el código OTP por WhatsApp con la API de Prime Code
    (`POST {WHATSAPP_API_URL}/message/sendText/{WHATSAPP_INSTANCE}`, cabecera `apiKey`).
    Ver `.agents/skills/cambios-backend/WHATSAPP-OTP.md`. No usa Meta WABA ni registra `Envio`.
    `expira` es el vencimiento del código (para mostrar minutos y hora en Lima).
    Devuelve {"success", "wamid"} o {"success": False, "error", "code"}. El código nunca se registra en logs.
    """
    url_base = (getattr(settings, "WHATSAPP_API_URL", "") or "").rstrip("/")
    api_key = getattr(settings, "WHATSAPP_API_KEY", "")
    instancia = getattr(settings, "WHATSAPP_INSTANCE", "")
    if not (url_base and api_key and instancia):
        return {"success": False, "error": "La API de WhatsApp (Prime Code) no está configurada.", "code": "CONFIG_MISSING"}

    telefono_e164 = normalizar_telefono_e164(invitado.telefono)
    if not telefono_e164:
        return {"success": False, "error": "El invitado no tiene un número válido para WhatsApp.", "code": "INVALID_PHONE"}

    minutos = max(1, round((expira - timezone.now()).total_seconds() / 60))
    hora = timezone.localtime(expira, ZoneInfo("America/Lima")).strftime("%H:%M")
    app = getattr(settings, "WHATSAPP_OTP_APP", "") or "XVals"
    texto = "\n".join([
        "🔐 *Código de verificación*",
        "",
        f"Hola, tu código para ingresar a *{app}* es:",
        "",
        f"*{codigo}*",
        "",
        f"⏳ Vence en *{minutos} minutos* (a las {hora}).",
        "",
        "🚫 No compartas este código con nadie. Nuestro equipo nunca te lo va a pedir.",
        "",
        "_Si no solicitaste este código, ignora este mensaje._",
    ])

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
        return {"success": True, "wamid": (data.get("key") or {}).get("id")}

    mensajes = (data.get("response") or {}).get("message") if isinstance(data, dict) else None
    detalle = "; ".join(str(m) for m in mensajes) if isinstance(mensajes, list) else (data.get("error") if isinstance(data, dict) else "")
    return {
        "success": False,
        "error": detalle or f"La API de WhatsApp respondió {response.status_code}.",
        "code": str(response.status_code),
    }


def enviar_confirmacion_waba(invitado, config=None) -> dict:
    """Confirma al invitado que su respuesta quedó registrada (solo si hay plantilla configurada)."""
    config = config or ConfiguracionWABA.objects.first()
    plantilla = ((config.plantilla_confirmacion if config else "") or "").strip()
    if not plantilla:
        return {"success": False, "error": "No hay plantilla de confirmación configurada.", "code": "TEMPLATE_MISSING"}
    components = [{"type": "body", "parameters": [{"type": "text", "text": invitado.nombres or invitado.nombre_completo}]}]
    return _enviar_plantilla(invitado.telefono, plantilla, components, config)
