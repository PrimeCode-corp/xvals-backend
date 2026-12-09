"""
Salud del servicio para el healthcheck de Railway (`GET /api/salud/`, público).

Un contenedor cuyo código es más nuevo que la base no debe recibir tráfico: con migraciones sin aplicar responde
503, el deploy falla y el contenedor anterior sigue sirviendo. Lo inverso sí es sano: un código anterior sobre una
base con migraciones que no conoce (un rollback) responde 200, porque esas no son "pendientes".

Costo: lo llaman el healthcheck y los monitores. Cuando un proceso ve todo aplicado lo recuerda y no vuelve a
consultar (su código no cambia mientras vive). Con pendientes vuelve a comprobar, como mucho cada
`SEGUNDOS_ENTRE_COMPROBACIONES`, para recuperarse solo cuando alguien migra a mano.
"""

import logging
from time import monotonic

from django.db import DatabaseError, connection
from django.db.migrations.executor import MigrationExecutor

logger = logging.getLogger(__name__)

SEGUNDOS_ENTRE_COMPROBACIONES = 5

MENSAJE_BASE_NO_DISPONIBLE = "La base de datos no responde."
MENSAJE_MIGRACIONES_PENDIENTES = "Hay migraciones de la base de datos sin aplicar."

# Por proceso (cada worker de gunicorn lleva el suyo)
_estado = {"al_dia": False, "pendientes": 0, "comprobado_en": None}


class SaludError(Exception):
    """El servicio no debe recibir tráfico: `status` 503 y el cuerpo de la respuesta en `data`."""

    def __init__(self, status: int, data: dict):
        super().__init__(data.get("error", ""))
        self.status = status
        self.data = data


def reiniciar() -> None:
    """Olvida lo recordado (tests)."""
    _estado.update(al_dia=False, pendientes=0, comprobado_en=None)


def migraciones_pendientes() -> list:
    """Migraciones de este código que la base no tiene aplicadas, como "app.nombre". El plan solo recorre las que
    el código conoce: las aplicadas que no conoce (base más nueva que el código) no aparecen."""
    executor = MigrationExecutor(connection)
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    return [f"{migracion.app_label}.{migracion.name}" for migracion, _ in plan]


def _base_no_disponible(exc) -> SaludError:
    # Solo el tipo: el mensaje del error trae host, puerto y usuario de la conexión
    logger.warning("Salud: la base de datos no responde (%s).", type(exc).__name__)
    return SaludError(503, {"ok": False, "motivo": "base_no_disponible", "error": MENSAJE_BASE_NO_DISPONIBLE})


def comprobar() -> None:
    """No devuelve nada si el servicio puede recibir tráfico; si no, lanza `SaludError` (503)."""
    try:
        connection.ensure_connection()
    except Exception as exc:
        raise _base_no_disponible(exc) from None
    if _estado["al_dia"]:
        return

    ahora = monotonic()
    comprobado_en = _estado["comprobado_en"]
    if comprobado_en is None or ahora - comprobado_en >= SEGUNDOS_ENTRE_COMPROBACIONES:
        try:
            pendientes = migraciones_pendientes()
        except DatabaseError as exc:
            raise _base_no_disponible(exc) from None
        _estado.update(al_dia=not pendientes, pendientes=len(pendientes), comprobado_en=ahora)
        if pendientes:
            # Los nombres van solo al registro del servidor; la respuesta pública da el número
            logger.warning("Salud: %s migración(es) sin aplicar: %s", len(pendientes), ", ".join(pendientes))
    if not _estado["al_dia"]:
        raise SaludError(503, {"ok": False, "motivo": "migraciones_pendientes",
                               "error": MENSAJE_MIGRACIONES_PENDIENTES, "pendientes": _estado["pendientes"]})
