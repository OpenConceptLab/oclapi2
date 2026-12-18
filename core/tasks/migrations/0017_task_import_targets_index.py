"""
Finds the imports that claim a source (Task.get_import_claims). Built concurrently, and only if missing, so a build by
hand before deploying is kept; an interrupted build (INVALID) stops the migration.
"""
import django.contrib.postgres.indexes
from django.db import migrations, models

TABLE = 'celery_tasks'
NEW_INDEX = 'celery_tasks_imp_targets_idx'
CREATE_NEW_INDEX = (
    f'create index concurrently if not exists {NEW_INDEX} on {TABLE} using gin (import_targets) '
    'where import_targets is not null;'
)


def add_index(apps, schema_editor):  # pylint: disable=unused-argument
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(CREATE_NEW_INDEX)
        cursor.execute('select indisvalid from pg_index where indexrelid = %s::regclass', [NEW_INDEX])
        if not cursor.fetchone()[0]:
            raise RuntimeError(
                f'{NEW_INDEX} is INVALID (an interrupted build). Run `drop index concurrently {NEW_INDEX};`, '
                f'then migrate again. {CREATE_NEW_INDEX}')


def drop_index(apps, schema_editor):  # pylint: disable=unused-argument
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f'drop index concurrently if exists {NEW_INDEX};')


class Migration(migrations.Migration):
    atomic = False  # CREATE/DROP INDEX CONCURRENTLY can't run in a transaction

    dependencies = [
        ('tasks', '0016_task_import_targets'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddIndex(
                    model_name='task',
                    index=django.contrib.postgres.indexes.GinIndex(
                        condition=models.Q(('import_targets__isnull', False)), fields=['import_targets'],
                        name=NEW_INDEX),
                ),
            ],
            database_operations=[migrations.RunPython(add_index, drop_index)],
        ),
    ]
