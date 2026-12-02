from django.apps import AppConfig


class SecurityConfig(AppConfig):
    """Usuarios del panel y clientes de la API: autenticación Bearer, permisos y roles, login, 2FA, recuperación, Mi cuenta y usuarios."""

    name = "security"
    label = "security"
