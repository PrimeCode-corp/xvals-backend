# Primera versión de ConfiguracionPanel (un solo interruptor del DNI). Ya está aplicada en QA:
# no se modifica. La 0016 la convierte a los campos activo/obligatorio.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0014_pases_extra'),
    ]

    operations = [
        migrations.CreateModel(
            name='ConfiguracionPanel',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('solicitar_dni', models.BooleanField(default=True, help_text='Pedir y mostrar el DNI del participante (False = oculto; no se borra)')),
                ('actualizado_en', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': 'Configuración del panel',
                'verbose_name_plural': 'Configuración del panel',
                'db_table': 'configuracion_panel',
            },
        ),
    ]
