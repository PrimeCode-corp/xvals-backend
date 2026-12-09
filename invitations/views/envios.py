"""Vistas de envíos a los participantes: invitación por WhatsApp y correo (individual y masiva), pedir datos
faltantes, historial de envíos y chat directo por WhatsApp."""
from django.shortcuts import get_object_or_404

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from api.models import (
    Invitado, Envio, EstadoInvitado, EstadoEnvio, MensajeChat, RemitenteMensaje, Canal, ConfiguracionPanel,
)
from invitations.serializers import EnvioSerializer, MensajeChatSerializer
from invitations.services import invitacion_service, pedir_datos_service, respuestas_service
from invitations.services.envio_masivo_service import EnvioMasivoError, invitados_para_envio_masivo
from invitations.services.mailtrap_service import enviar_invitacion_correo
from invitations.services.waba_service import enviar_invitacion_waba, enviar_mensaje_texto_directo


def _bloqueo_de_envio(invitado):
    """
    409 si la invitación está cancelada o anulada, o bloqueada por datos incompletos (aviso "Faltan datos"): no se le envían
    invitaciones hasta que los complete (sí "Pedir datos faltantes"). Sin `Envio`. None si se puede enviar.
    """
    if not invitado.activa or invitado.estado == EstadoInvitado.CANCELADO:
        return Response({"motivo": "cancelado", "error": "La invitación está cancelada: reactívala para enviarla."},
                        status=status.HTTP_409_CONFLICT)
    faltantes = ConfiguracionPanel.actual().datos_faltantes_panel(invitado)
    if not faltantes:
        return None
    return Response(invitacion_service.error_bloqueo(faltantes), status=status.HTTP_409_CONFLICT)


class EnviarInvitacionWABAView(APIView):
    """
    Envía la invitación a un participante específico por WhatsApp Business Cloud API.
    """
    def post(self, request, pk):
        invitado = get_object_or_404(Invitado, pk=pk)
        use_text_fallback = request.data.get('use_text_fallback', False)
        bloqueo = _bloqueo_de_envio(invitado)
        if bloqueo:
            return bloqueo

        resultado = enviar_invitacion_waba(
            invitado=invitado,
            use_text_fallback=use_text_fallback
        )

        http_status = status.HTTP_200_OK if resultado.get("success") else status.HTTP_400_BAD_REQUEST
        return Response(resultado, status=http_status)


class EnviarMasivoWABAView(APIView):
    """
    Envía invitaciones por WhatsApp en lote. Destinatarios: `invitado_ids`, o los filtros
    `destinatarios` (todos|pendientes) y `omitir_enviados` (ver envio_masivo_service).
    """
    def post(self, request):
        use_text_fallback = request.data.get('use_text_fallback', False)
        try:
            invitados, filtros = invitados_para_envio_masivo(Canal.WHATSAPP, request.data)
        except EnvioMasivoError as e:
            return Response(e.data, status=status.HTTP_400_BAD_REQUEST)

        resultados = []
        enviados_count = 0
        fallidos_count = 0

        for inv in invitados:
            res = enviar_invitacion_waba(
                invitado=inv,
                use_text_fallback=use_text_fallback
            )
            if res.get("success"):
                enviados_count += 1
            else:
                fallidos_count += 1
            resultados.append({
                "invitado_id": inv.id,
                "nombre": inv.nombre_completo,
                "telefono": inv.telefono,
                "resultado": res
            })

        return Response({
            "total_procesados": len(resultados),
            "enviados_exitosos": enviados_count,
            "fallidos": fallidos_count,
            "omitidos_sin_dato": filtros["omitidos_sin_dato"],  # sin celular: no se intentó
            "omitidos_datos_incompletos": filtros["omitidos_datos_incompletos"],  # invitación bloqueada
            "omitidos_cancelados": filtros["omitidos_cancelados"],
            "filtros": filtros,
            "detalles": resultados
        }, status=status.HTTP_200_OK)


