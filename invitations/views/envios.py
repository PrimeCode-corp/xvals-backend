"""Vistas de envíos a los participantes: invitación por correo (individual y masiva) y a mano, pedir y avisar datos, historial de envíos y chat directo por WhatsApp."""
from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.response import Response

from api.models import (
    EstadoInvitado, EstadoEnvio, MensajeChat, RemitenteMensaje, TipoLote,
)
from invitations.serializers import EnvioSerializer, InvitadoSerializer, MensajeChatSerializer
from invitations.services import eventos_service, invitacion_manual_service, lotes_service, respuestas_service
from invitations.services.anonimizacion_service import exigir_con_datos
from invitations.services.invitacion_manual_service import NoInvitableError
from invitations.services.mailtrap_service import enviar_invitacion_correo
from invitations.services.salida import CanalNoDisponible
from invitations.services.utilidades_lote import LoteError
from invitations.services.waba_service import enviar_mensaje_texto_directo
from invitations.views.base import VistaDeEvento
from security.permissions import SIN_PERMISO, Area, Nivel, nivel


def _bloqueo_de_envio(invitado):
    """409 si no se le puede invitar (`invitacion_manual_service.exigir_invitable`); sin `Envio`. None si se puede."""
    try:
        invitacion_manual_service.exigir_invitable(invitado)
    except NoInvitableError as e:
        return Response(e.data, status=status.HTTP_409_CONFLICT)
    return None


class EnvioWhatsappRetiradoView(VistaDeEvento):
    """Invitar por la API de WhatsApp, a uno o en lote: retirado (pedido del dueño). 410 a quien podía hacerlo."""
    area = Area.ENVIOS

    def post(self, request, pk=None):
        self.invitado(pk=pk) if pk else self.evento  # 404 si no es suyo, como en las demás
        return Response({"motivo": "canal_retirado", "error": "Las invitaciones ya no se envían por WhatsApp desde el "
                         "sistema: envíalas por correo o a mano desde tu WhatsApp."}, status=status.HTTP_410_GONE)


class InvitacionManualView(VistaDeEvento):
    """
    `/api/invitados/<id>/invitacion-manual/`. `GET`: el mensaje y el enlace para abrir WhatsApp; no registra nada.
    `POST`: marca que se invitó a mano; 200 con el invitado. 409 `invitado_anonimizado|cancelado|datos_incompletos|sin_telefono`.
    """
    area = Area.INVITACION_MANUAL

    def get(self, request, pk):
        return Response(invitacion_manual_service.mensaje(self.invitado(pk=pk)))

    def post(self, request, pk):
        invitado = self.invitado(pk=pk)
        es_usuario = isinstance(request.auth, dict) and request.auth.get("type") == "access"
        invitacion_manual_service.registrar(invitado, request.user if es_usuario else None)
        return Response(InvitadoSerializer(invitado).data)

    def handle_exception(self, exc):
        if isinstance(exc, NoInvitableError):
            return Response(exc.data, status=status.HTTP_409_CONFLICT)
        return super().handle_exception(exc)


class EnviarInvitacionCorreoView(VistaDeEvento):
    """
    Envía la invitación a un participante específico por correo (Mailtrap). 409 `sin_correo` si no tiene.
    """
    area = Area.ENVIOS
    def post(self, request, pk):
        invitado = self.invitado(pk=pk)
        bloqueo = _bloqueo_de_envio(invitado)
        if bloqueo:
            return bloqueo
        if not (invitado.correo or "").strip():
            return Response({"motivo": "sin_correo", "error": "El invitado no tiene correo registrado."},
                            status=status.HTTP_409_CONFLICT)
        resultado = enviar_invitacion_correo(invitado=invitado)
        http_status = status.HTTP_200_OK if resultado.get("success") else status.HTTP_400_BAD_REQUEST
        return Response(resultado, status=http_status)


class VistaDeLote(VistaDeEvento):
    """Envíos a varios, por tandas (`lotes_service`). Todas responden la tanda enviada."""
    area = Area.ENVIOS
    tipo = None

    def post(self, request):
        return Response(lotes_service.iniciar(self.evento, self.tipo, request.data))

    def handle_exception(self, exc):
        if isinstance(exc, LoteError):
            return Response(exc.data, status=exc.status)
        if isinstance(exc, CanalNoDisponible):
            return Response(exc.data, status=status.HTTP_400_BAD_REQUEST)
        return super().handle_exception(exc)


class EnviarMasivoCorreoView(VistaDeLote):
    """
    `POST /api/invitados/enviar-masivo-correo/` {invitado_ids? | destinatarios?, omitir_enviados?, clave?}: la invitación
    por correo (`envio_masivo_service`).
    """
    tipo = TipoLote.INVITACION


