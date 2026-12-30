"""
"Mi cuenta / Seguridad" del panel (`/api/cuenta/`): datos del usuario, cambio de contraseña, verificación en
dos pasos por usuario y sesiones abiertas.

- `password_actual` (cambiar contraseña, desactivar dos pasos, cambiar email): los fallos suman a un contador
  propio por usuario (`BloqueoLogin` con `tipo=cuenta`, clave = id), separado del login. Con
  `AUTH_BLOQUEO_INTENTOS` fallos en `AUTH_BLOQUEO_MINUTOS` responde 429 aunque la contraseña sea correcta.
- Dos pasos: el login lo pide si el entorno lo impone (`AUTH_2FA_ACTIVO`) o si el usuario lo activó aquí, tras
  comprobar con un código (`CodigoDosPasos`, solo HMAC) que el correo le llega. Sin correo no se aplica.
- Sesiones: las `SesionPanel` vigentes del usuario; la actual es la del `sid` del access token.

Las funciones reciben `user` y `sid` (nunca `request`) y lanzan `CuentaError(status, data)`.
"""
import hashlib
import hmac
import logging
import math
import re
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from api.models import (
    CodigoDosPasos, DesafioLogin, RecuperacionPassword, SesionPanel, TipoBloqueo, perfil_seguridad_de,
    rol_usuario,
)
from invitations.services import eventos_service
from security.permissions import ASIGNABLES, EQUIPO
from security.services import login_service
from common.services.utilidades import enmascarar_correo
from messaging.services.correo_transporte import enviar_correo_simple

logger = logging.getLogger(__name__)

MENSAJE_PASSWORD_ACTUAL = "La contraseña actual no es correcta."
MENSAJE_EMAIL_DOS_PASOS_ACTIVO = ("Para cambiar el correo, primero desactiva la verificación en dos pasos. "
                                  "Podrás activarla otra vez con el correo nuevo.")
MENSAJE_EMAIL_DOS_PASOS_OBLIGATORIO = ("La verificación en dos pasos es obligatoria: pide a otro administrador "
                                       "que actualice tu correo.")


class CuentaError(Exception):
    def __init__(self, status: int, data: dict):
        super().__init__(data.get("error", ""))
        self.status = status
        self.data = data


def _cfg(nombre: str, defecto):
    return getattr(settings, nombre, defecto)


def _iso(fecha):
    return fecha.isoformat() if fecha else None


# --------------------------------------------------------------------------- Datos de la cuenta

def dos_pasos(user) -> dict:
    perfil = perfil_seguridad_de(user)
    obligatorio = bool(_cfg("AUTH_2FA_ACTIVO", False))
    disponible = bool(user.email)
    return {
        "activo": disponible and (obligatorio or perfil.dos_pasos_activo),
        "obligatorio": obligatorio,
        "disponible": disponible,
        "canal": "correo",
        "destino": enmascarar_correo(user.email) if disponible else None,
    }


def datos_cuenta(user) -> dict:
    estado, rol = dos_pasos(user), rol_usuario(user)
    return {
        "id": str(user.pk),
        "username": user.get_username(),
        "nombres": user.first_name,
        "apellidos": user.last_name,
        "name": user.get_full_name() or user.get_username(),
        "email": user.email,
        "es_superusuario": user.is_superuser,
        "rol": rol,
        "roles_asignables": list(ASIGNABLES.get(rol, ())),  # al crear usuarios; vacía = no gestiona usuarios
        "puede_crear_anfitrion_sin_evento": rol in EQUIPO,
        "puede_restaurar_eventos": rol in EQUIPO,
        "chat_activo": settings.CHAT_ACTIVO,
        "eventos": eventos_service.cuenta(user),
        "fecha_registro": _iso(user.date_joined),
        "ultimo_acceso": _iso(user.last_login),
        "password_cambiada_en": _iso(perfil_seguridad_de(user).password_cambiada_en),
        "dos_pasos": estado,
        # Con dos pasos activo el correo no se cambia desde aquí (ver `actualizar_cuenta`)
        "email_editable": not estado["activo"],
    }


# --------------------------------------------------------------------------- Contraseña actual (con límite)

def _limite_superado(hasta) -> CuentaError:
    return CuentaError(429, {"error": "Demasiados intentos con la contraseña actual. Inténtalo más tarde.",
                             "motivo": "demasiadas_solicitudes",
                             "reintentar_en": max(1, math.ceil((hasta - timezone.now()).total_seconds()))})


