"""
Acompañantes de un invitado desde el panel (`PUT /api/invitados/<id>/acompanantes/`): los pases 2..N con sus datos,
todos opcionales. Reemplaza la lista; no toca el estado, la respuesta, el consentimiento ni la cantidad de pases.

- `Pase.nombre_completo` sigue siendo el dato que leen los demás (Excel, puerta). `Pase.apellidos` solo dice dónde se
  separa, y es null en los registrados antes de que existiera.
- A quien ya ingresó se le corrigen los datos, pero no se le quita.
"""
from datetime import date

from django.db import transaction

from api.models import EstadoInvitado, Invitado, Pase
from invitations.services.anonimizacion_service import exigir_con_datos
from invitations.services.respuestas_service import MENSAJE_CANCELADO

MAX_NOMBRE = Pase._meta.get_field("nombre_completo").max_length


class AcompanantesError(Exception):
    """Error de dominio: la view responde `status` con `data`."""

    def __init__(self, status: int, data: dict):
        super().__init__(str(data))
        self.status = status
        self.data = data


def error_en_filas(filas: list) -> AcompanantesError:
    """`filas`: un `{campo: [mensajes]}` por acompañante enviado, en su orden (`{}` = sin error)."""
    return AcompanantesError(400, {"error": "Revisa los datos de los acompañantes.", "errores": {"acompanantes": filas}})


def _limpio(texto: str) -> str:
    return " ".join((texto or "").split())


def partes(pase: Pase) -> tuple:
    """`(nombres, apellidos)`, o `(None, None)` si su nombre nunca se separó o cambió después sin separarlo."""
    completo = _limpio(pase.nombre_completo)
    if not completo:
        return "", ""
    apellidos = pase.apellidos
    if apellidos is None:
        return None, None
    if not apellidos:
        return completo, ""
    if completo == apellidos:
        return "", apellidos
    if completo.endswith(f" {apellidos}"):
        return completo[:-len(apellidos) - 1], apellidos
    return None, None


def _edad(nacimiento):
    if nacimiento is None:
        return None
    hoy = date.today()
    return hoy.year - nacimiento.year - ((hoy.month, hoy.day) < (nacimiento.month, nacimiento.day))


def _aplicar(pase: Pase, datos: dict) -> dict:
    """Pone en `pase` lo que llegó (lo ausente no cambia). Devuelve los errores de la fila."""
    enviados = {c: _limpio(datos[c]) for c in ("nombres", "apellidos") if datos.get(c) is not None}
    actuales = dict(zip(("nombres", "apellidos"), partes(pase)))
    if enviados and any(actuales[c] is None and c not in enviados for c in actuales):
        falta = next(c for c in actuales if c not in enviados)
        return {falta: ["Envía los nombres y los apellidos para separar el nombre guardado."]}
    if enviados:
        nuevos = {**actuales, **enviados}
        completo = _limpio(f"{nuevos['nombres']} {nuevos['apellidos']}")
        if len(completo) > MAX_NOMBRE:
            return {"nombres": [f"Los nombres y apellidos admiten hasta {MAX_NOMBRE} caracteres en total."]}
        if completo != _limpio(pase.nombre_completo):
            pase.nombre_completo = completo
        pase.apellidos = nuevos["apellidos"]
    if "dni" in datos:
        pase.dni = datos["dni"]
    if "fecha_nacimiento" in datos and datos["fecha_nacimiento"] != pase.fecha_nacimiento:
        pase.fecha_nacimiento = datos["fecha_nacimiento"]
        pase.edad = _edad(pase.fecha_nacimiento)
    return {}


@transaction.atomic
def reemplazar(invitado: Invitado, lista: list) -> Invitado:
    """
    `lista`: los acompañantes que quedan, ya validados (`AcompananteSerializer`). Con `id` se edita; sin él se crea;
    los que no vienen se quitan. Todo o nada: 409 `cancelado` | `acompanante_no_encontrado` | `ingreso_registrado` |
    `excede_pases`; 400 con los errores por fila. En un anonimizado, solo quitar o dejar pases sin datos: con cualquier
    dato en una fila, 409 `invitado_anonimizado`.
    """
    # El mismo bloqueo que el registro de ingreso: nadie entra por la puerta mientras se reemplaza la lista
    invitado = Invitado.objects.select_for_update().get(pk=invitado.pk)
    if any(set(fila) - {"id"} for fila in lista):
        exigir_con_datos(invitado)
    if invitado.estado == EstadoInvitado.CANCELADO:
        raise AcompanantesError(409, {"motivo": "cancelado", "error": MENSAJE_CANCELADO})
    pases = {p.pk: p for p in invitado.pases.filter(es_titular=False, numero__gt=1).order_by("numero", "pk")}
    ids = [fila["id"] for fila in lista if fila.get("id") is not None]
    if not set(ids) <= set(pases):
        raise AcompanantesError(409, {
            "motivo": "acompanante_no_encontrado",
            "error": "Los acompañantes cambiaron mientras los editabas. Vuelve a abrirlos para ver los actuales."})
    fuera = [p for pk, p in pases.items() if pk not in ids]
    if any(p.ingreso_en for p in fuera):
        raise AcompanantesError(409, {
            "motivo": "ingreso_registrado",
            "error": "No se puede quitar a un acompañante que ya ingresó al evento."})
    # Con sobrantes (le bajaron los pases después) se puede editar y quitar, pero no añadir
    if len(lista) > len(ids) and len(lista) > invitado.pases_asignados:
        raise AcompanantesError(409, {
            "motivo": "excede_pases", "pases_asignados": invitado.pases_asignados,
            "error": "Este invitado no tiene pases extra." if not invitado.pases_asignados else
                     f"Este invitado solo tiene {invitado.pases_asignados} pase(s) extra."})

    filas = [pases[fila["id"]] if fila.get("id") is not None else Pase(invitado=invitado, apellidos="")
             for fila in lista]
    errores = [_aplicar(pase, fila) for pase, fila in zip(filas, lista)]
    if any(errores):
        raise error_en_filas(errores)

    Pase.objects.filter(pk__in=[p.pk for p in fuera]).delete()
    ocupados = {pases[pk].numero for pk in ids} | {1}
    numero = 2
    for pase in filas:
        if pase.pk is None:
            while numero in ocupados:
                numero += 1
            pase.numero = numero
            ocupados.add(numero)
            pase.save()
        else:
            pase.save(update_fields=["nombre_completo", "apellidos", "dni", "fecha_nacimiento", "edad"])
    return Invitado.objects.get(pk=invitado.pk)
