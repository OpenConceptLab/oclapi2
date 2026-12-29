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

    def test_a_carried_resource_is_left_to_what_reads_it(self):
        """Its version isn't a Coding's: '%00' in it is three characters. An input that isn't a resource's is read as a
        Coding, whatever it holds or however it's given"""
        carried = {'resourceType': 'CodeSystem', 'url': SYSTEM, 'version': '1%00', 'code': '\x00'}
        for name in ('tx-resource', 'valueSet', 'codeSystem'):
            with self.subTest(name):
                items = FhirParameters.from_resource({'parameter': [{'name': name, 'resource': carried}]}).items
                self.assertEqual(items, [(name, carried)])
        self.assert_refused('coding', lambda: FhirParameters.from_resource(
            {'parameter': [{'name': 'coding', 'resource': carried}]}))
        self.assert_refused('codeSystem', lambda: FhirParameters.from_resource(
            {'parameter': [{'name': 'codeSystem', 'valueUri': f'{SYSTEM}\x00'}]}))

    def test_a_code_or_free_text_that_spells_one_is_read_as_written(self):
        items = FhirParameters.from_resource({'parameter': [
            {'name': 'code', 'valueCode': 'a%00'}, {'name': 'codeA', 'valueCode': 'a%00'},
            {'name': 'codingB', 'valueString': f'{SYSTEM}|a%00'}, {'name': 'display', 'valueString': '100%00'},
            {'name': 'coding', 'valueCoding': {'code': 'a%00', 'system': SYSTEM}}]}).items
        self.assertEqual([name for name, _ in items], ['code', 'codeA', 'codingB', 'display', 'coding'])
