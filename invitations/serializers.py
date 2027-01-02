import re
from datetime import date
from zoneinfo import ZoneInfo

from rest_framework import serializers
from api.models import (
    Evento, Invitado, Envio, Pase, MensajeChat, Mesa, Rol, SolicitudDesvinculacion,
    EstadoInvitado, Canal, DNI_PERU, DOCUMENTO_OTRO, TELEFONO_E164, TipoDocumento, ParentescoTutor, Asistencia,
    Tutor, ConfiguracionPanel, InvitacionWeb, RespuestaInvitado, EDAD_CONSENTIMIENTO_PROPIO,
    configuracion_panel, separar_nombre_completo,
)
from common.services.utilidades import normalizar_telefono_e164
from invitations.services import acompanantes_service, eventos_service, plazo_service, soporte_service
from invitations.services.enlaces import enlace_disponible, enlace_invitacion
from security.permissions import DUENOS_EDITABLES

NOMBRE_PERSONA = r"^[A-Za-zÁÉÍÓÚÜÑáéíóúüñ' \-]+$"


def _validar_dni(value):
    value = (value or "").strip()
    if value and not re.match(DNI_PERU, value):
        raise serializers.ValidationError("El DNI debe tener 8 dígitos.")
    return value


def _validar_fecha_nacimiento(value):
    if value is None:
        return value
    if value > date.today():
        raise serializers.ValidationError("La fecha de nacimiento no puede ser futura.")
    hoy = date.today()
    if hoy.year - value.year - ((hoy.month, hoy.day) < (value.month, value.day)) > 120:
        raise serializers.ValidationError("La fecha de nacimiento no es válida.")
    return value


# Claves de la API que corresponden a cada campo configurable del panel
CLAVES_CAMPO = {
    'dni': ('dni', 'documento', 'tipo_doc'),
    'ap_materno': ('ap_materno',),
    'correo': ('correo',),
    'telefono': ('telefono',),
}


def config_de(serializer) -> ConfiguracionPanel:
    """
    `ConfiguracionPanel`, leída una sola vez por respuesta: se guarda en el contexto del serializer raíz
    (lo comparten la lista y los anidados). `context={"config": ...}` la fija; sin ella es la del evento del invitado
    que se serializa. Una lista o un alta no tienen de dónde deducirla: ahí hay que pasarla.
    """
    contexto = serializer.context
    config = contexto.get("config") if isinstance(contexto, dict) else None
    if config is None:
        raiz = serializer.root.instance
        invitado = contexto.get("invitado") or (raiz if isinstance(raiz, Invitado) else None)
        if invitado is None:
            raise RuntimeError("Falta `config` en el contexto del serializer: no se sabe de qué evento es.")
        config = configuracion_panel(invitado.evento_id)
        if isinstance(contexto, dict):
            contexto["config"] = config
    return config


# Campos de la respuesta → clave en el serializer de invitados del panel
CLAVES_RESPUESTA = {'alergias': 'restricciones_alimentarias', 'mensaje': 'mensaje_para_quinceanera'}


def dni_visible(serializer) -> bool:
    return config_de(serializer).activo("dni")


def ocultar_inactivos(data: dict, config: ConfiguracionPanel) -> dict:
    """Los campos desactivados en el panel salen en null (siguen guardados en la BD)."""
    for campo, claves in CLAVES_CAMPO.items():
        if not config.activo(campo):
            for clave in claves:
                if clave in data:
                    data[clave] = None
    for campo, clave in CLAVES_RESPUESTA.items():
        if not config.respuesta_activo(campo) and clave in data:
            data[clave] = None
    return data


class PaseSerializer(serializers.ModelSerializer):
    """`nombres` y `apellidos`: los del acompañante; null si nunca se separaron, y en el titular."""
    class Meta:
        model = Pase
        fields = ['id', 'numero', 'es_titular', 'nombre_completo', 'dni', 'fecha_nacimiento', 'edad', 'ingreso_en']
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['nombres'], data['apellidos'] = (
            (None, None) if instance.es_titular else acompanantes_service.partes(instance))
        if not dni_visible(self):
            data['dni'] = None
        return data


class FechaHoraEvento(serializers.DateTimeField):
    """
    Fecha y hora ISO 8601: sale siempre con el desfase de la zona del evento (`2026-12-20T18:00:00-05:00`) y, si
    llega sin desfase, se interpreta en esa zona. Exige la hora: una fecha sola sería medianoche sin que nadie la
    eligiera.
    """
    default_error_messages = {
        'invalid': 'Fecha y hora no válidas. Usa el formato AAAA-MM-DDTHH:MM, por ejemplo 2026-12-20T18:00.',
    }

    def to_internal_value(self, value):
        if not isinstance(value, str) or 'T' not in value.upper():
            self.fail('invalid')
        return super().to_internal_value(value)

    def to_representation(self, value):
        return plazo_service.iso(value, self.timezone) if value else None


