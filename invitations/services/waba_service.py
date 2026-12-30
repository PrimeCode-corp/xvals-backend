"""
Composición de los mensajes de WhatsApp: invitación (registra `Envio`), chat directo (`MensajeChat`), OTP y
confirmación de respuesta, todos por la API oficial de Meta. El transporte (credenciales y llamadas a Meta) está en
`messaging/services/whatsapp_transporte.py`; `enviar_invitacion_waba` y `enviar_mensaje_texto_directo` todavía hacen
su propio `requests.post` a Meta.
"""
import logging

import requests
from django.conf import settings
from django.utils import timezone
from api.models import ConfiguracionWABA, Envio, EstadoEnvio, Canal, MensajeChat, RemitenteMensaje
from invitations.services.enlaces import enlace_invitacion
from invitations.services.salida import bloqueo_de_salida
from invitations.services.mailtrap_service import NOMBRE_QUINCEANERA_DEFECTO
from messaging.services.whatsapp_transporte import META_GRAPH_URL, _enviar_plantilla
from common.services.utilidades import normalizar_telefono_e164

logger = logging.getLogger(__name__)

DIAS_SEMANA = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre",
         "octubre", "noviembre", "diciembre")
POR_CONFIRMAR = "Por confirmar"


def _param(texto) -> str:
    """
    Valor para una variable de plantilla de Meta: sin saltos de línea, tabulaciones ni más de
    4 espacios seguidos (Meta rechaza el envío), y nunca vacío.
    """
    limpio = " ".join(str(texto or "").split())
    return limpio or POR_CONFIRMAR


def formatear_fecha_evento(evento) -> str:
    """'domingo 20 de diciembre de 2026, 5:00 p. m.' (o 'Por confirmar' si no hay fecha)."""
    if not evento or not evento.fecha:
        return POR_CONFIRMAR
    f = evento.fecha
    texto = f"{DIAS_SEMANA[f.weekday()]} {f.day} de {MESES[f.month - 1]} de {f.year}"
    if evento.hora:
        h = evento.hora
        hora12 = h.hour % 12 or 12
        texto += f", {hora12}:{h.minute:02d} {'a. m.' if h.hour < 12 else 'p. m.'}"
    return texto


def lugar_evento(evento) -> str:
    """'Villa Paliperro, Tarapoto': nombre del local + dirección (si hay)."""
    if not evento:
        return POR_CONFIRMAR
    partes = [p for p in ((evento.lugar_nombre or "").strip(), (evento.lugar_direccion or "").strip()) if p]
    return ", ".join(partes) or POR_CONFIRMAR


def nombre_saludo(invitado) -> str:
    """Primer nombre + apellido paterno: 'Jhosep Gómez' (o un saludo genérico si aún no tiene nombre)."""
    primero = (invitado.nombres or "").split()
    nombre = " ".join(p for p in ((primero[0] if primero else ""), invitado.ap_paterno or "") if p)
    return nombre or invitado.saludo


def imagen_cabecera_waba() -> str:
    """
    URL pública de wsp-cabecera.jpg (1200×628). `WABA_IMAGEN_CABECERA_URL` si está definida; si no,
    la sirve el propio backend en Railway (/static/wsp/wsp-cabecera.jpg). Meta la descarga en cada envío.
    """
    url = getattr(settings, "WABA_IMAGEN_CABECERA_URL", "")
    if url:
        return url
    dominio = getattr(settings, "RAILWAY_PUBLIC_DOMAIN", "")
    if dominio:
        return f"https://{dominio}/static/wsp/wsp-cabecera.jpg"
    return getattr(settings, "CORREO_IMAGEN_CABECERA_URL", "")


