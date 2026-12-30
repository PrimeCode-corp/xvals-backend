"""
Roles `planner` y `anfitrion`. El rol por defecto pasa a ser el que menos puede, así que antes se guarda el perfil de
quien no lo tenía: hasta ahora se creaba como administrador en su primer uso y no debe perder ese acceso.
"""
from django.conf import settings
from django.db import migrations, models


def perfiles_que_faltan(apps, schema_editor):
    bd = schema_editor.connection.alias
    User = apps.get_model(settings.AUTH_USER_MODEL)
    Perfil = apps.get_model("api", "PerfilSeguridad")
    sin_perfil = User.objects.using(bd).filter(perfil_seguridad=None, is_superuser=False).values_list("pk", flat=True)
    # `ignore_conflicts`: el contenedor anterior sigue atendiendo y puede crear alguno a la vez (también administrador)
    Perfil.objects.using(bd).bulk_create(
        [Perfil(usuario_id=pk, rol="administrador") for pk in sin_perfil], ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0035_datos_por_evento'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(perfiles_que_faltan, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='invitado',
            name='vence',
            field=models.DateTimeField(blank=True, help_text='Vencida → el enlace responde 410. Vacío = la del evento (plazo_service).', null=True),
        ),
        migrations.AlterField(
            model_name='perfilseguridad',
            name='rol',
            field=models.CharField(choices=[('administrador', 'Administrador'), ('planner', 'Planner'), ('anfitrion', 'Anfitrión'), ('cliente', 'Cliente (solo lectura)')], default='anfitrion', max_length=15),
        ),
    ]
