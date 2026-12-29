"""Tests for what makes a compose invalid as it's written (core.value_sets.compose.compose_errors)."""
import unittest

from core.value_sets.compose import compose_errors

SYSTEM = 'http://example.org/fhir/CodeSystem/c'


class ComposeErrorsTest(unittest.TestCase):
    def assert_error(self, compose, *expected):
        errors = compose_errors(compose)
        self.assertEqual([error.partition(':')[0] for error in errors], list(expected), errors)

    def test_a_well_formed_compose(self):
        self.assert_error({'include': [{'system': SYSTEM, 'concept': [{'code': 'a'}]}, {'system': SYSTEM, 'filter': [
            {'property': 'concept', 'op': 'is-a', 'value': 'a'}]}], 'exclude': [{'valueSet': ['http://x.org/vs']}]})

    def test_an_element_that_is_not_the_shape_fhir_makes_it(self):
        self.assert_error('text', 'compose')
        self.assert_error({'include': {'system': SYSTEM}}, 'compose.include')
        self.assert_error({'include': [{'system': SYSTEM}], 'exclude': ['text']}, 'compose.exclude[0]')

    def test_every_error_is_named_where_it_is(self):
        self.assert_error({'include': ['text', {'system': SYSTEM, 'concept': 'a'}], 'exclude': 'text'},
                          'compose.include[0]', 'compose.include[1].concept', 'compose.exclude')


if __name__ == '__main__':
    unittest.main()
