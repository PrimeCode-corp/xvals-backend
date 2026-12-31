"""
Los quinceaños (`Evento`) y quién ve cada uno (`/api/eventos/` y el parámetro `?evento=<id>` del panel).

- `eventos_visibles(actor)` es la ÚNICA regla de alcance: todo queryset del panel (invitados, mesas, envíos,
  configuración) parte de ella. Lo ajeno responde lo mismo que lo inexistente (404). Qué puede hacer cada rol con lo
  que ve está en `security/permissions.py`; `exigir_escritura` lo aplica a un evento y `permisos` se lo cuenta al panel.
- Dueños: `planner` y `anfitrion` se cambian solo con `planner_id` / `anfitrion_id` y según `DUENOS_EDITABLES`. Un
  anfitrión tiene un solo evento (lo garantiza la base: `Evento.anfitrion` es único) y un evento, un solo anfitrión.
- `resolver_evento(actor, valor)`: el evento con el que se trabaja. Sin `valor` sirve si solo hay uno visible.
- Cupo: un planner tiene hasta `EVENTOS_POR_PLANNER` eventos, activos o finalizados (pedido del dueño): finalizar uno
  no libera lugar, hay que eliminarlo.
- Cualquier anfitrión sin evento puede crear el suyo, sin importar quién dio de alta su cuenta.
- Eliminar es lógico, también con el evento vacío (pedido del dueño): `Evento.objects` deja de verlo, no ocupa cupo, su
  anfitrión queda libre y los enlaces de sus invitados dan 404. Nada se borra; el equipo puede restaurarlo.

`actor` es el usuario del panel, `APLICACION` (un `ClienteApi` con acceso al panel) o None (nadie: no ve nada). `rol`
es lo que devuelve `rol_de(actor)`.
"""
import logging
import secrets

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.utils import timezone
from django.utils.text import slugify

from api.models import (
    ConfiguracionPanel, EstadoInvitado, EstadoSolicitud, Evento, FormatoEnlace, Rol, SolicitudDesvinculacion,
    rol_usuario,
)
from invitations.services import desvinculacion_avisos
from security.permissions import (
    APLICACION, ASIGNABLES, DUENOS_EDITABLES, EQUIPO, SIN_PERMISO, Area, Nivel, nivel, puede_escribir,
)

MAX_EVENTOS = 500  # tope de la lista (`GET /api/eventos/` no pagina)
MAX_ID = 2 ** 63 - 1
logger = logging.getLogger(__name__)


class EventoError(Exception):
    """Error de dominio: la view responde `status` con `data` (`{error, motivo}`)."""

    def __init__(self, status: int, data: dict):
        super().__init__(data["error"])
        self.status = status
        self.data = data


# --------------------------------------------------------------------------- Alcance

def rol_de(actor) -> str:
    return APLICACION if actor is APLICACION else rol_usuario(actor)


def eventos_visibles(actor):
    """superadmin, administrador y aplicaciones: todos. planner: los que organiza. anfitrion: el suyo."""
    rol = rol_de(actor)
    if rol in EQUIPO or rol == APLICACION:
        return Evento.objects.all()
    if rol == Rol.PLANNER:
        return Evento.objects.filter(planner=actor)
    if rol == Rol.ANFITRION:
        return Evento.objects.filter(anfitrion=actor)
    if rol == Rol.CLIENTE:
        # Rol anterior, sin evento asignado: leía el único que había. Conserva ese, el más antiguo y solo mientras no
        # tenga dueño; nunca ve los que se creen después. Se retira con el rol
        # (contando los eliminados: que falte el suyo no le abre otro)
        antiguo = Evento.todos.order_by("pk").values("pk")[:1]
        return Evento.objects.filter(pk__in=antiguo, planner=None, anfitrion=None)
    return Evento.objects.none()


def exigir_escritura(rol: str, area, evento) -> None:
    """403 `evento_con_planner` si lo impide que el evento tenga planner; 403 `sin_permiso` si es por su rol."""
    if puede_escribir(rol, area, evento):
        return
    if nivel(rol, area) == Nivel.ESCRIBIR_SIN_PLANNER:
        raise EventoError(403, {"error": "Este quinceaños lo administra tu planner: pídele el cambio.",
                                "motivo": "evento_con_planner"})
    raise EventoError(403, SIN_PERMISO)


