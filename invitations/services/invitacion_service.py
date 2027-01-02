"""
Invitación pública con verificación OTP (ver `.agents/skills/cambios-backend/CAMBIOS-BACKEND.md`).

Flujo:
1. `obtener_invitacion` + `datos_publicos`: abrir la invitación (solo nombres y contactos enmascarados).
2. `solicitar_otp`: código de 6 dígitos por correo; WhatsApp, solo de respaldo (guardado como HMAC, 5 min).
3. `verificar_otp`: devuelve un permiso firmado (30 min) y los datos completos.
4. `validar_permiso` + `registrar_respuesta_publica`: guarda la respuesta (solo el pase del titular).

Los errores se lanzan como `InvitacionError(status, data)`; la vista los convierte en respuesta HTTP.
Ninguna función depende del objeto `request`.
"""
import copy
import hashlib
import hmac
import logging
import math
import secrets
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from api.models import (
    Asistencia, Canal, CodigoVerificacion, EstadoInvitado, Evento, InvitacionWeb, Invitado, Pase, RegaloModo, RespuestaInvitado, Tutor,
    TipoDocumento, ConfiguracionPanel, configuracion_panel, contacto_invitado,
)
from invitations.services import plazo_service, respuestas_service
from common.services.utilidades import enmascarar_correo, enmascarar_telefono
from invitations.services.enlaces import enlace_confirmar, es_su_evento
from invitations.services.salida import bloqueo_de_salida
from messaging.services.correo_transporte import enviar_correo_simple
from invitations.services.mailtrap_service import NOMBRE_QUINCEANERA_DEFECTO, construir_contenido_confirmacion
from invitations.services.waba_service import enviar_codigo_otp_waba, nombre_saludo

logger = logging.getLogger(__name__)

SALT_PERMISO = "xvals.invitacion.permiso"


class InvitacionError(Exception):
    def __init__(self, status: int, data: dict):
        super().__init__(data.get("error", ""))
        self.status = status
        self.data = data


def _cfg(nombre: str, defecto):
    return getattr(settings, nombre, defecto)


# --------------------------------------------------------------------------- Invitación

def vencimiento(invitado: Invitado):
    """`vence` del invitado o, si está vacío, el de su evento (`plazo_service.expiracion`)."""
    return invitado.vence or plazo_service.expiracion(invitado.evento)


def _no_existe() -> InvitacionError:
    return InvitacionError(404, {"error": "La invitación no existe o fue anulada."})


def _abierta(invitado: Invitado) -> bool:
    """Ni cancelada o anulada, ni de un invitado anonimizado, ni de un quinceaños eliminado."""
    return (invitado.activa and not invitado.anonimizado_en
            and not (invitado.evento and invitado.evento.eliminado_en))


def _bloquear_abierta(invitado: Invitado) -> Invitado:
    """
    El invitado con la fila bloqueada, dentro de una transacción. 404 si lo cancelaron o eliminaron (a él o a su evento)
    después de validar el permiso: no se guarda nada y el permiso no se consume.
    """
    invitado = Invitado.objects.select_for_update().filter(pk=invitado.pk).first()
    if invitado is None or not _abierta(invitado):
        raise _no_existe()
    return invitado


def comprobar_evento(token: str, uuid_evento, evento_credencial=None) -> None:
    """
    404 si el invitado no es del evento que dice la llamada (`enlaces.es_su_evento`) o al que está atada la credencial
    (`evento_credencial`: su id, o None si es global).
    """
    invitado = Invitado.objects.select_related("evento").filter(token=token).first()
    if invitado and (evento_credencial not in (None, invitado.evento_id) or not es_su_evento(invitado, uuid_evento)):
        raise _no_existe()


def obtener_invitacion(token: str) -> Invitado:
    """
    404 si no existe, está anulada o su evento fue eliminado; 410 `invitacion_retirada` si el equipo retiró la tarjeta,
    `invitacion_expirada` si venció.
    """
    invitado = Invitado.objects.select_related("evento").filter(token=token).first()
    if not invitado or not _abierta(invitado):
        raise _no_existe()
    if invitado.evento and invitado.evento.invitacion_web == InvitacionWeb.RETIRADA:
        raise InvitacionError(410, {"error": "Esta invitación ya no está disponible.", "motivo": "invitacion_retirada"})
    if plazo_service.ya_paso(vencimiento(invitado)):
        raise InvitacionError(410, {"error": "La invitación ya venció.", "motivo": "invitacion_expirada"})
    return invitado


def telefono_local(telefono: str):
    """Teléfono para el formulario: 9 dígitos sin +51 (otros países se devuelven en E.164)."""
    telefono = (telefono or "").strip()
    if not telefono:
        return None
    if telefono.startswith("+51"):
        return telefono[3:]
    return telefono


def _asistencia(invitado: Invitado):
    if invitado.estado == EstadoInvitado.CONFIRMADO:
        return Asistencia.SI
    if invitado.estado == EstadoInvitado.RECHAZADO:
        return Asistencia.NO
    return None


