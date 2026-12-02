"""IP del visitante a partir del request (para vistas: sesiones y logs de seguridad)."""

from common.throttling import ip_de_meta


def _ip_cliente(request):
    """IP real del visitante (CF-Connecting-IP solo si el par es Cloudflare; ver common.services.ip_cliente)."""
    return ip_de_meta(request.META)
