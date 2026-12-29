"""
Tests for a code system the request carries (core.fhir.engine.codesystem.InMemoryCodeSystem), over the HL7
Terminology Ecosystem IG's test code systems: the code system, its concepts, status and selectability as the IG reads
them, and the hierarchy by nesting and by a property meaning parent. Filters are OCL's evaluation's
(core.collections.filters), not the reader's.
"""
import unittest

from core.fhir.engine import ig_fixtures
from core.fhir.engine.api import Designation
from core.fhir.engine.codesystem import InMemoryCodeSystem, value_text
from core.fhir.engine.languages import Languages
from core.fhir.engine.resources import TxResource


def provider(resource):
    return InMemoryCodeSystem(TxResource(resource))


def codes(system, concepts):
    return [system.code(concept) for concept in concepts]


class CodeSystemTest(unittest.TestCase):
    def setUp(self):
        self.simple = provider(ig_fixtures.simple())

    def test_the_code_system(self):
        simple = self.simple
        self.assertEqual((simple.system(), simple.version(), simple.name(), simple.title(), simple.content_mode(),
                          simple.default_language(), simple.is_case_sensitive(), simple.version_needed(),
                          simple.total_count(), simple.has_parents(), simple.supplements()),
                         ('http://hl7.org/fhir/test/CodeSystem/simple', '0.1.0', 'SimpleTestCodeSystem',
                          'Simple Test Code System', 'complete', 'en', True, False, 7, True, []))
        self.assertEqual(simple.status(), {'status': 'active', 'standards_status': None, 'experimental': False})
        self.assertEqual([item['code'] for item in simple.property_definitions()],
                         ['dup', 'prop', 'status', 'notSelectable'])
        self.assertEqual(provider(ig_fixtures.version_code_system()).version_algorithm(), 'semver')

    def test_its_concepts(self):
        code1 = self.simple.locate('code1')
        self.assertEqual((self.simple.code(code1), self.simple.display(code1), self.simple.definition(code1)),
                         ('code1', 'Display 1', 'My first code'))
        self.assertEqual(self.simple.properties(code1), [{'code': 'prop', 'valueCode': 'old'}])
        self.assertIsNone(self.simple.locate('CODE1'))
        self.assertIsNone(self.simple.locate('nope'))
        self.assertIsNone(self.simple.locate(None))

    def test_designations_display_first(self):
        code2 = self.simple.locate('code2')
        self.assertEqual(self.simple.designations(code2), [
            Designation(True, 'active', 'en', None, 'Display 2', [], True),
            Designation(False, 'active', 'de', None, 'Anzeige 2', [], False)])
        code1 = self.simple.locate('code1')
        self.assertEqual(self.simple.designations(code1)[1], Designation(
            False, 'active', 'en', {'system': 'http://hl7.org/fhir/test/CodeSystem/designations',
                                    'code': 'olde-english'}, 'mine own first code', [], True))

    def test_the_display_for_languages(self):
        code2 = self.simple.locate('code2')
        self.assertEqual(self.simple.display(code2, Languages.parse('de')), 'Anzeige 2')
        self.assertEqual(self.simple.display(code2, Languages.parse('en')), 'Display 2')
        self.assertEqual(self.simple.display(code2, Languages.parse('fr', wildcard=True)), 'Display 2')
        self.assertIsNone(self.simple.display(code2, Languages.parse('fr')))

    def test_case_insensitive(self):
        system = provider(ig_fixtures.case_insensitive())
        self.assertFalse(system.is_case_sensitive())
        self.assertEqual(system.code(system.locate('CODE1')), 'code1')

    def test_extensions_and_item_weight(self):
        resource = ig_fixtures.simple()
        weight = {'url': 'http://hl7.org/fhir/StructureDefinition/itemWeight', 'valueDecimal': 2.5}
        resource['concept'][0]['extension'] = [weight]
        system = provider(resource)
        self.assertEqual(system.extensions(system.locate('code1')), [weight])
        self.assertEqual(system.item_weight(system.locate('code1')), 2.5)
        self.assertIsNone(system.item_weight(system.locate('code3')))


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.system = provider(ig_fixtures.statuses())

    def status_of(self, code):
        concept = self.system.locate(code)
        return (self.system.get_status(concept), self.system.is_inactive(concept), self.system.is_deprecated(concept))

    def test_the_status_property(self):
        self.assertEqual(self.status_of('active'), (None, False, False))
        self.assertEqual(self.status_of('inactive'), ('inactive', True, False))
        self.assertEqual(self.status_of('retired'), ('retired', True, False))
        self.assertEqual(self.status_of('deprecated'), ('deprecated', False, True))

    def test_the_inactive_property_and_the_standards_status_extension(self):
        self.assertEqual(self.status_of('flagged'), ('inactive', True, False))
        self.assertEqual(self.status_of('withdrawn'), ('withdrawn', True, False))

    def test_a_withdrawn_designation(self):
        withdrawn = self.system.locate('withdrawn')
        self.assertEqual(self.system.designations(withdrawn)[1].status, 'withdrawn')


