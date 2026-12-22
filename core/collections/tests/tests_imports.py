"""
Tests for how an expansion evaluated under FHIR's rules reads the value sets it imports (ValueSetImports): an
imported value set's default expansion read as it is only when the expansion's version parameters and the evaluation's
own content leave it as it was, and evaluated again otherwise, without being kept; and a value set that leads back to
itself refused. Each is checked with the rules on, and with them off, where an expansion reads the default expansion as
it always has. The code system is the HL7 Terminology Ecosystem IG's version case: 1.0.0 has code1 and code2, 1.2.0
adds code3. The imported value set includes the whole code system, and its stored expansion holds code1 only, so what
an outer expansion holds tells whether it was read (code1) or evaluated again.
"""
from unittest.mock import patch

from django.db import transaction

from core.collections.constants import (
    EXPANSION_FHIR_RULES_TOGGLE, REFERENCE_VALUESET_LOOP, VERSION_CHECK_FAILED_TYPE, VERSION_EXPANSION_LOCK)
from core.collections.evaluation import ExpansionEvaluation
from core.collections.health import ExpansionHealth
from core.collections.models import ValueSetImports
from core.collections.models import ImportedValueSet
from core.collections.models import Collection, CollectionReference, ConceptMembership, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.collections.tests.tests_version_rules import VersionRulesTestMixin, CODE_SYSTEM, set_toggle
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.mappings.tests.factories import MappingFactory
from core.sources.constants import CONTENT_TYPE_SUPPLEMENT
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.users.models import UserProfile

VALUE_SET = 'http://example.org/ValueSet/imported'
OTHER_SYSTEM = 'http://example.org/CodeSystem/other'


def on():
    return ExpansionEvaluation(fhir_rules=True)


def off():
    return ExpansionEvaluation(fhir_rules=False)


class CarryingEvaluation(ExpansionEvaluation):
    """FHIR's rules, with content of its own at the URLs given, as a request that carries them has"""

    def __init__(self, *urls):
        super().__init__(fhir_rules=True)
        self.urls = set(urls)

    def has_own(self, klass, url):
        return url in self.urls


class ImportsTestMixin(VersionRulesTestMixin):
    def setUp(self):
        super().setUp()
        self.organization = self.source.organization

    def value_set(  # pylint: disable=too-many-arguments
            self, url=None, references=(), members=(), explicit=(), evaluated=(), collections=(), **kwargs):
        """A value set with these references and a stored default expansion holding `members` (codes, as their
        latest versions), which recorded these source versions and collection versions"""
        value_set = OrganizationCollectionFactory(organization=self.organization, canonical_url=url, **kwargs)
        for reference in references:
            CollectionReference(
                collection=value_set, expression=reference.get('system') or reference['valueset'][0],
                **reference).save()
        expansion = ExpansionFactory(collection_version=value_set, mnemonic='e1')
        expansion.concepts.add(*[self.concepts[code].get_latest_version() for code in members])
        expansion.explicit_source_versions.add(*explicit)
        expansion.evaluated_source_versions.add(*evaluated)
        expansion.evaluated_collection_versions.add(*collections)
        value_set.expansion_uri = expansion.uri
        value_set.save()
        return value_set

    def imported(self, **kwargs):
        """The IG's stale import: the whole code system, its stored expansion made from 1.0.0 holding code1 only"""
        return self.value_set(
            VALUE_SET, [{'system': CODE_SYSTEM}], ['code1'], **{'evaluated': [self.v100], **kwargs})

    def import_reference(self, valueset=VALUE_SET, collection=None, include=True, **kwargs):
        reference = CollectionReference(
            collection=collection or self.collection, expression=valueset, valueset=[valueset], include=include,
            **kwargs)
        reference.save()
        return reference

    def build(self, evaluation=None, expansion=None, **parameters):
        """The codes the expansion holds once rebuilt with exactly these parameters under the evaluation"""
        expansion = expansion or self.expansion
        expansion.parameters = parameters
        expansion.save()
        expansion.add_references(
            expansion.collection_version.references.all(), index=False, is_adding_all=True, force_reevaluate=True,
            evaluation=evaluation)
        return set(expansion.concepts.values_list('mnemonic', flat=True))


