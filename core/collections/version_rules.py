"""
An expansion's version parameters, as they apply when its evaluation follows FHIR's rules (ExpansionEvaluation.
fhir_rules). Without those rules force-system-version, check-system-version and default-valueset-version are stored
and not applied, and system-version applies as it always has.

- A code system's version, by the HL7 Terminology Ecosystem IG's order: force-system-version, else the version the
  reference names, else system-version, else check-system-version, else OCL's default (the expansion's lock, else the
  latest release, else HEAD). force-system-version overrides even a version the reference names. A parameter that
  decides a reference's version but names no version that exists leaves it unresolved: it never falls back.
- check-system-version also checks the version used: one it doesn't name is recorded as a failed check
  (VERSION_CHECK_FAILED_TYPE), naming the version by its id too, and the reference keeps its members.
- default-valueset-version is the version of a value set a reference names without one, ahead of the value set lock.
  One that doesn't exist leaves the value set not found: it never falls back.

Each is a comma-separated list of url|version; with the rules, a version may be a wildcard. Each applies by the
repository its entry names, whatever URL or version a reference writes it with. One that names a canonical URL also
applies to every reference to that canonical URL that names the same repository by it (in its own namespace, without a
version), whichever repository with the URL the reference or the entry resolves to (canonical_key). The first entry
that applies counts.
"""
from django.utils.functional import cached_property

from core.collections.constants import VERSION_CHECK_FAILED_TYPE
from core.common.utils import decode_string, drop_version, is_canonical_uri, split_canonical
from core.common.versions import matches

SYSTEM_VERSION = 'system-version'
FORCE_SYSTEM_VERSION = 'force-system-version'
CHECK_SYSTEM_VERSION = 'check-system-version'
DEFAULT_VALUESET_VERSION = 'default-valueset-version'
PARAMETERS = (SYSTEM_VERSION, FORCE_SYSTEM_VERSION, CHECK_SYSTEM_VERSION, DEFAULT_VALUESET_VERSION)


def entries_of(value):
    return [entry.strip() for entry in value.split(',') if entry.strip()] if isinstance(value, str) else []


def repository_key(version):
    """What identifies the repository a repo version is a version of: its type, owner and short code, read exactly"""
    return type(version).__name__, version.organization_id, version.user_id, version.mnemonic


def canonical_key(url, alone):
    """
    What identifies the code system or value set a canonical URL names, whichever repository with it holds the version
    asked for: FHIR's resolution serves a version named with a canonical URL from another repository with it when the
    one the resolver picks holds none so named (core.fhir.resolve, decision 9), while a reference that names no
    version resolves to the one the resolver picks. The URL as written, without a |version, and `alone`, the
    repository the URL names without a version where it's read (repository_of; None when none): with OCL's URL
    registries one canonical URL may name another repository in another owner's namespace. None for an OCL path,
    which names its repository itself.
    """
    url = (url or '').split('|')[0]
    return ('canonical', url, alone) if is_canonical_uri(url) else None


def repository_of(klass, url, namespace, evaluation):
    """The key of the repository `url` names, whatever version it names (url|version, or in an OCL path); None when
    there's none"""
    url, _ = split_canonical(url)
    found, _ = evaluation.resolve(klass, url, namespace)
    if not found.id and not is_canonical_uri(url):  # an OCL path naming a version that doesn't exist
        found, _ = evaluation.resolve(klass, drop_version(url if url.endswith('/') else url + '/'), namespace)
    return repository_key(found) if found.id else None


def held_apart(entry, version, namespace, evaluation):
    """Whether a system-version entry naming a canonical URL resolved to another repository than its URL alone names
    (canonical_key). Only an evaluation with its own resolve() can; the shared resolver isn't asked"""
    from core.collections.evaluation import ExpansionEvaluation
    from core.sources.models import Source
    if type(evaluation).resolve is ExpansionEvaluation.resolve:
        return False
    url, _ = split_canonical(entry)
    return is_canonical_uri(url) and repository_of(Source, url, namespace, evaluation) != repository_key(version)


class VersionRule:
    """One parameter entry: the version it names (`spec`, decoded as the resolver reads it; perhaps a wildcard), the
    repo version that resolves to (None when none does) and its place among its parameter's entries. `falls_back`: a
    lock whose version is gone, which leaves a reference to OCL's default, as without the rules"""

    def __init__(self, entry, spec, version, index=0, falls_back=False):  # pylint: disable=too-many-arguments
        self.entry, self.spec, self.version, self.index = entry, spec, version, index
        self.falls_back = falls_back


class Rules(dict):
    """One parameter's rules, {key: VersionRule}: by the repository each entry names (repository_key) and, for one
    naming a canonical URL, by that too (canonical_key)"""

    def find(self, *keys):
        """The rule of the first entry that names any of the keys given, None when none does"""
        found = [self[key] for key in keys if key and key in self]
        return min(found, key=lambda rule: rule.index) if found else None