def comprobar_password_actual(user, password: str, ip=None) -> None:
    """400 `errores.password_actual` {intentos_restantes} si no coincide; 429 tras demasiados fallos. `ip` solo
    va al registro del bloqueo."""
    clave = str(user.pk)
    hasta = login_service._bloqueo_vigente(clave, TipoBloqueo.CUENTA)
    if hasta:
        raise _limite_superado(hasta)
    if password and user.check_password(password):
        login_service.limpiar_bloqueo(clave, TipoBloqueo.CUENTA)
        return
    bloqueada, hasta, restantes = login_service._sumar_fallo(clave, TipoBloqueo.CUENTA, ip=ip)
    if bloqueada:
        raise _limite_superado(hasta)
    raise CuentaError(400, {"error": MENSAJE_PASSWORD_ACTUAL, "errores": {"password_actual": [MENSAJE_PASSWORD_ACTUAL]},
                            "intentos_restantes": restantes})


def _error_campo(campo: str, mensaje: str) -> CuentaError:
    return CuentaError(400, {"error": mensaje, "errores": {campo: [mensaje]}})


# --------------------------------------------------------------------------- Editar datos

def actualizar_cuenta(user, datos: dict, ip=None) -> dict:
    """
    PATCH: `nombres`, `apellidos` y `email` (este último exige `password_actual`). El email es único entre
    usuarios sin distinguir mayúsculas. Con la verificación en dos pasos activa (del usuario o del entorno) el
    email no se puede cambiar aquí: 400 `errores.email` sin evaluar la contraseña ni sumar al contador.
    """
    campos = []
    errores = {}
    for clave, campo in (("nombres", "first_name"), ("apellidos", "last_name")):
        if clave in datos:
            valor = str(datos.get(clave) or "").strip()
            if len(valor) > 150:
                errores[clave] = ["Máximo 150 caracteres."]
            else:
                setattr(user, campo, valor)
                campos.append(campo)

    email_cambia = False
    if "email" in datos:
        email = str(datos.get("email") or "").strip()
        estado = dos_pasos(user)
        if email != user.email and estado["activo"]:
            # Los códigos del login y los enlaces de recuperación irían a un buzón sin comprobar: se cambia
            # desactivando primero (al reactivar, el código comprueba el correo nuevo) o lo hace otro administrador
            errores["email"] = [MENSAJE_EMAIL_DOS_PASOS_OBLIGATORIO if estado["obligatorio"]
                                else MENSAJE_EMAIL_DOS_PASOS_ACTIVO]
        elif email != user.email:
            if email:
                try:
                    validate_email(email)
                except ValidationError:
                    errores["email"] = ["Ingresa un correo válido."]
                else:
                    if (get_user_model().objects.filter(email__iexact=email).exclude(pk=user.pk).exists()):
                        errores["email"] = ["Ese correo ya lo usa otra cuenta."]
            elif perfil_seguridad_de(user).dos_pasos_activo or _cfg("AUTH_2FA_ACTIVO", False):
                # Solo llega aquí sin correo previo (con correo, `activo` ya lo frenó arriba)
                errores["email"] = ["Con la verificación en dos pasos activa necesitas un correo."]
            email_cambia = "email" not in errores
    if errores:
        primero = next(iter(errores.values()))[0]
        raise CuentaError(400, {"error": primero, "errores": errores})

    if email_cambia:
        comprobar_password_actual(user, str(datos.get("password_actual") or ""), ip=ip)
        user.email = email
        campos.append("email")

    with transaction.atomic():
        if campos:
            user.save(update_fields=campos)
        if email_cambia:
            # Códigos y enlaces enviados al correo anterior dejan de servir
            CodigoDosPasos.objects.filter(usuario=user, usado=False).update(usado=True)
            RecuperacionPassword.objects.filter(usuario=user, usado__isnull=True).update(usado=timezone.now())
    return datos_cuenta(user)


# --------------------------------------------------------------------------- Cambiar contraseña

def cambiar_password(user, sid, password_actual: str, password_nueva: str, ip=None) -> dict:
    """Cambia la contraseña y cierra las DEMÁS sesiones (la actual sigue). 400 por campo; 429 por el límite."""
    comprobar_password_actual(user, password_actual, ip=ip)
    password_nueva = password_nueva or ""
    if user.check_password(password_nueva):
        raise _error_campo("password_nueva", "La contraseña nueva debe ser distinta de la actual.")
    try:
        validate_password(password_nueva, user)
    except ValidationError as exc:
        raise CuentaError(400, {"error": "La contraseña nueva no cumple los requisitos.",
                                "errores": {"password_nueva": list(exc.messages)}})

    ahora = timezone.now()
    with transaction.atomic():
        user.set_password(password_nueva)
        user.save(update_fields=["password"])
        perfil = perfil_seguridad_de(user)
        perfil.password_cambiada_en = ahora
        perfil.save(update_fields=["password_cambiada_en"])
        cerradas = (SesionPanel.objects.filter(usuario=user, revocado__isnull=True).exclude(pk=sid)
                    .update(revocado=ahora))
        RecuperacionPassword.objects.filter(usuario=user, usado__isnull=True).update(usado=ahora)
        DesafioLogin.objects.filter(usuario=user, usado=False).update(usado=True)
    return {"mensaje": "Tu contraseña se actualizó.", "sesiones_cerradas": cerradas}