class ParametersReachImportsTest(ImportsTestMixin, OCLTestCase):
    def setUp(self):
        super().setUp()
        self.value_set_version = self.imported()
        self.import_reference()

    def test_without_parameters_the_stored_expansion_is_read(self):
        self.assertEqual(self.build(on()), {'code1'})
        self.assertEqual(self.build(off()), {'code1'})

    def test_a_supplement_that_applies_to_a_version_it_used_evaluates_it_again(self):
        """A filter on a property a supplement declares reads its values, which the stored expansion, built without
        them, didn't: one named by the request, or declared by the imported version, that applies to a source version
        the stored expansion used evaluates it again; one of another code system doesn't"""
        supplement = 'http://example.org/CodeSystem/supplement'
        head = OrganizationSourceFactory(
            organization=self.organization, canonical_url=supplement, content_type=CONTENT_TYPE_SUPPLEMENT,
            supplements=CODE_SYSTEM)
        OrganizationSourceFactory(
            mnemonic=head.mnemonic, organization=self.organization, version='1', released=True,
            canonical_url=supplement, content_type=CONTENT_TYPE_SUPPLEMENT, supplements=CODE_SYSTEM)
        other = OrganizationSourceFactory(
            organization=self.organization, canonical_url=f'{supplement}-other', content_type=CONTENT_TYPE_SUPPLEMENT,
            supplements=OTHER_SYSTEM)
        OrganizationSourceFactory(
            mnemonic=other.mnemonic, organization=self.organization, version='1', released=True,
            canonical_url=f'{supplement}-other', content_type=CONTENT_TYPE_SUPPLEMENT, supplements=OTHER_SYSTEM)

        self.assertEqual(self.build(ExpansionEvaluation(fhir_rules=True, supplements=[f'{supplement}-other'])),
                         {'code1'})
        self.assertNotEqual(self.build(ExpansionEvaluation(fhir_rules=True, supplements=[supplement])), {'code1'})
        self.value_set_version.declared_supplements = [supplement]
        self.value_set_version.save()
        self.assertNotEqual(self.build(on()), {'code1'})
        self.assertEqual(self.build(off()), {'code1'})  # OCL's own rules read it as it always has

        # and so when it recorded no version: what its references resolve to is what it used
        self.value_set_version.expansion.evaluated_source_versions.clear()
        self.assertNotEqual(self.build(on()), {'code1'})
        self.value_set_version.declared_supplements = [f'{supplement}-other']
        self.value_set_version.save()
        self.assertEqual(self.build(on()), {'code1'})

    def test_system_version_naming_another_version_evaluates_it_again(self):
        """The IG's vs-expand-stale-import: the import's own expansion doesn't count"""
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.0.0'}), {'code1'})
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.0.x'}), {'code1'})
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.x'}), {'code1', 'code2', 'code3'})

    def test_force_system_version_naming_another_version_evaluates_it_again(self):
        """The IG's vs-expand-stale-import-force"""
        self.assertEqual(
            self.build(on(), **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})
        self.assertEqual(self.build(on(), **{'force-system-version': f'{CODE_SYSTEM}|1.0.0'}), {'code1'})

    def test_force_reaches_a_version_the_import_names(self):
        CollectionReference.objects.filter(collection=self.value_set_version).update(version='1.0.0')
        expansion = self.value_set_version.expansion
        expansion.evaluated_source_versions.clear()
        expansion.explicit_source_versions.add(self.v100)
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1'})
        self.assertEqual(
            self.build(on(), **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})

    def test_check_system_version_supplies_the_version_when_nothing_else_does(self):
        self.assertEqual(
            self.build(on(), **{'check-system-version': f'{CODE_SYSTEM}|1.2.x'}), {'code1', 'code2', 'code3'})
        self.assertEqual(self.expansion.unresolved_repo_versions, [])
        self.assertEqual(self.build(on(), **{'check-system-version': f'{CODE_SYSTEM}|1.0.x'}), {'code1'})

    def test_a_failed_check_in_an_import_is_recorded_through_it(self):
        CollectionReference.objects.filter(collection=self.value_set_version).update(version='1.0.0')
        expansion = self.value_set_version.expansion
        expansion.evaluated_source_versions.clear()
        expansion.explicit_source_versions.add(self.v100)
        self.assertEqual(self.build(on(), **{'check-system-version': f'{CODE_SYSTEM}|1.2.x'}), {'code1', 'code2'})
        entries = self.expansion.unresolved_repo_versions
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['type'], VERSION_CHECK_FAILED_TYPE)
        self.assertEqual(entries[0]['via'], VALUE_SET)
        self.assertEqual(entries[0]['version'], '1.0.0')
        self.assertEqual(entries[0]['version_id'], self.v100.id)  # the version the import used, by its id
        read, = self.expansion.get_unresolved_repo_versions_for(None)
        self.assertEqual(read, {key: value for key, value in entries[0].items()
                                if key not in ('version_id', 'via_versions')})
        health = ExpansionHealth(self.expansion).compute()
        self.assertIn('version_check_failed', [reason['code'] for reason in health['reasons']])

    def test_a_parameter_naming_no_version_in_an_import_is_recorded_through_it(self):
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|9.0.0'}), set())
        self.assertEqual(self.expansion.unresolved_repo_versions, [{
            'url': CODE_SYSTEM, 'namespace': None, 'version': None, 'type': 'reference.system',
            'parameter': f'{CODE_SYSTEM}|9.0.0', 'via': VALUE_SET, 'via_path': [[VALUE_SET, None]],
            'via_versions': [self.value_set_version.id]}])

    def test_what_came_through_an_import_is_named_only_to_a_reader_who_can_view_it(self):
        self.build(on(), **{'system-version': f'{CODE_SYSTEM}|9.0.0'})
        entry = dict(self.expansion.unresolved_repo_versions[0])
        entry.pop('via_versions')
        self.assertEqual(self.expansion.get_unresolved_repo_versions_for(None), [entry])
        Collection.objects.filter(id=self.value_set_version.id).update(public_access=ACCESS_TYPE_NONE)
        self.assertEqual(
            self.expansion.get_unresolved_repo_versions_for(None), [{'type': 'reference.system', 'via': VALUE_SET}])
        admin = UserProfile.objects.get(username='ocladmin')
        self.assertEqual(self.expansion.get_unresolved_repo_versions_for(admin), [entry])

    def test_default_valueset_version_naming_no_version_in_an_import_is_recorded_through_it(self):
        inner_url = 'http://example.org/ValueSet/inner'
        inner = self.value_set(inner_url, [{'system': CODE_SYSTEM}], ['code2'])
        CollectionReference(collection=self.value_set_version, expression=inner_url, valueset=[inner_url]).save()
        self.value_set_version.expansion.evaluated_collection_versions.add(inner)
        self.assertEqual(self.build(on()), {'code1', 'code2'})
        self.build(on(), **{'default-valueset-version': f'{inner_url}|9.9.9'})
        self.assertIn({
            'url': inner_url, 'namespace': None, 'type': 'reference.valueset',
            'parameter': f'{inner_url}|9.9.9', 'via': VALUE_SET, 'via_path': [[VALUE_SET, None]],
            'via_versions': [self.value_set_version.id]
        }, self.expansion.unresolved_repo_versions)

    def test_what_came_through_two_imports_is_named_only_to_a_reader_who_can_view_both(self):
        middle_url = 'http://example.org/ValueSet/middle'
        middle = self.value_set(middle_url, [{'valueset': [VALUE_SET]}], ['code1'], collections=[
            self.value_set_version])
        CollectionReference.objects.filter(collection=self.collection).update(
            expression=middle_url, valueset=[middle_url])
        self.build(on(), **{'system-version': f'{CODE_SYSTEM}|9.0.0'})
        entry = dict(self.expansion.unresolved_repo_versions[0])
        self.assertEqual(entry['via_path'], [[middle_url, None], [VALUE_SET, None]])
        self.assertEqual(entry.pop('via_versions'), [middle.id, self.value_set_version.id])
        self.assertEqual(self.expansion.get_unresolved_repo_versions_for(None), [entry])
        Collection.objects.filter(id=self.value_set_version.id).update(public_access=ACCESS_TYPE_NONE)
        self.assertEqual(
            self.expansion.get_unresolved_repo_versions_for(None), [{'type': 'reference.system', 'via': middle_url}])

    def test_the_versions_an_import_came_by_are_what_a_reader_must_view(self):
        """Not what its URL names now: another, public, release of it"""
        self.build(on(), **{'system-version': f'{CODE_SYSTEM}|9.0.0'})
        OrganizationCollectionFactory(
            mnemonic=self.value_set_version.mnemonic, organization=self.organization, version='2.0.0',
            released=True, canonical_url=VALUE_SET)
        Collection.objects.filter(id=self.value_set_version.id).update(public_access=ACCESS_TYPE_NONE)
        self.assertEqual(
            self.expansion.get_unresolved_repo_versions_for(None), [{'type': 'reference.system', 'via': VALUE_SET}])
        entries = [{**entry, 'via_versions': [0]} for entry in self.expansion.unresolved_repo_versions]
        self.expansion.unresolved_repo_versions = entries  # a version on the route that no longer exists
        self.assertEqual(
            self.expansion.get_unresolved_repo_versions_for(None), [{'type': 'reference.system', 'via': VALUE_SET}])

    def test_a_version_recorded_as_named_is_asked_of_system_version_too(self):
        """An expansion built before OCL told apart named and chosen versions recorded both as named"""
        expansion = self.value_set_version.expansion
        expansion.evaluated_source_versions.clear()
        expansion.explicit_source_versions.add(self.v100)
        self.assertEqual(self.build(on()), {'code1'})
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})

    def test_what_a_carried_import_built_under_the_request_found_is_recorded_through_it(self):
        CollectionReference.objects.filter(collection=self.value_set_version).update(version='1.0.0')
        evaluation = on()
        parameters = {'check-system-version': f'{CODE_SYSTEM}|1.2.x'}
        with evaluation.at_request_time(30):
            built = Expansion.build_at_request_time(self.value_set_version, evaluation, parameters)
            self.assertEqual([entry['type'] for entry in built.unresolved_repo_versions], [VERSION_CHECK_FAILED_TYPE])
            Collection.objects.filter(id=self.value_set_version.id).update(expansion_uri=built.uri)
            expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
            self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'code1', 'code2'})
            self.assertEqual(
                [(entry['type'], entry['via']) for entry in expansion.unresolved_repo_versions],
                [(VERSION_CHECK_FAILED_TYPE, VALUE_SET)])

    def test_recorded_entries_follow_the_reference_that_imports(self):
        self.build(on(), **{'system-version': f'{CODE_SYSTEM}|9.0.0'})
        other = CollectionReference(collection=self.collection, expression=CODE_SYSTEM, system=CODE_SYSTEM)
        other.save()
        self.collection.remove_references(CollectionReference.objects.filter(id=other.id))
        self.expansion.drop_unresolved_entries_of_deleted_references()
        self.assertEqual(len(self.expansion.unresolved_repo_versions), 1)  # deleting another reference keeps them

        self.expansion.parameters = {'system-version': f'{CODE_SYSTEM}|1.2.0'}
        self.expansion.save()
        self.expansion.add_references(self.collection.references.all(), index=False, evaluation=on())
        self.assertEqual(self.expansion.unresolved_repo_versions, [])  # evaluated again: replaced

        self.build(on(), **{'system-version': f'{CODE_SYSTEM}|9.0.0'})
        self.collection.remove_references(self.collection.references.all())
        self.expansion.drop_unresolved_entries_of_deleted_references()
        self.assertEqual(self.expansion.unresolved_repo_versions, [])  # deleting the import's reference drops them

    def test_without_the_rules_parameters_do_not_reach_imports(self):
        for evaluation in (off(), None):
            for name in ('system-version', 'force-system-version', 'check-system-version'):
                with self.subTest(evaluation=evaluation, name=name):
                    self.assertEqual(self.build(evaluation, **{name: f'{CODE_SYSTEM}|1.2.0'}), {'code1'})
                    self.assertEqual(self.expansion.unresolved_repo_versions, [])

    def test_the_toggle_decides_for_the_api(self):
        parameters = {'system-version': f'{CODE_SYSTEM}|1.2.0'}
        self.assertEqual(self.build(None, **parameters), {'code1'})
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertEqual(self.build(None, **parameters), {'code1', 'code2', 'code3'})

    def test_an_import_evaluated_again_is_not_kept(self):
        expansions = set(Expansion.objects.values_list('id', flat=True))
        references = set(CollectionReference.objects.values_list('id', flat=True))
        self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'})
        self.assertEqual(set(Expansion.objects.values_list('id', flat=True)), expansions)
        self.assertEqual(set(CollectionReference.objects.values_list('id', flat=True)), references)
        stored = self.value_set_version.expansion
        self.assertEqual(set(stored.concepts.values_list('mnemonic', flat=True)), {'code1'})
        self.assertEqual(stored.parameters, {})

    def test_an_intersection_with_a_system_asks_the_import_by_version(self):
        """Versions kept apart: the import holds a candidate when its include, evaluated in that version, selects it"""
        CollectionReference.objects.filter(collection=self.collection).update(system=CODE_SYSTEM)
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.0.0'}), {'code1', 'code2'})
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})

    def test_an_exclusion_reads_an_import_evaluated_again_by_its_memberships(self):
        """The import names 1.0.0; force-system-version fixes it at 1.2.0, where it then holds all three"""
        CollectionReference.objects.filter(collection=self.value_set_version).update(version='1.0.0')
        expansion = self.value_set_version.expansion
        expansion.evaluated_source_versions.clear()
        expansion.explicit_source_versions.add(self.v100)
        CollectionReference(collection=self.collection, expression=CODE_SYSTEM, system=CODE_SYSTEM).save()
        CollectionReference.objects.filter(collection=self.collection, valueset__isnull=False).update(include=False)
        self.assertEqual(self.build(on()), {'code2', 'code3'})  # stored: code1, from 1.0.0 only
        self.assertEqual(self.build(on(), **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'}), set())

    def test_a_stored_build_evaluates_a_private_import_again_as_its_collections_owner(self):
        """Outside a request an import evaluated again is evaluated as the stored build is, for what its collections'
        owner, the organization, can view, though its references have no creator; at request time, for the caller"""
        Source.objects.filter(id__in=[self.source.id, self.v100.id, self.v120.id]).update(
            public_access=ACCESS_TYPE_NONE)
        Collection.objects.filter(id=self.value_set_version.id).update(public_access=ACCESS_TYPE_NONE)
        self.assertFalse(CollectionReference.objects.filter(
            collection__in=[self.value_set_version, self.collection], created_by__isnull=False).exists())
        system_version = {'system-version': f'{CODE_SYSTEM}|1.2.0'}
        self.assertEqual(self.build(on(), **system_version), {'code1', 'code2', 'code3'})
        with ExpansionEvaluation(fhir_rules=True).at_request_time(30) as evaluation:
            expansion = Expansion.build_at_request_time(self.collection, evaluation, system_version)
            self.assertEqual(expansion.concepts.count(), 0)

    def test_a_request_time_build_keeps_a_lock_its_caller_cannot_view(self):
        """Its lock is a release the caller can't view: that's the release its reference is evaluated in, answered as
        not found, never the newer one the caller can view. The lock stays recorded, so what replays its references
        later keeps it too; FHIR leaves out what its caller isn't shown when it answers"""
        Source.objects.filter(id=self.v100.id).update(public_access=ACCESS_TYPE_NONE)
        evaluation = on()
        with evaluation.at_request_time(30):
            built = Expansion.build_at_request_time(
                self.value_set_version, evaluation, {}, locks_of=self.value_set_version.expansion)
            self.assertEqual(set(built.concepts.values_list('mnemonic', flat=True)), set())
            self.assertIn(self.v100.id, set(built.evaluated_source_versions.values_list('id', flat=True)))

    def test_at_request_time_the_import_lasts_as_long_as_the_evaluation(self):
        evaluation = on()
        expansions = Expansion.objects.count()
        with evaluation.at_request_time(30):
            expansion = Expansion.build_at_request_time(
                self.collection, evaluation, {'system-version': f'{CODE_SYSTEM}|1.2.0'})
            self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'code1', 'code2', 'code3'})
            self.assertEqual(len(evaluation.imports), 1)
            again = Expansion.build_at_request_time(
                self.collection, evaluation, {'system-version': f'{CODE_SYSTEM}|1.2.0'})
            self.assertEqual(set(again.concepts.values_list('mnemonic', flat=True)), {'code1', 'code2', 'code3'})
            self.assertEqual(len(evaluation.imports), 1)  # evaluated once for both
        self.assertEqual(Expansion.objects.count(), expansions)

    def test_a_build_evaluates_a_private_import_again_as_its_importer_s_owner_views_it(self):
        """Not at request time: the import, private, is evaluated again in a rollback that answers no caller, so the
        importing collection's owner, its organization, is who views what it finds; its references have no creator"""
        Collection.objects.filter(id=self.value_set_version.id).update(public_access=ACCESS_TYPE_NONE)
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})

    def test_at_request_time_an_import_is_kept_for_the_codes_it_is_narrowed_to(self):
        """One evaluated narrowed to some codes isn't what an expansion narrowed to others, or to none, reads"""
        evaluation = on()
        parameters = {'system-version': f'{CODE_SYSTEM}|1.2.0'}
        with evaluation.at_request_time(30):
            for codes in ({'code2'}, {'code3'}, None):
                with evaluation.narrowed_to(codes):
                    expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
                self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)),
                                 codes or {'code1', 'code2', 'code3'})
            self.assertEqual(len(evaluation.imports), 3)

    def test_one_built_under_the_evaluation_with_the_same_parameters_is_read(self):
        """A carried value set's expansion, built at request time under the request's parameters"""
        evaluation = on()
        parameters = {'system-version': f'{CODE_SYSTEM}|1.2.0'}
        with evaluation.at_request_time(30):
            built = Expansion.build_at_request_time(self.value_set_version, evaluation, parameters)
            # what it holds tells it was read: its members, and its memberships by version
            built.concepts.set([self.concepts['code2'].get_latest_version()])
            ConceptMembership.objects.filter(expansion_id=built.id).exclude(concept__mnemonic='code2').delete()
            Collection.objects.filter(id=self.value_set_version.id).update(expansion_uri=built.uri)
            expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
            self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'code2'})
            expansion = Expansion.build_at_request_time(
                self.collection, evaluation, {'system-version': f'{CODE_SYSTEM}|1.0.0'})
            self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'code1', 'code2'})

    def test_one_built_under_another_narrowing_is_evaluated_again(self):
        """A carried value set's expansion built narrowed to code2 isn't what its importer, narrowed to code3, reads"""
        evaluation = on()
        parameters = {'system-version': f'{CODE_SYSTEM}|1.2.0'}
        with evaluation.at_request_time(30):
            with evaluation.narrowed_to({'code2'}):
                built = Expansion.build_at_request_time(self.value_set_version, evaluation, parameters)
            self.assertEqual(set(built.concepts.values_list('mnemonic', flat=True)), {'code2'})
            Collection.objects.filter(id=self.value_set_version.id).update(expansion_uri=built.uri)
            with evaluation.narrowed_to({'code3'}):
                expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
            self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'code3'})
            with evaluation.narrowed_to({'code2'}):
                expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
            self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), {'code2'})



