import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.db.models.functions import UUID4, Lower
from django.utils import timezone

def generar_token() -> str:
    """Genera un token seguro para el enlace único del invitado (RF-024)."""
    return secrets.token_urlsafe(16)


# Sin 0/O ni 1/I/L, que se confunden al dictarla, ni vocales, para que no forme palabras: 28^4 = 614 656
ALFABETO_REFERENCIA = "23456789BCDFGHJKMNPQRSTVWXYZ"
LARGO_REFERENCIA = 4
INTENTOS_REFERENCIA = 10


def generar_referencia() -> str:
    """Una referencia al azar. No es un secreto: quien la sabe no puede hacer nada con ella."""
    return "".join(secrets.choice(ALFABETO_REFERENCIA) for _ in range(LARGO_REFERENCIA))


class ConReferencia:
    """
    `referencia` corta de `Evento` (única entre todos) y de `Invitado` (única en su quinceaños), para nombrarlos en soporte
    sin dictar un token: "la invitación KX7M-4F2K no abre". La combinada no se guarda (`Invitado.referencia_soporte`); el
    invitado la ve en su invitación.
    NO es una credencial: ninguna ruta la acepta para abrir ni autorizar nada; solo se muestra y se busca dentro del panel, ya
    autenticado (en todos los quinceaños, solo el equipo: `soporte_service`). La pone `save` y no cambia nunca. Null: lo
    creó la versión anterior del código mientras se desplegaba; la recibe al guardarse de nuevo.
    """

    def con_mi_referencia(self):
        """Los que no pueden tener la misma, eliminados incluidos."""
        raise NotImplementedError

    def save(self, **kwargs):
        """
        Si la referencia nueva choca con otra, prueba de nuevo: decide la restricción única de la base, así que vale también
        entre dos altas simultáneas. `bulk_create` no pasa por aquí.
        """
        solo = kwargs.get("update_fields")
        if self.referencia or (solo is not None and not solo):  # ya tiene, o no se guarda nada
            return super().save(**kwargs)
        if solo:
            kwargs["update_fields"] = {*solo, "referencia"}
        for quedan in reversed(range(INTENTOS_REFERENCIA)):
            self.referencia = generar_referencia()
            try:
                with transaction.atomic():
                    return super().save(**kwargs)
            except IntegrityError:
                repetida = self.con_mi_referencia().exists()
                self.referencia = None
                if not repetida or not quedan:
                    raise

TELEFONO_E164 = r"^\+[1-9][0-9]{7,14}$"
DNI_PERU = r"^[0-9]{8}$"
DOCUMENTO_OTRO = r"^[A-Za-z0-9]{6,15}$"


def separar_nombre_completo(texto: str) -> tuple[str, str, str]:
    """
    Separa un nombre completo en (nombres, ap_paterno, ap_materno).
    Con 3 o más palabras, las dos últimas se toman como apellidos.
    """
    partes = (texto or "").split()
    if not partes:
        return "", "", ""
    if len(partes) == 1:
        return partes[0], "", ""
    if len(partes) == 2:
        return partes[0], partes[1], ""
    return " ".join(partes[:-2]), partes[-2], partes[-1]


class TipoDocumento(models.TextChoices):
    DNI = "DNI", "DNI"
    CARNE_EXTRANJERIA = "Carné ext.", "Carné de extranjería"
    PASAPORTE = "Pasaporte", "Pasaporte"


class ParentescoTutor(models.TextChoices):
    MADRE = "Madre", "Madre"
    PADRE = "Padre", "Padre"
    TUTOR_LEGAL = "Tutor legal", "Tutor legal"


# Desde esta edad el invitado consiente por sí mismo el tratamiento de sus datos; antes lo hace su madre, padre o
# tutor (Ley 29733). El panel no inscribe a menores de esta edad (`inscripcion_service`)
EDAD_CONSENTIMIENTO_PROPIO = 14


class RegaloModo(models.TextChoices):
    NINGUNO = "ninguno", "Sin regalo"
    OPCIONAL = "opcional", "Opcional"
    OBLIGATORIO = "obligatorio", "Obligatorio"


class EstadoInvitado(models.TextChoices):
    PENDIENTE = "pendiente", "Pendiente"
    CONFIRMADO = "confirmado", "Confirmado"
    RECHAZADO = "rechazado", "No asistirá"
    CANCELADO = "cancelado", "Cancelado"


class OrigenInvitado(models.TextChoices):
    IMPORTACION = "importacion", "Importación"
    MANUAL = "manual", "Manual"


class Canal(models.TextChoices):
    WHATSAPP = "whatsapp", "WhatsApp"
    CORREO = "correo", "Correo"


class VerificadoPor(models.TextChoices):
    """
    Cómo se comprobó quién registró una respuesta (`RespuestaInvitado.verificado_por`): el canal del OTP del invitado
    o el panel (inscripción manual del anfitrión, sin OTP). "panel" no es un canal de contacto: no va en `Canal`.
    """
    WHATSAPP = "whatsapp", "WhatsApp"
    CORREO = "correo", "Correo"
    PANEL = "panel", "Panel (inscripción manual)"


class TipoLote(models.TextChoices):
    INVITACION = "invitacion", "Invitación"
    RECORDATORIO = "recordatorio", "Recordatorio"
    AVISO_CAMBIO = "aviso_cambio", "Aviso de cambio"
    PRUEBA = "prueba", "Prueba"
    PEDIR_DATOS = "pedir_datos", "Pedir datos"
    AVISAR_DATOS = "avisar_datos", "Avisar datos"
    CANCELACION = "cancelacion", "Aviso de cancelación"


class EstadoLote(models.TextChoices):
    BORRADOR = "borrador", "Borrador"
    EN_CURSO = "en_curso", "En curso"
    COMPLETADO = "completado", "Completado"
    CANCELADO = "cancelado", "Cancelado"


class EstadoEnvio(models.TextChoices):
    EN_COLA = "en_cola", "En cola"
    ENVIADO = "enviado", "Enviado"
    ENTREGADO = "entregado", "Entregado"
    LEIDO = "leido", "Leído"
    FALLIDO = "fallido", "Fallido"


# Lo que puede durar un envío: gunicorn corta la petición a los 60 s. Reservado hace menos, otra petición lo está
# trabajando; hace más, el proceso murió a mitad y no se sabe si el correo salió (dudoso)
SEGUNDOS_EN_CURSO = 60


def en_curso_desde():
    return timezone.now() - timedelta(seconds=SEGUNDOS_EN_CURSO)


class EstadoMensajeLote(models.TextChoices):
    ENVIANDO = "enviando", "Enviando"  # en curso; pasados `SEGUNDOS_EN_CURSO` el proceso murió: vale como dudoso
    ENVIADO = "enviado", "Enviado"
    FALLIDO = "fallido", "Fallido"
    DUDOSO = "dudoso", "Dudoso"  # salió hacia el proveedor y no respondió: no se sabe si llegó


