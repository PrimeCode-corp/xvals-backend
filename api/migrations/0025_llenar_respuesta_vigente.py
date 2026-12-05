from django.db import migrations


def llenar_vigente(apps, schema_editor):
    """
    Hasta ahora la vigente era la más reciente: cada invitado apunta a su última respuesta (también los eliminados).
    No recalcula nada: los campos del invitado ya reflejan esa respuesta o un cambio manual del panel.
    Las filas existentes ya bastan solas para restaurarlas: el "sí" sin formulario siempre copió edad, alergias,
    mensaje, consentimiento y tutor de la confirmación que reutilizaba.
    Va aparte de 0024 (esquema): vea la nota allí.
    """
    Invitado = apps.get_model('api', 'Invitado')
    RespuestaInvitado = apps.get_model('api', 'RespuestaInvitado')
    for invitado_id in RespuestaInvitado.objects.values_list('invitado_id', flat=True).distinct():
        ultima = RespuestaInvitado.objects.filter(invitado_id=invitado_id).order_by('-creado_en', '-id').first()
        Invitado.objects.filter(pk=invitado_id).update(respuesta_vigente=ultima)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0024_respuesta_vigente'),
    ]

    operations = [
        migrations.RunPython(llenar_vigente, migrations.RunPython.noop),
    ]