# Formato del cuerpo según el nombre de la plantilla (las definiciones están en `plantilla_waba`):
#   oficial  → {{1}} quinceañera, {{2}} invitado, {{3}} enlace ("✨ Invitación Oficial — XV de …")
#   breve    → {{1}} invitado, {{2}} quinceañera, {{3}} enlace (sin fecha, lugar ni vestimenta)
#   completa → {{1}} invitado, {{2}} quinceañera, {{3}} fecha, {{4}} lugar, {{5}} vestimenta, {{6}} enlace
#   corona   → {{1}} quinceañera, {{2}} invitado, {{3}} quinceañera, {{4}} enlace (diseño actual, ver abajo)
PLANTILLAS_OFICIALES = {"invitacion_xv_oficial"}
PLANTILLAS_BREVES = {"invitacion_xv_breve"}
PLANTILLAS_CORONA = {"invitacion_xv_corona"}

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


def formato_plantilla(nombre_plantilla: str) -> str:
    nombre = (nombre_plantilla or "").strip()
    if nombre in PLANTILLAS_CORONA:
        return "corona"
    if nombre in PLANTILLAS_OFICIALES:
        return "oficial"
    if nombre in PLANTILLAS_BREVES:
        return "breve"
    return "completa"


def es_plantilla_breve(nombre_plantilla: str) -> bool:
    return formato_plantilla(nombre_plantilla) != "completa"


def texto_invitacion_corona(quinceanera: str, saludo: str, enlace: str) -> str:
    """La invitación con el diseño actual y los valores puestos (chat del panel y envío de texto)."""
    return _rellenar(CUERPO_INVITACION_CORONA, [quinceanera, saludo, quinceanera, enlace])


def componentes_invitacion(invitado, enlace: str, formato="completa", sufijo: str = "") -> list:
    """
    Componentes de la plantilla de invitación (ver `formato_plantilla`): cabecera = imagen,
    cuerpo según el formato y botón URL dinámico {{1}} = token (Meta lo pega al final de
    {INVITACION_BASE_URL}/i/). `formato` acepta también un bool (True = breve) por compatibilidad.
    `sufijo` (p. ej. "/datos") se agrega al token del botón: Meta solo admite la variable al final de la URL.
    """
    if formato is True:
        formato = "breve"
    elif formato is False:
        formato = "completa"
    evento = invitado.evento
    saludo = _param(nombre_saludo(invitado))
    quinceanera = _param((evento.nombre_quinceanera if evento else "") or NOMBRE_QUINCEANERA_DEFECTO)
    if formato == "corona":
        textos = [quinceanera, saludo, quinceanera, _param(enlace)]
    elif formato == "oficial":
        textos = [quinceanera, saludo, _param(enlace)]
    elif formato == "breve":
        textos = [saludo, quinceanera, _param(enlace)]
    else:
        textos = [saludo, quinceanera, _param(formatear_fecha_evento(evento)), _param(lugar_evento(evento)),
                  _param(evento.codigo_vestimenta if evento else ""), _param(enlace)]
    return [
        {"type": "header", "parameters": [{"type": "image", "image": {"link": imagen_cabecera_waba()}}]},
        {"type": "body", "parameters": [{"type": "text", "text": t} for t in textos]},
        {"type": "button", "sub_type": "url", "index": "0",
         "parameters": [{"type": "text", "text": f"{invitado.token}{sufijo}"}]},
    ]


