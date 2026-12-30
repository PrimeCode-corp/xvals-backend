"""
Transporte de correo con Mailtrap: credenciales, envío y prueba de conexión, sin conocer invitados ni envíos.
La composición (plantillas de invitación y confirmación, `Envio`) está en `invitations/services/mailtrap_service.py`.

- Producción: POST https://send.api.mailtrap.io/api/send
- Sandbox:    POST https://sandbox.api.mailtrap.io/api/send/{inbox_id}

Respuesta exitosa: {"success": true, "message_ids": ["..."]}
Respuesta con error: {"success": false, "errors": ["..."]}

Origen de las credenciales: si en el panel (modelo `ConfiguracionCorreo`) hay un token
guardado, se usa esa configuración; si no, se usan las variables MAILTRAP_* del .env.
"""
from dataclasses import dataclass

import requests
from django.conf import settings
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from urllib3.exceptions import NewConnectionError

from api.models import ConfiguracionCorreo


MAILTRAP_SEND_URL = "https://send.api.mailtrap.io/api/send"
MAILTRAP_SANDBOX_URL = "https://sandbox.api.mailtrap.io/api/send/{inbox_id}"
REMITENTE_DEFECTO = "XVals Invitaciones"


@dataclass
class CredencialesMailtrap:
    api_token: str
    sender_email: str
    sender_name: str
    use_sandbox: bool
    inbox_id: str
    origen: str  # "panel" | "env"

    @property
    def faltantes(self) -> list:
        faltan = []
        if not self.api_token:
            faltan.append("api_token")
        if not self.sender_email:
            faltan.append("sender_email")
        if self.use_sandbox and not self.inbox_id:
            faltan.append("inbox_id")
        return faltan

    @property
    def url_envio(self) -> str:
        if self.use_sandbox:
            return MAILTRAP_SANDBOX_URL.format(inbox_id=self.inbox_id)
        return MAILTRAP_SEND_URL


def obtener_credenciales() -> CredencialesMailtrap:
    config = ConfiguracionCorreo.objects.filter(pk=1).first()
    if config and config.api_token:
        return CredencialesMailtrap(
            api_token=config.api_token.strip(),
            sender_email=config.sender_email.strip(),
            sender_name=config.sender_name.strip() or REMITENTE_DEFECTO,
            use_sandbox=config.use_sandbox,
            inbox_id=config.inbox_id.strip(),
            origen="panel",
        )
    return CredencialesMailtrap(
        api_token=settings.MAILTRAP_API_TOKEN,
        sender_email=settings.MAILTRAP_SENDER_EMAIL,
        sender_name=settings.MAILTRAP_SENDER_NAME or REMITENTE_DEFECTO,
        use_sandbox=settings.MAILTRAP_USE_SANDBOX,
        inbox_id=settings.MAILTRAP_INBOX_ID,
        origen="env",
    )


def estado_configuracion_mailtrap() -> dict:
    """Resume si Mailtrap está listo para enviar (sin exponer el token)."""
    cred = obtener_credenciales()
    config = ConfiguracionCorreo.objects.filter(pk=1).first()
    return {
        "configured": not cred.faltantes,
        "sandbox": cred.use_sandbox,
        "sender_email": cred.sender_email,
        "source": cred.origen,
        "missing": cred.faltantes,
        "verified": bool(config and cred.origen == "panel" and config.verificado),
    }


def _mensaje_error(cred: CredencialesMailtrap) -> str:
    nombres = {"api_token": "token de API", "sender_email": "correo remitente", "inbox_id": "Inbox ID (Sandbox)"}
    faltan = ", ".join(nombres[f] for f in cred.faltantes)
    return f"Mailtrap no está configurado. Falta: {faltan}. Complétalo en Integraciones."


ESPERA = 15  # segundos, por separado, para conectar y para leer la respuesta


def _pudo_salir(error) -> bool:
    """False solo si es seguro que la petición no llegó a Mailtrap: falló al conectar."""
    if isinstance(error, (requests.exceptions.ConnectTimeout, requests.exceptions.SSLError,
                          requests.exceptions.ProxyError)):
        return False
    return not isinstance(getattr(error.args[0] if error.args else None, "reason", None), NewConnectionError)


def _reintentar_en(response):
    """Segundos del `Retry-After` de un 429 (como mucho una hora); None si no viene en segundos."""
    try:
        return min(max(int(response.headers.get("Retry-After")), 1), 3600)
    except (TypeError, ValueError):
        return None


