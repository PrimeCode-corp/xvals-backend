import uuid

from django.db import migrations, models
from django.db.models.functions import UUID4


class Migration(migrations.Migration):
    """
    UUID público y formato del enlace de cada quinceaños. La base pone los dos valores (`db_default`): un UUID distinto en
    cada evento que ya existe, con el formato `token` de los enlaces ya enviados, y también en lo que inserte el código
    anterior durante el despliegue.
    """

    dependencies = [
        ('api', '0036_roles_planner_anfitrion'),
    ]

    operations = [
        migrations.AddField(
            model_name='evento',
            name='formato_enlace',
            field=models.CharField(choices=[('token', '/i/<token>'), ('uuid', '/<uuid_publico>/i/<token>')], db_default='token', default='token', max_length=8),
        ),
        migrations.AddField(
            model_name='evento',
            name='uuid_publico',
            field=models.UUIDField(db_default=UUID4(), default=uuid.uuid4, editable=False, unique=True),
        ),
    ]
