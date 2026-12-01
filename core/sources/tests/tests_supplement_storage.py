"""
Where OCL stores code system supplements and reserved code spaces (OpenConceptLab/ocl_issues#3092, #3093): the four
migrations reverse and apply again, and the index finds a supplement by the code system it names.
"""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from core.common.tests import OCLTestCase

BEFORE = [('sources', '0052_source_version_algorithm'), ('collections', '0078_concept_memberships')]
COLUMNS = {('sources', 'reserved_code_spaces'), ('collections', 'declared_supplements'),
           ('collection_expansions', 'supplements_used'), ('collection_expansions', 'reserved_codes')}
INDEX = 'source_supplements_base'


class SupplementStorageMigrationsTest(OCLTestCase):
    @staticmethod
    def columns():
        with connection.cursor() as cursor:
            cursor.execute(
                'select table_name, column_name from information_schema.columns where table_name = any(%s) and '
                'column_name = any(%s)',
                [sorted({table for table, _ in COLUMNS}), sorted({column for _, column in COLUMNS})])
            return set(cursor.fetchall())

    @staticmethod
    def index():
        with connection.cursor() as cursor:
            cursor.execute('select indexdef from pg_indexes where indexname = %s', [INDEX])
            row = cursor.fetchone()
        return row[0] if row else None

    @staticmethod
    def migrate(targets):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(targets)

    def test_the_migrations_reverse_and_apply_again(self):
        leaves = [node for node in MigrationExecutor(connection).loader.graph.leaf_nodes()
                  if node[0] in ('sources', 'collections')]
        self.assertEqual(self.columns(), COLUMNS)
        with connection.cursor() as cursor:  # the fixtures' deferred checks, run now: a table with pending ones
            cursor.execute('set constraints all immediate')  # can't be altered
            cursor.execute('set constraints all deferred')

        self.migrate(BEFORE)
        self.assertEqual(self.columns(), set())
        self.assertIsNone(self.index())

        self.migrate(leaves)
        self.assertEqual(self.columns(), COLUMNS)
        self.assertIn("split_part((supplements)::text, '|'::text, 1)", self.index())
        self.assertIn("WHERE (content_type = 'supplement'::text)", self.index())

    def test_a_supplements_base_is_found_by_the_index(self):
        with connection.cursor() as cursor:
            cursor.execute('set local enable_seqscan = off')
            cursor.execute(
                "explain select id from sources where split_part(supplements, '|', 1) = %s and "
                "content_type = 'supplement'", ['http://example.org/cs/base'])
            plan = '\n'.join(row[0] for row in cursor.fetchall())
        self.assertIn(INDEX, plan)
