"""
Tests for the version rules an expansion evaluation follows under FHIR's rules (VersionRules, core.collections.models,
ReferenceResolution.version_rules): wildcards in references and system-version, a source's declared version algorithm,
force- and check-system-version, and default-valueset-version. Each is checked with the rules on, and with them off,
where an expansion evaluates as it always has. The code system is the HL7 Terminology Ecosystem IG's version case:
1.0.0 has code1 and code2, 1.2.0 adds code3.
"""
import importlib
from functools import partial

from django.apps import apps as django_apps
from django.db.migrations import RunSQL
from mock import patch

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE, VERSION_CHECK_FAILED_TYPE, VERSION_EXPANSION_LOCK
from core.collections.evaluation import ExpansionEvaluation
from core.collections.health import ExpansionHealth
from core.collections.models import CollectionReference, ExpansionParameters, Expansion, Rules, VersionRule, \
    VersionRules
from core.collections.serializers import ExpansionParametersValidationMixin
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory, parameters_from_head
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW, HEAD
from core.common.models import ReferenceResolution
from core.common.tests import OCLTestCase
from core.common.utils import is_canonical_uri
from core.concepts.tests.factories import ConceptFactory
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.url_registry.factories import OrganizationURLRegistryFactory
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory

CODE_SYSTEM = 'http://example.org/CodeSystem/version'
VALUE_SET = 'http://example.org/ValueSet/version'
OTHER_SYSTEM = 'http://example.org/fhir/CodeSystem/other'
ON = ExpansionEvaluation(fhir_rules=True)
OFF = ExpansionEvaluation(fhir_rules=False)


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


def from_head(version):
    """The version's expansion made as version create makes one sent with parameters_from HEAD"""
    version.seed_references()
    expansion = version.cascade_children_to_expansion(expansion_data=parameters_from_head(version), index=False)
    return Expansion.objects.get(id=expansion.id)  # as its build, which loads its own copy, saved it


class VersionRulesTestMixin:
    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)
        Toggle.objects.filter(name=EXPANSION_FHIR_RULES_TOGGLE).delete()
        self.source = OrganizationSourceFactory(canonical_url=CODE_SYSTEM)
        self.concepts = {
            code: ConceptFactory(parent=self.source, mnemonic=code) for code in ('code1', 'code2', 'code3')}
        self.v100 = self.release('1.0.0', 'code1', 'code2')
        self.v120 = self.release('1.2.0', 'code1', 'code2', 'code3')
        self.collection = OrganizationCollectionFactory(organization=self.source.organization)
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')

    def release(self, version, *codes, released=True, **kwargs):
        release = OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.source.organization, version=version, released=released,
            canonical_url=CODE_SYSTEM, **kwargs)
        for code in codes:
            self.concepts[code].get_latest_version().sources.add(release)
        return release

    def reference(self, include=True, **kwargs):
        reference = CollectionReference(
            collection=self.collection, expression=kwargs.get('system') or CODE_SYSTEM, include=include, **kwargs)
        reference.save()
        return reference

    def expand(self, evaluation=None, **parameters):
        """The codes an expansion with these parameters holds, rebuilt under the evaluation"""
        self.expansion.parameters = {**self.expansion.parameters, **parameters}
        self.expansion.save()
        self.expansion.add_references(
            self.collection.references.all(), index=False, is_adding_all=True, force_reevaluate=True,
            evaluation=evaluation)
        return set(self.expansion.concepts.values_list('mnemonic', flat=True))

    def unresolved(self, entry_type=None):
        return [entry for entry in self.expansion.unresolved_repo_versions or []
                if entry_type is None or entry.get('type') == entry_type]

    def evaluated(self):
        return set(self.expansion.evaluated_source_versions.values_list('version', flat=True))

    def explicit(self):
        return set(self.expansion.explicit_source_versions.values_list('version', flat=True))


