"""
Adds collection_expansions_concept_memberships, which records the source version that selected each concept member of
an expansion built under FHIR's rules (core.collections.member_versions), and collection_expansions.versions_apart,
which says an expansion has them. Only a build that follows FHIR's rules writes either, so nothing writes them while
EXPANSION_FHIR_RULES_TOGGLE is off.

The table is new and empty, so creating it and its indexes reads no existing rows. Its foreign keys are added with
ON DELETE CASCADE, so the database removes a row with its expansion, concept or source version, and a delete through
Django never reads this table. Adding a foreign key takes a brief SHARE ROW EXCLUSIVE lock on the table it references
(collection_expansions, concepts, sources), which writes wait for and reads don't, and checks only the new, empty table.

The new column on collection_expansions is nullable with no default, which PostgreSQL adds by updating the catalog only.
It takes an ACCESS EXCLUSIVE lock, which reads wait for too, so collection_expansions comes last: that lock isn't held
while the migration waits for concepts or sources. It's the first it takes there (LOCK_EXPANSIONS), because a weaker one
made stronger later is a deadlock with any transaction that has read the table and then writes to it.

Its lock waits are bounded (LOCK_TIMEOUT): behind a long transaction on a table it alters or references, it fails within
a second and changes nothing, instead of holding its locks, and every query queued behind them, until that transaction
ends. Run it again once that transaction is over. Its three waits together are below PostgreSQL's deadlock_timeout
(1 s), so in a deadlock this migration gives up, and the other transaction goes on.
"""
from django.db import migrations, models

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '300ms'"  # within the migration's own transaction
LOCK_EXPANSIONS = 'LOCK TABLE collection_expansions IN ACCESS EXCLUSIVE MODE'
TABLE = 'collection_expansions_concept_memberships'
FOREIGN_KEYS = (
    ('concept_id', 'concepts'),
    ('source_version_id', 'sources'),
    ('expansion_id', 'collection_expansions'),
)


def constraint_name(column):
    return f'{TABLE}_{column}_fk'


ADD_FOREIGN_KEYS = [
    f'ALTER TABLE {TABLE} ADD CONSTRAINT {constraint_name(column)} FOREIGN KEY ({column}) '
    f'REFERENCES {referenced} (id) ON DELETE CASCADE;'
    for column, referenced in FOREIGN_KEYS
]
DROP_FOREIGN_KEYS = [
    f'ALTER TABLE {TABLE} DROP CONSTRAINT IF EXISTS {constraint_name(column)};' for column, _ in FOREIGN_KEYS
]


class Migration(migrations.Migration):

    dependencies = [
        ('collections', '0078_expansion_build_failed_at'),
        ('concepts', '0096_concepts_parent_numeric_mnemonic_idx'),
        ('sources', '0052_source_version_algorithm'),
    ]

    operations = [
        migrations.RunSQL(LOCK_TIMEOUT, reverse_sql=migrations.RunSQL.noop),  # first, applied
        migrations.CreateModel(
            name='ConceptMembership',
            fields=[
                ('id', models.BigAutoField(primary_key=True, serialize=False)),
                ('concept', models.ForeignKey(
                    db_constraint=False, on_delete=models.deletion.DO_NOTHING, related_name='expansion_memberships',
                    to='concepts.concept')),
                ('expansion', models.ForeignKey(
                    db_constraint=False, db_index=False, on_delete=models.deletion.DO_NOTHING,
                    related_name='concept_memberships', to='collections.expansion')),
                ('source_version', models.ForeignKey(
                    db_constraint=False, on_delete=models.deletion.DO_NOTHING, related_name='+',
                    to='sources.source')),
            ],
            options={
                'db_table': TABLE,
            },
        ),
        migrations.AddConstraint(
            model_name='conceptmembership',
            constraint=models.UniqueConstraint(
                fields=('expansion', 'concept', 'source_version'), name='expansion_concept_membership_unique'),
        ),
        migrations.RunSQL([*ADD_FOREIGN_KEYS[:-1], LOCK_EXPANSIONS, ADD_FOREIGN_KEYS[-1]], DROP_FOREIGN_KEYS),
        migrations.AddField(
            model_name='expansion',
            name='versions_apart',
            field=models.BooleanField(blank=True, null=True),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=LOCK_TIMEOUT),  # first, reversed
    ]