class NarrowedCascadeTest(ImportsTestMixin, OCLTestCase):
    def test_a_cascade_through_an_import_evaluated_again_starts_from_all_it_holds(self):
        """The import, stale, is evaluated again under system-version 1.2.0, where it holds code1. The reference selects
        code1 through it and cascades to code3, which code1's mapping reaches. Narrowed to code3, the import is still
        evaluated whole for the cascade, so code3 is reached"""
        self.value_set(VALUE_SET, [{'system': CODE_SYSTEM, 'code': 'code1'}], ['code1'], evaluated=[self.v100])
        mapping = MappingFactory(from_concept=self.concepts['code1'], to_concept=self.concepts['code3'],
                                 parent=self.source)
        mapping.get_latest_version().sources.add(self.v120)
        self.import_reference(system=CODE_SYSTEM, cascade='sourcetoconcepts')
        evaluation = on()
        parameters = {'system-version': f'{CODE_SYSTEM}|1.2.0'}
        narrowings = []
        original = ValueSetImports.evaluate

        def evaluate(imports, version):
            narrowings.append(imports.evaluation.codes)
            return original(imports, version)

        with evaluation.at_request_time(30), patch.object(ValueSetImports, 'evaluate', evaluate):
            for codes, members in ((None, {'code1', 'code3'}), ({'code3'}, {'code3'}), ({'code1'}, {'code1'})):
                with self.subTest(codes=codes):
                    with evaluation.narrowed_to(codes):
                        expansion = Expansion.build_at_request_time(self.collection, evaluation, parameters)
                    self.assertEqual(set(expansion.concepts.values_list('mnemonic', flat=True)), members)
        self.assertTrue(narrowings)
        self.assertEqual(narrowings, [None] * len(narrowings))  # the import, read for the cascade, is never narrowed


