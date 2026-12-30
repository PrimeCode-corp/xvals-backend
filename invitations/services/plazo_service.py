"""
Cuándo se cierra la invitación pública. Dos cosas distintas, ninguna depende de `Evento.estado`:

- `expiracion(evento)`: pasado el día del evento, el enlace entero deja de servir (410 `invitacion_expirada`).
- La fecha límite para responder, que solo cierra las respuestas (410 `plazo_vencido`).

Fecha límite para responder la invitación pública (`ConfiguracionPanel.fecha_limite_respuesta`, pedido del dueño).

Una sola fecha y hora por evento; vacía = sin límite. Pasada esa hora, `plazo_vencido` cierra toda
respuesta pública ("sí" y "no") y el pedido de código de quien aún no respondió. El panel no se cierra (inscripción
manual, cambios de estado, historial). La única definición de "plazo vencido" es `plazo_vencido`.
"""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

from api.models import ConfiguracionPanel

DIAS_SEMANA = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre",
         "octubre", "noviembre", "diciembre")
ZONA_DEFECTO = "America/Lima"
# La invitación expira al terminar el día del evento, más este margen. El ingreso a la fiesta no depende del enlace
MARGEN_DE_EXPIRACION = timedelta(0)


class PlazoVencido(Exception):
    """410 `plazo_vencido`: la vista responde con `data`."""

    def __init__(self, data: dict):
        super().__init__(data["error"])
        self.data = data


def zona_de(evento) -> ZoneInfo:
    """Zona horaria del evento (`Evento.zona_horaria`; sin evento o inválida, America/Lima)."""
    try:
        return ZoneInfo((evento.zona_horaria if evento else "") or ZONA_DEFECTO)
    except Exception:
        return ZoneInfo(ZONA_DEFECTO)


def nombre_zona(evento) -> str:
    """Nombre IANA de la zona del evento, como se usa (`zona_de`)."""
    return zona_de(evento).key


def iso(fecha, zona: ZoneInfo):
    """ISO 8601 con el desfase de la zona del evento (`2026-12-20T18:00:00-05:00`), o None."""
    return timezone.localtime(fecha, zona).replace(microsecond=0).isoformat() if fecha else None


def expiracion(evento):
    """El instante en que expira la invitación de ese evento, en su zona horaria. None si no tiene fecha."""
    if not evento or not evento.fecha:
        return None
    try:
        return datetime.combine(evento.fecha, time.max, tzinfo=zona_de(evento)) + MARGEN_DE_EXPIRACION
    except OverflowError:  # 31/12/9999 con margen
        return None


def ya_paso(instante, ahora=None) -> bool:
    return bool(instante) and (ahora or timezone.now()) >= instante


def plazo_vencido(config: ConfiguracionPanel, ahora=None) -> bool:
    """Hay fecha límite y ya pasó (se comparan instantes, con la hora del servidor)."""
    return ya_paso(config.fecha_limite_respuesta, ahora)


def texto_fecha(fecha, zona: ZoneInfo) -> str:
    """'domingo 20 de diciembre de 2026 a las 6:00 p. m.' en la hora del evento."""
    f = timezone.localtime(fecha, zona)
    hora12 = f.hour % 12 or 12
    return (f"{DIAS_SEMANA[f.weekday()]} {f.day} de {MESES[f.month - 1]} de {f.year} a las "
            f"{hora12}:{f.minute:02d} {'a. m.' if f.hour < 12 else 'p. m.'}")


def estado_plazo(config: ConfiguracionPanel, evento) -> dict:
    """Claves de la invitación pública: `fecha_limite_respuesta` (ISO o null) y `respuestas_cerradas`."""
    return {"fecha_limite_respuesta": iso(config.fecha_limite_respuesta, zona_de(evento)),
            "respuestas_cerradas": plazo_vencido(config)}


def exigir_plazo(config: ConfiguracionPanel, evento) -> None:
    """`PlazoVencido` (410) si la fecha límite ya pasó; nada si no hay fecha o aún no llega."""
    if not plazo_vencido(config):
        return
    zona = zona_de(evento)
    raise PlazoVencido({
        "motivo": "plazo_vencido",
        "error": f"El plazo para responder esta invitación venció el "
                 f"{texto_fecha(config.fecha_limite_respuesta, zona)}",  # termina en "a. m." o "p. m."
        "fecha_limite_respuesta": iso(config.fecha_limite_respuesta, zona),
    })
