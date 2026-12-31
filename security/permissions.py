"""
Quién puede qué en el panel. Todo lo que depende del rol sale de `MATRIZ`, `ASIGNABLES` y `DUENOS_EDITABLES`.

- Sobre QUÉ quinceaños actúa cada uno lo decide `eventos_service.eventos_visibles`; aquí, qué puede hacer con ellos.
- Cada vista del panel declara su `area`. Sin área solo entran superadmin, administrador y un `ClienteApi` del panel.
"""
from enum import IntEnum, StrEnum

from django.conf import settings
from rest_framework.permissions import SAFE_METHODS, BasePermission

from api.models import Rol, rol_usuario

SIN_PERMISO = {"error": "No tienes permiso para esta acción.", "motivo": "sin_permiso"}


class Area(StrEnum):
    ESTADO = "estado"  # resumen del dashboard
    EVENTOS = "eventos"  # los datos del quinceaños (crear uno: `eventos_service.motivo_para_no_crear`)
    CONFIGURACION = "configuracion"
    INVITADOS = "invitados"
    INSCRIPCION = "inscripcion"  # registrar el "sí" por el invitado
    EXPORTACION = "exportacion"
    MESAS = "mesas"
    ASISTENCIA = "asistencia"
    ENVIOS = "envios"  # invitaciones (masivas o de a una), pedir y avisar datos; también el `avisar` de otras acciones
    INVITACION_MANUAL = "invitacion_manual"  # invitar desde el propio WhatsApp de quien opera el panel
    CHAT = "chat"
    ASISTENTE = "asistente"
    USUARIOS = "usuarios"


class Nivel(IntEnum):
    NADA = 0
    LEER = 1
    ESCRIBIR_SIN_PLANNER = 2  # escribe solo si el quinceaños no tiene planner; si lo tiene, lee
    ESCRIBIR = 3


# Los roles limitados. superadmin, administrador y las aplicaciones escriben en todas las áreas; lo que no está, NADA
MATRIZ = {
    Rol.PLANNER: {area: Nivel.ESCRIBIR for area in Area},
    Rol.ANFITRION: {
        Area.ESTADO: Nivel.LEER,
        Area.EVENTOS: Nivel.ESCRIBIR_SIN_PLANNER,
        Area.CONFIGURACION: Nivel.ESCRIBIR_SIN_PLANNER,
        Area.INVITADOS: Nivel.ESCRIBIR,
        Area.INSCRIPCION: Nivel.ESCRIBIR,
        Area.EXPORTACION: Nivel.ESCRIBIR,
        Area.MESAS: Nivel.ESCRIBIR,
        Area.ASISTENCIA: Nivel.ESCRIBIR,
        Area.INVITACION_MANUAL: Nivel.ESCRIBIR,
        Area.ENVIOS: Nivel.LEER,  # los envíos los gestionan el planner o el equipo (pedido del dueño)
    },
    Rol.CLIENTE: {area: Nivel.LEER for area in (Area.ESTADO, Area.EVENTOS, Area.CONFIGURACION, Area.INVITADOS,
                                                Area.MESAS, Area.ASISTENCIA, Area.ENVIOS)},
}
# Qué roles puede dar cada uno al crear un usuario (`cliente` ya no se da)
ASIGNABLES = {
    Rol.SUPERADMIN: (Rol.SUPERADMIN, Rol.ADMINISTRADOR, Rol.PLANNER, Rol.ANFITRION),
    Rol.ADMINISTRADOR: (Rol.PLANNER, Rol.ANFITRION),
    Rol.PLANNER: (Rol.ANFITRION,),  # solo para un quinceaños suyo
}
# Quién cambia el planner y el anfitrión de un quinceaños. `desvincular`: separarlos eligiendo cuál de los dos lo conserva
# (pedido del dueño). El anfitrión no puede: lo solicita, y si no le atienden lo reporta al equipo (pedido del dueño)
DUENOS_EDITABLES = {
    Rol.SUPERADMIN: ("asignar_planner", "asignar_anfitrion", "desvincular_anfitrion", "desvincular"),
    Rol.ADMINISTRADOR: ("asignar_planner", "asignar_anfitrion", "desvincular_anfitrion", "desvincular"),
    Rol.PLANNER: ("desvincular_anfitrion", "desvincular"),
    Rol.ANFITRION: ("solicitar_desvinculacion",),
}
EQUIPO = (Rol.SUPERADMIN, Rol.ADMINISTRADOR)  # también: quién desactiva a otro usuario, cierra sus sesiones y crea un
#                                               anfitrión sin quinceaños. Ven y restauran los
#                                               quinceaños y los invitados eliminados
APLICACION = "aplicacion"  # no es un rol: un `ClienteApi` con acceso al panel


