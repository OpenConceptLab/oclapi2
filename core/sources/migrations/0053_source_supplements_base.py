"""
Adds source_supplements_base: a partial index on the code system a supplement names in `supplements` (its URL without
the |version), over supplement sources only, so a code system's supplements are found by its canonical URL
(core.sources.supplements; OpenConceptLab/ocl_issues#3033 D1).

CREATE INDEX reads the sources table once and blocks writes to it while it builds. The table is small, and only its
supplement rows go into the index (none in production when this was written).
"""
from django.db import migrations, models
from django.db.models import F, Func, Value


class Migration(migrations.Migration):

    dependencies = [
        ('sources', '0052_source_version_algorithm'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='source',
            index=models.Index(
                Func(F('supplements'), Value('|'), Value(1), function='split_part', output_field=models.TextField()),
                condition=models.Q(content_type='supplement'), name='source_supplements_base'),
        ),
    ]
