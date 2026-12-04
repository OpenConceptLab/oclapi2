"""
Code system supplements a request carries, through the FHIR endpoints: $lookup, $expand and $validate-code apply those
the request names (useSupplement), those a value set declares (valueset-supplement) and the global ones it carries,
presenting OCL's merged concept (core.fhir.engine.supplemented). OpenConceptLab/ocl_issues#3036.
"""
import json

from django.utils import timezone
from rest_framework.test import APIClient

from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.engine.r4 import EXT_CONTAINS_PROPERTY
from core.fhir.engine.supplemented import SupplementedCodeSystem
from core.fhir.tests_ops_hierarchy import HierarchyCorpusMixin, SIMPLE as STORED_SIMPLE

COLOURS = 'http://example.org/fhir/CodeSystem/colours'
COLOURS_ALL = 'http://example.org/fhir/ValueSet/colours-all'
SD = 'http://hl7.org/fhir/StructureDefinition'
GLOBAL = {'url': f'{SD}/codesystem-supplement-global', 'valueBoolean': True}
MESSAGE_ID = f'{SD}/operationoutcome-message-id'


def colours(version='1.0.0'):
    """A small code system in English: red (with dark red under it) and blue, which has a German name of its own."""
    return {'resourceType': 'CodeSystem', 'url': COLOURS, 'version': version, 'name': 'Colours', 'status': 'active',
            'language': 'en', 'caseSensitive': True, 'hierarchyMeaning': 'is-a', 'content': 'complete',
            'concept': [
                {'code': 'red', 'display': 'Red', 'concept': [{'code': 'dark-red', 'display': 'Dark red'}]},
                {'code': 'blue', 'display': 'Blue', 'designation': [{'language': 'de', 'value': 'Blau (eigen)'}]}]}


def pack(name, names, version='1.0.0', supplements=COLOURS, extension=None, **concept_items):
    """A supplement to the colours: {code: [(language, value)]} as designations (language None: none stated); and for
    each code in concept_items, more of the concept (its extensions, a display)."""
    concepts = [{'code': code, 'designation': [
        {**({'language': tag} if tag else {}), 'value': value} for tag, value in values]}
        for code, values in names.items()]
    for concept in concepts:
        concept.update(concept_items.get(concept['code'].replace('-', '_'), {}))
    found = {'resourceType': 'CodeSystem', 'url': f'http://example.org/fhir/CodeSystem/{name}', 'version': version,
             'name': name, 'status': 'active', 'content': 'supplement', 'supplements': supplements,
             'concept': concepts}
    if extension:
        found['extension'] = extension
    return found


def value_set(url=COLOURS_ALL, extension=None, include=None):
    found = {'resourceType': 'ValueSet', 'url': url, 'version': '1', 'status': 'active',
             'compose': {'include': [include or {'system': COLOURS}]}}
    if extension:
        found['extension'] = extension
    return found


def declares(*canonicals):
    return [{'url': f'{SD}/valueset-supplement', 'valueCanonical': canonical} for canonical in canonicals]


def carried(*resources):
    return [{'name': 'tx-resource', 'resource': resource} for resource in resources]


def parameter(name, **value):
    return {'name': name, **value}


GERMAN = pack('colours-de', {'red': [('de', 'Rot')], 'blue': [('de', 'Blau')]}, extension=[GLOBAL])
DUTCH = pack('colours-nl', {'red': [('nl', 'Rood')]})


