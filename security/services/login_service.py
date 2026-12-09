"""
Login seguro del panel: bloqueo por cuenta, 2FA por correo y recuperación de contraseña.

- Bloqueo (`BloqueoLogin`): clave = username normalizado, exista o no el usuario (sin enumeración).
  `AUTH_BLOQUEO_INTENTOS` fallos seguidos → bloqueo de `AUTH_BLOQUEO_MINUTOS` (429 aunque la contraseña sea
  correcta). Un login correcto o restablecer la contraseña borran el contador. Los fallos se olvidan si pasa
  un periodo de bloqueo entero sin fallar.
- 2FA (`DesafioLogin`, solo con `AUTH_2FA_ACTIVO`): tras la contraseña correcta se envía un código de 6 dígitos
  al correo del usuario y el panel recibe un `desafio` opaco; la sesión se emite al verificar el código.
  Usuario sin correo → entra sin 2FA y queda una advertencia en el log.
- Recuperación (`RecuperacionPassword`): enlace de un solo uso `{PANEL_BASE_URL}/restablecer/<token>`; la
  solicitud siempre responde lo mismo, exista o no la cuenta. Restablecer revoca todas las sesiones.

Códigos, desafíos y tokens solo se guardan como HMAC con `JWT_SECRET`; nunca se registran en los logs.
Los errores se lanzan como `LoginError(status, data)`; la vista los convierte en respuesta HTTP.
Ninguna función depende del objeto `request`.
"""
import hashlib
import hmac
import logging
import math
import secrets
import threading
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.utils import timezone

from api.models import (
    BloqueoLogin, CodigoDosPasos, DesafioLogin, RecuperacionPassword, SesionPanel, TipoBloqueo,
    perfil_seguridad_de,
)
from security.services import auth_service
from common.services.utilidades import enmascarar_correo
from messaging.services.correo_transporte import enviar_correo_simple, obtener_credenciales

logger = logging.getLogger(__name__)

MENSAJE_CREDENCIALES = "Usuario o contraseña incorrectos."
MENSAJE_BLOQUEO = "Demasiados intentos fallidos. Tu cuenta está bloqueada temporalmente."
MENSAJE_DESAFIO_VENCIDO = "El código venció o ya no es válido. Inicia sesión otra vez."
MENSAJE_ENVIO_FALLIDO = "No pudimos enviar el código a tu correo. Inténtalo otra vez."
MENSAJE_OLVIDE = ("Si la cuenta existe y tiene un correo registrado, te enviamos un enlace para "
                  "restablecer tu contraseña.")
MENSAJE_ENLACE_VENCIDO = "El enlace venció o ya se usó. Pide uno nuevo."


class LoginError(Exception):
    def __init__(self, status: int, data: dict):
        super().__init__(data.get("error", ""))
        self.status = status
        self.data = data


def _cfg(nombre: str, defecto):
    return getattr(settings, nombre, defecto)


def _hmac(tipo: str, valor: str) -> str:
    return hmac.new(settings.JWT_SECRET.encode(), f"{tipo}:{valor}".encode(), hashlib.sha256).hexdigest()


def _segundos_hasta(momento) -> int:
    return max(1, math.ceil((momento - timezone.now()).total_seconds()))


# --------------------------------------------------------------------------- Bloqueo por cuenta

def clave_bloqueo(username: str) -> str:
    return (username or "").strip().lower()[:150]


def _error_bloqueo(hasta) -> LoginError:
    return LoginError(429, {"error": MENSAJE_BLOQUEO, "motivo": "cuenta_bloqueada",
                            "reintentar_en": _segundos_hasta(hasta)})


def _comprobar_bloqueo(clave: str) -> None:
    hasta = _bloqueo_vigente(clave)
    if hasta:
        raise _error_bloqueo(hasta)


def _bloqueo_con_lock(clave: str, tipo: str) -> BloqueoLogin:
    try:
        with transaction.atomic():
            BloqueoLogin.objects.get_or_create(tipo=tipo, clave=clave)
    except IntegrityError:  # otra petición la creó a la vez
        pass
    return BloqueoLogin.objects.select_for_update().get(tipo=tipo, clave=clave)