class ConfiguracionPanelSerializer(serializers.ModelSerializer):
    """`GET/PATCH /api/configuracion/`: opciones del registro de participantes."""

    class Meta:
        model = ConfiguracionPanel
        fields = [
            'ap_materno_activo', 'ap_materno_obligatorio',
            'dni_activo', 'dni_obligatorio',
            # Nombres, apellido paterno, correo y celular no se configuran: siempre activos y obligatorios
            'correo_obligatorio', 'telefono_obligatorio',
            # Campos de la respuesta del invitado (formulario de confirmación)
            'alergias_activo', 'alergias_obligatorio',
            'mensaje_activo', 'mensaje_obligatorio',
            # Fecha límite para responder la invitación pública (null = sin límite)
            'fecha_limite_respuesta',
            'solicitar_dni', 'actualizado_en',
        ]
        read_only_fields = ['actualizado_en']

    # Compatibilidad: el primer interruptor (`solicitar_dni`) equivale a `dni_activo`
    solicitar_dni = serializers.BooleanField(required=False, write_only=False)
    correo_obligatorio = serializers.SerializerMethodField()
    telefono_obligatorio = serializers.SerializerMethodField()
    fecha_limite_respuesta = FechaHoraEvento(required=False, allow_null=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Se lee y se escribe en la hora del evento: sin desfase, se interpreta en su zona
        self.fields['fecha_limite_respuesta'].timezone = plazo_service.zona_de(self.instance.evento)

    def get_correo_obligatorio(self, obj):
        return True

    get_telefono_obligatorio = get_correo_obligatorio

    def validate(self, attrs):
        if 'solicitar_dni' in attrs:
            attrs.setdefault('dni_activo', attrs.pop('solicitar_dni'))
        # Se valida la configuración como quedaría (lo que no llega se conserva). Un campo inactivo nunca se
        # exige aunque guarde `obligatorio=True`: esa preferencia se recupera al reactivarlo.
        config = ConfiguracionPanel(**{
            f.attname: getattr(self.instance, f.attname) for f in ConfiguracionPanel._meta.concrete_fields
        }) if self.instance else ConfiguracionPanel()
        for campo, valor in attrs.items():
            setattr(config, campo, valor)
        errores = config.errores()
        if errores:
            raise serializers.ValidationError(errores)
        return attrs


class SolicitudDesvinculacionSerializer(serializers.ModelSerializer):
    class Meta:
        model = SolicitudDesvinculacion
        fields = ['id', 'estado', 'motivo', 'respuesta', 'reporte', 'respuesta_equipo', 'creado_en', 'respondida_en',
                  'reportada_en']
        read_only_fields = fields


class TextoOpcionalSerializer(serializers.Serializer):
    """`motivo` al solicitar y `reporte` al reportar."""
    motivo, reporte = (serializers.CharField(max_length=500, required=False, allow_blank=True, default="") for _ in range(2))


class RechazarDesvinculacionSerializer(serializers.Serializer):
    respuesta = serializers.CharField(max_length=500, error_messages={
        clave: 'Escribe por qué rechazas la solicitud.' for clave in ('required', 'blank', 'null')})


class EventoSerializer(serializers.ModelSerializer):
    """
    `/api/eventos/`. `total_invitados` viene anotado por `eventos_service`; `permisos` son los de `context["rol"]`.
    `planner` y `anfitrion` son de solo lectura; para cambiarlos llegan `planner_id` / `anfitrion_id`, que definen quién
    ve el evento: si quien llama puede hacerlo lo decide `eventos_service`, nunca este serializer.
    """
    nombre_quinceanera = serializers.CharField(max_length=150, error_messages={
        clave: 'Ingresa el nombre de la quinceañera.' for clave in ('required', 'blank', 'null')})
    planner = serializers.SerializerMethodField()
    anfitrion = serializers.SerializerMethodField()
    planner_id = serializers.IntegerField(write_only=True, required=False, allow_null=True, min_value=1,
                                          max_value=eventos_service.MAX_ID)
    anfitrion_id = serializers.IntegerField(write_only=True, required=False, allow_null=True, min_value=1,
                                            max_value=eventos_service.MAX_ID)
    total_invitados = serializers.IntegerField(read_only=True)
    invitacion_expira_en = serializers.SerializerMethodField()
    invitacion_expirada = serializers.SerializerMethodField()
    enlace_disponible = serializers.SerializerMethodField()
    permisos = serializers.SerializerMethodField()
    solicitud_desvinculacion = serializers.SerializerMethodField()
    referencia = serializers.SerializerMethodField()  # para soporte; no es una credencial (`ConReferencia`)

    class Meta:
        model = Evento
        fields = ['id', 'nombre_quinceanera', 'fecha', 'hora', 'zona_horaria', 'lugar_nombre', 'lugar_direccion',
                  'lugar_maps_url', 'codigo_vestimenta', 'nombre_completo_quinceanera', 'padres', 'padrinos',
                  'lugar_referencia', 'lugar_referencia_maps_url', 'regalo_modo', 'regalo_texto', 'yape_titular',
                  'yape_numero', 'estado', 'planner', 'anfitrion', 'planner_id',
                  'anfitrion_id', 'total_invitados', 'invitacion_expira_en', 'invitacion_expirada', 'permisos', 'solicitud_desvinculacion',
                  'uuid_publico', 'referencia', 'formato_enlace', 'invitacion_web', 'enlace_disponible', 'creado_en', 'actualizado_en']
        read_only_fields = ['uuid_publico', 'formato_enlace', 'invitacion_web', 'creado_en', 'actualizado_en']
        extra_kwargs = {'regalo_texto': {'max_length': 1000}, 'yape_numero': {'max_length': 20}}  # llega con +51 o espacios

    @staticmethod
    def _persona(usuario):
        return {"id": str(usuario.pk), "name": usuario.get_full_name() or usuario.get_username()} if usuario else None

    def get_planner(self, obj):
        return self._persona(obj.planner)

    def get_anfitrion(self, obj):
        return self._persona(obj.anfitrion)

    def get_invitacion_expira_en(self, obj):
        return plazo_service.iso(plazo_service.expiracion(obj), plazo_service.zona_de(obj))

    def get_invitacion_expirada(self, obj):
        return plazo_service.ya_paso(plazo_service.expiracion(obj))

    def get_referencia(self, obj):
        return obj.referencia or ""

    def get_enlace_disponible(self, obj):
        return enlace_disponible(obj)

    def get_permisos(self, obj):
        return eventos_service.permisos(self.context["rol"], obj)

    def get_solicitud_desvinculacion(self, obj):
        """La vigente, para sus dueños y el equipo. Al planner no se le muestra lo que el anfitrión reportó de él."""
        rol, solicitud = self.context["rol"], eventos_service.solicitud_vigente(obj)
        if solicitud is None or rol not in DUENOS_EDITABLES:
            return None
        datos = SolicitudDesvinculacionSerializer(solicitud).data
        return {**datos, "reporte": None} if rol == Rol.PLANNER else datos

    def validate_zona_horaria(self, value):
        try:
            return ZoneInfo(value).key
        except Exception:  # inexistente, vacía o con una ruta dentro
            raise serializers.ValidationError("Zona horaria no válida. Por ejemplo: America/Lima.")

    def validate_yape_numero(self, value):
        numero = re.sub(r"^\+?51(?=9\d{8}$)", "", re.sub(r"[\s-]", "", value))
        if numero and not re.fullmatch(r"9[0-9]{8}", numero):
            raise serializers.ValidationError("Ingresa un celular de 9 dígitos que empiece en 9.")
        return numero

    def validate(self, attrs):
        """Un titular sin número no le sirve al invitado. Solo si se toca el Yape: lo ya guardado no impide editar lo demás."""
        if {"yape_titular", "yape_numero"} & attrs.keys():
            titular, numero = (attrs.get(c, getattr(self.instance, c, "")) for c in ("yape_titular", "yape_numero"))
            if titular and not numero:
                raise serializers.ValidationError({"yape_numero": "Ingresa el número de Yape del titular."})
        return attrs


class EventoEliminadoSerializer(serializers.ModelSerializer):
    """`GET /api/eventos/eliminados/`. `anfitrion`: el que tenía al eliminarlo."""
    total_invitados = serializers.IntegerField(read_only=True)
    referencia, planner, anfitrion, eliminado_por = (serializers.SerializerMethodField() for _ in range(4))

    class Meta:
        model = Evento
        fields = ['id', 'uuid_publico', 'referencia', 'nombre_quinceanera', 'fecha', 'estado', 'total_invitados', 'planner',
                  'anfitrion', 'eliminado_en', 'eliminado_por']
        read_only_fields = fields

    def get_referencia(self, obj):
        return obj.referencia or ""

    def get_planner(self, obj):
        return EventoSerializer._persona(obj.planner)

    def get_anfitrion(self, obj):
        return EventoSerializer._persona(obj.anfitrion_al_eliminar)

    def get_eliminado_por(self, obj):
        return EventoSerializer._persona(obj.eliminado_por)


class InvitacionWebSerializer(serializers.Serializer):
    estado = serializers.ChoiceField(choices=InvitacionWeb.choices, error_messages={
        clave: 'Elige sin_tarjeta, publicada o retirada.' for clave in ('required', 'null', 'invalid_choice')})


class RestaurarEventoSerializer(serializers.Serializer):
    planner_id, anfitrion_id = (serializers.IntegerField(required=False, allow_null=True, min_value=1,
                                                         max_value=eventos_service.MAX_ID) for _ in range(2))


class BuscarReferenciaSerializer(serializers.Serializer):
    """Deja la referencia normalizada (`soporte_service.normalizar`)."""
    referencia = serializers.CharField(max_length=40, error_messages={
        clave: soporte_service.MENSAJE_FORMA for clave in ('required', 'null', 'blank', 'invalid', 'max_length')})

    def validate_referencia(self, value):
        referencia = soporte_service.normalizar(value)
        if referencia is None:
            raise serializers.ValidationError(soporte_service.MENSAJE_FORMA)
        return referencia


class TutorSerializer(serializers.ModelSerializer):
    """Consentimiento (Ley 29733) y datos del tutor; lo llena la invitación, el panel solo lo lee."""

    class Meta:
        model = Tutor
        fields = ['consentimiento', 'consentimiento_en', 'dni', 'nombre', 'parentesco']
        read_only_fields = fields


# Lo único que el panel exige (crear, editar, importar). Los "obligatorios" de Ajustes rigen solo el formulario público
class AcompananteSerializer(serializers.Serializer):
    """
    Una fila de `PUT /api/invitados/<id>/acompanantes/` (`acompanantes_service`). Lo ausente no cambia; en `nombres` y
    `apellidos` tampoco null, que es como salen los que nunca se separaron.
    """
    id = serializers.IntegerField(required=False, allow_null=True)
    nombres = serializers.CharField(max_length=150, required=False, allow_blank=True, allow_null=True)
    apellidos = serializers.CharField(max_length=150, required=False, allow_blank=True, allow_null=True)
    dni = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    fecha_nacimiento = serializers.DateField(required=False, allow_null=True, error_messages={
        'invalid': 'Ingresa una fecha válida (AAAA-MM-DD).'})

    def to_internal_value(self, data):
        if isinstance(data, dict):
            data = {**data}
            if not dni_visible(self):
                data.pop('dni', None)  # inactivo en Ajustes: se conserva el guardado
            if data.get('fecha_nacimiento') == '':
                data['fecha_nacimiento'] = None
        return super().to_internal_value(data)

    def validate_dni(self, value):
        return _validar_dni(value)

    def validate_fecha_nacimiento(self, value):
        return _validar_fecha_nacimiento(value)


def validar_acompanantes(datos, config: ConfiguracionPanel) -> list:
    """Las filas limpias de `{acompanantes: [...]}`. 400 si no es una lista o si alguna fila tiene errores."""
    lista = datos.get('acompanantes') if isinstance(datos, dict) else None
    if not isinstance(lista, list):
        raise acompanantes_service.AcompanantesError(400, {'error': 'Envía `acompanantes` con una lista.'})
    filas = [AcompananteSerializer(data=fila, context={'config': config}) for fila in lista]
    errores = [{} if fila.is_valid() else dict(fila.errors) for fila in filas]
    vistos = set()
    for fila, error in zip(filas, errores):
        pk = None if error else fila.validated_data.get('id')
        if pk is not None and pk in vistos:
            error['id'] = ['Este acompañante está repetido en la lista.']
        vistos.add(pk)
    if any(errores):
        raise acompanantes_service.error_en_filas(errores)
    return [fila.validated_data for fila in filas]


MENSAJES_CONTACTO = {'correo': 'Ingresa el correo.', 'telefono': 'Ingresa el celular.'}
MENSAJE_EDAD = 'Ingresa una edad entre 1 y 120.'


class InvitadoSerializer(serializers.ModelSerializer):
    """
    Invitado para el panel. Lo único obligatorio son el correo y el celular (los "obligatorios" de Ajustes rigen
    el formulario público). Un campo inactivo en `ConfiguracionPanel`: lo que llegue se ignora (nunca borra lo
    guardado) y sale en null. El formato se valida. `nombre_completo` y `dni` se mantienen por compatibilidad:
    al escribir `nombre_completo` (sin `nombres`) se separa en nombres y apellidos;
    `dni` equivale a `tipo_doc="DNI"` + `documento`.
    El consentimiento está en `tutor` (tabla 1 a 1); `consentimiento` y `consentimiento_en`
    se repiten arriba (solo lectura) por compatibilidad.
    """
    nombre_completo = serializers.CharField(max_length=150, required=False)
    dni = serializers.CharField(max_length=8, required=False, allow_blank=True)
    # Sale de la respuesta vigente. Al editar, una edad distinta la corrige `inscripcion_service.editar`
    # (solo a un confirmado con inscripción: `puede_editar_edad`), en la respuesta y en lo que se deriva de ella
    edad = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=120, error_messages={
        clave: MENSAJE_EDAD for clave in ('invalid', 'min_value', 'max_value', 'max_string_length')})
    puede_editar_edad = serializers.SerializerMethodField(read_only=True)
    tutor = serializers.SerializerMethodField(read_only=True)
    consentimiento = serializers.SerializerMethodField(read_only=True)
    consentimiento_en = serializers.SerializerMethodField(read_only=True)
    enlace_invitacion = serializers.SerializerMethodField(read_only=True)
    ultimo_envio = serializers.SerializerMethodField(read_only=True)
    ultimo_envio_correo = serializers.SerializerMethodField(read_only=True)
    pases = PaseSerializer(many=True, read_only=True)
    pases_totales = serializers.IntegerField(read_only=True)
    ultima_respuesta = serializers.SerializerMethodField(read_only=True)
    datos_faltantes = serializers.SerializerMethodField(read_only=True)
    invitacion_bloqueada = serializers.SerializerMethodField(read_only=True)
    contacto_faltante = serializers.SerializerMethodField(read_only=True)
    invitacion_manual = serializers.SerializerMethodField(read_only=True)
    # Historial de respuestas (`respuestas_service`): la vigente, si "Revertir" tiene a dónde volver y cuántas hay
    respuesta_vigente_id = serializers.IntegerField(read_only=True)
    puede_revertir = serializers.SerializerMethodField(read_only=True)
    total_respuestas = serializers.SerializerMethodField(read_only=True)
    # Inscripción (`respuestas_service`): tiene una confirmación con datos que vale hoy (se le puede marcar
    # confirmado) y si `POST …/inscribir/` la aceptaría
    inscripcion_registrada = serializers.SerializerMethodField(read_only=True)
    puede_inscribir = serializers.SerializerMethodField(read_only=True)
    # Sus datos personales se retiraron (`anonimizacion_service`): no se le pueden volver a cargar
    anonimizado = serializers.SerializerMethodField(read_only=True)
    # Para nombrarlo en soporte; no es una credencial (`ConReferencia`). Con un método y no como campo del modelo:
    # con `evento` al lado, DRF le pondría a `evento` un valor por defecto (null) por la restricción única de los dos
    referencia = serializers.SerializerMethodField(read_only=True)
    # Mesa donde se sienta: `{id, numero, nombre}` o null. Solo lectura: la cambia `POST /api/mesas/asignar/`
    mesa = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Invitado
        fields = [
            'id',
            'evento',
            'nombre_completo',
            'nombres',
            'ap_paterno',
            'ap_materno',
            'telefono',
            'correo',
            'pases_asignados',
            'pases_totales',
            'token',
            'referencia',
            'estado',
            'pases_confirmados',
            'consentimiento',
            'consentimiento_en',
            'dni',
            'tipo_doc',
            'documento',
            'fecha_nacimiento',
            'edad',
            'restricciones_alimentarias',
            'mensaje_para_quinceanera',
            'respondido_en',
            'canal_preferido',
            'ultima_respuesta',
            'datos_faltantes',
            'invitacion_bloqueada',
            'contacto_faltante',
            'invitacion_manual',
            'respuesta_vigente_id',
            'puede_revertir',
            'total_respuestas',
            'inscripcion_registrada',
            'puede_inscribir',
            'puede_editar_edad',
            'anonimizado',
            'tutor',
            'activa',
            'vence',
            'pases',
            'mesa',
            'origen',
            'notas_internas',
            'enlace_invitacion',
            'ultimo_envio',
            'ultimo_envio_correo',
            'creado_en',
        ]
        # `evento`: lo fija la vista. Escribirlo permitiría pasar un invitado a un quinceaños ajeno
        read_only_fields = ['evento', 'token', 'creado_en', 'respondido_en']
        # Puede quedar vacío: lo completa el invitado al confirmar
        extra_kwargs = {'nombres': {'required': False, 'allow_blank': True}}

    def to_internal_value(self, data):
        # Campos inactivos en el panel: se descartan antes de validarlos (ni su formato frena el registro)
        config = config_de(self)
        inactivas = [c for campo, claves in CLAVES_CAMPO.items() if not config.activo(campo) for c in claves]
        inactivas += [clave for campo, clave in CLAVES_RESPUESTA.items() if not config.respuesta_activo(campo)]
        if inactivas and hasattr(data, 'keys'):
            data = {k: v for k, v in data.items() if k not in inactivas}
        sin_contacto = self._sin_contacto(data)
        try:
            limpios = super().to_internal_value(data)
        except serializers.ValidationError as e:
            raise serializers.ValidationError({**sin_contacto, **e.detail})
        if sin_contacto:
            raise serializers.ValidationError(sin_contacto)
        return limpios

    def _sin_contacto(self, data) -> dict:
        """
        Correo y celular son obligatorios (pedido del dueño). Al editar solo se revisa si llega alguno de los dos, y
        entonces ambos deben quedar con valor: a quien se registró antes de esta regla se le puede editar lo demás.
        """
        if not hasattr(data, 'keys') or (self.instance is not None and not any(c in data for c in MENSAJES_CONTACTO)):
            return {}
        return {c: [mensaje] for c, mensaje in MENSAJES_CONTACTO.items()
                if not str(data.get(c, getattr(self.instance, c, '')) or '').strip()}

    def to_representation(self, instance):
        config = config_de(self)
        data = ocultar_inactivos(super().to_representation(instance), config)
        if 'nombre_completo' in data:
            data['nombre_completo'] = config.nombre_visible(instance)  # sin los apellidos inactivos
        return data

    def get_datos_faltantes(self, obj):
        """
        Campos obligatorios que el participante tiene vacíos, como los avisa el panel: nunca para quien no
        asistirá; al pendiente no se le cuentan nombres ni apellido paterno (los da al confirmar).
        """
        return config_de(self).datos_faltantes_panel(obj)

    def get_invitacion_bloqueada(self, obj):
        """Con el aviso "Faltan datos", su enlace solo sirve para completar datos (no responde ni se le envía)."""
        return config_de(self).invitacion_bloqueada(obj)

    def get_contacto_faltante(self, obj):
        return config_de(self).contacto_faltante(obj)

    def get_invitacion_manual(self, obj):
        """La última vez que se marcó como invitado a mano y cuántas van. No comprueba que el mensaje saliera."""
        marcas = obj.invitaciones_manuales.all()  # usa el prefetch de la lista
        if not marcas:
            return None
        ultima, usuario = marcas[0], marcas[0].registrada_por
        return {"registrada_en": ultima.creado_en, "total": len(marcas),
                "registrada_por": (usuario.get_full_name() or usuario.get_username()) if usuario else None}

    def get_puede_revertir(self, obj):
        from invitations.services.respuestas_service import anterior_para_revertir
        return anterior_para_revertir(obj) is not None

    def get_total_respuestas(self, obj):
        return len(obj.respuestas.all())  # usa el prefetch de la lista

    def get_inscripcion_registrada(self, obj):
        from invitations.services.respuestas_service import inscripcion_registrada
        return inscripcion_registrada(obj)  # usa el prefetch de la lista

    def get_puede_inscribir(self, obj):
        from invitations.services.respuestas_service import puede_inscribir
        return puede_inscribir(obj)

    def get_referencia(self, obj):
        return obj.referencia or ""

    def get_anonimizado(self, obj):
        return obj.anonimizado_en is not None

    def get_puede_editar_edad(self, obj):
        from invitations.services.respuestas_service import puede_editar_edad
        return puede_editar_edad(obj)  # usa el prefetch de la lista

    def get_ultima_respuesta(self, obj):
        """
        Respuesta VIGENTE desde la invitación pública (`respuesta_vigente`, no necesariamente la más reciente):
        canal verificado, canal elegido y si salió la confirmación. Null sin vigente (p. ej. limpiada).
        """
        r = next((x for x in obj.respuestas.all() if x.id == obj.respuesta_vigente_id), None) \
            if obj.respuesta_vigente_id else None  # usa el prefetch de la lista
        if not r:
            return None
        return {
            "id": r.id,
            "asistencia": r.asistencia,
            "verificado_por": r.verificado_por,
            "canal_confirmacion": r.canal_confirmacion,
            "confirmacion_enviada": r.confirmacion_enviada,
            "creado_en": r.creado_en,
        }

    def get_mesa(self, obj):
        if not obj.mesa_id:
            return None
        mesa = obj.mesa  # la lista la trae con `select_related`
        return {"id": mesa.id, "numero": mesa.numero, "nombre": mesa.nombre}

    def get_tutor(self, obj):
        tutor = obj.tutor_o_none
        return TutorSerializer(tutor).data if tutor else None

    def get_consentimiento(self, obj):
        tutor = obj.tutor_o_none
        return bool(tutor and tutor.consentimiento)

    def get_consentimiento_en(self, obj):
        tutor = obj.tutor_o_none
        return tutor.consentimiento_en if tutor else None

    def validate_dni(self, value):
        return _validar_dni(value)

    def validate(self, attrs):
        config = config_de(self)
        # Un cancelado solo se reactiva con `POST …/reactivar/`: al editarlo, su estado no cambia
        if self.instance is not None and self.instance.estado == EstadoInvitado.CANCELADO:
            attrs.pop('estado', None)
            attrs.pop('activa', None)
        # La edad no es un dato del registro: al crear se ignora, y al editar solo cuenta una distinta de la
        # guardada (`inscripcion_service.editar` la saca de aquí y la corrige en la respuesta vigente)
        if attrs.get('edad') is None or self.instance is None or attrs['edad'] == self.instance.edad:
            attrs.pop('edad', None)
        # Compatibilidad: nombre_completo → partes; dni → documento
        completo = attrs.pop('nombre_completo', None)
        if completo is not None and not attrs.get('nombres'):
            attrs['nombres'], attrs['ap_paterno'], attrs['ap_materno'] = separar_nombre_completo(completo)
            for apellido in ('ap_paterno', 'ap_materno'):
                if not config.activo(apellido):
                    attrs.pop(apellido)  # inactivo: el nombre completo no lo sobrescribe
        dni = attrs.pop('dni', None)
        # `dni` vacío no borra un carné o pasaporte ya cargado (el panel solo edita DNI)
        conserva_otro_doc = (
            not dni and self.instance is not None and self.instance.tipo_doc != TipoDocumento.DNI
        )
        if dni is not None and 'documento' not in attrs and not conserva_otro_doc:
            attrs['tipo_doc'], attrs['documento'] = TipoDocumento.DNI, dni

        if 'documento' in attrs or 'tipo_doc' in attrs:
            tipo = attrs.get('tipo_doc', self.instance.tipo_doc if self.instance else TipoDocumento.DNI)
            documento = (attrs.get('documento', self.instance.documento if self.instance else '') or '').strip()
            if documento:
                patron = DNI_PERU if tipo == TipoDocumento.DNI else DOCUMENTO_OTRO
                if not re.match(patron, documento):
                    mensaje = ("El DNI debe tener 8 dígitos." if tipo == TipoDocumento.DNI
                               else "El documento debe tener de 6 a 15 letras o números.")
                    raise serializers.ValidationError({'dni' if dni is not None else 'documento': mensaje})
            attrs['documento'] = documento
        return attrs

    def validate_fecha_nacimiento(self, value):
        return _validar_fecha_nacimiento(value)

    def validate_estado(self, value):
        from api.models import EstadoInvitado
        if value not in EstadoInvitado.values:
            raise serializers.ValidationError(f"Estado no válido. Opciones: {EstadoInvitado.values}")
        return value

    def validate_pases_asignados(self, value):
        # Pases extra: el del titular ya viene con el registro (máximo 20 en total)
        if value is None or value < 0 or value > 19:
            raise serializers.ValidationError("Los pases extra deben estar entre 0 y 19.")
        return value

    def validate_telefono(self, value):
        if value:
            norm = normalizar_telefono_e164(value)
            if not re.match(TELEFONO_E164, norm):
                raise serializers.ValidationError("Número de celular no válido.")
            return norm
        return value

    def get_enlace_invitacion(self, obj):
        return enlace_invitacion(obj)  # completo, con el formato de su evento

    def get_ultimo_envio(self, obj):
        """Último envío por WhatsApp (columna 'Estado WABA' del panel)."""
        return self._resumen_envio(obj, Canal.WHATSAPP)

    def get_ultimo_envio_correo(self, obj):
        return self._resumen_envio(obj, Canal.CORREO)

    def _resumen_envio(self, obj, canal):
        envio = obj.envios.filter(canal=canal).order_by('-creado_en').first()
        if envio:
            return {
                "id": envio.id,
                "estado": envio.estado,
                "dudoso": envio.dudoso,
                "proveedor_id": envio.proveedor_id,
                "error_codigo": envio.error_codigo,
                "error_detalle": envio.error_detalle,
                "enviado_en": envio.enviado_en,
            }
        return None