class EnviarInvitacionCorreoView(APIView):
    """
    Envía la invitación a un participante específico por correo (Mailtrap).
    """
    def post(self, request, pk):
        invitado = get_object_or_404(Invitado, pk=pk)
        bloqueo = _bloqueo_de_envio(invitado)
        if bloqueo:
            return bloqueo
        resultado = enviar_invitacion_correo(invitado=invitado)
        http_status = status.HTTP_200_OK if resultado.get("success") else status.HTTP_400_BAD_REQUEST
        return Response(resultado, status=http_status)


class EnviarMasivoCorreoView(APIView):
    """
    Envía invitaciones por correo en lote (solo invitados con correo). Destinatarios: `invitado_ids`,
    o los filtros `destinatarios` (todos|pendientes) y `omitir_enviados` (ver envio_masivo_service).
    """
    def post(self, request):
        try:
            invitados, filtros = invitados_para_envio_masivo(Canal.CORREO, request.data)
        except EnvioMasivoError as e:
            return Response(e.data, status=status.HTTP_400_BAD_REQUEST)

        resultados = []
        enviados_count = 0
        for inv in invitados:
            res = enviar_invitacion_correo(invitado=inv)
            if res.get("success"):
                enviados_count += 1
            resultados.append({
                "invitado_id": inv.id,
                "nombre": inv.nombre_completo,
                "correo": inv.correo,
                "resultado": res,
            })

        return Response({
            "total_procesados": len(resultados),
            "enviados_exitosos": enviados_count,
            "fallidos": len(resultados) - enviados_count,
            "omitidos_sin_dato": filtros["omitidos_sin_dato"],  # sin correo: no se intentó
            "omitidos_datos_incompletos": filtros["omitidos_datos_incompletos"],  # invitación bloqueada
            "omitidos_cancelados": filtros["omitidos_cancelados"],
            "filtros": filtros,
            "detalles": resultados,
        }, status=status.HTTP_200_OK)


class PedirDatosFaltantesView(APIView):
    """
    `POST /api/invitados/pedir-datos/` {invitado_ids?, canal?: auto|correo|whatsapp}: envía a los participantes
    con datos faltantes el enlace para completarlos (ver `pedir_datos_service`).
    """
    def post(self, request):
        try:
            return Response(pedir_datos_service.pedir_datos_faltantes(request.data))
        except pedir_datos_service.PedirDatosError as e:
            return Response(e.data, status=status.HTTP_400_BAD_REQUEST)


class EnvioListView(APIView):
    """
    Lista el historial de envíos realizados con su estado, wamid y posibles errores de Meta.
    """
    lectura_cliente = True  # el rol cliente puede leer (GET)
    def get(self, request):
        queryset = Envio.objects.all().order_by('-creado_en')[:100]
        serializer = EnvioSerializer(queryset, many=True)
        return Response(serializer.data)


class InvitadoMensajesView(APIView):
    """
    Gestiona el historial de chat y envío de mensajes individuales de WhatsApp a un participante.
    """
    def get(self, request, pk):
        invitado = get_object_or_404(Invitado, pk=pk)
        mensajes = invitado.mensajes_chat.all().order_by('creado_en')
        serializer = MensajeChatSerializer(mensajes, many=True)
        return Response(serializer.data)

    def post(self, request, pk):
        invitado = get_object_or_404(Invitado, pk=pk)
        texto = request.data.get('texto', '').strip()
        if not texto:
            return Response({"error": "El mensaje no puede estar vacío."}, status=status.HTTP_400_BAD_REQUEST)

        resultado = enviar_mensaje_texto_directo(invitado, texto)
        http_code = status.HTTP_201_CREATED if resultado.get("success") else status.HTTP_400_BAD_REQUEST
        return Response(resultado, status=http_code)


class SimularRespuestaInvitadoView(APIView):
    """
    Permite simular la recepción de un mensaje de WhatsApp enviado por el invitado para probar la conversación.
    """
    def post(self, request, pk):
        invitado = get_object_or_404(Invitado, pk=pk)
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
            invitado.save()

        return Response(MensajeChatSerializer(msg).data, status=status.HTTP_201_CREATED)
