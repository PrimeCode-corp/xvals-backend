"""Datos de prueba de la invitación (no es un módulo de tests: el descubrimiento no lo registra). Código OTP
fijo que devuelven los tests al parchear `invitacion_service.secrets.randbelow`."""

OTP_FIJO = "123456"


def evento_de_prueba():
    """El evento del test (el primero que haya creado) o uno nuevo: todo invitado y toda configuración es de alguno."""
    from api.models import Evento
    return Evento.objects.order_by("pk").first() or Evento.objects.create(
        slug="xv-prueba", nombre_quinceanera="Amanda Claribel")


def config_de_prueba(**campos):
    """La configuración del evento del test, con esos campos cambiados (guarda la fila si llegan campos)."""
    from api.models import ConfiguracionPanel, configuracion_panel
    evento = evento_de_prueba()
    if campos:
        ConfiguracionPanel.objects.update_or_create(evento=evento, defaults=campos)
    return configuracion_panel(evento.pk)


def con_inscripcion(invitado):
    """
    Le deja al invitado una inscripción (un "sí" con edad como respuesta vigente) sin cambiar su estado: lo que
    exige "marcar como confirmado" (`respuestas_service.exigir_inscripcion`). Devuelve el invitado.
    """
    from api.models import Invitado, RespuestaInvitado
    respuesta = RespuestaInvitado.objects.create(invitado=invitado, asistencia="si", edad=30, consentimiento="on",
                                                 verificado_por="panel")
    Invitado.objects.filter(pk=invitado.pk).update(respuesta_vigente=respuesta)
    return invitado


def esperar_bloqueo(hilo):
    """
    Con PostgreSQL y dentro de una transacción: vuelve cuando el otro hilo ya espera por una fila que esta tiene bloqueada.
    Así un test de simultaneidad provoca el cruce en cada ronda, sin depender del azar.
    """
    import time
    from django.db import connection
    limite = time.monotonic() + 15
    while time.monotonic() < limite and hilo.is_alive():
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_locks WHERE NOT granted"
                           " AND pg_backend_pid() = ANY(pg_blocking_pids(pid))")
            if cursor.fetchone()[0]:
                return
        time.sleep(0.005)
    raise AssertionError("El otro hilo no llegó a esperar el bloqueo: el cruce no ocurrió.")


def en_otro_hilo(accion) -> tuple:
    """`(hilo sin iniciar, resultados)`: al terminar, el resultado de `accion()` o su excepción."""
    import threading
    from django.db import connections
    resultados = []

    def correr():
        try:
            resultados.append(accion())
        except Exception as e:
            resultados.append(e)
        finally:
            connections.close_all()
    return threading.Thread(target=correr), resultados
