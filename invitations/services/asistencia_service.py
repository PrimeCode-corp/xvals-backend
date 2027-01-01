"""
Asistencia en la puerta del evento (`GET /api/asistencia/`, `POST /api/invitados/<id>/ingreso/`).

- El ingreso se guarda en los pases (`Pase.ingreso_en`), uno por persona que entra: el pase 1 es el invitado y los
  pases 2..N, sus pases extra. No hay otra tabla ni otro contador: la cancelación y el historial de respuestas ya
  leen ese dato (`ingreso_registrado`), y la exportación también ("INGRESO AL EVENTO").
- Registrar el ingreso marca al invitado y dice con cuántos de sus pases extra entra (0 a `pases_asignados`). Se
  puede volver a enviar para corregir la cantidad (llegó otro acompañante, o se contó de más) y deshacer todo.
- Solo ingresa quien está **confirmado**. A un pendiente o a quien dijo que no hay que inscribirlo antes desde el
  panel; una invitación cancelada se reactiva primero.
- Los pases extra que no existían se crean aquí sin nombre; al corregir a menos, esos se borran y los que el panel
  registró con datos (acompañantes) solo pierden su ingreso.
"""
from django.db import transaction
from django.db.models import Count, Min, Q
from django.utils import timezone

from api.models import EstadoInvitado, Invitado, Pase, configuracion_panel

MAX_INVITADOS = 5000  # tope de la lista (`GET /api/asistencia/` no pagina)

MENSAJE_INGRESO = "Envía `ingreso` con true (registrar) o false (deshacer)."
MENSAJE_EXTRAS = "Envía `extras` con cuántos pases extra ingresan (un número desde 0)."
INSCRIBIR = "Inscríbelo desde Participantes para registrar su ingreso."
# (qué pasa, qué hacer). A un anonimizado ya no se le puede inscribir: solo se dice qué pasa
MENSAJES_SIN_CONFIRMAR = {
    EstadoInvitado.PENDIENTE: ("Este invitado aún no confirmó su asistencia.", INSCRIBIR),
    EstadoInvitado.RECHAZADO: ("Este invitado respondió que no asistirá.", INSCRIBIR),
    EstadoInvitado.CANCELADO: ("La invitación de este invitado está cancelada.", "Reactívala para registrar su ingreso."),
}


class AsistenciaError(Exception):
    """Error de dominio: la view responde `status` con `data` (`{error, motivo?, errores?}`)."""

    def __init__(self, status: int, data: dict):
        super().__init__(str(data))
        self.status = status
        self.data = data


def _con_ingresos(queryset):
    """Invitados con `ingreso_en` (el del titular) y `extras_ingresados`, y su mesa, en una sola consulta."""
    return queryset.select_related("mesa").annotate(
        ingreso_en=Min("pases__ingreso_en", filter=Q(pases__numero=1)),
        extras_ingresados=Count("pases", filter=Q(pases__numero__gt=1, pases__ingreso_en__isnull=False)),
    )


def _fila(invitado, config) -> dict:
    mesa = invitado.mesa
    return {
        "id": invitado.pk,
        "referencia": invitado.referencia or "",
        "nombre_completo": config.nombre_visible(invitado),
        "telefono": invitado.telefono,
        "estado": invitado.estado,
        "anonimizado": invitado.anonimizado_en is not None,
        "puede_ingresar": invitado.estado == EstadoInvitado.CONFIRMADO,
        "pases_extra": invitado.pases_asignados,
        "mesa": {"id": mesa.pk, "numero": mesa.numero, "nombre": mesa.nombre} if mesa else None,
        "ingreso_en": invitado.ingreso_en,
        "extras_ingresados": invitado.extras_ingresados,
    }


def listar(evento) -> dict:
    """
    `{resumen, invitados}`: todos los invitados del evento no eliminados, por nombre. `resumen` cuenta a quienes se espera
    (confirmados, o con algún ingreso) y a quienes ya entraron, en invitados y en personas (titular + pases extra).
    """
    config = configuracion_panel(evento.pk)
    invitados = list(_con_ingresos(Invitado.objects.filter(evento=evento))
                     .order_by("nombres", "ap_paterno", "ap_materno", "pk")[:MAX_INVITADOS])
    esperados = [i for i in invitados
                 if i.estado == EstadoInvitado.CONFIRMADO or i.ingreso_en or i.extras_ingresados]
    return {
        "resumen": {
            "invitados": len(esperados),
            "invitados_ingresados": sum(1 for i in invitados if i.ingreso_en),
            "personas": sum(i.pases_totales for i in esperados),
            "personas_ingresadas": sum((1 if i.ingreso_en else 0) + i.extras_ingresados for i in invitados),
        },
        "invitados": [_fila(i, config) for i in invitados],
    }


def obtener(pk: int) -> dict:
    invitado = _con_ingresos(Invitado.objects.filter(pk=pk)).first()
    if invitado is None:
        raise _no_encontrado()
    return _fila(invitado, configuracion_panel(invitado.evento_id))


def _no_encontrado() -> AsistenciaError:
    return AsistenciaError(404, {"error": "El invitado no existe.", "motivo": "invitado_no_encontrado"})