def solicitud_vigente(evento):
    """La última `SolicitudDesvinculacion` entre sus dueños actuales, o None. Sin consulta si viene de `_con_solicitudes`."""
    if None in (evento.planner_id, evento.anfitrion_id):
        return None
    filas = getattr(evento, "solicitudes_recientes", None)
    if filas is None:
        filas = evento.solicitudes_desvinculacion.order_by("-pk")
    ultima = next((s for s in filas if (s.planner_id, s.anfitrion_id) == (evento.planner_id, evento.anfitrion_id)), None)
    return None if ultima is None or ultima.estado == EstadoSolicitud.ATENDIDA else ultima


def solicitud_viva(solicitud) -> bool:
    """
    Si la solicitud del anfitrión sigue abierta o aún puede reportarla: entonces, al separarse, el quinceaños es para él
    (pedido del dueño). Deja de estarlo cuando el equipo rechaza el reporte. `solicitud`: la de `solicitud_vigente`.
    """
    return solicitud is not None and (solicitud.estado != EstadoSolicitud.RECHAZADA or solicitud.reportada_en is None)


def _para_el_anfitrion() -> EventoError:
    return EventoError(409, {"error": "El anfitrión pidió desvincularse: el quinceaños se queda con él.",
                             "motivo": "solicitud_del_anfitrion"})


def _impide_eliminar(rol: str, solicitud) -> bool:
    """Eliminarlo dejaría al anfitrión sin el quinceaños que pidió (pedido del dueño). El equipo sí puede: lo restaura."""
    return rol == Rol.PLANNER and solicitud_viva(solicitud)


def permisos_desvinculacion(rol: str, evento, solicitud) -> dict:
    """Qué puede hacer quien llama con la solicitud (`desvinculacion_service`). La rechaza el planner; reportada, el equipo."""
    duenos, estado = DUENOS_EDITABLES.get(rol, ()), solicitud and solicitud.estado
    pide = "solicitar_desvinculacion" in duenos and None not in (evento.planner_id, evento.anfitrion_id)
    return {
        "solicitar_desvinculacion": pide and estado in (None, EstadoSolicitud.RECHAZADA),
        "reportar_desvinculacion": pide and solicitud is not None and solicitud.reportada_en is None,
        "rechazar_desvinculacion": (estado == EstadoSolicitud.PENDIENTE and rol == Rol.PLANNER) or (
            estado == EstadoSolicitud.REPORTADA and rol in EQUIPO),
    }


def permisos(rol: str, evento) -> dict:
    """Lo que quien llama puede hacer en ese evento (que ya ve), para que el panel no repita las reglas."""
    def escribe(area):
        return puede_escribir(rol, area, evento)

    duenos, solicitud = DUENOS_EDITABLES.get(rol, ()), solicitud_vigente(evento)
    desvincula = "desvincular" in duenos and None not in (evento.planner_id, evento.anfitrion_id)
    return {
        "editar": escribe(Area.EVENTOS),
        "eliminar": escribe(Area.EVENTOS) and not _impide_eliminar(rol, solicitud),
        "configurar": escribe(Area.CONFIGURACION),
        "gestionar_invitados": escribe(Area.INVITADOS),
        "gestionar_mesas": escribe(Area.MESAS),
        "registrar_asistencia": escribe(Area.ASISTENCIA),
        "restaurar_invitados": rol in EQUIPO,  # verlos eliminados y restaurarlos (`eliminados_service`)
        "gestionar_invitacion_web": rol in EQUIPO,  # publicar o retirar su tarjeta (`cambiar_invitacion_web`)
        "gestionar_credencial": rol in EQUIPO,  # la que usa su tarjeta (`credencial_service`)
        "exportar": nivel(rol, Area.EXPORTACION) >= Nivel.LEER,
        "ver_envios": nivel(rol, Area.ENVIOS) >= Nivel.LEER,
        "enviar": escribe(Area.ENVIOS),
        "invitar_manual": escribe(Area.INVITACION_MANUAL),
        "chat": escribe(Area.CHAT) and settings.CHAT_ACTIVO,
        "asistente": escribe(Area.ASISTENTE),
        "asignar_planner": "asignar_planner" in duenos,
        "asignar_anfitrion": "asignar_anfitrion" in duenos,
        "desvincular_anfitrion": "desvincular_anfitrion" in duenos and evento.anfitrion_id is not None and (
            "asignar_anfitrion" in duenos or not solicitud_viva(solicitud)),
        "desvincular": desvincula,
        "conservar_planner": desvincula and not solicitud_viva(solicitud),
        "crear_anfitrion": Rol.ANFITRION in ASIGNABLES.get(rol, ()) and evento.anfitrion_id is None,
        **permisos_desvinculacion(rol, evento, solicitud),
    }


