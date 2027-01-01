"""
Tests for two versions of one source kept apart (MemberVersions): each concept member recorded in
the source version that selected it, exclusions by what they name, versionsMatch, and value sets that hold a concept
in a version. Each is checked under FHIR's rules (the per-evaluation switch on) and without them, where an expansion
evaluates as it always has and nothing reads or writes the memberships table. The code system is the HL7 Terminology
Ecosystem IG's overload case: 1.0.0 has code1, code2 and code3; 2.0.0 has code1 (the same concept version), a new
version of code2, and code4.
"""
import importlib
import re

from django.db import connection
from django.db.migrations import AddField, RunSQL
from django.db.migrations.executor import MigrationExecutor
from django.db.models.sql import Query
from django.test.utils import CaptureQueriesContext
from mock import Mock, patch
from rest_framework.test import APIClient

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE, VERSION_EXPANSION_LATEST
from core.collections.evaluation import ExpansionEvaluation
from core.collections.health import ExpansionHealth, RELEASE, AMBIGUOUS, MISMATCH
from core.collections.constants import VERSIONS_MATCH
from core.collections.models import ImportedValueSet, MemberVersions
from core.collections.models import Collection, CollectionReference, ConceptMembership, Expansion, ExpansionParameters
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.collections.tests.tests_version_rules import HoldersEvaluation
from core.common.checksums import get_source_key
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.users.tests.factories import UserProfileFactory

CODE_SYSTEM = 'http://example.org/CodeSystem/overload'
VALUE_SET = 'http://example.org/ValueSet/overload-import'
OTHER_VALUE_SET = 'http://example.org/ValueSet/overload-other'
MEMBERSHIPS_TABLE = ConceptMembership._meta.db_table  # pylint: disable=protected-access
ON = ExpansionEvaluation(fhir_rules=True)
OFF = ExpansionEvaluation(fhir_rules=False)


def set_toggle(name, value):
    Toggle.objects.update_or_create(name=name, defaults={'dev': value, 'is_active': True})


def new_version(concept):
    """A new latest version of a concept (HEAD), as an edit makes it"""
    previous = concept.get_latest_version()
    version = concept.clone()
    version.datatype = 'Changed'
    version.is_latest_version = True
    version.save()
    version.version = str(version.id)
    version.save()
    version.sources.add(concept.parent)
    Concept.objects.filter(id=previous.id).update(is_latest_version=False)
    return version


class MemberVersionsTestMixin:
    def setUp(self):
        super().setUp()
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)
        Toggle.objects.filter(name=EXPANSION_FHIR_RULES_TOGGLE).delete()
        self.source = OrganizationSourceFactory(canonical_url=CODE_SYSTEM)
        self.heads = {
            code: ConceptFactory(parent=self.source, mnemonic=code) for code in ('code1', 'code2', 'code3', 'code4')}
        self.rows = {code: concept.get_latest_version() for code, concept in self.heads.items()}
        self.v1 = self.release('1.0.0', self.rows['code1'], self.rows['code2'], self.rows['code3'])
        self.code2_v2 = new_version(self.heads['code2'])
        self.v2 = self.release('2.0.0', self.rows['code1'], self.code2_v2, self.rows['code4'])
        self.collection = OrganizationCollectionFactory(organization=self.source.organization)
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')

    def release(self, version, *rows, source=None, **kwargs):
        source = source or self.source
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version=version, released=True,
            canonical_url=source.canonical_url, **kwargs)
        for row in rows:
            row.sources.add(release)
        return release

    def reference(self, collection=None, include=True, **kwargs):
        kwargs.setdefault('system', CODE_SYSTEM)
        reference = CollectionReference(
            collection=collection or self.collection, expression=kwargs.get('system') or kwargs['valueset'][0],
            include=include, **kwargs)
        reference.save()
        return reference

    def build(self, evaluation=None, expansion=None, **parameters):
        expansion = expansion or self.expansion
        expansion.parameters = {**expansion.parameters, **parameters}
        expansion.save()
        expansion.add_references(
            expansion.collection_version.references.all(), index=False, is_adding_all=True, force_reevaluate=True,
            evaluation=evaluation)
        return expansion

    def members(self, evaluation=None, expansion=None, **parameters):
        """{(code, version)} of the memberships a build under the evaluation records"""
        expansion = self.build(evaluation, expansion, **parameters)
        return set(ConceptMembership.objects.filter(expansion_id=expansion.id).values_list(
            'concept__mnemonic', 'source_version__version'))

    def concepts(self, expansion=None):
        """The concept versions an expansion holds"""
        return set((expansion or self.expansion).concepts.values_list('id', flat=True))

    def value_set(self, *references, evaluation=ON, url=VALUE_SET, **parameters):
        """A value set (collection HEAD) at `url` with these references ({**fields}), built under the evaluation"""
        collection = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=url)
        expansion = ExpansionFactory(collection_version=collection, mnemonic='vs', parameters=parameters)
        collection.expansion_uri = expansion.uri
        collection.save()
        for fields in references:
            self.reference(collection=collection, **fields)
        self.build(evaluation, expansion)
        return collection


ALL = {('code1', '1.0.0'), ('code1', '2.0.0'), ('code2', '1.0.0'), ('code2', '2.0.0'), ('code3', '1.0.0'),
       ('code4', '2.0.0')}


class IncludesTest(MemberVersionsTestMixin, OCLTestCase):
    def test_two_versions_kept_apart(self):
        """The IG's expand-all: a code included from 1.0.0 and from 2.0.0 is a member of each"""
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')

        self.assertEqual(self.members(ON), ALL)
        self.assertTrue(Expansion.objects.get(id=self.expansion.id).versions_apart)
        # the shared code1 version once, both code2 versions
        self.assertEqual(self.concepts(), {
            self.rows['code1'].id, self.rows['code2'].id, self.code2_v2.id, self.rows['code3'].id,
            self.rows['code4'].id})

    def test_without_the_rules_the_newest_version_of_each_concept(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        for evaluation in (OFF, None):
            with self.subTest(evaluation=evaluation):
                self.assertEqual(self.members(evaluation), set())
                self.assertEqual(self.concepts(), {
                    self.rows['code1'].id, self.code2_v2.id, self.rows['code3'].id, self.rows['code4'].id})
                self.assertIsNone(Expansion.objects.get(id=self.expansion.id).versions_apart)

    def test_the_toggle_decides_for_an_api_build(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertEqual(self.members(), ALL)

    def test_listed_codes_in_two_versions(self):
        """The IG's expand-enum-good, and expand-enum-bad: listed without a version, the default (2.0.0) has no code3"""
        self.reference(version='1.0.0', code='code3')
        self.reference(version='2.0.0', code='code2')
        self.assertEqual(self.members(ON), {('code3', '1.0.0'), ('code2', '2.0.0')})
        self.assertIn(self.code2_v2.id, self.concepts())

        CollectionReference.objects.filter(collection=self.collection).update(version=None)
        self.assertEqual(self.members(ON), {('code2', '2.0.0')})

    def test_a_version_and_the_default(self):
        """The IG's expand-mixed: 1.0.0, and the default, 2.0.0"""
        self.reference(version='1.0.0')
        self.reference()
        self.assertEqual(self.members(ON), ALL)

    def test_versions_match_merges_into_the_newest(self):
        """The IG's expand-all-merged and expand-all-versioned"""
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.assertEqual(self.members(ON, **{VERSIONS_MATCH: 'true'}), {
            ('code1', '2.0.0'), ('code2', '2.0.0'), ('code3', '1.0.0'), ('code4', '2.0.0')})
        self.assertNotIn(self.rows['code2'].id, self.concepts())
        self.assertEqual(self.members(ON, **{VERSIONS_MATCH: 'false'}), ALL)

    def test_newest_by_the_declared_version_algorithm(self):
        """A 1.5.0 fix released after 2.0.0: newest by creation, unless the source declares an algorithm"""
        v15 = self.release('1.5.0', self.rows['code1'])
        self.reference(version='1.5.0')
        self.reference(version='2.0.0')
        self.assertIn(('code1', '1.5.0'), self.members(ON, **{VERSIONS_MATCH: 'true'}))
        self.assertEqual([version.version for version in Source.newest_first([self.v2, v15, self.v1])],
                         ['1.5.0', '2.0.0', '1.0.0'])

        self.source.version_algorithm = 'semver'
        self.source.save()
        self.assertIn(('code1', '2.0.0'), self.members(ON, **{VERSIONS_MATCH: 'true'}))

    def test_a_concept_another_source_holds_is_recorded_at_its_head(self):
        other = OrganizationSourceFactory(organization=self.source.organization)
        concept = ConceptFactory(parent=other).get_latest_version()
        self.v1.concepts.add(concept)  # as a cascade may reach it
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        self.assertEqual(
            ConceptMembership.objects.get(expansion_id=self.expansion.id, concept=concept).source_version_id, other.id)


class ExclusionsTest(MemberVersionsTestMixin, OCLTestCase):
    def test_an_exclusion_of_a_whole_version(self):
        """The IG's expand-exclude: it removes the codes 1.0.0 has from 2.0.0 too"""
        self.reference(version='2.0.0')
        self.reference(version='1.0.0', include=False)
        self.assertEqual(self.members(ON), {('code4', '2.0.0')})
        self.assertEqual(self.concepts(), {self.rows['code4'].id})

    def test_versions_match_false_keeps_an_exclusion_to_its_version(self):
        """The IG's expand-exclude-versioned"""
        self.reference(version='2.0.0')
        self.reference(version='1.0.0', include=False)
        self.assertEqual(self.members(ON, **{VERSIONS_MATCH: 'false'}), {
            ('code1', '2.0.0'), ('code2', '2.0.0'), ('code4', '2.0.0')})

    def test_listed_codes_in_a_stated_version(self):
        """The IG's expand-exclude-enum: code2 listed in 1.0.0 leaves 2.0.0's code2"""
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.reference(version='1.0.0', code='code2', include=False)
        self.assertEqual(self.members(ON), ALL - {('code2', '1.0.0')})
        self.assertNotIn(self.rows['code2'].id, self.concepts())
        # with versionsMatch true it removes code2 everywhere
        self.assertEqual(self.members(ON, **{VERSIONS_MATCH: 'true'}), {
            ('code1', '2.0.0'), ('code3', '1.0.0'), ('code4', '2.0.0')})

    def test_listed_codes_without_the_rules(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.reference(version='1.0.0', code='code2', include=False)
        self.build(OFF)
        self.assertEqual(self.concepts(), {self.rows['code1'].id, self.rows['code3'].id, self.rows['code4'].id})

    def test_an_exclusion_that_states_no_version_removes_in_every_version(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.reference(code='code1', include=False)
        self.assertEqual(self.members(ON), ALL - {('code1', '1.0.0'), ('code1', '2.0.0')})

    def test_a_filter_in_a_stated_version(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.rows['code1'].__class__.objects.filter(id=self.rows['code3'].id).update(concept_class='Other')
        self.reference(version='1.0.0', filter=[{'property': 'concept_class', 'op': '=', 'value': 'Other'}],
                       include=False)
        with patch('core.collections.models.CollectionReference._apply_filters',
                   lambda reference, queryset, *_: queryset.filter(concept_class='Other')):
            self.assertEqual(self.members(ON), ALL - {('code3', '1.0.0')})

    def test_an_exclusion_of_a_concept_version(self):
        """REF-12: a reference to a concept version removes that concept version only"""
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.reference(code='code2', resource_version=self.rows['code2'].version, include=False)
        self.assertEqual(self.members(ON), ALL - {('code2', '1.0.0')})


class ValueSetsTest(MemberVersionsTestMixin, OCLTestCase):
    def test_an_import_that_lists_a_code_in_another_version(self):
        """None of the value set's includes of the code system can be at 2.0.0, so all of them count: its code2 from
        1.0.0 holds the outer 2.0.0 code2"""
        self.value_set({'version': '1.0.0', 'code': 'code2'})
        self.reference(version='2.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code2', '2.0.0')})
        # without the rules a concept version must be the same
        self.build(OFF)
        self.assertEqual(self.concepts(), set())

    def test_an_import_held_in_its_own_version(self):
        self.value_set({'version': '1.0.0'})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')})

    def test_an_import_built_without_the_rules(self):
        self.value_set({'version': '1.0.0'}, evaluation=OFF)
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')})

    def test_an_import_s_members_in_a_version_are_read_by_the_primary_key(self):
        """Those recorded in the version and those placed there unrecorded (a value set built without the rules) are
        read as one IN over a UNION: an OR of two IN subqueries PostgreSQL can answer only by reading every concept"""
        self.value_set({'version': '1.0.0'}, evaluation=OFF)
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')})
        statements = [query['sql'] for query in queries.captured_queries]
        self.assertTrue([sql for sql in statements if 'UNION ALL' in sql])
        self.assertEqual([sql for sql in statements if re.search(
            r'(\w+)\."id" IN \(SELECT .* OR \1\."id" IN \(SELECT', sql)], [])

    def test_an_import_whose_include_can_be_at_the_version(self):
        """Its unversioned include expands at 2.0.0, but can be at 1.0.0, where it holds code3; its exclusion of
        code1, which states no version either, holds at 1.0.0 too"""
        self.value_set({}, {'code': 'code1', 'include': False})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code2', '1.0.0'), ('code3', '1.0.0')})

    def test_an_import_s_code_in_another_case_where_the_source_ignores_case(self):
        """Its unversioned CODE3 expands at 2.0.0, which hasn't code3, but can be at 1.0.0, which has it: in a source
        that isn't case-sensitive the code matches there ignoring case, as a code reference matches it"""
        self.source.__class__.objects.filter(id=self.source.id).update(case_sensitive=False)
        self.value_set({'code': 'CODE3'})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code3', '1.0.0')})

    def test_an_import_s_code_held_as_given_where_the_source_ignores_case(self):
        """Where the version holds the code as it's given, that's the concept it is, not one in another case, as a code
        reference finds it"""
        self.source.__class__.objects.filter(id=self.source.id).update(case_sensitive=False)
        ConceptFactory(parent=self.source, mnemonic='CODE3').get_latest_version().sources.add(self.v1)
        self.value_set({'code': 'CODE3'})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('CODE3', '1.0.0')})

    def test_an_import_s_code_in_two_other_cases_is_the_newest_of_them(self):
        """With no concept holding CODE3 as given, and two whose codes differ from it only in case, an import of CODE3
        is the newer one, as a code reference finds it"""
        self.source.__class__.objects.filter(id=self.source.id).update(case_sensitive=False)
        ConceptFactory(parent=self.source, mnemonic='Code3').get_latest_version().sources.add(self.v1)
        self.value_set({'code': 'CODE3'})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('Code3', '1.0.0')})

    def test_value_sets_without_a_system(self):
        self.value_set({'version': '1.0.0'}, {'version': '2.0.0'})
        self.reference(system=None, valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), ALL)

    def test_an_exclusion_of_a_value_set(self):
        """In each version, what the value set holds there: its code2 from 1.0.0 holds 2.0.0's code2 too, as no include
        of it can be at 2.0.0"""
        self.value_set({'version': '1.0.0', 'code': 'code2'})
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.reference(system=None, valueset=[VALUE_SET], include=False)
        self.assertEqual(self.members(ON), ALL - {('code2', '1.0.0'), ('code2', '2.0.0')})

    def test_an_exclusion_of_a_value_set_and_a_code(self):
        self.value_set({'version': '1.0.0'})
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.reference(system=None, valueset=[VALUE_SET], code='code1', include=False)
        self.assertEqual(self.members(ON), ALL - {('code1', '1.0.0'), ('code1', '2.0.0')})