def _invalido(campo: str, mensaje: str) -> AsistenciaError:
    return AsistenciaError(400, {"error": mensaje, "errores": {campo: [mensaje]}})


def validar(datos) -> tuple:
    """`(ingreso, extras | None)` de `{ingreso: bool, extras?: int}`. 400 `{error, errores}` si no tiene esa forma."""
    datos = datos if isinstance(datos, dict) else {}
    ingreso = datos.get("ingreso")
    if not isinstance(ingreso, bool):
        raise _invalido("ingreso", MENSAJE_INGRESO)
    extras = datos.get("extras")
    if extras is not None and (not isinstance(extras, int) or isinstance(extras, bool) or extras < 0):
        raise _invalido("extras", MENSAJE_EXTRAS)
    if not ingreso and extras:
        raise _invalido("extras", "Deshacer el ingreso quita también a sus pases extra: no envíes `extras`.")
    return ingreso, extras


def _creado_en_puerta(pase: Pase, invitado: Invitado) -> bool:
    """Un pase extra sin datos y fuera de los que confirmó el panel: lo creó el registro de ingreso."""
    return (not pase.nombre_completo and not pase.dni and pase.fecha_nacimiento is None and pase.edad is None
            and pase.numero > invitado.pases_confirmados)


def _ajustar_extras(invitado: Invitado, pases: dict, cantidad: int, ahora) -> None:
    """Deja `cantidad` pases extra (2..N) con ingreso: marca o crea los que faltan, o quita los últimos."""
    extras = [pases[numero] for numero in sorted(pases) if numero > 1]
    dentro = [p for p in extras if p.ingreso_en]
    faltan = cantidad - len(dentro)
    if faltan > 0:
        for pase in [p for p in extras if not p.ingreso_en][:faltan]:
            pase.ingreso_en = ahora
            pase.save(update_fields=["ingreso_en"])
            faltan -= 1
        numero = 2
        while faltan > 0:
            if numero not in pases:
                pases[numero] = Pase.objects.create(invitado=invitado, numero=numero, ingreso_en=ahora)
                faltan -= 1
            numero += 1
    elif faltan < 0:
        ultimos = sorted(dentro, key=lambda p: (p.ingreso_en, p.numero), reverse=True)[:-faltan]
        for pase in ultimos:
            if _creado_en_puerta(pase, invitado):
                pase.delete()
            else:
                pase.ingreso_en = None
                pase.save(update_fields=["ingreso_en"])


def registrar(invitados, pk: int, ingreso: bool, extras: int = None) -> dict:
    """
    `invitados`: el queryset de los que puede tocar quien llama (`eventos_service`); fuera de él, 404.
    `ingreso=True`: el invitado entra (si ya había entrado, conserva su hora) con `extras` de sus pases extra; sin
    `extras`, se quedan los que ya tenía. `ingreso=False`: deshace el ingreso del invitado y de sus pases extra.
    Repetir la llamada no cambia nada. Devuelve la fila del invitado como en la lista.

    404 `invitado_no_encontrado`; 409 `no_confirmado` | `cancelado`; 400 `errores.extras` si pide más pases extra
    de los que tiene.
    """
    with transaction.atomic():
        # El bloqueo del invitado pone en fila a dos puertas que lo registran a la vez
        invitado = invitados.select_for_update().filter(pk=pk).first()
        if invitado is None:
            raise _no_encontrado()
        pases = {p.numero: p for p in Pase.objects.filter(invitado=invitado).order_by("numero", "pk")}
        titular = pases.get(1)
        ahora = timezone.now()

        if not ingreso:
            if titular is not None and titular.ingreso_en:
                titular.ingreso_en = None
                titular.save(update_fields=["ingreso_en"])
            _ajustar_extras(invitado, pases, 0, ahora)
        else:
            ya_ingreso = titular is not None and titular.ingreso_en is not None
            if invitado.estado != EstadoInvitado.CONFIRMADO and not ya_ingreso:
                cancelado = invitado.estado == EstadoInvitado.CANCELADO
                que_pasa, que_hacer = MENSAJES_SIN_CONFIRMAR[invitado.estado]
                raise AsistenciaError(409, {"motivo": "cancelado" if cancelado else "no_confirmado",
                                            "error": que_pasa if invitado.anonimizado_en else f"{que_pasa} {que_hacer}"})
            dentro = sum(1 for numero, p in pases.items() if numero > 1 and p.ingreso_en)
            extras = dentro if extras is None else extras
            # Bajar la cantidad siempre se puede (aunque el anfitrión le haya reducido los pases después)
            if extras > dentro and extras > invitado.pases_asignados:
                raise _invalido("extras", "Este invitado no tiene pases extra." if not invitado.pases_asignados else
                                f"Este invitado solo tiene {invitado.pases_asignados} pase(s) extra.")
            if titular is None:
                pases[1] = Pase.objects.create(
                    invitado=invitado, numero=1, es_titular=True, nombre_completo=invitado.nombre_completo,
                    dni=invitado.dni, fecha_nacimiento=invitado.fecha_nacimiento, edad=invitado.edad,
                    ingreso_en=ahora)
            elif not titular.ingreso_en:
                titular.ingreso_en = ahora
                titular.save(update_fields=["ingreso_en"])
            _ajustar_extras(invitado, pases, extras, ahora)
    return obtener(pk)