class ReadAsItIsTest(ImportsTestMixin, OCLTestCase):
    """The other conditions for reading an import's default expansion as it is"""

    def test_its_locks_stay_for_what_the_parameters_do_not_name(self):
        other = OrganizationSourceFactory(organization=self.organization, canonical_url=OTHER_SYSTEM)
        concept = ConceptFactory(parent=other, mnemonic='other1')
        self.concepts['other1'] = concept
        newer = ConceptFactory(parent=other, mnemonic='other2')
        locked = OrganizationSourceFactory(
            mnemonic=other.mnemonic, organization=self.organization, version='v1', released=True,
            canonical_url=OTHER_SYSTEM)
        concept.get_latest_version().sources.add(locked)
        latest = OrganizationSourceFactory(
            mnemonic=other.mnemonic, organization=self.organization, version='v2', released=True,
            canonical_url=OTHER_SYSTEM)
        concept.get_latest_version().sources.add(latest)
        newer.get_latest_version().sources.add(latest)
        self.value_set(
            VALUE_SET, [{'system': CODE_SYSTEM}, {'system': OTHER_SYSTEM}], ['code1'],
            evaluated=[self.v100, locked])
        self.import_reference()
        self.assertEqual(
            self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3', 'other1'})

    def test_one_that_used_two_versions_of_a_source_is_evaluated_again(self):
        self.value_set(
            VALUE_SET, [{'system': CODE_SYSTEM, 'version': '1.0.0'}, {'system': CODE_SYSTEM, 'version': '1.2.0'}],
            ['code1'], explicit=[self.v100, self.v120])
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1', 'code2', 'code3'})
        self.assertEqual(self.build(off()), {'code1'})

    def test_one_that_kept_two_versions_of_a_source_apart_is_read_as_it_is(self):
        value_set = self.value_set(
            VALUE_SET, [{'system': CODE_SYSTEM, 'version': '1.0.0'}, {'system': CODE_SYSTEM, 'version': '1.2.0'}],
            ['code1'], explicit=[self.v100, self.v120])
        stored = value_set.expansion
        Expansion.objects.filter(id=stored.id).update(versions_apart=True)
        ConceptMembership.objects.create(
            expansion=stored, concept=self.concepts['code1'].get_latest_version(), source_version=self.v100)
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1'})

    def test_one_that_kept_two_versions_apart_is_evaluated_again_when_a_parameter_moves_one(self):
        """force-system-version names 1.2.0, which it recorded, but its reference to 1.0.0 moves to it too"""
        value_set = self.value_set(
            VALUE_SET, [{'system': CODE_SYSTEM, 'version': '1.0.0'}, {'system': CODE_SYSTEM, 'version': '1.2.0'}],
            ['code1', 'code3'], explicit=[self.v100, self.v120])
        stored = value_set.expansion
        Expansion.objects.filter(id=stored.id).update(versions_apart=True)
        for code, version in (('code1', self.v100), ('code3', self.v120)):
            ConceptMembership.objects.create(
                expansion=stored, concept=self.concepts[code].get_latest_version(), source_version=version)
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1', 'code3'})
        self.assertEqual(
            self.build(on(), **{'force-system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})

    def test_a_version_recorded_both_as_named_and_as_chosen_is_one(self):
        self.value_set(
            VALUE_SET, [{'system': CODE_SYSTEM}, {'system': CODE_SYSTEM, 'version': '1.0.0'}], ['code1'],
            explicit=[self.v100], evaluated=[self.v100])
        self.import_reference()
        self.assertEqual(self.build(on(), **{'check-system-version': f'{CODE_SYSTEM}|1.0.x'}), {'code1'})

    def test_one_whose_own_force_system_version_may_have_moved_a_reference_is_evaluated_again(self):
        value_set = self.imported()
        expansion = value_set.expansion
        expansion.parameters = {'force-system-version': f'{CODE_SYSTEM}|1.0.0'}
        expansion.save()
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1'})
        self.assertEqual(self.build(on(), **{'check-system-version': f'{CODE_SYSTEM}|1.0.x'}), {'code1', 'code2'})

    def test_its_own_force_system_version_for_another_code_system_changes_nothing(self):
        stored = self.imported().expansion
        stored.parameters = {'force-system-version': f'{OTHER_SYSTEM}|1.x'}
        stored.save()
        self.import_reference()
        self.assertEqual(self.build(on(), **{'check-system-version': f'{CODE_SYSTEM}|1.0.x'}), {'code1'})

    def test_one_using_a_url_the_evaluation_has_content_of_its_own_for_is_evaluated_again(self):
        self.imported()
        self.import_reference()
        self.assertEqual(self.build(CarryingEvaluation('http://example.org/elsewhere')), {'code1'})
        # evaluated again from its locks (1.0.0): a request's own content at that URL would be another repository
        self.assertEqual(self.build(CarryingEvaluation(CODE_SYSTEM)), {'code1', 'code2'})

    def test_the_url_its_reference_names_is_asked_not_the_one_its_release_holds(self):
        renamed = 'http://example.org/CodeSystem/renamed'
        Source.objects.filter(id=self.source.id).update(canonical_url=renamed)
        self.value_set(VALUE_SET, [{'system': renamed}], ['code1'], evaluated=[self.v100])
        self.import_reference()
        self.assertEqual(self.build(CarryingEvaluation(CODE_SYSTEM)), {'code1'})
        self.assertEqual(self.build(CarryingEvaluation(renamed)), {'code1', 'code2'})

    def test_one_that_read_other_value_sets_is_always_evaluated_again(self):
        """What they held when it read them isn't recorded"""
        inner_url = 'http://example.org/ValueSet/inner'
        inner = self.value_set(inner_url, [{'system': CODE_SYSTEM}], ['code3'], evaluated=[self.v120])
        self.value_set(VALUE_SET, [{'valueset': [inner_url]}], ['code1'], collections=[inner])
        self.import_reference()
        self.assertEqual(self.build(on()), {'code3'})
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code3'})
        self.assertEqual(self.build(off()), {'code1'})

    def test_one_that_could_not_resolve_what_the_evaluation_now_can_is_evaluated_again(self):
        value_set = self.imported()
        expansion = value_set.expansion
        expansion.unresolved_repo_versions = [
            {'url': OTHER_SYSTEM, 'namespace': None, 'version': None, 'type': 'reference.system'}]
        expansion.save()
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1'})
        self.assertEqual(self.build(CarryingEvaluation(OTHER_SYSTEM)), {'code1', 'code2'})

        expansion.unresolved_repo_versions = [
            {'url': CODE_SYSTEM, 'namespace': None, 'version': '7.0.0', 'type': 'reference.system'}]
        expansion.save()
        self.assertEqual(self.build(on(), **{'check-system-version': f'{CODE_SYSTEM}|1.0.x'}), {'code1', 'code2'})

    def test_one_whose_imports_changed_however_deep_is_evaluated_again(self):
        inner = self.value_set(
            'http://example.org/ValueSet/inner', [{'system': CODE_SYSTEM}], ['code1'], evaluated=[self.v100])
        self.value_set(
            VALUE_SET, [{'valueset': ['http://example.org/ValueSet/inner']}], ['code1'], collections=[inner])
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1'})
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})

    def test_default_valueset_version_reaches_an_import_it_chose(self):
        inner_url = 'http://example.org/ValueSet/inner'
        inner = self.value_set(inner_url, [{'system': CODE_SYSTEM, 'version': '1.0.0'}], ['code1'])
        older = OrganizationCollectionFactory(
            mnemonic=inner.mnemonic, organization=self.organization, version='1.0.0', released=True,
            canonical_url=inner_url)
        older_expansion = ExpansionFactory(collection_version=older, mnemonic='e1')
        older_expansion.concepts.add(self.concepts['code2'].get_latest_version())
        older.expansion_uri = older_expansion.uri
        older.save()
        newer = OrganizationCollectionFactory(
            mnemonic=inner.mnemonic, organization=self.organization, version='2.0.0', released=True,
            canonical_url=inner_url)
        newer_expansion = ExpansionFactory(collection_version=newer, mnemonic='e1')
        newer_expansion.concepts.add(self.concepts['code3'].get_latest_version())
        newer.expansion_uri = newer_expansion.uri
        newer.save()
        self.value_set(VALUE_SET, [{'valueset': [inner_url]}], ['code1'], collections=[newer])
        self.import_reference()
        self.assertEqual(self.build(on()), {'code3'})  # from its lock
        self.assertEqual(self.build(on(), **{'default-valueset-version': f'{inner_url}|1.0.0'}), {'code2'})
        self.assertEqual(self.build(on(), **{'default-valueset-version': f'{inner_url}|2.0.0'}), {'code3'})

    def test_stored_expansions_that_read_each_other_are_not_read_as_they_are(self):
        """Their members depend on which was built first"""
        first = self.value_set(VALUE_SET, [{'system': CODE_SYSTEM}], ['code1'], evaluated=[self.v120])
        second = self.value_set('http://example.org/ValueSet/second', [{'system': CODE_SYSTEM}], ['code1'])
        first.expansion.evaluated_collection_versions.add(second)
        second.expansion.evaluated_collection_versions.add(first)
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1', 'code2', 'code3'})
        self.assertEqual(self.build(off()), {'code1'})

    def test_an_expansion_built_from_anothers_locks(self):
        value_set = self.imported()
        stored = value_set.expansion
        stored.built_with = VERSION_EXPANSION_LOCK
        stored.save()
        evaluation = on()
        with evaluation.at_request_time(30):
            built = Expansion.build_at_request_time(value_set, evaluation, {}, locks_of=stored)
            self.assertEqual(built.built_with, VERSION_EXPANSION_LOCK)
            self.assertEqual(set(built.evaluated_source_versions.values_list('id', flat=True)), {self.v100.id})
            self.assertEqual(set(built.concepts.values_list('mnemonic', flat=True)), {'code1', 'code2'})
            self.assertIn(built.id, evaluation.built)
        self.assertEqual(evaluation.built, {})

    def test_a_locks_deleted_version_falls_back_in_every_value_set_below(self):
        """The lock's and an imported lock's version was deleted since: through a value set built without a lock too,
        the code system falls back to the version the innermost recorded"""
        lock = {'system-version': f'{CODE_SYSTEM}|9.0.0'}
        inner_url = 'http://example.org/ValueSet/inner'
        inner = self.value_set(inner_url, [{'system': CODE_SYSTEM}], ['code1'], evaluated=[self.v100])
        Expansion.objects.filter(id=inner.expansion.id).update(built_with=VERSION_EXPANSION_LOCK, parameters=lock)
        self.value_set(VALUE_SET, [{'valueset': [inner_url]}], ['code1'], collections=[inner])
        self.expansion.built_with = VERSION_EXPANSION_LOCK
        for url in (inner_url, VALUE_SET):
            with self.subTest(url), transaction.atomic():
                self.import_reference(url)
                self.assertEqual(self.build(on(), **lock), {'code1', 'code2'})
                transaction.set_rollback(True)

    def test_a_locks_version_that_never_existed_stays_unresolved_in_imports(self):
        """The lock's last build recorded that its entry left a reference of the imported value set unresolved"""
        lock = {'system-version': f'{CODE_SYSTEM}|9.0.0'}
        self.imported()
        self.import_reference()
        self.expansion.built_with = VERSION_EXPANSION_LOCK
        missed = {'url': CODE_SYSTEM, 'version': None, 'namespace': None, 'parameter': lock['system-version'],
                  'via': VALUE_SET}
        for entries in ([], [{**missed, 'type': 'reference.valueset'}]):  # a value set's parameter may read the same
            self.expansion.unresolved_repo_versions = entries
            self.assertEqual(self.build(on(), **lock), {'code1', 'code2'})
        self.expansion.unresolved_repo_versions = [{**missed, 'type': 'reference.system'}]
        for _ in range(2):  # and the rebuild records it again
            self.assertEqual(self.build(on(), **lock), set())

    def test_the_first_of_two_entries_that_read_alike_in_an_import_decides_whether_it_falls_back(self):
        value_set = self.imported()
        entries = ['http://example.org/a|9', 'http://example.org/b|9']
        for falls_back, expected in (({entries[0]}, {'same'}), ({entries[1]}, set())):
            imports = ValueSetImports(
                on(), self.collection, {'system-version': ','.join(entries)}, falls_back=falls_back)
            with patch.object(ValueSetImports, 'in_namespace', return_value='same'):
                self.assertEqual(imports.falls_back_in(value_set), expected)

    def test_parameters_come_ahead_of_the_imports_own(self):
        value_set = self.imported()
        expansion = value_set.expansion
        expansion.parameters = {'system-version': f'{CODE_SYSTEM}|1.0.0', 'activeOnly': True}
        expansion.save()
        imports = ValueSetImports(on(), self.collection, {'system-version': f'{CODE_SYSTEM}|1.2.0'})
        self.assertEqual(imports.parameters_for(value_set), {
            'system-version': f'{CODE_SYSTEM}|1.2.0,{CODE_SYSTEM}|1.0.0', 'activeOnly': True})
        self.import_reference()
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})

    def test_one_with_no_default_expansion_adds_nothing_as_before(self):
        value_set = self.imported()
        value_set.expansion_uri = None
        value_set.save()
        self.import_reference()
        for evaluation in (on(), off()):
            with self.subTest(evaluation=evaluation):
                self.assertEqual(self.build(evaluation, **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), set())
                self.assertEqual(self.expansion.unresolved_repo_versions, [{
                    'url': VALUE_SET, 'namespace': None, 'type': 'reference.valueset',
                    'reason': 'valueset_not_expanded'}])


