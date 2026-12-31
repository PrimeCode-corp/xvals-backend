"""Vistas de la invitación pública (`/api/invitacion/<token>/…`, `/api/respuestas/`): Bearer de cliente de la API,
límite por IP y permiso firmado tras el OTP (`invitacion_service`)."""
import math

from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from api.models import configuracion_panel
from common.red import _ip_cliente
from common.throttling import ThrottlePorIp
from invitations.serializers import (
    SolicitudOtpSerializer, VerificacionOtpSerializer, RespuestaInvitacionSerializer, DatosFaltantesSerializer,
)
from invitations.services import invitacion_service
from invitations.services.invitacion_service import InvitacionError
from security.permissions import PermisoCliente, PermisoTarjeta, evento_de_credencial


class LimiteExcedido(APIException):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_detail = "Demasiadas solicitudes. Inténtalo en unos segundos."


class InvitacionPublicaBaseView(APIView):
    """
    Base de los endpoints de la invitación: exigen un Bearer de cliente de la API (o de usuario),
    con límite por IP (`DEFAULT_THROTTLE_RATES["invitacion"]`) y `InvitacionError` → respuesta HTTP.
    Las rutas con el token en la dirección aceptan `?evento=<uuid_publico>`: 404 si el invitado no es de ese evento. Es
    obligatorio en los eventos con formato de enlace `uuid`. `POST /api/respuestas/` no lo lleva: su permiso, que solo se
    obtiene por esas rutas, ya es de un invitado.
    Con la credencial de un quinceaños (`credencial_service`), 404 también para los invitados de los demás.
    """
    permission_classes = [PermisoCliente]
    throttle_classes = [ThrottlePorIp]
    throttle_scope = "invitacion"

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)  # primero el Bearer y el límite por IP
        if "token" in kwargs:
            invitacion_service.comprobar_evento(kwargs["token"], request.query_params.get("evento"),
                                                evento_de_credencial(request))

    def throttled(self, request, wait):
        espera = math.ceil(wait) if wait else 60
        raise LimiteExcedido({"reenviar_en": espera, "error": LimiteExcedido.default_detail})

    def handle_exception(self, exc):
        if isinstance(exc, InvitacionError):
            return Response(exc.data, status=exc.status)
        return super().handle_exception(exc)


class TarjetaView(InvitacionPublicaBaseView):
    """`GET /api/tarjeta/`, con la credencial de un quinceaños: sus datos públicos y el estado de su invitación web."""
    permission_classes = [PermisoTarjeta]

    def get(self, request):
        return Response(invitacion_service.tarjeta(evento_de_credencial(request)))


class InvitacionPublicaView(InvitacionPublicaBaseView):
    """`GET /api/invitacion/<token>/`: nombres y contactos enmascarados, sin datos sensibles."""

    def get(self, request, token):
        invitado = invitacion_service.obtener_invitacion(token)
        return Response(invitacion_service.datos_publicos(invitado))