class WildcardTest(VersionRulesTestMixin, OCLTestCase):
    def test_a_wildcard_reference_picks_the_newest_release_it_matches(self):
        self.reference(system=CODE_SYSTEM, version='1.x.x')
        self.assertEqual(self.expand(ON), {'code1', 'code2', 'code3'})
        self.assertEqual(self.explicit(), {'1.2.0'})

        self.collection.references.update(version='1.0.x')
        self.assertEqual(self.expand(ON), {'code1', 'code2'})
        self.assertEqual(self.explicit(), {'1.0.0'})

    def test_without_the_rules_a_wildcard_names_nothing(self):
        self.reference(system=CODE_SYSTEM, version='1.x.x')
        for evaluation in (OFF, None):
            with self.subTest(evaluation=evaluation):
                self.assertEqual(self.expand(evaluation), set())
                self.assertEqual(
                    self.unresolved(), [{'url': CODE_SYSTEM, 'namespace': None, 'version': '1.x.x',
                                         'type': 'reference.system'}])

    def test_health_reads_a_wildcard_by_its_build_not_the_switch_now(self):
        """Built under the rules, it holds the release its wildcard picked, whichever way the switch is turned when
        health is computed. Built without them it named nothing, though another reference names a release it matches"""
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        wildcard = self.reference(system=CODE_SYSTEM, version='1.0.x')
        self.expand(ON)
        for switch in (False, True):
            with self.subTest(switch=switch):
                set_toggle(EXPANSION_FHIR_RULES_TOGGLE, switch)
                health = ExpansionHealth(Expansion.objects.get(id=self.expansion.id))
                self.assertEqual(health.resolved_versions[wildcard.id], [self.v100])
                self.assertEqual(health.compute()['state'], 'healthy')

        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.expand(OFF)
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        health = ExpansionHealth(Expansion.objects.get(id=self.expansion.id))
        self.assertEqual(health.resolved_versions[wildcard.id], [])

    def test_a_wildcard_built_without_the_rules_takes_nothing_from_a_parameter_read_now(self):
        """Its force-system-version was stored, not applied: with the switch on now, the release another reference
        used doesn't become the wildcard's"""
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        wildcard = self.reference(system=CODE_SYSTEM, version='1.x')
        self.reference(system=CODE_SYSTEM)  # the latest release, 1.2.0
        self.expand(OFF, **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        health = ExpansionHealth(Expansion.objects.get(id=self.expansion.id))
        self.assertEqual(health.resolved_versions[wildcard.id], [])

    def test_a_version_named_like_a_wildcard_is_found_by_its_name(self):
        """Before the wildcard's newest, released or not"""
        self.release('1.x', 'code1', released=False)
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.assertEqual(self.expand(ON), {'code1'})
        self.assertEqual(self.explicit(), {'1.x'})

    def test_a_partial_version_is_not_a_wildcard(self):
        """The IG's version-w-bad case: version 1 names neither 1.0.0 nor 1.2.0"""
        self.reference(system=CODE_SYSTEM, version='1')
        self.assertEqual(self.expand(ON), set())
        self.assertEqual(self.unresolved()[0]['version'], '1')

    def test_a_wildcard_in_the_canonical_url(self):
        self.reference(system=f'{CODE_SYSTEM}|1.0.x')
        self.assertEqual(self.expand(ON), {'code1', 'code2'})
        self.assertEqual(self.expand(OFF), set())

    def test_a_wildcard_names_releases_only(self):
        self.release('1.5.0', 'code1', released=False)
        self.release('1.6.0', 'code1', retired=True)
        self.release('1.7.0', 'code1', is_active=False)
        Source.objects.filter(id=self.source.id).update(released=True)  # HEAD flagged released
        self.reference(system=CODE_SYSTEM, version='*')

        self.assertEqual(self.expand(ON), {'code1', 'code2', 'code3'})
        self.assertEqual(self.explicit(), {'1.2.0'})

    def test_system_version_with_a_wildcard(self):
        self.reference(system=CODE_SYSTEM)

        self.assertEqual(self.expand(ON, **{'system-version': f'{CODE_SYSTEM}|1.0.x'}), {'code1', 'code2'})
        self.assertEqual(self.evaluated(), {'1.0.0'})
        self.assertEqual(self.unresolved(), [])

        # without the rules the entry is unresolved and the reference takes the latest release, as before
        self.assertEqual(self.expand(OFF), {'code1', 'code2', 'code3'})
        self.assertEqual(
            self.unresolved(), [{'url': f'{CODE_SYSTEM}|1.0.x', 'type': 'expansion.parameters.system-version'}])


class VersionAlgorithmTest(VersionRulesTestMixin, OCLTestCase):
    """A 1.1.0 fix released after 1.2.0: the most recently created, unless the source declares a version algorithm"""

    def setUp(self):
        super().setUp()
        self.v110 = self.release('1.1.0', 'code1')
        self.reference(system=CODE_SYSTEM)

    def test_by_creation_unless_the_source_declares_an_algorithm(self):
        self.assertEqual(self.expand(ON), {'code1'})
        self.assertEqual(self.evaluated(), {'1.1.0'})

        Source.objects.filter(id=self.source.id).update(version_algorithm='semver')
        self.assertEqual(self.expand(ON), {'code1', 'code2', 'code3'})
        self.assertEqual(self.evaluated(), {'1.2.0'})

    def test_without_the_rules_the_algorithm_is_not_read(self):
        Source.objects.filter(id=self.source.id).update(version_algorithm='semver')
        for evaluation in (OFF, None):
            with self.subTest(evaluation=evaluation):
                self.assertEqual(self.expand(evaluation), {'code1'})

    def test_a_wildcard_by_the_algorithm(self):
        Source.objects.filter(id=self.source.id).update(version_algorithm='semver')
        self.collection.references.update(version='1.x')
        self.assertEqual(self.expand(ON), {'code1', 'code2', 'code3'})
        Source.objects.filter(id=self.source.id).update(version_algorithm=None)
        self.assertEqual(self.expand(ON), {'code1'})

    def test_newest_released_version(self):
        self.source.version_algorithm = 'semver'
        self.assertEqual(self.source.get_newest_released_version(), self.v120)
        self.assertEqual(self.source.get_newest_released_version('1.0.x'), self.v100)
        self.assertIsNone(self.source.get_newest_released_version('2.x'))
        self.source.version_algorithm = None
        self.assertEqual(self.source.get_newest_released_version(), self.v110)
        self.assertEqual(self.source.get_newest_released_version('1.x'), self.v110)

    def test_a_version_takes_the_algorithm_of_its_head(self):
        self.source.version_algorithm = 'semver'
        self.source.save()
        self.assertEqual(self.v100.declared_version_algorithm, 'semver')
        version = Source(mnemonic='v2', version='2.0.0')
        version.update_version_data(self.source)
        self.assertEqual(version.version_algorithm, 'semver')

    @staticmethod
    def toggle_reads(build):
        """How often a build reads OCL's toggle for FHIR's rules"""
        with patch.object(Toggle, 'get', wraps=Toggle.get) as toggle_get:
            build()
        return [call.args[0] for call in toggle_get.call_args_list].count(EXPANSION_FHIR_RULES_TOGGLE)

    def test_a_build_reads_the_toggle_once(self):
        """To record which rules it was built under (MemberVersions), or where it meets a declared
        algorithm"""
        self.reference(system=CODE_SYSTEM, version='1.1.0')
        self.assertEqual(self.toggle_reads(self.expand), 1)

        Source.objects.filter(id=self.source.id).update(version_algorithm='semver')
        self.assertEqual(self.toggle_reads(self.expand), 1)
        self.assertEqual(self.expand(), {'code1'})  # the toggle is off: by creation

    def test_with_version_parameters_too(self):
        self.reference(system=CODE_SYSTEM, code='code1')
        for parameters in (
                {'system-version': f'{CODE_SYSTEM}|1.0.0'},  # resolves: the rules apply it alike
                {'system-version': f'{CODE_SYSTEM}|1.0.0,{self.source.uri}1.0.0/'},  # one release, two names
                {'system-version': f'{CODE_SYSTEM}|1.0.x'},
                {'force-system-version': f'{CODE_SYSTEM}|1.0.0', 'check-system-version': f'{CODE_SYSTEM}|1.0.0'}):
            with self.subTest(parameters=parameters):
                self.expansion.parameters = {}
                self.assertEqual(self.toggle_reads(partial(self.expand, **parameters)), 1)

    def test_the_toggle_turns_the_rules_on_for_an_expansion_given_no_evaluation(self):
        Source.objects.filter(id=self.source.id).update(version_algorithm='semver')
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertEqual(self.expand(), {'code1', 'code2', 'code3'})


class VersionAlgorithmMigrationTest(OCLTestCase):
    def test_it_bounds_its_lock_wait_first_both_ways(self):
        """Reversed, its operations run last first"""
        migration = importlib.import_module('core.sources.migrations.0052_source_version_algorithm').Migration
        operations = migration.operations
        timeout = "SET LOCAL lock_timeout = '300ms'"
        self.assertEqual((operations[0].sql, operations[0].reverse_sql), (timeout, RunSQL.noop))
        self.assertEqual((operations[-1].sql, operations[-1].reverse_sql), (RunSQL.noop, timeout))


class ForceAndCheckTest(VersionRulesTestMixin, OCLTestCase):
    FORCE = {'force-system-version': f'{CODE_SYSTEM}|1.0.x'}
    CHECK = {'check-system-version': f'{CODE_SYSTEM}|1.0.x'}

    def test_force_overrides_the_version_a_reference_names(self):
        """Even one that doesn't exist: the IG's vs-expand-v-wb-force, an include of version 1 forced to 1.0.x"""
        reference = self.reference(system=CODE_SYSTEM)
        for version in ('1.2.0', '1'):
            with self.subTest(version=version):
                CollectionReference.objects.filter(id=reference.id).update(version=version)
                self.assertEqual(self.expand(ON, **self.FORCE), {'code1', 'code2'})
                self.assertEqual((self.evaluated(), self.explicit()), ({'1.0.0'}, set()))
                self.assertEqual(self.unresolved(), [])

    def test_force_overrides_system_version(self):
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(
            self.expand(ON, **self.FORCE, **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2'})

    def test_force_naming_no_version_leaves_the_reference_unresolved(self):
        self.reference(system=CODE_SYSTEM, version='1.2.0')
        self.assertEqual(self.expand(ON, **{'force-system-version': f'{CODE_SYSTEM}|9.x'}), set())
        self.assertEqual(self.unresolved(), [{
            'url': CODE_SYSTEM, 'namespace': None, 'version': '1.2.0', 'type': 'reference.system',
            'parameter': f'{CODE_SYSTEM}|9.x'}])

    def test_force_applies_by_repository_whatever_url_the_reference_uses(self):
        self.reference(system=self.source.uri, version='1.2.0')
        self.assertEqual(self.expand(ON, **self.FORCE), {'code1', 'code2'})

    def test_force_reaches_exclusions(self):
        self.reference(system=CODE_SYSTEM, version='1.2.0')
        self.reference(include=False, system=CODE_SYSTEM, version='1.2.0', code='code3')
        self.reference(include=False, system=CODE_SYSTEM, version='1.2.0', code='code2')
        self.assertEqual(self.expand(ON, **self.FORCE), {'code1'})

    def test_check_supplies_the_version_when_nothing_else_names_one(self):
        """The IG's vs-expand-v-n-check: no version, a check for 1.0.x: 1.0.0"""
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(ON, **self.CHECK), {'code1', 'code2'})
        self.assertEqual(self.evaluated(), {'1.0.0'})
        self.assertEqual(self.unresolved(), [])

    def test_a_version_the_check_does_not_name_is_a_failed_check(self):
        """The IG's vs-expand-v2-check: an include of 1.2.0 with a check for 1.0.x. The entry names the version used
        by its id too, as another repository may hold a version with the same URL and label; its readers are given
        the entry without it"""
        reference = self.reference(system=CODE_SYSTEM, version='1.2.0')
        self.assertEqual(self.expand(ON, **self.CHECK), {'code1', 'code2', 'code3'})
        entry = {'url': reference.expression, 'namespace': None, 'system': CODE_SYSTEM, 'version': '1.2.0',
                 'check': '1.0.x', 'type': VERSION_CHECK_FAILED_TYPE}
        self.assertEqual(self.unresolved(), [{**entry, 'version_id': self.v120.id}])
        self.assertEqual(self.expansion.get_unresolved_repo_versions_for(None), [entry])

        self.collection.references.update(version='1.0.0')
        self.expand(ON)
        self.assertEqual(self.unresolved(), [])  # re-evaluated: it passes now

    def test_system_version_comes_before_the_check(self):
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(
            self.expand(ON, **self.CHECK, **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})
        self.assertEqual([entry['version'] for entry in self.unresolved(VERSION_CHECK_FAILED_TYPE)], ['1.2.0'])

    def test_a_system_version_naming_no_version_leaves_the_reference_unresolved(self):
        """Under the rules system-version decides before the check and the default, and never falls back"""
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(ON, **self.CHECK, **{'system-version': f'{CODE_SYSTEM}|9.x'}), set())
        self.assertEqual(self.unresolved(), [{'url': CODE_SYSTEM, 'namespace': None, 'version': None,
                                              'type': 'reference.system', 'parameter': f'{CODE_SYSTEM}|9.x'}])
        # without the rules the entry is unresolved and the reference falls back to its default, as before
        self.assertEqual(self.expand(OFF), {'code1', 'code2', 'code3'})
        self.assertEqual(
            self.unresolved(), [{'url': f'{CODE_SYSTEM}|9.x', 'type': 'expansion.parameters.system-version'}])

    def test_on_a_lock_built_expansion_a_deleted_locked_version_falls_back_as_without_the_rules(self):
        """Its system-version is the lock: an entry that no longer resolves (its version deleted) leaves the reference
        to its default, as without the rules, so a rebuild keeps members"""
        self.reference(system=CODE_SYSTEM)
        self.expansion.built_with = VERSION_EXPANSION_LOCK
        self.expansion.save()
        lock = {'system-version': f'{CODE_SYSTEM}|1.0.0'}
        self.assertEqual(self.expand(ON, **lock), {'code1', 'code2'})
        with patch('core.common.models.delete_s3_objects'):
            self.v100.delete()
        for evaluation in (ON, OFF):
            with self.subTest(fhir_rules=evaluation.fhir_rules):
                self.assertEqual(self.expand(evaluation), {'code1', 'code2', 'code3'})
                self.assertEqual(self.unresolved(), [
                    {'url': f'{CODE_SYSTEM}|1.0.0', 'type': 'expansion.parameters.system-version'}])
        # with another parameter the rules engage: the deleted lock still falls back
        self.assertEqual(self.expand(ON, **{'check-system-version': f'{CODE_SYSTEM}|1.x'}), {'code1', 'code2', 'code3'})
        self.assertEqual(self.unresolved(), [
            {'url': f'{CODE_SYSTEM}|1.0.0', 'type': 'expansion.parameters.system-version'}])

    def test_on_a_lock_built_expansion_a_deleted_lock_falls_back_before_the_check(self):
        """The deleted lock still comes before check-system-version: the reference takes its default, which the check
        then checks, as it would any version used"""
        self.reference(system=CODE_SYSTEM)
        self.expansion.built_with = VERSION_EXPANSION_LOCK
        self.expansion.save()
        parameters = {'system-version': f'{CODE_SYSTEM}|1.0.0', 'check-system-version': f'{CODE_SYSTEM}|1.0.x'}
        self.assertEqual(self.expand(ON, **parameters), {'code1', 'code2'})
        with patch('core.common.models.delete_s3_objects'):
            self.v100.delete()
        self.assertEqual(self.expand(ON), {'code1', 'code2', 'code3'})
        self.assertEqual([entry['version'] for entry in self.unresolved(VERSION_CHECK_FAILED_TYPE)], ['1.2.0'])

    def test_two_system_version_entries_for_one_code_system_the_first_counts(self):
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(
            self.expand(ON, **{'system-version': f'{CODE_SYSTEM}|1.0.0,{self.source.uri}|1.2.0'}), {'code1', 'code2'})
        self.assertEqual(self.evaluated(), {'1.0.0'})

    def test_parameters_tell_apart_code_systems_whatever_their_paths_look_like(self):
        """An owner named like a resource type: /orgs/sources/sources/a/ and /orgs/sources/sources/b/ are two"""
        owner = OrganizationFactory(mnemonic='sources')
        sources = {name: OrganizationSourceFactory(mnemonic=name, organization=owner) for name in ('a', 'b')}
        for source in sources.values():
            ConceptFactory(parent=source, mnemonic=f'{source.mnemonic}1')
            self.reference(system=source.uri, version='HEAD')
        self.assertEqual(self.expand(OFF), {'a1', 'b1'})
        self.assertEqual(self.expand(ON, **{'force-system-version': f"{sources['a'].uri}|HEAD"}), {'a1', 'b1'})

    def test_system_version_entries_for_code_systems_whose_paths_look_alike(self):
        owner = OrganizationFactory(mnemonic='sources')
        sources = {name: OrganizationSourceFactory(mnemonic=name, organization=owner) for name in ('a', 'b')}
        for source in sources.values():
            ConceptFactory(parent=source, mnemonic=f'{source.mnemonic}1')
        self.reference(system=sources['a'].uri)
        entries = f"{sources['a'].uri}|HEAD,{sources['b'].uri}|HEAD"
        self.assertEqual(self.expand(ON, **{'system-version': entries}), {'a1'})

        OrganizationSourceFactory(mnemonic='a', organization=owner, version='1.0.0', released=True)  # holds no a1
        entries = f"{sources['a'].uri}|HEAD,{sources['a'].uri}|1.0.0"
        self.assertEqual(self.expand(ON, **{'system-version': entries}), {'a1'})  # the first entry counts

    def test_a_system_version_that_force_overrides_is_not_unresolved(self):
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(ON, **self.FORCE, **{'system-version': f'{CODE_SYSTEM}|9.x'}), {'code1', 'code2'})
        self.assertEqual(self.unresolved(), [])

    def test_references_to_one_code_system_resolve_it_once(self):
        def resolutions(codes):
            self.collection.references.all().delete()
            for code in codes:
                self.reference(system=CODE_SYSTEM, code=code)
            evaluation = ExpansionEvaluation(fhir_rules=True)
            with patch.object(ExpansionEvaluation, 'resolve', wraps=evaluation.resolve) as resolve:
                self.assertEqual(self.expand(evaluation, **self.FORCE, **self.CHECK), {'code1', 'code2'} & set(codes))
            return resolve.call_count

        self.assertEqual(resolutions(['code1']), resolutions(['code1', 'code2', 'code3', 'code1']))

    def test_a_failed_check_survives_a_build_that_reuses_saved_results(self):
        reference = self.reference(system=CODE_SYSTEM, version='1.2.0')
        self.expand(ON, **self.CHECK)
        self.assertEqual(len(self.unresolved(VERSION_CHECK_FAILED_TYPE)), 1)

        # as the build after a reference is removed: the others' saved results, not evaluated again
        self.expansion.add_references([reference], index=False, is_adding_all=True, attempt_reevaluate=False,
                                      evaluation=ON)
        self.assertEqual(len(self.unresolved(VERSION_CHECK_FAILED_TYPE)), 1)

    def test_a_check_reads_its_version_as_the_resolver_does(self):
        self.release('1.3.0+build', 'code1')
        self.reference(system=CODE_SYSTEM, version='1.3.0%2Bbuild')  # the resolver decodes a version: + is a space
        self.assertEqual(self.expand(ON, **{'check-system-version': f'{CODE_SYSTEM}|1.3.0%2Bbuild'}), {'code1'})
        self.assertEqual(self.unresolved(), [])

    def test_parameters_naming_the_code_system_by_its_ocl_path(self):
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.assertEqual(self.expand(ON, **{'check-system-version': f'{self.source.uri}|1.x'}), {'code1', 'code2'})
        self.assertEqual(self.unresolved(), [])

        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(ON, **{'system-version': f'{self.source.uri}|9.x'}), {'code1', 'code2'})
        self.assertEqual(self.unresolved('reference.system')[0]['parameter'], f'{self.source.uri}|9.x')

    def test_a_reference_to_a_concept_version_keeps_its_own_resolution(self):
        set_toggle('RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE', True)
        code3 = self.concepts['code3'].get_latest_version()
        self.reference(system=self.source.uri, code='code3', resource_version=code3.version)
        self.assertEqual(self.expand(OFF), {'code3'})
        self.assertEqual(self.expand(ON, **self.FORCE, **self.CHECK), {'code3'})
        self.assertEqual(self.unresolved(), [])

    def test_health_reads_force_system_version_by_its_build_not_the_switch_now(self):
        """Built under the rules, its force-system-version took the 1.0.0 reference to 1.2.0: with the switch off too"""
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        reference = self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.assertEqual(
            self.expand(ON, **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        health = ExpansionHealth(Expansion.objects.get(id=self.expansion.id))
        self.assertEqual(health.resolved_versions[reference.id], [self.v120])
        self.assertEqual(health.compute()['state'], 'healthy')

    def test_the_sources_distribution_reads_force_system_version_by_its_build_not_the_switch_now(self):
        """Not health alone: what reads get_source_versions_given, as the collection's sources distribution does, goes
        by the build's rules too. One whose build recorded nothing goes by the switch, as before"""
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.expand(ON, **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)

        def distribution():
            collection = type(self.collection).objects.get(id=self.collection.id)
            return [(summary['version'], summary['distribution']['references'])
                    for summary in collection.referenced_sources_distribution]

        self.assertEqual(distribution(), [('1.2.0', 1)])
        Expansion.objects.filter(id=self.expansion.id).update(versions_apart=None)  # as a removal with the switch off
        self.assertEqual(distribution(), [('1.2.0', 1)])  # the build's record alone says
        Expansion.objects.filter(id=self.expansion.id).update(built_under_fhir_rules=None)
        self.assertEqual(distribution(), [('1.0.0', 1)])

    def test_health_reads_force_system_version_by_its_build_after_a_removal_with_the_switch_off(self):
        """A removal with the switch off clears versions_apart (MemberVersions), but leaves the members the build made
        under the rules: health still reads force-system-version as that build applied it"""
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        reference = self.reference(system=CODE_SYSTEM, version='1.0.0')
        other = OrganizationSourceFactory(organization=self.source.organization, canonical_url=OTHER_SYSTEM)
        ConceptFactory(parent=other, mnemonic='other1').get_latest_version().sources.add(OrganizationSourceFactory(
            mnemonic=other.mnemonic, organization=other.organization, version='1', released=True,
            canonical_url=OTHER_SYSTEM))
        removed = self.reference(system=OTHER_SYSTEM)  # nothing the forced reference selected
        self.assertEqual(self.expand(ON, **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'}),
                         {'code1', 'code2', 'code3', 'other1'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        self.expansion.delete_references([removed])
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'code1', 'code2', 'code3'})
        self.assertIsNone(expansion.versions_apart)
        self.assertTrue(expansion.built_under_fhir_rules)  # its last whole build's
        health = ExpansionHealth(expansion)
        self.assertEqual(health.resolved_versions[reference.id], [self.v120])
        self.assertEqual(health.compute()['state'], 'healthy')
        # one built before that was recorded: versions_apart says, as it did
        Expansion.objects.filter(id=expansion.id).update(built_under_fhir_rules=None, versions_apart=False)
        health = ExpansionHealth(Expansion.objects.get(id=expansion.id))
        self.assertEqual(health.resolved_versions[reference.id], [self.v120])

    def test_an_add_under_other_rules_than_the_build_is_read_as_the_switch_says(self):
        """Built under the rules, then given a reference with the switch off: its members are now of both, so health
        reads it as the switch says, as before the build's rules were recorded"""
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.expand(ON, **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        added = self.reference(system=CODE_SYSTEM, version='1.0.0', code='code1')
        self.expansion.add_references([added], index=False)
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertIsNone(expansion.built_under_fhir_rules)
        self.assertEqual(ExpansionHealth(expansion).resolved_versions[added.id], [self.v100])

    def test_an_add_that_brings_no_reference_in_leaves_the_build_rules(self):
        """As when every reference given was refused: its members are still the build's"""
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.expand(ON, **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        Expansion.objects.get(id=self.expansion.id).add_references([], index=False)
        self.assertTrue(Expansion.objects.get(id=self.expansion.id).built_under_fhir_rules)

    def test_an_add_whose_parameters_follow_other_rules_than_the_build_is_read_as_the_switch_says(self):
        """Built without the rules, its force-system-version stored; with the switch on, an add applies it, though its
        memberships follow OCL's own (MemberVersions.decide): its members are now of both, read as the switch says"""
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.expand(OFF, **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        added = self.reference(system=CODE_SYSTEM, version='1.0.0', code='code3')  # only 1.2.0 holds code3
        self.expansion.add_references([added], index=False)
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertIn('code3', set(expansion.concepts.values_list('mnemonic', flat=True)))
        self.assertIsNone(expansion.built_under_fhir_rules)
        self.assertEqual(ExpansionHealth(expansion).resolved_versions[added.id], [self.v120])

    def test_health_reads_a_build_without_the_rules_so_whatever_the_switch_says_now(self):
        """Its force-system-version was stored, not applied: with the switch on now, it doesn't take the 1.0.0
        reference to 1.2.0"""
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        reference = self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.reference(system=CODE_SYSTEM)  # the latest release, 1.2.0
        self.expand(OFF, **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertIs(expansion.built_under_fhir_rules, False)
        self.assertEqual(ExpansionHealth(expansion).resolved_versions[reference.id], [self.v100])

    def test_the_migration_records_an_expansion_that_keeps_the_rules_as_built_under_them(self):
        migration = importlib.import_module('core.collections.migrations.0084_expansion_build_record')
        built = {
            apart: ExpansionFactory(collection_version=self.collection, mnemonic=f'm-{apart}', versions_apart=apart)
            for apart in (True, False, None)}
        migration.record_rules_built(django_apps, None)
        self.assertEqual({apart: Expansion.objects.get(id=expansion.id).built_under_fhir_rules
                          for apart, expansion in built.items()}, {True: True, False: True, None: None})

    def test_a_forced_version_s_miss_leaves_a_pinned_reference_to_the_same_version_unresolved(self):
        """force-system-version doesn't apply to a pinned reference: its miss belongs to the other reference"""
        CollectionReference(
            collection=self.collection, system=CODE_SYSTEM, version='1.2.0', code='code1', resource_version='absent',
            expression=f'{self.source.uri}1.2.0/concepts/code1/absent/').save()
        self.reference(system=CODE_SYSTEM, version='1.2.0', code='code2')
        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True):
            self.expand(ON, **{'force-system-version': f'{CODE_SYSTEM}|9.9.9'})

        reasons = {reason['code']: reason['count'] for reason in ExpansionHealth(
            Expansion.objects.get(id=self.expansion.id)).compute()['reasons']}
        self.assertEqual(reasons.get('unresolved_references'), 1)
        self.assertEqual(reasons.get('repository_not_found'), 1)

    def test_a_failed_check_is_its_own_health_reason(self):
        reference = self.reference(system=CODE_SYSTEM, version='1.2.0')
        self.expand(ON, **self.CHECK)
        reasons = {reason['code']: reason['count'] for reason in ExpansionHealth(self.expansion).compute()['reasons']}
        self.assertEqual(reasons['version_check_failed'], 1)
        self.assertNotIn('unresolved_references', reasons)
        self.assertEqual(self.unresolved()[0]['url'], reference.expression)

    def test_without_the_rules_both_are_stored_and_not_applied(self):
        self.reference(system=CODE_SYSTEM, version='1.2.0')
        self.reference(system=CODE_SYSTEM, code='code3', include=False)
        for evaluation in (OFF, None):
            with self.subTest(evaluation=evaluation):
                self.assertEqual(self.expand(evaluation, **self.FORCE, **self.CHECK), {'code1', 'code2'})
                self.assertEqual(self.unresolved(), [])
                self.assertEqual(self.explicit(), {'1.2.0'})


class DefaultValueSetVersionTest(VersionRulesTestMixin, OCLTestCase):
    """Two releases of a value set: 1.0.0 holds code1, 2.0.0 (the latest) code2"""

    def setUp(self):
        super().setUp()
        self.value_set = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=VALUE_SET)
        self.value_set_versions = {
            version: self.value_set_release(version, code)
            for version, code in (('1.0.0', 'code1'), ('2.0.0', 'code2'))}
        self.reference(system=self.source.uri, valueset=[VALUE_SET])

    def value_set_release(self, version, code):
        release = OrganizationCollectionFactory(
            mnemonic=self.value_set.mnemonic, organization=self.value_set.organization, version=version,
            released=True, canonical_url=VALUE_SET)
        expansion = ExpansionFactory(collection_version=release, mnemonic='e1')
        expansion.concepts.add(self.concepts[code].get_latest_version())
        release.expansion_uri = expansion.uri
        release.save()
        return release

    def test_the_version_given_for_a_value_set_named_without_one(self):
        """The IG's indirect-expand-zero-pinned"""
        self.assertEqual(self.expand(ON), {'code2'})
        self.assertEqual(self.expand(ON, **{'default-valueset-version': f'{VALUE_SET}|1.0.0'}), {'code1'})
        self.assertEqual(
            set(self.expansion.evaluated_collection_versions.values_list('version', flat=True)), {'1.0.0'})

    def test_one_that_does_not_exist_is_not_found_and_never_falls_back(self):
        """The IG's indirect-expand-zero-pinned-wrong"""
        self.assertEqual(self.expand(ON, **{'default-valueset-version': f'{VALUE_SET}|3.0.0'}), set())
        self.assertEqual(self.unresolved(), [{
            'url': VALUE_SET, 'namespace': None, 'type': 'reference.valueset',
            'parameter': f'{VALUE_SET}|3.0.0'}])

    def test_a_wildcard_one_is_pinned_to_the_version_head_used_by_parameters_from_head(self):
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.assertEqual(self.expand(ON, **{'default-valueset-version': f'{VALUE_SET}|1.x'}), {'code1'})
        self.value_set_release('1.1.0', 'code3')  # newer, and named by 1.x
        version = OrganizationCollectionFactory(
            mnemonic=self.collection.mnemonic, organization=self.collection.organization, version='v1')
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        expansion = from_head(version)
        self.assertEqual(expansion.parameters['default-valueset-version'], f'{VALUE_SET}|1.0.0')
        self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'code1'})

    def test_it_applies_to_the_value_set_whatever_url_the_reference_names_it_by(self):
        self.collection.references.update(valueset=[self.value_set.uri])
        self.assertEqual(self.expand(ON), {'code2'})
        self.assertEqual(self.expand(ON, **{'default-valueset-version': f'{VALUE_SET}|1.0.0'}), {'code1'})

    def test_an_import_alone_is_evaluated_under_the_rules_whatever_the_lock_toggle(self):
        """An include with only a value set: OCL evaluates it only with the lock toggle on, FHIR's rules always"""
        set_toggle('EXPANSION_LOCKED_REPO_VERSION_TOGGLE', False)
        self.collection.references.update(system=None, expression=VALUE_SET)
        self.assertEqual(self.expand(ON, **{'default-valueset-version': f'{VALUE_SET}|1.0.0'}), {'code1'})
        self.assertEqual(self.expand(OFF), set())

    def test_a_value_set_named_with_a_wildcard(self):
        self.collection.references.update(valueset=[f'{VALUE_SET}|1.x'])
        self.assertEqual(self.expand(ON), {'code1'})
        self.assertEqual(
            set(self.expansion.explicit_collection_versions.values_list('version', flat=True)), {'1.0.0'})
        self.assertEqual(self.expand(OFF), set())

    def test_a_version_the_reference_names_wins(self):
        self.collection.references.update(valueset=[f'{VALUE_SET}|2.0.0'])
        self.assertEqual(self.expand(ON, **{'default-valueset-version': f'{VALUE_SET}|1.0.0'}), {'code2'})

    def test_it_comes_before_the_value_set_lock(self):
        reference = self.collection.references.first()
        reference.set_evaluation(ON)
        reference.set_valueset_locks([self.value_set_versions['1.0.0']])
        self.assertEqual(reference.resolve_valueset_version(VALUE_SET), self.value_set_versions['1.0.0'])
        given = VersionRule(f'{VALUE_SET}|2.0.0', '2.0.0', self.value_set_versions['2.0.0'])
        reference.set_valueset_locks(
            [self.value_set_versions['1.0.0']], Rules({self.value_set.repository_key: given}))
        self.assertEqual(reference.resolve_valueset_version(VALUE_SET), self.value_set_versions['2.0.0'])

    def test_without_the_rules_it_is_applied_too(self):
        for evaluation in (OFF, None):
            with self.subTest(evaluation=evaluation):
                self.assertEqual(self.expand(evaluation), {'code2'})
                self.assertEqual(
                    self.expand(evaluation, **{'default-valueset-version': f'{VALUE_SET}|1.0.0'}), {'code1'})
                self.assertEqual(
                    self.expand(evaluation, **{'default-valueset-version': f'{VALUE_SET}|3.0.0'}), set())
                self.assertEqual(
                    [entry.get('parameter') for entry in self.unresolved('reference.valueset')], [f'{VALUE_SET}|3.0.0'])
                self.expansion.parameters = {}

    def test_the_api_accepts_it_under_either_rules(self):
        parameters = {'default-valueset-version': f'{VALUE_SET}|1.0.0'}
        for fhir_rules in (False, True):
            with self.subTest(fhir_rules=fhir_rules):
                set_toggle(EXPANSION_FHIR_RULES_TOGGLE, fhir_rules)
                self.assertEqual(ExpansionParameters.get_unsupported_keys(parameters), [])
                self.assertEqual(ExpansionParametersValidationMixin.validate_parameters(parameters), parameters)
                self.assertEqual(ExpansionParameters.get_unsupported_keys({'nope': 1}), ['nope'])


class RebuildDiffTest(VersionRulesTestMixin, OCLTestCase):
    """The versions a rebuild would move (get_resolved_repo_version_diff_with_latest_updates), under the rules as a
    rebuild given no evaluation follows them: with the toggle on"""

    def setUp(self):
        super().setUp()
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)

    def diff(self):
        return {url.split('/')[-2]: target.split('/')[-2] for url, target in
                self.expansion.get_resolved_repo_version_diff_with_latest_updates().items()}

    def test_a_wildcard_reference_s_pick_stays_until_a_release_it_names(self):
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.expand()
        self.release('2.0.0', 'code1')  # the latest release, which 1.x doesn't name
        self.assertEqual(self.diff(), {})
        self.release('1.3.0', 'code1')
        self.assertEqual(self.diff(), {'1.2.0': '1.3.0'})  # the latest release, created last

    def test_a_version_a_parameter_decides_stays(self):
        self.reference(system=CODE_SYSTEM)
        for parameters in ({'force-system-version': f'{CODE_SYSTEM}|1.0.0'},
                           {'check-system-version': f'{CODE_SYSTEM}|1.0.x'}):
            with self.subTest(parameters=parameters):
                self.expansion.parameters = {}
                self.assertEqual(self.expand(**parameters), {'code1', 'code2'})
                self.assertEqual(self.diff(), {})

    def test_a_check_that_force_overrides_keeps_nothing(self):
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(**{'force-system-version': f'{CODE_SYSTEM}|1.x',
                                        'check-system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})
        self.assertEqual(self.diff(), {})
        self.release('1.3.0', 'code1')
        self.assertEqual(self.diff(), {'1.2.0': '1.3.0'})  # force moves it, whatever the check names

    def test_the_latest_release_by_the_declared_version_algorithm(self):
        Source.objects.filter(id=self.source.id).update(version_algorithm='semver')
        self.reference(system=CODE_SYSTEM)
        self.release('1.1.0', 'code1')  # a fix, created after 1.2.0
        self.assertEqual(self.expand(), {'code1', 'code2', 'code3'})
        self.assertEqual(self.diff(), {})
        self.release('1.3.0', 'code1')
        self.assertEqual(self.diff(), {'1.2.0': '1.3.0'})


class ParametersFromHeadTest(VersionRulesTestMixin, OCLTestCase):
    """A collection version made with parameters from HEAD gives HEAD's members, and the same on a rebuild, under the
    rules too: its wildcards, in references and in parameters, are pinned to the versions HEAD's expansion used"""
    EVERY_CODE = {'code1', 'code2', 'code3'}

    def setUp(self):
        super().setUp()
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()

    def lock(self):
        """A new collection version of HEAD, made with parameters from HEAD under the rules"""
        version = OrganizationCollectionFactory(
            mnemonic=self.collection.mnemonic, organization=self.collection.organization, version='v1')
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        return version, from_head(version)

    @staticmethod
    def members(expansion):
        return set(expansion.concepts.values_list('mnemonic', flat=True))

    def rebuild(self, version, expansion):
        expansion.add_references(version.references.all(), index=False, is_adding_all=True, force_reevaluate=True)
        return self.members(expansion)

    def test_a_wildcard_reference_keeps_the_version_head_picked(self):
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.assertEqual(self.expand(ON), self.EVERY_CODE)
        self.release('1.3.0', 'code1')  # a newer release the wildcard names, before the version and after HEAD's build
        version, expansion = self.lock()
        self.assertEqual(expansion.parameters['force-system-version'], f'{CODE_SYSTEM}|1.2.0')
        self.assertEqual(self.members(expansion), self.EVERY_CODE)
        self.release('1.4.0', 'code1')  # and another after it
        self.assertEqual(self.rebuild(version, expansion), self.EVERY_CODE)
        self.assertEqual(self.expand(ON), {'code1'})  # HEAD takes the newest

    def assert_pinned(self, parameter, entry, expected):
        self.reference(system=CODE_SYSTEM)
        check = {'check-system-version': f'{CODE_SYSTEM}|1.x'}
        self.assertEqual(self.expand(ON, **{parameter: entry}, **check), self.EVERY_CODE)
        self.release('1.3.0', 'code1')  # newer, and named by 1.x
        version, expansion = self.lock()
        self.assertEqual(expansion.parameters[parameter], expected)
        self.assertEqual(expansion.parameters['check-system-version'], f'{CODE_SYSTEM}|1.x')  # a check, as written
        self.assertEqual(self.members(expansion), self.EVERY_CODE)
        self.release('1.4.0', 'code1')
        self.assertEqual(self.rebuild(version, expansion), self.EVERY_CODE)

    def test_a_pinned_version_is_written_as_the_resolver_reads_it(self):
        self.release('1.2.1+b', 'code1')  # the newest 1.x, with a + the resolver would read as a space
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(ON, **{'system-version': f'{CODE_SYSTEM}|1.x'}), {'code1'})
        version, expansion = self.lock()
        self.assertEqual(expansion.parameters['system-version'], f'{CODE_SYSTEM}|1.2.1%2Bb')
        self.assertEqual(self.members(expansion), {'code1'})
        self.release('1.3.0', 'code2')
        self.assertEqual(self.rebuild(version, expansion), {'code1'})

    def test_a_version_named_like_a_wildcard_is_kept_by_its_name(self):
        self.release('1.x', 'code3', released=False)
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.assertEqual(self.expand(ON), {'code1', 'code2', 'code3'})
        version, expansion = self.lock()
        self.assertEqual(self.members(expansion), {'code1', 'code2', 'code3'})
        self.assertEqual(self.rebuild(version, expansion), {'code1', 'code2', 'code3'})

    def test_only_the_version_head_s_wildcard_picked_is_pinned(self):
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.expand(ON)
        draft = self.release('1.5.0-draft', 'code1', released=False)
        self.expansion.explicit_source_versions.add(draft, self.v100)  # recorded once, by references since removed
        _, expansion = self.lock()
        self.assertEqual(expansion.parameters['force-system-version'], f'{CODE_SYSTEM}|1.2.0')
        self.assertEqual(self.members(expansion), self.EVERY_CODE)

    def test_a_wildcard_reference_beside_another_version_of_its_code_system_keeps_its_pick(self):
        """force-system-version would move the other reference too: wildcard-system-version pins the wildcard alone"""
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.assertEqual(self.expand(ON), self.EVERY_CODE)
        self.release('1.3.0', 'code1')  # newer, and named by 1.x
        version, expansion = self.lock()
        self.assertNotIn('force-system-version', expansion.parameters)
        self.assertEqual(expansion.parameters['wildcard-system-version'], f'{CODE_SYSTEM}|1.2.0')
        self.assertEqual(self.members(expansion), self.EVERY_CODE)
        self.release('1.4.0', 'code1')
        self.assertEqual(self.rebuild(version, expansion), self.EVERY_CODE)
        self.assertEqual(self.expand(ON), {'code1', 'code2'})  # HEAD's wildcard takes the newest

    def test_a_wildcard_s_pinned_version_deleted_leaves_it_unresolved(self):
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.expand(ON)
        version, expansion = self.lock()
        with patch('core.common.models.delete_s3_objects'):
            self.v120.delete()
        self.assertEqual(self.rebuild(version, Expansion.objects.get(id=expansion.id)), {'code1', 'code2'})
        expansion = Expansion.objects.get(id=expansion.id)
        self.assertIn(f'{CODE_SYSTEM}|1.2.0', [entry.get('parameter') for entry in expansion.unresolved_repo_versions])

    def test_a_version_named_like_the_wildcard_after_the_lock_doesn_t_replace_its_pick(self):
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.assertEqual(self.expand(ON), self.EVERY_CODE)
        version, expansion = self.lock()
        self.release('1.x', 'code1', released=False)
        self.assertEqual(self.rebuild(version, expansion), self.EVERY_CODE)

    def test_a_pinned_pick_deleted_is_a_deleted_lock(self):
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.expand(ON)
        _, expansion = self.lock()
        with patch('core.common.models.delete_s3_objects'):
            self.v120.delete()
        recorded = Expansion.objects.values_list('deleted_locked_repo_versions', flat=True).get(id=expansion.id)
        self.assertEqual([entry['version'] for entry in recorded], ['1.2.0'])

    def test_an_entry_that_named_no_version_on_head_leaves_its_references_unresolved(self):
        """Not a deleted lock: a version that never existed gives the release the members HEAD has, at each build"""
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(ON, **{'system-version': f'{CODE_SYSTEM}|9.9'}), set())
        version, expansion = self.lock()
        self.assertEqual(self.members(expansion), set())
        self.assertEqual(expansion.unresolved_repo_versions, self.unresolved())
        self.assertIsNone(version.references.get().resolve_system_version)
        for _ in range(2):
            self.assertEqual(self.rebuild(version, Expansion.objects.get(id=expansion.id)), set())

    def test_an_entry_head_fell_back_for_is_unresolved_in_the_version(self):
        """HEAD, built without the rules, has the latest release's members; its parameters under them have none"""
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(OFF, **{'system-version': f'{CODE_SYSTEM}|9.9'}), self.EVERY_CODE)
        version, expansion = self.lock()
        self.assertEqual(self.members(expansion), set())
        self.assertEqual(self.rebuild(version, Expansion.objects.get(id=expansion.id)), set())

    def test_a_version_deleted_after_the_release_is_unresolved_at_each_rebuild(self):
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(ON, **{'system-version': f'{CODE_SYSTEM}|1.0.0'}), {'code1', 'code2'})
        version, expansion = self.lock()
        self.assertEqual(self.members(expansion), {'code1', 'code2'})
        with patch('core.common.models.delete_s3_objects'):
            self.v100.delete()
        for _ in range(2):
            expansion = Expansion.objects.get(id=expansion.id)
            self.assertEqual(self.rebuild(version, expansion), set())
            self.assertEqual(
                [entry.get('parameter') for entry in expansion.unresolved_repo_versions], [f'{CODE_SYSTEM}|1.0.0'])

    def test_evaluated_again_at_request_time_it_leaves_unresolved_what_it_did(self):
        """As a value set that imports the release evaluates it, from its locks"""
        self.reference(system=CODE_SYSTEM)
        self.expand(ON, **{'system-version': f'{CODE_SYSTEM}|9.9'})
        version, expansion = self.lock()
        evaluation = ExpansionEvaluation(fhir_rules=True)
        with evaluation.at_request_time(30):
            built = Expansion.build_at_request_time(version, evaluation, expansion.parameters, locks_of=expansion)
            self.assertEqual(self.members(built), set())

    def test_a_version_deleted_before_the_release_is_unresolved(self):
        """HEAD keeps the members it had, but its parameters name a version that's gone"""
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(ON, **{'system-version': f'{CODE_SYSTEM}|1.0.0'}), {'code1', 'code2'})
        with patch('core.common.models.delete_s3_objects'):
            self.v100.delete()
        version, expansion = self.lock()
        self.assertEqual(self.members(expansion), set())
        self.assertEqual(
            [entry.get('parameter') for entry in expansion.unresolved_repo_versions], [f'{CODE_SYSTEM}|1.0.0'])
        self.assertEqual(self.rebuild(version, Expansion.objects.get(id=expansion.id)), set())

    def test_the_rebuild_diff_reads_a_wildcard_reference_in_its_owner_s_namespace(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, True)
        OrganizationURLRegistryFactory(
            organization=self.collection.organization, url=CODE_SYSTEM, namespace=self.source.organization.uri)
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.assertEqual(self.expand(ON), self.EVERY_CODE)
        _, expansion = self.lock()
        self.release('1.3.0', 'code1')
        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

    def test_a_wildcard_system_version_is_pinned_to_the_version_head_used(self):
        self.assert_pinned('system-version', f'{CODE_SYSTEM}|1.x', f'{CODE_SYSTEM}|1.2.0')

    def test_a_wildcard_force_system_version_is_pinned_to_the_version_head_used(self):
        self.assert_pinned('force-system-version', f'{self.source.uri}|1.x', f'{self.source.uri}|1.2.0')

    def test_a_wildcard_parameter_without_the_rules_is_pinned_too(self):
        self.reference(system=CODE_SYSTEM)
        self.expand(OFF, **{'system-version': f'{CODE_SYSTEM}|1.x'})
        version = OrganizationCollectionFactory(
            mnemonic=self.collection.mnemonic, organization=self.collection.organization, version='v1')
        expansion = from_head(version)
        self.assertEqual(expansion.parameters['system-version'], f'{CODE_SYSTEM}|1.2.0')


