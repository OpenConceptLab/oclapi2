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
      them; none of a repository whose version force-system-version fixes to another; none check-system-version
      doesn't name; and none of a repository its references name without a version that system-version, else
      check-system-version, gives another version. Its references tell which it chose, not how it recorded them: an
      expansion built before OCL told the two apart recorded both as named;
  (2) nothing it recorded as unresolved is something the evaluation can now resolve: a URL it has content of its own
      for, or a repository a version parameter names;
  (3) it kept versions apart (core.collections.member_versions), or used one version of each source;
  (4) it read no other value set. An expansion records which value set versions it read, not what they held then, so
      nothing about what it took from them, however deep (the versions they used, their loops), can be checked: such
      an expansion is always evaluated again, from what those value sets hold now.
  (5) no code system supplement applies, where it's evaluated now, to a source version it used
      (ExpansionEvaluation.supplements_for: one the request names, one the version declares, or one applied by
      default): a filter on a property a supplement declares reads its values (core.sources.supplements), which its
      default expansion, built without them, didn't.
  Of an expansion OCL built before it recorded what it used, the references say: for (3) and (5), of a source it
  recorded no version of, the versions they resolve to; for (4), whether one names a value set it recorded nothing
  about.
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

from core.collections.constants import VERSION_CHECK_FAILED_TYPE, FORCE_SYSTEM_VERSION, DEFAULT_VALUESET_VERSION, PARAMETERS
from core.collections.evaluation import narrowing_of
from core.common.utils import split_canonical, version_matches

# what an import evaluated again records that the importer's version parameters can cause, and so recorded on the
# importer too
PROPAGATED_TYPES = ('reference.system', 'reference.valueset', VERSION_CHECK_FAILED_TYPE)


def version_parameters(parameters):
    """{name: [entry, ...]} of the version parameters an expansion's parameters give"""
    from core.collections.models import ExpansionParameters
    parameters = ExpansionParameters.normalize_keys(parameters or {})
    return {name: ExpansionParameters.entries_of(parameters.get(name)) for name in PARAMETERS}


def klass_of(name):
    from core.collections.models import Collection
    from core.sources.models import Source
    return Collection if name == DEFAULT_VALUESET_VERSION else Source


class EvaluatedImport:
    """
    An imported version's expansion as an evaluation in a rolled-back transaction built it, read before the rollback:
    what a value set reference reads in place of that expansion, and what reading it by version needs
    (core.collections.member_versions.ImportedValueSet): its parameters, how it was built, the versions it recorded,
    its members and their memberships
    """
    id = None

    def __init__(self, expansion):
        from core.collections.models import ConceptMembership, Expansion
        self.collection_version = expansion.collection_version
        self.parameters = dict(expansion.parameters or {})
        self.built_with = expansion.built_with
        self.versions_apart = Expansion.objects.filter(id=expansion.id).values_list(
            'versions_apart', flat=True).first()
        self.unresolved_repo_versions = list(expansion.unresolved_repo_versions or [])
        self.ids = {
            relation: list(getattr(expansion, relation).values_list('id', flat=True)) for relation in (
                'concepts', 'mappings', 'explicit_source_versions', 'evaluated_source_versions',
                'explicit_collection_versions', 'evaluated_collection_versions')}
        self.memberships = list(ConceptMembership.objects.filter(expansion_id=expansion.id).values(
            'concept_id', 'source_version_id'))

    @staticmethod
    def get_system_version_namespace(owner_url):
        from core.collections.models import Expansion
        return Expansion.get_system_version_namespace(owner_url)

    def apply_parameters(self, queryset, is_concept_queryset):
        """As Expansion.apply_parameters: its parameters and the imported version's own rule on retired concepts"""
        from core.collections.models import ExpansionParameters
        return ExpansionParameters.of_version(self.parameters, is_concept_queryset, self.collection_version).apply(
            queryset)

    @property
    def concepts(self):
        from core.concepts.models import Concept
        return Concept.objects.filter(id__in=self.ids['concepts'])

    @property
    def mappings(self):
        from core.mappings.models import Mapping
        return Mapping.objects.filter(id__in=self.ids['mappings'])

    @property
    def explicit_source_versions(self):
        from core.sources.models import Source
        return Source.objects.filter(id__in=self.ids['explicit_source_versions'])

    @property
    def evaluated_source_versions(self):
        from core.sources.models import Source
        return Source.objects.filter(id__in=self.ids['evaluated_source_versions'])

    @property
    def explicit_collection_versions(self):
        from core.collections.models import Collection
        return Collection.objects.filter(id__in=self.ids['explicit_collection_versions'])

    @property
    def evaluated_collection_versions(self):
        from core.collections.models import Collection
        return Collection.objects.filter(id__in=self.ids['evaluated_collection_versions'])


