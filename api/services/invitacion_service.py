"""
Invitación pública con verificación OTP (ver `.agents/skills/cambios-backend/CAMBIOS-BACKEND.md`).

Flujo:
1. `obtener_invitacion` + `datos_publicos`: abrir la invitación (solo nombres y contactos enmascarados).
2. `solicitar_otp`: código de 6 dígitos por WhatsApp o correo (guardado como HMAC, 10 min).
3. `verificar_otp`: devuelve un permiso firmado (30 min) y los datos completos.
4. `validar_permiso` + `registrar_respuesta_publica`: guarda la respuesta (solo el pase del titular).

Los errores se lanzan como `InvitacionError(status, data)`; la vista los convierte en respuesta HTTP.
Ninguna función depende del objeto `request`.
"""
import hashlib
import hmac
import logging
import math
import secrets
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from api.models import (
    Asistencia, Canal, CodigoVerificacion, EstadoInvitado, Invitado, Pase, RespuestaInvitado, Tutor,
)
from api.services.mailtrap_service import NOMBRE_QUINCEANERA_DEFECTO, enviar_correo_simple
from api.services.waba_service import enviar_codigo_otp_waba, enviar_confirmacion_waba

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
    """`vence` del invitado o, si está vacío, el fin del día del evento (en su zona horaria)."""
    if invitado.vence:
        return invitado.vence
    evento = invitado.evento
    if evento and evento.fecha:
        try:
            zona = ZoneInfo(evento.zona_horaria or "America/Lima")
        except Exception:
            zona = ZoneInfo("America/Lima")
        return datetime.combine(evento.fecha, time.max, tzinfo=zona)
    return None


def obtener_invitacion(token: str) -> Invitado:
    """404 si no existe o está anulada; 410 si venció."""
    invitado = Invitado.objects.select_related("evento").filter(token=token).first()
    if not invitado or not invitado.activa:
        raise InvitacionError(404, {"error": "La invitación no existe o fue anulada."})
    vence = vencimiento(invitado)
    if vence and timezone.now() > vence:
        raise InvitacionError(410, {"error": "La invitación ya venció."})
    return invitado


def enmascarar_correo(correo: str):
    correo = (correo or "").strip()
    if "@" not in correo:
        return None
    usuario, dominio = correo.rsplit("@", 1)
    return f"{usuario[:2]}{'*' * max(3, len(usuario) - 2)}@{dominio}"


def enmascarar_telefono(telefono: str):
    digitos = "".join(c for c in (telefono or "") if c.isdigit())
    if len(digitos) < 3:
        return None
    return f"*** *** {digitos[-3:]}"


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


def datos_publicos(invitado: Invitado) -> dict:
    """Lo que se muestra antes del OTP: sin documento, contactos completos, edad ni mensaje."""
    asistencia = _asistencia(invitado)
    return {
        "codigo": invitado.token,
        "invitado": {
            "nombres": invitado.nombres or None,
            "ap_paterno": invitado.ap_paterno or None,
            "ap_materno": invitado.ap_materno or None,
        },
        "contacto": {
            "whatsapp": enmascarar_telefono(invitado.telefono),
            "correo": enmascarar_correo(invitado.correo),
        },
        "respuesta": {"asistencia": asistencia, "registrada": invitado.respondido_en} if asistencia else None,
    }


def datos_completos(invitado: Invitado) -> dict:
    asistencia = _asistencia(invitado)
    respuesta = None
    if asistencia:
        respuesta = {
            "asistencia": asistencia,
            "edad": str(invitado.edad) if invitado.edad is not None else None,
            "alergias": invitado.restricciones_alimentarias or None,
            "mensaje": invitado.mensaje_para_quinceanera or None,
        }
    return {
        "datos": {
            "tipo_doc": invitado.tipo_doc if invitado.documento else None,
            "documento": invitado.documento or None,
            "correo": invitado.correo or None,
            "telefono": telefono_local(invitado.telefono),
        },
        "respuesta": respuesta,
    }


# --------------------------------------------------------------------------- OTP