class PreviewPinsTest(VersionRulesTestMixin, OCLTestCase):
    """A reference's versions read outside a build (the reference preview, the filter checks) use the build's pins"""

    def setUp(self):
        super().setUp()
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()

    def pin(self, **parameters):
        Expansion.objects.filter(id=self.expansion.id).update(parameters=parameters)
        self.collection.refresh_from_db()

    def test_a_wildcard_reference_reads_its_wildcard_system_version_pin_under_the_rules(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.pin(**{'wildcard-system-version': f'{CODE_SYSTEM}|1.0.0'})
        reference = self.reference(system=CODE_SYSTEM, version='1.x')

        self.assertEqual(CollectionReference.objects.get(id=reference.id).resolve_system_version, self.v100)
        self.pin()
        self.assertEqual(CollectionReference.objects.get(id=reference.id).resolve_system_version, self.v120)

    def test_a_value_set_reference_reads_default_valueset_version_without_the_rules(self):
        value_set = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=VALUE_SET)
        releases = [OrganizationCollectionFactory(
            mnemonic=value_set.mnemonic, organization=value_set.organization, version=version, released=True,
            canonical_url=VALUE_SET) for version in ('1.0.0', '2.0.0')]
        self.pin(**{'default-valueset-version': f'{VALUE_SET}|1.0.0'})
        reference = self.reference(system=self.source.uri, valueset=[VALUE_SET])

        self.assertEqual(
            CollectionReference.objects.get(id=reference.id).resolve_valueset_version(VALUE_SET), releases[0])
        self.pin()
        self.assertEqual(
            CollectionReference.objects.get(id=reference.id).resolve_valueset_version(VALUE_SET), releases[1])


