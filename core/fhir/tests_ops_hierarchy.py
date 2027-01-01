"""
The hierarchy of stored content in FHIR (core.fhir.hierarchy): $lookup's `property` (the code system's declared
properties, parent and child, definition, designation, `*`), and CodeSystem/$subsumes at the type and instance levels,
GET and POST, with codes or codings: equivalent, subsumes, subsumed-by and not-subsumed by the walk up, the IG's
errors, a walk cut at its limit too costly. OpenConceptLab/ocl_online#452.

The release holds version rows linked to each other, as LOINC 2.82's are on production:

    root ── code2 ── code2a ── code2aI
         │       │         └── multi
         │       ├── code2b ── multi
         │       └── retired (retired) ── code2r
         └── code1           code3 (no parent)
"""
from django.db import connection
from django.db.models import F
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory, ConceptDescriptionFactory
from core.fhir.hierarchy import ancestors, related
from core.fhir.ops.concepts import held_codes, locate_concept
from core.fhir.properties import CONCEPT_PROPERTIES
from core.fhir.tests_ops_lookup import OpsCorpusMixin
from core.fhir.tests_search import source
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.url_registry.tests_resolution import set_registry_toggle
from core.users.tests.factories import UserProfileFactory

SIMPLE = 'http://example.org/fhir/CodeSystem/simple'
PRIVATE = 'http://example.org/fhir/CodeSystem/private'
OTHER = 'http://example.org/fhir/CodeSystem/other'
PROPERTIES = [{'code': 'units', 'type': 'string', 'description': 'Units'}, {'code': 'is_set', 'type': 'boolean'}]
LINKS = {'code2': ['root'], 'code1': ['root'], 'code2a': ['code2'], 'code2b': ['code2'], 'retired': ['code2'],
         'code2aI': ['code2a'], 'multi': ['code2a', 'code2b'], 'code2r': ['retired']}


def release(version, heads, links):
    """Each HEAD concept's version row in the release (and not HEAD's), with its names and descriptions, linked as
    `links` says."""
    rows = {}
    for head in heads:
        row = ConceptFactory(parent=head.parent, mnemonic=head.mnemonic, version=f'{version.version}.{head.id}',
                             versioned_object=head, is_latest_version=False, retired=head.retired,
                             extras=head.extras, sources=[version])
        row.sources.remove(head.parent)  # HEAD holds the concept's own row, not an older release's
        for name in head.names.all():
            ConceptNameFactory(concept=row, name=name.name, locale=name.locale, locale_preferred=name.locale_preferred,
                               type=name.type)
        for description in head.descriptions.all():
            ConceptDescriptionFactory(concept=row, name=description.name, locale=description.locale)
        rows[head.mnemonic] = row
    for child, parents in links.items():
        if child in rows:
            rows[child].parent_concepts.add(*(rows[parent] for parent in parents if parent in rows))
    return rows


def head_concept(repository, code, retired=False, extras=None, definition=None):
    concept = ConceptFactory(parent=repository, mnemonic=code, retired=retired, extras=extras or {},
                             names=[ConceptNameFactory.build(name=f'Display {code}', locale='en', locale_preferred=True,
                                                             type='Fully-Specified')])
    if definition:
        ConceptDescriptionFactory(concept=concept, name=definition, locale='en')
    return concept


class HierarchyCorpusMixin:
    """HL7's simple code system: v1 with the tree above, v2 where code3 is code2's child; MOH's private one."""
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        set_registry_toggle(False)  # as in production
        cls.hl7, cls.moh = OrganizationFactory(mnemonic='HL7'), OrganizationFactory(mnemonic='MOH')
        cls.moh_member = UserProfileFactory(username='moh-member')
        cls.moh.members.add(cls.moh_member)
        cls.simple = source(cls.hl7, 'simple', canonical_url=SIMPLE, properties=PROPERTIES)
        cls.v1 = source(cls.hl7, 'simple', 'v1', released=True, canonical_url=SIMPLE, properties=PROPERTIES)
        cls.v2 = source(cls.hl7, 'simple', 'v2', released=True, canonical_url=SIMPLE, properties=PROPERTIES[:1])
        heads = [head_concept(cls.simple, code) for code in
                 ('root', 'code1', 'code2a', 'code2b', 'code2aI', 'multi', 'code2r', 'code3')]
        heads.append(head_concept(cls.simple, 'code2', extras={'units': 'mg', 'is_set': 1, 'ignored': 'x'},
                                  definition='My second code, with children'))
        heads.append(head_concept(cls.simple, 'retired', retired=True))
        cls.v1_rows = release(cls.v1, heads, LINKS)
        cls.v2_rows = release(cls.v2, heads, {**LINKS, 'code3': ['code2']})
        cls.other = source(cls.hl7, 'other', canonical_url=OTHER)
        cls.other_v1 = source(cls.hl7, 'other', 'v1', released=True, canonical_url=OTHER)
        release(cls.other_v1, [head_concept(cls.other, 'code2')], {})
        cls.private = source(cls.moh, 'private', canonical_url=PRIVATE, public_access=ACCESS_TYPE_NONE)
        cls.private_v1 = source(cls.moh, 'private', 'v1', released=True, canonical_url=PRIVATE,
                                public_access=ACCESS_TYPE_NONE)
        release(cls.private_v1, [head_concept(cls.private, 'p1'), head_concept(cls.private, 'p2')], {'p2': ['p1']})

    client_for = staticmethod(OpsCorpusMixin.client_for)
    get, post, assert_outcome = OpsCorpusMixin.get, OpsCorpusMixin.post, OpsCorpusMixin.assert_outcome
    by_name = staticmethod(OpsCorpusMixin.by_name)