MENSAJE_NUMERO_MESA = 'Indica un número de mesa entre 1 y 9999.'
MENSAJE_CAPACIDAD_MESA = 'Indica una capacidad entre 1 y 500.'


class MesaSerializer(serializers.ModelSerializer):
    """
    Mesa del evento (`/api/mesas/`). `ocupados`: invitados sentados (cada uno un asiento; los pases extra no
    cuentan); `disponibles`: asientos libres; `confirmados`: cuántos de los sentados asistirán. Al crear, `numero`
    es opcional (sale el siguiente). Las reglas entre mesas e invitados están en `mesas_service`.
    """
    numero = serializers.IntegerField(required=False, min_value=1, max_value=9999, error_messages={
        clave: MENSAJE_NUMERO_MESA for clave in ('invalid', 'min_value', 'max_value', 'null', 'max_string_length')})
    nombre = serializers.CharField(required=False, allow_blank=True, max_length=60, error_messages={
        'max_length': 'El nombre de la mesa admite hasta 60 caracteres.'})
    capacidad = serializers.IntegerField(required=False, min_value=1, max_value=500, error_messages={
        clave: MENSAJE_CAPACIDAD_MESA for clave in ('invalid', 'min_value', 'max_value', 'null', 'max_string_length')})
    ocupados = serializers.IntegerField(read_only=True)
    confirmados = serializers.IntegerField(read_only=True)
    disponibles = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Mesa
        fields = ['id', 'numero', 'nombre', 'capacidad', 'ocupados', 'disponibles', 'confirmados', 'creado_en']
        read_only_fields = ['creado_en']

    def get_disponibles(self, obj):
        return max(obj.capacidad - obj.ocupados, 0)

    def validate_nombre(self, value):
        return ' '.join(value.split())