class ParametersFromHeadMembersTest(VersionRulesTestMixin, OCLTestCase):
    """A version made with parameters from HEAD holds HEAD's default expansion's members, with the rules on and off,
    and keeps them through a rebuild after newer releases"""
    EVERY_CODE = {'code1', 'code2', 'code3'}

    def setUp(self):
        super().setUp()
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()

    def assert_heads_members(self, fhir_rules, newer=None, **parameters):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, fhir_rules)
        heads = self.expand(ExpansionEvaluation(fhir_rules=fhir_rules), **parameters)
        newer = newer or (lambda version: self.release(version, 'code1'))
        newer('1.3.0')
        expansion = self.create_version_from_head()
        version = expansion.collection_version
        self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), heads)
        newer('1.4.0')
        expansion.add_references(version.references.all(), index=False, is_adding_all=True, force_reevaluate=True)
        self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), heads)
        return heads

    def create_version_from_head(self):
        """As a client makes it: version create sent the literal parameters_from HEAD payload, its seed run as it
        runs"""
        token = UserProfile.objects.get(username='ocladmin').get_token()
        response = self.client.post(
            self.collection.uri + 'versions/', {'id': 'v1', 'expansion': {'mnemonic': 'e1', 'parameters_from': HEAD}},
            HTTP_AUTHORIZATION='Token ' + token, content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        return Expansion.objects.get(uri=self.collection.versions.get(version='v1').expansion_uri)

    def test_a_versioned_reference(self):
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.assertEqual(self.assert_heads_members(True), {'code1', 'code2'})

    def assert_entry_pinned(self, fhir_rules, entry):
        """HEAD's system-version entry naming no version, or a wildcard: the version keeps what HEAD used (1.2.0),
        not the releases after it"""
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.assert_heads_members(fhir_rules, **{'system-version': entry}), self.EVERY_CODE)
        self.assertEqual(
            self.collection.versions.get(version='v1').expansion.parameters['system-version'], f'{CODE_SYSTEM}|1.2.0')

    def test_a_bare_system_version_entry_is_pinned_to_the_version_head_used(self):
        self.assert_entry_pinned(True, CODE_SYSTEM)

    def test_a_bare_system_version_entry_is_pinned_without_the_rules_too(self):
        self.assert_entry_pinned(False, CODE_SYSTEM)

    def test_a_wildcard_system_version_entry_is_pinned_to_the_version_head_used(self):
        self.assert_entry_pinned(True, f'{CODE_SYSTEM}|1.x')

    def test_a_wildcard_system_version_entry_is_pinned_without_the_rules_too(self):
        self.assert_entry_pinned(False, f'{CODE_SYSTEM}|1.x')

    def test_a_versioned_reference_without_the_rules(self):
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        self.assertEqual(self.assert_heads_members(False), {'code1', 'code2'})

    def test_an_unversioned_reference(self):
        self.reference(system=CODE_SYSTEM)
        self.assertTrue(self.assert_heads_members(True))

    def test_an_unversioned_reference_without_the_rules(self):
        self.reference(system=CODE_SYSTEM)
        self.assertTrue(self.assert_heads_members(False))

    def test_a_wildcard_reference(self):
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.assertEqual(self.assert_heads_members(True), self.EVERY_CODE)

    def test_a_wildcard_reference_without_the_rules(self):
        self.reference(system=CODE_SYSTEM, version='1.x')
        self.assert_heads_members(False)

    def assert_heads_value_set_members(self, fhir_rules):
        """HEAD read the value set at 1.0.0 (code2); releases holding code1 come before the version and its rebuild"""
        value_set = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=VALUE_SET)

        def value_set_release(version, code='code1'):
            release = OrganizationCollectionFactory(
                mnemonic=value_set.mnemonic, organization=value_set.organization, version=version, released=True,
                canonical_url=VALUE_SET)
            expansion = ExpansionFactory(collection_version=release, mnemonic='e1')
            expansion.concepts.add(self.concepts[code].get_latest_version())
            release.expansion_uri = expansion.uri
            release.save()

        value_set_release('1.0.0', 'code2')
        self.reference(system=self.source.uri, valueset=[VALUE_SET])

        self.assertEqual(self.assert_heads_members(fhir_rules, newer=value_set_release), {'code2'})
        self.assertTrue(self.collection.versions.get(
            version='v1').expansion.parameters['default-valueset-version'].endswith('|1.0.0'))

    def test_a_value_set_reference(self):
        self.assert_heads_value_set_members(True)

    def test_a_value_set_reference_without_the_rules(self):
        self.assert_heads_value_set_members(False)