def _no_encontrado() -> EventoError:
    return EventoError(404, {"error": "El quinceaños no existe.", "motivo": "evento_no_encontrado"})


def _bloquear_evento(pk) -> Evento:
    """Para cambiarlo, dentro de una transacción. 404 si lo eliminaron mientras tanto."""
    evento = Evento.objects.select_for_update().filter(pk=pk).first()
    if evento is None:
        raise _no_encontrado()
    return evento


def bloquear_visible(actor, evento_id) -> Evento:
    """El evento bloqueado, si quien llama lo ve. 404 también si dejó de ser suyo mientras esperaba."""
    evento = _bloquear_evento(resolver_evento(actor, evento_id).pk)
    resolver_evento(actor, evento_id)
    return evento


def _bloquear_para_escribir(actor, evento_id) -> Evento:
    """
    Como `bloquear_visible`, y además 403 si ya no puede editarlo. Lo que se comprobó antes del bloqueo pudo cambiar mientras
    esperaba: quien decide quién se queda un quinceaños lo repite aquí.
    """
    evento = bloquear_visible(actor, evento_id)
    exigir_escritura(rol_de(actor), Area.EVENTOS, evento)
    return evento


def resolver_evento(actor, valor=None) -> Evento:
    """404 `evento_no_encontrado` (inexistente, ajeno o mal escrito) | `sin_evento`; 400 `evento_requerido`."""
    visibles = eventos_visibles(actor)
    valor = str(valor or "").strip()
    if valor:
        es_id = valor.isascii() and valor.isdigit() and int(valor) <= MAX_ID
        evento = visibles.filter(pk=int(valor)).first() if es_id else None
        if evento is None:
            raise _no_encontrado()
        return evento
    candidatos = list(visibles.order_by("pk")[:2])
    if not candidatos:
        raise EventoError(404, {"error": "Aún no tienes ningún quinceaños.", "motivo": "sin_evento"})
    if len(candidatos) > 1:
        raise EventoError(400, {"error": "Elige con qué quinceaños quieres trabajar.", "motivo": "evento_requerido"})
    return candidatos[0]


# --------------------------------------------------------------------------- Lista, alta, edición y baja

def _con_datos(eventos):
    """Con su planner, su anfitrión y `total_invitados` (sin eliminados ni cancelados), en una sola consulta."""
    vigentes = Q(invitados__registro_activo=True) & ~Q(invitados__estado=EstadoInvitado.CANCELADO)
    return eventos.select_related("planner", "anfitrion").annotate(total_invitados=Count("invitados", filter=vigentes))


def _con_solicitudes(eventos):
    return eventos.prefetch_related(Prefetch("solicitudes_desvinculacion", to_attr="solicitudes_recientes",
                                             queryset=SolicitudDesvinculacion.objects.order_by("-pk")))


def listar(actor):
    return _con_solicitudes(_con_datos(eventos_visibles(actor))).order_by("-creado_en", "-pk")[:MAX_EVENTOS]


def obtener(actor, evento_id) -> Evento:
    return _con_solicitudes(_con_datos(Evento.objects.filter(pk=resolver_evento(actor, evento_id).pk))).get()


def _total(planner_id) -> int:
    return Evento.objects.filter(planner=planner_id).count()


def _bloquear_usuario(usuario_id):
    """
    Pone en fila dos altas o asignaciones simultáneas del mismo dueño (sin esto, las dos verían un lugar libre), y
    también el cambio de su rol (`usuarios_service.actualizar`).
    """
    return get_user_model().objects.select_for_update().filter(pk=usuario_id).first()


def _exigir_cupo(planner_id) -> None:
    """409 `limite_eventos` si el planner no puede tener otro evento. Dentro de una transacción."""
    if planner_id is None:
        return
    _bloquear_usuario(planner_id)
    limite = settings.EVENTOS_POR_PLANNER
    if _total(planner_id) >= limite:
        raise EventoError(409, {"error": f"Un planner puede tener hasta {limite} quinceaños. Elimina uno primero.",
                                "motivo": "limite_eventos"})