class RespuestaHistorialSerializer(serializers.ModelSerializer):
    """
    Una respuesta del historial del invitado (`GET /api/invitados/<id>/respuestas/`). `vigente`: es la que cuenta.
    `verificado_por`: "whatsapp" | "correo" (el invitado, con su código) o "panel" (inscripción manual).
    Alergias / mensaje inactivos en Ajustes salen en null, como en el resto del panel.
    """
    vigente = serializers.SerializerMethodField()
    # Quién la registró desde el panel (`verificado_por="panel"`): su nombre o, si no tiene, su usuario. Null en
    # las respuestas del invitado
    registrado_por = serializers.SerializerMethodField()

    class Meta:
        model = RespuestaInvitado
        fields = ['id', 'asistencia', 'edad', 'alergias', 'mensaje', 'consentimiento', 'tutor_parentesco',
                  'tutor_nombre', 'tutor_dni', 'verificado_por', 'registrado_por', 'canal_confirmacion',
                  'confirmacion_enviada', 'creado_en', 'vigente']

    def get_registrado_por(self, obj):
        usuario = obj.registrado_por if obj.registrado_por_id else None
        return (usuario.get_full_name() or usuario.username) if usuario else None

    def get_vigente(self, obj):
        return obj.id == self.context.get("vigente_id")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        config = config_de(self)
        for campo in ConfiguracionPanel.CAMPOS_RESPUESTA:
            if not config.respuesta_activo(campo):
                data[campo] = None
        return data