class ReleasesOnly(ReferenceResolution):
    """FHIR's default version: the latest release, never HEAD"""

    def version(self, repository, version):
        if not version and repository.is_head:
            return repository.get_latest_released_version(exclude_head=True)
        return super().version(repository, version)


class HoldersEvaluation(ExpansionEvaluation):
    """FHIR's resolution of a canonical URL (core.fhir.resolve), as a request-time evaluation resolves: with no version
    named, the latest release, never HEAD; with one named (decision 9), when the repository the resolver picks holds no
    version so named, the lowest-id other repository with the canonical URL that does"""

    def __init__(self, caller=None):
        super().__init__(fhir_rules=True, resolution=ReleasesOnly(), caller=caller)

    def resolve(self, klass, url, namespace=None, version=None):
        found, entry = super().resolve(klass, url, namespace, version)
        if found.id or not version or not is_canonical_uri(url):
            return found, entry
        held = klass.objects.filter(
            canonical_url=url, version=version, is_active=True, released=True).order_by('id').first()
        return (held, entry) if held else (found, entry)


class HoldersTest(VersionRulesTestMixin, OCLTestCase):
    """
    Two repositories with the code system's canonical URL: the first (the resolver's pick) has 1.0.0 and 1.2.0, the
    second only 2.0.0, holding code4. A version parameter naming 2.0.0 applies to a reference to the canonical URL,
    whichever of the two the reference resolves to.
    """

    def setUp(self):
        super().setUp()
        self.other = OrganizationSourceFactory(canonical_url=CODE_SYSTEM)
        code4 = ConceptFactory(parent=self.other, mnemonic='code4')
        self.v200 = OrganizationSourceFactory(
            mnemonic=self.other.mnemonic, organization=self.other.organization, version='2.0.0', released=True,
            canonical_url=CODE_SYSTEM)
        code4.get_latest_version().sources.add(self.v200)
        self.holders = HoldersEvaluation()
        self.entry = f'{CODE_SYSTEM}|2.0.0'

    def test_system_version_applies_to_a_reference_to_the_canonical_url(self):
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(self.holders, **{'system-version': self.entry}), {'code4'})
        self.assertEqual(self.evaluated(), {'2.0.0'})
        self.assertEqual(self.unresolved(), [])

    def test_force_applies_to_a_reference_to_the_canonical_url_naming_another_version(self):
        for fields in ({'system': CODE_SYSTEM, 'version': '1.0.0'}, {'system': f'{CODE_SYSTEM}|1.0.0'}):
            with self.subTest(fields=fields):
                self.collection.references.all().delete()
                self.reference(**fields)
                self.expansion.parameters = {}
                self.assertEqual(self.expand(self.holders, **{'force-system-version': self.entry}), {'code4'})
                self.assertEqual(self.unresolved(), [])

    def test_check_supplies_the_version_and_checks_the_version_used(self):
        reference = self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(self.holders, **{'check-system-version': self.entry}), {'code4'})
        self.assertEqual(self.unresolved(), [])

        CollectionReference.objects.filter(id=reference.id).update(version='1.0.0')
        self.assertEqual(self.expand(self.holders), {'code1', 'code2'})
        self.assertEqual(
            [(entry['version'], entry['check']) for entry in self.unresolved(VERSION_CHECK_FAILED_TYPE)],
            [('1.0.0', '2.0.0')])

    def test_the_first_entry_that_applies_counts(self):
        self.reference(system=CODE_SYSTEM)
        entries = f'{self.entry},{self.source.uri}|1.0.0'
        self.assertEqual(self.expand(self.holders, **{'system-version': entries}), {'code4'})
        entries = f'{self.source.uri}|1.0.0,{self.entry}'
        self.assertEqual(self.expand(self.holders, **{'system-version': entries}), {'code1', 'code2'})

    def test_a_reference_by_ocl_path_names_its_repository_itself(self):
        self.reference(system=self.source.uri)
        self.assertEqual(self.expand(self.holders, **{'system-version': self.entry}), {'code1', 'code2', 'code3'})
        self.assertEqual(self.evaluated(), {'1.2.0'})

    def test_a_reference_written_with_a_namespace(self):
        self.reference(system=CODE_SYSTEM, namespace=self.source.organization.uri)
        self.assertEqual(self.expand(self.holders, **{'system-version': self.entry}), {'code4'})

    def test_a_reference_to_the_url_in_another_owner_s_namespace(self):
        """There the URL names the other repository: a parameter for the one it names in the expansion's namespace
        doesn't apply"""
        self.reference(system=CODE_SYSTEM, namespace=self.other.organization.uri)
        unrelated = {'check-system-version': 'http://example.org/CodeSystem/unrelated|1'}  # so the rules apply
        for name in ('system-version', 'force-system-version'):
            with self.subTest(name=name):
                self.expansion.parameters = {}
                self.assertEqual(
                    self.expand(self.holders, **{name: f'{CODE_SYSTEM}|1.0.0'}, **unrelated), {'code4'})

    def test_a_canonical_url_with_a_query_is_another(self):
        self.assertNotEqual(VersionRules.canonical_key(f'{CODE_SYSTEM}?edition=local', None),
                            VersionRules.canonical_key(CODE_SYSTEM, None))

    def test_held_apart(self):
        self.assertTrue(self.holders.holds_apart(self.entry, self.v200, None))
        self.assertFalse(self.holders.holds_apart(f'{CODE_SYSTEM}|1.0.0', self.v100, None))
        self.assertFalse(self.holders.holds_apart(f'{self.other.uri}|2.0.0', self.v200, None))  # an OCL path
        with self.assertNumQueries(0):  # the shared resolver serves versions from the repository it picks: not asked
            self.assertFalse(ON.holds_apart(self.entry, self.v200, None))

    def test_without_the_fallback_the_entry_names_no_version(self):
        """The default resolution serves a canonical URL's versions from the resolver's pick only, as before"""
        self.reference(system=CODE_SYSTEM)
        self.assertEqual(self.expand(ON, **{'system-version': self.entry}), set())
        self.assertEqual(self.unresolved('reference.system')[0]['parameter'], self.entry)
        self.assertEqual(self.expand(OFF), {'code1', 'code2', 'code3'})

    def test_an_entry_naming_no_version_keeps_its_place_where_the_url_alone_names_none(self):
        """A first repository with nothing released: the URL alone names no version, yet the first entry counts"""
        url = 'http://example.org/CodeSystem/held'
        OrganizationSourceFactory(canonical_url=url)
        second = OrganizationSourceFactory(canonical_url=url)
        held = ConceptFactory(parent=second, mnemonic='held')
        release = OrganizationSourceFactory(
            mnemonic=second.mnemonic, organization=second.organization, version='2.0.0', released=True,
            canonical_url=url)
        held.get_latest_version().sources.add(release)
        self.reference(system=url, version='2.0.0')
        self.assertEqual(self.expand(self.holders), {'held'})
        self.assertEqual(self.expand(self.holders, **{'force-system-version': f'{url}|9.0.0,{url}|2.0.0'}), set())
        self.assertEqual(self.unresolved('reference.system')[0]['parameter'], f'{url}|9.0.0')

    def test_default_valueset_version_applies_to_a_value_set_named_by_its_canonical_url(self):
        def value_set_release(value_set, version, code):
            release = OrganizationCollectionFactory(
                mnemonic=value_set.mnemonic, organization=value_set.organization, version=version, released=True,
                canonical_url=VALUE_SET)
            expansion = ExpansionFactory(collection_version=release, mnemonic='e1')
            expansion.concepts.add(self.concepts[code].get_latest_version())
            release.expansion_uri = expansion.uri
            release.save()

        first, second = (OrganizationCollectionFactory(canonical_url=VALUE_SET) for _ in range(2))
        value_set_release(first, '1.0.0', 'code1')
        value_set_release(second, '2.0.0', 'code2')
        self.reference(system=self.source.uri, valueset=[VALUE_SET])
        self.assertEqual(self.expand(self.holders), {'code1'})
        self.assertEqual(self.expand(self.holders, **{'default-valueset-version': f'{VALUE_SET}|2.0.0'}), {'code2'})
        self.assertEqual(
            set(self.expansion.evaluated_collection_versions.values_list('mnemonic', 'version')),
            {(second.mnemonic, '2.0.0')})

    def test_default_valueset_version_where_the_url_alone_names_no_value_set_version(self):
        """A first value set with nothing released: the URL alone names no version, the parameter still does"""
        OrganizationCollectionFactory(canonical_url=VALUE_SET)
        second = OrganizationCollectionFactory(canonical_url=VALUE_SET)
        release = OrganizationCollectionFactory(
            mnemonic=second.mnemonic, organization=second.organization, version='2.0.0', released=True,
            canonical_url=VALUE_SET)
        expansion = ExpansionFactory(collection_version=release, mnemonic='e1')
        expansion.concepts.add(self.concepts['code2'].get_latest_version())
        release.expansion_uri = expansion.uri
        release.save()
        self.reference(system=self.source.uri, valueset=[VALUE_SET])
        self.assertEqual(self.expand(self.holders), set())
        self.assertEqual(self.expand(self.holders, **{'default-valueset-version': f'{VALUE_SET}|2.0.0'}), {'code2'})


