"""
A request's context: what it carries, its inputs, OCL's stored content behind them, its limits and its deadline; and
resolving a canonical for it.

- A canonical resolves against the first place that has it: what the request carries (top-level resources; a
  contained one resolves only inside its container), then OCL's stored content (StoredContent:
  core.fhir.resolve.FhirResolver, and the stored provider core.fhir.stored installs), then FHIR's built-ins
  (core.fhir.engine.builtin), which stand in only for a canonical OCL stores no copy of, as the dispatch rule has it.
- A code system's version, by the HL7 Terminology Ecosystem IG's version rules: force-system-version overrides
  anything; else the version stated (a wildcard picks the newest it names); else system-version's default; else the
  check-system-version's version, when nothing else names one; else the newest (by the code system's
  versionAlgorithm). check-system-version that disagrees with the version chosen is reported on the resolution
  (CodeSystemResolution.check) for the operation to report where it applies, not raised.
  The rules that picked a version are listed (rules_used), for $expand to echo; a check that only agreed with a
  version stated isn't.
- A code system that can't be used says why (unknown, an unknown version with the versions known, a supplement,
  content not-present or example) and CodeSystemResolution.issue() words it. A stored one the engine has no provider
  for, and a stored value set or concept map, come back as a StoredRepository: the stored path answers for it.
- Supplements are out of scope, and refused wherever they would be used, never ignored (refuse_supplements): one
  named by useSupplement or a value set's valueset-supplement extension (not found, the IG's
  VALUESET_SUPPLEMENT_MISSING; carried, not supported), and a carried global supplement of a code system in play.
- Limits are the server's fixed FHIR_TX_* settings, the same for every caller. The request's deadline bounds the
  stored providers it makes too.
"""
import time

from django.conf import settings

from core.fhir.engine import messages, versions
from core.fhir.engine.builtin import builtin_resources
from core.fhir.engine.codesystem import InMemoryCodeSystem
from core.fhir.resolve import UnresolvedError

GLOBAL_SUPPLEMENT = 'http://hl7.org/fhir/StructureDefinition/codesystem-supplement-global'
VALUESET_SUPPLEMENT = 'http://hl7.org/fhir/StructureDefinition/valueset-supplement'
BUILD_LIMIT_FACTOR = 10  # the codes building an expansion may walk (imports, exclusions...), per code it may return
NOT_PROCESSED = ('not-present', 'example')


def limits():
    """The engine's fixed limits."""
    return {'resource_limit': settings.FHIR_TX_RESOURCE_LIMIT, 'concept_limit': settings.FHIR_TX_CONCEPT_LIMIT,
            'expansion_limit': settings.FHIR_TX_EXPANSION_LIMIT, 'time_limit_ms': settings.FHIR_TX_TIME_LIMIT_MS}


def split(url, version):
    """A canonical and its version: url|version, unless a version is named apart."""
    if isinstance(url, str) and '|' in url and not version:
        url, _, version = url.partition('|')
    return url, version or None


def marked_global(resource):
    """Whether a resource (as given, or read) says it's global (codesystem-supplement-global)."""
    extensions = resource.get('extension')
    return isinstance(extensions, list) and any(
        isinstance(item, dict) and item.get('url') == GLOBAL_SUPPLEMENT and item.get('valueBoolean') is True
        for item in extensions)


def is_global_supplement(resource):
    """Whether a carried code system is a global supplement."""
    return resource.is_supplement and marked_global(resource)


class StoredRepository:  # pylint: disable=too-few-public-methods
    """A repository version OCL stores that the stored path answers for: the engine hands the request back."""

    def __init__(self, repository_version, url, version_named=None):
        self.repository_version, self.url, self.version_named = repository_version, url, version_named

    def __repr__(self):
        return f'StoredRepository({self.url}|{self.version_named})'