class UnrecordedVersionsTest(ImportsTestMixin, OCLTestCase):
    """An import whose default expansion recorded no versions, as those OCL built before it recorded them: its
    references say whether it may be read as it is"""

    def test_one_whose_references_use_one_version_of_each_source_is_read_as_it_is(self):
        """Even when a newer release came out since"""
        self.value_set(VALUE_SET, [{'system': CODE_SYSTEM}], ['code1'])
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1'})
        self.release('1.3.0', 'code2')
        self.assertEqual(self.build(on()), {'code1'})

    def test_one_whose_references_use_two_versions_of_a_source_is_evaluated_again(self):
        for references in ([{'version': '1.0.0'}, {'version': '1.2.0'}], [{'version': '1.0.0'}, {'code': 'code3'}]):
            with self.subTest(references=references):
                Collection.objects.filter(canonical_url=VALUE_SET).update(canonical_url=None)
                self.value_set(VALUE_SET, [{'system': CODE_SYSTEM, **reference} for reference in references], ['code1'])
                self.collection.references.all().delete()
                self.import_reference()
                self.assertEqual(self.build(on()), {'code1', 'code2', 'code3'})
                self.assertEqual(self.build(off()), {'code1'})

    def test_it_is_decided_by_source(self):
        """As an expansion given a reference to another source once OCL recorded versions"""
        other = OrganizationSourceFactory(organization=self.organization, canonical_url=OTHER_SYSTEM)
        self.value_set(
            VALUE_SET, [{'system': OTHER_SYSTEM}, {'system': CODE_SYSTEM, 'version': '1.0.0'},
                        {'system': CODE_SYSTEM, 'version': '1.2.0'}], ['code1'], evaluated=[other])
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1', 'code2', 'code3'})

    def test_a_source_it_recorded_as_unresolved_is_not_one_it_recorded_nothing_about(self):
        """Whose releases were published since"""
        self.value_set(
            VALUE_SET, [{'system': CODE_SYSTEM, 'version': '1.0.0'}, {'system': OTHER_SYSTEM, 'version': '1'},
                        {'system': OTHER_SYSTEM, 'version': '2'}], ['code1'], explicit=[self.v100])
        Expansion.objects.filter(collection_version__canonical_url=VALUE_SET).update(unresolved_repo_versions=[
            {'type': 'reference.system', 'url': f'{OTHER_SYSTEM}|{version}', 'namespace': None}
            for version in ('1', '2')])
        other = OrganizationSourceFactory(organization=self.organization, canonical_url=OTHER_SYSTEM)
        for version in ('1', '2'):
            OrganizationSourceFactory(
                mnemonic=other.mnemonic, organization=self.organization, version=version, released=True,
                canonical_url=OTHER_SYSTEM)
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1'})

    def test_nothing_is_resolved_for_one_that_recorded_a_version_of_each_source(self):
        other = OrganizationSourceFactory(organization=self.organization, canonical_url=OTHER_SYSTEM)
        self.value_set(
            VALUE_SET, [{'system': CODE_SYSTEM}, {'system': OTHER_SYSTEM}], ['code1'], evaluated=[self.v100, other])
        self.import_reference()
        with patch.object(ImportedValueSet, 'resolve_references', autospec=True) as resolve_references:
            self.assertEqual(self.build(on()), {'code1'})
        resolve_references.assert_not_called()

    def test_an_empty_value_set_is_not_one_its_references_name(self):
        self.value_set(VALUE_SET, [{'system': CODE_SYSTEM, 'valueset': ['']}], ['code1'], evaluated=[self.v100])
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1'})

    def test_one_that_recorded_its_value_set_as_unresolved_is_read_as_it_is(self):
        inner_url = 'http://example.org/ValueSet/inner'
        expansion = self.value_set(VALUE_SET, [{'valueset': [inner_url]}], ['code3']).expansion
        expansion.unresolved_repo_versions = [{'type': 'reference.valueset', 'url': inner_url, 'namespace': None}]
        expansion.save()
        self.value_set(inner_url, [{'system': CODE_SYSTEM}], ['code1'])
        self.import_reference()
        self.assertEqual(self.build(on()), {'code3'})

    def test_one_that_read_a_value_set_is_evaluated_again(self):
        """So the version parameters reach what that one includes"""
        self.value_set('http://example.org/ValueSet/inner', [{'system': CODE_SYSTEM}], ['code1'])
        self.value_set(VALUE_SET, [{'system': None, 'valueset': ['http://example.org/ValueSet/inner']}], ['code3'])
        self.import_reference()
        self.assertEqual(self.build(on()), {'code1'})
        self.assertEqual(self.build(on(), **{'force-system-version': f'{CODE_SYSTEM}|1.0.0'}), {'code1', 'code2'})
        self.assertEqual(self.build(off()), {'code3'})


