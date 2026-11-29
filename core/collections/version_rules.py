"""
An expansion's version parameters, as they apply when its evaluation follows FHIR's rules (ExpansionEvaluation.
fhir_rules). Without those rules force-system-version, check-system-version and default-valueset-version are stored
and not applied, and system-version applies as it always has.

- A code system's version, by the HL7 Terminology Ecosystem IG's order: force-system-version, else the version the
  reference names, else system-version, else check-system-version, else OCL's default (the expansion's lock, else the
  latest release, else HEAD). force-system-version overrides even a version the reference names. A parameter that
  decides a reference's version but names no version that exists leaves it unresolved: it never falls back.
- check-system-version also checks the version used: one it doesn't name is recorded as a failed check
  (VERSION_CHECK_FAILED_TYPE), and the reference keeps its members.
- default-valueset-version is the version of a value set a reference names without one, ahead of the value set lock.
  One that doesn't exist leaves the value set not found: it never falls back.

Each is a comma-separated list of url|version; with the rules, a version may be a wildcard. Each applies by the
repository its entry names, whatever URL or version a reference writes it with; the first entry for a repository
counts.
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


def repository_of(klass, url, namespace, evaluation):
    """The key of the repository `url` names, whatever version it names (url|version, or in an OCL path); None when
    there's none"""
    url, _ = split_canonical(url)
    found, _ = evaluation.resolve(klass, url, namespace)
    if not found.id and not is_canonical_uri(url):  # an OCL path naming a version that doesn't exist
        found, _ = evaluation.resolve(klass, drop_version(url if url.endswith('/') else url + '/'), namespace)
    return repository_key(found) if found.id else None


class VersionRule:
    """One parameter entry: the version it names (`spec`, decoded as the resolver reads it; perhaps a wildcard) and
    the repo version that resolves to (None when none does)"""

    def __init__(self, entry, spec, version):
        self.entry, self.spec, self.version = entry, spec, version


class VersionRules:
    """The version parameters an expansion applies, each {repository key: VersionRule}"""

    def __init__(self, evaluation, namespace, parameters):
        self.evaluation, self.namespace, self.parameters = evaluation, namespace, parameters
        self.repositories = {}  # by what a reference names, so references to one code system resolve it once

    @classmethod
    def of(cls, expansion, evaluation, system_version_differs=False):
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
        return cls(evaluation, expansion.get_system_version_namespace(expansion.collection_version.parent_url), given)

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
        rules = {}
        for entry in self.parameters[name]:
            url, spec = split_canonical(entry)  # a canonical URL or an OCL path, |version
            version, _ = self.evaluation.resolve(klass, url, self.namespace, spec)
            repository = repository_key(version) if version.id else \
                repository_of(klass, url, self.namespace, self.evaluation)
            if repository and repository not in rules:
                spec = decode_string(spec) if spec else (version.version if version.id else None)
                rules[repository] = VersionRule(entry, spec, version if version.id else None)
        return rules

    def repository_of(self, reference):
        key = (reference.system, reference.version, reference.resolution_namespace)
        if key not in self.repositories:
            self.repositories[key] = reference.system_repository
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
        repository = self.repository_of(reference)
        if repository in self.force:
            return self.force[repository]
        if not reference.is_versionless_expression:
            return None
        return self.system_version.get(repository) or self.check.get(repository)

    def failed_checks(self, reference, versions):
        """A failed check entry for each of the versions a reference used that its check-system-version doesn't name"""
        rule = self.check.get(self.repository_of(reference)) if self.check and self.applies_to(reference) else None
        if not rule:
            return []
        return [
            {
                'url': reference.expression, 'namespace': reference.resolution_namespace, 'system': reference.system,
                'version': version.version, 'check': rule.spec, 'type': VERSION_CHECK_FAILED_TYPE
            }
            for version in versions if not matches(rule.spec, version.version)
        ]