class StoredContent:
    """
    OCL's stored content, for one request's resolver. core.fhir.stored installs the hooks:
    - code_system_provider(repository_version, resolver, url, deadline): its CodeSystemProvider, bounded by the
      request's deadline, or None to leave it to the stored path;
    - code_system_versions(stored, url): the versions of a stored code system, newest first (read as a method);
    - value_set_provider(stored_repository, context): an api.ValueSetProvider for a stored value set;
    - include_concept_set(repository_version, include, provider, resolver, limit): the api.ConceptSet an include (or
      exclude) of a stored code system selects, as OCL's own collection references evaluate it; an
      api.FilterNotSupported (with the filter's `index`) for one they can't express.
    """
    code_system_provider = None
    code_system_versions = None
    value_set_provider = None
    include_concept_set = None

    def __init__(self, resolver, cache=None):
        self.resolver = resolver
        self.deadline = None  # the request's (TxContext sets it), which bounds the providers made for it
        # what is read once a request (a batch's validations, made for one caller, share theirs): 'catalog', what
        # core.fhir.stored lists of the stored code systems; 'versions', versions_of by url
        self.cache = {} if cache is None else cache


    def resolve(self, resource_type, url, version=None):
        """The repository version the resolver serves for a canonical (and version), or None."""
        try:
            return self.resolver.resolve(resource_type, url, version)
        except UnresolvedError:
            return None

    def versions_of(self, url):
        """The versions of a stored code system, newest first, read once a request."""
        listed = self.cache.setdefault('versions', {})
        if url not in listed:
            hook = type(self).code_system_versions
            listed[url] = hook(self, url) if hook else []
        return listed[url]

    def provider_for(self, row, url):
        hook = type(self).code_system_provider
        return hook(row, self.resolver, url, self.deadline) if hook else None

    def include_concepts(self, row, include, provider, limit=None):
        """What an include of a stored code system selects (include_concept_set), within `limit` concepts walked, or
        None with no hook."""
        hook = type(self).include_concept_set
        return hook(row, include, provider, self.resolver, limit) if hook else None

    def code_system(self, url, version=None):
        """The provider of a stored code system version, or None."""
        row = self.resolve('CodeSystem', url, version)
        return self.provider_for(row, url) if row else None


class CodeSystemResolution:  # pylint: disable=too-many-instance-attributes
    """
    What a code system canonical (and version) resolved to: `provider`, or why there is none (`reason`: unknown-system,
    unknown-version, supplement, not-present; or `stored`, a StoredRepository the stored path answers for). `stated`
    is the version asked for, `spec` the one the rules used, `version` the one chosen and `how` (stated, wildcard,
    default, forced, check, newest); `check` is (wanted, chosen) when check-system-version disagrees.
    """

    def __init__(self, system, stated=None, **found):
        self.system, self.stated = system, stated
        self.spec, self.version, self.how = found.get('spec'), found.get('version'), found.get('how')
        self.provider, self.stored, self.reason = found.get('provider'), found.get('stored'), found.get('reason')
        self.known_versions, self.check = list(found.get('known_versions') or []), found.get('check')
        self.resource, self.row = found.get('resource'), found.get('row')  # the carried resource, or stored row

    @property
    def found(self):
        return self.provider is not None

    @property
    def unknown_system(self):
        return self.reason == 'unknown-system'

    def issue(self, expression=None, status=422):
        """The Issue saying why the code system can't be used (None when it can)."""
        asked = self.spec or self.stated
        common = {'expression': expression, 'http_status': status}
        if self.reason in ('unknown-system', 'unknown-version') and not self.known_versions:
            if asked:
                return messages.issue('error', 'not-found', 'not-found', 'UNKNOWN_CODESYSTEM_VERSION_NONE',
                                      system=self.system, version=asked, **common)
            return messages.issue('error', 'not-found', 'not-found', 'UNKNOWN_CODESYSTEM', system=self.system,
                                  **common)
        if self.reason == 'unknown-version':
            return messages.issue('error', 'not-found', 'not-found', 'UNKNOWN_CODESYSTEM_VERSION', system=self.system,
                                  version=asked, known=self.known_versions, **common)
        if self.reason == 'supplement':
            canonical = f'{self.system}|{self.version}' if self.version else self.system
            return messages.issue('error', 'invalid', 'invalid-data', 'CODESYSTEM_CS_NO_SUPPLEMENT',
                                  canonical=canonical, **common)
        if self.reason == 'not-present':
            return messages.issue('error', 'business-rule', 'invalid-data', 'code_system_not_present',
                                  system=self.system, version=self.version or '', content=self.resource.get('content'),
                                  **common)
        return None

    def __repr__(self):
        return f'CodeSystemResolution({self.system}|{self.version} {self.how} {self.reason})'


