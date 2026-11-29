"""
How an expansion evaluated under FHIR's rules (ExpansionEvaluation.fhir_rules) reads the value sets its references
import. Without those rules a value set reference reads the imported version's default expansion, as it always has.

- Version parameters reach imported value sets. An imported version is evaluated under the version parameters of the
  expansion importing it, each as it resolves in that expansion's namespace, ahead of the version parameters of the
  imported version's own default expansion (for a repository both name, the importer's count), and from that default
  expansion's locks: what the parameters don't change stays as it was. Its default expansion is read as it is only
  when nothing the importer brings would change it:
  (1) every repository version it used resolves the same: none at a URL the evaluation has content of its own for
      (ExpansionEvaluation.has_own: a canonical a request carries); none of a repository whose version
      force-system-version fixes to another; none check-system-version doesn't name; and none it chose itself (named
      without a version) that system-version, check-system-version or default-valueset-version gives another version.
      For the value sets it read in turn, however deep, an expansion doesn't record what they used, so their default
      expansions now stand in: one that used a repository a version parameter names counts as changed;
  (2) nothing it recorded as unresolved, however deep, is something the evaluation can now resolve: a URL it has
      content of its own for, or a repository a version parameter names;
  (3) it used one version of each source;
  (4) the default expansions it read form no loop.
  Otherwise the imported version's references are evaluated again, in an expansion that isn't kept
  (Expansion.build_at_request_time). Within an evaluation open at request time that expansion lasts as long as the
  evaluation; otherwise it's built in one opened for it, rolled back once its members are read (EvaluatedImport). What
  the importer's version parameters cause in it (a failed version check, a parameter naming no version that exists)
  is recorded on the importing expansion too, marked with the value set it came through (`via`).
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
        self.evaluated_ids = set()  # those of them evaluated here
        self._children, self._looping, self._stable = {}, {}, {}
        if root is None:  # shared by all it answers for
            self._defaults, self._loop_free, self._namespaces = {}, set(), {}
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
            entries = [*(self.in_namespace(name, entry, namespace) for entry in self.parameters[name]), *given[name]]
            if entries:
                own[name] = ','.join(entries)
            else:
                own.pop(name, None)
        return own

    def in_namespace(self, name, entry, namespace):
        """An entry as it names its repository in `namespace`: as given, or, where it would name another repository
        there (each owner's URL registry resolves canonicals its own way), by the OCL path of the one it names here"""
        if namespace == self.namespace:
            return entry
        klass = klass_of(name)
        url, spec = split_canonical(entry)
        found, _ = self.evaluation.resolve(klass, url, self.namespace)
        if not found.id or repository_of(klass, url, namespace, self.evaluation) == repository_key(found):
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
            self._looping[version.id] = self.visit(version, set())
        return self._looping[version.id]

    def visit(self, version, open_ids):
        if version.id in self.root.chain or version.id in open_ids:
            return True
        child = self.child(version)
        key = (version.id, child.signature)
        loop_free = self.root._loop_free  # pylint: disable=protected-access
        if key in loop_free:
            return False
        self.evaluation.check_deadline()
        open_ids.add(version.id)
        if any(child.visit(imported, open_ids) for imported in child.imports()):
            return True
        open_ids.discard(version.id)
        loop_free.add(key)  # nothing it leads to under these parameters loops, whatever route reaches it
        return False

    def leads_to(self, version, target_id):
        """Whether evaluating `version` here reaches the version `target_id`, directly or through others"""
        seen, pending = set(), [(self, version)]
        while pending:
            imports, current = pending.pop()
            if current.id == target_id:
                return True
            child = imports.child(current)
            if (current.id, child.signature) not in seen:
                seen.add((current.id, child.signature))
                pending.extend((child, imported) for imported in child.imports())
        return False

    # --- reading or evaluating ---
    def expansion_of(self, version):
        """What an import of `version` that doesn't loop reads: its default expansion when that may be read as it is
        (or when this only checks for loops), else one evaluated here; None when it has no default expansion"""
        if version.id not in self.read:
            stored = self.default_expansion(version)
            if stored is None or not self.evaluates or self.can_read(stored):
                self.read[version.id] = stored
            else:
                self.read[version.id] = self.evaluate(version)
                self.evaluated_ids.add(version.id)
        return self.read[version.id]

    def can_read(self, stored, nested=False):
        built_with = self.evaluation.built.get(stored.id)
        if built_with is not None:  # built at request time under this evaluation (a carried value set's)
            return built_with == self.signature
        return self.is_stable(stored, nested)

    def is_stable(self, expansion, nested=False):
        """Whether an expansion may be read as it is: (1) to (4) in the module's list. `nested`: one read by an
        imported version's default expansion"""
        key = (expansion.id, nested)
        if key not in self._stable:
            self._stable[key] = False  # while it's checked: one that leads back to it isn't read as it is
            self._stable[key] = self.uses_one_version_per_source(expansion) and \
                self.versions_hold(expansion, nested) and not self.resolves_now(expansion) and all(
                    self.can_read_default(version) for version in [
                        *expansion.recorded_explicit_collection_versions,
                        *expansion.recorded_evaluated_collection_versions])
        return self._stable[key]

    def can_read_default(self, version):
        stored = self.default_expansion(version)
        return stored is None or self.can_read(stored, nested=True)

    @staticmethod
    def uses_one_version_per_source(expansion):
        versions = {}
        for version in expansion.recorded_source_versions:
            versions.setdefault(repository_key(version), set()).add(version.id)
        return all(len(ids) == 1 for ids in versions.values())

    def is_replaced(self, version):
        """Whether the evaluation has content of its own at the canonical URL of a version, or of its HEAD"""
        klass = type(version)
        if version.canonical_url and self.evaluation.has_own(klass, version.canonical_url):
            return True
        head = None if version.is_head else version.head
        return bool(head and head.canonical_url and head.canonical_url != version.canonical_url and
                    self.evaluation.has_own(klass, head.canonical_url))

    @staticmethod
    def resolves_to(rule, version):
        return rule.version is not None and rule.version.id == version.id

    def versions_hold(self, expansion, nested=False):
        """(1): each version it used, as the version parameters and the evaluation's own content leave it"""
        rules = self.rules
        sources = [(version, False) for version in expansion.recorded_explicit_source_versions] + [
            (version, True) for version in expansion.recorded_evaluated_source_versions]
        value_sets = [(version, False) for version in expansion.recorded_explicit_collection_versions] + [
            (version, True) for version in expansion.recorded_evaluated_collection_versions]
        if any(self.is_replaced(version) for version, _ in [*sources, *value_sets]):
            return False
        if rules is None:
            return True
        if nested:  # what it used may not be what its importer read: any it used that a parameter names may change
            named = {*rules.force, *rules.system_version, *rules.check, *rules.value_set_versions}
            return not any(repository_key(version) in named for version, _ in [*sources, *value_sets])
        return all(self.source_holds(rules, version, chosen) for version, chosen in sources) and all(
            not chosen or self.value_set_holds(rules, version) for version, chosen in value_sets)

    def source_holds(self, rules, version, chosen):
        """Whether the version parameters leave a source version an expansion used as it is: `chosen`, one it chose
        for a reference naming no version"""
        key = repository_key(version)
        force, check = rules.force.get(key), rules.check.get(key)
        if (force and not self.resolves_to(force, version)) or (
                check and not (check.spec and matches(check.spec, version.version))):
            return False
        # system-version, else check-system-version, gives a version the expansion chose; force-system-version wins
        given = (rules.system_version.get(key) or check) if chosen and not force else None
        return not given or self.resolves_to(given, version)

    def value_set_holds(self, rules, version):
        given = rules.value_set_versions.get(repository_key(version))
        return not given or self.resolves_to(given, version)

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
            if version.id not in self.evaluated_ids:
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
                found.append({**propagated, 'via': valueset, 'via_namespace': reference.resolution_namespace})
        return found
