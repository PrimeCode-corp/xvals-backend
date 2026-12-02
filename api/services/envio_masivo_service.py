"""
Selección de destinatarios del envío masivo (WhatsApp y correo).

Parámetros del cuerpo (`POST /api/invitados/enviar-masivo-waba/` y `/enviar-masivo-correo/`):

- `invitado_ids`: lista explícita. Si viene, se envía solo a esos y se ignoran los filtros.
- `destinatarios`: `todos` (defecto) o `pendientes` (solo `estado=pendiente`: aún no aceptan ni rechazan).
  Nunca incluye invitaciones anuladas (`activa=False`) ni invitados cancelados.
- `omitir_enviados`: `true` (defecto) salta a quien ya tiene un envío exitoso por ese canal;
  `false` reenvía (por ejemplo, un recordatorio a los pendientes).

Correo y celular pueden ser opcionales (`ConfiguracionPanel`): quien no tiene el dato del canal se omite en
silencio, también con `invitado_ids`, sin crear un `Envio` fallido (`filtros.omitidos_sin_dato`). Si el campo
del canal está inactivo en el panel, el envío completo responde 400 `{"canal": ...}`.
"""
from django.db.models import Exists, OuterRef

from api.models import Canal, ConfiguracionPanel, Envio, EstadoEnvio, EstadoInvitado, Invitado

DESTINATARIOS_TODOS = "todos"
DESTINATARIOS_PENDIENTES = "pendientes"
DESTINATARIOS_VALIDOS = (DESTINATARIOS_TODOS, DESTINATARIOS_PENDIENTES)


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


CANAL_INACTIVO = {
    Canal.WHATSAPP: "El celular está desactivado en la configuración del panel: no se envía por WhatsApp.",
    Canal.CORREO: "El correo está desactivado en la configuración del panel: no se envía por correo.",
}


def _campo_contacto(canal: str) -> str:
    return "telefono" if canal == Canal.WHATSAPP else "correo"


def invitados_para_envio_masivo(canal: str, datos) -> tuple:
    """
    Devuelve (queryset, filtros_aplicados). Lanza EnvioMasivoError si `destinatarios` no es válido o si el
    campo del canal está inactivo en el panel (`{"canal": mensaje}`). Deja fuera, sin error, a quien no
    tiene el dato del canal (celular para WhatsApp, correo para correo); `filtros.omitidos_sin_dato` dice
    cuántos fueron.
    """
    if not ConfiguracionPanel.actual().canal_activo(canal):
        raise EnvioMasivoError({"canal": CANAL_INACTIVO[canal]})
    campo = _campo_contacto(canal)
    ids = datos.get("invitado_ids") or []
    if ids:
        elegidos = Invitado.objects.filter(id__in=ids)
        con_dato = elegidos.exclude(**{campo: ""})
        return con_dato.order_by("id"), {
            "invitado_ids": list(ids), "omitidos_sin_dato": elegidos.count() - con_dato.count(),
        }

    destinatarios = str(datos.get("destinatarios") or DESTINATARIOS_TODOS).strip().lower()
    if destinatarios not in DESTINATARIOS_VALIDOS:
        raise EnvioMasivoError({
            "destinatarios": f"Valor no válido. Usa: {', '.join(DESTINATARIOS_VALIDOS)}."
        })
    omitir_enviados = _a_bool(datos.get("omitir_enviados"), True)

    invitados = Invitado.objects.filter(activa=True).exclude(estado=EstadoInvitado.CANCELADO)
    if destinatarios == DESTINATARIOS_PENDIENTES:
        invitados = invitados.filter(estado=EstadoInvitado.PENDIENTE)
    if omitir_enviados:
        invitados = invitados.exclude(
            Exists(Envio.objects.filter(invitado=OuterRef("pk"), canal=canal, estado=EstadoEnvio.ENVIADO))
        )
    sin_dato = invitados.filter(**{campo: ""}).count()
    invitados = invitados.exclude(**{campo: ""})
    filtros = {"destinatarios": destinatarios, "omitir_enviados": omitir_enviados, "omitidos_sin_dato": sin_dato}
    return invitados.order_by("id"), filtros
