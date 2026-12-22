"""
An input with a NUL character is a 400 naming it, whichever way it comes (core.fhir.parameters.refuse_nul): FHIR's text
has none, and PostgreSQL can't be asked for one.
"""
from django.http import QueryDict
from django.test import SimpleTestCase

from core.fhir import outcomes
from core.fhir.parameters import FhirParameters

SYSTEM = 'http://example.org/fhir/CodeSystem/a'


class NulTest(SimpleTestCase):
    def assert_refused(self, name, read):
        with self.assertRaises(outcomes.InvalidError) as raised:
            read()
        self.assertEqual(raised.exception.expression, name)

    def test_in_a_query_string(self):
        for name, value in (('code', 'a%00'), ('version', '1%2500'), ('url', f'{SYSTEM}%7C%00'), ('filter', '%00')):
            with self.subTest(name):
                self.assert_refused(name, lambda query=f'{name}={value}': FhirParameters.query_items(QueryDict(query)))

    def test_in_a_parameters_resource(self):
        for name, value in (
                ('coding', {'valueCoding': {'code': 'a', 'version': '\x00'}}),
                ('coding', {'valueCoding': {'code': '\x00', 'coding': []}}),
                ('coding', {'valueCoding': {'code': '\x00', 'resourceType': 'x'}}),
                ('codeableConcept', {'valueCodeableConcept': {'coding': [f'{SYSTEM}|\x00']}}),
                ('codeableConcept', {'valueCodeableConcept': {'coding': [{'code': 'a'}, {'system': '%00'}]}}),
                ('system-version', {'valueUri': f'{SYSTEM}|\x00'})):
            with self.subTest(name):
                self.assert_refused(name, lambda item={'name': name, **value}: FhirParameters.from_resource(
                    {'parameter': [item]}))

    def test_a_code_or_free_text_that_spells_one_is_read_as_written(self):
        items = FhirParameters.from_resource({'parameter': [
            {'name': 'code', 'valueCode': 'a%00'}, {'name': 'codeA', 'valueCode': 'a%00'},
            {'name': 'codingB', 'valueString': f'{SYSTEM}|a%00'}, {'name': 'display', 'valueString': '100%00'},
            {'name': 'coding', 'valueCoding': {'code': 'a%00', 'system': SYSTEM}}]}).items
        self.assertEqual([name for name, _ in items], ['code', 'codeA', 'codingB', 'display', 'coding'])
