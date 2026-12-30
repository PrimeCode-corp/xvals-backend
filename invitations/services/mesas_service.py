"""
Mesas del evento y a qué mesa va cada invitado (`/api/mesas/`).

- Una mesa tiene varios invitados; un invitado está en una sola (`Invitado.mesa`): asignarlo a otra lo mueve.
- Cada invitado ocupa UN asiento. Sus pases extra (`pases_asignados`) no cuentan: `ocupados` es el número de
  invitados de la mesa y nunca pasa de `capacidad`.
- Se puede sentar a cualquier invitado no eliminado, también sin confirmar (el anfitrión arma las mesas antes de
  tener todas las respuestas). Quien responde "no" o es cancelado conserva su asiento hasta que el panel lo quite:
  `confirmados` dice cuántos de los sentados asistirán. Eliminar a un invitado sí libera su asiento.
- Eliminar una mesa deja a sus invitados sin mesa (no los borra).
"""
from django.db import IntegrityError, transaction
from django.db.models import Count, Max, Q
from django.utils import timezone

from api.models import EstadoInvitado, Invitado, Mesa

MAX_MESAS = 300  # tope de la lista (`GET /api/mesas/` no pagina)
MAX_CAPACIDAD = 500
MAX_NUMERO = 9999
MAX_INVITADOS_POR_PEDIDO = 2000

MENSAJE_IDS = "Envía `invitado_ids` con la lista de participantes."
MENSAJE_MESA = "Envía `mesa` con el id de la mesa, o null para quitarles la mesa."


class MesaError(Exception):
    """Error de dominio: la view responde `status` con `data` (`{error, motivo?, errores?}`)."""

    def __init__(self, status: int, data: dict):
        super().__init__(str(data))
        self.status = status
        self.data = data


def _invalido(errores: dict) -> MesaError:
    return MesaError(400, {"error": "Revisa los datos de la mesa.", "errores": errores})


def con_ocupacion(mesas):
    """
    Mesas con `ocupados` (invitados sentados, sin pases extra) y `confirmados` (los que asistirán), en una sola
    consulta. Los invitados eliminados no cuentan.
    """
    sentados = Q(invitados__registro_activo=True)
    return mesas.annotate(
        ocupados=Count("invitados", filter=sentados),
        confirmados=Count("invitados", filter=sentados & Q(invitados__estado=EstadoInvitado.CONFIRMADO)),
    ).order_by("numero")


# `mesas`: el queryset de las que puede tocar quien llama (`eventos_service`); fuera de él, 404
def obtener(mesas, pk: int) -> Mesa:
    mesa = con_ocupacion(mesas).filter(pk=pk).first()
    if mesa is None:
        raise MesaError(404, {"error": "La mesa no existe.", "motivo": "mesa_no_encontrada"})
    return mesa


def _numero_ocupado(evento, numero: int, excepto: int = None) -> bool:
    return Mesa.objects.filter(evento=evento, numero=numero).exclude(pk=excepto).exists()


def _error_numero(numero: int) -> MesaError:
    return _invalido({"numero": [f"Ya existe la mesa {numero}."]})


def crear(evento, datos: dict) -> Mesa:
    """`datos`: `{numero?, nombre?, capacidad?}` ya validados. Sin `numero`, el siguiente al mayor que exista."""
    try:
        with transaction.atomic():
            if Mesa.objects.filter(evento=evento).count() >= MAX_MESAS:
                raise MesaError(409, {"error": f"Se pueden registrar hasta {MAX_MESAS} mesas.",
                                      "motivo": "limite_mesas"})
            numero = datos.get("numero")
            if numero is None:
                numero = (Mesa.objects.filter(evento=evento).aggregate(mayor=Max("numero"))["mayor"] or 0) + 1
                if numero > MAX_NUMERO:
                    raise _invalido({"numero": [f"Indica un número de mesa entre 1 y {MAX_NUMERO}."]})
            elif _numero_ocupado(evento, numero):
                raise _error_numero(numero)
            mesa = Mesa.objects.create(evento=evento, numero=numero, **{
                campo: datos[campo] for campo in ("nombre", "capacidad") if campo in datos})
    except IntegrityError:  # otra petición creó ese número a la vez (restricción única)
        raise _error_numero(numero)
    return obtener(evento.mesas, mesa.pk)


def editar(mesas, pk: int, datos: dict) -> Mesa:
    """`datos`: `{numero?, nombre?, capacidad?}` ya validados. La capacidad no baja de los invitados ya sentados."""
    try:
        with transaction.atomic():
            mesa = mesas.select_for_update().filter(pk=pk).first()
            if mesa is None:
                raise MesaError(404, {"error": "La mesa no existe.", "motivo": "mesa_no_encontrada"})
            numero = datos.get("numero", mesa.numero)
            if numero != mesa.numero and _numero_ocupado(mesa.evento_id, numero, excepto=mesa.pk):
                raise _error_numero(numero)
            if "capacidad" in datos:
                ocupados = mesa.invitados.count()
                if datos["capacidad"] < ocupados:
                    raise _invalido({"capacidad": [
                        f"La mesa ya tiene {ocupados} invitado(s): quita algunos antes de reducir la capacidad."]})
            campos = [campo for campo in ("numero", "nombre", "capacidad") if campo in datos]
            for campo in campos:
                setattr(mesa, campo, datos[campo])
            if campos:
                mesa.save(update_fields=[*campos, "actualizado_en"])
    except IntegrityError:
        raise _error_numero(datos.get("numero"))
    return obtener(mesas, pk)


