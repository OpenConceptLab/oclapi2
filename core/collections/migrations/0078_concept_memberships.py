"""
Adds collection_expansions_concept_memberships, which records the source version that selected each concept member of
an expansion built under FHIR's rules (core.collections.member_versions), and collection_expansions.versions_apart,
which says an expansion has them. Only a build that follows FHIR's rules writes either, so nothing writes them while
EXPANSION_FHIR_RULES_TOGGLE is off.

The table is new and empty, so creating it and its indexes reads no existing rows. Its foreign keys are added with
ON DELETE CASCADE, so the database removes a row with its expansion, concept or source version, and a delete through
Django never reads this table. Adding a foreign key takes a brief SHARE ROW EXCLUSIVE lock on the table it references
(collection_expansions, concepts, sources) and checks only the new, empty table. The new column on
collection_expansions is nullable with no default, which PostgreSQL adds by updating the catalog only.
"""
from django.db import migrations, models

TABLE = 'collection_expansions_concept_memberships'
FOREIGN_KEYS = (
    ('expansion_id', 'collection_expansions'),
    ('concept_id', 'concepts'),
    ('source_version_id', 'sources'),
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
        ('collections', '0077_last_child_removal_at'),
        ('concepts', '0096_concepts_parent_numeric_mnemonic_idx'),
        ('sources', '0052_source_version_algorithm'),
    ]

    operations = [
        migrations.AddField(
            model_name='expansion',
            name='versions_apart',
            field=models.BooleanField(blank=True, null=True),
        ),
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
        migrations.RunSQL(ADD_FOREIGN_KEYS, DROP_FOREIGN_KEYS),
    ]