class ConfiguracionWABA(models.Model):
    """
    Credenciales y configuración oficial de Meta WhatsApp Business Cloud API (WABA).
    """
    waba_id = models.CharField(max_length=100, blank=True, help_text="WhatsApp Business Account ID")
    phone_number_id = models.CharField(max_length=100, blank=True, help_text="ID del número de teléfono en Meta")
    access_token = models.TextField(blank=True, help_text="Token de acceso permanente o de sistema de Meta")
    template_name = models.CharField(max_length=100, default="invitacion_quince", help_text="Nombre de la plantilla aprobada")
    language_code = models.CharField(max_length=10, default="es", help_text="Código de idioma de la plantilla (ej. es, es_LA)")
    plantilla_otp = models.CharField(
        max_length=100, default="codigo_verificacion",
        help_text="Plantilla de autenticación aprobada en Meta para enviar el código OTP",
    )
    plantilla_confirmacion = models.CharField(
        max_length=100, blank=True,
        help_text="Plantilla para confirmar la respuesta al invitado ({{1}} = nombres). Vacío = no se envía por WhatsApp.",
    )
    verificado = models.BooleanField(default=False, help_text="Indica si la conexión con Meta fue probada con éxito")
    ultimo_mensaje_prueba = models.TextField(blank=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "configuracion_waba"
        verbose_name = "Configuración WABA"
        verbose_name_plural = "Configuraciones WABA"

    def __str__(self):
        return f"WABA Config ({self.phone_number_id or 'Sin configurar'})"


class ConfiguracionCorreo(models.Model):
    """
    Credenciales de Mailtrap para el envío de invitaciones por correo.
    Si hay un token guardado aquí, tiene prioridad sobre las variables MAILTRAP_* del .env.
    """
    api_token = models.TextField(blank=True, help_text="Token de API de Mailtrap")
    sender_email = models.EmailField(max_length=254, blank=True, help_text="Correo remitente")
    sender_name = models.CharField(max_length=120, blank=True, default="XVals Invitaciones")
    use_sandbox = models.BooleanField(default=True, help_text="True = Email Testing (inbox de pruebas)")
    inbox_id = models.CharField(max_length=40, blank=True, help_text="ID del inbox (solo Sandbox)")
    # Foto de perfil del remitente: Gmail, Yahoo y Apple Mail la toman del registro BIMI del dominio
    # (DNS), no de Mailtrap. Aquí se guarda el logo (SVG Tiny PS, https) para generar ese registro.
    foto_perfil_url = models.URLField(max_length=500, blank=True,
                                      help_text="Logo SVG (Tiny PS) público por https para BIMI")
    verificado = models.BooleanField(default=False, help_text="Último correo de prueba enviado con éxito")
    ultimo_mensaje_prueba = models.TextField(blank=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "configuracion_correo"
        verbose_name = "Configuración de correo (Mailtrap)"
        verbose_name_plural = "Configuración de correo (Mailtrap)"

    def __str__(self):
        return f"Mailtrap ({self.sender_email or 'Sin configurar'})"


class ConfiguracionPanel(models.Model):
    """
    Campos del participante que se configuran desde el panel, una fila por evento (`configuracion_panel`). Una sola
    regla:

    - **Activo**: el campo existe. Apellido materno y DNI se pueden desactivar (`<campo>_activo=False`): deja
      de pedirse, mostrarse (sale en null), exportarse y buscarse, y lo que llegue se ignora; lo ya guardado se
      conserva y reaparece al reactivarlo. Nombres, apellido paterno, correo y celular siempre existen.
    - **Obligatorio** (`obligatorio`): rige SOLO el formulario público (pedido del dueño): el invitado debe
      terminar teniendo ese dato. Nombres y apellido paterno siempre lo son.
    - **Correo y celular** (`CAMPOS_CONTACTO`): los dos son siempre obligatorios (pedido del dueño), también en el
      panel, y no se configuran. A un invitado anterior a esa regla puede faltarle uno (`contacto_faltante`): eso no lo
      bloquea ni entra en `datos_faltantes`, `datos_opcionales` o el aviso "Faltan datos"; se le exige al confirmar
      desde su invitación. `correo_obligatorio` / `telefono_obligatorio` (columnas) no tienen efecto.
    - **Panel**: solo exige el contacto. Lo que se envíe se sigue validando en su formato.
    - **Formulario público**: pide lo obligatorio que esté vacío (`datos_faltantes_si_asiste`, el "sí" lo exige)
      y pregunta como opcional lo opcional vacío (`datos_opcionales`).
    """
    CAMPOS = ("nombres", "ap_paterno", "ap_materno", "dni", "correo", "telefono")
    # Nombres, apellido paterno, correo y celular siempre están activos
    CAMPOS_ACTIVABLES = ("ap_materno", "dni")
    # Siempre obligatorios en el formulario público (identifican al invitado); no se configuran
    CAMPOS_SIEMPRE_OBLIGATORIOS = ("nombres", "ap_paterno")
    # Contacto: lo exige el registro del panel, no la configuración (`contacto_faltante`)
    CAMPOS_CONTACTO = ("correo", "telefono")
    # Los que pueden ser opcionales (y entonces se preguntan como opcionales si están vacíos)
    CAMPOS_OPCIONALES_POSIBLES = ("ap_materno", "dni")

    # Nullable solo por el despliegue escalonado: el código anterior crea la fila sin evento. Toda fila tiene el suyo
    evento = models.OneToOneField("Evento", on_delete=models.CASCADE, null=True, blank=True,
                                  related_name="configuracion_panel")
    dni_activo = models.BooleanField(default=True)
    dni_obligatorio = models.BooleanField(default=True)
    ap_materno_activo = models.BooleanField(default=True)
    ap_materno_obligatorio = models.BooleanField(
        default=False, help_text="Si no es obligatorio, el invitado lo completa en la invitación"
    )
    # SIN EFECTO: correo y celular son siempre obligatorios (`CAMPOS_CONTACTO`). La API los devuelve en true
    correo_obligatorio = models.BooleanField(default=True)
    telefono_obligatorio = models.BooleanField(default=True)
    # Campos de la RESPUESTA del invitado (formulario de confirmación), no del registro: no entran en
    # `datos_faltantes` ni en el registro del panel. Por defecto, como siempre: activos y opcionales.
    alergias_activo = models.BooleanField(default=True)
    alergias_obligatorio = models.BooleanField(default=False)
    mensaje_activo = models.BooleanField(default=True, help_text="Palabras para la quinceañera")
    mensaje_obligatorio = models.BooleanField(default=False)
    # Fecha y hora límite para responder la invitación pública (una para todo el evento; null = sin límite).
    # Pasada, la invitación pública no acepta respuestas; el panel sí (`invitations.services.plazo_service`)
    fecha_limite_respuesta = models.DateTimeField(null=True, blank=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "configuracion_panel"
        verbose_name = "Configuración del panel"
        verbose_name_plural = "Configuración del panel"

    def __str__(self):
        return f"Configuración del panel (evento {self.evento_id})"

    def activo(self, campo: str) -> bool:
        if campo not in self.CAMPOS_ACTIVABLES:
            return True  # nombres, correo y celular
        return getattr(self, f"{campo}_activo")

    def obligatorio(self, campo: str) -> bool:
        """El invitado debe terminar teniendo este dato (lo exige el formulario público, no el panel)."""
        if campo in self.CAMPOS_SIEMPRE_OBLIGATORIOS:
            return True
        if campo in self.CAMPOS_CONTACTO:
            return False  # van aparte: `contacto_faltante`
        return self.activo(campo) and getattr(self, f"{campo}_obligatorio")

    # --- Campos de la respuesta (alergias, palabras para la quinceañera): grupo propio
    CAMPOS_RESPUESTA = ("alergias", "mensaje")

    def respuesta_activo(self, campo: str) -> bool:
        """El formulario de confirmación pide este campo (inactivo: no se pide, no se guarda, no se muestra)."""
        return getattr(self, f"{campo}_activo")

    def respuesta_obligatorio(self, campo: str) -> bool:
        """El "sí" con formulario lo exige (solo si está activo)."""
        return self.respuesta_activo(campo) and getattr(self, f"{campo}_obligatorio")

    @property
    def solicitar_dni(self) -> bool:
        """Compatibilidad con la primera versión (un solo interruptor del DNI)."""
        return self.dni_activo

    def errores(self) -> dict:
        """
        Reglas de la configuración: hoy ninguna. El contacto se exige por invitado en el panel.
        """
        return {}

    # --- Datos faltantes: lo que el invitado debe completar y aún tiene vacío
    CAMPO_MODELO = {"nombres": "nombres", "ap_paterno": "ap_paterno", "ap_materno": "ap_materno",
                    "dni": "documento", "correo": "correo", "telefono": "telefono"}

    def nombre_visible(self, invitado) -> str:
        """Nombre completo sin el apellido materno si está inactivo (el de la BD no cambia)."""
        partes = [invitado.nombres, invitado.ap_paterno]
        partes += [invitado.ap_materno] if self.activo("ap_materno") else []
        return " ".join(p for p in partes if p)

    def obligatorios(self) -> list:
        """Campos que el invitado debe terminar teniendo (activos y obligatorios, más nombres y paterno)."""
        return [c for c in self.CAMPOS if self.obligatorio(c)]

    def _vacio(self, invitado, campo: str) -> bool:
        return not str(getattr(invitado, self.CAMPO_MODELO[campo]) or "").strip()

    def contacto_faltante(self, invitado) -> list:
        """Correo y/o celular que le faltan a un invitado registrado antes de que los dos fueran obligatorios."""
        if invitado.anonimizado_en:
            return []
        return [c for c in self.CAMPOS_CONTACTO if self._vacio(invitado, c)]

    def datos_opcionales(self, invitado) -> list:
        """Campos activos, no obligatorios y vacíos: el formulario público los pregunta como opcionales."""
        return [c for c in self.CAMPOS_OPCIONALES_POSIBLES
                if self.activo(c) and not self.obligatorio(c) and self._vacio(invitado, c)]

    # Quien ya respondió que NO asistirá no tiene datos que completar (pedido del dueño). Una sola definición
    # para Python y SQL: el estado "rechazado", que ponen el "no" de la invitación y el
    # cambio manual de estado. Si después dice "sí", la regla vuelve a aplicar.
    @staticmethod
    def no_asistira(invitado) -> bool:
        return invitado.estado == EstadoInvitado.RECHAZADO

    Q_NO_ASISTIRA = models.Q(estado=EstadoInvitado.RECHAZADO)

    def datos_faltantes(self, invitado, ignorar_respuesta: bool = False) -> list:
        """
        Campos que el invitado debe completar y tiene vacíos (p. ej. `["dni"]`; nunca correo ni celular). `[]` si respondió que no
        asistirá, salvo con `ignorar_respuesta` (lo usa la respuesta pública: un "sí" nuevo los vuelve a exigir).
        """
        if not ignorar_respuesta and self.no_asistira(invitado):
            return []
        return [c for c in self.obligatorios() if self._vacio(invitado, c)]

    # Aviso "Faltan datos" del PANEL (y bloqueo, incompletos, conteos, "pedir datos"), una sola definición:
    # - quien no asistirá, el cancelado y quien aún no responde (pendiente: todo lo vacío se le pide al confirmar): nunca;
    # - el anonimizado: nunca, sus datos se quitaron a propósito;
    # - confirmado: cualquier obligatorio vacío (p. ej. un dato que se volvió obligatorio después).
    # La invitación pública no usa esta exención: al pendiente le pide la lista real.
    ESTADOS_SIN_AVISO = (EstadoInvitado.RECHAZADO, EstadoInvitado.PENDIENTE, EstadoInvitado.CANCELADO)
    Q_SIN_AVISO = models.Q(estado__in=ESTADOS_SIN_AVISO) | models.Q(anonimizado_en__isnull=False)

    @staticmethod
    def sin_aviso(invitado) -> bool:
        return invitado.estado in ConfiguracionPanel.ESTADOS_SIN_AVISO or invitado.anonimizado_en is not None

    def datos_faltantes_panel(self, invitado) -> list:
        """Lo que el panel avisa como faltante (`datos_faltantes` del serializer de invitados)."""
        return [] if self.sin_aviso(invitado) else self.datos_faltantes(invitado)

    # Invitación bloqueada (pedido del dueño): quien tiene el aviso "Faltan datos" en el panel no puede responder
    # ni recibir invitaciones hasta completar sus datos (por `/datos/`, que sigue abierto). Misma definición que
    # el aviso: Python = `datos_faltantes_panel` no vacío; SQL = `filtro_incompletos()`.
    MOTIVO_BLOQUEO = "datos_incompletos"

    def invitacion_bloqueada(self, invitado) -> bool:
        return bool(self.datos_faltantes_panel(invitado))

    def datos_faltantes_si_asiste(self, invitado) -> list:
        """
        Lo que se le exigirá si responde "sí" (la lista real, sin la exención por "no asistirá"). Es la misma
        función que usa `validar_datos_faltantes` al validar la respuesta.
        """
        return self.datos_faltantes(invitado, ignorar_respuesta=True)

    def filtro_vacios(self) -> models.Q:
        """Q de los participantes con algún dato por completar vacío, sin mirar su respuesta."""
        filtro = models.Q(pk__in=[])
        for campo in self.obligatorios():
            filtro |= models.Q(**{self.CAMPO_MODELO[campo]: ""})
        return filtro

    def filtro_incompletos(self) -> models.Q:
        """Q de los participantes con el aviso "Faltan datos" (misma regla que `datos_faltantes_panel`)."""
        return self.filtro_vacios() & ~self.Q_SIN_AVISO

    def conteo_faltantes(self) -> dict:
        """`{campo: n}` participantes del evento (no eliminados) con ese aviso por cada campo, más `total` con alguno."""
        invitados = Invitado.objects.filter(evento=self.evento_id)
        base = invitados.exclude(self.Q_SIN_AVISO)
        conteo = {c: base.filter(**{self.CAMPO_MODELO[c]: ""}).count() for c in self.obligatorios()}
        conteo["total"] = invitados.filter(self.filtro_incompletos()).count()
        return conteo


# Saludo de quien aún no tiene nombre (lo completa en su formulario al confirmar)
SALUDO_SIN_NOMBRE = "querido(a) invitado(a)"


def configuracion_panel(evento_id: int) -> ConfiguracionPanel:
    """La configuración de ese evento; sin guardar nada si aún no tiene fila (valores por defecto)."""
    return (ConfiguracionPanel.objects.filter(evento=evento_id).first() if evento_id else None) \
        or ConfiguracionPanel(evento_id=evento_id)


def contacto_invitado(invitado, canal: str, config: "ConfiguracionPanel" = None) -> str:
    """Celular (whatsapp) o correo del invitado, o "" si no lo tiene. (`config` se mantiene por compatibilidad.)"""
    dato = invitado.telefono if canal == "whatsapp" else invitado.correo
    return (dato or "").strip()


class EstadoEvento(models.TextChoices):
    ACTIVO = "activo", "Activo"  # cuenta para el cupo del planner (`eventos_service`), sin mirar la fecha
    FINALIZADO = "finalizado", "Finalizado"


class FormatoEnlace(models.TextChoices):
    TOKEN = "token", "/i/<token>"  # los eventos que ya existían: sus enlaces ya se enviaron
    UUID = "uuid", "/<uuid_publico>/i/<token>"  # los que se crean desde el panel


class InvitacionWeb(models.TextChoices):
    """La tarjeta del quinceaños en el sitio de invitaciones. La cambia a mano el equipo; no caduca sola."""
    SIN_TARJETA = "sin_tarjeta", "Sin tarjeta"
    PUBLICADA = "publicada", "Publicada"  # su enlace ya abre
    RETIRADA = "retirada", "Retirada"  # la API pública responde 410 a sus invitados


class EventoVigenteManager(models.Manager):
    """Quinceaños no eliminados (`eliminado_en` vacío)."""

    def get_queryset(self):
        return super().get_queryset().filter(eliminado_en=None)


class Evento(ConReferencia, models.Model):
    """
    Un quinceaños (RF-012, RF-023). Quién lo ve lo decide solo `eventos_service.eventos_visibles`.
    `planner`: quien lo organiza; vacío si lo lleva su anfitrión o el equipo de XVals. `anfitrion`: la familia; a lo
    sumo uno por evento y un evento por anfitrión (lo garantiza la base).
    """
    slug = models.SlugField(max_length=80, unique=True)
    nombre_quinceanera = models.CharField(max_length=150)
    planner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="eventos_planificados")
    anfitrion = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="evento_propio")
    # `db_default`: durante el despliegue el código anterior inserta sin esta columna
    estado = models.CharField(max_length=12, choices=EstadoEvento.choices, default=EstadoEvento.ACTIVO,
                              db_default=EstadoEvento.ACTIVO)
    fecha = models.DateField(null=True, blank=True)
    hora = models.TimeField(null=True, blank=True)
    zona_horaria = models.CharField(max_length=40, default="America/Lima")
    lugar_nombre = models.CharField(max_length=150, blank=True)
    lugar_direccion = models.CharField(max_length=255, blank=True)
    lugar_maps_url = models.URLField(max_length=500, blank=True)
    codigo_vestimenta = models.CharField(max_length=150, blank=True, default="Elegante")
    # Contenido adicional de la tarjeta. `db_default`: durante el despliegue el código anterior inserta sin estas columnas
    nombre_completo_quinceanera = models.CharField(max_length=150, blank=True, default="", db_default="")
    padres = models.CharField(max_length=500, blank=True, default="", db_default="")
    padrinos = models.CharField(max_length=500, blank=True, default="", db_default="")
    lugar_referencia = models.CharField(max_length=255, blank=True, default="", db_default="")
    lugar_referencia_maps_url = models.URLField(max_length=500, blank=True, default="", db_default="")
    # Regalo: el invitado lo ve solo tras verificar su código (`invitacion_service.regalo_publico`)
    regalo_modo = models.CharField(max_length=12, choices=RegaloModo.choices, default=RegaloModo.OPCIONAL)
    regalo_texto = models.TextField(blank=True)
    yape_titular = models.CharField(max_length=150, blank=True)
    yape_numero = models.CharField(max_length=9, blank=True, default="", db_default="")  # celular del Perú, sin +51
    plantilla_diseno = models.CharField(max_length=80, default="librito")
    es_prueba = models.BooleanField(default=False)
    # Va en los enlaces de los invitados y nunca cambia. Es público: el secreto sigue siendo el token del invitado
    uuid_publico = models.UUIDField(unique=True, editable=False, default=uuid.uuid4, db_default=UUID4())
    # Única entre todos, eliminados incluidos. No es una credencial (`ConReferencia`)
    referencia = models.CharField(max_length=LARGO_REFERENCIA, unique=True, null=True, blank=True, editable=False)
    formato_enlace = models.CharField(max_length=8, choices=FormatoEnlace.choices, default=FormatoEnlace.TOKEN,
                                      db_default=FormatoEnlace.TOKEN)
    # Si su enlace abre lo dice `enlaces.enlace_disponible`: los de formato `token` tienen su sitio aparte
    invitacion_web = models.CharField(max_length=12, choices=InvitacionWeb.choices, default=InvitacionWeb.SIN_TARJETA,
                                      db_default=InvitacionWeb.SIN_TARJETA)
    # Borrado lógico (`eventos_service.eliminar` / `restaurar`). `anfitrion` se vacía para que esa persona pueda tener
    # otro quinceaños; quién era queda en `anfitrion_al_eliminar`
    eliminado_en = models.DateTimeField(null=True, blank=True)
    eliminado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name="+")
    anfitrion_al_eliminar = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                              blank=True, related_name="+")
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    # `objects` no ve los eliminados: para el panel y para los envíos no existen
    objects = EventoVigenteManager()
    todos = models.Manager()

    class Meta:
        db_table = "evento"
        ordering = ["fecha"]
        base_manager_name = "todos"  # `invitado.evento` funciona aunque esté eliminado

    def con_mi_referencia(self):
        return Evento.todos.filter(referencia=self.referencia)

    def __str__(self):
        return f"XV {self.nombre_quinceanera}"


