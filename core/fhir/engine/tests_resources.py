"""
Tests for reading the terminology resources a request carries (core.fhir.engine.resources): what's carried
(tx-resource, an inline valueSet or codeSystem), malformed input named at its element, the limits, R4's cross-version
extensions read as R5, and finding a resource by canonical and version.
"""
import copy
import unittest
from unittest import mock

from core.fhir.engine import resources
from core.fhir.engine.resources import (
    CHECK_EVERY, EXT_COMPOSE_PROPERTY, EXT_FILTER_OP, EXT_VERSION_ALGORITHM, RequestResources, ResourceError,
    TooManyResources, TxResource, carried, check_limits, check_resource, is_absolute_url, r5_shaped)
from core.fhir.parameters import FhirParameters

SIMPLE = 'http://hl7.org/fhir/test/CodeSystem/simple'
VERSION = 'http://hl7.org/fhir/test/CodeSystem/version'


def code_system(url=SIMPLE, version='0.1.0', concepts=None, **more):
    return {'resourceType': 'CodeSystem', 'url': url, 'version': version, 'status': 'active', 'content': 'complete',
            'concept': concepts if concepts is not None else [{'code': 'code1', 'display': 'Display 1'}], **more}


def value_set(url='http://hl7.org/fhir/test/ValueSet/simple-all', **more):
    return {'resourceType': 'ValueSet', 'url': url, 'status': 'active',
            'compose': {'include': [{'system': SIMPLE}]}, **more}


class CarriedTest(unittest.TestCase):
    def test_what_a_request_carries_at_the_top(self):
        first, second, inline = code_system(), code_system(VERSION), value_set()
        parameters = FhirParameters([('tx-resource', first), ('url', 'x'), ('valueSet', inline),
                                     ('tx-resource', second)])
        self.assertEqual(carried(parameters), [first, inline, second])


class CheckResourceTest(unittest.TestCase):
    def assert_names(self, resource, expression, where='tx-resource'):
        with self.assertRaises(ResourceError) as raised:
            check_resource(resource, where)
        self.assertEqual(raised.exception.expression, expression)
        return str(raised.exception)

    def test_well_formed_resources(self):
        for resource in (code_system(), value_set(), {'resourceType': 'ConceptMap', 'url': 'http://x', 'group': [
                {'source': SIMPLE, 'element': [
                    {'code': 'code1', 'target': [{'code': 'a', 'relationship': 'equivalent'}]}]}]},
                {'resourceType': 'NamingSystem', 'name': 'other types are carried as they are'}):
            with self.subTest(resource['resourceType']):
                check_resource(resource, 'tx-resource')

    def test_not_a_resource(self):
        message = self.assert_names('http://x', 'tx-resource')
        self.assertIn('tx-resource', message)
        self.assert_names({'url': SIMPLE}, 'tx-resource')

    def test_a_code_system_named_at_the_element(self):
        message = self.assert_names(code_system(concepts=[{'code': 'a'}, {'code': 7}]), 'CodeSystem.concept[1].code')
        self.assertIn(SIMPLE, message)
        self.assert_names(code_system(concepts='x'), 'CodeSystem.concept')
        self.assert_names(code_system(concepts=[{'code': 'a', 'concept': [{'display': 'no code'}]}]),
                          'CodeSystem.concept[0].concept[0].code')
        self.assert_names(code_system(url=5), 'CodeSystem.url')
        self.assert_names(code_system(caseSensitive='yes'), 'CodeSystem.caseSensitive')
        self.assert_names(code_system(concepts=[{'code': 'a', 'designation': [{'language': 'de'}]}]),
                          'CodeSystem.concept[0].designation[0].value')
        self.assert_names(code_system(concepts=[{'code': 'a', 'property': [{'code': 'p'}]}]),
                          'CodeSystem.concept[0].property[0]')
        self.assert_names(code_system(property=[{'type': 'code'}]), 'CodeSystem.property[0].code')

    def test_a_value_set_named_at_the_element(self):
        self.assert_names(value_set(compose={'include': {'system': SIMPLE}}), 'ValueSet.compose.include')
        self.assert_names(value_set(compose={'include': [{'system': SIMPLE, 'concept': [{'display': 'x'}]}]}),
                          'ValueSet.compose.include[0].concept[0].code')
        self.assert_names(value_set(compose={'include': [{'system': SIMPLE}], 'exclude': [{'valueSet': [3]}]}),
                          'ValueSet.compose.exclude[0].valueSet[0]')
        self.assert_names(value_set(compose={'include': [{'system': SIMPLE, 'filter': [{'op': 'is-a'}]}]}),
                          'ValueSet.compose.include[0].filter[0].property')

    def test_a_filter_without_a_value_is_read(self):
        """The IG reports a filter with no value when it's used (UNABLE_TO_HANDLE_SYSTEM_FILTER_WITH_NO_VALUE)."""
        check_resource(value_set(compose={'include': [{'system': SIMPLE, 'filter': [
            {'property': 'concept', 'op': 'is-a'}]}]}), 'tx-resource')

    def test_a_concept_map_named_at_the_element(self):
        self.assert_names({'resourceType': 'ConceptMap', 'group': [{'element': [{'target': [{'code': 5}]}]}]},
                          'ConceptMap.group[0].element[0].target[0].code')

    def test_contained_resources_are_checked_too(self):
        resource = value_set(contained=[value_set(url=7)])
        self.assert_names(resource, 'ValueSet.contained[0].url')

    def test_nesting_too_deep(self):
        concept = {'code': 'leaf'}
        for depth in range(200):
            concept = {'code': f'c{depth}', 'concept': [concept]}
        self.assert_names(code_system(concepts=[concept]), 'CodeSystem.concept' + '[0].concept' * 99)