def _sujeto_del_bloqueo(clave: str, tipo: str) -> str:
    """Cómo nombrar en el registro a quien quedó bloqueado, sin escribir nunca la clave: en el login es lo que
    alguien tecleó en el campo usuario (puede ser una contraseña puesta en el campo equivocado). Con cuenta:
    "usuario <id>". Sin cuenta: una huella corta de la clave (HMAC con `JWT_SECRET`), estable para poder contar
    los bloqueos de una misma clave y sin vuelta atrás.

    La consulta y el HMAC se hacen siempre, haya cuenta o no: el camino del bloqueo cuesta lo mismo en los dos
    casos y el tiempo de respuesta no dice si la cuenta existe."""
    if tipo == TipoBloqueo.CUENTA:  # la clave ya es el id del usuario autenticado
        return f"usuario {clave}"
    huella = _hmac("bloqueo", clave)[:8]
    usuario_id = get_user_model().objects.filter(username__iexact=clave).values_list("pk", flat=True).first()
    if usuario_id is not None:
        return f"usuario {usuario_id}"
    return f"clave sin cuenta (huella {huella})"


def _sumar_fallo(clave: str, tipo: str = TipoBloqueo.LOGIN, ip=None) -> tuple:
    """Suma un fallo a la clave. Devuelve (bloqueada, hasta, intentos_restantes). `ip` solo va al registro."""
    maximo = _cfg("AUTH_BLOQUEO_INTENTOS", 5)
    duracion = timedelta(minutes=_cfg("AUTH_BLOQUEO_MINUTOS", 15))
    ahora = timezone.now()
    with transaction.atomic():
        fila = _bloqueo_con_lock(clave, tipo)
        if fila.bloqueado_hasta and fila.bloqueado_hasta > ahora:  # otra petición lo bloqueó mientras tanto
            return True, fila.bloqueado_hasta, 0
        # Fallos viejos (un periodo de bloqueo entero sin fallar) no cuentan como "seguidos"
        if fila.bloqueado_hasta or (fila.ultimo_fallo and ahora - fila.ultimo_fallo > duracion):
            fila.fallos = 0
        fila.fallos += 1
        fila.ultimo_fallo = ahora
        fila.bloqueado_hasta = None
        bloqueada = fila.fallos >= maximo
        restantes = max(0, maximo - fila.fallos)
        if bloqueada:
            fila.fallos = 0
            fila.bloqueado_hasta = ahora + duracion
        fila.save(update_fields=["fallos", "ultimo_fallo", "bloqueado_hasta"])
    if bloqueada:
        logger.warning("Bloqueo temporal (%s): %s, ip %s.", tipo, _sujeto_del_bloqueo(clave, tipo), ip or "-")
    return bloqueada, fila.bloqueado_hasta, restantes


def _registrar_fallo(clave: str, ip=None) -> None:
    """Contraseña incorrecta: 401 con `intentos_restantes` o, al llegar al máximo, 429 `cuenta_bloqueada`."""
    bloqueada, hasta, restantes = _sumar_fallo(clave, ip=ip)
    if bloqueada:
        raise _error_bloqueo(hasta)
    raise LoginError(401, {"error": MENSAJE_CREDENCIALES, "intentos_restantes": restantes})


def _bloqueo_vigente(clave: str, tipo: str = TipoBloqueo.LOGIN):
    """Fin del bloqueo de la clave, o None si no está bloqueada."""
    fila = BloqueoLogin.objects.filter(tipo=tipo, clave=clave).only("bloqueado_hasta").first()
    if fila and fila.bloqueado_hasta and fila.bloqueado_hasta > timezone.now():
        return fila.bloqueado_hasta
    return None


def limpiar_bloqueo(clave: str, tipo: str = TipoBloqueo.LOGIN) -> None:
    BloqueoLogin.objects.filter(tipo=tipo, clave=clave).delete()