class NotSelectableTest(unittest.TestCase):
    def abstract(self, variant):
        system = provider(ig_fixtures.not_selectable(variant))
        return [system.is_abstract(system.locate(code)) for code in ('codeU', 'codeS', 'codeNS')]

    def test_the_standard_property_whatever_its_code(self):
        self.assertEqual(self.abstract('prop'), [False, False, True])
        self.assertEqual(self.abstract('reprop'), [False, False, True])
        self.assertEqual(self.abstract('noprop'), [False, False, True])

    def test_another_uri_is_another_property(self):
        self.assertEqual(self.abstract('unprop'), [False, False, False])


class HierarchyTest(unittest.TestCase):
    def test_by_nesting(self):
        simple = provider(ig_fixtures.simple())
        code2 = simple.locate('code2')
        self.assertEqual(codes(simple, simple.roots()), ['code1', 'code2', 'code3'])
        self.assertEqual(codes(simple, simple.children(code2)), ['code2a', 'code2b'])
        self.assertEqual(codes(simple, simple.parents(simple.locate('code2aI'))), ['code2a'])
        self.assertEqual(codes(simple, reversed(simple.children(code2))), ['code2b', 'code2a'])
        self.assertEqual(len(simple.children(code2)), 2)
        self.assertEqual(simple.code(simple.children(code2)[1]), 'code2b')
        self.assertEqual(codes(simple, simple.iterate_all()),
                         ['code1', 'code2', 'code2a', 'code2aI', 'code2aII', 'code2b', 'code3'])
        self.assertTrue(simple.subsumes(code2, simple.locate('code2aII')))
        self.assertTrue(simple.subsumes(code2, code2))
        self.assertFalse(simple.subsumes(simple.locate('code2a'), simple.locate('code2b')))
        self.assertFalse(simple.subsumes(simple.locate('code2aI'), code2))

    def test_by_a_property_meaning_parent_with_two_parents(self):
        system = provider(ig_fixtures.parents())
        self.assertTrue(system.has_parents())
        self.assertEqual(codes(system, system.roots()), ['ROOT', 'C'])
        self.assertEqual(codes(system, system.children(system.locate('ROOT'))), ['A', 'B'])
        self.assertEqual(codes(system, system.parents(system.locate('AB'))), ['A', 'B'])
        self.assertTrue(system.subsumes(system.locate('B'), system.locate('AB1')))
        self.assertFalse(system.subsumes(system.locate('A'), system.locate('B')))
        self.assertEqual(codes(system, system.iterate_all()), ['ROOT', 'A', 'AB', 'AB1', 'B', 'C'])

    def test_a_child_property_and_a_cycle(self):
        resource = {'resourceType': 'CodeSystem', 'url': 'http://example.org/cs', 'content': 'complete',
                    'concept': [{'code': 'a', 'property': [{'code': 'child', 'valueCode': 'b'}]},
                                {'code': 'b', 'property': [{'code': 'parent', 'valueCode': 'c'}]},
                                {'code': 'c', 'property': [{'code': 'parent', 'valueCode': 'b'}]}]}
        system = provider(resource)
        self.assertEqual(codes(system, system.children(system.locate('a'))), ['b'])
        self.assertTrue(system.subsumes(system.locate('a'), system.locate('c')))
        self.assertTrue(system.subsumes(system.locate('c'), system.locate('b')))  # a cycle: each subsumes the other
        self.assertEqual(sorted(codes(system, system.iterate_all())), ['a', 'b', 'c'])


class PropertyValueTest(unittest.TestCase):
    def test_a_property_value_as_text(self):
        for item, text in (({'valueCoding': {'code': 'a'}}, 'a'), ({'valueBoolean': True}, 'true'),
                           ({'valueBoolean': False}, 'false'), ({'valueDecimal': 2.0}, '2'),
                           ({'valueDecimal': 2.5}, '2.5'), ({'valueString': 'x'}, 'x'), ({'code': 'none'}, None)):
            with self.subTest(item=item):
                self.assertEqual(value_text(item), text)
