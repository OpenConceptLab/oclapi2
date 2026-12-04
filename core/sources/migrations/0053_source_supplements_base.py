"""
Adds source_supplements_base: a partial index on the code system a supplement names in `supplements` (its URL without
the |version), over supplement sources only, so a code system's supplements are found by its canonical URL
(core.sources.supplements; OpenConceptLab/ocl_issues#3033 D1).

CREATE INDEX reads the sources table once and blocks writes to it while it builds. The table is small, and only its
supplement rows go into the index (none in production when this was written).

Its lock waits are bounded (LOCK_TIMEOUT): behind a long transaction on a table it alters, it fails within a second and
changes nothing, instead of holding its locks, and every query queued behind them, until that transaction ends. Run
it again once that transaction is over.
"""
from django.db import migrations, models
from django.db.models import F, Func, Value

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '300ms'"  # within the migration's own transaction


class Migration(migrations.Migration):

    dependencies = [
        ('sources', '0052_source_version_algorithm'),
    ]

    operations = [
        migrations.RunSQL(LOCK_TIMEOUT, reverse_sql=migrations.RunSQL.noop),  # first, applied
        migrations.AddIndex(
            model_name='source',
            index=models.Index(
                Func(F('supplements'), Value('|'), Value(1), function='split_part', output_field=models.TextField()),
                condition=models.Q(content_type='supplement'), name='source_supplements_base'),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=LOCK_TIMEOUT),  # first, reversed
    ]
