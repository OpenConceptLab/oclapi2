"""
The workspace: one request's carried terminology resources, evaluated by OCL's own code (core.fhir.workspace).
"""
import itertools
import math
import uuid
from collections import namedtuple
from contextlib import contextmanager

from django.conf import settings
from django.db.models import Q
from django.utils.functional import cached_property

from core.collections.constants import REFERENCE_VALUESET_LOOP
from core.collections.evaluation import ExpansionEvaluation
from core.collections.member_versions import VERSIONS_MATCH
from core.collections.reserved_members import excepted, unheld_codes
from core.collections.filters import CODE_PROPERTIES, OP_IN, OP_NOT_IN, listed
from core.collections.models import Collection, CollectionReference, ConceptMembership, Expansion
from core.collections.version_rules import CHECK_SYSTEM_VERSION, DEFAULT_VALUESET_VERSION, FORCE_SYSTEM_VERSION, \
    SYSTEM_VERSION
from core.common.constants import HEAD, SUPER_ADMIN_USER_ID
from core.common.models import ReferenceResolution
from core.common.utils import decode_string, generate_temp_version, is_canonical_uri, split_canonical
from core.common.versions import is_wildcard
from core.fhir.constants import FHIR_WORKSPACE_TOGGLE
from core.fhir.engine.builtin import builtin_resources
from core.fhir.engine.codesystem import InMemoryCodeSystem
from core.fhir.engine.params import value_set_parameters
from core.fhir.ops.concepts import code_system, fhir_code, stored_codes
from core.fhir.resolve import UnresolvedError, as_stored
from core.code_systems.constants import SUPPLEMENT_GLOBAL_EXTENSION
from core.fhir.engine.context import is_global_supplement
from core.fhir.workspace.loader import CONTAINED_PREFIX, MAX_STORED, Loader, WorkspaceUnsupported, storage_label, \
    declared_supplements, extension_value
from core.sources.models import Source
from core.sources.reserved_codes import locate as locate_reserved
from core.sources.supplements import canonical_of
from core.toggles.models import Toggle
from core.users.models import UserProfile

KINDS = {Source: 'CodeSystem', Collection: 'ValueSet'}
SUPPLEMENT = 'Supplement'  # what a carried CodeSystem supplement is loaded as (Workspace.supplement_head)
VERSION_PARAMETERS = (SYSTEM_VERSION, FORCE_SYSTEM_VERSION, CHECK_SYSTEM_VERSION, DEFAULT_VALUESET_VERSION)
# the code filters that name one code, matched in its stored forms one copy of the include a form
ONE_CODE_OPS = ('=', 'is-a', 'descendent-of', 'child-of', 'generalizes', 'descendent-leaf')
MAX_COPIES = 16  # the most copies of an include a code's stored forms make
# One member of an expansion in one source version (Workspace.member_entries): its code system's canonical, its version
# (None for none), its code as FHIR spells it, whether its source version says it's case-sensitive, the source version
# and concept ids, and whether the request carries its code system; for a code in a reserved code space that no concept
# defines (core.collections.reserved_members), no concept id, and `reserved`, its ReservedCode
# (core.sources.reserved_codes)
MemberRow = namedtuple(
    'MemberRow', 'system version code case_sensitive source_version_id concept_id carried reserved', defaults=(None,))
# One source version holding a member's row, as read for member_entries: the version (its id, canonical, label, OCL
# path, case sensitivity, whether it's released, retired, active), the concept (its id, code), the repository's
# canonical and OCL path
HeldRow = namedtuple('HeldRow', 'version_id canonical_url label uri case_sensitive concept_id mnemonic released '
                                'retired active parent_canonical_url parent_uri')


class WorkspaceOff(Exception):
    """Workspace evaluation is turned off (FHIR_WORKSPACE_TOGGLE): carried content isn't evaluated."""


class WorkspaceInvalid(Exception):
    """A value set can't be evaluated as given: it imports itself, directly or through others (a carried one, or
    one OCL stores, as OCL's evaluation of imports finds it)."""

    def __init__(self, message, value_set=None):
        super().__init__(message)
        self.value_set = value_set


def workspace_on():
    """Whether carried content is evaluated: FHIR_WORKSPACE_TOGGLE on. Absent or off, it isn't."""
    return bool(Toggle.get(FHIR_WORKSPACE_TOGGLE))


def stored_forms(code):
    """The forms OCL may store a code in (core.fhir.ops.concepts.stored_codes), but those longer than a reference
    holds; the code itself always, as it's given when it isn't a code"""
    if not isinstance(code, str) or not code:
        return [code]
    return [code] + [form for form in stored_codes(code)[1:] if len(as_stored(form)) <= MAX_STORED]


def stored_form(entry):
    """A url|version parameter entry with its version as OCL's expansion parameters hold it: they decode what they're
    given (decode_string), so a version that decoding would change is given encoded."""
    url, separator, version = entry.partition('|')
    # entries are comma-separated (core.collections.version_rules), so a comma in a version is encoded too
    return f"{url}|{as_stored(version).replace(',', '%2C')}" if separator and version else entry


class CarriedResolution(ReferenceResolution):
    """
    The version of a carried (or built-in) repository a reference, value set or parameter names, by OCL's version
    rules over its loaded versions: a version named names itself (a wildcard, the newest release it matches); none
    named, the newest release (by the declared version algorithm, else by creation, which is version order), else the
    carried version with no version, else the newest version stored under a workspace label (one named HEAD). Versions
    come as named, already decoded.
    """
    version_rules = True

    def __init__(self, workspace):
        self.workspace = workspace

    def version(self, repository, version):
        if version:
            if is_wildcard(version):
                return repository.get_newest_released_version(version)
            return repository.versions.filter(version=storage_label(version)).first()
        return repository.get_newest_released_version() or self.workspace.versionless.get(
            (type(repository), repository.id)) or repository.versions.exclude(version=HEAD).order_by(
                '-created_at').first()


