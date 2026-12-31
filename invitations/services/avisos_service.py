"""
Avisos del panel al invitado: "invitación cancelada" y "datos actualizados", solo por correo. No registran `Envio`. Llamar
después del commit: hacen peticiones a Mailtrap. Un fallo de envío nunca lanza: se cuenta en `fallidos`. A varios van por
tandas (`lotes_service`, con los `TIPO_*` de aquí); `avisar_cancelacion` es para uno solo.
"""
import json
import logging

from django.utils.crypto import salted_hmac

from api.models import (
    Canal, Envio, InvitacionManual, Invitado, RespuestaInvitado, TipoDocumento, TipoLote, configuracion_panel,
)
from common.services.utilidades import enmascarar_documento, normalizar_telefono_e164
from invitations.services.envio_masivo_service import ENVIOS_EXITOSOS, Q_CANCELADOS
from invitations.services.salida import bloqueo_de_salida, validar_canal
from invitations.services.enlaces import enlace_completar_datos, enlace_confirmar
from invitations.services.invitacion_service import SIN_DATO, pases_extra
from invitations.services.mailtrap_service import (
    NOMBRE_QUINCEANERA_DEFECTO, construir_contenido_datos_actualizados, construir_contenido_invitacion_cancelada,
)
from invitations.services.utilidades_lote import LoteError, TipoDeLote
from messaging.services.correo_transporte import ESPERA, enviar_correo_simple

logger = logging.getLogger(__name__)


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


def _enviar(invitado: Invitado, categoria: str, construir_correo, espera=ESPERA, con_enlace: bool = False) -> dict:
    bloqueo = bloqueo_de_salida(invitado, con_enlace=con_enlace)
    if bloqueo:
        return bloqueo
    try:
        contenido = construir_correo(resumen_aviso(invitado))
        resultado = enviar_correo_simple(invitado.correo, contenido["subject"], contenido["text"], html=contenido["html"],
                                         nombre=invitado.nombre_completo, categoria=categoria, espera=espera)
    except Exception:  # un aviso nunca tumba la acción del panel
        logger.exception("Falló el aviso %s al invitado %s", categoria, invitado.pk)
        resultado = {"success": False, "error": "No se pudo enviar el aviso."}
    if not resultado.get("success"):
        logger.info("Aviso %s no enviado al invitado %s: %s", categoria, invitado.pk, resultado.get("error"))
    return resultado


def enterados(invitados: list) -> list:
    """
    Los que saben de su invitación: la recibieron (algún `Envio` exitoso o a mano) o respondieron. A los demás no se les
    avisa que se canceló algo que no conocen (`omitidos_sin_invitacion`).
    """
    ids = [i.pk for i in invitados]
    saben = set(Envio.objects.filter(invitado_id__in=ids, estado__in=ENVIOS_EXITOSOS)
                .values_list("invitado_id", flat=True))
    saben |= set(InvitacionManual.objects.filter(invitado_id__in=ids).values_list("invitado_id", flat=True))
    saben |= set(RespuestaInvitado.objects.filter(invitado_id__in=ids).values_list("invitado_id", flat=True))
    return [i for i in invitados if i.pk in saben or i.respondido_en]


def avisar_cancelacion(invitado: Invitado) -> dict:
    """Le avisa que su invitación se canceló."""
    sabe = bool(enterados([invitado]))
    detalles = []
    if sabe and invitado.correo:
        detalles = [TIPO_CANCELACION.detalle(invitado, TIPO_CANCELACION.enviar(invitado))]
    enviados = sum(bool(d["resultado"].get("success")) for d in detalles)
    return {
        "total_procesados": len(detalles),
        "enviados_exitosos": enviados,
        "fallidos": len(detalles) - enviados,
        "omitidos_sin_contacto": int(sabe and not invitado.correo),
        "omitidos_sin_invitacion": int(not sabe),
        "omitidos_cancelados": 0,
        "canal": Canal.CORREO,
        "detalles": detalles,
    }


class AvisarDatos(TipoDeLote):
    """Les envía sus datos actuales. No a cancelados ni anulados: su enlace no abre (`omitidos_cancelados`)."""
    tipo = TipoLote.AVISAR_DATOS

    def pedido(self, datos) -> dict:
        validar_canal(datos.get("canal"))
        pedido = super().pedido(datos)
        if not pedido["invitado_ids"]:
            mensaje = "Envía `invitado_ids` con la lista de participantes."
            raise LoteError(400, {"error": mensaje, "invitado_ids": mensaje})
        return pedido

    def seleccionar(self, base, evento_id, parametros) -> tuple:
        pedidos = base.filter(pk__in=parametros["invitado_ids"])
        vigentes = pedidos.exclude(Q_CANCELADOS)

        def contar():
            return {"omitidos_sin_contacto": vigentes.filter(correo="").count(), "omitidos_sin_invitacion": 0,
                    "omitidos_cancelados": pedidos.filter(Q_CANCELADOS).count()}
        return vigentes.exclude(correo=""), contar

    def clave_mensaje(self, invitado) -> str:
        """Si cambia algo de lo que muestra el correo, es otro aviso."""
        return salted_hmac("lote.avisar_datos", json.dumps(resumen_aviso(invitado), sort_keys=True),
                           algorithm="sha256").hexdigest()

    def enviar(self, invitado, lote=None, espera=ESPERA) -> dict:
        return _enviar(invitado, "datos_actualizados", construir_contenido_datos_actualizados, espera,
                       con_enlace=True)


class Cancelacion(TipoDeLote):
    """
    Al eliminar varios. `parametros` trae congelados los `destinatarios` y los omitidos (`cancelacion_service.eliminar`):
    ya eliminados, no se podrían calcular. A quien restauraron mientras tanto ya no se le avisa.
    """
    tipo = TipoLote.CANCELACION
    con_eliminados = True

    def seleccionar(self, base, evento_id, parametros) -> tuple:
        destinatarios = base.filter(pk__in=parametros["destinatarios"], registro_activo=False)
        return destinatarios.exclude(correo=""), lambda: {
            "omitidos_sin_contacto": destinatarios.filter(correo="").count(), **parametros["omitidos"]}

    def previos(self, invitados) -> dict:
        return {}  # cada cancelación es otra: solo cuentan los de su lote

    def enviar(self, invitado, lote=None, espera=ESPERA) -> dict:
        return _enviar(invitado, "invitacion_cancelada", construir_contenido_invitacion_cancelada, espera)


TIPO_DATOS, TIPO_CANCELACION = AvisarDatos(), Cancelacion()