# --------------------------------------------------------------------------- Verificación en dos pasos

def _hash_codigo(user_id, destino: str, codigo: str) -> str:
    mensaje = f"dos_pasos:{user_id}:{destino.lower()}:{codigo}".encode()
    return hmac.new(settings.JWT_SECRET.encode(), mensaje, hashlib.sha256).hexdigest()


def solicitar_activacion(user) -> dict:
    """
    Envía un código al correo para comprobar que llega antes de activar. 409 `sin_correo` / `ya_activo`;
    429 si pasaron < 30 s desde el último o ya se enviaron `AUTH_2FA_MAX_ENVIOS` en la última hora; 502.
    """
    if not user.email:
        raise CuentaError(409, {"error": "Agrega un correo a tu cuenta para activar la verificación en dos pasos.",
                                "motivo": "sin_correo"})
    if dos_pasos(user)["activo"]:
        raise CuentaError(409, {"error": "La verificación en dos pasos ya está activa.", "motivo": "ya_activo"})

    ahora = timezone.now()
    espera = _cfg("AUTH_2FA_REENVIO_SEGUNDOS", 30)
    validez = _cfg("AUTH_2FA_VALIDEZ_SEGUNDOS", 300)
    maximo = _cfg("AUTH_2FA_MAX_ENVIOS", 5)
    with transaction.atomic():
        # Bloquea al usuario para que dos solicitudes simultáneas no salten los límites
        get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        recientes = list(CodigoDosPasos.objects.filter(usuario=user, creado__gte=ahora - timedelta(hours=1))
                         .order_by("-creado"))
        if recientes and (desde := (ahora - recientes[0].creado).total_seconds()) < espera:
            raise CuentaError(429, {"error": "Espera unos segundos para pedir otro código.",
                                    "motivo": "demasiadas_solicitudes",
                                    "reintentar_en": math.ceil(espera - desde)})
        if len(recientes) >= maximo:
            antiguo = recientes[maximo - 1].creado
            raise CuentaError(429, {"error": "Pediste demasiados códigos. Inténtalo más tarde.",
                                    "motivo": "demasiadas_solicitudes",
                                    "reintentar_en": max(1, math.ceil(
                                        (antiguo + timedelta(hours=1) - ahora).total_seconds()))})
        codigo = login_service._nuevo_codigo()
        CodigoDosPasos.objects.filter(usuario=user, usado=False).update(usado=True)
        registro = CodigoDosPasos.objects.create(
            usuario=user, destino=user.email, codigo_hash=_hash_codigo(user.pk, user.email, codigo),
            expira=ahora + timedelta(seconds=validez),
        )

    contexto = {"codigo": codigo, "minutos": max(1, validez // 60),
                "nombre": user.get_full_name() or user.get_username()}
    resultado = enviar_correo_simple(
        user.email, f"Tu código para activar la verificación en dos pasos es {codigo}",
        render_to_string("emails/codigo_dos_pasos.txt", contexto),
        html=render_to_string("emails/codigo_dos_pasos.html", contexto),
        nombre=user.get_full_name(), categoria="activar_2fa",
    )
    if not resultado.get("success"):
        logger.warning("No se pudo enviar el código de activación 2FA (usuario %s): %s", user.pk,
                       resultado.get("error"))
        CodigoDosPasos.objects.filter(pk=registro.pk).update(usado=True)
        raise CuentaError(502, {"error": "No pudimos enviar el código a tu correo. Inténtalo otra vez.",
                                "motivo": "envio_fallido"})
    return {"destino": enmascarar_correo(user.email), "expira_en": validez, "reenviar_en": espera}


def _codigo_vencido(**extra) -> CuentaError:
    return CuentaError(410, {"error": "El código venció o ya no es válido. Pide uno nuevo.",
                             "motivo": "codigo_vencido", **extra})


def confirmar_activacion(user, codigo: str) -> dict:
    """Valida el código y activa los dos pasos. 400 `codigo_incorrecto` {intentos_restantes}; 410 `codigo_vencido`."""
    maximo = _cfg("AUTH_2FA_MAX_INTENTOS", 5)
    error = None
    with transaction.atomic():
        registro = (CodigoDosPasos.objects.select_for_update()
                    .filter(usuario=user, usado=False).order_by("-creado").first())
        codigo = (codigo or "").strip()
        if not registro or registro.destino.lower() != (user.email or "").lower():
            error = _codigo_vencido()
        elif timezone.now() > registro.expira:
            registro.usado = True
            registro.save(update_fields=["usado"])
            error = _codigo_vencido()
        elif codigo.isdigit() and hmac.compare_digest(registro.codigo_hash,
                                                       _hash_codigo(user.pk, registro.destino, codigo)):
            registro.usado = True
            registro.save(update_fields=["usado"])
            perfil = perfil_seguridad_de(user)
            perfil.dos_pasos_activo = True
            perfil.save(update_fields=["dos_pasos_activo"])
        else:
            registro.intentos += 1
            restantes = max(0, maximo - registro.intentos)
            registro.usado = restantes == 0
            registro.save(update_fields=["intentos", "usado"])
            error = (_codigo_vencido(intentos_restantes=0) if restantes == 0 else
                     CuentaError(400, {"error": "El código no es correcto.", "motivo": "codigo_incorrecto",
                                       "intentos_restantes": restantes}))
    # Fuera del atomic para que el intento fallido quede guardado
    if error:
        raise error
    return datos_cuenta(user)


def desactivar_dos_pasos(user, password_actual: str, ip=None) -> dict:
    """Exige la contraseña actual. 409 `obligatorio` si el entorno lo impone a todos."""
    if _cfg("AUTH_2FA_ACTIVO", False):
        raise CuentaError(409, {"error": "La verificación en dos pasos es obligatoria en este panel.",
                                "motivo": "obligatorio"})
    comprobar_password_actual(user, password_actual, ip=ip)
    perfil = perfil_seguridad_de(user)
    if perfil.dos_pasos_activo:
        perfil.dos_pasos_activo = False
        perfil.save(update_fields=["dos_pasos_activo"])
    CodigoDosPasos.objects.filter(usuario=user, usado=False).update(usado=True)
    return datos_cuenta(user)


# --------------------------------------------------------------------------- Sesiones

_NAVEGADORES = (  # el orden importa: Edge y Opera también dicen "Chrome"; Chrome también dice "Safari"
    ("Edg", "Edge"), ("OPR", "Opera"), ("SamsungBrowser", "Samsung Internet"), ("Firefox", "Firefox"),
    ("FxiOS", "Firefox"), ("CriOS", "Chrome"), ("Chrome", "Chrome"), ("Safari", "Safari"),
)
_SISTEMAS = (
    ("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"),
    ("Mac OS X", "macOS"), ("CrOS", "ChromeOS"), ("Linux", "Linux"),
)


def describir_dispositivo(user_agent: str) -> str:
    """"Chrome en Windows" a partir del user agent (parseo simple). "Navegador desconocido" si no se reconoce."""
    ua = user_agent or ""
    navegador = next((nombre for marca, nombre in _NAVEGADORES if re.search(rf"\b{marca}/", ua)), None)
    sistema = next((nombre for marca, nombre in _SISTEMAS if marca in ua), None)
    texto = navegador or "Navegador desconocido"
    return f"{texto} en {sistema}" if sistema else texto


def _vigentes(user):
    return SesionPanel.objects.filter(usuario=user, revocado__isnull=True, expira__gt=timezone.now())


def listar_sesiones(user, sid) -> list:
    sesiones = sorted(_vigentes(user).order_by("-creado"), key=lambda s: s.pk != sid)  # la actual primero
    return [{
        "id": s.pk,
        "actual": s.pk == sid,
        "creada": _iso(s.creado),
        "ultima_actividad": _iso(s.renovado),
        "expira": _iso(s.expira),
        "ip": s.ip,
        "dispositivo": describir_dispositivo(s.user_agent),
        "user_agent": s.user_agent,
    } for s in sesiones]


def cerrar_sesion(user, sid, sesion_id: int) -> None:
    """404 si no es suya o ya no está vigente; 409 `sesion_actual` (para esa está el logout)."""
    if sesion_id == sid:
        raise CuentaError(409, {"error": "Para cerrar esta sesión usa Cerrar sesión.", "motivo": "sesion_actual"})
    if not _vigentes(user).filter(pk=sesion_id).update(revocado=timezone.now()):
        raise CuentaError(404, {"error": "La sesión no existe o ya se cerró."})


def cerrar_otras_sesiones(user, sid) -> dict:
    return {"cerradas": _vigentes(user).exclude(pk=sid).update(revocado=timezone.now())}
