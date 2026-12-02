from django.apps import AppConfig


class CommonConfig(AppConfig):
    """Piezas transversales sin modelos ni dominio: IP real, throttle por IP, utilidades, salud y diagnóstico. No importa de ninguna otra app del proyecto."""

    name = "common"
    label = "common"
