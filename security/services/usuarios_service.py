"""
Gestión de usuarios del panel (`/api/usuarios/`) y alta por invitación de correo.

Roles: `Rol`; quién crea a quién: `security.permissions.ASIGNABLES`. No confundir el rol "cliente" (el anterior a
planner y anfitrión, ya no se asigna) con `ClienteApi` (aplicaciones con AUTH/SECRET TOKEN).

- superadmin ve y gestiona a todos, y es el único que cambia roles.
- administrador ve y gestiona a planners, anfitriones y los clientes que queden.
- planner ve a los anfitriones de sus quinceaños y solo crea uno para un quinceaños suyo que no lo tenga. Corrige sus
  datos solo mientras no hayan creado su contraseña: con el correo de una cuenta activa podría tomarla (recuperación).
- El planner y el anfitrión de un quinceaños tienen siempre ese rol: para cambiárselo primero se les desasigna (409
  `usuario_con_eventos`).
- Nadie cambia su propio rol, se desactiva ni cambia su correo desde aquí (409 `propio_usuario`: lo suyo va en
  /api/cuenta/), y nunca queda el sistema sin un superadmin activo (409 `ultimo_superadmin`).
- Alta: el usuario se crea sin contraseña utilizable ("invitado") y recibe por correo un enlace de un solo uso
  (`RecuperacionPassword` con `tipo=invitacion`, `AUTH_INVITACION_HORAS`) a `{PANEL_BASE_URL}/restablecer/<token>`;
  al fijar su contraseña pasa a "activo". El envío es síncrono (quien crea necesita saber si salió).
- No hay borrado: se desactiva. Desactivar o cambiar el rol revoca todas sus sesiones.

Las funciones reciben al `actor` (nunca `request`) y lanzan `UsuarioError(status, data)`.
"""
import logging
import math
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from api.models import (
    CodigoDosPasos, DesafioLogin, Evento, PerfilSeguridad, RecuperacionPassword, Rol, SesionPanel, TipoEnlace,
    perfil_seguridad_de, rol_usuario,
)
from invitations.services import eventos_service
from security.permissions import ASIGNABLES, EQUIPO, SIN_PERMISO
from security.services import cuenta_service, login_service
from common.services.utilidades import enmascarar_correo
from messaging.services.correo_transporte import enviar_correo_simple

logger = logging.getLogger(__name__)

ROLES = ASIGNABLES[Rol.SUPERADMIN]  # los que existen hoy
MENSAJE_ROL = "Elige superadmin, administrador, planner o anfitrion."


class UsuarioError(Exception):
    def __init__(self, status: int, data: dict):
        super().__init__(data.get("error", ""))
        self.status = status
        self.data = data


def _cfg(nombre: str, defecto):
    return getattr(settings, nombre, defecto)


def _iso(fecha):
    return fecha.isoformat() if fecha else None


def _errores(errores: dict) -> UsuarioError:
    return UsuarioError(400, {"error": next(iter(errores.values()))[0], "errores": errores})


# --------------------------------------------------------------------------- Visibilidad

def _exigir_gestor(actor) -> str:
    rol = rol_usuario(actor)
    if rol not in ASIGNABLES:
        raise UsuarioError(403, SIN_PERMISO)
    return rol


def visibles(actor):
    """superadmin: todos; administrador: planners, anfitriones y clientes; planner: los anfitriones de sus eventos."""
    usuarios, rol = get_user_model().objects.all(), _exigir_gestor(actor)
    if rol == Rol.SUPERADMIN:
        return usuarios
    if rol == Rol.ADMINISTRADOR:
        return usuarios.filter(is_superuser=False,
                               perfil_seguridad__rol__in=(Rol.PLANNER, Rol.ANFITRION, Rol.CLIENTE))
    return usuarios.filter(is_superuser=False, perfil_seguridad__rol=Rol.ANFITRION, evento_propio__planner=actor)