class VersionsApartTest(ImportsTestMixin, OCLTestCase):
    """Imports read by version (MemberVersions) under the expansion's version parameters"""

    def test_an_imports_references_evaluated_at_another_version_read_their_imports_under_the_parameters(self):
        """D includes the code system, C imports D, B intersects the code system with C, all stored from 1.2.0. The
        outer intersects 1.2.0 with B under system-version 1.0.0: code3, only in 1.2.0, could come only from stored
        expansions the parameters change"""
        urls = {name: f'http://example.org/ValueSet/{name}' for name in ('b', 'c', 'd')}
        every = ['code1', 'code2', 'code3']
        inner = self.value_set(urls['d'], [{'system': CODE_SYSTEM}], every, evaluated=[self.v120])
        middle = self.value_set(urls['c'], [{'valueset': [urls['d']]}], every, collections=[inner])
        self.value_set(
            urls['b'], [{'system': CODE_SYSTEM, 'valueset': [urls['c']]}], every, evaluated=[self.v120],
            collections=[middle])
        self.import_reference(urls['b'], system=CODE_SYSTEM, version='1.2.0')
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.0.0'}), {'code1', 'code2'})

    def test_one_version_read_two_ways_is_read_as_each_reference_needs(self):
        """B, whose own force-system-version is 1.0.0, intersects another code system with C; the outer then imports C
        directly under system-version 1.2.0. Reading C for B first doesn't decide what the direct import reads"""
        other = OrganizationSourceFactory(organization=self.organization, canonical_url=OTHER_SYSTEM)
        concept = ConceptFactory(parent=other, mnemonic='other1')
        release = OrganizationSourceFactory(
            mnemonic=other.mnemonic, organization=self.organization, version='v1', released=True,
            canonical_url=OTHER_SYSTEM)
        concept.get_latest_version().sources.add(release)
        urls = {name: f'http://example.org/ValueSet/{name}' for name in ('b', 'c')}
        imported = self.value_set(urls['c'], [{'system': CODE_SYSTEM}], ['code1', 'code2'], evaluated=[self.v100])
        importer = self.value_set(
            urls['b'], [{'system': OTHER_SYSTEM, 'valueset': [urls['c']]}], collections=[imported])
        expansion = importer.expansion
        expansion.parameters = {'force-system-version': f'{CODE_SYSTEM}|1.0.0'}
        expansion.save()
        self.import_reference(urls['b'], system=OTHER_SYSTEM, version='v1')
        self.import_reference(urls['c'])
        self.assertEqual(self.build(on(), **{'system-version': f'{CODE_SYSTEM}|1.2.0'}), {'code1', 'code2', 'code3'})