class WorkspaceEvaluation(ExpansionEvaluation):
    """
    The evaluation a workspace's expansions run under: FHIR's rules, and what references, value sets and version
    parameters name resolved in this order: what the request carries, at the top level (a contained value set
    only from its container); then OCL's stored content, under the request's FhirResolver (its base, its caller, FHIR's
    version rules); then FHIR's built-ins, only for a canonical OCL stores no copy of. Versions come from OCL's
    references and parameters as they store them (encoded where decoding would change them), and are decoded once here.
    What a reference finds is what the request's caller may view (its caller): stored content as they may, and the
    workspace's own.
    """

    def __init__(self, workspace):
        super().__init__(fhir_rules=True, caller=workspace.resolver.user, supplements=workspace.supplements)
        self.workspace = workspace

    @cached_property
    def has_default_supplements(self):
        """Whether the request carries a global supplement, which applies to the code system it supplements by
        default"""
        return bool(self.workspace.global_supplement_urls())

    def resolve_supplement(self, url, version=None, namespace=None):
        """A supplement named or declared: what the request carries first (Workspace.supplement), stored content
        under the request's resolver, whose base decides where a canonical resolves"""
        return self.workspace.supplement(url, version)

    def codes_as_written(self, version):
        """The codes of a code system or supplement the request carries are as it writes them"""
        return self.workspace.owns(version)

    def default_supplements(self, base):
        """The global supplements the request carries for a code system version's canonical"""
        return self.workspace.global_supplements(base)

    def resolve(self, klass, url, namespace=None, version=None):
        found = self.workspace.resolve(klass, url, decode_string(version) if version else None)
        return (found if found is not None else klass()), None

    def has_own(self, klass, url):
        """Whether `url` resolves here to content of the workspace's own ahead of OCL's stored content (Workspace
        .has_own), so a stored expansion that used it is evaluated again when imported (core.collections.imports)"""
        return self.workspace.has_own(klass, url)

    def can_view(self, version, reference=None):
        """The workspace's own versions reach the request's caller, whose content they are (Workspace.owns); stored
        content as its caller may view it, and only where the request's base shows it (Workspace.shows)"""
        if self.workspace.owns(version):
            return True
        return super().can_view(version, reference) and self.workspace.shows(version)

    def can_build(self, collection_version):
        if self.workspace.owns(collection_version):
            return True
        return super().can_build(collection_version) and self.workspace.shows(collection_version)


