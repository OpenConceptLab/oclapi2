import time
import unittest

from django.core.cache import cache
from django.db.models import F
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from mock import patch

from core.collections.constants import REFERENCE_VALUESET_LOOP
from core.collections.evaluation import EvaluationTooCostly, EvaluationUnavailable, LINK_SEQUENCE_TABLES
from core.collections.models import Collection, Expansion
from core.collections.tests.factories import ExpansionFactory, OrganizationCollectionFactory
from core.collections.tests.tests_evaluation import row_counts
from core.common.constants import ACCESS_TYPE_NONE, HEAD
from core.common.tests import OCLAPITestCase, OCLAPITransactionTestCase, OCLTestCase
from core.common.tests_side_effects import REFUSING_LOCMEM
from core.concepts.tests.factories import ConceptFactory
from core.fhir.constants import FHIR_WORKSPACE_TOGGLE
from core.fhir.engine import ig_fixtures, operations
from core.fhir.engine.resources import RequestResources, TxResource
from core.fhir.outcomes import NotSupportedError
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import FhirResolver
from core.fhir.workspace import loader as workspace_loader
from core.fhir.workspace.workspace import Workspace, WorkspaceInvalid, WorkspaceOff, WorkspaceUnsupported, \
    workspace_on
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.users.tests.factories import UserProfileFactory
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE

TEST = 'http://hl7.org/fhir/test'
GENDER = 'http://hl7.org/fhir/administrative-gender'


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


def value_set(url, *includes, excludes=(), **fields):
    compose = {'include': list(includes)}
    if excludes:
        compose['exclude'] = list(excludes)
    return {'resourceType': 'ValueSet', 'url': url, 'status': 'active', 'compose': compose, **fields}


def code_system(url, codes, version=None, **fields):
    resource = {'resourceType': 'CodeSystem', 'url': url, 'status': 'active', 'content': 'complete',
                'concept': [{'code': code, 'display': f'Display {code}'} if isinstance(code, str) else code
                            for code in codes], **fields}
    if version:
        resource['version'] = version
    return resource


def carried(*resources):
    return RequestResources([TxResource(resource) for resource in resources])


def release(url, codes, version='1.0', **kwargs):
    """A stored source with these codes, released as `version` (no seeding task)"""
    head = OrganizationSourceFactory(canonical_url=url, **kwargs)
    concepts = [ConceptFactory(parent=head, mnemonic=code) for code in codes]
    version = OrganizationSourceFactory(
        mnemonic=head.mnemonic, organization=head.organization, version=version, canonical_url=url, released=True,
        public_access=head.public_access)
    for concept in concepts:
        concept.get_latest_version().sources.add(version)
    return head


class WorkspaceTestMixin:
    def workspace(self, *resources, parameters=None, seconds=30, resolver=None):
        return Workspace(carried(*resources), resolver or FhirResolver({}, None), parameters=parameters,
                         seconds=seconds)

    @staticmethod
    def target(workspace, url, version=None):
        return next(resource for resource in workspace.resources.all('ValueSet')
                    if resource.url == url and version in (None, resource.version))

    def members(self, *resources, url=None, version=None, parameters=None):
        """The members of the carried value set `url` (the last resource given, by default), as (system, version,
        code)."""
        url = url or resources[-1]['url']
        with self.workspace(*resources, parameters=parameters).open() as workspace:
            return set(workspace.members(workspace.expand(self.target(workspace, url, version))))


class WorkspaceGuardTest(WorkspaceTestMixin, OCLTestCase):
    """Nothing a workspace writes survives the request: rows, cache keys, search documents, tasks"""

    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)  # as in production

    def test_nothing_survives_a_request(self):
        release(f'{TEST}/CodeSystem/stored', ['s1'])
        resources = [ig_fixtures.simple(), ig_fixtures.simple_all(), ig_fixtures.simple_isa(),
                     value_set(f'{TEST}/ValueSet/both', {'valueSet': [f'{TEST}/ValueSet/simple-all']},
                               {'system': f'{TEST}/CodeSystem/stored'})]
        before = row_counts()
        cache.clear()
        with override_settings(CACHES=REFUSING_LOCMEM):
            with self.workspace(*resources).open() as workspace:
                members = workspace.members(workspace.expand(self.target(workspace, f'{TEST}/ValueSet/both')))
                self.assertEqual(len(members), 8)
                self.assertGreater(sum(workspace.loader.counts.values()), 30)
            self.assertEqual(list(cache._cache.keys()), [])  # pylint: disable=protected-access
        self.assertEqual(row_counts(), before)
        self.assertFalse(Source.objects.filter(canonical_url=f'{TEST}/CodeSystem/simple').exists())

    def test_a_task_or_search_index_write_is_refused_while_open(self):
        from elasticsearch_dsl.connections import connections
        from core.common.tasks import delete_s3_objects
        from core.side_effects import SideEffectRefused
        with self.workspace(ig_fixtures.simple()).open():
            with self.assertRaises(SideEffectRefused):
                delete_s3_objects.apply_async(('a/',), queue='default')
            with self.assertRaises(SideEffectRefused):
                connections.get_connection().index(index='concepts', document={})

    def test_a_request_that_loads_nothing_writes_nothing(self):
        url = f'{TEST}/CodeSystem/stored'
        stored = release(url, ['s1'])
        with CaptureQueriesContext(connection) as queries, self.workspace().open() as workspace:
            self.assertEqual(workspace.resolve(Source, url).mnemonic, stored.mnemonic)
            self.assertFalse(workspace.owns(stored))
        self.assertEqual([query['sql'] for query in queries.captured_queries if query['sql'].startswith('INSERT')], [])

    def test_a_workspace_opens_once(self):
        workspace = self.workspace(ig_fixtures.simple())
        with workspace.open():
            workspace.resolve(Source, ig_fixtures.simple()['url'])
        with self.assertRaises(RuntimeError):
            with workspace.open():
                raise AssertionError('never opened')