class EnvioSerializer(serializers.ModelSerializer):
    invitado_nombre = serializers.ReadOnlyField(source='invitado.nombre_completo')
    invitado_referencia = serializers.SerializerMethodField()
    dudoso = serializers.BooleanField(read_only=True)

    class Meta:
        model = Envio
        fields = [
            'id',
            'invitado',
            'invitado_nombre',
            'invitado_referencia',
            'canal',
            'destino',
            'estado',
            'dudoso',
            'proveedor_id',
            'error_codigo',
            'error_detalle',
            'intentos',
            'enviado_en',
            'creado_en',
        ]

    def get_invitado_referencia(self, obj):
        return obj.invitado.referencia or ""


class MensajeChatSerializer(serializers.ModelSerializer):
    class Meta:
        model = MensajeChat
        fields = [
            'id',
            'invitado',
            'remitente',
            'texto',
            'tipo',
            'proveedor_id',
            'estado',
            'error_detalle',
            'creado_en',
        ]


# --------------------------------------------------------------------------- Invitación pública

class SolicitudOtpSerializer(serializers.Serializer):
    canal = serializers.ChoiceField(choices=Canal.values, required=False,
                                    error_messages={"invalid_choice": "Canal no válido."})


class VerificacionOtpSerializer(serializers.Serializer):
    canal = serializers.ChoiceField(choices=Canal.values, error_messages={"invalid_choice": "Canal no válido."})
    otp = serializers.CharField(max_length=12, trim_whitespace=True)


