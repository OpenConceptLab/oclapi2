"""
How an expansion evaluated under FHIR's rules (ExpansionEvaluation.fhir_rules) reads the value sets its references
import. Without those rules a value set reference reads the imported version's default expansion, as it always has.

- Version parameters reach imported value sets. An imported version's default expansion is read as it is only when
  nothing the expansion being evaluated brings would change it:
  (1) every repository version it used, however deep, resolves the same: none at a URL the evaluation has content of
      its own for (ExpansionEvaluation.has_own: a canonical a request carries); none of a repository whose version
      force-system-version fixes to another; none check-system-version doesn't name; and none it chose itself (named
      without a version) that system-version, check-system-version or default-valueset-version gives another version;
  (2) nothing it recorded as unresolved is something the evaluation can now resolve: a URL it has content of its own
      for, or a repository a version parameter names;
  (3) it used one version of each source;
  (4) the default expansions it read form no loop.
  Otherwise the imported version's references are evaluated again, in an expansion that isn't kept
  (Expansion.build_at_request_time), under the version parameters of the expansion being evaluated ahead of its own
  default expansion's, and from that expansion's locks: what the parameters don't change stays as it was. Within an
  evaluation open at request time that expansion lasts as long as the evaluation; otherwise it's built in one opened
  for it, rolled back once its members are read (EvaluatedImport). A failed version check, or a version parameter
  naming no version that exists, met in such an import is recorded on the expansion being evaluated too, marked with
  the value set it came through (`via`).
- A value set that leads back to itself is refused. An import of a value set version whose evaluation leads back to a
  version being evaluated (the one being built, or one importing it), or to itself, directly or through others,
  adds nothing and is recorded as such (REFERENCE_VALUESET_LOOP). A version reached twice by two routes is not a
  loop. Versions are what's identified, as each import names or resolves one: a version importing an earlier release
  of its own collection doesn't loop unless that release leads back. Adding a reference whose import leads back to the
  collection version it's added to is refused (Collection.add_references).
"""
import json

from django.utils.functional import cached_property

from core.collections.constants import VERSION_CHECK_FAILED_TYPE
from core.collections.version_rules import DEFAULT_VALUESET_VERSION, PARAMETERS, VersionRules, entries_of, \
    repository_key, repository_of
from core.common.utils import split_canonical
from core.common.versions import matches


def version_parameters(parameters):
    """{name: [entry, ...]} of the version parameters an expansion's parameters give"""
    from core.collections.models import ExpansionParameters
    parameters = ExpansionParameters.normalize_keys(parameters or {})
    return {name: entries_of(parameters.get(name)) for name in PARAMETERS}


class EvaluatedImport:
    """
    An imported version's members as an expansion evaluated in a rolled-back transaction found them, read before the
    rollback: what a value set reference reads in place of that expansion
    """
    id = None

    def __init__(self, expansion):
        self.concept_ids = list(expansion.concepts.values_list('id', flat=True))
        self.mapping_ids = list(expansion.mappings.values_list('id', flat=True))
        self.unresolved_repo_versions = list(expansion.unresolved_repo_versions or [])

    @property
    def concepts(self):
        from core.concepts.models import Concept
        return Concept.objects.filter(id__in=self.concept_ids)

    @property
    def mappings(self):
        from core.mappings.models import Mapping
        return Mapping.objects.filter(id__in=self.mapping_ids)