def _hash_otp(invitado_id: int, canal: str, codigo: str) -> str:
    mensaje = f"{invitado_id}:{canal}:{codigo}".encode()
    return hmac.new(settings.SECRET_KEY.encode(), mensaje, hashlib.sha256).hexdigest()


def _destino(invitado: Invitado, canal: str) -> str:
    return (invitado.telefono if canal == Canal.WHATSAPP else invitado.correo or "").strip()


def _enviar_codigo(invitado: Invitado, canal: str, codigo: str, expira) -> dict:
    if canal == Canal.WHATSAPP:
        return enviar_codigo_otp_waba(invitado, codigo, expira)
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


def solicitar_otp(invitado: Invitado, canal: str) -> dict:
    """
    Genera y envía un código nuevo (invalida los anteriores).
    429 `{reenviar_en}` si pasaron < 30 s desde el último o se superaron 5 envíos por hora.
    """
    if not _destino(invitado, canal):
        raise InvitacionError(400, {"error": "La invitación no tiene ese medio de contacto."})

    ahora = timezone.now()
    espera_min = _cfg("OTP_REENVIO_SEGUNDOS", 30)
    validez = _cfg("OTP_VALIDEZ_SEGUNDOS", 300)
    max_hora = _cfg("OTP_MAX_ENVIOS_HORA", 5)

    with transaction.atomic():
        # Bloquea al invitado para que dos solicitudes simultáneas no salten los límites
        Invitado.objects.select_for_update().filter(pk=invitado.pk).first()
        recientes = list(
            CodigoVerificacion.objects.filter(invitado=invitado, creado__gte=ahora - timedelta(hours=1))
            .order_by("-creado")
        )
        if recientes:
            desde_ultimo = (ahora - recientes[0].creado).total_seconds()
            if desde_ultimo < espera_min:
                raise InvitacionError(429, {
                    "reenviar_en": math.ceil(espera_min - desde_ultimo),
                    "error": "Espera unos segundos para pedir otro código.",
                })
        if len(recientes) >= max_hora:
            mas_antiguo = recientes[max_hora - 1].creado
            raise InvitacionError(429, {
                "reenviar_en": max(1, math.ceil((mas_antiguo + timedelta(hours=1) - ahora).total_seconds())),
                "error": "Pediste demasiados códigos. Inténtalo más tarde.",
            })

        codigo = f"{secrets.randbelow(10 ** 6):06d}"
        CodigoVerificacion.objects.filter(invitado=invitado, usado=False).update(usado=True)
        registro = CodigoVerificacion.objects.create(
            invitado=invitado, canal=canal, hash=_hash_otp(invitado.pk, canal, codigo),
            expira=ahora + timedelta(seconds=validez),
        )

    resultado = _enviar_codigo(invitado, canal, codigo, registro.expira)
    if not resultado.get("success"):
        # Nunca se registra el código en los logs
        logger.warning("No se pudo enviar el OTP (invitado %s, %s): %s", invitado.pk, canal, resultado.get("error"))
        registro.usado = True
        registro.save(update_fields=["usado"])
        raise InvitacionError(502, {"error": "No pudimos enviar el código. Inténtalo con el otro medio."})

    return {"reenviar_en": espera_min, "expira_en": validez}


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

    permiso = signing.TimestampSigner(salt=SALT_PERMISO).sign_object(
        {"i": invitado.pk, "c": canal, "t": invitado.token}
    )
    return {"token": permiso, "expira_en": _cfg("PERMISO_INVITACION_SEGUNDOS", 1800), **datos_completos(invitado)}


def validar_permiso(permiso: str, codigo: str):
    """Devuelve (invitado, canal). 401 si falta, venció o es de otra invitación."""
    no_autorizado = InvitacionError(401, {"error": "Verifica tu código otra vez."})
    if not permiso:
        raise no_autorizado
    try:
        datos = signing.TimestampSigner(salt=SALT_PERMISO).unsign_object(
            permiso, max_age=_cfg("PERMISO_INVITACION_SEGUNDOS", 1800)
        )
    except signing.BadSignature:  # incluye SignatureExpired
        raise no_autorizado
    if not codigo or datos.get("t") != codigo:
        raise no_autorizado
    invitado = obtener_invitacion(codigo)
    if invitado.pk != datos.get("i") or datos.get("c") not in Canal.values:
        raise no_autorizado
    return invitado, datos["c"]


