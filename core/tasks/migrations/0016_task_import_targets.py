import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tasks', '0015_task_file_name'),
    ]

    operations = [
        migrations.AddField(
            model_name='task',
            name='import_targets',
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.TextField(), blank=True, default=list, null=True, size=None),
        ),
    ]
