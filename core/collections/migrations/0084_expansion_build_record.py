"""
Records the expansions that keep FHIR's rules (versions_apart set) as built under them, since an edit without the rules
clears versions_apart. Apart from 0083, whose lock on the table would otherwise be held while this scans it.
"""
from django.db import migrations


def record_rules_built(apps, schema_editor):  # pylint: disable=unused-argument
    apps.get_model('collections', 'Expansion').objects.filter(versions_apart__isnull=False).update(
        built_under_fhir_rules=True)


class Migration(migrations.Migration):

    dependencies = [
        ('collections', '0083_expansion_build_fields'),
    ]

    operations = [
        migrations.RunPython(record_rules_built, migrations.RunPython.noop),
    ]
