"""Vistas transversales: healthcheck de Railway y diagnóstico de red (solo superadmin)."""

from django.db import connection
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from common.services import diagnostico_service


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
    """`GET /api/salud/`: público y sin datos, para el healthcheck de Railway."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            connection.ensure_connection()
        except Exception:
            return Response({"ok": False}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({"ok": True})
