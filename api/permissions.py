from django.conf import settings
from rest_framework.permissions import BasePermission


class PermisoPanel(BasePermission):
    """
    Permiso por defecto de la API: con `PANEL_REQUIERE_AUTH` exige un usuario autenticado
    (staff del panel); sin él, todo queda abierto (desarrollo local).
    Las vistas públicas (invitación, webhook, login) declaran `AllowAny` explícitamente.
    """

    def has_permission(self, request, view):
        if not getattr(settings, "PANEL_REQUIERE_AUTH", False):
            return True
        user = request.user
        return bool(user and user.is_authenticated and user.is_active)