def evento_publico(evento) -> dict | None:
    """
    Datos del quinceaños para la invitación, con lo vacío como null. Lista cerrada a propósito: se ve sin verificar el código, así que nunca lleva ids, dueños
    (`planner`, `anfitrion`), estado ni el regalo (`regalo_publico`).
    """
    if evento is None:
        return None
    return {
        "nombre_quinceanera": evento.nombre_quinceanera.strip() or None,
        "fecha": evento.fecha,
        "hora": str(evento.hora) if evento.hora else None,
        "zona_horaria": plazo_service.nombre_zona(evento),
        "lugar_nombre": evento.lugar_nombre or None,
        "lugar_direccion": evento.lugar_direccion or None,
        "lugar_maps_url": evento.lugar_maps_url or None,
        "codigo_vestimenta": evento.codigo_vestimenta or None,
        "nombre_completo_quinceanera": evento.nombre_completo_quinceanera or None,
        "padres": evento.padres or None,
        "padrinos": evento.padrinos or None,
        "lugar_referencia": evento.lugar_referencia or None,
        "lugar_referencia_maps_url": evento.lugar_referencia_maps_url or None,
    }


def regalo_publico(evento) -> dict | None:
    """
    El regalo, solo para quien verificó su código: el enlace se reenvía y esto lleva un número de Yape. None si se marcó
    `ninguno` o si nadie escribió un texto ni un número: `regalo_modo` nace en `opcional` sin que nadie lo elija.
    """
    if evento is None or evento.regalo_modo == RegaloModo.NINGUNO:
        return None
    texto, numero = evento.regalo_texto.strip(), evento.yape_numero
    if not (texto or numero):
        return None
    return {"modo": evento.regalo_modo, "texto": texto or None,
            "yape_titular": (evento.yape_titular or None) if numero else None, "yape_numero": numero or None}


# De `evento_publico`, lo que se ve sin ser invitado. El lugar nunca: la credencial es pública y es la fiesta de una menor
CAMPOS_TARJETA = ("nombre_quinceanera", "fecha", "hora", "zona_horaria", "codigo_vestimenta")


def tarjeta(evento_id: int) -> dict:
    """Lo que la tarjeta puede mostrar solo con su credencial. `evento` es null si se retiró; 404 si se eliminó."""
    evento = Evento.objects.filter(pk=evento_id).first()
    if evento is None:
        raise _no_existe()
    publico = evento_publico(evento)
    return {"uuid_publico": str(evento.uuid_publico), "invitacion_web": evento.invitacion_web,
            "evento": None if evento.invitacion_web == InvitacionWeb.RETIRADA else {c: publico[c] for c in CAMPOS_TARJETA}}


def exigidos_si_asiste(invitado: Invitado, config: ConfiguracionPanel) -> list:
    """Lo que el "sí" de la invitación pública exige (`RespuestaInvitacionSerializer`)."""
    return config.datos_faltantes_si_asiste(invitado) + config.contacto_faltante(invitado)


def datos_publicos(invitado: Invitado) -> dict:
    """Lo que se muestra antes del OTP: sin documento, contactos completos, edad ni mensaje."""
    asistencia = _asistencia(invitado)
    config = configuracion_panel(invitado.evento_id)
    return {
        "codigo": invitado.token,
        # Para que la diga al pedir ayuda. No abre nada. Con este nombre: `lugar_referencia` es otra cosa
        "referencia_soporte": invitado.referencia_soporte,
        "evento": evento_publico(invitado.evento),
        "invitado": {
            "nombres": invitado.nombres or None,
            "ap_paterno": invitado.ap_paterno or None,
            # Materno inactivo en el panel: no se muestra (y el formulario no lo pide)
            "ap_materno": (invitado.ap_materno or None) if config.activo("ap_materno") else None,
        },
        "contacto": {  # null si no hay dato o el campo está inactivo en el panel
            "whatsapp": enmascarar_telefono(contacto_invitado(invitado, Canal.WHATSAPP, config)),
            "correo": enmascarar_correo(contacto_invitado(invitado, Canal.CORREO, config)),
        },
        # Qué campos del formulario aplican: el materno puede estar desactivado; `ap_paterno` siempre es true
        # (ya no se configura; la clave se conserva por compatibilidad)
        "campos": {"ap_paterno": True, "ap_materno": config.activo("ap_materno"),
                   # Campos de la respuesta: el formulario los muestra solo si están activos
                   "alergias": config.respuesta_activo("alergias"), "mensaje": config.respuesta_activo("mensaje")},
        # El "sí" con formulario los exige (400 en esa clave si llegan vacíos)
        "campos_obligatorios": {c: config.respuesta_obligatorio(c) for c in config.CAMPOS_RESPUESTA},
        # Datos obligatorios que la invitación no tiene: el formulario los pide (puede faltar hasta el nombre)
        "datos_faltantes": config.datos_faltantes(invitado),
        # Lo que se le exigirá si responde "sí": aunque antes haya dicho que no, y con el contacto que le falte
        "datos_faltantes_si_asiste": exigidos_si_asiste(invitado, config),
        # Opcionales vacíos: el formulario los pregunta, sin exigirlos
        "datos_opcionales": config.datos_opcionales(invitado),
        **estado_bloqueo(invitado, config),
        # Fecha límite para responder (ISO con el desfase del evento, o null) y si ya pasó: el GET sigue en 200
        **plazo_service.estado_plazo(config, invitado.evento),
        "respuesta": {"asistencia": asistencia, "registrada": invitado.respondido_en} if asistencia else None,
        # Confirmó con sus datos (un "sí" con edad, hasta la respuesta vigente incluida): un "si" posterior puede
        # llegar sin formulario y se reutilizan. False sin vigente (p. ej. limpiada en el panel)
        "datos_registrados": respuestas_service.confirmacion_reutilizable(invitado) is not None,
        "canal_otp": canal_otp(invitado),
    }


