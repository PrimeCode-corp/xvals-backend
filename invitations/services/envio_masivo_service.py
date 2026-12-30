"""
Envío masivo de invitaciones, por correo y por tandas (`lotes_service`): a quién y qué.

Parámetros del cuerpo (`POST /api/invitados/enviar-masivo-correo/`):

- `invitado_ids`: lista explícita. Si viene, se envía solo a esos y se ignora `destinatarios`. Los cancelados o anulados
  se omiten (`filtros.omitidos_cancelados`; 0 sin `invitado_ids`).
- `destinatarios`: `todos` (defecto) o `pendientes` (solo `estado=pendiente`: aún no aceptan ni rechazan).
  Nunca incluye invitaciones anuladas (`activa=False`) ni invitados cancelados.
- `omitir_enviados`: `true` (defecto, también con `invitado_ids`) salta a quien ya tiene un envío exitoso por correo o uno
  dudoso (haberlo invitado a mano no cuenta); `false` reenvía (por ejemplo, un recordatorio a los pendientes).

Quien no tiene correo (registrado antes de que fuera obligatorio) se omite en silencio, también con `invitado_ids`, sin crear un `Envio` fallido (`filtros.omitidos_sin_dato`).
"""
from django.db.models import Q

from api.models import (
    Canal, Envio, EstadoEnvio, EstadoInvitado, EstadoMensajeLote, MensajeLote, TipoLote, configuracion_panel,
)
from invitations.services.mailtrap_service import enviar_invitacion_correo
from invitations.services.utilidades_lote import LoteError, TipoDeLote

DESTINATARIOS_TODOS = "todos"
DESTINATARIOS_PENDIENTES = "pendientes"
DESTINATARIOS_VALIDOS = (DESTINATARIOS_TODOS, DESTINATARIOS_PENDIENTES)


# Invitación cancelada o anulada: su enlace no abre, así que no se le envía nada
Q_CANCELADOS = Q(activa=False) | Q(estado=EstadoInvitado.CANCELADO)

ENVIOS_EXITOSOS = (EstadoEnvio.ENVIADO, EstadoEnvio.ENTREGADO, EstadoEnvio.LEIDO)


class Invitacion(TipoDeLote):
    tipo = TipoLote.INVITACION

    def pedido(self, datos) -> dict:
        pedido = super().pedido(datos)
        if pedido["invitado_ids"]:
            return pedido
        destinatarios = str(datos.get("destinatarios") or DESTINATARIOS_TODOS).strip().lower()
        if destinatarios not in DESTINATARIOS_VALIDOS:
            raise LoteError(400, {"destinatarios": f"Valor no válido. Usa: {', '.join(DESTINATARIOS_VALIDOS)}."})
        return {**pedido, "destinatarios": destinatarios}

    def seleccionar(self, base, evento_id, parametros) -> tuple:
        """Deja fuera a quien no tiene correo y a quien tiene la invitación bloqueada por datos incompletos."""
        ids = parametros["invitado_ids"]
        pedidos = base.filter(pk__in=ids) if ids else base
        elegidos = pedidos.exclude(Q_CANCELADOS)
        if parametros.get("destinatarios") == DESTINATARIOS_PENDIENTES:
            elegidos = elegidos.filter(estado=EstadoInvitado.PENDIENTE)
        con_correo = elegidos.exclude(correo="")
        bloqueados = configuracion_panel(evento_id).filtro_incompletos()

        def contar():
            return {"omitidos_sin_dato": elegidos.filter(correo="").count(),
                    "omitidos_datos_incompletos": con_correo.filter(bloqueados).count(),
                    "omitidos_cancelados": pedidos.filter(Q_CANCELADOS).count() if ids else 0}
        return con_correo.exclude(bloqueados), contar

    def previos(self, invitados) -> dict:
        """También los `Envio` de una invitación individual y los anteriores a las tandas."""
        envios = Envio.objects.filter(invitado__in=invitados, canal=Canal.CORREO)
        sin_saber = [*envios.filter(estado=EstadoEnvio.EN_COLA),
                     *MensajeLote.objects.filter(lote__tipo=self.tipo, invitado__in=invitados)
                     .exclude(estado=EstadoMensajeLote.FALLIDO)]
        en_curso = [x.invitado_id for x in sin_saber if x.en_curso]
        enviados = envios.filter(estado__in=ENVIOS_EXITOSOS).values_list("invitado_id", flat=True)
        return {**dict.fromkeys((x.invitado_id for x in sin_saber), EstadoMensajeLote.DUDOSO),
                **dict.fromkeys(en_curso, EstadoMensajeLote.ENVIANDO),
                **dict.fromkeys(enviados, EstadoMensajeLote.ENVIADO)}

    def enviar(self, invitado, lote, espera) -> dict:
        return enviar_invitacion_correo(invitado=invitado, lote=lote, espera=espera)

    def detalle(self, invitado, resultado) -> dict:
        return {"invitado_id": invitado.id, "nombre": invitado.nombre_completo, "correo": invitado.correo,
                "resultado": resultado}

    def extra(self, parametros, omitidos) -> dict:
        filtros = dict(parametros) if parametros["invitado_ids"] else \
            {k: v for k, v in parametros.items() if k != "invitado_ids"}
        return {"filtros": {**filtros, **omitidos}}


TIPO = Invitacion()
