"""
Invitar a mano: quien opera el panel manda el mensaje desde su propio WhatsApp (pedido del dueño), sin pasar por Meta ni
costar nada. El backend arma el mensaje y el enlace `wa.me`; después el panel registra la marca (`InvitacionManual`).
"""
import re
from urllib.parse import quote

from api.models import TELEFONO_E164, EstadoInvitado, InvitacionManual, configuracion_panel
from common.services.utilidades import normalizar_telefono_e164
from invitations.services.anonimizacion_service import exigir_con_datos
from invitations.services.enlaces import enlace_invitacion, error_sin_enlace
from invitations.services.invitacion_service import error_bloqueo
from invitations.services.mailtrap_service import NOMBRE_QUINCEANERA_DEFECTO
from invitations.services.waba_service import nombre_saludo

TEXTO = (
    "Hola, {saludo} ✨\n\n"
    "*{quinceanera}* está por cumplir quince años y quiere que seas parte de su cuento. 👑🌸\n\n"
    "Confirma tu asistencia en tu invitación:\n{enlace}\n\n"
    "_Este enlace es personal: por favor, no lo compartas._"
)

# Lo lee quien opera el panel; al invitado le habla `invitacion_service.MENSAJE_BLOQUEO`
MENSAJE_FALTAN_DATOS = "Al invitado le faltan datos: no se le puede invitar hasta que estén completos."


class NoInvitableError(Exception):
    """No se le puede invitar ahora (409)."""

    def __init__(self, data: dict):
        super().__init__(data["error"])
        self.data = data


def exigir_invitable(invitado) -> None:
    """
    409 `cancelado` (también anulada), `enlace_no_disponible` (la tarjeta no está publicada o se retiró) o
    `datos_incompletos` (aviso "Faltan datos"): no se le invita, ni por correo ni a mano, hasta que se resuelva. Antes que
    ellos, `invitado_anonimizado` (`EventoError`): ese no se resuelve.
    """
    exigir_con_datos(invitado)
    if not invitado.activa or invitado.estado == EstadoInvitado.CANCELADO:
        raise NoInvitableError({"motivo": "cancelado",
                                "error": "La invitación está cancelada: reactívala para enviarla."})
    sin_enlace = invitado.evento and error_sin_enlace(invitado.evento)
    if sin_enlace:
        raise NoInvitableError(sin_enlace)
    faltantes = configuracion_panel(invitado.evento_id).datos_faltantes_panel(invitado)
    if faltantes:
        raise NoInvitableError({**error_bloqueo(faltantes), "error": MENSAJE_FALTAN_DATOS})


def mensaje(invitado) -> dict:
    """`{telefono, texto, enlace, url}` para abrir WhatsApp con el mensaje escrito. 409 si no se le puede invitar."""
    exigir_invitable(invitado)
    telefono = normalizar_telefono_e164(invitado.telefono)
    if not re.match(TELEFONO_E164, telefono):
        raise NoInvitableError({"motivo": "sin_telefono",
                                "error": "El invitado no tiene un celular válido registrado."})
    numero, enlace = telefono.lstrip("+"), enlace_invitacion(invitado)
    evento = invitado.evento
    texto = TEXTO.format(saludo=nombre_saludo(invitado), enlace=enlace,
                         quinceanera=(evento and evento.nombre_quinceanera) or NOMBRE_QUINCEANERA_DEFECTO)
    return {"telefono": numero, "texto": texto, "enlace": enlace,
            "url": f"https://wa.me/{numero}?text={quote(texto, safe='')}"}


def registrar(invitado, usuario=None) -> None:
    """Deja la marca. `usuario`: None si llama una aplicación."""
    mensaje(invitado)  # mismas condiciones que para abrirlo
    InvitacionManual.objects.create(invitado=invitado, registrada_por=usuario)
