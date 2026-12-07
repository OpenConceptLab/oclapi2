"""
A collection's own rule on retired concepts (Collection.include_retired, FHIR's compose.inactive): False leaves them out
wherever the collection is evaluated, under either rule set, as an import too, and apart from an expansion's
activeOnly, which keeps the value it was given. The code system is the IG's version case (core.collections.tests
.tests_version_rules): code3, only in 1.2.0, is retired.
"""
import importlib

from django.db.migrations import RunSQL
from django.test import SimpleTestCase

from core.collections.models import Collection, CollectionReference
from core.collections.tests.factories import OrganizationCollectionFactory
from core.collections.tests.tests_imports import ImportsTestMixin, VALUE_SET, off, on
from core.collections.tests.tests_member_versions import MemberVersionsTestMixin, ON, VALUE_SET as MEMBER_VALUE_SET
from core.collections.tests.tests_version_rules import CODE_SYSTEM
from core.common.tests import OCLTestCase
from core.concepts.models import Concept


class IncludeRetiredTest(ImportsTestMixin, OCLTestCase):
    def setUp(self):
        super().setUp()
        Concept.objects.filter(mnemonic='code3').update(retired=True)

    def leave_retired_out(self, collection, value=False):
        collection.include_retired = value
        collection.save()

    def test_its_own_expansion_leaves_retired_concepts_out_under_either_rules(self):
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(on()), {'code1', 'code2', 'code3'})

        self.leave_retired_out(self.collection)
        for evaluation in (on(), off()):
            self.assertEqual(self.expand(evaluation), {'code1', 'code2'})

    def test_true_and_none_keep_ocl_s_default(self):
        self.reference(system=CODE_SYSTEM)
        for value in (True, None):
            self.leave_retired_out(self.collection, value)
            self.assertEqual(self.expand(on(), activeOnly=False), {'code1', 'code2', 'code3'})
            self.assertEqual(self.expand(on(), activeOnly=True), {'code1', 'code2'})

    def test_activeOnly_keeps_the_value_it_was_given(self):
        self.reference(system=CODE_SYSTEM)
        self.leave_retired_out(self.collection)

        self.assertEqual(self.expand(on(), activeOnly=False), {'code1', 'code2'})
        self.assertIs(self.expansion.parameters['activeOnly'], False)

    def test_an_import_evaluated_again_keeps_its_own_rule(self):
        """The import's rule, not the importer's: a version parameter has the import evaluated again"""
        imported = self.imported(include_retired=False)
        self.import_reference()

        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2'})
        self.leave_retired_out(imported, None)
        self.assertEqual(
            self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})

    def test_an_importer_s_rule_reaches_what_it_imports(self):
        """Its rule is applied to all it includes, what an import gives it included"""
        self.value_set(VALUE_SET, [{'system': CODE_SYSTEM}], ['code1', 'code2', 'code3'])
        self.import_reference()
        self.leave_retired_out(self.collection)

        for evaluation in (on(), off()):
            self.assertEqual(self.build(evaluation), {'code1', 'code2'})

    def test_a_new_version_takes_head_s_rule_and_its_references_details(self):
        """A version made as the API makes one, which doesn't say: it takes HEAD's (Collection.update_version_data)"""
        details = {'designation': [{'language': 'fr', 'value': 'Code un'}]}
        CollectionReference(
            collection=self.collection, expression=CODE_SYSTEM, system=CODE_SYSTEM, code='code1',
            concept_details=details).save()
        self.leave_retired_out(self.collection)

        version = OrganizationCollectionFactory.build(
            mnemonic=self.collection.mnemonic, organization=self.collection.organization, version='v1')
        self.assertIsNone(version.include_retired)
        Collection.persist_new_version(version, self.collection.created_by, sync=True)

        version = Collection.objects.get(mnemonic=self.collection.mnemonic, version='v1')
        self.assertIs(version.include_retired, False)
        self.assertEqual(version.references.get().concept_details, details)


class ImportedRuleAtAnotherVersionTest(MemberVersionsTestMixin, OCLTestCase):
    def test_an_import_s_rule_reaches_a_code_it_holds_at_another_version(self):
        """Its code2, listed from 1.0.0 where it's active, holds the outer 2.0.0 code2 (tests_member_versions); retired
        there, the import's own rule leaves it out, as the import's evaluation at 2.0.0 would"""
        Concept.objects.filter(id=self.code2_v2.id).update(retired=True)
        imported = self.value_set({'version': '1.0.0', 'code': 'code2'})
        self.reference(version='2.0.0', valueset=[MEMBER_VALUE_SET])
        self.assertEqual(self.members(ON), {('code2', '2.0.0')})

        Collection.objects.filter(id=imported.id).update(include_retired=False)
        self.assertEqual(self.members(ON), set())


class ComposeDetailsMigrationTest(SimpleTestCase):
    def test_it_bounds_its_lock_waits_first_both_ways(self):
        """Reversed, a migration's operations run last first: the reverse's own timeout is its last operation"""
        lock = "SET LOCAL lock_timeout = '300ms'"
        operations = importlib.import_module(
            'core.collections.migrations.0082_value_set_compose_details').Migration.operations
        self.assertEqual((operations[0].sql, operations[0].reverse_sql), (lock, RunSQL.noop))
        self.assertEqual((operations[-1].sql, operations[-1].reverse_sql), (RunSQL.noop, lock))