MENSAJE_BLOQUEO = "Tu invitación aún no está lista: primero completa tus datos."


def estado_bloqueo(invitado: Invitado, config=None) -> dict:
    """
    `{bloqueada, motivo_bloqueo}` de la invitación pública. Bloqueada = tiene el aviso "Faltan datos" del panel
    (`ConfiguracionPanel.invitacion_bloqueada`): no puede responder ni recibir invitaciones; `/datos/` sigue.
    """
    bloqueada = (config or configuracion_panel(invitado.evento_id)).invitacion_bloqueada(invitado)
    return {"bloqueada": bloqueada, "motivo_bloqueo": ConfiguracionPanel.MOTIVO_BLOQUEO if bloqueada else None}


def error_bloqueo(faltantes: list) -> dict:
    """Cuerpo del 409 para una invitación bloqueada (respuesta del invitado; al invitar cambia el texto)."""
    return {"motivo": ConfiguracionPanel.MOTIVO_BLOQUEO, "error": MENSAJE_BLOQUEO, "datos_faltantes": faltantes}


def respuesta_publica(invitado: Invitado, config=None):
    """
    La respuesta registrada, como la ve el invitado tras verificar su código (`datos_completos`, el 201 y el 409
    "ya confirmada" de `POST /api/respuestas/`): `{asistencia, edad (texto), alergias, mensaje}` o None si no
    respondió. Alergias / mensaje inactivos en el panel salen en null (siguen guardados). Solo para peticiones con
    el permiso del OTP ya validado: trae datos personales.
    """
    asistencia = _asistencia(invitado)
    if not asistencia:
        return None
    config = config or configuracion_panel(invitado.evento_id)
    return {
        "asistencia": asistencia,
        "edad": str(invitado.edad) if invitado.edad is not None else None,
        "alergias": (invitado.restricciones_alimentarias or None) if config.respuesta_activo("alergias") else None,
        "mensaje": (invitado.mensaje_para_quinceanera or None) if config.respuesta_activo("mensaje") else None,
    }


def datos_completos(invitado: Invitado) -> dict:
    # Los campos desactivados en el panel no se muestran (siguen guardados)
    config = configuracion_panel(invitado.evento_id)
    respuesta = respuesta_publica(invitado, config)
    documento = invitado.documento if config.activo("dni") else ""
    return {
        "datos": {
            "tipo_doc": invitado.tipo_doc if documento else None,
            "documento": documento or None,
            "correo": contacto_invitado(invitado, Canal.CORREO, config) or None,
            "telefono": telefono_local(contacto_invitado(invitado, Canal.WHATSAPP, config)),
        },
        "datos_faltantes": config.datos_faltantes(invitado),
        "datos_faltantes_si_asiste": exigidos_si_asiste(invitado, config),
        "datos_opcionales": config.datos_opcionales(invitado),
        **estado_bloqueo(invitado, config),  # tras completar en /datos/, la invitación sabe que ya se desbloqueó
        **plazo_service.estado_plazo(config, invitado.evento),
        "respuesta": respuesta,
        # Solo tras verificar (nunca en `datos_publicos`): `pases_asignados` tal cual, ya son los extra
        "pases_extra": pases_extra(invitado),
        "regalo": regalo_publico(invitado.evento),
    }


# --------------------------------------------------------------------------- OTP

def _hash_otp(invitado_id: int, canal: str, codigo: str) -> str:
    mensaje = f"{invitado_id}:{canal}:{codigo}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), mensaje, hashlib.sha256).hexdigest()


def _destino(invitado: Invitado, canal: str) -> str:
    """Dato del canal, o "" si no lo tiene o el campo está inactivo en el panel."""
    return contacto_invitado(invitado, canal)


