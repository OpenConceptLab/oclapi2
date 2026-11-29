from mock import patch

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE
from core.collections.evaluation import ExpansionEvaluation
from core.collections.models import CollectionReference, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE

CANONICAL = 'http://example.org/cs/acme'


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


class AnswersFirst(ExpansionEvaluation):
    """An evaluation with its own content: one canonical answers with the version given, before the shared resolver"""

    def __init__(self, url, answer, **kwargs):
        super().__init__(**kwargs)
        self.url, self.answer, self.calls = url, answer, []

    def resolve(self, klass, url, namespace=None, version=None):
        self.calls.append((klass.__name__, url, version))
        if url == self.url:
            return self.answer, None
        return super().resolve(klass, url, namespace, version)


class ExpansionEvaluationTest(OCLTestCase):
    def test_rules_follow_the_toggle_unless_the_evaluation_sets_them(self):
        Toggle.objects.filter(name=EXPANSION_FHIR_RULES_TOGGLE).delete()
        self.assertFalse(ExpansionEvaluation().fhir_rules)
        self.assertTrue(ExpansionEvaluation(fhir_rules=True).fhir_rules)

        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertTrue(ExpansionEvaluation().fhir_rules)
        self.assertFalse(ExpansionEvaluation(fhir_rules=False).fhir_rules)

    def test_the_toggle_is_read_only_when_the_rules_are_asked(self):
        with patch.object(Toggle, 'get') as toggle_get:
            evaluation = ExpansionEvaluation()
            toggle_get.assert_not_called()
            toggle_get.return_value = True
            self.assertTrue(evaluation.fhir_rules)
            self.assertTrue(evaluation.fhir_rules)
        toggle_get.assert_called_once_with(EXPANSION_FHIR_RULES_TOGGLE)

    def test_split_version(self):
        split = ExpansionEvaluation.split_version
        self.assertEqual(split('http://a.org/cs|1.0'), ('http://a.org/cs', '1.0'))
        self.assertEqual(split('http://a.org/cs|1.0', '2.0'), ('http://a.org/cs', '2.0'))
        self.assertEqual(split('http://a.org/cs', '2.0'), ('http://a.org/cs', '2.0'))
        self.assertEqual(split('http://a.org/cs|'), ('http://a.org/cs', None))
        # as written: an OCL path, whose version may be in the path, and what the resolver refuses
        self.assertEqual(split('/orgs/O/sources/S/|v1'), ('/orgs/O/sources/S/|v1', None))
        self.assertEqual(split('/orgs/O/sources/S/v1/'), ('/orgs/O/sources/S/v1/', None))
        self.assertEqual(split('http://a.org/cs|1|2'), ('http://a.org/cs|1|2', None))
        self.assertEqual(split(None), (None, None))

    def test_default_resolve_is_the_shared_resolver(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)
        source = OrganizationSourceFactory(canonical_url=CANONICAL)
        v1 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True,
            canonical_url=CANONICAL)

        version, _ = ExpansionEvaluation().resolve(Source, CANONICAL)

        self.assertEqual(version, v1)
        self.assertEqual(version, Source.resolve_reference_expression(CANONICAL)[0])
        self.assertEqual(ExpansionEvaluation().resolve(Source, CANONICAL, version='v1')[0], v1)


