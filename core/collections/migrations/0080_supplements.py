"""
Adds collections.declared_supplements, the code system supplements a collection version declares (FHIR's
valueset-supplement extension), and collection_expansions.supplements_used, the supplements an expansion built under
FHIR's rules applied (OpenConceptLab/ocl_issues#3092, #3033 D10). Nothing writes either while
EXPANSION_FHIR_RULES_TOGGLE is off, apart from FHIR's own requests.

Both columns are added with a constant default, which PostgreSQL 11 and later record in the catalog without rewriting
the table; Django then drops the column default, also in the catalog only.

Its lock waits are bounded (LOCK_TIMEOUT): behind a long transaction on a table it alters, it fails within a second and
changes nothing, instead of holding its locks, and every query queued behind them, until that transaction ends. Run
it again once that transaction is over. Its two waits together are below PostgreSQL's deadlock_timeout (1 s), so in a
deadlock this migration gives up, and the other transaction goes on.
"""
import django.contrib.postgres.fields
from django.db import migrations, models

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '300ms'"  # within the migration's own transaction


class Migration(migrations.Migration):

    dependencies = [
        ('collections', '0079_concept_memberships'),
    ]

    operations = [
        migrations.RunSQL(LOCK_TIMEOUT, reverse_sql=migrations.RunSQL.noop),  # first, applied
        migrations.AddField(
            model_name='collection',
            name='declared_supplements',
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.TextField(), blank=True, default=list, null=True, size=None),
        ),
        migrations.AddField(
            model_name='expansion',
            name='supplements_used',
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.JSONField(), blank=True, default=list, null=True, size=None),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=LOCK_TIMEOUT),  # first, reversed
    ]