class EstadoSolicitud(models.TextChoices):
    PENDIENTE = "pendiente", "Pendiente"
    RECHAZADA = "rechazada", "Rechazada"
    REPORTADA = "reportada", "Reportada a los administradores"
    ATENDIDA = "atendida", "Atendida"  # el planner y el anfitrión ya no están juntos en ese quinceaños


class SolicitudDesvinculacion(models.Model):
    """
    El anfitrión pide separarse del planner de su quinceaños (`desvinculacion_service`). Cuenta la última entre los dos
    dueños actuales (`eventos_service.solicitud_vigente`); las anteriores quedan de historial.
    """
    evento = models.ForeignKey(Evento, on_delete=models.CASCADE, related_name="solicitudes_desvinculacion")
    anfitrion = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    planner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    estado = models.CharField(max_length=10, choices=EstadoSolicitud.choices, default=EstadoSolicitud.PENDIENTE)
    motivo = models.CharField(max_length=500, blank=True)
    respuesta = models.CharField(max_length=500, blank=True)  # por qué se rechazó
    reporte = models.CharField(max_length=500, blank=True)  # lo que el anfitrión cuenta a los administradores
    respuesta_equipo = models.CharField(max_length=500, blank=True)  # por qué ellos rechazaron el reporte
    respondida_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    respondida_en = models.DateTimeField(null=True, blank=True)
    reportada_en = models.DateTimeField(null=True, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "solicitud_desvinculacion"
        ordering = ["-pk"]


CAPACIDAD_MESA_DEFECTO = 10


class Mesa(models.Model):
    """
    Mesa del evento (`mesas_service`). Una mesa tiene varios invitados y cada invitado está en una sola
    (`Invitado.mesa`). Cada invitado ocupa un asiento: sus pases extra no cuentan para la capacidad.
    """
    evento = models.ForeignKey(Evento, on_delete=models.CASCADE, related_name="mesas")
    numero = models.PositiveSmallIntegerField()
    nombre = models.CharField(max_length=60, blank=True, help_text='Opcional, p. ej. "Familia"')
    capacidad = models.PositiveSmallIntegerField(default=CAPACIDAD_MESA_DEFECTO, db_default=CAPACIDAD_MESA_DEFECTO,
                                                 help_text="Asientos: invitados que caben (sin pases extra)")
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "mesa"
        ordering = ["numero"]
        constraints = [models.UniqueConstraint(fields=["evento", "numero"], name="mesa_numero_unico_por_evento")]

    def __str__(self):
        return f"Mesa {self.numero}" + (f" ({self.nombre})" if self.nombre else "")


class InvitadoActivoManager(models.Manager):
    """Invitados no eliminados desde el panel (`registro_activo=True`)."""

    def get_queryset(self):
        return super().get_queryset().filter(registro_activo=True)

    def eliminar(self, ids, usuario=None, aplicacion: bool = False) -> int:
        """
        Borrado lógico de varios invitados (dejan libre su asiento en la mesa). Devuelve cuántos se eliminaron
        (los ya eliminados no cuentan, y conservan quién los eliminó). Lo deshace `eliminados_service.restaurar`.
        """
        ahora = timezone.now()
        mesa = Mesa.objects.filter(pk=models.OuterRef("mesa_id")).values("numero")
        return self.filter(pk__in=ids).update(
            registro_activo=False, eliminado_en=ahora, actualizado_en=ahora, eliminado_por=usuario,
            eliminado_por_aplicacion=aplicacion, mesa_al_eliminar=models.Subquery(mesa), mesa=None)


class Invitado(ConReferencia, models.Model):
    """Participante / Invitado a la fiesta (RF-013, RF-014, RF-024)."""
    evento = models.ForeignKey(Evento, on_delete=models.CASCADE, related_name="invitados", null=True, blank=True)
    # Puede quedar vacío al registrar: el invitado lo completa al confirmar; ver `saludo`
    nombres = models.CharField(max_length=60, blank=True)
    ap_paterno = models.CharField(max_length=40, blank=True)
    ap_materno = models.CharField(max_length=40, blank=True, help_text="Si está vacío, el invitado lo completa en la invitación")
    telefono = models.CharField(max_length=20, blank=True, help_text="Formato E.164 (+51...)")
    correo = models.EmailField(max_length=254, blank=True)
    # Pases EXTRA (acompañantes). Registrar al invitado ya le da su propio pase: total = 1 + pases_asignados.
    pases_asignados = models.PositiveSmallIntegerField(
        default=0, help_text="Pases extra además del pase del titular (0 = solo el invitado)"
    )

    token = models.CharField(max_length=43, unique=True, default=generar_token, editable=False)
    # Única en su quinceaños. No es una credencial (`ConReferencia`)
    referencia = models.CharField(max_length=LARGO_REFERENCIA, null=True, blank=True, editable=False)

    estado = models.CharField(max_length=12, choices=EstadoInvitado.choices, default=EstadoInvitado.PENDIENTE)
    pases_confirmados = models.PositiveSmallIntegerField(default=0)
    edad = models.PositiveSmallIntegerField(null=True, blank=True)
    tipo_doc = models.CharField(max_length=12, choices=TipoDocumento.choices, default=TipoDocumento.DNI)
    documento = models.CharField(max_length=15, blank=True, help_text="Documento del titular (8 dígitos si es DNI)")
    fecha_nacimiento = models.DateField(null=True, blank=True)
    restricciones_alimentarias = models.CharField(
        max_length=255, blank=True, help_text="Alergias, restricciones alimentarias o necesidades especiales"
    )
    mensaje_para_quinceanera = models.TextField(blank=True)
    respondido_en = models.DateTimeField(null=True, blank=True)
    # Canal de la última confirmación (informativo: todo mensaje al invitado sale por correo)
    canal_preferido = models.CharField(max_length=10, choices=Canal.choices, null=True, blank=True)
    # La respuesta que cuenta (el historial es la fuente de verdad). Vacía = sin responder o limpiada en el panel.
    # Los campos de respuesta de arriba se recalculan desde ella (`respuestas_service.aplicar_respuesta_vigente`)
    respuesta_vigente = models.ForeignKey("RespuestaInvitado", on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name="+")
    # Último cambio de la vigente desde el panel (limpiar / revertir / restaurar): los permisos del OTP emitidos
    # antes ya no sirven
    respuesta_cambiada_en = models.DateTimeField(null=True, blank=True)

    # El consentimiento (Ley 29733) y los datos del tutor están en `Tutor` (1 a 1: `invitado.tutor`)

    activa = models.BooleanField(default=True, help_text="False = invitación anulada (el enlace responde 404)")
    # Lo guarda `cancelacion_service.cancelar` y lo restaura `reactivar`; vacío si no está cancelada
    estado_antes_de_cancelar = models.CharField(max_length=12, choices=EstadoInvitado.choices, null=True, blank=True)
    vence = models.DateTimeField(
        null=True, blank=True, help_text="Vencida → el enlace responde 410. Vacío = la del evento (plazo_service)."
    )

    # Mesa donde se sienta (una sola; vacío = sin mesa). Solo la cambia `mesas_service.asignar`, que respeta la
    # capacidad. Cuenta el invitado, no sus pases extra.
    mesa = models.ForeignKey(Mesa, on_delete=models.SET_NULL, null=True, blank=True, related_name="invitados")

    origen = models.CharField(max_length=12, choices=OrigenInvitado.choices, default=OrigenInvitado.MANUAL)
    notas_internas = models.TextField(blank=True)
    # Borrado lógico desde el panel (distinto de `activa`, que solo anula el enlace de la invitación).
    registro_activo = models.BooleanField(default=True, db_index=True,
                                          help_text="False = eliminado desde el panel (no se lista ni se envía)")
    eliminado_en = models.DateTimeField(null=True, blank=True)
    # Sin usuario ni aplicación: no se sabe (eliminado antes de que se guardara)
    eliminado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name="+")
    eliminado_por_aplicacion = models.BooleanField(default=False, db_default=False)
    # El número de la mesa que tenía: informativo, al restaurarlo vuelve sin mesa
    mesa_al_eliminar = models.PositiveSmallIntegerField(null=True, blank=True)
    # Sus datos personales se quitaron (`anonimizacion_service`): su enlace ya no abre y no le falta ningún dato
    anonimizado_en = models.DateTimeField(null=True, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    # `objects` solo ve los registros activos: un eliminado desaparece del panel, los envíos,
    # las estadísticas y la invitación pública (404), igual que antes con el borrado físico.
    objects = InvitadoActivoManager()
    todos = models.Manager()

    class Meta:
        db_table = "invitado"
        ordering = ["-creado_en"]
        base_manager_name = "todos"  # relaciones (respuesta.invitado, envio.invitado) siguen funcionando
        constraints = [models.UniqueConstraint(fields=["evento", "referencia"], name="invitado_referencia_unica_por_evento")]

    def con_mi_referencia(self):
        return Invitado.todos.filter(evento=self.evento_id, referencia=self.referencia)

    def eliminar(self, usuario=None, aplicacion: bool = False):
        """Borrado lógico: el registro y su historial (envíos, respuestas) se conservan. Deja libre su asiento."""
        Invitado.objects.eliminar([self.pk], usuario, aplicacion)
        self.refresh_from_db()

    def __str__(self):
        return f"{self.nombre_completo} ({self.telefono or 'Sin teléfono'})"

    @property
    def nombre_completo(self) -> str:
        return " ".join(p for p in (self.nombres, self.ap_paterno, self.ap_materno) if p)

    @nombre_completo.setter
    def nombre_completo(self, valor: str):
        self.nombres, self.ap_paterno, self.ap_materno = separar_nombre_completo(valor)

    @property
    def referencia_soporte(self) -> str | None:
        """La completa, `KX7M-4F2K` (`ConReferencia`). None si falta la suya o la de su quinceaños."""
        partes = (self.evento.referencia if self.evento else None, self.referencia)
        return "-".join(partes) if all(partes) else None

    @property
    def saludo(self) -> str:
        """Nombre para "Hola, …": el completo o, si aún no lo completó, uno genérico."""
        return self.nombre_completo or SALUDO_SIN_NOMBRE

    @property
    def pases_totales(self) -> int:
        """Pase del titular (siempre incluido al registrarlo) + pases extra."""
        return 1 + (self.pases_asignados or 0)

    @property
    def dni(self) -> str:
        """Compatibilidad: el documento solo si es un DNI."""
        return self.documento if self.tipo_doc == TipoDocumento.DNI else ""

    @property
    def tutor_o_none(self):
        """El registro `Tutor` del invitado, o None si todavía no respondió."""
        try:
            return self.tutor
        except Tutor.DoesNotExist:
            return None


class Tutor(models.Model):
    """
    Consentimiento del tratamiento de datos (Ley 29733), en relación 1 a 1 con `Invitado`.
    Si el invitado tiene menos de 14 años, también guarda quién da el consentimiento
    (madre, padre o tutor legal); si es mayor, `dni`, `nombre` y `parentesco` quedan vacíos.
    """
    invitado = models.OneToOneField(Invitado, on_delete=models.CASCADE, related_name="tutor")
    consentimiento = models.BooleanField(default=False)
    consentimiento_en = models.DateTimeField(null=True, blank=True)
    dni = models.CharField(max_length=8, blank=True)
    nombre = models.CharField(max_length=80, blank=True)
    parentesco = models.CharField(max_length=12, choices=ParentescoTutor.choices, blank=True)

    class Meta:
        db_table = "tutor"
        verbose_name = "Tutor / consentimiento"
        verbose_name_plural = "Tutores / consentimientos"

    def __str__(self):
        return f"Consentimiento de {self.invitado.nombre_completo}"


class Pase(models.Model):
    """Pases asignados y control de ingreso."""
    invitado = models.ForeignKey(Invitado, on_delete=models.CASCADE, related_name="pases")
    numero = models.PositiveSmallIntegerField()
    es_titular = models.BooleanField(default=False)
    nombre_completo = models.CharField(max_length=150, blank=True)
    # Dónde se separa `nombre_completo` en un acompañante; null = nunca se separó (`acompanantes_service.partes`)
    apellidos = models.CharField(max_length=150, null=True, blank=True)
    dni = models.CharField(max_length=8, blank=True)
    fecha_nacimiento = models.DateField(null=True, blank=True)
    edad = models.PositiveSmallIntegerField(null=True, blank=True)
    ingreso_en = models.DateTimeField(null=True, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pase"
        ordering = ["invitado", "numero"]


class LoteEnvio(models.Model):
    """Envío a varios invitados, por tandas (`lotes_service`)."""
    evento = models.ForeignKey(Evento, on_delete=models.CASCADE, related_name="lotes", null=True, blank=True)
    tipo = models.CharField(max_length=14, choices=TipoLote.choices, default=TipoLote.INVITACION)
    canal = models.CharField(max_length=10, choices=Canal.choices, default=Canal.WHATSAPP)
    plantilla = models.CharField(max_length=100, blank=True)
    descripcion = models.CharField(max_length=255, blank=True)
    estado = models.CharField(max_length=12, choices=EstadoLote.choices, default=EstadoLote.BORRADOR)
    creado_en = models.DateTimeField(auto_now_add=True)
    iniciado_en = models.DateTimeField(null=True, blank=True)
    terminado_en = models.DateTimeField(null=True, blank=True)
    # La selección pedida y su huella (reconoce que lanzan otra vez lo mismo); `clave`: la que genera el panel
    parametros = models.JSONField(null=True, blank=True)
    huella = models.CharField(max_length=64, null=True, blank=True)
    clave = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        db_table = "lote_envio"
        ordering = ["-creado_en"]


class MensajeLote(models.Model):
    """Un intento de un lote, creado antes de enviar. Vale para todo tipo; el de invitación deja además su `Envio`."""
    lote = models.ForeignKey(LoteEnvio, on_delete=models.CASCADE, related_name="mensajes")
    invitado = models.ForeignKey(Invitado, on_delete=models.CASCADE, related_name="mensajes_lote")
    estado = models.CharField(max_length=10, choices=EstadoMensajeLote.choices, default=EstadoMensajeLote.ENVIANDO)
    clave = models.CharField(max_length=64, blank=True)  # huella del contenido (`TipoDeLote.clave_mensaje`)
    error_codigo = models.CharField(max_length=50, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "mensaje_lote"
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["lote", "invitado"], name="mensaje_lote_uno_por_invitado")]

    @property
    def en_curso(self) -> bool:
        return self.estado == EstadoMensajeLote.ENVIANDO and self.creado_en >= en_curso_desde()


class Envio(models.Model):
    """Registro de cada envío individual realizado por canal."""
    lote = models.ForeignKey(LoteEnvio, on_delete=models.SET_NULL, null=True, blank=True, related_name="envios")
    invitado = models.ForeignKey(Invitado, on_delete=models.CASCADE, related_name="envios")
    canal = models.CharField(max_length=10, choices=Canal.choices, default=Canal.WHATSAPP)
    destino = models.CharField(max_length=254)
    estado = models.CharField(max_length=10, choices=EstadoEnvio.choices, default=EstadoEnvio.EN_COLA)
    proveedor_id = models.CharField(max_length=128, null=True, blank=True, help_text="wamid devuelto por WhatsApp")
    error_codigo = models.CharField(max_length=50, blank=True)
    error_detalle = models.TextField(blank=True)
    intentos = models.PositiveSmallIntegerField(default=0)
    enviado_en = models.DateTimeField(null=True, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "envio"
        ordering = ["-creado_en"]

    @property
    def en_curso(self) -> bool:
        return self.estado == EstadoEnvio.EN_COLA and not self.error_codigo and self.creado_en >= en_curso_desde()

    @property
    def dudoso(self) -> bool:
        """
        No se sabe si llegó: el proveedor no respondió (se queda `en_cola` con su error) o el proceso murió a mitad
        (`en_cola` más de `SEGUNDOS_EN_CURSO`).
        """
        return self.estado == EstadoEnvio.EN_COLA and not self.en_curso

    def __str__(self):
        return f"{self.destino} - {self.estado} ({self.proveedor_id or 'Sin ID'})"


class InvitacionManual(models.Model):
    """
    Marca de que alguien del panel invitó a mano, desde su propio WhatsApp (`invitacion_manual_service`). No es un
    `Envio`: nada comprueba que el mensaje saliera, así que no cuenta como envío en ninguna parte.
    """
    invitado = models.ForeignKey(Invitado, on_delete=models.CASCADE, related_name="invitaciones_manuales")
    # Null si la marcó una aplicación (`ClienteApi`)
    registrada_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name="+")
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "invitacion_manual"
        ordering = ["-creado_en", "-id"]


class WebhookWhatsapp(models.Model):
    """Almacén crudo de webhooks recibidos de Meta."""
    payload = models.JSONField()
    recibido_en = models.DateTimeField(auto_now_add=True)
    procesado_en = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        db_table = "webhook_whatsapp"
        ordering = ["-recibido_en"]



class RemitenteMensaje(models.TextChoices):
    ANFITRION = "anfitrion", "Anfitrión / Sistema"
    INVITADO = "invitado", "Invitado"


class MensajeChat(models.Model):
    """
    Mensajes bidireccionales del chat con cada participante (conversaciones WhatsApp).
    """
    invitado = models.ForeignKey(Invitado, on_delete=models.CASCADE, related_name="mensajes_chat")
    remitente = models.CharField(max_length=12, choices=RemitenteMensaje.choices, default=RemitenteMensaje.ANFITRION)
    texto = models.TextField()
    tipo = models.CharField(max_length=20, default="texto")  # 'texto', 'plantilla'
    proveedor_id = models.CharField(max_length=128, blank=True, null=True, help_text="WAMID devuelto por Meta")
    estado = models.CharField(max_length=10, choices=EstadoEnvio.choices, default=EstadoEnvio.ENVIADO)
    error_detalle = models.TextField(blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "mensaje_chat"
        ordering = ["creado_en"]

    def __str__(self):
        return f"{self.remitente} -> {self.invitado.nombre_completo}: {self.texto[:30]}"


class CodigoVerificacion(models.Model):
    """Código OTP de 6 dígitos que el invitado recibe para abrir sus datos y responder."""
    invitado = models.ForeignKey(Invitado, on_delete=models.CASCADE, related_name="codigos_verificacion")
    canal = models.CharField(max_length=10, choices=Canal.choices)
    hash = models.CharField(max_length=128, help_text="HMAC del código; el código nunca se guarda en claro")
    intentos = models.PositiveSmallIntegerField(default=0)
    creado = models.DateTimeField(auto_now_add=True)
    expira = models.DateTimeField()
    usado = models.BooleanField(default=False, help_text="Usado o reemplazado por uno nuevo")

    class Meta:
        db_table = "codigo_verificacion"
        ordering = ["-creado"]
        indexes = [models.Index(fields=["invitado", "canal", "-creado"])]


class SesionPanel(models.Model):
    """
    Sesión del panel (login). El access token (JWT) lleva el id de esta sesión; el refresh token
    solo se guarda como HMAC-SHA256 (nunca en claro). Revocar la sesión invalida ambos tokens.
    """
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sesiones_panel")
    refresh_hash = models.CharField(max_length=64, unique=True)
    creado = models.DateTimeField(auto_now_add=True)
    renovado = models.DateTimeField(null=True, blank=True)
    expira = models.DateTimeField(help_text="Vencimiento del refresh token")
    revocado = models.DateTimeField(null=True, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=500, blank=True)

    class Meta:
        db_table = "sesion_panel"
        ordering = ["-creado"]

    def __str__(self):
        return f"Sesión {self.pk} de {self.usuario}"


class AccesoCliente(models.TextChoices):
    INVITACION = "invitacion", "Solo invitación pública"
    PANEL = "panel", "Invitación + endpoints del panel (sin credenciales)"


class ClienteApi(models.Model):
    """
    Aplicación que consume la API sin usuario (p. ej. la invitación pública).
    Canjea su AUTH TOKEN (público) + SECRET TOKEN en `POST /api/auth/token` por un Bearer.
    El secret solo se guarda como SHA-256; se muestra una única vez al crearlo.
    `acceso` limita qué endpoints puede usar (las credenciales de WABA/Mailtrap siempre piden usuario).
    `evento`: la credencial de la tarjeta de ese quinceaños (`credencial_service`); solo alcanza a sus invitados. Los dos
    tokens van en un sitio estático: se dan por conocidos, así que nunca puede tener acceso al panel.
    """
    nombre = models.CharField(max_length=80, unique=True)
    acceso = models.CharField(max_length=12, choices=AccesoCliente.choices, default=AccesoCliente.INVITACION)
    auth_token = models.CharField(max_length=64, unique=True)
    secret_hash = models.CharField(max_length=64)
    evento = models.OneToOneField(Evento, on_delete=models.CASCADE, null=True, blank=True, related_name="credencial")
    activo = models.BooleanField(default=True)
    # Bearers emitidos antes de esta fecha ya no sirven (se fija al rotar el SECRET TOKEN)
    tokens_validos_desde = models.DateTimeField(null=True, blank=True)
    creado = models.DateTimeField(auto_now_add=True)
    ultimo_uso = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "cliente_api"
        ordering = ["nombre"]
        verbose_name = "Cliente de la API"
        verbose_name_plural = "Clientes de la API"
        constraints = [models.CheckConstraint(
            condition=models.Q(evento=None) | models.Q(acceso=AccesoCliente.INVITACION),
            name="cliente_api_de_evento_sin_panel")]

    def __str__(self):
        return f"{self.nombre} ({'activo' if self.activo else 'revocado'})"


class Asistencia(models.TextChoices):
    SI = "si", "Asistirá"
    NO = "no", "No asistirá"


class RespuestaInvitado(models.Model):
    """
    Historial de respuestas desde la invitación pública: nada se borra ni se sobrescribe, y cada fila basta sola
    para restaurarla (el "sí" sin formulario copia los datos que reutiliza). La que cuenta es la que apunta
    `Invitado.respuesta_vigente` (`respuestas_service`), no necesariamente la más reciente: el panel puede
    limpiarla, revertirla a la anterior o restaurar cualquiera. Única excepción (pedido del dueño): el panel puede
    corregir la `edad` de la vigente de un confirmado (`inscripcion_service.corregir_edad`).
    Guarda la evidencia del consentimiento (Ley 29733): canal verificado, IP, user agent y fecha. La inscripción manual
    del panel (`inscripcion_service`) queda con `verificado_por="panel"`, `registrado_por` y la IP de ese usuario.
    """
    invitado = models.ForeignKey(Invitado, on_delete=models.CASCADE, related_name="respuestas")
    asistencia = models.CharField(max_length=2, choices=Asistencia.choices)
    edad = models.PositiveSmallIntegerField(null=True, blank=True)
    alergias = models.CharField(max_length=120, blank=True)
    mensaje = models.CharField(max_length=150, blank=True)
    consentimiento = models.CharField(max_length=5, blank=True, help_text='"on" (titular) o "tutor"')
    tutor_parentesco = models.CharField(max_length=12, choices=ParentescoTutor.choices, blank=True)
    tutor_nombre = models.CharField(max_length=80, blank=True)
    tutor_dni = models.CharField(max_length=8, blank=True)
    verificado_por = models.CharField(max_length=10, choices=VerificadoPor.choices)
    # Usuario del panel que la registró (inscripción manual). Vacío en las respuestas del invitado y si la registró
    # un cliente de la API
    registrado_por = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="+")
    # Canal por el que se intentó enviar la confirmación y si el proveedor la aceptó (None = no se intentó)
    canal_confirmacion = models.CharField(max_length=10, choices=Canal.choices, null=True, blank=True)
    confirmacion_enviada = models.BooleanField(null=True, blank=True)
    ip =models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=500, blank=True)
    # Id del permiso del OTP con el que se respondió: cada permiso sirve para UNA respuesta
    permiso_id = models.CharField(max_length=32, null=True, blank=True, unique=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "respuesta_invitado"
        ordering = ["-creado_en", "-id"]


# --------------------------------------------------------------------------- Login seguro del panel

class TipoBloqueo(models.TextChoices):
    LOGIN = "login", "Login (clave = username normalizado)"
    CUENTA = "cuenta", "Contraseña actual en Mi cuenta (clave = id del usuario)"


class BloqueoLogin(models.Model):
    """
    Fallos de contraseña seguidos por `clave` = username normalizado (minúsculas, sin espacios), exista o no
    el usuario (así la respuesta no revela qué cuentas existen). Al llegar a `AUTH_BLOQUEO_INTENTOS` se bloquea
    `AUTH_BLOQUEO_MINUTOS`; un login correcto o un restablecimiento de contraseña borran la fila.

    `tipo=cuenta`: contador aparte para `password_actual` en "Mi cuenta" (clave = id del usuario), con las
    mismas reglas; así una sesión robada no bloquea el login del dueño ni un login ajeno bloquea "Mi cuenta".
    """
    tipo = models.CharField(max_length=10, choices=TipoBloqueo.choices, default=TipoBloqueo.LOGIN)
    clave = models.CharField(max_length=150)
    fallos = models.PositiveSmallIntegerField(default=0)
    ultimo_fallo = models.DateTimeField(null=True, blank=True)
    bloqueado_hasta = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "bloqueo_login"
        # Lo que se escriba en el login nunca puede chocar con el contador de "Mi cuenta"
        constraints = [models.UniqueConstraint(fields=["tipo", "clave"], name="bloqueo_login_tipo_clave_unico")]

    def __str__(self):
        return f"{self.tipo}:{self.clave}: {self.fallos} fallos"


class DesafioLogin(models.Model):
    """
    Segundo paso del login (2FA por correo). El panel recibe un `desafio` opaco (solo se guarda su HMAC) y un
    código de 6 dígitos llega al correo del usuario (también solo como HMAC). Reenviar cambia el código y
    renueva `expira`; los intentos fallidos se cuentan por desafío. Al verificar se marca `usado`.
    """
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="desafios_login")
    desafio_hash = models.CharField(max_length=64, unique=True)
    codigo_hash = models.CharField(max_length=64)
    intentos = models.PositiveSmallIntegerField(default=0)
    envios = models.PositiveSmallIntegerField(default=1)
    creado = models.DateTimeField(auto_now_add=True)
    enviado_en = models.DateTimeField()
    expira = models.DateTimeField()
    usado = models.BooleanField(default=False)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=500, blank=True)

    class Meta:
        db_table = "desafio_login"
        ordering = ["-creado"]


