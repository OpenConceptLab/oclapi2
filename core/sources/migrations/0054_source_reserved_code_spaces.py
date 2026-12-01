"""
Adds sources.reserved_code_spaces, the code spaces a code system reserves for its users to define codes in (FHIR's
codesystem-reservedCodeSpace extension; core.sources.reserved_codes; OpenConceptLab/ocl_issues#3093). Nothing writes
it but the FHIR workspace's loader, whose rows are always rolled back.

The column is added with a constant default, which PostgreSQL 11 and later record in the catalog without rewriting the
table; Django then drops the column default, also in the catalog only.
"""
import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sources', '0053_source_supplements_base'),
    ]

    operations = [
        migrations.AddField(
            model_name='source',
            name='reserved_code_spaces',
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.JSONField(), blank=True, default=list, null=True, size=None),
        ),
    ]