def properties_of(response):
    """$lookup's property parameters as (code, value, description) triples."""
    triples = []
    for parameter in response.data['parameter']:
        if parameter['name'] == 'property':
            parts = {part['name']: next(value for key, value in part.items() if key != 'name')
                     for part in parameter['part']}
            triples.append((parts['code'], parts['value'], parts.get('description')))
    return triples


class LookupPropertyTest(HierarchyCorpusMixin, OCLTestCase):
    def lookup(self, **params):
        response = self.get('$lookup', system=SIMPLE, **params)
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def names(self, response):
        return [parameter['name'] for parameter in response.data['parameter']]

    def test_without_property_the_answer_is_as_before(self):
        response = self.lookup(code='code2')
        self.assertEqual(self.names(response),
                         ['name', 'version', 'display', 'code', 'system', 'abstract', 'designation', 'property'])
        self.assertEqual(properties_of(response), [('inactive', False, None)])

    def test_every_property(self):
        response = self.lookup(code='code2', property='*', version='v1')
        self.assertEqual(self.names(response), [
            'name', 'version', 'display', 'code', 'system', 'abstract', 'definition', 'designation',
            *['property'] * 10])
        self.assertEqual(self.by_name(response)['definition']['valueString'], 'My second code, with children')
        self.assertEqual(properties_of(response), [
            ('units', 'mg', None), ('is_set', True, None), ('conceptclass', 'Diagnosis', None),
            ('datatype', 'None', None), ('inactive', False, None), ('status', 'active', None),
            ('parent', 'root', 'Display root'),
            ('child', 'code2a', 'Display code2a'), ('child', 'code2b', 'Display code2b'),
            ('child', 'retired', 'Display retired')])

    def test_a_declared_standard_property_is_read_from_the_hierarchy_under_its_own_code(self):
        """LOINC declares parent (no uri); a declaration with a standard uri means that property whatever its code."""
        self.v1.properties = PROPERTIES + [
            {'code': 'parent', 'type': 'code'},
            {'code': 'narrower', 'type': 'code', 'uri': f'{CONCEPT_PROPERTIES}#child'}]
        self.v1.save()
        response = self.lookup(code='code2a', property='*', version='v1')
        self.assertEqual([item for item in properties_of(response) if item[0] in ('parent', 'narrower', 'child')], [
            ('parent', 'code2', 'Display code2'), ('narrower', 'code2aI', 'Display code2aI'),
            ('narrower', 'multi', 'Display multi')])

    def test_a_standard_property_the_source_declares_otherwise(self):
        """Declared with another type, a standard property has its own; inactive is OCL's retired flag, which a write
        sets, whatever the extras say; declared with another uri, its code isn't the hierarchy's too; declared under
        another code, OCL's own of that meaning isn't added."""
        self.v2.properties = [{'code': 'inactive', 'type': 'Coding'},
                              {'code': 'parent', 'type': 'string', 'uri': 'http://example.org/written-by'},
                              {'code': 'lifecycle', 'type': 'code', 'uri': f'{CONCEPT_PROPERTIES}#status'}]
        self.v2.save()
        Concept.objects.filter(id=self.v2_rows['code1'].id).update(
            extras={'inactive': True, 'parent': 'Ann', 'lifecycle': 'deprecated'})
        self.assertEqual(properties_of(self.lookup(code='code1', property=['inactive', 'parent', 'lifecycle'])),
                         [('inactive', False, None), ('parent', 'Ann', None), ('lifecycle', 'deprecated', None)])
        read = self.client_for().get(f'/fhir/CodeSystem/{self.v2.id}').data
        self.assertEqual(read['property'][0], {'code': 'inactive', 'type': 'boolean'})
        self.assertNotIn('status', [item['code'] for item in read['property']])
        code1 = next(concept for concept in read['concept'] if concept['code'] == 'code1')
        self.assertNotIn('inactive', [item['code'] for item in code1['property']])
        self.assertIn({'code': 'lifecycle', 'valueCode': 'deprecated'}, code1['property'])

    def test_the_properties_named(self):
        response = self.lookup(code='multi', property=['parent', 'x-unknown', 'inactive'])
        self.assertEqual(self.names(response),
                         ['name', 'version', 'display', 'code', 'system', 'property', 'property', 'property'])
        self.assertEqual(properties_of(response), [
            ('inactive', False, None), ('parent', 'code2a', 'Display code2a'), ('parent', 'code2b', 'Display code2b')])
        response = self.lookup(code='code1', property='x-unknown')
        self.assertEqual(self.names(response), ['name', 'version', 'display', 'code', 'system'])
        response = self.lookup(code='code2', property=['definition', 'designation'])
        self.assertEqual(self.names(response),
                         ['name', 'version', 'display', 'code', 'system', 'definition', 'designation'])
        response = self.lookup(code='code2', property='child')
        self.assertEqual([value for _, value, _ in properties_of(response)], ['code2a', 'code2b', 'code3', 'retired'])

    def test_a_retired_concept(self):
        response = self.lookup(code='retired', property=['inactive', 'status', 'child'])
        self.assertEqual(properties_of(response), [
            ('inactive', True, None), ('status', 'retired', None), ('child', 'code2r', 'Display code2r')])

    def test_the_version_named_not_the_latest(self):
        self.assertEqual(properties_of(self.lookup(code='code3', property='parent')),
                         [('parent', 'code2', 'Display code2')])
        response = self.lookup(code='code3', property=['parent', 'is_set'], version='v1')
        self.assertEqual(self.by_name(response)['version']['valueString'], 'v1')
        self.assertEqual(properties_of(response), [])
        # v2 doesn't declare is_set: its own declarations and values are v2's
        self.assertEqual(properties_of(self.lookup(code='code2', property='is_set')), [])
        self.assertEqual(properties_of(self.lookup(code='code2', property='is_set', version='v1')),
                         [('is_set', True, None)])

    def test_post_with_a_coding(self):
        response = self.post('$lookup', [
            {'name': 'coding', 'valueCoding': {'system': SIMPLE, 'code': 'code2a', 'version': 'v1'}},
            {'name': 'property', 'valueCode': 'parent'}, {'name': 'property', 'valueCode': 'child'}])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(properties_of(response), [
            ('parent', 'code2', 'Display code2'), ('child', 'code2aI', 'Display code2aI'),
            ('child', 'multi', 'Display multi')])
        response = self.post('$lookup', [
            {'name': 'system', 'valueUri': SIMPLE}, {'name': 'code', 'valueCode': 'code2'},
            {'name': 'property', 'valueInteger': 1}])
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')

    def test_more_parents_or_children_than_listed_are_too_costly_never_a_list_cut_short(self):
        with override_settings(FHIR_LOOKUP_RELATED_LIMIT=2):
            response = self.get('$lookup', system=SIMPLE, code='code2', property='child')
            self.assert_outcome(response, 422, 'too-costly', 'too-costly')
            self.assertEqual(len(properties_of(self.lookup(code='multi', property='parent'))), 2)  # within it

    def test_lang_x_asks_for_the_designations_in_that_language(self):
        ConceptNameFactory(concept=self.v2_rows['code2'], name='Affichage 2', locale='fr')
        response = self.lookup(code='code2', property=['lang.FR', 'parent'])
        self.assertEqual(self.names(response), ['name', 'version', 'display', 'code', 'system', 'designation',
                                                'property'])
        self.assertEqual(self.by_name(response)['designations'][0]['part'][-1],
                         {'name': 'value', 'valueString': 'Affichage 2'})
        self.assertEqual(len(self.by_name(self.lookup(code='code2', property='designation'))['designations']), 2)

    def test_the_definition_is_in_the_display_language_else_the_code_system_s_else_any(self):
        concept = self.v2_rows['code2']
        ConceptDescriptionFactory(concept=concept, name='Mon deuxième code', locale='fr')
        ConceptDescriptionFactory(concept=concept, name='Mi segundo código', locale='es')
        def definition(**params):
            return self.by_name(self.lookup(code='code2', property='definition', **params))['definition'][
                'valueString']
        self.assertEqual(definition(), 'My second code, with children')
        self.assertEqual(definition(displayLanguage='fr'), 'Mon deuxième code')
        self.simple.default_locale = self.v2.default_locale = 'es'
        self.v2.save()
        self.assertEqual(definition(), 'Mi segundo código')
        concept.descriptions.exclude(locale='fr').delete()
        self.assertEqual(definition(displayLanguage='de'), 'Mon deuxième code')  # any, past the preferred ones

    def test_a_parent_s_or_child_s_description_is_in_the_display_language_when_it_has_a_name_in_it(self):
        ConceptNameFactory(concept=self.v2_rows['code2a'], name='Affichage 2a', locale='fr')
        ConceptNameFactory(concept=self.v2_rows['root'], name='Ancienne racine', locale='fr', retired=True)
        ConceptNameFactory(concept=self.v2_rows['root'], name='Racine', locale='fr')

        def described(**params):
            return {code: description for _, code, description in properties_of(
                self.lookup(code='code2', property=['parent', 'child'], **params))}
        own = described()
        self.assertEqual((own['root'], own['code2a'], own['code2b']), ('Display root', 'Display code2a',
                                                                       'Display code2b'))
        self.assertEqual(described(displayLanguage='fr'), {**own, 'root': 'Racine', 'code2a': 'Affichage 2a'})
        self.assertEqual(described(displayLanguage='FR'), described(displayLanguage='fr'))
        self.assertEqual(described(displayLanguage='de'), own)

    def test_the_display_language_costs_no_query(self):
        def queries(**params):
            with CaptureQueriesContext(connection) as context:
                self.lookup(code='code2', property='child', **params)
            return len(context.captured_queries)
        self.assertEqual(queries(displayLanguage='fr'), queries())

    def test_a_status_the_source_declares_and_stores(self):
        self.v2.properties = PROPERTIES[:1] + [{'code': 'status', 'type': 'code'}]
        self.v2.save()
        Concept.objects.filter(id=self.v2_rows['code1'].id).update(extras={'status': 'deprecated'})
        self.assertEqual(properties_of(self.lookup(code='code1', property='status')), [('status', 'deprecated', None)])
        self.assertEqual(properties_of(self.lookup(code='code2', property='status')), [('status', 'active', None)])
        read = self.client_for().get(f'/fhir/CodeSystem/{self.v2.id}').data
        statuses = {concept['code']: [item for item in concept.get('property', []) if item['code'] == 'status']
                    for concept in read['concept']}
        self.assertEqual((statuses['code1'], statuses['code2'], statuses['retired']), (
            [{'code': 'status', 'valueCode': 'deprecated'}], [], [{'code': 'status', 'valueCode': 'retired'}]))

    def test_the_probe_reads_at_most_one_more_than_the_limit(self):
        """However wide the step, it's read with a limit, not fetched whole and cut after."""
        with override_settings(FHIR_LOOKUP_RELATED_LIMIT=1), CaptureQueriesContext(connection) as context:
            response = self.get('$lookup', system=SIMPLE, code='code2', property='child')
        self.assertEqual(response.status_code, 422)
        self.assertTrue(any('LIMIT 2' in query['sql'] for query in context.captured_queries))

    def test_a_fixed_number_of_queries_whatever_the_number_of_children(self):
        def queries(code):
            with CaptureQueriesContext(connection) as context:
                self.lookup(code=code, property='*')
            return len(context.captured_queries)
        self.assertEqual(queries('code2'), queries('code2a'))  # three children and two

    def test_children_are_read_only_as_far_as_their_code_and_display_need(self):
        """The rows' extras and comments, and retired names, aren't read; the display is still display_name's."""
        child = self.v2_rows['code2a']
        ConceptNameFactory(concept=child, name='Old 2a', locale='en', locale_preferred=True, retired=True)
        ConceptNameFactory(concept=child, name='Affichage 2a', locale='fr', locale_preferred=True)
        with CaptureQueriesContext(connection) as context:
            found = related(self.v2_rows['code2'], self.v2, 'child_concepts')
            shown = [(row.mnemonic, row.display_name) for row in found]
        self.assertEqual(len(context.captured_queries), 3)  # the probe, the rows, their names: nothing read again
        self.assertEqual(shown, [
            (row.mnemonic, row.display_name) for row in Concept.objects.filter(
                id__in=[row.id for row in found]).order_by('mnemonic')])
        self.assertEqual(dict(shown)['code2a'], 'Display code2a')
        self.assertNotIn('Old 2a', [name.name for row in found for name in row.names.all()])
        self.assertTrue({'extras', 'comment'} <= found[0].get_deferred_fields())


