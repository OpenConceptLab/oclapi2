import time
from types import SimpleNamespace

from core.collections.evaluation import EvaluationTooCostly, EvaluationUnavailable
from core.common.tests import OCLTestCase
from core.fhir.constants import FHIR_WORKSPACE_TOGGLE
from core.fhir.engine import ig_fixtures
from core.fhir.engine.outcome import Issue
from core.fhir.outcomes import NotSupportedError
from core.fhir.parameters import FhirParameters
from core.fhir.resolve import FhirResolver
from core.fhir.workspace.requests import request_workspace
from core.fhir.workspace.tests import carried, code_system, set_toggle
from core.fhir.workspace.workspace import WorkspaceInvalid, WorkspaceUnsupported
from core.sources.models import Source


def request(*items):
    return FhirParameters(list(items))


class RequestWorkspaceTest(OCLTestCase):
    @staticmethod
    def context(seconds=30, supplements=()):
        return SimpleNamespace(resources=carried(ig_fixtures.simple(), ig_fixtures.simple_all()),
                               deadline=time.monotonic() + seconds, workspace=None,
                               params=SimpleNamespace(use_supplements=list(supplements)))

    def test_open_with_the_request_s_version_parameters_while_used(self):
        context = self.context(supplements=['http://x/supplement|1.0.0'])
        url = ig_fixtures.simple()['url']
        parameters = request(('system-version', f'{url}|0.1.0'), ('force-system-version', 7), ('url', 'x'))
        with request_workspace(context, parameters, FhirResolver({}, None)) as workspace:
            self.assertIs(context.workspace, workspace)
            self.assertEqual(workspace.parameters, {'system-version': [f'{url}|0.1.0']})
            self.assertEqual(workspace.supplements, ('http://x/supplement|1.0.0',))  # as useSupplement names them
            self.assertTrue(workspace.evaluation.is_request_time)
            self.assertLessEqual(workspace.seconds, 30)
        self.assertIsNone(context.workspace)
        self.assertFalse(workspace.evaluation.is_request_time)

    def test_failures_as_fhir_answers(self):
        cases = [
            (WorkspaceUnsupported('No such filter here.'), NotSupportedError, 'not-supported'),
            (EvaluationUnavailable('Near the limit.'), NotSupportedError, 'not-supported'),
            (EvaluationTooCostly(), Issue, 'too-costly'),
            (WorkspaceInvalid('Loops.', value_set='http://x/vs'), Issue, 'vs-invalid'),
        ]
        for raised, answered, tx_type in cases:
            context = self.context()
            with self.subTest(type(raised).__name__):
                with self.assertRaises(answered) as caught:
                    with request_workspace(context, request(), FhirResolver({}, None)):
                        raise raised
                self.assertEqual(caught.exception.tx_issue_type, tx_type)
                self.assertIsNone(context.workspace)
        self.assertEqual(caught.exception.message_id, 'VALUESET_CIRCULAR_REFERENCE')
        self.assertIn('http://x/vs', caught.exception.message)

    def test_turned_off_is_not_supported(self):
        set_toggle(FHIR_WORKSPACE_TOGGLE, False)
        with self.assertRaises(NotSupportedError) as caught:
            with request_workspace(self.context(), request(), FhirResolver({}, None)):
                raise AssertionError('never opened')
        self.assertEqual(caught.exception.status_code, 422)

    def test_what_ocl_can_t_store_is_not_supported(self):
        url = 'http://example.org/fhir/CodeSystem/odd'
        for fields in ({'hierarchyMeaning': 'x' * 51}, {'version': '9' * 5000}, {'version': '1.0.' + '9' * 5000}):
            context = self.context()
            context.resources = carried(code_system(url, ['a'], **{'version': '1', **fields}),
                                        code_system(url, ['a'], version='2'))
            with self.subTest(list(fields)), self.assertRaises(NotSupportedError) as caught:
                with request_workspace(context, request(), FhirResolver({}, None)) as workspace:
                    workspace.resolve(Source, url)
            self.assertEqual(caught.exception.status_code, 422)

    def test_no_time_left_is_too_costly(self):
        with self.assertRaises(Issue) as caught:
            with request_workspace(self.context(seconds=-1), request(), FhirResolver({}, None)):
                raise AssertionError('never opened')
        self.assertEqual(caught.exception.tx_issue_type, 'too-costly')
