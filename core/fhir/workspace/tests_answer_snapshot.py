"""
The FHIR operations' answers to the HL7 Terminology Ecosystem IG's general-mode cases, recorded once and compared
after: a snapshot oracle for moving an operation onto OCL's evaluation without changing what it answers.

FHIR_TX_TESTS_PACKAGE names the unpacked test package; FHIR_ANSWER_SNAPSHOT a JSON file; FHIR_ANSWER_SNAPSHOT_MODE is
record (write the answers there) or compare (the default: compare with what's there, each difference reported);
FHIR_ANSWER_OPERATIONS the operations (comma-separated: expand, lookup, subsumes; all three by default), which must be
the ones recorded, every case recorded replayed. Skipped without a package or a file.
An $expand answer is compared as the IG's runner compares one (normal).
"""
import json
import os
import unittest
from collections import Counter

from core.common.tests import OCLTestCase
from core.fhir import outcomes
from core.fhir.engine.outcome import Issue
from core.fhir.ops import expand, lookup, subsumes
from core.fhir.resolve import FhirResolver
from core.fhir.parameters import FhirParameters
from core.fhir.engine.context import StoredRepository

IG_PACKAGE = os.environ.get('FHIR_TX_TESTS_PACKAGE')
SNAPSHOT = os.environ.get('FHIR_ANSWER_SNAPSHOT')
OPERATIONS = {'lookup': lookup.lookup, 'subsumes': subsumes.subsumes, 'expand': expand.expand}


def request_of(request, setup=()):
    """A request's FhirParameters: its Parameters resource, with each setup resource as a tx-resource."""
    return FhirParameters.from_resource({'resourceType': 'Parameters', 'parameter': [
        *(request.get('parameter') or []), *({'name': 'tx-resource', 'resource': item} for item in setup)]})


def normal(value):
    """An expansion as the IG's runner compares it: its identifier and timestamp left out, its contains sorted by code
    (system, version) at each level, its parameters by name (then value)."""
    if isinstance(value, StoredRepository):
        return {'stored': value.url}
    value = json.loads(json.dumps(value, default=str))
    expansion = value.get('expansion') or {}
    expansion.pop('identifier', None)
    expansion.pop('timestamp', None)
    if 'parameter' in expansion:
        expansion['parameter'] = sorted(expansion['parameter'], key=lambda item: (item.get('name'), json.dumps(item)))

    def sort(contains):
        for entry in contains:
            if 'contains' in entry:
                entry['contains'] = sort(entry['contains'])
        return sorted(contains, key=lambda entry: (entry.get('code') or '', entry.get('system') or '',
                                                   entry.get('version') or ''))
    if 'contains' in expansion:
        expansion['contains'] = sort(expansion['contains'])
    return value


def differences(left, right, path=''):
    """Where two answers differ, as paths"""
    if isinstance(left, dict) and isinstance(right, dict):
        found = []
        for key in sorted(set(left) | set(right)):
            if key not in left or key not in right:
                found.append(f'{path}.{key}: {"only now" if key not in left else "only recorded"}')
            else:
                found += differences(left[key], right[key], f'{path}.{key}')
        return found
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return [f'{path}: {len(left)} recorded, {len(right)} now']
        return [item for index, (one, other) in enumerate(zip(left, right))
                for item in differences(one, other, f'{path}[{index}]')]
    return [] if left == right else [f'{path}: recorded {json.dumps(left)[:200]} / now {json.dumps(right)[:200]}']


def answer_of(operation, parameters):
    """An operation's answer, as compared: its output, or its OperationOutcome"""
    try:
        found = OPERATIONS[operation](parameters, FhirResolver({}, None))
    except outcomes.FhirError as error:
        return {'status': error.status_code, 'outcome': error.outcome()}
    except Issue as issue:
        return {'status': issue.status, 'outcome': issue.as_dict()}
    if isinstance(found, dict) and 'engine_value_set' in found:
        return normal(found['engine_value_set'])
    return json.loads(json.dumps(found, default=str))


@unittest.skipUnless(IG_PACKAGE and SNAPSHOT, 'no IG test package or snapshot file named')
class AnswerSnapshotTest(OCLTestCase):
    @staticmethod
    def read(name):
        with open(os.path.join(IG_PACKAGE, 'tests', name), encoding='utf-8') as file:
            return json.load(file)

    def test_answers(self):
        operations = sorted((os.environ.get('FHIR_ANSWER_OPERATIONS') or 'expand,lookup,subsumes').split(','))
        answers = {}
        for suite in self.read('test-cases.json')['suites']:
            if suite.get('mode') != 'general':
                continue
            setup = [self.read(name) for name in suite.get('setup') or []]
            for test in suite['tests']:
                if test.get('operation') in operations and test.get('request'):
                    answers[f"{suite['name']}/{test['name']}"] = answer_of(
                        test['operation'], request_of(self.read(test['request']), setup))
        if os.environ.get('FHIR_ANSWER_SNAPSHOT_MODE') == 'record':
            with open(SNAPSHOT, 'w', encoding='utf-8') as file:
                json.dump({'operations': operations, 'answers': answers}, file, indent=1, sort_keys=True)
            print(f'\nrecorded {len(answers)} answers')
            return
        with open(SNAPSHOT, encoding='utf-8') as file:
            snapshot = json.load(file)
        # the same operations, and every case recorded replayed: none passes by being left out
        self.assertEqual(snapshot['operations'], operations)
        recorded = snapshot['answers']
        self.assertEqual(sorted(recorded), sorted(answers))
        found = {name: differences(recorded.get(name), answer)[:6] for name, answer in answers.items()
                 if recorded.get(name) != answer}
        print('\nagainst the snapshot:', dict(Counter('differ' if name in found else 'match' for name in answers)))
        for name, detail in found.items():
            print(name, *detail, sep='\n    ')
        self.assertEqual(found, {})
