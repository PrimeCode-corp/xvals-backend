"""
Fase 3 de los roles: `python manage.py convertir_clientes [--aplicar]`. Sin `--aplicar` solo dice qué haría.

No es una migración a propósito: Railway las corre antes de cambiar de contenedor, y el código anterior niega todo al
rol `anfitrion`. Se ejecuta a mano cuando ya están desplegados este código Y el panel que conoce los roles nuevos: con el
panel anterior, el usuario convertido no podría iniciar sesión.
"""
from django.core.management.base import BaseCommand

from security.services import usuarios_service


class Command(BaseCommand):
    help = "Convierte al usuario con el rol anterior `cliente` en anfitrión del único quinceaños (después de desplegar el panel nuevo)."

    def add_arguments(self, parser):
        parser.add_argument("--aplicar", action="store_true", help="Guarda el cambio (sin esto, solo lo muestra)")

    def handle(self, *args, aplicar, **options):
        r = usuarios_service.convertir_clientes(aplicar)
        for user in r["clientes"]:
            self.stdout.write(f"cliente {user.pk}: {user.get_username()} ({usuarios_service.estado(user)})")
        for evento in r["eventos"]:
            self.stdout.write(f"quinceaños {evento.pk}: {evento.nombre_quinceanera} "
                              f"(planner {evento.planner_id or '-'}, anfitrión {evento.anfitrion_id or '-'})")
        if r["motivo"]:
            self.stdout.write(f"No se cambió nada: {r['motivo']}.")
            if r["clientes"]:
                self.stdout.write("Resuélvelo en el panel como superadmin: rol anfitrión en Usuarios y luego el "
                                  "anfitrión en el quinceaños.")
        elif r["convertido"]:
            self.stdout.write("Listo: el cliente ahora es el anfitrión de ese quinceaños.")
        else:
            self.stdout.write("El cliente pasaría a ser el anfitrión de ese quinceaños. Repite con --aplicar.")
