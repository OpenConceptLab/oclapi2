"""
Tests for the version rules an expansion evaluation follows under FHIR's rules (core.collections.version_rules,
ReferenceResolution.version_rules): wildcards in references and system-version, a source's declared version algorithm,
force- and check-system-version, and default-valueset-version. Each is checked with the rules on, and with them off,
where an expansion evaluates as it always has. The code system is the HL7 Terminology Ecosystem IG's version case:
1.0.0 has code1 and code2, 1.2.0 adds code3.
"""
from mock import patch

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE, VERSION_CHECK_FAILED_TYPE
from core.collections.evaluation import ExpansionEvaluation
from core.collections.health import ExpansionHealth
from core.collections.models import CollectionReference, ExpansionParameters
from core.collections.serializers import ExpansionParametersValidationMixin
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.collections.version_rules import VersionRule
from core.common.models import ReferenceResolution
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE

CODE_SYSTEM = 'http://example.org/CodeSystem/version'
VALUE_SET = 'http://example.org/ValueSet/version'
ON = ExpansionEvaluation(fhir_rules=True)
OFF = ExpansionEvaluation(fhir_rules=False)


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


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

    def test_a_value_set_named_with_a_wildcard(self):
        head = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=VALUE_SET)
        versions = {version: OrganizationCollectionFactory(
            mnemonic=head.mnemonic, organization=head.organization, version=version, released=True,
            canonical_url=VALUE_SET) for version in ('1.0.0', '1.2.0', '2.0.0')}
        on, off = ReferenceResolution(), ReferenceResolution()
        on.version_rules = True

        self.assertEqual(head.__class__.resolve_reference_expression(VALUE_SET, version='1.x', resolution=on)[0],
                         versions['1.2.0'])
        self.assertIsNone(head.__class__.resolve_reference_expression(VALUE_SET, version='1.x', resolution=off)[0].id)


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

    def test_the_toggle_is_read_only_for_a_wildcard_or_a_declared_algorithm(self):
        self.reference(system=CODE_SYSTEM, version='1.2.0')
        with patch.object(Toggle, 'get', wraps=Toggle.get) as toggle_get:
            self.expand()
        self.assertNotIn(EXPANSION_FHIR_RULES_TOGGLE, [call.args[0] for call in toggle_get.call_args_list])

        Source.objects.filter(id=self.source.id).update(version_algorithm='semver')
        with patch.object(Toggle, 'get', wraps=Toggle.get) as toggle_get:
            self.assertEqual(self.expand(), {'code1', 'code2', 'code3'})  # the toggle is off: by creation
        self.assertIn(EXPANSION_FHIR_RULES_TOGGLE, [call.args[0] for call in toggle_get.call_args_list])

    def test_stored_version_parameters_read_the_toggle_once_a_build(self):
        self.reference(system=CODE_SYSTEM, version='1.2.0')
        self.reference(system=CODE_SYSTEM, code='code1')
        parameters = {'force-system-version': f'{CODE_SYSTEM}|1.0.0', 'check-system-version': f'{CODE_SYSTEM}|1.0.0'}
        with patch.object(Toggle, 'get', wraps=Toggle.get) as toggle_get:
            self.assertEqual(self.expand(**parameters), {'code1', 'code2', 'code3'})
        self.assertEqual([call.args[0] for call in toggle_get.call_args_list].count(EXPANSION_FHIR_RULES_TOGGLE), 1)

    def test_a_system_version_that_resolves_reads_no_toggle(self):
        with patch.object(Toggle, 'get', wraps=Toggle.get) as toggle_get:
            self.assertEqual(self.expand(**{'system-version': f'{CODE_SYSTEM}|1.0.0'}), {'code1', 'code2'})
        self.assertNotIn(EXPANSION_FHIR_RULES_TOGGLE, [call.args[0] for call in toggle_get.call_args_list])

    def test_a_wildcard_system_version_reads_the_toggle_once_a_build(self):
        with patch.object(Toggle, 'get', wraps=Toggle.get) as toggle_get:
            self.assertEqual(self.expand(**{'system-version': f'{CODE_SYSTEM}|1.0.x'}), {'code1'})
        self.assertEqual([call.args[0] for call in toggle_get.call_args_list].count(EXPANSION_FHIR_RULES_TOGGLE), 1)

    def test_the_toggle_turns_the_rules_on_for_an_expansion_given_no_evaluation(self):
        Source.objects.filter(id=self.source.id).update(version_algorithm='semver')
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertEqual(self.expand(), {'code1', 'code2', 'code3'})


class ForceAndCheckTest(VersionRulesTestMixin, OCLTestCase):
    FORCE = {'force-system-version': f'{CODE_SYSTEM}|1.0.x'}
    CHECK = {'check-system-version': f'{CODE_SYSTEM}|1.0.x'}

    def test_force_overrides_the_version_a_reference_names(self):
        self.reference(system=CODE_SYSTEM, version='1.2.0')
        self.assertEqual(self.expand(ON, **self.FORCE), {'code1', 'code2'})
        self.assertEqual((self.evaluated(), self.explicit()), ({'1.0.0'}, set()))

    def test_force_overrides_a_version_that_does_not_exist(self):
        """The IG's vs-expand-v-wb-force: an include of version 1, forced to 1.0.x"""
        self.reference(system=CODE_SYSTEM, version='1')
        self.assertEqual(self.expand(ON, **self.FORCE), {'code1', 'code2'})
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
        """The IG's vs-expand-v2-check: an include of 1.2.0 with a check for 1.0.x"""
        reference = self.reference(system=CODE_SYSTEM, version='1.2.0')
        self.assertEqual(self.expand(ON, **self.CHECK), {'code1', 'code2', 'code3'})
        self.assertEqual(self.unresolved(), [{
            'url': reference.expression, 'namespace': None, 'system': CODE_SYSTEM, 'version': '1.2.0',
            'check': '1.0.x', 'type': VERSION_CHECK_FAILED_TYPE}])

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
        self.assertEqual(self.unresolved(), [{'url': f'{CODE_SYSTEM}|9.x', 'type': 'expansion.parameters.system-version'}])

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
        self.assertEqual(self.unresolved(), [{'url': VALUE_SET, 'namespace': None, 'type': 'reference.valueset'}])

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
        reference.set_valueset_locks([self.value_set_versions['1.0.0']], {self.value_set.uri: given})
        self.assertEqual(reference.resolve_valueset_version(VALUE_SET), self.value_set_versions['2.0.0'])

    def test_without_the_rules_it_is_not_applied(self):
        for evaluation in (OFF, None):
            with self.subTest(evaluation=evaluation):
                self.assertEqual(
                    self.expand(evaluation, **{'default-valueset-version': f'{VALUE_SET}|1.0.0'}), {'code2'})

    def test_the_api_accepts_it_only_under_the_rules(self):
        parameters = {'default-valueset-version': f'{VALUE_SET}|1.0.0'}
        self.assertEqual(ExpansionParameters.get_unsupported_keys(parameters), ['default-valueset-version'])
        with self.assertRaises(Exception):
            ExpansionParametersValidationMixin.validate_parameters(parameters)

        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertEqual(ExpansionParameters.get_unsupported_keys(parameters), [])
        self.assertEqual(ExpansionParametersValidationMixin.validate_parameters(parameters), parameters)
        self.assertEqual(ExpansionParameters.get_unsupported_keys({'nope': 1}), ['nope'])