def _objetivo(actor, usuario_id: int):
    user = visibles(actor).filter(pk=usuario_id).first()
    if not user:
        raise UsuarioError(404, {"error": "El usuario no existe."})
    return user


def estado(user) -> str:
    if not user.is_active:
        return "desactivado"
    return "activo" if user.has_usable_password() else "invitado"


def _puede_editar(rol_actor: str, user) -> bool:
    """A otro usuario que ya es visible para el actor."""
    return rol_actor != Rol.PLANNER or estado(user) == "invitado"


def datos_usuario(user, actor, rol_actor: str) -> dict:
    """`user`: visible para el actor (`visibles`)."""
    perfil = perfil_seguridad_de(user)
    evento = getattr(user, "evento_propio", None)
    creador = perfil.creado_por
    es_yo = user.pk == actor.pk
    return {
        "id": str(user.pk),
        "username": user.get_username(),
        "nombres": user.first_name,
        "apellidos": user.last_name,
        "name": user.get_full_name() or user.get_username(),
        "email": user.email,
        "rol": rol_usuario(user),
        "activo": user.is_active,
        "estado": estado(user),
        "fecha_registro": _iso(user.date_joined),
        "ultimo_acceso": _iso(user.last_login),
        "dos_pasos_activo": cuenta_service.dos_pasos(user)["activo"],
        "creado_por": {"id": str(creador.pk), "name": creador.get_full_name() or creador.get_username()}
        if creador else None,
        "evento": {"id": evento.pk, "nombre_quinceanera": evento.nombre_quinceanera} if evento else None,
        "es_yo": es_yo,
        # Lo propio se edita en /api/cuenta/
        "puede_editar": not es_yo and _puede_editar(rol_actor, user),
        "puede_desactivar": not es_yo and rol_actor in EQUIPO,  # y reactivar
        "puede_cerrar_sesiones": rol_actor in EQUIPO,
    }


def listar(actor) -> list:
    rol_actor = _exigir_gestor(actor)
    usuarios = visibles(actor).select_related("perfil_seguridad__creado_por", "evento_propio")
    return [datos_usuario(u, actor, rol_actor) for u in usuarios.order_by("-date_joined", "-pk")]


# --------------------------------------------------------------------------- Validaciones

def _validar_email(email: str, excluir_id=None) -> list:
    if not email:
        return ["El correo es obligatorio."]
    try:
        validate_email(email)
    except ValidationError:
        return ["Ingresa un correo válido."]
    if get_user_model().objects.filter(email__iexact=email).exclude(pk=excluir_id).exists():
        return ["Ese correo ya lo usa otra cuenta."]
    return []


def _validar_username(username: str) -> list:
    if not username:
        return ["El usuario es obligatorio."]
    if len(username) > 150:
        return ["Máximo 150 caracteres."]
    try:
        UnicodeUsernameValidator()(username)
    except ValidationError as exc:
        return list(exc.messages)
    User = get_user_model()
    if User.objects.filter(**{f"{User.USERNAME_FIELD}__iexact": username}).exists():
        return ["Ese usuario ya existe."]
    return []


def _texto(datos: dict, campo: str, errores: dict) -> str:
    valor = str(datos.get(campo) or "").strip()
    if len(valor) > 150:
        errores[campo] = ["Máximo 150 caracteres."]
    return valor


def _aplicar_rol(user, rol: str) -> list:
    """Fija el rol (superadmin ⇔ is_superuser + is_staff). Devuelve los campos del User a guardar."""
    es_super = rol == Rol.SUPERADMIN
    user.is_superuser = es_super
    user.is_staff = es_super
    if not es_super:
        perfil = perfil_seguridad_de(user)
        perfil.rol = rol
        perfil.save(update_fields=["rol"])
    return ["is_superuser", "is_staff"]


def _revocar_sesiones(user, excepto_sid=None) -> int:
    return (SesionPanel.objects.filter(usuario=user, revocado__isnull=True).exclude(pk=excepto_sid)
            .update(revocado=timezone.now()))


