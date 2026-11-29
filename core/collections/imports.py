"""
How an expansion evaluated under FHIR's rules (ExpansionEvaluation.fhir_rules) reads the value sets its references
import. Without those rules a value set reference reads the imported version's default expansion, as it always has.

- Version parameters reach imported value sets. An imported version is evaluated under the version parameters of the
  expansion importing it, each as it resolves in that expansion's namespace, ahead of the version parameters of the
  imported version's own default expansion (for a repository both name, the importer's count), and from that default
  expansion's locks: what the parameters don't change stays as it was. An importer's entry that names no repository
  in its own namespace doesn't reach the import. Its default expansion is read as it is only when nothing the importer
  brings would change it:
  (1) every source version it used resolves the same: none it reached by a URL the evaluation has content of its
      own for (ExpansionEvaluation.has_own: a canonical a request carries), as its references and parameters name
      them; and none of a repository force-system-version, system-version or check-system-version gives another
      version, or check-system-version doesn't name. An expansion built before OCL told apart the versions its
      references named from those it chose recorded both alike, so system-version is asked of every one;
  (2) nothing it recorded as unresolved is something the evaluation can now resolve: a URL it has content of its own
      for, or a repository a version parameter names;
  (3) it used one version of each source;
  (4) it read no other value set. An expansion records which value set versions it read, not what they held then, so
      nothing about what it took from them, however deep (the versions they used, their loops), can be checked: such
      an expansion is always evaluated again, from what those value sets hold now.
  Otherwise the imported version's references are evaluated again, in an expansion that isn't kept
  (Expansion.build_at_request_time). Within an evaluation open at request time that expansion lasts as long as the
  evaluation; otherwise it's built in one opened for it, rolled back once its members are read (EvaluatedImport). What
  the importer's version parameters cause in it (a failed version check, a parameter naming no version that exists)
  is recorded on the importing expansion too, marked with the value set it came through (`via`) and the route of
  value sets it came by (`via_path`, each [url, namespace], outermost first, and `via_versions`, the value set
  versions it reached by them): a reader sees what it is only when they can view each of those versions. What a
  value set the evaluation built under the same parameters (a carried one) found is recorded alike.
- A value set that leads back to itself is refused. An import of a value set version whose evaluation leads back to a
  version being evaluated (the one being built, or one importing it), or to itself, directly or through others,
  adds nothing and is recorded as such (REFERENCE_VALUESET_LOOP). A version reached twice by two routes is not a
  loop. Versions are what's identified, as each import names or resolves one (under the parameters that reach it): a
  version importing an earlier release of its own collection doesn't loop unless that release leads back. Adding a
  reference whose import leads back to the collection version it's added to is refused (Collection.add_references).
  An expansion that reuses its references' saved results checks for loops only (`evaluates` False).
"""
import json

from django.utils.functional import cached_property

from core.collections.constants import VERSION_CHECK_FAILED_TYPE
from core.collections.version_rules import DEFAULT_VALUESET_VERSION, PARAMETERS, VersionRules, entries_of, \
    repository_key, repository_of
from core.common.utils import split_canonical
from core.common.versions import matches

# what an import evaluated again records that the importer's version parameters can cause, and so recorded on the
# importer too
PROPAGATED_TYPES = ('reference.system', 'reference.valueset', VERSION_CHECK_FAILED_TYPE)


def version_parameters(parameters):
    """{name: [entry, ...]} of the version parameters an expansion's parameters give"""
    from core.collections.models import ExpansionParameters
    parameters = ExpansionParameters.normalize_keys(parameters or {})
    return {name: entries_of(parameters.get(name)) for name in PARAMETERS}


def klass_of(name):
    from core.collections.models import Collection
    from core.sources.models import Source
    return Collection if name == DEFAULT_VALUESET_VERSION else Source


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