class HeldCodesTest(HierarchyCorpusMixin, OCLTestCase):
    def test_the_codes_found_together_are_those_found_one_by_one(self):
        """At HEAD and in a release; a code stored percent-encoded, a retired one, a deleted one; case ignored only
        where the code system says so"""
        release(self.v2, [head_concept(self.simple, 'A%26B')], {})
        Concept.objects.filter(mnemonic='code3').update(is_active=False)
        codes = ['code2', 'CODE2', 'A&B', 'a&b', 'A%26B', 'retired', 'code3', 'code2aI', 'nope', '', None]
        for version in (self.simple, self.v2):
            for case_sensitive in (True, False, None):
                version.case_sensitive = case_sensitive
                with self.subTest(version=version.version, case_sensitive=case_sensitive):
                    with self.assertNumQueries(1):
                        found = held_codes(version, codes)
                    self.assertEqual(found, {code for code in codes if code and locate_concept(version, code)})
                    self.assertEqual('a&b' in found, case_sensitive is False)
                    self.assertTrue({'code2', 'A&B', 'retired'} <= found)
        with self.assertNumQueries(0):
            self.assertEqual(held_codes(self.v2, []), set())


class SubsumesTest(HierarchyCorpusMixin, OCLTestCase):
    def outcome(self, code_a, code_b, **params):
        response = self.get('$subsumes', codeA=code_a, codeB=code_b, **{'system': SIMPLE, **params})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {'resourceType': 'Parameters', 'parameter': [
            {'name': 'outcome', 'valueCode': response.data['parameter'][0]['valueCode']}]})
        return response.data['parameter'][0]['valueCode']

    def test_outcomes(self):
        for code_a, code_b, expected in (
                ('code2', 'code2a', 'subsumes'), ('code2a', 'code2', 'subsumed-by'), ('code2', 'code2', 'equivalent'),
                ('root', 'code2aI', 'subsumes'), ('code2aI', 'root', 'subsumed-by'),
                ('code2a', 'code2b', 'not-subsumed'), ('code1', 'code2a', 'not-subsumed'),
                ('code3', 'code1', 'not-subsumed'), ('code3', 'code2', 'subsumed-by'),
                # several parents: each subsumes the code, and neither the other
                ('code2a', 'multi', 'subsumes'), ('code2b', 'multi', 'subsumes'), ('code2', 'multi', 'subsumes'),
                ('multi', 'code2b', 'subsumed-by'),
                # a retired concept is still in the hierarchy
                ('code2', 'code2r', 'subsumes'), ('retired', 'code2r', 'subsumes')):
            self.assertEqual(self.outcome(code_a, code_b), expected, (code_a, code_b))

    def test_the_version_named(self):
        self.assertEqual(self.outcome('code2', 'code3'), 'subsumes')
        self.assertEqual(self.outcome('code2', 'code3', version='v1'), 'not-subsumed')
        self.assertEqual(self.outcome('code2', 'code3', system=f'{SIMPLE}|v1'), 'not-subsumed')

    def test_codings_and_post(self):
        response = self.post('$subsumes', [
            {'name': 'codingA', 'valueCoding': {'system': SIMPLE, 'code': 'code2'}},
            {'name': 'codingB', 'valueCoding': {'system': SIMPLE, 'code': 'code2a', 'version': 'v1'}}])
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'subsumes'}])
        response = self.post('$subsumes', [
            {'name': 'system', 'valueUri': SIMPLE}, {'name': 'codeA', 'valueCode': 'code2a'},
            {'name': 'codingB', 'valueCoding': {'code': 'code2'}}])
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'subsumed-by'}])
        response = self.get('$subsumes', codingA=f'{SIMPLE}|code2b', codingB=f'{SIMPLE}|multi')
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'subsumes'}])
        response = self.get('$subsumes', system='/orgs/HL7/sources/simple/', codeA='code2', codeB='code2a')
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'subsumes'}])

    def test_the_instance_level(self):
        response = self.get(f'{self.v1.id}/$subsumes', codeA='code2', codeB='code3')
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'not-subsumed'}])
        response = self.get('simple/$subsumes', base='/orgs/HL7', codeA='code2', codeB='code3')
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'subsumes'}])
        response = self.post('simple/$subsumes', [
            {'name': 'codeA', 'valueCode': 'code2'}, {'name': 'codeB', 'valueCode': 'code3'},
            {'name': 'version', 'valueString': 'v1'}], base='/orgs/HL7')
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'not-subsumed'}])
        response = self.get(f'{self.v1.id}/$subsumes', system=OTHER, codeA='code2', codeB='code3')
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')
        self.assertEqual(response.data['issue'][0]['expression'], ['system'])
        response = self.get(f'{self.v1.id}/$subsumes', version='v2', codeA='code2', codeB='code3')
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')

    def test_an_unknown_code_names_the_code_the_code_system_and_the_input(self):
        for params, expression in (({'codeA': 'code9', 'codeB': 'code2'}, 'codeA'),
                                   ({'codeA': 'code2', 'codeB': 'code9'}, 'codeB'),
                                   ({'codingA': f'{SIMPLE}|code9', 'codingB': f'{SIMPLE}|code2'}, 'codingA')):
            response = self.get('$subsumes', **({'system': SIMPLE} if 'codeA' in params else {}), **params)
            self.assert_outcome(response, 404, 'code-invalid', 'invalid-code')
            issue = response.data['issue'][0]
            self.assertEqual(issue['expression'], [expression])
            self.assertIn('code9', issue['details']['text'])
            self.assertIn(SIMPLE, issue['details']['text'])
            self.assertEqual(issue['extension'][0]['valueString'], 'Unknown_Code_in_Version')

    def test_errors_in_the_request(self):
        for params in ({'codeA': 'code2', 'codeB': 'code2a'},
                       {'codingA': '|code2', 'codingB': '|code2a'}):
            response = self.get('$subsumes', **params)
            self.assert_outcome(response, 400, 'invalid', 'invalid-data')
            self.assertEqual(response.data['issue'][0]['extension'][0]['valueString'], 'SUBSUMPTION_NO_SYSTEM')
        response = self.get('$subsumes', system=SIMPLE, codeA='code2')
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')
        self.assertEqual(response.data['issue'][0]['expression'], ['codeB'])
        # two code systems, or two versions
        response = self.get('$subsumes', codingA=f'{SIMPLE}|code2', codingB=f'{OTHER}|code2')
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')
        self.assertEqual(response.data['issue'][0]['expression'], ['codingB'])
        response = self.post('$subsumes', [
            {'name': 'codingA', 'valueCoding': {'system': SIMPLE, 'code': 'code2', 'version': 'v1'}},
            {'name': 'codingB', 'valueCoding': {'system': SIMPLE, 'code': 'code2a', 'version': 'v2'}}])
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')
        # a code system that doesn't resolve, or that the caller isn't shown
        for params in ({'system': 'http://example.org/unknown'}, {'system': SIMPLE, 'version': 'v9'},
                       {'system': PRIVATE}):
            response = self.get('$subsumes', codeA='p1', codeB='p2', **params)
            self.assert_outcome(response, 422, 'not-found', 'not-found')
        response = self.get('$subsumes', base='/orgs/MOH', user=self.moh_member, system=PRIVATE, codeA='p1', codeB='p2')
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'subsumes'}])

    def test_a_link_to_an_older_row_of_a_parent_is_the_parent_s_row_in_the_release(self):
        """A child that still links to the row of its parent an older release holds (LOINC 2.81's shape): $cascade's
        step finds the release's own row of that parent."""
        self.v2_rows['code2b'].parent_concepts.set([self.v1_rows['code2']])
        self.assertEqual(self.outcome('code2', 'code2b'), 'subsumes')
        self.assertEqual(self.outcome('root', 'multi'), 'subsumes')
        response = self.get('$lookup', system=SIMPLE, code='code2b', property='parent')
        parents = [part for parameter in response.data['parameter'] if parameter['name'] == 'property'
                   for part in parameter['part'] if part['name'] == 'value']
        self.assertEqual(parents, [{'name': 'value', 'valueCode': 'code2'}])

    def test_a_release_holding_two_rows_of_a_code_lists_it_once(self):
        """Two rows of code2a in v2 (duplicate latest rows, as some imported releases have), one linking to code2."""
        duplicate = ConceptFactory(parent=self.simple, mnemonic='code2a', version='v2.dup', is_latest_version=False,
                                   versioned_object=self.v2_rows['code2a'].versioned_object, sources=[self.v2])
        duplicate.sources.remove(self.simple)
        response = self.get('$lookup', system=SIMPLE, code='code2', property='child')
        children = [part['valueCode'] for parameter in response.data['parameter'] if parameter['name'] == 'property'
                    for part in parameter['part'] if part['name'] == 'value']
        self.assertEqual(children, ['code2a', 'code2b', 'code3', 'retired'])
        duplicate.parent_concepts.add(self.v2_rows['code2'])  # both rows link: still once
        response = self.get('$lookup', system=SIMPLE, code='code2', property='child')
        self.assertEqual(len([parameter for parameter in response.data['parameter']
                              if parameter['name'] == 'property']), 4)
        response = self.get('$lookup', system=SIMPLE, code='code2aI', property='parent')
        self.assertEqual(len([parameter for parameter in response.data['parameter']
                              if parameter['name'] == 'property']), 1)

    def test_head_when_named(self):
        """At HEAD, links on a concept's own row or its latest version's (as a hierarchy repair leaves them)."""
        heads = {concept.mnemonic: concept for concept in Concept.objects.filter(
            parent=self.simple, id=F('versioned_object_id'))}
        heads['code2a'].parent_concepts.add(heads['code2'])
        heads['code2b'].get_latest_version().parent_concepts.add(heads['code2'].get_latest_version())
        self.assertEqual(self.outcome('code2', 'code2a', version='HEAD'), 'subsumes')
        self.assertEqual(self.outcome('code2', 'code2b', version='HEAD'), 'subsumes')
        self.assertEqual(self.outcome('code2', 'code1', version='HEAD'), 'not-subsumed')
        response = self.get('$lookup', system=SIMPLE, code='code2', version='HEAD', property='child')
        self.assertEqual(sorted(part['valueCode'] for parameter in response.data['parameter']
                                if parameter['name'] == 'property' for part in parameter['part']
                                if part['name'] == 'value'), ['code2a', 'code2b'])
        # a deleted latest row's links don't count
        Concept.objects.filter(id=heads['code2b'].get_latest_version().id).update(is_active=False)
        self.assertEqual(self.outcome('code2', 'code2b', version='HEAD'), 'not-subsumed')

    def test_mappings_are_not_the_hierarchy(self):
        MappingFactory(parent=self.simple, from_concept=self.v2_rows['code1'], to_concept=self.v2_rows['code3'],
                       map_type='Q-AND-A', sources=[self.v2])
        self.assertEqual(self.outcome('code1', 'code3'), 'not-subsumed')

    def test_a_walk_cut_before_the_answer_is_too_costly(self):
        with override_settings(FHIR_SUBSUMES_HIERARCHY_LIMIT=2):
            response = self.get('$subsumes', system=SIMPLE, codeA='root', codeB='code2aI')
            self.assert_outcome(response, 422, 'too-costly', 'too-costly')
            # the parent is found before the cut, in either direction
            self.assertEqual(self.outcome('code2a', 'code2aI'), 'subsumes')
            self.assertEqual(self.outcome('code2aI', 'code2a'), 'subsumed-by')

    def test_the_walk_up_shares_one_budget_across_its_levels(self):
        """One query a level, each reading at most what's left of the limit, plus one to show a cut; found ancestors
        are kept."""
        rows = self.v2_rows
        with override_settings(FHIR_SUBSUMES_HIERARCHY_LIMIT=3), CaptureQueriesContext(connection) as context:
            found, cut = ancestors(rows['code2aI'], self.v2)
        limits = [int(query['sql'].rsplit('LIMIT ', 1)[1]) for query in context.captured_queries
                  if 'DISTINCT ON' in query['sql']]
        self.assertEqual(limits, [3, 2, 1])
        self.assertTrue(cut)
        self.assertEqual(found, {rows[code].versioned_object_id for code in ('code2aI', 'code2a', 'code2')})

        with CaptureQueriesContext(connection) as context:  # multi's two parents are one level: one query
            found, cut = ancestors(rows['multi'], self.v2)
        self.assertEqual(len([query for query in context.captured_queries if 'DISTINCT ON' in query['sql']]), 4)
        self.assertEqual((len(found), cut), (5, False))

    def test_a_level_is_one_step_whatever_the_number_of_its_concepts(self):
        """Not one for each concept, joined in one query: that takes longer to plan with each concept of a level"""
        wide = [self.v2_rows['code3'], self.v2_rows['code2a'], self.v2_rows['code2b']]
        self.v2_rows['code2aI'].parent_concepts.set(wide)
        with CaptureQueriesContext(connection) as context:
            ancestors(self.v2_rows['code2aI'], self.v2)
        levels = [query['sql'] for query in context.captured_queries if 'DISTINCT ON' in query['sql']]
        self.assertEqual(len(levels), 4)  # from code2aI, from its 3 parents, from code2, from root
        self.assertEqual({sql.count('"concepts_hierarchicalconcepts" ') for sql in levels},
                         {levels[0].count('"concepts_hierarchicalconcepts" ')})
        self.assertEqual({sql.count('INNER JOIN') for sql in levels}, {levels[0].count('INNER JOIN')})

    def one_step_at_a_time(self, concept, version):
        """The concept and its ancestors, following $cascade's step from each concept on its own"""
        found, pending = {concept.versioned_object_id}, [concept]
        while pending:
            for parent in pending.pop().get_hierarchy_queryset('parent_concepts', version, {'sources': version}):
                if parent.versioned_object_id not in found:
                    found.add(parent.versioned_object_id)
                    pending.append(parent)
        return found

    def test_the_walk_up_finds_what_each_concept_s_own_step_does(self):
        """In every release and at HEAD, whichever rows the links name"""
        rows1, rows2 = self.v1_rows, self.v2_rows
        # v3 shares v2's rows but has its own of code2a, code2 and code3, linked otherwise
        version3 = source(self.hl7, 'simple', 'v3', released=True, canonical_url=SIMPLE, properties=PROPERTIES)
        rows3 = release(version3, [rows2[code].versioned_object for code in ('code2a', 'code2', 'code3')], {
            'code2a': ['code3'], 'code3': ['code2']})
        for code, row in rows2.items():
            if code not in rows3:
                row.sources.add(version3)
        rows2['code2b'].parent_concepts.add(rows1['code2'])  # to an older row of the parent
        rows1['code2b'].parent_concepts.set([rows2['code2']])  # to a newer one
        rows1['code1'].parent_concepts.set([rows3['code3']])
        rows2['multi'].parent_concepts.add(rows3['code3'])
        duplicate = ConceptFactory(parent=self.simple, mnemonic='code2a', version='v2.dup', is_latest_version=False,
                                   versioned_object=rows2['code2a'].versioned_object, sources=[self.v2])
        duplicate.sources.remove(self.simple)
        duplicate.parent_concepts.add(rows2['code1'])  # which only this row leads to
        rows2['root'].parent_concepts.add(rows2['code2r'])  # a loop
        heads = {concept.mnemonic: concept for concept in Concept.objects.filter(
            parent=self.simple, id=F('versioned_object_id'))}
        heads['multi'].parent_concepts.add(heads['code2a'], heads['retired'])
        heads['code2a'].get_latest_version().parent_concepts.add(heads['code2'].get_latest_version())
        heads['retired'].parent_concepts.add(rows2['code1'])

        expected = {}
        for version, rows in ((self.v1, rows1), (self.v2, rows2), (version3, {**rows2, **rows3}), (self.simple, heads),
                              (self.private_v1, {row.mnemonic: row for row in self.private_v1.concepts.all()})):
            codes = dict(Concept.objects.filter(parent_id=next(iter(rows.values())).parent_id).values_list(
                'versioned_object_id', 'mnemonic'))
            for code, row in rows.items():
                found, cut = ancestors(Concept.objects.get(id=row.id), version)
                with self.subTest(version=version.uri, code=code):
                    self.assertFalse(cut)
                    self.assertEqual(found, self.one_step_at_a_time(Concept.objects.get(id=row.id), version))
                expected[(version.version, code)] = {codes[id_] for id_ in found} - {code}
        self.assertEqual(expected[('v1', 'code2b')], {'code2', 'root'})
        self.assertEqual(expected[('v1', 'code1')], {'code3'})
        self.assertEqual(expected[('v3', 'code2a')], {'code3', 'code2'})
        self.assertEqual(expected[('HEAD', 'multi')], {'code2a', 'code2', 'retired', 'code1'})
        self.assertEqual(expected[('v2', 'code2aI')], {'code2a', 'code2', 'root', 'retired', 'code2r', 'code1'})

    def test_the_walk_up_at_head_is_a_query_a_level(self):
        """At HEAD each concept's latest version is read with its level, not a query a concept."""
        heads = {concept.mnemonic: concept for concept in Concept.objects.filter(
            parent=self.simple, id=F('versioned_object_id'))}
        for child, parents in LINKS.items():
            if child != 'code2':
                heads[child].parent_concepts.add(*(heads[parent] for parent in parents))
        heads['code2'].get_latest_version().parent_concepts.add(heads['root'])  # on its latest version only
        with CaptureQueriesContext(connection) as context:
            found, cut = ancestors(heads['multi'], self.simple)
        self.assertEqual(found, {heads[code].id for code in ('multi', 'code2a', 'code2b', 'code2', 'root')})
        self.assertFalse(cut)
        self.assertEqual(len(context.captured_queries), 5)  # the first concept's latest version, then 4 levels

    def test_the_last_place_goes_to_the_first_concept_across_a_level(self):
        """multi's parents code2a and code2b lead to code2 and code1: with room for one of them, it's the first by
        concept across the level (code1), whichever branch leads to it."""
        self.v2_rows['code2b'].parent_concepts.add(self.v2_rows['code1'])
        with override_settings(FHIR_SUBSUMES_HIERARCHY_LIMIT=4):
            self.assertEqual(self.outcome('code1', 'multi'), 'subsumes')
            response = self.get('$subsumes', system=SIMPLE, codeA='code2', codeB='multi')
            self.assert_outcome(response, 422, 'too-costly', 'too-costly')

    def test_rows_of_one_parent_don_t_fill_a_probe(self):
        """A release holding four rows of one parent: each parent is read once, so the other isn't crowded out."""
        for index in range(3):
            ConceptFactory(parent=self.simple, mnemonic='code2a', version=f'v2.dup{index}', is_latest_version=False,
                           versioned_object=self.v2_rows['code2a'].versioned_object, sources=[self.v2])
        with override_settings(FHIR_SUBSUMES_HIERARCHY_LIMIT=3):
            self.assertEqual(self.outcome('code2b', 'multi'), 'subsumes')
            self.assertEqual(self.outcome('code2a', 'multi'), 'subsumes')

    def test_a_code_system_that_says_it_is_not_case_sensitive(self):
        self.assertEqual(self.get('$subsumes', system=SIMPLE, codeA='CODE2', codeB='code2').status_code, 404)
        self.v2.case_sensitive = False
        self.v2.save()
        self.assertEqual(self.outcome('CODE2', 'code2'), 'equivalent')
        self.assertEqual(self.outcome('CODE2', 'CODE2A'), 'subsumes')

    def test_an_unknown_code_of_a_code_system_without_a_canonical_names_its_path(self):
        bare = source(self.hl7, 'bare', canonical_url=None)
        bare_v1 = source(self.hl7, 'bare', 'v1', released=True, canonical_url=None)
        release(bare_v1, [head_concept(bare, 'b1')], {})
        response = self.get(f'{bare_v1.id}/$subsumes', codeA='b1', codeB='nope')
        self.assert_outcome(response, 404, 'code-invalid', 'invalid-code')
        self.assertIn(bare_v1.uri, response.data['issue'][0]['details']['text'])

    def test_a_version_in_a_system_must_be_the_instance_s(self):
        response = self.get(f'{self.v2.id}/$subsumes', system=f'{SIMPLE}|v1', codeA='code2', codeB='code3')
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')
        # an OCL path names its version too
        response = self.get('simple/$subsumes', base='/orgs/HL7', system='/orgs/HL7/sources/simple/v1/', codeA='code2',
                            codeB='code3')
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'not-subsumed'}])
        response = self.get(f'{self.v2.id}/$subsumes', system=f'{SIMPLE}|v2', codeA='code2', codeB='code3')
        self.assertEqual(response.data['parameter'], [{'name': 'outcome', 'valueCode': 'subsumes'}])

    def test_the_capability_statement_declares_it(self):
        resource = next(item for item in self.client_for().get('/fhir/metadata').data['rest'][0]['resource']
                        if item['type'] == 'CodeSystem')
        self.assertIn({'name': 'subsumes', 'definition': 'http://hl7.org/fhir/OperationDefinition/CodeSystem-subsumes'},
                      resource['operation'])
