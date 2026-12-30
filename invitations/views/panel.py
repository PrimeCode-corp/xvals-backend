"""Vistas del panel de la invitación: estado, ajustes del registro, participantes (lista, detalle, exportar,
importar, eliminar, vista por token), historial de respuestas y asistente de consulta."""
import logging
from datetime import datetime

from django.conf import settings
from django.db import connection
from django.db.models import Value, Q
from django.db.models.functions import Concat
from django.http import HttpResponse

from rest_framework import status
from rest_framework.decorators import api_view
from rest_framework.response import Response

from api.models import (
    rol_usuario, ConfiguracionWABA, Envio, EstadoInvitado, EstadoEnvio, ConfiguracionPanel, Invitado,
    configuracion_panel,
)
from common.red import _ip_cliente
from invitations.serializers import (
    InvitadoSerializer, ConfirmacionInvitadoSerializer, PaseSerializer, ConfiguracionPanelSerializer,
    RespuestaHistorialSerializer, InscripcionPanelSerializer,
)
from invitations.services.enlaces import enlace_de_ejemplo
from invitations.services import (
    avisos_service, cancelacion_service, eventos_service, exportacion_service, importacion_service,
    inscripcion_service, plazo_service, respuestas_service,
)
from invitations.services.confirmacion_service import registrar_respuesta_invitado
from invitations.services.mailtrap_service import NOMBRE_QUINCEANERA_DEFECTO
from invitations.services.salida import CanalNoDisponible, validar_canal
from invitations.views.base import VistaDeEvento, actor_de, es_verdadero
from messaging.services.correo_transporte import estado_configuracion_mailtrap
from security.permissions import EQUIPO, Area

logger = logging.getLogger(__name__)


def _de_evento(evento) -> tuple:
    return Invitado.objects.filter(evento=evento), Envio.objects.filter(invitado__evento=evento)


@api_view(['GET'])
def api_status(request):
    """
    Endpoint de estado del sistema, base de datos y configuración WABA. `stats` son las del evento (`?evento=`, como en
    el resto del panel); quien no tiene ninguno las recibe en 0.
    """
    try:
        invitados, envios = _de_evento(eventos_service.resolver_evento(actor_de(request),
                                                                      request.query_params.get('evento')))
    except eventos_service.EventoError as e:
        if e.data["motivo"] != "sin_evento":
            return Response(e.data, status=e.status)
        invitados, envios = Invitado.objects.none(), Envio.objects.none()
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
            "total_invitados": invitados.exclude(estado=EstadoInvitado.CANCELADO).count(),
            "envios_realizados": envios.filter(estado=EstadoEnvio.ENVIADO).count(),
            "envios_fallidos": envios.filter(estado=EstadoEnvio.FALLIDO).count(),
        }
    }
    if isinstance(request.auth, dict) and request.auth.get("type") == "access" and \
            rol_usuario(request.user) not in EQUIPO:
        datos = _status_limitado(datos)
    return Response(datos)


