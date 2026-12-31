"""Vistas de los quinceaños (`eventos_service`)."""
from rest_framework import status
from rest_framework.response import Response

from invitations.serializers import (
    EventoEliminadoSerializer, EventoSerializer, InvitacionWebSerializer, RechazarDesvinculacionSerializer,
    RestaurarEventoSerializer, TextoOpcionalSerializer,
)
from invitations.services import credencial_service, desvinculacion_service, eventos_service
from invitations.views.base import VistaDeEvento, actor_de
from security.permissions import Area


def _validar(data, evento=None) -> dict:
    return _limpios(EventoSerializer(evento, data=data, partial=evento is not None))


def _limpios(serializer) -> dict:
    if not serializer.is_valid():
        raise eventos_service.EventoError(400, {"error": "Revisa los datos del quinceaños.",
                                                "errores": serializer.errors})
    return serializer.validated_data


class VistaEventos(VistaDeEvento):
    area = Area.EVENTOS

    def detalle(self, pk) -> dict:
        evento = eventos_service.obtener(actor_de(self.request), pk)
        return EventoSerializer(evento, context={"rol": self.rol}).data

    def para_escribir(self, pk):
        evento = eventos_service.resolver_evento(actor_de(self.request), pk)
        eventos_service.exigir_escritura(self.rol, self.area, evento)
        return evento


class EventoListCreateView(VistaEventos):
    """
    `GET /api/eventos/`: los que ve quien llama, del más reciente al más antiguo. `POST` → 201 el evento creado.
    400 `{error, errores}`; 403 `asignacion_no_permitida`; 409 `limite_eventos` | `anfitrion_con_evento`.
    """

    def get(self, request):
        return Response(EventoSerializer(eventos_service.listar(actor_de(request)), many=True,
                                         context={"rol": self.rol}).data)

    def post(self, request):
        evento = eventos_service.crear(actor_de(request), _validar(request.data))
        return Response(self.detalle(evento.pk), status=status.HTTP_201_CREATED)


class EventoDetailView(VistaEventos):
    """
    `GET | PATCH | DELETE /api/eventos/<id>/`. Finalizar o reabrir: `PATCH {estado}`. `DELETE` → 204: borrado
    lógico, el equipo puede restaurarlo. 404 `evento_no_encontrado`, también si es ajeno; 403 `evento_con_planner` a su
    anfitrión; 409 `solicitud_del_anfitrion` al planner si el anfitrión pidió separarse. `planner_id` y `anfitrion_id`: mismos errores que en el alta.
    """

    def get(self, request, pk):
        return Response(self.detalle(pk))

    def patch(self, request, pk):
        evento = self.para_escribir(pk)
        eventos_service.actualizar(actor_de(request), evento, _validar(request.data, evento))
        return Response(self.detalle(pk))

    def delete(self, request, pk):
        eventos_service.eliminar(actor_de(request), self.para_escribir(pk))
        return Response(status=status.HTTP_204_NO_CONTENT)


class DesvincularEventoView(VistaEventos):
    """
    `POST /api/eventos/<id>/desvincular/ {conserva: "planner" | "anfitrion"}` → 200 `{conserva, evento}`; `evento` es null
    si quien llama deja de verlo. Errores: `eventos_service.desvincular`; quién puede, `DUENOS_EDITABLES`.
    """

    def post(self, request, pk):
        conserva = request.data.get("conserva")
        if conserva not in eventos_service.CONSERVA:
            mensaje = "Elige quién conserva el quinceaños: planner o anfitrion."
            raise eventos_service.EventoError(400, {"error": mensaje, "errores": {"conserva": [mensaje]}})
        eventos_service.desvincular(actor_de(request), pk, conserva)
        visible = eventos_service.eventos_visibles(actor_de(request)).filter(pk=pk).exists()
        return Response({"conserva": conserva, "evento": self.detalle(pk) if visible else None})


