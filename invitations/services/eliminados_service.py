"""
Los invitados eliminados de un quinceaños: verlos y restaurarlos (pedido del dueño). Solo el equipo; lo exigen las vistas.

- Eliminar (`Invitado.eliminar`) guarda quién y qué mesa tenía. Restaurar lo devuelve como estaba, pero sin mesa (su sitio
  pudo ocuparse) y con los códigos y permisos de antes anulados: su enlace vuelve a abrir y pide un código nuevo.
- Si ya hay otro igual (`importacion_service.identidad`) o con el mismo documento, no entra salvo que lo confirmen.
  Un anonimizado no se compara con nadie: todos comparten el mismo nombre y ningún contacto.
- No sale ningún correo. `aviso_cancelacion` dice si el invitado cree que su invitación se canceló; si ese aviso aún
  esperaba en un lote, ya no sale. `envios_pendientes`: los otros envíos a medias que lo incluyen; le llegarán si alguien
  los continúa.
"""
import logging
from collections import defaultdict

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from api.models import (
    CodigoVerificacion, Envio, EstadoLote, EstadoMensajeLote, InvitacionManual, Invitado, LoteEnvio, MensajeLote,
    TipoLote, configuracion_panel,
)
from invitations.services import lotes_service
from invitations.services.envio_masivo_service import ENVIOS_EXITOSOS
from invitations.services.eventos_service import MAX_ID, EventoError, bloquear_visible
from invitations.services.importacion_service import identidad
from security.permissions import APLICACION

MAX_ELIMINADOS = 2000  # tope de la lista (no pagina) y de `ids` al restaurar
logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- Aviso de cancelación

def _avisos(ids: list) -> dict:
    """`{id: "enviado" | "dudoso"}` de quienes recibieron el aviso de cancelación y no se les volvió a invitar después."""
    despues = {"invitado": OuterRef("invitado"), "creado_en__gt": OuterRef("creado_en")}
    mensajes = (MensajeLote.objects.filter(invitado__in=ids, lote__tipo=TipoLote.CANCELACION)
                .exclude(estado=EstadoMensajeLote.FALLIDO)
                .exclude(Exists(Envio.objects.filter(estado__in=ENVIOS_EXITOSOS, **despues)))
                .exclude(Exists(InvitacionManual.objects.filter(**despues))))
    # `enviando`: está saliendo ahora o el proceso murió; en los dos casos pudo llegar
    return {m.invitado_id: "enviado" if m.estado == EstadoMensajeLote.ENVIADO else "dudoso"
            for m in mensajes.order_by("pk")}


def _pendientes(evento) -> dict:
    """`{id: {tipos de envío a medias que lo incluyen}}`, también el aviso de cancelación."""
    tipos = defaultdict(set)
    for lote in lotes_service.sin_terminar(evento):
        for pk in lotes_service.pendientes(lote):
            tipos[pk].add(lote.tipo)
    return tipos


def _quitar_de_los_lotes(evento, ids: set) -> None:
    """
    Fuera del aviso que aún no les llegó, también si los vuelven a eliminar. Sin `huella` ni `clave`, repetir aquella
    eliminación abre otro lote en vez de retomar este, que ya no los incluye.
    """
    for lote in LoteEnvio.objects.filter(evento=evento, tipo=TipoLote.CANCELACION, estado=EstadoLote.EN_CURSO):
        destinatarios = lote.parametros["destinatarios"]
        quedan = [i for i in destinatarios if i not in ids]
        if len(quedan) != len(destinatarios):
            lote.parametros = {**lote.parametros, "destinatarios": quedan}
            lote.huella = lote.clave = None
            lote.save(update_fields=["parametros", "huella", "clave"])


# --------------------------------------------------------------------------- Lista

def listar(evento) -> dict:
    """`{total, invitados}`: los últimos `MAX_ELIMINADOS`, del más reciente al más antiguo."""
    eliminados = Invitado.todos.filter(evento=evento, registro_activo=False)
    filas = list(eliminados.select_related("eliminado_por").order_by("-eliminado_en", "-pk")[:MAX_ELIMINADOS])
    config, avisos, esperan = configuracion_panel(evento.pk), _avisos([i.pk for i in filas]), _pendientes(evento)
    con_documento = config.activo("dni")
    return {
        "total": len(filas) if len(filas) < MAX_ELIMINADOS else eliminados.count(),
        "invitados": [{
            "id": i.pk,
            "referencia": i.referencia or "",
            "nombre_completo": config.nombre_visible(i),
            "correo": i.correo,
            "telefono": i.telefono,
            "tipo_doc": i.tipo_doc if con_documento else None,
            "documento": i.documento if con_documento else None,
            "estado": i.estado,
            "activa": i.activa,
            "anonimizado": i.anonimizado_en is not None,
            "pases_asignados": i.pases_asignados,
            "eliminado_en": i.eliminado_en,
            "eliminado_por": _persona(i.eliminado_por),
            "eliminado_por_tipo": "usuario" if i.eliminado_por_id else
                                  "aplicacion" if i.eliminado_por_aplicacion else "desconocido",
            "mesa_anterior": i.mesa_al_eliminar,
            "aviso_cancelacion": avisos.get(i.pk) or ("pendiente" if TipoLote.CANCELACION in esperan[i.pk] else None),
        } for i in filas],
    }


