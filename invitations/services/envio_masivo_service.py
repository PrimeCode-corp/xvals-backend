"""
Selección de destinatarios del envío masivo (WhatsApp y correo).

Parámetros del cuerpo (`POST /api/invitados/enviar-masivo-waba/` y `/enviar-masivo-correo/`):

- `invitado_ids`: lista explícita. Si viene, se envía solo a esos y se ignoran los filtros. Los cancelados o anulados
  se omiten (`filtros.omitidos_cancelados`; 0 sin `invitado_ids`).
- `destinatarios`: `todos` (defecto) o `pendientes` (solo `estado=pendiente`: aún no aceptan ni rechazan).
  Nunca incluye invitaciones anuladas (`activa=False`) ni invitados cancelados.
- `omitir_enviados`: `true` (defecto) salta a quien ya tiene un envío exitoso por ese canal;
  `false` reenvía (por ejemplo, un recordatorio a los pendientes).

Correo y celular pueden ser opcionales (`ConfiguracionPanel`): quien no tiene el dato del canal se omite en
silencio, también con `invitado_ids`, sin crear un `Envio` fallido (`filtros.omitidos_sin_dato`).
"""
from django.db.models import Exists, OuterRef, Q

from api.models import Canal, Envio, EstadoEnvio, EstadoInvitado, Invitado, configuracion_panel

DESTINATARIOS_TODOS = "todos"
DESTINATARIOS_PENDIENTES = "pendientes"
DESTINATARIOS_VALIDOS = (DESTINATARIOS_TODOS, DESTINATARIOS_PENDIENTES)


# Invitación cancelada o anulada: su enlace no abre, así que no se le envía nada
Q_CANCELADOS = Q(activa=False) | Q(estado=EstadoInvitado.CANCELADO)


class EnvioMasivoError(Exception):
    def __init__(self, data: dict):
        super().__init__(str(data))
        self.data = data


def _a_bool(valor, defecto: bool) -> bool:
    if valor is None or valor == "":
        return defecto
    if isinstance(valor, bool):
        return valor
    return str(valor).strip().lower() in ("true", "1", "t", "si", "sí", "on")


def _campo_contacto(canal: str) -> str:
    return "telefono" if canal == Canal.WHATSAPP else "correo"


def invitados_para_envio_masivo(evento, canal: str, datos) -> tuple:
    """
    Solo invitados de `evento`. Devuelve (queryset, filtros_aplicados). Lanza EnvioMasivoError si `destinatarios` no es válido.
    Deja fuera, sin error ni `Envio`: a quien no tiene el dato del canal (celular para WhatsApp, correo para
    correo; `filtros.omitidos_sin_dato`) y a quien tiene la invitación bloqueada por datos incompletos (aviso
    "Faltan datos"; `filtros.omitidos_datos_incompletos`), también con `invitado_ids`.
    """
    campo = _campo_contacto(canal)
    bloqueados = configuracion_panel(evento.pk).filtro_incompletos()
    ids = datos.get("invitado_ids") or []
    if ids:
        pedidos = Invitado.objects.filter(evento=evento, id__in=ids)
        elegidos = pedidos.exclude(Q_CANCELADOS)
        con_dato = elegidos.exclude(**{campo: ""})
        incompletos = con_dato.filter(bloqueados).count()
        return con_dato.exclude(bloqueados).order_by("id"), {
            "invitado_ids": list(ids), "omitidos_sin_dato": elegidos.count() - con_dato.count(),
            "omitidos_datos_incompletos": incompletos, "omitidos_cancelados": pedidos.filter(Q_CANCELADOS).count(),
        }

    destinatarios = str(datos.get("destinatarios") or DESTINATARIOS_TODOS).strip().lower()
    if destinatarios not in DESTINATARIOS_VALIDOS:
        raise EnvioMasivoError({
            "destinatarios": f"Valor no válido. Usa: {', '.join(DESTINATARIOS_VALIDOS)}."
        })
    omitir_enviados = _a_bool(datos.get("omitir_enviados"), True)

    invitados = Invitado.objects.filter(evento=evento).exclude(Q_CANCELADOS)
    if destinatarios == DESTINATARIOS_PENDIENTES:
        invitados = invitados.filter(estado=EstadoInvitado.PENDIENTE)
    if omitir_enviados:
        invitados = invitados.exclude(
            Exists(Envio.objects.filter(invitado=OuterRef("pk"), canal=canal, estado=EstadoEnvio.ENVIADO))
        )
    sin_dato = invitados.filter(**{campo: ""}).count()
    invitados = invitados.exclude(**{campo: ""})
    incompletos = invitados.filter(bloqueados).count()
    invitados = invitados.exclude(bloqueados)
    filtros = {"destinatarios": destinatarios, "omitir_enviados": omitir_enviados, "omitidos_sin_dato": sin_dato,
               "omitidos_datos_incompletos": incompletos, "omitidos_cancelados": 0}
    return invitados.order_by("id"), filtros