class LimitsTest(unittest.TestCase):
    def assert_counts(self, resource, count):
        """The resource counts `count` towards the concept limit"""
        check_limits([resource], 9, count)
        with self.assertRaises(TooManyResources):
            check_limits([resource], 9, count - 1)

    def test_concepts_count_however_deep(self):
        self.assert_counts(code_system(concepts=[
            {'code': 'a', 'concept': [{'code': 'b'}, {'code': 'c', 'concept': [{'code': 'd'}]}]}, {'code': 'e'}]), 5)

    def test_a_value_set_s_listed_concepts_count(self):
        self.assert_counts(value_set(compose={
            'include': [{'system': SIMPLE, 'concept': [{'code': 'a'}, {'code': 'b'}]}, {'system': SIMPLE}],
            'exclude': [{'system': SIMPLE, 'concept': [{'code': 'c'}]}]}), 3)

    def test_a_value_set_s_expansion_counts(self):
        self.assert_counts(value_set(expansion={'contains': [
            {'code': 'a', 'contains': [{'code': 'b'}, {'code': 'c'}]}, {'code': 'd'}]}), 4)

    def test_a_concept_map_s_mappings_count(self):
        self.assert_counts({'resourceType': 'ConceptMap', 'group': [
            {'element': [{'code': 'a', 'target': [{'code': 'x'}]}, {'code': 'b', 'noMap': True}]},
            {'element': [{'code': 'a', 'target': [{'code': 'x'}, {'code': 'y'}, {'code': 'z'}]}]}]}, 5)

    def test_contained_resources_count_too(self):
        self.assert_counts(value_set(contained=[code_system(concepts=[{'code': str(n)} for n in range(11)])]), 11)

    def test_what_is_malformed_counts_as_nothing(self):
        """The check that reads the resource names what's wrong with it"""
        for resource in ('x', code_system(concepts='x'), code_system(concepts=['x', {'code': 'a', 'concept': 5}]),
                         value_set(compose=['x']), value_set(compose={'include': {'concept': 5}}),
                         value_set(contained=7), {'resourceType': 'ConceptMap', 'group': [5, {'element': [None]}]}):
            with self.subTest(resource):
                check_limits([resource], 1, 10)

    def test_too_many_resources(self):
        check_limits([code_system(), value_set()], 2, 10)
        for resources_given in ([code_system(), value_set(), value_set()],
                                [value_set(contained=[value_set(), value_set()])]):  # contained ones count
            with self.assertRaises(TooManyResources):
                check_limits(resources_given, 2, 10)

    def test_contained_resources_are_counted_only_up_to_the_limit(self):
        read = []

        class Watched(list):
            """A list that records what's read of it"""
            def __iter__(self):
                for item in super().__iter__():
                    read.append(item)
                    yield item
        for item in (value_set(), 5):  # malformed ones count too
            read.clear()
            with self.subTest(item), self.assertRaises(TooManyResources):
                check_limits([value_set(contained=Watched([item] * 1000))], 10, 10)
            self.assertEqual(len(read), 10)

    def test_a_list_is_counted_without_copying_it(self):
        class Unsliced(list):
            """A list that may not be copied"""
            def __getitem__(self, key):
                raise AssertionError('copied')
        self.assert_counts({'resourceType': 'ConceptMap', 'group': [
            {'element': [{'code': 'a', 'target': Unsliced([{'code': 'x'}, {'code': 'y'}, {'code': 'z'}])}]}]}, 3)

    def test_the_request_s_time_is_checked_as_empty_lists_are_counted(self):
        many = value_set(compose={'include': [{'system': SIMPLE}] * (2 * CHECK_EVERY)})
        ticks = mock.Mock()
        check_limits([many], 1, 10, resources.every(ticks))
        self.assertEqual(ticks.call_count, 2)