class ExpansionEvaluationResolutionTest(OCLTestCase):
    """What references and version parameters name resolves through the evaluation an expansion is given"""

    def setUp(self):
        super().setUp()
        # two stored copies of one canonical: the shared resolver picks the lower id, or none with the registry on
        self.stored = OrganizationSourceFactory(canonical_url=CANONICAL)
        ConceptFactory(parent=self.stored, mnemonic='c1')
        self.other = OrganizationSourceFactory(canonical_url=CANONICAL)
        self.other_concept = ConceptFactory(parent=self.other, mnemonic='c1')
        self.collection = OrganizationCollectionFactory()
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')

    def add_reference(self, **kwargs):
        reference = CollectionReference(collection=self.collection, expression=CANONICAL, **kwargs)
        reference.save()
        return reference

    def rebuild(self, evaluation=None):
        self.expansion.add_references(
            self.collection.references.all(), index=False, is_adding_all=True, force_reevaluate=True,
            evaluation=evaluation)
        return set(self.expansion.concepts.values_list('id', flat=True))

    def test_reference_resolves_through_the_evaluation_before_the_registry(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, True)
        self.add_reference(system=CANONICAL, code='c1')

        self.assertEqual(self.rebuild(), set())  # no registry entry: unresolved
        evaluation = AnswersFirst(CANONICAL, self.other)
        self.assertEqual(self.rebuild(evaluation), {self.other_concept.id})
        self.assertIn(('Source', CANONICAL, None), evaluation.calls)

    def test_evaluation_gets_the_version_apart_from_the_url(self):
        self.add_reference(system=f'{CANONICAL}|v1', code='c1')
        self.add_reference(system=CANONICAL, version='v2', code='c1')
        evaluation = AnswersFirst('none', None)

        self.rebuild(evaluation)

        self.assertIn(('Source', CANONICAL, 'v1'), evaluation.calls)
        self.assertIn(('Source', CANONICAL, 'v2'), evaluation.calls)

    def test_system_version_entries_resolve_through_the_evaluation(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, True)
        self.expansion.parameters = {'system-version': f'{CANONICAL}|HEAD'}
        self.expansion.save()
        self.add_reference(system=CANONICAL, code='c1')
        evaluation = AnswersFirst(CANONICAL, self.other)

        self.assertEqual(self.rebuild(evaluation), {self.other_concept.id})
        self.assertIn(('Source', CANONICAL, 'HEAD'), evaluation.calls)
        self.assertEqual(self.expansion.unresolved_repo_versions, [])

    def test_value_set_references_resolve_through_the_evaluation(self):
        valueset_url = 'http://example.org/vs/acme'
        valueset = OrganizationCollectionFactory(canonical_url=valueset_url)
        valueset_expansion = ExpansionFactory(collection_version=valueset, mnemonic='e1')
        valueset.expansion_uri = valueset_expansion.uri
        valueset.save()
        valueset_expansion.concepts.add(self.other_concept)
        self.add_reference(system=self.other.uri, valueset=[f'{valueset_url}|v9'])
        evaluation = AnswersFirst(valueset_url, valueset)

        self.assertEqual(self.rebuild(evaluation), {self.other_concept.id})
        self.assertIn(('Collection', valueset_url, 'v9'), evaluation.calls)

    def test_references_resolve_as_before_once_the_evaluation_ends(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, True)
        reference = self.add_reference(system=CANONICAL, code='c1')

        self.expansion.add_references(
            [reference], index=False, is_adding_all=True, force_reevaluate=True,
            evaluation=AnswersFirst(CANONICAL, self.other))

        self.assertIsNone(reference.resolve_expression_system_version)
        self.assertEqual(type(reference.evaluation), ExpansionEvaluation)

    def test_an_expansion_without_an_evaluation_leaves_its_references_evaluation_alone(self):
        reference = self.add_reference(system=self.other.uri, code='c1')
        own = reference.evaluation

        with patch.object(CollectionReference, 'set_evaluation') as set_evaluation:
            self.expansion.add_references([reference], index=False, is_adding_all=True, force_reevaluate=True)

        set_evaluation.assert_not_called()
        self.assertIs(reference.evaluation, own)

    def test_seed_children_passes_the_evaluation_on(self):
        evaluation = ExpansionEvaluation()
        with patch.object(Expansion, 'add_references') as add_references:
            self.expansion.seed_children(index=False, evaluation=evaluation)

        self.assertIs(add_references.call_args.kwargs['evaluation'], evaluation)