class WorkspaceIsolationTest(WorkspaceTestMixin, OCLAPITransactionTestCase):
    """With no test transaction around it: the workspace's own transaction is the one rolled back"""

    def test_no_other_connection_ever_sees_its_rows(self):
        before = row_counts()
        other = connection.copy()
        self.addCleanup(other.close)

        def seen_elsewhere():
            with other.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM organizations WHERE mnemonic LIKE 'fhir-workspace-%'")
                organizations = cursor.fetchone()[0]
                cursor.execute('SELECT count(*) FROM sources WHERE canonical_url = %s', [ig_fixtures.simple()['url']])
                return organizations, cursor.fetchone()[0]
        with self.workspace(ig_fixtures.simple()).open() as workspace:
            self.assertTrue(workspace.owns(workspace.resolve(Source, ig_fixtures.simple()['url'])))
            self.assertEqual(seen_elsewhere(), (0, 0))
        self.assertEqual(seen_elsewhere(), (0, 0))
        self.assertEqual(row_counts(), before)


class WorkspaceSwitchTest(WorkspaceTestMixin, OCLTestCase):
    def test_toggle_absent_or_off_turns_it_off(self):
        self.assertTrue(workspace_on())  # the fixture's dev value
        set_toggle(FHIR_WORKSPACE_TOGGLE, False)
        self.assertFalse(workspace_on())
        with self.assertRaises(WorkspaceOff):
            with self.workspace(ig_fixtures.simple()).open():
                raise AssertionError('never opened')
        Toggle.objects.filter(name=FHIR_WORKSPACE_TOGGLE).delete()
        self.assertFalse(workspace_on())

    def test_while_off_a_request_that_carries_nothing_opens_no_workspace_either(self):
        """No transaction (a savepoint, here), no row, no built-in code system: the toggle is all it reads"""
        set_toggle(FHIR_WORKSPACE_TOGGLE, False)
        with patch.object(workspace_loader.Loader, 'load_code_system') as load, \
                CaptureQueriesContext(connection) as queries, self.assertRaises(WorkspaceOff):
            with self.workspace().open() as workspace:
                workspace.resolve(Source, GENDER)
        load.assert_not_called()
        self.assertEqual(len(queries.captured_queries), 1)
        self.assertIn('toggles', queries.captured_queries[0]['sql'])

    def test_the_engine_refuses_carried_content_only_while_off(self):
        carrying = FhirParameters([('url', f'{TEST}/ValueSet/simple-all'), ('tx-resource', ig_fixtures.simple())])
        plain = FhirParameters([('url', f'{TEST}/ValueSet/simple-all')])
        operations.refuse_when_off(carrying)
        set_toggle(FHIR_WORKSPACE_TOGGLE, False)
        operations.refuse_when_off(plain)
        with self.assertRaises(NotSupportedError):
            operations.refuse_when_off(carrying)
        with self.assertRaises(NotSupportedError):
            operations.run(lambda *args: {}, carrying, FhirResolver({}, None))

    def test_a_stored_codeable_concept_of_several_codings_is_the_engine_s_only_while_on(self):
        several = FhirParameters([('url', f'{TEST}/ValueSet/stored'), ('codeableConcept', {'coding': [
            {'system': GENDER, 'code': 'male'}, {'system': GENDER, 'code': 'female'}]})])
        for resource_type in ('ValueSet', 'CodeSystem'):
            self.assertTrue(operations.takes_codeable_concept(several, resource_type))
        set_toggle(FHIR_WORKSPACE_TOGGLE, False)
        for resource_type in ('ValueSet', 'CodeSystem'):
            self.assertFalse(operations.takes_codeable_concept(several, resource_type))


class EngineContextTest(OCLTestCase):
    def test_reading_the_resources_is_within_the_request_s_time(self):
        carrying = FhirParameters([('tx-resource', ig_fixtures.simple())])
        with override_settings(FHIR_TX_TIME_LIMIT_MS=-1), self.assertRaises(operations.EngineError) as caught:
            operations.context_for(carrying, FhirResolver({}, None))
        self.assertEqual(caught.exception.issue.tx_issue_type, 'too-costly')
        self.assertEqual(caught.exception.status_code, 422)

    def test_a_threshold_that_is_no_whole_number_is_ignored(self):
        for threshold, limit in (('5', 5), ('005', 5), ('0' * 5000 + '5', 5), ('0', 100),
                                 ('200', 100), ('9' * 5000, 100), ('²', 100),
                                 ('٣', 100), ('-1', 100), ('x', 100), ('', 100)):
            with self.subTest(threshold[:9]):
                parameters = FhirParameters([], headers={'X-TOO-COSTLY-THRESHOLD': threshold})
                self.assertEqual(operations.expansion_limit(parameters, 100), limit)


class WorkspaceSwitchAPITest(OCLAPITestCase):
    def test_expand_with_carried_content_is_not_supported_while_off(self):
        body = {'resourceType': 'Parameters', 'parameter': [
            {'name': 'url', 'valueUri': f'{TEST}/ValueSet/simple-all'},
            {'name': 'tx-resource', 'resource': ig_fixtures.simple()},
            {'name': 'tx-resource', 'resource': ig_fixtures.simple_all()}]}
        response = self.client.post('/fhir/ValueSet/$expand', body, format='json')
        self.assertEqual(response.status_code, 200, response.data)

        set_toggle(FHIR_WORKSPACE_TOGGLE, False)
        response = self.client.post('/fhir/ValueSet/$expand', body, format='json')

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.data['issue'][0]['code'], 'not-supported')

    def test_subsumes_with_a_carried_code_system_is_not_supported_while_off(self):
        body = {'resourceType': 'Parameters', 'parameter': [
            {'name': 'tx-resource', 'resource': ig_fixtures.act_class_part()},
            {'name': 'system', 'valueUri': 'http://hl7.org/fhir/tests/CodeSystem/act-class'},
            {'name': 'codeA', 'valueCode': '_ActClassContainer'}, {'name': 'codeB', 'valueCode': 'ENTRY'}]}
        self.assertEqual(self.client.post('/fhir/CodeSystem/$subsumes', body, format='json').status_code, 200)

        set_toggle(FHIR_WORKSPACE_TOGGLE, False)
        response = self.client.post('/fhir/CodeSystem/$subsumes', body, format='json')

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.data['issue'][0]['code'], 'not-supported')