class R5ShapedTest(unittest.TestCase):
    def test_r4_cross_version_extensions_read_as_r5(self):
        r4 = value_set(extension=[{'url': EXT_VERSION_ALGORITHM, 'valueString': 'semver'}], compose={
            'extension': [{'url': EXT_COMPOSE_PROPERTY, 'valueCode': 'prop'}],
            'include': [{'system': SIMPLE, 'filter': [
                {'property': 'concept', 'value': 'code2', '_op': {'extension': [
                    {'url': EXT_FILTER_OP, 'valueCode': 'child-of'}]}}],
                'concept': [{'code': 'code1', 'designation': [{'value': 'x', 'extension': [{
                    'url': 'http://hl7.org/fhir/5.0/StructureDefinition/'
                           'extension-ValueSet.compose.include.concept.designation.additionalUse',
                    'valueCoding': {'system': 'http://example.org', 'code': 'u'}}]}]}]}]})
        before = copy.deepcopy(r4)
        read = r5_shaped(r4)
        self.assertEqual(r4, before)
        self.assertEqual(read['versionAlgorithmString'], 'semver')
        self.assertNotIn('extension', read)
        self.assertEqual(read['compose']['property'], ['prop'])
        self.assertNotIn('extension', read['compose'])
        self.assertEqual(read['compose']['include'][0]['filter'][0], {'property': 'concept', 'value': 'code2',
                                                                      'op': 'child-of'})
        self.assertEqual(read['compose']['include'][0]['concept'][0]['designation'][0],
                         {'value': 'x', 'additionalUse': [{'system': 'http://example.org', 'code': 'u'}]})

    def test_the_spelling_the_ig_s_runner_writes(self):
        """In R4 the runner sends versionAlgorithm as extension-CanonicalResource.versionAlgorithm."""
        self.assertEqual(EXT_VERSION_ALGORITHM,
                         'http://hl7.org/fhir/5.0/StructureDefinition/extension-CanonicalResource.versionAlgorithm')

    def test_the_code_system_spelling_and_a_coding(self):
        r4 = code_system(extension=[{
            'url': 'http://hl7.org/fhir/5.0/StructureDefinition/extension-CodeSystem.versionAlgorithm',
            'valueCoding': {'system': 'http://hl7.org/fhir/version-algorithm', 'code': 'semver'}}])
        self.assertEqual(r5_shaped(r4)['versionAlgorithmCoding']['code'], 'semver')

    def test_r5_is_unchanged(self):
        r5 = value_set(versionAlgorithmString='semver')
        self.assertEqual(r5_shaped(r5), r5)


