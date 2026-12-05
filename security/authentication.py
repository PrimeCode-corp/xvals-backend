from django.conf import settings
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed

from security.services.auth_service import TokenInvalido, validar_token


class BearerTokenAuthentication(BaseAuthentication):
    """
    `Authorization: Bearer <token>`: access token de un usuario del panel (login) o de un
    cliente de la API (AUTH TOKEN + SECRET TOKEN canjeados en `/api/auth/token`).
    `request.auth` queda con el payload del JWT (`type` = "access" o "cliente").
    Solo con `API_REQUIERE_TOKEN=False` (desarrollo) un token no válido se ignora.
    """
    keyword = "Bearer"

    def authenticate(self, request):
        partes = get_authorization_header(request).split()
        if not partes or partes[0].lower() != self.keyword.lower().encode():
            return None
        try:
            if len(partes) != 2:
                raise TokenInvalido("Cabecera Authorization mal formada.")
            return validar_token(partes[1].decode())
        except (TokenInvalido, UnicodeError) as exc:
            if getattr(settings, "API_REQUIERE_TOKEN", True):
                raise AuthenticationFailed(str(exc))
            return None

    def authenticate_header(self, request):
        # Hace que DRF responda 401 (no 403) cuando falta o falla el token
        return f'{self.keyword} realm="api"'


class BearerOpcionalAuthentication(BearerTokenAuthentication):
    """
    Como `BearerTokenAuthentication`, pero un Bearer que falta, venció o no es válido se ignora (sin 401).
    Para `POST /api/auth/logout`: el panel puede cerrar sesión con el access token vencido usando el refresh token.
    """

    def authenticate(self, request):
        try:
            return super().authenticate(request)
        except AuthenticationFailed:
            return None