class TipoEnlace(models.TextChoices):
    RECUPERACION = "recuperacion", "Recuperar contraseña"
    INVITACION = "invitacion", "Invitación a crear la contraseña"


class RecuperacionPassword(models.Model):
    """
    Enlace de un solo uso para fijar la contraseña del panel (`{PANEL_BASE_URL}/restablecer/<token>`). Solo se
    guarda el HMAC del token. `tipo`: recuperar la contraseña o invitación de un usuario nuevo (más validez).
    """
    tipo = models.CharField(max_length=12, choices=TipoEnlace.choices, default=TipoEnlace.RECUPERACION)
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                related_name="recuperaciones_password")
    token_hash = models.CharField(max_length=64, unique=True)
    creado = models.DateTimeField(auto_now_add=True)
    expira = models.DateTimeField()
    usado = models.DateTimeField(null=True, blank=True, help_text="Usado o reemplazado por un enlace nuevo")
    ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        db_table = "recuperacion_password"
        ordering = ["-creado"]


class Rol(models.TextChoices):
    """
    Rol de un USUARIO del panel (`rol_usuario`). Qué puede cada uno: `security/permissions.py`. No confundir
    `Rol.CLIENTE` con `ClienteApi` (aplicación sin usuario que usa AUTH TOKEN + SECRET TOKEN).
    """
    SUPERADMIN = "superadmin", "Superadministrador"  # Prime Code: equivale a is_superuser, no se guarda aquí
    ADMINISTRADOR = "administrador", "Administrador"  # opera todos los quinceaños
    PLANNER = "planner", "Planner"  # organiza varios quinceaños (`Evento.planner`)
    ANFITRION = "anfitrion", "Anfitrión"  # la familia: un solo quinceaños (`Evento.anfitrion`)
    # Valor anterior a los dos de arriba: ya no se asigna, y sigue siendo de solo lectura hasta que
    # `manage.py convertir_clientes` lo pase a anfitrión
    CLIENTE = "cliente", "Cliente (solo lectura)"