class WorkspaceDeadlineTest(WorkspaceTestMixin, OCLTestCase):
    def test_loading_past_the_deadline_is_too_costly_and_keeps_nothing(self):
        before = row_counts()
        reading = workspace_loader.CodeSystemReading.extras

        def slow(*args):
            time.sleep(0.2)
            return reading(*args)
        with patch.object(workspace_loader.CodeSystemReading, 'extras', slow), self.assertRaises(EvaluationTooCostly):
            with self.workspace(ig_fixtures.simple(), ig_fixtures.simple_all(), seconds=0.5).open() as workspace:
                workspace.expand(self.target(workspace, f'{TEST}/ValueSet/simple-all'))
        self.assertEqual(row_counts(), before)

    def test_one_deadline_for_loading_evaluating_and_answering(self):
        with self.assertRaises(EvaluationTooCostly):
            with self.workspace(ig_fixtures.simple(), ig_fixtures.simple_all(), seconds=0.4).open() as workspace:
                workspace.expand(self.target(workspace, f'{TEST}/ValueSet/simple-all'))
                time.sleep(0.5)  # answering, out of time


class WorkspaceSequenceTest(WorkspaceTestMixin, OCLTestCase):
    def test_every_32_bit_id_table_loading_writes_is_checked(self):
        resources = [ig_fixtures.simple(), ig_fixtures.simple_all()]
        with self.workspace(*resources).open() as workspace, CaptureQueriesContext(connection) as queries:
            workspace.expand(self.target(workspace, f'{TEST}/ValueSet/simple-all'))
        written = {
            query['sql'].split('"')[1] for query in queries.captured_queries if query['sql'].startswith('INSERT')}
        self.assertTrue({'concepts', 'concepts_sources', 'concepts_hierarchicalconcepts'} <= written, written)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT table_name FROM information_schema.columns WHERE column_name = 'id' AND data_type = 'integer' "
                "AND table_name = ANY(%s)", [list(written)])
            self.assertEqual({row[0] for row in cursor.fetchall()} - set(LINK_SEQUENCE_TABLES), set())

    def test_no_workspace_opens_near_the_limit(self):
        with patch('core.collections.evaluation.link_sequence_usage', return_value={'concepts_sources': 0.95}), \
                self.assertRaises(EvaluationUnavailable):
            with self.workspace(ig_fixtures.simple()).open():
                raise AssertionError('never opened')


class WorkspaceResolutionTest(WorkspaceTestMixin, OCLTestCase):
    """Carried content first, then stored content under the request's resolver, then FHIR's built-ins where OCL stores
    no copy"""

    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)  # as in production

    def test_carried_content_wins_over_a_stored_copy(self):
        url = f'{TEST}/CodeSystem/shadowed'
        release(url, ['stored'])
        resources = [code_system(url, ['carried'], version='1.0'), value_set(f'{TEST}/ValueSet/v', {'system': url})]
        self.assertEqual(self.members(*resources), {(url, '1.0', 'carried')})

    def test_stored_content_resolves_under_the_resolver(self):
        url = f'{TEST}/CodeSystem/stored'
        release(url, ['s1', 's2'])
        self.assertEqual(
            {code for _, _, code in self.members(value_set(f'{TEST}/ValueSet/v', {'system': url}))}, {'s1', 's2'})

    def test_a_private_stored_code_system_is_not_found(self):
        url = f'{TEST}/CodeSystem/private'
        release(url, ['s1'], public_access=ACCESS_TYPE_NONE)
        self.assertEqual(self.members(value_set(f'{TEST}/ValueSet/v', {'system': url})), set())

    def test_a_built_in_stands_in_where_ocl_stores_no_copy(self):
        members = self.members(value_set(f'{TEST}/ValueSet/gender', {'system': GENDER}))
        self.assertEqual({code for _, _, code in members}, {'male', 'female', 'other', 'unknown'})

    def test_a_stored_copy_beats_a_built_in(self):
        release(GENDER, ['stored-gender'])
        members = self.members(value_set(f'{TEST}/ValueSet/gender', {'system': GENDER}))
        self.assertEqual({code for _, _, code in members}, {'stored-gender'})

    def test_a_version_parameter_resolves_carried_content_first(self):
        url = f'{TEST}/CodeSystem/versioned'
        release(url, ['stored'], version='1.0')
        resources = [code_system(url, ['a'], version='1.0'), code_system(url, ['b'], version='2.0'),
                     value_set(f'{TEST}/ValueSet/v', {'system': url})]
        self.assertEqual(self.members(*resources), {(url, '2.0', 'b')})
        self.assertEqual(self.members(*resources, parameters={'system-version': [f'{url}|1.0']}), {(url, '1.0', 'a')})
        self.assertEqual(self.members(*resources, parameters={'system-version': [f'{url}|1.x']}), {(url, '1.0', 'a')})


class WorkspaceViewerTest(WorkspaceTestMixin, OCLTestCase):
    """Who the workspace's evaluation answers: the request's caller, shown stored content as the request's base shows
    it, and its own content"""

    def test_a_staff_caller_is_shown_stored_content_as_the_base_shows_it(self):
        staff = UserProfileFactory(is_staff=True)
        private = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        public = OrganizationSourceFactory()
        url = f'{TEST}/CodeSystem/own'
        for kwargs, private_shown in (({}, False), ({'org': private.organization.mnemonic}, True)):
            with self.subTest(base=kwargs), self.workspace(
                    code_system(url, ['x'], version='1'), resolver=FhirResolver(kwargs, staff)).open() as workspace:
                evaluation = workspace.evaluation
                self.assertEqual(evaluation.can_view(private), private_shown)
                self.assertTrue(evaluation.can_view(public))
                self.assertTrue(evaluation.can_view(workspace.resolve(Source, url)))  # its own, private to it


