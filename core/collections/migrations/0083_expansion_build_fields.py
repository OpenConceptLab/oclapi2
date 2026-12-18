"""
Adds collection_expansions.built_under_fhir_rules and evaluated_again, what a build records for health
(MemberVersions.finish). Two nullable columns without a default, which PostgreSQL adds in the catalog only. 0084 fills
built_under_fhir_rules for expansions built before, apart, so this lock isn't held while it scans the table.
"""
from django.db import migrations, models

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '300ms'"  # within the migration's own transaction


class Migration(migrations.Migration):

    dependencies = [
        ('collections', '0082_expansion_build_queued_at'),
    ]

    operations = [
        migrations.RunSQL(LOCK_TIMEOUT, reverse_sql=migrations.RunSQL.noop),  # first, applied
        migrations.AddField(
            model_name='expansion',
            name='built_under_fhir_rules',
            field=models.BooleanField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='expansion',
            name='evaluated_again',
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=LOCK_TIMEOUT),  # first, reversed
    ]