def enviar_invitacion_waba(invitado, config=None, use_text_fallback=False, base_url=None, sufijo: str = "") -> dict:
    """
    Envía la invitación al participante por Meta WhatsApp Cloud API con la plantilla configurada
    (`invitacion_xv`: imagen, 6 variables y botón "Confirmar asistencia" con el token).
    Endpoint: POST https://graph.facebook.com/v21.0/{phone_number_id}/messages
    El enlace lo arma `enlaces` (`INVITACION_BASE_URL`); `base_url` solo para pruebas. El botón lleva siempre a
    /i/<token>: su URL es fija en la plantilla (ver docs/BACKEND.md, "Enlaces de la invitación").
    `sufijo` lleva el enlace (botón y texto) a otra página de la invitación, p. ej. "/datos" para que el
    invitado complete sus datos faltantes, con la misma plantilla aprobada.
    """
    bloqueo = bloqueo_de_salida(invitado)
    if bloqueo:
        return bloqueo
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

    evento = invitado.evento
    nombre_quinceanera = (evento.nombre_quinceanera if evento else "") or NOMBRE_QUINCEANERA_DEFECTO
    enlace_confirmacion = f"{enlace_invitacion(invitado, base_url)}{sufijo}"
    plantilla = (config.template_name or "invitacion_xv").strip()
    formato = formato_plantilla(plantilla)
    detalles = "" if formato != "completa" else (
        f"📅 *Cuándo:* {formatear_fecha_evento(evento)}\n"
        f"📍 *Dónde:* {lugar_evento(evento)}\n"
        f"👗 *Vestimenta:* {_param(evento.codigo_vestimenta if evento else '')}\n\n"
    )

    # Mismo texto que la plantilla (también se guarda en el chat del participante)
    if formato == "oficial":
        encabezado = (
            f"✨ Invitación Oficial — XV de {nombre_quinceanera} ✨\n\n"
            f"Hola, {nombre_saludo(invitado)} 👑\n\n"
            f"Está por cumplir quince años y quiere que seas parte de su cuento. 🌸\n\n"
        )
    else:
        encabezado = (
            f"Hola, {nombre_saludo(invitado)} ✨\n\n"
            f"*{nombre_quinceanera}* está por cumplir quince años y quiere que seas parte de su cuento. 👑🌸\n\n"
        )
    cuerpo_texto = (
        f"{encabezado}"
        f"{detalles}"
        f"Toca *Confirmar asistencia* para que reservemos tu lugar en su gran noche.\n\n"
        f"Si el botón no funciona, abre este enlace:\n{enlace_confirmacion}\n\n"
        f"_Este enlace es personal: por favor, no lo compartas._"
    )
    if formato == "corona":
        cuerpo_texto = texto_invitacion_corona(nombre_quinceanera, nombre_saludo(invitado), enlace_confirmacion)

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
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": telefono_e164,
            "type": "template",
            "template": {
                "name": plantilla,
                "language": {"code": (config.language_code or "es").strip()},
                "components": componentes_invitacion(invitado, enlace_confirmacion, formato, sufijo),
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
PLANTILLAS_CONFIRMACION = {"confirmacion_xv"}
CAMPOS_CONFIRMACION = ("quinceanera", "saludo", "mensaje_principal", "nombre", "respuesta", "edad", "alergias",
                       "mensaje", "cierre")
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
# Aprobadas en Meta: se usan si el panel no tiene `plantilla_confirmacion` (la confirmación siempre va por Meta).
# Diseño actual (aprobado el 2026-12-07): entra en uso al desplegar, sin ejecutar `plantilla_waba activar`.
PLANTILLA_CONFIRMACION_DEFECTO = "confirmacion_si_enlace_xv"


def _asiste(resumen: dict) -> bool:
    return resumen.get("asiste", resumen.get("respuesta") != "No podré asistir")


def cuerpo_confirmacion(asiste: bool) -> tuple:
    """(cuerpo, campos del resumen en el orden de {{1}}, {{2}}, …) para la respuesta dada."""
    if asiste:
        return CUERPO_CONFIRMACION_ASISTE, CAMPOS_CONFIRMACION_ASISTE
    return CUERPO_CONFIRMACION_NO_ASISTE, CAMPOS_CONFIRMACION_NO_ASISTE


def _rellenar(cuerpo: str, valores) -> str:
    for indice, valor in enumerate(valores, start=1):
        cuerpo = cuerpo.replace("{{%d}}" % indice, _param(valor))
    return cuerpo


def texto_confirmacion_whatsapp(resumen: dict, enlace: str = "", plantilla: str = "") -> str:
    """
    El texto de la plantilla que corresponde a la respuesta, con los valores puestos (API de Prime Code).
    `plantilla` (la de "asistiré" de una pareja) elige el diseño; sin ella, el diseño de CUERPO_CONFIRMACION_*.
    """
    if plantilla in PAREJAS_CONFIRMACION:
        cuerpo, campos = DISENOS_CONFIRMACION[plantilla if _asiste(resumen) else PAREJAS_CONFIRMACION[plantilla]]
    else:
        cuerpo, campos = cuerpo_confirmacion(_asiste(resumen))
    texto = _rellenar(cuerpo, [resumen.get(c) for c in campos])
    if enlace and "Si el botón no funciona" not in cuerpo:  # los diseños con el enlace escrito ya lo traen
        texto = texto.replace("con el botón de abajo.", f"aquí:\n{enlace}")
    return f"{texto}\n\n_{PIE_WHATSAPP}_"


def componentes_confirmacion(invitado, resumen: dict, campos=CAMPOS_CONFIRMACION, sufijo: str = "") -> list:
    """`sufijo` se agrega al token del botón (Meta solo admite la variable al final de la URL)."""
    return [
        {"type": "body", "parameters": [{"type": "text", "text": _param(resumen.get(c))} for c in campos]},
        {"type": "button", "sub_type": "url", "index": "0",
         "parameters": [{"type": "text", "text": f"{invitado.token}{sufijo}"}]},
    ]


def enviar_confirmacion_waba(invitado, resumen: dict | None = None, config=None) -> dict:
    """
    Confirma al invitado por WhatsApp su respuesta con los datos que registró (`resumen`, ver
    `invitacion_service.resumen_respuesta`). **Siempre por la API oficial de Meta** con plantilla aprobada:
    `ConfiguracionWABA.plantilla_confirmacion` o, si está vacía, `PLANTILLA_CONFIRMACION_DEFECTO` (con su hermana
    de "no podré asistir"). Nunca usa la API de Prime Code: si Meta falla devuelve el error y quien llama
    (`invitacion_service._confirmar_al_invitado`) prueba el otro canal (correo).
    """
    resumen = resumen or {}
    config = config or ConfiguracionWABA.objects.first()
    if not config or not config.phone_number_id or not config.access_token:
        return {"success": False, "error": "Credenciales de WABA no configuradas.", "code": "CONFIG_MISSING"}
    plantilla = (config.plantilla_confirmacion or "").strip() or PLANTILLA_CONFIRMACION_DEFECTO
    if plantilla in PAREJAS_CONFIRMACION:
        if not resumen:
            return {"success": False, "error": "Sin datos de confirmación.", "code": "DATA_MISSING"}
        asiste = _asiste(resumen)
        plantilla = plantilla if asiste else PAREJAS_CONFIRMACION[plantilla]
        # Botón …/i/{{1}} con {{1}} = "<token>/confirmar" (Meta solo admite la variable al final de la URL)
        components = componentes_confirmacion(invitado, resumen, DISENOS_CONFIRMACION[plantilla][1], "/confirmar")
    elif plantilla in PLANTILLAS_CONFIRMACION:
        components = componentes_confirmacion(invitado, resumen)
    else:
        components = [{"type": "body", "parameters": [
            {"type": "text", "text": invitado.nombres or invitado.saludo}]}]
    resultado = _enviar_plantilla(invitado.telefono, plantilla, components, config)
    if not resultado.get("success"):
        logger.info("Meta rechazó la confirmación (%s, %s)", plantilla, resultado.get("error"))
    return resultado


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


def enviar_invitacion_cancelada_waba(invitado, resumen: dict, config=None) -> dict:
    """Avisa por Meta que la invitación fue cancelada (`avisos_service.resumen_aviso`). Solo cuerpo; sin `Envio`."""
    components = [{"type": "body", "parameters": [
        {"type": "text", "text": _param(resumen.get(c))} for c in CAMPOS_INVITACION_CANCELADA]}]
    return _enviar_plantilla(invitado.telefono, PLANTILLA_INVITACION_CANCELADA, components, config, idioma=IDIOMA_AVISOS)


def enviar_datos_actualizados_waba(invitado, resumen: dict, config=None) -> dict:
    """Avisa por Meta que sus datos cambiaron (`avisos_service.resumen_aviso`), con el botón a su invitación; sin `Envio`."""
    components = componentes_confirmacion(invitado, resumen, CAMPOS_DATOS_ACTUALIZADOS, resumen["sufijo"])
    return _enviar_plantilla(invitado.telefono, PLANTILLA_DATOS_ACTUALIZADOS, components, config, idioma=IDIOMA_AVISOS)
