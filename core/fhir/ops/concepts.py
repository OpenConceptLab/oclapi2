"""
What $lookup and $validate-code share (core.fhir.ops.lookup, core.fhir.ops.validate_code): reading the code they are
asked about, finding it in a code system version, and the concept's display and names.

- Input: a code with its system, version and display as their own parameters, or as a Coding (`coding`, or a
  codeableConcept holding one coding). Text inputs may come as any FHIR string type (valueString, valueCode,
  valueUri); anything else is a 400 naming the parameter.
- A code is found among the version's own concepts, retired ones included, as FHIR spells it or percent-encoded, as
  OCL stores a code with reserved characters. One query for the concept (with its repository), one for its names.
- Display: with a language, the concept's preferred name in that language when it has one; else its own display (OCL's
  display_name: the preferred name in its code system's default locale). A language matches a locale in either
  spelling (pt-BR, OCL's pt_BR), ignoring case.
- Designations: each of the concept's names, its locale as a BCP-47 tag (pt_BR as pt-BR).
"""
from functools import cached_property
from urllib.parse import quote, unquote

from django.db.models import F, Q
from rest_framework.exceptions import ValidationError

from core.common.constants import HEAD
from core.common.serializers import IdentifierSerializer
from core.common.fhir_helpers import bcp47, language_key, to_ocl_path
from core.common.utils import to_parent_uri, version_matches
from core.concepts.models import Concept, in_order
from core.fhir import outcomes
from core.fhir.parameters import Coding
from core.fhir.resolve import REPO_PATHS, UnresolvedError
from core.fhir.search import read_version
from core.value_sets.constants import RESOURCE_TYPE as VALUE_SET

def coded_input(parameters, system, version):
    """
    The code an operation is asked about: `coding`, a codeableConcept with one coding, or else code and display with
    the system and version from the parameters named `system` and `version`.
    """
    if 'coding' in parameters:
        return parameters.coding('coding')
    if 'codeableConcept' in parameters:
        return parameters.codeable_concept_coding('codeableConcept')
    return Coding(parameters.text(system), parameters.text('code'), parameters.text(version),
                  parameters.text('display'), None)


def stored_codes(code):
    """The forms a code may be stored in: as it is, and percent-encoded as OCL encodes reserved characters."""
    return list(dict.fromkeys([code, quote(code, safe=''), quote(code)]))


def code_q(field, code):
    """Q for rows whose `field` is the code in a form OCL stores it in: an equality when there's only one."""
    forms = stored_codes(code)
    return Q(**{field: forms[0]}) if len(forms) == 1 else Q(**{f'{field}__in': forms})


def fhir_code(code):
    """A code as FHIR spells it: OCL stores one with reserved characters percent-encoded (ICD-11's ND53.Y&XK70)."""
    return unquote(code) if code and '%' in code else code


def system_of(version, named=None):
    """A code system version's canonical URL (else its repository's), or else the URL it was named by."""
    return version.canonical_url or version.repository_canonical_url or named


def instance_version(resource_type, instance_id, version, resolver):
    """
    The repository version an instance-level operation is on: as a read finds it (a release: at the global base the
    opaque id's, at an owner base the mnemonic's `version`, else the newest shown). At an owner base, HEAD and a named
    version the read doesn't find go through core.fhir.resolve, with its visibility rule. A global id names a release,
    so any version named there is left to the caller's version check. Not found is a read's 404.
    """
    namespace = resolver.namespace
    if namespace is None or version != HEAD:
        try:
            return read_version(resource_type, instance_id, version, resolver)
        except outcomes.NotFoundError:
            if namespace is None or not version:
                raise
    try:
        return resolver.resolve(resource_type, f'{namespace}{REPO_PATHS[resource_type]}/{instance_id}/', version)
    except UnresolvedError as ex:
        raise outcomes.NotFoundError(f'{resource_type}/{instance_id} not found') from ex


def is_system_of(system, version, named=None):
    """
    Whether a coding's system (or a value set url) names a repository version: its canonical URL (or its
    repository's), the URL it was resolved by (`named`), or an OCL path of its repository or of the version.
    """
    url = system.partition('|')[0]
    canonicals = {version.canonical_url, version.repository_canonical_url,
                  (named or '').partition('|')[0]}
    if url in canonicals - {None, ''}:
        return True
    repository = to_parent_uri(to_ocl_path(url))
    repository = repository if repository.endswith('/') else f'{repository}/'
    return repository in {version.uri, '/'.join(version.uri.split('/')[:5]) + '/'}


