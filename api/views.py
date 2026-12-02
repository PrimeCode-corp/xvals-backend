from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
import math

from rest_framework.decorators import api_view
from rest_framework.exceptions import APIException
from rest_framework.permissions import AllowAny
from api.permissions import PermisoCliente, PermisoPanel, PermisoUsuario
from api.authentication import BearerOpcionalAuthentication
from api.throttling import ThrottlePorIp, ip_de_meta
from django.db.models import Value
from django.db.models.functions import Concat
from django.shortcuts import get_object_or_404
from django.db import connection
from django.conf import settings
from django.db.models import Q, Exists, OuterRef
from datetime import datetime

from api.models import Rol, rol_usuario
from api.models import (
    ConfiguracionWABA, Evento, Invitado, Envio, EstadoInvitado, EstadoEnvio,
    MensajeChat, RemitenteMensaje, WebhookWhatsapp, Canal, ConfiguracionPanel,
)
from api.serializers import (
    ConfiguracionWABASerializer, InvitadoSerializer, EnvioSerializer,
    EventoSerializer, MensajeChatSerializer, ConfirmacionInvitadoSerializer, PaseSerializer,
    ConfiguracionPanelSerializer, RespuestaHistorialSerializer,
)
from api.services.confirmacion_service import registrar_respuesta_invitado
from api.services import (
    invitacion_service, auth_service, exportacion_service, importacion_service, pedir_datos_service,
    respuestas_service, login_service, cuenta_service, usuarios_service, webhook_service, diagnostico_service,
)
import logging

logger = logging.getLogger(__name__)
from django.http import HttpResponse
from django.utils import timezone
from api.services.invitacion_service import InvitacionError
from api.serializers import (
    SolicitudOtpSerializer, VerificacionOtpSerializer, RespuestaInvitacionSerializer, DatosFaltantesSerializer,
)
from api.services.mailtrap_service import (
    enviar_invitacion_correo, estado_configuracion_mailtrap, enviar_correo_prueba
)
from api.models import ConfiguracionCorreo
from api.serializers import ConfiguracionCorreoSerializer
from api.services.envio_masivo_service import EnvioMasivoError, invitados_para_envio_masivo
from api.services.waba_service import (
    test_waba_credentials, enviar_invitacion_waba, enviar_mensaje_texto_directo
)


class DiagnosticoRedView(APIView):
    """`GET /api/diagnostico/red/` (solo superadmin, solo lectura): cabeceras de proxy, IP resuelta y caché."""
    solo_superadmin = True

    def get(self, request):
        meta = request.META
        return Response(diagnostico_service.diagnostico_red({
            "remote_addr": meta.get("REMOTE_ADDR", ""),
            "x_forwarded_for": meta.get("HTTP_X_FORWARDED_FOR", ""),
            "x_real_ip": meta.get("HTTP_X_REAL_IP", ""),
            "cf_connecting_ip": meta.get("HTTP_CF_CONNECTING_IP", ""),
            "cf_ray": meta.get("HTTP_CF_RAY", ""),
            "x_railway_edge": meta.get("HTTP_X_RAILWAY_EDGE", ""),
        }))


