"""
Tests for what the engine asks of a code system (core.fhir.engine.api): what a reader that says nothing more than its
concepts is taken to be, and the walk of every concept.
"""
import unittest

from core.fhir.engine.api import CodeSystemProvider


class Letters(CodeSystemProvider):
    """a > (b > c), d: only what a reader must say."""
    TREE = {'a': ['b'], 'b': ['c'], 'c': [], 'd': []}

    def system(self):
        return 'http://example.org/letters'

    def version(self):
        return '1'

    def locate(self, code):
        return code if code in self.TREE else None

    def code(self, concept):
        return concept

    def display(self, concept, languages=None):
        return concept.upper()

    def designations(self, concept):
        return []

    def roots(self):
        return ['a', 'd']

    def children(self, concept):
        return self.TREE[concept]

    def subsumes(self, ancestor, concept):
        return ancestor == concept or any(self.subsumes(child, concept) for child in self.children(ancestor))


class CodeSystemProviderTest(unittest.TestCase):
    def setUp(self):
        self.letters = Letters()

    def test_every_concept_depth_first_in_definition_order(self):
        self.assertEqual(list(self.letters.iterate_all()), ['a', 'b', 'c', 'd'])

    def test_a_code_system_that_says_no_more_is_a_complete_case_sensitive_flat_one(self):
        letters = self.letters
        self.assertEqual(letters.name(), 'http://example.org/letters')
        self.assertEqual(letters.content_mode(), 'complete')
        self.assertTrue(letters.is_case_sensitive())
        self.assertFalse(letters.version_needed())
        self.assertFalse(letters.has_parents())
        self.assertEqual(letters.status(), {})
        for unsaid in (letters.title, letters.default_language, letters.version_algorithm, letters.value_set,
                       letters.total_count):
            with self.subTest(unsaid.__name__):
                self.assertIsNone(unsaid())
        self.assertEqual((letters.property_definitions(), letters.supplements()), ([], []))

    def test_a_concept_it_says_no_more_of_is_active_selectable_and_has_no_extras(self):
        letters = self.letters
        self.assertFalse(letters.is_abstract('a') or letters.is_inactive('a') or letters.is_deprecated('a'))
        for unsaid in (letters.definition, letters.get_status, letters.item_weight):
            with self.subTest(unsaid.__name__):
                self.assertIsNone(unsaid('a'))
        self.assertEqual((letters.properties('a'), letters.extensions('a'), letters.parents('a')), ([], [], []))


if __name__ == '__main__':
    unittest.main()
