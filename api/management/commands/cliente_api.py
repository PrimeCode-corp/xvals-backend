"""
Clientes de la API (AUTH TOKEN + SECRET TOKEN para pedir un Bearer en `POST /api/auth/token`).

    python manage.py cliente_api crear invitacion
    python manage.py cliente_api rotar invitacion     # nuevo SECRET TOKEN (el anterior deja de servir)
    python manage.py cliente_api revocar invitacion   # sus Bearer dejan de servir al instante
    python manage.py cliente_api listar
"""
from django.core.management.base import BaseCommand, CommandError

from api.models import ClienteApi
from api.services import auth_service


class Command(BaseCommand):
    help = "Crea, rota, revoca o lista los clientes de la API (AUTH TOKEN + SECRET TOKEN)."

    def add_arguments(self, parser):
        parser.add_argument("accion", choices=["crear", "rotar", "revocar", "listar"])
        parser.add_argument("nombre", nargs="?", help="Nombre del cliente, p. ej. invitacion")

    def handle(self, *args, accion, nombre=None, **options):
        if accion == "listar":
            for c in ClienteApi.objects.all():
                self.stdout.write(f"{c.nombre:20} {c.auth_token}  {'activo' if c.activo else 'revocado'}  "
                                  f"último uso: {c.ultimo_uso or '—'}")
            return
        if not nombre:
            raise CommandError("Indica el nombre del cliente.")

        if accion == "crear":
            if ClienteApi.objects.filter(nombre=nombre).exists():
                raise CommandError(f'Ya existe "{nombre}". Usa "rotar" para darle un SECRET TOKEN nuevo.')
            cliente, auth_token, secret_token = auth_service.crear_cliente(nombre)
            self._mostrar(cliente.nombre, auth_token, secret_token)
            return

        cliente = ClienteApi.objects.filter(nombre=nombre).first()
        if not cliente:
            raise CommandError(f'No existe el cliente "{nombre}".')
        if accion == "rotar":
            cliente.activo = True
            cliente.save(update_fields=["activo"])
            self._mostrar(cliente.nombre, cliente.auth_token, auth_service.rotar_secret(cliente))
        else:
            cliente.activo = False
            cliente.save(update_fields=["activo"])
            self.stdout.write(self.style.WARNING(f'Cliente "{nombre}" revocado.'))

    def _mostrar(self, nombre, auth_token, secret_token):
        self.stdout.write(self.style.SUCCESS(f'Cliente "{nombre}". Guarda el SECRET TOKEN: no se puede volver a ver.'))
        self.stdout.write(f"AUTH_TOKEN={auth_token}")
        self.stdout.write(f"SECRET_TOKEN={secret_token}")