# --------------------------------------------------------------------------- Respuesta

def registrar_respuesta_publica(invitado: Invitado, datos: dict, canal: str, ip=None, user_agent: str = ""):
    """
    Guarda la respuesta (historial en `RespuestaInvitado`, la última es la vigente) y
    actualiza al invitado. Solo toca el pase 1 (titular); los pases 2..N y
    `pases_confirmados` se gestionan desde el panel. 409 si confirma cuando ya estaba confirmado.
    """
    ahora = timezone.now()
    asiste = datos["asistencia"] == Asistencia.SI

    with transaction.atomic():
        invitado = Invitado.objects.select_for_update().get(pk=invitado.pk)
        if asiste and invitado.estado == EstadoInvitado.CONFIRMADO:
            raise InvitacionError(409, {"error": "Tu asistencia ya está confirmada."})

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
            verificado_por=canal,
            ip=ip,
            user_agent=(user_agent or "")[:500],
        )

        invitado.respondido_en = ahora
        if datos.get("mensaje"):
            invitado.mensaje_para_quinceanera = datos["mensaje"]

        if not asiste:
            invitado.estado = EstadoInvitado.RECHAZADO
            invitado.save()
            invitado.pases.filter(numero=1, ingreso_en__isnull=True).delete()
        else:
            invitado.estado = EstadoInvitado.CONFIRMADO
            invitado.edad = datos["edad"]
            invitado.restricciones_alimentarias = datos.get("alergias", "")
            for campo in ("nombres", "ap_paterno", "ap_materno"):
                if datos.get(campo):
                    setattr(invitado, campo, datos[campo])
            invitado.save()
            # Consentimiento (Ley 29733) en la tabla 1 a 1 `tutor`; datos del tutor solo si es menor de 14
            Tutor.objects.update_or_create(
                invitado=invitado,
                defaults={
                    "consentimiento": True,
                    "consentimiento_en": ahora,
                    "parentesco": datos.get("tutor_parentesco", ""),
                    "nombre": datos.get("tutor_nombre", ""),
                    "dni": datos.get("tutor_dni", ""),
                },
            )
            Pase.objects.update_or_create(
                invitado=invitado, numero=1,
                defaults={
                    "es_titular": True,
                    "nombre_completo": invitado.nombre_completo,
                    "dni": invitado.dni,
                    "edad": invitado.edad,
                },
            )

        transaction.on_commit(lambda: _notificar(invitado, respuesta, canal))
    return respuesta


def _notificar(invitado: Invitado, respuesta: RespuestaInvitado, canal: str):
    """Confirmación al invitado por el canal verificado y aviso de alergias al catering."""
    try:
        _confirmar_al_invitado(invitado, respuesta, canal)
    except Exception:
        logger.exception("Falló la confirmación al invitado %s", invitado.pk)
    if respuesta.asistencia == Asistencia.SI and respuesta.alergias and _cfg("CATERING_CORREO", ""):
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


def _confirmar_al_invitado(invitado: Invitado, respuesta: RespuestaInvitado, canal: str):
    if canal == Canal.WHATSAPP:
        resultado = enviar_confirmacion_waba(invitado)
    else:
        evento = invitado.evento
        quinceanera = (evento.nombre_quinceanera if evento else None) or NOMBRE_QUINCEANERA_DEFECTO
        if respuesta.asistencia == Asistencia.SI:
            texto = f"Hola {invitado.nombres}, registramos tu asistencia a los XV de {quinceanera}. ¡Te esperamos!"
        else:
            texto = f"Hola {invitado.nombres}, registramos que no podrás asistir a los XV de {quinceanera}. ¡Gracias por avisar!"
        resultado = enviar_correo_simple(
            invitado.correo, f"Tu respuesta — XV de {quinceanera}", texto,
            nombre=invitado.nombre_completo, categoria="confirmacion",
        )
    if not resultado.get("success"):
        logger.info("Confirmación no enviada al invitado %s (%s): %s", invitado.pk, canal, resultado.get("error"))