class LoopTest(ImportsTestMixin, OCLTestCase):
    """Value sets each with a stored default expansion holding code1"""

    def loop_entry(self, url):
        return {'url': url, 'namespace': None, 'type': 'reference.valueset', 'reason': REFERENCE_VALUESET_LOOP}

    def test_two_value_sets_that_import_each_other(self):
        """The IG's simple-expand-contained-circular, with stored value sets"""
        first = self.value_set('http://example.org/ValueSet/first', members=['code1'])
        second = self.value_set('http://example.org/ValueSet/second', members=['code1'])
        self.import_reference('http://example.org/ValueSet/second', collection=first)
        self.import_reference('http://example.org/ValueSet/first', collection=second)
        expansion = first.expansion
        self.assertEqual(self.build(on(), expansion=expansion), set())
        self.assertEqual(expansion.unresolved_repo_versions, [self.loop_entry('http://example.org/ValueSet/second')])
        self.assertEqual(expansion.get_unresolved_repo_versions_for(None), expansion.unresolved_repo_versions)
        health = ExpansionHealth(expansion).compute()
        reasons = {reason['code']: reason['count'] for reason in health['reasons']}
        self.assertEqual(reasons.get('value_set_loop'), 1)
        self.assertNotIn('unresolved_references', reasons)

        self.assertEqual(self.build(off(), expansion=expansion), {'code1'})  # as before: the stored one is read
        self.assertEqual(expansion.unresolved_repo_versions, [])

    def test_a_value_set_that_imports_itself(self):
        looping = self.value_set('http://example.org/ValueSet/self', members=['code1'])
        self.import_reference('http://example.org/ValueSet/self', collection=looping)
        self.assertEqual(self.build(on(), expansion=looping.expansion), set())
        self.assertEqual(
            looping.expansion.unresolved_repo_versions, [self.loop_entry('http://example.org/ValueSet/self')])

    def test_through_an_exclusion(self):
        """The IG's big-circle: the second excludes the first, which imports the second"""
        first = self.value_set('http://example.org/ValueSet/first', [{'system': CODE_SYSTEM}], members=['code1'])
        second = self.value_set('http://example.org/ValueSet/second', [{'system': CODE_SYSTEM}], members=['code1'])
        self.import_reference('http://example.org/ValueSet/second', collection=first)
        self.import_reference('http://example.org/ValueSet/first', collection=second, include=False)
        self.import_reference('http://example.org/ValueSet/first')
        self.assertEqual(self.build(on()), set())
        self.assertEqual(
            self.expansion.unresolved_repo_versions, [self.loop_entry('http://example.org/ValueSet/first')])

    def test_one_reached_by_two_routes_is_not_a_loop(self):
        self.value_set('http://example.org/ValueSet/shared', [{'system': CODE_SYSTEM}], members=['code1'])
        for name in ('left', 'right'):
            routed = self.value_set(f'http://example.org/ValueSet/{name}', members=['code1'])
            self.import_reference('http://example.org/ValueSet/shared', collection=routed)
            self.import_reference(f'http://example.org/ValueSet/{name}')
        self.assertEqual(self.build(on()), {'code1'})
        self.assertEqual(self.expansion.unresolved_repo_versions, [])

    def test_a_release_of_its_own_collection_that_does_not_lead_back_is_not_a_loop(self):
        head = self.value_set('http://example.org/ValueSet/own', members=['code1'])
        release = OrganizationCollectionFactory(
            mnemonic=head.mnemonic, organization=self.organization, version='1.0.0', released=True,
            canonical_url='http://example.org/ValueSet/own')
        expansion = ExpansionFactory(collection_version=release, mnemonic='e1')
        expansion.concepts.add(self.concepts['code2'].get_latest_version())
        release.expansion_uri = expansion.uri
        release.save()
        self.import_reference('http://example.org/ValueSet/own', collection=head)
        self.assertEqual(self.build(on(), expansion=head.expansion), {'code2'})
        self.assertEqual(head.expansion.unresolved_repo_versions, [])

    def test_an_expansion_reusing_saved_results_still_refuses_a_loop(self):
        first = self.value_set('http://example.org/ValueSet/first', members=['code1'])
        second = self.value_set('http://example.org/ValueSet/second', members=['code1'])
        self.import_reference('http://example.org/ValueSet/second', collection=first)
        self.import_reference('http://example.org/ValueSet/first', collection=second)
        reference = self.import_reference('http://example.org/ValueSet/first')
        reference.concepts.set([self.concepts['code1'].get_latest_version()])  # its saved results
        for evaluation, codes in ((off(), {'code1'}), (on(), set())):
            with self.subTest(evaluation=evaluation):
                self.expansion.concepts.clear()
                self.expansion.add_references([reference], index=False, attempt_reevaluate=False,
                                              evaluation=evaluation)
                self.assertEqual(set(self.expansion.concepts.values_list('mnemonic', flat=True)), codes)
        self.assertEqual(
            self.expansion.unresolved_repo_versions, [self.loop_entry('http://example.org/ValueSet/first')])

    def test_parameters_an_import_brings_decide_what_its_own_imports_name(self):
        """2.0.0 of the outer value set imports one whose default expansion pins it to 1.0.0 for what it imports"""
        outer_url, middle_url, inner_url = (
            f'http://example.org/ValueSet/{name}' for name in ('outer', 'middle', 'inner'))
        head = self.value_set(outer_url, members=['code1'])
        releases = {}
        for version, code in (('1.0.0', 'code2'), ('2.0.0', 'code3')):
            releases[version] = OrganizationCollectionFactory(
                mnemonic=head.mnemonic, organization=self.organization, version=version, released=True,
                canonical_url=outer_url)
            expansion = ExpansionFactory(collection_version=releases[version], mnemonic='e1')
            expansion.concepts.add(self.concepts[code].get_latest_version())
            releases[version].expansion_uri = expansion.uri
            releases[version].save()
        self.import_reference(middle_url, collection=releases['2.0.0'])
        middle = self.value_set(middle_url, members=['code1'])
        self.import_reference(inner_url, collection=middle)
        expansion = middle.expansion
        expansion.parameters = {'default-valueset-version': f'{outer_url}|1.0.0'}
        expansion.save()
        inner = self.value_set(inner_url, members=['code1'])
        self.import_reference(outer_url, collection=inner)
        self.import_reference(f'{outer_url}|2.0.0')
        imports = ValueSetImports(on(), self.collection, {})
        self.assertFalse(imports.leads_back(releases['2.0.0']))
        expansion.parameters = {}
        expansion.save()
        self.assertTrue(ValueSetImports(on(), self.collection, {}).leads_back(releases['2.0.0']))

    def test_a_loop_back_to_an_import_being_evaluated_again_is_one(self):
        """Its references, evaluated again inside it, are within its route: one leading back to it loops"""
        middle = self.value_set('http://example.org/ValueSet/middle', members=['code1'])
        back = self.value_set('http://example.org/ValueSet/back', members=['code1'])
        self.import_reference('http://example.org/ValueSet/middle', collection=back)
        imports = ValueSetImports(on(), self.collection, {})
        self.assertFalse(imports.leads_back(back))
        self.assertTrue(imports.inner(middle).leads_back(back))

    def test_an_import_that_reaches_a_loop_elsewhere_adds_nothing(self):
        first = self.value_set('http://example.org/ValueSet/first', members=['code1'])
        second = self.value_set('http://example.org/ValueSet/second', members=['code1'])
        self.import_reference('http://example.org/ValueSet/second', collection=first)
        self.import_reference('http://example.org/ValueSet/first', collection=second)
        self.import_reference('http://example.org/ValueSet/first')
        self.assertEqual(self.build(on()), set())
        self.assertEqual(
            self.expansion.unresolved_repo_versions, [self.loop_entry('http://example.org/ValueSet/first')])
        self.assertEqual(self.build(off()), {'code1'})