class PedirDatosFaltantesView(VistaDeLote):
    """
    `POST /api/invitados/pedir-datos/` {invitado_ids?, omitir_enviados?, clave?}: envía por correo a los participantes con
    datos faltantes el enlace para completarlos (`pedir_datos_service`).
    """
    tipo = TipoLote.PEDIR_DATOS


class AvisarDatosView(VistaDeLote):
    """`POST /api/invitados/avisar-datos/` {invitado_ids, omitir_enviados?, clave?}: sus datos actuales (`avisos_service`)."""
    tipo = TipoLote.AVISAR_DATOS


class LoteListView(VistaDeLote):
    """`GET /api/envios/lotes/`: los envíos por tandas del evento que quedaron a medias. 403 a quien no puede enviar."""
    http_method_names = ["get", "head", "options"]

    def get(self, request):
        if nivel(self.rol, self.area) < Nivel.ESCRIBIR:
            raise eventos_service.EventoError(status.HTTP_403_FORBIDDEN, SIN_PERMISO)
        return Response(lotes_service.abiertos(self.evento))


class ContinuarLoteView(VistaDeLote):
    """`POST /api/envios/lotes/<id>/continuar/`: la siguiente tanda. Si ya terminó, 200 sin enviar nada."""

    def post(self, request, pk):
        return Response(lotes_service.enviar_tanda(get_object_or_404(self.lotes(), pk=pk)))


class EnvioListView(VistaDeEvento):
    """
    Lista el historial de envíos realizados con su estado, wamid y posibles errores de Meta.
    """
    area = Area.ENVIOS
    def get(self, request):
        queryset = self.envios().select_related('invitado').order_by('-creado_en')[:100]
        serializer = EnvioSerializer(queryset, many=True)
        return Response(serializer.data)


class ChatDesactivado(APIException):
    status_code = status.HTTP_409_CONFLICT


class VistaDeChat(VistaDeEvento):
    """
    Con `CHAT_ACTIVO` apagado: 409 `chat_desactivado` a quien podría usarlo. Escribir a un anonimizado o en su nombre:
    409 `invitado_anonimizado`.
    """
    area = Area.CHAT

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not settings.CHAT_ACTIVO:
            raise ChatDesactivado({"error": "El chat por WhatsApp está desactivado.", "motivo": "chat_desactivado"})


class InvitadoMensajesView(VistaDeChat):
    """
    Gestiona el historial de chat y envío de mensajes individuales de WhatsApp a un participante.
    """
    def get(self, request, pk):
        invitado = self.invitado(pk=pk)
        mensajes = invitado.mensajes_chat.all().order_by('creado_en')
        serializer = MensajeChatSerializer(mensajes, many=True)
        return Response(serializer.data)

    def post(self, request, pk):
        invitado = self.invitado(pk=pk)
        exigir_con_datos(invitado)
        texto = request.data.get('texto', '').strip()
        if not texto:
            return Response({"error": "El mensaje no puede estar vacío."}, status=status.HTTP_400_BAD_REQUEST)

        resultado = enviar_mensaje_texto_directo(invitado, texto)
        http_code = status.HTTP_201_CREATED if resultado.get("success") else status.HTTP_400_BAD_REQUEST
        return Response(resultado, status=http_code)


class SimularRespuestaInvitadoView(VistaDeChat):
    """
    Permite simular la recepción de un mensaje de WhatsApp enviado por el invitado para probar la conversación.
    """
    @transaction.atomic
    def post(self, request, pk):
        # Bloqueado antes de leerlo: si alguien lo elimina a la vez, no vuelve a la lista
        invitado = get_object_or_404(self.invitados().select_for_update(), pk=pk)
        exigir_con_datos(invitado)
        texto = request.data.get('texto', '').strip()
        if not texto:
            texto = "¡Hola! Muchas gracias por la invitación, con gusto asistiré."

        msg = MensajeChat.objects.create(
            invitado=invitado,
            remitente=RemitenteMensaje.INVITADO,
            texto=texto,
            tipo="texto",
            estado=EstadoEnvio.ENTREGADO
        )

        # Si el mensaje contiene confirmación explícita, actualizar estado
        txt_lower = texto.lower()
        # Solo quien ya tiene su inscripción pasa a confirmado ("marcar como confirmado" la exige)
        if (invitado.estado != EstadoInvitado.CANCELADO and respuestas_service.inscripcion_registrada(invitado)
                and any(w in txt_lower for w in ["confirmo", "asistire", "asistiré", "si voy", "sí voy"])):
            invitado.estado = EstadoInvitado.CONFIRMADO
            if invitado.pases_confirmados == 0:
                invitado.pases_confirmados = invitado.pases_totales
            invitado.save(update_fields=["estado", "pases_confirmados", "actualizado_en"])

        return Response(MensajeChatSerializer(msg).data, status=status.HTTP_201_CREATED)
