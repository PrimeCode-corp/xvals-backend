"""
Diagnóstico de red (`GET /api/diagnostico/red/`, solo superadmin): cómo llegan las cabeceras de proxy detrás de
Cloudflare + Railway, qué IP resuelve `ip_cliente` y si la caché por defecto es compartida entre workers.
Solo lectura: no toca la base de datos. Recibe valores de cabeceras, nunca el `request`.
"""

import os

from django.conf import settings
from django.core.cache import caches

from common.services.ip_cliente import es_proxy_confiable, ip_del_cliente, par_inmediato

# Lista de pids de los workers que han respondido este diagnóstico (en la caché default, 10 min)
CLAVE_PIDS = "diagnostico_red_pids"
VIDA_PIDS_SEGUNDOS = 10 * 60

# Únicas cabeceras que se devuelven (nada de Authorization, cookies ni otras)
CABECERAS = ("remote_addr", "x_forwarded_for", "x_real_ip", "cf_connecting_ip", "cf_ray", "x_railway_edge")


def diagnostico_red(cabeceras: dict) -> dict:
    valores = {clave: str(cabeceras.get(clave) or "") for clave in CABECERAS}
    proxies = settings.PROXIES_CONFIABLES
    par = par_inmediato(valores["remote_addr"], valores["x_forwarded_for"], valores["x_real_ip"])
    ip = ip_del_cliente(valores["remote_addr"], valores["x_forwarded_for"], valores["cf_connecting_ip"], proxies,
                        x_real_ip=valores["x_real_ip"])

    cache = caches["default"]
    pid = os.getpid()
    pids = list(cache.get(CLAVE_PIDS) or [])
    if pid not in pids:
        pids.append(pid)
    cache.set(CLAVE_PIDS, pids, VIDA_PIDS_SEGUNDOS)

    return {
        "ip_resuelta": ip,
        "par": str(par) if par is not None else None,
        "par_es_proxy_confiable": es_proxy_confiable(par, proxies),
        "cabeceras": valores,
        "cache": {
            "backend": f"{type(cache).__module__}.{type(cache).__qualname__}",
            "pid": pid,
            "pids_vistos": sorted(pids),
        },
    }