class AddingALoopTest(ImportsTestMixin, OCLTestCase):
    """Adding a reference whose import leads back to the collection version it's added to"""

    def setUp(self):
        super().setUp()
        self.first = self.value_set('http://example.org/ValueSet/first', members=['code1'])
        self.second = self.value_set('http://example.org/ValueSet/second', members=['code1'])
        self.import_reference('http://example.org/ValueSet/first', collection=self.second)

    def add(self):
        reference = CollectionReference(
            expression='http://example.org/ValueSet/second', valueset=['http://example.org/ValueSet/second'])
        return self.first.add_references([reference])

    def test_is_refused_under_the_rules(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        added, errors = self.add()
        self.assertEqual(added, [])
        self.assertEqual(errors, {'http://example.org/ValueSet/second': [
            f'The reference is not saved in collection {self.first.name}: value set '
            'http://example.org/ValueSet/second leads back to this collection version, directly or through others']})
        self.assertFalse(self.first.references.exists())

    def test_is_saved_without_them(self):
        added, errors = self.add()
        self.assertEqual(len(added), 1)
        self.assertEqual(errors, {})

    def test_one_reaching_a_loop_that_does_not_lead_back_is_saved(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.import_reference('http://example.org/ValueSet/second', collection=self.first)
        added, errors = self.collection.add_references([CollectionReference(
            expression='http://example.org/ValueSet/first', valueset=['http://example.org/ValueSet/first'])])
        self.assertEqual(len(added), 1)
        self.assertEqual(errors, {})

    def test_reaching_a_loop_with_parameters_of_its_own_ends(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.import_reference('http://example.org/ValueSet/second', collection=self.first)
        expansion = self.first.expansion
        expansion.parameters = {'system-version': f'{CODE_SYSTEM}|1.0.0'}
        expansion.save()
        added, errors = self.collection.add_references([CollectionReference(
            expression='http://example.org/ValueSet/first', valueset=['http://example.org/ValueSet/first'])])
        self.assertEqual((len(added), errors), (1, {}))

    def test_a_loop_elsewhere_is_walked_once_whatever_the_routes_to_it(self):
        below = ['http://example.org/ValueSet/first', 'http://example.org/ValueSet/second']
        self.import_reference('http://example.org/ValueSet/second', collection=self.first)  # first and second loop
        for level in range(8):
            urls = [f'http://example.org/ValueSet/level{level}-{side}' for side in ('left', 'right')]
            for url in urls:
                version = self.value_set(url, members=['code1'])
                for imported in below:
                    self.import_reference(imported, collection=version)
            below = urls
        evaluation = CountingEvaluation()
        top = Collection.objects.get(canonical_url=below[0])
        self.assertFalse(ValueSetImports(evaluation, self.collection, {}).leads_to(top, self.collection.id))
        self.assertLessEqual(evaluation.walked, 18)  # each of the 18 value sets once

    def test_a_route_with_other_parameters_is_walked_again(self):
        """Z imports A, then B; A imports B, and T, which B's default expansion pins to T's HEAD: Z reaches T's HEAD
        only through B, then A"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        urls = {name: f'http://example.org/ValueSet/{name}' for name in ('z', 'a', 'b', 't')}
        versions = {name: self.value_set(url, members=['code1']) for name, url in urls.items()}
        OrganizationCollectionFactory(
            mnemonic=versions['t'].mnemonic, organization=self.organization, version='1.0.0', released=True,
            canonical_url=urls['t'])
        for importer, imported in (('z', 'a'), ('z', 'b'), ('a', 'b'), ('a', 't'), ('b', 'a')):
            self.import_reference(urls[imported], collection=versions[importer])
        expansion = versions['b'].expansion
        expansion.parameters = {'default-valueset-version': f"{urls['t']}|HEAD"}
        expansion.save()
        added, errors = versions['t'].add_references(
            [CollectionReference(expression=urls['z'], valueset=[urls['z']])])
        self.assertEqual(added, [])
        self.assertIn(urls['z'], errors)

    def test_a_reference_with_no_value_set_never_asks(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        reference = CollectionReference(expression=CODE_SYSTEM, system=CODE_SYSTEM)
        self.assertIsNone(self.first.get_import_loop_errors(reference))

    def test_the_add_references_view_answers_why_one_adds_nothing(self):
        from core.collections.views import CollectionReferencesView
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.import_reference('http://example.org/ValueSet/second', collection=self.first)
        reference = self.import_reference('http://example.org/ValueSet/first')
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        items = CollectionReferencesView.get_unresolved_items(
            self.collection, [reference], {reference.id: REFERENCE_VALUESET_LOOP}, None)
        item = items['http://example.org/ValueSet/first']
        self.assertEqual(item['reason'], 'valueset_loop')
        self.assertEqual(item['repo_versions'], ['http://example.org/ValueSet/first'])
        self.assertIn('leads back', item['message'])


class CountingEvaluation(ExpansionEvaluation):
    """FHIR's rules, counting the versions a walk steps into"""
    walked = 0

    def __init__(self):
        super().__init__(fhir_rules=True)

    def check_deadline(self):
        self.walked += 1


class NamespacedEvaluation(ExpansionEvaluation):
    """FHIR's rules, with a canonical URL naming one repository in namespace 'a' and another in 'b', as two owners'
    URL registries can"""

    def __init__(self, repositories):
        super().__init__(fhir_rules=True)
        self.repositories = repositories

    def resolve(self, klass, url, namespace=None, version=None):
        if url in self.repositories:
            return self.repositories[url].get(namespace) or klass(), None
        return super().resolve(klass, url, namespace, version)


class VersionedNamespacedEvaluation(ExpansionEvaluation):
    """FHIR's rules, with a canonical URL naming, by namespace and version, the repo versions given"""

    def __init__(self, url, versions):
        super().__init__(fhir_rules=True)
        self.url, self.versions = url, versions  # {(namespace, version or None): repo version}

    def resolve(self, klass, url, namespace=None, version=None):
        if url == self.url:
            return self.versions.get((namespace, version)) or klass(), None
        return super().resolve(klass, url, namespace, version)


class NamespacesTest(ImportsTestMixin, OCLTestCase):
    def test_a_reference_in_its_own_namespace_is_ruled_as_it_names_its_code_system(self):
        """The canonical URL names repository A where the import's reference reads it, B where the importer does: the
        importer's check for A's 2.0, by its OCL path, is the one that reaches the reference pinning A's 1.0"""
        canonical = 'http://example.org/CodeSystem/shared'
        first = OrganizationSourceFactory(organization=self.organization, canonical_url=canonical)
        first_10, first_20 = (OrganizationSourceFactory(
            mnemonic=first.mnemonic, organization=self.organization, version=version, released=True,
            canonical_url=canonical) for version in ('1.0', '2.0'))
        second = OrganizationSourceFactory(canonical_url=canonical)
        second_10 = OrganizationSourceFactory(
            mnemonic=second.mnemonic, organization=second.organization, version='1.0', released=True,
            canonical_url=canonical)
        evaluation = VersionedNamespacedEvaluation(canonical, {
            ('a', None): first, ('a', '1.0'): first_10, ('a', '2.0'): first_20,
            ('b', None): second, ('b', '1.0'): second_10})
        value_set = self.value_set(VALUE_SET, [{'system': canonical, 'version': '1.0', 'namespace': 'a'}], ['code1'],
                                   explicit=[first_10])
        imports = ValueSetImports(evaluation, self.collection, {
            'check-system-version': f'{canonical}|1.0,{first.uri}|2.0'})
        imports.__dict__['namespace'] = 'b'
        imports.root._namespaces[value_set.id] = 'b'  # pylint: disable=protected-access
        self.assertFalse(imports.versions_hold(value_set, value_set.expansion))


    def test_parameters_name_in_an_imports_namespace_the_repository_they_name_in_the_importers(self):
        other = OrganizationSourceFactory(canonical_url=CODE_SYSTEM)
        evaluation = NamespacedEvaluation({CODE_SYSTEM: {'a': self.source, 'b': other}})
        value_set = self.imported()
        imports = ValueSetImports(evaluation, self.collection, {'force-system-version': f'{CODE_SYSTEM}|1.2.0'})
        imports.__dict__['namespace'] = 'a'
        imports.root._namespaces[value_set.id] = 'b'  # pylint: disable=protected-access
        self.assertEqual(
            imports.parameters_for(value_set), {'force-system-version': f'{self.source.uri}|1.2.0'})
        self.assertEqual(imports.originals, {f'{self.source.uri}|1.2.0': f'{CODE_SYSTEM}|1.2.0'})

        imports.root._namespaces[value_set.id] = 'a'  # pylint: disable=protected-access
        self.assertEqual(imports.parameters_for(value_set), {'force-system-version': f'{CODE_SYSTEM}|1.2.0'})

    def test_a_diagnostic_counts_as_the_importers_only_for_the_repository_its_rule_names(self):
        other = OrganizationSourceFactory(canonical_url=CODE_SYSTEM)
        evaluation = NamespacedEvaluation({CODE_SYSTEM: {'a': self.source, 'b': other}})
        imports = ValueSetImports(evaluation, self.collection, {'system-version': f'{CODE_SYSTEM}|9.0.0'})
        imports.__dict__['namespace'] = 'a'
        entry = {'url': CODE_SYSTEM, 'type': 'reference.system', 'parameter': f'{CODE_SYSTEM}|9.0.0'}
        self.assertTrue(imports.is_own_rule({**entry, 'namespace': 'a'}, f'{CODE_SYSTEM}|9.0.0'))
        self.assertFalse(imports.is_own_rule({**entry, 'namespace': 'b'}, f'{CODE_SYSTEM}|9.0.0'))

    def test_an_entry_naming_no_repository_in_the_importers_namespace_does_not_reach_the_import(self):
        other = OrganizationSourceFactory(canonical_url=CODE_SYSTEM)
        evaluation = NamespacedEvaluation({CODE_SYSTEM: {'b': other}})
        value_set = self.imported()
        imports = ValueSetImports(evaluation, self.collection, {'force-system-version': f'{CODE_SYSTEM}|1.2.0'})
        imports.__dict__['namespace'] = 'a'
        imports.root._namespaces[value_set.id] = 'b'  # pylint: disable=protected-access
        self.assertEqual(imports.parameters_for(value_set), {})


class EvaluationTest(OCLTestCase):
    def test_opened_without_seconds_it_has_no_deadline_of_its_own(self):
        evaluation = on()
        with evaluation.at_request_time():
            self.assertIsNone(evaluation.deadline)
            self.assertTrue(evaluation.is_request_time)
            Source.objects.count()
            evaluation.check_deadline()

    def test_within_another_it_keeps_that_ones_deadline(self):
        outer, inner = on(), on()
        with outer.at_request_time(30):
            with inner.at_request_time():
                self.assertEqual(inner.deadline, outer.deadline)
