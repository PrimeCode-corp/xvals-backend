"""Vistas de seguridad del panel: /auth/ (login, 2FA, recuperación, token de cliente, refresh, logout),
/cuenta/ (Mi cuenta) y /usuarios/. Las reglas están en `security.services`."""
import math

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from common.red import _ip_cliente
from common.throttling import ThrottlePorIp
from security.authentication import BearerOpcionalAuthentication
from invitations.services.eventos_service import EventoError
from security.permissions import Area, PermisoPanel, PermisoUsuario
from security.services import auth_service, cuenta_service, login_service, usuarios_service


# --------------------------------------------------------------------------- Autenticación del panel

class LimiteLogin(Exception):
    """Throttle por IP de /auth/ (se responde en `AuthAbiertaView.handle_exception`)."""

    def __init__(self, wait):
        super().__init__("throttled")
        self.wait = math.ceil(wait) if wait else 60


class AuthAbiertaView(APIView):
    """Base de /auth/ sin Bearer: límite por IP y `LoginError` → respuesta HTTP."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ThrottlePorIp]
    throttle_scope = "login"

    def throttled(self, request, wait):
        raise LimiteLogin(wait)

    def handle_exception(self, exc):
        if isinstance(exc, login_service.LoginError):
            return Response(exc.data, status=exc.status)
        if isinstance(exc, LimiteLogin):
            return Response({
                # `detail` es lo que respondía antes /auth/token (lo usa el frontend público): se mantiene
                "detail": f"Solicitud limitada. Inténtalo en {exc.wait} segundos.",
                "error": "Demasiadas solicitudes. Inténtalo en unos segundos.",
                "motivo": "demasiadas_solicitudes", "reintentar_en": exc.wait,
            }, status=status.HTTP_429_TOO_MANY_REQUESTS, headers={"Retry-After": str(exc.wait)})
        return super().handle_exception(exc)

    def datos_cliente(self, request) -> dict:
        return {"ip": _ip_cliente(request), "user_agent": request.META.get("HTTP_USER_AGENT", "")}


class LoginView(AuthAbiertaView):
    """
    `POST /api/auth/login` con {username, password} →
    {token, access_token, refresh_token, token_type: "Bearer", expira_en, refresh_expira_en, user}.
    El panel envía luego `Authorization: Bearer <access_token>` (`token` es el mismo valor).
    Con `AUTH_2FA_ACTIVO`: {requiere_2fa: true, desafio, canal: "correo", destino, expira_en, reenviar_en} y la
    sesión se emite en `POST /api/auth/2fa/verificar`. 401 {error, intentos_restantes}; 429 `cuenta_bloqueada`
    o `demasiadas_solicitudes` {reintentar_en}; 502 `envio_fallido`.
    """

    def post(self, request):
        return Response(login_service.iniciar_sesion(
            str(request.data.get("username", "")), str(request.data.get("password", "")),
            **self.datos_cliente(request),
        ))


class Verificar2FAView(AuthAbiertaView):
    """`POST /api/auth/2fa/verificar` con {desafio, codigo} → la sesión del login. 400 `codigo_incorrecto`, 410 `desafio_vencido`."""

    def post(self, request):
        return Response(login_service.verificar_2fa(
            str(request.data.get("desafio", "")), str(request.data.get("codigo", "")), **self.datos_cliente(request),
        ))


class Reenviar2FAView(AuthAbiertaView):
    """`POST /api/auth/2fa/reenviar` con {desafio} → {expira_en, reenviar_en}. 429, 410 `desafio_vencido`, 502."""

    def post(self, request):
        return Response(login_service.reenviar_2fa(str(request.data.get("desafio", ""))))


class OlvidePasswordView(AuthAbiertaView):
    """`POST /api/auth/password/olvide` con {identificador} (usuario o correo) → siempre 200 {mensaje}."""
    throttle_scope = "recuperacion"

    def post(self, request):
        return Response(login_service.solicitar_recuperacion(
            str(request.data.get("identificador", "")), ip=_ip_cliente(request),
        ))


class ValidarRecuperacionView(AuthAbiertaView):
    """`POST /api/auth/password/validar` con {token} → {valido: true} o 410 `enlace_vencido`."""
    throttle_scope = "recuperacion"

    def post(self, request):
        return Response(login_service.validar_recuperacion(str(request.data.get("token", ""))))


class RestablecerPasswordView(AuthAbiertaView):
    """
    `POST /api/auth/password/restablecer` con {token, password} → {mensaje}; cierra todas las sesiones del
    usuario. 400 {error, errores: {password}}, 410 `enlace_vencido`.
    """
    throttle_scope = "recuperacion"

    def post(self, request):
        return Response(login_service.restablecer_password(
            str(request.data.get("token", "")), str(request.data.get("password", "")),
        ))


class TokenClienteView(AuthAbiertaView):
    """
    `POST /api/auth/token` con {auth_token, secret_token} → {access_token, token_type: "Bearer", expira_en}.
    Para clientes sin usuario (invitación pública, otros sistemas). Su 429 conserva `detail` y suma
    `error`, `motivo` y `reintentar_en`. Límite propio: los invitados de una misma red no gastan el del login del panel.
    """
    throttle_scope = "credencial"

    def post(self, request):
        try:
            return Response(auth_service.token_cliente(
                str(request.data.get("auth_token", "")), str(request.data.get("secret_token", "")),
            ))
        except auth_service.TokenInvalido as exc:
            return Response({"error": str(exc)}, status=status.HTTP_401_UNAUTHORIZED)


class RefreshView(AuthAbiertaView):
    """`POST /api/auth/refresh` con {refresh_token} → tokens nuevos (el refresh anterior deja de servir)."""

    def post(self, request):
        try:
            return Response(auth_service.renovar_sesion(str(request.data.get("refresh_token", ""))))
        except auth_service.TokenInvalido as exc:
            return Response({"error": str(exc)}, status=status.HTTP_401_UNAUTHORIZED)


class LogoutView(APIView):
    """
    `POST /api/auth/logout` (opcional {refresh_token}): cierra la sesión; sus tokens dejan de servir.
    Nunca responde 401 por el access token: si es válido revoca su sesión (`sid`); si falta, venció o no es
    válido se ignora y se revoca la del `refresh_token`, si vino. Siempre 204 (no revela si el refresh existía).
    """
    authentication_classes = [BearerOpcionalAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        sid = request.auth.get("sid") if isinstance(request.auth, dict) else None
        auth_service.revocar_sesion(sid=sid, refresh_token=str(request.data.get("refresh_token", "")))
        return Response(status=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------- Mi cuenta / Seguridad

class CuentaBaseView(APIView):
    """
    Base de `/api/cuenta/`: solo Bearer de usuario (cliente de la API → 403) y `CuentaError` → respuesta.
    Las reglas están en `cuenta_service`; aquí solo se pasan el usuario y el `sid` de la sesión actual.
    """
    permission_classes = [PermisoUsuario]

    def handle_exception(self, exc):
        if isinstance(exc, cuenta_service.CuentaError):
            return Response(exc.data, status=exc.status)
        return super().handle_exception(exc)

    def sid(self, request):
        return request.auth.get("sid") if isinstance(request.auth, dict) else None

    def dato(self, request, campo: str) -> str:
        return str(request.data.get(campo, "") or "")


class CuentaView(CuentaBaseView):
    """`GET /api/cuenta/` → datos del usuario; `PATCH` {nombres?, apellidos?, email?, password_actual?}."""

    def get(self, request):
        return Response(cuenta_service.datos_cuenta(request.user))

    def patch(self, request):
        return Response(cuenta_service.actualizar_cuenta(request.user, request.data, ip=_ip_cliente(request)))


class CuentaPasswordView(CuentaBaseView):
    """`POST /api/cuenta/password/` {password_actual, password_nueva} → {mensaje, sesiones_cerradas}."""

    def post(self, request):
        return Response(cuenta_service.cambiar_password(
            request.user, self.sid(request), self.dato(request, "password_actual"),
            self.dato(request, "password_nueva"), ip=_ip_cliente(request),
        ))


class CuentaDosPasosSolicitarView(CuentaBaseView):
    """`POST /api/cuenta/2fa/solicitar/` → {destino, expira_en, reenviar_en}: código al correo para activar."""

    def post(self, request):
        return Response(cuenta_service.solicitar_activacion(request.user))


class CuentaDosPasosConfirmarView(CuentaBaseView):
    """`POST /api/cuenta/2fa/confirmar/` {codigo} → la cuenta con `dos_pasos.activo = true`."""

    def post(self, request):
        return Response(cuenta_service.confirmar_activacion(request.user, self.dato(request, "codigo")))


class CuentaDosPasosDesactivarView(CuentaBaseView):
    """`POST /api/cuenta/2fa/desactivar/` {password_actual} → la cuenta. 409 `obligatorio` si lo impone el entorno."""

    def post(self, request):
        return Response(cuenta_service.desactivar_dos_pasos(
            request.user, self.dato(request, "password_actual"), ip=_ip_cliente(request),
        ))


class CuentaSesionesView(CuentaBaseView):
    """`GET /api/cuenta/sesiones/` → sesiones vigentes, la actual primero."""

    def get(self, request):
        return Response(cuenta_service.listar_sesiones(request.user, self.sid(request)))


class CuentaSesionDetalleView(CuentaBaseView):
    """`DELETE /api/cuenta/sesiones/<id>/` → 204. 404 ajena o cerrada; 409 `sesion_actual`."""

    def delete(self, request, pk):
        cuenta_service.cerrar_sesion(request.user, self.sid(request), int(pk))
        return Response(status=status.HTTP_204_NO_CONTENT)


class CuentaCerrarOtrasSesionesView(CuentaBaseView):
    """`POST /api/cuenta/sesiones/cerrar-otras/` → {cerradas}."""

    def post(self, request):
        return Response(cuenta_service.cerrar_otras_sesiones(request.user, self.sid(request)))


# --------------------------------------------------------------------------- Usuarios del panel

class UsuariosBaseView(APIView):
    """
    Base de `/api/usuarios/`: superadmin, administrador y planner (los demás roles y los `ClienteApi` → 403).
    Lo que cada uno ve y puede hacer lo decide `usuarios_service`.
    Como "Mi cuenta", exige siempre un Bearer de usuario, aunque `API_REQUIERE_TOKEN=False`: sin Bearer → 401.
    """
    permission_classes = [PermisoUsuario, PermisoPanel]
    solo_usuarios = True  # nunca con Bearer de ClienteApi
    area = Area.USUARIOS

    def handle_exception(self, exc):
        if isinstance(exc, (usuarios_service.UsuarioError, EventoError)):
            return Response(exc.data, status=exc.status)
        return super().handle_exception(exc)


class UsuariosView(UsuariosBaseView):
    """`GET /api/usuarios/` → [USUARIO]; `POST` {username, nombres, apellidos, email, rol, evento?} → 201 + invitación."""

    def get(self, request):
        return Response(usuarios_service.listar(request.user))

    def post(self, request):
        return Response(usuarios_service.crear(request.user, request.data), status=status.HTTP_201_CREATED)


class UsuarioDetalleView(UsuariosBaseView):
    """`PATCH /api/usuarios/<id>/` {nombres?, apellidos?, email?, rol?, activo?} → USUARIO."""

    def patch(self, request, pk):
        return Response(usuarios_service.actualizar(request.user, int(pk), request.data))


class UsuarioReenviarInvitacionView(UsuariosBaseView):
    """`POST /api/usuarios/<id>/reenviar-invitacion/` → {enviada, destino}. 409 `ya_activo`, 429."""

    def post(self, request, pk):
        return Response(usuarios_service.reenviar_invitacion(request.user, int(pk)))


class UsuarioCerrarSesionesView(UsuariosBaseView):
    """`POST /api/usuarios/<id>/cerrar-sesiones/` → {cerradas}."""

    def post(self, request, pk):
        sid = request.auth.get("sid") if isinstance(request.auth, dict) else None
        return Response(usuarios_service.cerrar_sesiones(request.user, int(pk), sid=sid))


# --------------------------------------------------------------------------- Invitación pública (OTP)
