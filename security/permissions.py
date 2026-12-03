from django.conf import settings
from rest_framework.permissions import SAFE_METHODS, BasePermission

from api.models import Rol, rol_usuario

SIN_PERMISO = {"error": "No tienes permiso para esta acción.", "motivo": "sin_permiso"}


def _requiere_token() -> bool:
    return getattr(settings, "API_REQUIERE_TOKEN", True)


def _tipo_token(request):
    return request.auth.get("type") if isinstance(request.auth, dict) else None


class PermisoPanel(BasePermission):
    """
    Permiso por defecto: Bearer de un **usuario** del panel (login), o de un cliente de la API (`ClienteApi`,
    no confundir con el rol "cliente") con `acceso = "panel"`. Con `API_REQUIERE_TOKEN=False` (desarrollo) todo
    queda abierto, sin roles.

    Cada vista declara lo que la restringe (todo por defecto en False):
    - `solo_usuarios`: nunca con Bearer de `ClienteApi` (p. ej. gestión de usuarios).
    - `solo_superadmin`: solo el rol superadmin (credenciales de WABA y Mailtrap); implica `solo_usuarios`.
    - `lectura_cliente`: el rol "cliente" puede usar sus métodos de lectura (GET/HEAD/OPTIONS).
    Por rol: superadmin todo; administrador todo menos `solo_superadmin`; cliente SOLO la lectura de las vistas
    con `lectura_cliente` (lo no declarado se le niega). Sin permiso: 403 `{error, motivo: "sin_permiso"}`.
    """

    def has_permission(self, request, view):
        if not _requiere_token():
            return True
        tipo = _tipo_token(request)
        if tipo == "cliente":
            return (request.auth.get("acceso") == "panel" and not getattr(view, "solo_usuarios", False)
                    and not getattr(view, "solo_superadmin", False))
        user = request.user
        if not (user and user.is_authenticated and user.is_active and tipo == "access"):
            return False
        if puede_por_rol(rol_usuario(user), request.method, view):
            return True
        self.message = SIN_PERMISO
        return False


def puede_por_rol(rol: str, metodo: str, view) -> bool:
    """La regla por rol de `PermisoPanel` (la matriz endpoint × rol sale de aquí)."""
    if rol == Rol.SUPERADMIN:
        return True
    if getattr(view, "solo_superadmin", False):
        return False
    if rol == Rol.ADMINISTRADOR:
        return True
    return rol == Rol.CLIENTE and getattr(view, "lectura_cliente", False) and metodo in SAFE_METHODS


class PermisoCliente(BasePermission):
    """
    Endpoints de la invitación pública: Bearer de un cliente de la API (`/api/auth/token`) o de un usuario del
    panel con rol superadmin o administrador. El rol "cliente" (solo lectura) → 403 `sin_permiso`: podría
    disparar códigos OTP a los invitados. Sin Bearer → 401.
    """

    def has_permission(self, request, view):
        if not _requiere_token():
            return True
        tipo = _tipo_token(request)
        if tipo == "cliente":
            return True
        if tipo != "access" or not (request.user and request.user.is_active):
            return False
        if rol_usuario(request.user) in (Rol.SUPERADMIN, Rol.ADMINISTRADOR):
            return True
        self.message = SIN_PERMISO
        return False


class PermisoUsuario(BasePermission):
    """
    "Mi cuenta": solo un Bearer de **usuario** del panel (`type: access`), siempre, aunque
    `API_REQUIERE_TOKEN=False`. Sin Bearer → 401; Bearer de cliente de la API → 403.
    """

    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.is_active and _tipo_token(request) == "access")
