"""Vistas de las mesas del evento (`mesas_service`): lista, alta, edición, baja y asignación de invitados."""
from rest_framework import status
from rest_framework.response import Response

from invitations.serializers import MesaSerializer
from invitations.services import mesas_service
from invitations.views.base import VistaDeEvento
from security.permissions import Area


class VistaMesas(VistaDeEvento):
    """Base: los `MesaError` del servicio salen como su `status` y `data` (`{error, motivo?, errores?}`)."""
    area = Area.MESAS

    def handle_exception(self, exc):
        if isinstance(exc, mesas_service.MesaError):
            return Response(exc.data, status=exc.status)
        return super().handle_exception(exc)

    @staticmethod
    def validar(request, parcial: bool = False) -> dict:
        serializer = MesaSerializer(data=request.data, partial=parcial)
        if not serializer.is_valid():
            raise mesas_service.MesaError(400, {"error": "Revisa los datos de la mesa.",
                                               "errores": serializer.errors})
        return serializer.validated_data


class MesaListCreateView(VistaMesas):
    """
    `GET /api/mesas/`: todas las mesas por número, cada una con `ocupados`, `disponibles` y `confirmados`
    (cuentan invitados, nunca pases extra). Quién está en cada mesa sale de `/api/invitados/` (`mesa`).
    `POST /api/mesas/ {numero?, nombre?, capacidad?}` → 201; sin `numero`, el siguiente; `capacidad` 10 por defecto.
    400 `{error, errores}`; 409 `limite_mesas`.
    """

    def get(self, request):
        return Response(MesaSerializer(mesas_service.con_ocupacion(self.evento.mesas), many=True).data)

    def post(self, request):
        mesa = mesas_service.crear(self.evento, self.validar(request))
        return Response(MesaSerializer(mesa).data, status=status.HTTP_201_CREATED)


class MesaDetailView(VistaMesas):
    """
    `GET | PATCH | DELETE /api/mesas/<id>/`. `PATCH {numero?, nombre?, capacidad?}`: la capacidad no puede quedar
    por debajo de los invitados ya sentados (400 `errores.capacidad`). `DELETE` → 200 `{liberados}`: la mesa se
    elimina y sus invitados quedan sin mesa. 404 `mesa_no_encontrada`.
    """

    def get(self, request, pk):
        return Response(MesaSerializer(mesas_service.obtener(self.mesas(), pk)).data)

    def patch(self, request, pk):
        mesa = mesas_service.editar(self.mesas(), pk, self.validar(request, parcial=True))
        return Response(MesaSerializer(mesa).data)

    def delete(self, request, pk):
        return Response({"liberados": mesas_service.eliminar(self.mesas(), pk)})


class AsignarMesaView(VistaMesas):
    """
    `POST /api/mesas/asignar/ {mesa: <id> | null, invitado_ids: [..]}`: sienta a esos invitados en la mesa, o les
    quita la mesa con `mesa: null`. Quien estaba en otra mesa se mueve (un invitado, una mesa). Todo o nada.
    200 `{mesa, asignados, movidos, sin_cambio}`; 400 `{error, errores}` (`invitados_no_encontrados` si alguno ya
    no existe); 404 `mesa_no_encontrada`; 409 `mesa_llena` con `{capacidad, ocupados, disponibles}`.
    """

    def post(self, request):
        ids = mesas_service.validar_ids(request.data.get("invitado_ids"))
        if "mesa" not in request.data:
            raise mesas_service.MesaError(400, {"error": mesas_service.MENSAJE_MESA,
                                               "errores": {"mesa": [mesas_service.MENSAJE_MESA]}})
        mesa = mesas_service.validar_mesa(request.data.get("mesa"))
        return Response(mesas_service.asignar(self.evento, mesa, ids))
