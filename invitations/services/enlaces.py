"""
Enlaces públicos de la invitación. Todos salen de `settings.INVITACION_BASE_URL`
(por defecto https://www.xvals.net) y siempre con https, salvo localhost en desarrollo.
El panel ya no decide el dominio: el `base_url` que envía se ignora.
"""
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings

HOSTS_LOCALES = {"localhost", "127.0.0.1", "0.0.0.0"}


def base_invitacion(base_url: str | None = None) -> str:
    """Dominio de la invitación, con https forzado (excepto localhost) y sin barra final."""
    base = (base_url or getattr(settings, "INVITACION_BASE_URL", "") or "https://www.xvals.net").strip().rstrip("/")
    if "://" not in base:
        base = f"https://{base}"
    partes = urlsplit(base)
    esquema = "http" if partes.hostname in HOSTS_LOCALES and partes.scheme == "http" else "https"
    return urlunsplit((esquema, partes.netloc, partes.path.rstrip("/"), "", ""))


def enlace_invitacion(token: str, base_url: str | None = None) -> str:
    """https://www.xvals.net/i/<token>"""
    return f"{base_invitacion(base_url)}/i/{token}"


def enlace_confirmar(token: str, base_url: str | None = None) -> str:
    """https://www.xvals.net/i/<token>/confirmar: el enlace de los mensajes de confirmación."""
    return f"{enlace_invitacion(token, base_url)}{SUFIJO_CONFIRMAR}"


SUFIJO_CONFIRMAR = "/confirmar"
# Página donde el invitado completa los datos que le faltan (tras verificar su código)
SUFIJO_DATOS = "/datos"


def enlace_completar_datos(token: str, base_url: str | None = None) -> str:
    """https://www.xvals.net/i/<token>/datos: el enlace de "Pedir datos faltantes"."""
    return f"{enlace_invitacion(token, base_url)}{SUFIJO_DATOS}"