def _texto(max_length=None):
    kwargs = {"required": False, "allow_blank": True, "default": "", "trim_whitespace": True}
    if max_length:
        kwargs["max_length"] = max_length
    return serializers.CharField(**kwargs)


def _validar_nombre(valor: str, minimo: int, maximo: int, campo: str) -> str:
    valor = " ".join(valor.split())
    if not (minimo <= len(valor) <= maximo) or not re.match(NOMBRE_PERSONA, valor):
        raise serializers.ValidationError(
            {campo: f"Usa solo letras, espacios, ' o - ({minimo} a {maximo} caracteres)."}
        )
    return valor


def datos_de_confirmacion_anterior(anterior, mensaje: str) -> dict:
    """Datos validados de una confirmación ("si") anterior, para un "si" que llega sin formulario."""
    datos = {
        "asistencia": Asistencia.SI,
        "edad": anterior.edad,
        "alergias": anterior.alergias,
        "mensaje": mensaje or anterior.mensaje,
        "consentimiento": anterior.consentimiento,
    }
    if anterior.consentimiento == "tutor":
        datos.update(tutor_parentesco=anterior.tutor_parentesco, tutor_nombre=anterior.tutor_nombre,
                     tutor_dni=anterior.tutor_dni)
    return datos


ETIQUETAS_CAMPO = {"nombres": "Nombres", "ap_paterno": "Apellido paterno", "ap_materno": "Apellido materno",
                   "dni": "DNI", "correo": "Correo electrónico", "telefono": "Celular"}
MENSAJES_FALTANTE = {"nombres": "Ingresa tus nombres.",
                     "ap_paterno": "Ingresa tu apellido paterno.", "ap_materno": "Ingresa tu apellido materno.",
                     "dni": "Ingresa tu DNI.", "correo": "Ingresa tu correo electrónico.",
                     "telefono": "Ingresa tu celular."}