class SaludView(APIView):
    """`GET /api/salud/`: público y sin datos, para el healthcheck de Railway."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            connection.ensure_connection()
        except Exception:
            return Response({"ok": False}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({"ok": True})


@api_view(['GET'])
def api_status(request):
    """
    Endpoint de estado del sistema, base de datos y configuración WABA.
    """
    db_connected = False
    db_error = None
    try:
        connection.ensure_connection()
        db_connected = True
    except Exception as e:
        db_error = str(e)

    db_engine = settings.DATABASES['default']['ENGINE'].split('.')[-1]
    db_name = settings.DATABASES['default']['NAME']

    config_waba = ConfiguracionWABA.objects.first()
    waba_configured = bool(config_waba and config_waba.phone_number_id and config_waba.access_token)

    datos = {
        "status": "online",
        "project": "b-XVals (Django Backend)",
        "message": "REST API XVals operando con normalidad",
        "timestamp": datetime.now().isoformat(),
        "database": {
            "engine": db_engine,
            "name": str(db_name),
            "connected": db_connected,
            "status_message": "Base de datos conectada correctamente" if db_connected else f"No se pudo conectar: {db_error}"
        },
        "waba": {
            "configured": waba_configured,
            "verified": config_waba.verificado if config_waba else False,
            "phone_number_id": config_waba.phone_number_id if config_waba else "",
            "template_name": config_waba.template_name if config_waba else ""
        },
        "correo": estado_configuracion_mailtrap(),
        "stats": {
            "total_invitados": Invitado.objects.count(),
            "envios_realizados": Envio.objects.filter(estado=EstadoEnvio.ENVIADO).count(),
            "envios_fallidos": Envio.objects.filter(estado=EstadoEnvio.FALLIDO).count(),
        }
    }
    if isinstance(request.auth, dict) and request.auth.get("type") == "access" and \
            rol_usuario(request.user) == Rol.CLIENTE:
        datos = _status_para_cliente(datos)
    return Response(datos)


def _status_para_cliente(datos: dict) -> dict:
    """
    El rol cliente (solo lectura) recibe las mismas claves, sin identificadores de la infraestructura ni de las
    integraciones (null o []): solo el estado general y las estadísticas del dashboard.
    """
    return {
        **datos,
        "database": {
            "engine": None, "name": None, "connected": datos["database"]["connected"],
            "status_message": "Base de datos conectada correctamente" if datos["database"]["connected"]
            else "No se pudo conectar a la base de datos",
        },
        "waba": {"configured": datos["waba"]["configured"], "verified": datos["waba"]["verified"],
                 "phone_number_id": None, "template_name": None},
        "correo": {"configured": datos["correo"]["configured"], "verified": datos["correo"]["verified"],
                   "sandbox": None, "sender_email": None, "source": None, "missing": []},
    }


api_status.cls.lectura_cliente = True  # resumen del dashboard: el rol cliente puede leerlo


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


def _es_verdadero(valor) -> bool:
    return str(valor or '').strip().lower() in ('1', 'true', 't', 'si', 'sí', 'on')


def _filtrar_invitados(queryset, search: str, config: ConfiguracionPanel = None, incompletos: bool = False):
    """
    Búsqueda por nombre, celular, correo y DNI; nunca por un campo inactivo (revelaría quién lo tiene).
    `incompletos`: solo los que tienen vacío algún campo obligatorio hoy (`datos_faltantes`).
    """
    config = config or ConfiguracionPanel.actual()
    if incompletos:
        queryset = queryset.filter(config.filtro_incompletos())
    if search:
        partes = ['nombres']
        for apellido in ('ap_paterno', 'ap_materno'):
            if config.activo(apellido):
                partes += [Value(' '), apellido]
        filtro = Q(nombre_busqueda__icontains=search)
        for campo, columna in (('telefono', 'telefono'), ('correo', 'correo'), ('dni', 'documento')):
            if config.activo(campo):
                filtro |= Q(**{f'{columna}__icontains': search})
        queryset = queryset.annotate(nombre_busqueda=Concat(*partes)).filter(filtro)
    return queryset


class ConfiguracionPanelView(APIView):
    """
    `GET/PATCH /api/configuracion/`: campos del participante (DNI, apellido materno, correo, celular), cada uno
    `<campo>_activo` y `<campo>_obligatorio`. Correo o celular: al menos uno activo y obligatorio (si no, 400
    `{contacto}`). Desactivar un campo no borra lo guardado: deja de pedirse y mostrarse hasta reactivarlo.
    """
    lectura_cliente = True  # el rol cliente puede leer (GET)
    @staticmethod
    def _respuesta(config):
        # `faltantes`: participantes registrados sin un dato que hoy es obligatorio ({campo: n, total})
        return Response({**ConfiguracionPanelSerializer(config).data, "faltantes": config.conteo_faltantes()})

    def get(self, request):
        return self._respuesta(ConfiguracionPanel.actual())

    def patch(self, request):
        serializer = ConfiguracionPanelSerializer(ConfiguracionPanel.actual(), data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        return self._respuesta(serializer.save())

    post = patch  # el panel guarda las demás configuraciones con POST


class ExportarInvitadosExcelView(APIView):
    """
    `GET /api/invitados/exportar/[?search=&incompletos=1]`: participantes en .xlsx (mismos filtros que la lista).
    Con `incompletos=1` sirve para llenar los datos faltantes y subirlo con `modo=completar`.
    """

    def get(self, request):
        search = request.query_params.get('search', '').strip()
        config = ConfiguracionPanel.actual()
        queryset = _filtrar_invitados(
            Invitado.objects.order_by('ap_paterno', 'ap_materno', 'nombres'), search, config,
            incompletos=_es_verdadero(request.query_params.get('incompletos')))
        columnas = [exportacion_service.COLUMNAS[importacion_service.CAMPOS.index(c)]
                    for c in importacion_service.campos_activos(config)]
        contenido = exportacion_service.excel_invitados(queryset, columnas)
        nombre = f"participantes_{timezone.localdate():%Y-%m-%d}.xlsx"
        respuesta = HttpResponse(contenido, content_type=exportacion_service.CONTENT_TYPE)
        respuesta['Content-Disposition'] = f'attachment; filename="{nombre}"'
        respuesta['Access-Control-Expose-Headers'] = 'Content-Disposition'
        return respuesta


class ImportarInvitadosExcelView(APIView):
    """
    `POST /api/invitados/importar/`: registra participantes desde el Excel de la exportación
    (multipart, campo `archivo`) o, para reintentar las filas corregidas en el panel, desde JSON
    `{"filas": [{fila, dni, nombres, ap_paterno, ap_materno, correo, telefono}]}`.
    `modo=completar` (campo del multipart o del JSON): solo completa. A los participantes que ya existen les
    llena los datos vacíos con los del archivo (nunca sobrescribe); las filas que no son de nadie se omiten.
    Responde 200 con el resumen (`importados`, `completados`, `omitidos`, `errores` por fila) aunque haya
    filas con error.
    """

    def post(self, request):
        try:
            config = ConfiguracionPanel.actual()
            completar = str(request.data.get('modo') or '').strip().lower() == 'completar'
            archivo = request.FILES.get('archivo')
            if archivo:
                filas = importacion_service.leer_excel(archivo.read(), config, completar=completar)
            else:
                filas = request.data.get('filas')
                if not isinstance(filas, list) or not filas or not all(isinstance(f, dict) for f in filas):
                    return Response({"error": "Sube el Excel en el campo `archivo` o envía `filas`."},
                                    status=status.HTTP_400_BAD_REQUEST)
            return Response(importacion_service.importar_filas(filas, config, completar=completar))
        except importacion_service.ImportacionError as e:
            return Response({"error": e.mensaje}, status=status.HTTP_400_BAD_REQUEST)


class InvitadoListCreateView(APIView):
    """
    Lista y registra participantes (invitados) para la fiesta de quince años.
    """
    lectura_cliente = True  # el rol cliente puede leer (GET)
    def get(self, request):
        search = request.query_params.get('search', '').strip()
        config = ConfiguracionPanel.actual()
        queryset = _filtrar_invitados(
            Invitado.objects.select_related('tutor').prefetch_related('pases', 'respuestas').order_by('-creado_en'),
            search, config, incompletos=_es_verdadero(request.query_params.get('incompletos')))
        serializer = InvitadoSerializer(queryset, many=True, context={"config": config})
        return Response(serializer.data)

    def post(self, request):
        serializer = InvitadoSerializer(data=request.data)
        if serializer.is_valid():
            invitado = serializer.save(evento=importacion_service.evento_por_defecto())

            return Response(InvitadoSerializer(invitado).data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class InvitadoDetailView(APIView):
    """
    Consulta, actualiza o elimina un participante específico.
    """
    lectura_cliente = True  # el rol cliente puede leer (GET)
    def get(self, request, pk):
        invitado = get_object_or_404(Invitado, pk=pk)
        return Response(InvitadoSerializer(invitado).data)

    def patch(self, request, pk):
        invitado = get_object_or_404(Invitado, pk=pk)
        serializer = InvitadoSerializer(invitado, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk):
        # Borrado lógico (`registro_activo=False`): deja de listarse, pero se conserva su historial
        invitado = get_object_or_404(Invitado, pk=pk)
        invitado.eliminar()
        return Response({"message": "Participante eliminado exitosamente."}, status=status.HTTP_204_NO_CONTENT)


class RespuestasInvitadoView(APIView):
    """
    `GET /api/invitados/<id>/respuestas/`: historial completo de respuestas, de la más reciente a la más antigua,
    cada una con `vigente: bool` (`respuestas_service`).
    """
    lectura_cliente = True  # el rol cliente puede leer (GET)
    def get(self, request, pk):
        invitado = get_object_or_404(Invitado, pk=pk)
        return Response(RespuestaHistorialSerializer(
            respuestas_service.historial(invitado), many=True,
            context={"vigente_id": invitado.respuesta_vigente_id}).data)


class AccionRespuestaView(APIView):
    """
    Acciones del panel sobre la respuesta vigente (`respuestas_service`). 200 con el invitado (como el detalle);
    409 `{motivo, error}` con `motivo` en `sin_respuesta|sin_anterior|ya_vigente|cancelado|ingreso_registrado`.
    """
    def ejecutar(self, pk, accion, *args):
        invitado = get_object_or_404(Invitado, pk=pk)
        try:
            invitado = accion(invitado, *args)
        except respuestas_service.RespuestasError as e:
            return Response(e.data, status=e.status)
        return Response(InvitadoSerializer(invitado).data)


class LimpiarRespuestaView(AccionRespuestaView):
    """`POST /api/invitados/<id>/limpiar-respuesta/`: sin respuesta vigente → pendiente (nada se borra)."""
    def post(self, request, pk):
        return self.ejecutar(pk, respuestas_service.limpiar)


class RevertirRespuestaView(AccionRespuestaView):
    """
    `POST /api/invitados/<id>/revertir-respuesta/`: vigente = la anterior a la actual (por fecha); sin vigente,
    la más reciente.
    """
    def post(self, request, pk):
        return self.ejecutar(pk, respuestas_service.revertir)


class RestaurarRespuestaView(AccionRespuestaView):
    """`POST /api/invitados/<id>/respuestas/<rid>/restaurar/`: vigente = esa respuesta del historial (404 si no es suya)."""
    def post(self, request, pk, rid):
        return self.ejecutar(pk, respuestas_service.restaurar, rid)


class EliminarInvitadosView(APIView):
    """`POST /api/invitados/eliminar/ {"ids": [..]}`: borrado lógico de varios participantes."""

    def post(self, request):
        ids = request.data.get('ids')
        if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            return Response({"error": "Envía `ids` con la lista de participantes a eliminar."},
                            status=status.HTTP_400_BAD_REQUEST)
        eliminados = Invitado.objects.eliminar(ids)
        return Response({"eliminados": eliminados, "message": f"{eliminados} participante(s) eliminado(s)."})


class InvitadoByTokenView(APIView):
    """
    Vista previa / respuesta de un invitado por token **desde el panel** (requiere sesión
    cuando PANEL_REQUIERE_AUTH está activo). Ya no es pública: devuelve datos sensibles y
    salta la verificación OTP. La invitación pública usa `/api/invitacion/<token>/`.
    """
    lectura_cliente = True  # el rol cliente puede leer (GET)
    def get(self, request, token):
        invitado = get_object_or_404(Invitado, token=token)
        evento = invitado.evento
        config = ConfiguracionPanel.actual()
        solicitar_dni = config.activo("dni")
        return Response({
            "id": invitado.id,
            "nombre_completo": config.nombre_visible(invitado),
            "telefono": invitado.telefono,
            # Campos activos en el panel (el formulario oculta los demás)
            "configuracion": ConfiguracionPanelSerializer(config).data,
            "pases_asignados": invitado.pases_asignados,  # pases extra
            "pases_totales": invitado.pases_totales,
            "pases_confirmados": invitado.pases_confirmados,
            "estado": invitado.estado,
            "token": invitado.token,
            "respondido_en": invitado.respondido_en,
            "mensaje_para_quinceanera": invitado.mensaje_para_quinceanera if config.respuesta_activo("mensaje") else None,
            "solicitar_dni": solicitar_dni,  # el formulario oculta el DNI (titular y acompañantes) si es False
            "dni": invitado.dni if solicitar_dni else None,
            "fecha_nacimiento": invitado.fecha_nacimiento,
            "edad": invitado.edad,
            "restricciones_alimentarias": (invitado.restricciones_alimentarias
                                           if config.respuesta_activo("alergias") else None),
            "consentimiento": bool(invitado.tutor_o_none and invitado.tutor_o_none.consentimiento),
            "acompanantes": PaseSerializer(invitado.pases.filter(es_titular=False), many=True,
                                           context={"config": config}).data,
            "evento": {
                "nombre_quinceanera": evento.nombre_quinceanera if evento else "Amanda Claribel",
                "fecha": evento.fecha if evento else None,
                "hora": str(evento.hora) if evento and evento.hora else None,
                "lugar_nombre": evento.lugar_nombre if evento else "Local Principal",
                "lugar_direccion": evento.lugar_direccion if evento else "",
                "lugar_maps_url": evento.lugar_maps_url if evento else "",
                "codigo_vestimenta": evento.codigo_vestimenta if evento else "Elegante",
            }
        })

    def post(self, request, token):
        invitado = get_object_or_404(Invitado, token=token)
        serializer = ConfirmacionInvitadoSerializer(data=request.data, context={"invitado": invitado})
        if not serializer.is_valid():
            return Response({
                "error": "Revisa los datos del formulario.",
                "errores": serializer.errors,
            }, status=status.HTTP_400_BAD_REQUEST)

        invitado = registrar_respuesta_invitado(invitado, serializer.validated_data)

        return Response({
            "success": True,
            "message": f"¡Gracias! Tu respuesta ha sido registrada como {invitado.estado.upper()}.",
            "estado": invitado.estado,
            "pases_confirmados": invitado.pases_confirmados,
            "respondido_en": invitado.respondido_en
        })


def _bloqueo_de_envio(invitado):
    """
    409 si la invitación está bloqueada por datos incompletos (aviso "Faltan datos"): no se le envían
    invitaciones hasta que los complete (sí "Pedir datos faltantes"). Sin `Envio`. None si se puede enviar.
    """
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



class ChatAssistantView(APIView):
    """
    Mini asistente interactivo de chat para consultar el estado del evento, participantes y WABA.
    """
    def post(self, request):
        user_message = request.data.get('message', '').strip()
        if not user_message:
            return Response({
                "reply": "¡Hola! Por favor escribe una consulta o selecciona una de las preguntas sugeridas.",
                "suggestions": ["¿Cuántos invitados van?", "Estado de Meta WABA", "Simular mensaje de WhatsApp", "¿Cómo funciona el envío?"]
            }, status=status.HTTP_200_OK)

        msg_lower = user_message.lower()

        # Datos en tiempo real
        total_inv = Invitado.objects.count()
        total_pases = sum(i.pases_totales for i in Invitado.objects.all())
        confirmados = Invitado.objects.filter(estado=EstadoInvitado.CONFIRMADO).count()
        pases_confirmados = sum(i.pases_confirmados for i in Invitado.objects.all())
        pendientes = Invitado.objects.filter(estado=EstadoInvitado.PENDIENTE).count()
        envios_ok = Envio.objects.filter(estado=EstadoEnvio.ENVIADO).count()
        envios_err = Envio.objects.filter(estado=EstadoEnvio.FALLIDO).count()

        config = ConfiguracionWABA.objects.first()
        waba_ok = bool(config and config.phone_number_id and config.access_token and config.verificado)

        evento = Evento.objects.first()
        evento_nombre = evento.nombre_quinceanera if evento else "Amanda"

        suggestions = [
            "¿Cuántos invitados van?",
            "Estado de WhatsApp Meta",
            "¿Cómo se envía una invitación?",
            "Simular mensaje de WhatsApp"
        ]

        if any(w in msg_lower for w in ["cuantos", "cuántos", "estadistica", "estadística", "metricas", "métricas", "resumen", "total"]):
            reply = (
                f"📊 **Métricas en tiempo real (XV de {evento_nombre}):**\n\n"
                f"• **Participantes registrados:** {total_inv}\n"
                f"• **Cupos / pases totales asignados:** {total_pases}\n"
                f"• **Mensajes oficiales enviados (WABA):** {envios_ok}\n"
                f"• **Pendientes de envío:** {pendientes}\n"
                f"• **Confirmados:** {confirmados} ({pases_confirmados} asistentes)"
            )
        elif any(w in msg_lower for w in ["waba", "meta", "whatsapp", "credencial", "token", "numero", "número"]):
            if waba_ok:
                reply = (
                    f"✅ **Estado de Meta WABA:** Conectado y Verificado.\n\n"
                    f"• **Phone Number ID:** `{config.phone_number_id}`\n"
                    f"• **Plantilla activa:** `{config.template_name}` ({config.language_code})\n"
                    f"• **Mensajes emitidos:** {envios_ok} exitosos\n\n"
                    f"Las credenciales están listas para realizar envíos en tandas o individuales."
                )
            else:
                config_phone = config.phone_number_id if config and config.phone_number_id else "No ingresado aún"
                reply = (
                    f"⚠️ **Estado de Meta WABA:** Pendiente de configuración o validación.\n\n"
                    f"• **Phone Number ID:** `{config_phone}`\n"
                    f"Ve al módulo **Meta WABA** en la barra superior para guardar tu Access Token permanente y pulsar *Probar Conexión con Meta API*."
                )
        elif any(w in msg_lower for w in ["como", "cómo", "funciona", "pasos", "ayuda"]):
            reply = (
                f"💡 **Flujo de Operación de XVals:**\n\n"
                f"1. **Módulo Meta WABA:** Ingresa tu Phone Number ID y Access Token de Meta Developer.\n"
                f"2. **Módulo Participantes:** Registra los invitados. El teléfono se normaliza automáticamente al estándar E.164 (+51...).\n"
                f"3. **Envíos:** Puedes hacer clic en *Enviar WABA* en cada invitado o ir al módulo *Envíos Masivos* para despachar a todos los pendientes.\n"
                f"4. **Confirmación:** El invitado recibe el WhatsApp oficial con su enlace personal único sin necesidad de crearse cuenta."
            )
        elif any(w in msg_lower for w in ["simular", "ejemplo", "plantilla", "mensaje", "preview"]):
            reply = (
                f"📱 **Vista Previa de la Invitación por WhatsApp Oficial:**\n\n"
                f"✨ *XV Amanda — Invitación Oficial* ✨\n\n"
                f"Hola *[Nombre Invitado]*, estás cordialmente invitado(a) a celebrar los XV de {evento_nombre}.\n\n"
                f"🎟️ *Pases Asignados:* [N]\n"
                f"🔗 *Tu enlace único:* https://xvals.app/i/[token]\n\n"
                f"🔘 *[Botón Interactivo: Confirmar Asistencia]*"
            )
        elif any(w in msg_lower for w in ["hola", "buenas", "que tal", "saludos", "hi"]):
            reply = (
                f"¡Hola! 👋 Soy tu asistente de **XVals** para los XV de {evento_nombre}. "
                f"¿Qué deseas consultar sobre los participantes, envíos o la configuración de WhatsApp?"
            )
        else:
            reply = (
                f"Entendido. Sobre tu consulta: *\"{user_message}\"*.\n\n"
                f"En este momento tienes **{total_inv} participantes** en lista y **{envios_ok} envíos realizados** por WhatsApp. "
                f"¿Deseas revisar estadísticas, verificar tus credenciales de Meta o simular un mensaje?"
            )

        return Response({
            "reply": reply,
            "timestamp": datetime.now().isoformat(),
            "suggestions": suggestions
        }, status=status.HTTP_200_OK)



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
        if any(w in txt_lower for w in ["confirmo", "asistire", "asistiré", "si voy", "sí voy"]):
            invitado.estado = EstadoInvitado.CONFIRMADO
            if invitado.pases_confirmados == 0:
                invitado.pases_confirmados = invitado.pases_totales
            invitado.save()

        return Response(MensajeChatSerializer(msg).data, status=status.HTTP_201_CREATED)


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
    `error`, `motivo` y `reintentar_en`.
    """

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
        return Response(cuenta_service.actualizar_cuenta(request.user, request.data))