def _claves_de_usuario(user) -> list:
    claves = {clave_bloqueo(user.get_username())}
    if user.email:
        claves.add(clave_bloqueo(user.email))
    return list(claves)


# --------------------------------------------------------------------------- Login

def iniciar_sesion(username: str, password: str, ip=None, user_agent: str = "") -> dict:
    """
    Devuelve la sesión (`auth_service.crear_sesion`) o, con 2FA, `{requiere_2fa, desafio, canal, destino,
    expira_en, reenviar_en}`. Errores: 401 credenciales, 429 `cuenta_bloqueada`, 502 `envio_fallido`.
    """
    username = (username or "").strip()
    clave = clave_bloqueo(username)
    if clave:
        _comprobar_bloqueo(clave)
    user = authenticate(username=username, password=password) if username and password else None
    if not user or not user.is_active:
        if clave:
            _registrar_fallo(clave, ip=ip)
        raise LoginError(401, {"error": MENSAJE_CREDENCIALES,
                               "intentos_restantes": _cfg("AUTH_BLOQUEO_INTENTOS", 5)})
    if requiere_dos_pasos(user):
        if user.email:
            # El bloqueo NO se limpia aquí: los códigos incorrectos siguen sumando fallos a la cuenta y solo un
            # `verificar_2fa` correcto lo limpia (con la contraseña robada no se pueden probar códigos sin fin)
            return _crear_desafio(user, ip=ip, user_agent=user_agent)
        logger.warning("2FA activo pero el usuario %s no tiene correo: entra sin segundo factor.", user.pk)
    limpiar_bloqueo(clave)
    return auth_service.crear_sesion(user, ip=ip, user_agent=user_agent)


def requiere_dos_pasos(user) -> bool:
    """El entorno lo impone a todos (`AUTH_2FA_ACTIVO`) o el usuario lo activó en "Mi cuenta"."""
    return bool(_cfg("AUTH_2FA_ACTIVO", False)) or perfil_seguridad_de(user).dos_pasos_activo


# --------------------------------------------------------------------------- 2FA por correo

def _nuevo_codigo() -> str:
    return f"{secrets.randbelow(10 ** 6):06d}"


