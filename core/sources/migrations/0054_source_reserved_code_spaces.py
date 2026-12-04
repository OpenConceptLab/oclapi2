"""
Adds sources.reserved_code_spaces, the code spaces a code system reserves for its users to define codes in (FHIR's
codesystem-reservedCodeSpace extension; core.sources.reserved_codes; OpenConceptLab/ocl_issues#3093). Nothing writes
it but the FHIR workspace's loader, whose rows are always rolled back.

The column is added with a constant default, which PostgreSQL 11 and later record in the catalog without rewriting the
table; Django then drops the column default, also in the catalog only.

Its lock waits are bounded (LOCK_TIMEOUT): behind a long transaction on a table it alters, it fails within a second and
changes nothing, instead of holding its locks, and every query queued behind them, until that transaction ends. Run
it again once that transaction is over.
"""
import django.contrib.postgres.fields
from django.db import migrations, models

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '300ms'"  # within the migration's own transaction


class Migration(migrations.Migration):

    dependencies = [
        ('sources', '0053_source_supplements_base'),
    ]

    operations = [
        migrations.RunSQL(LOCK_TIMEOUT, reverse_sql=migrations.RunSQL.noop),  # first, applied
        migrations.AddField(
            model_name='source',
            name='reserved_code_spaces',
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.JSONField(), blank=True, default=list, null=True, size=None),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=LOCK_TIMEOUT),  # first, reversed
    ]