class WorkspaceStoredValueSetTest(WorkspaceTestMixin, OCLTestCase):
    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)  # as in production

    def test_a_stored_member_the_caller_is_not_shown_is_left_out(self):
        public = release(f'{TEST}/CodeSystem/public', ['p1'])
        hidden = release(f'{TEST}/CodeSystem/hidden', ['h1'], public_access=ACCESS_TYPE_NONE)
        url = f'{TEST}/ValueSet/stored'
        head = OrganizationCollectionFactory(canonical_url=url)
        stored = OrganizationCollectionFactory(
            mnemonic=head.mnemonic, organization=head.organization, version='1.0', canonical_url=url, released=True)
        expansion = ExpansionFactory(collection_version=stored)
        stored.expansion_uri = expansion.uri
        stored.save()
        for source in (public, hidden):
            expansion.concepts.add(*source.versions.get(version='1.0').concepts.all())
        carried_value_set = value_set(f'{TEST}/ValueSet/v', {'valueSet': [url]})
        self.assertEqual(self.members(carried_value_set), {(f'{TEST}/CodeSystem/public', '1.0', 'p1')})

    def test_a_stored_code_ocl_keeps_percent_encoded_is_listed_as_fhir_spells_it(self):
        url = f'{TEST}/CodeSystem/icd'
        release(url, ['ND53.Y%26XK70', 'plain'])
        listed = value_set(f'{TEST}/ValueSet/v', {'system': url, 'concept': [{'code': 'ND53.Y&XK70'}]})
        self.assertEqual(self.members(listed), {(url, '1.0', 'ND53.Y&XK70')})
        with self.workspace(listed).open() as workspace:
            expansion = workspace.expand(self.target(workspace, listed['url']))
            self.assertTrue(workspace.holds(expansion, url, 'ND53.Y&XK70'))
            self.assertFalse(workspace.holds(expansion, url, 'plain'))

    def test_a_stored_member_held_only_by_its_repository_is_a_member(self):
        source = release(f'{TEST}/CodeSystem/public', ['p1'])
        url = f'{TEST}/ValueSet/stored'
        head = OrganizationCollectionFactory(canonical_url=url)
        stored = OrganizationCollectionFactory(
            mnemonic=head.mnemonic, organization=head.organization, version='1.0', canonical_url=url, released=True)
        expansion = ExpansionFactory(collection_version=stored)
        stored.expansion_uri = expansion.uri
        stored.save()
        expansion.concepts.add(source.concepts_set.get(id=F('versioned_object_id')))  # a HEAD row, in no release
        self.assertEqual(self.members(value_set(f'{TEST}/ValueSet/v', {'valueSet': [url]})),
                         {(f'{TEST}/CodeSystem/public', None, 'p1')})

    def test_a_code_filter_on_a_stored_code_ocl_keeps_percent_encoded(self):
        url = f'{TEST}/CodeSystem/icd'
        release(url, ['ND53.Y%26XK70', 'plain', 'other'])
        for entry, codes in (({'op': '=', 'value': 'ND53.Y&XK70'}, {'ND53.Y&XK70'}),
                             ({'op': 'in', 'value': 'ND53.Y&XK70,plain'}, {'ND53.Y&XK70', 'plain'}),
                             ({'op': 'not-in', 'value': 'ND53.Y&XK70'}, {'plain', 'other'})):
            with self.subTest(entry['op']):
                members = self.members(value_set(f'{TEST}/ValueSet/v', {'system': url, 'filter': [
                    {'property': 'concept', **entry}]}))
                self.assertEqual({code for _, _, code in members}, codes)

    def test_a_stored_code_whose_encoded_form_is_too_long_is_still_found(self):
        url = f'{TEST}/CodeSystem/long'
        code = 'x' * 254 + '@'  # 255 characters; percent-encoded, more than a reference holds
        release(url, [code])
        self.assertEqual(self.members(value_set(f'{TEST}/ValueSet/v', {'system': url, 'concept': [{'code': code}]})),
                         {(url, '1.0', code)})

    def test_a_built_in_a_version_parameter_names_is_built_when_imported(self):
        gender = 'http://hl7.org/fhir/ValueSet/administrative-gender'
        url = f'{TEST}/CodeSystem/c'
        first = value_set(f'{TEST}/ValueSet/a', {'system': url})
        second = value_set(f'{TEST}/ValueSet/b', {'valueSet': [gender]})
        root = value_set(f'{TEST}/ValueSet/root', {'valueSet': [f'{TEST}/ValueSet/a']},
                         {'valueSet': [f'{TEST}/ValueSet/b']})
        members = self.members(code_system(url, ['x'], version='1'), first, second, root, parameters={
            'default-valueset-version': [f'{gender}|4.0.1']})
        self.assertEqual({code for _, _, code in members}, {'x', 'male', 'female', 'other', 'unknown'})

    def test_a_version_parameter_naming_a_value_set_is_no_import(self):
        url = f'{TEST}/CodeSystem/c'
        first = value_set(f'{TEST}/ValueSet/a', {'system': url}, version='1')
        second = value_set(f'{TEST}/ValueSet/b', {'valueSet': [f'{TEST}/ValueSet/a']}, version='1')
        self.assertEqual(self.members(code_system(url, ['x'], version='1'), second, first, parameters={
            'default-valueset-version': [f'{TEST}/ValueSet/b|1']}), {(url, '1', 'x')})