def _exigir_anfitrion_libre(anfitrion_id) -> None:
    """409 `anfitrion_con_evento` si ya tiene un quinceaños. Dentro de una transacción."""
    _bloquear_usuario(anfitrion_id)
    if Evento.objects.filter(anfitrion=anfitrion_id).exists():
        raise EventoError(409, {"error": "Este anfitrión ya tiene un quinceaños: solo puede tener uno.",
                                "motivo": "anfitrion_con_evento"})


def _exigir_rol(campo: str, usuario_id, rol: str) -> None:
    """400 si no es una cuenta de ese rol que pueda entrar. Con el usuario ya bloqueado."""
    user = _bloquear_usuario(usuario_id)
    if user is None or not user.is_active or rol_usuario(user) != rol:
        mensaje = f"Elige un {Rol(rol).label.lower()} con la cuenta habilitada."
        raise EventoError(400, {"error": mensaje, "errores": {campo: [mensaje]}})


def _sin_asignar() -> EventoError:
    return EventoError(403, {"error": "No puedes cambiar quién organiza este quinceaños ni su anfitrión.",
                             "motivo": "asignacion_no_permitida"})


def _asignar(rol: str, datos: dict, evento=None) -> None:
    """
    Valida los `planner_id` / `anfitrion_id` de `datos` que cambian algo (en el alta, los que no son null) y deja solo
    esos. El cupo del planner lo revisa quien llama.
    """
    puede = DUENOS_EDITABLES.get(rol, ())
    for campo, rol_dueno, accion in (("planner_id", Rol.PLANNER, "asignar_planner"),
                                     ("anfitrion_id", Rol.ANFITRION, "asignar_anfitrion")):
        if campo not in datos:
            continue
        nuevo = datos[campo]
        if nuevo == (getattr(evento, campo) if evento else None):
            del datos[campo]
            continue
        if accion not in puede and not (campo == "anfitrion_id" and nuevo is None and "desvincular_anfitrion" in puede):
            raise _sin_asignar()
        if nuevo is not None:
            _exigir_rol(campo, nuevo, rol_dueno)
            if campo == "anfitrion_id":
                _exigir_anfitrion_libre(nuevo)


def cuenta(actor) -> dict:
    """`eventos` de `/api/cuenta/`: si puede crear un quinceaños y, si no, el `motivo` que daría el alta."""
    rol = rol_de(actor)
    total = limite = motivo = None
    if rol == Rol.PLANNER:
        total, limite = _total(actor.pk), settings.EVENTOS_POR_PLANNER
        motivo = "limite_eventos" if total >= limite else None
    elif rol == Rol.ANFITRION:
        if Evento.objects.filter(anfitrion=actor).exists():
            motivo = "anfitrion_con_evento"
    elif nivel(rol, Area.EVENTOS) < Nivel.ESCRIBIR:
        motivo = "sin_permiso"
    return {"puede_crear": motivo is None, "motivo": motivo, "total": total, "limite": limite}


def _slug(nombre: str) -> str:
    return f"{slugify(nombre)[:60] or 'xv'}-{secrets.token_hex(4)}"


@transaction.atomic
def crear(actor, datos: dict) -> Evento:
    """
    `datos`: los campos ya validados por `EventoSerializer`. Nace con su configuración por defecto. El planner y el
    anfitrión que crean quedan como dueños; superadmin y administrador dicen cuáles (o ninguno).
    """
    rol, datos = rol_de(actor), dict(datos)
    if nivel(rol, Area.EVENTOS) < Nivel.ESCRIBIR_SIN_PLANNER:
        raise EventoError(403, SIN_PERMISO)
    _asignar(rol, datos)
    if rol == Rol.PLANNER:
        datos["planner_id"] = actor.pk
    elif rol == Rol.ANFITRION:
        _exigir_anfitrion_libre(actor.pk)
        datos["anfitrion_id"] = actor.pk
    _exigir_cupo(datos.get("planner_id"))
    evento = Evento.objects.create(slug=_slug(datos["nombre_quinceanera"]), formato_enlace=FormatoEnlace.UUID, **datos)
    ConfiguracionPanel.objects.create(evento=evento)
    return evento


