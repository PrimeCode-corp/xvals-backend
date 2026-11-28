"""
Separa el consentimiento y los datos del tutor de `Invitado` en la tabla 1 a 1 `tutor`
(copiando los datos existentes) y crea `cliente_api` (AUTH TOKEN + SECRET TOKEN).
"""

import django.db.models.deletion
from django.db import migrations, models


def copiar_a_tutor(apps, schema_editor):
    Invitado = apps.get_model("api", "Invitado")
    Tutor = apps.get_model("api", "Tutor")
    campos = ("id", "consentimiento", "consentimiento_en", "tutor_dni", "tutor_nombre", "tutor_parentesco")
    for inv in Invitado.objects.all().only(*campos):
        if inv.consentimiento or inv.consentimiento_en or inv.tutor_dni or inv.tutor_nombre or inv.tutor_parentesco:
            Tutor.objects.create(
                invitado_id=inv.id, consentimiento=inv.consentimiento, consentimiento_en=inv.consentimiento_en,
                dni=inv.tutor_dni, nombre=inv.tutor_nombre, parentesco=inv.tutor_parentesco,
            )


def copiar_a_invitado(apps, schema_editor):
    Invitado = apps.get_model("api", "Invitado")
    Tutor = apps.get_model("api", "Tutor")
    for t in Tutor.objects.all():
        Invitado.objects.filter(pk=t.invitado_id).update(
            consentimiento=t.consentimiento, consentimiento_en=t.consentimiento_en,
            tutor_dni=t.dni, tutor_nombre=t.nombre, tutor_parentesco=t.parentesco,
        )


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0006_sesion_panel'),
    ]

    operations = [
        migrations.CreateModel(
            name='ClienteApi',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('nombre', models.CharField(max_length=80, unique=True)),
                ('auth_token', models.CharField(max_length=64, unique=True)),
                ('secret_hash', models.CharField(max_length=64)),
                ('activo', models.BooleanField(default=True)),
                ('creado', models.DateTimeField(auto_now_add=True)),
                ('ultimo_uso', models.DateTimeField(blank=True, null=True)),
            ],
            options={
                'verbose_name': 'Cliente de la API',
                'verbose_name_plural': 'Clientes de la API',
                'db_table': 'cliente_api',
                'ordering': ['nombre'],
            },
        ),
        migrations.CreateModel(
            name='Tutor',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('consentimiento', models.BooleanField(default=False)),
                ('consentimiento_en', models.DateTimeField(blank=True, null=True)),
                ('dni', models.CharField(blank=True, max_length=8)),
                ('nombre', models.CharField(blank=True, max_length=80)),
                ('parentesco', models.CharField(blank=True, choices=[('Madre', 'Madre'), ('Padre', 'Padre'), ('Tutor legal', 'Tutor legal')], max_length=12)),
                ('invitado', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='tutor', to='api.invitado')),
            ],
            options={
                'verbose_name': 'Tutor / consentimiento',
                'verbose_name_plural': 'Tutores / consentimientos',
                'db_table': 'tutor',
            },
        ),
        migrations.RunPython(copiar_a_tutor, copiar_a_invitado),
        migrations.RemoveField(
            model_name='invitado',
            name='consentimiento',
        ),
        migrations.RemoveField(
            model_name='invitado',
            name='consentimiento_en',
        ),
        migrations.RemoveField(
            model_name='invitado',
            name='tutor_dni',
        ),
        migrations.RemoveField(
            model_name='invitado',
            name='tutor_nombre',
        ),
        migrations.RemoveField(
            model_name='invitado',
            name='tutor_parentesco',
        ),
    ]