class TxResourceTest(unittest.TestCase):
    def test_its_identity(self):
        resource = TxResource(code_system(versionAlgorithmString='semver', id='simple'))
        self.assertEqual((resource.resource_type, resource.url, resource.version, resource.id, resource.canonical,
                          resource.version_algorithm, resource.is_supplement),
                         ('CodeSystem', SIMPLE, '0.1.0', 'simple', f'{SIMPLE}|0.1.0', 'semver', False))
        self.assertEqual(resource.get('status'), 'active')
        self.assertEqual(resource.data['content'], 'complete')
        supplement = TxResource(code_system(url='http://x/supp', content='supplement', supplements=SIMPLE))
        self.assertEqual((supplement.is_supplement, supplement.supplements), (True, SIMPLE))

    def test_contained_by_id_within_its_container_only(self):
        inner = value_set(url='http://x/inner', id='vs1')
        outer = TxResource(value_set(contained=[inner, value_set(url='http://x/other', id='vs2')]))
        found = outer.contained('#vs1')
        self.assertEqual((found.url, found.container), ('http://x/inner', outer))
        self.assertEqual(found.contained('#vs2').url, 'http://x/other')  # a sibling, through the container
        self.assertIsNone(outer.contained('#nope'))
        self.assertIsNone(outer.contained('vs1'))
        other = TxResource(value_set(contained=[{**value_set(), 'resourceType': 'Valueset', 'id': 'vs1'}]))
        self.assertIsNone(other.contained('#vs1'))  # not counted or checked as a value set, so not read as one