def _enviar_codigo(invitado: Invitado, canal: str, codigo: str) -> dict:
    bloqueo = bloqueo_de_salida(invitado)
    if bloqueo:
        return bloqueo
    if canal == Canal.WHATSAPP:
        return enviar_codigo_otp_waba(invitado, codigo)
    contexto = {
        "codigo": codigo,
        "minutos": max(1, _cfg("OTP_VALIDEZ_SEGUNDOS", 300) // 60),
        "nombres": invitado.nombres,
        "nombre_quinceanera": (invitado.evento.nombre_quinceanera if invitado.evento else None)
        or NOMBRE_QUINCEANERA_DEFECTO,
    }
    return enviar_correo_simple(
        invitado.correo,
        f"Tu código es {codigo}",
        render_to_string("emails/codigo_otp.txt", contexto),
        html=render_to_string("emails/codigo_otp.html", contexto),
        nombre=invitado.nombre_completo,
        categoria="otp",
    )


def canal_otp(invitado: Invitado):
    """Por dónde sale su código si no pide otra cosa: correo; WhatsApp si no tiene correo; None sin contacto."""
    return next((c for c in (Canal.CORREO, Canal.WHATSAPP) if _destino(invitado, c)), None)


def _limite_otp(motivo: str, segundos: float, error: str) -> InvitacionError:
    return InvitacionError(429, {"motivo": motivo, "reenviar_en": max(1, math.ceil(segundos)), "error": error})


def _exigir_respaldo(recientes: list, ahora) -> None:
    """
    WhatsApp es solo el respaldo del correo (cada código por ahí cuesta). `recientes`: los códigos de la última hora, del
    más nuevo al más viejo. Lanza 409 `requiere_correo` si no pidió antes uno por correo, 429 `limite_whatsapp` tras
    OTP_MAX_WHATSAPP_HORA y 429 `espera_reenvio` si el del correo aún puede estar llegando.
    """
    por_correo = next((r for r in recientes if r.canal == Canal.CORREO), None)
    if por_correo is None:
        raise InvitacionError(409, {"motivo": "requiere_correo",
                                    "error": "Primero pide tu código por correo. Si no te llega, pídelo por WhatsApp."})
    por_whatsapp = [r for r in recientes if r.canal == Canal.WHATSAPP]
    maximo = _cfg("OTP_MAX_WHATSAPP_HORA", 2)
    if len(por_whatsapp) >= maximo:
        libre = por_whatsapp[maximo - 1].creado + timedelta(hours=1) if maximo else ahora + timedelta(hours=1)
        raise _limite_otp("limite_whatsapp", (libre - ahora).total_seconds(),
                          "Ya no puedes pedir más códigos por WhatsApp por ahora. Pídelo por correo.")
    falta = _cfg("OTP_REENVIO_SEGUNDOS", 30) - (ahora - por_correo.creado).total_seconds()
    if not por_correo.usado and falta > 0:  # usado: no salió, o ya no sirve
        raise _limite_otp("espera_reenvio", falta, "Espera unos segundos: tu código puede estar llegando al correo.")


def _codigos_recientes(invitado: Invitado, ahora) -> list:
    return list(CodigoVerificacion.objects.filter(invitado=invitado, creado__gte=ahora - timedelta(hours=1))
                .order_by("-creado", "-pk"))


def _exigir_limites(recientes: list, canal: str, con_respaldo: bool, ahora) -> None:
    """429 (o 409) si ahora no se puede enviar otro código por ese canal. `con_respaldo`: tiene correo."""
    maximo = _cfg("OTP_MAX_ENVIOS_HORA", 5)
    if len(recientes) >= maximo:
        libre = recientes[maximo - 1].creado + timedelta(hours=1)
        raise _limite_otp("limite_envios", (libre - ahora).total_seconds(),
                          "Pediste demasiados códigos. Inténtalo más tarde.")
    if canal == Canal.WHATSAPP and con_respaldo:
        _exigir_respaldo(recientes, ahora)
    ultimo = next((r for r in recientes if r.canal == canal), None)
    if ultimo:
        falta = _cfg("OTP_REENVIO_SEGUNDOS", 30) - (ahora - ultimo.creado).total_seconds()
        if falta > 0:
            raise _limite_otp("espera_reenvio", falta, "Espera unos segundos para pedir otro código.")


def _alternativa(invitado: Invitado, canal: str):
    """`{canal: "whatsapp", disponible_en: segundos}` tras pedir un código por correo, o None si ya no hay respaldo."""
    if canal != Canal.CORREO or not _destino(invitado, Canal.WHATSAPP):
        return None
    ahora = timezone.now()
    try:
        _exigir_limites(_codigos_recientes(invitado, ahora), Canal.WHATSAPP, True, ahora)
    except InvitacionError as e:
        if e.data["motivo"] != "espera_reenvio":
            return None
        return {"canal": Canal.WHATSAPP, "disponible_en": e.data["reenviar_en"]}
    return {"canal": Canal.WHATSAPP, "disponible_en": 0}


def solicitar_otp(invitado: Invitado, canal: str = None) -> dict:
    """
    Genera y envía un código nuevo (invalida los anteriores de todos los canales: un solo código vigente). Sin `canal`,
    por el de `canal_otp`. WhatsApp, para quien tiene correo, es solo el respaldo (`_exigir_respaldo`).
    429 `{motivo, reenviar_en, error}`: `espera_reenvio` (OTP_REENVIO_SEGUNDOS desde el último del mismo canal; un envío
    fallido cuenta), `limite_whatsapp` o `limite_envios` (OTP_MAX_ENVIOS_HORA en la última hora, sumando los dos).
    502 `envio_fallido` si el proveedor no lo aceptó. `alternativa`: ver `_alternativa`.
    """
    canal = canal or canal_otp(invitado)
    if not canal or not _destino(invitado, canal):
        raise InvitacionError(400, {"error": "La invitación no tiene ese medio de contacto."})
    # Plazo vencido y sin respuesta vigente: el código no le serviría para nada (y cuesta un mensaje). Con
    # respuesta vigente sí: ver su confirmación y completar datos
    if invitado.respuesta_vigente_id is None:
        exigir_plazo(invitado)

    ahora = timezone.now()
    validez = _cfg("OTP_VALIDEZ_SEGUNDOS", 300)

    with transaction.atomic():
        # Bloquea al invitado para que dos solicitudes simultáneas no salten los límites
        Invitado.objects.select_for_update().filter(pk=invitado.pk).first()
        _exigir_limites(_codigos_recientes(invitado, ahora), canal, bool(_destino(invitado, Canal.CORREO)), ahora)

        codigo = f"{secrets.randbelow(10 ** 6):06d}"
        CodigoVerificacion.objects.filter(invitado=invitado, usado=False).update(usado=True)
        registro = CodigoVerificacion.objects.create(
            invitado=invitado, canal=canal, hash=_hash_otp(invitado.pk, canal, codigo),
            expira=ahora + timedelta(seconds=validez),
        )

    resultado = _enviar_codigo(invitado, canal, codigo)
    if not resultado.get("success"):
        # Nunca se registra el código en los logs
        logger.warning("No se pudo enviar el OTP (invitado %s, %s): %s", invitado.pk, canal, resultado.get("error"))
        registro.usado = True
        registro.save(update_fields=["usado"])
        alternativa = _alternativa(invitado, canal)
        raise InvitacionError(502, {
            "motivo": "envio_fallido", "alternativa": alternativa,
            "error": "No pudimos enviar el código a tu correo. Pídelo por WhatsApp." if alternativa
            else "No pudimos enviar el código. Inténtalo en unos minutos."})

    return {"reenviar_en": _cfg("OTP_REENVIO_SEGUNDOS", 30), "expira_en": validez, "canal": canal,
            "alternativa": _alternativa(invitado, canal)}


def verificar_otp(invitado: Invitado, canal: str, otp: str) -> dict:
    """
    Valida el código vigente del canal. 400 `{intentos_restantes}` si no coincide,
    410 si venció (o no hay código activo), 429 tras 5 intentos fallidos.
    """
    max_intentos = _cfg("OTP_MAX_INTENTOS", 5)
    with transaction.atomic():
        registro = (
            CodigoVerificacion.objects.select_for_update()
            .filter(invitado=invitado, canal=canal, usado=False)
            .order_by("-creado").first()
        )
        if not registro:
            raise InvitacionError(410, {"error": "El código venció. Pide uno nuevo."})
        if registro.intentos >= max_intentos:
            raise InvitacionError(429, {"intentos_restantes": 0, "error": "Demasiados intentos. Pide un código nuevo."})
        if timezone.now() > registro.expira:
            registro.usado = True
            registro.save(update_fields=["usado"])
            raise InvitacionError(410, {"error": "El código venció. Pide uno nuevo."})

        otp = (otp or "").strip()
        if not (otp.isdigit() and hmac.compare_digest(registro.hash, _hash_otp(invitado.pk, canal, otp))):
            registro.intentos += 1
            restantes = max_intentos - registro.intentos
            if restantes <= 0:
                registro.usado = True
                registro.save(update_fields=["intentos", "usado"])
                bloqueado = True
            else:
                registro.save(update_fields=["intentos"])
                bloqueado = False
        else:
            registro.usado = True
            registro.save(update_fields=["usado"])
            bloqueado = None

    # Los errores se lanzan fuera del atomic para que el intento fallido quede guardado
    if bloqueado is True:
        raise InvitacionError(429, {"intentos_restantes": 0, "error": "Demasiados intentos. Pide un código nuevo."})
    if bloqueado is False:
        raise InvitacionError(400, {"intentos_restantes": restantes, "error": "El código no es correcto."})

    vida = _cfg("PERMISO_INVITACION_SEGUNDOS", 1800)
    permiso = signing.TimestampSigner(salt=SALT_PERMISO).sign_object(
        # "e" = vencimiento (epoch); "n" = id único: el permiso sirve para una sola respuesta; "o" = emisión
        # (un permiso emitido antes de que el panel cambie la respuesta vigente ya no sirve)
        {"i": invitado.pk, "c": canal, "t": invitado.token, "e": int(timezone.now().timestamp()) + vida,
         "n": secrets.token_hex(16), "o": timezone.now().timestamp()}
    )
    return {"token": permiso, "expira_en": vida, **datos_completos(invitado)}


MOTIVOS_PERMISO = {
    "permiso_falta": "Primero verifica tu código OTP para enviar tu respuesta.",
    "permiso_vencido": "Tu código OTP ya venció. Pide uno nuevo para enviar tu respuesta.",
    "permiso_usado": "Tu código OTP ya se usó para enviar una respuesta. Pide uno nuevo para cambiarla.",
    "permiso_invalido": "Tu código OTP no es válido. Pide uno nuevo para enviar tu respuesta.",
    "permiso_otra_invitacion": "Tu código OTP es de otra invitación. Pide uno nuevo para enviar tu respuesta.",
}


def _sin_permiso(motivo: str, codigo: str = "") -> InvitacionError:
    """
    401 que le dice al frontend por qué y que pida un OTP nuevo. Incluye los contactos
    enmascarados de la invitación para mostrar a dónde se enviará el código.
    """
    # `advertencia` es el texto para mostrarle al invitado; `error` se mantiene por compatibilidad
    data = {"error": MOTIVOS_PERMISO[motivo], "advertencia": MOTIVOS_PERMISO[motivo], "motivo": motivo, "pedir_otp": True}
    invitado = Invitado.objects.filter(token=codigo).first() if codigo else None
    if invitado and _abierta(invitado):
        data["contacto"] = datos_publicos(invitado)["contacto"]
    return InvitacionError(401, data)


def validar_permiso(permiso: str, codigo: str) -> tuple:
    """
    Valida el permiso del OTP en **cada** respuesta (asistiré y no asistiré).
    Devuelve (invitado, canal, segundos_restantes, permiso_id). 401 con `motivo` y `pedir_otp: true`
    si falta, venció, ya se usó para una respuesta, es inválido o es de otra invitación.
    """
    if not permiso:
        raise _sin_permiso("permiso_falta", codigo)
    vida = _cfg("PERMISO_INVITACION_SEGUNDOS", 1800)
    signer = signing.TimestampSigner(salt=SALT_PERMISO)
    try:
        datos = signer.unsign_object(permiso, max_age=vida)
    except signing.SignatureExpired:
        raise _sin_permiso("permiso_vencido", codigo)
    except signing.BadSignature:
        raise _sin_permiso("permiso_invalido", codigo)
    if not codigo or datos.get("t") != codigo:
        raise _sin_permiso("permiso_otra_invitacion", codigo)
    invitado = obtener_invitacion(codigo)
    if invitado.pk != datos.get("i") or datos.get("c") not in Canal.values:
        raise _sin_permiso("permiso_otra_invitacion", codigo)
    permiso_id = datos.get("n")
    if not permiso_id:
        raise _sin_permiso("permiso_invalido", codigo)
    if RespuestaInvitado.objects.filter(permiso_id=permiso_id).exists():
        raise _sin_permiso("permiso_usado", codigo)
    # Emitido antes de que el panel limpiara, revirtiera o restaurara la respuesta: pide un OTP nuevo
    emitido = datos.get("o", datos.get("e", 0) - vida)
    if invitado.respuesta_cambiada_en and invitado.respuesta_cambiada_en.timestamp() > emitido:
        raise _sin_permiso("permiso_vencido", codigo)
    restantes = int(datos["e"] - timezone.now().timestamp()) if "e" in datos else vida
    return invitado, datos["c"], max(0, restantes), permiso_id


def estado_permiso(permiso: str, codigo: str) -> dict:
    """Para consultar antes de enviar: si sigue vigente y cuántos segundos le quedan."""
    _, canal, restantes, _ = validar_permiso(permiso, codigo)
    return {"valido": True, "canal": canal, "expira_en": restantes}


# --------------------------------------------------------------------------- Respuesta

def exigir_plazo(invitado: Invitado) -> None:
    """
    410 `plazo_vencido` si pasó la fecha límite para responder (`plazo_service.plazo_vencido`). Lo usan la respuesta
    pública (en la vista, antes de revisar el formulario, y otra vez al guardar) y el pedido de código de quien no
    respondió. El panel nunca la llama.
    """
    try:
        plazo_service.exigir_plazo(configuracion_panel(invitado.evento_id), invitado.evento)
    except plazo_service.PlazoVencido as e:
        raise InvitacionError(410, e.data)


def faltantes_tras_responder(invitado: Invitado, datos: dict) -> list:
    """
    El aviso "Faltan datos" que tendría el invitado si se guardara esta respuesta (vacío = no queda bloqueado):
    con los datos que trae (completar y nombres) y, si es "sí", ya confirmado. Un "no" se evalúa con su estado
    actual: quien está bloqueado tampoco puede responder que no.
    """
    copia = copy.copy(invitado)
    _aplicar_datos_faltantes(copia, datos.get("completar") or {})
    for campo in ("nombres", "ap_paterno", "ap_materno"):
        if datos.get(campo):
            setattr(copia, campo, datos[campo])
    if datos["asistencia"] == Asistencia.SI:
        copia.estado = EstadoInvitado.CONFIRMADO
    return configuracion_panel(invitado.evento_id).datos_faltantes_panel(copia)


def registrar_respuesta_publica(invitado: Invitado, datos: dict, canal: str, ip=None, user_agent: str = "",
                                permiso_id: str = None):
    """
    Guarda la respuesta en el historial (`RespuestaInvitado`), la deja como `respuesta_vigente` y recalcula al
    invitado desde ella (`respuestas_service.aplicar_respuesta_vigente`). Solo toca el pase 1 (titular); los pases
    2..N y `pases_confirmados` se gestionan desde el panel. 409 si confirma cuando ya estaba confirmado.
    Al guardarse, el permiso (`permiso_id`) queda usado: para otra respuesta hace falta un OTP nuevo.
    Devuelve `(respuesta, confirmacion)`, con
    `confirmacion = {"canal", "enviada"}` o `None` si no se intentó enviar nada.
    """
    ahora = timezone.now()
    asiste = datos["asistencia"] == Asistencia.SI

    with transaction.atomic():
        invitado = _bloquear_abierta(invitado)
        # Dentro del bloqueo: dos envíos simultáneos con el mismo permiso no pasan los dos
        if permiso_id and RespuestaInvitado.objects.filter(permiso_id=permiso_id).exists():
            raise _sin_permiso("permiso_usado", invitado.token)
        # Con la hora del momento de escribir: un formulario abierto antes del límite y enviado después no pasa
        exigir_plazo(invitado)
        if asiste and invitado.estado == EstadoInvitado.CONFIRMADO:
            # Con lo que quedó registrado (p. ej. confirmó desde otro dispositivo); el permiso ya se validó
            raise InvitacionError(409, {"error": "Tu asistencia ya está confirmada.",
                                        "respuesta": respuesta_publica(invitado)})
        # Invitación bloqueada por datos incompletos: no puede responder ("sí" ni "no"). Se evalúa sobre cómo
        # quedaría con lo que trae esta respuesta (el "sí" con formulario puede completarlos). Antes de
        # guardar nada: el permiso no se consume.
        faltantes = faltantes_tras_responder(invitado, datos)
        if faltantes:
            raise InvitacionError(409, error_bloqueo(faltantes))

        respuesta = guardar_respuesta(invitado, datos, canal, ip=ip, user_agent=user_agent, permiso_id=permiso_id)

    # Ya confirmada la transacción: el resultado del envío va en la respuesta HTTP
    confirmacion = confirmar_al_invitado(invitado, respuesta)
    avisar_al_catering(invitado, respuesta)
    return respuesta, confirmacion and {"canal": confirmacion["canal"], "enviada": confirmacion["enviada"]}


def guardar_respuesta(invitado: Invitado, datos: dict, verificado_por: str, ip=None, user_agent: str = "",
                      permiso_id: str = None, registrado_por=None) -> RespuestaInvitado:
    """
    Crea la fila del historial con `datos` (ya validados), la deja como `respuesta_vigente` y recalcula al invitado
    desde ella. Dentro de una transacción y con el invitado ya bloqueado (`select_for_update`). La usan la respuesta
    pública y la inscripción del panel (`inscripcion_service`, `verificado_por="panel"` + `registrado_por`).
    """
    respuesta = RespuestaInvitado.objects.create(
        invitado=invitado,
        asistencia=datos["asistencia"],
        edad=datos.get("edad"),
        alergias=datos.get("alergias", ""),
        mensaje=datos.get("mensaje", ""),
        consentimiento=datos.get("consentimiento", ""),
        tutor_parentesco=datos.get("tutor_parentesco", ""),
        tutor_nombre=datos.get("tutor_nombre", ""),
        tutor_dni=datos.get("tutor_dni", ""),
        verificado_por=verificado_por,
        registrado_por=registrado_por,
        ip=ip,
        user_agent=(user_agent or "")[:500],
        permiso_id=permiso_id,
    )

    # Datos del registro que completó (solo vacíos) y nombres del "sí": nunca los toca el historial
    _aplicar_datos_faltantes(invitado, datos.get("completar") or {})
    if datos["asistencia"] == Asistencia.SI:
        for campo in ("nombres", "ap_paterno", "ap_materno"):
            if datos.get(campo):
                setattr(invitado, campo, datos[campo])
    # La nueva respuesta pasa a ser la vigente: estado, edad, alergias, mensaje, Tutor (consentimiento,
    # Ley 29733) y pase 1 se recalculan desde ella (nunca borra acompañantes). `canal_preferido` no cambia
    canal_anterior = invitado.canal_preferido
    invitado.respuesta_vigente = respuesta
    respuestas_service.aplicar_respuesta_vigente(invitado, desde_panel=False)
    if canal_anterior != invitado.canal_preferido:
        invitado.canal_preferido = canal_anterior
        invitado.save(update_fields=["canal_preferido", "actualizado_en"])
    return respuesta


def _aplicar_datos_faltantes(invitado: Invitado, limpios: dict) -> list:
    """
    Pone en el invitado (ya bloqueado) los datos que completó desde la invitación, solo si siguen vacíos:
    nunca sobrescribe lo que registró el anfitrión. No guarda. Devuelve los campos que llenó.
    """
    llenados = []
    for campo, valor in limpios.items():
        if campo == "dni":
            if not (invitado.documento or "").strip():
                invitado.tipo_doc, invitado.documento = TipoDocumento.DNI, valor
                llenados.append(campo)
        elif not str(getattr(invitado, campo) or "").strip():
            setattr(invitado, campo, valor)
            llenados.append(campo)
    return llenados


def completar_datos(invitado: Invitado, limpios: dict) -> dict:
    """
    `POST /api/invitacion/<token>/datos/`: guarda los datos faltantes que completó el invitado (ya validados
    por `DatosFaltantesSerializer`). No consume el permiso del OTP ni cambia su respuesta.
    Devuelve `{"completados": [campos], **datos_completos}`.
    """
    with transaction.atomic():
        invitado = _bloquear_abierta(invitado)
        llenados = _aplicar_datos_faltantes(invitado, limpios)
        if llenados:
            invitado.save()
    return {"completados": llenados, **datos_completos(invitado)}


AVISO_SIN_PASES_EXTRA ="Tu invitación es personal y válida solo para ti: no incluye pases adicionales ni acompañantes."


def avisar_al_catering(invitado: Invitado, respuesta: RespuestaInvitado) -> None:
    """Correo al catering con las alergias de un "sí" (si hay y están activas en Ajustes). Nunca lanza."""
    if (respuesta.asistencia == Asistencia.SI and respuesta.alergias and _cfg("CATERING_CORREO", "")
            and not bloqueo_de_salida(invitado)
            and configuracion_panel(invitado.evento_id).respuesta_activo("alergias")):  # alergias desactivadas: sin aviso
        try:
            # La política de privacidad promete enviar solo nombre + alergias
            enviar_correo_simple(
                settings.CATERING_CORREO,
                f"Alergias / restricciones — {invitado.nombre_completo}",
                f"Invitado: {invitado.nombre_completo}\nAlergias o restricciones: {respuesta.alergias}\n",
                categoria="catering",
            )
        except Exception:
            logger.exception("Falló el aviso al catering (invitado %s)", invitado.pk)


SIN_DATO = "—"


def pases_extra(invitado: Invitado) -> int:
    """
    Acompañantes que se le comunican al invitado en la confirmación:
    `pases_asignados` ya son los pases extra (el panel los registra así; el del titular va aparte).
    """
    return invitado.pases_asignados or 0


def resumen_respuesta(invitado: Invitado, respuesta: RespuestaInvitado) -> dict:
    """
    Datos que el invitado registró, listos para la confirmación por correo. Ningún valor queda vacío.
    """
    evento = invitado.evento
    config = configuracion_panel(invitado.evento_id)
    quinceanera = (evento.nombre_quinceanera if evento else None) or NOMBRE_QUINCEANERA_DEFECTO
    asiste = respuesta.asistencia == Asistencia.SI
    if asiste:
        mensaje_principal = f"Registramos tu asistencia a los XV de {quinceanera}. ¡Te esperamos!"
        extra = pases_extra(invitado)
        cierre = AVISO_SIN_PASES_EXTRA if not extra else (
            f"Tu invitación incluye tu pase y {extra} {'pase extra' if extra == 1 else 'pases extra'}."
        )
    else:
        mensaje_principal = f"Registramos que no podrás asistir a los XV de {quinceanera}. ¡Gracias por avisarnos!"
        cierre = "Si cambias de opinión, vuelve a abrir tu invitación para actualizar tu respuesta."
    tutor = ""
    if respuesta.consentimiento == "tutor" and respuesta.tutor_nombre:
        tutor = f"{respuesta.get_tutor_parentesco_display() or respuesta.tutor_parentesco} · {respuesta.tutor_nombre}"

    resumen = {
        "asiste": asiste,
        "quinceanera": quinceanera,
        "saludo": nombre_saludo(invitado),
        "mensaje_principal": mensaje_principal,
        "nombre": nombre_saludo(invitado),  # solo nombre y apellido: "Jhosep Gómez"
        # Nombres y apellidos (sin el materno si está inactivo): "Raul Quispe Sánchez"
        "nombre_completo": config.nombre_visible(invitado) or nombre_saludo(invitado),
        "nombres": invitado.nombres or SIN_DATO,
        "apellidos": " ".join(p for p in (invitado.ap_paterno, invitado.ap_materno if config.activo("ap_materno") else "")
                              if p) or SIN_DATO,
        "pases_extra": str(pases_extra(invitado)) if asiste else SIN_DATO,
        "respuesta": "Asistiré" if asiste else "No podré asistir",
        "edad": f"{respuesta.edad} años" if asiste and respuesta.edad else SIN_DATO,
        "alergias": (respuesta.alergias or "Ninguna") if asiste else SIN_DATO,
        "mensaje": respuesta.mensaje or SIN_DATO,
        "tutor": tutor,
        "cierre": cierre,
        "enlace": enlace_confirmar(invitado),  # .../i/<token>/confirmar
    }
    # Alergias / palabras desactivadas en el panel: fuera del correo
    if not config.respuesta_activo("alergias"):
        resumen["alergias"] = SIN_DATO
    if not config.respuesta_activo("mensaje"):
        resumen["mensaje"] = SIN_DATO
    datos = [("Nombre", resumen["nombre"]), ("Respuesta", resumen["respuesta"])]
    if asiste:
        datos.append(("Edad", resumen["edad"]))
        datos.append(("Pases extra", resumen["pases_extra"]))
        if config.respuesta_activo("alergias"):
            datos.append(("Alergias o restricciones", resumen["alergias"]))
        if tutor:
            datos.append(("Autoriza (menor de 14)", tutor))
    if config.respuesta_activo("mensaje"):
        datos.append(("Mensaje para la quinceañera", resumen["mensaje"]))
    resumen["datos"] = datos
    if tutor:
        resumen["edad"] = f"{resumen['edad']} (autoriza: {tutor})"
    return resumen


def _enviar_confirmacion(invitado: Invitado, resumen: dict) -> dict:
    bloqueo = bloqueo_de_salida(invitado)
    if bloqueo:
        return bloqueo
    contenido = construir_contenido_confirmacion(invitado, resumen)
    return enviar_correo_simple(
        invitado.correo, contenido["subject"], contenido["text"], html=contenido["html"],
        nombre=invitado.nombre_completo, categoria="confirmacion",
    )


ERROR_CONFIRMACION = "No se pudo enviar la confirmación."
def confirmar_al_invitado(invitado: Invitado, respuesta: RespuestaInvitado):
    """
    Envía la confirmación por correo y lo anota en la respuesta (`canal_confirmacion`, `confirmacion_enviada`). Devuelve
    `{"canal", "enviada", "error", "code", "dudoso"}` o None si no tiene correo. `error` es None si salió; `code`, también
    si falló por algo imprevisto del servidor. `dudoso`: no se sabe si llegó (`correo_transporte._post_mailtrap`). Nunca lanza. Llamar después del commit.
    """
    if not _destino(invitado, Canal.CORREO):
        return None
    confirmacion = {"canal": Canal.CORREO, "enviada": False, "error": ERROR_CONFIRMACION, "code": None,
                    "dudoso": False}
    try:
        resultado = _enviar_confirmacion(invitado, resumen_respuesta(invitado, respuesta))
        if resultado.get("success"):
            confirmacion.update(enviada=True, error=None)
        else:
            confirmacion["error"] = str(resultado.get("error") or ERROR_CONFIRMACION)
            confirmacion["code"] = resultado.get("code") or None
            confirmacion["dudoso"] = bool(resultado.get("dudoso"))
            logger.info("Confirmación no enviada al invitado %s: %s", invitado.pk, resultado.get("error"))
    except Exception:
        logger.exception("Falló la confirmación al invitado %s", invitado.pk)
    respuesta.canal_confirmacion = confirmacion["canal"]
    respuesta.confirmacion_enviada = confirmacion["enviada"]
    respuesta.save(update_fields=["canal_confirmacion", "confirmacion_enviada"])
    return confirmacion