# --------------------------------------------------------------------------- Invitación

def _enviar_invitacion(user, actor) -> dict:
    """Crea un enlace de invitación nuevo (anula los anteriores) y lo envía. {enviada, destino}."""
    ahora = timezone.now()
    token = secrets.token_urlsafe(32)
    horas = _cfg("AUTH_INVITACION_HORAS", 72)
    with transaction.atomic():
        RecuperacionPassword.objects.filter(usuario=user, usado__isnull=True).update(usado=ahora)
        registro = RecuperacionPassword.objects.create(
            usuario=user, tipo=TipoEnlace.INVITACION, token_hash=login_service._hmac("recuperacion", token),
            expira=ahora + timedelta(hours=horas),
        )
    contexto = {
        "nombre": user.get_full_name() or user.get_username(),
        "usuario": user.get_username(),
        "invitado_por": actor.get_full_name() or actor.get_username(),
        "rol": Rol(rol_usuario(user)).label,
        "enlace": login_service.enlace_restablecer(token),
        "horas": horas,
    }
    resultado = enviar_correo_simple(
        user.email, "Te invitaron al panel de XVals",
        render_to_string("emails/invitacion_panel.txt", contexto),
        html=render_to_string("emails/invitacion_panel.html", contexto),
        nombre=user.get_full_name(), categoria="invitacion_panel",
    )
    enviada = bool(resultado.get("success"))
    if not enviada:
        # El enlace no llegó a nadie: se anula (el panel ofrece reenviar)
        logger.warning("No se pudo enviar la invitación al panel (usuario %s): %s", user.pk, resultado.get("error"))
        RecuperacionPassword.objects.filter(pk=registro.pk).update(usado=timezone.now())
    return {"enviada": enviada, "destino": enmascarar_correo(user.email)}


def reenviar_invitacion(actor, usuario_id: int) -> dict:
    """Solo para estado "invitado" (409 `ya_activo`); 429 si el último envío fue hace < `AUTH_RECUPERACION_ESPERA_SEGUNDOS`."""
    user = _objetivo(actor, usuario_id)
    if estado(user) != "invitado":
        raise UsuarioError(409, {"error": "Este usuario ya creó su contraseña o está desactivado.",
                                 "motivo": "ya_activo"})
    espera = _cfg("AUTH_RECUPERACION_ESPERA_SEGUNDOS", 60)
    ultimo = (RecuperacionPassword.objects.filter(usuario=user, tipo=TipoEnlace.INVITACION)
              .order_by("-creado").values_list("creado", flat=True).first())
    if ultimo and (desde := (timezone.now() - ultimo).total_seconds()) < espera:
        raise UsuarioError(429, {"error": "Espera unos segundos para reenviar la invitación.",
                                 "motivo": "demasiadas_solicitudes", "reintentar_en": math.ceil(espera - desde)})
    return _enviar_invitacion(user, actor)


# --------------------------------------------------------------------------- Alta, edición y sesiones

def _evento_para(actor, rol_actor: str, rol: str, valor, errores: dict):
    """El quinceaños del que será anfitrión el usuario nuevo, o None. 404 si el actor no lo ve."""
    valor = str(valor or "").strip()
    if valor and rol != Rol.ANFITRION:
        errores["evento"] = ["Solo un anfitrión se crea con su quinceaños."]
    elif valor:
        return eventos_service.resolver_evento(actor, valor)
    elif rol == Rol.ANFITRION and rol_actor not in EQUIPO:
        errores["evento"] = ["Elige el quinceaños del anfitrión."]
    return None


