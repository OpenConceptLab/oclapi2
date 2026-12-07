"""
Adds what a ValueSet written through FHIR says beyond its references: collections.include_retired, the value set's own
rule on retired (inactive) concepts, and collection_references.concept_details, a listed code's designations and
extensions. Both columns are nullable with no default, which PostgreSQL adds by updating the catalog only: no existing
row is read or rewritten.

Its lock waits are bounded (LOCK_TIMEOUT), as phase C's storage migrations' are: behind a long transaction on a table it
alters (collection_references, collections), it fails within a second and changes nothing, instead of holding its locks,
and every query queued behind them, until that transaction ends. Run it again once that transaction is over. Its two
waits together are below PostgreSQL's deadlock_timeout (1 s), so in a deadlock this migration gives up, and the other
transaction goes on.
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
            model_name='collection',
            name='include_retired',
            field=models.BooleanField(blank=True, default=None, null=True),
        ),
        migrations.AddField(
            model_name='collectionreference',
            name='concept_details',
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=LOCK_TIMEOUT),  # first, reversed
    ]