class InvitacionOtpView(InvitacionPublicaBaseView):
    """`POST /api/invitacion/<token>/otp/` con {canal?}: envía el código de 6 dígitos (`invitacion_service.solicitar_otp`)."""

    def post(self, request, token):
        invitado = invitacion_service.obtener_invitacion(token)
        serializer = SolicitudOtpSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({"error": "Canal no válido.", "errores": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
        return Response(invitacion_service.solicitar_otp(invitado, serializer.validated_data.get("canal")))


class InvitacionOtpVerificarView(InvitacionPublicaBaseView):
    """`POST /api/invitacion/<token>/otp/verificar/` con {canal, otp}: permiso firmado + datos completos."""

    def post(self, request, token):
        invitado = invitacion_service.obtener_invitacion(token)
        serializer = VerificacionOtpSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({"error": "Datos no válidos.", "errores": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
        datos = serializer.validated_data
        return Response(invitacion_service.verificar_otp(invitado, datos["canal"], datos["otp"]))


def _permiso_de(request) -> str:
    cabecera = request.META.get("HTTP_AUTHORIZATION", "")
    return cabecera[7:].strip() if cabecera.startswith("Bearer ") else ""


class InvitacionPermisoView(InvitacionPublicaBaseView):
    """
    `GET /api/invitacion/<token>/permiso/` con `Authorization: Bearer <permiso>`:
    200 {valido, canal, expira_en} o 401 {motivo, pedir_otp, contacto}. Sirve para revisar
    el permiso antes de enviar la respuesta y, si venció, pedir otro código.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, token):
        return Response(invitacion_service.estado_permiso(_permiso_de(request), token))


class InvitacionDatosView(InvitacionPublicaBaseView):
    """
    `POST /api/invitacion/<token>/datos/` con `Authorization: Bearer <permiso>` y {nombres, ap_paterno,
    ap_materno, dni, correo, telefono}: el invitado completa los datos obligatorios que le faltan (`datos_faltantes_si_asiste`;
    a quien no asistirá no se le exige nada) y, si quiere, los opcionales vacíos (`datos_opcionales`). Solo
    llena campos vacíos; correo y celular, si le faltan, se aceptan sin exigirlos. 400
    `{error, errores: {campo: [msg]}}`. No consume el permiso ni cambia la respuesta: sirve también a quien ya
    confirmó. 200 `{completados, ...datos_completos}` (`datos`, `datos_faltantes`, `datos_faltantes_si_asiste`,
    `datos_opcionales`, `bloqueada`, `motivo_bloqueo`, `respuesta`).
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, token):
        invitado, _, _, _ = invitacion_service.validar_permiso(_permiso_de(request), token)
        serializer = DatosFaltantesSerializer(
            data=request.data, context={"invitado": invitado, "config": configuracion_panel(invitado.evento_id)})
        if not serializer.is_valid():
            return Response({"error": "Revisa los datos del formulario.", "errores": serializer.errors},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(invitacion_service.completar_datos(invitado, serializer.validated_data))


class RespuestaInvitacionView(InvitacionPublicaBaseView):
    """
    `POST /api/respuestas/` con `Authorization: Bearer <permiso>`: registra la respuesta.
    El Bearer aquí es el permiso firmado que entrega `otp/verificar/` (lo valida la vista).
    201 `{success, otp_vigente: false, confirmacion, respuesta}`: `respuesta` = lo que quedó registrado (también lo
    reutilizado por un "sí" sin formulario), con la forma de `datos_completos.respuesta`
    (`invitacion_service.respuesta_publica`). El 409 "ya confirmada" trae la misma clave `respuesta`.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        # Se valida en cada respuesta (asistiré y no asistiré): vencido o ya usado → 401 con pedir_otp
        invitado, canal, _, permiso_id = invitacion_service.validar_permiso(
            _permiso_de(request), str(request.data.get("codigo", "")),
        )
        # Pasada la fecha límite: 410 `plazo_vencido` antes de revisar el formulario (se vuelve a revisar al guardar)
        invitacion_service.exigir_plazo(invitado)

        serializer = RespuestaInvitacionSerializer(data=request.data, context={"invitado": invitado})
        if not serializer.is_valid():
            return Response({"error": "Revisa los datos del formulario.", "errores": serializer.errors},
                            status=status.HTTP_400_BAD_REQUEST)

        _, confirmacion = invitacion_service.registrar_respuesta_publica(
            invitado, serializer.validated_data, canal,
            ip=_ip_cliente(request), user_agent=request.META.get("HTTP_USER_AGENT", ""),
            permiso_id=permiso_id,
        )
        # El permiso ya no sirve: otra respuesta necesita un OTP nuevo.
        # `confirmacion`: {"canal", "enviada"} si salió la confirmación por correo, o null si no tiene correo.
        # `respuesta`: lo que quedó vigente, para mostrarlo sin volver a verificar
        invitado.refresh_from_db()
        return Response({"success": True, "otp_vigente": False, "confirmacion": confirmacion,
                         "respuesta": invitacion_service.respuesta_publica(invitado)},
                        status=status.HTTP_201_CREATED)