class WorkspaceOwnContentTest(WorkspaceTestMixin, OCLTestCase):
    """What a request's own content decides: whether a canonical is its own, a code spelled as its code system spells
    it, one include evaluated alone, and an import that leads back to its value set"""

    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)  # as in production

    def test_a_canonical_of_its_own_or_of_ocl_s(self):
        carried_url, stored_url, supplement = (f'{TEST}/CodeSystem/{name}' for name in ('own', 'stored', 'supplement'))
        release(stored_url, ['s1'])
        with self.workspace(
                code_system(carried_url, ['a'], version='1'),
                code_system(supplement, ['a'], content='supplement', supplements=carried_url)).open() as workspace:
            for url, own in ((carried_url, True), (stored_url, False), (supplement, False), (GENDER, True),
                             (f'{TEST}/CodeSystem/none', False), ('', False), (None, False)):
                with self.subTest(url=url):
                    self.assertEqual(workspace.has_own(Source, url), own)
            self.assertFalse(workspace.has_own(Collection, carried_url))

    def test_a_built_in_ocl_stores_a_copy_of_is_not_its_own(self):
        release(GENDER, ['stored-gender'])
        with self.workspace().open() as workspace:
            self.assertFalse(workspace.has_own(Source, GENDER))

    def test_codes_are_spelled_as_a_carried_code_system_that_ignores_case_spells_them(self):
        url = f'{TEST}/CodeSystem/folding'
        folding = code_system(url, ['Straße', 'Weg', 'Platz'], version='1', caseSensitive=False)
        for include, codes in (
                ({'concept': [{'code': 'STRASSE'}, {'code': 'weg'}]}, {'Straße', 'Weg'}),
                ({'filter': [{'property': 'concept', 'op': 'in', 'value': 'STRASSE,weg'}]}, {'Straße', 'Weg'}),
                ({'filter': [{'property': 'concept', 'op': 'not-in', 'value': 'STRASSE'}]}, {'Weg', 'Platz'}),
                ({'filter': [{'property': 'concept', 'op': '=', 'value': 'STRASSE'}]}, {'Straße'})):
            with self.subTest(include=include):
                members = self.members(folding, value_set(f'{TEST}/ValueSet/v', {'system': url, **include}))
                self.assertEqual({code for _, _, code in members}, codes)

    def test_one_include_evaluated_alone_for_the_codes_asked_about(self):
        url = f'{TEST}/CodeSystem/c'
        both = value_set(f'{TEST}/ValueSet/v', {'system': url, 'version': '1'}, {'system': url, 'version': '2'},
                         excludes=[{'system': url, 'version': '1', 'concept': [{'code': 'b'}]}])
        with self.workspace(code_system(url, ['a', 'b', 'c'], version='1'), code_system(url, ['a', 'd'], version='2'),
                            both).open() as workspace:
            version = workspace.version_loaded(self.target(workspace, both['url']))
            first = both['compose']['include'][0]

            def selected(codes, references, **more):
                return {row[1:] for row in workspace.members(workspace.evaluate(version, references, codes, **more))}
            self.assertEqual(selected({'a', 'b'}, workspace.item_references(version, first)), {('1', 'a')})
            self.assertEqual(selected({'a', 'b'}, workspace.item_references(version, first), exclusions=False),
                             {('1', 'a'), ('1', 'b')})
            self.assertEqual(selected({'a', 'd'}, workspace.item_references(version, first, at_version='2')),
                             {('2', 'a'), ('2', 'd')})

    def test_one_include_evaluated_without_its_imports(self):
        url, listed = f'{TEST}/CodeSystem/c', value_set(f'{TEST}/ValueSet/listed', {
            'system': f'{TEST}/CodeSystem/c', 'concept': [{'code': 'a'}]})
        outer = value_set(f'{TEST}/ValueSet/outer', {'system': url, 'valueSet': [listed['url']]})
        with self.workspace(code_system(url, ['a', 'b'], version='1'), listed, outer).open() as workspace:
            version, item = workspace.version_loaded(
                self.target(workspace, outer['url'])), outer['compose']['include'][0]
            for imports, codes in ((True, {'a'}), (False, {'a', 'b'})):
                with self.subTest(imports=imports):
                    expansion = workspace.evaluate(
                        version, workspace.item_references(version, item, imports=imports), {'a', 'b'})
                    self.assertEqual({code for _, _, code in workspace.members(expansion)}, codes)

    def test_a_loop_among_the_value_sets_an_expansion_imports_is_invalid(self):
        url = f'{TEST}/ValueSet/loop'
        Workspace.refuse_loops(Expansion(unresolved_repo_versions=[
            {'type': 'reference.valueset', 'reason': 'other', 'url': url}]))
        with self.assertRaises(WorkspaceInvalid) as raised:
            Workspace.refuse_loops(Expansion(unresolved_repo_versions=[
                {'type': 'reference.valueset', 'reason': REFERENCE_VALUESET_LOOP, 'url': url}]))
        self.assertEqual(raised.exception.value_set, url)


class FhirResolutionVersionRulesTest(OCLTestCase):
    """FHIR's version rules on stored content, when the evaluation asks for them"""

    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)  # as in production
        self.url = 'http://example.org/cs/rules'
        self.head = OrganizationSourceFactory(canonical_url=self.url)
        for version in ('2.0.0', '1.2.0', '1.0.0'):  # created newest first
            OrganizationSourceFactory(
                mnemonic=self.head.mnemonic, organization=self.head.organization, version=version,
                canonical_url=self.url, released=True)
        self.resolver = FhirResolver({}, None)

    def resolve(self, version=None, rules=False):
        return self.resolver.resolve('CodeSystem', self.url, version, version_rules=rules).version

    def test_a_wildcard_names_the_newest_release_it_matches(self):
        # with no declared algorithm the newest is the most recently created, as OCL's latest release
        self.assertEqual(self.resolve('1.x', rules=True), '1.0.0')
        self.assertEqual(self.resolve('*', rules=True), '1.0.0')
        Source.objects.filter(id=self.head.id).update(version_algorithm='semver')
        self.assertEqual(self.resolve('1.x', rules=True), '1.2.0')
        self.assertEqual(self.resolve('*', rules=True), '2.0.0')
        from core.fhir.resolve import UnresolvedError
        with self.assertRaises(UnresolvedError):
            self.resolve('1.x')

    def test_only_releases_the_caller_is_shown_are_ranked(self):
        Source.objects.filter(version='1.2.0', canonical_url=self.url).update(public_access=ACCESS_TYPE_NONE)
        self.assertEqual(self.resolve('1.x', rules=True), '1.0.0')
        Source.objects.filter(id=self.head.id).update(version_algorithm='semver')
        Source.objects.filter(version='2.0.0', canonical_url=self.url).update(public_access=ACCESS_TYPE_NONE)
        self.assertEqual(self.resolve(rules=True), '1.0.0')

    def test_a_wildcard_finds_a_release_of_another_holder_of_the_canonical(self):
        other = OrganizationSourceFactory(canonical_url=self.url)  # a higher id: the resolver picks the first
        OrganizationSourceFactory(
            mnemonic=other.mnemonic, organization=other.organization, version='3.1.0', canonical_url=self.url,
            released=True)
        self.assertEqual(self.resolve('3.x', rules=True), '3.1.0')
        self.assertEqual(self.resolve('3.1.0'), '3.1.0')

    def test_a_wildcard_takes_a_live_release_over_a_retired_one_of_the_same_name(self):
        OrganizationSourceFactory(
            mnemonic=self.head.mnemonic, organization=self.head.organization, version='3.1.0', canonical_url=self.url,
            released=True, retired=True)
        other = OrganizationSourceFactory(canonical_url=self.url)
        live = OrganizationSourceFactory(
            mnemonic=other.mnemonic, organization=other.organization, version='3.1.0', canonical_url=self.url,
            released=True)
        self.assertEqual(self.resolver.resolve('CodeSystem', self.url, '3.x', version_rules=True).id, live.id)

    def test_a_declared_algorithm_ranks_releases(self):
        self.assertEqual(self.resolve(), '1.0.0')  # the most recently created
        Source.objects.filter(id=self.head.id).update(version_algorithm='semver')
        self.assertEqual(self.resolve(rules=True), '2.0.0')
        self.assertEqual(self.resolve(), '1.0.0')