class CuentaPasswordView(CuentaBaseView):
    """`POST /api/cuenta/password/` {password_actual, password_nueva} → {mensaje, sesiones_cerradas}."""

    def post(self, request):
        return Response(cuenta_service.cambiar_password(
            request.user, self.sid(request), self.dato(request, "password_actual"),
            self.dato(request, "password_nueva"),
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
        return Response(cuenta_service.desactivar_dos_pasos(request.user, self.dato(request, "password_actual")))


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
    Base de `/api/usuarios/`: superadmin y administrador (el rol cliente y los `ClienteApi` → 403).
    Lo que cada uno ve y puede hacer lo decide `usuarios_service`.
    Como "Mi cuenta", exige siempre un Bearer de usuario, aunque `API_REQUIERE_TOKEN=False`: sin Bearer → 401.
    """
    permission_classes = [PermisoUsuario, PermisoPanel]
    solo_usuarios = True  # nunca con Bearer de ClienteApi; el rol cliente no tiene `lectura_cliente`

    def handle_exception(self, exc):
        if isinstance(exc, usuarios_service.UsuarioError):
            return Response(exc.data, status=exc.status)
        return super().handle_exception(exc)


class UsuariosView(UsuariosBaseView):
    """`GET /api/usuarios/` → [USUARIO]; `POST` {username, nombres, apellidos, email, rol} → 201 + invitación."""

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

class LimiteExcedido(APIException):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    default_detail = "Demasiadas solicitudes. Inténtalo en unos segundos."


class InvitacionPublicaBaseView(APIView):
    """
    Base de los endpoints de la invitación: exigen un Bearer de cliente de la API (o de usuario),
    con límite por IP (`DEFAULT_THROTTLE_RATES["invitacion"]`) y `InvitacionError` → respuesta HTTP.
    """
    permission_classes = [PermisoCliente]
    throttle_classes = [ThrottlePorIp]
    throttle_scope = "invitacion"

    def throttled(self, request, wait):
        espera = math.ceil(wait) if wait else 60
        raise LimiteExcedido({"reenviar_en": espera, "error": LimiteExcedido.default_detail})

    def handle_exception(self, exc):
        if isinstance(exc, InvitacionError):
            return Response(exc.data, status=exc.status)
        return super().handle_exception(exc)


class InvitacionPublicaView(InvitacionPublicaBaseView):
    """`GET /api/invitacion/<token>/`: nombres y contactos enmascarados, sin datos sensibles."""

    def get(self, request, token):
        invitado = invitacion_service.obtener_invitacion(token)
        return Response(invitacion_service.datos_publicos(invitado))


class InvitacionOtpView(InvitacionPublicaBaseView):
    """`POST /api/invitacion/<token>/otp/` con {canal}: envía el código de 6 dígitos."""

    def post(self, request, token):
        invitado = invitacion_service.obtener_invitacion(token)
        serializer = SolicitudOtpSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({"error": "Canal no válido.", "errores": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
        return Response(invitacion_service.solicitar_otp(invitado, serializer.validated_data["canal"]))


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
    ap_materno, dni}: el invitado completa los datos obligatorios que le faltan (`datos_faltantes_si_asiste`;
    a quien no asistirá no se le exige nada) y, si quiere, los opcionales vacíos (`datos_opcionales`). Solo
    llena campos vacíos; correo y celular (`CAMPOS_CONTACTO`) se aceptan y se ignoran. 400
    `{error, errores: {campo: [msg]}}`. No consume el permiso ni cambia la respuesta: sirve también a quien ya
    confirmó. 200 `{completados, ...datos_completos}` (`datos`, `datos_faltantes`, `datos_faltantes_si_asiste`,
    `datos_opcionales`, `bloqueada`, `motivo_bloqueo`, `respuesta`).
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, token):
        invitado, _, _, _ = invitacion_service.validar_permiso(_permiso_de(request), token)
        serializer = DatosFaltantesSerializer(
            data=request.data, context={"invitado": invitado, "config": ConfiguracionPanel.actual()})
        if not serializer.is_valid():
            return Response({"error": "Revisa los datos del formulario.", "errores": serializer.errors},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(invitacion_service.completar_datos(invitado, serializer.validated_data))


def _ip_cliente(request):
    """IP real del visitante (CF-Connecting-IP solo si el par es Cloudflare; ver api.services.ip_cliente)."""
    return ip_de_meta(request.META)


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
        # `confirmacion`: {"canal", "enviada"} por dónde salió la confirmación, o null si no se intentó.
        # `respuesta`: lo que quedó vigente, para mostrarlo sin volver a verificar
        invitado.refresh_from_db()
        return Response({"success": True, "otp_vigente": False, "confirmacion": confirmacion,
                         "respuesta": invitacion_service.respuesta_publica(invitado)},
                        status=status.HTTP_201_CREATED)
