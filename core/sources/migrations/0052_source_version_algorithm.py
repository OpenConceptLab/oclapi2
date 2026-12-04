"""
Adds sources.version_algorithm: how a code system orders its versions (FHIR's versionAlgorithm), where it declares it.
The column is nullable with no default, which PostgreSQL adds by updating the catalog only.

Its lock wait is bounded (LOCK_TIMEOUT): the column takes an ACCESS EXCLUSIVE lock on sources, which every read of the
table waits for. Behind a long transaction that has read or written sources, it fails within a second and changes
nothing, instead of holding up every query queued behind it until that transaction ends. Run it again once that
transaction is over.
"""
from django.db import migrations, models

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '300ms'"  # within the migration's own transaction


class Migration(migrations.Migration):

    dependencies = [
        ('sources', '0051_last_child_removal_at'),
    ]

    operations = [
        migrations.RunSQL(LOCK_TIMEOUT, reverse_sql=migrations.RunSQL.noop),  # first, applied
        migrations.AddField(
            model_name='source',
            name='version_algorithm',
            field=models.TextField(blank=True, null=True),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=LOCK_TIMEOUT),  # first, reversed
    ]
