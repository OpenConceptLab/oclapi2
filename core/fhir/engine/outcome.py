"""
The engine's issues, as the HL7 Terminology Ecosystem IG asks every error, warning and note to be reported
(requirements.md, "Issues and Messages"): a severity, an issue type (code), a tx-issue-type coding and a text in
details, the expression naming the part of the request it's about (and the same location, which R4 still reads), and
the server's own message id in the operationoutcome-message-id extension.

- Issue is one, and the exception that fails a request: raised, core.fhir.engine.operations answers it as an
  OperationOutcome with its status (422 unless it says otherwise) and the issues it carries in `extra`.
- Issues is a request's issues in the order found, each once: the `issues` OperationOutcome of $validate-code.
"""
from core.fhir.outcomes import MESSAGE_ID_EXTENSION as MESSAGE_ID, TX_ISSUE_TYPE_SYSTEM as TX_ISSUE_TYPE


class Issue(Exception):
    """One issue. Raised, it fails the request with `status`."""

    def __init__(  # pylint: disable=too-many-arguments
            self, severity, code, tx_type, message, *, expression=None, message_id=None, status=422, extra=()):
        super().__init__(message)
        self.severity, self.code, self.tx_issue_type, self.message = severity, code, tx_type, message
        self.expression = [expression] if isinstance(expression, str) else list(expression or [])
        self.message_id, self.status, self.extra = message_id, status, list(extra)

    def key(self):
        """What makes two issues the same one."""
        return self.severity, self.code, self.tx_issue_type, self.message, tuple(self.expression)

    def as_dict(self):
        """The OperationOutcome.issue."""
        result = {}
        if self.message_id:
            result['extension'] = [{'url': MESSAGE_ID, 'valueString': self.message_id}]
        result.update({
            'severity': self.severity,
            'code': self.code,
            'details': {'coding': [{'system': TX_ISSUE_TYPE, 'code': self.tx_issue_type}], 'text': self.message},
        })
        if self.expression:
            result['location'] = list(self.expression)
            result['expression'] = list(self.expression)
        return result


class Issues:
    """A request's issues, in the order found, each once."""

    def __init__(self, issues=()):
        self.items, self.keys = [], set()
        for issue in issues:
            self.add(issue)

    def add(self, issue):
        if issue.key() not in self.keys:
            self.keys.add(issue.key())
            self.items.append(issue)

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)

    def errors(self):
        return [issue for issue in self.items if issue.severity in ('error', 'fatal')]

    def has_errors(self):
        return bool(self.errors())

    def outcome(self):
        """The OperationOutcome holding them, or None when there are none."""
        if not self.items:
            return None
        return {'resourceType': 'OperationOutcome', 'issue': [issue.as_dict() for issue in self.items]}
