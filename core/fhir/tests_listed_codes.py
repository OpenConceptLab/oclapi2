"""
A value set written through FHIR keeps what it says of the codes it lists, and its own rule on inactive codes
(OpenConceptLab/oclapi2#1102): stored $expand, stored ValueSet $validate-code and the engine's reading of a stored value
set present them as the engine presents a carried value set's own entry for a code.
"""
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from mock import Mock, patch

from core.collections.models import Collection, CollectionReference
from core.common.tests import OCLAPITestCase
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.ops.concepts import Listed, listed_entry
from core.fhir.outcomes import MESSAGE_ID_EXTENSION
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.url_registry.tests_resolution import set_registry_toggle
from core.users.tests.factories import UserProfileFactory

CS = 'http://example.org/fhir/CodeSystem/listed'
VS = 'http://example.org/fhir/ValueSet/listed'
DEPRECATED = {'url': 'http://hl7.org/fhir/StructureDefinition/valueset-deprecated', 'valueBoolean': True}
WEIGHT = {'url': 'http://hl7.org/fhir/StructureDefinition/itemWeight', 'valueDecimal': 2}
GERMAN = {'language': 'de', 'value': 'Alpha auf Deutsch'}
STANDARDS_STATUS = 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status'
FORMER = {'language': 'en', 'value': 'Former alpha',
          'extension': [{'url': STANDARDS_STATUS, 'valueCode': 'deprecated'}]}


def message_ids(parameters):
    issues = next((item['resource'] for item in parameters['parameter'] if item['name'] == 'issues'), {'issue': []})
    return [extension['valueString'] for item in issues['issue'] for extension in item.get('extension', [])
            if extension['url'] == MESSAGE_ID_EXTENSION]


def value_of(parameters, name):
    return next((value for item in parameters['parameter'] if item['name'] == name
                 for key, value in item.items() if key.startswith('value')), None)


