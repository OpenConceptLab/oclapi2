from io import StringIO
from unittest.mock import patch, Mock
from uuid import UUID

import factory
from django.core.exceptions import ValidationError
from django.core.management import call_command, CommandError

from core.common.constants import HEAD, OPENMRS_VALIDATION_SCHEMA
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.mappings.serializers import MappingMinimalSerializer, MappingVersionDetailSerializer, \
    MappingDetailSerializer, \
    MappingVersionListSerializer, MappingListSerializer, MappingReverseMinimalSerializer
from core.mappings.tests.factories import MappingFactory
from core.orgs.models import Organization
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.users.models import UserProfile


class MappingTest(OCLTestCase):
    def test_mapping(self):
        self.assertEqual(Mapping(mnemonic='foobar').mapping, 'foobar')

    def test_get_search_document(self):
        self.assertEqual(Mapping.get_search_document(), MappingDocument)

    def test_source(self):
        self.assertIsNone(Mapping().source)
        self.assertEqual(Mapping(parent=Source(mnemonic='source')).source, 'source')

    def test_parent_source(self):
        source = Source(mnemonic='source')
        self.assertEqual(Mapping(parent=source).parent_source, source)

    def test_from_source_owner_mnemonic(self):
        from_concept = ConceptFactory(
            parent=OrganizationSourceFactory(mnemonic='foobar', organization=OrganizationFactory(mnemonic='org-foo'))
        )
        mapping = Mapping(from_concept=from_concept, from_source=from_concept.parent)

        self.assertEqual(mapping.from_source_owner_mnemonic, 'org-foo')

    def test_to_source_owner_mnemonic(self):
        to_concept = ConceptFactory(
            parent=OrganizationSourceFactory(mnemonic='foobar', organization=OrganizationFactory(mnemonic='org-foo'))
        )
        mapping = Mapping(to_concept=to_concept)

        self.assertEqual(mapping.to_source_owner_mnemonic, 'org-foo')

    def test_from_source_shorthand(self):
        from_concept = ConceptFactory(
            parent=OrganizationSourceFactory(mnemonic='foobar', organization=OrganizationFactory(mnemonic='org-foo'))
        )
        mapping = Mapping(from_concept=from_concept)

        self.assertEqual(mapping.from_source_shorthand, 'org-foo:foobar')

    def test_to_source_shorthand(self):
        to_concept = ConceptFactory(
            parent=OrganizationSourceFactory(mnemonic='foobar', organization=OrganizationFactory(mnemonic='org-foo'))
        )
        mapping = Mapping(to_concept=to_concept)

        self.assertEqual(mapping.to_source_shorthand, 'org-foo:foobar')

    def test_from_concept_shorthand(self):
        from_concept = ConceptFactory(
            mnemonic='concept-foo',
            parent=OrganizationSourceFactory(
                mnemonic='source-foo', organization=OrganizationFactory(mnemonic='org-foo')
            )
        )
        mapping = Mapping(from_concept=from_concept, from_concept_code='concept-foo', from_source=from_concept.parent)

        self.assertEqual(mapping.from_concept_shorthand, 'org-foo:source-foo:concept-foo')

    def test_to_concept_shorthand(self):
        to_concept = ConceptFactory(
            mnemonic='concept-foo',
            parent=OrganizationSourceFactory(
                mnemonic='source-foo', organization=OrganizationFactory(mnemonic='org-foo')
            )
        )
        mapping = Mapping(to_concept=to_concept)

        self.assertEqual(mapping.to_concept_shorthand, 'org-foo:source-foo:concept-foo')

    def test_get_to_source(self):
        mapping = Mapping()

        self.assertIsNone(mapping.get_to_source())

        source = Source(id=123)
        mapping = Mapping(to_source=source)

        self.assertEqual(mapping.get_to_source(), source)

        concept = ConceptFactory()
        mapping = Mapping(to_concept=concept)

        self.assertEqual(mapping.get_to_source(), concept.parent)

    def test_get_to_concept_name(self):
        mapping = Mapping()

        self.assertIsNone(mapping.get_to_concept_name())

        mapping = Mapping(to_concept_name='to-concept-name')

        self.assertEqual(mapping.get_to_concept_name(), 'to-concept-name')

        concept = ConceptFactory(names=[ConceptNameFactory.build()])
        self.assertIsNotNone(concept.display_name)

        mapping = Mapping(to_concept=concept)

        self.assertEqual(mapping.get_to_concept_name(), concept.display_name)

    def test_owner(self):
        org = Organization(id=123)
        user = UserProfile(id=123)

        self.assertIsNone(Mapping().owner)
        self.assertEqual(Mapping(parent=Source(organization=org)).owner, org)
        self.assertEqual(Mapping(parent=Source(user=user)).owner, user)

    def test_owner_name(self):
        org = Organization(id=123, mnemonic='org')
        user = UserProfile(id=123, username='user')

        self.assertEqual(Mapping().owner_name, '')
        self.assertEqual(
            Mapping(parent=Source(organization=org), uri='/orgs/org/sources/source/mappings/m1/').owner_name,
            'org'
        )
        self.assertEqual(
            Mapping(parent=Source(user=user), uri='/users/user/sources/source/mappings/m1/').owner_name,
            'user'
        )

    def test_owner_type(self):
        org = Organization(id=123, mnemonic='org')
        user = UserProfile(id=123, username='user')

        self.assertIsNone(Mapping().owner_type)
        self.assertEqual(
            Mapping(parent=Source(organization=org), uri='/orgs/org/sources/source/mappings/m1/').owner_type,
            'Organization'
        )
        self.assertEqual(
            Mapping(parent=Source(user=user), uri='/users/user/sources/source/mappings/m1/').owner_type,
            'User'
        )

    def test_persist_new_never_takes_the_id_of_a_row(self):
        other = MappingFactory().versioned_object
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        rows = Mapping.objects.filter(versioned_object_id=other.id).order_by('id')
        other_rows = list(rows.values())
        self.assertEqual(len(other_rows), 2)

        for key in ('id', 'pk'):
            for map_type in (None, f'Same As {key}'):
                with self.subTest(key=key, is_valid=bool(map_type)):
                    mapping = Mapping.persist_new({
                        key: other.id, 'map_type': map_type, 'parent_id': source.id,
                        'from_concept_url': concept.uri, 'to_concept_url': concept.uri,
                    }, source.created_by)

                    self.assertEqual(bool(mapping.errors), not map_type)
                    self.assertNotEqual(mapping.id, other.id)
                    self.assertEqual(list(rows.values()), other_rows)

    def test_persist_new(self):
        source = OrganizationSourceFactory(version=HEAD)
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory), 'from_concept': concept1, 'to_concept': concept2,
            'parent_id': source.id
        }, source.created_by)

        self.assertEqual(mapping.errors, {})
        self.assertIsNotNone(mapping.id)
        self.assertEqual(mapping.version, str(mapping.id))
        self.assertEqual(source.mappings_set.count(), 2)
        self.assertEqual(source.mappings.count(), 2)
        self.assertEqual(
            mapping.uri,
            f'/orgs/{source.organization.mnemonic}/sources/{source.mnemonic}/mappings/{mapping.mnemonic}/'
        )

    def test_persist_new_autoid_sequential_goes_past_ids_set_by_hand_and_dropped(self):
        source = OrganizationSourceFactory(version=HEAD, autoid_mapping_mnemonic='sequential')
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)

        def persist(map_type, **kwargs):
            return Mapping.persist_new({
                **factory.build(dict, FACTORY_CLASS=MappingFactory), 'from_concept': concept1,
                'to_concept': concept2, 'map_type': map_type, 'parent_id': source.id, **kwargs
            }, source.created_by)

        self.assertEqual(persist('same-as').mnemonic, '1')
        self.assertEqual(persist('close-to', mnemonic='40').mnemonic, '40')
        self.assertEqual(persist('narrower-than').mnemonic, '41')
        dropped = MappingFactory(parent=source, mnemonic='80')
        dropped.sources.clear()
        self.assertEqual(persist('broader-than').mnemonic, '81')
        self.assertEqual(persist('related-to').mnemonic, '82')

    def test_persist_new_autoid_sequential(self):
        source = OrganizationSourceFactory(
            version=HEAD, autoid_mapping_mnemonic='sequential', autoid_mapping_external_id='sequential')
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory), 'from_concept': concept1, 'to_concept': concept2,
            'map_type': 'same-as', 'parent_id': source.id
        }, source.created_by)

        self.assertEqual(mapping.errors, {})
        self.assertIsNotNone(mapping.id)
        self.assertEqual(mapping.mnemonic, '1')
        self.assertEqual(mapping.external_id, '1')

        mapping = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory), 'from_concept': concept1, 'to_concept': concept2,
            'map_type': 'close-to', 'parent_id': source.id
        }, source.created_by)

        self.assertEqual(mapping.errors, {})
        self.assertIsNotNone(mapping.id)
        self.assertEqual(mapping.mnemonic, '2')
        self.assertEqual(mapping.external_id, '2')

        for mapping in Mapping.objects.filter(mnemonic='1'):
            mapping.delete()

        mapping = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory), 'from_concept': concept1, 'to_concept': concept2,
            'map_type': 'same-as', 'parent_id': source.id
        }, source.created_by)

        self.assertEqual(mapping.errors, {})
        self.assertIsNotNone(mapping.id)
        self.assertEqual(mapping.mnemonic, '3')
        self.assertEqual(mapping.external_id, '3')

        mapping = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory), 'from_concept': concept1, 'to_concept': concept2,
            'map_type': 'foobar', 'parent_id': source.id, 'mnemonic': '1', 'external_id': '1'
        }, source.created_by)

        self.assertEqual(mapping.errors, {})
        self.assertIsNotNone(mapping.id)
        self.assertEqual(mapping.mnemonic, '1')
        self.assertEqual(mapping.external_id, '1')

        mapping = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory),
            'from_concept': concept1,
            'to_concept': concept2,
            'map_type': 'same-as2',
            'parent_id': source.id
        }, source.created_by)

        self.assertEqual(mapping.errors, {})
        self.assertIsNotNone(mapping.id)
        self.assertEqual(mapping.mnemonic, '4')
        self.assertEqual(mapping.external_id, '4')

        source.autoid_mapping_mnemonic_start_from = 100
        source.save()

        mapping = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory),
            'from_concept': concept1,
            'to_concept': concept2,
            'map_type': 'same-as3',
            'parent_id': source.id
        }, source.created_by)

        self.assertEqual(mapping.errors, {})
        self.assertIsNotNone(mapping.id)
        self.assertEqual(mapping.mnemonic, '100')
        self.assertEqual(mapping.external_id, '5')

        mapping = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory),
            'from_concept': concept1,
            'to_concept': concept2,
            'map_type': 'same-as4',
            'parent_id': source.id
        }, source.created_by)

        self.assertEqual(mapping.errors, {})
        self.assertIsNotNone(mapping.id)
        self.assertEqual(mapping.mnemonic, '101')
        self.assertEqual(mapping.external_id, '6')

    def test_persist_new_autoid_uuid(self):
        source = OrganizationSourceFactory(
            version=HEAD, autoid_mapping_mnemonic='uuid', autoid_mapping_external_id='uuid')
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping1 = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory), 'from_concept': concept1, 'to_concept': concept2,
            'map_type': 'same-as', 'parent_id': source.id
        }, source.created_by)

        self.assertIsNotNone(mapping1.id)
        self.assertIsInstance(mapping1.mnemonic, UUID)
        self.assertIsInstance(mapping1.external_id, UUID)

        mapping2 = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory), 'from_concept': concept1, 'to_concept': concept2,
            'map_type': 'close-to', 'parent_id': source.id
        }, source.created_by)

        self.assertIsNotNone(mapping2.id)
        self.assertIsInstance(mapping2.mnemonic, UUID)
        self.assertIsInstance(mapping2.external_id, UUID)

        self.assertNotEqual(mapping2.mnemonic, mapping1.mnemonic)
        self.assertNotEqual(mapping2.external_id, mapping1.external_id)

    def test_save_as_new_version(self):
        source_head = OrganizationSourceFactory(version=HEAD)
        OrganizationSourceFactory(
            version='v0', mnemonic=source_head.mnemonic, organization=source_head.organization
        )

        self.assertEqual(source_head.versions.count(), 2)

        mapping = MappingFactory(parent=source_head)
        cloned_mapping = mapping.clone(mapping.created_by)
        cloned_mapping.extras = {'foo': 'bar'}
        self.assertEqual(cloned_mapping.save_as_new_version(mapping.created_by), {})

        persisted_mapping = Mapping.objects.filter(
            id=cloned_mapping.id, version=cloned_mapping.version
        ).first()
        self.assertEqual(mapping.versions.count(), 2)
        self.assertNotEqual(mapping.id, persisted_mapping.id)
        self.assertEqual(persisted_mapping.from_concept_id, mapping.from_concept_id)
        self.assertEqual(persisted_mapping.to_concept_id, mapping.to_concept_id)
        self.assertEqual(persisted_mapping.parent, source_head)
        self.assertEqual(persisted_mapping.sources.count(), 1)
        self.assertEqual(
            persisted_mapping.uri,
            f'/orgs/{source_head.organization.mnemonic}/sources/{source_head.mnemonic}/'
            f'mappings/{persisted_mapping.mnemonic}/{persisted_mapping.version}/'
        )
        self.assertEqual(
            persisted_mapping.version_url, persisted_mapping.uri
        )

    def test_repair_mapping_source_urls(self):  # pylint: disable=too-many-locals,too-many-statements
        origin = OrganizationSourceFactory(version=HEAD, canonical_url='https://example.org/origin')
        source = OrganizationSourceFactory(version=HEAD, canonical_url='https://example.org/source')
        other = OrganizationSourceFactory(version=HEAD, canonical_url='https://example.org/other')
        concept = ConceptFactory(parent=source)
        answer = ConceptFactory(parent=source)
        other_concept = ConceptFactory(parent=other)
        blank = OrganizationSourceFactory(version=HEAD, canonical_url='')
        blank_concept = ConceptFactory(parent=blank)
        blank.refresh_from_db()
        self.assertEqual(blank.canonical_url, '')

        def make(to_concept=other_concept, **urls):
            mapping = MappingFactory(
                parent=source, from_concept=concept, to_concept=to_concept, from_source=source,
                to_source=to_concept.parent, from_source_url=source.uri, to_source_url=to_concept.parent.uri)
            Mapping.objects.filter(id=mapping.id).update(**urls)
            return mapping

        def urls(mapping):
            mapping.refresh_from_db()
            return (mapping.from_source_url, mapping.from_source_version,
                    mapping.to_source_url, mapping.to_source_version)

        stale_uri = make(
            from_source_url=other.uri, from_source_version='v1', to_source_url=source.uri, to_source_version='v2')
        stale_canonical = make(from_source_url=other.canonical_url, from_source_version='v1')
        missing = make(from_source_url='', to_source_url=None)
        own_canonical = make(from_source_url=source.canonical_url, from_source_version='v1')
        unknown = make(from_source_url='/orgs/foo/sources/bar/')
        retargeted_answer = make(to_concept=answer, from_source_url=origin.uri, to_source_url=origin.uri)
        canonical_answer = make(to_concept=answer, from_source_url=origin.uri, to_source_url=origin.canonical_url)
        replaced_target = make(to_concept=answer, from_source_url=origin.uri, to_source_url=other.uri)
        blank_canonical = make(to_concept=blank_concept, to_source_url='')
        self.assertEqual(stale_uri.versioned_object_id, stale_uri.id)
        stale_version = Mapping.create_initial_version(stale_uri)
        Mapping.objects.filter(id=stale_version.id).update(from_source_url=other.uri, from_source_version='v1')
        repaired = (
            stale_uri, stale_canonical, missing, retargeted_answer, canonical_answer, replaced_target, blank_canonical)
        replaced_line = f'  {replaced_target.uri} (from_source_url {origin.uri}, to_source_url {other.uri})\n'

        before = {mapping.id: urls(mapping) for mapping in repaired}
        out = StringIO()
        call_command('repair_mapping_source_urls', '--dry-run', stdout=out)
        to_output, from_output = out.getvalue().split('on from_source_url')
        self.assertIn(f'  {other.uri}: 2\n', to_output)
        self.assertIn(f'  {source.uri}: 2\n', to_output)
        self.assertIn(replaced_line, to_output)
        self.assertIn(f'  {blank.uri}: 1\n', to_output)
        self.assertIn(f'  {source.uri}: 6\n', from_output)
        self.assertEqual(before, {mapping.id: urls(mapping) for mapping in repaired})

        call_command('repair_mapping_source_urls', stdout=StringIO())

        self.assertEqual(urls(stale_uri), (source.uri, None, other.uri, None))
        self.assertEqual(urls(stale_canonical), (source.uri, None, other.uri, None))
        self.assertEqual(urls(missing), (source.uri, None, other.uri, None))
        self.assertEqual(urls(own_canonical), (source.canonical_url, 'v1', other.uri, None))
        self.assertEqual(urls(unknown), ('/orgs/foo/sources/bar/', None, other.uri, None))
        self.assertEqual(urls(retargeted_answer), (source.uri, None, source.uri, None))
        self.assertEqual(urls(canonical_answer), (source.uri, None, source.uri, None))
        self.assertEqual(urls(blank_canonical), (source.uri, None, blank.uri, None))
        self.assertEqual(urls(replaced_target), (source.uri, None, other.uri, None))
        self.assertEqual(urls(stale_version)[:2], (other.uri, 'v1'))

        out = StringIO()
        call_command('repair_mapping_source_urls', stdout=out)
        self.assertNotIn(f'  {source.uri}:', out.getvalue())
        self.assertNotIn(f'  {other.uri}:', out.getvalue())
        self.assertIn(f'  {replaced_target.uri} (from_source_url {source.uri}, to_source_url {other.uri})\n',
                      out.getvalue())
        self.assertEqual(urls(replaced_target), (source.uri, None, other.uri, None))

    def test_save_as_new_version_and_repair_demote_every_version_flagged_latest(self):
        source = OrganizationSourceFactory(version=HEAD)
        mapping = MappingFactory(parent=source)
        first_version = mapping.get_latest_version()
        new_version = mapping.clone(mapping.created_by)
        new_version.extras = {'foo': 'bar'}
        self.assertEqual(new_version.save_as_new_version(mapping.created_by), {})
        Mapping.objects.filter(id=first_version.id).update(is_latest_version=True)

        out = StringIO()
        call_command('repair_duplicate_latest_versions', stdout=out)
        self.assertIn(f'repaired: {mapping.uri} keeps {new_version.version}', out.getvalue())
        self.assertEqual(
            list(mapping.versions.filter(is_latest_version=True).values_list('id', flat=True)), [new_version.id])

        Mapping.objects.filter(id=first_version.id).update(is_latest_version=True)
        newest_version = mapping.clone(mapping.created_by)
        newest_version.extras = {'foo': 'baz'}
        self.assertEqual(newest_version.save_as_new_version(mapping.created_by), {})
        self.assertEqual(
            list(mapping.versions.filter(is_latest_version=True).values_list('id', flat=True)), [newest_version.id])

    @patch.object(Mapping, 'index_from_concept')
    @patch.object(Mapping, 'index', autospec=True)
    def test_edit_and_retire_index_versions_cloned_from_deferred_rows(  # pylint: disable=protected-access
            self, index_mock, _):
        source = OrganizationSourceFactory(version=HEAD)
        mapping = Mapping.persist_new({
            **factory.build(dict, FACTORY_CLASS=MappingFactory), 'from_concept': ConceptFactory(parent=source),
            'to_concept': ConceptFactory(parent=source), 'parent_id': source.id
        }, source.created_by)
        rows = Mapping.objects.filter(versioned_object_id=mapping.id)

        for action in ('edit', 'retire', 'unretire'):
            rows.update(_index=False)  # as bulk imports leave them
            mapping.refresh_from_db()
            prev_latest = mapping.get_latest_version()
            index_mock.reset_mock()

            with self.captureOnCommitCallbacks(execute=True):
                if action == 'edit':
                    new_version = mapping.clone(mapping.created_by)
                    new_version.extras = {'foo': 'bar'}
                    self.assertEqual(new_version.save_as_new_version(mapping.created_by), {})
                else:
                    self.assertEqual(getattr(mapping, action)(mapping.created_by), {})

            prev_latest.refresh_from_db()
            latest = mapping.get_latest_version()
            self.assertNotEqual(latest.id, prev_latest.id)
            self.assertTrue(latest._index)
            self.assertTrue(prev_latest._index)
            self.assertFalse(prev_latest.is_latest_version)
            self.assertEqual(
                {call.args[0].id for call in index_mock.call_args_list}, {latest.id, prev_latest.id, mapping.id})

        self.assertFalse(mapping.get_latest_version().retired)

    def test_get_serializer_class(self):
        self.assertEqual(Mapping.get_serializer_class(), MappingListSerializer)
        self.assertEqual(Mapping.get_serializer_class(version=True), MappingVersionListSerializer)
        self.assertEqual(Mapping.get_serializer_class(verbose=True), MappingDetailSerializer)
        self.assertEqual(Mapping.get_serializer_class(verbose=True, version=True), MappingVersionDetailSerializer)
        self.assertEqual(Mapping.get_serializer_class(brief=True), MappingMinimalSerializer)
        self.assertEqual(Mapping.get_serializer_class(brief=True, reverse=True), MappingReverseMinimalSerializer)

    def test_clean(self):
        mapping = Mapping()
        with self.assertRaises(ValidationError) as ex:
            mapping.clean()
        self.assertEqual(
            ex.exception.messages,
            ["Must specify a 'from_concept'. Must specify either 'to_concept_url' or 'to_source_url' & 'to_concept_code'."]   # pylint: disable=line-too-long
        )


