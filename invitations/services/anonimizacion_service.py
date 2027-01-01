"""
Anonimizar a los invitados de los quinceaños que pasaron hace más de `DIAS` días (política de privacidad; pedido del
dueño). Lo corre a mano `manage.py anonimizar_invitados`.

- No se borra ninguna fila: quedan la respuesta, la edad, los pases, la mesa, el ingreso y el estado de los envíos, así
  que los conteos del panel no cambian. Los nombres pasan a un texto fijo; lo demás, a vacío (`REGLAS`).
- Entran también los invitados eliminados y los quinceaños eliminados. Nunca los usuarios del panel.
- `Invitado.anonimizado_en` es la marca: cierra su enlace (`invitacion_service._abierta`) y lo exime de "Faltan datos".
- El panel no puede volver a cargarle datos ni escribirle (`exigir_con_datos`). Si aun así aparecen datos en un invitado ya
  anonimizado, la siguiente corrida lo vuelve a limpiar.

- Conserva su `referencia`: no es un dato personal ni abre nada, y permite seguir hablando de él en soporte.

Un campo nuevo que identifique al invitado se agrega a `REGLAS`.
"""
import logging
from datetime import timedelta
from functools import reduce
from operator import or_

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from api.models import (
    CodigoVerificacion, Envio, Evento, Invitado, MensajeChat, Pase, RespuestaInvitado, Tutor, VerificadoPor,
    generar_token,
)
from invitations.services.eventos_service import EventoError
from invitations.services.plazo_service import zona_de

logger = logging.getLogger(__name__)

DIAS = 30
NOMBRE = "Invitado anonimizado"
NOMBRE_ACOMPANANTE = "Acompañante anonimizado"

DATOS_INVITADO = {"nombres": NOMBRE, "ap_paterno": "", "ap_materno": "", "telefono": "", "correo": "", "documento": "",
                  "fecha_nacimiento": None, "restricciones_alimentarias": "", "mensaje_para_quinceanera": "",
                  "notas_internas": ""}
# Un pase sin datos se queda como está: así lo distingue el registro de ingreso (`asistencia_service._creado_en_puerta`)
_PASE_CON_DATOS = ~Q(nombre_completo="") | ~Q(dni="") | Q(fecha_nacimiento__isnull=False)
_DATOS_PASE = {"apellidos": "", "dni": "", "fecha_nacimiento": None}
# Lo que cuelga del invitado: (modelo, qué filas, cómo quedan)
REGLAS = (
    (Tutor, Q(), {"dni": "", "nombre": "", "parentesco": ""}),
    (Pase, _PASE_CON_DATOS & Q(es_titular=True), {"nombre_completo": NOMBRE, **_DATOS_PASE}),
    (Pase, _PASE_CON_DATOS & Q(es_titular=False), {"nombre_completo": NOMBRE_ACOMPANANTE, **_DATOS_PASE}),
    (RespuestaInvitado, Q(), {"alergias": "", "mensaje": "", "tutor_parentesco": "", "tutor_nombre": "", "tutor_dni": ""}),
    # En la inscripción manual, la IP y el navegador son del usuario del panel
    (RespuestaInvitado, ~Q(verificado_por=VerificadoPor.PANEL), {"ip": None, "user_agent": ""}),
    (Envio, Q(), {"destino": "", "error_detalle": ""}),
    (MensajeChat, Q(), {"texto": "", "error_detalle": ""}),
)


# Lo que un `PATCH` del panel no puede llevar para un anonimizado: `DATOS_INVITADO` y sus otras claves en la API
CLAVES_PERSONALES = {*DATOS_INVITADO, "nombre_completo", "dni", "tipo_doc", "tutor"}
MENSAJE_ANONIMIZADO = "Los datos de este invitado ya se retiraron y no se pueden volver a cargar."