class Helpers:
    """Posting to the FHIR endpoints, and reading their answers"""

    def post(self, operation, parameters, resource='CodeSystem'):
        return APIClient().post(f'/fhir/{resource}/{operation}', json.dumps(
            {'resourceType': 'Parameters', 'parameter': parameters}), content_type='application/fhir+json')

    @staticmethod
    def by_name(response):
        """A Parameters answer's parameters: {name: parameter}, its designations in `designations`"""
        found = {}
        for item in response.data['parameter']:
            if item['name'] == 'designation':
                found.setdefault('designations', []).append(item)
            else:
                found[item['name']] = item
        return found

    def messages(self, response):
        """The message ids of an OperationOutcome's issues"""
        self.assertEqual(response.data['resourceType'], 'OperationOutcome', response.data)
        return [ext['valueString'] for issue in response.data['issue'] for ext in issue.get('extension') or []
                if ext['url'] == MESSAGE_ID]

    def designations(self, response):
        """$lookup's designations: [{part name: its value}]"""
        return [{part['name']: next(value for key, value in part.items() if key.startswith('value'))
                 for part in item['part']} for item in self.by_name(response).get('designations', [])]

    def used(self, response, kind='valueCanonical'):
        """The used-supplement canonicals of a $lookup answer or an expansion"""
        items = response.data['parameter'] if 'parameter' in response.data else \
            response.data['expansion']['parameter']
        return [item[kind] for item in items if item['name'] == 'used-supplement']

    def expand(self, *inputs, resources=(colours(), GERMAN, DUTCH, value_set())):
        return self.post('$expand', [*carried(*resources), *inputs], resource='ValueSet')

    def validate(self, *inputs, resources=(colours(), GERMAN, DUTCH, value_set()), resource='ValueSet'):
        return self.post('$validate-code', [*carried(*resources), *inputs], resource=resource)

    def displays(self, response):
        """{code: display} of an expansion's codes, however nested"""
        self.assertEqual(response.status_code, 200, response.data)
        found, pending = {}, list(response.data['expansion']['contains'])
        while pending:
            item = pending.pop(0)
            found[item['code']] = item.get('display')
            pending += item.get('contains', [])
        return found