def eliminar(mesas, pk: int) -> int:
    """Elimina la mesa. Sus invitados quedan sin mesa. Devuelve cuántos invitados quedaron libres."""
    with transaction.atomic():
        mesa = mesas.select_for_update().filter(pk=pk).first()
        if mesa is None:
            raise MesaError(404, {"error": "La mesa no existe.", "motivo": "mesa_no_encontrada"})
        # Explícito (y no solo por el SET_NULL de la relación) para dejar la fecha de cambio en cada invitado
        liberados = Invitado.todos.filter(mesa=mesa).update(mesa=None, actualizado_en=timezone.now())
        mesa.delete()
    return liberados


def validar_ids(ids) -> list:
    """Ids de invitados sin repetir, en el orden recibido. 400 si no es una lista de enteros."""
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise MesaError(400, {"error": MENSAJE_IDS, "errores": {"invitado_ids": [MENSAJE_IDS]}})
    ids = list(dict.fromkeys(ids))
    if len(ids) > MAX_INVITADOS_POR_PEDIDO:
        mensaje = f"Se pueden asignar hasta {MAX_INVITADOS_POR_PEDIDO} participantes por vez."
        raise MesaError(400, {"error": mensaje, "errores": {"invitado_ids": [mensaje]}})
    return ids


def validar_mesa(valor):
    """Id de la mesa de destino, o None para quitar la mesa. 400 si no es un entero ni null."""
    if valor is None:
        return None
    if not isinstance(valor, int) or isinstance(valor, bool):
        raise MesaError(400, {"error": MENSAJE_MESA, "errores": {"mesa": [MENSAJE_MESA]}})
    return valor


def asignar(evento, mesa_id, ids: list) -> dict:
    """
    Sienta a esos invitados en la mesa (`mesa_id`) o les quita la mesa (`mesa_id=None`). Un invitado que estaba en
    otra mesa se mueve. La mesa y los invitados son del `evento`. Todo o nada: si no caben todos → 409 `mesa_llena` y no se sienta a ninguno.

    Devuelve `{mesa: <id | None>, asignados, movidos, sin_cambio}`: `asignados` cambiaron de mesa en esta llamada
    (`movidos`: los que venían de otra); `sin_cambio` ya estaban así.
    """
    with transaction.atomic():
        mesa = None
        if mesa_id is not None:
            # El bloqueo de la mesa pone en fila a quienes la llenan a la vez: la capacidad nunca se pasa
            mesa = evento.mesas.select_for_update().filter(pk=mesa_id).first()
            if mesa is None:
                raise MesaError(404, {"error": "La mesa no existe.", "motivo": "mesa_no_encontrada"})
        actuales = dict(Invitado.objects.filter(evento=evento, pk__in=ids).values_list("pk", "mesa_id"))
        faltan = [i for i in ids if i not in actuales]
        if faltan:
            mensaje = f"{len(faltan)} participante(s) ya no existen. Actualiza la lista e inténtalo de nuevo."
            raise MesaError(400, {"error": mensaje, "motivo": "invitados_no_encontrados",
                                  "errores": {"invitado_ids": [mensaje]}})
        por_cambiar = [pk for pk, actual in actuales.items() if actual != mesa_id]
        if mesa is not None and por_cambiar:
            ocupados = mesa.invitados.count()
            libres = max(mesa.capacidad - ocupados, 0)
            if len(por_cambiar) > libres:
                raise MesaError(409, {
                    "motivo": "mesa_llena",
                    "error": (f"La mesa {mesa.numero} no tiene asientos libres." if libres == 0 else
                              f"En la mesa {mesa.numero} solo queda(n) {libres} asiento(s) libre(s) y elegiste "
                              f"{len(por_cambiar)} participante(s)."),
                    "capacidad": mesa.capacidad, "ocupados": ocupados, "disponibles": libres,
                })
        sin_cambio = len(actuales) - len(por_cambiar)
        if por_cambiar:
            # A quien eliminaron desde que se leyó no se le sienta ni se le cuenta
            quedan = set(Invitado.objects.select_for_update().filter(pk__in=por_cambiar).order_by("pk")
                         .values_list("pk", flat=True))
            por_cambiar = [pk for pk in por_cambiar if pk in quedan]
            Invitado.objects.filter(pk__in=por_cambiar).update(mesa=mesa, actualizado_en=timezone.now())
    movidos = sum(1 for pk in por_cambiar if actuales[pk] is not None) if mesa_id is not None else 0
    return {"mesa": mesa_id, "asignados": len(por_cambiar), "movidos": movidos,
            "sin_cambio": sin_cambio}
