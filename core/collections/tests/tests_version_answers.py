"""
Tests for what OCL answers about a reference outside a build: whether its filter can be applied, what adding or
converting it would bring in, and the versions it resolves to. Under FHIR's rules these ask the version parameters of
the collection's default expansion, as its build does (core.collections.version_rules), not the version the reference
names. Without the rules they answer as they always have. The code system is tests_version_rules': 1.0.0 has code1 and
code2, 1.2.0 adds code3.
"""
from mock import patch

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE, VERSION_EXPANSION_LOCK
from core.collections.health import ExpansionHealth
from core.collections.models import Collection, CollectionReference, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.collections.tests.tests_version_rules import CODE_SYSTEM, VALUE_SET, VersionRulesTestMixin, set_toggle
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW
from core.common.tests import OCLAPITestCase
from core.concepts.tests.factories import ConceptFactory
from core.mappings.tests.factories import MappingFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.users.tests.factories import UserProfileFactory

FORCED = {'force-system-version': f'{CODE_SYSTEM}|1.0.0'}


class VersionAnswersTestCase(VersionRulesTestMixin, OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()  # an editor, through their organization
        self.token = f'Token {self.user.get_token()}'
        self.collection.organization.members.add(self.user)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)

    def give(self, **parameters):
        """Gives the collection's default expansion version parameters, as a user creates it with them"""
        self.expansion.parameters = {**self.expansion.parameters, **parameters}
        self.expansion.save()

    def request(self, method, path, data=None):
        response = getattr(self.client, method)(
            f'{self.collection.uri}{path}', data, HTTP_AUTHORIZATION=self.token, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def head(self):
        return Collection.objects.get(id=self.collection.id)

    def add(self, **data):
        """The reference added through the API"""
        result = self.request('put', 'references/', {'data': data})[0]
        self.assertTrue(result['added'], result)
        return self.head().references.order_by('-id').first()

    def add_unresolved(self, **data):
        """As add, whether or not it resolves to anything"""
        self.request('put', 'references/', {'data': data})
        return self.head().references.order_by('-id').first()

    def members(self):
        return set(self.head().expansion.concepts.values_list('mnemonic', flat=True))


class FilterPreflightTest(VersionAnswersTestCase):
    """PUT .../references/ refuses a filter that can't be applied, before anything is queued"""
    def setUp(self):
        super().setUp()
        Source.objects.filter(id=self.v100.id).update(properties=[{'code': 'units', 'type': 'string'}])
        Source.objects.filter(id=self.v120.id).update(properties=[{'code': 'colour', 'type': 'string'}])
        for code, concept in self.concepts.items():
            version = concept.get_latest_version()
            version.extras = {'units': 'mg', 'colour': 'red'} if code == 'code1' else {}
            version.save()

    def put(self, version, prop, value):
        return self.client.put(f'{self.collection.uri}references/', {'data': {
            'system': CODE_SYSTEM, 'version': version, 'filter': [{'property': prop, 'op': '=', 'value': value}]}},
            HTTP_AUTHORIZATION=self.token, format='json')

    def test_a_property_only_the_forced_release_declares_is_applied(self):
        self.give(**FORCED)
        response = self.put('1.2.0', 'units', 'mg')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data[0]['added'], response.data)
        self.assertEqual(self.members(), {'code1'})

    def test_a_property_the_forced_release_doesn_t_declare_is_refused(self):
        self.give(**FORCED)
        response = self.put('1.2.0', 'colour', 'red')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.head().references.count(), 0)

    def test_without_the_rules_force_isn_t_asked(self):
        """Neither property is one OCL's own filters know, so both are refused, forced or not"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.give(**FORCED)
        for prop, value in (('units', 'mg'), ('colour', 'red')):
            self.assertEqual(self.put('1.2.0', prop, value).status_code, 400)


class ReferencePreviewTest(VersionAnswersTestCase):
    """POST .../references/preview/: what adding a reference would bring in"""
    def preview(self, **data):
        [item] = self.request('post', 'references/preview/', {'data': data})
        self.assertEqual(item['concepts_count'], len(item['concepts']))
        return {concept['id'] for concept in item['concepts']}

    def assertPreviewed(self, expected, **data):
        self.assertEqual(self.preview(**data), expected)
        self.add(**data)
        self.assertEqual(self.members(), expected)

    def test_a_reference_the_parameters_move(self):
        for parameters, version in (
                (FORCED, '1.2.0'), (FORCED, None), ({'system-version': f'{CODE_SYSTEM}|1.0.x'}, None),
                ({'check-system-version': f'{CODE_SYSTEM}|1.0.0'}, None)):
            with self.subTest(parameters=parameters, version=version):
                self.head().references.all().delete()
                self.expansion.concepts.clear()
                self.expansion.evaluated_source_versions.clear()
                self.expansion.explicit_source_versions.clear()
                self.expansion.parameters = {}
                self.give(**parameters)
                named = {'version': version} if version else {}
                self.assertPreviewed({'code1', 'code2'}, system=CODE_SYSTEM, **named)

    def test_a_parameter_naming_no_version(self):
        self.give(**{'force-system-version': f'{CODE_SYSTEM}|9.9.9'})
        self.assertPreviewed(set(), system=CODE_SYSTEM)

    def test_a_parameter_naming_no_version_never_widens_to_the_value_set(self):
        value_set = OrganizationCollectionFactory(
            organization=self.source.organization, canonical_url=VALUE_SET, version='1.0.0', released=True)
        expansion = ExpansionFactory(collection_version=value_set, mnemonic='e1')
        expansion.concepts.add(self.concepts['code1'].get_latest_version())
        value_set.expansion_uri = expansion.uri
        value_set.save()
        self.assertEqual(self.preview(system=CODE_SYSTEM, valueset=[VALUE_SET]), {'code1'})
        self.give(**{'force-system-version': f'{CODE_SYSTEM}|9.9.9'})  # no such version
        self.assertPreviewed(set(), system=CODE_SYSTEM, valueset=[VALUE_SET])

    def test_a_forced_version_the_user_can_t_view_never_widens_to_the_value_set(self):
        value_set = OrganizationCollectionFactory(canonical_url=VALUE_SET, version='1.0.0', released=True)
        expansion = ExpansionFactory(collection_version=value_set, mnemonic='e1')
        expansion.concepts.add(ConceptFactory(mnemonic='other'))
        value_set.expansion_uri = expansion.uri
        value_set.save()
        private = OrganizationSourceFactory(
            canonical_url='http://example.org/CodeSystem/private', version='1.0.0', released=True)
        self.give(**{'force-system-version': f'{private.canonical_url}|1.0.0'})
        for access in (ACCESS_TYPE_VIEW, ACCESS_TYPE_NONE):
            Source.objects.filter(id=private.id).update(public_access=access)
            with self.subTest(access=access):
                self.assertEqual(self.preview(system=private.canonical_url, valueset=[VALUE_SET]), set())

    def test_another_expansion_is_built_with_its_own_parameters(self):
        """The default expansion's decide what's answered outside a build only"""
        self.give(**{'force-system-version': f'{CODE_SYSTEM}|9.9.9'})
        self.add(system=CODE_SYSTEM)
        self.assertEqual(self.members(), set())
        other = ExpansionFactory(collection_version=self.collection, mnemonic='e2', parameters={
            'system-version': f'{CODE_SYSTEM}|1.0.0'})
        other.seed_children(index=False, force_reevaluate=True)
        self.assertEqual(set(other.concepts.values_list('mnemonic', flat=True)), {'code1', 'code2'})

    def test_another_expansion_reads_a_mapping_by_its_own_parameters(self):
        """A mapping reference naming a release of a private source its collection's owner can't view, and a public
        value set holding a mapping of another source: it selects nothing, under either parameters, never the value
        set's mappings alone"""
        private = OrganizationSourceFactory(canonical_url='http://example.org/CodeSystem/private')
        release = OrganizationSourceFactory(
            canonical_url=private.canonical_url, mnemonic=private.mnemonic, organization=private.organization,
            version='1.0.0', released=True, public_access=ACCESS_TYPE_NONE)
        value_set = OrganizationCollectionFactory(canonical_url=VALUE_SET, version='1.0.0', released=True)
        expansion = ExpansionFactory(collection_version=value_set, mnemonic='e1')
        mapping = MappingFactory(parent=self.source)
        expansion.mappings.add(mapping)
        value_set.expansion_uri = expansion.uri
        value_set.save()
        self.reference(
            system=private.canonical_url, version='1.0.0', valueset=[VALUE_SET], reference_type='mappings',
            created_by=self.user)
        other = ExpansionFactory(collection_version=self.collection, mnemonic='e2')
        for parameters in ({}, {'force-system-version': f'{private.canonical_url}|{release.version}'}):
            self.give(**parameters)
            Expansion.objects.get(id=other.id).seed_children(index=False, force_reevaluate=True)
            self.assertEqual(list(other.mappings.all()), [], parameters)

    def test_another_expansion_reports_a_filter_by_its_own_parameters(self):
        """The filter applies in 1.2.0, which the reference names, and not in 1.0.0, which the default forces"""
        Source.objects.filter(id=self.v120.id).update(properties=[{'code': 'units', 'type': 'string'}])
        self.reference(system=CODE_SYSTEM, version='1.2.0', filter=[{'property': 'units', 'op': '=', 'value': 'mg'}])
        other = ExpansionFactory(collection_version=self.collection, mnemonic='e2', parameters={
            'force-system-version': f'{CODE_SYSTEM}|9.9.9'})
        for parameters in ({}, FORCED):
            self.give(**parameters)
            Expansion.objects.get(id=other.id).seed_children(index=False, force_reevaluate=True)
            self.assertEqual(
                [entry['type'] for entry in Expansion.objects.get(id=other.id).unresolved_repo_versions],
                ['reference.system'])

    def test_a_default_expansion_given_on_the_same_instance(self):
        collection = Collection.objects.get(id=self.collection.id)
        self.give(**FORCED)
        collection.expansion_uri = None
        for uri, version in ((None, '1.2.0'), (self.expansion.uri, '1.0.0'), (None, '1.2.0')):
            collection.expansion_uri = uri
            reference = CollectionReference(
                collection=collection, expression=CODE_SYSTEM, system=CODE_SYSTEM, version='1.2.0')
            self.assertEqual(reference.resolve_system_version.version, version)

    def test_the_toggle_is_read_only_with_a_version_parameter(self):
        for parameters, count in (({}, 0), (FORCED, 1)):
            self.give(**parameters)
            collection = self.head()
            references = [CollectionReference(
                collection=collection, expression=CODE_SYSTEM, system=CODE_SYSTEM, version=version)
                for version in ('1.0.0', '1.2.0')]
            with patch.object(Toggle, 'get', side_effect=lambda name: name == EXPANSION_FHIR_RULES_TOGGLE) as toggle:
                self.assertEqual(
                    [reference.resolve_system_version.version for reference in references],
                    ['1.0.0', '1.0.0' if parameters else '1.2.0'])
            self.assertEqual(
                [call.args[0] for call in toggle.call_args_list].count(EXPANSION_FHIR_RULES_TOGGLE), count)

    def test_without_the_rules_the_reference_s_own_version_is_shown(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.give(**FORCED)
        self.assertPreviewed({'code1', 'code2', 'code3'}, system=CODE_SYSTEM, version='1.2.0')


class DefaultValueSetVersionPreviewTest(VersionAnswersTestCase):
    """As ReferencePreviewTest, for a value set default-valueset-version gives a version"""
    def setUp(self):
        super().setUp()
        value_set = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=VALUE_SET)
        for version, code in (('1.0.0', 'code1'), ('2.0.0', 'code2')):
            release = OrganizationCollectionFactory(
                mnemonic=value_set.mnemonic, organization=value_set.organization, version=version, released=True,
                canonical_url=VALUE_SET)
            expansion = ExpansionFactory(collection_version=release, mnemonic='e1')
            expansion.concepts.add(self.concepts[code].get_latest_version())
            release.expansion_uri = expansion.uri
            release.save()

    def preview(self):
        [item] = self.request(
            'post', 'references/preview/', {'data': {'system': self.source.uri, 'valueset': [VALUE_SET]}})
        return {concept['id'] for concept in item['concepts']}

    def test_the_version_given(self):
        self.assertEqual(self.preview(), {'code2'})
        self.give(**{'default-valueset-version': f'{VALUE_SET}|1.0.0'})
        self.assertEqual(self.preview(), {'code1'})
        self.add(system=self.source.uri, valueset=[VALUE_SET])
        self.assertEqual(self.members(), {'code1'})

    def test_without_the_rules_the_version_given_too(self):
        """A build applies default-valueset-version under OCL's rules too, so the preview does"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.give(**{'default-valueset-version': f'{VALUE_SET}|1.0.0'})
        self.assertEqual(self.preview(), {'code1'})
        self.add(system=self.source.uri, valueset=[VALUE_SET])
        self.assertEqual(self.members(), {'code1'})


class TransformTest(VersionAnswersTestCase):
    """A reference with a cascade and a transform is saved as one reference to each thing it selects, where the build
    would evaluate it"""
    def setUp(self):
        super().setUp()
        for release, code in ((self.v100, 'code2'), (self.v120, 'code3')):
            mapping = MappingFactory(
                parent=self.source, from_concept=self.concepts['code1'], to_concept=self.concepts[code])
            mapping.get_latest_version().sources.add(release)

    def add_transformed(self, version='1.2.0/'):
        """(code, version) of each reference to a concept saved for code1 and what its mappings lead to"""
        self.request('put', 'references/?cascade=sourceToConcepts&transformReferences=extensional', {
            'data': {'expressions': [f'{self.source.uri}{version}concepts/code1/']}})
        return {(reference.code, reference.version) for reference in self.head().references.all() if
                reference.is_concept}

    def test_under_force(self):
        self.give(**FORCED)
        self.assertEqual(self.add_transformed(), {('code1', '1.0.0'), ('code2', '1.0.0')})
        self.assertEqual(self.members(), {'code1', 'code2'})

    def test_under_system_version_and_no_lock_yet(self):
        self.give(**{'system-version': f'{CODE_SYSTEM}|1.0.0'})
        self.assertEqual(self.expansion.evaluated_source_versions.count(), 0)
        self.assertEqual(self.add_transformed(''), {('code1', '1.0.0'), ('code2', '1.0.0')})
        self.assertEqual(self.members(), {'code1', 'code2'})

    def test_without_the_rules(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.give(**FORCED)
        # the version it names, 1.2.0, where code2 isn't (its mapping is in 1.0.0 only)
        self.assertEqual({code for code, _ in self.add_transformed()}, {'code1', 'code3'})


class ConversionPreviewTest(VersionAnswersTestCase):
    """What converting a reference to a concept version would bring in, judged where the build evaluates it"""
    def pin(self, code):
        added, errors = self.head().add_expressions(
            {'expressions': [self.concepts[code].get_latest_version().uri]}, self.user)
        self.assertEqual(errors, {})
        self.assertEqual(self.members(), {code})  # a reference to a concept version keeps its own resolution
        return added[0]

    def preview(self, reference):
        return self.request('post', 'references/conversions/preview/', {'ids': [reference.id]})['results'][0]

    def convert(self, reference, to, repo_version=None):
        return self.request('post', 'references/conversions/', {'conversions': [{
            'id': reference.id, 'to': to, **({'repo_version': repo_version} if repo_version else {})}]})[0]

    def assertConverted(self, reference, to, repo_version, keeps_members, members):
        """The preview says what converting then does"""
        preview = self.preview(reference)[to]
        self.assertEqual((preview['repo_version'], preview['keeps_members']), (repo_version.uri, keeps_members))
        result = self.convert(reference, to, preview['repo_version'])
        self.assertEqual(result['status'], 'converted', result)
        self.assertEqual(self.members(), members)
        return preview

    def test_unversioned_where_the_forced_release_doesn_t_hold_it(self):
        self.give(**FORCED)
        preview = self.assertConverted(self.pin('code3'), 'unversioned', self.v100, False, set())
        self.assertEqual((preview['removed_count'], preview['chosen_by']), (1, 'parameter'))

    def test_repo_versioned_where_the_forced_release_doesn_t_hold_it(self):
        """It names 1.2.0, which holds the concept, and the build evaluates it in 1.0.0"""
        self.give(**FORCED)
        preview = self.assertConverted(self.pin('code3'), 'repo_versioned', self.v100, False, set())
        self.assertIn('1.2.0', preview['expression'])

    def test_where_the_forced_release_holds_it(self):
        self.give(**FORCED)
        for to in ('unversioned', 'repo_versioned'):
            with self.subTest(to=to):
                self.head().references.all().delete()
                self.expansion.concepts.clear()
                self.assertConverted(self.pin('code2'), to, self.v100, True, {'code2'})

    def test_it_creates_a_lock_only_on_a_version_the_expansion_hasn_t_recorded(self):
        self.give(**FORCED)
        reference = self.pin('code3')
        self.assertTrue(self.preview(reference)['unversioned']['creates_lock'])
        self.add(system=CODE_SYSTEM, code='code1')  # evaluated in 1.0.0
        self.assertFalse(self.preview(reference)['unversioned']['creates_lock'])

    def test_a_parameter_changed_since_the_preview(self):
        reference = self.pin('code2')
        shown = self.preview(reference)['repo_versioned']['repo_version']
        self.assertEqual(shown, self.v120.uri)
        self.give(**FORCED)
        self.assertEqual(self.convert(reference, 'repo_versioned', shown)['reason'], 'changed since the preview')

    def test_a_parameter_naming_no_version(self):
        self.give(**{'force-system-version': f'{CODE_SYSTEM}|9.9.9'})
        reference = self.pin('code2')
        preview = self.preview(reference)
        for to in ('unversioned', 'repo_versioned'):
            self.assertIsNone(preview[to])
            self.assertEqual(
                self.convert(reference, to)['reason'], 'its system does not resolve to a version you can view')
        self.assertEqual(self.members(), {'code2'})

    def test_the_latest_release_by_the_declared_version_algorithm(self):
        Source.objects.filter(id=self.source.id).update(version_algorithm='semver')
        self.release('1.1.0', 'code1')  # a fix, created after 1.2.0
        self.assertConverted(self.pin('code3'), 'unversioned', self.v120, True, {'code3'})

    def test_without_the_rules_force_isn_t_asked(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.give(**FORCED)
        preview = self.assertConverted(self.pin('code3'), 'unversioned', self.v120, True, {'code3'})
        self.assertEqual(preview['chosen_by'], 'release')


class ResolvedVersionsTest(VersionAnswersTestCase):
    """The versions shown for a reference, and those its members are judged against (core.collections.health)"""
    def resolved(self, reference):
        [listed] = [item for item in self.request('get', 'HEAD/references/?includeResolvedRepoVersions=true')
                    if item['id'] == reference.id]
        versions = [version['version'] for version in listed['resolved_repo_versions']]
        answered = self.request('get', f'HEAD/references/{reference.id}/resolve/')
        self.assertEqual([version['version'] for version in answered], versions)
        return versions

    def health(self):
        return ExpansionHealth(self.head().expansion).compute()

    def distribution(self):
        """(version, members) of each source version its references' members are from"""
        return [(source['version'], source['distribution']['concepts']) for source in
                self.head().referenced_sources_distribution]

    def test_the_version_a_parameter_decided(self):
        self.give(**FORCED)
        reference = self.add(system=CODE_SYSTEM, version='1.2.0')
        self.assertEqual(self.members(), {'code1', 'code2'})
        self.assertEqual(self.resolved(reference), ['1.0.0'])
        self.assertEqual(self.health()['state'], 'healthy', self.health())
        self.assertEqual(list(self.head().expansion.get_resolved_repo_version_diff_with_latest_updates()), [])
        self.assertEqual(self.distribution(), [('1.0.0', 2)])

    def test_a_parameter_naming_no_version(self):
        self.give(**{'force-system-version': f'{CODE_SYSTEM}|9.9.9'})
        reference = self.add(system=CODE_SYSTEM, version='1.2.0')
        self.assertEqual(self.resolved(reference), [])
        self.assertEqual(self.distribution(), [])

    def test_a_deleted_lock_falls_back_as_the_build_does(self):
        self.give(**{'system-version': f'{CODE_SYSTEM}|0.9.0'})  # the lock it was built with, deleted since
        self.reference(system=CODE_SYSTEM)
        Expansion.objects.filter(id=self.expansion.id).update(built_with=VERSION_EXPANSION_LOCK)
        self.head().expansion.seed_children(index=False, force_reevaluate=True)
        self.assertEqual(self.members(), {'code1', 'code2', 'code3'})
        self.assertEqual(self.distribution(), [('1.2.0', 3)])
        self.assertEqual(self.head().references.get().resolve_system_version, self.v120)

    def test_added_to_an_auto_generated_expansion(self):
        """It reuses what its references were saved with, except where a parameter decides their version"""
        auto = ExpansionFactory(
            collection_version=self.collection, mnemonic='autoexpand-HEAD', parameters=FORCED, is_automatic=True)
        Collection.objects.filter(id=self.collection.id).update(expansion_uri=auto.uri)
        reference = self.add(system=CODE_SYSTEM, version='1.2.0')
        self.assertEqual(self.members(), {'code1', 'code2'})
        self.assertEqual(self.resolved(reference), ['1.0.0'])
        self.assertEqual(self.head().expansion.explicit_source_versions.count(), 0)

    def test_a_forced_wildcard_s_pick(self):
        self.give(**{'force-system-version': f'{CODE_SYSTEM}|1.x'})
        reference = self.add(system=CODE_SYSTEM, version='1.0.0')
        self.assertEqual(self.members(), {'code1', 'code2', 'code3'})
        self.assertEqual(self.resolved(reference), ['1.2.0'])
        self.release('1.3.0', 'code1')
        self.assertEqual(self.resolved(reference), ['1.2.0'])  # what it holds, until it's built again
        self.assertEqual(self.distribution(), [('1.2.0', 3)])
        self.assertEqual(self.health()['state'], 'healthy', self.health())

    def test_a_forced_wildcard_that_named_nothing_when_built(self):
        self.give(**{'force-system-version': f'{CODE_SYSTEM}|2.x'})
        reference = self.add(system=CODE_SYSTEM, version='1.0.0')
        self.release('2.0.0', 'code1')
        self.assertEqual(self.resolved(reference), [])

    @staticmethod
    def value_set_release(value_set, version):
        release = OrganizationCollectionFactory(
            mnemonic=value_set.mnemonic, organization=value_set.organization, version=version, released=True,
            canonical_url=VALUE_SET)
        release.expansion_uri = ExpansionFactory(collection_version=release, mnemonic='e1').uri
        release.save()
        return release

    def test_a_value_set_version_that_doesn_t_exist(self):
        value_set = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=VALUE_SET)
        self.value_set_release(value_set, '1.0.0')
        self.give(**{'default-valueset-version': f'{VALUE_SET}|3.0.0'})
        self.assertEqual(self.resolved(self.add(valueset=[VALUE_SET])), [])

    def test_a_value_set_version_deleted_since(self):
        value_set = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=VALUE_SET)
        given, _ = (self.value_set_release(value_set, version) for version in ('1.0.0', '2.0.0'))
        self.give(**{'default-valueset-version': f'{VALUE_SET}|1.0.0'})
        reference = self.add(valueset=[VALUE_SET])
        self.assertEqual(self.resolved(reference), ['1.0.0'])
        with patch('core.common.models.delete_s3_objects'):
            given.delete()
        self.assertEqual(self.resolved(reference), [])

    def test_a_wildcard_s_pick(self):
        reference = self.add(system=CODE_SYSTEM, version='1.x')
        self.assertEqual(self.resolved(reference), ['1.2.0'])
        self.assertEqual(self.health()['state'], 'healthy', self.health())
        self.release('1.3.0', 'code1')
        self.assertEqual(self.resolved(reference), ['1.2.0'])  # what it holds, until it's built again
        self.assertEqual(self.distribution(), [('1.2.0', 3)])

    def test_without_the_rules_a_wildcard_names_nothing(self):
        """Whatever release another reference recorded"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        named, wildcard = (self.add_unresolved(system=CODE_SYSTEM, version=version) for version in ('1.2.0', '1.x'))
        self.assertEqual([self.resolved(named), self.resolved(wildcard)], [['1.2.0'], []])
        self.assertEqual(self.distribution(), [('1.2.0', 3)])
        self.assertEqual(self.head().referenced_sources_distribution[0]['distribution']['references'], 1)

    def test_the_toggle_isn_t_read_for_a_wildcard_nothing_was_recorded_for(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        for url in ('http://example.org/CodeSystem/missing-1', 'http://example.org/CodeSystem/missing-2'):
            self.add_unresolved(system=url, version='1.x')
        with patch.object(Toggle, 'get', wraps=Toggle.get) as toggle:
            listed = self.request('get', 'HEAD/references/?includeResolvedRepoVersions=true')
        self.assertEqual([reference['resolved_repo_versions'] for reference in listed], [[], []])
        self.assertNotIn(EXPANSION_FHIR_RULES_TOGGLE, [call.args[0] for call in toggle.call_args_list])

    def test_a_value_set_s_wildcard(self):
        value_set = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=VALUE_SET)
        self.value_set_release(value_set, '1.0.0')
        reference = self.add(valueset=[f'{VALUE_SET}|1.x'])
        self.assertEqual(self.resolved(reference), ['1.0.0'])
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.assertEqual(self.resolved(reference), [])

    def test_another_expansion_s_value_set_version(self):
        """The one it recorded, when the version the default expansion's parameter names is deleted"""
        value_set = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=VALUE_SET)
        given, latest = [self.value_set_release(value_set, version) for version in ('1.0.0', '2.0.0')]
        self.give(**{'default-valueset-version': f'{VALUE_SET}|1.0.0'})
        self.add(valueset=[VALUE_SET])
        other = ExpansionFactory(collection_version=self.collection, mnemonic='e2')
        other.seed_children(index=False, force_reevaluate=True)
        with patch('core.common.models.delete_s3_objects'):
            given.delete()
        reference = self.head().references.get()
        self.assertEqual(reference.get_evaluated_repo_versions(Expansion.objects.get(id=other.id), {}, {}), [latest])

    def test_built_without_the_rules(self):
        """Its parameters weren't applied, whatever the toggle is now"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.give(**FORCED)
        reference = self.add(system=CODE_SYSTEM, version='1.2.0')
        for is_on in (False, True):
            set_toggle(EXPANSION_FHIR_RULES_TOGGLE, is_on)
            self.assertEqual(self.resolved(reference), ['1.2.0'])
            self.assertEqual(self.health()['state'], 'healthy', self.health())

    def test_built_without_the_rules_beside_a_reference_in_another_version(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.give(**{'force-system-version': f'{CODE_SYSTEM}|9.9.9'})
        named, versionless = self.add(system=CODE_SYSTEM, version='1.0.0'), self.add(system=CODE_SYSTEM)
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertEqual([self.resolved(named), self.resolved(versionless)], [['1.0.0'], ['1.2.0']])