class RequestTimeVersionRulesTest(VersionRulesTestMixin, OCLTestCase):
    """At request time, a release the caller can't view is answered as one not found, whichever rule gave it"""

    def setUp(self):
        super().setUp()
        self.v110 = self.release('1.1.0', 'code1', public_access=ACCESS_TYPE_NONE)
        self.member = UserProfileFactory()
        self.source.organization.members.add(self.member)

    def build(self, caller=None, evaluation=None, **parameters):
        """(codes, unresolved entries, versions recorded) of a request-time build for the caller"""
        evaluation = evaluation or ExpansionEvaluation(fhir_rules=True, caller=caller)
        with evaluation.at_request_time(seconds=30):
            expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
            return set(expansion.concepts.values_list('mnemonic', flat=True)), expansion.unresolved_repo_versions, {
                version.id for relation in Expansion.REPO_VERSION_RELATIONS
                for version in getattr(expansion, relation).all()}

    def test_a_forced_release_the_caller_can_t_view_is_one_the_rule_names_that_doesn_t_exist(self):
        self.reference(system=CODE_SYSTEM, version='1.2.0')
        force = {'force-system-version': f'{CODE_SYSTEM}|1.1.0'}
        codes, unresolved, versions = self.build(**force)
        self.assertEqual(codes, set())
        self.assertEqual(unresolved, [{
            'url': CODE_SYSTEM, 'namespace': None, 'version': '1.2.0', 'type': 'reference.system',
            'parameter': f'{CODE_SYSTEM}|1.1.0'}])
        self.assertNotIn(self.v110.id, versions)
        self.assertEqual(self.build(self.member, **force)[0], {'code1'})

    def test_a_check_is_made_against_the_releases_the_caller_can_view(self):
        """The release it can't view gives nothing and isn't named in a failed check"""
        self.reference(system=CODE_SYSTEM, version='1.1.0')
        check = {'check-system-version': f'{CODE_SYSTEM}|1.0.x'}
        codes, unresolved, _ = self.build(**check)
        self.assertEqual(codes, set())
        self.assertEqual([entry['type'] for entry in unresolved], ['reference.system'])
        codes, unresolved, _ = self.build(self.member, **check)
        self.assertEqual(codes, {'code1'})
        self.assertEqual(
            [(entry['type'], entry['version']) for entry in unresolved], [(VERSION_CHECK_FAILED_TYPE, '1.1.0')])

    def test_a_check_naming_no_version_never_names_a_release_the_caller_can_t_view(self):
        """With no version, a check takes the release its URL names, here the newest, 1.1.0: for a caller who can't
        view it, one not found, so the check names none"""
        self.reference(system=CODE_SYSTEM, version='1.0.0')
        check = {'check-system-version': CODE_SYSTEM}
        self.assertEqual(self.build(**check)[:2], ({'code1', 'code2'}, []))
        codes, unresolved, _ = self.build(self.member, **check)
        self.assertEqual(codes, {'code1', 'code2'})
        self.assertEqual([(entry['version'], entry['check']) for entry in unresolved], [('1.0.0', '1.1.0')])

    def test_a_release_of_another_holder_the_caller_can_t_view_doesn_t_decide_whose_rule_it_is(self):
        """Another repository with the canonical URL, whose 2.0.0 is private and 3.0.0 public. Forcing 2.0.0 by the
        URL, resolved as FHIR resolves it, reaches that repository only for a caller who can view the release: for
        one who can't, the rule names no version that exists, keyed as the URL alone names it, and a reference to
        the other repository's 3.0.0 by its OCL path keeps it"""
        other = OrganizationSourceFactory(canonical_url=CODE_SYSTEM)
        for version, access, code in (('2.0.0', ACCESS_TYPE_NONE, 'code5'), ('3.0.0', ACCESS_TYPE_VIEW, 'code4')):
            ConceptFactory(parent=other, mnemonic=code).get_latest_version().sources.add(OrganizationSourceFactory(
                mnemonic=other.mnemonic, organization=other.organization, version=version, released=True,
                canonical_url=CODE_SYSTEM, public_access=access))
        viewer = UserProfileFactory()
        other.organization.members.add(viewer)
        self.reference(system=other.uri, version='3.0.0')
        force = {'force-system-version': f'{CODE_SYSTEM}|2.0.0'}
        self.assertEqual(self.build(evaluation=HoldersEvaluation(), **force)[0], {'code4'})
        self.assertEqual(self.build(evaluation=HoldersEvaluation(caller=viewer), **force)[0], {'code5'})
