"""
Adds collection_expansions.is_automatic, whether the system made it for its version or a request did. A nullable column
without a default, which PostgreSQL adds in the catalog only. Older rows stay null and are told apart as before.
"""
from django.db import migrations, models

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '300ms'"  # within the migration's own transaction


class Migration(migrations.Migration):

    dependencies = [
        ('collections', '0084_expansion_build_record'),
    ]

    operations = [
        migrations.RunSQL(LOCK_TIMEOUT, reverse_sql=migrations.RunSQL.noop),  # first, applied
        migrations.AddField(
            model_name='expansion',
            name='is_automatic',
            field=models.BooleanField(blank=True, null=True),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=LOCK_TIMEOUT),  # first, reversed
    ]
