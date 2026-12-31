"""
Envíos a varios invitados por tandas: invitación, pedir datos, avisar datos y aviso de cancelación al eliminar varios.

Un envío a varios es un `LoteEnvio`; cada intento, una fila `MensajeLote` (única por lote e invitado) creada ANTES de
enviar. Una petición envía durante `SEGUNDOS_POR_TANDA`, responde y el panel pide la siguiente (`continuar`) hasta
`terminado`. No hay cola ni procesos aparte: si nadie pide otra tanda, el lote queda abierto y se puede retomar.

Nadie recibe dos veces lo mismo:
- Los pendientes se calculan en cada tanda (la selección del lote menos los ya intentados en él) y cada invitado se
  reserva con su fila bloqueada: dos tandas simultáneas no lo toman a la vez.
- "En curso": reservado (`enviando`) por otra petición hace menos de `SEGUNDOS_EN_CURSO`. Aún puede acabar en cualquier
  cosa, también volver a pendiente: el lote no termina hasta que se resuelva.
- "Dudoso": salió hacia el proveedor sin respuesta, o el proceso murió a mitad (sigue `enviando` pasado ese plazo). No se
  sabe si llegó: nunca se reenvía solo, salvo que lo pidan con `omitir_enviados: false`.
- Lanzar otra vez lo mismo retoma el lote abierto (`HORAS_PARA_RETOMAR`) en lugar de abrir otro; con la misma `clave`,
  también el terminado (se perdió la respuesta).

Si el proveedor limita o no responde, la tanda se detiene (`detenido`) y los que faltan siguen pendientes.
"""
import hashlib
import json
import logging
from collections import Counter
from datetime import timedelta
from time import monotonic

from django.db import transaction
from django.utils import timezone

from api.models import EstadoLote, EstadoMensajeLote, Evento, Invitado, LoteEnvio, MensajeLote, TipoLote
from invitations.services import avisos_service, envio_masivo_service, pedir_datos_service
from invitations.services.enlaces import error_sin_enlace
from invitations.services.utilidades_lote import LoteError

logger = logging.getLogger(__name__)

# gunicorn corta la petición a los 60 s. El último intento puede empezar justo antes del límite y tardar la suma de `ESPERA`
SEGUNDOS_POR_TANDA = 15
ESPERA = (4, 10)  # segundos para conectar y para leer la respuesta del proveedor
HORAS_PARA_RETOMAR = 24
MAX_ABIERTOS = 20
LARGO_CLAVE = 64

# Cada módulo define `seleccionar`, `previos`, `clave_mensaje`, `enviar` y `detalle` (ver `utilidades_lote`)
TIPOS = {
    TipoLote.INVITACION: envio_masivo_service.TIPO,
    TipoLote.PEDIR_DATOS: pedir_datos_service.TIPO,
    TipoLote.AVISAR_DATOS: avisos_service.TIPO_DATOS,
    TipoLote.CANCELACION: avisos_service.TIPO_CANCELACION,
}


# --------------------------------------------------------------------------- Abrir o retomar

def validar_clave(valor):
    if valor in (None, ""):
        return None
    if not isinstance(valor, str) or len(valor) > LARGO_CLAVE:
        mensaje = f"La clave debe ser un texto de hasta {LARGO_CLAVE} caracteres."
        raise LoteError(400, {"error": mensaje, "errores": {"clave": [mensaje]}})
    return valor


def _huella(pedido: dict) -> str:
    return hashlib.sha256(json.dumps(pedido, sort_keys=True).encode()).hexdigest()


@transaction.atomic
def abrir(evento, tipo: str, pedido: dict, clave=None, congelar=None) -> tuple:
    """
    `(lote, retomado)`. `pedido`: la selección ya validada, que identifica al lote. `congelar()`, si es nuevo, devuelve lo
    que hay que guardar además (al eliminar, los destinatarios: después ya no se podrían calcular).
    """
    Evento.todos.select_for_update().get(pk=evento.pk)  # dos clics simultáneos no abren dos lotes
    huella = _huella(pedido)
    lotes = LoteEnvio.objects.filter(evento=evento)
    lote = lotes.filter(clave=clave).order_by("-pk").first() if clave else None
    if lote and (lote.tipo, lote.huella) != (tipo, huella):
        raise LoteError(409, {"error": "Esa clave ya se usó para otro envío.", "motivo": "clave_usada"})
    if lote is None:
        lote = lotes.filter(tipo=tipo, huella=huella, estado=EstadoLote.EN_CURSO,
                            creado_en__gte=_desde()).order_by("-pk").first()
    if lote:
        if clave and lote.clave != clave:
            lote.clave = clave
            lote.save(update_fields=["clave"])
        return lote, True
    parametros = {**pedido, **(congelar() if congelar else {})}
    return LoteEnvio.objects.create(evento=evento, tipo=tipo, canal="correo", estado=EstadoLote.EN_CURSO, clave=clave,
                                    huella=huella, parametros=parametros, iniciado_en=timezone.now()), False


