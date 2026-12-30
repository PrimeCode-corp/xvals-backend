"""
Avisos del panel al invitado: "invitación cancelada" y "datos actualizados", por WhatsApp (plantillas de Meta) o correo.

`canal`: "auto" (el preferido del invitado o WhatsApp y, si falla, el otro), "correo" o "whatsapp" (solo ese). No
registran `Envio`. Llamar después del commit: hacen peticiones a Meta y Mailtrap. Un fallo de envío nunca lanza: se
cuenta en `fallidos`.
"""
import logging
from time import monotonic

from api.models import (
    Canal, Envio, EstadoEnvio, EstadoInvitado, Invitado, RespuestaInvitado, TipoDocumento, configuracion_panel,
    contacto_invitado,
)
from common.services.utilidades import enmascarar_documento, normalizar_telefono_e164
from invitations.services.salida import bloqueo_de_salida
from invitations.services.enlaces import SUFIJO_CONFIRMAR, SUFIJO_DATOS, enlace_completar_datos, enlace_confirmar
from invitations.services.invitacion_service import SIN_DATO, pases_extra
from invitations.services.mailtrap_service import (
    NOMBRE_QUINCEANERA_DEFECTO, construir_contenido_datos_actualizados, construir_contenido_invitacion_cancelada,
)
from invitations.services.waba_service import enviar_datos_actualizados_waba, enviar_invitacion_cancelada_waba
from messaging.services.correo_transporte import enviar_correo_simple

logger = logging.getLogger(__name__)

AUTO = "auto"
CANALES = (AUTO, Canal.CORREO, Canal.WHATSAPP)
# gunicorn corta la petición a los 60 s (`railway.json`). Un intento puede tardar ~30 s: el `timeout=15` de Meta y de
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
    Valores de los dos avisos (variables de Meta y contexto del correo). Ninguno queda vacío: un dato vacío o inactivo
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
        "sufijo": SUFIJO_DATOS if bloqueada else SUFIJO_CONFIRMAR,  # del botón de WhatsApp: "<token><sufijo>"
    }
    # En Meta la etiqueta "DNI" es fija; el correo sí puede decir el tipo de documento
    etiqueta = "DNI" if invitado.tipo_doc == TipoDocumento.DNI else "Documento"
    resumen["datos"] = [("Nombre", resumen["nombre_completo"]), (etiqueta, resumen["dni"]),
                        ("Celular", resumen["celular"]), ("Correo", resumen["correo"]),
                        ("Pases extra", resumen["pases_extra"])]
    return resumen


def validar_canal(valor) -> str:
    canal = str(valor or AUTO).strip().lower()
    if canal not in CANALES:
        raise AvisoError({"canal": f"Valor no válido. Usa: {', '.join(CANALES)}."})
    return canal


def validar_ids(ids) -> list:
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise AvisoError({"invitado_ids": "Envía `invitado_ids` con la lista de participantes."})
    return ids


def canales_aviso(invitado: Invitado, canal: str) -> list:
    """
    Canales a intentar, en orden. "auto": el preferido del invitado o, si no tiene, WhatsApp; después el otro. Un canal
    elegido va solo. Únicamente canales de los que tiene el dato.
    """
    if canal == AUTO:
        primero = invitado.canal_preferido or Canal.WHATSAPP
        orden = [primero] + [c for c in (Canal.WHATSAPP, Canal.CORREO) if c != primero]
    else:
        orden = [canal]
    return [c for c in orden if contacto_invitado(invitado, c)]


def _enviar(invitado: Invitado, canales: list, limite: float, categoria: str, enviar_waba, construir_correo) -> tuple:
    """
    Intenta los canales en orden hasta que uno salga. Devuelve `(último canal intentado, resultado)`. Pasado `limite`
    (reloj `monotonic`) no empieza otro intento: queda el resultado del anterior o, si no hubo, `SIN_TIEMPO`.
    """
    usado, resultado = canales[0], dict(SIN_TIEMPO)
    for canal in canales:
        if monotonic() > limite:
            break
        usado = canal
        bloqueo = bloqueo_de_salida(invitado)
        if bloqueo:
            return usado, bloqueo
        try:
            resumen = resumen_aviso(invitado)
            if canal == Canal.WHATSAPP:
                resultado = enviar_waba(invitado, resumen)
            else:
                contenido = construir_correo(resumen)
                resultado = enviar_correo_simple(invitado.correo, contenido["subject"], contenido["text"],
                                                 html=contenido["html"], nombre=invitado.nombre_completo,
                                                 categoria=categoria)
        except Exception:  # un aviso nunca tumba la acción del panel
            logger.exception("Falló el aviso %s al invitado %s (%s)", categoria, invitado.pk, canal)
            resultado = {"success": False, "error": "No se pudo enviar el aviso."}
        if resultado.get("success"):
            break
        logger.info("Aviso %s no enviado al invitado %s (%s): %s", categoria, invitado.pk, canal, resultado.get("error"))
    return usado, resultado


def _avisar(invitados, canal: str, omitidos: dict, *envio) -> dict:
    detalles, sin_contacto = [], 0
    limite = monotonic() + SEGUNDOS_PARA_INTENTAR
    for invitado in invitados:
        canales = canales_aviso(invitado, canal)
        if not canales:
            sin_contacto += 1
            continue
        usado, resultado = _enviar(invitado, canales, limite, *envio)
        detalles.append({"invitado_id": invitado.id, "nombre": invitado.nombre_completo, "canal": usado,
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
        "canal": canal,
        "detalles": detalles,
    }


def avisar_cancelacion(invitados: list, canal: str = AUTO, omitidos_cancelados: int = 0) -> dict:
    """
    Avisa que su invitación se canceló. No a quien nunca la recibió (ningún `Envio` exitoso) ni respondió: no se le
    cancela algo que no conoce (`omitidos_sin_invitacion`). `omitidos_cancelados`: los que quien llama ya dejó fuera.
    """
    ids = [i.pk for i in invitados]
    enterados = set(Envio.objects.filter(invitado_id__in=ids, estado__in=ENVIOS_EXITOSOS)
                    .values_list("invitado_id", flat=True))
    enterados |= set(RespuestaInvitado.objects.filter(invitado_id__in=ids).values_list("invitado_id", flat=True))
    destinatarios = [i for i in invitados if i.pk in enterados or i.respondido_en]
    return _avisar(destinatarios, canal, {"omitidos_sin_invitacion": len(invitados) - len(destinatarios),
                                            "omitidos_cancelados": omitidos_cancelados},
                   "invitacion_cancelada", enviar_invitacion_cancelada_waba, construir_contenido_invitacion_cancelada)


def avisar_datos(evento, ids: list, canal: str = AUTO) -> dict:
    """Envía sus datos actuales a los de ese evento. No a cancelados ni anulados: su enlace no abre (`omitidos_cancelados`)."""
    invitados = list(Invitado.objects.filter(evento=evento, pk__in=ids).select_related("evento").order_by("id"))
    vigentes = [i for i in invitados if i.activa and i.estado != EstadoInvitado.CANCELADO]
    return _avisar(vigentes, canal, {"omitidos_cancelados": len(invitados) - len(vigentes)},
                   "datos_actualizados", enviar_datos_actualizados_waba, construir_contenido_datos_actualizados)