class ValueSetImports:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """
    The value sets one expansion's references import, as it reads them under FHIR's rules (the module says how).
    `collection_version` is the version being evaluated; `parameters`, the expansion's parameters (their version
    parameters resolving in its namespace). With `evaluates` False it only checks for loops, and reads each import's
    default expansion as it is. `root`: the one this answers for, as the imports of one of its imports.
    """

    def __init__(self, evaluation, collection_version, parameters, evaluates=True, root=None):  # pylint: disable=too-many-arguments
        self.evaluation, self.collection_version, self.evaluates = evaluation, collection_version, evaluates
        self.parameters = version_parameters(parameters)
        self.root = root or self
        # the versions being evaluated, outermost first: an import leading back to one loops
        self.chain = (*evaluation.import_chain, collection_version.id)
        self.read = {}  # version id: what its importers read (its default expansion, or one evaluated here), or None
        # those of them built under these parameters by this evaluation: what the parameters caused there counts here
        self.reporting_ids = set()
        self._children, self._looping, self._stable = {}, {}, {}
        if root is None:  # shared by all it answers for
            self._defaults, self._namespaces = {}, {}
            self.originals = {}  # an entry as rewritten for another namespace: the entry it was given as

    @cached_property
    def namespace(self):
        return self.namespace_of(self.collection_version)

    def namespace_of(self, version):
        from core.collections.models import Expansion
        namespaces = self.root._namespaces  # pylint: disable=protected-access
        if version.id not in namespaces:
            namespaces[version.id] = Expansion.get_system_version_namespace(version.parent_url)
        return namespaces[version.id]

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
        defaults = self.root._defaults  # pylint: disable=protected-access
        if version.id not in defaults:
            defaults[version.id] = version.expansion if version.expansion_uri else None
        return defaults[version.id]

    # --- the parameters an import is evaluated under ---
    def parameters_for(self, version):
        """What an imported version is evaluated under: its default expansion's parameters, with this expansion's
        version parameters, as they resolve in its namespace, ahead of its own"""
        from core.collections.models import ExpansionParameters
        stored = self.default_expansion(version)
        own = ExpansionParameters.normalize_keys(dict(stored.parameters or {})) if stored else {}
        given = version_parameters(own)
        namespace = self.namespace_of(version)
        for name in PARAMETERS:
            inherited = [self.in_namespace(name, entry, namespace) for entry in self.parameters[name]]
            # once each, so parameters met again around a loop don't grow
            entries = list(dict.fromkeys([*(entry for entry in inherited if entry), *given[name]]))
            if entries:
                own[name] = ','.join(entries)
            else:
                own.pop(name, None)
        return own

    def in_namespace(self, name, entry, namespace):
        """An entry as it names its repository in `namespace`: as given, or, where it would name another repository
        there (each owner's URL registry resolves canonicals its own way), by the OCL path of the one it names here.
        None when it names no repository here: it doesn't reach an import"""
        if namespace == self.namespace:
            return entry
        klass = klass_of(name)
        url, spec = split_canonical(entry)
        key = repository_of(klass, url, self.namespace, self.evaluation)  # a version it names may not exist
        if key is None:
            return None
        if repository_of(klass, url, namespace, self.evaluation) == key:
            return entry
        found, _ = self.evaluation.resolve(klass, url, self.namespace)
        if not found.id:
            return entry
        rewritten = f'{found.versioned_object_url}|{spec}' if spec else found.versioned_object_url
        if repository_of(klass, rewritten, namespace, self.evaluation) != repository_key(found):
            return entry
        self.root.originals[rewritten] = self.root.originals.get(entry, entry)
        return rewritten

    def child(self, version):
        """The imports of an imported version, as evaluating it here reads them: under parameters_for it"""
        if version.id not in self._children:
            self._children[version.id] = ValueSetImports(
                self.evaluation, version, self.parameters_for(version), evaluates=False, root=self.root)
        return self._children[version.id]

    # --- loops ---
    def imports(self):
        """The value set versions the references of the version this answers for import, as its evaluation resolves
        them: each reference's own creator able to view them"""
        if 'imports' not in self.__dict__:
            stored = self.default_expansion(self.collection_version)
            # as Expansion.add_references reads them for an expansion built from that one (build_at_request_time)
            locks = list(stored.evaluated_collection_versions.filter(is_active=True).order_by('-id')) if (
                stored and stored.built_with) else None
            value_set_versions = self.rules.value_set_versions if self.rules and self.parameters[
                DEFAULT_VALUESET_VERSION] else None
            found = {}
            references = self.collection_version.references.filter(valueset__isnull=False).order_by('id')
            for reference in references:
                if not reference.valueset:
                    continue
                reference.set_evaluation(self.evaluation)
                if not reference.namespace:
                    reference.__dict__['resolution_namespace'] = self.namespace
                reference.set_valueset_locks(locks, value_set_versions)
                for imported in reference.resolve_valueset_versions:
                    if imported.id in reference.viewable_valueset_version_ids:
                        found.setdefault(imported.id, imported)
            self.__dict__['imports'] = list(found.values())
        return self.__dict__['imports']

    def leads_back(self, version):
        """Whether evaluating an import of `version` here loops: it leads back to a version being evaluated, or to
        itself, directly or through others"""
        if version.id not in self._looping:
            self._looping[version.id] = self.visit(version, set(), {})
        return self._looping[version.id]

    def visit(self, version, open_ids, loop_free):
        """Depth first, `open_ids` the versions on the route here; `loop_free`, {(version id, the parameters reaching
        it): the versions it leads to} for those found to lead nowhere back, which another route loops through when
        one of those versions is on it"""
        if version.id in self.root.chain or version.id in open_ids:
            return True
        child = self.child(version)
        key = (version.id, child.signature)
        if key in loop_free:
            return bool(loop_free[key] & open_ids)
        self.evaluation.check_deadline()
        open_ids.add(version.id)
        reached = {version.id}
        for imported in child.imports():
            if child.visit(imported, open_ids, loop_free):
                return True
            reached |= loop_free[(imported.id, child.child(imported).signature)]
        open_ids.discard(version.id)
        loop_free[key] = frozenset(reached)
        return False

    def leads_to(self, version, target_id):
        """Whether evaluating `version` here reaches the version `target_id`, directly or through others"""
        return bool(self.reaches(version, target_id, set(), set()))

    def reaches(self, version, target_id, open_ids, not_reaching):
        """True when it reaches the target; False when all it leads to doesn't; None when that can't be told, a loop
        elsewhere cutting the walk short. Only what doesn't reach it is kept (`not_reaching`), whatever the route"""
        if version.id == target_id:
            return True
        if version.id in open_ids:
            return None
        child = self.child(version)
        key = (version.id, child.signature)
        if key in not_reaching:
            return False
        self.evaluation.check_deadline()
        open_ids.add(version.id)
        complete = True
        try:
            for imported in child.imports():
                found = child.reaches(imported, target_id, open_ids, not_reaching)
                if found:
                    return True
                complete = complete and found is not None
        finally:
            open_ids.discard(version.id)
        if complete:
            not_reaching.add(key)
            return False
        return None

    # --- reading or evaluating ---
    def expansion_of(self, version):
        """What an import of `version` that doesn't loop reads: its default expansion when that may be read as it is
        (or when this only checks for loops), else one evaluated here; None when it has no default expansion"""
        if version.id not in self.read:
            stored = self.default_expansion(version)
            built_with = self.evaluation.built.get(stored.id) if stored else None
            if stored is None or not self.evaluates:
                self.read[version.id] = stored
            elif built_with is not None and built_with == self.signature:  # a carried one, built for the request
                self.read[version.id] = stored
                self.reporting_ids.add(version.id)
            elif built_with is None and self.is_stable(version, stored):
                self.read[version.id] = stored
            else:
                self.read[version.id] = self.evaluate(version)
                self.reporting_ids.add(version.id)
        return self.read[version.id]

    def is_stable(self, version, stored):
        if stored.id not in self._stable:
            self._stable[stored.id] = not stored.recorded_explicit_collection_versions and \
                not stored.recorded_evaluated_collection_versions and self.uses_one_version_per_source(stored) and \
                not self.uses_own_url(version, stored) and self.versions_hold(stored) and \
                not self.resolves_now(stored)
        return self._stable[stored.id]

    @staticmethod
    def uses_one_version_per_source(expansion):
        versions = {}
        for version in expansion.recorded_source_versions:
            versions.setdefault(repository_key(version), set()).add(version.id)
        return all(len(ids) == 1 for ids in versions.values())

    def uses_own_url(self, version, stored):
        """Whether the version's references, or its default expansion's version parameters, name a URL the evaluation
        has content of its own for: what they reached by it may be another repository now"""
        from core.collections.models import Collection
        from core.sources.models import Source
        urls = []
        for system, valuesets in version.references.values_list('system', 'valueset'):
            urls += [(Source, system)] if system else []
            urls += [(Collection, valueset) for valueset in valuesets or [] if valueset]
        urls += [(klass_of(name), entry) for name, entries in version_parameters(stored.parameters).items()
                 for entry in entries]
        return any(self.evaluation.has_own(klass, split_canonical(url)[0]) for klass, url in urls)

    @staticmethod
    def resolves_to(rule, version):
        return rule.version is not None and rule.version.id == version.id

    def versions_hold(self, expansion):
        """(1): each source version it used, as the version parameters leave it"""
        rules = self.rules
        return rules is None or all(self.source_holds(rules, version) for version in expansion.recorded_source_versions)

    def source_holds(self, rules, version):
        """Whether the version parameters leave a source version an expansion used as it is, as one it may have chosen
        for a reference naming no version: force-system-version, else system-version, else check-system-version gives
        it, and check-system-version names it"""
        key = repository_key(version)
        check = rules.check.get(key)
        given = rules.force.get(key) or rules.system_version.get(key) or check
        return (not given or self.resolves_to(given, version)) and (
            not check or bool(check.spec and matches(check.spec, version.version)))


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

    def evaluate(self, version):
        """The imported version's references evaluated again, in an expansion that isn't kept (the module says how)"""
        from core.collections.models import Expansion
        stored = self.default_expansion(version)
        parameters = self.parameters_for(version)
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
        """What evaluating a reference's imports again found that this expansion's version parameters caused (a failed
        version check, a parameter naming no version that exists), marked with the value set it came through"""
        from core.sources.models import Source
        given = {entry for entries in self.parameters.values() for entry in entries}
        originals = self.root.originals
        found = []
        for valueset, version in reference.resolved_valuesets:
            if version.id not in self.reporting_ids:
                continue
            for entry in self.read[version.id].unresolved_repo_versions or []:
                if entry.get('type') not in PROPAGATED_TYPES:
                    continue
                if entry.get('type') == VERSION_CHECK_FAILED_TYPE:
                    # this expansion's own check, for the repository the entry's reference used
                    rule = self.rules.check.get(repository_of(
                        Source, entry.get('system') or '', entry.get('namespace'), self.evaluation)) if self.rules \
                        else None
                    if not rule or rule.spec != entry.get('check'):
                        continue
                    propagated = dict(entry)
                else:
                    parameter = entry.get('parameter')
                    parameter = originals.get(parameter, parameter)
                    if parameter not in given:
                        continue
                    propagated = {**entry, 'parameter': parameter}
                found.append({
                    **propagated, 'via': valueset,
                    'via_path': [[valueset, reference.resolution_namespace], *(entry.get('via_path') or [])],
                    'via_versions': [version.id, *(entry.get('via_versions') or [])]})
        return found