class SupplementsTest(Helpers, HierarchyCorpusMixin, OCLTestCase):
    def lookup(self, code, *inputs, resources=(colours(), GERMAN, DUTCH)):
        return self.post('$lookup', [*carried(*resources), parameter('system', valueUri=COLOURS),
                                     parameter('code', valueCode=code), *inputs])

    # --- named (useSupplement) ---
    def test_lookup_lists_a_named_supplement_s_designations_with_their_source(self):
        response = self.lookup('red', parameter('useSupplement', valueCanonical=DUTCH['url']))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn({'language': 'nl', 'source': f"{DUTCH['url']}|1.0.0", 'value': 'Rood'},
                      self.designations(response))
        self.assertEqual(self.used(response), [f"{GERMAN['url']}|1.0.0", f"{DUTCH['url']}|1.0.0"])  # in order

    def test_a_supplement_that_is_not_named_or_global_does_not_apply(self):
        response = self.lookup('red', parameter('displayLanguage', valueCode='nl'))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Red')
        self.assertNotIn('Rood', [item['value'] for item in self.designations(response)])
        self.assertEqual(self.used(response), [f"{GERMAN['url']}|1.0.0"])

    def test_a_named_supplement_that_can_t_be_found_is_missing(self):
        for missing in ('http://example.org/fhir/CodeSystem/none-such', COLOURS):  # unknown; not a supplement
            response = self.lookup('red', parameter('useSupplement', valueCanonical=missing))
            self.assertEqual(response.status_code // 100, 4, response.data)
            self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])
            response = self.expand(parameter('url', valueUri=COLOURS_ALL),
                                   parameter('useSupplement', valueCanonical=missing))
            self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])

    def test_the_version_named_wins_over_a_newer_one(self):
        older = pack('colours-fr', {'red': [('fr', 'Rouge (ancien)')]}, version='0.9.0')
        newer = pack('colours-fr', {'red': [('fr', 'Rouge')]}, version='1.0.0')
        resources = (colours(), older, newer, value_set(extension=declares(newer['url'])))
        response = self.expand(parameter('url', valueUri=COLOURS_ALL), parameter('displayLanguage', valueCode='fr'),
                               resources=resources)
        self.assertEqual(self.displays(response)['red'], 'Rouge')
        self.assertIn(f"{newer['url']}|1.0.0", self.used(response, 'valueUri'))
        response = self.expand(parameter('url', valueUri=COLOURS_ALL), parameter('displayLanguage', valueCode='fr'),
                               parameter('useSupplement', valueCanonical=f"{older['url']}|0.9.0"),
                               resources=resources)
        self.assertEqual(self.displays(response)['red'], 'Rouge (ancien)')
        self.assertIn(f"{older['url']}|0.9.0", self.used(response, 'valueUri'))
        self.assertNotIn(f"{newer['url']}|1.0.0", self.used(response, 'valueUri'))

    # --- global language packs ---
    def test_a_global_pack_applies_without_being_named(self):
        response = self.lookup('red', parameter('displayLanguage', valueCode='de'))
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Rot')
        response = self.expand(parameter('url', valueUri=COLOURS_ALL), parameter('displayLanguage', valueCode='de'))
        self.assertEqual(self.displays(response), {'red': 'Rot', 'dark-red': 'Dark red', 'blue': 'Blau (eigen)'})
        self.assertEqual(self.used(response, 'valueUri'), [f"{GERMAN['url']}|1.0.0"])

    def test_the_code_system_s_own_name_wins_the_display_and_the_pack_s_stays_valid(self):
        coding = {'system': COLOURS, 'code': 'blue', 'display': 'Blau'}
        response = self.validate(parameter('url', valueUri=COLOURS_ALL), parameter('displayLanguage', valueCode='de'),
                                 parameter('coding', valueCoding=coding))
        answer = self.by_name(response)
        self.assertEqual((answer['result']['valueBoolean'], answer['display']['valueString']), (True, 'Blau (eigen)'))

    def test_a_pack_pinned_to_another_version_doesn_t_apply_and_can_t_be_required(self):
        french = pack('colours-fr', {'red': [('fr', 'Rouge')]}, supplements=f'{COLOURS}|0.9.0', extension=[GLOBAL])
        resources = (colours(), french, value_set())
        response = self.expand(parameter('url', valueUri=COLOURS_ALL), parameter('displayLanguage', valueCode='fr'),
                               resources=resources)
        self.assertEqual(self.displays(response)['red'], 'Red')
        self.assertEqual(self.used(response, 'valueUri'), [])
        response = self.expand(parameter('url', valueUri=COLOURS_ALL), parameter('displayLanguage', valueCode='fr'),
                               parameter('useSupplement', valueCanonical=french['url']), resources=resources)
        self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])

    # --- declared (valueset-supplement) ---
    def test_a_value_set_s_declared_supplement_applies_to_its_codes(self):
        labelled = pack('colours-labels', {'red': [('nl', 'Rood')]}, red={'extension': [
            {'url': f'{SD}/codesystem-label', 'valueString': 'a.'}, {'url': f'{SD}/itemWeight', 'valueDecimal': 1.5},
            {'url': f'{SD}/rendering-style', 'valueString': 'color: red'}]})
        declaring = value_set(extension=declares(labelled['url']))
        response = self.expand(parameter('url', valueUri=COLOURS_ALL),
                               parameter('includeDesignations', valueBoolean=True),
                               parameter('excludeNested', valueBoolean=True),
                               resources=(colours(), labelled, declaring))
        self.assertEqual(response.status_code, 200, response.data)
        red = next(item for item in response.data['expansion']['contains'] if item['code'] == 'red')
        self.assertIn({'language': 'nl', 'value': 'Rood'}, red['designation'])
        self.assertIn({'url': f'{SD}/rendering-style', 'valueString': 'color: red'}, red['extension'])
        properties = {part[0]['valueCode']: part[1] for part in (
            item['extension'] for item in red['extension'] if item['url'] == EXT_CONTAINS_PROPERTY)}
        self.assertEqual(properties['label'], {'url': 'value', 'valueString': 'a.'})
        self.assertEqual(properties['weight'], {'url': 'value', 'valueDecimal': 1.5})
        self.assertEqual(self.used(response, 'valueUri'), [f"{labelled['url']}|1.0.0"])

    def test_a_declared_supplement_that_can_t_be_found_is_missing_for_its_importer_too(self):
        missing = declares('http://example.org/fhir/CodeSystem/none-such')
        importer = value_set('http://example.org/fhir/ValueSet/importer', include={'valueSet': [COLOURS_ALL]})
        for resources, url in (((colours(), value_set(extension=missing)), COLOURS_ALL),
                               ((colours(), value_set(extension=missing), importer), importer['url'])):
            response = self.expand(parameter('url', valueUri=url), resources=resources)
            self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])
            response = self.validate(parameter('url', valueUri=url),
                                     parameter('coding', valueCoding={'system': COLOURS, 'code': 'red'}),
                                     resources=resources)
            self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])

    def test_include_definition_repeats_the_value_set_s_extensions(self):
        declaring = value_set(extension=declares(DUTCH['url']))
        resources = (colours(), DUTCH, declaring)
        response = self.expand(parameter('url', valueUri=COLOURS_ALL),
                               parameter('includeDefinition', valueBoolean=True), resources=resources)
        self.assertEqual(response.data['extension'], declaring['extension'])
        response = self.expand(parameter('url', valueUri=COLOURS_ALL), resources=(colours(), DUTCH, declaring))
        self.assertNotIn('extension', response.data)

    def test_a_supplement_named_must_apply_to_the_version_a_coding_is_checked_in(self):
        later = pack('colours-later', {'red': [('nl', 'Rood')]}, supplements=f'{COLOURS}|2.0.0')
        resources = (colours('1.0.0'), colours('2.0.0'), later, value_set())

        def validate(version):
            coding = {'system': COLOURS, 'code': 'red', 'version': version}
            return self.validate(parameter('url', valueUri=COLOURS_ALL), parameter('coding', valueCoding=coding),
                                 parameter('useSupplement', valueCanonical=later['url']), resources=resources)
        self.assertEqual(self.by_name(validate('2.0.0'))['result']['valueBoolean'], True)
        self.assertEqual(self.messages(validate('1.0.0')), ['VALUESET_SUPPLEMENT_MISSING'])

    def test_a_wildcard_coding_version_counts_only_the_release_it_s_checked_in(self):
        later = pack('colours-later', {'red': [('nl', 'Rood')]}, supplements=f'{COLOURS}|1.1.0')
        first = value_set(include={'system': COLOURS, 'version': '1.0.0'})
        response = self.validate(parameter('url', valueUri=COLOURS_ALL),
                                 parameter('coding', valueCoding={'system': COLOURS, 'code': 'red', 'version': '1.x'}),
                                 parameter('useSupplement', valueCanonical=later['url']),
                                 resources=(colours('1.0.0'), colours('1.1.0'), later, first))
        self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])

    def test_an_imported_value_set_evaluated_at_a_coding_s_version_has_its_supplement_there(self):
        first = pack('colours-first', {'red': [('nl', 'Rood')]}, supplements=f'{COLOURS}|1.0.0')
        child = value_set('http://example.org/fhir/ValueSet/child', extension=declares(first['url']))
        parent = value_set('http://example.org/fhir/ValueSet/parent', include={'valueSet': [child['url']]})
        coding = {'system': COLOURS, 'code': 'red', 'version': '1.0.0'}
        response = self.validate(parameter('url', valueUri=parent['url']), parameter('coding', valueCoding=coding),
                                 resources=(colours('1.0.0'), colours('2.0.0'), first, child, parent))
        self.assertEqual(self.by_name(response)['result']['valueBoolean'], True)

    def test_a_named_supplement_an_import_filters_with_applies_though_nothing_is_selected(self):
        toned = pack('colours-tones', {'red': [('nl', 'Rood')]},
                     red={'property': [{'code': 'tone', 'valueString': 'warm'}]})
        toned['property'] = [{'code': 'tone', 'uri': 'http://example.org/fhir/tone', 'type': 'string'}]
        child = value_set('http://example.org/fhir/ValueSet/cold', include={
            'system': COLOURS, 'filter': [{'property': 'tone', 'op': '=', 'value': 'cold'}]})
        parent = value_set('http://example.org/fhir/ValueSet/parent', include={'valueSet': [child['url']]})
        response = self.expand(parameter('url', valueUri=parent['url']),
                               parameter('useSupplement', valueCanonical=toned['url']),
                               resources=(colours(), toned, child, parent))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotIn('contains', response.data['expansion'])

    def test_a_missing_supplement_is_the_error_a_filter_on_its_property_gives(self):
        missing = value_set(extension=declares('http://example.org/fhir/CodeSystem/none-such'), include={
            'system': COLOURS, 'filter': [{'property': 'tone', 'op': '=', 'value': 'warm'}]})
        response = self.expand(parameter('url', valueUri=COLOURS_ALL), resources=(colours(), missing))
        self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])
        response = self.validate(parameter('url', valueUri=COLOURS_ALL),
                                 parameter('coding', valueCoding={'system': COLOURS, 'code': 'red'}),
                                 resources=(colours(), missing))
        self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])

    def test_a_value_set_of_imports_alone_has_its_declared_supplement_checked(self):
        leaf = value_set('http://example.org/fhir/ValueSet/leaf')
        middle = value_set('http://example.org/fhir/ValueSet/middle', include={'valueSet': [leaf['url']]},
                           extension=declares('http://example.org/fhir/CodeSystem/none-such'))
        parent = value_set('http://example.org/fhir/ValueSet/parent', include={'valueSet': [middle['url']]})
        resources = (colours(), leaf, middle, parent)
        response = self.validate(parameter('url', valueUri=parent['url']),
                                 parameter('coding', valueCoding={'system': COLOURS, 'code': 'red'}),
                                 resources=resources)
        self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])
        response = self.expand(parameter('url', valueUri=parent['url']), resources=resources)
        self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])

    def test_a_value_set_not_needed_for_a_coding_isn_t_given_another_branch_s_versions(self):
        named = pack('colours-named', {'red': [('nl', 'Rood')]})
        shared = value_set('http://example.org/fhir/ValueSet/shared')
        shared['compose']['include'].append({'system': SHAPES})
        restricted = value_set('http://example.org/fhir/ValueSet/restricted', extension=declares(named['url']),
                               include={'system': COLOURS, 'valueSet': [shared['url']]})
        parent = value_set('http://example.org/fhir/ValueSet/parent', include={'valueSet': [shared['url']]})
        parent['compose']['include'].append({'valueSet': [restricted['url']]})
        response = self.validate(parameter('url', valueUri=parent['url']),
                                 parameter('coding', valueCoding={'system': SHAPES, 'code': 'circle'}),
                                 resources=(colours(), shapes(), named, shared, restricted, parent))
        self.assertEqual(self.by_name(response)['result']['valueBoolean'], True)

    def test_a_value_set_of_imports_alone_counts_the_release_its_import_was_evaluated_at(self):
        first = pack('colours-first', {'red': [('nl', 'Rood')]}, supplements=f'{COLOURS}|1.0.0')
        leaf = value_set('http://example.org/fhir/ValueSet/leaf')
        middle = value_set('http://example.org/fhir/ValueSet/middle', include={'valueSet': [leaf['url']]},
                           extension=declares(first['url']))
        parent = value_set('http://example.org/fhir/ValueSet/parent', include={'valueSet': [middle['url']]})
        coding = {'system': COLOURS, 'code': 'red', 'version': '1.0.0'}
        response = self.validate(parameter('url', valueUri=parent['url']), parameter('coding', valueCoding=coding),
                                 resources=(colours('1.0.0'), colours('2.0.0'), first, leaf, middle, parent))
        self.assertEqual(self.by_name(response)['result']['valueBoolean'], True)

    def test_an_imported_value_set_s_declared_supplement_must_apply_to_its_own_definition(self):
        later = pack('colours-later', {'red': [('nl', 'Rood')]}, supplements=f'{COLOURS}|2.0.0')
        child = value_set('http://example.org/fhir/ValueSet/child', extension=declares(later['url']),
                          include={'system': COLOURS, 'version': '1.0.0'})
        parent = value_set('http://example.org/fhir/ValueSet/parent', include={'valueSet': [child['url']]})
        parent['compose']['include'].append({'system': COLOURS, 'version': '2.0.0'})
        resources = (colours('1.0.0'), colours('2.0.0'), later, child, parent)
        response = self.expand(parameter('url', valueUri=parent['url']), resources=resources)
        self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])
        response = self.validate(parameter('url', valueUri=parent['url']),
                                 parameter('coding', valueCoding={'system': COLOURS, 'code': 'red'}),
                                 resources=resources)
        self.assertEqual(self.messages(response), ['VALUESET_SUPPLEMENT_MISSING'])

    def test_an_imported_value_set_s_supplement_that_selects_its_codes_is_used(self):
        toned = pack('colours-tones', {'red': [('nl', 'Rood')]},
                     red={'property': [{'code': 'tone', 'valueString': 'warm'}]})
        toned['property'] = [{'code': 'tone', 'uri': 'http://example.org/fhir/tone', 'type': 'string'}]
        child = value_set('http://example.org/fhir/ValueSet/warm', extension=declares(toned['url']), include={
            'system': COLOURS, 'filter': [{'property': 'tone', 'op': '=', 'value': 'warm'}]})
        parent = value_set('http://example.org/fhir/ValueSet/parent', include={'valueSet': [child['url']]})
        response = self.expand(parameter('url', valueUri=parent['url']), resources=(colours(), toned, child, parent))
        self.assertEqual(self.displays(response), {'red': 'Red'})
        self.assertEqual(self.used(response, 'valueUri'), [f"{toned['url']}|1.0.0"])

    def test_an_imported_value_set_s_supplement_of_a_code_system_ocl_stores_isn_t_supported_yet(self):
        stored = pack('stored-de', {'code1': [('de', 'Eins')]}, supplements=STORED_SIMPLE)
        child = value_set('http://example.org/fhir/ValueSet/child', extension=declares(stored['url']),
                          include={'system': STORED_SIMPLE})
        parent = value_set('http://example.org/fhir/ValueSet/parent', include={'valueSet': [child['url']]})
        response = self.expand(parameter('url', valueUri=parent['url']), resources=(stored, child, parent))
        self.assertEqual(response.status_code, 422, response.data)
        self.assertEqual(response.data['issue'][0]['code'], 'not-supported')

    # --- languages ---
    def test_a_supplement_with_no_language_gives_displays_valid_in_any_language(self):
        nolang = pack('colours-any', {'red': [(None, 'Scarlet'), ('fr', 'Rouge')]})
        resources = (colours(), nolang)

        def check(display):
            response = self.validate(parameter('url', valueUri=COLOURS), parameter('code', valueCode='red'),
                                     parameter('display', valueString=display),
                                     parameter('displayLanguage', valueCode='de'),
                                     parameter('useSupplement', valueCanonical=nolang['url']),
                                     resources=resources, resource='CodeSystem')
            return self.by_name(response)['result']['valueBoolean']
        self.assertTrue(check('Scarlet'))
        self.assertFalse(check('Rouge'))  # a name in another language is a display only in that language

    def test_a_text_filter_reads_the_supplement_s_names_in_the_language_searched(self):
        def found(*inputs):
            response = self.expand(parameter('url', valueUri=COLOURS_ALL), parameter('filter', valueString='rood'),
                                   parameter('useSupplement', valueCanonical=DUTCH['url']), *inputs)
            return [item['code'] for item in response.data['expansion'].get('contains', [])]
        self.assertEqual(found(parameter('displayLanguage', valueCode='nl')), ['red'])
        self.assertEqual(found(), [])  # with none asked, the code system's own language is searched

    def test_a_code_whose_decoded_spelling_holds_a_nul_merges_and_a_nul_is_never_queried(self):
        odd = colours()
        odd['concept'].append({'code': 'A%00B', 'display': 'Odd'})
        named = pack('colours-odd', {'A%00B': [('nl', 'Raar')]})
        response = self.lookup('A%00B', parameter('useSupplement', valueCanonical=named['url']),
                               resources=(odd, named))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('Raar', [item['value'] for item in self.designations(response)])
        response = self.lookup('A\x00B', parameter('useSupplement', valueCanonical=named['url']),
                               resources=(odd, named))
        self.assertEqual(response.status_code, 404, response.data)  # unknown, never asked of the database
        self.assertEqual(self.messages(response), ['Unknown_Code_in_Version'])

    # --- the hierarchy, and what isn't supported yet ---
    def test_lookup_without_properties_lists_the_hierarchy(self):
        response = self.lookup('dark-red')
        parents = [item for item in response.data['parameter'] if item['name'] == 'property' and
                   item['part'][0]['valueCode'] == 'parent']
        self.assertEqual([part['valueCode'] for item in parents for part in item['part'] if part['name'] == 'value'],
                         ['red'])

    def test_a_supplement_of_a_code_system_ocl_stores_isn_t_supported_yet(self):
        stored = pack('stored-de', {'code1': [('de', 'Eins')]}, supplements=STORED_SIMPLE)
        response = self.expand(parameter('valueSet', resource=value_set(include={'system': STORED_SIMPLE})),
                               parameter('useSupplement', valueCanonical=stored['url']), resources=(stored,))
        self.assertEqual(response.status_code, 422, response.data)
        self.assertEqual(response.data['issue'][0]['code'], 'not-supported')
        self.assertIn(stored['url'], response.data['issue'][0]['details']['text'])


