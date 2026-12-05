"""
Gestión de usuarios del panel (`/api/usuarios/`) y alta por invitación de correo.

Roles (`Rol`, `rol_usuario`): superadmin (= is_superuser, Prime Code), administrador (quien alquila el servicio)
y cliente (solo lectura). No confundir el rol "cliente" con `ClienteApi` (aplicaciones con AUTH/SECRET TOKEN).

- superadmin ve y gestiona a todos y crea cualquier rol.
- administrador ve y gestiona solo a los clientes que él creó, y solo crea clientes; no cambia roles.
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
from django.template.loader import render_to_string
from django.utils import timezone

from api.models import (
    CodigoDosPasos, DesafioLogin, RecuperacionPassword, Rol, SesionPanel, TipoEnlace, perfil_seguridad_de,
    rol_usuario,
)
from security.services import cuenta_service, login_service
from common.services.utilidades import enmascarar_correo
from messaging.services.correo_transporte import enviar_correo_simple

logger = logging.getLogger(__name__)

SIN_PERMISO = {"error": "No tienes permiso para esta acción.", "motivo": "sin_permiso"}
ROLES = (Rol.SUPERADMIN, Rol.ADMINISTRADOR, Rol.CLIENTE)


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
    if rol not in (Rol.SUPERADMIN, Rol.ADMINISTRADOR):
        raise UsuarioError(403, SIN_PERMISO)
    return rol


def visibles(actor):
    """superadmin: todos; administrador: los clientes que él creó."""
    User = get_user_model()
    if _exigir_gestor(actor) == Rol.SUPERADMIN:
        return User.objects.all()
    return User.objects.filter(is_superuser=False, perfil_seguridad__rol=Rol.CLIENTE,
                               perfil_seguridad__creado_por=actor)


def _objetivo(actor, usuario_id: int):
    user = visibles(actor).filter(pk=usuario_id).first()
    if not user:
        raise UsuarioError(404, {"error": "El usuario no existe."})
    return user


def estado(user) -> str:
    if not user.is_active:
        return "desactivado"
    return "activo" if user.has_usable_password() else "invitado"


def datos_usuario(user, actor) -> dict:
    perfil = perfil_seguridad_de(user)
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
        "es_yo": es_yo,
        # Lo propio se edita en /api/cuenta/; lo ajeno solo si lo ve (superadmin: todos; administrador: sus clientes)
        "puede_editar": not es_yo and visibles(actor).filter(pk=user.pk).exists(),
    }


def listar(actor) -> list:
    return [datos_usuario(u, actor) for u in visibles(actor).select_related("perfil_seguridad__creado_por")
            .order_by("-date_joined", "-pk")]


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

def crear(actor, datos: dict) -> dict:
    """201 {...USUARIO, invitacion: {enviada, destino}}. administrador solo crea clientes (403 `rol_no_permitido`)."""
    rol_actor = _exigir_gestor(actor)
    rol = str(datos.get("rol") or "").strip()
    errores = {}
    if rol not in ROLES:
        errores["rol"] = ["Elige superadmin, administrador o cliente."]
    elif rol_actor != Rol.SUPERADMIN and rol != Rol.CLIENTE:
        raise UsuarioError(403, {"error": "Solo puedes crear usuarios cliente.", "motivo": "rol_no_permitido"})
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
    invitacion = _enviar_invitacion(user, actor)
    return {**datos_usuario(user, actor), "invitacion": invitacion}


def _quedaria_sin_superadmin(user) -> bool:
    return not get_user_model().objects.filter(is_superuser=True, is_active=True).exclude(pk=user.pk).exists()


def actualizar(actor, usuario_id: int, datos: dict) -> dict:
    """PATCH {nombres?, apellidos?, email?, rol?, activo?} → USUARIO."""
    rol_actor = _exigir_gestor(actor)
    user = _objetivo(actor, usuario_id)
    rol_actual = rol_usuario(user)
    es_yo = user.pk == actor.pk

    rol_nuevo = str(datos["rol"]).strip() if "rol" in datos else rol_actual
    activo = datos["activo"] if "activo" in datos else user.is_active
    if isinstance(activo, str):
        activo = activo.strip().lower() in ("true", "1", "si", "sí", "on")
    activo = bool(activo)
    email = str(datos["email"]).strip() if "email" in datos else user.email

    errores = {}
    if rol_nuevo not in ROLES:
        errores["rol"] = ["Elige superadmin, administrador o cliente."]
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
    return datos_usuario(user, actor)


def cerrar_sesiones(actor, usuario_id: int, sid=None) -> dict:
    """Cierra las sesiones del usuario (si es el propio, todas menos la actual)."""
    user = _objetivo(actor, usuario_id)
    return {"cerradas": _revocar_sesiones(user, excepto_sid=sid if user.pk == actor.pk else None)}
