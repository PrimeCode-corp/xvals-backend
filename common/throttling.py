from django.conf import settings
from rest_framework.throttling import ScopedRateThrottle

from common.services.ip_cliente import ip_del_cliente


def ip_de_meta(meta):
    """IP del visitante a partir de `request.META` (ver `common.services.ip_cliente`)."""
    return ip_del_cliente(
        meta.get("REMOTE_ADDR", ""),
        meta.get("HTTP_X_FORWARDED_FOR", ""),
        meta.get("HTTP_CF_CONNECTING_IP", ""),
        settings.PROXIES_CONFIABLES,
        x_real_ip=meta.get("HTTP_X_REAL_IP", ""),
    )


class ThrottlePorIp(ScopedRateThrottle):
    """`ScopedRateThrottle` que cuenta por la IP real del visitante (Cloudflare), no por la cabecera X-Forwarded-For
    completa: cambiar cabeceras desde fuera de Cloudflare no da un contador nuevo. Scopes y tasas sin cambios."""

    def get_ident(self, request):
        return ip_de_meta(request.META) or ""
