"""
Pasa los datos de "un solo quinceaños" a "por evento": cada invitado y lote sin evento, y la fila única de
`ConfiguracionPanel`, quedan en el evento que el código anterior usaba (`Evento.objects.first()`, por fecha).

Compatible con el contenedor anterior mientras sigue atendiendo: la configuración conserva su `pk=1`, que es como él la
lee y la guarda. Por eso también se crea si no existía: si la creara él después, quedaría sin evento.
"""
from django.core.management.color import no_style
from django.db import migrations
from django.db.models import F


def a_su_evento(apps, schema_editor):
    Evento, Invitado, LoteEnvio, Configuracion = (
        apps.get_model("api", m) for m in ("Evento", "Invitado", "LoteEnvio", "ConfiguracionPanel"))
    bd = schema_editor.connection.alias
    sin_evento = Invitado.objects.using(bd).filter(evento=None)
    evento = Evento.objects.using(bd).order_by(F("fecha").asc(nulls_last=True), "pk").first()
    if evento is None and sin_evento.exists():
        # El nombre con el que ya les llegaban los mensajes a los invitados sin evento
        evento = Evento.objects.using(bd).create(slug="xv-amanda", nombre_quinceanera="Amanda Claribel")
    if evento is None:
        return
    sin_evento.update(evento=evento)
    LoteEnvio.objects.using(bd).filter(evento=None).update(evento=evento)

    config, _ = Configuracion.objects.using(bd).get_or_create(pk=1)
    if config.evento_id is None:
        Configuracion.objects.using(bd).filter(pk=config.pk).update(evento=evento)  # no cambia `actualizado_en`
    # Si ya había más eventos, regía la misma configuración para todos: cada uno parte de una copia
    valores = {c.attname: getattr(config, c.attname) for c in Configuracion._meta.concrete_fields
               if c.attname not in ("id", "evento_id", "actualizado_en")}
    # La fila pk=1 se insertó con el id puesto a mano y la secuencia de PostgreSQL no avanzó: sin esto, la
    # configuración del siguiente evento chocaría con ella
    with schema_editor.connection.cursor() as cursor:
        for sql in schema_editor.connection.ops.sequence_reset_sql(no_style(), [Configuracion]):
            cursor.execute(sql)
    for otro in Evento.objects.using(bd).filter(configuracion_panel=None).exclude(pk=evento.pk):
        Configuracion.objects.using(bd).create(evento=otro, **valores)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0034_eventos_con_dueno'),
    ]

    operations = [
        migrations.RunPython(a_su_evento, migrations.RunPython.noop),
    ]