def _persona(usuario) -> dict | None:
    return {"id": str(usuario.pk), "name": usuario.get_full_name() or usuario.get_username()} if usuario else None


# --------------------------------------------------------------------------- Restaurar

def validar_ids(ids) -> list:
    """Sin repetir, en el orden recibido. 400 `errores.ids`."""
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        mensaje = "Envía `ids` con la lista de invitados a restaurar."
    elif len(set(ids)) > MAX_ELIMINADOS:
        mensaje = f"Se pueden restaurar hasta {MAX_ELIMINADOS} invitados por vez."
    else:
        return list(dict.fromkeys(ids))
    raise EventoError(400, {"error": mensaje, "errores": {"ids": [mensaje]}})


class _Vigentes:
    """Los invitados no eliminados, por lo que los hace iguales. Se le agregan los que se van restaurando."""

    def __init__(self, evento, config):
        self.config, self.por_datos, self.por_documento = config, defaultdict(list), defaultdict(list)
        for invitado in Invitado.objects.filter(evento=evento).order_by("pk"):
            self.agregar(invitado)

    def _claves(self, i) -> tuple:
        documento = i.documento.strip().upper() if self.config.activo("dni") else ""
        return identidad(i.nombres, i.ap_paterno, i.ap_materno, i.correo, i.telefono), documento

    def agregar(self, invitado) -> None:
        if invitado.anonimizado_en:
            return
        datos, documento = self._claves(invitado)
        self.por_datos[datos].append(invitado)
        if documento:
            self.por_documento[documento].append(invitado)

    def duplicados(self, invitado) -> list:
        if invitado.anonimizado_en:
            return []
        datos, documento = self._claves(invitado)
        iguales = {i.pk: (i, "documento") for i in self.por_documento.get(documento, ())}
        iguales |= {i.pk: (i, "datos") for i in self.por_datos.get(datos, ())}
        return [{"id": pk, "nombre": self.config.nombre_visible(i), "coincide": coincide}
                for pk, (i, coincide) in sorted(iguales.items())]


ERRORES = {
    "posible_duplicado": "Ya hay un invitado con los mismos datos o el mismo documento.",
    "no_eliminado": "Este invitado no está eliminado.",
    "no_encontrado": "El invitado no existe.",
}


@transaction.atomic
def restaurar(actor, evento, ids: list, confirmar_duplicado: bool = False) -> dict:
    """
    `{restaurados, no_restaurados}`: entra cada uno que puede. `ids`: los de `validar_ids`. Con el evento bloqueado, dos
    restauraciones simultáneas van en fila: 404 si lo eliminaron mientras esperaba.
    """
    evento = bloquear_visible(actor, evento.pk)
    config, ahora = configuracion_panel(evento.pk), timezone.now()
    de_este = Invitado.todos.filter(evento=evento, pk__in=[i for i in ids if 0 < i <= MAX_ID])
    # Solo se bloquean los eliminados: eliminar bloquea a los vigentes, y así las dos nunca se esperan entre sí
    eliminados = {i.pk: i for i in de_este.filter(registro_activo=False).select_for_update().order_by("pk")}
    otros = {i.pk: i for i in de_este.exclude(pk__in=eliminados)}
    vigentes, entran, no_restaurados = _Vigentes(evento, config), [], []

    def rechazar(pk, invitado, motivo, duplicados=()):
        no_restaurados.append({"id": pk, "nombre_completo": config.nombre_visible(invitado) if invitado else None,
                               "motivo": motivo, "error": ERRORES[motivo], "duplicados": list(duplicados)})

    for pk in ids:
        invitado = eliminados.get(pk)
        if invitado is None:
            rechazar(pk, otros.get(pk), "no_eliminado" if pk in otros else "no_encontrado")
        elif not confirmar_duplicado and (duplicados := vigentes.duplicados(invitado)):
            rechazar(pk, invitado, "posible_duplicado", duplicados)
        else:
            vigentes.agregar(invitado)
            entran.append(invitado)

    pks = [i.pk for i in entran]
    if pks:
        Invitado.todos.filter(pk__in=pks).update(
            registro_activo=True, eliminado_en=None, eliminado_por=None, eliminado_por_aplicacion=False,
            mesa_al_eliminar=None, respuesta_cambiada_en=ahora, actualizado_en=ahora)
        CodigoVerificacion.objects.filter(invitado__in=pks, usado=False).update(usado=True)
        _quitar_de_los_lotes(evento, set(pks))
        logger.info("Evento %s: %s restauró a los invitados %s", evento.pk,
                    "una aplicación" if actor is APLICACION else f"el usuario {actor.pk}", pks)
    avisos, pendientes = _avisos(pks), _pendientes(evento) if pks else {}
    return {
        "restaurados": [{"id": i.pk, "nombre_completo": config.nombre_visible(i), "estado": i.estado,
                         "mesa_anterior": i.mesa_al_eliminar, "aviso_cancelacion": avisos.get(i.pk),
                         "envios_pendientes": sorted(pendientes[i.pk])} for i in entran],
        "no_restaurados": no_restaurados,
    }