SHAPES = 'http://example.org/fhir/CodeSystem/shapes'
SHAPES_ALL = 'http://example.org/fhir/ValueSet/shapes-all'
SUPPLEMENT_TYPE = {'url': f'{SD}/codesystem-supplement-type', 'valueCode': 'extension-codes'}


def reserved_space(pattern, display=None):
    return {'url': f'{SD}/codesystem-reservedCodeSpace', 'extension': [
        {'url': 'reservedCodeSpace', 'valueString': pattern}, *(
            [{'url': 'default-display', 'valueString': display}] if display else [])]}


def shapes():
    """A code system of two shapes that reserves codes starting with U for its users (no default display) and codes
    starting with L (displayed Local shape)."""
    return {'resourceType': 'CodeSystem', 'url': SHAPES, 'version': '1.0.0', 'name': 'Shapes', 'status': 'active',
            'language': 'en', 'caseSensitive': True, 'content': 'complete',
            'extension': [reserved_space('U.+'), reserved_space('L.+', 'Local shape')],
            'concept': [{'code': 'circle', 'display': 'Circle'}, {'code': 'square', 'display': 'Square'}]}


def extension_codes(name, concepts, global_=False):
    return {'resourceType': 'CodeSystem', 'url': f'http://example.org/fhir/CodeSystem/{name}', 'version': '1.0.0',
            'name': name, 'status': 'active', 'language': 'en', 'content': 'supplement', 'supplements': SHAPES,
            'extension': [SUPPLEMENT_TYPE, *([GLOBAL] if global_ else [])], 'concept': concepts}


