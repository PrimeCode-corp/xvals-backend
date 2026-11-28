from django.conf import settings
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed

from api.services.auth_service import TokenInvalido, validar_access_token


class BearerTokenAuthentication(BaseAuthentication):
    """
    Access token del panel (JWT HS256) en `Authorization: Bearer <access_token>`.
    `request.auth` queda con el payload del JWT (incluye `sid`, la sesión).
    Sin `PANEL_REQUIERE_AUTH`, un token no válido (p. ej. el `mock-token` del login emulado
    del panel) se ignora en lugar de responder 401.
    """
    keyword = "Bearer"

    def authenticate(self, request):
        partes = get_authorization_header(request).split()
        if not partes or partes[0].lower() != self.keyword.lower().encode():
            return None
        try:
            if len(partes) != 2:
                raise TokenInvalido("Cabecera Authorization mal formada.")
            return validar_access_token(partes[1].decode())
        except (TokenInvalido, UnicodeError) as exc:
            if getattr(settings, "PANEL_REQUIERE_AUTH", False):
                raise AuthenticationFailed(str(exc))
            return None

    def authenticate_header(self, request):
        # Hace que DRF responda 401 (no 403) cuando falta o falla el token
        return f'{self.keyword} realm="api"'
