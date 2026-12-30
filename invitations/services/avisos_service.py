"""
Avisos del panel al invitado: "invitación cancelada" y "datos actualizados", solo por correo. No registran `Envio`. Llamar
después del commit: hacen peticiones a Mailtrap. Un fallo de envío nunca lanza: se cuenta en `fallidos`.
"""
import logging
from time import monotonic

from api.models import (
    Canal, Envio, EstadoEnvio, EstadoInvitado, InvitacionManual, Invitado, RespuestaInvitado, TipoDocumento,
    configuracion_panel,
)
from common.services.utilidades import enmascarar_documento, normalizar_telefono_e164
from invitations.services.salida import bloqueo_de_salida
from invitations.services.enlaces import enlace_completar_datos, enlace_confirmar
from invitations.services.invitacion_service import SIN_DATO, pases_extra
from invitations.services.mailtrap_service import (
    NOMBRE_QUINCEANERA_DEFECTO, construir_contenido_datos_actualizados, construir_contenido_invitacion_cancelada,
)
from messaging.services.correo_transporte import enviar_correo_simple

logger = logging.getLogger(__name__)

# gunicorn corta la petición a los 60 s (`railway.json`). Un intento puede tardar ~30 s: el `timeout=15` de
# Mailtrap vale por separado para conectar y para leer. Pasados estos segundos no se empieza ningún intento más.
SEGUNDOS_PARA_INTENTAR = 25
SIN_TIEMPO = {"success": False, "error": "No se alcanzó a enviar el aviso: se agotó el tiempo.", "code": "SIN_TIEMPO"}
ENVIOS_EXITOSOS = (EstadoEnvio.ENVIADO, EstadoEnvio.ENTREGADO, EstadoEnvio.LEIDO)


class AvisoError(Exception):
    """Petición no válida (400)."""

    def __init__(self, data: dict):
        super().__init__(str(data))
        self.data = data


def _celular(telefono: str) -> str:
    """'+51987654321' → '+51 987 654 321' (otros países, en E.164)."""
    numero = normalizar_telefono_e164(telefono)
    if numero.startswith("+51") and len(numero) == 12:
        return f"+51 {numero[3:6]} {numero[6:9]} {numero[9:]}"
    return numero


def resumen_aviso(invitado: Invitado) -> dict:
    """
    Contexto de los dos correos. Ninguno queda vacío: un dato vacío o inactivo
    en Ajustes sale como "—". El documento va enmascarado.
    """
    config = configuracion_panel(invitado.evento_id)
    evento = invitado.evento
    # Con la invitación bloqueada por datos incompletos, /datos es la única página que le abre
    bloqueada = config.invitacion_bloqueada(invitado)
    # Todos los nombres + apellido paterno (pedido del dueño; `nombre_saludo` solo usa el primer nombre)
    saludo = " ".join(p for p in (invitado.nombres, invitado.ap_paterno) if p) or invitado.saludo
    resumen = {
        "quinceanera": (evento.nombre_quinceanera if evento else None) or NOMBRE_QUINCEANERA_DEFECTO,
        "saludo": saludo,
        "nombre_completo": config.nombre_visible(invitado) or SIN_DATO,
        "dni": (enmascarar_documento(invitado.documento) if config.activo("dni") else None) or SIN_DATO,
        "celular": _celular(invitado.telefono) or SIN_DATO,
        "correo": (invitado.correo or "").strip() or SIN_DATO,
        "pases_extra": str(pases_extra(invitado)),
        "enlace": enlace_completar_datos(invitado) if bloqueada else enlace_confirmar(invitado),
    }
    etiqueta = "DNI" if invitado.tipo_doc == TipoDocumento.DNI else "Documento"
    resumen["datos"] = [("Nombre", resumen["nombre_completo"]), (etiqueta, resumen["dni"]),
                        ("Celular", resumen["celular"]), ("Correo", resumen["correo"]),
                        ("Pases extra", resumen["pases_extra"])]
    return resumen