class PerfilSeguridad(models.Model):
    """
    Datos de seguridad por usuario del panel (1:1, se crea al primer uso con `perfil_seguridad_de`).
    `dos_pasos_activo`: el usuario activó la verificación en dos pasos (el login la pide también si el entorno
    la impone con `AUTH_2FA_ACTIVO`). Solo se activa tras comprobar un código enviado a su correo.
    `rol`: un superusuario es superadmin sin importar este campo (`rol_usuario`). Por defecto, el que menos puede: un
    usuario creado sin decir su rol (p. ej. en el admin de Django) no ve ningún quinceaños.
    """
    usuario = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                   related_name="perfil_seguridad")
    dos_pasos_activo = models.BooleanField(default=False)
    password_cambiada_en = models.DateTimeField(null=True, blank=True)
    rol = models.CharField(max_length=15, default=Rol.ANFITRION,
                           choices=[(r.value, r.label) for r in Rol if r != Rol.SUPERADMIN])
    creado_por = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="usuarios_creados", help_text="Quién lo dio de alta en el panel")

    class Meta:
        db_table = "perfil_seguridad"

    def __str__(self):
        return f"Seguridad de {self.usuario}"


def _autenticado(user) -> bool:
    return bool(user is not None and getattr(user, "is_authenticated", False) and getattr(user, "pk", None))