@transaction.atomic
def actualizar(actor, evento: Evento, datos: dict) -> Evento:
    """404 si dejó de ser suyo; 403 si no puede editarlo o cambiar a esos dueños (`_asignar`)."""
    evento, rol, datos = _bloquear_para_escribir(actor, evento.pk), rol_de(actor), dict(datos)
    _asignar(rol, datos, evento)
    _exigir_cupo(datos.get("planner_id"))  # `_asignar` solo lo deja si cambia
    solicitud = solicitud_vigente(evento) if {"planner_id", "anfitrion_id"} & datos.keys() else None
    if solicitud_viva(solicitud) and "asignar_anfitrion" not in DUENOS_EDITABLES.get(rol, ()):
        raise _para_el_anfitrion()  # el planner quitándolo por aquí; el equipo sí reasigna lo que necesite
    if datos.get("yape_numero", evento.yape_numero) != evento.yape_numero:  # a dónde va el dinero: queda quién lo cambió
        logger.info("Evento %s: número de Yape cambiado por %s", evento.pk,
                    "una aplicación" if actor is APLICACION else f"el usuario {actor.pk}")
    for campo, valor in datos.items():
        setattr(evento, campo, valor)
    if datos:
        evento.save(update_fields=[*datos, "actualizado_en"])
    _atender(solicitud, evento, actor)
    return evento


def _atender(solicitud, evento: Evento, actor) -> None:
    """
    Sus dueños acaban de separarse, por el camino que sea: cierra la solicitud del anfitrión y le avisa. La que el equipo ya
    rechazó se queda así y sin correo: esta separación no la atiende.
    """
    if not solicitud_viva(solicitud):
        return
    solicitud.estado, solicitud.respondida_en = EstadoSolicitud.ATENDIDA, timezone.now()
    solicitud.respondida_por = None if actor is APLICACION else actor
    solicitud.save(update_fields=["estado", "respondida_en", "respondida_por"])
    desvinculacion_avisos.atendida(solicitud, evento)


CONSERVA = (Rol.PLANNER, Rol.ANFITRION)


@transaction.atomic
def desvincular(actor, evento_id, conserva: str) -> Evento:
    """
    Separa al planner y al anfitrión de un quinceaños: se queda con `conserva` y se quita al otro (pedido del dueño). Solo
    entre esos dos; a un tercero lo pasa el equipo con `planner_id` / `anfitrion_id`. 404 si no lo ve; 403
    `asignacion_no_permitida`; 409 `sin_vinculo` si no tiene a los dos, `anfitrion_no_disponible` si nadie podría abrirlo,
    `solicitud_del_anfitrion` si lo pidió él (`solicitud_viva`) y se le quiere dejar al planner.
    """
    evento = bloquear_visible(actor, evento_id)
    if "desvincular" not in DUENOS_EDITABLES.get(rol_de(actor), ()):
        raise _sin_asignar()
    if None in (evento.planner_id, evento.anfitrion_id):
        raise EventoError(409, {"error": "Este quinceaños no tiene un planner y un anfitrión que desvincular.",
                                "motivo": "sin_vinculo"})
    if conserva == Rol.ANFITRION:
        try:
            _exigir_rol("conserva", evento.anfitrion_id, Rol.ANFITRION)
        except EventoError:
            raise EventoError(409, {"error": "La cuenta del anfitrión no está habilitada: nadie podría abrir el "
                                             "quinceaños.", "motivo": "anfitrion_no_disponible"})
    solicitud = solicitud_vigente(evento)
    if conserva == Rol.PLANNER and solicitud_viva(solicitud):
        raise _para_el_anfitrion()
    quitado = "planner" if conserva == Rol.ANFITRION else "anfitrion"
    setattr(evento, quitado, None)
    evento.save(update_fields=[quitado, "actualizado_en"])
    _atender(solicitud, evento, actor)
    logger.info("Evento %s: %s quitó al %s", evento.pk, _quien(actor), quitado)
    return evento


def dar_anfitrion(evento: Evento, user, actor=None) -> None:
    """
    Un usuario recién creado (`usuarios_service.crear`) queda como anfitrión. 409 `evento_con_anfitrion`; 404 si dejó de ser
    de `actor`, quien lo crea (None: un comando, sin nadie que comprobar).
    """
    evento = _bloquear_evento(evento.pk) if actor is None else bloquear_visible(actor, evento.pk)
    if evento.anfitrion_id is not None:
        raise EventoError(409, {"error": "Este quinceaños ya tiene un anfitrión.", "motivo": "evento_con_anfitrion"})
    evento.anfitrion = user
    evento.save(update_fields=["anfitrion", "actualizado_en"])


