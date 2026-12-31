"""
Enlaces públicos de la invitación (`{dominio}/i/<token>` o, en los eventos nuevos, `{dominio}/<uuid>/i/<token>`). Todos salen de `settings.INVITACION_BASE_URL`
(por defecto https://www.xvals.net) y siempre con https, salvo localhost en desarrollo.
El panel ya no decide el dominio: el `base_url` que envía se ignora.
"""
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings

from api.models import FormatoEnlace, InvitacionWeb

HOSTS_LOCALES = {"localhost", "127.0.0.1", "0.0.0.0"}


def base_invitacion(base_url: str | None = None) -> str:
    """Dominio de la invitación, con https forzado (excepto localhost) y sin barra final."""
    base = (base_url or getattr(settings, "INVITACION_BASE_URL", "") or "https://www.xvals.net").strip().rstrip("/")
    if "://" not in base:
        base = f"https://{base}"
    partes = urlsplit(base)
    esquema = "http" if partes.hostname in HOSTS_LOCALES and partes.scheme == "http" else "https"
    return urlunsplit((esquema, partes.netloc, partes.path.rstrip("/"), "", ""))


SUFIJO_CONFIRMAR = "/confirmar"
# Página donde el invitado completa los datos que le faltan (tras verificar su código)
SUFIJO_DATOS = "/datos"


def _enlace(evento, token: str, base_url: str | None = None) -> str:
    """El único lugar que arma la ruta, según `Evento.formato_enlace`."""
    con_uuid = evento is not None and evento.formato_enlace == FormatoEnlace.UUID
    return f"{base_invitacion(base_url)}{f'/{evento.uuid_publico}' if con_uuid else ''}/i/{token}"


def enlace_invitacion(invitado, base_url: str | None = None) -> str:
    """https://www.xvals.net/i/<token> o https://www.xvals.net/<uuid_publico>/i/<token>"""
    return _enlace(invitado.evento, invitado.token, base_url)


def enlace_confirmar(invitado, base_url: str | None = None) -> str:
    """…/i/<token>/confirmar: el enlace de los mensajes de confirmación."""
    return f"{enlace_invitacion(invitado, base_url)}{SUFIJO_CONFIRMAR}"


def enlace_completar_datos(invitado, base_url: str | None = None) -> str:
    """…/i/<token>/datos: el enlace de "Pedir datos faltantes"."""
    return f"{enlace_invitacion(invitado, base_url)}{SUFIJO_DATOS}"


def enlace_de_ejemplo(evento) -> str:
    """Con `[token]` en lugar de uno real, para los textos de ayuda."""
    return _enlace(evento, "[token]")


def enlace_disponible(evento) -> bool:
    """
    Si hay un sitio que abre los enlaces de ese evento: su tarjeta está publicada. Los de formato `token` tienen el suyo
    desde antes, así que solo dejan de abrir si se retiran.
    """
    if evento.formato_enlace == FormatoEnlace.TOKEN:
        return evento.invitacion_web != InvitacionWeb.RETIRADA
    return evento.invitacion_web == InvitacionWeb.PUBLICADA


def error_sin_enlace(evento) -> dict | None:
    """`{motivo, error}` si no hay que mandar a nadie a su enlace (`enlace_disponible`); None si se puede."""
    if enlace_disponible(evento):
        return None
    porque = ("fue retirada" if evento.invitacion_web == InvitacionWeb.RETIRADA else "todavía no está publicada")
    return {"motivo": "enlace_no_disponible",
            "error": f"La invitación web de este quinceaños {porque}: el enlace no abriría."}


def es_su_evento(invitado, uuid_evento) -> bool:
    """
    Si la llamada pública dice bien de qué evento es el invitado. Sin UUID (None) solo vale para el formato `token`: el
    sitio de esos enlaces lleva datos fijos de una familia y no debe abrir la invitación de otra.
    """
    evento = invitado.evento
    if uuid_evento is None:
        return evento is None or evento.formato_enlace == FormatoEnlace.TOKEN
    return evento is not None and str(uuid_evento).lower() == str(evento.uuid_publico)
