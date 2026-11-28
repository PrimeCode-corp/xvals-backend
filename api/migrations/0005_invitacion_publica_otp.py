"""
Separa `Invitado.nombre_completo` en nombres / ap_paterno / ap_materno y reemplaza `dni`
por `tipo_doc` + `documento` (copiando los datos existentes), y agrega lo de la invitación
pública con OTP: anular/vencer invitaciones, consentimiento del tutor, plantillas WABA de OTP y
confirmación, `CodigoVerificacion` y el historial `RespuestaInvitado`.
"""
import django.db.models.deletion
from django.db import migrations, models


def _separar(texto):
    partes = (texto or "").split()
    if not partes:
        return "", "", ""
    if len(partes) == 1:
        return partes[0], "", ""
    if len(partes) == 2:
        return partes[0], partes[1], ""
    return " ".join(partes[:-2]), partes[-2], partes[-1]


def copiar_datos(apps, schema_editor):
    Invitado = apps.get_model("api", "Invitado")
    for inv in Invitado.objects.all().only("id", "nombre_completo", "dni"):
        nombres, paterno, materno = _separar(inv.nombre_completo)
        Invitado.objects.filter(pk=inv.pk).update(
            nombres=nombres[:60], ap_paterno=paterno[:40], ap_materno=materno[:40],
            tipo_doc="DNI", documento=inv.dni or "",
        )


def revertir_datos(apps, schema_editor):
    Invitado = apps.get_model("api", "Invitado")
    for inv in Invitado.objects.all().only("id", "nombres", "ap_paterno", "ap_materno", "tipo_doc", "documento"):
        completo = " ".join(p for p in (inv.nombres, inv.ap_paterno, inv.ap_materno) if p)
        dni = inv.documento if inv.tipo_doc == "DNI" else ""
        Invitado.objects.filter(pk=inv.pk).update(nombre_completo=completo[:150], dni=dni[:8])


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0004_configuracioncorreo'),
    ]

    operations = [
        migrations.AddField(
            model_name='invitado',
            name='nombres',
            field=models.CharField(default='', max_length=60),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name='invitado',
            name='ap_paterno',
            field=models.CharField(blank=True, max_length=40),
        ),
        migrations.AddField(
            model_name='invitado',
            name='ap_materno',
            field=models.CharField(blank=True, help_text='Si está vacío, el invitado lo completa en la invitación', max_length=40),
        ),
        migrations.AddField(
            model_name='invitado',
            name='tipo_doc',
            field=models.CharField(choices=[('DNI', 'DNI'), ('Carné ext.', 'Carné de extranjería'), ('Pasaporte', 'Pasaporte')], default='DNI', max_length=12),
        ),
        migrations.AddField(
            model_name='invitado',
            name='documento',
            field=models.CharField(blank=True, help_text='Documento del titular (8 dígitos si es DNI)', max_length=15),
        ),
        migrations.RunPython(copiar_datos, revertir_datos),
        migrations.RemoveField(
            model_name='invitado',
            name='nombre_completo',
        ),
        migrations.RemoveField(
            model_name='invitado',
            name='dni',
        ),
        migrations.AddField(
            model_name='configuracionwaba',
            name='plantilla_confirmacion',
            field=models.CharField(blank=True, help_text='Plantilla para confirmar la respuesta al invitado ({{1}} = nombres). Vacío = no se envía por WhatsApp.', max_length=100),
        ),
        migrations.AddField(
            model_name='configuracionwaba',
            name='plantilla_otp',
            field=models.CharField(default='codigo_verificacion', help_text='Plantilla de autenticación aprobada en Meta para enviar el código OTP', max_length=100),
        ),
        migrations.AddField(
            model_name='invitado',
            name='activa',
            field=models.BooleanField(default=True, help_text='False = invitación anulada (el enlace responde 404)'),
        ),
        migrations.AddField(
            model_name='invitado',
            name='tutor_dni',
            field=models.CharField(blank=True, max_length=8),
        ),
        migrations.AddField(
            model_name='invitado',
            name='tutor_nombre',
            field=models.CharField(blank=True, max_length=80),
        ),
        migrations.AddField(
            model_name='invitado',
            name='tutor_parentesco',
            field=models.CharField(blank=True, choices=[('Madre', 'Madre'), ('Padre', 'Padre'), ('Tutor legal', 'Tutor legal')], max_length=12),
        ),
        migrations.AddField(
            model_name='invitado',
            name='vence',
            field=models.DateTimeField(blank=True, help_text='Vencida → el enlace responde 410. Vacío = fin del día del evento.', null=True),
        ),
        migrations.CreateModel(
            name='RespuestaInvitado',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('asistencia', models.CharField(choices=[('si', 'Asistirá'), ('no', 'No asistirá')], max_length=2)),
                ('edad', models.PositiveSmallIntegerField(blank=True, null=True)),
                ('alergias', models.CharField(blank=True, max_length=120)),
                ('mensaje', models.CharField(blank=True, max_length=150)),
                ('consentimiento', models.CharField(blank=True, help_text='"on" (titular) o "tutor"', max_length=5)),
                ('tutor_parentesco', models.CharField(blank=True, choices=[('Madre', 'Madre'), ('Padre', 'Padre'), ('Tutor legal', 'Tutor legal')], max_length=12)),
                ('tutor_nombre', models.CharField(blank=True, max_length=80)),
                ('tutor_dni', models.CharField(blank=True, max_length=8)),
                ('verificado_por', models.CharField(choices=[('whatsapp', 'WhatsApp'), ('correo', 'Correo')], max_length=10)),
                ('ip', models.GenericIPAddressField(blank=True, null=True)),
                ('user_agent', models.CharField(blank=True, max_length=500)),
                ('creado_en', models.DateTimeField(auto_now_add=True)),
                ('invitado', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='respuestas', to='api.invitado')),
            ],
            options={
                'db_table': 'respuesta_invitado',
                'ordering': ['-creado_en'],
            },
        ),
        migrations.CreateModel(
            name='CodigoVerificacion',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('canal', models.CharField(choices=[('whatsapp', 'WhatsApp'), ('correo', 'Correo')], max_length=10)),
                ('hash', models.CharField(help_text='HMAC del código; el código nunca se guarda en claro', max_length=128)),
                ('intentos', models.PositiveSmallIntegerField(default=0)),
                ('creado', models.DateTimeField(auto_now_add=True)),
                ('expira', models.DateTimeField()),
                ('usado', models.BooleanField(default=False, help_text='Usado o reemplazado por uno nuevo')),
                ('invitado', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='codigos_verificacion', to='api.invitado')),
            ],
            options={
                'db_table': 'codigo_verificacion',
                'ordering': ['-creado'],
                'indexes': [models.Index(fields=['invitado', 'canal', '-creado'], name='codigo_veri_invitad_4d9054_idx')],
            },
        ),
        ]
