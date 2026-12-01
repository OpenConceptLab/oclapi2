"""
Adds collection_expansions.reserved_codes, the codes in reserved code spaces an expansion built under FHIR's rules holds
that no concept defines (core.collections.reserved_members; OpenConceptLab/ocl_issues#3093). Nothing writes it while
EXPANSION_FHIR_RULES_TOGGLE is off, apart from FHIR's own requests, whose expansions are always rolled back.

The column is added with a constant default, which PostgreSQL 11 and later record in the catalog without rewriting the
table; Django then drops the column default, also in the catalog only.
"""
import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('collections', '0079_supplements'),
    ]

    operations = [
        migrations.AddField(
            model_name='expansion',
            name='reserved_codes',
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.JSONField(), blank=True, default=list, null=True, size=None),
        ),
    ]
