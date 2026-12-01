"""
Adds what a ValueSet written through FHIR says beyond its references: collections.include_retired, the value set's own
rule on retired (inactive) concepts, and collection_references.concept_details, a listed code's designations and
extensions. Both columns are nullable with no default, which PostgreSQL adds by updating the catalog only: no existing
row is read or rewritten.
"""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('collections', '0080_expansion_reserved_codes'),
    ]

    operations = [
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
    ]