# Textos de la inscripción manual (`InscripcionPanelSerializer`): los lee el anfitrión, no el invitado
MENSAJES_FALTANTE_PANEL = {"nombres": "Ingresa los nombres.",
                           "ap_paterno": "Ingresa el apellido paterno.", "ap_materno": "Ingresa el apellido materno.",
                           "dni": "Ingresa el DNI.", "correo": "Ingresa el correo electrónico.",
                           "telefono": "Ingresa el celular."}


def validar_datos_faltantes(invitado, valores: dict, config: ConfiguracionPanel, exigir: bool,
                            mensajes: dict = MENSAJES_FALTANTE, contacto: str = "ignorar") -> tuple:
    """
    Datos que el invitado completa desde la invitación pública: los obligatorios vacíos
    (`config.datos_faltantes_si_asiste`, sin mirar si antes dijo que no: cuenta la respuesta que está enviando)
    y los opcionales vacíos (`config.datos_opcionales`, nunca se exigen). Nunca toca lo que ya tiene.
    Devuelve `(limpios, errores)`: limpios = {campo: valor normalizado}; con `exigir`, cada obligatorio vacío
    sin valor es un error. El formato se valida siempre que llegue un valor. `contacto`: qué hacer con el correo o
    celular que le falte: "ignorar", "aceptar" (si llega) o "exigir".
    """
    limpios, errores = {}, {}
    obligatorios = config.datos_faltantes_si_asiste(invitado)
    opcionales = config.datos_opcionales(invitado)
    if contacto == "exigir":
        obligatorios = obligatorios + config.contacto_faltante(invitado)
    elif contacto == "aceptar":
        opcionales = opcionales + config.contacto_faltante(invitado)
    for campo in obligatorios + opcionales:
        valor = str(valores.get(campo) or "").strip()
        if not valor:
            if exigir and campo in obligatorios:
                errores[campo] = mensajes[campo]
            continue
        if campo == "dni":
            if not re.match(DNI_PERU, valor):
                errores[campo] = "El DNI debe tener 8 dígitos."
                continue
        elif campo == "correo":
            try:
                serializers.EmailField().run_validation(valor)
            except serializers.ValidationError:
                errores[campo] = "Ingresa un correo electrónico válido."
                continue
            valor = valor.lower()
        elif campo == "telefono":
            valor = normalizar_telefono_e164(valor)
            if not re.match(TELEFONO_E164, valor):
                errores[campo] = "Ingresa un celular válido."
                continue
        elif campo in ("nombres", "ap_paterno", "ap_materno"):
            maximo = 60 if campo == "nombres" else 40
            try:
                valor = _validar_nombre(valor, 2, maximo, campo)
            except serializers.ValidationError:
                errores[campo] = f"Usa solo letras, espacios, ' o - (2 a {maximo} caracteres)."
                continue
        limpios[campo] = valor
    return limpios, errores


class DatosFaltantesSerializer(serializers.Serializer):
    """
    `POST /api/invitacion/<token>/datos/`: el invitado completa los datos obligatorios que le faltan (los exige
    todos: para eso es la página) y, si quiere, los opcionales vacíos. Requiere `context={"invitado", "config"}`.
    """
    nombres = serializers.CharField(required=False, allow_blank=True, default="")
    ap_paterno = serializers.CharField(required=False, allow_blank=True, default="")
    ap_materno = serializers.CharField(required=False, allow_blank=True, default="")
    dni = serializers.CharField(required=False, allow_blank=True, default="")
    # Se aceptan sin exigirlos: a un confirmado antiguo sin correo no se le impide desbloquear su invitación
    correo = serializers.CharField(required=False, allow_blank=True, default="")
    telefono = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        invitado, config = self.context["invitado"], self.context["config"]
        # Quien respondió que no asistirá no tiene nada que completar: no se le exige nada, pero lo que
        # envíe (válido) se guarda igual
        limpios, errores = validar_datos_faltantes(invitado, attrs, config, not config.no_asistira(invitado),
                                                   contacto="aceptar")
        if errores:
            raise serializers.ValidationError(errores)
        return limpios


MENSAJES_RESPUESTA_OBLIGATORIA = {
    "alergias": "Indica tus alergias o restricciones alimentarias (si no tienes, escribe «Ninguna»).",
    "mensaje": "Escribe unas palabras para la quinceañera.",
}
MENSAJES_RESPUESTA_OBLIGATORIA_PANEL = {
    "alergias": "Indica las alergias o restricciones alimentarias (si no tiene, escribe «Ninguna»).",
    "mensaje": "Escribe unas palabras para la quinceañera.",
}
MENSAJE_MENOR_PANEL = (f"Los menores de {EDAD_CONSENTIMIENTO_PROPIO} años no se pueden inscribir desde el panel: deben "
                       "confirmar desde su invitación, con la autorización de su madre, padre o tutor.")


