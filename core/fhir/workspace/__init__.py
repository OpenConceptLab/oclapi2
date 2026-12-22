"""
The throwaway workspace: the code systems and value sets a FHIR request carries (tx-resource, an inline valueSet or
codeSystem), evaluated by OCL's own expansion model, so carried and stored content take the same code paths
(CollectionReference, Expansion.add_references, $cascade, the reference filters).

- Loading (core.fhir.workspace.loader): a carried CodeSystem becomes a Source with its versions and concepts, a
  carried ValueSet a Collection with its versions and references, inside one transaction that is always rolled back
  (ExpansionEvaluation.at_request_time). A resource is loaded only when resolution first asks for its canonical: the
  value set evaluated, the value sets it imports, the code systems they include. Nothing is kept: rows are rolled back,
  and while the workspace is open, search index writes, tasks, cache writes and on_commit hooks are refused
  (core.side_effects). Ids a rollback uses aren't given back, so the evaluation refuses to open once a 32-bit link
  sequence nears its limit (EvaluationUnavailable).
- Resolution (WorkspaceEvaluation): what references, value sets and the version parameters name resolves first to
  what the request carries, then to OCL's stored content under the request's FhirResolver and FHIR's version rules,
  then to FHIR's built-ins, only for a canonical OCL stores no copy of.
- One deadline, from the request's time limit, covers loading, evaluating and answering: each statement gets the time
  left, loops check it, and running out is EvaluationTooCostly.
- OCL's FHIR_WORKSPACE_TOGGLE turns it off: Workspace.open() refuses (WorkspaceOff) before it opens a transaction or
  writes a row, for every request; the FHIR operations answer not-supported for one that carries content
  (core.fhir.engine.operations.refuse_when_off), and every other request is the stored path's.
"""