class TxContext:  # pylint: disable=too-many-instance-attributes
    """One request, as the engine's operations read it."""

    def __init__(  # pylint: disable=too-many-arguments
            self, resources, params, stored, time_limit_ms, expansion_limit, build_limit, deadline=None):
        self.resources, self.params, self.stored = resources, params, stored
        self.time_limit_ms, self.expansion_limit, self.build_limit = time_limit_ms, expansion_limit, build_limit
        self.deadline = deadline if deadline is not None else time.monotonic() + time_limit_ms / 1000
        stored.deadline = self.deadline
        self.builtins = builtin_resources()
        self.rules_used, self.providers = [], {}
        self.composes = {}  # value set composes prepared for this request, by key (valuesets.ValueSetCompose.key_of)

    def refuse_supplements(self, value_set=None, systems=()):
        """Refuse a supplement this request would use: named (by useSupplement, or `value_set`'s valueset-supplement
        extension), or a carried global one of a code system in `systems` (canonicals, with |version where known)."""
        named = list(self.params.use_supplements)
        data = getattr(value_set, 'data', None) or {}
        named += [item.get('valueCanonical') for item in data.get('extension') or []
                  if isinstance(item, dict) and item.get('url') == VALUESET_SUPPLEMENT and item.get('valueCanonical')]
        supplements = [resource for resource in self.resources.all('CodeSystem') if resource.is_supplement]
        for canonical in named:
            url, version = split(canonical, None)
            found = next((resource for resource in supplements
                          if resource.url == url and versions.matches(version, resource.version)), None)
            if found is None:
                raise messages.issue('error', 'not-found', 'not-found', 'VALUESET_SUPPLEMENT_MISSING',
                                     supplement=canonical)
            raise messages.issue('error', 'not-supported', 'not-supported', 'supplement_not_supported',
                                 supplement=canonical, system=found.supplements)
        in_play = [split(system, None) for system in systems]
        for resource in supplements:
            target, version = split(resource.supplements, None)
            if is_global_supplement(resource) and any(
                    url == target and (not version or not used or versions.matches(version, used))
                    for url, used in in_play):  # a version it doesn't supplement doesn't use it
                raise messages.issue('error', 'not-supported', 'not-supported', 'supplement_not_supported',
                                     supplement=resource.canonical, system=resource.supplements)

    def refuse_stored_supplements(self, provider, named=()):
        """
        Refuse a carried global supplement of a code system (of one of `named`, when given) that a stored value set's
        expansion (its api.ValueSetProvider) holds members of: the engine reads those members as they're stored, and
        would ignore it. One query a supplement, whatever the expansion's size; any release of the code system counts.
        """
        if provider is None:
            return
        named = {split(system, None)[0] for system in named if system}
        for resource in self.resources.all('CodeSystem'):
            target = split(resource.supplements, None)[0] if is_global_supplement(resource) else None
            if target and (not named or target in named) and provider.holds_system(target):
                raise messages.issue('error', 'not-supported', 'not-supported', 'supplement_not_supported',
                                     supplement=resource.canonical, system=resource.supplements)

    def check_time(self):
        """Past the request's deadline, the request is too costly."""
        if time.monotonic() > self.deadline:
            raise messages.issue('error', 'too-costly', 'too-costly', 'too_slow')

    # --- code systems ---
    def version_algorithm(self, url):
        """The versionAlgorithm a code system's carried (or built-in) versions declare: the first that declares one, so
        every version is ordered the same way."""
        for resources in (self.resources, self.builtins):
            for resource in resources.all('CodeSystem'):
                if resource.url == url and resource.version_algorithm:
                    return resource.version_algorithm
        return None

    def code_system_source(self, url):
        """Where a code system canonical resolves: ('carried', its resources), ('stored', its versions), ('builtin',
        its resources: a FHIR built-in OCL stores no copy of), or (None, [])."""
        found = [resource for resource in self.resources.all('CodeSystem') if resource.url == url]
        if found:
            return 'carried', found
        known = self.stored.versions_of(url)
        if known or self.stored.resolve('CodeSystem', url):
            return 'stored', known
        found = [resource for resource in self.builtins.all('CodeSystem') if resource.url == url]
        return ('builtin', found) if found else (None, [])

    def code_system_versions(self, url):
        """The versions of a code system canonical where it resolves."""
        source, found = self.code_system_source(url)
        if source == 'stored':
            return list(found)
        return [version for version in dict.fromkeys(resource.version for resource in found) if version]

    def version_rule(self, url, stated, rules):
        """(the version spec to use, how it was chosen)."""
        given = self.params.version_rules
        if rules and url in given.force:
            return given.force[url], 'forced'
        if stated:
            return stated, 'wildcard' if versions.is_wildcard(stated) else 'stated'
        if rules and url in given.default:
            return given.default[url], 'default'
        if rules and url in given.check:  # with nothing else to go on, the version the check asks for
            return given.check[url], 'check'
        return None, 'newest'

    def note_rules(self, url, how):
        given = self.params.version_rules
        for kind in {'default': ['default'], 'forced': ['force'], 'check': ['check']}.get(how, []):
            entry = (given.name(kind), given.given(kind, url))
            if entry not in self.rules_used:
                self.rules_used.append(entry)

    def code_system(self, url, version=None, rules=True):
        """The code system a canonical (and version) names, by the version rules (unless rules=False, for a coding's
        own version): a CodeSystemResolution."""
        url, stated = split(url, version)
        source, found = self.code_system_source(url)
        if source is None:
            return CodeSystemResolution(url, stated, reason='unknown-system')
        spec, how = self.version_rule(url, stated, rules)
        known = self.code_system_versions(url)
        if source == 'stored':
            return self.stored_code_system(url, stated, spec, how, known, rules)
        matching = [resource for resource in found if versions.matches(spec, resource.version)]
        if not matching:
            return CodeSystemResolution(url, stated, spec=spec, how=how, reason='unknown-version',
                                        known_versions=known)
        algorithm = next((resource.version_algorithm for resource in matching if resource.version_algorithm),
                         None) or self.version_algorithm(url)  # the versions named order by their own first
        newest = versions.newest([resource.version for resource in matching], algorithm)
        resource = next((item for item in matching if item.version == newest), matching[0])
        result = CodeSystemResolution(url, stated, spec=spec, how=how, version=resource.version, known_versions=known,
                                      resource=resource, check=self.disagreement(url, resource.version, rules))
        self.note_rules(url, how)
        if resource.is_supplement:
            result.reason = 'supplement'
        elif resource.get('content') in NOT_PROCESSED:
            result.reason = 'not-present'
        else:
            if id(resource.data) not in self.providers:
                self.providers[id(resource.data)] = InMemoryCodeSystem(resource)
            result.provider = self.providers[id(resource.data)]
        return result

    def stored_code_system(self, url, stated, spec, how, known, rules):  # pylint: disable=too-many-arguments
        chosen = versions.pick(spec, known) if spec else None
        if spec and chosen is None and not versions.is_wildcard(spec):
            chosen = spec  # an exact version FHIR's resolution may serve though it isn't listed (HEAD)
        row = self.stored.resolve('CodeSystem', url, chosen) if chosen or not spec else None
        if row is None:
            return CodeSystemResolution(url, stated, spec=spec, how=how, reason='unknown-version',
                                        known_versions=known)
        version = getattr(row, 'version', None) or chosen
        if getattr(row, 'is_supplement', False):  # never a code system to validate in or expand, here or stored
            return CodeSystemResolution(url, stated, spec=spec, how=how, version=version, known_versions=known,
                                        row=row, reason='supplement')
        key = ('stored', url, version)
        if key not in self.providers:
            self.providers[key] = self.stored.provider_for(row, url)
        result = CodeSystemResolution(url, stated, spec=spec, how=how, version=version, known_versions=known,
                                      provider=self.providers[key], row=row,
                                      check=self.disagreement(url, version, rules))
        if result.provider is None:
            result.stored = StoredRepository(row, url, version)
        self.note_rules(url, how)
        return result

    def disagreement(self, url, version, rules):
        wanted = self.params.version_rules.check.get(url) if rules else None
        return (wanted, version) if wanted and not versions.matches(wanted, version) else None

    # --- value sets and concept maps ---
    def resolve_resource(self, resource_type, url, version=None):
        """A value set or concept map: the carried resource, a StoredRepository for one OCL stores, the built-in one
        (a FHIR built-in OCL stores no copy of), or None. A canonical the request carries never resolves elsewhere."""
        url, version = split(url, version)
        if any(resource.url == url for resource in self.resources.all(resource_type)):
            return self.resources.find(resource_type, url, version)
        row = self.stored.resolve(resource_type, url, version)
        if row:
            return StoredRepository(row, url, version)
        if self.stored.resolve(resource_type, url) is None and any(
                resource.url == url for resource in self.builtins.all(resource_type)):
            return self.builtins.find(resource_type, url, version)
        return None

    def value_set(self, url, version=None):
        return self.resolve_resource('ValueSet', url, version)

    def concept_map(self, url, version=None):
        return self.resolve_resource('ConceptMap', url, version)

    def value_set_versions(self, url):
        """The versions carried (or built in, when OCL stores no copy) of a value set canonical."""
        listed = self.resources.versions('ValueSet', url)
        if listed or self.stored.resolve('ValueSet', url) is not None:
            return listed
        return self.builtins.versions('ValueSet', url)

    def value_set_provider(self, stored):
        """The api.ValueSetProvider for a stored value set (a StoredRepository), or None."""
        hook = type(self.stored).value_set_provider
        return hook(stored, self) if hook else None
