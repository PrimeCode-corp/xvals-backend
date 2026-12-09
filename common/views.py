"""Vistas transversales: healthcheck de Railway y diagnóstico de red (solo superadmin)."""

from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from common.services import diagnostico_service, salud_service


class DiagnosticoRedView(APIView):
    """`GET /api/diagnostico/red/` (solo superadmin, solo lectura): cabeceras de proxy, IP resuelta y caché."""
    solo_superadmin = True

    def get(self, request):
        meta = request.META
        return Response(diagnostico_service.diagnostico_red({
            "remote_addr": meta.get("REMOTE_ADDR", ""),
            "x_forwarded_for": meta.get("HTTP_X_FORWARDED_FOR", ""),
            "x_real_ip": meta.get("HTTP_X_REAL_IP", ""),
            "cf_connecting_ip": meta.get("HTTP_CF_CONNECTING_IP", ""),
            "cf_ray": meta.get("HTTP_CF_RAY", ""),
            "x_railway_edge": meta.get("HTTP_X_RAILWAY_EDGE", ""),
        }))


class SaludView(APIView):
    """`GET /api/salud/`: público y sin datos, para el healthcheck de Railway. 200 `{ok: true}`; 503
    `{ok: false, motivo: "base_no_disponible" | "migraciones_pendientes", error, pendientes?}` cuando la base no
    responde o este código tiene migraciones sin aplicar (`salud_service`): el deploy falla y sigue el anterior."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def handle_exception(self, exc):
        if isinstance(exc, salud_service.SaludError):
            return Response(exc.data, status=exc.status)
        return super().handle_exception(exc)

    def get(self, request):
        salud_service.comprobar()
        return Response({"ok": True})
