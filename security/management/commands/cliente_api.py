"""
Clientes de la API (AUTH TOKEN + SECRET TOKEN para pedir un Bearer en `POST /api/auth/token`).

    python manage.py cliente_api crear invitacion
    python manage.py cliente_api crear front-externo --acceso panel   # también endpoints del panel
    python manage.py cliente_api rotar invitacion     # nuevo SECRET TOKEN (el anterior deja de servir)
    python manage.py cliente_api revocar invitacion   # sus Bearer dejan de servir al instante
    python manage.py cliente_api listar
    python manage.py cliente_api bearer --auth xva_… --secret xvs_… --dias 365   # Bearer de larga duración

El Bearer se firma con JWT_SECRET: genéralo con el JWT_SECRET del entorno donde se usará (producción).
Sigue siendo revocable: `revocar` o bajar el acceso del cliente lo invalida al instante.
"""
from django.core.management.base import BaseCommand, CommandError

from api.models import ClienteApi
from security.services import auth_service


class Command(BaseCommand):
    help = "Crea, rota, revoca o lista los clientes de la API (AUTH TOKEN + SECRET TOKEN)."

    def add_arguments(self, parser):
        parser.add_argument("accion", choices=["crear", "rotar", "revocar", "listar", "bearer"])
        parser.add_argument("nombre", nargs="?", help="Nombre del cliente, p. ej. invitacion")
        parser.add_argument("--acceso", choices=["invitacion", "panel"], default="invitacion",
                            help="invitacion = solo invitación pública; panel = también el panel (sin credenciales)")
        parser.add_argument("--auth", help="AUTH TOKEN (para bearer)")
        parser.add_argument("--secret", help="SECRET TOKEN (para bearer)")
        parser.add_argument("--dias", type=int, default=365, help="Duración del Bearer en días (1 a 366)")

    def handle(self, *args, accion, nombre=None, acceso="invitacion", **options):
        if accion == "bearer":
            dias = options.get("dias") or 365
            if not 1 <= dias <= 366:
                raise CommandError("--dias debe estar entre 1 y 366.")
            try:
                datos = auth_service.token_cliente(options.get("auth") or "", options.get("secret") or "",
                                                   vida_segundos=dias * 86400)
            except auth_service.TokenInvalido as exc:
                raise CommandError(str(exc))
            from datetime import timedelta
            from django.utils import timezone
            vence = timezone.localtime(timezone.now() + timedelta(days=dias))
            self.stdout.write(self.style.SUCCESS(
                f'Bearer de "{datos["cliente"]}" (acceso {datos["acceso"]}), vence el {vence:%d/%m/%Y %H:%M}.'))
            self.stdout.write(f"BEARER={datos['access_token']}")
            return

        if accion == "listar":
            for c in ClienteApi.objects.all():
                self.stdout.write(f"{c.nombre:20} {c.acceso:11} {c.auth_token}  {'activo' if c.activo else 'revocado'}  "
                                  f"último uso: {c.ultimo_uso or '—'}")
            return
        if not nombre:
            raise CommandError("Indica el nombre del cliente.")

        if accion == "crear":
            if ClienteApi.objects.filter(nombre=nombre).exists():
                raise CommandError(f'Ya existe "{nombre}". Usa "rotar" para darle un SECRET TOKEN nuevo.')
            cliente, auth_token, secret_token = auth_service.crear_cliente(nombre, acceso)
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
