"""
Tests for the engine's issues (core.fhir.engine.outcome): each one as the HL7 Terminology Ecosystem IG asks an issue to
be written (severity, code, details.coding from tx-issue-type, details.text, expression, the message id), and a
request's issues as one OperationOutcome.
"""
import pickle
import unittest

from core.fhir.engine.outcome import Issue, Issues, MESSAGE_ID, TX_ISSUE_TYPE


class IssueTest(unittest.TestCase):
    def test_an_issue_as_the_ig_writes_one(self):
        issue = Issue('error', 'not-found', 'not-found', "The code system 'http://example.org/cs' is unknown",
                      expression='Coding.system', message_id='UNKNOWN_CODESYSTEM')
        self.assertEqual(issue.as_dict(), {
            'extension': [{'url': MESSAGE_ID, 'valueString': 'UNKNOWN_CODESYSTEM'}],
            'severity': 'error',
            'code': 'not-found',
            'details': {'coding': [{'system': TX_ISSUE_TYPE, 'code': 'not-found'}],
                        'text': "The code system 'http://example.org/cs' is unknown"},
            'location': ['Coding.system'],
            'expression': ['Coding.system'],
        })

    def test_without_an_expression_or_a_message_id_it_has_neither(self):
        written = Issue('information', 'business-rule', 'status-check', 'A draft').as_dict()
        for key in ('extension', 'location', 'expression'):
            self.assertNotIn(key, written)

    def test_several_expressions(self):
        written = Issue('warning', 'invalid', 'vs-invalid', 'x', expression=['version', 'Coding.version']).as_dict()
        self.assertEqual(written['expression'], ['version', 'Coding.version'])
        self.assertEqual(written['location'], ['version', 'Coding.version'])

    def test_it_is_the_exception_that_fails_a_request(self):
        issue = Issue('error', 'too-costly', 'too-costly', 'Too many codes')
        self.assertIsInstance(issue, Exception)
        self.assertEqual((str(issue), issue.message, issue.tx_issue_type, issue.status, issue.extra),
                         ('Too many codes', 'Too many codes', 'too-costly', 422, []))
        other = Issue('error', 'not-found', 'not-found', 'Gone', status=404,
                      extra=[Issue('warning', 'invalid', 'vs-invalid', 'Also')])
        self.assertEqual((other.status, [item.message for item in other.extra]), (404, ['Also']))

    def test_the_text_and_type_are_kept_as_given(self):
        issue = Issue('error', 'code-invalid', 'not-in-vs', "The code 'a' is not in the value set 'b'",
                      expression=('code',))
        self.assertEqual((issue.severity, issue.code, issue.expression), ('error', 'code-invalid', ['code']))

    def test_pickled_it_is_the_same_issue(self):
        """As a parallel test run sends a failure on to name the test it's from"""
        issue = Issue('error', 'too-costly', 'too-costly', 'Too slow.', expression='url', message_id='TOO_SLOW',
                      status=400, extra=['more'])
        again = pickle.loads(pickle.dumps(issue))
        self.assertIsInstance(again, Issue)
        self.assertEqual((str(again), vars(again)), (str(issue), vars(issue)))


class IssuesTest(unittest.TestCase):
    def test_in_the_order_added_without_repeats(self):
        issues = Issues()
        first = Issue('error', 'not-found', 'not-found', 'One', expression='system')
        issues.add(first)
        issues.add(Issue('warning', 'invalid', 'vs-invalid', 'Two'))
        issues.add(Issue('error', 'not-found', 'not-found', 'One', expression='system'))
        self.assertEqual([issue.message for issue in issues], ['One', 'Two'])
        self.assertEqual(len(issues), 2)

    def test_errors(self):
        issues = Issues([Issue('warning', 'invalid', 'vs-invalid', 'Two')])
        self.assertFalse(issues.has_errors())
        issues.add(Issue('error', 'not-found', 'not-found', 'One'))
        self.assertTrue(issues.has_errors())
        self.assertEqual([issue.message for issue in issues.errors()], ['One'])

    def test_as_an_operation_outcome(self):
        self.assertIsNone(Issues().outcome())
        self.assertFalse(Issues())
        issue = Issue('error', 'not-found', 'not-found', 'One')
        self.assertEqual(Issues([issue]).outcome(), {'resourceType': 'OperationOutcome', 'issue': [issue.as_dict()]})


if __name__ == '__main__':
    unittest.main()