class CopyFirst(ExpansionEvaluation):
    """Resolves the code system's canonical URL to a copy of it first, as a request-time evaluation resolves a code
    system the request carries"""

    def __init__(self, copy):
        super().__init__(fhir_rules=True)
        self.copy = copy

    def resolve(self, klass, url, namespace=None, version=None):
        url = self.copy.uri if klass is Source and url == CODE_SYSTEM else url
        return super().resolve(klass, url, namespace, version)


class Holders(HoldersEvaluation):
    """HoldersEvaluation's fallback to another repository with a canonical URL, with OCL's default version otherwise
    (HEAD when nothing is released), so a value set these tests don't release is found"""

    def __init__(self):
        super().__init__()
        self.resolution = None


class CopiesTest(MemberVersionsTestMixin, OCLTestCase):
    """
    A copy of the code system: another source with its canonical URL and a 1.0.0 of its own (code1, code3, code5 and
    A&B), as a code system a request carries is loaded beside the stored one, which here also has A&B, stored
    percent-encoded. An include of the copy intersected with a value set of the stored 1.0.0 holds the codes both have,
    by (system, version, code).
    """

    def setUp(self):
        super().setUp()
        self.encoded = ConceptFactory(parent=self.source, mnemonic='A%26B').get_latest_version()
        self.encoded.sources.add(self.v1)
        self.copy = OrganizationSourceFactory(canonical_url=CODE_SYSTEM)
        self.copy_v1 = OrganizationSourceFactory(
            mnemonic=self.copy.mnemonic, organization=self.copy.organization, version='1.0.0', released=True,
            canonical_url=CODE_SYSTEM)
        for code in ('code1', 'code3', 'code5', 'A&B'):
            ConceptFactory(parent=self.copy, mnemonic=code).get_latest_version().sources.add(self.copy_v1)
        self.value_set({'version': '1.0.0'})

    def copy_members(self, evaluation):
        expansion = self.build(evaluation)
        return set(ConceptMembership.objects.filter(
            expansion_id=expansion.id, source_version=self.copy_v1).values_list('concept__mnemonic', flat=True))

    def test_the_value_set_resolving_to_the_copy_too(self):
        """As a request carrying the code system resolves both the include and the value set's own include to it"""
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.copy_members(CopyFirst(self.copy)), {'code1', 'code3', 'A&B'})

    def test_the_copy_named_by_its_path(self):
        self.reference(system=self.copy.uri, version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.copy_members(ON), {'code1', 'code3', 'A&B'})
        self.build(OFF)  # without the rules a concept version must be the same
        self.assertEqual(self.concepts(), set())

    def test_a_copy_the_public_cannot_view_is_not_read(self):
        Source.objects.filter(mnemonic=self.source.mnemonic, organization=self.source.organization).update(
            public_access=ACCESS_TYPE_NONE)
        self.reference(system=self.copy.uri, version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.copy_members(ON), set())

    def test_a_copy_whose_owner_is_deactivated_is_not_read(self):
        Source.objects.filter(mnemonic=self.source.mnemonic, organization=self.source.organization).update(
            is_active=False)
        self.reference(system=self.copy.uri, version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.copy_members(ON), set())

    def test_a_member_row_deleted_since_does_not_count(self):
        Concept.objects.filter(id=self.rows['code1'].id).update(is_active=False)
        self.reference(system=self.copy.uri, version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.copy_members(ON), {'code3', 'A&B'})

    def test_codes_compare_as_fhir_spells_them(self):
        """A+B stored as written is A+B encoded, and with a lowercase escape too; A%2526B is the code A%26B, not A&B"""
        self.encoded.sources.remove(self.v1)
        for code in ('A+B', 'C%2BD', 'A%2526B'):
            ConceptFactory(parent=self.source, mnemonic=code).get_latest_version().sources.add(self.v1)
        for code in ('A%2BB', 'C%2bD', 'A%26B'):
            ConceptFactory(parent=self.copy, mnemonic=code).get_latest_version().sources.add(self.copy_v1)
        self.value_set({'version': '1.0.0'}, url='http://example.org/ValueSet/spelled')
        self.reference(system=self.copy.uri, version='1.0.0', valueset=['http://example.org/ValueSet/spelled'])
        self.assertEqual(self.copy_members(ON), {'code1', 'code3', 'A%2BB', 'C%2bD'})

    def test_a_candidate_row_its_release_does_not_list(self):
        """A HEAD row, as an extensional value set's member is, is matched by code too"""
        head = ConceptFactory(parent=self.copy, mnemonic='A%2BB')
        head.get_latest_version().sources.add(self.copy_v1)
        ConceptFactory(parent=self.source, mnemonic='A+B').get_latest_version().sources.add(self.v1)
        value_set = self.value_set({'version': '1.0.0'}, url='http://example.org/ValueSet/head')
        imported = ImportedValueSet(MemberVersions(self.expansion, ON, []), value_set, value_set.expansion)
        self.assertEqual(list(imported.held_at(self.copy_v1, Concept.objects.filter(id=head.id))), [head])

    def test_an_import_s_reference_its_force_sends_to_the_copy(self):
        """Its force-system-version names a version only the copy has: the reference is the copy's"""
        OrganizationSourceFactory(
            mnemonic=self.copy.mnemonic, organization=self.copy.organization, version='3.0.0', released=True,
            canonical_url=CODE_SYSTEM)
        holders = HoldersEvaluation()
        value_set = self.value_set(
            {}, url='http://example.org/ValueSet/forced', evaluation=holders,
            **{'force-system-version': f'{CODE_SYSTEM}|3.0.0'})
        imported = ImportedValueSet(MemberVersions(self.expansion, holders, []), value_set, value_set.expansion)
        self.assertEqual([head_id for _, head_id in imported.references[0]], [self.copy.id])

    def test_a_candidate_row_whose_parent_is_the_release(self):
        row = ConceptFactory(parent=self.copy_v1, mnemonic='A%2BB')
        row.sources.add(self.copy_v1)
        ConceptFactory(parent=self.source, mnemonic='A+B').get_latest_version().sources.add(self.v1)
        value_set = self.value_set({'version': '1.0.0'}, url='http://example.org/ValueSet/release-row')
        imported = ImportedValueSet(MemberVersions(self.expansion, ON, []), value_set, value_set.expansion)
        self.assertEqual(list(imported.held_at(self.copy_v1, Concept.objects.filter(id=row.id))), [row])

    def test_an_import_s_exclusion_its_force_sends_to_the_copy(self):
        """Its exclusion of the code system is forced to the copy's 3.0.0, which links the stored code1: replayed at
        the stored 1.0.0, it still takes code1 away"""
        copy_v3 = OrganizationSourceFactory(
            mnemonic=self.copy.mnemonic, organization=self.copy.organization, version='3.0.0', released=True,
            canonical_url=CODE_SYSTEM)
        self.rows['code1'].sources.add(copy_v3)
        holders = Holders()
        self.value_set(
            {'system': self.source.uri}, {'include': False}, url='http://example.org/ValueSet/forced-out',
            evaluation=holders, **{'force-system-version': f'{CODE_SYSTEM}|3.0.0'})
        self.collection.references.all().delete()
        self.reference(system=self.source.uri, version='1.0.0', valueset=['http://example.org/ValueSet/forced-out'])
        self.assertEqual(self.members(holders), {('code2', '1.0.0'), ('code3', '1.0.0'), ('A%26B', '1.0.0')})

    def test_a_version_s_codes_are_read_once_a_build(self):
        self.collection.references.all().delete()
        for code in ('code1', 'code3', 'code5'):
            self.reference(system=self.copy.uri, version='1.0.0', code=code, valueset=[VALUE_SET])
        with patch.object(ImportedValueSet, 'code_matches', autospec=True, side_effect=ImportedValueSet.code_matches) \
                as code_matches:
            self.assertEqual(self.copy_members(ON), {'code1', 'code3'})
        self.assertEqual(code_matches.call_count, 1)

    def test_a_member_code_that_decodes_to_no_code_postgresql_holds(self):
        ConceptFactory(parent=self.source, mnemonic='A%00B').get_latest_version().sources.add(self.v1)
        self.value_set({'version': '1.0.0'}, url='http://example.org/ValueSet/nul')
        self.reference(system=self.copy.uri, version='1.0.0', valueset=['http://example.org/ValueSet/nul'])
        self.assertEqual(self.copy_members(ON), {'code1', 'code3', 'A&B'})

    def test_another_version_is_not_a_copy(self):
        Source.objects.filter(id=self.copy_v1.id).update(version='2.0.0')
        self.reference(system=self.copy.uri, version='2.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.copy_members(ON), set())

    def test_another_code_system_is_not_a_copy(self):
        Source.objects.filter(mnemonic=self.copy.mnemonic, organization=self.copy.organization).update(
            canonical_url='http://example.org/CodeSystem/other')
        self.reference(system=self.copy.uri, version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.copy_members(ON), set())


class MoreValueSetsTest(MemberVersionsTestMixin, OCLTestCase):
    def test_an_import_that_lists_a_code_without_a_version(self):
        """Its code3 isn't in its default (2.0.0), so it has no members; but it can be at 1.0.0, which has code3"""
        self.value_set({'code': 'code3'}, {'code': 'code1'})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code3', '1.0.0')})

    def test_value_sets_without_a_system_built_without_the_rules(self):
        self.value_set({'version': '1.0.0'}, evaluation=OFF)
        self.reference(system=None, valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')})

    def test_an_import_built_without_the_rules_holding_a_concept_no_recorded_version_has(self):
        """Its member that no version it recorded contains is held at its source's HEAD"""
        collection = self.value_set({'version': '1.0.0'}, evaluation=OFF)
        collection.expansion.concepts.add(self.rows['code4'])
        self.reference(system=None, valueset=[VALUE_SET])
        self.assertIn(('code4', 'HEAD'), self.members(ON))

    def unrecorded_rows(self):
        """Rows no version HEAD's source recorded holds: of code4 only release 3.0.0 holds, of code3 only a draft
        holds, of code2 none holds"""
        release_only = ConceptFactory(parent=self.source, mnemonic='code4', version='r3',
                                      versioned_object=self.heads['code4'])
        release_only.sources.set([self.release('3.0.0')])
        draft_only = ConceptFactory(parent=self.source, mnemonic='code3', version='old',
                                    versioned_object=self.heads['code3'])
        draft_only.sources.set([OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.source.organization, version='4.0.0-draft',
            released=False, canonical_url=CODE_SYSTEM)])
        orphan = ConceptFactory(parent=self.source, mnemonic='code2', version='older',
                                versioned_object=self.heads['code2'])
        orphan.sources.clear()
        return release_only, draft_only, orphan

    def test_an_import_built_without_the_rules_holding_a_row_only_a_release_holds(self):
        """Its member that no version it recorded contains and that only a release holds is that release's member, not
        HEAD's; one only a draft holds is the draft's; one none holds is HEAD's"""
        collection = self.value_set({'version': '1.0.0'}, evaluation=OFF)
        release_only, draft_only, orphan = self.unrecorded_rows()
        collection.expansion.concepts.add(release_only, draft_only, orphan)
        self.reference(system=None, valueset=[VALUE_SET])
        members = self.members(ON)
        self.assertIn(('code4', '3.0.0'), members)
        self.assertNotIn(('code4', 'HEAD'), members)
        self.assertIn(('code3', '4.0.0-draft'), members)
        self.assertIn(('code2', 'HEAD'), members)

    def test_an_unrecorded_member_a_live_release_and_a_newer_draft_hold_is_the_live_release_s(self):
        """A row of code1 that HEAD has since moved on from, held by a live release and a newer public draft that its
        expansion recorded neither of, is the live release's member only, so versionsMatch keeps it there"""
        shared = ConceptFactory(parent=self.source, mnemonic='code1', version='r5',
                                versioned_object=self.heads['code1'])
        live = self.release('5.0.0')
        draft = OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.source.organization, version='6.0.0-draft',
            released=False, canonical_url=CODE_SYSTEM)
        shared.sources.set([live, draft])
        legacy = ExpansionFactory(collection_version=self.collection, mnemonic='legacy')
        legacy.concepts.add(shared)
        self.assertEqual(legacy.get_legacy_memberships(), {(shared.id, live.id)})
        collection = self.value_set({'code': 'code2'}, evaluation=OFF)
        collection.expansion.concepts.add(shared)
        self.reference(system=None, valueset=[VALUE_SET])
        members = self.members(ON, **{VERSIONS_MATCH: 'true'})
        self.assertIn(('code1', '5.0.0'), members)
        self.assertNotIn(('code1', '6.0.0-draft'), members)

    def test_at_request_time_an_import_s_member_in_a_release_the_caller_cannot_view_is_left_out(self):
        """Read by an evaluation answering a caller who can't view the release that alone holds a member's row, the
        member is left out with that release, as a reference to it finds nothing there; a build outside a request
        keeps it"""
        collection = self.value_set({'version': '1.0.0'}, evaluation=OFF)
        release_only, draft_only, _ = self.unrecorded_rows()
        for row in (release_only, draft_only):  # a release and a draft the caller can't view
            Source.objects.filter(id=row.sources.get().id).update(public_access=ACCESS_TYPE_NONE)
        collection.expansion.concepts.add(release_only, draft_only)
        self.reference(system=None, valueset=[VALUE_SET])
        self.assertTrue({('code4', '3.0.0'), ('code3', '4.0.0-draft')} <= self.members(ON))
        evaluation = ExpansionEvaluation(fhir_rules=True)
        with evaluation.at_request_time(30):
            expansion = Expansion.build_at_request_time(self.collection, evaluation)
            members = set(ConceptMembership.objects.filter(expansion_id=expansion.id).values_list(
                'concept__mnemonic', 'source_version__version'))
        self.assertFalse({('code4', '3.0.0'), ('code3', '4.0.0-draft'), ('code4', 'HEAD'), ('code3', 'HEAD')} & members)
        self.assertIn(('code1', '1.0.0'), members)

    def test_legacy_memberships_place_unrecorded_rows_by_who_holds_them(self):
        release_only, draft_only, orphan = self.unrecorded_rows()
        expansion = ExpansionFactory(collection_version=self.collection, mnemonic='legacy')
        expansion.concepts.add(self.rows['code1'], release_only, draft_only, orphan)
        expansion.explicit_source_versions.add(self.v1)
        self.assertEqual(expansion.get_legacy_memberships(), {
            (self.rows['code1'].id, self.v1.id), (release_only.id, release_only.sources.get().id),
            (draft_only.id, draft_only.sources.get().id), (orphan.id, self.source.id)})
        # a comparison with an expansion that keeps versions apart names the release
        self.reference(version='1.0.0')
        self.build(ON)
        self.assertIn({'concept': self.heads['code4'].uri, 'version': '3.0.0'},
                      Expansion.compare(expansion, self.expansion)['concept_versions']['removed'])


