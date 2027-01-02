"""Búsqueda de soporte por referencia (`soporte_service`)."""
import logging
import math

from rest_framework.exceptions import Throttled
from rest_framework.response import Response

from common.red import _ip_cliente
from common.throttling import ThrottlePorIp
from invitations.serializers import BuscarReferenciaSerializer
from invitations.services import soporte_service
from invitations.services.eventos_service import EventoError
from invitations.views.base import VistaDeEvento
from security.permissions import PermisoPanel, PermisoUsuario

logger = logging.getLogger(__name__)


class BuscarReferenciaView(VistaDeEvento):
    """
    `POST /api/soporte/buscar-referencia/ {referencia}` → 200 `{referencia, evento, invitado | null}`. Busca en todos los
    quinceaños, sin `?evento=`. 400 `errores.referencia`; 404 `referencia_no_encontrada`; 429 `demasiadas_solicitudes`.
    Solo superadmin y administrador, siempre con su usuario: cada búsqueda queda a su nombre. Es POST porque escribe ese
    registro y gasta el límite: nadie debe repetirla por su cuenta.
    """
    permission_classes = [PermisoUsuario, PermisoPanel]
    area = None  # sin área no entran los demás roles
    solo_usuarios = True  # ni una aplicación
    throttle_classes = [ThrottlePorIp]  # aquí cuenta por usuario: DRF solo mira la IP de quien no tiene sesión
    throttle_scope = "soporte"

    def post(self, request):
        serializer = BuscarReferenciaSerializer(data=request.data)
        if not serializer.is_valid():
            raise EventoError(400, {"error": "Revisa la referencia.", "errores": serializer.errors})
        return Response(soporte_service.buscar(request.user, serializer.validated_data["referencia"]))

    def throttled(self, request, wait):
        espera = math.ceil(wait) if wait else 60
        logger.warning("Límite de búsquedas de soporte: usuario %s, ip %s", request.user.pk, _ip_cliente(request))
        exc = Throttled(wait=espera)  # DRF pone `Retry-After`
        exc.detail = {"motivo": "demasiadas_solicitudes", "reintentar_en": espera,
                      "error": "Hiciste demasiadas búsquedas. Inténtalo más tarde."}
        raise exc
