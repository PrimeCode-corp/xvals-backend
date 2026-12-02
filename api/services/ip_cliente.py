"""
IP real del visitante detrás de Cloudflare → borde de Railway → gunicorn.

Función pura (recibe valores de cabeceras, nunca el `request`), usada por `_ip_cliente` (sesiones, logs de seguridad)
y por el throttle por IP (`api.throttling.ThrottlePorIp`).

1. Par inmediato (quién se conectó al borde de Railway) = ÚLTIMA entrada de `X-Forwarded-For`; sin cabecera
   (o con un valor que no es IP), `REMOTE_ADDR`. Vale tanto si Railway reemplaza la cabecera como si agrega al final.
2. Si el par está en los rangos de Cloudflare (o en `PROXIES_CONFIABLES`) y `CF-Connecting-IP` es una IP válida,
   el cliente es `CF-Connecting-IP`.
3. En cualquier otro caso el cliente es el par: quien entra directo a *.up.railway.app no puede inventar
   `CF-Connecting-IP` ni entradas previas de `X-Forwarded-For`.
"""

import ipaddress
import logging
from functools import lru_cache

logger = logging.getLogger(__name__)

# Rangos oficiales de Cloudflare, descargados el 2026-12-02 de https://www.cloudflare.com/ips-v4 y
# https://www.cloudflare.com/ips-v6. Si Cloudflare publica rangos nuevos: actualizar aquí o, sin desplegar código,
# agregarlos en la variable de entorno PROXIES_CONFIABLES.
RANGOS_CLOUDFLARE = (
    # IPv4
    "173.245.48.0/20",
    "103.21.244.0/22",
    "103.22.200.0/22",
    "103.31.4.0/22",
    "141.101.64.0/18",
    "108.162.192.0/18",
    "190.93.240.0/20",
    "188.114.96.0/20",
    "197.234.240.0/22",
    "198.41.128.0/17",
    "162.158.0.0/15",
    "104.16.0.0/13",
    "104.24.0.0/14",
    "172.64.0.0/13",
    "131.0.72.0/22",
    # IPv6
    "2400:cb00::/32",
    "2606:4700::/32",
    "2803:f800::/32",
    "2405:b500::/32",
    "2405:8100::/32",
    "2a06:98c0::/29",
    "2c0f:f248::/32",
)


def ip_valida(valor):
    """`ipaddress` del texto (IPv4/IPv6; una IPv4 mapeada en IPv6 se devuelve como IPv4) o None si no es una IP."""
    try:
        ip = ipaddress.ip_address(str(valor or "").strip())
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


@lru_cache(maxsize=8)
def _redes(extra):
    redes = []
    for cidr in RANGOS_CLOUDFLARE + extra:
        try:
            redes.append(ipaddress.ip_network(cidr.strip(), strict=False))
        except ValueError:
            logger.warning("PROXIES_CONFIABLES: rango inválido ignorado (%r)", cidr)
    return tuple(redes)


def es_proxy_confiable(ip, proxies_extra=()):
    return ip is not None and any(ip in red for red in _redes(tuple(proxies_extra)) if red.version == ip.version)


def par_inmediato(remote_addr, x_forwarded_for):
    """Quién se conectó al borde de Railway: última entrada de X-Forwarded-For, si no REMOTE_ADDR."""
    if x_forwarded_for:
        ultima = ip_valida(str(x_forwarded_for).split(",")[-1])
        if ultima is not None:
            return ultima
    return ip_valida(remote_addr)


def ip_del_cliente(remote_addr, x_forwarded_for="", cf_connecting_ip="", proxies_extra=()):
    """IP del visitante como texto normalizado, o None si no hay ninguna válida."""
    par = par_inmediato(remote_addr, x_forwarded_for)
    if es_proxy_confiable(par, proxies_extra):
        cliente = ip_valida(cf_connecting_ip)
        if cliente is not None:
            return str(cliente)
    return str(par) if par is not None else None