EVERYWHERE = extension_codes('shapes-everywhere', [{'code': 'U1', 'display': 'Star'},
                                                   {'code': 'square', 'display': 'Box'}], global_=True)
HERE = extension_codes('shapes-here', [{'code': 'U2', 'display': 'Heart'}])


class ReservedCodesTest(Helpers, OCLTestCase):
    """Codes in reserved code spaces, and the extension-codes supplements that define some of them"""

    def lookup(self, code, *inputs, resources=(shapes(), EVERYWHERE, HERE)):
        return self.post('$lookup', [*carried(*resources), parameter('system', valueUri=SHAPES),
                                     parameter('code', valueCode=code), *inputs])

    def check(self, code, *inputs, display=None):
        """CodeSystem $validate-code of a code of the shapes, with a display: (result, display returned, issues as
        (severity, message id))"""
        response = self.post('$validate-code', [
            *carried(shapes(), EVERYWHERE, HERE), parameter('url', valueUri=SHAPES), parameter('code', valueCode=code),
            *([parameter('display', valueString=display)] if display else []), *inputs])
        answer = self.by_name(response)
        issues = answer['issues']['resource']['issue'] if 'issues' in answer else []
        return (answer['result']['valueBoolean'], answer.get('display', {}).get('valueString'),
                [(issue['severity'], next((ext['valueString'] for ext in issue.get('extension') or []
                                           if ext['url'] == MESSAGE_ID), None)) for issue in issues], answer)

    def test_lookup_of_a_code_an_extension_codes_supplement_defines(self):
        response = self.lookup('U1')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Star')
        self.assertEqual([(item.get('source'), item['value']) for item in self.designations(response)],
                         [(f"{EVERYWHERE['url']}|1.0.0", 'Star')])
        self.assertEqual(self.used(response), [f"{EVERYWHERE['url']}|1.0.0"])

    def test_lookup_of_a_reserved_code_nothing_defines_has_its_space_s_default_display(self):
        for code, display in (('U9', 'User-assigned'), ('L1', 'Local shape'),
                              ('U2', 'User-assigned')):  # (U2's supplement isn't global, and isn't named)
            response = self.lookup(code)
            self.assertEqual(self.by_name(response)['display']['valueString'], display)
        response = self.lookup('U2', parameter('useSupplement', valueCanonical=HERE['url']))
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Heart')

    def test_the_first_name_written_is_a_code_s_display_whichever_was_saved_last(self):
        definition = ConceptFactory(names=[
            ConceptNameFactory.build(name=name, locale_preferred=False) for name in ('Star', 'Five-pointed star')])
        self.assertEqual(SupplementedCodeSystem.preferred_name(definition), 'Star')
        definition.names.filter(name='Star').update(created_at=timezone.now())  # its row moves in its table
        self.assertEqual(SupplementedCodeSystem.preferred_name(definition), 'Star')

    def test_a_code_outside_the_reserved_spaces_is_unknown(self):
        self.assertEqual(self.lookup('triangle').status_code, 404)
        self.assertEqual(self.lookup('U1\x00').status_code, 404)  # a pattern never matches a code with a NUL
        result, display, issues, answer = self.check('triangle')
        self.assertEqual((result, display, issues), (False, None, [('error', 'Unknown_Code_in_Version')]))
        self.assertNotIn('version', answer)  # it's of no version

    def test_a_display_a_global_extension_codes_supplement_gives_is_the_code_system_s_own(self):
        lenient = parameter('lenient-display-validation', valueBoolean=True)
        self.assertEqual(self.check('U1', display='Star')[:3], (True, 'Star', []))
        self.assertEqual(self.check('U1', display='Moon')[:3],
                         (False, 'Star', [('error', 'Display_Name_for__should_be_one_of__instead_of')]))
        self.assertEqual(self.check('U1', lenient, display='Moon')[:3],
                         (True, 'Star', [('warning', 'Display_Name_for__should_be_one_of__instead_of')]))

    def test_another_display_than_a_named_supplement_s_is_a_warning(self):
        named = parameter('useSupplement', valueCanonical=HERE['url'])
        self.assertEqual(self.check('U2', named, display='Heart')[:3], (True, 'Heart', []))
        self.assertEqual(self.check('U2', named, display='Love')[:3],
                         (True, 'Heart', [('warning', 'Display_Name_for__should_be_one_of__instead_of')]))

    def test_a_reserved_code_an_import_lists_reads_the_answering_value_set_s_supplements(self):
        child = value_set('http://example.org/fhir/ValueSet/listed', include={'system': SHAPES, 'concept': [
            {'code': 'U2'}]})
        parent = value_set(SHAPES_ALL, extension=declares(HERE['url']), include={'valueSet': [child['url']]})
        response = self.post('$validate-code', [
            *carried(shapes(), HERE, child, parent), parameter('url', valueUri=SHAPES_ALL),
            parameter('coding', valueCoding={'system': SHAPES, 'code': 'U2', 'display': 'Love'})], resource='ValueSet')
        answer = self.by_name(response)
        self.assertEqual((answer['result']['valueBoolean'], answer['display']['valueString']), (True, 'Heart'))
        self.assertEqual([issue['severity'] for issue in answer['issues']['resource']['issue']], ['warning'])

    def test_an_import_of_all_of_a_code_system_with_reserved_spaces_is_unclosed(self):
        everything = value_set('http://example.org/fhir/ValueSet/everything', include={'system': SHAPES})
        parent = value_set(SHAPES_ALL, include={'valueSet': [everything['url']]})
        response = self.expand(parameter('url', valueUri=SHAPES_ALL), resources=(shapes(), everything, parent))
        self.assertEqual(response.data['expansion']['extension'][0], {'url': f'{SD}/valueset-unclosed',
                                                                      'valueBoolean': True})

    def test_an_open_import_an_exclusion_names_leaves_the_expansion_closed(self):
        everything = value_set('http://example.org/fhir/ValueSet/everything', include={'system': SHAPES})
        parent = value_set(SHAPES_ALL, include={'system': COLOURS, 'concept': [{'code': 'red'}]})
        parent['compose']['exclude'] = [{'valueSet': [everything['url']]}]
        resources = (shapes(), colours(), everything, parent)
        response = self.expand(parameter('url', valueUri=SHAPES_ALL), resources=resources)
        self.assertEqual(self.displays(response), {'red': 'Red'})
        self.assertNotIn('extension', response.data['expansion'])

    def test_any_display_stands_in_for_a_default_one(self):
        self.assertEqual(self.check('U2', display='Anything at all')[:3], (True, 'User-assigned', []))

    def test_an_extension_codes_display_of_a_defined_code_is_valid_beside_its_own(self):
        self.assertEqual(self.check('square', display='Box')[:3], (True, 'Square', []))

    def test_expand_writes_the_reserved_codes_a_value_set_lists(self):
        listed = value_set(SHAPES_ALL, include={'system': SHAPES, 'concept': [
            {'code': 'circle'}, {'code': 'U1'}, {'code': 'U9'}, {'code': 'triangle'}]})
        response = self.expand(parameter('url', valueUri=SHAPES_ALL), resources=(shapes(), EVERYWHERE, listed))
        self.assertEqual(self.displays(response), {'circle': 'Circle', 'U1': 'Star', 'U9': 'User-assigned'})
        self.assertEqual(response.data['expansion']['total'], 3)
        self.assertNotIn('extension', response.data['expansion'])
        self.assertEqual(self.used(response, 'valueUri'), [f"{EVERYWHERE['url']}|1.0.0"])

    def test_all_of_a_code_system_with_reserved_spaces_is_unclosed(self):
        everything = value_set(SHAPES_ALL, include={'system': SHAPES})
        response = self.expand(parameter('url', valueUri=SHAPES_ALL), resources=(shapes(), EVERYWHERE, everything))
        self.assertEqual(self.displays(response), {'circle': 'Circle', 'square': 'Square'})
        self.assertEqual(response.data['expansion']['extension'][0], {'url': f'{SD}/valueset-unclosed',
                                                                      'valueBoolean': True})
        response = self.validate(parameter('url', valueUri=SHAPES_ALL),
                                 parameter('coding', valueCoding={'system': SHAPES, 'code': 'U9'}),
                                 resources=(shapes(), EVERYWHERE, everything))
        answer = self.by_name(response)
        self.assertEqual((answer['result']['valueBoolean'], answer['display']['valueString']), (True, 'User-assigned'))