class VersionRules:
    """The version parameters an expansion applies, each {repository key: VersionRule}"""

    def __init__(self, evaluation, namespace, parameters, falls_back=()):  # pylint: disable=too-many-arguments
        self.evaluation, self.namespace, self.parameters = evaluation, namespace, parameters
        # the system-version entries that decide no reference's version when they don't resolve, as without the rules:
        # a lock's, whose version was deleted (Expansion.system_versions_that_fall_back)
        self.falls_back = falls_back
        self.repositories = {}  # by what a reference names, so references to one code system resolve it once

    @classmethod
    def of(cls, expansion, evaluation, system_version_differs=False, falls_back=()):
        """
        The rules an expansion's parameters give under the evaluation, or None: when it gives none the rules apply
        differently (system-version only when `system_version_differs`: an entry doesn't resolve, or two name one
        repository, where the rules take the first), or the evaluation
        doesn't follow FHIR's rules, which is asked only when it gives one.
        """
        from core.collections.models import ExpansionParameters
        parameters = ExpansionParameters.normalize_keys(expansion.parameters or {})
        given = {name: entries_of(parameters.get(name)) for name in PARAMETERS}
        differs = [name for name in PARAMETERS if name != SYSTEM_VERSION or system_version_differs]
        if not any(given[name] for name in differs) or not evaluation.fhir_rules:
            return None
        return cls(
            evaluation, expansion.get_system_version_namespace(expansion.collection_version.parent_url), given,
            falls_back)

    @cached_property
    def system_version(self):
        return self.rules(SYSTEM_VERSION)

    @cached_property
    def force(self):
        return self.rules(FORCE_SYSTEM_VERSION)

    @cached_property
    def check(self):
        return self.rules(CHECK_SYSTEM_VERSION)

    @cached_property
    def value_set_versions(self):
        return self.rules(DEFAULT_VALUESET_VERSION)

    def rules(self, name):
        from core.collections.models import Collection
        from core.sources.models import Source
        klass = Collection if name == DEFAULT_VALUESET_VERSION else Source
        rules = Rules()
        for index, entry in enumerate(self.parameters[name]):
            url, spec = split_canonical(entry)  # a canonical URL or an OCL path, |version
            version, _ = self.evaluation.resolve(klass, url, self.namespace, spec)
            if self.evaluation.hides(version):  # at request time, one its caller can't view is one not found
                version = klass()
            alone = repository_of(klass, url, self.namespace, self.evaluation) if (
                is_canonical_uri(url) or not version.id) else None
            repository = repository_key(version) if version.id else alone
            spec = decode_string(spec) if spec else (version.version if version.id else None)
            # a lock whose version is gone: it still decides before check-system-version, by falling back
            rule = VersionRule(entry, spec, version if version.id else None, index, falls_back=(
                name == SYSTEM_VERSION and entry in self.falls_back and not version.id))
            for key in filter(None, (repository, canonical_key(url, alone))):
                rules.setdefault(key, rule)
        return rules

    def keys_of(self, reference):
        """What a reference's code system is named by in the rules: its repository, and its canonical URL if it names
        one"""
        from core.sources.models import Source
        key = (reference.system, reference.version, reference.resolution_namespace)
        if key not in self.repositories:
            alone = repository_of(Source, reference.system, reference.resolution_namespace, reference.evaluation) if \
                is_canonical_uri(split_canonical(reference.system)[0]) else None
            self.repositories[key] = (reference.system_repository, canonical_key(reference.system, alone))
        return self.repositories[key]

    @staticmethod
    def applies_to(reference):
        """A reference to a code system, but not one to a concept or mapping version, which keeps its own resolution"""
        return bool(reference.system) and not reference.resource_version

    def rule_for(self, reference):
        """
        The parameter that decides the version of the code system a reference names, in the IG's order:
        force-system-version; then, for a reference that names no version, system-version, then check-system-version.
        None: the reference's own version, else OCL's default.
        """
        if not self.applies_to(reference) or not (self.force or self.system_version or self.check):
            return None
        keys = self.keys_of(reference)
        forced = self.force.find(*keys)
        if forced or not reference.is_versionless_expression:
            return forced
        rule = self.system_version.find(*keys) or self.check.find(*keys)
        return None if rule and rule.falls_back else rule

    def failed_checks(self, reference, versions):
        """
        A failed check entry for each of the versions a reference used that its check-system-version doesn't name. It
        names the version by its id too (version_id): another repository may hold a version with the same URL and label,
        so what may be shown of the entry is decided by the version it names. Readers are given the entry without it
        (Expansion.get_unresolved_repo_versions_for).
        """
        rule = self.check.find(*self.keys_of(reference)) if self.check and self.applies_to(reference) else None
        if not rule:
            return []
        return [
            {
                'url': reference.expression, 'namespace': reference.resolution_namespace, 'system': reference.system,
                'version': version.version, 'check': rule.spec, 'type': VERSION_CHECK_FAILED_TYPE,
                'version_id': version.id
            }
            for version in versions if not matches(rule.spec, version.version)
        ]