class ValueSetImports:  # pylint: disable=too-many-instance-attributes
    """
    The value sets one expansion's references import, as it reads them under FHIR's rules (the module says how).
    `collection_version` is the version being evaluated; `parameters`, the expansion's parameters.
    """

    def __init__(self, evaluation, collection_version, parameters):
        self.evaluation, self.collection_version = evaluation, collection_version
        self.parameters = version_parameters(parameters)
        # the versions being evaluated, outermost first: an import leading back to one loops
        self.chain = (*evaluation.import_chain, collection_version.id)
        self.read = {}  # version id: what its importers read (its default expansion, or one evaluated here), or None
        self.evaluated_ids = set()  # those of them evaluated here
        self._imports_of, self._looping, self._loop_free = {}, {}, set()
        self._stable, self._defaults = {}, {}

    @cached_property
    def namespace(self):
        from core.collections.models import Expansion
        return Expansion.get_system_version_namespace(self.collection_version.parent_url)

    @cached_property
    def rules(self):
        """The expansion's version parameters (core.collections.version_rules), or None when it gives none"""
        if not any(self.parameters.values()):
            return None
        return VersionRules(self.evaluation, self.namespace, self.parameters)

    @cached_property
    def signature(self):
        return json.dumps(self.parameters, sort_keys=True)

    def default_expansion(self, version):
        if version.id not in self._defaults:
            self._defaults[version.id] = version.expansion if version.expansion_uri else None
        return self._defaults[version.id]

    def parameters_for(self, stored):
        """What an imported version is evaluated under: its default expansion's parameters, with the version parameters
        of the expansion being evaluated ahead of its own, so for a repository both name, the first (this one's)
        counts"""
        from core.collections.models import ExpansionParameters
        own = ExpansionParameters.normalize_keys(dict(stored.parameters or {}))
        given = version_parameters(own)
        for name in PARAMETERS:
            entries = [*self.parameters[name], *given[name]]
            if entries:
                own[name] = ','.join(entries)
            else:
                own.pop(name, None)
        return own

    # --- loops ---
    def imports_of(self, version):
        """The value set versions `version`'s references import, as evaluating it here resolves them: each
        reference's own creator able to view them"""
        if version.id not in self._imports_of:
            from core.collections.models import Expansion
            stored = self.default_expansion(version)
            # as Expansion.add_references reads them for an expansion built from that one (build_at_request_time)
            locks = list(stored.evaluated_collection_versions.filter(is_active=True).order_by('-id')) if (
                stored and stored.built_with) else None
            namespace = Expansion.get_system_version_namespace(version.parent_url)
            value_set_versions = None
            parameters = self.parameters_for(stored) if stored else {
                name: ','.join(entries) for name, entries in self.parameters.items() if entries}
            rules = VersionRules(self.evaluation, namespace, version_parameters(parameters))
            if rules.parameters.get(DEFAULT_VALUESET_VERSION):
                value_set_versions = rules.value_set_versions
            found = {}
            for reference in version.references.filter(valueset__isnull=False).order_by('id'):
                if not reference.valueset:
                    continue
                reference.set_evaluation(self.evaluation)
                if not reference.namespace:
                    reference.__dict__['resolution_namespace'] = namespace
                reference.set_valueset_locks(locks, value_set_versions)
                for imported in reference.resolve_valueset_versions:
                    if imported.id in reference.viewable_valueset_version_ids:
                        found.setdefault(imported.id, imported)
            self._imports_of[version.id] = list(found.values())
        return self._imports_of[version.id]

    def leads_back(self, version):
        """Whether evaluating an import of `version` here loops: it leads back to a version being evaluated, or to
        itself, directly or through others"""
        if version.id not in self._looping:
            self._looping[version.id] = self.visit(version, set())
        return self._looping[version.id]

    def visit(self, version, open_ids):
        if version.id in self.chain or version.id in open_ids:
            return True
        if version.id in self._loop_free:
            return False
        self.evaluation.check_deadline()
        open_ids.add(version.id)
        if any(self.visit(imported, open_ids) for imported in self.imports_of(version)):
            return True
        open_ids.discard(version.id)
        self._loop_free.add(version.id)  # nothing it leads to loops, whatever route reaches it
        return False

    def leads_to(self, version, target_id):
        """Whether evaluating `version` here reaches the version `target_id`, directly or through others"""
        seen, pending = set(), [version]
        while pending:
            current = pending.pop()
            if current.id == target_id:
                return True
            if current.id not in seen:
                seen.add(current.id)
                pending.extend(self.imports_of(current))
        return False

    # --- reading or evaluating ---
    def expansion_of(self, version):
        """What an import of `version` that doesn't loop reads: its default expansion when that may be read as it is,
        else one evaluated here; None when it has no default expansion"""
        if version.id not in self.read:
            stored = self.default_expansion(version)
            if stored is None or self.can_read(stored):
                self.read[version.id] = stored
            else:
                self.read[version.id] = self.evaluate(version, stored)
                self.evaluated_ids.add(version.id)
        return self.read[version.id]

    def can_read(self, stored):
        built_with = self.evaluation.built.get(stored.id)
        if built_with is not None:  # built at request time under this evaluation (a carried value set's)
            return built_with == self.signature
        return self.is_stable(stored)

    def is_stable(self, expansion):
        """Whether an expansion may be read as it is: (1) to (4) in the module's list"""
        if expansion.id not in self._stable:
            self._stable[expansion.id] = False  # while it's checked: one that leads back to it isn't read as it is
            self._stable[expansion.id] = self.uses_one_version_per_source(expansion) and \
                self.versions_hold(expansion) and not self.resolves_now(expansion) and all(
                    self.can_read_default(version) for version in [
                        *expansion.recorded_explicit_collection_versions,
                        *expansion.recorded_evaluated_collection_versions])
        return self._stable[expansion.id]

    def can_read_default(self, version):
        stored = self.default_expansion(version)
        return stored is None or self.can_read(stored)

    @staticmethod
    def uses_one_version_per_source(expansion):
        versions = {}
        for version in expansion.recorded_source_versions:
            versions.setdefault(repository_key(version), set()).add(version.id)
        return all(len(ids) == 1 for ids in versions.values())

    def is_replaced(self, version):
        return bool(version.canonical_url) and self.evaluation.has_own(type(version), version.canonical_url)

    @staticmethod
    def resolves_to(rule, version):
        return rule.version is not None and rule.version.id == version.id

    def versions_hold(self, expansion):
        """(1): each version it used, as the version parameters and the evaluation's own content leave it"""
        rules = self.rules
        sources = [(version, False) for version in expansion.recorded_explicit_source_versions] + [
            (version, True) for version in expansion.recorded_evaluated_source_versions]
        for version, chosen in sources:
            if self.is_replaced(version):
                return False
            if rules is None:
                continue
            key = repository_key(version)
            force, check = rules.force.get(key), rules.check.get(key)
            if (force and not self.resolves_to(force, version)) or (
                    check and not (check.spec and matches(check.spec, version.version))):
                return False
            # system-version, else check-system-version, gives a version the expansion chose; force-system-version wins
            given = (rules.system_version.get(key) or check) if chosen and not force else None
            if given and not self.resolves_to(given, version):
                return False
        value_sets = [(version, False) for version in expansion.recorded_explicit_collection_versions] + [
            (version, True) for version in expansion.recorded_evaluated_collection_versions]
        for version, chosen in value_sets:
            if self.is_replaced(version):
                return False
            given = rules.value_set_versions.get(repository_key(version)) if rules and chosen else None
            if given and not self.resolves_to(given, version):
                return False
        return True

    def resolves_now(self, expansion):
        """(2): whether something it recorded as unresolved is what the evaluation's own content or a version
        parameter names"""
        from core.collections.models import Collection
        from core.sources.models import Source
        rules = self.rules
        for entry in expansion.unresolved_repo_versions or []:
            entry_type, url = entry.get('type'), entry.get('url')
            klass = {'reference.system': Source, 'reference.valueset': Collection}.get(entry_type)
            if not klass or not url:
                continue
            if self.evaluation.has_own(klass, split_canonical(url)[0]):
                return True
            if rules is None:
                continue
            named = [rules.force, rules.system_version, rules.check] if klass is Source else [rules.value_set_versions]
            if any(named) and repository_of(klass, url, entry.get('namespace'), self.evaluation) in set().union(
                    *(set(given) for given in named)):
                return True
        return False

    def evaluate(self, version, stored):
        """The imported version's references evaluated again, in an expansion that isn't kept (the module says how)"""
        from core.collections.models import Expansion
        parameters = self.parameters_for(stored)
        if self.evaluation.is_request_time:
            key = (version.id, json.dumps(parameters, sort_keys=True, default=str))
            if key not in self.evaluation.imports:  # not again for another expansion of this evaluation
                with self.evaluation.importing((*self.chain, version.id)):
                    self.evaluation.imports[key] = Expansion.build_at_request_time(
                        version, self.evaluation, parameters, locks_of=stored)
            return self.evaluation.imports[key]
        with self.evaluation.at_request_time(), self.evaluation.importing((*self.chain, version.id)):
            return EvaluatedImport(
                Expansion.build_at_request_time(version, self.evaluation, parameters, locks_of=stored))

    def entries_of(self, reference):
        """What evaluating a reference's imports again found that the version parameters of the expansion being
        evaluated caused: a failed version check, or a parameter naming no version that exists, marked with the value
        set it came through"""
        given = {entry for entries in self.parameters.values() for entry in entries}
        checks = {rule.spec for rule in self.rules.check.values()} if self.rules and self.rules.check else set()
        found = []
        for valueset, version in reference.resolved_valuesets:
            if version.id not in self.evaluated_ids:
                continue
            for entry in self.read[version.id].unresolved_repo_versions or []:
                if (entry.get('type') == VERSION_CHECK_FAILED_TYPE and entry.get('check') in checks) or (
                        entry.get('type') == 'reference.system' and entry.get('parameter') in given):
                    found.append({**entry, 'via': valueset})
        return found