def _desde():
    return timezone.now() - timedelta(hours=HORAS_PARA_RETOMAR)


# --------------------------------------------------------------------------- Quién falta

def _faltan(lote, solo=None, contar=False) -> tuple:
    """
    `(pendientes, en_curso, omitidos)` de ahora mismo, sin los ya intentados en este lote. `en_curso`: a cuántos les está
    enviando lo mismo otro lote. `solo`: limitarse a ese invitado. `omitidos` solo se calcula con `contar`.
    """
    tipo = TIPOS[lote.tipo]
    base = Invitado.todos if tipo.con_eliminados else Invitado.objects
    base = base.filter(evento=lote.evento_id).exclude(pk__in=lote.mensajes.values("invitado_id"))
    if solo is not None:
        base = base.filter(pk=solo)
    elegidos, contar_omitidos = tipo.seleccionar(base, lote.evento_id, lote.parametros)
    elegidos = list(elegidos.select_related("evento").order_by("id"))
    previos = tipo.previos(elegidos) if elegidos and lote.parametros.get("omitir_enviados", True) else {}
    pendientes = [i for i in elegidos if i.pk not in previos]
    estados = list(previos.values())
    en_curso = estados.count(EstadoMensajeLote.ENVIANDO)
    if not contar:
        return pendientes, en_curso, {}
    return pendientes, en_curso, {**contar_omitidos(), "omitidos_ya_enviados": estados.count(EstadoMensajeLote.ENVIADO),
                                  "omitidos_dudosos": estados.count(EstadoMensajeLote.DUDOSO)}


@transaction.atomic
def _reservar(lote, invitado_id):
    """`(invitado, mensaje)`, o None si ya no le toca (lo tomó otra tanda, lo cancelaron…)."""
    Invitado.todos.select_for_update().filter(pk=invitado_id).first()
    # Con la fila bloqueada, en otra consulta: ve lo que confirmó la tanda que la tenía
    pendientes = _faltan(lote, solo=invitado_id)[0]
    if not pendientes:
        return None
    invitado = pendientes[0]
    return invitado, MensajeLote.objects.create(lote=lote, invitado=invitado,
                                                clave=TIPOS[lote.tipo].clave_mensaje(invitado))


# --------------------------------------------------------------------------- Una tanda

def _detencion(resultado: dict):
    """El `detenido` de la respuesta si ese resultado impide seguir con los demás; None si es cosa de ese invitado."""
    codigo = str(resultado.get("code") or "")
    if codigo == "429":
        return {"motivo": "limite_proveedor", "error": "El servicio de correo pidió esperar antes de seguir enviando.",
                "reintentar_en": resultado.get("reintentar_en") or 60}
    if codigo == "NETWORK_ERROR" or (len(codigo) == 3 and codigo.startswith("5")):
        return {"motivo": "proveedor_no_responde", "error": "El servicio de correo no responde.", "reintentar_en": 60}
    if codigo in ("401", "403"):
        return {"motivo": "credenciales_rechazadas", "error": "El servicio de correo rechazó las credenciales.",
                "reintentar_en": None}
    if codigo == "CONFIG_MISSING":
        return {"motivo": "correo_sin_configurar", "error": "El envío de correos no está configurado.",
                "reintentar_en": None}
    if codigo == "EVENTO_ELIMINADO":
        return {"motivo": "evento_eliminado", "error": resultado["error"], "reintentar_en": None}
    if codigo == "ENLACE_NO_DISPONIBLE":  # los que faltan siguen pendientes, por si se publica
        return {"motivo": "enlace_no_disponible", "error": resultado["error"], "reintentar_en": None}
    return None


def _enviar(lote, invitado) -> dict:
    try:
        return TIPOS[lote.tipo].enviar(invitado, lote, ESPERA)
    except Exception:  # uno que falla no deja sin respuesta a la tanda
        logger.exception("Falló el envío del lote %s al invitado %s", lote.pk, invitado.pk)
        return {"success": False, "error": "No se pudo enviar el correo.", "code": "ERROR_INTERNO"}


def _anotar(mensaje, resultado: dict, detenido) -> str:
    """Deja escrito cómo acabó. "" si no llegó a salir y sigue pendiente."""
    if resultado.get("success"):
        mensaje.estado = EstadoMensajeLote.ENVIADO
    elif resultado.get("dudoso"):
        mensaje.estado = EstadoMensajeLote.DUDOSO
    elif detenido:
        mensaje.delete()
        return ""
    else:
        mensaje.estado = EstadoMensajeLote.FALLIDO
    mensaje.error_codigo = str(resultado.get("code") or "")[:50]
    mensaje.save(update_fields=["estado", "error_codigo", "actualizado_en"])
    return mensaje.estado


