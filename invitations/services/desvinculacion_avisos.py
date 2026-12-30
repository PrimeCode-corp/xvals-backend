"""
Correos de la solicitud de desvinculación: al planner (nueva), a los administradores (reportada) y al anfitrión (resultado).
Salen tras confirmarse la transacción y en segundo plano: un fallo solo queda en el log, el panel muestra lo mismo.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string

from api.models import Rol
from messaging.services.correo_transporte import enviar_correo_simple, obtener_credenciales
from security.services.login_service import _en_segundo_plano

logger = logging.getLogger(__name__)


def solicitada(solicitud) -> None:
    _avisar([solicitud.planner], solicitud, "Solicitud de desvinculación",
            f"{_nombre(solicitud.anfitrion)} pidió desvincularse de ti. Entra al panel para desvincularlo o rechazar la "
            "solicitud.", solicitud.motivo)


def reportada(solicitud) -> None:
    equipo = get_user_model().objects.filter(Q(is_superuser=True) | Q(perfil_seguridad__rol=Rol.ADMINISTRADOR))
    situacion = "rechazó" if solicitud.respuesta else "no ha atendido"
    _avisar(equipo, solicitud, "Solicitud de desvinculación reportada",
            f"{_nombre(solicitud.anfitrion)} reporta que su planner, {_nombre(solicitud.planner)}, {situacion} su solicitud "
            "para desvincularse. Entra al panel para resolverla.", solicitud.reporte)


def rechazada(solicitud, respuesta: str) -> None:
    quien = "Los administradores rechazaron" if solicitud.reportada_en else "Tu planner rechazó"
    _avisar([solicitud.anfitrion], solicitud, "Tu solicitud de desvinculación fue rechazada",
            f"{quien} tu solicitud para desvincularte de {_nombre(solicitud.planner)}.", respuesta)


def atendida(solicitud, evento) -> None:
    if evento.anfitrion_id != solicitud.anfitrion_id:  # solo el equipo puede, reasignándolo
        _avisar([solicitud.anfitrion], solicitud, "Tu solicitud de desvinculación se cerró",
                "Los administradores cambiaron el anfitrión de este quinceaños y ya no tienes acceso.")
        return
    if evento.planner_id is None:
        resultado = "Ahora lo administras tú."
    else:
        resultado = "Ahora lo organiza otro planner."
    _avisar([solicitud.anfitrion], solicitud, "Tu solicitud de desvinculación fue atendida",
            f"Ya no estás vinculado a {_nombre(solicitud.planner)}. {resultado}")


def _nombre(usuario) -> str:
    return (usuario.get_full_name() or usuario.get_username()) if usuario else "tu planner"


def _enlace(usuario, evento_id) -> str:
    """El quinceaños en el panel, o el panel sin más si quien recibe el correo ya no lo ve (se quedó sin él)."""
    from invitations.services.eventos_service import eventos_visibles  # ese módulo importa este
    ve = eventos_visibles(usuario).filter(pk=evento_id).exists()
    return f"{settings.PANEL_BASE_URL}/quinceanos/{evento_id}" if ve else settings.PANEL_BASE_URL


def _avisar(usuarios, solicitud, titulo: str, texto: str, cita: str = "") -> None:
    """Todo lo que toca la base se hace aquí; el hilo solo llama a Mailtrap."""
    quinceanera = " ".join(solicitud.evento.nombre_quinceanera.split())
    destinos = {u.email.strip().lower(): u for u in usuarios if u and u.is_active and u.email.strip()}
    if not destinos:
        logger.warning("Solicitud de desvinculación %s: nadie a quien avisar por correo", solicitud.pk)
        return
    credenciales, envios = obtener_credenciales(), []
    for usuario in destinos.values():
        contexto = {"titulo": titulo, "nombre": _nombre(usuario), "quinceanera": quinceanera, "texto": texto,
                    "cita": cita, "enlace": _enlace(usuario, solicitud.evento_id)}
        envios.append((usuario.pk, {
            "destino": usuario.email, "asunto": f"{titulo} — XV de {quinceanera}",
            "texto": render_to_string("emails/desvinculacion.txt", contexto),
            "html": render_to_string("emails/desvinculacion.html", contexto),
            "nombre": usuario.get_full_name(), "categoria": "desvinculacion", "credenciales": credenciales,
        }))
    transaction.on_commit(lambda: _en_segundo_plano(_enviar, envios))


def _enviar(envios: list) -> None:
    for usuario_id, envio in envios:
        resultado = enviar_correo_simple(**envio)
        if not resultado.get("success"):
            logger.warning("No se pudo avisar de la desvinculación (usuario %s): %s", usuario_id, resultado.get("error"))