def crear(actor, datos: dict) -> dict:
    """
    201 {...USUARIO, invitacion: {enviada, destino}}. 403 `rol_no_permitido` si no puede dar ese rol (`ASIGNABLES`).
    `evento` (id): solo para un anfitrión, que queda como el de ese quinceaños; obligatorio si crea un planner. 409
    `evento_con_anfitrion` si ya tiene uno.
    """
    rol_actor = _exigir_gestor(actor)
    rol = str(datos.get("rol") or "").strip()
    errores = {}
    if rol not in ROLES:
        errores["rol"] = [MENSAJE_ROL]
    elif rol not in ASIGNABLES[rol_actor]:
        raise UsuarioError(403, {"error": "No puedes crear usuarios con ese rol.", "motivo": "rol_no_permitido"})
    evento = _evento_para(actor, rol_actor, rol, datos.get("evento"), errores)
    username = str(datos.get("username") or "").strip()
    email = str(datos.get("email") or "").strip()
    nombres = _texto(datos, "nombres", errores)
    apellidos = _texto(datos, "apellidos", errores)
    if (e := _validar_username(username)):
        errores["username"] = e
    if (e := _validar_email(email)):
        errores["email"] = e
    if errores:
        raise _errores(errores)

    User = get_user_model()
    with transaction.atomic():
        user = User(**{User.USERNAME_FIELD: username}, email=email, first_name=nombres, last_name=apellidos)
        user.set_unusable_password()
        user.save()
        _aplicar_rol(user, rol)
        user.save(update_fields=["is_superuser", "is_staff"])
        perfil = perfil_seguridad_de(user)
        perfil.creado_por = actor
        perfil.save(update_fields=["creado_por"])
        if evento:
            eventos_service.dar_anfitrion(evento, user, actor)
    invitacion = _enviar_invitacion(user, actor)
    return {**datos_usuario(user, actor, rol_actor), "invitacion": invitacion}


def _quedaria_sin_superadmin(user) -> bool:
    return not get_user_model().objects.filter(is_superuser=True, is_active=True).exclude(pk=user.pk).exists()


def actualizar(actor, usuario_id: int, datos: dict) -> dict:
    """PATCH {nombres?, apellidos?, email?, rol?, activo?} → USUARIO."""
    rol_actor = _exigir_gestor(actor)
    user = _objetivo(actor, usuario_id)
    rol_actual = rol_usuario(user)
    es_yo = user.pk == actor.pk
    if not _puede_editar(rol_actor, user) or ("activo" in datos and rol_actor not in EQUIPO):
        raise UsuarioError(403, SIN_PERMISO)

    rol_nuevo = str(datos["rol"]).strip() if "rol" in datos else rol_actual
    activo = datos["activo"] if "activo" in datos else user.is_active
    if isinstance(activo, str):
        activo = activo.strip().lower() in ("true", "1", "si", "sí", "on")
    activo = bool(activo)
    email = str(datos["email"]).strip() if "email" in datos else user.email

    errores = {}
    if rol_nuevo not in ROLES and rol_nuevo != rol_actual:
        errores["rol"] = [MENSAJE_ROL]
    elif rol_nuevo != rol_actual and rol_actor != Rol.SUPERADMIN:
        raise UsuarioError(403, {"error": "No puedes cambiar el rol de un usuario.", "motivo": "rol_no_permitido"})
    if es_yo and (rol_nuevo != rol_actual or not activo or email != user.email):
        raise UsuarioError(409, {"error": "Tus propios datos se cambian desde Mi cuenta.", "motivo": "propio_usuario"})
    nombres = _texto(datos, "nombres", errores) if "nombres" in datos else user.first_name
    apellidos = _texto(datos, "apellidos", errores) if "apellidos" in datos else user.last_name
    email_cambia = email != user.email
    if email_cambia and (e := _validar_email(email, excluir_id=user.pk)):
        errores["email"] = e
    if errores:
        raise _errores(errores)
    deja_de_ser_super = rol_actual == Rol.SUPERADMIN and (rol_nuevo != Rol.SUPERADMIN or not activo)
    if deja_de_ser_super and user.is_active and _quedaria_sin_superadmin(user):
        raise UsuarioError(409, {"error": "Debe quedar al menos un superadministrador activo.",
                                 "motivo": "ultimo_superadmin"})

    rol_cambia = rol_nuevo != rol_actual
    se_desactiva = user.is_active and not activo
    with transaction.atomic():
        if rol_cambia:
            # Con el usuario bloqueado: `eventos_service` también lo bloquea antes de darle un quinceaños
            get_user_model().objects.select_for_update().get(pk=user.pk)
            if Evento.objects.filter(Q(planner=user) | Q(anfitrion=user)).exists():
                raise UsuarioError(409, {"error": "Este usuario tiene quinceaños a su cargo: asígnalos a otra persona "
                                                  "antes de cambiar su rol.", "motivo": "usuario_con_eventos"})
        user.first_name, user.last_name, user.email, user.is_active = nombres, apellidos, email, activo
        campos = ["first_name", "last_name", "email", "is_active"]
        if rol_cambia:
            campos += _aplicar_rol(user, rol_nuevo)
        user.save(update_fields=campos)
        if rol_cambia or se_desactiva:
            _revocar_sesiones(user)
            DesafioLogin.objects.filter(usuario=user, usado=False).update(usado=True)
        if email_cambia:
            # Enlaces (invitación o recuperación) y códigos enviados al correo anterior dejan de servir
            RecuperacionPassword.objects.filter(usuario=user, usado__isnull=True).update(usado=timezone.now())
            CodigoDosPasos.objects.filter(usuario=user, usado=False).update(usado=True)
    return datos_usuario(user, actor, rol_actor)


