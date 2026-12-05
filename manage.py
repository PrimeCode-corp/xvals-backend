#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""
import os
import sys


def main():
    """Run administrative tasks."""
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    # Fuera de Railway, pide confirmación (o --prod) antes de usar la base de producción
    from core.proteccion_bd import confirmar_si_produccion
    execute_from_command_line(confirmar_si_produccion(sys.argv))


if __name__ == '__main__':
    main()