class RespuestaInvitacionSerializer(serializers.Serializer):
    """
    Respuesta desde la invitación pública (`POST /api/respuestas/`). Todos los valores llegan
    como texto y solo los que tienen valor. Requiere `context={"invitado": invitado}`.
    """
    codigo = serializers.CharField()
    asistencia = serializers.ChoiceField(choices=Asistencia.values)
    edad = _texto()
    nombres = _texto()
    ap_paterno = _texto()
    ap_materno = _texto()
    alergias = _texto(120)
    mensaje = _texto(150)
    consentimiento = _texto()
    tutor_parentesco = _texto()
    tutor_nombre = _texto()
    tutor_dni = _texto()
    # Datos que el invitado completa si le faltan (`validar_datos_faltantes`); nombres/apellidos están arriba
    dni = _texto()
    correo = _texto()
    telefono = _texto()

    # Lo que cambia en la inscripción del panel (`InscripcionPanelSerializer`): los textos y dos reglas
    mensajes_faltante = MENSAJES_FALTANTE
    mensajes_respuesta = MENSAJES_RESPUESTA_OBLIGATORIA
    mensaje_consentimiento = "Acepta el tratamiento de tus datos."
    exige_contacto = True  # el "sí" con formulario pide el correo o el celular que le falte
    reutiliza_confirmacion = True  # un "sí" sin formulario copia la última confirmación

    def validar_edad(self, edad: int) -> None:
        """Regla extra sobre la edad ya validada (1 a 120): ninguna en la invitación pública."""

    def _completar(self, attrs, exigir: bool) -> dict:
        """
        {"completar": {campo: valor}} con los obligatorios y opcionales vacíos que llegaron (solo rellenan vacíos,
        con su formato); con `exigir`, 400 si falta un obligatorio.
        """
        limpios, errores = validar_datos_faltantes(self.context["invitado"], attrs, config_de(self), exigir, self.mensajes_faltante,
                                                   self._contacto(exigir))
        if errores:
            raise serializers.ValidationError(errores)
        return {"completar": limpios} if limpios else {}

    def _contacto(self, exigir: bool) -> str:
        if not self.exige_contacto:
            return "ignorar"
        return "exigir" if exigir else "aceptar"

    def validate(self, attrs):
        config = config_de(self)
        # Alergias / palabras para la quinceañera desactivadas en el panel: lo que llegue se ignora
        for campo in ConfiguracionPanel.CAMPOS_RESPUESTA:
            if not config.respuesta_activo(campo):
                attrs[campo] = ""
        if attrs["asistencia"] == Asistencia.NO:
            # Si no asiste, solo se acepta el mensaje, más los datos faltantes que quiera completar (no se exigen)
            return {"asistencia": Asistencia.NO, "mensaje": attrs["mensaje"],
                    **self._completar(attrs, exigir=False)}

        invitado = self.context["invitado"]
        if self.reutiliza_confirmacion and not attrs["edad"] and not attrs["consentimiento"]:
            # "Sí" sin formulario (p. ej. "¡Sí podré asistir!" tras un "no"): se reutilizan los datos de su última
            # confirmación. Sin confirmación anterior sigue la validación normal (400 por la edad).
            # La que define `datos_registrados`: el último "sí" con edad hasta la vigente (ninguna si se limpió).
            # La fila nueva copia sus datos, así basta sola para restaurarla desde el historial.
            from invitations.services.respuestas_service import confirmacion_reutilizable
            anterior = confirmacion_reutilizable(invitado)
            if anterior:
                datos = {**datos_de_confirmacion_anterior(anterior, attrs["mensaje"]),
                         **self._completar(attrs, exigir=False)}
                for campo in ConfiguracionPanel.CAMPOS_RESPUESTA:  # inactivo: no se copia de la anterior
                    if not config.respuesta_activo(campo):
                        datos[campo] = ""
                return datos
        # Confirmación con formulario: se exige todo lo obligatorio que esté vacío; lo opcional vacío se acepta
        datos = {"asistencia": Asistencia.SI, "mensaje": attrs["mensaje"], "alergias": attrs["alergias"],
                 **self._completar(attrs, exigir=True)}

        edad = attrs["edad"]
        if not edad.isdigit() or not 1 <= int(edad) <= 120:
            raise serializers.ValidationError({"edad": "Ingresa una edad entre 1 y 120."})
        datos["edad"] = int(edad)
        self.validar_edad(datos["edad"])

        # Alergias / palabras para la quinceañera marcadas como obligatorias en el panel
        for campo in ConfiguracionPanel.CAMPOS_RESPUESTA:
            if config.respuesta_obligatorio(campo) and not attrs[campo]:
                raise serializers.ValidationError({campo: self.mensajes_respuesta[campo]})

        for campo, maximo in (("nombres", 60), ("ap_paterno", 40), ("ap_materno", 40)):
            # Nombres y apellido paterno: si ya están, se ignoran. El apellido materno lo puede corregir el
            # invitado en cada confirmación. Un apellido desactivado en el panel ni se pide ni se guarda.
            # Si falta y es obligatorio, lo exige `_completar`.
            if campo != "nombres" and not config.activo(campo):
                continue
            if getattr(invitado, campo) and (campo != "ap_materno" or not attrs[campo]):
                continue
            if attrs[campo]:
                datos[campo] = _validar_nombre(attrs[campo], 2, maximo, campo)

        esperado = "on" if datos["edad"] >= EDAD_CONSENTIMIENTO_PROPIO else "tutor"
        if attrs["consentimiento"] != esperado:
            raise serializers.ValidationError({
                "consentimiento": self.mensaje_consentimiento if esperado == "on"
                else "Para menores de 14 se necesita el consentimiento de madre, padre o tutor."
            })
        datos["consentimiento"] = esperado

        if esperado == "tutor":
            if attrs["tutor_parentesco"] not in ParentescoTutor.values:
                raise serializers.ValidationError({"tutor_parentesco": "Elige Madre, Padre o Tutor legal."})
            nombre = _validar_nombre(attrs["tutor_nombre"], 2, 80, "tutor_nombre")
            if len(nombre.split()) < 2:
                raise serializers.ValidationError({"tutor_nombre": "Ingresa nombre y apellido."})
            if not re.match(DNI_PERU, attrs["tutor_dni"]):
                raise serializers.ValidationError({"tutor_dni": "El DNI debe tener 8 dígitos."})
            datos.update(
                tutor_parentesco=attrs["tutor_parentesco"], tutor_nombre=nombre, tutor_dni=attrs["tutor_dni"]
            )
        return datos


class InscripcionPanelSerializer(RespuestaInvitacionSerializer):
    """
    Inscripción manual desde el panel (`POST /api/invitados/<id>/inscribir/`): el anfitrión llena el formulario del
    "sí" por un invitado que no puede recibir el código. Mismas reglas que la invitación pública (es el mismo
    `validate`), con cuatro diferencias: no pide el contacto que falte, siempre es un "sí" con formulario (nunca reutiliza una confirmación anterior),
    los textos son neutros y un menor de `EDAD_CONSENTIMIENTO_PROPIO` no se puede inscribir (pedido del dueño: el
    consentimiento de su tutor no lo puede marcar el anfitrión), así que `consentimiento` solo puede ser "on" y los
    datos del tutor no existen aquí. Requiere `context={"invitado": invitado}`.
    """
    codigo = None
    asistencia = None
    tutor_parentesco = None
    tutor_nombre = None
    tutor_dni = None

    mensajes_faltante = MENSAJES_FALTANTE_PANEL
    mensajes_respuesta = MENSAJES_RESPUESTA_OBLIGATORIA_PANEL
    mensaje_consentimiento = "Marca que el invitado acepta el tratamiento de sus datos personales."
    reutiliza_confirmacion = False
    exige_contacto = False  # es la salida para quien no puede recibir el código: que le falte un contacto no lo frena

    def validar_edad(self, edad: int) -> None:
        if edad < EDAD_CONSENTIMIENTO_PROPIO:
            raise serializers.ValidationError({"edad": MENSAJE_MENOR_PANEL})

    def validate(self, attrs):
        attrs["asistencia"] = Asistencia.SI
        return super().validate(attrs)