class RequestResourcesTest(unittest.TestCase):
    def resources(self, *items):
        return RequestResources.from_parameters(FhirParameters(list(items)), 100, 10000)

    def test_from_a_request(self):
        found = self.resources(('tx-resource', code_system()), ('valueSet', value_set()),
                               ('codeSystem', code_system(VERSION, '1.0.0')))
        self.assertEqual([resource.url for resource in found], [SIMPLE, 'http://hl7.org/fhir/test/ValueSet/simple-all',
                                                                VERSION])
        self.assertEqual(found.inline_value_set.url, 'http://hl7.org/fhir/test/ValueSet/simple-all')
        self.assertEqual(found.inline_code_system.url, VERSION)
        self.assertEqual([resource.url for resource in found.all('CodeSystem')], [SIMPLE, VERSION])

    def test_malformed_input_names_where_it_was_carried(self):
        with self.assertRaises(ResourceError) as raised:
            self.resources(('tx-resource', code_system()), ('tx-resource', code_system(concepts=[{'code': 1}])))
        self.assertIn('tx-resource[1]', str(raised.exception))
        self.assertEqual(raised.exception.expression, 'CodeSystem.concept[0].code')
        with self.assertRaises(ResourceError) as raised:
            self.resources(('valueSet', 'http://x'))
        self.assertEqual(raised.exception.expression, 'valueSet')

    def test_malformed_input_is_named_before_it_is_read_as_r5(self):
        for concepts, expression in (([{'code': 'a', 'designation': 5}], 'CodeSystem.concept[0].designation'),
                                     ([{'code': 'a', 'designation': [7]}], 'CodeSystem.concept[0].designation[0]')):
            with self.subTest(expression):
                with self.assertRaises(ResourceError) as raised:
                    self.resources(('tx-resource', code_system(concepts=concepts)))
                self.assertEqual(raised.exception.expression, expression)
        with self.assertRaises(ResourceError) as raised:
            self.resources(('tx-resource', value_set(compose={'include': [{'system': SIMPLE, 'concept': [
                {'code': 'a', 'designation': 'x'}]}]})))
        self.assertEqual(raised.exception.expression, 'ValueSet.compose.include[0].concept[0].designation')

    def test_a_version_algorithm_coding_without_a_text_code(self):
        with self.assertRaises(ResourceError) as raised:
            self.resources(('tx-resource', code_system(versionAlgorithmCoding={'code': ['semver']})))
        self.assertEqual(raised.exception.expression, 'CodeSystem.versionAlgorithmCoding.code')

    def test_an_extension_without_a_text_url(self):
        with self.assertRaises(ResourceError) as raised:
            self.resources(('tx-resource', value_set(extension=[{'url': {'not': 'text'}}])))
        self.assertEqual(raised.exception.expression, 'ValueSet.extension[0].url')
        with self.assertRaises(ResourceError) as raised:
            self.resources(('tx-resource', value_set(compose={'extension': 'x', 'include': [{'system': SIMPLE}]})))
        self.assertEqual(raised.exception.expression, 'ValueSet.compose.extension')

    def test_nesting_far_past_the_limit_is_named(self):
        """Deeper than Python's own recursion would read: named at the first list too deep, before any copy."""
        concept = {'code': 'leaf'}
        for depth in range(3000):
            concept = {'code': f'c{depth}', 'concept': [concept]}
        with self.assertRaises(ResourceError) as raised:
            self.resources(('tx-resource', code_system(concepts=[concept])))
        self.assertEqual(raised.exception.expression, 'CodeSystem.concept' + '[0].concept' * 99)

    def test_a_modifier_extension_that_is_not_an_extension(self):
        with self.assertRaises(ResourceError) as raised:
            self.resources(('tx-resource', value_set(compose={'include': [{'system': SIMPLE, 'filter': [
                {'property': 'concept', 'op': 'is-a', 'value': 'a', 'modifierExtension': ['x']}]}]})))
        self.assertEqual(raised.exception.expression, 'ValueSet.compose.include[0].filter[0].modifierExtension[0]')

    def test_over_the_limits(self):
        with self.assertRaises(TooManyResources):
            RequestResources.from_parameters(FhirParameters([('tx-resource', code_system())] * 3), 2, 10000)

    def test_the_limits_come_before_anything_is_copied_or_checked(self):
        with mock.patch.object(resources, 'copied') as copied, mock.patch.object(resources, 'check_shape') as checked:
            with self.assertRaises(TooManyResources):
                RequestResources.from_parameters(FhirParameters([
                    ('tx-resource', code_system()),
                    ('tx-resource', code_system(concepts=[{'code': str(n)} for n in range(11)]))]), 100, 10)
        copied.assert_not_called()
        checked.assert_not_called()

    def test_the_request_s_time_is_checked_as_a_resource_is_read(self):
        """What no limit counts (a concept's designations, say) is bounded by the request's time"""
        class OutOfTime(Exception):
            """The request has no time left"""
        many = [{'value': str(n)} for n in range(3 * CHECK_EVERY)]
        resource = code_system(concepts=[{'code': 'a', 'designation': many}])
        with mock.patch.object(resources, 'copied', wraps=resources.copied) as copied, \
                self.assertRaises(OutOfTime):
            RequestResources.from_parameters(
                FhirParameters([('tx-resource', resource)]), 100, 10000, mock.Mock(side_effect=[None, OutOfTime()]))
        self.assertLess(copied.call_count, 6 * CHECK_EVERY)
        for many_lists in (resource, code_system(concepts=[
                {'code': str(n), 'designation': [{'value': 'x'}] * 10} for n in range(CHECK_EVERY // 10)])):
            for reading in (lambda tick, given=many_lists: r5_shaped(given, tick),
                            lambda tick, given=many_lists: check_resource(given, 'x', tick)):
                with self.assertRaises(OutOfTime):
                    reading(resources.every(mock.Mock(side_effect=OutOfTime())))

    def test_an_inline_resource_of_another_type_is_refused_before_it_is_counted(self):
        listed = value_set(compose={'include': [{'system': SIMPLE, 'concept': [{'code': 'a'}] * 11}]})
        for name, resource in (('valueSet', {**listed, 'resourceType': 'Valueset'}), ('codeSystem', listed)):
            with self.subTest(name), self.assertRaises(ResourceError) as raised:
                RequestResources.from_parameters(FhirParameters([(name, resource)]), 100, 10)
            self.assertEqual(raised.exception.expression, name)

    def test_a_nul_character_is_refused_wherever_it_is(self):
        for name, resource in (
                ('tx-resource', code_system(concepts=[{'code': 'a\x00'}])),
                ('tx-resource', code_system(concepts=[{'code': 'a', 'display': '\x00'}])),
                ('tx-resource', code_system(concepts=[{'code': 'a', 'property': [
                    {'code': 'p', 'valueString': '\x00'}]}])),
                ('tx-resource', code_system(filter=[{'co\x00de': 'x'}])),
                ('valueSet', value_set(compose={'include': [{'system': SIMPLE, 'concept': [{'code': '\x00'}]}]}))):
            with self.subTest(resource):
                with self.assertRaises(ResourceError) as raised:
                    self.resources((name, resource))
                self.assertIn('NUL', str(raised.exception))
                self.assertEqual(raised.exception.expression, name)

    def test_a_malformed_extension_names_its_element(self):
        def listed(**concept):
            return value_set(compose={'include': [{'system': SIMPLE, 'concept': [{'code': 'a', **concept}]}]})
        concept_map = {'resourceType': 'ConceptMap', 'group': [{'element': [{'code': 'a', 'extension': 5}]}]}
        for resource, expression in (
                (listed(extension=['x']), 'ValueSet.compose.include[0].concept[0].extension[0]'),
                (listed(extension=5), 'ValueSet.compose.include[0].concept[0].extension'),
                (listed(extension=[{'url': 'http://x', 'valueCode': ['a']}]),
                 'ValueSet.compose.include[0].concept[0].extension[0].valueCode'),
                (code_system(extension=[{'url': 'http://x', 'valueBoolean': 'maybe'}]),
                 'CodeSystem.extension[0].valueBoolean'),
                (listed(designation=[{'value': 'x', 'extension': ['x']}]),
                 'ValueSet.compose.include[0].concept[0].designation[0].extension[0]'),
                (code_system(concepts=[{'code': 'a', 'extension': ['x']}]), 'CodeSystem.concept[0].extension[0]'),
                (code_system(concepts=[{'code': 'a', 'designation': [{'value': 'x', 'extension': 'x'}]}]),
                 'CodeSystem.concept[0].designation[0].extension'),
                (concept_map, 'ConceptMap.group[0].element[0].extension'),
                (value_set(extension=[{'url': 'http://x', 'extension': 3}]), 'ValueSet.extension[0].extension'),
                (value_set(extension=[{'url': 'http://x', 'extension': [{'url': ['name']}]}]),
                 'ValueSet.extension[0].extension[0].url'),
                ({'resourceType': 'ConceptMap', 'group': [{'unmapped': {'mode': 'fixed', 'code': {}}}]},
                 'ConceptMap.group[0].unmapped.code'),
                (value_set(compose={'include': [{'filter': [{'property': 'p', '_op': {'extension': 5}}]}]}),
                 'ValueSet.compose.include[0].filter[0]._op.extension'),
                (listed(designation=[{'value': 'x', 'additionalUse': 5}]),
                 'ValueSet.compose.include[0].concept[0].designation[0].additionalUse'),
                (value_set(expansion={'contains': [{'contains': [{'extension': 5}]}]}),
                 'ValueSet.expansion.contains[0].contains[0].extension'),
                ({'resourceType': 'ConceptMap', 'sourceScopeUri': 5}, 'ConceptMap.sourceScopeUri'),
                ({'resourceType': 'ConceptMap', 'group': [{'unmapped': {'extension': ['x']}}]},
                 'ConceptMap.group[0].unmapped.extension[0]')):
            with self.subTest(expression):
                with self.assertRaises(ResourceError) as raised:
                    self.resources(('tx-resource', resource))
                self.assertEqual(raised.exception.expression, expression)

    def test_r4_is_read_as_r5(self):
        found = self.resources(('tx-resource', value_set(
            extension=[{'url': EXT_VERSION_ALGORITHM, 'valueString': 'semver'}])))
        self.assertEqual(found.all()[0].version_algorithm, 'semver')

    def test_find_by_canonical_and_version(self):
        found = self.resources(('tx-resource', code_system(VERSION, '1.0.0', versionAlgorithmString='semver')),
                               ('tx-resource', code_system(VERSION, '1.2.0', versionAlgorithmString='semver')),
                               ('tx-resource', code_system()))
        self.assertEqual(found.find('CodeSystem', VERSION).version, '1.2.0')
        self.assertEqual(found.find('CodeSystem', VERSION, '1.0.0').version, '1.0.0')
        self.assertEqual(found.find('CodeSystem', f'{VERSION}|1.0.0').version, '1.0.0')
        self.assertEqual(found.find('CodeSystem', VERSION, '1.x.x').version, '1.2.0')
        self.assertIsNone(found.find('CodeSystem', VERSION, '1'))
        self.assertIsNone(found.find('ValueSet', VERSION))
        self.assertIsNone(found.find('CodeSystem', 'http://unknown'))
        self.assertEqual(found.versions('CodeSystem', VERSION), ['1.0.0', '1.2.0'])

    def test_a_resource_carried_twice_is_found_once(self):
        found = self.resources(('tx-resource', code_system()), ('tx-resource', code_system()))
        self.assertEqual(found.versions('CodeSystem', SIMPLE), ['0.1.0'])

    def test_contained_resources_are_not_found_at_the_top(self):
        found = self.resources(('tx-resource', value_set(contained=[value_set(url='http://x/inner', id='i')])))
        self.assertIsNone(found.find('ValueSet', 'http://x/inner'))

    def test_made_from_resources(self):
        found = RequestResources([TxResource(code_system())])
        self.assertEqual(found.find('CodeSystem', SIMPLE).version, '0.1.0')
        self.assertIsNone(found.inline_value_set)


class AbsoluteUrlTest(unittest.TestCase):
    def test_absolute_urls(self):
        for url, expected in ((SIMPLE, True), ('urn:oid:1.2.3', True), ('urn:ietf:bcp:47', True), ('Location1', False),
                              ('/orgs/CIEL/sources/CIEL/', False), ('#vs1', False), ('', False), (None, False)):
            with self.subTest(url):
                self.assertEqual(is_absolute_url(url), expected)


class ContainedAndOddTest(unittest.TestCase):
    """What a resource contains is checked and found as the resource itself is; an odd element is left for the check to
    name, never read"""

    def test_what_is_not_a_contained_resource_is_named(self):
        for contained, where in (({}, 'ValueSet.contained'), (['text'], 'ValueSet.contained[0]'),
                                 ([value_set(), {'id': 'a'}], 'ValueSet.contained[1]')):
            with self.subTest(contained=contained), self.assertRaises(ResourceError) as raised:
                check_resource(value_set(contained=contained), 'tx-resource')
            self.assertEqual(raised.exception.expression, where)

    def test_a_contained_value_set_is_found_from_those_it_contains(self):
        inner = {'resourceType': 'ValueSet', 'id': 'inner', 'status': 'active'}
        outer = TxResource(value_set(contained=[{'resourceType': 'CodeSystem', 'id': 'other'}, inner]))
        self.assertEqual(outer.contained('#inner').data, inner)
        self.assertEqual(outer.contained('#inner').contained('#inner').data, inner)  # through its container
        for reference in ('#other', '#none', 'inner', None):
            with self.subTest(reference=reference):
                self.assertIsNone(outer.contained(reference))

    def test_only_the_extension_an_r5_element_is_read_from_is_taken(self):
        kept = {'url': 'http://example.org/other', 'valueCode': 'x'}
        shaped = r5_shaped(value_set(compose={
            'extension': [kept, {'url': EXT_COMPOSE_PROPERTY, 'valueString': 'definition'}], 'include': ['text']}))
        self.assertEqual(shaped['compose'], {'extension': [kept], 'property': ['definition'], 'include': ['text']})
        self.assertEqual(r5_shaped(code_system(concepts=['text']))['concept'], ['text'])


if __name__ == '__main__':
    unittest.main()
