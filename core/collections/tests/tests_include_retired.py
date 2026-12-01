"""
A collection's own rule on retired concepts (Collection.include_retired, FHIR's compose.inactive): False leaves them out
wherever the collection is evaluated, under either rule set, as an import too, and apart from an expansion's
activeOnly, which keeps the value it was given. The code system is the IG's version case (core.collections.tests
.tests_version_rules): code3, only in 1.2.0, is retired.
"""
from core.collections.models import Collection, CollectionReference
from core.collections.tests.tests_imports import ImportsTestMixin, VALUE_SET, off, on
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
        details = {'designation': [{'language': 'fr', 'value': 'Code un'}]}
        CollectionReference(
            collection=self.collection, expression=CODE_SYSTEM, system=CODE_SYSTEM, code='code1',
            concept_details=details).save()
        self.leave_retired_out(self.collection)

        version = Collection.objects.get(id=self.collection.id)
        version.id, version.version, version.expansion_uri = None, 'v1', None
        Collection.persist_new_version(version, self.collection.created_by, sync=True)

        version = Collection.objects.get(mnemonic=self.collection.mnemonic, version='v1')
        self.assertIs(version.include_retired, False)
        self.assertEqual(version.references.get().concept_details, details)
