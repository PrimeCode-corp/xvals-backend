"""
`python manage.py anonimizar_invitados [--evento ID] [--aplicar]`. Sin `--aplicar` solo dice qué haría.

Se corre a mano. No imprime nombres ni contactos: los quinceaños salen por su id y su fecha.
"""
import getpass

from django.core.management.base import BaseCommand, CommandError

from api.models import Evento
from invitations.services import anonimizacion_service


def _quien() -> str:
    try:
        return f"{getpass.getuser()} (comando)"
    except Exception:  # contenedor sin usuario
        return "desconocido (comando)"


def _nombre(evento) -> str:
    fecha = f"del {evento.fecha:%d/%m/%Y}" if evento.fecha else "sin fecha"
    return f"quinceaños {evento.pk} {fecha}" + (" (ELIMINADO)" if evento.eliminado_en else "")


class Command(BaseCommand):
    help = (f"Anonimiza a los invitados de los quinceaños que pasaron hace más de {anonimizacion_service.DIAS} días. "
            "No se puede deshacer.")

    def add_arguments(self, parser):
        parser.add_argument("--aplicar", action="store_true", help="Guarda el cambio (sin esto, solo lo muestra)")
        parser.add_argument("--evento", type=int, help="Solo el quinceaños con este id")

    def handle(self, *args, aplicar, evento, **options):
        if evento is not None and not Evento.todos.filter(pk=evento).exists():
            raise CommandError(f"No existe el quinceaños {evento}.")
        r = anonimizacion_service.resumen(evento)
        total = 0
        for fila in r["eventos"]:
            n = anonimizacion_service.anonimizar(fila["evento"].pk, _quien()) if aplicar else fila["invitados"]
            total += n
            detalle = f", {fila['eliminados']} de ellos eliminados del panel" if fila["eliminados"] else ""
            self.stdout.write(f"{_nombre(fila['evento'])}: {n} invitados{detalle}")
        for e in r["sin_fecha"]:
            self.stdout.write(f"No se toca: {_nombre(e)}")
        if r["sin_evento"]:
            self.stdout.write(f"No se tocan: {r['sin_evento']} invitados que no son de ningún quinceaños")
        self.stdout.write(f"Ya anonimizados: {len(r['al_dia'])} quinceaños. Aún no les toca "
                          f"({anonimizacion_service.DIAS} días): {len(r['aun_no'])}.")
        if aplicar:
            self.stdout.write(f"Listo: {total} invitados anonimizados.")
        elif total:
            self.stdout.write(f"SIMULACIÓN, no se guardó nada: {total} invitados. No se puede deshacer; repite con --aplicar.")
        else:
            self.stdout.write("SIMULACIÓN: no hay nada que anonimizar.")