def _post_mailtrap(cred: CredencialesMailtrap, payload: dict, espera=ESPERA) -> dict:
    """
    Llama a la API de Mailtrap. Devuelve {"success", "message_id"} o
    {"success": False, "error", "code"}, con `dudoso: True` si no se sabe si el correo salió (sin respuesta a tiempo o
    error de su servidor) y `reintentar_en` si responde 429 con `Retry-After`.
    """
    # Las respuestas del invitado llegan a una dirección que sí recibe correo (xvals.net tiene Email Routing)
    payload.setdefault("reply_to", {"email": settings.MAILTRAP_REPLY_TO or cred.sender_email})
    headers = {"Authorization": f"Bearer {cred.api_token}", "Content-Type": "application/json"}
    try:
        response = requests.post(cred.url_envio, headers=headers, json=payload, timeout=espera)
    except requests.exceptions.RequestException as e:
        return {"success": False, "error": f"Error de red al contactar a Mailtrap: {e}", "code": "NETWORK_ERROR",
                **({"dudoso": True} if _pudo_salir(e) else {})}

    try:
        data = response.json()
    except ValueError:
        data = {}

    if response.status_code == 200 and data.get("success"):
        return {"success": True, "message_id": (data.get("message_ids") or [None])[0]}

    errores = data.get("errors") or [response.text or "Error desconocido de Mailtrap"]
    resultado = {"success": False, "error": "; ".join(str(e) for e in errores), "code": str(response.status_code)}
    # 503: no lo aceptó. Con los demás 5xx, o un 200 ilegible, pudo aceptarlo
    if (response.status_code >= 500 and response.status_code != 503) or (response.status_code == 200 and not data):
        resultado["dudoso"] = True
    if response.status_code == 429 and _reintentar_en(response):
        resultado["reintentar_en"] = _reintentar_en(response)
    return resultado


def enviar_correo_prueba(destino: str) -> dict:
    """
    Envía un correo corto de prueba para validar las credenciales actuales.
    Si las credenciales vienen del panel, guarda el resultado en `ConfiguracionCorreo`.
    """
    destino = (destino or "").strip()
    try:
        validate_email(destino)
    except ValidationError:
        return {"success": False, "error": "Ingresa un correo de destino válido para la prueba."}

    cred = obtener_credenciales()
    if cred.faltantes:
        return {"success": False, "error": _mensaje_error(cred), "missing": cred.faltantes}

    payload = {
        "from": {"email": cred.sender_email, "name": cred.sender_name},
        "to": [{"email": destino}],
        "subject": "Prueba de conexión — XVals",
        "text": "Este es un correo de prueba enviado desde el panel de XVals. Si lo recibiste, Mailtrap está bien configurado.",
        "html": (
            "<div style=\"font-family:Arial,sans-serif;color:#1e293b\">"
            "<h2 style=\"color:#4f46e5\">Prueba de conexión — XVals</h2>"
            "<p>Si recibiste este correo, Mailtrap está bien configurado para enviar invitaciones.</p>"
            "</div>"
        ),
        "category": "prueba",
    }
    resultado = _post_mailtrap(cred, payload)

    if cred.origen == "panel":
        config = ConfiguracionCorreo.objects.get(pk=1)
        config.verificado = resultado["success"]
        config.ultimo_mensaje_prueba = (
            f"Correo de prueba enviado a {destino}" if resultado["success"] else resultado["error"]
        )
        config.save(update_fields=["verificado", "ultimo_mensaje_prueba", "actualizado_en"])

    if resultado["success"]:
        modo = "bandeja Sandbox de Mailtrap" if cred.use_sandbox else destino
        return {
            "success": True,
            "message_id": resultado["message_id"],
            "sandbox": cred.use_sandbox,
            "message": f"Correo de prueba enviado. Revísalo en: {modo}.",
        }
    return {"success": False, "error": resultado["error"], "code": resultado["code"]}


def enviar_correo_simple(destino: str, asunto: str, texto: str, html: str = "", nombre: str = "",
                         categoria: str = "notificacion", credenciales: CredencialesMailtrap | None = None,
                         espera=ESPERA) -> dict:
    """
    Envía un correo transaccional (OTP, confirmación, aviso) sin registrar `Envio`.
    Devuelve {"success", "message_id"} o {"success": False, "error", "code"}.
    `credenciales` ya leídas (`obtener_credenciales()`) evitan tocar la BD: sirve para enviar desde un hilo.
    """
    destino = (destino or "").strip()
    try:
        validate_email(destino)
    except ValidationError:
        return {"success": False, "error": "Correo de destino no válido.", "code": "INVALID_EMAIL"}

    cred = credenciales or obtener_credenciales()
    if cred.faltantes:
        return {"success": False, "error": _mensaje_error(cred), "code": "CONFIG_MISSING"}

    destinatario = {"email": destino}
    if nombre:
        destinatario["name"] = nombre
    payload = {
        "from": {"email": cred.sender_email, "name": cred.sender_name},
        "to": [destinatario],
        "subject": asunto,
        "text": texto,
        "category": categoria,
    }
    if html:
        payload["html"] = html
    return _post_mailtrap(cred, payload, espera)