def exigir_con_datos(invitado) -> None:
    """409 `invitado_anonimizado`. Lo llama todo lo que le guarda un dato personal o le escribe, con la fila ya bloqueada."""
    if invitado.anonimizado_en:
        raise EventoError(409, {"motivo": "invitado_anonimizado", "error": MENSAJE_ANONIMIZADO})


def _distinto(valores: dict) -> Q:
    """Las filas a las que les falta quedar así. Un null no es un dato (`Pase.apellidos` del titular)."""
    return reduce(or_, (Q(**{f"{c}__isnull": False}) if v is None else ~Q(**{c: v}) & Q(**{f"{c}__isnull": False})
                        for c, v in valores.items()))


def vencido(evento, ahora=None) -> bool:
    """Pasaron más de `DIAS` días de la fiesta en su zona: la del 20/12 entra el 20/01 a las 00:00. Sin fecha, nunca."""
    hoy = timezone.localtime(ahora or timezone.now(), zona_de(evento)).date()
    return bool(evento.fecha) and hoy - evento.fecha > timedelta(days=DIAS)


def pendientes(evento_id: int):
    """Los invitados de ese quinceaños, eliminados incluidos, sin anonimizar o con datos escritos después."""
    filtro = Q(anonimizado_en=None) | _distinto(DATOS_INVITADO)
    for modelo, filas, valores in REGLAS:
        filtro |= Q(Exists(modelo.objects.filter(filas & _distinto(valores), invitado=OuterRef("pk"))))
    return Invitado.todos.filter(evento=evento_id).filter(filtro)


def resumen(evento_id: int = None, ahora=None) -> dict:
    """
    Qué tocaría, sin escribir. `eventos`: los que tienen invitados por anonimizar, `[{evento, invitados, eliminados}]`
    (`eliminados`: cuántos de esos están eliminados del panel). Además `al_dia`, `sin_fecha` y `aun_no` (listas de
    quinceaños) y `sin_evento` (invitados que no son de ninguno: no tienen fecha y no se tocan).
    """
    r = {"eventos": [], "al_dia": [], "sin_fecha": [], "aun_no": [],
         "sin_evento": 0 if evento_id else Invitado.todos.filter(evento=None).count()}
    for evento in Evento.todos.filter(**({"pk": evento_id} if evento_id else {})).order_by("pk"):
        if not evento.fecha:
            r["sin_fecha"].append(evento)
        elif not vencido(evento, ahora):
            r["aun_no"].append(evento)
        elif total := pendientes(evento.pk).count():
            r["eventos"].append({"evento": evento, "invitados": total,
                                 "eliminados": pendientes(evento.pk).filter(registro_activo=False).count()})
        else:
            r["al_dia"].append(evento)
    return r


@transaction.atomic
def anonimizar(evento_id: int, quien: str, ahora=None) -> int:
    """Anonimiza a los invitados de ese quinceaños, todos o ninguno. Devuelve cuántos (0 si aún no le toca)."""
    ahora = ahora or timezone.now()
    evento = Evento.todos.select_for_update().filter(pk=evento_id).first()  # nadie le cambia la fecha mientras tanto
    if evento is None or not vencido(evento, ahora):
        return 0
    ids = [i.pk for i in pendientes(evento.pk).select_for_update().order_by("pk")]
    for modelo, filas, valores in REGLAS:
        modelo.objects.filter(filas & _distinto(valores), invitado__in=ids).update(**valores)
    CodigoVerificacion.objects.filter(invitado__in=ids, usado=False).update(usado=True)
    for pk in ids:  # uno por uno: el token es único. El nuevo corta el vínculo con los enlaces ya enviados
        Invitado.todos.filter(pk=pk).update(**DATOS_INVITADO, token=generar_token(), anonimizado_en=ahora,
                                            respuesta_cambiada_en=ahora, actualizado_en=ahora)
    if ids:
        logger.info("Evento %s: %s invitados anonimizados por %s", evento.pk, len(ids), quien)
    return len(ids)