def _status_limitado(datos: dict) -> dict:
    """
    Quien no es superadmin ni administrador recibe las mismas claves, sin identificadores de la infraestructura ni de las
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


api_status.cls.area = Area.ESTADO


def _filtrar_invitados(queryset, search: str, config: ConfiguracionPanel, incompletos: bool = False):
    """
    Búsqueda por nombre, celular, correo y DNI; nunca por un campo inactivo (revelaría quién lo tiene).
    `incompletos`: solo los que tienen vacío algún campo obligatorio hoy (`datos_faltantes`).
    """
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


class ConfiguracionPanelView(VistaDeEvento):
    """
    `GET/PATCH /api/configuracion/`: la del evento. Campos del participante (DNI, apellido materno, correo, celular), cada uno
    `<campo>_activo` y `<campo>_obligatorio`. Correo y celular son siempre obligatorios (solo lectura). Desactivar un campo no borra lo guardado: deja de pedirse y mostrarse hasta reactivarlo.
    """
    area = Area.CONFIGURACION
    @staticmethod
    def _respuesta(config):
        # `faltantes`: participantes registrados sin un dato que hoy es obligatorio ({campo: n, total}).
        # `nombre_quinceanera` (solo lectura): `Evento.nombre_quinceanera` tal como está guardado (nombre
        # completo), con el mismo respaldo que los correos; nunca null ni vacío.
        evento = config.evento
        # `fecha_evento` (solo lectura): `Evento.fecha` en ISO `YYYY-MM-DD`; null sin fecha.
        nombre = evento.nombre_quinceanera.strip() or NOMBRE_QUINCEANERA_DEFECTO
        fecha = evento.fecha.isoformat() if evento.fecha else None
        # `zona_horaria` (solo lectura): zona IANA del evento, en la que van `fecha_limite_respuesta` y su hora
        return Response({**ConfiguracionPanelSerializer(config).data, "faltantes": config.conteo_faltantes(),
                         "nombre_quinceanera": nombre, "fecha_evento": fecha,
                         "zona_horaria": plazo_service.nombre_zona(evento)})

    def get(self, request):
        return self._respuesta(configuracion_panel(self.evento.pk))

    def patch(self, request):
        config, _ = ConfiguracionPanel.objects.get_or_create(evento=self.evento)
        serializer = ConfiguracionPanelSerializer(config, data=request.data, partial=True)
        if not serializer.is_valid():
            # Los errores por campo siguen en la raíz (como siempre) y también en `errores`, con `error`
            return Response({"error": "Revisa la configuración.", "errores": serializer.errors, **serializer.errors},
                            status=status.HTTP_400_BAD_REQUEST)
        return self._respuesta(serializer.save())

    post = patch  # el panel guarda las demás configuraciones con POST


def _parametro(request, nombre: str):
    """Valor de un parámetro de la URL; None si no vino. Repetido, se junta con comas: no se descarta ninguno."""
    return ','.join(request.query_params.getlist(nombre)) if nombre in request.query_params else None


class ColumnasExportacionView(VistaDeEvento):
    """`GET /api/invitados/exportar/columnas/`: las columnas que quien llama puede elegir al exportar, en su orden."""
    area = Area.EXPORTACION

    def get(self, request):
        return Response({"columnas": exportacion_service.catalogo_publico(
            rol_usuario(request.user), configuracion_panel(self.evento.pk))})


class ExportarInvitadosExcelView(VistaDeEvento):
    """
    `GET /api/invitados/exportar/[?search=&incompletos=1&estado=confirmado&columnas=dni,nombres]`: participantes
    en .xlsx (mismos filtros que la lista; `incompletos=1`: solo los que tienen el aviso "Faltan datos").
    `estado`: solo los de ese `Invitado.estado` (el nombre del archivo lo dice); sin el parámetro, todos. Vacío o
    desconocido → 400 `estado_invalido`.
    `columnas`: claves de `exportar/columnas/`; sin el parámetro salen todas las de quien llama (el superadmin,
    también las informativas; el administrador, solo las del formato de importación). Una que no puede exportar, o
    ninguna → 400 `columnas_invalidas`. Con `pases_asignados` entre ellas, el libro trae además la hoja "Balance".
    """
    area = Area.EXPORTACION

    def get(self, request):
        search = request.query_params.get('search', '').strip()
        config = configuracion_panel(self.evento.pk)
        estado = _parametro(request, 'estado')
        try:
            columnas = exportacion_service.elegir_columnas(rol_usuario(request.user), config,
                                                           _parametro(request, 'columnas'))
            invitados = exportacion_service.filtrar_por_estado(self.evento.invitados.all(), estado)
        except exportacion_service.ExportacionError as e:
            return Response(e.data, status=status.HTTP_400_BAD_REQUEST)
        incompletos = es_verdadero(request.query_params.get('incompletos'))
        queryset = _filtrar_invitados(
            invitados.order_by('ap_paterno', 'ap_materno', 'nombres'), search, config, incompletos=incompletos)
        contenido = exportacion_service.excel_invitados(queryset, columnas, config, estado=estado,
                                                        incompletos=incompletos, search=search)
        nombre = exportacion_service.nombre_archivo(estado)
        respuesta = HttpResponse(contenido, content_type=exportacion_service.CONTENT_TYPE)
        respuesta['Content-Disposition'] = f'attachment; filename="{nombre}"'
        respuesta['Access-Control-Expose-Headers'] = 'Content-Disposition'
        return respuesta


class ImportarInvitadosExcelView(VistaDeEvento):
    """
    `POST /api/invitados/importar/`: registra participantes desde el Excel de la exportación
    (multipart, campo `archivo`) o, para reintentar las filas corregidas en el panel, desde JSON
    `{"filas": [{fila, dni, nombres, ap_paterno, ap_materno, correo, telefono, pases_asignados}]}`.
    `modo=completar` (campo del multipart o del JSON): solo completa. A los participantes que ya existen les
    llena los datos vacíos con los del archivo (nunca sobrescribe); las filas que no son de nadie se omiten.
    Responde 200 con el resumen (`importados`, `completados`, `omitidos`, `errores` por fila) aunque haya
    filas con error.
    """
    area = Area.INVITADOS

    def post(self, request):
        try:
            config = configuracion_panel(self.evento.pk)
            completar = str(request.data.get('modo') or '').strip().lower() == 'completar'
            archivo = request.FILES.get('archivo')
            if archivo:
                filas = importacion_service.leer_excel(archivo.read(), config, completar=completar)
            else:
                filas = request.data.get('filas')
                if not isinstance(filas, list) or not filas or not all(isinstance(f, dict) for f in filas):
                    return Response({"error": "Sube el Excel en el campo `archivo` o envía `filas`."},
                                    status=status.HTTP_400_BAD_REQUEST)
            return Response(importacion_service.importar_filas(self.evento, filas, completar=completar))
        except importacion_service.ImportacionError as e:
            return Response({"error": e.mensaje}, status=status.HTTP_400_BAD_REQUEST)


class InvitadoListCreateView(VistaDeEvento):
    """
    Lista y registra participantes (invitados) para la fiesta de quince años. Al registrar a uno idéntico a otro: 409
    `posible_duplicado`, salvo con `confirmar_duplicado: true`.
    """
    area = Area.INVITADOS
    def get(self, request):
        search = request.query_params.get('search', '').strip()
        config = configuracion_panel(self.evento.pk)
        queryset = _filtrar_invitados(
            Invitado.objects.filter(evento=self.evento).select_related('evento', 'tutor', 'mesa')
            .prefetch_related('pases', 'respuestas', 'invitaciones_manuales__registrada_por').order_by('-creado_en'),
            search, config, incompletos=es_verdadero(request.query_params.get('incompletos')))
        serializer = InvitadoSerializer(queryset, many=True, context={"config": config})
        return Response(serializer.data)

    def post(self, request):
        serializer = InvitadoSerializer(data=request.data, context={"config": configuracion_panel(self.evento.pk)})
        if serializer.is_valid():
            try:  # no se registra a nadie ya confirmado: la inscripción va después (409 `sin_inscripcion`)
                respuestas_service.exigir_inscripcion(None, serializer.validated_data.get('estado'))
            except respuestas_service.RespuestasError as e:
                return Response(e.data, status=e.status)
            iguales = [] if es_verdadero(request.data.get('confirmar_duplicado')) else \
                importacion_service.identicos(self.evento, serializer.validated_data)
            if iguales:
                return Response({"error": "Ya hay un invitado con el mismo nombre, correo y celular.",
                                 "motivo": "posible_duplicado",
                                 "duplicados": [{"id": i.pk, "nombre": i.nombre_completo} for i in iguales]},
                                status=status.HTTP_409_CONFLICT)
            invitado = serializer.save(evento=self.evento)

            return Response(InvitadoSerializer(invitado).data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class InvitadoDetailView(VistaDeEvento):
    """
    Consulta, actualiza o elimina un participante específico.
    """
    area = Area.INVITADOS
    def get(self, request, pk):
        invitado = self.invitado(pk=pk)
        return Response(InvitadoSerializer(invitado).data)

    def patch(self, request, pk):
        invitado = self.invitado(pk=pk)
        serializer = InvitadoSerializer(invitado, data=request.data, partial=True)
        if serializer.is_valid():
            # Solo llega aquí una edad distinta de la guardada: se corrige en su respuesta vigente
            edad = serializer.validated_data.pop('edad', None)
            try:  # "marcar como confirmado" exige la inscripción; el panel envía `estado` en cada edición
                respuestas_service.exigir_inscripcion(invitado, serializer.validated_data.get('estado'))
                if edad is None:
                    serializer.save()
                    return Response(serializer.data)
                # 409 `edad_no_editable` | 400 `{edad}`: no se guarda nada de esta edición
                es_usuario = isinstance(request.auth, dict) and request.auth.get("type") == "access"
                invitado = inscripcion_service.editar_con_edad(
                    serializer, edad, usuario=request.user if es_usuario else None, ip=_ip_cliente(request))
            except respuestas_service.RespuestasError as e:
                return Response(e.data, status=e.status)
            return Response(InvitadoSerializer(invitado).data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk):
        # Borrado lógico (`registro_activo=False`): deja de listarse, pero se conserva su historial
        invitado = self.invitado(pk=pk)
        invitado.eliminar()
        return Response({"message": "Participante eliminado exitosamente."}, status=status.HTTP_204_NO_CONTENT)


class RespuestasInvitadoView(VistaDeEvento):
    """
    `GET /api/invitados/<id>/respuestas/`: historial completo de respuestas, de la más reciente a la más antigua,
    cada una con `vigente: bool` (`respuestas_service`).
    """
    area = Area.INVITADOS
    def get(self, request, pk):
        invitado = self.invitado(pk=pk)
        return Response(RespuestaHistorialSerializer(
            respuestas_service.historial(invitado, con_autor=True), many=True,
            context={"vigente_id": invitado.respuesta_vigente_id, "config": configuracion_panel(invitado.evento_id)}).data)


class AccionRespuestaView(VistaDeEvento):
    """
    Acciones del panel sobre la respuesta vigente (`respuestas_service`). 200 con el invitado (como el detalle);
    409 `{motivo, error}` con `motivo` en `sin_respuesta|sin_anterior|ya_vigente|cancelado|ingreso_registrado`.
    """
    area = Area.INVITADOS
    def ejecutar(self, pk, accion, *args):
        invitado = self.invitado(pk=pk)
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


class CancelarInvitadoView(VistaDeEvento):
    """
    `POST /api/invitados/<id>/cancelar/ {avisar?}`: cancela la invitación y cierra su enlace. 200
    `{invitado, aviso | null}`; 409 con `motivo` en `ya_cancelado|ingreso_registrado`. 403 con `avisar` si quien llama
    no puede hacer envíos.
    """
    area = Area.INVITADOS
    def post(self, request, pk):
        invitado = self.invitado(pk=pk)
        try:
            validar_canal(request.data.get('canal'))
            invitado, aviso = cancelacion_service.cancelar(invitado, self.avisar())
        except CanalNoDisponible as e:
            return Response(e.data, status=status.HTTP_400_BAD_REQUEST)
        except respuestas_service.RespuestasError as e:
            return Response(e.data, status=e.status)
        return Response({"invitado": InvitadoSerializer(invitado).data, "aviso": aviso})


class ReactivarInvitadoView(AccionRespuestaView):
    """`POST /api/invitados/<id>/reactivar/`: abre otra vez su enlace, con el estado que tenía."""
    def post(self, request, pk):
        return self.ejecutar(pk, cancelacion_service.reactivar)


class InscripcionInvitadoView(VistaDeEvento):
    """
    `GET /api/invitados/<id>/inscripcion/`: lo que necesita el formulario de inscripción manual, ya calculado
    (`inscripcion_service.datos_formulario`). 200 siempre; los 409 los da `POST …/inscribir/`.
    """
    area = Area.INSCRIPCION
    def get(self, request, pk):
        return Response(inscripcion_service.datos_formulario(self.invitado(pk=pk)))


class InscribirInvitadoView(VistaDeEvento):
    """
    `POST /api/invitados/<id>/inscribir/ {edad, nombres?, ap_paterno?, ap_materno?, dni?, alergias?, mensaje?,
    consentimiento: "on", avisar?}`: el anfitrión registra el "sí" con los datos del invitado, sin código
    (`inscripcion_service`). 200 `{invitado, confirmacion | null}`; 400 `{error, errores}`; 409 con `motivo` en
    `cancelado|ya_inscrito`.
    """
    area = Area.INSCRIPCION
    def post(self, request, pk):
        invitado = self.invitado(pk=pk)
        errores, motivo = {}, {}
        try:
            validar_canal(request.data.get('canal'))
        except CanalNoDisponible as e:
            errores, motivo = {'canal': [e.mensaje]}, {'motivo': e.data['motivo']}
        serializer = InscripcionPanelSerializer(data=request.data, context={"invitado": invitado})
        if not serializer.is_valid() or errores:
            return Response({"error": "Revisa los datos del formulario.", "errores": {**serializer.errors, **errores},
                             **motivo},
                            status=status.HTTP_400_BAD_REQUEST)
        # Evidencia del consentimiento: quién lo registró. Un cliente de la API no es un usuario
        es_usuario = isinstance(request.auth, dict) and request.auth.get("type") == "access"
        try:
            invitado, confirmacion = inscripcion_service.inscribir(
                invitado, serializer.validated_data, usuario=request.user if es_usuario else None,
                ip=_ip_cliente(request), user_agent=request.META.get("HTTP_USER_AGENT", ""),
                avisar=self.avisar())
        except respuestas_service.RespuestasError as e:
            return Response(e.data, status=e.status)
        return Response({"invitado": InvitadoSerializer(invitado).data, "confirmacion": confirmacion})


class AvisarDatosView(VistaDeEvento):
    """`POST /api/invitados/avisar-datos/ {invitado_ids}`: les envía sus datos actuales (`avisos_service`)."""
    area = Area.ENVIOS
    def post(self, request):
        try:
            ids = avisos_service.validar_ids(request.data.get('invitado_ids'))
            validar_canal(request.data.get('canal'))
        except (avisos_service.AvisoError, CanalNoDisponible) as e:
            return Response(e.data, status=status.HTTP_400_BAD_REQUEST)
        return Response(avisos_service.avisar_datos(self.evento, ids))


class EliminarInvitadosView(VistaDeEvento):
    """
    `POST /api/invitados/eliminar/ {"ids": [..], avisar?}`: borrado lógico de varios participantes. Con
    `avisar` se les avisa que su invitación se canceló (`aviso`; null sin él).
    """
    area = Area.INVITADOS

    def post(self, request):
        ids = request.data.get('ids')
        if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            return Response({"error": "Envía `ids` con la lista de participantes a eliminar."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            validar_canal(request.data.get('canal'))
        except CanalNoDisponible as e:
            return Response(e.data, status=status.HTTP_400_BAD_REQUEST)
        eliminados, aviso = cancelacion_service.eliminar(self.evento, ids, self.avisar())
        return Response({"eliminados": eliminados, "message": f"{eliminados} participante(s) eliminado(s).",
                         "aviso": aviso})


class InvitadoByTokenView(VistaDeEvento):
    """
    Vista previa / respuesta de un invitado por token **desde el panel** (requiere sesión
    cuando PANEL_REQUIERE_AUTH está activo). Ya no es pública: devuelve datos sensibles y
    salta la verificación OTP. La invitación pública usa `/api/invitacion/<token>/`.
    """
    area = Area.INVITADOS
    def get(self, request, token):
        invitado = self.invitado(token=token)
        evento = invitado.evento
        config = configuracion_panel(evento.pk)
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
                "nombre_quinceanera": evento.nombre_quinceanera,
                "fecha": evento.fecha,
                "hora": str(evento.hora) if evento.hora else None,
                "lugar_nombre": evento.lugar_nombre,
                "lugar_direccion": evento.lugar_direccion,
                "lugar_maps_url": evento.lugar_maps_url,
                "codigo_vestimenta": evento.codigo_vestimenta,
            }
        })

    def post(self, request, token):
        invitado = self.invitado(token=token)
        serializer = ConfirmacionInvitadoSerializer(data=request.data, context={"invitado": invitado})
        if not serializer.is_valid():
            return Response({
                "error": "Revisa los datos del formulario.",
                "errores": serializer.errors,
            }, status=status.HTTP_400_BAD_REQUEST)

        try:
            invitado = registrar_respuesta_invitado(invitado, serializer.validated_data)
        except respuestas_service.RespuestasError as e:
            return Response(e.data, status=e.status)

        return Response({
            "success": True,
            "message": f"¡Gracias! Tu respuesta ha sido registrada como {invitado.estado.upper()}.",
            "estado": invitado.estado,
            "pases_confirmados": invitado.pases_confirmados,
            "respondido_en": invitado.respondido_en
        })


class ChatAssistantView(VistaDeEvento):
    """
    Mini asistente interactivo de chat para consultar el estado del evento, participantes y WABA.
    """
    area = Area.ASISTENTE

    @staticmethod
    def del_chat() -> list:
        """Lo que sugiere sobre el chat por WhatsApp: nada mientras esté apagado."""
        return ["Simular mensaje de WhatsApp"] if settings.CHAT_ACTIVO else []

    def post(self, request):
        user_message = request.data.get('message', '').strip()
        if not user_message:
            return Response({
                "reply": "¡Hola! Por favor escribe una consulta o selecciona una de las preguntas sugeridas.",
                "suggestions": ["¿Cuántos invitados van?", "Estado de Meta WABA", *self.del_chat(), "¿Cómo funciona el envío?"]
            }, status=status.HTTP_200_OK)

        msg_lower = user_message.lower()

        # Datos en tiempo real
        invitados, envios = _de_evento(self.evento)
        vigentes = invitados.exclude(estado=EstadoInvitado.CANCELADO)
        total_inv = vigentes.count()
        total_pases = sum(i.pases_totales for i in vigentes)
        confirmados = invitados.filter(estado=EstadoInvitado.CONFIRMADO).count()
        pases_confirmados = sum(i.pases_confirmados for i in vigentes)
        pendientes = invitados.filter(estado=EstadoInvitado.PENDIENTE).count()
        envios_ok = envios.filter(estado=EstadoEnvio.ENVIADO).count()
        envios_err = envios.filter(estado=EstadoEnvio.FALLIDO).count()

        config = ConfiguracionWABA.objects.first()
        waba_ok = bool(config and config.phone_number_id and config.access_token and config.verificado)

        evento_nombre = self.evento.nombre_quinceanera

        suggestions = [
            "¿Cuántos invitados van?",
            "Estado de WhatsApp Meta",
            "¿Cómo se envía una invitación?",
            *self.del_chat(),
        ]

        if any(w in msg_lower for w in ["cuantos", "cuántos", "estadistica", "estadística", "metricas", "métricas", "resumen", "total"]):
            reply = (
                f"📊 **Métricas en tiempo real (XV de {evento_nombre}):**\n\n"
                f"• **Participantes registrados:** {total_inv}\n"
                f"• **Cupos / pases totales asignados:** {total_pases}\n"
                f"• **Invitaciones enviadas:** {envios_ok}\n"
                f"• **Pendientes de envío:** {pendientes}\n"
                f"• **Confirmados:** {confirmados} ({pases_confirmados} asistentes)"
            )
        elif any(w in msg_lower for w in ["waba", "meta", "whatsapp", "credencial", "token", "numero", "número"]):
            if waba_ok:
                reply = (
                    f"✅ **Estado de Meta WABA:** Conectado y Verificado.\n\n"
                    f"• **Phone Number ID:** `{config.phone_number_id}`\n"
                    f"• **Plantilla activa:** `{config.template_name}` ({config.language_code})\n"
                    f"**Uso:** respaldo del código de verificación{' y chat' if settings.CHAT_ACTIVO else ''}. Las invitaciones salen por correo."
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
                f"1. **Participantes:** Registra a los invitados con su correo y su celular.\n"
                f"2. **Envíos:** Las invitaciones salen por correo, de a una o en *Envíos Masivos*. También puedes invitar a mano desde tu WhatsApp.\n"
                f"3. **Confirmación:** El invitado abre su enlace personal y confirma con un código que le llega por correo."
            )
        elif settings.CHAT_ACTIVO and any(w in msg_lower for w in ["simular", "ejemplo", "plantilla", "mensaje", "preview"]):
            reply = (
                f"📱 **Vista previa de la invitación:**\n\n"
                f"✨ *XV {evento_nombre} — Invitación Oficial* ✨\n\n"
                f"Hola *[Nombre Invitado]*, estás cordialmente invitado(a) a celebrar los XV de {evento_nombre}.\n\n"
                f"🎟️ *Pases Asignados:* [N]\n"
                f"🔗 *Tu enlace único:* {enlace_de_ejemplo(self.evento)}\n\n"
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
                f"En este momento tienes **{total_inv} participantes** en lista y **{envios_ok} envíos realizados**. "
                f"¿Deseas revisar estadísticas o verificar tus credenciales de Meta?"
            )

        return Response({
            "reply": reply,
            "timestamp": datetime.now().isoformat(),
            "suggestions": suggestions
        }, status=status.HTTP_200_OK)