@transaction.atomic
def eliminar(actor, evento: Evento) -> None:
    """
    Conserva todo; `restaurar` lo deshace. 404 si dejó de ser suyo; 403 si no puede editarlo; 409
    `solicitud_del_anfitrion` al planner si el anfitrión pidió separarse (`solicitud_viva`).
    """
    evento = _bloquear_para_escribir(actor, evento.pk)
    if _impide_eliminar(rol_de(actor), solicitud_vigente(evento)):
        raise EventoError(409, {"error": "No puedes eliminar este quinceaños: el anfitrión pidió desvincularse. Acepta su "
                                         "solicitud para dejárselo o acude a los administradores.",
                                "motivo": "solicitud_del_anfitrion"})
    evento.eliminado_en = timezone.now()
    evento.eliminado_por = None if actor is APLICACION else actor
    evento.anfitrion_al_eliminar_id, evento.anfitrion = evento.anfitrion_id, None
    evento.save(update_fields=["eliminado_en", "eliminado_por", "anfitrion_al_eliminar", "anfitrion", "actualizado_en"])
    logger.info("Evento %s eliminado por %s", evento.pk, _quien(actor))


@transaction.atomic
def cambiar_invitacion_web(actor, evento_id, estado: str) -> Evento:
    """Anota que la tarjeta se publicó o se retiró (`InvitacionWeb`): de cualquier estado a cualquier otro. 404 si no lo ve."""
    evento = bloquear_visible(actor, evento_id)
    if evento.invitacion_web != estado:
        logger.info("Evento %s: invitación web de %s a %s por %s", evento.pk, evento.invitacion_web, estado, _quien(actor))
        evento.invitacion_web = estado
        evento.save(update_fields=["invitacion_web", "actualizado_en"])
    return evento


def _quien(actor) -> str:
    return "una aplicación" if actor is APLICACION else f"el usuario {actor.pk}"


def listar_eliminados():
    return (_con_datos(Evento.todos.exclude(eliminado_en=None))
            .select_related("planner", "anfitrion_al_eliminar", "eliminado_por").order_by("-eliminado_en", "-pk")[:MAX_EVENTOS])


@transaction.atomic
def restaurar(actor, evento_id: int, datos: dict) -> Evento:
    """
    Vuelve con el planner y el anfitrión que tenía, o con los `planner_id` / `anfitrion_id` de `datos` (null = sin nadie).
    404 si no está eliminado. 409 `planner_no_disponible` | `anfitrion_no_disponible` si la cuenta que tenía ya no sirve
    (400 si es una elegida ahora), `limite_eventos` | `anfitrion_con_evento` si ya no le cabe.
    """
    evento = Evento.todos.select_for_update().filter(pk=evento_id).exclude(eliminado_en=None).first() \
        if evento_id <= MAX_ID else None
    if evento is None:
        raise _no_encontrado()
    duenos = {"planner_id": evento.planner_id, "anfitrion_id": evento.anfitrion_al_eliminar_id, **datos}
    for campo, rol_dueno in (("planner_id", Rol.PLANNER), ("anfitrion_id", Rol.ANFITRION)):
        if duenos[campo] is None:
            continue
        try:
            _exigir_rol(campo, duenos[campo], rol_dueno)
        except EventoError:
            if campo in datos:
                raise
            nombre = rol_dueno.label.lower()
            raise EventoError(409, {"error": f"La cuenta del {nombre} que tenía ya no está disponible: elige otra o "
                                             f"restáuralo sin {nombre}.", "motivo": f"{rol_dueno.value}_no_disponible"})
    _exigir_cupo(duenos["planner_id"])
    if duenos["anfitrion_id"] is not None:
        _exigir_anfitrion_libre(duenos["anfitrion_id"])
    evento.planner_id, evento.anfitrion_id = duenos["planner_id"], duenos["anfitrion_id"]
    evento.eliminado_en = evento.eliminado_por = evento.anfitrion_al_eliminar = None
    evento.save(update_fields=["planner", "anfitrion", "eliminado_en", "eliminado_por", "anfitrion_al_eliminar",
                               "actualizado_en"])
    logger.info("Evento %s restaurado por %s", evento.pk, _quien(actor))
    return evento
