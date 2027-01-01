import secrets

from django.db import migrations, models

ALFABETO = "23456789BCDFGHJKMNPQRSTVWXYZ"  # `ALFABETO_REFERENCIA` al escribir esta migración


def rellenar(apps, schema_editor):
    """
    Una referencia para cada quinceaños y cada invitado que no tiene, también los eliminados. La del quinceaños no se repite
    entre todos; la del invitado, dentro de su quinceaños.
    """
    # (modelo, dentro de qué es única): el evento, dentro de nada
    for modelo, ambito in (("Evento", models.Value(None, output_field=models.IntegerField())), ("Invitado", models.F("evento_id"))):
        filas = apps.get_model("api", modelo)._base_manager.using(schema_editor.connection.alias).annotate(ambito=ambito)
        usadas = set(filas.exclude(referencia=None).values_list("ambito", "referencia"))
        for pk, dentro_de in list(filas.filter(referencia=None).order_by("pk").values_list("pk", "ambito")):
            while (clave := (dentro_de, "".join(secrets.choice(ALFABETO) for _ in range(4)))) in usadas:
                pass
            usadas.add(clave)
            filas.filter(pk=pk).update(referencia=clave[1])


class Migration(migrations.Migration):
    """Las columnas admiten null: el código anterior sigue creando filas mientras se despliega el nuevo."""

    dependencies = [
        ("api", "0046_invitado_anonimizado"),
    ]

    operations = [
        migrations.AddField(
            model_name="evento",
            name="referencia",
            field=models.CharField(blank=True, editable=False, max_length=4, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="invitado",
            name="referencia",
            field=models.CharField(blank=True, editable=False, max_length=4, null=True),
        ),
        migrations.RunPython(rellenar, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="invitado",
            constraint=models.UniqueConstraint(fields=("evento", "referencia"), name="invitado_referencia_unica_por_evento"),
        ),
    ]