class ListedCodesTest(OCLAPITestCase):
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def setUp(self):
        set_registry_toggle(False)
        super().setUp()
        self.user = UserProfileFactory()
        self.source = OrganizationSourceFactory(canonical_url=CS)
        for code, retired in (('A', False), ('B', False), ('R', True)):
            concept = ConceptFactory(parent=self.source, mnemonic=code, retired=retired, names=[
                ConceptNameFactory.build(name=f'Display {code}', locale='en', locale_preferred=True)])
            self.assertEqual(concept.names.count(), 1)
        for version in ('1', '2'):  # the concepts, unchanged, are in both
            Source.persist_new_version(OrganizationSourceFactory.build(
                version=version, mnemonic=self.source.mnemonic, organization=self.source.organization, released=True,
                canonical_url=CS), self.source.created_by)

    def write(self, compose, mnemonic='listed', url=VS):
        response = self.client.post(
            f'/users/{self.user.mnemonic}/ValueSet/', {
                'resourceType': 'ValueSet', 'id': mnemonic, 'url': url, 'version': '1', 'status': 'active',
                'name': mnemonic, 'compose': compose
            }, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return Collection.objects.get(user=self.user, mnemonic=mnemonic, version='1')

    def listed(self, inactive=False):
        compose = {'include': [{'system': CS, 'concept': [
            {'code': 'A', 'designation': [GERMAN], 'extension': [DEPRECATED, WEIGHT]}, {'code': 'B'}, {'code': 'R'}]}]}
        if inactive is not None:
            compose['inactive'] = inactive
        return self.write(compose)

    def expand(self, **params):
        response = self.client.get('/fhir/ValueSet/$expand', {'url': VS, **params})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['expansion']

    def validate(self, code, display=None):
        params = {'url': VS, 'system': CS, 'code': code, **({'display': display} if display else {})}
        response = self.client.get('/fhir/ValueSet/$validate-code', params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_expand_repeats_a_listed_codes_extensions_and_with_include_designations_its_designations(self):
        self.listed()

        expansion = self.expand(includeDesignations='true')
        entries = {item['code']: item for item in expansion['contains']}
        self.assertEqual(entries['A']['extension'], [DEPRECATED])  # only those an expansion repeats on a code
        self.assertEqual(entries['A']['display'], 'Display A')  # the concept's
        self.assertEqual(entries['A']['designation'][-1], GERMAN)  # after the concept's names
        self.assertEqual([item['value'] for item in entries['A']['designation']], ['Display A', GERMAN['value']])
        self.assertNotIn('extension', entries['B'])
        self.assertEqual([item['value'] for item in entries['B']['designation']], ['Display B'])

        entries = {item['code']: item for item in self.expand()['contains']}
        self.assertEqual(entries['A']['extension'], [DEPRECATED])
        self.assertNotIn('designation', entries['A'])

    def test_compose_inactive_false_leaves_an_inactive_code_out_whatever_active_only_says(self):
        self.listed(inactive=False)

        for params in ({}, {'activeOnly': 'false'}):
            with self.subTest(**params):
                expansion = self.expand(**params)
                self.assertEqual(sorted(item['code'] for item in expansion['contains']), ['A', 'B'])
                self.assertEqual(expansion['total'], 2)
        self.assertNotIn('activeOnly', [item['name'] for item in self.expand()['parameter']])
        self.assertFalse(value_of(self.validate('R'), 'result'))
        self.assertIn('None_of_the_provided_codes_are_in_the_value_set_one', message_ids(self.validate('R')))

    def test_without_compose_inactive_an_inactive_code_stays(self):
        for inactive in (None, True):
            with self.subTest(inactive=inactive):
                self.listed(inactive=inactive)
                self.assertEqual(sorted(item['code'] for item in self.expand()['contains']), ['A', 'B', 'R'])
                self.assertTrue(value_of(self.validate('R'), 'result'))
                Collection.objects.filter(user=self.user, mnemonic='listed').delete()

    def test_validate_code_takes_a_listed_designation_as_a_display_and_warns_of_a_code_it_marks_deprecated(self):
        self.listed()

        answer = self.validate('A', GERMAN['value'])
        self.assertTrue(value_of(answer, 'result'))
        self.assertEqual(value_of(answer, 'display'), 'Display A')
        self.assertIn('CONCEPT_DEPRECATED_IN_VALUESET', message_ids(answer))
        self.assertIn(f"in the value set {VS}|1 is marked with a status of deprecated", value_of(answer, 'message'))

        answer = self.validate('A', 'Something else')
        self.assertFalse(value_of(answer, 'result'))
        self.assertIn('Display_Name_for__should_be_one_of__instead_of', message_ids(answer))

        answer = self.validate('B', GERMAN['value'])  # listed without it: not B's
        self.assertFalse(value_of(answer, 'result'))
        self.assertNotIn('CONCEPT_DEPRECATED_IN_VALUESET', message_ids(self.validate('B')))

    def test_the_engine_reads_a_stored_value_sets_listed_entry_as_a_carried_ones(self):
        """A CodeableConcept of several codings is the engine's (core.fhir.workspace.membership.StoredMembership)"""
        self.listed()

        response = self.client.post('/fhir/ValueSet/$validate-code', {'resourceType': 'Parameters', 'parameter': [
            {'name': 'url', 'valueUri': VS},
            {'name': 'codeableConcept', 'valueCodeableConcept': {'coding': [
                {'system': CS, 'code': 'A', 'display': GERMAN['value']},
                {'system': 'http://example.org/fhir/CodeSystem/unknown', 'code': 'X'}]}}]}, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(value_of(response.data, 'result'), response.data)
        self.assertIn('CONCEPT_DEPRECATED_IN_VALUESET', message_ids(response.data))
        self.assertNotIn('Display_Name_for__should_be_one_of__instead_of', message_ids(response.data))

    def test_a_value_set_whose_codes_have_no_details_answers_as_before(self):
        self.write({'include': [{'system': CS, 'concept': [{'code': 'A'}]}]})

        entry = self.expand(includeDesignations='true')['contains'][0]
        self.assertNotIn('extension', entry)
        self.assertEqual([item['value'] for item in entry['designation']], ['Display A'])
        self.assertNotIn('CONCEPT_DEPRECATED_IN_VALUESET', message_ids(self.validate('A')))

    def test_each_include_s_entry_goes_with_the_version_it_names(self):
        """Two includes list A, one in each release, with their own designations: a member reported in one release
        has that include's, never the other's"""
        other = {'language': 'fr', 'value': 'Alpha en français'}
        self.write({'include': [{'system': CS, 'version': '1', 'concept': [{'code': 'A', 'designation': [GERMAN]}]},
                                {'system': CS, 'version': '2', 'concept': [{'code': 'A', 'designation': [other]}]}]})

        for entry in self.expand(includeDesignations='true')['contains']:
            values = [item['value'] for item in entry['designation']]
            expected, wrong = (GERMAN, other) if entry['version'] == '1' else (other, GERMAN)
            self.assertIn(expected['value'], values)
            self.assertNotIn(wrong['value'], values)

    def test_a_listed_designation_that_is_deprecated_is_no_longer_a_correct_display(self):
        self.write({'include': [{'system': CS, 'concept': [{'code': 'A', 'designation': [FORMER]}]}]})

        answer = self.validate('A', FORMER['value'])
        self.assertFalse(value_of(answer, 'result'))
        self.assertEqual(message_ids(answer), ['INACTIVE_DISPLAY_FOUND'])
        self.assertIn("'Former alpha' is no longer considered a correct display for code 'A'",
                      value_of(answer, 'message'))

    def test_a_carried_value_set_importing_it_presents_its_listed_entries(self):
        """The engine's $expand of a carried value set whose include imports the stored one, as a carried import's"""
        self.listed()

        response = self.client.post('/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
            {'name': 'includeDesignations', 'valueBoolean': True},
            {'name': 'valueSet', 'resource': {
                'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/importing', 'status': 'active',
                'compose': {'include': [{'valueSet': [VS]}]}}}]}, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        entries = {item['code']: item for item in response.data['expansion']['contains']}
        self.assertEqual(entries['A']['extension'], [DEPRECATED])
        self.assertIn(GERMAN['value'], [item['value'] for item in entries['A']['designation']])
        self.assertNotIn('extension', entries['B'])

    def test_the_engine_reads_a_value_sets_listed_entries_once(self):
        self.listed()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post('/fhir/ValueSet/$validate-code', {'resourceType': 'Parameters', 'parameter': [
                {'name': 'url', 'valueUri': VS},
                {'name': 'codeableConcept', 'valueCodeableConcept': {'coding': [
                    {'system': CS, 'code': 'A'}, {'system': CS, 'code': 'B'}]}}]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len([query for query in queries if 'concept_details' in query['sql'] and
                              'collection_references' in query['sql'] and 'SELECT' in query['sql']]), 1)

    def test_malformed_details_stored_are_left_out(self):
        version = self.write({'include': [{'system': CS, 'concept': [{'code': 'A', 'designation': [GERMAN]}]}]})
        CollectionReference.objects.filter(collection=version, code='A').update(
            concept_details={'designation': ['not an object', GERMAN], 'extension': ['not an object', DEPRECATED]})

        answer = self.validate('A', GERMAN['value'])
        self.assertTrue(value_of(answer, 'result'))
        self.assertIn('CONCEPT_DEPRECATED_IN_VALUESET', message_ids(answer))
        self.assertEqual(self.expand()['contains'][0]['extension'], [DEPRECATED])
        CollectionReference.objects.filter(collection=version, code='A').update(
            concept_details={'designation': [{'value': 'Local name', 'extension': ['legacy']}]})
        self.assertTrue(value_of(self.validate('A', 'Local name'), 'result'))
        for extension in ({'url': STANDARDS_STATUS}, [{'url': STANDARDS_STATUS, 'valueCode': {'not': 'a code'}}], True):
            CollectionReference.objects.filter(collection=version, code='A').update(
                concept_details={'designation': [{'value': 'Local name', 'extension': extension}]})
            self.assertTrue(value_of(self.validate('A', 'Local name'), 'result'))
            self.assertEqual(self.expand()['contains'][0]['code'], 'A')

    def test_an_active_listed_designation_counts_before_an_inactive_one_with_the_same_text(self):
        active = {'language': 'en-GB', 'value': FORMER['value']}
        self.write({'include': [{'system': CS, 'concept': [{'code': 'A', 'designation': [FORMER, active]}]}]})

        answer = self.validate('A', FORMER['value'])
        self.assertTrue(value_of(answer, 'result'))
        self.assertEqual(message_ids(answer), [])

    def test_an_entry_listed_for_one_release_is_not_another_release_s(self):
        """A lists a designation for release 1; release 2 is included whole: a member reported in 2 has none"""
        self.write({'include': [{'system': CS, 'version': '1', 'concept': [{'code': 'A', 'designation': [GERMAN]}]},
                                {'system': CS, 'version': '2'}]})

        for entry in self.expand(includeDesignations='true')['contains']:
            if entry['code'] == 'A':
                values = [item['value'] for item in entry['designation']]
                self.assertEqual(GERMAN['value'] in values, entry['version'] == '1')

    def test_an_include_intersecting_value_sets_gives_none_of_their_entries(self):
        """The first include intersects two stored value sets and holds nothing; the second imports one alone and
        holds A: A has the second's designation, not that of a value set in the intersection"""
        urls = {name: f'http://example.org/fhir/ValueSet/{name}' for name in ('one', 'other', 'last')}
        self.write({'include': [{'system': CS, 'concept': [
            {'code': 'A', 'designation': [{'language': 'de', 'value': 'Erste'}]}]}]}, 'one', urls['one'])
        self.write({'include': [{'system': CS, 'concept': [{'code': 'B'}]}]}, 'other', urls['other'])
        self.write({'include': [{'system': CS, 'concept': [
            {'code': 'A', 'designation': [{'language': 'de', 'value': 'Letzte'}]}]}]}, 'last', urls['last'])

        response = self.client.post('/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
            {'name': 'includeDesignations', 'valueBoolean': True},
            {'name': 'valueSet', 'resource': {
                'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/importing', 'status': 'active',
                'compose': {'include': [{'valueSet': [urls['one'], urls['other']]}, {'valueSet': [urls['last']]}]}}}]},
            format='json')

        self.assertEqual(response.status_code, 200, response.data)
        values = [item['value'] for entry in response.data['expansion']['contains'] if entry['code'] == 'A'
                  for item in entry.get('designation', [])]
        self.assertEqual((values.count('Letzte'), values.count('Erste')), (1, 0))

        self.write({'include': [{'system': CS, 'concept': [{'code': 'A'}, {'code': 'B'}]}]}, 'both', f'{VS}-both')
        response = self.client.post('/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
            {'name': 'includeDesignations', 'valueBoolean': True},
            {'name': 'valueSet', 'resource': {
                'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/intersecting', 'status': 'active',
                'compose': {'include': [{'valueSet': [urls['one'], f'{VS}-both']}]}}}]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        entries = {entry['code']: entry for entry in response.data['expansion']['contains']}
        self.assertEqual(list(entries), ['A'])  # an intersection holding A gives the entry of one that lists it
        self.assertIn('Erste', [item['value'] for item in entries['A']['designation']])

    def test_a_page_reads_no_more_for_more_members(self):
        """Whatever a source says of case, a page of more members costs no more queries"""
        self.listed()
        counts = []
        for count in ('1', '2'):  # R is left out
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(len(self.expand(count=count)['contains']), int(count))
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])

    def test_an_imports_entry_counts_only_for_a_member_it_holds(self):
        """Two stored value sets list R with their own designations; the first leaves R out (compose.inactive false):
        a carried value set importing both shows the second's"""
        first, second = 'http://example.org/fhir/ValueSet/first', 'http://example.org/fhir/ValueSet/second'
        self.write({'inactive': False, 'include': [
            {'system': CS, 'concept': [{'code': 'R', 'designation': [{'language': 'de', 'value': 'Erste'}]}]}]},
            'first', first)
        self.write({'include': [
            {'system': CS, 'concept': [{'code': 'R', 'designation': [{'language': 'de', 'value': 'Zweite'}]}]}]},
            'second', second)

        response = self.client.post('/fhir/ValueSet/$expand', {'resourceType': 'Parameters', 'parameter': [
            {'name': 'includeDesignations', 'valueBoolean': True},
            {'name': 'valueSet', 'resource': {
                'resourceType': 'ValueSet', 'url': 'http://example.org/fhir/ValueSet/importing', 'status': 'active',
                'compose': {'include': [{'valueSet': [first]}, {'valueSet': [second]}]}}}]}, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        values = [item['value'] for entry in response.data['expansion']['contains'] if entry['code'] == 'R'
                  for item in entry.get('designation', [])]
        self.assertIn('Zweite', values)
        self.assertNotIn('Erste', values)


class ListedEntryTest(SimpleTestCase):
    """core.fhir.ops.concepts.listed_entry: a member's entry by the version it's reported in, and its code's case"""
    LISTED = {(CS, 'abc'): [('1', {'code': 'abc', 'v': 1}), (None, {'code': 'abc', 'v': 'any'})],
              (CS, 'def'): [('1.x', {'code': 'def', 'v': '1.x'})]}

    def test_the_version_named_then_none_never_another(self):
        self.assertEqual(listed_entry(self.LISTED, CS, 'abc', '1')['v'], 1)
        self.assertEqual(listed_entry(self.LISTED, CS, 'abc', '2')['v'], 'any')
        self.assertEqual(listed_entry(self.LISTED, CS, 'def', '1.2')['v'], '1.x')
        self.assertIsNone(listed_entry(self.LISTED, CS, 'def', '2'))
        self.assertIsNone(listed_entry(self.LISTED, 'http://example.org/other', 'abc', '1'))

    def test_a_code_in_any_case_only_where_the_code_system_ignores_case(self):
        self.assertIsNone(listed_entry(self.LISTED, CS, 'ABC', '1'))
        self.assertEqual(listed_entry(self.LISTED, CS, 'ABC', '1', ignore_case=True)['v'], 1)

    def test_what_listed_concepts_gives_is_indexed_by_code_in_any_case(self):
        listed = Listed({(CS, 'ABC'): [('1', {'v': 'exact 1'})], (CS, 'abc'): [('2', {'v': 'folded 2'})],
                         (CS, 'other'): [(None, {'v': 'other'})]})
        self.assertEqual(listed.folded[(CS, 'abc')], [('ABC', [('1', {'v': 'exact 1'})]),
                                                     ('abc', [('2', {'v': 'folded 2'})])])
        self.assertEqual(listed_entry(listed, CS, 'Abc', '2', ignore_case=True)['v'], 'folded 2')

    def test_in_any_case_each_spellings_versions_count(self):
        listed = {(CS, 'ABC'): [('1', {'v': 'exact 1'})], (CS, 'abc'): [('2', {'v': 'folded 2'})]}
        self.assertEqual(listed_entry(listed, CS, 'ABC', '2', ignore_case=True)['v'], 'folded 2')
        self.assertEqual(listed_entry(listed, CS, 'ABC', '1', ignore_case=True)['v'], 'exact 1')
        self.assertIsNone(listed_entry(listed, CS, 'ABC', '2'))