class StoredFormsTest(unittest.TestCase):
    """An include of a stored code system names each code in the forms OCL may store it in"""

    @staticmethod
    def filters(*entries):
        return Workspace.in_stored_forms({'system': 'http://x', 'filter': [
            {'property': prop, 'op': op, 'value': value} for prop, op, value in entries]})

    def test_each_filter_keeps_its_place(self):
        copies = self.filters(('concept', 'is-not-a', 'A&B'), ('display', '=', 'wanted'), ('concept', '=', 'C&D'))
        self.assertEqual([[(entry['op'], entry['value']) for entry in copy['filter']] for copy in copies], [
            [('is-not-a', 'A&B'), ('is-not-a', 'A%26B'), ('=', 'wanted'), ('=', 'C&D')],
            [('is-not-a', 'A&B'), ('is-not-a', 'A%26B'), ('=', 'wanted'), ('=', 'C%26D')]])

    def test_a_regex_or_a_code_needing_no_other_form_is_kept_as_it_is(self):
        self.assertEqual(self.filters(('concept', 'regex', 'A+'), ('concept', 'is-a', 'plain')), [
            {'system': 'http://x', 'filter': [{'property': 'concept', 'op': 'regex', 'value': 'A+'},
                                              {'property': 'concept', 'op': 'is-a', 'value': 'plain'}]}])

    def test_an_empty_code_is_kept_as_it_is(self):
        self.assertEqual(len(self.filters(('concept', 'is-a', 'A&B'), ('concept', '=', ''))), 2)

    def test_too_many_copies_are_refused(self):
        with self.assertRaises(WorkspaceUnsupported):
            self.filters(*[('concept', 'is-a', f'code {index}&x') for index in range(5)])


