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
- no target at all: the engine says what's missing.
Every other request, about a target OCL stores, goes to the stored path, which answers it as if nothing were carried.
A CodeableConcept of several codings about stored content is the engine's at the type level, since the stored path
refuses it (not when an OCL path names its target, which only the stored path reads). The rule matches by canonical and
resource type; versions are the engine's to resolve, and when its version rules pick a stored value set or concept
map, it hands the request back (context.StoredRepository) with the version chosen; it hands back a stored code system
too, for $lookup and $subsumes, which read its hierarchy as the API does; and a $translate with no map named about
codes no carried map has a group for, when their code system or the one asked for is stored. Inside an engine answer,
stored code systems and value sets are read through core.fhir.stored.

Supplements are out of scope, and never ignored: the engine refuses one where it would be used (a carried value set's,
a code system's in play, a global one of a code system a stored import's expansion holds); and before the stored path
answers, at the type or the instance level, any supplement the request carries globally or names by useSupplement is
refused as not supported yet (operations.refuse_supplements_on_stored), one about another code system included,
since the stored path reads none.

The parts: api (what the engine asks of a code system), operations (dispatch and running an operation), context (the
request: its resources, inputs, limits and resolution), definition (a carried value set's definition, read beside OCL's
evaluation of it), codesystem (a carried code system), resources (reading what's carried), params, versions, languages,
designations, messages, outcome; validate, expand, lookup and translate (the operations: expand and lookup over OCL's
own evaluation, in the request's workspace, core.fhir.workspace; $subsumes of a carried code system is
core.fhir.ops.subsumes's, over its loaded rows); r4 (writing answers as R4) and builtin (FHIR's own).
"""
