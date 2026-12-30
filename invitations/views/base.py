"""Base de las vistas del panel que trabajan con un quinceaños (`eventos_service`)."""
from django.conf import settings
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response
from rest_framework.views import APIView

from api.models import Envio, Invitado, LoteEnvio, Mesa
from invitations.services import eventos_service
from security.permissions import SIN_PERMISO, Area, Nivel, nivel


def es_verdadero(valor) -> bool:
    return str(valor or '').strip().lower() in ('1', 'true', 't', 'si', 'sí', 'on')


def actor_de(request):
    """
    Quién llama, para `eventos_service`: el usuario del panel, `APLICACION` (`ClienteApi` con acceso al panel, o la
    API abierta con `API_REQUIERE_TOKEN=False` en desarrollo) o None, que no ve ningún evento.
    """
    auth = request.auth if isinstance(request.auth, dict) else {}
    if auth.get("type") == "access":
        return request.user
    if auth.get("type") == "cliente" and auth.get("acceso") == "panel":
        return eventos_service.APLICACION
    return None if getattr(settings, "API_REQUIERE_TOKEN", True) else eventos_service.APLICACION


class VistaDeEvento(APIView):
    """
    - `area` (`security.permissions.Area`): obligatoria; dice qué puede cada rol en la vista.
    - `self.evento`: el de `?evento=<id>` o, sin él, el único visible (400 `evento_requerido` si hay varios). Al
      escribir, además, 403 `evento_con_planner` si a quien llama solo se le deja en uno sin planner.
    - `self.invitados()` / `self.mesas()`: los que puede tocar quien llama, para las rutas que ya traen el id. Con
      `?evento=` se limitan a ese evento.
    - `self.avisar()`: si la petición pide avisar al invitado; 403 si quien llama no puede hacer envíos.
    Ninguna vista del panel debe consultar `Invitado`, `Mesa` o `Envio` sin pasar por aquí.
    """
    area = None

    @property
    def rol(self) -> str:
        if not hasattr(self, "_rol"):
            self._rol = eventos_service.rol_de(actor_de(self.request))
        return self._rol

    @property
    def escribe(self) -> bool:
        return self.request.method not in SAFE_METHODS

    def avisar(self) -> bool:
        pedido = es_verdadero(self.request.data.get("avisar"))
        if pedido and nivel(self.rol, Area.ENVIOS) < Nivel.ESCRIBIR:
            raise eventos_service.EventoError(403, SIN_PERMISO)
        return pedido

    @property
    def evento(self):
        if not hasattr(self, "_evento"):
            self._evento = eventos_service.resolver_evento(
                actor_de(self.request), self.request.query_params.get("evento"))
            if self.escribe:
                eventos_service.exigir_escritura(self.rol, self.area, self._evento)
        return self._evento

    def _del_alcance(self, queryset):
        if self.request.query_params.get("evento"):
            return queryset.filter(evento=self.evento)
        eventos = eventos_service.eventos_visibles(actor_de(self.request))
        if self.escribe and nivel(self.rol, self.area) < Nivel.ESCRIBIR:
            eventos = eventos.filter(planner=None)
        return queryset.filter(evento__in=eventos)

    def invitados(self):
        return self._del_alcance(Invitado.objects.all())

    def invitado(self, **busqueda) -> Invitado:
        return get_object_or_404(self.invitados(), **busqueda)

    def mesas(self):
        return self._del_alcance(Mesa.objects.all())

    def lotes(self):
        return self._del_alcance(LoteEnvio.objects.all())

    def envios(self):
        return Envio.objects.filter(invitado__evento=self.evento)

    def handle_exception(self, exc):
        if isinstance(exc, eventos_service.EventoError):
            return Response(exc.data, status=exc.status)
        if isinstance(exc, Invitado.DoesNotExist):
            # Lo eliminaron entre que la vista lo leyó y el servicio lo bloqueó: el mismo 404 de `invitado()`
            exc = Http404("No Invitado matches the given query.")
        return super().handle_exception(exc)