class Workspace:  # pylint: disable=too-many-instance-attributes
    """
    One request's workspace: `resources` (core.fhir.engine.resources.RequestResources) loaded lazily into OCL's
    tables as resolution first asks for each canonical, inside one transaction that is always rolled back, with side
    effects refused and one deadline for loading, evaluating and answering (`seconds`, by default the FHIR_TX time
    limit). `resolver` is the request's core.fhir.resolve.FhirResolver, the only way to stored content: what the
    workspace loads, private and created by the super admin, reaches the request's caller through its evaluation
    (WorkspaceEvaluation.can_view) and no stored value set's references (refuse_from_stored), and members() and
    holds() show stored content only as the resolver would. `parameters`: the request's version
    parameters ({system-version: [url|version, ...], ...}, versions as named), which every expansion it builds applies,
    a carried value set's imports included. `supplements`: the code system supplements the request names
    (useSupplement), which with those a value set declares and the global ones it carries apply as
    core.sources.supplements has it (supplement, global_supplements).

        with Workspace(resources, resolver).open() as workspace:
            expansion = workspace.expand(value_set)  # a carried value set (a TxResource)
            members = workspace.members(expansion)

    open() refuses with WorkspaceOff when FHIR_WORKSPACE_TOGGLE is off and the request carries resources, and raises
    the evaluation's EvaluationTooCostly (out of time) and EvaluationUnavailable (a link sequence near its limit).
    """

    def __init__(self, resources, resolver, seconds=None, parameters=None, supplements=()):  # pylint: disable=too-many-arguments
        self.resources, self.resolver = resources, resolver
        self.seconds = settings.FHIR_TX_TIME_LIMIT_MS / 1000 if seconds is None else seconds
        self.parameters = {name: list(values) for name, values in (parameters or {}).items() if values}
        self.supplements = tuple(supplements or ())  # those the request names (useSupplement), url or url|version
        self.evaluation = WorkspaceEvaluation(self)
        self.resolution = CarriedResolution(self)
        self.loader = None
        self.heads = {}  # (kind, canonical): the HEAD loaded for it, or None when neither carried nor built in
        self.carried = {}  # (Source or Collection, repo version id): the TxResource loaded as it
        self.loaded = {}  # id(TxResource): its repo version
        self.loaded_data = {}  # id(a TxResource's data): its repo version, for another TxResource of the same data
        self.contained_versions = {}  # workspace canonical: the version the resource it stands for is loaded as
        self.code_readers = {}  # id(a carried CodeSystem): its reader (core.fhir.engine.codesystem)
        self.own = {}  # (kind, canonical): whether it resolves to the workspace's own content (has_own)
        self.versionless = {}  # (Source or Collection, HEAD id): the version a resource with no version is loaded as
        self.contained = {}  # workspace canonical: the contained value set it stands for
        self.built = {}  # collection version id: its expansion
        self.building = []  # the collection versions being built, outermost first
        self.base_shows = {}  # (repo version class name, id): whether the request's base shows its content (shows)
        # the value set version the request answers for, whose declared supplements apply to what it reads (D10)
        self.declaring = None
        # collection version id: {id: code system version} its evaluations here used (Expansion.supplement_bases), kept
        # while supplements may apply to them (note_bases)
        self.used_bases = {}

    @contextmanager
    def open(self):
        """
        The workspace, open for one request: its evaluation open at request time, its owner created in it. With
        FHIR_WORKSPACE_TOGGLE off, it opens only for a request that carries nothing (stored content, read through the
        resolver, and FHIR's built-ins where OCL stores no copy, as before the workspace); one that carries resources
        is refused (WorkspaceOff).
        """
        if not workspace_on() and (len(self.resources) or self.resources.inline_value_set is not None or
                                 self.resources.inline_code_system is not None):
            raise WorkspaceOff('Evaluating the terminology resources a request carries is turned off on this server.')
        with self.evaluation.at_request_time(self.seconds):
            self.loader = Loader(UserProfile.objects.get(id=SUPER_ADMIN_USER_ID), self.evaluation.check_deadline)
            self.loader.create_owner()
            yield self

    # --- resolution ---
    def resolve(self, klass, url, version=None):
        """The repo version a canonical (or OCL path) and version (as named) name, in the evaluation's order, or None.
        A value set it finds is built only by build(), along the imports that need it."""
        kind = KINDS.get(klass)
        if kind is None or not url:
            return None
        head = self.carried_head(kind, url)
        if head is None:
            stored, has_copy = self.stored(kind, url, version)
            if stored is not None or has_copy or not is_canonical_uri(url):
                return stored
            head = self.builtin_head(kind, url)
        if head is not None:
            self.refuse_from_stored(url)
        return self.resolution.version(head, version) if head is not None else None

    def shows(self, version):
        """Whether the request's base shows a stored repo version's content to its caller (FhirResolver.shows_content):
        at the global base public content only, whatever the caller may view elsewhere in OCL. Once a version"""
        key = (type(version).__name__, version.id)
        if key not in self.base_shows:
            self.base_shows[key] = self.resolver.shows_content(version)
        return self.base_shows[key]

    def owns(self, version):
        """Whether a repo version is one the workspace loaded: its owner's"""
        return self.loader is not None and getattr(version, 'organization_id', None) == self.loader.owner.id

    def refuse_from_stored(self, url):
        """
        What the workspace loads is read only by a carried value set's references (and the loaded built-ins'). A value
        set OCL stores, imported and evaluated again under the request (core.collections.imports), keeps to stored
        content: anything resolving to the request's content while it's evaluated (by one of its references, its own
        version parameters, or the request's) is refused (WorkspaceUnsupported), as its meaning would then depend on
        how each of them names a repository.
        """
        if any((Collection, version_id) not in self.carried for version_id in self.evaluation.import_chain):
            raise WorkspaceUnsupported(
                f"A value set OCL stores that the request's value set imports would be evaluated again over '{url}', "
                'which the request carries.')

    def has_own(self, klass, url):
        """
        Whether a canonical (or a contained value set's workspace canonical) resolves to content the workspace loads
        rather than OCL's stored content, as resolve() orders them: what the request carries at the top level (a
        supplement isn't a code system), or a FHIR built-in where OCL stores no copy the caller is shown. Worked out
        once a canonical.
        """
        kind = KINDS.get(klass)
        if kind is None or not isinstance(url, str) or not url:
            return False
        key = (kind, url)
        if key not in self.own:
            self.own[key] = url.startswith(CONTAINED_PREFIX) or any(
                resource.url == url and not resource.is_supplement for resource in self.resources.all(kind)) or (
                    is_canonical_uri(url) and any(resource.url == url for resource in builtin_resources().all(kind))
                    and not self.stored(kind, url, None)[1])
        return self.own[key]

    def stored(self, kind, url, version):
        """(the stored repo version the request's resolver gives, whether OCL stores a copy of the canonical the caller
        is shown)"""
        try:
            return self.resolver.resolve(kind, url, version, version_rules=True), True
        except UnresolvedError:
            pass
        if not version:
            return None, False
        try:
            self.resolver.resolve(kind, url, version_rules=True)
        except UnresolvedError:
            return None, False
        return None, True

    def carried_head(self, kind, url):
        """The HEAD a canonical the request carries at the top level (or a contained value set's workspace canonical)
        is loaded as, loading it the first time."""
        key = (kind, url)
        if key not in self.heads:
            if url.startswith(CONTAINED_PREFIX):
                resources = [self.contained[url]] if url in self.contained else []
            else:
                resources = [resource for resource in self.resources.all(kind) if resource.url == url]
            self.heads[key] = self.load(kind, url, resources) if resources else None
        return self.heads[key]

    def builtin_head(self, kind, url):
        key = (kind, url, 'builtin')
        if key not in self.heads:
            resources = [resource for resource in builtin_resources().all(kind) if resource.url == url]
            self.heads[key] = self.load(kind, url, resources) if resources else None
        return self.heads[key]

    # --- supplements (core.sources.supplements) ---
    def carried_supplements(self):
        """The CodeSystem supplements the request carries at the top level"""
        return [resource for resource in self.resources.all('CodeSystem') if resource.is_supplement and resource.url]

    def global_supplement_urls(self, base_url=None):
        """The canonicals of the global supplements the request carries (codesystem-supplement-global), of those for
        the code system `base_url` when it's given, in the order carried"""
        return list(dict.fromkeys(
            resource.url for resource in self.carried_supplements()
            if extension_value(resource, SUPPLEMENT_GLOBAL_EXTENSION, 'valueBoolean') is True and (
                base_url is None or split_canonical(resource.get('supplements') or '')[0] == base_url)))

    def supplement_head(self, url):
        """The HEAD the supplements the request carries at `url` are loaded as, as one supplement source, loading them
        the first time; None when it carries none there"""
        key = (SUPPLEMENT, url)
        if key not in self.heads:
            resources = [resource for resource in self.carried_supplements() if resource.url == url]
            self.heads[key] = self.load(SUPPLEMENT, url, resources) if resources else None
        return self.heads[key]

    def supplement(self, url, version=None):
        """The version of a supplement named or declared (its canonical, as named, and version): of those the request
        carries at that canonical, by the version rules (CarriedResolution); else what resolve() gives (stored content
        under the request's resolver). A Source with no id when there's none"""
        head = self.supplement_head(url) if isinstance(url, str) and url else None
        found = self.resolution.version(head, version) if head is not None else self.resolve(Source, url, version)
        return found if found is not None else Source()

    def global_supplements(self, base):
        """The versions of the global supplements the request carries for a code system version's canonical, loaded
        only now, newest first; core.sources.supplements.applies_to decides which apply"""
        found, canonical = [], canonical_of(base)
        for url in self.global_supplement_urls(canonical) if canonical else []:
            head = self.supplement_head(url)
            if head is not None:
                found += list(head.versions.exclude(version=HEAD).filter(supplement_global=True).order_by(
                    '-created_at', '-id'))
        return found

    # --- loading ---
    def load(self, kind, url, resources):
        self.evaluation.check_deadline()
        if kind == 'CodeSystem':
            resources = [resource for resource in resources if not resource.is_supplement]
            if not resources:
                return None
            head, versions = self.loader.load_code_system(url, resources)
        elif kind == SUPPLEMENT:
            head, versions = self.loader.load_code_system(url, resources, supplement=True)
        else:
            head, versions = self.loader.load_value_set(url, resources, self.compose_of)
        for resource in resources:
            version = versions[id(resource)]
            if url.startswith(CONTAINED_PREFIX):  # one resource alone: the version it's loaded as on its own
                self.contained_versions[url] = version
            self.loaded.setdefault(id(resource), version)
            self.loaded_data.setdefault(id(resource.data), version)
            self.carried.setdefault((type(version), version.id), resource)
            if not resource.version:
                self.versionless.setdefault((type(head), head.id), version)
        return head

    def compose_of(self, resource):
        """
        A carried value set's compose as references are made from it: each contained value set an include or exclude
        names by #id given a workspace canonical, found only from this value set (and those it contains); and, on a
        code system the request doesn't carry, each code it names in each form OCL may store it in (stored_forms).
        """
        compose = resource.get('compose') if isinstance(resource.get('compose'), dict) else {}
        carried_systems = {item.url for item in self.resources.all('CodeSystem')}
        rewritten = {role: [found for item in compose.get(role) or [] for found in self.rewritten(
            resource, item, carried_systems)] for role in ('include', 'exclude')}
        return {**compose, **rewritten}

    def rewritten(self, resource, item, carried_systems=None):
        """One include or exclude of a carried value set as compose_of() rewrites it: the items references are made
        from."""
        if carried_systems is None:
            carried_systems = {code_system.url for code_system in self.resources.all('CodeSystem')}
        item = dict(item)
        if isinstance(item.get('valueSet'), list):
            item['valueSet'] = [self.contained_canonical(resource, reference) for reference in item['valueSet']]
        return [self.as_carried_spells(item)] if item.get('system') and item['system'] in carried_systems else \
            self.in_stored_forms(item)

    def as_carried_spells(self, item):
        """
        An include (or exclude) of a carried code system with each code it names (listed, or in a code filter) spelled
        as the code system spells it, where the release it's evaluated in (code_system_version: the version rules'
        choice) isn't case-sensitive: matched as that release's reader matches a code, as Unicode folds case (STRASSE
        is Straße), which OCL's references, comparing in the database, don't. Any other code, and a regex, as it is.
        """
        head = self.carried_head('CodeSystem', item.get('system'))
        version = self.code_system_version(head, item.get('system'), item.get('version'), encoded=False) \
            if head is not None else None
        resource = self.carried_resource(version) if version is not None else None
        reader = self.code_reader(resource) if resource is not None else None
        if reader is None or reader.is_case_sensitive():
            return item

        def spelled(code):
            concept = reader.locate(code) if isinstance(code, str) and code else None
            return reader.code(concept) if concept is not None else code

        if isinstance(item.get('concept'), list):
            item['concept'] = [{**concept, 'code': spelled(concept.get('code'))} if isinstance(concept, dict) else
                               concept for concept in item['concept']]
        if isinstance(item.get('filter'), list):
            item['filter'] = [{**entry, 'value': ','.join(spelled(code) for code in listed(entry['value'])) if entry[
                'op'] in (OP_IN, OP_NOT_IN) else spelled(entry['value'])} if isinstance(entry, dict) and entry.get(
                    'property') in CODE_PROPERTIES and isinstance(entry.get('value'), str) and entry.get('op') in (
                        OP_IN, OP_NOT_IN, 'is-not-a', *ONE_CODE_OPS) else entry for entry in item['filter']]
        return item

    def code_reader(self, resource):
        """The reader of a carried CodeSystem resource, made once a request"""
        if id(resource) not in self.code_readers:
            self.code_readers[id(resource)] = InMemoryCodeSystem(resource)
        return self.code_readers[id(resource)]

    @staticmethod
    def in_stored_forms(item):
        """
        An include (or exclude) of a stored code system with each code it names in the forms OCL may store it in (as
        it is, or percent-encoded, core.fhir.ops.concepts), as the stored operations find a code: each listed code in
        each form; a code filter's value list (in, not-in) with each code's forms; is-not-a once a form, all of which
        apply; another one-code filter (=, is-a and the like) in one copy of the include a form, which add up. Other
        filters (a regex among them) are kept as they are, in their place. More than MAX_COPIES copies is refused.
        """
        if isinstance(item.get('concept'), list):
            item['concept'] = [
                {**concept, 'code': form} if isinstance(concept, dict) else concept for concept in item['concept']
                for form in (stored_forms(concept.get('code')) if isinstance(concept, dict) else [None])]
        if not item.get('filter'):
            return [item]
        choices = []  # for each entry given, in order: its alternatives, each a list of the entries it becomes
        for entry in item['filter']:
            code = entry.get('value') if isinstance(entry, dict) and entry.get('property') in CODE_PROPERTIES else None
            if not isinstance(code, str) or not code or entry.get('op') not in (
                    OP_IN, OP_NOT_IN, 'is-not-a', *ONE_CODE_OPS):
                choices.append([[entry]])
            elif entry['op'] in (OP_IN, OP_NOT_IN):
                choices.append([[{**entry, 'value': ','.join(
                    form for code in listed(code) for form in stored_forms(code))}]])
            elif entry['op'] == 'is-not-a':
                choices.append([[{**entry, 'value': form} for form in stored_forms(code)]])
            else:
                choices.append([[{**entry, 'value': form}] for form in stored_forms(code)])
        if math.prod(len(alternatives) for alternatives in choices) > MAX_COPIES:
            raise WorkspaceUnsupported('The include names too many codes OCL stores in more than one form.')
        return [{**item, 'filter': [entry for entries in chosen for entry in entries]}
                for chosen in itertools.product(*choices)]

    def contained_canonical(self, resource, reference):
        """The workspace canonical of a contained value set an include or exclude names by #id"""
        if not isinstance(reference, str) or not reference.startswith('#'):
            return reference
        target = resource.contained(reference)
        return self.contain(target) if target is not None else reference

    def contain(self, target):
        canonical = next((url for url, resource in self.contained.items() if resource.data is target.data), None)
        if canonical is None:
            canonical = f'{CONTAINED_PREFIX}{uuid.uuid4().hex}'
            self.contained[canonical] = target
        return canonical

    def carried_resource(self, version):
        """The carried resource a loaded repo version was loaded from (None for stored content)."""
        return self.carried.get((type(version), getattr(version, 'id', None)))

    def version_loaded(self, resource):
        """The repo version a carried resource (a TxResource) is loaded as, loading its canonical first. An inline one
        (the valueSet or codeSystem input) is loaded on its own, as a contained one is, so a tx-resource of the same
        canonical and version never stands in for it."""
        kind = resource.resource_type
        inline = resource is self.resources.inline_value_set or resource is self.resources.inline_code_system
        if inline or resource.url is None or resource.container is not None:  # inline, or contained: on its own
            canonical = self.contain(resource)
            self.carried_head(kind, canonical)
            return self.contained_versions.get(canonical)
        if id(resource) not in self.loaded:
            self.carried_head(kind, resource.url)
        return self.loaded.get(id(resource)) or self.loaded_data.get(id(resource.data))

    # --- the request's version parameters ---
    def given(self, name, url):
        """The version (as named) the request's parameter `name` gives a canonical, or None; the first counts."""
        for entry in self.parameters.get(name) or []:
            canonical, _, version = entry.partition('|')
            if canonical == url and version:
                return version
        return None

    def expansion_parameters(self, version):
        """What an expansion built here applies: the request's version parameters (their versions in the form OCL's
        parameters hold them); and a value set's own versionsMatch expansion parameter (valueset-expansion-parameter),
        true or false. Its compose.inactive is the loaded collection version's own rule (Collection.include_retired,
        which the loader sets), so the expansion's activeOnly stays the request's"""
        parameters = {name: ','.join(stored_form(entry) for entry in values)
                      for name, values in self.parameters.items() if name in VERSION_PARAMETERS}
        resource = self.carried_resource(version)
        versions_match = next((str(value).strip().lower() for name, value in value_set_parameters(resource)
                               if name == VERSIONS_MATCH), None) if resource is not None else None
        if versions_match in ('true', 'false'):
            parameters[VERSIONS_MATCH] = versions_match
        return parameters

    # --- evaluating ---
    def build(self, version, codes=None):
        """
        A loaded value set version's expansion, built once a request and made the version's default expansion, so a
        value set reference reads it. The carried value sets it imports are built first, each in the version the
        import names (else default-valueset-version's, else the newest), along the imports alone: one leading back to
        a value set being built is refused (WorkspaceInvalid), one reached by two routes is built once. With `codes`,
        it and its imports are built narrowed to them (ExpansionEvaluation.narrowed_to), once for those codes: what
        they hold of them, the default expansion while it's read.
        """
        key = version.id if codes is None else (version.id, frozenset(codes))
        if key not in self.built:
            resource = self.carried_resource(version)
            if version.id in [item.id for item in self.building]:
                raise WorkspaceInvalid(
                    'The value set imports itself, directly or through others.',
                    value_set=resource.canonical if resource is not None else version.uri)
            self.building.append(version)
            try:
                references = list(version.references.order_by('id'))
                for imported in self.imports_of(references):
                    self.build(imported, codes)
                self.refuse_searches(references)
                with self.evaluation.narrowed_to(codes):
                    self.built[key] = Expansion.build_at_request_time(
                        version, self.evaluation, self.expansion_parameters(version))
                self.refuse_loops(self.built[key])
                self.note_bases(version, self.built[key])
            finally:
                self.building.pop()
        expansion = self.built[key]
        Collection.objects.filter(id=version.id).update(expansion_uri=expansion.uri)  # what a reference reads
        version.expansion_uri = expansion.uri
        return expansion

    def imports_of(self, references):
        """The loaded (carried or built-in) value set versions references import, as their evaluation resolves them"""
        found = []
        for reference in references:
            for valueset in reference.valueset or []:
                url, version = ExpansionEvaluation.split_version(valueset)
                version = decode_string(version) if version else self.given(DEFAULT_VALUESET_VERSION, url)
                head = self.carried_head('ValueSet', url) if is_canonical_uri(url) else None
                if head is None and is_canonical_uri(url) and not self.stored('ValueSet', url, None)[1]:
                    head = self.builtin_head('ValueSet', url)
                imported = self.resolution.version(head, version) if head is not None else None
                if imported is not None and imported.id not in [item.id for item in found]:
                    found.append(imported)
        return found

    def code_system_version(self, head, url, stated, encoded=True):
        """The loaded version of a carried code system a reference stating `stated` (encoded, as a reference stores it,
        else as FHIR gives it) evaluates in, by the version rules' order: force-system-version, the version stated,
        system-version, check-system-version, the newest"""
        stated = (decode_string(stated) if encoded else stated) if stated else None
        spec = self.given(FORCE_SYSTEM_VERSION, url) or stated or self.given(SYSTEM_VERSION, url) or self.given(
            CHECK_SYSTEM_VERSION, url)
        return self.resolution.version(head, spec)

    def refuse_searches(self, references):
        """A carried value set's filter on a carried code system that would go to the search index (q, or an index
        field neither the version evaluated nor a supplement in use there declares) is refused (WorkspaceUnsupported):
        it would select nothing, never what the code system holds."""
        for reference in references:
            if not reference.filter or not reference.system:
                continue
            url, stated = ExpansionEvaluation.split_version(reference.system, reference.version)
            head = self.carried_head('CodeSystem', url) if is_canonical_uri(url) else None
            evaluated = self.code_system_version(head, url, stated) if head is not None else None
            if evaluated is None:
                continue
            # what the version and the supplements in use there declare, under the workspace's evaluation
            reference.set_evaluation(self.evaluation)
            declared = reference.get_declared_filter_properties([evaluated])
            for entry in reference.filter:
                # the property as the evaluation names it (a search field in camel case as OCL's snake case)
                prop, error = reference.get_database_filter_property(entry, [evaluated]) if isinstance(
                    entry, dict) else (None, None)
                if prop and not error and not CollectionReference.is_declared_filter_property(prop, declared) and \
                        reference.is_search_filter_property(prop):
                    raise WorkspaceUnsupported(
                        f"The filter on '{prop}' can't be applied to {url}, a code system the request carries.")

    def expand(self, value_set):
        """The expansion of a carried value set (a TxResource), evaluated by OCL's own code under the request's
        version parameters."""
        return self.build(self.version_loaded(value_set))

    def member_entries(self, expansion, first=None):
        """
        Each concept of an expansion as a MemberRow, in each source version it's a member in that the request may see,
        by concept, then source version; a deleted concept (is_active false) is no member; with `first`, only its first
        that many concepts (by id) are read:
        - which versions: in an expansion that keeps versions apart (core.collections.member_versions), each that
          selected it; else each that holds its row, but its repository (HEAD) where another version holds it, and, of
          a stored row, the versions the expansion recorded using when any holds it;
        - carried: its code system and version as the resource says them;
        - stored and shown by the resolver: named as stored $expand names a member (core.fhir.ops.concepts
          .code_system: its release's canonical, else its repository's, else its OCL path), its code as FHIR spells
          it, in the version that selected it or that the expansion recorded using, else in the newest live release
          (released, not retired) that holds it, else in none.
        Then each code in a reserved code space it lists (reserved_rows), with no concept.
        """
        found = []
        # the workspace's own rows, and stored ones as stored $expand lists members (FhirResolver.shown_concepts):
        # a stored row only versions the caller isn't shown hold leaves no trace, whatever version took it in
        shown = Q(self.resolver.shown_concepts())
        if self.loader is not None:
            shown |= Q(parent__organization_id=self.loader.owner.id)
        concepts = expansion.concepts.filter(shown, is_active=True)
        if first is not None:
            concepts = concepts.filter(id__in=list(concepts.order_by('id').values_list('id', flat=True)[:first]))
        for row in sorted(self.entry_rows(expansion, concepts), key=lambda row: (row.concept_id, row.version_id)):
            resource = self.carried.get((Source, row.version_id))
            if resource is not None:
                found.append(MemberRow(resource.url or row.canonical_url, resource.version, row.mnemonic,
                                       row.case_sensitive, row.version_id, row.concept_id, True))
            else:
                release = None if row.label == HEAD else {'url': row.canonical_url, 'version': row.label}
                system, version = code_system(row.parent_canonical_url, row.parent_uri, release)
                found.append(MemberRow(system, version, fhir_code(row.mnemonic), row.case_sensitive, row.version_id,
                                       row.concept_id, False))
        return found + self.reserved_rows(
            expansion, [entry for entry in expansion.reserved_codes or [] if entry.get('code')])

    def reserved_rows(self, expansion, entries, code=None):
        """
        A MemberRow, with no concept, for each code in a reserved code space an expansion holds (of its reserved_codes,
        `entries`: core.collections.reserved_members) in a source version the request may see, named as a member of
        that version is, with its definition by an extension-codes supplement that applies there (ReservedCode;
        ExpansionEvaluation.supplements_for, for the expansion's collection version), once a code a version (the entries
        for each form of a code OCL stores give one row). An entry for all of a version's reserved code spaces stands
        for `code`, when it's in one of them, an exclusion didn't take it away, and the version holds no concept of it
        (under any form OCL stores it in, for a stored version).
        """
        versions = {version.id: version for version in Source.objects.filter(
            id__in={entry.get('id') for entry in entries})} if entries else {}
        shown = self.shown({version_id for version_id in versions if (Source, version_id) not in self.carried})
        rows = {}
        for entry in entries:
            version = versions.get(entry.get('id'))
            carried = (Source, getattr(version, 'id', None)) in self.carried
            if version is None or (not carried and version.id not in shown):
                continue
            uses = self.evaluation.supplements_for(version, expansion.collection_version)
            if entry.get('all'):
                found = locate_reserved(version, code, uses) if code and not excepted(entry, version, code) and \
                    code in unheld_codes(version, [code] if carried else stored_forms(code)) else None
            else:
                found = locate_reserved(version, entry.get('code'), uses)
            if found is not None:
                row = self.reserved_row(version, found)
                rows.setdefault((version.id, row.code), row)
        return list(rows.values())

    def reserved_row(self, version, found):
        """The MemberRow of a code in a reserved code space of a source version (a ReservedCode)"""
        resource = self.carried.get((Source, version.id))
        if resource is not None:
            return MemberRow(resource.url or version.canonical_url, resource.version, found.code,
                             version.case_sensitive, version.id, None, True, found)
        head = version if version.is_head else version.head
        release = None if version.is_head else {'url': version.canonical_url, 'version': version.version}
        system, label = code_system(getattr(head, 'canonical_url', None), getattr(head, 'uri', None), release)
        return MemberRow(system, label, fhir_code(found.code), version.case_sensitive, version.id, None, False, found)

    def entry_rows(self, expansion, concepts):
        """A HeldRow for each member (of `concepts`, the expansion's) in each source version member_entries lists it
        in"""
        fields = ('id', 'canonical_url', 'version', 'uri', 'case_sensitive', 'concepts__id', 'concepts__mnemonic',
                  'released', 'retired', 'is_active', 'concepts__parent__canonical_url', 'concepts__parent__uri')
        if expansion.versions_apart:
            rows = [HeldRow(*row) for row in ConceptMembership.objects.filter(
                expansion_id=expansion.id, concept__in=concepts).values_list(
                    *('source_version_id' if field == 'id' else field.replace('concepts__', 'concept__')
                      if field.startswith('concepts__') else f'source_version__{field}' for field in fields))]
            # a stored row its repository selected (no release did) is a member where a release holds it, as below
            heads = {row.concept_id for row in rows if row.label == HEAD and not self.is_carried(row)}
            settled = [row for row in rows if row.label != HEAD or row.concept_id not in heads]
            unsettled = [row for row in rows if row.label == HEAD and row.concept_id in heads] + ([
                HeldRow(*row) for row in Source.objects.filter(concepts__id__in=heads).exclude(
                    version=HEAD).values_list(*fields)] if heads else [])
        else:
            settled, unsettled = [], [HeldRow(*row) for row in Source.objects.filter(
                concepts__in=concepts).values_list(*fields)]
        shown = self.shown({row.version_id for row in settled + unsettled if not self.is_carried(row)})
        return [row for row in settled if self.is_carried(row) or row.version_id in shown] + self.held_rows(
            expansion, [row for row in unsettled if self.is_carried(row) or row.version_id in shown])

    def is_carried(self, row):
        return (Source, row.version_id) in self.carried

    def shown(self, version_ids):
        """Of these stored source versions, the ids of those the request's resolver shows the caller"""
        return set(self.resolver.viewable_rows(Source).filter(id__in=version_ids).values_list(
            'id', flat=True)) if version_ids else set()

    def held_rows(self, expansion, rows):
        """
        Of HeldRows for each source version holding a member's row that the request may see: HEAD's only when no other
        version holds it; a stored row's only in the versions the expansion recorded using when any of them holds it,
        else in its newest live release (released, not retired), else at its repository (reported in no version).
        """
        others = {row.concept_id for row in rows if row.label != HEAD}
        rows = [row for row in rows if row.label != HEAD or row.concept_id not in others]
        recorded = {version_id for field in ('explicit_source_versions', 'evaluated_source_versions')
                    for version_id in getattr(expansion, field).values_list('id', flat=True)}
        by_concept = {}
        for row in rows:
            by_concept.setdefault(row.concept_id, []).append(row)
        kept = []
        for held in by_concept.values():
            stored = [row for row in held if not self.is_carried(row)]
            if stored:
                used = [row for row in stored if row.version_id in recorded]
                live = [row for row in stored if row.label != HEAD and row.released and not row.retired and row.active]
                stored = used or ([max(live, key=lambda row: row.version_id)] if live else [
                    max(stored, key=lambda row: row.version_id)._replace(label=HEAD, canonical_url=None)])
            kept += [row for row in held if self.is_carried(row)] + stored
        return kept

    def members(self, expansion):
        """[(code system canonical, its version as carried (None for one with no version) or stored, code)] of an
        expansion's concepts (member_entries)"""
        return [row[:3] for row in self.member_entries(expansion)]

    def holds(self, expansion, system, code, version=None):
        """Whether an expansion holds a code of a code system (held_row)."""
        return self.held_row(expansion, system, code, version) is not None

    def held_row(self, expansion, system, code, version=None, source_version_id=None):  # pylint: disable=too-many-arguments
        """
        The MemberRow of a code of a code system in an expansion (member_entries): its code as stored, else ignoring
        case where the source version says it isn't case-sensitive; in the version named when the expansion holds the
        code system at that version (a version it doesn't hold the code system at is the FHIR layer's to report, not
        a reason the code isn't a member). A row of the source version `source_version_id` counts whatever canonical
        it's listed under. A code in a reserved code space it holds, listed or not, is there (reserved_rows). None when
        it's not there.
        """
        rows = self.held_entries(expansion, system, code, version, source_version_id)
        return next((row for row in rows if row.code == code), rows[0] if rows else None)

    def held_entries(self, expansion, system, code, version=None, source_version_id=None):  # pylint: disable=too-many-arguments
        """Each MemberRow held_row() could answer, in each release that holds the code: in each, that of its code as
        stored, else those ignoring case"""
        rows = [row for row in self.member_entries(expansion) + self.reserved_rows(
            expansion, [entry for entry in expansion.reserved_codes or [] if entry.get('all')], code)
                if row.system == system or (source_version_id and row.source_version_id == source_version_id)]
        if version and any(row.version == version for row in rows):  # it holds the code system at that version
            rows = [row for row in rows if row.version == version]
        folded = (code or '').casefold()
        rows = [row for row in rows
                if row.code == code or (row.case_sensitive is False and row.code.casefold() == folded)]
        exact = {row.source_version_id for row in rows if row.code == code}
        return [row for row in rows if row.code == code or row.source_version_id not in exact]

    # --- one include at a time (core.fhir.workspace.membership) ---
    def item_references(self, version, item, at_version=None, imports=True):
        """
        Unsaved references for one include of a loaded value set version (its compose's own item), made as the loader
        makes them from what compose_of() makes of it: at `at_version` (as named) in place of the version it states;
        without its imports when imports is False.
        """
        item = dict(item)
        if at_version is not None:
            item['version'] = at_version
        if not imports:
            item.pop('valueSet', None)
        return self.loader.references_of(version, {'include': self.rewritten(self.carried_resource(version), item)})

    def evaluate(self, version, references, codes, exclusions=True):
        """
        A new expansion of a loaded value set version, at request time under the request's version parameters, of
        `references` alone (and the version's exclusions, unless exclusions is False), narrowed to `codes`
        (ExpansionEvaluation.narrowed_to): which of those codes they select, and what they resolved. The value sets
        they import are built first, as build() builds them, narrowed to the same codes.
        """
        excluded_by = list(version.references.filter(include=False).order_by('id'))
        excluding = excluded_by if exclusions else []
        for imported in self.imports_of([*references, *excluding]):
            self.build(imported, codes)
        self.refuse_searches([*references, *excluded_by])  # as build() refuses them: any the value set would apply
        expansion = Expansion(
            collection_version=version, parameters=self.expansion_parameters(version), mnemonic=generate_temp_version(),
            created_by=version.updated_by, updated_by=version.updated_by)
        expansion.clean()
        expansion.save()
        self.evaluation.own_expansion_ids.add(expansion.id)  # built under it, as build_at_request_time's are
        with self.evaluation.narrowed_to(codes):
            expansion.add_references(references, index=False, is_adding_all=not exclusions, evaluation=self.evaluation)
        self.refuse_loops(expansion)
        self.note_bases(version, expansion)
        return expansion

    @cached_property
    def has_supplements(self):
        """Whether a supplement may apply in the request: it names one, carries a global one (with a url or not, as the
        stored-import refusal reads them: TxContext.refuse_stored_supplements), or carries a value set (or contains
        one) that declares one"""
        value_sets = [*self.resources.all('ValueSet'), self.resources.inline_value_set]
        value_sets += [item for resource in value_sets if resource is not None
                       for item in resource.get('contained') or [] if isinstance(item, dict)]
        return bool(self.supplements) or any(map(is_global_supplement, self.resources.all('CodeSystem'))) or any(
            declared_supplements(resource) for resource in value_sets if resource is not None)

    def note_bases(self, version, expansion):
        """The code system versions an expansion of a collection version used (Expansion.supplement_bases), kept for
        it when a supplement may apply in the request (has_supplements): what the supplements it declares, and those
        the request names, must apply to (core.fhir.engine.supplemented)"""
        if self.has_supplements:
            self.used_bases.setdefault(version.id, {}).update(
                (base.id, base) for base in expansion.supplement_bases())

    def bases_of(self, version=None):
        """The code system versions the evaluations of a collection version used (note_bases), else of every one:
        None for one never evaluated here"""
        if version is not None:
            found = self.used_bases.get(version.id)
            return None if found is None else list(found.values())
        return list({key: base for found in self.used_bases.values() for key, base in found.items()}.values())

    def import_of(self, importer, version):
        """
        OCL's evaluation of an import of a stored value set version by a loaded one (core.collections.imports
        .ValueSetImports), refusing one that leads back to a version being evaluated, or to itself, directly or through
        others (WorkspaceInvalid). Its expansion_of(version) is what the import reads, kept for the evaluation, which
        reads it again; the version is in its reporting_ids once that's its references evaluated again.
        """
        from core.collections.imports import ValueSetImports  # pylint: disable=import-outside-toplevel
        imports = ValueSetImports(self.evaluation, importer, self.expansion_parameters(importer))
        if imports.leads_back(version):
            raise WorkspaceInvalid('The value set imports one that leads back to itself, directly or through others.',
                                   value_set=version.canonical_url or version.uri)
        return imports

    @staticmethod
    def refuse_loops(expansion):
        """An expansion in which OCL found an import leading back to a value set being evaluated, directly or through
        others (core.collections.imports: a loop among stored value sets too, recorded as REFERENCE_VALUESET_LOOP), is
        a value set that can't be evaluated as given: WorkspaceInvalid, which FHIR answers as vs-invalid"""
        entry = next((entry for entry in expansion.unresolved_repo_versions or [] if entry.get(
            'type') == 'reference.valueset' and entry.get('reason') == REFERENCE_VALUESET_LOOP), None)
        if entry is not None:
            raise WorkspaceInvalid('The value set imports one that leads back to itself, directly or through others.',
                                   value_set=entry.get('url'))