class ValueSetImports:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """
    The value sets one expansion's references import, as it reads them under FHIR's rules (the module says how).
    `collection_version` is the version being evaluated; `parameters`, the expansion's parameters (their version
    parameters resolving in its namespace). With `evaluates` False it only checks for loops, and reads each import's
    default expansion as it is. `root`: the one this answers for, as the imports of one of its imports.
    """

    def __init__(  # pylint: disable=too-many-arguments
            self, evaluation, collection_version, parameters, evaluates=True, root=None, chain=None):
        self.evaluation, self.collection_version, self.evaluates = evaluation, collection_version, evaluates
        self.parameters = version_parameters(parameters)
        self.root = root or self
        # the versions being evaluated, outermost first: an import leading back to one loops
        self.chain = tuple(chain) if chain else (*evaluation.import_chain, collection_version.id)
        # (version id, the codes the evaluation was narrowed to): what its importers read (its default expansion, or one
        # evaluated here), or None
        self.read = {}
        # those of them built under these parameters by this evaluation: what the parameters caused there counts here
        self.reporting_ids = set()
        self._children, self._inner, self._looping, self._imports = {}, {}, {}, None
        if root is None:  # shared by all it answers for
            self._defaults, self._namespaces, self._contexts = {}, {}, {}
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
        from core.collections.models import VersionRules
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
        key = self.evaluation.repository_of(klass, url, self.namespace)  # a version it names may not exist
        if key is None:
            return None
        if self.evaluation.repository_of(klass, url, namespace) == key:
            return entry
        found, _ = self.evaluation.resolve(klass, url, self.namespace)
        if not found.id:
            return entry
        rewritten = f'{found.versioned_object_url}|{spec}' if spec else found.versioned_object_url
        if self.evaluation.repository_of(klass, rewritten, namespace) != found.repository_key:
            return entry
        self.root.originals[rewritten] = self.root.originals.get(entry, entry)
        return rewritten

    def child(self, version):
        """The imports of an imported version, as evaluating it here reads them: under parameters_for it. One for each
        version and parameters, whatever route reaches it, so each reads its imports once"""
        if version.id not in self._children:
            parameters = self.parameters_for(version)
            contexts = self.root._contexts  # pylint: disable=protected-access
            key = (version.id, json.dumps(version_parameters(parameters), sort_keys=True))
            if key not in contexts:
                contexts[key] = ValueSetImports(self.evaluation, version, parameters, evaluates=False, root=self.root)
            self._children[version.id] = contexts[key]
        return self._children[version.id]

    def inner(self, version):
        """The imports of an imported version as its own evaluation here reads them, evaluating what can't be read as
        it is: for its references evaluated again at another version (core.collections.member_versions)"""
        if version.id not in self._inner:
            self._inner[version.id] = ValueSetImports(
                self.evaluation, version, self.parameters_for(version), root=self.root,
                chain=(*self.chain, version.id))
        return self._inner[version.id]

    # --- loops ---
    def imports(self):
        """The value set versions the references of the version this answers for import, as its evaluation resolves
        them: each reference's own creator able to view them"""
        if self._imports is None:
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
            self._imports = list(found.values())
        return self._imports

    def leads_back(self, version):
        """Whether evaluating an import of `version` here loops: it leads back to a version being evaluated, or to
        itself, directly or through others"""
        if version.id not in self._looping:
            self._looping[version.id] = self.visit(version, set(self.chain), {})  # its route leads back too
        return self._looping[version.id]

    def visit(self, version, open_ids, loop_free):
        """Depth first, `open_ids` the versions on the route here, from the versions being evaluated; `loop_free`,
        {(version id, the parameters reaching it): the versions it leads to} for those found to lead nowhere back, which
        another route loops through when one of those versions is on it"""
        if version.id in open_ids:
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
        return self.reaches(version, target_id, set(), {})[0]

    def reaches(self, version, target_id, open_ids, not_reaching):
        """
        Depth first: (whether it reaches the target, the versions on the route that cut its walk short). A version on
        the route again is a loop elsewhere, which evaluation refuses anyway. `not_reaching`: {(version id, the
        parameters reaching it): what cut it short}, reused only while all of those are on the route again
        """
        if version.id == target_id:
            return True, frozenset()
        if version.id in open_ids:
            return False, frozenset((version.id,))
        child = self.child(version)
        key = (version.id, child.signature)
        if key in not_reaching and not_reaching[key] <= open_ids:
            return False, not_reaching[key]
        self.evaluation.check_deadline()
        open_ids.add(version.id)
        cut_by = set()
        try:
            for imported in child.imports():
                found, cut = child.reaches(imported, target_id, open_ids, not_reaching)
                if found:
                    return True, frozenset()
                cut_by |= cut
        finally:
            open_ids.discard(version.id)
        cut_by.discard(version.id)
        not_reaching[key] = frozenset(cut_by)
        return False, not_reaching[key]

    # --- reading or evaluating ---
    def expansion_of(self, version):
        """What an import of `version` that doesn't loop reads: its default expansion when that may be read as it is
        (or when this only checks for loops), else one evaluated here; None when it has no default expansion"""
        key = (version.id, narrowing_of(self.evaluation))
        if key not in self.read:
            stored = self.default_expansion(version)
            built_with = self.evaluation.built.get(stored.id) if stored else None
            if stored is None or not self.evaluates:
                self.read[key] = stored
            elif built_with is not None and built_with == (self.signature, narrowing_of(self.evaluation)):
                # a carried one, built for the request under the same parameters and narrowing
                self.read[key] = stored
                self.reporting_ids.add(version.id)
            elif built_with is None and self.is_stable(version, stored):
                self.read[key] = stored
            else:
                self.read[key] = self.evaluate(version)
                self.reporting_ids.add(version.id)
        return self.read[key]

    def read_of(self, version):
        """What its importers read of `version` under the evaluation's narrowing, else as not narrowed (as a reference
        with a cascade reads it)"""
        return self.read.get((version.id, narrowing_of(self.evaluation)), self.read.get((version.id, None)))

    def is_stable(self, version, stored):
        """Whether a version's default expansion may be read as it is: (1) to (5) in the module's list"""
        return not self.read_value_sets(version, stored) and \
            (stored.versions_apart or self.uses_one_version_per_source(version, stored)) and \
            not self.uses_own_url(version, stored) and \
            self.versions_hold(version, stored) and not self.resolves_now(stored) and \
            not self.supplemented(version, stored)

    def supplemented(self, version, stored):
        """(5): whether a supplement applies, where the version is evaluated now, to a source version its default
        expansion used; nothing is read when none may (ExpansionEvaluation.asks_supplements)"""
        return self.evaluation.asks_supplements(version) and any(
            self.evaluation.supplements_for(base, version) for base in self.source_versions_used(version, stored))

    @staticmethod
    def read_value_sets(version, stored):
        """(4): whether its default expansion read another value set: one it recorded, or, when it recorded nothing
        about any, one its references name"""
        if stored.recorded_explicit_collection_versions or stored.recorded_evaluated_collection_versions:
            return True
        return not any(entry.get('type') == 'reference.valueset' for entry in stored.unresolved_repo_versions or []) \
            and any(url for valueset in version.references.filter(valueset__len__gt=0).values_list(
                'valueset', flat=True).order_by().distinct() for url in valueset)

    def source_versions_used(self, version, stored):
        """The source versions its default expansion used: those it recorded, and, of a source it recorded nothing
        about (neither a version nor that it couldn't be resolved), those its references resolve to"""
        from core.collections.member_versions import ImportedValueSet
        from core.sources.models import Source
        used = stored.recorded_source_versions
        known = {used_version.repository_key for used_version in used} | {
            self.evaluation.repository_of(Source, entry['url'], entry.get('namespace'))
            for entry in stored.unresolved_repo_versions or [] if entry.get('type') == 'reference.system'}
        named = version.references.filter(system__isnull=False).values('system', 'namespace').order_by().distinct()
        if named.count() <= len(known):
            return used
        return used + [resolved for resolved in ImportedValueSet(None, version, stored).resolve_references()
                       if resolved.repository_key not in known]

    def uses_one_version_per_source(self, version, stored):
        versions = {}
        for used in self.source_versions_used(version, stored):
            versions.setdefault(used.repository_key, set()).add(used.id)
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

    def keys_of(self, klass, url, namespace):
        """What a URL read in `namespace` names a repository by in the version parameters, as
        VersionRules.keys_of names a reference's code system: its repository, and its canonical URL if it is one"""
        from core.collections.models import VersionRules
        repository = self.evaluation.repository_of(klass, url, namespace) if url else None
        return repository, VersionRules.canonical_key(url, repository)

    def versions_hold(self, version, stored):
        """(1): for each of the version's references to a code system, the version the version parameters now give it,
        as an evaluation of them would (VersionRules.rule_for, by the reference's own keys), is one its default
        expansion used, and check-system-version names each it used of that code system"""
        from core.collections.models import CollectionReference, VersionRules
        rules = self.rules
        if rules is None or not (rules.force or rules.system_version or rules.check):
            return True
        namespace = self.namespace_of(version)
        # its own force-system-version, which may have taken a reference elsewhere, as its build applied it
        own = version_parameters(stored.parameters)
        own_rules = VersionRules(self.evaluation, namespace, own) if own[FORCE_SYSTEM_VERSION] else None
        used = list({used_version.id: used_version for used_version in stored.recorded_source_versions}.values())
        for system, reference_version, resource_version, reference_namespace in version.references.exclude(
                system=None).values_list('system', 'version', 'resource_version', 'namespace').distinct():
            reference = CollectionReference(
                system=system, version=reference_version, resource_version=resource_version,
                namespace=reference_namespace)
            reference.set_evaluation(self.evaluation)
            reference.__dict__['resolution_namespace'] = reference_namespace or namespace
            own_force = bool(own_rules and own_rules.force.find(*own_rules.keys_of(reference)))
            if rules.applies_to(reference) and not self.reference_holds(rules, reference, used, own_force):
                return False
        return True

    @staticmethod
    def reference_holds(rules, reference, used, own_force=False):
        """Whether a version parameter that applies to a reference leaves it as it was: the one source version `used`
        of its code system is the version the rules give it, and one check-system-version names. When it used none
        or several (versions kept apart), or its expansion's own force-system-version applies to it and may have taken
        it elsewhere (`own_force`), which it used can't be told, so it doesn't hold"""
        rule = rules.rule_for(reference)
        check = rules.check.find(*rules.keys_of(reference))
        if not rule and not check:
            return True
        if own_force:
            return False
        repository = reference.system_repository
        in_its_system = [used_version for used_version in used if used_version.repository_key == repository]
        if len(in_its_system) != 1:
            return False
        used_version = in_its_system[0]
        if rule and (rule.version is None or rule.version.id != used_version.id):
            return False
        return not check or bool(check.spec and version_matches(check.spec, used_version.version))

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
            if any(named) and any(given.find(*self.keys_of(klass, url, entry.get('namespace'))) for given in named):
                return True
        return False

    def evaluate(self, version):
        """The imported version's references evaluated again, in an expansion that isn't kept (the module says how)"""
        from core.collections.models import Expansion
        stored = self.default_expansion(version)
        parameters = self.parameters_for(version)
        if self.evaluation.is_request_time:
            # what it holds, narrowed to the codes its evaluation is (ExpansionEvaluation.narrowed_to)
            key = (version.id, json.dumps(parameters, sort_keys=True, default=str), narrowing_of(self.evaluation))
            if key not in self.evaluation.imports:  # not again for another expansion of this evaluation
                with self.evaluation.importing((*self.chain, version.id)):
                    self.evaluation.imports[key] = Expansion.build_at_request_time(
                        version, self.evaluation, parameters, locks_of=stored)
            return self.evaluation.imports[key]
        # nothing it evaluates is kept, and it's evaluated as the stored build is, for its references' creators
        with self.evaluation.at_request_time(for_caller=False), self.evaluation.importing((*self.chain, version.id)):
            return EvaluatedImport(
                Expansion.build_at_request_time(version, self.evaluation, parameters, locks_of=stored))

    def is_own_rule(self, entry, parameter):
        """Whether `parameter` is this expansion's rule for the repository an entry names, not only its text"""
        from core.collections.models import Collection
        from core.sources.models import Source
        rules = self.rules
        if rules is None:
            return False
        is_value_set = entry.get('type') == 'reference.valueset'
        keys = self.keys_of(Collection if is_value_set else Source, entry.get('url'), entry.get('namespace'))
        named = [rules.value_set_versions] if is_value_set else [rules.force, rules.system_version, rules.check]
        rules_found = [rules_of.find(*keys) for rules_of in named]
        return any(rule and rule.entry == parameter for rule in rules_found)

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
            for entry in self.read_of(version).unresolved_repo_versions or []:
                if entry.get('type') not in PROPAGATED_TYPES:
                    continue
                if entry.get('type') == VERSION_CHECK_FAILED_TYPE:
                    # this expansion's own check, for the repository the entry's reference used
                    rule = self.rules.check.find(*self.keys_of(Source, entry.get('system'), entry.get('namespace'))) \
                        if self.rules else None
                    if not rule or rule.spec != entry.get('check'):
                        continue
                    propagated = entry
                else:
                    parameter = entry.get('parameter')
                    parameter = originals.get(parameter, parameter)
                    if parameter not in given or not self.is_own_rule(entry, parameter):
                        continue
                    propagated = {**entry, 'parameter': parameter}
                found.append({
                    **propagated, 'via': valueset,
                    'via_path': [[valueset, reference.resolution_namespace], *(entry.get('via_path') or [])],
                    'via_versions': [version.id, *(entry.get('via_versions') or [])]})
        return found