def mismatch(parameters, coding, version, system_name, instance_id):
    """
    (expression, message) of an input naming another code system or version than the one resolved, else None. At the
    instance level, the id names it: the system parameter (`system_name`, url or system), the coding's system and any
    version named (the version parameter, the coding's, a url|version) must all be its. At the type level, a Coding's
    system and version must be those of the code system it is validated in, which url and version may name.
    """
    if instance_id:
        systems = [(parameters.text(system_name), system_name), (coding.system, coding.path('system'))]
        versions = [(parameters.text('version'), 'version'), (coding.version, coding.path('version'))]
        named = None
    elif coding.parameter:
        systems, versions = [(coding.system, coding.path('system'))], [(coding.version, coding.path('version'))]
        named = parameters.text(system_name) or coding.system
    else:
        return None
    for system, expression in systems:
        if system and not is_system_of(system, version, named):
            return expression, f"'{system}' is not the code system '{system_of(version, named)}' it is about"
        versions.append((system and system.partition('|')[2], expression))
    for named_version, expression in versions:
        if named_version and named_version != version.version:
            return expression, f"Version '{named_version}' is not the version '{version.version}' it is about"
    return None


def find_concept(version, code):
    """
    The code system version's concept with the code, retired or not (a deleted one, is_active false, is gone), with its
    repository and names; else None.
    """
    return version_concepts(version).filter(code_q('mnemonic', code)).select_related('parent').prefetch_related(
        'names').order_by('id').first()


def version_concepts(version):
    """The code system version's concepts, retired ones included, deleted ones (is_active false) not."""
    concepts = version.concepts_set.filter(id=F('versioned_object_id')) if version.is_head else \
        Concept.objects.filter(sources=version)
    return concepts.filter(is_active=True)


def held_codes(version, codes):
    """Those of these codes locate_concept finds a concept for, in one query."""
    forms = {}  # each code: the forms it may be stored in
    for code in {code for code in codes if isinstance(code, str) and code}:
        spellings = [code, code.upper(), code.lower()] if version.case_sensitive is False else [code]
        forms[code] = {form for spelling in spellings for form in stored_codes(spelling)}
    held = set(version_concepts(version).filter(mnemonic__in=set().union(*forms.values())).values_list(
        'mnemonic', flat=True)) if forms else set()
    return {code for code, stored in forms.items() if stored & held}


def locate_concept(version, code):
    """
    find_concept, and in a code system version that says it isn't case-sensitive, the code in upper or in lower case
    when it isn't found as written: index lookups only, never a scan of the version.
    """
    concept = find_concept(version, code)
    if concept is None and version.case_sensitive is False:
        for variant in [variant for variant in dict.fromkeys([code.upper(), code.lower()]) if variant != code]:
            concept = find_concept(version, variant)
            if concept:
                break
    return concept


def display_of(concept, language=None):
    """
    The concept's display: with a language, its preferred name in that language (either spelling, any case), newest
    first, when it has one; else its own display. None for a concept without names.
    """
    if language:
        key = language_key(language)
        names = sorted((name for name in concept.names.all() if language_key(name.locale) == key and not name.retired),
                       key=lambda name: (name.locale_preferred, name.created_at), reverse=True)
        if names:
            return names[0].name
    return concept.display_name


def has_name(concept, display):
    """
    Whether a display is right for the concept: one of its names, in any language, ignoring case (FHIR's $validate-code
    leaves whether displays are case-sensitive to the code system). A concept without names has nothing to check a
    display against.
    """
    names = [name.name.casefold() for name in concept.names.all()]
    return not names or display.casefold() in names


def designations(concept):
    """Each of the concept's names as a designation: its language tag, its OCL name type as `use`, and its text."""
    return [{'language': bcp47(name.locale), 'use': {'code': name.type} if name.type else None, 'value': name.name}
            for name in in_order(concept.names)]


