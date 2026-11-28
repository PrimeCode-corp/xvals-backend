"""
Sesión del panel con access token (JWT HS256) + refresh token.

- Access token: JWT firmado con `settings.JWT_SECRET` (no con SECRET_KEY), vida corta
  (`JWT_ACCESS_MINUTOS`). Va en `Authorization: Bearer <access_token>`.
- Refresh token: aleatorio, vida larga (`JWT_REFRESH_DIAS`). En la BD solo se guarda su
  HMAC-SHA256 con `JWT_SECRET`. Se rota en cada renovación (el anterior deja de servir).
- Cada login crea una `SesionPanel`; el JWT lleva su id (`sid`) y revocarla (logout)
  invalida también los access tokens ya emitidos.
"""
import hashlib
import hmac
import secrets
from datetime import timedelta

import jwt
from django.conf import settings
from django.utils import timezone

from api.models import SesionPanel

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


def revocar_sesion(sid=None, refresh_token: str = "") -> None:
    filtro = SesionPanel.objects.filter(revocado__isnull=True)
    if sid:
        filtro.filter(pk=sid).update(revocado=timezone.now())
    if refresh_token:
        filtro.filter(refresh_hash=hash_refresh(refresh_token)).update(revocado=timezone.now())
