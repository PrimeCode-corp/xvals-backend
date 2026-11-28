"""
Sesión del panel con access token (JWT HS256) + refresh token.

- Access token: JWT firmado con `settings.JWT_SECRET` (no con SECRET_KEY), vida corta
  (`JWT_ACCESS_MINUTOS`). Va en `Authorization: Bearer <access_token>`.
- Refresh token: aleatorio, vida larga (`JWT_REFRESH_DIAS`). En la BD solo se guarda su
  HMAC-SHA256 con `JWT_SECRET`. Se rota en cada renovación (el anterior deja de servir).
- Cada login crea una `SesionPanel`; el JWT lleva su id (`sid`) y revocarla (logout)
  invalida también los access tokens ya emitidos.
- Clientes sin usuario (invitación pública, otros sistemas): `ClienteApi` con AUTH TOKEN +
  SECRET TOKEN que se canjean por un Bearer (`type: cliente`, `JWT_CLIENTE_MINUTOS`).
"""
import hashlib
import hmac
import secrets
from datetime import timedelta

import jwt
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone

from api.models import ClienteApi, SesionPanel

ALGORITMO = "HS256"


class TokenInvalido(Exception):
    pass


def _secreto() -> str:
    return settings.JWT_SECRET


def hash_refresh(refresh_token: str) -> str:
    return hmac.new(_secreto().encode(), refresh_token.encode(), hashlib.sha256).hexdigest()


def _access_token(sesion: SesionPanel) -> tuple[str, int]:
    vida = int(settings.JWT_ACCESS_MINUTOS) * 60
    ahora = timezone.now()
    payload = {
        "sub": str(sesion.usuario_id),
        "sid": sesion.pk,
        "type": "access",
        "iat": int(ahora.timestamp()),
        "exp": int((ahora + timedelta(seconds=vida)).timestamp()),
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, _secreto(), algorithm=ALGORITMO), vida


def _respuesta(sesion: SesionPanel, refresh_token: str) -> dict:
    access, vida = _access_token(sesion)
    user = sesion.usuario
    return {
        "token": access,  # compatibilidad con el panel (lee `token`)
        "access_token": access,
        "refresh_token": refresh_token,
        "token_type": "Bearer",
        "expira_en": vida,
        "refresh_expira_en": int((sesion.expira - timezone.now()).total_seconds()),
        "user": {
            "id": str(user.pk),
            "name": user.get_full_name() or user.get_username(),
            "email": user.email,
        },
    }


def crear_sesion(user, ip=None, user_agent: str = "") -> dict:
    refresh = secrets.token_urlsafe(48)
    sesion = SesionPanel.objects.create(
        usuario=user,
        refresh_hash=hash_refresh(refresh),
        expira=timezone.now() + timedelta(days=int(settings.JWT_REFRESH_DIAS)),
        ip=ip,
        user_agent=(user_agent or "")[:500],
    )
    return _respuesta(sesion, refresh)


def renovar_sesion(refresh_token: str) -> dict:
    """Valida el refresh token, lo rota y emite un access token nuevo."""
    if not refresh_token:
        raise TokenInvalido("Falta el refresh token.")
    sesion = (
        SesionPanel.objects.select_related("usuario")
        .filter(refresh_hash=hash_refresh(refresh_token), revocado__isnull=True, expira__gt=timezone.now())
        .first()
    )
    if not sesion or not sesion.usuario.is_active:
        raise TokenInvalido("La sesión expiró. Inicia sesión otra vez.")
    nuevo = secrets.token_urlsafe(48)
    sesion.refresh_hash = hash_refresh(nuevo)
    sesion.renovado = timezone.now()
    sesion.save(update_fields=["refresh_hash", "renovado"])
    return _respuesta(sesion, nuevo)