def perfil_seguridad_de(user) -> "PerfilSeguridad":
    """Perfil del usuario (se crea al primer uso). Nunca crea una fila para un usuario no autenticado."""
    if not _autenticado(user):
        raise ValueError("perfil_seguridad_de: el usuario no está autenticado.")
    perfil, _ = PerfilSeguridad.objects.get_or_create(usuario=user)
    return perfil


def rol_usuario(user) -> str:
    """"superadmin" (is_superuser), o el `rol` de su perfil ("anfitrion" por defecto).
    Usuario anónimo (API abierta con `API_REQUIERE_TOKEN=False`, sin Bearer) → "" (ningún rol: sin permiso)."""
    if not _autenticado(user):
        return ""
    if user.is_superuser:
        return Rol.SUPERADMIN
    return perfil_seguridad_de(user).rol


class CodigoDosPasos(models.Model):
    """Código de 6 dígitos para activar la verificación en dos pasos desde "Mi cuenta" (solo su HMAC)."""
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="codigos_dos_pasos")
    codigo_hash = models.CharField(max_length=64)
    destino = models.EmailField(help_text="Correo al que se envió; si el usuario lo cambia, el código deja de servir")
    intentos = models.PositiveSmallIntegerField(default=0)
    creado = models.DateTimeField(auto_now_add=True)
    expira = models.DateTimeField()
    usado = models.BooleanField(default=False, help_text="Usado, agotado o reemplazado por uno nuevo")

    class Meta:
        db_table = "codigo_dos_pasos"
        ordering = ["-creado"]


class BusquedaSoporte(models.Model):
    """
    Quién buscó una referencia en todos los quinceaños (`soporte_service.buscar`), encontrara algo o no. Solo se agregan
    filas. `usuario` es PROTECT: borrarlo dejaría sin saber quién buscó (un usuario se desactiva, no se borra).
    """
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    referencia = models.CharField(max_length=2 * LARGO_REFERENCIA + 1)  # ya normalizada: `KX7M` o `KX7M-4F2K`
    encontrada = models.BooleanField()
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "busqueda_soporte"
        ordering = ["-pk"]