def nivel(rol: str, area) -> Nivel:
    if rol in EQUIPO or rol == APLICACION:
        return Nivel.ESCRIBIR
    return MATRIZ.get(rol, {}).get(area, Nivel.NADA)


def puede_escribir(rol: str, area, evento) -> bool:
    """En ese quinceaños, que ya tiene que ser de los que ve (`eventos_visibles`)."""
    n = nivel(rol, area)
    return n == Nivel.ESCRIBIR or (n == Nivel.ESCRIBIR_SIN_PLANNER and evento.planner_id is None)


def _requiere_token() -> bool:
    return getattr(settings, "API_REQUIERE_TOKEN", True)


def _tipo_token(request):
    return request.auth.get("type") if isinstance(request.auth, dict) else None


class PermisoPanel(BasePermission):
    """
    Permiso por defecto: Bearer de un **usuario** del panel (login), o de un cliente de la API (`ClienteApi`,
    no confundir con el rol "cliente") con `acceso = "panel"`. Con `API_REQUIERE_TOKEN=False` (desarrollo) todo
    queda abierto, sin roles.

    Cada vista declara lo que la restringe (todo por defecto en False):
    - `solo_usuarios`: nunca con Bearer de `ClienteApi` (p. ej. gestión de usuarios).
    - `solo_superadmin`: solo el rol superadmin (credenciales de WABA y Mailtrap); implica `solo_usuarios`.
    - `area`: de qué trata (`Area`). Decide lo que pueden planner, anfitrión y cliente (`MATRIZ`); sin ella, nada.
    Superadmin todo; administrador todo menos `solo_superadmin`. Sin permiso: 403 `{error, motivo: "sin_permiso"}`.
    Aquí se mira el rol; si depende del quinceaños (`ESCRIBIR_SIN_PLANNER`), lo termina de decidir `VistaDeEvento`.
    """

    def has_permission(self, request, view):
        if not _requiere_token():
            return True
        tipo = _tipo_token(request)
        if tipo == "cliente":
            return (request.auth.get("acceso") == "panel" and not getattr(view, "solo_usuarios", False)
                    and not getattr(view, "solo_superadmin", False))
        user = request.user
        if not (user and user.is_authenticated and user.is_active and tipo == "access"):
            return False
        if puede_por_rol(rol_usuario(user), request.method, view):
            return True
        self.message = SIN_PERMISO
        return False


def puede_por_rol(rol: str, metodo: str, view) -> bool:
    """La regla por rol de `PermisoPanel` (la matriz endpoint × rol sale de aquí)."""
    if rol == Rol.SUPERADMIN:
        return True
    if getattr(view, "solo_superadmin", False):
        return False
    minimo = Nivel.LEER if metodo in SAFE_METHODS else Nivel.ESCRIBIR_SIN_PLANNER
    return nivel(rol, getattr(view, "area", None)) >= minimo


class PermisoCliente(BasePermission):
    """
    Endpoints de la invitación pública: Bearer de un cliente de la API (`/api/auth/token`) o de un usuario del
    panel con rol superadmin o administrador. Los demás roles → 403 `sin_permiso`: podrían disparar códigos OTP a
    los invitados de cualquier quinceaños. Sin Bearer → 401.
    """

    def has_permission(self, request, view):
        if not _requiere_token():
            return True
        tipo = _tipo_token(request)
        if tipo == "cliente":
            return True
        if tipo != "access" or not (request.user and request.user.is_active):
            return False
        if rol_usuario(request.user) in EQUIPO:
            return True
        self.message = SIN_PERMISO
        return False


def evento_de_credencial(request):
    """Id del quinceaños al que está atada la credencial que llama, o None si no lo está (o no es una credencial)."""
    return request.auth.get("evento") if _tipo_token(request) == "cliente" else None


class PermisoTarjeta(BasePermission):
    """
    Solo la credencial de un quinceaños, siempre, aunque `API_REQUIERE_TOKEN=False`: ella dice de cuál se habla. Sin
    Bearer → 401; una credencial global o un usuario → 403 `credencial_sin_evento`.
    """
    message = {"error": "Usa la credencial de un quinceaños.", "motivo": "credencial_sin_evento"}

    def has_permission(self, request, view):
        return evento_de_credencial(request) is not None


class PermisoUsuario(BasePermission):
    """
    "Mi cuenta": solo un Bearer de **usuario** del panel (`type: access`), siempre, aunque
    `API_REQUIERE_TOKEN=False`. Sin Bearer → 401; Bearer de cliente de la API → 403.
    """

    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.is_active and _tipo_token(request) == "access")