class ReadsTest(MemberVersionsTestMixin, OCLTestCase):
    """Statements about a few concepts start from those concepts, however many OCL holds"""

    def include(self, selected, kept):
        """MemberVersions.include() of `selected` (concepts in 1.0.0) of which the parameters keep `kept`: what it
        returns, and the statements it ran"""
        member_versions = MemberVersions(self.expansion, ON, [], from_scratch=True)
        apply_parameters = Mock(side_effect=lambda concepts, _: concepts.filter(id__in=kept))
        with CaptureQueriesContext(connection) as queries:
            result = member_versions.include([(self.v1, selected)], apply_parameters)
            result = result if result is False else set(result.values_list('id', flat=True))
        self.assertEqual(apply_parameters.called, result is not False)  # to nothing, a malformed one never mattered
        return result, [query['sql'] for query in queries.captured_queries]

    def test_what_an_include_selected(self):
        """False only when it selected nothing: one whose concepts the parameters all leave out was resolved. No
        statement asks for the first concept selected (LIMIT 1), for which every concept's id could be read"""
        code1 = self.rows['code1'].id
        selected = Concept.objects.filter(id__in=self.v1.concepts.exclude(mnemonic='code3').values('id'))
        for kept, concepts, expected in (
                ([code1], selected, {code1}), ([], selected, set()),
                ([code1], selected.filter(mnemonic='code9'), False)):
            with self.subTest(kept=kept, expected=expected):
                result, statements = self.include(concepts, kept)
                self.assertEqual(result, expected)
                self.assertEqual([sql for sql in statements if 'FROM "concepts"' in sql and 'LIMIT 1' in sql], [])

    def test_what_a_reference_selected_in_several_versions(self):
        """Without the rules too, whether a reference selected anything is counted, never asked with LIMIT 1. What it
        adds is read in one query, not one a mapping, and only the ids are read of what an exclusion takes away"""
        kept, excluded = (
            MappingFactory(parent=self.source, from_concept=self.heads['code1'], to_concept=self.heads[code])
            for code in ('code2', 'code4'))
        for mapping in (kept, excluded):
            mapping.sources.add(self.v1, self.v2)
        self.reference()
        self.reference(reference_type='mappings')
        self.reference(reference_type='mappings', code=excluded.mnemonic, include=False)
        self.reference(code='code3', include=False)
        with CaptureQueriesContext(connection) as queries:
            self.build(OFF, **{'system-version': f'{CODE_SYSTEM}|1.0.0,{CODE_SYSTEM}|2.0.0'})
        self.assertEqual(self.concepts(), {self.rows['code1'].id, self.code2_v2.id, self.rows['code4'].id})
        joined = [query['sql'] for query in queries.captured_queries if 'UNION ALL' in query['sql']]
        self.assertTrue(joined)
        self.assertEqual([sql for sql in joined if 'LIMIT 1' in sql], [])
        self.assertEqual(list(self.expansion.mappings.values_list('id', flat=True)), [kept.id])
        self.assertEqual([query['sql'] for query in queries.captured_queries if re.search(
            r'FROM "(concepts|mappings)" WHERE "\1"\."id" = \d+', query['sql'])], [])
        taken = [sql for sql in (query['sql'] for query in queries.captured_queries) if re.search(
            r'FROM "(concepts|mappings)" WHERE "\1"\."versioned_object_id" IN \(SELECT', sql)]
        self.assertEqual(len(taken), 2)  # the concept's and the mapping's
        self.assertEqual([sql for sql in taken if not re.match(
            r'SELECT "(concepts|mappings)"\."id"( AS "id")? FROM', sql)], [])

    def test_where_members_are_is_read_from_the_members(self):
        """The versions that hold an import's members, and those that hold the members of an expansion built without
        the rules: no statement tests a link, or a version, against one list or another (an OR of IN subqueries), which
        PostgreSQL can answer only by reading every link"""
        collection = self.value_set({'version': '1.0.0'}, evaluation=OFF)
        collection.expansion.concepts.add(self.code2_v2, self.rows['code4'])
        imported = ImportedValueSet(MemberVersions(self.expansion, ON, []), collection, collection.expansion)
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual({version.version for version in imported.versions}, {'1.0.0', 'HEAD'})
            collection.expansion.get_legacy_memberships()
        statements = [query['sql'] for query in queries.captured_queries]
        self.assertTrue([sql for sql in statements if 'FROM "concepts_sources"' in sql])
        self.assertEqual([sql for sql in statements if re.search(
            r'"(concepts_sources"\."concept_id|sources"\."id)" IN \(SELECT .* OR .*"\1" IN \(SELECT', sql)], [])

    def test_an_import_held_in_many_releases(self):
        """A member no version its expansion recorded holds is one of each live release that does. Twice the releases
        take about twice the work: their results are joined once, not nested in each other a release at a time"""
        row = ConceptFactory(parent=self.source, mnemonic='code1', version='r', versioned_object=self.heads['code1'])
        row.sources.clear()
        collection = self.value_set({'code': 'code2'}, evaluation=OFF)
        collection.expansion.concepts.add(row)
        self.reference(system=None, valueset=[VALUE_SET])
        copies, held = [], set()
        for count in (5, 10):
            while len(held) < count:
                version = f'9.{len(held)}.0'
                self.release(version, row)
                held.add(('code1', version))
            with patch.object(Query, 'clone', autospec=True, side_effect=Query.clone) as clone:
                self.assertTrue(held <= self.members(ON))
            copies.append(clone.call_count)
        self.assertLess(copies[1], 3 * copies[0])


