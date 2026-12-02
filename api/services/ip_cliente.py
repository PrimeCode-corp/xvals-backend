"""
IP real del visitante detrás de Cloudflare → borde de Railway → gunicorn.

Función pura (recibe valores de cabeceras, nunca el `request`), usada por `_ip_cliente` (sesiones, logs de seguridad),
el throttle por IP (`api.throttling.ThrottlePorIp`) y el diagnóstico `GET /api/diagnostico/red/`.

1. Par inmediato (quién se conectó al borde de Railway), en este orden:
   a. `X-Real-IP`, si es una IP válida (Railway la documenta como la IP de quien se conecta a su borde);
   b. si no, la PRIMERA entrada de `X-Forwarded-For`, si es válida;
   c. si no, `REMOTE_ADDR`.
2. Si el par está en los rangos de Cloudflare (o en `PROXIES_CONFIABLES`) y `CF-Connecting-IP` es una IP válida,
   el cliente es `CF-Connecting-IP`. Cloudflare rechaza (403) peticiones que traen una `CF-Connecting-IP` propia,
   así que por Cloudflare no se puede falsificar.
3. En cualquier otro caso el cliente es el par.

Por qué no la ÚLTIMA entrada de X-Forwarded-For (2026-12-02, medido en QA, commit 0a472a8): la cabecera llega como
"<IP de Cloudflare>, …, <salto propio de Railway>" (p. ej. 46.151.194.130); la última es un nodo de Railway, no
Cloudflare, así que `CF-Connecting-IP` nunca se usaba y el throttle contaba por nodo de Railway. La primera entrada
sí era la IP de Cloudflare: el borde de Railway reemplaza la X-Forwarded-For que manda el cliente.

Riesgo conocido: esto confía en que el borde de Railway SOBRESCRIBE `X-Real-IP` y `X-Forwarded-For` en todos los
caminos. Si en alguno no lo hiciera (p. ej. entrando directo a *.up.railway.app), un cliente podría fingir un par
de Cloudflare y elegir su `CF-Connecting-IP`. Comprobarlo con `GET /api/diagnostico/red/` (solo superadmin) desde
ese camino, enviando cabeceras inventadas.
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


def par_inmediato(remote_addr, x_forwarded_for="", x_real_ip=""):
    """Quién se conectó al borde de Railway: X-Real-IP, si no la primera entrada de X-Forwarded-For, si no
    REMOTE_ADDR (cada uno solo si es una IP válida)."""
    par = ip_valida(x_real_ip)
    if par is None and x_forwarded_for:
        par = ip_valida(str(x_forwarded_for).split(",")[0])
    return par if par is not None else ip_valida(remote_addr)


def ip_del_cliente(remote_addr, x_forwarded_for="", cf_connecting_ip="", proxies_extra=(), x_real_ip=""):
    """IP del visitante como texto normalizado, o None si no hay ninguna válida."""
    par = par_inmediato(remote_addr, x_forwarded_for, x_real_ip)
    if es_proxy_confiable(par, proxies_extra):
        cliente = ip_valida(cf_connecting_ip)
        if cliente is not None:
            return str(cliente)
    return str(par) if par is not None else None
