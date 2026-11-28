from django.conf import settings
from rest_framework.permissions import BasePermission


def _requiere_token() -> bool:
    return getattr(settings, "API_REQUIERE_TOKEN", True)


def _tipo_token(request):
    return request.auth.get("type") if isinstance(request.auth, dict) else None


class PermisoPanel(BasePermission):
    """
    Permiso por defecto: Bearer de un **usuario** del panel (login), o de un cliente de la API
    con `acceso = "panel"`. Las vistas con `solo_usuarios = True` (credenciales de WABA y
    Mailtrap) solo aceptan usuarios. Con `API_REQUIERE_TOKEN=False` (desarrollo) todo queda abierto.
    """

    def has_permission(self, request, view):
        if not _requiere_token():
            return True
        tipo = _tipo_token(request)
        if tipo == "cliente":
            return request.auth.get("acceso") == "panel" and not getattr(view, "solo_usuarios", False)
        user = request.user
        return bool(user and user.is_authenticated and user.is_active and tipo == "access")


class PermisoCliente(BasePermission):
    """
    Endpoints de la invitación pública: Bearer de un cliente de la API (`/api/auth/token`)
    o de un usuario del panel. Sin Bearer → 401.
    """

    def has_permission(self, request, view):
        if not _requiere_token():
            return True
        return _tipo_token(request) in ("cliente", "access")
