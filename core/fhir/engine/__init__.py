"""
The request-scoped terminology engine: the FHIR terminology operations over the code systems, value sets and concept
maps a request carries (tx-resource, an inline valueSet or codeSystem), as the HL7 Terminology Ecosystem IG asks of a
general-purpose server, with OCL's stored content behind them. Nothing a request carries is saved.

Which requests it answers (core.fhir.engine.operations.takes, one rule for every operation), only when the request
carries terminology resources:
- an inline target (valueSet, codeSystem);
- a target (url, system, valueSet...) carried at the top level of the request: a contained resource only resolves
  inside its container;
- a target OCL doesn't store, or doesn't show the caller: a FHIR built-in (core.fhir.engine.builtin), or one nobody
  has;
- no target at all: the engine says what's missing;
- any request carrying a global supplement, the one case where carried content could change the answer about stored
  content: the engine refuses it where it would be used.
Every other request, about a target OCL stores, goes to the stored path, which answers it as if nothing were carried.
A CodeableConcept of several codings about stored content is the engine's at the type level, since the stored path
refuses it. The rule matches by canonical and resource type; versions are the engine's to resolve, and when its version
rules pick a stored value set or concept map, it hands the request back (context.StoredRepository) with the version
chosen. Inside an engine answer, stored code systems and value sets are read through core.fhir.stored.

The parts: api (what the engine asks of a code system), operations (dispatch and running an operation), context (the
request: its resources, inputs, limits and resolution), valuesets (a value set's compose), codesystem (a carried code
system), resources (reading what's carried), params, versions, languages, designations, messages, outcome; validate,
expand, lookup, subsumes and translate (the operations); r4 (writing answers as R4) and builtin (FHIR's own).
"""