class LoaderTest(WorkspaceTestMixin, OCLTestCase):
    def test_versions_in_their_algorithms_order_whatever_the_request_order(self):
        url = f'{TEST}/CodeSystem/v'
        resources = [code_system(url, ['c10'], version='1.10.0'), code_system(url, ['c9'], version='1.9.0'),
                     code_system(url, ['c2'], version='1.2.0'), value_set(f'{TEST}/ValueSet/v', {'system': url})]
        self.assertEqual(self.members(*resources), {(url, '1.10.0', 'c10')})
        with self.workspace(*resources).open() as workspace:
            head = workspace.carried_head('CodeSystem', url)
            self.assertEqual(
                list(head.versions.exclude(version=HEAD).order_by('created_at').values_list('version', flat=True)),
                ['1.2.0', '1.9.0', '1.10.0'])

    def test_a_carried_version_with_no_version_is_the_default_only_alone(self):
        url = f'{TEST}/CodeSystem/v'
        versionless = code_system(url, ['none'])
        include = value_set(f'{TEST}/ValueSet/v', {'system': url})
        self.assertEqual(self.members(versionless, include), {(url, None, 'none')})
        self.assertEqual(self.members(versionless, code_system(url, ['one'], version='1.0'), include),
                         {(url, '1.0', 'one')})
        wildcard = value_set(f'{TEST}/ValueSet/w', {'system': url, 'version': '*'})
        self.assertEqual(self.members(versionless, wildcard), set())

    def test_a_version_named_head_is_its_own(self):
        url = f'{TEST}/CodeSystem/v'
        resources = [code_system(url, ['h'], version='HEAD'), value_set(
            f'{TEST}/ValueSet/v', {'system': url, 'version': 'HEAD'})]
        self.assertEqual(self.members(*resources), {(url, 'HEAD', 'h')})

    def test_codes_as_given(self):
        url = f'{TEST}/CodeSystem/codes'
        resources = [code_system(url, ['A+B', 'a b', '50%'], version='1'), value_set(
            f'{TEST}/ValueSet/v', {'system': url, 'concept': [{'code': 'A+B'}, {'code': '50%'}]})]
        self.assertEqual({code for _, _, code in self.members(*resources)}, {'A+B', '50%'})

    def test_concepts_as_ocl_stores_them(self):
        with self.workspace(ig_fixtures.simple(), ig_fixtures.simple_all()).open() as workspace:
            workspace.expand(self.target(workspace, f'{TEST}/ValueSet/simple-all'))
            version = workspace.carried_head('CodeSystem', f'{TEST}/CodeSystem/simple').versions.get(version='0.1.0')
            concepts = {concept.mnemonic: concept for concept in version.concepts.all()}
            self.assertEqual(len(concepts), 7)
            code2 = concepts['code2']
            self.assertTrue(code2.retired)  # status retired
            self.assertEqual(code2.extras['notSelectable'], True)
            self.assertEqual(code2.extras['inactive'], True)
            self.assertEqual(code2.extras['status'], 'retired')
            self.assertEqual(concepts['code3'].extras['dup'], ['alpha', 'beta'])
            self.assertEqual(code2.display_name, 'Display 2')
            self.assertEqual(
                set(code2.names.values_list('name', 'locale', 'locale_preferred')),
                {('Display 2', 'en', True), ('Anzeige 2', 'de', False)})
            self.assertEqual(
                set(concepts['code1'].names.filter(locale_preferred=False).values_list('type', flat=True)),
                {'olde-english'})
            self.assertEqual(code2.descriptions.get().name, 'My second code')
            self.assertEqual(
                {parent.mnemonic for parent in concepts['code2aI'].parent_concepts.all()}, {'code2a'})
            self.assertTrue({'prop', 'dup', 'status', 'notSelectable', 'inactive'} <= {
                item['code'] for item in version.properties})
            self.assertTrue(version.released)
            self.assertEqual(workspace.carried_resource(version).data['url'], f'{TEST}/CodeSystem/simple')

    def test_a_standard_property_declared_under_another_code(self):
        resource = ig_fixtures.not_selectable('reprop')
        with self.workspace(resource).open() as workspace:
            head = workspace.carried_head('CodeSystem', resource['url'])
            concept = head.versions.get(version='0.1.0').concepts.get(mnemonic='codeNS')
            self.assertEqual(concept.extras, {'not-selectable': True, 'notSelectable': True, 'inactive': False})

    def test_hierarchy_by_the_parent_property(self):
        url = f'{TEST}/CodeSystem/tree'
        resources = [code_system(url, ['root', {'code': 'leaf', 'property': [{'code': 'parent', 'valueCode': 'root'}]},
                                       'other'], version='1'),
                     value_set(f'{TEST}/ValueSet/v', {'system': url, 'filter': [
                         {'property': 'concept', 'op': 'is-a', 'value': 'root'}]})]
        self.assertEqual({code for _, _, code in self.members(*resources)}, {'root', 'leaf'})

    def test_hierarchy_by_the_child_property(self):
        """A child nobody defines adds nothing"""
        url = f'{TEST}/CodeSystem/h'
        resources = [code_system(url, [
            {'code': 'a', 'property': [{'code': 'child', 'valueCode': 'b'}, {'code': 'child', 'valueCode': 'none'}]},
            {'code': 'b', 'property': [{'code': 'child', 'valueCoding': {'code': 'c'}}]}, 'c'],
            version='1'), value_set(f'{TEST}/ValueSet/v', {'system': url, 'filter': [
                {'property': 'concept', 'op': 'is-a', 'value': 'a'}]})]
        self.assertEqual({code for _, _, code in self.members(*resources)}, {'a', 'b', 'c'})

    def test_a_property_value_and_a_reference_s_canonical_as_ocl_keeps_them(self):
        for value, text in (({'code': 'a'}, 'a'), (True, 'true'), (False, 'false'), (2.0, '2'), (2.5, '2.5'),
                            ('x', 'x'), (None, None)):
            with self.subTest(value=value):
                self.assertEqual(workspace_loader.value_text(value), text)
        url = f'{TEST}/ValueSet/v'
        for entry in (url, f'{url}|1.0', None):  # nothing to encode
            with self.subTest(entry=entry):
                self.assertEqual(workspace_loader.stored_canonical(entry), entry)
        self.assertEqual(workspace_loader.stored_canonical(f'{url}|1.0.0+build'), f'{url}|1.0.0%2Bbuild')

    def test_contained_value_sets_are_found_from_their_container(self):
        url = f'{TEST}/CodeSystem/c'
        outer = value_set(f'{TEST}/ValueSet/outer', {'valueSet': ['#inner']}, contained=[
            value_set(None, {'valueSet': ['#sibling']}, id='inner'),
            value_set(None, {'system': url, 'concept': [{'code': 'a'}]}, id='sibling')])
        outer['contained'][0].pop('url')
        outer['contained'][1].pop('url')
        self.assertEqual(self.members(code_system(url, ['a', 'b'], version='1'), outer), {(url, '1', 'a')})

    def test_an_inline_value_set_with_no_url(self):
        url = f'{TEST}/CodeSystem/c'
        inline = value_set(None, {'system': url})
        inline.pop('url')
        with self.workspace(code_system(url, ['a'], version='1'), inline).open() as workspace:
            target = next(resource for resource in workspace.resources.all('ValueSet'))
            self.assertEqual(workspace.members(workspace.expand(target)), [(url, '1', 'a')])

    def test_a_value_set_importing_itself_is_refused(self):
        first = value_set(f'{TEST}/ValueSet/a', {'valueSet': [f'{TEST}/ValueSet/b']})
        second = value_set(f'{TEST}/ValueSet/b', {'valueSet': [f'{TEST}/ValueSet/a']})
        with self.assertRaises(WorkspaceInvalid):
            self.members(first, second, url=f'{TEST}/ValueSet/a')

    def test_a_filter_only_the_search_index_matches_is_refused_on_carried_content(self):
        url = f'{TEST}/CodeSystem/c'
        for prop in ('q', 'name'):
            with self.subTest(prop), self.assertRaises(WorkspaceUnsupported):
                self.members(code_system(url, ['a'], version='1'), value_set(f'{TEST}/ValueSet/v', {
                    'system': url, 'filter': [{'property': prop, 'op': '=', 'value': 'a'}]}))
        declared = code_system(url, [{'code': 'a', 'property': [{'code': 'name', 'valueString': 'x'}]}], version='1')
        self.assertEqual(self.members(declared, value_set(f'{TEST}/ValueSet/v', {
            'system': url, 'filter': [{'property': 'name', 'op': '=', 'value': 'x'}]})), {(url, '1', 'a')})

    def test_a_filter_is_checked_against_the_version_it_is_evaluated_in(self):
        url = f'{TEST}/CodeSystem/c'
        old_one = code_system(url, [{'code': 'a', 'property': [{'code': 'name', 'valueString': 'x'}]}], version='1')
        new_one = code_system(url, ['a'], version='2')
        for version, refused in (('1', False), ('2', True), (None, True)):
            include = {'system': url, 'filter': [{'property': 'name', 'op': '=', 'value': 'x'}]}
            if version:
                include['version'] = version
            with self.subTest(version):
                if refused:
                    with self.assertRaises(WorkspaceUnsupported):
                        self.members(old_one, new_one, value_set(f'{TEST}/ValueSet/v', include))
                else:
                    self.assertEqual(self.members(old_one, new_one, value_set(f'{TEST}/ValueSet/v', include)),
                                     {(url, '1', 'a')})

    def test_a_version_with_a_plus_is_named_and_checked_as_it_is(self):
        url = f'{TEST}/CodeSystem/c'
        resources = [code_system(url, ['a'], version='1.0.0+build'), code_system(url, ['b'], version='0.9.0'),
                     value_set(f'{TEST}/ValueSet/v', {'system': url})]
        with self.workspace(*resources, parameters={
                'system-version': [f'{url}|1.0.0+build'], 'check-system-version': [f'{url}|1.0.0+build']}).open() \
                as workspace:
            expansion = workspace.expand(self.target(workspace, f'{TEST}/ValueSet/v'))
            self.assertEqual(workspace.members(expansion), [(url, '1.0.0+build', 'a')])
            self.assertEqual(expansion.unresolved_repo_versions, [])
        pinned = value_set(f'{TEST}/ValueSet/p', {'system': url, 'version': '1.0.0+build'})
        self.assertEqual(self.members(*resources[:2], pinned), {(url, '1.0.0+build', 'a')})

    def test_a_version_with_a_comma_in_a_version_parameter(self):
        url = f'{TEST}/CodeSystem/c'
        resources = [code_system(url, ['a'], version='Release,Jan'), code_system(url, ['b'], version='2'),
                     value_set(f'{TEST}/ValueSet/v', {'system': url})]
        self.assertEqual(self.members(*resources, parameters={'force-system-version': [f'{url}|Release,Jan']}),
                         {(url, 'Release,Jan', 'a')})

    def test_a_search_field_named_as_fhir_writes_it_is_refused_too(self):
        url = f'{TEST}/CodeSystem/c'
        with self.assertRaises(WorkspaceUnsupported):
            self.members(code_system(url, ['a'], version='1'), value_set(f'{TEST}/ValueSet/v', {
                'system': url, 'filter': [{'property': 'collectionUrl', 'op': '=', 'value': 'x'}]}))

    def test_reading_a_code_system_checks_the_deadline(self):
        checks = []
        workspace_loader.CodeSystemReading(
            code_system(f'{TEST}/CodeSystem/c', [f'c{index}' for index in range(1000)]),
            check_deadline=lambda: checks.append(1)).declared_properties()
        self.assertGreaterEqual(len(checks), 10)

    def test_a_canonical_longer_than_ocl_stores(self):
        url = f'{TEST}/CodeSystem/' + 'c' * 200
        self.assertEqual(self.members(code_system(url, ['a'], version='1'), value_set(
            f'{TEST}/ValueSet/v', {'system': url})), {(url, '1', 'a')})

    def test_a_workspace_label_is_never_ranked_as_a_version(self):
        url = f'{TEST}/CodeSystem/c'
        resources = [code_system(url, ['h'], version='HEAD', versionAlgorithmString='alpha'),
                     code_system(url, ['z'], version='ZZZ'), value_set(f'{TEST}/ValueSet/v', {'system': url})]
        self.assertEqual(self.members(*resources), {(url, 'ZZZ', 'z')})

    def test_a_code_or_version_longer_than_ocl_stores_is_not_supported(self):
        url = f'{TEST}/CodeSystem/c'
        long_code = 'A+' * 70  # 140 characters, more than 255 as a reference holds it
        whole = value_set(f'{TEST}/ValueSet/v', {'system': url})
        for resources in ([code_system(url, ['x' * 256], version='1'), whole],
                          [code_system(url, [long_code], version='1'), value_set(
                              f'{TEST}/ValueSet/v', {'system': url, 'concept': [{'code': long_code}]})],
                          [code_system(url, ['a'], version='v' * 256), whole]):
            with self.subTest(len(resources[0]['concept'][0]['code'])), self.assertRaises(WorkspaceUnsupported):
                self.members(*resources)

    def test_a_value_set_reached_twice_is_built_once(self):
        url = f'{TEST}/CodeSystem/c'
        shared = value_set(f'{TEST}/ValueSet/shared', {'system': url})
        left = value_set(f'{TEST}/ValueSet/left', {'valueSet': [f'{TEST}/ValueSet/shared']})
        top = value_set(f'{TEST}/ValueSet/top', {'valueSet': [f'{TEST}/ValueSet/shared']},
                        {'valueSet': [f'{TEST}/ValueSet/left']})
        with self.workspace(code_system(url, ['a'], version='1'), shared, left, top).open() as workspace:
            members = workspace.members(workspace.expand(self.target(workspace, f'{TEST}/ValueSet/top')))
            self.assertEqual(members, [(url, '1', 'a')])
            self.assertEqual(len(workspace.built), 3)

    def test_compose_inactive_false_leaves_inactive_codes_out(self):
        url = f'{TEST}/CodeSystem/c'
        resources = [code_system(url, ['a', {'code': 'b', 'property': [{'code': 'inactive', 'valueBoolean': True}]}],
                                 version='1'), value_set(f'{TEST}/ValueSet/v', {'system': url})]
        resources[1]['compose']['inactive'] = False
        self.assertEqual(self.members(*resources), {(url, '1', 'a')})

    def test_compose_inactive_is_the_loaded_value_sets_own_rule_and_active_only_stays_the_requests(self):
        url = f'{TEST}/CodeSystem/c'
        system = code_system(url, ['a', {'code': 'b', 'property': [{'code': 'inactive', 'valueBoolean': True}]}],
                             version='1')
        for inactive, members in ((False, {'a'}), (True, {'a', 'b'}), (None, {'a', 'b'})):
            with self.subTest(inactive=inactive):
                resource = value_set(f'{TEST}/ValueSet/v', {'system': url})
                if inactive is not None:
                    resource['compose']['inactive'] = inactive
                with self.workspace(system, resource).open() as workspace:
                    expansion = workspace.expand(self.target(workspace, f'{TEST}/ValueSet/v'))
                    self.assertIs(expansion.collection_version.include_retired, inactive)
                    self.assertFalse(expansion.parameters.get('activeOnly'))
                    self.assertEqual({code for _, _, code in workspace.members(expansion)}, members)

    def test_compose_inactive_false_reaches_what_the_value_set_imports(self):
        url = f'{TEST}/CodeSystem/c'
        system = code_system(url, ['a', {'code': 'b', 'property': [{'code': 'inactive', 'valueBoolean': True}]}],
                             version='1')
        imported = value_set(f'{TEST}/ValueSet/imported', {'system': url})
        importer = value_set(f'{TEST}/ValueSet/importer', {'valueSet': [f'{TEST}/ValueSet/imported']})
        importer['compose']['inactive'] = False
        self.assertEqual(self.members(system, imported, importer), {(url, '1', 'a')})
        self.assertEqual(self.members(system, imported), {(url, '1', 'a'), (url, '1', 'b')})

    def test_a_supplement_is_never_loaded_as_a_code_system(self):
        url = f'{TEST}/CodeSystem/c'
        supplement = code_system(url, ['a'], version='1', content='supplement', supplements=url)
        self.assertEqual(self.members(supplement, value_set(f'{TEST}/ValueSet/v', {'system': url})), set())

    def test_the_target_value_set_not_carried_is_not_resolved(self):
        with self.workspace(ig_fixtures.simple()).open() as workspace:
            self.assertIsNone(workspace.resolve(Collection, f'{TEST}/ValueSet/nothing'))
            self.assertIsNone(workspace.resolve(Source, f'{TEST}/CodeSystem/simple', '9.9'))
            self.assertEqual(workspace.resolve(Source, f'{TEST}/CodeSystem/simple').version, '0.1.0')