class SolicitarDesvinculacionView(VistaEventos):
    """
    `POST /api/eventos/<id>/solicitar-desvinculacion/ {motivo?}` → 200 el evento. Solo su anfitrión. Errores de las tres
    rutas: `desvinculacion_service`.
    """

    def post(self, request, pk):
        datos = _limpios(TextoOpcionalSerializer(data=request.data))
        desvinculacion_service.solicitar(actor_de(request), pk, datos["motivo"])
        return Response(self.detalle(pk))


class RechazarDesvinculacionView(VistaEventos):
    """`POST /api/eventos/<id>/rechazar-desvinculacion/ {respuesta}` → 200 el evento. Su planner o, reportada, el equipo."""

    def post(self, request, pk):
        datos = _limpios(RechazarDesvinculacionSerializer(data=request.data))
        desvinculacion_service.rechazar(actor_de(request), pk, datos["respuesta"])
        return Response(self.detalle(pk))


class ReportarDesvinculacionView(VistaEventos):
    """`POST /api/eventos/<id>/reportar-desvinculacion/ {reporte?}` → 200 el evento. Solo su anfitrión."""

    def post(self, request, pk):
        datos = _limpios(TextoOpcionalSerializer(data=request.data))
        desvinculacion_service.reportar(actor_de(request), pk, datos["reporte"])
        return Response(self.detalle(pk))


class EventosEliminadosView(VistaEventos):
    """`GET /api/eventos/eliminados/`: del eliminado más reciente al más antiguo. Solo superadmin y administrador."""
    area = None  # sin área no entran los demás roles
    solo_usuarios = True  # ni una aplicación

    def get(self, request):
        return Response(EventoEliminadoSerializer(eventos_service.listar_eliminados(), many=True).data)


class RestaurarEventoView(VistaEventos):
    """
    `POST /api/eventos/<id>/restaurar/ {planner_id?, anfitrion_id?}` → 200 el evento. Errores: `eventos_service.restaurar`.
    Solo superadmin y administrador.
    """
    area = None
    solo_usuarios = True

    def post(self, request, pk):
        eventos_service.restaurar(actor_de(request), pk, _limpios(RestaurarEventoSerializer(data=request.data)))
        return Response(self.detalle(pk))


class InvitacionWebView(VistaEventos):
    """
    `POST /api/eventos/<id>/invitacion-web/ {estado: "sin_tarjeta" | "publicada" | "retirada"}` → 200 el evento. Solo
    superadmin y administrador.
    """
    area = None
    solo_usuarios = True

    def post(self, request, pk):
        datos = _limpios(InvitacionWebSerializer(data=request.data))
        eventos_service.cambiar_invitacion_web(actor_de(request), pk, datos["estado"])
        return Response(self.detalle(pk))


class CredencialEventoView(VistaEventos):
    """
    `/api/eventos/<id>/credencial/` (`credencial_service`). `GET` → `{credencial}`; `POST` → 201 `{credencial, secret_token}`,
    la única vez que se ve el secret. 409 `credencial_existente`. Solo superadmin y administrador.
    """
    area = None
    solo_usuarios = True

    def get(self, request, pk):
        return Response(credencial_service.ver(actor_de(request), pk))

    def post(self, request, pk):
        return Response(credencial_service.generar(actor_de(request), pk), status=status.HTTP_201_CREATED)


class RotarCredencialView(VistaEventos):
    """`POST /api/eventos/<id>/credencial/rotar/` → 200 `{credencial, secret_token}`. 409 `sin_credencial`."""
    area = None
    solo_usuarios = True

    def post(self, request, pk):
        return Response(credencial_service.rotar(actor_de(request), pk))


class RevocarCredencialView(VistaEventos):
    """`POST /api/eventos/<id>/credencial/revocar/` → 200 `{credencial}`. 409 `sin_credencial`."""
    area = None
    solo_usuarios = True

    def post(self, request, pk):
        return Response(credencial_service.revocar(actor_de(request), pk))