def validar_ids(ids) -> list:
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise AvisoError({"invitado_ids": "Envía `invitado_ids` con la lista de participantes."})
    return ids


def _enviar(invitado: Invitado, limite: float, categoria: str, construir_correo) -> dict:
    """Pasado `limite` (reloj `monotonic`) no lo intenta: `SIN_TIEMPO`."""
    if monotonic() > limite:
        return dict(SIN_TIEMPO)
    bloqueo = bloqueo_de_salida(invitado)
    if bloqueo:
        return bloqueo
    try:
        contenido = construir_correo(resumen_aviso(invitado))
        resultado = enviar_correo_simple(invitado.correo, contenido["subject"], contenido["text"],
                                         html=contenido["html"], nombre=invitado.nombre_completo, categoria=categoria)
    except Exception:  # un aviso nunca tumba la acción del panel
        logger.exception("Falló el aviso %s al invitado %s", categoria, invitado.pk)
        resultado = {"success": False, "error": "No se pudo enviar el aviso."}
    if not resultado.get("success"):
        logger.info("Aviso %s no enviado al invitado %s: %s", categoria, invitado.pk, resultado.get("error"))
    return resultado


def _avisar(invitados, omitidos: dict, categoria: str, construir_correo) -> dict:
    detalles, sin_contacto = [], 0
    limite = monotonic() + SEGUNDOS_PARA_INTENTAR
    for invitado in invitados:
        if not (invitado.correo or "").strip():
            sin_contacto += 1
            continue
        resultado = _enviar(invitado, limite, categoria, construir_correo)
        detalles.append({"invitado_id": invitado.id, "nombre": invitado.nombre_completo, "canal": Canal.CORREO,
                         "resultado": resultado})
    enviados = sum(bool(d["resultado"].get("success")) for d in detalles)
    return {
        "total_procesados": len(detalles),
        "enviados_exitosos": enviados,
        "fallidos": len(detalles) - enviados,
        "omitidos_sin_contacto": sin_contacto,
        "omitidos_sin_invitacion": 0,
        "omitidos_cancelados": 0,
        **omitidos,
        "canal": Canal.CORREO,
        "detalles": detalles,
    }


def avisar_cancelacion(invitados: list, omitidos_cancelados: int = 0) -> dict:
    """
    Avisa que su invitación se canceló. No a quien nunca la recibió (ningún `Envio` exitoso ni invitación a mano) ni respondió:
    no se le cancela algo que no conoce (`omitidos_sin_invitacion`). `omitidos_cancelados`: los que quien llama ya dejó fuera.
    """
    ids = [i.pk for i in invitados]
    enterados = set(Envio.objects.filter(invitado_id__in=ids, estado__in=ENVIOS_EXITOSOS)
                    .values_list("invitado_id", flat=True))
    enterados |= set(InvitacionManual.objects.filter(invitado_id__in=ids).values_list("invitado_id", flat=True))
    enterados |= set(RespuestaInvitado.objects.filter(invitado_id__in=ids).values_list("invitado_id", flat=True))
    destinatarios = [i for i in invitados if i.pk in enterados or i.respondido_en]
    return _avisar(destinatarios, {"omitidos_sin_invitacion": len(invitados) - len(destinatarios),
                                   "omitidos_cancelados": omitidos_cancelados},
                   "invitacion_cancelada", construir_contenido_invitacion_cancelada)


def avisar_datos(evento, ids: list) -> dict:
    """Envía sus datos actuales a los de ese evento. No a cancelados ni anulados: su enlace no abre (`omitidos_cancelados`)."""
    invitados = list(Invitado.objects.filter(evento=evento, pk__in=ids).select_related("evento").order_by("id"))
    vigentes = [i for i in invitados if i.activa and i.estado != EstadoInvitado.CANCELADO]
    return _avisar(vigentes, {"omitidos_cancelados": len(invitados) - len(vigentes)},
                   "datos_actualizados", construir_contenido_datos_actualizados)