def validar_access_token(token: str):
    """Devuelve (user, payload). Lanza `TokenInvalido` si la firma, el tipo, la expiración o la sesión fallan."""
    try:
        payload = jwt.decode(
            token, _secreto(), algorithms=[ALGORITMO],
            options={"require": ["exp", "iat", "sub", "sid"]},
        )
    except jwt.ExpiredSignatureError:
        raise TokenInvalido("El token expiró.")
    except jwt.InvalidTokenError:
        raise TokenInvalido("Token no válido.")
    if payload.get("type") != "access":
        raise TokenInvalido("Token no válido.")

    sesion = (
        SesionPanel.objects.select_related("usuario")
        .filter(pk=payload["sid"], revocado__isnull=True, expira__gt=timezone.now())
        .first()
    )
    if not sesion or str(sesion.usuario_id) != payload["sub"] or not sesion.usuario.is_active:
        raise TokenInvalido("La sesión fue cerrada.")
    return sesion.usuario, payload


# --------------------------------------------------------------------------- Clientes de la API

PREFIJO_AUTH = "xva_"   # AUTH TOKEN (público, identifica al cliente)
PREFIJO_SECRET = "xvs_"  # SECRET TOKEN (privado, solo se guarda su HMAC)


def crear_cliente(nombre: str) -> tuple[ClienteApi, str, str]:
    """Crea un cliente y devuelve (cliente, auth_token, secret_token). El secret no se puede volver a ver."""
    auth_token = PREFIJO_AUTH + secrets.token_urlsafe(24)
    secret_token = PREFIJO_SECRET + secrets.token_urlsafe(48)
    cliente = ClienteApi.objects.create(nombre=nombre, auth_token=auth_token, secret_hash=hash_refresh(secret_token))
    return cliente, auth_token, secret_token


def rotar_secret(cliente: ClienteApi) -> str:
    """Genera un SECRET TOKEN nuevo (el anterior deja de servir) y lo devuelve."""
    secret_token = PREFIJO_SECRET + secrets.token_urlsafe(48)
    cliente.secret_hash = hash_refresh(secret_token)
    cliente.save(update_fields=["secret_hash"])
    return secret_token


def token_cliente(auth_token: str, secret_token: str) -> dict:
    """Canjea AUTH TOKEN + SECRET TOKEN por un Bearer (JWT `type: cliente`)."""
    cliente = ClienteApi.objects.filter(auth_token=auth_token or "", activo=True).first()
    esperado = cliente.secret_hash if cliente else hash_refresh("no-existe")
    if not cliente or not hmac.compare_digest(esperado, hash_refresh(secret_token or "")):
        raise TokenInvalido("AUTH TOKEN o SECRET TOKEN incorrectos.")
    ClienteApi.objects.filter(pk=cliente.pk).update(ultimo_uso=timezone.now())

    vida = int(settings.JWT_CLIENTE_MINUTOS) * 60
    ahora = timezone.now()
    payload = {
        "sub": f"cliente:{cliente.pk}",
        "cid": cliente.pk,
        "type": "cliente",
        "iat": int(ahora.timestamp()),
        "exp": int((ahora + timedelta(seconds=vida)).timestamp()),
        "jti": secrets.token_hex(8),
    }
    access = jwt.encode(payload, _secreto(), algorithm=ALGORITMO)
    return {"access_token": access, "token": access, "token_type": "Bearer", "expira_en": vida,
            "cliente": cliente.nombre}


def validar_token(token: str):
    """
    Valida un Bearer de usuario (`type: access`) o de cliente (`type: cliente`).
    Devuelve (user, payload); para un cliente, `user` es `AnonymousUser`.
    """
    try:
        payload = jwt.decode(token, _secreto(), algorithms=[ALGORITMO], options={"require": ["exp", "iat", "sub"]})
    except jwt.ExpiredSignatureError:
        raise TokenInvalido("El token expiró.")
    except jwt.InvalidTokenError:
        raise TokenInvalido("Token no válido.")

    if payload.get("type") == "cliente":
        if not ClienteApi.objects.filter(pk=payload.get("cid"), activo=True).exists():
            raise TokenInvalido("El cliente de la API fue revocado.")
        return AnonymousUser(), payload
    return validar_access_token(token)


def revocar_sesion(sid=None, refresh_token: str = "") -> None:
    filtro = SesionPanel.objects.filter(revocado__isnull=True)
    if sid:
        filtro.filter(pk=sid).update(revocado=timezone.now())
    if refresh_token:
        filtro.filter(refresh_hash=hash_refresh(refresh_token)).update(revocado=timezone.now())
