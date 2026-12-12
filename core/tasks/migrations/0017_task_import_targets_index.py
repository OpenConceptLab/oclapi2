import django.contrib.postgres.indexes
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('tasks', '0016_task_import_targets'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='task',
            index=django.contrib.postgres.indexes.GinIndex(
                condition=models.Q(('import_targets__isnull', False)), fields=['import_targets'],
                name='celery_tasks_imp_targets_idx'),
        ),
    ]