def listed_concepts(value_set, codes=None):
    """
    What a value set OCL stores says of the codes it lists beyond OCL's concepts: each listed code's designations and
    extensions, as a ValueSet written through FHIR keeps them (CollectionReference.concept_details) and a ValueSet read
    shows them: the value set's own entry for a code, as a carried value set's compose.include.concept is
    (core.fhir.engine.designations.Designations), which stored $expand, ValueSet $validate-code and the engine present
    for a member it lists (listed_entry). By (system, code as listed): [(the version its include names, or None; the
    entry)], in the order listed. Codes an include lists, those with details only (a listed display alone isn't one: a
    stored member's display stays its concept's), and of those only the designations and extensions that are objects;
    with `codes`, only those codes. One query, for a value set created through FHIR (collection_type ValueSet) alone: no
    other is read, at no cost.
    """
    if getattr(value_set, 'collection_type', None) != VALUE_SET:  # as the FHIR create sets it
        return {}
    references = value_set.references.filter(
        include=True, reference_type='concepts', code__isnull=False, concept_details__isnull=False)
    if codes is not None:
        references = references.filter(code__in=list(codes))
    listed = Listed()
    for system, version, code, details in references.order_by('id').values_list(
            'system', 'version', 'code', 'concept_details'):
        if isinstance(details, dict):
            entry = {'code': code, **{key: [cleaned(item) for item in objects(details.get(key))]
                                      for key in ('designation', 'extension') if isinstance(details.get(key), list)}}
            listed.setdefault((listed_system(system), code), []).append((version or None, entry))
    return listed


def objects(items):
    """A list's items that are objects (dicts): what a stored listed entry gives FHIR; none of what isn't a list"""
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def cleaned(item):
    """A listed designation or extension with only the extensions of its own that are objects (none when what it
    gives isn't a list)"""
    return {**item, 'extension': objects(item['extension'])} if 'extension' in item else item


class Listed(dict):
    """listed_concepts' entries, with an index of them by their code in any case, built once (folded)"""

    @cached_property
    def folded(self):
        """{(system, code casefolded): [(code as listed, [(version, entry)])]}"""
        index = {}
        for (system, code), entries in self.items():
            index.setdefault((system, code.casefold()), []).append((code, entries))
        return index


def listed_entry(listed, system, code, version=None, ignore_case=False):
    """
    The value set's own entry for a member (listed_concepts), reported in `version`: that of an include naming a
    version it matches, else of one naming none; None when no include of its code lists details for it. The code is
    matched as listed, then, in a code system that ignores case (`ignore_case`), in any case: each rule on versions
    takes the exact spelling first.
    """
    found = list(listed.get((system, code)) or [])
    if ignore_case:
        index = listed.folded if isinstance(listed, Listed) else Listed(listed).folded
        found += [item for listed_code, entries in index.get((system, code.casefold()), ())
                  if listed_code != code for item in entries]
    for stated, entry in found:
        if stated and version and version_matches(stated, version):
            return entry
    return next((entry for stated, entry in found if not stated), None)


def with_listed(member, own, with_designations, echoed):
    """
    A stored member (stored_member) with the value set's own entry for it (`own`, listed_entry), as $expand of a
    carried value set writes one: the extensions an expansion repeats on a code (those of `echoed`), and,
    with_designations, its designations after the concept's names. Its display stays its concept's.
    """
    if not own:
        return member
    extensions = [item for item in own.get('extension') or [] if item.get('url') in echoed]
    if extensions:
        member['extension'] = extensions
    if with_designations:
        member['designations'] = [*(member.get('designations') or []), *(
            {'extension': item.get('extension') or None, 'language': item.get('language'), 'use': item.get('use'),
             'value': item['value']} for item in own.get('designation') or [] if item.get('value'))]
    return member


def listed_system(system):
    """A listed code's system as a stored member names it: a canonical as it is, an OCL path as a FHIR CodeSystem
    path (code_system)"""
    try:
        return IdentifierSerializer.convert_ocl_uri_to_fhir_url(system, 'CodeSystem') if system else None
    except ValidationError:
        return system


def stored_member(concept, system, version, language=None, with_designations=False):
    """
    A member of a code system OCL stores as an expansion lists it, whichever $expand found it (core.fhir.ops.expand's
    of a stored value set, or core.fhir.engine.expand's over OCL's evaluation): its code system and the version it's
    reported in, its code as FHIR spells it, its display (in `language` when it has a preferred name in it), inactive
    when retired, and with_designations, its names as designations.
    """
    return {
        'system': system, 'version': version, 'code': fhir_code(concept.mnemonic),
        'display': display_of(concept, language), 'inactive': concept.retired or None,
        'designations': designations(concept) if with_designations else None,
    }


def code_system(canonical_url, uri, release=None):
    """
    (system, version) of a member of the repository with this canonical URL and OCL path, reported in `release`
    ({version, url}, or None): the release's own canonical URL, else the repository's, else its OCL path as a
    CodeSystem (/orgs/{org}/CodeSystem/{id}/), as a read names the release; and the release's version. Stored $expand
    and $expand of a carried value set name a stored member so.
    """
    release = release or {}
    system = release.get('url') or canonical_url or IdentifierSerializer.convert_ocl_uri_to_fhir_url(uri, 'CodeSystem')
    return system, release.get('version')