def cerrar_sesiones(actor, usuario_id: int, sid=None) -> dict:
    """Cierra las sesiones del usuario (si es el propio, todas menos la actual)."""
    if _exigir_gestor(actor) not in EQUIPO:
        raise UsuarioError(403, SIN_PERMISO)
    user = _objetivo(actor, usuario_id)
    return {"cerradas": _revocar_sesiones(user, excepto_sid=sid if user.pk == actor.pk else None)}


# --------------------------------------------------------------------------- Conversión del rol cliente

@transaction.atomic
def convertir_clientes(aplicar: bool) -> dict:
    """
    Pasa el usuario con el rol anterior `cliente` a anfitrión del quinceaños que ya leía. Solo si no hay nada que
    elegir: un único cliente y un único quinceaños, sin anfitrión. Si no, no cambia nada (siguen leyendo como hasta
    ahora) y un superadmin lo resuelve en el panel: rol anfitrión en Usuarios y `anfitrion_id` en el quinceaños.
    Devuelve `{clientes, eventos, convertido: bool, motivo: str | None}`; repetirla es inocuo.
    """
    clientes = list(get_user_model().objects.select_for_update(of=("self",))
                    .filter(is_superuser=False, perfil_seguridad__rol=Rol.CLIENTE).order_by("pk"))
    eventos = list(Evento.todos.select_for_update().order_by("pk"))
    motivo = None
    if not clientes:
        motivo = "no hay usuarios cliente"
    elif len(clientes) > 1:
        motivo = "hay más de un usuario cliente y un quinceaños tiene un solo anfitrión"
    elif len(eventos) != 1:
        motivo = "no hay ningún quinceaños" if not eventos else "hay más de un quinceaños"
    elif eventos[0].eliminado_en is not None:
        motivo = "el quinceaños está eliminado"
    elif eventos[0].anfitrion_id is not None:
        motivo = "el quinceaños ya tiene un anfitrión"
    if motivo is None and aplicar:
        PerfilSeguridad.objects.filter(usuario=clientes[0]).update(rol=Rol.ANFITRION)
        eventos_service.dar_anfitrion(eventos[0], clientes[0])
        _revocar_sesiones(clientes[0])  # como todo cambio de rol: el panel lo lee al iniciar sesión
        logger.info("Usuario %s: de cliente a anfitrión del evento %s", clientes[0].pk, eventos[0].pk)
    return {"clientes": clientes, "eventos": eventos, "convertido": motivo is None and aplicar, "motivo": motivo}