class OpenMRSMappingValidatorTest(OCLTestCase):
    def setUp(self):
        self.create_lookup_concept_classes()

    def test_single_mapping_between_concepts(self):
        source = OrganizationSourceFactory(version=HEAD, custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept1 = ConceptFactory(parent=source, names=[ConceptNameFactory.build()])
        concept2 = ConceptFactory(parent=source, names=[ConceptNameFactory.build()])
        mapping1 = MappingFactory.build(parent=source, to_concept=concept1, from_concept=concept2)
        mapping1.populate_fields_from_relations({})
        mapping1.save()

        self.assertIsNotNone(mapping1.id)

        mapping2 = MappingFactory.build(parent=source, to_concept=concept1, from_concept=concept2, mnemonic='m2')
        mapping2.populate_fields_from_relations({})

        with self.assertRaises(ValidationError) as ex:
            mapping2.clean()

        self.assertEqual(ex.exception.messages, ['There can be only one mapping between two concepts'])

        mapping3 = MappingFactory.build(parent=source, to_concept=concept2, from_concept=concept1)
        mapping3.populate_fields_from_relations({})
        mapping3.clean()

    def test_invalid_map_type(self):
        source = OrganizationSourceFactory(version=HEAD, custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept1 = ConceptFactory(parent=source, names=[ConceptNameFactory.build()])
        concept2 = ConceptFactory(parent=source, names=[ConceptNameFactory.build()])

        mapping = MappingFactory.build(parent=source, to_concept=concept1, from_concept=concept2, map_type='Foo bar')
        mapping.populate_fields_from_relations({})

        with self.assertRaises(ValidationError) as ex:
            mapping.clean()
        self.assertEqual(ex.exception.messages, ['Invalid mapping type'])

        # 'Q-AND-A' is present in OpenMRS lookup values
        mapping = MappingFactory.build(parent=source, to_concept=concept1, from_concept=concept2, map_type='Q-AND-A')
        mapping.populate_fields_from_relations({})
        mapping.clean()

    def test_external_id(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept1 = ConceptFactory(parent=source, names=[ConceptNameFactory.build()])
        concept2 = ConceptFactory(parent=source, names=[ConceptNameFactory.build()])

        mapping = MappingFactory.build(
            parent=source, to_concept=concept1, from_concept=concept2, map_type='Q-AND-A', external_id='1'*37)
        mapping.populate_fields_from_relations({})

        with self.assertRaises(ValidationError) as ex:
            mapping.clean()
        self.assertEqual(ex.exception.messages, ['Mapping External ID cannot be more than 36 characters.'])

        mapping = MappingFactory.build(
            parent=source, to_concept=concept1, from_concept=concept2, map_type='Q-AND-A', external_id='1'*36)
        mapping.populate_fields_from_relations({})
        mapping.clean()


class MappingConceptCodeFilterQueryTest(OCLTestCase):
    @staticmethod
    def get_criterion(params):
        from rest_framework.request import Request  # pylint: disable=import-outside-toplevel
        from rest_framework.test import APIRequestFactory  # pylint: disable=import-outside-toplevel
        from core.mappings.views import MappingListView  # pylint: disable=import-outside-toplevel
        view = MappingListView()
        view.request = Request(APIRequestFactory().get('/mappings/'))
        view.kwargs = {}
        return view.get_faceted_criterion(params=params).to_dict()

    @staticmethod
    def with_fallback(code_queries, old_query, code_field):
        return {'bool': {'should': [{'bool': {'should': [
            *code_queries,
            {'bool': {'must': [old_query], 'must_not': [{'exists': {'field': code_field}}]}}
        ]}}]}}

    def test_filter_queries_lowercased_code_keyword_falling_back_on_unfilled_docs(self):
        self.assertEqual(
            self.get_criterion({'to_concept': 'BA00.Z'}),
            self.with_fallback(
                [{'term': {'to_concept_code': 'BA00.Z'}}], {'term': {'to_concept': 'BA00.Z'}}, 'to_concept_code')
        )
        self.assertEqual(  # as the API returns it, which the field holds
            self.get_criterion({'from_concept': '8500/3'}),
            self.with_fallback(
                [{'term': {'from_concept_code': '8500/3'}}], {'term': {'from_concept': '8500/3'}}, 'from_concept_code')
        )
        self.assertEqual(  # a literal escape in the code returned stays literal
            self.get_criterion({'to_concept': 'QA%2FB'}),
            self.with_fallback(
                [{'term': {'to_concept_code': 'QA%2FB'}}], {'term': {'to_concept': 'QA%2FB'}}, 'to_concept_code')
        )
        self.assertEqual(  # as given: ES lowercases it as it lowercased the code (Python would make ΟΣ 'ος')
            self.get_criterion({'to_concept': 'ΟΣ'}),
            self.with_fallback([{'term': {'to_concept_code': 'ΟΣ'}}], {'term': {'to_concept': 'ΟΣ'}}, 'to_concept_code')
        )
        self.assertEqual(
            self.get_criterion({'to_concept': 'QA%*'}),
            self.with_fallback(
                [{'regexp': {'to_concept_code': {'value': 'QA%.*'}}}], {'regexp': {'to_concept': {'value': 'QA%.*'}}},
                'to_concept_code')
        )

    def test_other_filters_unchanged(self):
        self.assertEqual(
            self.get_criterion({'map_type': 'SAME-AS'}),
            {'bool': {'should': [{'term': {'map_type': 'SAME-AS'}}]}}
        )

    def test_document_holds_codes_as_the_api_returns_them(self):
        self.assertEqual(MappingDocument.get_code_filter_value('CAF%C3%89'), 'CAFÉ')
        self.assertEqual(MappingDocument.get_code_filter_value('QA%252FB'), 'QA%2FB')
        self.assertEqual(MappingDocument.get_code_filter_value('8500/3'), '8500/3')
        self.assertEqual(MappingDocument.get_code_filter_value(None), '')


class MappingConceptCodeFieldsCommandTest(OCLTestCase):
    command = 'core.mappings.management.commands.mapping_concept_code_fields'
    expected = {
        'from_concept_code': {'type': 'keyword', 'normalizer': 'lowercase'},
        'to_concept_code': {'type': 'keyword', 'normalizer': 'lowercase'},
    }

    @staticmethod
    def hit(_id, to_concept, owner='CIEL', source='CIEL', owner_type='Organization'):
        return {
            '_index': 'mappings-1', '_id': _id, '_seq_no': 7, '_primary_term': 1,
            '_source': {'from_concept': ['140987', 'Hypertension'], 'to_concept': to_concept,
                        'owner_type': owner_type, 'owner': owner, 'source': source}
        }

    def call(self, es, properties=None, hits=(), results=None, **options):  # pylint: disable=too-many-arguments
        es.indices.get_mapping.return_value = {
            'mappings-index': {'mappings': {'properties': self.expected if properties is None else properties}}}
        written = []

        def bulk(_es, actions, **kwargs):
            written.append(kwargs)
            written.extend(actions)
            return results if results is not None else [(True, {}) for _ in written[1:]]

        out = StringIO()
        with patch(f'{self.command}.connections') as connections, \
                patch(f'{self.command}.scan', return_value=iter(hits)) as scan, \
                patch(f'{self.command}.parallel_bulk', side_effect=bulk):
            connections.get_connection.return_value = es
            call_command('mapping_concept_code_fields', stdout=out, stderr=StringIO(), **options)
        return out.getvalue(), scan, written

    def test_adds_and_checks_the_fields(self):
        es = Mock()
        out, scan, _ = self.call(es)
        es.indices.put_mapping.assert_called_once_with(index='mappings', properties=self.expected)
        scan.assert_not_called()
        self.assertIn('mappings: to_concept_code ok', out)

    def test_check_changes_nothing_and_reports_a_missing_field(self):
        es = Mock()
        with self.assertRaisesRegex(CommandError, 'from_concept_code is missing'):
            self.call(es, properties={}, check=True)
        es.indices.put_mapping.assert_not_called()

    def test_fill_writes_codes_as_the_api_returns_them(self):
        es = Mock()
        out, scan, written = self.call(es, fill=True, batch_size=500, threads=2, hits=[
            self.hit('1', ['CAF%C3%89', 'Cafe']), self.hit('2', [None, 'Essential hypertension'])])

        query = scan.call_args.kwargs['query']['query']
        self.assertEqual(query['bool']['minimum_should_match'], 1)
        self.assertNotIn('filter', query['bool'])
        self.assertEqual((scan.call_args.kwargs['size'], scan.call_args.kwargs['seq_no_primary_term']), (500, True))
        self.assertEqual(written[0]['thread_count'], 2)
        self.assertEqual(written[1:], [
            {'_op_type': 'update', '_index': 'mappings-1', '_id': '1', 'if_seq_no': 7, 'if_primary_term': 1,
             'doc': {'from_concept_code': '140987', 'to_concept_code': 'CAFÉ'}},
            {'_op_type': 'update', '_index': 'mappings-1', '_id': '2', 'if_seq_no': 7, 'if_primary_term': 1,
             'doc': {'from_concept_code': '140987', 'to_concept_code': ''}},
        ])
        es.indices.refresh.assert_called_once_with(index='mappings')
        self.assertIn('mappings: 2 docs filled', out)

    def test_fill_narrowed_to_a_source_keeps_its_case(self):
        source = OrganizationSourceFactory(mnemonic='CIEL', organization=OrganizationFactory(mnemonic='CIEL'))
        es = Mock()
        out, scan, written = self.call(es, fill=True, source=[source.uri], hits=[
            self.hit('1', ['A', 'a']), self.hit('2', ['B', 'b'], source='ciel')])

        self.assertEqual(scan.call_args.kwargs['query']['query']['bool']['filter'][0]['bool']['should'], [
            {'bool': {'filter': [
                {'term': {'owner_type': 'Organization'}}, {'term': {'owner': 'ciel'}}, {'term': {'source': 'ciel'}}
            ]}}])
        self.assertEqual([action['_id'] for action in written[1:]], ['1'])
        self.assertIn('1 docs filled', out)
        self.assertIn('1 of other sources left as is', out)

    def test_fill_counts_docs_changed_meanwhile(self):
        out, _, _ = self.call(Mock(), fill=True, hits=[self.hit('1', ['A', 'a'])], results=[
            (True, {}), (False, {'update': {'status': 409}})])
        self.assertIn('1 docs filled', out)
        self.assertIn('1 changed meanwhile, 0 failures', out)

    def test_fill_fails_when_a_write_fails(self):
        with self.assertRaisesRegex(CommandError, '1 docs were not filled'):
            self.call(Mock(), fill=True, hits=[self.hit('1', ['A', 'a'])], results=[
                (True, {}), (False, {'update': {'status': 400}})])

    def test_bad_options(self):
        with self.assertRaisesRegex(CommandError, 'add --fill'):
            call_command('mapping_concept_code_fields', source=['/orgs/CIEL/sources/CIEL/'], stdout=StringIO())
        with self.assertRaisesRegex(CommandError, 'leave out --fill'):
            call_command('mapping_concept_code_fields', check=True, fill=True, stdout=StringIO())
        with self.assertRaisesRegex(CommandError, '1 or more'):
            call_command('mapping_concept_code_fields', fill=True, threads=0, stdout=StringIO())
        with self.assertRaisesRegex(CommandError, 'no such source'):
            self.call(Mock(), fill=True, source=['/orgs/None/sources/None/'])