def _enviar_codigo_login(user, codigo: str) -> dict:
    contexto = {
        "codigo": codigo,
        "minutos": max(1, _cfg("AUTH_2FA_VALIDEZ_SEGUNDOS", 300) // 60),
        "nombre": user.get_full_name() or user.get_username(),
    }
    return enviar_correo_simple(
        user.email,
        f"Tu código de acceso al panel es {codigo}",
        render_to_string("emails/codigo_login.txt", contexto),
        html=render_to_string("emails/codigo_login.html", contexto),
        nombre=user.get_full_name(),
        categoria="login_2fa",
    )


def _respuesta_desafio(desafio: DesafioLogin) -> dict:
    return {"expira_en": _segundos_hasta(desafio.expira), "reenviar_en": _cfg("AUTH_2FA_REENVIO_SEGUNDOS", 30)}


def _crear_desafio(user, ip=None, user_agent: str = "") -> dict:
    ahora = timezone.now()
    token = secrets.token_urlsafe(32)
    codigo = _nuevo_codigo()
    desafio = DesafioLogin.objects.create(
        usuario=user, desafio_hash=_hmac("desafio", token), codigo_hash=_hmac(f"codigo:{token}", codigo),
        enviado_en=ahora, expira=ahora + timedelta(seconds=_cfg("AUTH_2FA_VALIDEZ_SEGUNDOS", 300)),
        ip=ip, user_agent=(user_agent or "")[:500],
    )
    resultado = _enviar_codigo_login(user, codigo)
    if not resultado.get("success"):
        logger.warning("No se pudo enviar el código 2FA (usuario %s): %s", user.pk, resultado.get("error"))
        DesafioLogin.objects.filter(pk=desafio.pk).update(usado=True)
        raise LoginError(502, {"error": MENSAJE_ENVIO_FALLIDO, "motivo": "envio_fallido"})
    return {"requiere_2fa": True, "desafio": token, "canal": "correo", "destino": enmascarar_correo(user.email),
            **_respuesta_desafio(desafio)}


def _desafio_vencido(**extra) -> LoginError:
    return LoginError(410, {"error": MENSAJE_DESAFIO_VENCIDO, "motivo": "desafio_vencido", **extra})


def _desafio_vigente(token: str):
    """
    Bloquea y devuelve el desafío, o None si no existe, venció, se usó o el usuario ya no está activo (lo marca
    usado). Quien llama lanza el 410 fuera del `atomic`, para que esa marca no se revierta.
    """
    desafio = (DesafioLogin.objects.select_for_update()
               .filter(desafio_hash=_hmac("desafio", token or "")).first()) if token else None
    if not desafio or desafio.usado:
        return None
    if timezone.now() > desafio.expira or not desafio.usuario.is_active:
        desafio.usado = True
        desafio.save(update_fields=["usado"])
        return None
    return desafio


def _clave_desafio(desafio: DesafioLogin) -> str:
    return clave_bloqueo(desafio.usuario.get_username())


def verificar_2fa(token: str, codigo: str, ip=None, user_agent: str = "") -> dict:
    """
    Valida el código y emite la sesión. 400 `codigo_incorrecto` {intentos_restantes};
    410 `desafio_vencido` (vencido, usado o agotado: el panel vuelve a pedir usuario y contraseña);
    429 `cuenta_bloqueada`: cada código incorrecto suma un fallo a la cuenta (como una contraseña incorrecta),
    así que hay como mucho `AUTH_BLOQUEO_INTENTOS` códigos incorrectos por cuenta cada `AUTH_BLOQUEO_MINUTOS`,
    se usen los desafíos o IPs que se usen. Al bloquearse se anulan los desafíos pendientes del usuario.
    """
    maximo = _cfg("AUTH_2FA_MAX_INTENTOS", 5)
    error = None
    with transaction.atomic():
        desafio = _desafio_vigente(token)
        codigo = (codigo or "").strip()
        hasta = _bloqueo_vigente(_clave_desafio(desafio)) if desafio else None
        if not desafio:
            error = _desafio_vencido()
        elif hasta:
            error = _error_bloqueo(hasta)
        elif codigo.isdigit() and hmac.compare_digest(desafio.codigo_hash, _hmac(f"codigo:{token}", codigo)):
            desafio.usado = True
            desafio.save(update_fields=["usado"])
            user = desafio.usuario
        else:
            desafio.intentos += 1
            restantes = max(0, maximo - desafio.intentos)
            desafio.usado = restantes == 0
            desafio.save(update_fields=["intentos", "usado"])
            bloqueada, hasta, restantes_cuenta = _sumar_fallo(_clave_desafio(desafio), ip=ip)
            if bloqueada:
                DesafioLogin.objects.filter(usuario_id=desafio.usuario_id, usado=False).update(usado=True)
                error = _error_bloqueo(hasta)
            elif restantes == 0:
                error = _desafio_vencido(intentos_restantes=0)
            else:
                error = LoginError(400, {"error": "El código no es correcto.", "motivo": "codigo_incorrecto",
                                         "intentos_restantes": min(restantes, restantes_cuenta)})
    # Fuera del atomic para que el intento fallido quede guardado
    if error:
        raise error
    limpiar_bloqueo(clave_bloqueo(user.get_username()))
    return auth_service.crear_sesion(user, ip=ip, user_agent=user_agent)


def reenviar_2fa(token: str) -> dict:
    """Código nuevo para el mismo desafío (el anterior deja de servir). 429 si es muy pronto o ya se agotó."""
    espera = _cfg("AUTH_2FA_REENVIO_SEGUNDOS", 30)
    ahora = timezone.now()
    error = None
    with transaction.atomic():
        desafio = _desafio_vigente(token)
        desde_ultimo = (ahora - desafio.enviado_en).total_seconds() if desafio else 0
        hasta = _bloqueo_vigente(_clave_desafio(desafio)) if desafio else None
        if not desafio:
            error = _desafio_vencido()
        elif hasta:
            error = _error_bloqueo(hasta)
        elif desde_ultimo < espera:
            error = LoginError(429, {"error": "Espera unos segundos para pedir otro código.",
                                     "motivo": "demasiadas_solicitudes",
                                     "reintentar_en": math.ceil(espera - desde_ultimo)})
        elif desafio.envios >= _cfg("AUTH_2FA_MAX_ENVIOS", 5):
            error = LoginError(429, {"error": "Pediste demasiados códigos. Usa el último o inicia sesión otra vez.",
                                     "motivo": "demasiadas_solicitudes",
                                     "reintentar_en": _segundos_hasta(desafio.expira)})
        else:
            codigo = _nuevo_codigo()
            desafio.codigo_hash = _hmac(f"codigo:{token}", codigo)
            desafio.envios += 1
            desafio.enviado_en = ahora
            desafio.expira = ahora + timedelta(seconds=_cfg("AUTH_2FA_VALIDEZ_SEGUNDOS", 300))
            desafio.save(update_fields=["codigo_hash", "envios", "enviado_en", "expira"])
            user = desafio.usuario
    if error:
        raise error

    resultado = _enviar_codigo_login(user, codigo)
    if not resultado.get("success"):
        logger.warning("No se pudo reenviar el código 2FA (usuario %s): %s", user.pk, resultado.get("error"))
        DesafioLogin.objects.filter(pk=desafio.pk).update(usado=True)
        raise LoginError(502, {"error": MENSAJE_ENVIO_FALLIDO, "motivo": "envio_fallido"})
    return _respuesta_desafio(desafio)


# --------------------------------------------------------------------------- Recuperación de contraseña

def enlace_restablecer(token: str) -> str:
    return f"{_cfg('PANEL_BASE_URL', 'http://localhost:5173').rstrip('/')}/restablecer/{token}"


def _usuario_por_identificador(identificador: str):
    identificador = (identificador or "").strip()
    if not identificador:
        return None
    User = get_user_model()
    activos = User.objects.filter(is_active=True).exclude(email="")
    por_usuario = activos.filter(**{f"{User.USERNAME_FIELD}__iexact": identificador}).order_by("pk").first()
    if por_usuario:
        return por_usuario
    if "@" in identificador:
        por_correo = list(activos.filter(email__iexact=identificador).order_by("pk")[:2])
        if len(por_correo) == 1:  # un correo compartido por varias cuentas es ambiguo: no se envía nada
            return por_correo[0]
    return None


def solicitar_recuperacion(identificador: str, ip=None) -> dict:
    """Siempre devuelve el mismo mensaje (sin enumeración). Los fallos de envío solo se registran en el log."""
    respuesta = {"mensaje": MENSAJE_OLVIDE}
    user = _usuario_por_identificador(identificador)
    if not user:
        return respuesta
    ahora = timezone.now()
    espera = timedelta(seconds=_cfg("AUTH_RECUPERACION_ESPERA_SEGUNDOS", 60))
    token = secrets.token_urlsafe(32)
    with transaction.atomic():
        get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        if RecuperacionPassword.objects.filter(usuario=user, creado__gt=ahora - espera).exists():
            return respuesta  # evita inundar el correo; el enlace anterior sigue sirviendo
        RecuperacionPassword.objects.filter(usuario=user, usado__isnull=True).update(usado=ahora)
        RecuperacionPassword.objects.create(
            usuario=user, token_hash=_hmac("recuperacion", token), ip=ip,
            expira=ahora + timedelta(minutes=_cfg("AUTH_RECUPERACION_MINUTOS", 30)),
        )
    contexto = {
        "nombre": user.get_full_name() or user.get_username(),
        "usuario": user.get_username(),
        "enlace": enlace_restablecer(token),
        "minutos": _cfg("AUTH_RECUPERACION_MINUTOS", 30),
    }
    # Todo lo que toca la BD se hace aquí; el hilo solo llama a Mailtrap y escribe el log
    envio = {
        "destino": user.email, "asunto": "Restablece tu contraseña del panel XVals",
        "texto": render_to_string("emails/restablecer_password.txt", contexto),
        "html": render_to_string("emails/restablecer_password.html", contexto),
        "nombre": user.get_full_name(), "categoria": "recuperacion_password",
        "credenciales": obtener_credenciales(),
    }
    _en_segundo_plano(_enviar_recuperacion, user.pk, envio)
    return respuesta


def _enviar_recuperacion(usuario_id: int, envio: dict) -> None:
    resultado = enviar_correo_simple(**envio)
    if not resultado.get("success"):
        logger.warning("No se pudo enviar el enlace de recuperación (usuario %s): %s", usuario_id,
                       resultado.get("error"))


def _en_segundo_plano(funcion, *args) -> None:
    """
    Corre `funcion` en un hilo daemon: la respuesta de `password/olvide` no espera a Mailtrap, así que su
    tiempo no revela si la cuenta existe. Los tests lo parchean para que corra en línea.
    """
    def ejecutar():
        try:
            funcion(*args)
        except Exception:  # el hilo no tiene a quién propagar el error
            logger.exception("Falló el envío en segundo plano.")

    threading.Thread(target=ejecutar, daemon=True, name="login-correo").start()


def _recuperacion_vigente(token: str, bloquear: bool = False) -> RecuperacionPassword:
    filas = RecuperacionPassword.objects.select_related("usuario")
    if bloquear:
        filas = filas.select_for_update(of=("self",))
    fila = filas.filter(token_hash=_hmac("recuperacion", token or ""), usado__isnull=True,
                        expira__gt=timezone.now()).first() if token else None
    if not fila or not fila.usuario.is_active:
        raise LoginError(410, {"error": MENSAJE_ENLACE_VENCIDO, "motivo": "enlace_vencido"})
    return fila


def validar_recuperacion(token: str) -> dict:
    """{valido, tipo: "invitacion"|"recuperacion", username} para que el panel titule la pantalla."""
    fila = _recuperacion_vigente(token)
    return {"valido": True, "tipo": fila.tipo, "username": fila.usuario.get_username()}


def restablecer_password(token: str, password: str) -> dict:
    """
    Cambia la contraseña (validadores de Django), consume el enlace, revoca TODAS las sesiones del panel del
    usuario, anula sus desafíos 2FA pendientes y limpia su bloqueo. 400 `errores.password`, 410 `enlace_vencido`.
    """
    with transaction.atomic():
        fila = _recuperacion_vigente(token, bloquear=True)
        user = fila.usuario
        try:
            validate_password(password or "", user)
        except ValidationError as exc:
            raise LoginError(400, {"error": "La contraseña no cumple los requisitos.",
                                   "errores": {"password": list(exc.messages)}})
        ahora = timezone.now()
        user.set_password(password)
        user.save(update_fields=["password"])
        perfil = perfil_seguridad_de(user)
        perfil.password_cambiada_en = ahora
        perfil.save(update_fields=["password_cambiada_en"])
        RecuperacionPassword.objects.filter(usuario=user, usado__isnull=True).update(usado=ahora)
        SesionPanel.objects.filter(usuario=user, revocado__isnull=True).update(revocado=ahora)
        DesafioLogin.objects.filter(usuario=user, usado=False).update(usado=True)
        CodigoDosPasos.objects.filter(usuario=user, usado=False).update(usado=True)
        BloqueoLogin.objects.filter(tipo=TipoBloqueo.LOGIN, clave__in=_claves_de_usuario(user)).delete()
        BloqueoLogin.objects.filter(tipo=TipoBloqueo.CUENTA, clave=str(user.pk)).delete()
    return {"mensaje": "Tu contraseña se actualizó. Inicia sesión con la nueva."}