def avance(lote, contar=False) -> tuple:
    """`({pendientes, en_curso, acumulado}, omitidos)`. `pendientes` incluye a los que están en curso."""
    faltan, en_curso, omitidos = _faltan(lote, contar=contar)
    estados = Counter("en_curso" if m.en_curso else m.estado for m in lote.mensajes.only("estado", "creado_en"))
    en_curso += estados["en_curso"]
    return {"pendientes": len(faltan) + en_curso, "en_curso": en_curso, "acumulado": {
        "enviados": estados[EstadoMensajeLote.ENVIADO],
        "fallidos": estados[EstadoMensajeLote.FALLIDO],
        "dudosos": estados[EstadoMensajeLote.DUDOSO] + estados[EstadoMensajeLote.ENVIANDO]}}, omitidos


@transaction.atomic
def _cerrar_o_seguir(lote, abierto: bool) -> tuple:
    """`avance` con el lote bloqueado: de dos tandas que acaban a la vez, la última ve cómo acabó la otra."""
    LoteEnvio.objects.select_for_update().get(pk=lote.pk)
    como_va, omitidos = avance(lote, contar=True)
    if abierto:
        # También lo reabre, si el último intento volvió a pendiente cuando otra tanda ya lo había dado por terminado
        pendientes = como_va["pendientes"]
        LoteEnvio.objects.filter(pk=lote.pk).update(
            estado=EstadoLote.EN_CURSO if pendientes else EstadoLote.COMPLETADO,
            terminado_en=None if pendientes else timezone.now())
        return como_va, omitidos
    return {**como_va, "pendientes": 0, "en_curso": 0}, omitidos


def enviar_tanda(lote, retomado: bool = True) -> dict:
    """Fuera de toda transacción: llama al proveedor. La respuesta del panel (`docs/BACKEND.md`, "Envíos por tandas")."""
    tipo, limite = TIPOS[lote.tipo], monotonic() + SEGUNDOS_POR_TANDA
    detalles, estados, detenido = [], [], None
    abierto = lote.estado == EstadoLote.EN_CURSO
    for pendiente in _faltan(lote)[0] if abierto else ():
        if monotonic() > limite:
            break
        reserva = _reservar(lote, pendiente.pk)
        if reserva is None:
            continue
        invitado, mensaje = reserva
        resultado = _enviar(lote, invitado)
        detenido = _detencion(resultado)
        estado = _anotar(mensaje, resultado, detenido)
        if estado:
            estados.append(estado)
            detalles.append(tipo.detalle(invitado, resultado))
        if detenido:
            logger.warning("Lote %s detenido: %s", lote.pk, detenido["motivo"])
            break

    como_va, omitidos = _cerrar_o_seguir(lote, abierto)
    if como_va["pendientes"] == como_va["en_curso"]:
        detenido = None  # se detuvo en el último: no queda nadie a quien enviar
    return {
        "lote": lote.pk,
        "tipo": lote.tipo,
        "terminado": not como_va["pendientes"],
        "retomado": retomado,
        "detenido": detenido,
        **como_va,
        # Lo de aquí abajo es solo de esta tanda
        "total_procesados": len(detalles),
        "enviados_exitosos": estados.count(EstadoMensajeLote.ENVIADO),
        "fallidos": estados.count(EstadoMensajeLote.FALLIDO),
        "dudosos": estados.count(EstadoMensajeLote.DUDOSO),
        **omitidos,
        **tipo.extra(lote.parametros, omitidos),
        "detalles": detalles,
    }


def iniciar(evento, tipo: str, datos: dict) -> dict:
    """
    Abre (o retoma) el lote que pide `datos`, el cuerpo de la petición, y envía su primera tanda. 409
    `enlace_no_disponible` si el enlace del evento no abre: lo que se pide por aquí siempre lo lleva.
    """
    clave, pedido = validar_clave(datos.get("clave")), TIPOS[tipo].pedido(datos)
    sin_enlace = error_sin_enlace(evento)
    if sin_enlace:
        raise LoteError(409, sin_enlace)
    return enviar_tanda(*abrir(evento, tipo, pedido, clave))


def sin_terminar(evento):
    """Los que quedaron a medias y aún se pueden retomar, del más reciente al más antiguo."""
    return LoteEnvio.objects.filter(evento=evento, tipo__in=TIPOS, estado=EstadoLote.EN_CURSO,
                                    creado_en__gte=_desde()).order_by("-creado_en", "-pk")[:MAX_ABIERTOS]


def pendientes(lote) -> set:
    """Los ids de a quiénes les escribiría si alguien lo continuara ahora."""
    return {i.pk for i in _faltan(lote)[0]}


def abiertos(evento) -> list:
    """`sin_terminar`, con cuánto les falta."""
    filas = [{"id": lote.pk, "tipo": lote.tipo, "creado_en": lote.creado_en,
              **avance(lote)[0]} for lote in sin_terminar(evento)]
    return [f for f in filas if f["pendientes"]]
