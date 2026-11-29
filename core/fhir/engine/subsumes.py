"""
CodeSystem $subsumes on a code system the request carries (tx-resource) or FHIR's own, for core.fhir.ops.subsumes,
which reads the inputs and finds the code system through code_system() here before it looks for a stored one.

- The code system: the one the system names, in the version named, by FHIR's version rules (core.fhir.engine.context);
  one OCL stores, or none at all, is left to the stored path (None), which reads a stored hierarchy as the API does.
  A version the request's code system doesn't have is an error, as is a code system that doesn't hold its concepts
  (content other than complete or fragment, or a supplement), since then no answer would mean anything; and a
  supplement it would use (of the release resolved, a stored one's included), which isn't supported.
- The outcome (outcome()): equivalent for one code (as the code system matches codes: ignoring case when it isn't
  case-sensitive), subsumes when A is an ancestor of B, subsumed-by when B is one of A, else not-subsumed. Ancestry is
  the provider's: transitive, by nesting or by parent / subsumedBy properties, every parent followed.
- A code the code system doesn't define is a 404 naming the code and the code system (Unknown_Code_in, or
  Unknown_Code_in_Version when it has a version), at the input it came in (codeA, codingB...).
"""
from core.fhir.engine import messages

EQUIVALENT, SUBSUMES, SUBSUMED_BY, NOT_SUBSUMED = 'equivalent', 'subsumes', 'subsumed-by', 'not-subsumed'
USABLE_CONTENT = ('complete', 'fragment')


def code_system(context, url, version):
    """The provider $subsumes uses for the system (and version) named, or None for the stored path to answer."""
    resolution = context.code_system(url, version)
    if resolution.row is not None:  # stored: the stored path answers, unless a global supplement of it is carried
        context.refuse_supplements(systems=[f'{url}|{resolution.version}' if resolution.version else url])
        return None
    if resolution.provider is None and resolution.unknown_system:
        return None
    if resolution.provider is None:
        raise resolution.issue(expression='system', status=404)
    provider = resolution.provider
    context.refuse_supplements(systems=[f'{url}|{provider.version()}' if provider.version() else url])
    if provider.content_mode() not in USABLE_CONTENT:
        raise messages.issue('error', 'not-supported', 'not-supported', 'subsumes_content', expression='system',
                             http_status=422, system=url, content=provider.content_mode())
    return provider


def concept(provider, code, expression):
    """The provider's concept for the code, else a 404 naming the code and the code system."""
    found = provider.locate(code) if code else None
    if found is None:
        version = provider.version()
        raise messages.issue(
            'error', 'code-invalid', 'invalid-code', 'Unknown_Code_in_Version' if version else 'Unknown_Code_in',
            expression=expression, http_status=404, code=code, system=provider.system(),
            **({'version': version} if version else {}))
    return found


def outcome(context, provider, side_a, side_b):  # pylint: disable=unused-argument
    """equivalent, subsumes, subsumed-by or not-subsumed for (codeA, its input) and (codeB, its input)."""
    concept_a, concept_b = concept(provider, *side_a), concept(provider, *side_b)
    if provider.code(concept_a) == provider.code(concept_b):
        return EQUIVALENT
    if provider.subsumes(concept_a, concept_b):
        return SUBSUMES
    if provider.subsumes(concept_b, concept_a):
        return SUBSUMED_BY
    return NOT_SUBSUMED