class UnrecordedImportTest(MemberVersionsTestMixin, OCLTestCase):
    """An import whose expansion recorded no versions, as those OCL built before it recorded them, gives what it gives
    with them: the versions its references resolve to stand in"""
    FROM_1 = {'version': '1.0.0'}
    CODE4 = {'code': 'code4'}

    def members_importing(self, importers, references, is_recorded, **parameters):
        """{(code, version)} of a build under the rules whose references import a value set with these references,
        built without them"""
        self.imports = getattr(self, 'imports', 0) + 1
        url = f'{VALUE_SET}-{self.imports}'
        collection = self.value_set(*references, evaluation=OFF, url=url, **parameters)
        if not is_recorded:
            for relation in Expansion.REPO_VERSION_RELATIONS:
                getattr(collection.expansion, relation).clear()
        self.collection = OrganizationCollectionFactory(organization=self.source.organization)
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')
        for fields in importers:
            self.reference(**{'valueset': [url], **fields})
        return self.members(ON)

    def assertSameUnrecorded(self, expected, importers, *references, **parameters):
        for is_recorded in (True, False):
            with self.subTest(references=references, is_recorded=is_recorded):
                self.assertEqual(self.members_importing(importers, references, is_recorded, **parameters), expected)

    def test_with_a_version_of_its_source(self):
        """The versions its own include states too"""
        all_of_1 = {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')}
        self.assertSameUnrecorded(all_of_1, [self.FROM_1], self.FROM_1)
        self.assertSameUnrecorded({('code2', '1.0.0')}, [self.FROM_1], {**self.FROM_1, 'code': 'code2'})
        self.assertSameUnrecorded(
            {('code1', '1.0.0'), ('code2', '1.0.0')}, [self.FROM_1], self.FROM_1,
            {**self.FROM_1, 'code': 'code3', 'include': False})
        # one that used two versions of a source is evaluated again (ValueSetImports)
        self.assertSameUnrecorded({('code4', '2.0.0')}, [{'version': '2.0.0'}], self.FROM_1, self.CODE4)

    def test_with_references_to_concept_versions(self):
        pin = {'code': 'code1', 'resource_version': self.rows['code1'].version}
        self.assertSameUnrecorded({('code1', '2.0.0'), ('code4', '2.0.0')}, [{'version': '2.0.0'}], pin, self.CODE4)
        self.assertSameUnrecorded({('code1', '2.0.0')}, [{'system': None}], pin)
        # system-version leaves them alone, but they prefer the version a reference it moved used
        system_version = {'system-version': f'{CODE_SYSTEM}|1.0.0'}
        self.assertSameUnrecorded({('code1', '2.0.0')}, [{'system': None}], pin, **system_version)
        self.assertSameUnrecorded({('code1', '1.0.0')}, [{'system': None}], pin, self.CODE4, **system_version)

    def test_excluded(self):
        everything = [{**self.FROM_1, 'valueset': None}, {'version': '2.0.0', 'valueset': None}]
        self.assertSameUnrecorded({('code4', '2.0.0')}, [*everything, {'system': None, 'include': False}], self.FROM_1)
        self.assertSameUnrecorded(set(), [everything[0], {**self.FROM_1, 'include': False}], self.FROM_1)

    def test_alone(self):
        """Its members are in those versions, not in HEAD"""
        alone = [{'system': None}]
        all_of_1 = {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')}
        all_of_2 = {('code1', '2.0.0'), ('code2', '2.0.0'), ('code4', '2.0.0')}
        self.assertSameUnrecorded(all_of_1, alone, self.FROM_1)
        self.assertSameUnrecorded(all_of_2, alone, {})  # stating none, its latest release
        self.assertSameUnrecorded(all_of_1, alone, {}, **{'system-version': f'{CODE_SYSTEM}|1.0.0'})
        # stored and not applied without the rules
        self.assertSameUnrecorded(
            all_of_2, alone, {'version': '2.0.0'}, **{'force-system-version': f'{CODE_SYSTEM}|1.0.0'})

    def importing(self, collection, importers, owner=None, **kwargs):
        """The members of a build under the rules, by `created_by` when given, whose references import it, of a
        collection of `owner`'s (an organization), else of the source's organization"""
        self.collection = OrganizationCollectionFactory(organization=owner or self.source.organization, **kwargs)
        self.expansion = ExpansionFactory(collection_version=self.collection, mnemonic='e1')
        for fields in importers:
            self.reference(**{'valueset': [collection.canonical_url], **kwargs, **fields})
        return self.members(ExpansionEvaluation(fhir_rules=True))  # its own, as what may be viewed is read once

    def test_a_source_it_recorded_none_of(self):
        """By source: one it recorded a version of is read as recorded"""
        other = OrganizationSourceFactory(canonical_url='http://example.org/CodeSystem/other')
        row = ConceptFactory(parent=other, mnemonic='other1').get_latest_version()
        release = OrganizationSourceFactory(
            mnemonic=other.mnemonic, organization=other.organization, version='7.0', released=True,
            canonical_url=other.canonical_url)
        row.sources.add(release)
        collection = self.value_set(
            {'version': '1.0.0'}, {'system': other.canonical_url}, {'code': 'code4'}, evaluation=OFF)
        expansion = collection.expansion
        self.assertEqual(set(expansion.evaluated_source_versions.all()), {release, self.v2})
        expansion.evaluated_source_versions.clear()  # code4's 2.0.0 too, of a source it still records 1.0.0 of
        alone = self.importing(collection, [{'system': None}])
        self.assertEqual(alone, {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0'), ('code4', 'HEAD'),
                                 ('other1', '7.0')})
        self.assertEqual(self.importing(collection, [{'system': other.canonical_url, 'version': '7.0'}]), {
            ('other1', '7.0')})

    def test_a_release_since_it_was_built(self):
        """Its reference resolves to the new release now: a member that holds no more stays one, as placed before"""
        collection = self.value_set({}, evaluation=OFF)
        collection.expansion.evaluated_source_versions.clear()
        self.rows['code2'].sources.remove(self.source)
        self.release('3.0.0', self.rows['code1'])
        self.assertEqual(self.importing(collection, [{'system': None}]), {
            ('code1', '3.0.0'), ('code2', 'HEAD'), ('code4', 'HEAD')})
        for version, expected in (('2.0.0', {'code1', 'code2', 'code4'}), ('3.0.0', {'code1'})):
            self.assertEqual(self.importing(collection, [{'version': version}]), {(code, version) for code in expected})

    def test_resolved_as_a_build_without_the_rules(self):
        """Not by the version algorithm its source declares, nor by the importing evaluation's own content"""
        Source.objects.filter(id__in=[self.source.id, self.v1.id, self.v2.id]).update(version_algorithm='semver')
        self.release('1.1.0', self.rows['code1'])  # a fix, created after 2.0.0
        self.assertSameUnrecorded({('code1', '1.1.0')}, [{'system': None}], {})
        collection = self.value_set({}, evaluation=OFF)
        collection.expansion.evaluated_source_versions.clear()
        evaluation = ExpansionEvaluation(fhir_rules=True)
        with patch.object(evaluation, 'resolve', side_effect=AssertionError('asked')):
            imported = ImportedValueSet(
                MemberVersions(self.expansion, evaluation, []), collection, collection.expansion)
            self.assertEqual([version.version for version in imported.versions], ['1.1.0'])

    def test_a_release_the_importing_collection_s_owner_can_t_view(self):
        """It's neither used nor named. Its owner, not the creator of the collection or its references, decides: a
        private release of the source's organization is used in that organization's collection"""
        user = UserProfileFactory()
        owner = OrganizationFactory()
        collection = self.value_set({}, evaluation=OFF)
        collection.expansion.evaluated_source_versions.clear()
        alone = [{'system': None}]
        released = {('code1', '2.0.0'), ('code2', '2.0.0'), ('code4', '2.0.0')}
        self.assertEqual(self.importing(collection, alone, owner, created_by=user), released)
        Source.objects.filter(id=self.v2.id).update(public_access=ACCESS_TYPE_NONE)
        self.assertEqual(self.importing(collection, alone, owner, created_by=user), {
            ('code1', 'HEAD'), ('code2', 'HEAD'), ('code4', 'HEAD')})
        self.assertEqual(self.importing(collection, alone, created_by=user), released)

    def test_its_references_are_read_by_how_they_name_their_sources(self):
        """However many they are"""
        def queries(*codes):
            url = f'{VALUE_SET}-of-{len(codes)}'
            collection = self.value_set(*({'code': code} for code in codes), evaluation=OFF, url=url)
            collection.expansion.evaluated_source_versions.clear()
            imported = ImportedValueSet(
                MemberVersions(self.expansion, ExpansionEvaluation(fhir_rules=True), []), collection,
                Expansion.objects.get(id=collection.expansion.id))
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(imported.recorded_ids, {self.v2.id})
            return len(captured)

        self.assertEqual(queries('code1'), queries('code1', 'code2', 'code4'))

    def test_a_source_with_no_release(self):
        source = OrganizationSourceFactory(canonical_url='http://example.org/CodeSystem/unreleased')
        ConceptFactory(parent=source, mnemonic='only')
        self.assertSameUnrecorded({('only', 'HEAD')}, [{'system': None}], {'system': source.canonical_url})


class SavedResultsTest(MemberVersionsTestMixin, OCLTestCase):
    def test_an_auto_expansion_is_evaluated_again(self):
        """An auto-generated expansion reads its references' saved results; under the rules they're evaluated again,
        with the expansion's parameters: saved results don't say which version selected what"""
        self.expansion.mnemonic = self.expansion.auto_generated_mnemonic
        self.expansion.parameters = {'force-system-version': f'{CODE_SYSTEM}|2.0.0'}
        self.expansion.save()
        self.reference(version='1.0.0').concepts.set([self.rows['code2']])
        self.expansion.add_references(self.collection.references.all(), index=False, evaluation=ON)
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', 'source_version__version')), {('code1', '2.0.0'), ('code2', '2.0.0'),
                                                               ('code4', '2.0.0')})

    def test_head_rows_become_their_latest_versions(self):
        """As a new collection version's expansion swaps HEAD rows, its memberships follow"""
        self.reference(version='HEAD')
        self.reference(version='1.0.0')
        self.build(ON)
        self.assertIn(self.heads['code1'].id, set(ConceptMembership.objects.filter(
            expansion_id=self.expansion.id).values_list('concept_id', flat=True)))
        Expansion.replace_head_memberships(self.expansion)
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept_id', 'source_version__version')), {
            (self.rows['code1'].id, 'HEAD'), (self.code2_v2.id, 'HEAD'), (self.rows['code3'].id, 'HEAD'),
            (self.rows['code4'].id, 'HEAD'), (self.rows['code1'].id, '1.0.0'), (self.rows['code2'].id, '1.0.0'),
            (self.rows['code3'].id, '1.0.0')})

    def test_deleted_expressions_take_their_memberships(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        self.expansion.delete_expressions([self.rows['code3'].uri])
        self.assertNotIn('code3', set(ConceptMembership.objects.filter(
            expansion_id=self.expansion.id).values_list('concept__mnemonic', flat=True)))
        self.expansion.delete_expressions('*')
        self.assertFalse(ConceptMembership.objects.filter(expansion_id=self.expansion.id).exists())


class WildcardImportTest(MemberVersionsTestMixin, OCLTestCase):
    def test_an_import_whose_wildcard_can_be_at_the_version(self):
        """Its wildcard include expands alone at 1.2.0, but names 1.0.0 too, so it holds the outer 1.0.0 candidates"""
        self.release('1.2.0', self.rows['code1'], self.code2_v2)
        self.value_set({'version': '1.x.x'})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        # 1.2.0 has no code3: the value set holds it only as its include holds it in 1.0.0
        self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0')})

    def test_a_wildcard_that_cant_be_at_the_version(self):
        """A 2.x include can't be at 1.0.0, so all of its includes count: it holds what it has in 2.0.0"""
        self.value_set({'version': '2.x'})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code2', '1.0.0')})


class SwitchOffTest(MemberVersionsTestMixin, OCLTestCase):
    def assert_no_membership_queries(self, queries):
        self.assertEqual([query['sql'] for query in queries.captured_queries if MEMBERSHIPS_TABLE in query['sql']], [])

    def test_nothing_reads_or_writes_memberships_without_the_rules(self):
        self.value_set({'version': '1.0.0'}, evaluation=OFF)
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.reference(version='1.0.0', code='code2', include=False)
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        for evaluation, deleted in ((OFF, 'code4'), (None, 'code3')):
            with self.subTest(evaluation=evaluation), CaptureQueriesContext(connection) as queries:
                self.build(evaluation, **{VERSIONS_MATCH: 'true'})
                self.expansion.delete_references(list(self.collection.references.filter(version='2.0.0')))
                self.expansion.dry_run_rebuild()
                self.heads[deleted].delete()
            self.assert_no_membership_queries(queries)

    def test_one_version_a_source_asks_the_toggle_once(self):
        """Only to record that it wasn't built under the rules"""
        self.reference(version='2.0.0')
        self.reference(code='code1')  # the default, 2.0.0
        self.reference(version='2.0.0', code='code2', include=False)
        with patch('core.collections.evaluation.Toggle.get', return_value=None) as get:
            self.build()
        self.assertEqual([call.args[0] for call in get.call_args_list].count(EXPANSION_FHIR_RULES_TOGGLE), 1)
        self.assertIsNone(Expansion.objects.get(id=self.expansion.id).versions_apart)

    def test_an_exclusion_in_another_version_asks_the_toggle(self):
        self.reference(version='2.0.0')
        self.reference(version='1.0.0', code='code2', include=False)
        with patch('core.collections.evaluation.Toggle.get', return_value=None) as get:
            self.build()
        self.assertIn(EXPANSION_FHIR_RULES_TOGGLE, [call.args[0] for call in get.call_args_list])
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertEqual(self.members(), {('code1', '2.0.0'), ('code2', '2.0.0'), ('code4', '2.0.0')})

    def test_an_expansion_built_under_the_rules_and_then_without(self):
        """Rebuilt without the rules, it's built as before, and its memberships are left unread until a build under
        the rules clears them; an add without the rules rebuilds it, so nothing only the rules selected stays"""
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        with CaptureQueriesContext(connection) as queries:
            self.build(OFF)
        self.assert_no_membership_queries(queries)
        self.assertIsNone(Expansion.objects.get(id=self.expansion.id).versions_apart)
        self.assertNotIn(self.rows['code2'].id, self.concepts())

        self.build(ON)
        with CaptureQueriesContext(connection) as queries:
            self.expansion.add_references([self.reference(code='code4')], index=False, evaluation=OFF)
        self.assert_no_membership_queries(queries)
        self.assertEqual(self.concepts(), {
            self.rows['code1'].id, self.code2_v2.id, self.rows['code3'].id, self.rows['code4'].id})
        self.assertEqual(self.members(ON), ALL)  # the leftovers cleared

    def test_an_add_whose_references_are_all_refused_leaves_the_expansion_as_it_is(self):
        """Without the rules too: here the one it's given already exists. Nothing it doesn't select changes, so code2's
        1.0.0 row stays beside its 2.0.0 one, kept apart"""
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        existing = self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        members = self.concepts()
        self.assertIn(self.rows['code2'].id, members)
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        added, errors = self.collection.add_references([
            CollectionReference(expression=existing.expression, system=CODE_SYSTEM, version='1.0.0')])
        self.assertEqual((added, list(errors)), ([], [existing.expression]))
        self.assertEqual(self.concepts(), members)
        self.assertTrue(Expansion.objects.get(id=self.expansion.id).versions_apart)

    def test_a_deleted_concept_takes_its_memberships(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        with CaptureQueriesContext(connection) as queries:
            self.heads['code3'].delete()
        self.assert_no_membership_queries(queries)
        self.assertNotIn('code3', set(ConceptMembership.objects.filter(
            expansion_id=self.expansion.id).values_list('concept__mnemonic', flat=True)))


class StoredExpansionTest(MemberVersionsTestMixin, OCLTestCase):
    def test_a_reference_added_to_an_expansion_built_with_one_version(self):
        """Its members are recorded in the version it recorded, then the new reference's in its own"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.reference(version='1.0.0')
        self.build()
        self.assertIs(Expansion.objects.get(id=self.expansion.id).versions_apart, False)
        self.assertFalse(ConceptMembership.objects.exists())
        self.expansion.add_references([self.reference(version='2.0.0')], index=False)
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', 'source_version__version')), ALL)

    def test_deleted_references_take_their_memberships(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.collection.expansion_uri = self.expansion.uri  # the default expansion, so its references hold results
        self.collection.save()
        self.expansion.built_with = VERSION_EXPANSION_LATEST
        self.expansion.save()
        self.reference(version='1.0.0')
        self.reference(version='2.0.0', code='code4')
        self.build(ON)
        with patch('core.collections.models.readd_references_to_expansion_on_references_removal'):
            self.expansion.delete_references(list(self.collection.references.filter(code='code4')))
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', flat=True)), {'code1', 'code2', 'code3'})

    def test_at_request_time_nothing_is_kept(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        evaluation = ExpansionEvaluation(fhir_rules=True)
        with evaluation.at_request_time(30):
            expansion = Expansion.build_at_request_time(self.collection, evaluation)
            self.assertEqual(ConceptMembership.objects.filter(expansion_id=expansion.id).count(), 6)
        self.assertFalse(ConceptMembership.objects.exists())


class MigrationTest(OCLTestCase):
    @staticmethod
    def stored():
        """Whether the database has the memberships' table and the expansions' column, and its foreign keys' tables"""
        with connection.cursor() as cursor:
            cursor.execute("select to_regclass('collection_expansions_concept_memberships') is not null, exists("
                           "select 1 from information_schema.columns where table_name = 'collection_expansions' and "
                           "column_name = 'versions_apart')")
            table, column = cursor.fetchone()
            cursor.execute("select confrelid::regclass::text from pg_constraint where contype = 'f' and confdeltype = "
                           "'c' and conname like 'collection_expansions_concept_memberships_%'")
            return table, column, sorted(row[0] for row in cursor.fetchall())

    @staticmethod
    def migrate(targets):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(targets)

    @staticmethod
    def migration():
        return importlib.import_module('core.collections.migrations.0079_concept_memberships').Migration

    def test_it_reverses_and_applies_again(self):
        leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
        applied = (True, True, ['collection_expansions', 'concepts', 'sources'])
        self.assertEqual(self.stored(), applied)
        with connection.cursor() as cursor:  # the fixtures' deferred checks, run now: a table with pending ones
            cursor.execute('set constraints all immediate')  # can't be altered
            cursor.execute('set constraints all deferred')

        self.migrate([('collections', '0078_expansion_build_failed_at')])
        self.assertEqual(self.stored(), (False, False, []))
        self.migrate(leaves)
        self.assertEqual(self.stored(), applied)

    def test_it_bounds_its_lock_waits_first_both_ways(self):
        """Three waits, below deadlock_timeout together. Reversed, its operations run last first"""
        operations = self.migration().operations
        timeout = "SET LOCAL lock_timeout = '300ms'"
        self.assertEqual((operations[0].sql, operations[0].reverse_sql), (timeout, RunSQL.noop))
        self.assertEqual((operations[-1].sql, operations[-1].reverse_sql), (RunSQL.noop, timeout))

    def test_it_locks_the_expansions_last_and_once(self):
        """Not while it waits for another table, and never first with a weaker lock than it ends with"""
        foreign_keys, column = self.migration().operations[-3:-1]
        tables = [re.search(r'REFERENCES (\w+)|LOCK TABLE (\w+)', sql).group(0) for sql in foreign_keys.sql]
        self.assertEqual(tables, ['REFERENCES concepts', 'REFERENCES sources', 'LOCK TABLE collection_expansions',
                                  'REFERENCES collection_expansions'])
        self.assertIn('ACCESS EXCLUSIVE', foreign_keys.sql[2])
        self.assertIsInstance(column, AddField)
        self.assertEqual([op for op in self.migration().operations if isinstance(op, AddField)], [column])


class HelpersTest(OCLTestCase):
    def test_versions_match(self):
        self.assertEqual(ExpansionParameters.versions_match({VERSIONS_MATCH: True}), 'true')
        self.assertEqual(ExpansionParameters.versions_match({VERSIONS_MATCH: 'FALSE'}), 'false')
        self.assertIsNone(ExpansionParameters.versions_match({VERSIONS_MATCH: 'maybe'}))
        self.assertIsNone(ExpansionParameters.versions_match(None))

    def test_stated_version_and_can_be_at(self):
        version = OrganizationSourceFactory(version='1.2.0')
        for fields, stated, can in (
                ({'version': '1.2.0'}, '1.2.0', True), ({'system': f'{CODE_SYSTEM}|1.x'}, '1.x', True),
                ({'system': '/orgs/A/sources/S/1.0.0/'}, '1.0.0', False), ({}, None, True),
                ({'system': '/orgs/A/sources/S/HEAD/'}, None, True)):
            reference = CollectionReference(**{'system': CODE_SYSTEM, **fields})
            with self.subTest(fields=fields):
                self.assertEqual(reference.stated_version, stated)
                self.assertEqual(reference.can_be_evaluated_at(version), can)
        self.assertFalse(CollectionReference(system=CODE_SYSTEM).can_be_evaluated_at(version, forced=True))
        self.assertFalse(CollectionReference(
            system=CODE_SYSTEM, code='a', resource_version='1').can_be_evaluated_at(version))

    def test_stated_version_is_read_again_each_time(self):
        """A transform sets a reference's version during a build, as an extensional one replayed in a second release"""
        reference = CollectionReference(system=CODE_SYSTEM)
        self.assertIsNone(reference.stated_version)
        reference.version = '2.0.0'
        self.assertEqual(reference.stated_version, '2.0.0')
        self.assertFalse(reference.can_be_evaluated_at(OrganizationSourceFactory(version='1.2.0')))

    def test_versions_match_is_accepted_only_under_the_rules(self):
        Toggle.objects.filter(name=EXPANSION_FHIR_RULES_TOGGLE).delete()
        self.assertEqual(ExpansionParameters.get_unsupported_keys({VERSIONS_MATCH: 'true'}), [VERSIONS_MATCH])
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.assertEqual(ExpansionParameters.get_unsupported_keys({VERSIONS_MATCH: 'true'}), [])


class ReadersTest(MemberVersionsTestMixin, OCLTestCase):
    """What reads an expansion that keeps versions apart: health, a dry-run rebuild, comparison and FHIR's $expand"""

    def make_default(self):
        self.collection.expansion_uri = self.expansion.uri  # its references then hold their results
        self.collection.save()
        self.expansion.built_with = VERSION_EXPANSION_LATEST
        self.expansion.save()

    def test_health_judges_a_member_by_the_reference_that_selected_it(self):
        """HEALTH-2: code2 from 1.0.0, which a reference names, isn't a version mismatch of the 2.0.0 reference"""
        self.make_default()
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        classes = ExpansionHealth(Expansion.objects.get(id=self.expansion.id)).classify('concepts')
        self.assertEqual({member_class for member_class, _, _ in classes.values()}, {RELEASE})
        self.assertEqual(len(classes[self.rows['code2'].id][1]), 1)

        self.build(OFF)  # without the rules the newest code2 is judged by both references
        classes = ExpansionHealth(Expansion.objects.get(id=self.expansion.id)).classify('concepts')
        self.assertEqual(classes[self.code2_v2.id][0], AMBIGUOUS)

    def test_health_judges_a_concept_version_by_the_reference_that_names_it(self):
        """code2 from 1.0.0, which a reference names by its concept version, isn't a version mismatch of the reference
        that took 2.0.0's"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.make_default()
        named = self.reference(code='code2', resource_version=self.rows['code2'].version)
        self.reference()
        self.build()
        classes = ExpansionHealth(Expansion.objects.get(id=self.expansion.id)).classify('concepts')
        self.assertEqual(classes[self.rows['code2'].id][:2], (RELEASE, [named.id]))
        self.assertEqual({member_class for member_class, _, _ in classes.values()}, {RELEASE})

    def test_health_judges_what_an_import_took_by_the_version_it_is_recorded_in(self):
        """The importer's force-system-version evaluates the value set again at 1.0.0, so it takes 1.0.0's code2 and
        code3, which the value set's own expansion, at 2.0.0, doesn't hold: they came from a release. Once only another
        organization can view 1.0.0, it tells nothing about them"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.make_default()
        self.value_set({})
        reference = self.reference(system=None, valueset=[VALUE_SET])
        self.build(**{'force-system-version': f'{CODE_SYSTEM}|1.0.0'})
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertEqual(
            expansion.evaluated_again, {str(reference.id): [Collection.objects.get(canonical_url=VALUE_SET).id]})
        classes = ExpansionHealth(expansion).classify('concepts')
        self.assertEqual({classes[self.rows[code].id][0] for code in ('code2', 'code3')}, {RELEASE})

        Source.objects.filter(id=self.v1.id).update(public_access=ACCESS_TYPE_NONE, organization=OrganizationFactory())
        classes = ExpansionHealth(Expansion.objects.get(id=self.expansion.id)).classify('concepts')
        self.assertEqual(classes[self.rows['code3'].id][0], MISMATCH)

    def test_one_built_before_its_imports_were_recorded_is_read_as_a_build_now_would(self):
        """Nothing recorded which value sets it evaluated again (built before evaluated_again was): health asks what a
        build now would do (ValueSetImports.is_stable). The forced import is evaluated again, so code2 and code3 still
        came from a release"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.make_default()
        self.value_set({})
        self.reference(system=None, valueset=[VALUE_SET])
        self.build(**{'force-system-version': f'{CODE_SYSTEM}|1.0.0'})
        Expansion.objects.filter(id=self.expansion.id).update(evaluated_again=None)
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertTrue(expansion.versions_apart)
        classes = ExpansionHealth(expansion).classify('concepts')
        self.assertEqual({classes[self.rows[code].id][0] for code in ('code2', 'code3')}, {RELEASE})

    def test_one_built_before_its_imports_were_recorded_still_tells_a_dropped_member(self):
        """Read the same way, an import a build now reads as it is stays as it was: code3, which its value set dropped,
        is out of date"""
        self.assert_dropped_member_is_out_of_date(unrecorded=True)

    def test_a_build_at_request_time_records_nothing(self):
        """For a request under the rules, evaluating an import again: neither its own expansion nor the stored one
        records how it was built (MemberVersions.finish)"""
        self.make_default()
        self.value_set({})
        self.reference(system=None, valueset=[VALUE_SET])
        self.build(OFF)
        stored = Expansion.objects.get(id=self.expansion.id)
        record = (stored.built_under_fhir_rules, stored.evaluated_again)
        self.assertEqual(record, (False, {}))  # evaluated nothing again, without the rules
        evaluation = ExpansionEvaluation(fhir_rules=True)
        with evaluation.at_request_time(30):
            built = Expansion.build_at_request_time(
                self.collection, evaluation, {'force-system-version': f'{CODE_SYSTEM}|1.0.0'})
            row = Expansion.objects.get(id=built.id)
            self.assertTrue(row.concepts.exists())
            self.assertEqual((row.built_under_fhir_rules, row.evaluated_again), (None, None))
        stored = Expansion.objects.get(id=self.expansion.id)
        self.assertEqual((stored.built_under_fhir_rules, stored.evaluated_again), record)

    def test_a_head_an_import_evaluated_again_took_is_resolved_at_head(self):
        """Forced to HEAD, the value set gives code4, which its own expansion, at 1.0.0, doesn't hold: from HEAD"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.make_default()
        self.value_set({'version': '1.0.0'})
        self.reference(system=None, valueset=[VALUE_SET])
        self.build(**{'force-system-version': f'{CODE_SYSTEM}|HEAD'})
        health = ExpansionHealth(Expansion.objects.get(id=self.expansion.id)).compute()
        self.assertIn(self.source.uri, health['head_resolved_repositories'])

    def test_health_still_tells_an_import_its_value_set_dropped_a_member(self):
        """Read as before when the build reads the value set's expansion as it is: it holds only code1 now, so code3 is
        out of date"""
        self.assert_dropped_member_is_out_of_date()

    def test_a_parameter_that_leaves_the_import_as_it_is_doesnt_hide_it(self):
        self.assert_dropped_member_is_out_of_date(**{'force-system-version': f'{CODE_SYSTEM}|1.0.0'})

    def test_an_import_read_as_it_was_is_read_so_when_its_value_set_now_imports_another(self):
        """The build read the value set's expansion as it was. Rebuilt since to import another value set, which a build
        now would evaluate again, it no longer holds code3: health reads the import as the build did
        (Expansion.evaluated_again), so code3 is still out of date"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.make_default()
        value_set = self.value_set({'version': '1.0.0'})
        include = self.reference(system=None, valueset=[VALUE_SET])
        self.build()
        self.assertEqual(Expansion.objects.get(id=self.expansion.id).evaluated_again, {str(include.id): []})
        self.value_set({'version': '1.0.0', 'code': 'code1'}, url=OTHER_VALUE_SET)
        CollectionReference.objects.filter(collection=value_set).delete()
        self.reference(collection=value_set, system=None, valueset=[OTHER_VALUE_SET])
        self.build(expansion=value_set.expansion)
        classes = ExpansionHealth(Expansion.objects.get(id=self.expansion.id)).classify('concepts')
        self.assertEqual(classes[self.rows['code3'].id][0], MISMATCH)
        # an exclusion added since, which a build evaluates it again for, doesn't make the include's reading its own
        exclusion = self.reference(version='1.0.0', code='code2', valueset=[VALUE_SET], include=False)
        self.expansion.add_references([exclusion], index=False, evaluation=ON)
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertEqual(expansion.evaluated_again, {str(include.id): [], str(exclusion.id): [value_set.id]})
        classes = ExpansionHealth(expansion).classify('concepts')
        self.assertEqual(classes[self.rows['code3'].id][0], MISMATCH)

    def test_a_removal_doesnt_make_an_import_read_as_it_was_evaluated_again(self):
        """Its re-add evaluates the value set again, rebuilt since to import another, for the code another include
        selected too: the include's own reading, and so code3's mismatch, stay as the build made them"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.make_default()
        value_set = self.value_set({'version': '1.0.0'})
        include = self.reference(system=None, valueset=[VALUE_SET])
        separate = self.reference(version='1.0.0', code='code1')
        self.build()
        self.value_set({'version': '1.0.0', 'code': 'code1'}, url=OTHER_VALUE_SET)
        CollectionReference.objects.filter(collection=value_set).delete()
        self.reference(collection=value_set, system=None, valueset=[OTHER_VALUE_SET])
        self.build(expansion=value_set.expansion)
        self.expansion.delete_references([separate])
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertEqual(expansion.evaluated_again, {str(include.id): []})
        classes = ExpansionHealth(expansion).classify('concepts')
        self.assertEqual(classes[self.rows['code3'].id][0], MISMATCH)

    def test_a_second_removal_with_the_switch_off_leaves_the_build_rules(self):
        """The first removal with the switch off clears versions_apart, so the second re-adds by OCL's own path, which
        the value set include makes read the switch. Still a removal, it leaves the members' rules as the build made
        them"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.make_default()
        self.value_set({'version': '1.0.0'})
        self.reference(system=None, valueset=[VALUE_SET])
        removed = [self.reference(version='2.0.0', code='code4'), self.reference(version='2.0.0', code='code1')]
        self.build()
        self.assertTrue(Expansion.objects.get(id=self.expansion.id).versions_apart)
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, False)
        for reference in removed:  # each as a request finds the expansion
            Expansion.objects.get(id=self.expansion.id).delete_references([reference])
            self.assertTrue(Expansion.objects.get(id=self.expansion.id).built_under_fhir_rules)
        self.assertIsNone(Expansion.objects.get(id=self.expansion.id).versions_apart)

    def assert_dropped_member_is_out_of_date(self, unrecorded=False, **parameters):
        """`unrecorded`: as one built before evaluated_again was recorded"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.make_default()
        value_set = self.value_set({'version': '1.0.0'})
        self.reference(system=None, valueset=[VALUE_SET])
        self.build(**parameters)
        if unrecorded:
            Expansion.objects.filter(id=self.expansion.id).update(evaluated_again=None)
        CollectionReference.objects.filter(collection=value_set).delete()
        self.reference(collection=value_set, version='1.0.0', code='code1')
        self.build(expansion=value_set.expansion)
        classes = ExpansionHealth(Expansion.objects.get(id=self.expansion.id)).classify('concepts')
        self.assertNotEqual(classes[self.rows['code1'].id][0], MISMATCH)
        self.assertEqual(classes[self.rows['code3'].id][0], MISMATCH)

    def test_a_dry_run_rebuild_shows_each_version(self):
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build()
        CollectionReference.objects.filter(collection=self.collection, version='1.0.0').delete()

        report = self.expansion.dry_run_rebuild()

        self.assertEqual(report['concept_versions'], {'added': 0, 'removed': 1, 'changed': 2})
        self.assertEqual(report['concepts'], {'added': 0, 'removed': 1, 'changed': 0})  # code3; the newest stay
        changes = {change['before'][0][1] if change['before'] else None: change for change in report['unattributed']
                   if change['type'] == 'concept_versions'}
        self.assertEqual(changes[self.rows['code1'].uri]['after'], [[self.v2.uri, self.rows['code1'].uri]])
        self.assertEqual(ConceptMembership.objects.filter(expansion_id=self.expansion.id).count(), 6)  # rolled back

    def test_without_the_rules_a_dry_run_reports_as_before(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(OFF)
        self.assertNotIn('concept_versions', self.expansion.dry_run_rebuild())
        self.assertNotIn('concept_versions', self.expansion.get_rebuild_snapshot())

    def test_a_comparison_tells_a_version_from_a_change(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        newer = OrganizationCollectionFactory(
            organization=self.source.organization, mnemonic=self.collection.mnemonic, version='v2')
        expansion = ExpansionFactory(collection_version=newer, mnemonic='e2')
        self.reference(collection=newer, version='2.0.0')
        self.build(ON, expansion)

        # by source and code, as any comparison of expansions: the newest version of each concept
        compared = Expansion.get_checksum_map(self.expansion, 'concepts')['active']
        self.assertEqual(compared[get_source_key(self.source.id, 'code2')]['id'], self.code2_v2.id)
        result = Expansion.compare(self.expansion, expansion, verbosity=2)
        self.assertEqual((result['meta']['version1']['concepts'], result['meta']['version2']['concepts']), (4, 3))
        self.assertEqual(result['concept_versions'], {'added': [], 'removed': [
            {'concept': self.heads[code].uri, 'version': '1.0.0'} for code in ('code1', 'code2', 'code3')]})

        # the same concept version, only its version changed: told apart
        CollectionReference.objects.filter(collection=newer).update(version='1.0.0')
        self.build(ON, expansion)
        CollectionReference.objects.filter(collection=self.collection, version='1.0.0').delete()
        self.build(ON)
        versions = Expansion.changelog(self.expansion, expansion)['concept_versions']
        self.assertIn({'concept': self.heads['code1'].uri, 'version': '2.0.0'}, versions['removed'])
        self.assertIn({'concept': self.heads['code1'].uri, 'version': '1.0.0'}, versions['added'])

        # one side built without the rules: by the versions it recorded; neither: as before
        self.build(OFF)
        self.assertIn({'concept': self.heads['code1'].uri, 'version': '2.0.0'},
                      Expansion.compare(self.expansion, expansion)['concept_versions']['removed'])
        self.build(OFF, expansion)
        self.assertNotIn('concept_versions', Expansion.compare(self.expansion, expansion))

    def test_a_comparison_tells_apart_concepts_of_two_sources_with_one_code(self):
        other = OrganizationSourceFactory(organization=self.source.organization)
        shared = ConceptFactory(parent=other, mnemonic='code2').get_latest_version()
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        self.expansion.concepts.add(shared)
        newer = ExpansionFactory(collection_version=self.collection, mnemonic='e2')
        self.build(ON, newer)
        result = Expansion.compare(self.expansion, newer, verbosity=2)
        self.assertEqual((result['meta']['version1']['concepts'], result['meta']['version2']['concepts']), (5, 4))
        self.assertEqual(
            result['concepts']['removed'], {'total': 1, 'mnemonic': [f'{other.uri}concepts/code2/']})

    def test_a_comparison_names_only_public_versions(self):
        self.build(ON)
        concept = ConceptFactory(parent=self.source, mnemonic='private').get_latest_version()
        hidden = self.release('secret-1', concept, public_access='None')
        ConceptMembership.objects.create(expansion_id=self.expansion.id, concept=concept, source_version=hidden)
        self.expansion.concepts.add(concept)
        other = ExpansionFactory(collection_version=self.collection, mnemonic='e3')
        self.assertEqual(Expansion.compare(other, self.expansion)['concept_versions']['added'], [
            {'concept': concept.versioned_object.uri, 'version': None}])

    def test_fhir_expand_lists_each_version(self):
        self.collection.canonical_url = VALUE_SET
        self.collection.save()
        version = OrganizationCollectionFactory(
            organization=self.source.organization, mnemonic=self.collection.mnemonic, version='v1', released=True,
            canonical_url=VALUE_SET)
        expansion = ExpansionFactory(collection_version=version, mnemonic='autoexpand-v1')
        version.expansion_uri = expansion.uri
        version.save()
        self.reference(collection=version, version='1.0.0')
        self.reference(collection=version, version='2.0.0')
        self.build(ON, expansion)

        response = APIClient().get('/fhir/ValueSet/$expand/', {'url': VALUE_SET, 'count': 4, 'offset': 1})

        self.assertEqual(response.status_code, 200, response.data)
        found = response.data['expansion']
        self.assertEqual(found['total'], 6)
        self.assertEqual([(member['code'], member['version']) for member in found['contains']], [
            ('code1', '2.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0'), ('code4', '2.0.0')])
        self.assertEqual([parameter['valueUri'] for parameter in found['parameter']
                          if parameter['name'] == 'used-codesystem'], [f'{CODE_SYSTEM}|1.0.0', f'{CODE_SYSTEM}|2.0.0'])


class EquivalenceTest(MemberVersionsTestMixin, OCLTestCase):
    """
    Each case built three ways: without the rules, with the toggle left to decide (it's off), and with the rules on.
    The first two must be identical in everything a build makes, and, where no concept is selected in two versions of
    its source, so must the third: the rules change only what two versions of one concept make.
    """

    def setUp(self):
        super().setUp()
        self.collection.expansion_uri = self.expansion.uri  # its references then hold their results
        self.collection.save()
        self.expansion.built_with = VERSION_EXPANSION_LATEST
        self.expansion.save()

    def snapshot(self, evaluation, **parameters):
        self.expansion.parameters = parameters
        self.expansion.save()
        references = list(self.collection.references.order_by('id'))
        self.expansion.add_references(
            references, index=False, is_adding_all=True, force_reevaluate=True, evaluation=evaluation)
        expansion = Expansion.objects.get(id=self.expansion.id)
        return {
            'concepts': sorted(expansion.concepts.values_list('id', flat=True)),
            'mappings': sorted(expansion.mappings.values_list('id', flat=True)),
            **{relation: sorted(getattr(expansion, relation).values_list('id', flat=True))
               for relation in Expansion.REPO_VERSION_RELATIONS},
            'unresolved': expansion.unresolved_repo_versions,
            'reasons': [reference.unresolved_reason for reference in references],
            'written_back': sorted(CollectionReference.concepts.through.objects.filter(
                reference__collection=self.collection).values_list('reference_id', 'concept_id')),
            'resolved': sorted(self.collection.references.filter(last_resolved_at=None).values_list('id', flat=True)),
        }

    def assert_equivalent(self, same_with_rules=True, **parameters):
        off = self.snapshot(OFF, **parameters)
        self.assertEqual(self.snapshot(None, **parameters), off)
        on = self.snapshot(ON, **parameters)
        if same_with_rules:
            self.assertEqual(on, off)
        else:
            self.assertNotEqual(on['concepts'], off['concepts'])
        return off, on

    def test_one_version_with_codes_and_an_exclusion(self):
        self.reference(version='2.0.0')
        self.reference(code='code1')
        self.reference(code='nothing')
        self.reference(version='2.0.0', code='code4', include=False)
        self.assert_equivalent()

    def test_head_and_concept_versions(self):
        self.reference(version='HEAD', code='code3')
        self.reference(code='code2', resource_version=self.rows['code2'].version)
        self.reference(version='2.0.0', code='code1')
        self.assert_equivalent()

    def test_parameters(self):
        Concept.objects.filter(id=self.rows['code4'].id).update(retired=True)
        self.reference()
        self.reference(code='code3', version='1.0.0', include=False)
        self.assert_equivalent(activeOnly=True)
        self.assert_equivalent(**{'system-version': f'{CODE_SYSTEM}|1.0.0'})

    def test_unresolved_references(self):
        self.reference(version='9.9.9')
        self.reference(system='http://example.org/CodeSystem/unknown')
        self.reference(version='2.0.0', code='code4')
        self.assert_equivalent()

    def test_two_versions_differ_only_with_the_rules(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        off, on = self.assert_equivalent(same_with_rules=False)
        self.assertEqual(set(on['concepts']) - set(off['concepts']), {self.rows['code2'].id})
        self.assertEqual({key: value for key, value in on.items() if key != 'concepts'},
                         {key: value for key, value in off.items() if key != 'concepts'})


class EdgeCasesTest(MemberVersionsTestMixin, OCLTestCase):
    """Adds one request at a time, exclusions in other versions, an import's own parameters, HEAD as a version, other
    sources' concepts, and releases the caller isn't shown"""

    def test_references_added_one_request_at_a_time(self):
        """Each add sees one version, but the expansion recorded the other: kept apart"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.expansion.add_references([self.reference(version='1.0.0')], index=False)
        self.expansion.add_references([self.reference(version='2.0.0')], index=False)
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', 'source_version__version')), ALL)

    def test_an_exclusion_its_own_version_has_nothing_for(self):
        """code3, listed with no version, isn't in its default (2.0.0), but it can be at 1.0.0, which has it"""
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.reference(code='code3', include=False)
        self.assertEqual(self.members(ON), ALL - {('code3', '1.0.0')})

    def test_an_import_s_parameters_apply_at_another_version(self):
        Concept.objects.filter(id=self.rows['code3'].id).update(retired=True)
        self.value_set({}, activeOnly=True)
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code2', '1.0.0')})

    def test_an_exclusion_of_a_release_and_head(self):
        """HEAD is a version too: versionsMatch false keeps an exclusion of 1.0.0 to 1.0.0"""
        self.reference(version='HEAD')
        self.reference(version='1.0.0', include=False)
        self.assertEqual(self.members(ON, **{VERSIONS_MATCH: 'false'}), {
            ('code1', 'HEAD'), ('code2', 'HEAD'), ('code3', 'HEAD'), ('code4', 'HEAD')})
        self.assertEqual(self.members(ON, **{VERSIONS_MATCH: None}), {('code4', 'HEAD')})

    def test_an_exclusion_that_reaches_another_source(self):
        """A concept of another source a cascade reached goes when the exclusion's own selection holds it"""
        other = OrganizationSourceFactory(organization=self.source.organization)
        reached = ConceptFactory(parent=other).get_latest_version()
        self.reference(version='1.0.0', code='code1', cascade='sourcetoconcepts')
        self.reference(version='2.0.0')
        self.reference(version='1.0.0', code='code1', cascade='sourcetoconcepts', include=False)

        def cascade(_reference, concepts, mappings, *_):
            return Concept.objects.filter(id__in=[*concepts.values_list('id', flat=True), reached.id]), mappings
        with patch('core.collections.models.CollectionReference._apply_cascade', cascade):
            self.assertEqual(self.members(ON), {('code2', '2.0.0'), ('code4', '2.0.0'), ('code1', '2.0.0')})

    def test_fhir_expand_leaves_out_what_only_hidden_releases_selected(self):
        version = OrganizationCollectionFactory(
            organization=self.source.organization, mnemonic=self.collection.mnemonic, version='v1', released=True,
            canonical_url=VALUE_SET)
        self.collection.canonical_url = VALUE_SET
        self.collection.save()
        expansion = ExpansionFactory(collection_version=version, mnemonic='autoexpand-v1')
        version.expansion_uri = expansion.uri
        version.save()
        self.reference(collection=version, version='1.0.0')
        self.reference(collection=version, version='2.0.0')
        self.build(ON, expansion)
        self.v1.retired = True
        self.v1.save()

        found = APIClient().get('/fhir/ValueSet/$expand/', {'url': VALUE_SET}).data['expansion']

        self.assertEqual(found['total'], 3)
        self.assertEqual(sorted((member['code'], member['version']) for member in found['contains']), [
            ('code1', '2.0.0'), ('code2', '2.0.0'), ('code4', '2.0.0')])

    def test_a_deleted_release_leaves_its_members_without_a_version(self):
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        self.v1.__class__.objects.filter(id=self.v1.id).delete()
        self.assertIn(self.rows['code3'].id, self.concepts())
        self.assertIn((self.heads['code3'].uri, None), self.expansion.get_concept_versions())
        # an unrelated add keeps them
        self.expansion.add_references([self.reference(version='2.0.0', code='code4')], index=False, evaluation=ON)
        self.assertIn(self.rows['code3'].id, self.concepts())

    def test_a_reference_with_value_sets_in_a_build_that_reads_saved_results(self):
        """Evaluated again with the expansion's parameters: force-system-version takes it to 2.0.0"""
        self.value_set({'version': '2.0.0', 'code': 'code4'})
        self.expansion.mnemonic = self.expansion.auto_generated_mnemonic
        self.expansion.parameters = {'force-system-version': f'{CODE_SYSTEM}|2.0.0'}
        self.expansion.save()
        self.reference(version='1.0.0', valueset=[VALUE_SET]).concepts.set([])
        self.expansion.add_references(self.collection.references.all(), index=False, evaluation=ON)
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', 'source_version__version')), {('code4', '2.0.0')})

    def test_an_import_s_own_force_system_version(self):
        """Its unversioned include is forced to 2.0.0, so it can't be at 1.0.0: all of its includes count"""
        self.value_set({}, **{'force-system-version': f'{CODE_SYSTEM}|2.0.0'})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code2', '1.0.0')})

    def test_an_import_of_an_import(self):
        """B intersects A (code2 from 2.0.0) with any version; B's include can be at 1.0.0, and there A holds code2:
        the version it lists can't be at 1.0.0, so all of A's includes count"""
        self.value_set({'version': '2.0.0', 'code': 'code2'}, url='http://example.org/ValueSet/a')
        self.value_set({'version': '*', 'valueset': ['http://example.org/ValueSet/a']})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code2', '1.0.0')})

    def test_value_sets_that_lead_back_to_themselves(self):
        a_url, b_url = 'http://example.org/ValueSet/a', 'http://example.org/ValueSet/b'
        self.value_set({'valueset': [b_url]}, url=a_url)
        self.value_set({'valueset': [a_url]}, url=b_url)
        self.reference(version='1.0.0', valueset=[b_url])
        self.assertEqual(self.members(ON), set())  # it ends

    def test_an_exclusion_of_a_value_set_by_concept(self):
        """The value set's HEAD members became their latest versions: they're still the same concepts at HEAD"""
        collection = self.value_set({'version': 'HEAD'})
        Expansion.replace_head_memberships(collection.expansion)
        self.reference(version='HEAD')
        self.reference(system=None, valueset=[VALUE_SET], include=False)
        self.assertEqual(self.members(ON), set())

    def test_fhir_expand_reports_a_head_member_once(self):
        """code4 only HEAD selected: reported as before, in 2.0.0; the others only in 1.0.0, never again from HEAD"""
        version = OrganizationCollectionFactory(
            organization=self.source.organization, mnemonic=self.collection.mnemonic, version='v1', released=True,
            canonical_url=VALUE_SET)
        self.collection.canonical_url = VALUE_SET
        self.collection.save()
        expansion = ExpansionFactory(collection_version=version, mnemonic='autoexpand-v1')
        version.expansion_uri = expansion.uri
        version.save()
        self.reference(collection=version, version='HEAD')
        self.reference(collection=version, version='1.0.0')
        self.build(ON, expansion)

        found = APIClient().get('/fhir/ValueSet/$expand/', {'url': VALUE_SET}).data['expansion']

        self.assertEqual(sorted((member['code'], member['version']) for member in found['contains']), [
            ('code1', '1.0.0'), ('code2', '1.0.0'), ('code3', '1.0.0'), ('code4', '2.0.0')])
        self.assertEqual(found['total'], 4)

    def test_saved_results_of_a_reference_with_value_sets_are_evaluated_again(self):
        """An auto-generated expansion reads saved results, but what was saved for one with value sets held them by
        concept version: it's evaluated again"""
        self.value_set({'version': '1.0.0', 'code': 'code2'})
        self.expansion.mnemonic = self.expansion.auto_generated_mnemonic
        self.expansion.save()
        self.reference(version='2.0.0', valueset=[VALUE_SET]).concepts.set([])
        self.expansion.add_references(self.collection.references.all(), index=False, evaluation=ON)
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', 'source_version__version')), {('code2', '2.0.0')})


class TransitionsTest(MemberVersionsTestMixin, OCLTestCase):
    """An expansion built under one set of rules and then added to under the other"""

    def make_default(self):
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.expansion.built_with = VERSION_EXPANSION_LATEST
        self.expansion.save()

    def test_built_without_the_rules_then_added_to_under_them(self):
        """What it held was kept by concept version (no 1.0.0 code2), and it stays so until it's rebuilt"""
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(OFF)
        before = self.concepts()
        self.assertNotIn(self.rows['code2'].id, before)
        self.expansion.add_references([self.reference(version='1.0.0', code='code2')], index=False, evaluation=ON)
        self.assertEqual(self.concepts(), before)
        self.assertFalse(ConceptMembership.objects.exists())
        self.assertIsNone(Expansion.objects.get(id=self.expansion.id).versions_apart)
        self.build(ON)
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', 'source_version__version')), ALL)

    def test_a_reference_deleted_without_the_rules(self):
        """Nothing touches the memberships, and the re-add rebuilds it as OCL builds"""
        self.make_default()
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.reference(version='2.0.0', code='code4')
        self.build(ON)
        with CaptureQueriesContext(connection) as queries:
            self.expansion.delete_references(list(self.collection.references.filter(code='code4')))
        self.assertEqual([query['sql'] for query in queries.captured_queries if MEMBERSHIPS_TABLE in query['sql']],
                         [])
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertIsNone(expansion.versions_apart)
        self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), {
            self.rows['code1'].id, self.code2_v2.id, self.rows['code3'].id, self.rows['code4'].id})

    def test_an_edit_once_they_are_off_again_rebuilds_nothing(self):
        """Locked to 1.0.0, where a rebuild would leave code2 at its older version, and no code4"""
        self.reference()
        self.build(ON)
        before = self.concepts()
        self.expansion.evaluated_source_versions.set([self.v1])
        self.expansion.add_references([self.reference(version='1.0.0', code='code3')], index=False, evaluation=OFF)
        self.assertEqual(self.concepts(), before | {self.rows['code3'].id})
        self.assertEqual(self.locks(), {'1.0.0'})
        self.assertIsNone(Expansion.objects.get(id=self.expansion.id).versions_apart)

    def rebuild(self, evaluation):
        self.expansion.seed_children(index=False, force_reevaluate=True, evaluation=evaluation, keep_locks=True)

    def locks(self, relation='evaluated_source_versions'):
        return set(getattr(self.expansion, relation).values_list('version', flat=True))

    def test_a_rebuild_for_the_rules_drops_the_locks_no_reference_used(self):
        """Two versions recorded for one source, as its older builds left them: its references all take the newer, so
        once rebuilt under the rules it uses one version, and has nothing newer to move to. An edit leaves them"""
        self.make_default()
        self.reference()
        self.build(OFF)
        self.expansion.evaluated_source_versions.set([self.v1, self.v2])
        self.expansion.add_references([self.reference(code='code4')], index=False, evaluation=ON)
        self.assertEqual(self.locks(), {'1.0.0', '2.0.0'})
        self.rebuild(ON)
        self.assertEqual(self.locks(), {'2.0.0'})
        expansion = Expansion.objects.get(id=self.expansion.id)
        self.assertNotIn(
            'duplicate_repo_versions', [reason['code'] for reason in ExpansionHealth(expansion).compute()['reasons']])
        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

    def test_a_rebuild_for_the_rules_keeps_the_lock_its_references_use(self):
        self.reference()
        self.build(OFF)
        self.expansion.evaluated_source_versions.set([self.v1])
        self.expansion.add_references([self.reference(version='2.0.0', code='code4')], index=False, evaluation=ON)
        self.assertEqual((self.locks(), self.locks('explicit_source_versions')), ({'1.0.0'}, {'2.0.0'}))

    def test_a_rebuild_for_the_rules_keeps_the_lock_a_concept_version_was_found_by(self):
        """A reference to a concept version takes the locked release that holds it, and records it as its own: the lock
        was used, so what's added next is evaluated in it too"""
        code1 = self.rows['code1']
        self.reference(code='code1', resource_version=code1.version)
        self.build(OFF)
        self.expansion.explicit_source_versions.clear()
        self.expansion.evaluated_source_versions.set([self.v1])
        self.expansion.add_references(
            [self.reference(code='code3', resource_version=self.rows['code3'].version)], index=False, evaluation=ON)
        self.assertEqual((self.locks(), self.locks('explicit_source_versions')), ({'1.0.0'}, {'1.0.0'}))

    def test_a_concept_version_s_lock_goes_when_other_references_took_another(self):
        self.reference(code='code3', resource_version=self.rows['code3'].version)  # only 1.0.0 holds it
        self.reference(code='code1')
        self.build(OFF)
        self.expansion.evaluated_source_versions.set([self.v1, self.v2])
        self.rebuild(ON)
        self.assertEqual((self.locks(), self.locks('explicit_source_versions')), ({'2.0.0'}, {'1.0.0'}))

    def test_a_rebuild_for_the_rules_drops_the_value_set_locks_no_reference_used(self):
        value_set, releases = self.value_set({'code': 'code1'}), []
        for label in ('v1', 'v2'):
            release = OrganizationCollectionFactory(
                organization=value_set.organization, mnemonic=value_set.mnemonic, version=label, released=True,
                canonical_url=VALUE_SET)
            release.expansion_uri = ExpansionFactory(collection_version=release, mnemonic=f'autoexpand-{label}').uri
            release.save()
            self.reference(collection=release, code='code1')
            self.build(ON, release.expansion)
            releases.append(release)
        self.reference(valueset=[VALUE_SET])
        self.reference(code='code4')
        self.build(OFF)
        self.expansion.evaluated_collection_versions.set(releases)
        self.rebuild(ON)
        self.assertEqual(self.concepts(), {self.rows['code1'].id, self.rows['code4'].id})
        self.assertEqual(self.locks('evaluated_collection_versions'), {'v2'})

    def test_a_rebuild_without_the_rules_keeps_every_lock(self):
        self.reference()
        self.build(ON)
        Expansion.objects.filter(id=self.expansion.id).update(versions_apart=True)
        self.expansion.refresh_from_db()
        self.expansion.evaluated_source_versions.set([self.v1, self.v2])
        self.expansion.add_references([self.reference(code='code4')], index=False, evaluation=OFF)
        self.assertIsNone(self.expansion.versions_apart)  # rebuilt
        self.assertEqual(self.locks(), {'1.0.0', '2.0.0'})

    def test_an_import_s_default_value_set_version(self):
        """B, read again at 1.0.0, reads A in the version its own default-valueset-version names (v1), not the
        latest (v2)"""
        a_url = 'http://example.org/ValueSet/a'
        a_head = OrganizationCollectionFactory(organization=self.source.organization, canonical_url=a_url)
        for label, fields in (
                ('v1', {'version': '1.0.0', 'code': 'code1'}), ('v2', {'version': '2.0.0', 'code': 'code4'})):
            version = OrganizationCollectionFactory(
                organization=a_head.organization, mnemonic=a_head.mnemonic, version=label, released=True,
                canonical_url=a_url)
            expansion = ExpansionFactory(collection_version=version, mnemonic=f'autoexpand-{label}')
            version.expansion_uri = expansion.uri
            version.save()
            self.reference(collection=version, **fields)
            self.build(ON, expansion)
        self.value_set({'version': '*', 'valueset': [a_url]}, **{'default-valueset-version': f'{a_url}|v1'})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code1', '1.0.0')})

    def test_an_import_s_exclusion_of_a_value_set(self):
        """B's 1.x include, read again at 1.0.0, loses what B's exclusion of A holds there"""
        self.release('1.2.0', self.rows['code1'], self.code2_v2)
        a_url = 'http://example.org/ValueSet/a'
        self.value_set({'version': '1.0.0', 'code': 'code3'}, url=a_url)
        self.value_set({'version': '1.x'}, {'system': None, 'valueset': [a_url], 'include': False})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code1', '1.0.0'), ('code2', '1.0.0')})

    def fhir_value_set(self, *references):
        version = OrganizationCollectionFactory(
            organization=self.source.organization, mnemonic=self.collection.mnemonic, version='v1', released=True,
            canonical_url=VALUE_SET)
        self.collection.canonical_url = VALUE_SET
        self.collection.save()
        expansion = ExpansionFactory(collection_version=version, mnemonic='autoexpand-v1')
        version.expansion_uri = expansion.uri
        version.save()
        for fields in references:
            self.reference(collection=version, **fields)
        self.build(ON, expansion)
        return expansion

    def test_fhir_expand_filters_after_choosing_the_reported_members(self):
        """code2's 1.0.0 version is retired: activeOnly leaves it out, and HEAD's code2 doesn't stand in for it"""
        self.fhir_value_set({'version': 'HEAD'}, {'version': '1.0.0'})
        Concept.objects.filter(id=self.rows['code2'].id).update(retired=True)
        found = APIClient().get('/fhir/ValueSet/$expand/', {'url': VALUE_SET, 'activeOnly': 'true'}).data['expansion']
        self.assertEqual(sorted((member['code'], member['version']) for member in found['contains']), [
            ('code1', '1.0.0'), ('code3', '1.0.0'), ('code4', '2.0.0')])

    def test_fhir_expand_reports_a_concept_of_unknown_version_once(self):
        self.fhir_value_set({'version': 'HEAD'}, {'version': '1.0.0'})
        self.v1.__class__.objects.filter(id=self.v1.id).delete()
        found = APIClient().get('/fhir/ValueSet/$expand/', {'url': VALUE_SET}).data['expansion']
        codes = [member['code'] for member in found['contains']]
        self.assertEqual(sorted(codes), ['code1', 'code2', 'code3', 'code4'])
        self.assertEqual(found['total'], 4)


class LateDecisionsTest(MemberVersionsTestMixin, OCLTestCase):
    """The rules met after a build started, expressions deleted without them, an import's exclusion of a value set and
    a code, and a rebuild from the references given"""

    def test_a_build_that_reads_saved_results_and_then_meets_a_second_version(self):
        """An auto-generated expansion that recorded 1.0.0 (its code isn't there) is given a code from 2.0.0 with the
        toggle on: rebuilt under the rules, not left with nothing to record"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        self.expansion.mnemonic = self.expansion.auto_generated_mnemonic
        self.expansion.save()
        self.expansion.add_references([self.reference(version='1.0.0', code='code4')], index=False)
        self.assertEqual(self.concepts(), set())
        self.expansion.add_references([self.reference(version='2.0.0', code='code4')], index=False)
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', 'source_version__version')), {('code4', '2.0.0')})

    def test_all_expressions_deleted_without_the_rules(self):
        """Nothing touches the memberships, and it no longer keeps versions apart: a later build under the rules
        never brings the deleted members back"""
        self.reference(version='1.0.0')
        self.reference(version='2.0.0')
        self.build(ON)
        self.expansion.delete_expressions('*')
        self.assertIsNone(Expansion.objects.get(id=self.expansion.id).versions_apart)
        self.assertTrue(ConceptMembership.objects.filter(expansion_id=self.expansion.id).exists())
        CollectionReference.objects.filter(collection=self.collection).delete()
        self.expansion.add_references([self.reference(version='2.0.0', code='code4')], index=False, evaluation=ON)
        self.assertEqual(self.concepts(), {self.rows['code4'].id})

    def test_an_import_s_exclusion_of_a_value_set_and_a_code(self):
        """B's 1.x include, read again at 1.0.0, loses only the code its exclusion of A names"""
        self.release('1.2.0', self.rows['code1'], self.code2_v2)
        a_url = 'http://example.org/ValueSet/a'
        self.value_set({'version': '1.0.0'}, url=a_url)
        self.value_set({'version': '1.x'}, {'system': None, 'valueset': [a_url], 'code': 'code1', 'include': False})
        self.reference(version='1.0.0', valueset=[VALUE_SET])
        self.assertEqual(self.members(ON), {('code2', '1.0.0'), ('code3', '1.0.0')})

    def test_a_rebuild_for_new_rules_reads_only_the_references_it_was_given(self):
        """A default expansion that starts from what was saved for its references, which doesn't say which version
        selected what"""
        set_toggle(EXPANSION_FHIR_RULES_TOGGLE, True)
        first, second = self.reference(version='1.0.0'), self.reference(version='2.0.0')
        self.reference(version='2.0.0', code='code4', include=False)  # still in the collection, not given
        self.build(OFF)
        self.expansion.add_references([first, second], index=False, is_adding_all=True)
        self.assertEqual(set(ConceptMembership.objects.filter(expansion_id=self.expansion.id).values_list(
            'concept__mnemonic', 'source_version__version')), ALL)
