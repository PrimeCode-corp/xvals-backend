"""
Envío de invitaciones por correo electrónico mediante Mailtrap.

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
from django.template.loader import render_to_string
from django.utils import timezone

from api.models import ConfiguracionCorreo, Envio, EstadoEnvio, Canal
from api.services.enlaces import enlace_invitacion

MAILTRAP_SEND_URL = "https://send.api.mailtrap.io/api/send"
MAILTRAP_SANDBOX_URL = "https://sandbox.api.mailtrap.io/api/send/{inbox_id}"
NOMBRE_QUINCEANERA_DEFECTO = "Amanda Claribel"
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


def _post_mailtrap(cred: CredencialesMailtrap, payload: dict) -> dict:
    """
    Llama a la API de Mailtrap. Devuelve {"success", "message_id"} o
    {"success": False, "error", "code"}.
    """
    # Las respuestas del invitado llegan a una dirección que sí recibe correo (xvals.net tiene Email Routing)
    payload.setdefault("reply_to", {"email": settings.MAILTRAP_REPLY_TO or cred.sender_email})
    headers = {"Authorization": f"Bearer {cred.api_token}", "Content-Type": "application/json"}
    try:
        response = requests.post(cred.url_envio, headers=headers, json=payload, timeout=15)
    except requests.exceptions.RequestException as e:
        return {"success": False, "error": f"Error de red al contactar a Mailtrap: {e}", "code": "NETWORK_ERROR"}

    try:
        data = response.json()
    except ValueError:
        data = {}

    if response.status_code == 200 and data.get("success"):
        return {"success": True, "message_id": (data.get("message_ids") or [None])[0]}

    errores = data.get("errors") or [response.text or "Error desconocido de Mailtrap"]
    return {"success": False, "error": "; ".join(str(e) for e in errores), "code": str(response.status_code)}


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
        "enlace_confirmacion": enlace_invitacion(invitado.token, base_url),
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
        "enlace_invitacion": resumen.get("enlace") or enlace_invitacion(invitado.token),
    }
    asunto = (f"✨ Asistencia confirmada — XV de {quinceanera}" if asiste
              else f"Tu respuesta — XV de {quinceanera}")
    return {
        "subject": asunto,
        "html": render_to_string("emails/confirmacion.html", contexto),
        "text": render_to_string("emails/confirmacion.txt", contexto),
    }


def enviar_invitacion_correo(invitado, base_url: str | None = None) -> dict:
    """
    Envía la invitación al correo del participante y registra el intento en `Envio`
    (canal=correo; el message_id de Mailtrap queda en `proveedor_id`).
    """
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
        estado=EstadoEnvio.EN_COLA,
        intentos=1,
    )

    resultado = _post_mailtrap(cred, payload)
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

    envio.estado = EstadoEnvio.FALLIDO
    envio.error_codigo = resultado["code"]
    envio.error_detalle = resultado["error"]
    envio.save()
    return {"success": False, "envio_id": envio.id, "error": resultado["error"], "code": resultado["code"]}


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
                         categoria: str = "notificacion", credenciales: CredencialesMailtrap | None = None) -> dict:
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
    return _post_mailtrap(cred, payload)
