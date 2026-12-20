"""Vistas de la asistencia en la puerta del evento (`asistencia_service`)."""
from rest_framework.response import Response
from rest_framework.views import APIView

from invitations.services import asistencia_service


class VistaAsistencia(APIView):
    """Base: los `AsistenciaError` del servicio salen como su `status` y `data` (`{error, motivo?, errores?}`)."""

    def handle_exception(self, exc):
        if isinstance(exc, asistencia_service.AsistenciaError):
            return Response(exc.data, status=exc.status)
        return super().handle_exception(exc)


class AsistenciaView(VistaAsistencia):
    """
    `GET /api/asistencia/` → 200 `{resumen, invitados}`: todos los invitados no eliminados, por nombre, cada uno con
    `{id, nombre_completo, telefono, estado, puede_ingresar, pases_extra, mesa, ingreso_en, extras_ingresados}`.
    `resumen`: `{invitados, invitados_ingresados, personas, personas_ingresadas}` (personas = titular + pases extra).
    """
    lectura_cliente = True  # el rol cliente puede leer (GET)

    def get(self, request):
        return Response(asistencia_service.listar())


class IngresoInvitadoView(VistaAsistencia):
    """
    `POST /api/invitados/<id>/ingreso/ {ingreso: true, extras?: n}`: registra que el invitado entró, con `n` de sus
    pases extra (sin `extras`, los que ya tenía); repetirlo corrige la cantidad. `{ingreso: false}` deshace todo.
    200 = la fila del invitado como en `GET /api/asistencia/`. 400 `{error, errores}`; 404
    `invitado_no_encontrado`; 409 `no_confirmado` | `cancelado`.
    """

    def post(self, request, pk):
        ingreso, extras = asistencia_service.validar(request.data)
        return Response(asistencia_service.registrar(pk, ingreso, extras))
