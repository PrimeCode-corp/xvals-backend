"""Vistas de mensajería: credenciales y pruebas de WABA y Mailtrap (solo superadmin) y webhook de Meta."""
import logging

from django.conf import settings
from django.http import HttpResponse
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from api.models import ConfiguracionCorreo, ConfiguracionWABA, WebhookWhatsapp
from common.red import _ip_cliente
from messaging.serializers import ConfiguracionCorreoSerializer, ConfiguracionWABASerializer
from messaging.services import webhook_service
from messaging.services.correo_transporte import enviar_correo_prueba, estado_configuracion_mailtrap
from messaging.services.whatsapp_transporte import test_waba_credentials

logger = logging.getLogger(__name__)


class ConfiguracionWABAView(APIView):
    """
    Obtener o actualizar las credenciales oficiales de Meta WABA (WABA ID, Phone Number ID, Token, Plantilla).
    """
    solo_superadmin = True  # credenciales: solo superadmin (nunca administrador, cliente ni ClienteApi)
    def get(self, request):
        config, _ = ConfiguracionWABA.objects.get_or_create(id=1)
        serializer = ConfiguracionWABASerializer(config)
        return Response(serializer.data)

    def post(self, request):
        config, _ = ConfiguracionWABA.objects.get_or_create(id=1)
        serializer = ConfiguracionWABASerializer(config, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response({
                "message": "Credenciales y configuración de WABA guardadas exitosamente.",
                "config": serializer.data
            }, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ConfiguracionCorreoView(APIView):
    """
    Credenciales de Mailtrap gestionadas desde el panel (prioridad sobre el .env).
    GET devuelve la configuración (token enmascarado) y el estado efectivo.
    POST guarda; DELETE borra la configuración del panel y vuelve a usar el .env.
    """
    solo_superadmin = True  # credenciales: solo superadmin (nunca administrador, cliente ni ClienteApi)
    def _respuesta(self, config, mensaje=None, http_status=status.HTTP_200_OK):
        data = {
            "config": ConfiguracionCorreoSerializer(config).data if config else None,
            "estado": estado_configuracion_mailtrap(),
        }
        if mensaje:
            data["message"] = mensaje
        return Response(data, status=http_status)

    def get(self, request):
        return self._respuesta(ConfiguracionCorreo.objects.filter(pk=1).first())

    def post(self, request):
        config = ConfiguracionCorreo.objects.filter(pk=1).first()
        serializer = ConfiguracionCorreoSerializer(config, data=request.data, partial=bool(config))
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        if config:
            config = serializer.save()
        else:
            config = serializer.save(pk=1)
        return self._respuesta(config, "Credenciales de Mailtrap guardadas.")

    def delete(self, request):
        ConfiguracionCorreo.objects.filter(pk=1).delete()
        return self._respuesta(None, "Configuración del panel eliminada. Se usarán las variables del .env.")


class CorreoTestView(APIView):
    """Envía un correo de prueba con las credenciales actuales de Mailtrap."""
    solo_superadmin = True  # credenciales: solo superadmin (nunca administrador, cliente ni ClienteApi)
    def post(self, request):
        resultado = enviar_correo_prueba(request.data.get('destino', ''))
        resultado["estado"] = estado_configuracion_mailtrap()
        http_status = status.HTTP_200_OK if resultado.get("success") else status.HTTP_400_BAD_REQUEST
        return Response(resultado, status=http_status)


class WABATestConnectionView(APIView):
    """
    Prueba en vivo de las credenciales de Meta Graph API.
    """
    solo_superadmin = True  # credenciales: solo superadmin (nunca administrador, cliente ni ClienteApi)
    def post(self, request):
        phone_number_id = request.data.get('phone_number_id')
        access_token = request.data.get('access_token')

        # Si no se envían en el cuerpo, usar las guardadas en la BD
        if not phone_number_id or not access_token:
            config = ConfiguracionWABA.objects.first()
            if config:
                phone_number_id = phone_number_id or config.phone_number_id
                access_token = access_token or config.access_token

        resultado = test_waba_credentials(phone_number_id, access_token)

        # Actualizar estado de verificación en BD
        config, _ = ConfiguracionWABA.objects.get_or_create(id=1)
        config.verificado = resultado.get("success", False)
        config.ultimo_mensaje_prueba = resultado.get("message") or resultado.get("error")
        config.save()

        return Response(resultado, status=status.HTTP_200_OK if resultado["success"] else status.HTTP_400_BAD_REQUEST)


class MetaWebhookView(APIView):
    """
    Endpoint oficial de Webhook de Meta para verificar y recibir actualizaciones de WhatsApp.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    @staticmethod
    def _desactivado():
        # Apagado = cerrado: 404 antes de leer o validar nada (no es un fallo, no se registra)
        return Response({"error": "Webhook desactivado.", "motivo": "webhook_desactivado"},
                        status=status.HTTP_404_NOT_FOUND)

    def get(self, request):
        if not settings.META_WEBHOOK_ACTIVO:
            return self._desactivado()
        mode = request.query_params.get('hub.mode')
        token = request.query_params.get('hub.verify_token')
        challenge = request.query_params.get('hub.challenge')

        if webhook_service.token_suscripcion_valido(mode, token, settings.META_WEBHOOK_VERIFY_TOKEN):
            return HttpResponse(challenge, content_type="text/plain", status=200)
        logger.warning("Webhook WhatsApp: verificación de suscripción rechazada (ip=%s)", _ip_cliente(request))
        return Response({"error": "Verificación fallida."}, status=status.HTTP_403_FORBIDDEN)

    def post(self, request):
        if not settings.META_WEBHOOK_ACTIVO:
            return self._desactivado()
        # El cuerpo crudo se lee antes de request.data: la firma se calcula sobre los bytes tal como llegaron
        cuerpo = request.body
        secreto = settings.META_APP_SECRET
        if not secreto and not settings.DEBUG:
            logger.error("Webhook WhatsApp: META_APP_SECRET vacío con DEBUG=False; evento rechazado (ip=%s)",
                         _ip_cliente(request))
            return Response({"error": "Firma inválida."}, status=status.HTTP_403_FORBIDDEN)
        if not webhook_service.firma_valida(
            cuerpo, request.headers.get('X-Hub-Signature-256', ''), secreto, permitir_sin_secreto=settings.DEBUG,
        ):
            logger.warning("Webhook WhatsApp: firma ausente o incorrecta (ip=%s)", _ip_cliente(request))
            return Response({"error": "Firma inválida."}, status=status.HTTP_403_FORBIDDEN)

        WebhookWhatsapp.objects.create(payload=request.data)
        return Response({"status": "EVENT_RECEIVED"}, status=status.HTTP_200_OK)
