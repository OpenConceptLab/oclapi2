"""
Adds collection_expansions.build_queued_at, when the build an expansion is processing for was known to be queued, so a
seed reuses a processing automatic expansion only if its build is on its way (Expansion.is_reusable_as_automatic).

A nullable column without a default, which PostgreSQL adds in the catalog only. Code from before it never writes it, so
an expansion that code makes reads as one whose build isn't known to be queued.
"""
from django.db import migrations, models

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '300ms'"  # within the migration's own transaction


class Migration(migrations.Migration):

    dependencies = [
        ('collections', '0081_expansion_reserved_codes'),
    ]

    operations = [
        migrations.RunSQL(LOCK_TIMEOUT, reverse_sql=migrations.RunSQL.noop),  # first, applied
        migrations.AddField(
            model_name='expansion',
            name='build_queued_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=LOCK_TIMEOUT),  # first, reversed
    ]
