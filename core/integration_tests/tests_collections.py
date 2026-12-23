import datetime
import io
import json
import os
import zipfile
from datetime import timedelta

import boto3
from botocore.exceptions import EndpointConnectionError
from moto import mock_aws

from celery_once import AlreadyQueued
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, IntegrityError, models
from django.test import override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from mock import patch, Mock, ANY
from mock.mock import PropertyMock
from rest_framework.exceptions import ErrorDetail

from core.collections.constants import REFERENCE_VERSION_NOT_HELD, REFERENCE_EXCLUDED_BY_PARAMETERS, \
    REFERENCE_FOUND_NOTHING, REFERENCE_FILTER_NOT_APPLIED, REFERENCE_VALUESET_NOT_FOUND, \
    REFERENCE_VALUESET_NOT_EXPANDED, RELEASE_WAITS_FOR_EXPANSION, RELEASE_WAITS_FOR_REBUILD, \
    EXPANSION_PARAMETERS_FROM_HEAD_WITHOUT_DEFAULT, VERSION_EXPANSION_NOT_AN_OBJECT, VERSION_SEED_PENDING, \
    EXPANSION_PARAMETERS_FROM_NOT_FOUND, EXPANSION_PARAMETERS_FROM_PROCESSING, EXPANSION_PARAMETERS_FROM_FAILED
from core.collections.health import ExpansionHealth
from core.collections.models import CollectionReference, Collection, Expansion, default_expansion_parameters
from core.collections.serializers import CollectionVersionExportSerializer, CollectionReferenceDetailSerializer, \
    CollectionVersionDetailSerializer
from core.collections.tests.factories import OrganizationCollectionFactory, UserCollectionFactory, ExpansionFactory, \
    build_with_lock
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW
from core.common.tasks import export_collection, delete_s3_objects, add_references, \
    update_collection_active_concepts_count, update_collection_active_mappings_count, seed_children_to_expansion, \
    readd_references_to_expansion_on_references_removal, collection_version_compare
from core.common.tests import OCLAPITestCase
from core.integration_tests.tests_access_control import PrivateHeadVersionAccessMixin
from core.common.utils import drop_version, get_export_key_pattern, write_export_file, \
    _write_export_file
from core.concepts.documents import ConceptDocument
from core.collections.views import CollectionReferencesView
from core.concepts.models import Concept
from core.concepts.serializers import ConceptVersionExportSerializer, ConceptListSerializer
from core.concepts.tests.factories import ConceptFactory
from core.events.models import Event
from core.mappings.models import Mapping
from core.mappings.serializers import MappingListSerializer, MappingVersionExportSerializer
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.repos.models import VersionChangelog, VersionChecksumMap
from core.services.storages.cloud.aws import S3
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.tasks.models import Task, AsyncTask, QueueOnceCustomTask
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory

EXPORTED_AT = datetime.datetime(2026, 12, 7, 15, 4, 5, tzinfo=datetime.timezone.utc)


class CollectionListViewTest(OCLAPITestCase):
    def test_get_200(self):
        coll = OrganizationCollectionFactory(mnemonic='coll1')
        expansion = ExpansionFactory(collection_version=coll)
        coll.expansion_uri = expansion.uri
        coll.save()

        response = self.client.get(
            '/collections/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['short_code'], 'coll1')
        self.assertEqual(response.data[0]['id'], 'coll1')
        self.assertEqual(response.data[0]['url'], coll.uri)

        response = self.client.get(
            f'/orgs/{coll.parent.mnemonic}/collections/?verbose=true',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['short_code'], 'coll1')
        self.assertEqual(response.data[0]['id'], 'coll1')
        self.assertEqual(response.data[0]['url'], coll.uri)
        for attr in ['active_concepts', 'active_mappings', 'versions', 'summary']:
            self.assertFalse(attr in response.data[0])

        concept = ConceptFactory()
        coll.add_expressions({'expressions': [concept.uri]}, coll.created_by)
        response = self.client.get(
            f'/orgs/{coll.parent.mnemonic}/collections/?contains={concept.uri}'
            f'&includeReferences=true',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        response = self.client.get(
            f'/orgs/{coll.parent.mnemonic}/collections/?verbose=true&includeSummary=true',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['short_code'], 'coll1')
        self.assertEqual(response.data[0]['id'], 'coll1')
        self.assertEqual(response.data[0]['url'], coll.uri)
        self.assertEqual(
            response.data[0]['summary'],
            {
                'versions': 1,
                'active_concepts': 1,
                'active_mappings': 0,
                'active_references': 1,
                'expansions': 1
            }
        )

        response = self.client.get(
            f'/orgs/{coll.parent.mnemonic}/collections/?includeSummary=true',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['short_code'], 'coll1')
        self.assertEqual(response.data[0]['id'], 'coll1')
        self.assertEqual(response.data[0]['url'], coll.uri)
        self.assertEqual(
            response.data[0]['summary'],
            {
                'versions': 1,
                'active_concepts': 1,
                'active_mappings': 0,
                'active_references': 1,
                'expansions': 1
            }
        )

        response = self.client.get(
            f'/orgs/{coll.parent.mnemonic}/collections/?brief=true',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0],
            {
                'id': coll.mnemonic,
                'url': coll.uri,
                'type': 'Collection',
                'name': coll.name,
                'description': coll.description,
                'public_access': coll.public_access
            }
        )

    def test_get_200_with_latest_released_version(self):
        coll = OrganizationCollectionFactory(mnemonic='coll1')
        OrganizationCollectionFactory(
            mnemonic=coll.mnemonic, organization=coll.organization, version='v1', released=True)
        OrganizationCollectionFactory(
            mnemonic=coll.mnemonic, organization=coll.organization, version='v2', released=False)

        response = self.client.get(f'/orgs/{coll.parent.mnemonic}/collections/', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertFalse('latest_released_version' in response.data[0])

        response = self.client.get(
            f'/orgs/{coll.parent.mnemonic}/collections/?includeLatestReleasedVersion=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'coll1')
        self.assertEqual(response.data[0]['latest_released_version'], 'v1')

        response = self.client.get('/collections/?includeLatestReleasedVersion=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [data['latest_released_version'] for data in response.data if data['id'] == 'coll1'],
            ['v1']
        )

    def test_get_200_with_latest_released_version_none_when_never_released(self):
        coll = OrganizationCollectionFactory(mnemonic='coll1')
        OrganizationCollectionFactory(
            mnemonic=coll.mnemonic, organization=coll.organization, version='v1', released=False)

        response = self.client.get(
            f'/orgs/{coll.parent.mnemonic}/collections/?includeLatestReleasedVersion=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertIsNone(response.data[0]['latest_released_version'])

    def test_post_201(self):
        org = OrganizationFactory(mnemonic='org')
        user = UserProfileFactory(organizations=[org], username='user')

        response = self.client.post(
            '/orgs/org/collections/',
            {
                'default_locale': 'en',
                'supported_locales': 'en,fr',
                'id': 'coll',
                'name': 'Collection',
                'mnemonic': 'coll',
                'extras': {
                    'foo': 'bar'
                }
            },
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['uuid'])
        self.assertEqual(response.data['id'], 'coll')
        self.assertEqual(response.data['name'], 'Collection')
        self.assertEqual(response.data['default_locale'], 'en')
        self.assertEqual(response['Location'], '/orgs/org/collections/coll/')
        self.assertEqual(org.collection_set.count(), 1)

        response = self.client.post(
            '/users/user/collections/',
            {
                'default_locale': 'en',
                'supported_locales': 'en,fr',
                'id': 'coll',
                'name': 'Collection',
                'mnemonic': 'coll',
                'extras': {
                    'foo': 'bar'
                }
            },
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['uuid'])
        self.assertEqual(response.data['id'], 'coll')
        self.assertEqual(response.data['name'], 'Collection')
        self.assertEqual(response.data['default_locale'], 'en')
        self.assertEqual(response['Location'], '/users/user/collections/coll/')
        self.assertEqual(user.collection_set.count(), 1)

        org_collection = org.collection_set.first()
        user_collection = user.collection_set.first()

        self.assertNotEqual(org_collection.id, user_collection.id)

    def test_post_201_with_autoexpand_head(self):
        org = OrganizationFactory(mnemonic='org')
        user = UserProfileFactory(organizations=[org], username='user')
        token = user.get_token()
        response = self.client.post(
            '/orgs/org/collections/',
            {
                'default_locale': 'en',
                'supported_locales': 'en,fr',
                'id': 'coll',
                'name': 'Collection',
                'mnemonic': 'coll',
                'extras': {
                    'foo': 'bar'
                }
            },
            HTTP_AUTHORIZATION='Token ' + token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['uuid'])
        collection = Collection.objects.last()
        self.assertEqual(str(collection.id), response.data['uuid'])
        self.assertEqual(collection.expansions.count(), 1)
        expansion = collection.expansions.first()
        self.assertEqual(collection.expansion_uri, expansion.uri)
        self.assertEqual(collection.expansion.id, expansion.id)
        self.assertEqual(collection.expansion.mnemonic, 'autoexpand-HEAD')
        self.assertEqual(collection.expansion.concepts.count(), 0)

        source = OrganizationSourceFactory(organization=org)
        concept = ConceptFactory(parent=source)
        response = self.client.put(
            '/orgs/org/collections/coll/references/',
            {'data': {'concepts': [concept.uri]}},
            HTTP_AUTHORIZATION='Token ' + token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        collection.refresh_from_db()
        self.assertEqual(collection.references.count(), 1)
        self.assertEqual(collection.expansion.concepts.count(), 1)
        self.assertEqual(
            collection.expansion.get_member_counts(),
            {'active_concepts': 1, 'active_mappings': 0, 'retired_concepts': 0, 'retired_mappings': 0})
        self.assertTrue(collection.references.filter(expression=concept.uri).exists())
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': concept.uri,
                    'message': f'The concept {concept.mnemonic} is successfully added to collection Collection'
                }
            ]
        )

    def test_post_201_with_autoexpand_head_false(self):
        org = OrganizationFactory(mnemonic='org')
        user = UserProfileFactory(organizations=[org], username='user')
        token = user.get_token()
        response = self.client.post(
            '/orgs/org/collections/',
            {
                'default_locale': 'en',
                'supported_locales': 'en,fr',
                'id': 'coll',
                'name': 'Collection',
                'mnemonic': 'coll',
                'extras': {
                    'foo': 'bar'
                },
                'autoexpand_head': False
            },
            HTTP_AUTHORIZATION='Token ' + token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['uuid'])
        collection = Collection.objects.last()
        self.assertEqual(str(collection.id), response.data['uuid'])
        self.assertIsNone(collection.expansion_uri)
        self.assertEqual(collection.expansions.count(), 0)
        source = OrganizationSourceFactory(organization=org)
        concept = ConceptFactory(parent=source)
        response = self.client.put(
            '/orgs/org/collections/coll/references/',
            {'data': {'concepts': [concept.uri]}},
            HTTP_AUTHORIZATION='Token ' + token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        collection.refresh_from_db()
        self.assertEqual(collection.references.count(), 1)
        self.assertEqual(collection.expansions.count(), 0)
        self.assertEqual(collection.active_concepts, None)
        self.assertEqual(collection.active_mappings, None)
        self.assertTrue(collection.references.filter(expression=concept.uri).exists())
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': concept.uri,
                    'message': f'The concept {concept.mnemonic} is successfully added to collection Collection'
                }
            ]
        )

    def test_post_201_ignores_expansion_uri(self):
        org = OrganizationFactory(mnemonic='org')
        user = UserProfileFactory(organizations=[org], username='user')
        other_expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())

        for collection_id, expansion_uri, autoexpand_head in [
                ('coll1', 'https://other.example/x/', True), ('coll2', other_expansion.uri, False)]:
            with self.subTest(expansion_uri=expansion_uri):
                response = self.client.post(
                    '/orgs/org/collections/',
                    {
                        'id': collection_id,
                        'name': 'Collection',
                        'expansion_uri': expansion_uri,
                        'autoexpand_head': autoexpand_head
                    },
                    HTTP_AUTHORIZATION='Token ' + user.get_token(),
                    format='json'
                )

                self.assertEqual(response.status_code, 201)
                collection = org.collection_set.get(mnemonic=collection_id, version='HEAD')
                own_expansion = collection.expansions.first()
                self.assertEqual(collection.expansion_uri, own_expansion.uri if autoexpand_head else None)
                self.assertEqual(response.data['expansion_url'], collection.expansion_uri)

    def test_post_400(self):
        org = OrganizationFactory(mnemonic='org')
        user = UserProfileFactory(organizations=[org])

        response = self.client.post(
            '/orgs/org/collections/',
            {
                'default_locale': 'en',
                'supported_locales': 'en,fr',
                'id': 'coll',
                'extras': {
                    'foo': 'bar'
                }
            },
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'name': [ErrorDetail(string='This field is required.', code='required')]})
        self.assertEqual(org.collection_set.count(), 0)

    def test_post_403(self):
        OrganizationFactory(mnemonic='org')

        response = self.client.post(
            '/orgs/org/collections/',
            {
                'default_locale': 'en',
                'supported_locales': 'en,fr',
                'id': 'coll'
            },
            format='json'
        )

        self.assertEqual(response.status_code, 403)

    def test_post_405(self):
        response = self.client.post(
            '/orgs/org/collections/',
            {
                'default_locale': 'en',
                'supported_locales': 'en,fr',
                'id': 'coll'
            },
            format='json'
        )

        self.assertEqual(response.status_code, 405)

    def test_get_leaves_out_retired_unless_include_retired(self):
        org = OrganizationFactory(mnemonic='retired-list-org')
        OrganizationCollectionFactory(organization=org, mnemonic='active-collection')
        OrganizationCollectionFactory(organization=org, mnemonic='retired-collection', retired=True)
        user = UserProfileFactory(username='retired-list-user')
        UserCollectionFactory(user=user, mnemonic='active-collection')
        UserCollectionFactory(user=user, mnemonic='retired-collection', retired=True)

        for url in [org.collections_url, user.collections_url]:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([coll['short_code'] for coll in response.data], ['active-collection'])

            response = self.client.get(url + '?includeRetired=true')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                sorted(coll['short_code'] for coll in response.data), ['active-collection', 'retired-collection'])

        response = self.client.get(
            '/user/collections/', HTTP_AUTHORIZATION='Token ' + user.get_token())
        self.assertEqual(response.status_code, 200)
        self.assertEqual([coll['short_code'] for coll in response.data], ['active-collection'])


class CollectionRetrieveUpdateDestroyViewTest(OCLAPITestCase):
    def test_get_200(self):
        coll = OrganizationCollectionFactory(mnemonic='coll1')

        response = self.client.get(coll.uri, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(coll.id))
        self.assertEqual(response.data['short_code'], 'coll1')
        self.assertEqual(response.data['url'], coll.uri)
        self.assertEqual(response.data['type'], 'Collection')

        response = self.client.get(
            coll.uri,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(coll.id))
        self.assertEqual(response.data['short_code'], 'coll1')

        response = self.client.get(
            coll.uri + 'summary/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(coll.id))
        self.assertEqual(response.data['active_concepts'], None)
        self.assertEqual(response.data['active_mappings'], None)
        self.assertEqual(response.data['versions'], 1)

    def test_get_200_include_concepts_ordered_by_id_desc(self):
        concept1 = ConceptFactory()
        concept2 = ConceptFactory()
        coll = OrganizationCollectionFactory(mnemonic='coll1')
        expansion = ExpansionFactory(collection_version=coll)
        coll.expansion_uri = expansion.uri
        coll.save()
        expansion.concepts.add(concept1, concept2)

        response = self.client.get(coll.uri + '?includeConcepts=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [c['url'] for c in response.data['concepts']],
            [c.uri for c in sorted([concept1, concept2], key=lambda c: c.id, reverse=True)])

    def test_get_200_with_resources(self):
        concept = ConceptFactory()
        mapping = MappingFactory()
        coll = OrganizationCollectionFactory(mnemonic='coll1')
        expansion = ExpansionFactory(collection_version=coll)
        coll.expansion_uri = expansion.uri
        coll.save()

        response = self.client.get(
            coll.uri + '?includeConcepts=true&includeMappings=true&includeReferences=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(coll.id))
        self.assertEqual(response.data['short_code'], 'coll1')
        self.assertEqual(response.data['url'], coll.uri)
        self.assertEqual(response.data['type'], 'Collection')
        self.assertEqual(len(response.data['concepts']), 0)
        self.assertEqual(len(response.data['mappings']), 0)
        self.assertEqual(len(response.data['references']), 0)

        expansion.concepts.add(concept)
        expansion.mappings.add(mapping)
        coll_ref = CollectionReference(expression='/foo/bar', collection=coll)
        coll_ref.save()

        response = self.client.get(
            coll.uri + '?includeConcepts=true&includeMappings=true&includeReferences=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(coll.id))
        self.assertEqual(response.data['short_code'], 'coll1')
        self.assertEqual(response.data['url'], coll.uri)
        self.assertEqual(response.data['type'], 'Collection')
        self.assertEqual(len(response.data['concepts']), 1)
        self.assertEqual(len(response.data['mappings']), 1)
        self.assertEqual(len(response.data['references']), 1)

    @override_settings(LIST_MAX_LIMIT=1)
    def test_get_200_with_resources_limit_capped(self):
        coll = OrganizationCollectionFactory(mnemonic='coll1')
        expansion = ExpansionFactory(collection_version=coll)
        coll.expansion_uri = expansion.uri
        coll.save()
        expansion.concepts.add(ConceptFactory(), ConceptFactory())
        expansion.mappings.add(MappingFactory(), MappingFactory())

        response = self.client.get(
            coll.uri + '?includeConcepts=true&includeMappings=true&limit=1000', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['concepts']), 1)
        self.assertEqual(len(response.data['mappings']), 1)

        response = self.client.get(coll.uri + 'concepts/?limit=1000', format='json')
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response['num_found'], '2')

    def test_get_404(self):
        response = self.client.get(
            '/orgs/foobar/collections/coll1/',
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    @patch('core.common.models.delete_s3_objects')
    def test_delete_204(self, delete_s3_objects_mock):  # sync delete
        coll = OrganizationCollectionFactory(mnemonic='coll1')
        OrganizationCollectionFactory(
            version='v1', is_latest_version=True, mnemonic='coll1', organization=coll.organization)
        user = UserProfileFactory(organizations=[coll.organization])

        self.assertEqual(coll.versions.count(), 2)

        response = self.client.delete(
            coll.uri + '?inline=true',
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(coll.versions.count(), 0)
        self.assertFalse(Collection.objects.filter(mnemonic='coll1').exists())
        owner = coll.organization.mnemonic
        self.assertEqual(delete_s3_objects_mock.apply_async.call_count, 4)
        for prefix in (
                f'orgs/{owner}/collections/coll1/HEAD.', f'orgs/{owner}/collections/coll1/v1.',
                f'orgs/{owner}/{owner}_coll1_vHEAD.', f'orgs/{owner}/{owner}_coll1_v1.'):
            delete_s3_objects_mock.apply_async.assert_any_call(
                (prefix, get_export_key_pattern(prefix)), queue='default', permanent=False)

    @patch('core.collections.views.delete_collection')
    def test_delete_202(self, delete_collection_task_mock):  # async delete
        delete_collection_task_mock.__name__ = 'delete_collection'
        coll = OrganizationCollectionFactory(mnemonic='coll1')
        OrganizationCollectionFactory(
            version='v1', is_latest_version=True, mnemonic='coll1', organization=coll.organization)
        user = UserProfileFactory(organizations=[coll.organization])

        response = self.client.delete(
            coll.uri + '?async=true',
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.data,
            {
                'id': ANY,
                'task': ANY,
                'queue': 'default',
                'state': 'PENDING',
                'username': user.username,
                'name': 'delete_collection'
            }
        )
        delete_collection_task_mock.apply_async.assert_called_once_with((coll.id, ), task_id=ANY, queue='default')

    def test_put_401(self):
        coll = OrganizationCollectionFactory(mnemonic='coll1', name='Collection')
        self.assertEqual(coll.versions.count(), 1)

        response = self.client.put(
            coll.uri,
            {'name': 'Collection1'},
            format='json'
        )

        self.assertEqual(response.status_code, 401)

    def test_put_200(self):
        coll = OrganizationCollectionFactory(mnemonic='coll1', name='Collection')
        user = UserProfileFactory(organizations=[coll.organization])
        self.assertEqual(coll.versions.count(), 1)

        response = self.client.put(
            coll.uri,
            {'name': 'Collection1'},
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['name'], 'Collection1')
        coll.refresh_from_db()
        self.assertEqual(coll.name, 'Collection1')
        self.assertEqual(coll.versions.count(), 1)

    def test_put_400(self):
        coll = OrganizationCollectionFactory(mnemonic='coll1', name='Collection')
        user = UserProfileFactory(organizations=[coll.organization])
        self.assertEqual(coll.versions.count(), 1)

        response = self.client.put(
            coll.uri,
            {'name': ''},
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'name': [ErrorDetail(string='This field may not be blank.', code='blank')]})


@tag('es')
class CollectionReferencesFilterViewTest(OCLAPITestCase):
    def test_put_200_filter_with_in_op(self):
        user = UserProfileFactory()
        collection = UserCollectionFactory(user=user)
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        source = OrganizationSourceFactory()
        diagnosis = ConceptFactory(parent=source, concept_class='Diagnosis')
        procedure = ConceptFactory(parent=source, concept_class='Procedure')
        ConceptFactory(parent=source, concept_class='Misc')
        ConceptDocument().update(source.concepts_set.all())

        response = self.client.put(
            collection.uri + 'references/',
            {'data': [{'system': source.uri, 'filter': [
                {'property': 'concept_class', 'op': 'in', 'value': 'Diagnosis,Procedure'}]}]},
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[0]['added'], True)
        self.assertEqual(
            set(collection.expansion.concepts.values_list('versioned_object_id', flat=True)),
            {diagnosis.id, procedure.id})


class CollectionReferencesViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory(username='foobar')
        self.token = self.user.get_token()
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.concept = ConceptFactory()
        self.reference = CollectionReference(
            expression=self.concept.uri, collection=self.collection, system=self.concept.parent.uri, version='HEAD')
        self.reference.full_clean()
        self.reference.save()
        self.expansion.concepts.set(self.reference.concepts.all())
        self.assertEqual(self.collection.references.count(), 1)
        self.assertEqual(self.expansion.concepts.count(), 1)

    def test_get_404(self):
        response = self.client.get(
            '/users/foobar/collections/foobar/references/',
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_get_200(self):
        response = self.client.get(
            self.collection.uri + 'references/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['expression'], self.concept.uri)
        self.assertEqual(response.data[0]['reference_type'], 'concepts')
        self.assertNotIn('resolved_repo_versions', response.data[0])

        response = self.client.get(
            self.collection.uri + f'references/?q={self.concept.uri}&search_sort=desc',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['expression'], self.concept.uri)
        self.assertEqual(response.data[0]['reference_type'], 'concepts')

        response = self.client.get(
            self.collection.uri + 'references/?q=/concepts/&search_sort=desc',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        response = self.client.get(
            self.collection.uri + 'references/?q=/mappings/&search_sort=desc',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

    @override_settings(LIST_MAX_LIMIT=1)
    def test_get_200_limit_capped(self):
        CollectionReference(expression='/foo/bar', collection=self.collection).save()

        response = self.client.get(self.collection.uri + 'references/?limit=1000', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response['num_found'], '2')
        self.assertEqual(response['pages'], '2')

        response = self.client.get(self.collection.uri + 'references/?limit=1000&page=2', format='json')
        self.assertEqual(len(response.data), 1)

    def test_get_200_with_resolved_repo_versions(self):
        duplicate_reference = CollectionReference(
            expression=f'{self.concept.parent.uri}concepts/duplicate/',
            collection=self.collection,
            system=self.concept.parent.uri,
            version='HEAD'
        )
        duplicate_reference.save()

        with patch.object(Source, 'resolve_reference_expression', wraps=Source.resolve_reference_expression) as mock:
            response = self.client.get(
                self.collection.uri + 'references/?includeResolvedRepoVersions=true',
                format='json'
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(mock.call_count, 1)
        for reference in response.data:
            self.assertIn('resolved_repo_versions', reference)
            self.assertEqual(
                [version['version_url'] for version in reference['resolved_repo_versions']],
                [self.concept.parent.uri]
            )

    def test_get_200_with_resolved_repo_versions_from_expansion(self):
        source = self.concept.parent
        v1 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)
        reference = CollectionReference(
            expression=f'{source.uri}concepts/{self.concept.mnemonic}/', collection=self.collection,
            system=source.uri, code=self.concept.mnemonic)
        reference.save()
        self.expansion.evaluated_source_versions.add(v1)

        response = self.client.get(
            self.collection.uri + 'references/?includeResolvedRepoVersions=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {item['expression']: [version['version_url'] for version in item['resolved_repo_versions']]
             for item in response.data},
            {reference.expression: [v1.uri], self.reference.expression: [source.uri]}
        )

    def test_delete_400(self):
        response = self.client.delete(
            self.collection.uri + 'references/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)

    def test_delete_400_expressions_that_are_not_a_list_of_text(self):
        for field in ('references', 'expressions'):
            for value in (self.reference.expression, 5, {'foo': 'bar'}, [{'expression': self.reference.expression}]):
                for query in ('', '?cascade=sourcemappings'):
                    with self.subTest(field=field, value=value, query=query):
                        response = self.client.delete(
                            self.collection.uri + 'references/' + query,
                            {field: value},
                            HTTP_AUTHORIZATION='Token ' + self.token,
                            format='json'
                        )

                        self.assertEqual(response.status_code, 400)
                        self.assertEqual(response.data, {field: ['a list of expressions, or "*"']})

        self.assertEqual(self.collection.references.count(), 1)

    def test_delete_400_ids_that_are_not_a_list_of_ids(self):
        for value in (self.reference.id, str(self.reference.id), {'foo': 'bar'}, ['foo'], [None], [True]):
            with self.subTest(value=value):
                response = self.client.delete(
                    self.collection.uri + 'references/',
                    {'ids': value},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {'ids': ['a list of reference ids']})

        self.assertEqual(self.collection.references.count(), 1)

    def test_delete_400_deletes_nothing_when_only_one_field_is_valid(self):
        expressions = [self.reference.expression]
        ids = [self.reference.id]
        expressions_error = ['a list of expressions, or "*"']
        ids_error = ['a list of reference ids']
        for data, errors in (
                *(({'expressions': expressions, 'ids': value}, {'ids': ids_error})
                  for value in ({}, False, None, '', 0, ['foo'])),
                *(({'ids': ids, field: value}, {field: expressions_error})
                  for field in ('references', 'expressions') for value in ({}, False, None, '', 0, [5])),
                *(({'expressions': expressions, 'references': value}, {'references': expressions_error})
                  for value in ({}, False, None, '', 0, [5])),
                ({'references': expressions, 'expressions': 5}, {'expressions': expressions_error}),
                ({'expressions': '*', 'ids': {}}, {'ids': ids_error}),
                ({'expressions': 5, 'ids': 5}, {'expressions': expressions_error, 'ids': ids_error}),
        ):
            with self.subTest(data=data):
                response = self.client.delete(
                    self.collection.uri + 'references/',
                    data,
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, errors)
                self.assertEqual(list(self.collection.references.values_list('id', flat=True)), ids)

    @patch('core.collections.models.batch_index_resources', Mock(apply_async=Mock()))
    def test_delete_204_with_an_empty_list_in_another_field(self):
        response = self.client.delete(
            self.collection.uri + 'references/',
            {'references': [], 'expressions': [self.reference.expression], 'ids': []},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.collection.references.count(), 0)

    @patch('core.collections.models.batch_index_resources', Mock(apply_async=Mock()))
    def test_delete_204_ids_as_text(self):
        response = self.client.delete(
            self.collection.uri + 'references/',
            {'ids': [str(self.reference.id)]},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.collection.references.count(), 0)

    @patch('core.collections.models.batch_index_resources', Mock(apply_async=Mock()))
    def test_delete_204_random(self):
        response = self.client.delete(
            self.collection.uri + 'references/',
            {'expressions': ['/foo/']},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.collection.references.count(), 1)
        self.assertEqual(self.collection.expansion.concepts.count(), 1)

    @patch('core.collections.models.batch_index_resources', Mock(apply_async=Mock()))
    def test_delete_204_all_expressions(self):
        response = self.client.delete(
            self.collection.uri + 'references/',
            {'expressions': '*'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.collection.references.count(), 0)
        self.assertEqual(self.collection.expansion.concepts.count(), 0)

    @patch('core.collections.models.batch_index_resources', Mock(apply_async=Mock()))
    def test_delete_204_bulk_reference_ids(self):
        response = self.client.delete(
            self.collection.uri + 'references/',
            {'ids': [self.reference.id]},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.collection.references.count(), 0)
        self.assertEqual(self.collection.expansion.concepts.count(), 0)

    @patch('core.collections.models.batch_index_resources', Mock(apply_async=Mock()))
    def test_delete_204_specific_expression(self):
        response = self.client.delete(
            self.collection.uri + 'references/',
            {
                'expressions': [self.concept.uri]
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.collection.references.count(), 0)
        self.assertEqual(self.collection.expansion.concepts.count(), 0)

        concept = ConceptFactory()
        MappingFactory(from_concept=concept, parent=concept.parent)
        response = self.client.put(
            self.collection.uri + 'references/?cascade=sourcemappings',
            {
                'data': {'mappings': [concept.uri]}
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.references.count(), 1)
        self.assertEqual(self.collection.expansion.concepts.count(), 1)
        self.assertEqual(self.collection.expansion.mappings.count(), 1)

        response = self.client.delete(
            self.collection.uri + 'references/',
            {
                'expressions': [concept.uri]
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 204)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.references.count(), 0)
        self.assertEqual(self.collection.expansion.concepts.count(), 0)
        self.assertEqual(self.collection.expansion.mappings.count(), 0)

    @patch('core.collections.views.add_references')
    def test_put_202_all(self, add_references_mock):
        add_references_mock.__name__ = 'add_references'

        response = self.client.put(
            self.collection.uri + 'references/?async=true',
            {'data': {'concepts': '*'}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.data,
            {
                'id': ANY,
                'task': ANY,
                'state': 'PENDING',
                'name': 'add_references',
                'queue': 'default',
                'username': 'foobar'
            }
        )
        add_references_mock.apply_async.assert_called_once()
        self.assertEqual(
            add_references_mock.apply_async.call_args[0],
            ((self.user.id, {'concepts': '*'}, self.collection.id, '', ''),)
        )
        self.assertEqual(
            add_references_mock.apply_async.call_args[1],
            {'task_id': ANY, 'queue': 'default'}
        )
        self.assertTrue(
            '-foobar~default' in add_references_mock.apply_async.call_args[1]['task_id'],
        )
        self.assertEqual(
            len(add_references_mock.apply_async.call_args[1]['task_id']), 36 + 1 + 7 + 1 + 6
        )

    def test_put_async_counts_what_the_references_added_once_they_commit(self):
        concept = ConceptFactory()
        retired_concept = ConceptFactory(retired=True)
        mapping = MappingFactory()
        published = []

        def record(task, *args, **kwargs):
            published.append((task, args[0] if args else kwargs.get('args')))

        def published_counts():
            return sorted((task.name, args) for task, args in published if task.name.endswith('_count'))

        # the tasks the request and then the worker queue are recorded, and run here as the worker would
        with override_settings(TEST_MODE=False), \
                patch.object(AsyncTask, 'apply_async', autospec=True, side_effect=record), \
                patch.object(QueueOnceCustomTask, 'apply_async', autospec=True, side_effect=record):
            response = self.client.put(
                self.collection.uri + 'references/?async=true',
                {'data': {'expressions': [
                    obj.get_latest_version().url for obj in [concept, retired_concept, mapping]]}},
                HTTP_AUTHORIZATION='Token ' + self.token,
                format='json'
            )
            self.assertEqual(response.status_code, 202)
            [(job, job_args)] = [(task, args) for task, args in published if task.name == add_references.name]
            with self.captureOnCommitCallbacks(execute=True):
                job(*job_args)
                counts_queued_before_commit = published_counts()

        self.assertEqual(counts_queued_before_commit, [])
        self.assertEqual(
            published_counts(),
            sorted([(update_collection_active_concepts_count.name, (self.collection.id,)),
                    (update_collection_active_mappings_count.name, (self.collection.id,))])
        )
        for task, args in published:
            if task.name.endswith('_count'):
                task.run(*args)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.expansion.concepts.count(), 3)
        self.assertEqual((self.collection.active_concepts, self.collection.active_mappings), (2, 1))

    def add_members_to_recount(self):
        # 2 active members, stored as 5 so only a recount gives 2
        other = ConceptFactory()
        self.collection.add_expressions({'expressions': [other.uri]}, self.user)
        Collection.objects.filter(id=self.collection.id).update(active_concepts=5, active_mappings=5)
        return other

    def assert_active_counts(self, concepts, mappings):
        self.collection.refresh_from_db()
        self.assertEqual((self.collection.active_concepts, self.collection.active_mappings), (concepts, mappings))

    def delete_references_via_api(self, data):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(
                self.collection.uri + 'references/', data, HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 204)

    def test_delete_by_expression_recounts(self):
        other = self.add_members_to_recount()

        self.delete_references_via_api({'expressions': [other.uri]})

        self.assertEqual(self.collection.expansion.concepts.count(), 1)
        self.assert_active_counts(1, 0)

    def test_delete_by_id_recounts(self):
        self.add_members_to_recount()

        self.delete_references_via_api({'ids': [self.reference.id]})

        self.assertEqual(self.collection.expansion.concepts.count(), 1)
        self.assert_active_counts(1, 0)

    def test_delete_all_recounts(self):
        self.add_members_to_recount()

        self.delete_references_via_api({'expressions': '*'})

        self.assertEqual(self.collection.expansion.concepts.count(), 0)
        self.assert_active_counts(0, 0)

    def queued_counts(self, call):
        """The count tasks queued for this collection before and after the call commits"""
        published = []

        def record(task, *args, **kwargs):
            published.append((task.name, args[0] if args else kwargs.get('args')))

        def get_counts():
            return sorted(entry for entry in published if entry[0].endswith('_count'))

        with override_settings(TEST_MODE=False), \
                patch.object(AsyncTask, 'apply_async', autospec=True, side_effect=record), \
                patch.object(QueueOnceCustomTask, 'apply_async', autospec=True, side_effect=record):
            with self.captureOnCommitCallbacks(execute=True):
                call()
                before = get_counts()
        return before, get_counts()

    def count_tasks(self):
        return sorted((task.name, (self.collection.id,)) for task in [
            update_collection_active_concepts_count, update_collection_active_mappings_count])

    def test_removing_references_queues_the_counts_once_it_commits(self):
        for expressions in [[self.concept.uri], '*']:
            before, after = self.queued_counts(
                lambda expressions=expressions: self.collection.delete_references(expressions))

            self.assertEqual(before, [])
            self.assertEqual(after, self.count_tasks())

    def test_removing_no_references_queues_no_count(self):
        _, after = self.queued_counts(lambda: self.collection.delete_references(['/unknown/']))

        self.assertEqual(after, [])
        self.assertTrue(self.collection.references.exists())

    @patch('core.collections.models.Expansion.update_collection_counts', Mock(side_effect=ValueError('no read')))
    def test_a_failed_recount_leaves_the_health_updated(self):
        with patch('core.collections.models.Expansion.update_health') as health_mock, \
                self.assertRaisesMessage(ValueError, 'no read'):
            seed_children_to_expansion(self.expansion.id, False, True)
        health_mock.assert_called_once()

        with patch('core.collections.models.Expansion.mark_health_out_of_date') as health_mock, \
                self.assertRaisesMessage(ValueError, 'no read'):
            readd_references_to_expansion_on_references_removal(self.expansion.id, [0])
        health_mock.assert_called_once()

    def test_readding_references_after_a_removal_queues_the_counts(self):
        # it changes members after the removal's own count may have run
        _, after = self.queued_counts(
            lambda: readd_references_to_expansion_on_references_removal(self.expansion.id, [0]))

        self.assertEqual(after, self.count_tasks())

    def test_readding_references_to_an_expansion_that_isnt_the_default_queues_no_count(self):
        expansion = ExpansionFactory(collection_version=self.collection, mnemonic='other')

        _, after = self.queued_counts(lambda: readd_references_to_expansion_on_references_removal(expansion.id, [0]))

        self.assertEqual(after, [])

    def test_rebuilding_the_default_expansion_queues_the_counts(self):
        _, after = self.queued_counts(lambda: seed_children_to_expansion(self.expansion.id, False, True))

        self.assertEqual(after, self.count_tasks())

    def test_rebuilding_another_expansion_queues_no_count(self):
        expansion = ExpansionFactory(collection_version=self.collection, mnemonic='other')

        _, after = self.queued_counts(lambda: seed_children_to_expansion(expansion.id, False, True))

        self.assertEqual(after, [])

    def test_put_200_an_address_included_and_excluded_answers_for_each(self):
        uri = ConceptFactory().uri
        both = [{'expression': uri}, {'expression': uri, 'exclude': True}]

        def put(data):
            response = self.client.put(
                self.collection.uri + 'references/', {'data': data},
                HTTP_AUTHORIZATION='Token ' + self.token, format='json')
            self.assertEqual(response.status_code, 200)
            return sorted(
                (item['expression'], item['added'], item.get('exclude')) for item in response.data)

        for saved_already in (None, False, True):
            with self.subTest(saved_already=saved_already):
                self.collection.references.all().delete()
                if saved_already is not None:
                    put([{'expression': uri, 'exclude': not saved_already}])

                self.assertEqual(put(both), sorted([
                    (uri, saved_already is not True, False),
                    (uri, saved_already is not False, True),
                ]))

        other = ConceptFactory().uri
        self.assertEqual(put([{'expression': other}]), [(other, True, None)])

        # an address the pair's begins with isn't answered with the pair's
        source_wide = ConceptFactory().parent.uri + 'concepts/'
        concept = Concept.objects.filter(parent__uri=source_wide[:-len('concepts/')]).first()
        uri = concept.versioned_object.uri
        self.collection.references.all().delete()
        self.assertEqual(
            put([{'expression': source_wide}, {'expression': uri}, {'expression': uri, 'exclude': True}]),
            sorted([(source_wide, True, None), (uri, True, False), (uri, True, True)]))

    def test_success_message_names_its_own_address_when_another_begins_with_it(self):
        view = CollectionReferencesView()
        view.parent_resource = self.collection
        source_wide = self.concept.parent.uri + 'concepts/'
        added = [self.concept.uri, source_wide]  # in either order

        for candidates in (added, added[::-1]):
            self.assertEqual(
                view.create_success_message(dict.fromkeys(candidates), source_wide, {})['expression'], source_wide)

    def test_put_200_specific_expression(self):  # pylint: disable=too-many-statements
        response = self.client.put(
            self.collection.uri + 'references/',
            {
                'data': {'concepts': [self.concept.uri]}
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'added': False,
                    'expression': self.concept.uri,
                    'message': {
                        self.concept.uri: {
                            'errors': [{
                                'description': 'Concept or Mapping reference name must be unique in a collection.',
                                'conflicting_references': [self.reference.uri]
                            }]
                        }
                    }
                }
            ]
        )

        concept2 = ConceptFactory()
        response = self.client.put(
            self.collection.uri + 'references/',
            {
                'data': {
                    'concepts': [concept2.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.references.count(), 2)
        self.assertEqual(self.collection.expansion.concepts.count(), 2)
        self.assertEqual(self.collection.active_concepts, 2)
        self.assertEqual(self.collection.active_mappings, 0)
        self.assertTrue(self.collection.references.filter(expression=concept2.uri).exists())
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': concept2.uri,
                    'message': f'The concept {concept2.mnemonic} is successfully added to '
                               f'collection {self.collection.name}'
                }
            ]
        )

        mapping = MappingFactory(from_concept=concept2, to_concept=self.concept, parent=self.concept.parent)

        response = self.client.put(
            self.collection.uri + 'references/',
            {
                'data': {
                    'mappings': [mapping.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.references.count(), 3)
        self.assertEqual(self.collection.expansion.concepts.count(), 2)
        self.assertEqual(self.collection.expansion.mappings.count(), 1)
        self.assertEqual(self.collection.active_concepts, 2)
        self.assertEqual(self.collection.active_mappings, 1)
        self.assertTrue(self.collection.references.filter(expression=mapping.uri).exists())
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': mapping.uri,
                    'message': f'The mapping {mapping.mnemonic} is successfully added to '
                               f'collection {self.collection.name}'
                }
            ]
        )

        concept3 = ConceptFactory()
        latest_version = concept3.get_latest_version()
        MappingFactory(from_concept=concept3, parent=concept3.parent)

        response = self.client.put(
            self.collection.uri + 'references/?cascade=sourcemappings',
            {
                'data': {
                    'concepts': [latest_version.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.references.count(), 4)
        self.assertEqual(self.collection.expansion.concepts.count(), 3)
        self.assertEqual(self.collection.expansion.mappings.count(), 2)
        self.assertEqual(self.collection.active_concepts, 3)
        self.assertEqual(self.collection.active_mappings, 2)
        self.assertTrue(self.collection.references.filter(expression=latest_version.uri).exists())
        reference = self.collection.references.last()
        self.assertTrue(reference.cascade, 'sourcemappings')
        self.assertTrue(
            reference.translation,
            'Include latest version "330827" of concept "concept2" from org2/source2 PLUS its mappings'
        )

        concept4 = ConceptFactory()
        latest_version = concept4.get_latest_version()
        MappingFactory(from_concept=concept4, parent=concept4.parent)

        response = self.client.put(
            self.collection.uri + 'references/',
            {
                'data': {
                    'system': latest_version.parent.url,
                    'code': latest_version.mnemonic,
                    'resource_version': latest_version.version,
                    'cascade': 'sourcemappings'
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.references.count(), 5)
        self.assertEqual(self.collection.expansion.concepts.count(), 4)
        self.assertEqual(self.collection.expansion.mappings.count(), 3)
        self.assertEqual(self.collection.active_concepts, 4)
        self.assertEqual(self.collection.active_mappings, 3)
        self.assertTrue(self.collection.references.filter(expression=latest_version.uri).exists())

        response = self.client.put(
            self.collection.uri + 'references/',
            {
                'data': {
                    'system': latest_version.parent.url,
                    'code': latest_version.mnemonic,
                    'resource_version': latest_version.version,
                    'cascade': 'sourcemappings',
                    'exclude': True
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.references.count(), 6)
        self.assertEqual(self.collection.expansion.concepts.count(), 3)
        self.assertEqual(self.collection.expansion.mappings.count(), 2)
        self.assertEqual(self.collection.active_concepts, 3)
        self.assertEqual(self.collection.active_mappings, 2)

    def test_put_200_reference_resolving_to_nothing_names_the_version_it_looked_in(self):
        source = self.concept.parent
        # unreleased, so the versionless concept2 reference still resolves to HEAD
        empty_version = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=False)
        concept2 = ConceptFactory(parent=source)
        missing_expression = f'{empty_version.uri}concepts/{concept2.mnemonic}/'

        response = self.client.put(
            self.collection.uri + 'references/',
            {'data': {'expressions': [missing_expression, concept2.uri]}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.collection.references.filter(expression=missing_expression).exists())
        self.assertEqual(self.collection.expansion.concepts.count(), 2)
        self.assertCountEqual(
            response.data,
            [
                {
                    'added': True,
                    'resolved': False,
                    'reason': 'not_found',
                    'expression': missing_expression,
                    'repo_versions': [empty_version.uri],
                    'message': f'The reference is saved in collection {self.collection.name}, but it resolved to '
                               f'no concepts or mappings in {empty_version.uri}'
                },
                {
                    'added': True,
                    'expression': concept2.uri,
                    'message': f'The concept {concept2.mnemonic} is successfully added to '
                               f'collection {self.collection.name}'
                }
            ]
        )

    @staticmethod
    def _source_with_concept_version_no_release_holds():
        """A concept version no released version holds; v2 holds its replacement"""
        source = OrganizationSourceFactory(organization=OrganizationFactory())
        concept = ConceptFactory(parent=source, mnemonic='c1')
        old = concept.get_latest_version()
        new = ConceptFactory(parent=source, mnemonic='c1', versioned_object=concept, version='new')
        old.sources.remove(source)
        v2 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)
        new.sources.add(v2)
        return source, old, v2

    def _put_with_resolution_on(self, expression):
        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True):
            return self.client.put(
                self.collection.uri + 'references/',
                {'data': {'expressions': [expression]}},
                HTTP_AUTHORIZATION='Token ' + self.token,
                format='json'
            )

    def test_put_200_pinned_reference_no_version_holds_says_so_end_to_end(self):
        source, old, _ = self._source_with_concept_version_no_release_holds()

        response = self._put_with_resolution_on(old.uri)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                'added': True,
                'resolved': False,
                'reason': 'concept_version_not_found',
                'expression': old.uri,
                'repo_versions': [source.uri],
                'message': f'The reference is saved in collection {self.collection.name}, but no version of '
                           f'{source.uri} has resource version {old.version}'
            }]
        )

    def test_health_counts_a_pinned_reference_to_a_missing_source_only_as_a_repository_not_found(self):
        _, old, _ = self._source_with_concept_version_no_release_holds()
        missing_expression = f'/orgs/nobody/sources/nothing/concepts/c1/{old.version}/'

        # the second is added beside the first, so its counts include the first's
        for expression, expected in (
                (old.uri, {'unresolved_references': 1}),
                (missing_expression, {'unresolved_references': 1, 'repository_not_found': 1})):
            with self.subTest(expression=expression):
                self.assertEqual(self._put_with_resolution_on(expression).status_code, 200)

                # computed from the entries the build stored, as the backfill recomputes it
                expansion = Expansion.objects.get(id=self.collection.expansion.id)
                reasons = {
                    reason['code']: reason['count'] for reason in ExpansionHealth(expansion).compute()['reasons']
                    if reason['code'] in ('unresolved_references', 'repository_not_found')}
                self.assertEqual(reasons, expected)

    def test_health_counts_a_pinned_reference_to_a_missing_source_as_built_once_the_url_registry_is_on(self):
        _, old, _ = self._source_with_concept_version_no_release_holds()
        expression = f'/orgs/nobody/sources/nothing/concepts/c1/{old.version}/'
        with patch.object(Expansion, 'get_system_version_namespace', new=staticmethod(lambda owner_url: None)):
            self.assertEqual(self._put_with_resolution_on(expression).status_code, 200)

        # recomputed from what the build stored, under the namespace the registry now gives its reference
        expansion = Expansion.objects.get(id=self.collection.expansion.id)
        with patch.object(Expansion, 'get_system_version_namespace', new=staticmethod(lambda owner_url: owner_url)):
            reasons = {
                reason['code']: reason['count'] for reason in ExpansionHealth(expansion).compute()['reasons']
                if reason['code'] in ('unresolved_references', 'repository_not_found')}
        self.assertEqual(reasons, {'repository_not_found': 1})

    def test_put_200_pinned_reference_naming_a_version_that_does_not_hold_it_names_that_version(self):
        _, old, v2 = self._source_with_concept_version_no_release_holds()
        expression = f'{v2.uri}concepts/c1/{old.version}/'

        response = self._put_with_resolution_on(expression)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['resolved'], False)
        self.assertEqual(response.data[0]['repo_versions'], [v2.uri])
        self.assertEqual(response.data[0]['reason'], 'concept_version_not_found')
        self.assertEqual(
            response.data[0]['message'],
            f'The reference is saved in collection {self.collection.name}, but {v2.uri} does not have '
            f'resource version {old.version}'
        )

    @patch('core.collections.views.add_references')
    def test_put_200_pinned_reference_no_version_holds_says_so(self, add_references_mock):
        add_references_mock.__name__ = 'add_references'
        source = self.concept.parent
        reference = CollectionReference(
            expression=f'{self.concept.uri}v9/', collection=self.collection, system=source.uri,
            code=self.concept.mnemonic, resource_version='v9')
        reference.save()
        add_references_mock.return_value = ([reference.id], {}, [[reference.id, REFERENCE_VERSION_NOT_HELD]])

        response = self.client.put(
            self.collection.uri + 'references/',
            {'data': {'expressions': [reference.expression]}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                'added': True,
                'resolved': False,
                'reason': 'concept_version_not_found',
                'expression': reference.expression,
                'repo_versions': [source.uri],
                'message': f'The reference is saved in collection {self.collection.name}, but no version of '
                           f'{source.uri} has resource version v9'
            }]
        )

    @patch('core.collections.views.add_references')
    def test_put_400_filter_with_a_property_or_op_it_cant_apply(self, add_references_mock):
        source = self.concept.parent
        expression = f'{source.uri}concepts/?conceptclass=Diagnosis'
        for data, expected in (
                ({'expressions': [expression]}, {expression: {'filter': [
                    "Filter property 'conceptclass' is not supported."]}}),
                ([{'system': source.uri, 'filter': [{'property': 'concept_class', 'op': 'is-a', 'value': 'D'}]}],
                 {f'{source.uri}concepts/?concept_class=D': {'filter': [
                     "Filter op 'is-a' is not supported for property 'concept_class'. Use one of: =, in."]}})):
            with self.subTest(data=data):
                response = self.client.put(
                    self.collection.uri + 'references/',
                    {'data': data},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), expected)
        add_references_mock.assert_not_called()
        self.assertEqual(self.collection.references.count(), 1)

    @patch('core.collections.views.add_references')
    def test_put_search_url_with_paging_parameters_isnt_refused(self, add_references_mock):
        add_references_mock.__name__ = 'add_references'
        add_references_mock.return_value = ([], {}, [])

        response = self.client.put(
            self.collection.uri + 'references/',
            {'data': {'expressions': [f'{self.concept.parent.uri}concepts/?q=fever&page=2&limit=25&sortAsc=name']}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        add_references_mock.assert_called_once()

    def test_put_200_concept_expression_with_a_query_string_its_filter_never_applies_to(self):
        response = self.client.put(
            self.collection.uri + 'references/',
            {'data': {'expressions': [f'{self.concept.uri}?includeMappings=true']}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)

    def test_put_200_reference_with_a_valueset_that_has_no_expansion_says_so_on_autoexpand_head(self):
        collection = UserCollectionFactory(user=self.user)
        expansion = ExpansionFactory(collection_version=collection, mnemonic='autoexpand-HEAD')
        collection.expansion_uri = expansion.uri
        collection.save()
        self.assertTrue(expansion.is_auto_generated)
        unexpanded = OrganizationCollectionFactory()

        response = self.client.put(
            collection.uri + 'references/',
            {'data': [
                {'system': self.concept.parent.uri, 'valueset': [unexpanded.uri], 'code': self.concept.mnemonic}]},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['resolved'], False)
        self.assertEqual(response.data[0]['reason'], 'valueset_not_expanded')
        self.assertEqual(
            response.data[0]['message'],
            f'The reference is saved in collection {collection.name}, but it adds nothing: '
            f'value set {unexpanded.uri} has no default expansion')
        self.assertEqual(collection.expansion.concepts.count(), 0)

    def test_put_200_reference_with_a_valueset_that_has_no_expansion_says_so(self):
        source = self.concept.parent
        concept = ConceptFactory(parent=source)
        unexpanded = OrganizationCollectionFactory()

        response = self.client.put(
            self.collection.uri + 'references/',
            {'data': [{'system': source.uri, 'valueset': [unexpanded.uri], 'code': concept.mnemonic}]},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['added'], True)
        self.assertEqual(response.data[0]['resolved'], False)
        self.assertEqual(response.data[0]['repo_versions'], [unexpanded.uri])
        self.assertEqual(response.data[0]['reason'], 'valueset_not_expanded')
        self.assertEqual(
            response.data[0]['message'],
            f'The reference is saved in collection {self.collection.name}, but it adds nothing: '
            f'value set {unexpanded.uri} has no default expansion')
        self.assertEqual(self.collection.expansion.concepts.count(), 1)

    @patch('core.collections.views.add_references')
    def test_put_200_reference_the_expansion_parameters_exclude_says_so(self, add_references_mock):
        add_references_mock.__name__ = 'add_references'
        source = self.concept.parent
        reference = CollectionReference(
            expression=self.concept.uri, collection=self.collection, system=source.uri, code=self.concept.mnemonic)
        reference.save()
        add_references_mock.return_value = (
            [reference.id], {}, [[reference.id, REFERENCE_EXCLUDED_BY_PARAMETERS]])

        response = self.client.put(
            self.collection.uri + 'references/',
            {'data': {'concepts': [self.concept.uri]}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['resolved'], False)
        self.assertEqual(response.data[0]['repo_versions'], [source.uri])
        self.assertEqual(response.data[0]['reason'], 'filtered_by_parameters')
        self.assertEqual(
            response.data[0]['message'],
            f"The reference is saved in collection {self.collection.name}, but the expansion's parameters "
            f"exclude everything it resolved to in {source.uri}"
        )

    @patch('core.collections.views.add_references')
    def test_put_200_unresolved_reference_gives_a_stable_reason_code(self, add_references_mock):
        add_references_mock.__name__ = 'add_references'
        source = self.concept.parent
        reference = CollectionReference(
            expression=self.concept.uri, collection=self.collection, system=source.uri, code=self.concept.mnemonic)
        reference.save()

        for reason, code in (
                (REFERENCE_FOUND_NOTHING, 'not_found'),
                (REFERENCE_EXCLUDED_BY_PARAMETERS, 'filtered_by_parameters'),
                (REFERENCE_VERSION_NOT_HELD, 'concept_version_not_found'),
                (REFERENCE_FILTER_NOT_APPLIED, 'filter_not_applied'),
                (REFERENCE_VALUESET_NOT_FOUND, 'repository_not_found'),
                (REFERENCE_VALUESET_NOT_EXPANDED, 'valueset_not_expanded'),
                ('some_future_reason', 'not_found')):
            with self.subTest(reason=reason):
                add_references_mock.return_value = ([reference.id], {}, [[reference.id, reason]])

                response = self.client.put(
                    self.collection.uri + 'references/',
                    {'data': {'concepts': [self.concept.uri]}},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(response.data), 1)
                self.assertEqual(response.data[0]['resolved'], False)
                self.assertEqual(response.data[0]['reason'], code)
                self.assertTrue(response.data[0]['message'])

    @patch('core.collections.views.add_references')
    def test_put_200_with_a_result_from_an_older_worker(self, add_references_mock):
        add_references_mock.__name__ = 'add_references'
        concept2 = ConceptFactory()
        reference = CollectionReference(
            expression=concept2.uri, collection=self.collection, system=concept2.parent.uri, code=concept2.mnemonic)
        reference.save()
        add_references_mock.return_value = ([reference.id], {})

        response = self.client.put(
            self.collection.uri + 'references/',
            {'data': {'concepts': [concept2.uri]}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                'added': True,
                'expression': concept2.uri,
                'message': f'The concept {concept2.mnemonic} is successfully added to '
                           f'collection {self.collection.name}'
            }]
        )

    @staticmethod
    def _private_source_with_empty_release():
        """A source only its org can view, whose latest release holds none of its concepts"""
        source = OrganizationSourceFactory(organization=OrganizationFactory(), public_access=ACCESS_TYPE_NONE)
        concept = ConceptFactory(parent=source, mnemonic='c1')
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True,
            public_access=ACCESS_TYPE_NONE)
        return source, concept, release

    def _put_expressions(self, expressions):
        return self.client.put(
            self.collection.uri + 'references/',
            {'data': {'expressions': expressions}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

    def _resolved_to_nothing_item(self, expression, repo_version):
        return {
            'added': True,
            'resolved': False,
            'reason': 'not_found',
            'expression': expression,
            'repo_versions': [repo_version],
            'message': f'The reference is saved in collection {self.collection.name}, but it resolved to '
                       f'no concepts or mappings in {repo_version}'
        }

    def _repository_not_found_item(self, expression, repository, named=None):
        return {
            'added': True,
            'resolved': False,
            'reason': 'repository_not_found',
            'expression': expression,
            'repo_versions': [repository],
            'message': f'The reference is saved in collection {self.collection.name}, but it adds nothing: '
                       f'{named or repository} could not be found'
        }

    def _added_after_release_item(self, expression, release, resource_type='concept'):
        return {
            'added': True,
            'resolved': False,
            'reason': 'not_in_release',
            'expression': expression,
            'repo_versions': [release.uri],
            'message': f'The reference is saved in collection {self.collection.name}, but its {resource_type} is not '
                       f'in {release.uri}, the release the collection uses, because it was added after '
                       f'that release. To include it, create a new release of {drop_version(release.uri)} and '
                       f'rebuild the expansion, or refer to a version of {drop_version(release.uri)} that has it'
        }

    def _use_auto_generated_expansion(self):
        expansion = ExpansionFactory(collection_version=self.collection, mnemonic='autoexpand-HEAD')
        self.collection.expansion_uri = expansion.uri
        self.collection.save()
        self.assertTrue(self.collection.expansion.is_auto_generated)

    @staticmethod
    def _source_with_concept_and_mapping_added_after_release():
        source = OrganizationSourceFactory(organization=OrganizationFactory())
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        concept = ConceptFactory(parent=source, mnemonic='c1')
        mapping = MappingFactory(parent=source, mnemonic='m1')
        return concept, mapping, release

    def test_put_200_reference_to_a_concept_added_after_the_release_says_why_on_both_kinds_of_expansion(self):
        for is_auto_generated in (False, True):
            with self.subTest(is_auto_generated=is_auto_generated):
                if is_auto_generated:
                    self._use_auto_generated_expansion()
                else:
                    self.assertFalse(self.collection.expansion.is_auto_generated)
                concept, mapping, release = self._source_with_concept_and_mapping_added_after_release()

                response = self._put_expressions([concept.uri, mapping.uri])

                self.assertEqual(response.status_code, 200)
                self.assertCountEqual(
                    list(response.data),
                    [
                        self._added_after_release_item(concept.uri, release),
                        self._added_after_release_item(mapping.uri, release, 'mapping')
                    ]
                )

    def test_put_200_reference_naming_the_release_a_concept_was_added_after_names_only_that_version(self):
        concept, _, release = self._source_with_concept_and_mapping_added_after_release()
        expression = f'{release.uri}concepts/{concept.mnemonic}/'

        response = self._put_expressions([expression])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data), [self._resolved_to_nothing_item(expression, release.uri)])

    def test_put_200_pinned_reference_no_version_holds_says_so_on_both_kinds_of_expansion(self):
        for is_auto_generated in (False, True):
            with self.subTest(is_auto_generated=is_auto_generated):
                if is_auto_generated:
                    self._use_auto_generated_expansion()
                source, old, _ = self._source_with_concept_version_no_release_holds()

                response = self._put_with_resolution_on(old.uri)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.data,
                    [{
                        'added': True,
                        'resolved': False,
                        'reason': 'concept_version_not_found',
                        'expression': old.uri,
                        'repo_versions': [source.uri],
                        'message': f'The reference is saved in collection {self.collection.name}, but no version '
                                   f'of {source.uri} has resource version {old.version}'
                    }]
                )

    def test_put_200_reference_to_a_repository_the_requester_cannot_view_answers_like_a_missing_one(self):
        source, concept, _ = self._private_source_with_empty_release()
        missing_uri = '/orgs/nobody/sources/nothing/'
        missing_expression = f'{missing_uri}concepts/c1/'
        missing_version_expression = f'{missing_uri}v1/concepts/c2/'

        response = self._put_expressions([concept.uri, missing_expression, missing_version_expression])

        self.assertEqual(response.status_code, 200)
        # OCL couldn't evaluate these: not answered as references that matched nothing
        self.assertCountEqual(
            list(response.data),
            [
                self._repository_not_found_item(concept.uri, source.uri),
                self._repository_not_found_item(missing_expression, missing_uri),
                self._repository_not_found_item(
                    missing_version_expression, missing_uri, named=f'version v1 of {missing_uri}'),
            ]
        )

    def test_put_200_reference_to_a_private_repository_names_the_version_to_its_members(self):
        source, concept, release = self._private_source_with_empty_release()
        source.organization.members.add(self.user)

        response = self._put_expressions([concept.uri])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data), [self._added_after_release_item(concept.uri, release)])

    def test_put_200_reference_to_a_private_repository_names_the_version_to_staff(self):
        _, concept, release = self._private_source_with_empty_release()
        self.user.is_staff = True
        self.user.save()

        response = self._put_expressions([concept.uri])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data), [self._added_after_release_item(concept.uri, release)])

    def test_put_200_pinned_reference_naming_a_version_the_requester_cannot_view_answers_like_a_missing_one(self):
        source, old, v2 = self._source_with_concept_version_no_release_holds()
        Source.objects.filter(mnemonic=source.mnemonic, organization=source.organization).update(
            public_access=ACCESS_TYPE_NONE)
        expression = f'{v2.uri}concepts/c1/{old.version}/'
        missing_source_uri = '/orgs/nobody/sources/nothing/'
        missing_expression = f'{missing_source_uri}v2/concepts/c1/{old.version}/'

        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True):
            response = self._put_expressions([expression, missing_expression])

        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(
            list(response.data),
            [
                {
                    'added': True,
                    'resolved': False,
                    'reason': 'concept_version_not_found',
                    'expression': _expression,
                    'repo_versions': [source_uri],
                    'message': f'The reference is saved in collection {self.collection.name}, but no version of '
                               f'{source_uri} has resource version {old.version}'
                } for _expression, source_uri in ((expression, source.uri), (missing_expression, missing_source_uri))
            ]
        )

    def test_put_expression_with_cascade_to_concepts(self):
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source1, mnemonic='concept1')
        concept2 = ConceptFactory(parent=source1)
        concept3 = ConceptFactory(parent=source2)
        concept4 = ConceptFactory(parent=source2)

        MappingFactory(
            mnemonic='m1-c1-c2-s1', from_concept=concept1.get_latest_version(),
            to_concept=concept2.get_latest_version(), parent=source1
        )
        MappingFactory(
            mnemonic='m2-c2-c1-s1', from_concept=concept2.get_latest_version(),
            to_concept=concept1.get_latest_version(), parent=source1
        )
        MappingFactory(
            mnemonic='m3-c1-c3-s2', from_concept=concept1.get_latest_version(),
            to_concept=concept3.get_latest_version(), parent=source2
        )
        MappingFactory(
            mnemonic='m4-c4-c3-s2', from_concept=concept4.get_latest_version(),
            to_concept=concept3.get_latest_version(), parent=source2
        )
        MappingFactory(
            mnemonic='m5-c4-c1-s1', from_concept=concept4.get_latest_version(),
            to_concept=concept1.get_latest_version(), parent=source1
        )

        response = self.client.put(
            self.collection.uri + 'references/?cascade=sourceToConcepts',
            {
                'data': {
                    'concepts': [concept1.get_latest_version().uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertTrue(all(data['added'] for data in response.data))
        self.assertEqual(
            sorted([data['expression'] for data in response.data]),
            sorted([concept1.get_latest_version().uri])
        )
        reference = self.collection.references.last()
        self.assertEqual(reference.cascade, 'sourcetoconcepts')
        self.assertEqual(
            reference.translation,
            f'Include version "{concept1.get_latest_version().version}" of concept "concept1" from {concept1.parent.parent.mnemonic}/{concept1.parent.mnemonic} PLUS its mappings and their target concepts'  # pylint: disable=line-too-long
        )

        response = self.client.put(
            self.collection.uri + 'references/?cascade=sourceToConcepts',
            {
                'data': {
                    'concepts': [concept4.get_latest_version().uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertTrue(all(data['added'] for data in response.data))
        self.assertEqual(
            sorted([data['expression'] for data in response.data]),
            sorted([concept4.get_latest_version().uri])
        )

        random_concept = ConceptFactory()

        response = self.client.put(
            self.collection.uri + 'references/?transformReferences=extensional',
            {
                'data': {'expression': random_concept.parent.uri},
                'cascade': {
                    'method': 'sourcetoconcepts',
                    'cascade levels': '*',
                    'map types': 'Q AND A,CONCEPT SET',
                    'return map types': '*'
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                 'added': False,
                 'expression': random_concept.parent.uri,
                 'message': [
                     'This field cannot be null.',
                     'Invalid cascade schema. Either "code" or "filter" must be provided'
                 ]
             }]
        )

        expr = random_concept.parent.uri + 'v1/concepts/excludeWildcard=true&excludeFuzzy=true&includeSearchMETA=true'
        response = self.client.put(
            self.collection.uri + 'references/?cascade=sourcemappings',
            {
                'data': [{
                    'expression': expr
                }]
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                 'added': False,
                 'expression': expr,
                 'message': [
                     'Invalid cascade schema. Either "code" or "filter" must be provided'
                 ]
             }]
        )

    def test_put_expression_transform_to_latest_version(self):
        concept2 = ConceptFactory()
        concept2_latest_version = concept2.get_latest_version()
        concept3 = ConceptFactory()
        concept3_latest_version = concept3.get_latest_version()

        self.assertNotEqual(concept2.uri, concept2_latest_version.uri)
        self.assertNotEqual(concept3.uri, concept3_latest_version.uri)

        response = self.client.put(
            self.collection.uri + 'references/?transformReferences=resourceVersions',
            {
                'data': {
                    'concepts': [concept2.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': concept2_latest_version.uri,
                    'message': ANY
                }
            ]
        )

        response = self.client.put(
            self.collection.uri + 'references/',
            {
                'data': {
                    'concepts': [concept3.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': concept3.uri,
                    'message': ANY
                }
            ]
        )

        self.assertFalse(self.collection.references.filter(expression=concept2.uri).exists())
        self.assertFalse(self.collection.references.filter(expression=concept3_latest_version.uri).exists())
        self.assertTrue(self.collection.references.filter(expression=concept2_latest_version.uri).exists())
        self.assertTrue(self.collection.references.filter(expression=concept3.uri).exists())

    def test_put_expression_transform_to_extensional(self):
        concept2 = ConceptFactory()
        concept2_latest_version = concept2.get_latest_version()
        concept3 = ConceptFactory()
        concept3_latest_version = concept3.get_latest_version()

        self.assertNotEqual(concept2.uri, concept2_latest_version.uri)
        self.assertNotEqual(concept3.uri, concept3_latest_version.uri)

        response = self.client.put(
            self.collection.uri + 'references/?transformReferences=extensional',
            {
                'data': {
                    'concepts': [concept2.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': concept2.uri,
                    'message': ANY
                }
            ]
        )

        response = self.client.put(
            self.collection.uri + 'references/',
            {
                'data': {
                    'concepts': [concept3.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': concept3.uri,
                    'message': ANY
                }
            ]
        )

        self.assertTrue(self.collection.references.filter(expression=concept2.uri).exists())
        self.assertFalse(self.collection.references.filter(expression=concept2_latest_version.uri).exists())
        self.assertTrue(self.collection.references.filter(expression=concept3.uri).exists())
        self.assertFalse(self.collection.references.filter(expression=concept3_latest_version.uri).exists())

    def test_put_expression_cascade_and_transform_to_resource_versions_generate_multiple_references(self):
        source = OrganizationSourceFactory()
        concept2 = ConceptFactory(parent=source)
        concept2_latest_version = concept2.get_latest_version()
        concept3 = ConceptFactory(parent=source)
        concept3_latest_version = concept3.get_latest_version()
        mapping = MappingFactory(from_concept=concept2, to_concept=concept3, parent=source)
        mapping_latest_version = mapping.get_latest_version()

        self.assertNotEqual(concept2.uri, concept2_latest_version.uri)
        self.assertNotEqual(concept3.uri, concept3_latest_version.uri)
        self.assertNotEqual(mapping.uri, mapping_latest_version.uri)
        response = self.client.put(
            self.collection.uri + 'references/?transformReferences=resourceVersions',
            {
                'data': {
                    'expressions': [concept2.uri]
                },
                'cascade': {
                    'cascade_levels': "*",
                    'return_map_types': '*',
                    'method': 'sourcetoconcepts'
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)
        self.assertEqual(
            [data for data in response.data if data['expression'] == concept2_latest_version.uri],
            [
                {
                    'added': True,
                    'expression': concept2_latest_version.uri,
                    'message': ANY
                }
            ]
        )
        self.assertEqual(
            [data for data in response.data if data['expression'] == concept3_latest_version.uri],
            [
                {
                    'added': True,
                    'expression': concept3_latest_version.uri,
                    'message': ANY
                }
            ]
        )
        self.assertEqual(
            [data for data in response.data if data['expression'] == mapping_latest_version.uri],
            [
                {
                    'added': True,
                    'expression': mapping_latest_version.uri,
                    'message': ANY
                }
            ]
        )

        self.assertEqual(self.collection.references.count(), 4)
        self.assertEqual(self.collection.expansion.concepts.count(), 3)
        self.assertEqual(self.collection.expansion.mappings.count(), 1)
        self.assertTrue(
            self.collection.references.filter(
                expression=concept2_latest_version.uri,
                code=concept2_latest_version.mnemonic,
                resource_version=concept2_latest_version.version,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=concept3_latest_version.uri,
                code=concept3_latest_version.mnemonic,
                resource_version=concept3_latest_version.version,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=mapping_latest_version.uri,
                code=mapping_latest_version.mnemonic,
                resource_version=mapping_latest_version.version,
                reference_type='mappings',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )

        # excluding one of them should keep rest same -- bug
        response = self.client.put(
            self.collection.uri + 'references/',
            {
                "data": {
                    "concepts": [drop_version(concept3.uri)],
                    "exclude": True
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.collection.references.count(), 5)
        self.assertEqual(self.collection.expansion.concepts.count(), 2)
        self.assertEqual(self.collection.expansion.mappings.count(), 1)
        self.assertTrue(
            self.collection.references.filter(
                expression=concept2_latest_version.uri,
                code=concept2_latest_version.mnemonic,
                resource_version=concept2_latest_version.version,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=mapping_latest_version.uri,
                code=mapping_latest_version.mnemonic,
                resource_version=mapping_latest_version.version,
                reference_type='mappings',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=concept3_latest_version.uri,
                code=concept3_latest_version.mnemonic,
                resource_version=concept3_latest_version.version,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=concept3_latest_version.uri,
                code=concept3_latest_version.mnemonic,
                resource_version=concept3_latest_version.version,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=drop_version(concept3_latest_version.uri),
                code=concept3_latest_version.mnemonic,
                reference_type='concepts',
                include=False,
            ).exists()
        )

    def test_put_expression_cascade_and_transform_to_extensional_generate_multiple_references(self):
        source = OrganizationSourceFactory()
        concept2 = ConceptFactory(parent=source)
        concept2_latest_version = concept2.get_latest_version()
        concept3 = ConceptFactory(parent=source)
        concept3_latest_version = concept3.get_latest_version()
        mapping = MappingFactory(from_concept=concept2, to_concept=concept3, parent=source)
        mapping_latest_version = mapping.get_latest_version()

        self.assertNotEqual(concept2.uri, concept2_latest_version.uri)
        self.assertNotEqual(concept3.uri, concept3_latest_version.uri)
        self.assertNotEqual(mapping.uri, mapping_latest_version.uri)
        response = self.client.put(
            self.collection.uri + 'references/?transformReferences=extensional',
            {
                'data': {
                    'expressions': [concept2.uri]
                },
                'cascade': {
                    'cascade_levels': "*",
                    'return_map_types': '*',
                    'method': 'sourcetoconcepts'
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)
        self.assertEqual(
            [data for data in response.data if data['expression'] == concept2.uri],
            [
                {
                    'added': True,
                    'expression': concept2.uri,
                    'message': ANY
                }
            ]
        )
        self.assertEqual(
            [data for data in response.data if data['expression'] == concept3.uri],
            [
                {
                    'added': True,
                    'expression': concept3.uri,
                    'message': ANY
                }
            ]
        )
        self.assertEqual(
            [data for data in response.data if data['expression'] == mapping.uri],
            [
                {
                    'added': True,
                    'expression': mapping.uri,
                    'message': ANY
                }
            ]
        )

        self.assertEqual(self.collection.references.count(), 4)
        self.assertEqual(self.collection.expansion.concepts.count(), 3)
        self.assertEqual(self.collection.expansion.mappings.count(), 1)
        self.assertTrue(
            self.collection.references.filter(
                expression=concept2.uri,
                code=concept2.mnemonic,
                resource_version=None,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=concept3.uri,
                code=concept3.mnemonic,
                resource_version=None,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=mapping.uri,
                code=mapping.mnemonic,
                resource_version=None,
                reference_type='mappings',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )

        # excluding one of them should keep rest same -- bug
        response = self.client.put(
            self.collection.uri + 'references/',
            {
                "data": {
                    "concepts": [drop_version(concept3.uri)],
                    "exclude": True
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.collection.references.count(), 5)
        self.assertEqual(self.collection.expansion.concepts.count(), 2)
        self.assertEqual(self.collection.expansion.mappings.count(), 1)
        self.assertTrue(
            self.collection.references.filter(
                expression=concept2.uri,
                code=concept2.mnemonic,
                resource_version=None,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=mapping.uri,
                code=mapping.mnemonic,
                resource_version=None,
                reference_type='mappings',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=concept3.uri,
                code=concept3.mnemonic,
                resource_version=None,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=concept3.uri,
                code=concept3.mnemonic,
                resource_version=None,
                reference_type='concepts',
                cascade__isnull=True,
                transform__isnull=True,
                include=True,
            ).exists()
        )
        self.assertTrue(
            self.collection.references.filter(
                expression=drop_version(concept3_latest_version.uri),
                code=concept3_latest_version.mnemonic,
                reference_type='concepts',
                include=False,
            ).exists()
        )

    def test_put_bad_expressions(self):
        expression = {
           "data": {
                "url": [
                    "http://worldhealthorganization.github.io/ddcc/ValueSet/DDCC-QR-Format-ValueSet"
                ]
            }
        }
        response = self.client.put(
            self.collection.uri + 'references/',
            expression,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

        response = self.client.put(
            self.collection.uri + 'references/',
            {
                "data": {
                    "concepts": [],
                    "mappings": [],
                    "exclude": True
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 400)

    def test_put_with_updated_resolve_reference_rules(self):  # pylint: disable=too-many-statements
        collection = UserCollectionFactory(mnemonic='coll1', user=self.user)
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()

        source1 = OrganizationSourceFactory(mnemonic='source1')
        source1_v1 = OrganizationSourceFactory(
            mnemonic='source1', organization=source1.organization, version='v1', released=True)
        source1_v2 = OrganizationSourceFactory(
            mnemonic='source1', organization=source1.organization, version='v2', released=True)

        concept1 = ConceptFactory(
            parent=source1, mnemonic='concept1', datatype='N/A', names=1, names__name="concept_1_name")
        user = concept1.created_by
        concept1_v1 = concept1.get_latest_version()
        concept1_v1.is_latest_version = True
        concept1_v1.version = 'v1'
        concept1_v1.save()
        Concept.create_new_version_for(
            concept1.clone(),
            {
                'datatype': 'N/A',
                'comment': 'Changed datatype to Numeric',
                'version': 'v2',
                'names': [{
                    'locale': 'en',
                    'name': 'English',
                    'locale_preferred': True
                }]
            },
            user
        )
        concept1_v2 = concept1.get_latest_version()
        concept1_v2.is_latest_version = True
        concept1_v2.version = 'v2'
        concept1_v2.save()
        Concept.create_new_version_for(
            concept1.clone(),
            {
                'datatype': 'String',
                'comment': 'Changed datatype to String',
                'version': 'v3',
                'names': [{
                    'locale': 'en',
                    'name': 'English',
                    'locale_preferred': True
                }]
            },
            user
        )
        concept1_v3 = concept1.get_latest_version()
        concept1_v3.is_latest_version = True
        concept1_v3.version = 'v3'
        concept1_v3.save()
        Concept.create_new_version_for(
            concept1.clone(),
            {
                'datatype': 'JSON',
                'comment': 'Changed datatype to JSON',
                'version': 'v4',
                'names': [{
                    'locale': 'en',
                    'name': 'English',
                    'locale_preferred': True
                }]
            },
            user
        )
        concept1_v4 = concept1.get_latest_version()
        concept1_v4.is_latest_version = True
        concept1_v4.version = 'v4'
        concept1_v4.save()

        self.assertEqual(Concept.objects.filter(mnemonic='concept1').count(), 5)

        source1.concepts.add(concept1_v2)
        source1_v1.concepts.add(concept1_v2)
        source1_v1.concepts.add(concept1_v3)
        source1_v2.concepts.add(concept1_v3)
        source1_v2.concepts.add(concept1_v4)

        response = self.client.put(
            collection.uri + 'references/',
            {
                'data': {'concepts': [source1_v1.uri + 'concepts/' + concept1_v2.mnemonic + '/']}
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': source1_v1.uri + 'concepts/' + concept1_v2.mnemonic + '/',
                    'message': f'The reference is successfully added to collection {collection.name}'
                }
            ]
        )
        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.concepts.first().uri, concept1_v3.uri)
        self.assertEqual(len(expansion.unresolved_repo_versions), 0)
        self.assertEqual(expansion.evaluated_source_versions.count(), 0)
        self.assertEqual(expansion.explicit_source_versions.count(), 1)
        self.assertEqual(expansion.explicit_source_versions.first().uri, source1_v1.uri)

        response = self.client.put(
            collection.uri + 'references/',
            {
                'data': {'concepts': [source1_v2.uri + 'concepts/' + concept1_v2.mnemonic + '/']}
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': source1_v2.uri + 'concepts/' + concept1_v2.mnemonic + '/',
                    'message': f'The reference is successfully added to collection {collection.name}'
                }
            ]
        )
        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(
            sorted(expansion.concepts.values_list('uri', flat=True)), sorted([concept1_v4.uri]))
        self.assertEqual(len(expansion.unresolved_repo_versions), 0)
        self.assertEqual(expansion.evaluated_source_versions.count(), 0)
        self.assertEqual(expansion.explicit_source_versions.count(), 2)
        self.assertEqual(
            sorted(expansion.explicit_source_versions.values_list('uri', flat=True)),
            sorted([source1_v2.uri, source1_v1.uri])
        )

        expansion.concepts.clear()
        expansion.explicit_source_versions.clear()
        CollectionReference.objects.filter(collection=collection).delete()

        response = self.client.put(
            collection.uri + 'references/',
            {
                'data': {
                    'concepts': [concept1_v3.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': concept1_v3.uri,
                    'message': 'Added the concept version to the collection.'
                               ' Future updates will not be added automatically.'
                }
            ]
        )
        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(
            sorted(expansion.concepts.values_list('uri', flat=True)), sorted([concept1_v3.uri]))
        self.assertEqual(len(expansion.unresolved_repo_versions), 0)
        self.assertEqual(expansion.evaluated_source_versions.count(), 0)
        self.assertEqual(expansion.explicit_source_versions.count(), 1)
        self.assertEqual(
            sorted(expansion.explicit_source_versions.values_list('uri', flat=True)),
            sorted([source1_v2.uri])
        )

        expansion.concepts.clear()
        expansion.explicit_source_versions.clear()
        CollectionReference.objects.filter(collection=collection).delete()

        response = self.client.put(
            collection.uri + 'references/',
            {
                'data': {
                    'concepts': [concept1.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'added': True,
                    'expression': concept1.uri,
                    'message': f'The concept concept1 is successfully added to collection {collection.name}'
                }
            ]
        )
        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(
            sorted(expansion.concepts.values_list('uri', flat=True)), sorted([concept1_v4.uri]))
        self.assertEqual(len(expansion.unresolved_repo_versions), 0)
        self.assertEqual(expansion.evaluated_source_versions.count(), 1)
        self.assertEqual(expansion.explicit_source_versions.count(), 0)
        self.assertEqual(
            sorted(expansion.evaluated_source_versions.values_list('uri', flat=True)),
            sorted([source1_v2.uri])
        )


class CollectionReferencesPreviewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory(username='foobar')
        self.token = self.user.get_token()
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.concept = ConceptFactory()
        self.reference = CollectionReference(
            expression=self.concept.uri, collection=self.collection, system=self.concept.parent.uri, version='HEAD')
        self.reference.full_clean()
        self.reference.save()
        self.expansion.concepts.set(self.reference.concepts.all())
        self.assertEqual(self.collection.references.count(), 1)
        self.assertEqual(self.expansion.concepts.count(), 1)

    def test_post_200_specific_expression(self):  # pylint: disable=too-many-statements
        response = self.client.post(
            self.collection.uri + 'references/preview/',
            {'data': {'concepts': [self.concept.uri]}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'reference': self.concept.uri,
                    'concepts': [ConceptListSerializer(self.concept).data],
                    'mappings': [],
                    'concepts_count': 1,
                    'mappings_count': 0,
                    'exclude': False
                }
            ]
        )

        concept2 = ConceptFactory()
        response = self.client.post(
            self.collection.uri + 'references/preview/',
            {'data': {'concepts': [concept2.uri]}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'reference': concept2.uri,
                    'concepts': [ConceptListSerializer(concept2).data],
                    'mappings': [],
                    'concepts_count': 1,
                    'mappings_count': 0,
                    'exclude': False
                }
            ]
        )

        mapping = MappingFactory(from_concept=concept2, to_concept=self.concept, parent=self.concept.parent)

        response = self.client.post(
            self.collection.uri + 'references/preview/',
            {'data': {'mappings': [mapping.uri]}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'reference': mapping.uri,
                    'concepts': [],
                    'mappings': [MappingListSerializer(mapping).data],
                    'concepts_count': 0,
                    'mappings_count': 1,
                    'exclude': False
                }
            ]
        )

        concept3 = ConceptFactory()
        latest_version = concept3.get_latest_version()
        mapping = MappingFactory(from_concept=concept3, parent=concept3.parent)

        response = self.client.post(
            self.collection.uri + 'references/preview/?cascade=sourcemappings',
            {'data': {'concepts': [latest_version.uri]}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            sorted(response.data, key=lambda ref: ref['reference']),
            [
                {
                    'reference': latest_version.uri,
                    'concepts': [ConceptListSerializer(latest_version).data],
                    'mappings': [MappingListSerializer(mapping).data],
                    'concepts_count': 1,
                    'mappings_count': 1,
                    'exclude': False
                }
            ]
        )

        concept4 = ConceptFactory()
        latest_version = concept4.get_latest_version()
        mapping2 = MappingFactory(from_concept=concept4, parent=concept4.parent)

        response = self.client.post(
            self.collection.uri + 'references/preview/',
            {
                'data': {
                    'system': latest_version.parent.url,
                    'code': latest_version.mnemonic,
                    'resource_version': latest_version.version,
                    'cascade': 'sourcemappings'
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'reference': latest_version.uri,
                    'concepts': [ConceptListSerializer(latest_version).data],
                    'mappings': [MappingListSerializer(mapping2).data],
                    'concepts_count': 1,
                    'mappings_count': 1,
                    'exclude': False
                }
            ]
        )

        response = self.client.post(
            self.collection.uri + 'references/preview/',
            {
                'data': {
                    'system': latest_version.parent.url,
                    'code': latest_version.mnemonic,
                    'resource_version': latest_version.version,
                    'cascade': 'sourcemappings',
                    'exclude': True
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'reference': latest_version.uri,
                    'concepts': [ConceptListSerializer(latest_version).data],
                    'mappings': [MappingListSerializer(mapping2).data],
                    'concepts_count': 1,
                    'mappings_count': 1,
                    'exclude': True
                }
            ]
        )

    def test_post_expression_with_cascade_to_concepts_and_transform_previews_each_resource_once_in_the_release(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        child = ConceptFactory(parent=source)
        MappingFactory(parent=source, from_concept=concept.get_latest_version(), to_concept=child.get_latest_version())
        release = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v1', released=True)
        release.concepts.add(concept.get_latest_version(), child.get_latest_version())
        release.mappings.add(*Mapping.objects.filter(parent=source).exclude(id=models.F('versioned_object_id')))
        errors = Concept.create_new_version_for(  # HEAD moves on: the child changed since the release
            child.clone(), {'names': [{'locale': 'en', 'name': 'edited'}]}, child.created_by,
            create_parent_version=False)
        self.assertFalse(errors)

        response = self.client.post(
            self.collection.uri + 'references/preview/?cascade=sourceToConcepts&transformReferences=extensional',
            {'data': {'concepts': [concept.uri]}}, HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(ref['reference'] for ref in response.data),
            sorted([concept.uri, child.uri, Mapping.objects.get(
                parent=source, id=models.F('versioned_object_id')).uri]))
        by_reference = {ref['reference']: ref for ref in response.data}
        # the release's row of the child, which HEAD has since edited
        self.assertEqual(
            [str(row['uuid']) for row in by_reference[child.uri]['concepts']],
            [str(release.concepts.get(versioned_object_id=child.id).id)])

    def test_post_expression_with_cascade_to_concepts(self):
        def normalized(refs):  # concept order within a reference is not guaranteed
            return [{**ref, 'concepts': sorted(ref['concepts'], key=lambda c: c['uuid'])}
                    for ref in sorted(refs, key=lambda ref: ref['reference'])]

        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source1, mnemonic='concept1')
        concept2 = ConceptFactory(parent=source1)
        concept3 = ConceptFactory(parent=source2)
        concept4 = ConceptFactory(parent=source2)

        mapping1 = MappingFactory(
            mnemonic='m1-c1-c2-s1', from_concept=concept1.get_latest_version(),
            to_concept=concept2.get_latest_version(), parent=source1
        )
        MappingFactory(
            mnemonic='m2-c2-c1-s1', from_concept=concept2.get_latest_version(),
            to_concept=concept1.get_latest_version(), parent=source1
        )
        MappingFactory(
            mnemonic='m3-c1-c3-s2', from_concept=concept1.get_latest_version(),
            to_concept=concept3.get_latest_version(), parent=source2
        )
        mapping4 = MappingFactory(
            mnemonic='m4-c4-c3-s2', from_concept=concept4.get_latest_version(),
            to_concept=concept3.get_latest_version(), parent=source2
        )
        MappingFactory(
            mnemonic='m5-c4-c1-s1', from_concept=concept4.get_latest_version(),
            to_concept=concept1.get_latest_version(), parent=source1
        )

        response = self.client.post(
            self.collection.uri + 'references/preview/?cascade=sourceToConcepts',
            {
                'data': {
                    'concepts': [concept1.get_latest_version().uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            normalized(response.data),
            normalized([
                {
                    'reference': concept1.get_latest_version().uri,
                    'concepts': ConceptListSerializer([concept1.get_latest_version(), concept2], many=True).data,
                    'concepts_count': 2,
                    'mappings': [MappingListSerializer(mapping1).data],
                    'mappings_count': 1,
                    'exclude': False
                }
            ])
        )

        response = self.client.post(
            self.collection.uri + 'references/preview/?cascade=sourceToConcepts',
            {
                'data': {
                    'concepts': [concept4.get_latest_version().uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            normalized(response.data),
            normalized([
                {
                    'reference': concept4.get_latest_version().uri,
                    'concepts': ConceptListSerializer([concept3, concept4.get_latest_version()], many=True).data,
                    'concepts_count': 2,
                    'mappings': [MappingListSerializer(mapping4).data],
                    'mappings_count': 1,
                    'exclude': False
                }
            ])
        )

        random_concept = ConceptFactory()

        response = self.client.post(
            self.collection.uri + 'references/preview/?transformReferences=extensional',
            {
                'data': {'expression': random_concept.parent.uri},
                'cascade': {
                    'method': 'sourcetoconcepts',
                    'cascade levels': '*',
                    'map types': 'Q AND A,CONCEPT SET',
                    'return map types': '*'
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                 'reference': random_concept.parent.uri,
                 'concepts': [],
                 'mappings': [],
                 'concepts_count': 0,
                 'mappings_count': 0,
                 'exclude': False
             }]
        )

        expr = random_concept.parent.uri + 'v1/concepts/excludeWildcard=true&excludeFuzzy=true&includeSearchMETA=true'
        response = self.client.post(
            self.collection.uri + 'references/preview/?cascade=sourcemappings',
            {
                'data': [{
                    'expression': expr
                }]
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                'reference': expr,
                'concepts': [],
                'mappings': [],
                'concepts_count': 0,
                'mappings_count': 0,
                'exclude': False
            }]
        )

    def test_post_expression_transform_to_latest_version(self):
        concept2 = ConceptFactory()
        concept2_latest_version = concept2.get_latest_version()
        concept3 = ConceptFactory()
        concept3_latest_version = concept3.get_latest_version()

        self.assertNotEqual(concept2.uri, concept2_latest_version.uri)
        self.assertNotEqual(concept3.uri, concept3_latest_version.uri)

        response = self.client.post(
            self.collection.uri + 'references/preview/?transformReferences=resourceVersions',
            {
                'data': {
                    'concepts': [concept2.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                'reference': concept2.get_latest_version().uri,
                'concepts': [ConceptListSerializer(concept2.get_latest_version()).data],
                'mappings': [],
                'concepts_count': 1,
                'mappings_count': 0,
                'exclude': False
            }]
        )

    def test_post_expression_transform_to_extensional(self):
        concept2 = ConceptFactory()
        concept2_latest_version = concept2.get_latest_version()
        concept3 = ConceptFactory()
        concept3_latest_version = concept3.get_latest_version()

        self.assertNotEqual(concept2.uri, concept2_latest_version.uri)
        self.assertNotEqual(concept3.uri, concept3_latest_version.uri)

        response = self.client.post(
            self.collection.uri + 'references/preview/?transformReferences=extensional',
            {
                'data': {
                    'concepts': [concept2.uri]
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                'reference': concept2.uri,
                'concepts': [ConceptListSerializer(concept2).data],
                'mappings': [],
                'concepts_count': 1,
                'mappings_count': 0,
                'exclude': False
            }]
        )

    def test_post_expression_cascade_and_transform_to_resource_versions_generate_multiple_references(self):
        source = OrganizationSourceFactory()
        concept2 = ConceptFactory(parent=source, mnemonic='concept2')
        concept2_latest_version = concept2.get_latest_version()
        concept3 = ConceptFactory(parent=source, mnemonic='concept3')
        concept3_latest_version = concept3.get_latest_version()
        mapping = MappingFactory(from_concept=concept2, to_concept=concept3, parent=source)
        mapping_latest_version = mapping.get_latest_version()

        self.assertNotEqual(concept2.uri, concept2_latest_version.uri)
        self.assertNotEqual(concept3.uri, concept3_latest_version.uri)
        self.assertNotEqual(mapping.uri, mapping_latest_version.uri)
        response = self.client.post(
            self.collection.uri + 'references/preview/?transformReferences=resourceVersions',
            {
                'data': {
                    'expressions': [concept2.uri]
                },
                'cascade': {
                    'cascade_levels': "*",
                    'return_map_types': '*',
                    'method': 'sourcetoconcepts'
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)
        results = sorted(response.data, key=lambda ref: ref['reference'])
        self.assertEqual(
            results[0],
            {
                'reference': concept2_latest_version.uri,
                'concepts': [ConceptListSerializer(concept2_latest_version).data],
                'mappings': [],
                'concepts_count': 1,
                'mappings_count': 0,
                'exclude': False
            }
        )
        self.assertEqual(
            results[1],
            {
                'reference': concept3_latest_version.uri,
                'concepts': [ConceptListSerializer(concept3_latest_version).data],
                'mappings': [],
                'concepts_count': 1,
                'mappings_count': 0,
                'exclude': False
            }
        )
        self.assertEqual(
            results[2],
            {
                'reference': mapping_latest_version.uri,
                'concepts': [],
                'mappings': [MappingListSerializer(mapping_latest_version).data],
                'concepts_count': 0,
                'mappings_count': 1,
                'exclude': False
            }
        )

        response = self.client.post(
            self.collection.uri + 'references/preview/',
            {
                "data": {
                    "concepts": [drop_version(concept3.uri)],
                    "exclude": True
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [{
                'reference': concept3.uri,
                'concepts': [ConceptListSerializer(concept3).data],
                'mappings': [],
                'concepts_count': 1,
                'mappings_count': 0,
                'exclude': True
            }]
        )

    def test_post_expression_cascade_and_transform_to_extensional_generate_multiple_references(self):
        source = OrganizationSourceFactory()
        concept2 = ConceptFactory(parent=source)
        concept2_latest_version = concept2.get_latest_version()
        concept3 = ConceptFactory(parent=source)
        concept3_latest_version = concept3.get_latest_version()
        mapping = MappingFactory(from_concept=concept2, to_concept=concept3, parent=source)
        mapping_latest_version = mapping.get_latest_version()

        self.assertNotEqual(concept2.uri, concept2_latest_version.uri)
        self.assertNotEqual(concept3.uri, concept3_latest_version.uri)
        self.assertNotEqual(mapping.uri, mapping_latest_version.uri)
        response = self.client.post(
            self.collection.uri + 'references/preview/?transformReferences=extensional',
            {
                'data': {
                    'expressions': [concept2.uri]
                },
                'cascade': {
                    'cascade_levels': "*",
                    'return_map_types': '*',
                    'method': 'sourcetoconcepts'
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)
        # keyed by reference: sorting the URIs as strings depends on the factory sequence (concept1000 < concept999)
        results = {ref['reference']: ref for ref in response.data}
        self.assertEqual(
            results[concept2.uri],
            {
                'reference': concept2.uri,
                'concepts': [ConceptListSerializer(concept2).data],
                'mappings': [],
                'concepts_count': 1,
                'mappings_count': 0,
                'exclude': False
            }
        )
        self.assertEqual(
            results[concept3.uri],
            {
                'reference': concept3.uri,
                'concepts': [ConceptListSerializer(concept3).data],
                'mappings': [],
                'concepts_count': 1,
                'mappings_count': 0,
                'exclude': False
            }
        )
        self.assertEqual(
            results[mapping.uri],
            {
                'reference': mapping.uri,
                'concepts': [],
                'mappings': [MappingListSerializer(mapping).data],
                'concepts_count': 0,
                'mappings_count': 1,
                'exclude': False
            }
        )

    def test_post_bad_expressions(self):
        expression = {
           "data": {
                "url": [
                    "http://worldhealthorganization.github.io/ddcc/ValueSet/DDCC-QR-Format-ValueSet"
                ]
            }
        }
        response = self.client.post(
            self.collection.uri + 'references/preview/',
            expression,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

        response = self.client.post(
            self.collection.uri + 'references/preview/',
            {
                "data": {
                    "concepts": [],
                    "mappings": [],
                    "exclude": True
                }
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 400)


class CollectionVersionRetrieveUpdateDestroyViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user)
        self.collection_v1 = UserCollectionFactory(version='v1', mnemonic='coll', user=self.user)

    def test_get_200(self):
        response = self.client.get(
            self.collection_v1.uri,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.collection_v1.id))
        self.assertEqual(response.data['id'], 'v1')
        self.assertEqual(response.data['short_code'], 'coll')
        self.assertEqual(response.data['type'], 'Collection Version')

        response = self.client.get(
            self.collection_v1.uri + '?includeSummary=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.collection_v1.id))
        self.assertEqual(response.data['id'], 'v1')
        self.assertEqual(response.data['short_code'], 'coll')
        self.assertEqual(response.data['type'], 'Collection Version')
        self.assertEqual(
            response.data['summary'],
            {'active_mappings': None, 'active_concepts': None, 'active_references': 0, 'expansions': 0}
        )

    def test_get_404(self):
        response = self.client.get(
            '/users/foobar/collections/coll/v2/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_get_200_include_tasks_and_states_show_its_expansion_build(self):
        expansion = ExpansionFactory(collection_version=self.collection_v1)
        if expansion.id == self.collection_v1.id:  # apart, so a lookup by the version's id can't find the build
            expansion = ExpansionFactory(collection_version=self.collection_v1)
        self.assertNotEqual(expansion.id, self.collection_v1.id)
        self.collection_v1.expansion_uri = expansion.uri
        self.collection_v1.save()
        build = Task.objects.create(
            id='task-build', name='core.common.tasks.seed_children_to_expansion', args=[expansion.id, True],
            state='STARTED', created_by=self.user)
        # newer builds of other expansions, one whose id is the version's
        Task.objects.create(
            id='task-other-build', name='core.common.tasks.seed_children_to_expansion',
            args=[self.collection_v1.id, True], state='SUCCESS', created_by=self.user)
        Task.objects.create(
            id='task-another-build', name='core.common.tasks.seed_children_to_expansion',
            args=[expansion.id + 1, expansion.id], state='FAILURE', created_by=self.user)

        response = self.client.get(
            self.collection_v1.uri + '?includeTasks=true&includeStates=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['tasks']['seeded_concepts']['id'], build.id)
        self.assertEqual(response.data['tasks']['seeded_mappings']['id'], build.id)
        self.assertEqual(response.data['states']['seeded_concepts'], 'STARTED')
        self.assertEqual(response.data['states']['seeded_mappings'], 'STARTED')

    def test_put_200(self):
        self.assertEqual(self.collection.versions.count(), 2)
        self.assertIsNone(self.collection_v1.external_id)

        external_id = 'EXT-123'
        response = self.client.put(
            self.collection_v1.uri,
            {'external_id': external_id},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.collection_v1.id))
        self.assertEqual(response.data['id'], 'v1')
        self.assertEqual(response.data['short_code'], 'coll')
        self.assertEqual(response.data['external_id'], external_id)
        self.collection_v1.refresh_from_db()
        self.assertEqual(self.collection_v1.external_id, external_id)
        self.assertEqual(self.collection.versions.count(), 2)

    def test_put_400(self):
        response = self.client.put(
            self.collection_v1.uri,
            {'version': None},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'version': [ErrorDetail(string='This field may not be null.', code='null')]})

    def put_v1(self, data):
        return self.client.put(
            self.collection_v1.uri, data, HTTP_AUTHORIZATION='Token ' + self.token, format='json')

    def set_v1_default_expansion(self, is_processing):
        expansion = ExpansionFactory(collection_version=self.collection_v1, is_processing=is_processing)
        self.collection_v1.expansion_uri = expansion.uri
        self.collection_v1.save()
        return expansion

    def assert_v1_released(self, response, released=True, waits_for=RELEASE_WAITS_FOR_EXPANSION):
        self.collection_v1.refresh_from_db()
        self.assertEqual(self.collection_v1.released, released)
        self.assertEqual(
            Event.objects.filter(referenced_object_url=self.collection_v1.url, event_type=Event.RELEASED).exists(),
            released)
        if released:
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data['released'])
        else:
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.data, {'detail': waits_for})

    def test_put_released_409_while_its_default_expansion_is_built(self):
        expansion = self.set_v1_default_expansion(is_processing=True)

        for released in [True, 'true']:
            with self.subTest(released=released):
                self.assert_v1_released(self.put_v1({'released': released}), released=False)

        # the rest of the version can still be edited meanwhile
        response = self.put_v1({'external_id': 'EXT-123'})
        self.assertEqual(response.status_code, 200)
        self.collection_v1.refresh_from_db()
        self.assertEqual(self.collection_v1.external_id, 'EXT-123')

        Expansion.objects.filter(id=expansion.id).update(is_processing=False)

        self.assert_v1_released(self.put_v1({'released': True}))

    def test_put_released_409_after_its_default_expansion_failed_to_build_until_it_is_rebuilt(self):
        # its members may be partial
        expansion = self.set_v1_default_expansion(is_processing=False)
        Expansion.objects.filter(id=expansion.id).update(build_failed_at=timezone.now())

        self.assert_v1_released(self.put_v1({'released': True}), released=False, waits_for=RELEASE_WAITS_FOR_REBUILD)

        # while it's rebuilt, which clears the failure only once it succeeds
        Expansion.objects.filter(id=expansion.id).update(is_processing=True)
        self.assert_v1_released(self.put_v1({'released': True}), released=False)

        Expansion.objects.filter(id=expansion.id).update(is_processing=False, build_failed_at=None)
        self.assert_v1_released(self.put_v1({'released': True}))

    def test_put_released_with_two_expansions_at_its_default_url(self):
        built = self.set_v1_default_expansion(is_processing=False)
        other = ExpansionFactory(collection_version=self.collection_v1, mnemonic=built.mnemonic, is_processing=True)

        # it waits while either is built
        self.assert_v1_released(self.put_v1({'released': True}), released=False)

        # the other's failure doesn't hold it: the first is the one read as its default, and rebuilt
        Expansion.objects.filter(id=other.id).update(is_processing=False, build_failed_at=timezone.now())
        self.assert_v1_released(self.put_v1({'released': True}))

    def test_put_released_with_expansion_url_409_when_the_new_default_failed_to_build(self):
        built = self.set_v1_default_expansion(is_processing=False)
        failed = ExpansionFactory(collection_version=self.collection_v1, build_failed_at=timezone.now())

        self.assert_v1_released(
            self.put_v1({'released': True, 'expansion_url': failed.uri}), released=False,
            waits_for=RELEASE_WAITS_FOR_REBUILD)
        self.assertEqual(self.collection_v1.expansion_uri, built.uri)

    def test_put_released_200_once_its_default_expansion_is_built(self):
        self.set_v1_default_expansion(is_processing=False)
        ExpansionFactory(collection_version=self.collection_v1, is_processing=True)  # not its default

        self.assert_v1_released(self.put_v1({'released': True}))

    def test_put_released_200_with_no_expansion(self):
        self.collection_v1.autoexpand = False
        self.collection_v1.save()

        for is_processing in [False, True]:  # with no expansion, what it processes is not one
            with self.subTest(is_processing=is_processing):
                Collection.objects.filter(id=self.collection_v1.id).update(released=False)
                with patch.object(Collection, 'is_processing', new_callable=PropertyMock, return_value=is_processing):
                    self.assert_v1_released(self.put_v1({'released': True}))

    def test_put_released_200_with_no_expansion_yet_and_nothing_processing(self):
        self.assertTrue(self.collection_v1.should_auto_expand)

        self.assert_v1_released(self.put_v1({'released': True}))

    def set_v1_running_task(self, name):
        task = Task.new(queue='default', user=self.user, name=name)
        Collection.objects.filter(id=self.collection_v1.id).update(_background_process_ids=[task.id])

    def test_put_released_409_while_its_seed_makes_its_expansion(self):
        self.assertTrue(self.collection_v1.should_auto_expand)
        self.set_v1_running_task('seed_children_to_new_version')

        with patch.object(Collection, 'is_processing', new_callable=PropertyMock, return_value=True):
            self.assert_v1_released(self.put_v1({'released': True}), released=False)

    def test_put_released_200_while_an_export_of_a_version_with_no_expansion_runs(self):
        self.assertTrue(self.collection_v1.should_auto_expand)
        self.set_v1_running_task('export_collection')

        with patch.object(Collection, 'is_processing', new_callable=PropertyMock, return_value=True):
            self.assert_v1_released(self.put_v1({'released': True}))

    def test_put_released_with_expansion_url_reads_the_new_default(self):
        built = self.set_v1_default_expansion(is_processing=False)
        building = ExpansionFactory(collection_version=self.collection_v1, is_processing=True)

        self.assert_v1_released(self.put_v1({'released': True, 'expansion_url': building.uri}), released=False)
        self.assertEqual(self.collection_v1.expansion_uri, built.uri)

        Expansion.objects.filter(id=built.id).update(is_processing=True)
        Expansion.objects.filter(id=building.id).update(is_processing=False)

        self.assert_v1_released(self.put_v1({'released': True, 'expansion_url': building.uri}))
        self.assertEqual(self.collection_v1.expansion_uri, building.uri)

    def test_put_expansion_url(self):
        own_expansion = ExpansionFactory(collection_version=self.collection_v1)
        other_expansion = ExpansionFactory(collection_version=self.collection)

        for expansion_url, status_code in [
                ('https://other.example/x/', 400), (other_expansion.uri, 400), (own_expansion.uri, 200)]:
            with self.subTest(expansion_url=expansion_url):
                response = self.client.put(
                    self.collection_v1.uri,
                    {'expansion_url': expansion_url},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

                self.assertEqual(response.status_code, status_code)

        self.collection_v1.refresh_from_db()
        self.assertEqual(self.collection_v1.expansion_uri, own_expansion.uri)

    def put_expansion_url(self, version, expansion):
        response = self.client.put(
            version.uri, {'expansion_url': expansion.uri}, HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 200)

    def test_put_expansion_url_recounts(self):
        first = ExpansionFactory(collection_version=self.collection_v1, mnemonic='first')
        first.concepts.set([ConceptFactory(), ConceptFactory()])
        first.mappings.set([MappingFactory()])
        second = ExpansionFactory(collection_version=self.collection_v1, mnemonic='second')
        second.concepts.set([ConceptFactory()])

        for expansion, counts in [(first, (2, 1)), (second, (1, 0))]:  # first one set, then another one
            with self.subTest(expansion=expansion.mnemonic):
                self.put_expansion_url(self.collection_v1, expansion)

                self.collection_v1.refresh_from_db()
                self.assertEqual((self.collection_v1.active_concepts, self.collection_v1.active_mappings), counts)

    def make_expansions_of_two_releases(self):
        """HEAD's default expansion, of a source's v1, and another, of v2, which adds a concept and a mapping"""
        source = UserSourceFactory(user=self.user)
        v1_members = [ConceptFactory(parent=source), MappingFactory(parent=source)]
        v1, v2 = [UserSourceFactory(mnemonic=source.mnemonic, user=self.user, version=version, released=released)
            for version, released in (('v1', True), ('v2', False))]
        v2_members = [ConceptFactory(parent=source), MappingFactory(parent=source)]
        for member in v1_members + v2_members:
            for version in [v1, v2] if member in v1_members else [v2]:
                member.get_latest_version().sources.add(version)
        old_default = Expansion.persist(
            index=False, collection_version=self.collection, mnemonic='autoexpand-HEAD', claim_default=True)
        self.collection.refresh_from_db()
        self.collection.add_expressions(
            {'expressions': [
                f'{source.uri}concepts/', f'{source.uri}mappings/', v1_members[0].uri]}, self.collection.created_by)
        new_default = Expansion.persist(
            index=False, collection_version=self.collection, mnemonic='newer', parameters={'system-version': v2.uri})
        self.assertEqual([len(ids) for ids in self.get_members(old_default).values()], [1, 1])
        self.assertEqual([len(ids) for ids in self.get_members(new_default).values()], [2, 2])
        return old_default, new_default

    @staticmethod
    def get_members(*holders):
        return {
            field: set().union(*(getattr(holder, field).values_list('id', flat=True) for holder in holders))
            for field in ('concepts', 'mappings')}

    def get_reference_results(self):
        return self.get_members(*self.collection.references.all())

    def put_head_expansion_url(self, expansion):
        response = self.client.put(
            self.collection.uri + 'HEAD/', {'expansion_url': expansion.uri},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 200)

    def test_put_expansion_url_gives_the_references_the_new_defaults_results(self):
        expansions = self.make_expansions_of_two_releases()

        def get_state(expansion):
            expansion.refresh_from_db()
            return [self.get_members(expansion), expansion.unresolved_repo_versions, *(
                list(getattr(expansion, relation).values_list('uri', flat=True))
                for relation in Expansion.REPO_VERSION_RELATIONS)]

        states = {expansion.id: get_state(expansion) for expansion in expansions}

        for expansion in reversed(expansions):  # the new one, then the old one again
            with self.subTest(expansion=expansion.mnemonic):
                self.put_head_expansion_url(expansion)

                self.assertEqual(self.get_reference_results(), self.get_members(expansion))
                self.assertEqual({other.id: get_state(other) for other in expansions}, states)
                self.assertTrue(expansion.health_is_current)
                self.assertNotIn('unattributed_members', [reason['code'] for reason in expansion.health['reasons']])

    def test_put_expansion_url_keeps_the_versions_recorded_for_versionless_system_versions(self):
        source = UserSourceFactory(user=self.user, canonical_url='https://example.org/fhir/source')

        def release(version):
            members = [ConceptFactory(parent=source), MappingFactory(parent=source)]
            source_version = UserSourceFactory(
                mnemonic=source.mnemonic, user=self.user, version=version, released=True,
                canonical_url=source.canonical_url)
            for member in members:
                member.get_latest_version().sources.add(source_version)
            return source_version

        v1 = release('v1')
        default = Expansion.persist(
            index=False, collection_version=self.collection, mnemonic='autoexpand-HEAD', claim_default=True)
        self.collection.refresh_from_db()
        self.collection.add_expressions(
            {'expressions': [f'{source.uri}concepts/', f'{source.uri}mappings/']}, self.collection.created_by)
        expansions = [
            Expansion.persist(
                index=False, collection_version=self.collection, mnemonic=mnemonic,
                parameters={'system-version': value})
            for mnemonic, value in (
                ('url', source.uri), ('canonical', source.canonical_url), ('no-slash', source.uri.rstrip('/')),
                ('query', f'{source.uri}?verbose=true'), ('child', f'{source.uri}concepts/'),
                ('named', v1.uri), ('named-query', f'{v1.uri}?verbose=true'), ('named-pipe', f'{source.uri}|v1'))]
        release('v2')  # without v1's members

        for expansion in [*expansions, default]:
            with self.subTest(expansion=expansion.mnemonic):
                members = self.get_members(expansion)
                self.assertEqual([len(ids) for ids in members.values()], [1, 1])

                self.put_head_expansion_url(expansion)

                self.assertEqual(self.get_reference_results(), members)
                self.assertEqual(self.get_members(expansion), members)
                expansion.refresh_from_db()
                self.assertNotIn('unattributed_members', [reason['code'] for reason in expansion.health['reasons']])

    def test_put_expansion_url_with_the_lock_toggle_off_keeps_the_references_results(self):
        old_default, new_default = self.make_expansions_of_two_releases()

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            self.put_head_expansion_url(new_default)

        self.assertEqual(self.get_reference_results(), self.get_members(old_default))

    def test_put_expansion_url_during_a_build_ends_with_the_defaults_results(self):
        old_default, new_default = self.make_expansions_of_two_releases()
        seed_children = Expansion.seed_children

        for building, default in [(new_default, new_default), (old_default, old_default), (old_default, new_default)]:
            with self.subTest(building=building.mnemonic, default=default.mnemonic):
                def seed(expansion, **kwargs):
                    _ = expansion.is_default  # as its build begins
                    self.put_head_expansion_url(default)  # pylint: disable=cell-var-from-loop
                    seed_children(expansion, **kwargs)

                Expansion.objects.filter(id=building.id).update(is_processing=True)
                with patch.object(Expansion, 'seed_children', autospec=True, side_effect=seed):
                    seed_children_to_expansion(building.id, False, True)

                self.assertEqual(self.get_reference_results(), self.get_members(default))

    def test_a_change_while_reference_results_are_evaluated_evaluates_them_again(self):
        _, new_default = self.make_expansions_of_two_releases()
        evaluate = Expansion.evaluate_reference_results
        changes = []

        def change_meanwhile(expansion):
            results = evaluate(expansion)
            if len(changes) < change_count:
                changes.append(expansion.id)
                Expansion.mark_health_not_current([expansion.id])
            return results

        for change_count, is_written in ((1, True), (10, False)):
            with self.subTest(change_count=change_count):
                changes.clear()
                self.collection.references.first().concepts.clear()
                before = self.get_reference_results()
                Collection.objects.filter(id=self.collection.id).update(expansion_uri=new_default.uri)
                with patch.object(
                        Expansion, 'evaluate_reference_results', autospec=True, side_effect=change_meanwhile) as mock:
                    Expansion.get_default_of(self.collection.id).refresh_reference_results()

                self.assertEqual(mock.call_count, 2 if is_written else Expansion.REFERENCE_RESULTS_ATTEMPTS)
                self.assertEqual(
                    self.get_reference_results(), self.get_members(new_default) if is_written else before)

    def test_put_expansion_url_queues_the_reference_results(self):
        expansion = ExpansionFactory(collection_version=self.collection)
        Collection.objects.filter(id=self.collection.id).update(expansion_uri=expansion.uri)

        for error in (None, OSError('down')):
            with override_settings(TEST_MODE=False), patch(
                    'core.collections.models.refresh_reference_results.apply_async', side_effect=error) as queue_mock, \
                    self.captureOnCommitCallbacks(execute=True):
                Expansion.queue_reference_results_refresh(self.collection.id)

            queue_mock.assert_called_once_with((self.collection.id,), queue='indexing')

    def test_put_same_expansion_url_does_not_recount(self):
        expansion = ExpansionFactory(collection_version=self.collection_v1)
        self.collection_v1.expansion_uri = expansion.uri
        self.collection_v1.save()

        with patch('core.collections.models.Collection.update_children_counts') as recount_mock:
            self.put_expansion_url(self.collection_v1, expansion)

        recount_mock.assert_not_called()

    @patch('core.common.models.delete_s3_objects')
    def test_delete(self, delete_s3_objects_mock):
        response = self.client.delete(
            self.collection_v1.uri,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.collection.versions.count(), 1)
        self.assertTrue(self.collection.versions.first().is_latest_version)
        owner = self.collection.parent.mnemonic
        self.assertEqual(delete_s3_objects_mock.apply_async.call_count, 2)
        for v1_prefix in (f'users/{owner}/collections/coll/v1.', f'users/{owner}/{owner}_coll_v1.'):
            delete_s3_objects_mock.apply_async.assert_any_call(
                (v1_prefix, get_export_key_pattern(v1_prefix)), queue='default', permanent=False)


class CollectionLatestVersionRetrieveUpdateViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user)
        self.collection_v1 = UserCollectionFactory(version='v1', mnemonic='coll', user=self.user)

    def test_get_404(self):
        response = self.client.get(
            '/users/foobar/collections/coll/latest/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_get_200(self):
        self.collection_v1.released = True
        self.collection_v1.save()

        response = self.client.get(
            self.collection.uri + 'latest/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.collection_v1.id))
        self.assertEqual(response.data['id'], 'v1')
        self.assertEqual(response.data['short_code'], 'coll')

    def test_put_200(self):
        self.collection_v1.released = True
        self.collection_v1.save()
        self.assertEqual(self.collection.versions.count(), 2)
        self.assertIsNone(self.collection_v1.external_id)

        external_id = 'EXT-123'
        response = self.client.put(
            self.collection.uri + 'latest/',
            {'external_id': external_id},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.collection_v1.id))
        self.assertEqual(response.data['id'], 'v1')
        self.assertEqual(response.data['short_code'], 'coll')
        self.assertEqual(response.data['external_id'], external_id)
        self.collection_v1.refresh_from_db()
        self.assertEqual(self.collection_v1.external_id, external_id)
        self.assertEqual(self.collection.versions.count(), 2)

    def test_put_400(self):
        self.collection_v1.released = True
        self.collection_v1.save()

        response = self.client.put(
            self.collection.uri + 'latest/',
            {'version': None},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'version': [ErrorDetail(string='This field may not be null.', code='null')]})


class CollectionExtrasViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.extras = {'foo': 'bar', 'tao': 'ching'}
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user, extras=self.extras)

    def test_get_200(self):
        response = self.client.get(
            self.collection.uri + 'extras/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.extras)

    def test_get_404(self):
        response = self.client.get(
            '/users/foobar/collections/foobar/extras/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 404)


class CollectionVersionExtrasViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.extras = {'foo': 'bar', 'tao': 'ching'}
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user, extras=self.extras)
        self.collection_v1 = UserCollectionFactory(mnemonic='coll', user=self.user, extras=self.extras, version='v1')

    def test_get_200(self):
        response = self.client.get(
            self.collection_v1.uri + 'extras/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.extras)

    def test_get_404(self):
        response = self.client.get(
            '/users/foobar/collections/foobar/v1/extras/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 404)


class CollectionExtraRetrieveUpdateDestroyViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.extras = {'foo': 'bar', 'tao': 'ching'}
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user, extras=self.extras)

    def test_get_200(self):
        response = self.client.get(
            self.collection.uri + 'extras/foo/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'bar'})

    def test_get_404(self):
        response = self.client.get(
            self.collection.uri + 'extras/bar/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 404)

    def test_put_200(self):
        response = self.client.put(
            self.collection.uri + 'extras/foo/',
            {'foo': 'barbar'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'barbar'})
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.extras['foo'], 'barbar')

    def test_put_400(self):
        response = self.client.put(
            self.collection.uri + 'extras/foo/',
            {'tao': 'te-ching'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, ['Must specify foo param in body.'])
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.extras, self.extras)

    def test_delete_204(self):
        response = self.client.delete(
            self.collection.uri + 'extras/foo/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 204)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.extras, {'tao': 'ching'})

    def test_delete_404(self):
        response = self.client.delete(
            self.collection.uri + 'extras/bar/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 404)


COLLECTION_EXPORT_KEY_PATTERN = r'users/username/collections/coll/v1\.(\d{4})-?(\d{2})-?(\d{2})_?(\d{6})\.zip'


class CollectionVersionExportViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.admin = UserProfile.objects.get(username='ocladmin')
        self.admin_token = self.admin.get_token()
        self.user = UserProfileFactory(username='username')
        self.token = self.user.get_token()
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user)
        self.collection_v1 = UserCollectionFactory(version='v1', mnemonic='coll', user=self.user)
        self.v1_updated_at = self.collection_v1.updated_at.strftime('%Y-%m-%d_%H%M%S')
        self.HEAD_updated_at = self.collection.updated_at.strftime('%Y-%m-%d_%H%M%S')

    def test_get_404(self):
        response = self.client.get(
            '/users/foo/collections/coll/v2/export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    @patch('core.services.storages.cloud.aws.S3.exists')
    def test_get_204_head(self, s3_exists_mock):
        s3_exists_mock.return_value = False

        response = self.client.get(
            self.collection.uri + 'HEAD/export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        s3_exists_mock.assert_any_call(f"users/username/collections/coll/HEAD.{self.HEAD_updated_at}.zip")

    @patch('core.services.storages.cloud.aws.S3.has_path')
    def test_get_204_for_version(self, s3_has_path_mock):
        s3_has_path_mock.return_value = False

        response = self.client.get(
            self.collection_v1.uri + 'export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        s3_has_path_mock.assert_any_call(
            "users/username/collections/coll/v1.", key_pattern=COLLECTION_EXPORT_KEY_PATTERN)

    @patch('core.services.storages.cloud.aws.S3.last_modified', Mock(return_value=EXPORTED_AT))
    @patch('core.services.storages.cloud.aws.S3.url_for')
    @patch('core.services.storages.cloud.aws.S3.get_last_key_from_path')
    @patch('core.services.storages.cloud.aws.S3.has_path')
    def test_get_302_version(self, s3_has_path_mock, s3_get_last_key_from_path_mock, s3_url_for_mock):
        s3_has_path_mock.return_value = True
        s3_url_for_mock.return_value = 'https://signed.example/coll-v1.zip'
        s3_get_last_key_from_path_mock.return_value = f'users/username/collections/coll/v1.{self.v1_updated_at}.zip'

        response = self.client.get(
            self.collection_v1.uri + 'export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], 'https://signed.example/coll-v1.zip')
        s3_has_path_mock.assert_any_call(
            "users/username/collections/coll/v1.", key_pattern=COLLECTION_EXPORT_KEY_PATTERN)
        s3_get_last_key_from_path_mock.assert_called_once_with(
            "users/username/collections/coll/v1.", key_pattern=COLLECTION_EXPORT_KEY_PATTERN)
        s3_url_for_mock.assert_called_once_with(
            f'users/username/collections/coll/v1.{self.v1_updated_at}.zip',
            filename='users_username_collections_coll_v1_2026-12-07_150405.zip'
        )

    @patch('core.services.storages.cloud.aws.S3.last_modified', Mock(return_value=EXPORTED_AT))
    @patch('core.services.storages.cloud.aws.S3.url_for')
    @patch('core.services.storages.cloud.aws.S3.exists')
    def test_get_302_head(self, s3_exists_mock, s3_url_for_mock):
        s3_exists_mock.return_value = True
        s3_url_for_mock.return_value = 'https://signed.example/coll-head.zip'

        response = self.client.get(
            self.collection.uri + 'HEAD/export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], 'https://signed.example/coll-head.zip')
        s3_exists_mock.assert_any_call(f"users/username/collections/coll/HEAD.{self.HEAD_updated_at}.zip")
        s3_url_for_mock.assert_called_once_with(
            f"users/username/collections/coll/HEAD.{self.HEAD_updated_at}.zip",
            filename="users_username_collections_coll_HEAD_2026-12-07_150405.zip"
        )

    @patch('core.services.storages.cloud.aws.S3.url_for')
    @patch('core.services.storages.cloud.aws.S3.exists')
    def test_get_302_head_when_export_time_cant_be_read(self, s3_exists_mock, s3_url_for_mock):
        s3_exists_mock.return_value = True
        s3_url_for_mock.return_value = 'https://signed.example/head.zip'
        s3_object = Mock()
        type(s3_object).last_modified = PropertyMock(side_effect=EndpointConnectionError(endpoint_url='https://s3'))

        with patch('core.services.storages.cloud.aws.S3._S3__resource',
                   Mock(return_value=Mock(Object=Mock(return_value=s3_object)))):
            response = self.client.get(
                self.collection.uri + 'HEAD/export/',
                HTTP_AUTHORIZATION='Token ' + self.token,
                format='json'
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], 'https://signed.example/head.zip')
        s3_url_for_mock.assert_called_once_with(
            f"users/username/collections/coll/HEAD.{self.HEAD_updated_at}.zip",
            filename="users_username_collections_coll_HEAD.zip"
        )

    @patch('core.services.storages.cloud.aws.S3.last_modified', Mock(return_value=EXPORTED_AT))
    @patch('core.services.storages.cloud.aws.S3.url_for')
    @patch('core.services.storages.cloud.aws.S3.exists')
    def test_get_500_head_when_signed_url_generation_fails(self, s3_exists_mock, s3_url_for_mock):
        s3_exists_mock.return_value = True
        s3_url_for_mock.return_value = None

        response = self.client.get(
            self.collection.uri + 'HEAD/export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.data, {'detail': 'Export exists but could not generate a download URL.'})
        s3_exists_mock.assert_any_call(f"users/username/collections/coll/HEAD.{self.HEAD_updated_at}.zip")
        s3_url_for_mock.assert_called_once_with(
            f"users/username/collections/coll/HEAD.{self.HEAD_updated_at}.zip",
            filename="users_username_collections_coll_HEAD_2026-12-07_150405.zip"
        )

    def test_get_405(self):
        random_user = UserProfileFactory()
        response = self.client.get(
            f'/users/{self.collection.parent.mnemonic}/collections/{self.collection.mnemonic}/{"HEAD"}/export/',
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 405)

    def test_post_405(self):
        random_user = UserProfileFactory()
        response = self.client.post(
            f'/users/{self.collection.parent.mnemonic}/collections/{self.collection.mnemonic}/{"HEAD"}/export/',
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 405)

    @patch('core.services.storages.cloud.aws.S3.exists')
    def test_post_303_head(self, s3_exists_mock):
        s3_exists_mock.return_value = True
        response = self.client.post(
            self.collection.uri + 'HEAD/export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response['URL'], self.collection.uri + 'export/')
        s3_exists_mock.assert_any_call(f"users/username/collections/coll/HEAD.{self.HEAD_updated_at}.zip")

    @patch('core.services.storages.cloud.aws.S3.has_path')
    def test_post_303_version(self, s3_has_path_mock):
        s3_has_path_mock.return_value = True
        response = self.client.post(
            self.collection_v1.uri + 'export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response['URL'], self.collection_v1.uri + 'export/')
        s3_has_path_mock.assert_any_call(
            "users/username/collections/coll/v1.", key_pattern=COLLECTION_EXPORT_KEY_PATTERN)

    @patch('core.common.tasks.export_collection')
    @patch('core.services.storages.cloud.aws.S3.exists')
    def test_post_202_head(self, s3_exists_mock, export_collection_mock):
        s3_exists_mock.return_value = False
        export_collection_mock.__name__ = 'export_collection'
        response = self.client.post(
            self.collection.uri + 'HEAD/export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        s3_exists_mock.assert_any_call(f"users/username/collections/coll/HEAD.{self.HEAD_updated_at}.zip")
        export_collection_mock.apply_async.assert_called_once_with(
            (self.collection.id,), queue='default', task_id=ANY, persist_args=True)

    @patch('core.common.tasks.export_collection')
    @patch('core.services.storages.cloud.aws.S3.has_path')
    def test_post_202_version(self, s3_has_path_mock, export_collection_mock):
        s3_has_path_mock.return_value = False
        export_collection_mock.__name__ = 'export_collection'
        response = self.client.post(
            self.collection_v1.uri + 'export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        s3_has_path_mock.assert_any_call(
            "users/username/collections/coll/v1.", key_pattern=COLLECTION_EXPORT_KEY_PATTERN)
        export_collection_mock.apply_async.assert_called_once_with(
            (self.collection_v1.id,), queue='default', task_id=ANY, persist_args=True)
        self.assertEqual(
            Task.objects.filter(created_by=self.user, state='PENDING', name='export_collection').count(), 1)

    @patch('core.common.tasks.export_collection')
    @patch('core.services.storages.cloud.aws.S3.exists')
    def test_post_409_head(self, s3_exists_mock, export_collection_mock):
        s3_exists_mock.return_value = False
        export_collection_mock.__name__ = 'export_collection'
        export_collection_mock.apply_async.side_effect = AlreadyQueued('already-queued')
        response = self.client.post(
            self.collection.uri + 'HEAD/export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 409)
        s3_exists_mock.assert_any_call(f"users/username/collections/coll/HEAD.{self.HEAD_updated_at}.zip")
        export_collection_mock.apply_async.assert_called_once_with(
            (self.collection.id,), queue='default', task_id=ANY, persist_args=True)
        self.assertEqual(
            Task.objects.filter(created_by=self.admin, state='PENDING', name='export_collection').count(), 0)

    @patch('core.common.tasks.export_collection')
    @patch('core.services.storages.cloud.aws.S3.has_path')
    def test_post_409_version(self, s3_has_path_mock, export_collection_mock):
        s3_has_path_mock.return_value = False
        export_collection_mock.apply_async.side_effect = AlreadyQueued('already-queued')
        export_collection_mock.__name__ = 'export_collection'
        response = self.client.post(
            self.collection_v1.uri + 'export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 409)
        s3_has_path_mock.assert_any_call(
            "users/username/collections/coll/v1.", key_pattern=COLLECTION_EXPORT_KEY_PATTERN)
        export_collection_mock.apply_async.assert_called_once_with(
            (self.collection_v1.id,), queue='default', task_id=ANY, persist_args=True)
        self.assertEqual(
            Task.objects.filter(created_by=self.user, state='PENDING', name='export_collection').count(), 0)

    def test_delete_405_head(self):
        random_user = UserProfileFactory()
        response = self.client.delete(
            self.collection.uri + 'HEAD/export/',
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 405)

    @patch('core.collections.models.Collection.version_export_path', new_callable=PropertyMock)
    @patch('core.collections.models.Collection.has_export')
    @patch('core.services.storages.cloud.aws.S3.delete_objects')
    def test_delete_204_head(self, s3_delete_objects_mock, has_export_mock, export_path_mock):
        has_export_mock.return_value = True
        export_path_mock.return_value = 'head/export/path'
        response = self.client.delete(
            self.collection.uri + 'HEAD/export/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        s3_delete_objects_mock.assert_called()


def signed_url_for(_, key, filename=None):  # pylint: disable=unused-argument
    return f'https://signed.example/{key}'


@mock_aws
class CollectionVersionExportSiblingVersionsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        boto3.resource('s3', region_name='us-east-1').create_bucket(Bucket='oclapi2-dev')
        self.owner = UserProfileFactory(username='owner')
        self.owner_token = self.owner.get_token()
        self.head = UserCollectionFactory(user=self.owner, mnemonic='coll')
        self.v1_8 = UserCollectionFactory(user=self.owner, mnemonic='coll', version='1.8')
        self.v1_8_24 = UserCollectionFactory(user=self.owner, mnemonic='coll', version='1.8.24')
        self.v1_8_24_1 = UserCollectionFactory(user=self.owner, mnemonic='coll', version='1.8.24.1')

    def upload(self, version, timestamp):
        key = version.get_version_export_path(suffix=f'{timestamp}.zip')
        S3().upload(key, io.BytesIO(b'content'))
        return key

    def get_export(self, version):
        return self.client.get(version.uri + 'export/', HTTP_AUTHORIZATION='Token ' + self.owner_token, format='json')

    @patch('core.services.storages.cloud.aws.S3.url_for', signed_url_for)
    def test_get_serves_own_export_not_sibling(self):
        own_key = self.upload(self.v1_8_24, '2026-10-01_090000')
        self.upload(self.v1_8_24_1, '2026-10-02_090000')

        response = self.get_export(self.v1_8_24)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], f'https://signed.example/{own_key}')

    @patch('core.services.storages.cloud.aws.S3.url_for', signed_url_for)
    def test_get_204_when_only_siblings_have_exports(self):
        self.upload(self.v1_8_24, '2026-10-01_090000')
        self.upload(self.v1_8_24_1, '2026-10-02_090000')

        self.assertEqual(self.get_export(self.v1_8).status_code, 204)

    @patch('core.common.models.delete_s3_objects')
    def test_delete_version_leaves_sibling_exports(self, delete_s3_objects_mock):
        delete_s3_objects_mock.apply_async.side_effect = lambda args, **kwargs: delete_s3_objects(*args)
        self.upload(self.v1_8, '2026-10-01_090000')
        key_1_8_24 = self.upload(self.v1_8_24, '2026-10-01_090000')
        key_1_8_24_1 = self.upload(self.v1_8_24_1, '2026-10-02_090000')

        response = self.client.delete(
            self.v1_8.uri, HTTP_AUTHORIZATION='Token ' + self.owner_token, format='json')

        self.assertEqual(response.status_code, 204)
        remaining = sorted(
            obj.key for obj in boto3.resource('s3', region_name='us-east-1').Bucket('oclapi2-dev').objects.all())
        self.assertEqual(remaining, sorted([key_1_8_24, key_1_8_24_1]))


class CollectionVersionExternalExportViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.admin = UserProfile.objects.get(username='ocladmin')
        self.admin_token = self.admin.get_token()
        self.user = UserProfileFactory(username='username')
        self.token = self.user.get_token()
        self.collection_v1 = UserCollectionFactory(version='v1', mnemonic='coll', user=self.user)

    def test_get_404_unknown_key(self):
        response = self.client.get(
            self.collection_v1.uri + 'export/openmrs23-sql/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    @patch('core.services.storages.cloud.aws.S3.remove')
    @patch('core.services.storages.cloud.aws.S3.upload')
    def test_post_201_create_then_get_302_and_delete_204(self, s3_upload_mock, s3_remove_mock):
        uploaded_file = SimpleUploadedFile('openmrs23.sql.zip', b'content', content_type='application/zip')

        response = self.client.post(
            self.collection_v1.uri + 'export/openmrs23-sql/',
            {'file': uploaded_file},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['key'], 'openmrs23-sql')
        self.assertEqual(response.data['url'], self.collection_v1.uri + 'export/openmrs23-sql/')
        s3_upload_mock.assert_called_once()

        from core.repos.models import RepoExternalExport
        instance = RepoExternalExport.objects.get(key='openmrs23-sql')

        with patch('core.services.storages.cloud.aws.S3.url_for') as s3_url_for_mock:
            s3_url_for_mock.return_value = 'https://signed.example/openmrs23.sql.zip'
            response = self.client.get(
                self.collection_v1.uri + 'export/openmrs23-sql/',
                HTTP_AUTHORIZATION='Token ' + self.token,
                format='json'
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], 'https://signed.example/openmrs23.sql.zip')

        response = self.client.delete(
            self.collection_v1.uri + 'export/openmrs23-sql/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        s3_remove_mock.assert_called_once_with(instance.file_path)
        self.assertFalse(RepoExternalExport.objects.filter(key='openmrs23-sql').exists())

    def test_post_400_no_file(self):
        response = self.client.post(
            self.collection_v1.uri + 'export/openmrs23-sql/',
            {},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 400)

    def test_post_403_non_admin(self):
        random_user = UserProfileFactory()
        uploaded_file = SimpleUploadedFile('openmrs23.sql.zip', b'content', content_type='application/zip')

        response = self.client.post(
            self.collection_v1.uri + 'export/openmrs23-sql/',
            {'file': uploaded_file},
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
        )

        self.assertEqual(response.status_code, 403)

    @patch('core.services.storages.cloud.aws.S3.upload')
    def test_export_serializer_includes_external_exports(self, s3_upload_mock):  # pylint: disable=unused-argument
        uploaded_file = SimpleUploadedFile('openmrs23.sql.zip', b'content', content_type='application/zip')
        self.client.post(
            self.collection_v1.uri + 'export/openmrs23-sql/',
            {'file': uploaded_file},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.collection_v1.refresh_from_db()
        external_exports = CollectionVersionExportSerializer(self.collection_v1).data['external_exports']

        self.assertEqual(len(external_exports), 1)
        self.assertEqual(external_exports[0]['key'], 'openmrs23-sql')
        self.assertEqual(external_exports[0]['url'], self.collection_v1.uri + 'export/openmrs23-sql/')

    def test_delete_404_unknown_key(self):
        response = self.client.delete(
            self.collection_v1.uri + 'export/openmrs23-sql/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    @patch('core.services.storages.cloud.aws.S3.remove')
    @patch('core.services.storages.cloud.aws.S3.upload')
    def test_delete_403_non_admin(self, s3_upload_mock, s3_remove_mock):  # pylint: disable=unused-argument
        uploaded_file = SimpleUploadedFile('openmrs23.sql.zip', b'content', content_type='application/zip')
        self.client.post(
            self.collection_v1.uri + 'export/openmrs23-sql/',
            {'file': uploaded_file},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        random_user = UserProfileFactory()
        response = self.client.delete(
            self.collection_v1.uri + 'export/openmrs23-sql/',
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 403)
        s3_remove_mock.assert_not_called()


class CollectionVersionListViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.collection = UserCollectionFactory(mnemonic='coll', user=self.user)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.concept = ConceptFactory()
        self.reference = CollectionReference(
            expression=self.concept.uri, collection=self.collection, system=self.concept.parent.uri, version='HEAD')
        self.reference.full_clean()
        self.reference.save()
        self.expansion.concepts.set(self.reference.concepts.all())
        self.assertEqual(self.collection.references.count(), 1)
        self.assertEqual(self.expansion.concepts.count(), 1)

    def test_get_200(self):
        response = self.client.get(
            self.collection.uri + 'versions/?verbose=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['version'], 'HEAD')

        UserCollectionFactory(
            mnemonic=self.collection.mnemonic, user=self.user, version='v1', released=True
        )

        response = self.client.get(
            self.collection.uri + 'versions/?released=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['version'], 'v1')

    def test_post_201_released_as_string(self):
        response = self.client.post(
            self.collection.uri + 'versions/',
            {
                'id': 'v1',
                'description': 'version1',
                'released': 'true',
                'autoexpand': False,  # made released, a version that expands waits for its expansion
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.collection.versions.count(), 2)
        self.assertIs(self.collection.versions.get(version='v1').released, True)

    def test_post_400_released_invalid_string(self):
        response = self.client.post(
            self.collection.uri + 'versions/',
            {
                'id': 'v1',
                'description': 'version1',
                'released': 'yeah'
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data, {'released': [ErrorDetail(string='Must be a valid boolean.', code='invalid')]})
        self.assertEqual(self.collection.versions.count(), 1)

    def test_post_201(self):
        response = self.client.post(
            self.collection.uri + 'versions/',
            {
                'id': 'v1',
                'description': 'version1'
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['version'], 'v1')
        self.assertEqual(self.collection.versions.count(), 2)

        last_created_version = self.collection.versions.order_by('created_at').last()
        self.assertEqual(last_created_version, self.collection.get_latest_version())
        self.assertEqual(last_created_version.version, 'v1')
        self.assertEqual(last_created_version.description, 'version1')
        self.assertIsNotNone(last_created_version.expansion_uri)
        self.assertEqual(last_created_version.expansions.count(), 1)
        self.assertEqual(last_created_version.references.count(), 1)

        expansion = last_created_version.expansions.first()
        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.mappings.count(), 0)

    def post_version(self, version, **payload):
        return self.client.post(
            self.collection.uri + 'versions/', {'id': version, 'description': 'version', **payload},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')

    def test_post_409_released_with_an_expansion_to_build(self):
        for released in [True, 'true']:
            for payload in [
                    {}, {'autoexpand': True}, {'expansion': {'mnemonic': 'e1', 'parameters': {}}},
                    {'expansion': {'mnemonic': 'e1', 'parameters_from': 'HEAD'}}, {'expansion': 'lock'},
                    {'expansion': 'latest'}]:
                with self.subTest(released=released, payload=payload):
                    response = self.post_version('v1', released=released, **payload)

                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(response.data, {'detail': RELEASE_WAITS_FOR_EXPANSION})
                    self.assertEqual(self.collection.versions.count(), 1)

    def test_post_201_released_with_no_expansion_to_build(self):
        for version, payload in [
                ('v1', {'expansion': None, 'autoexpand': False}), ('v2', {'autoexpand': False}),
                ('v3', {'autoexpand': 'False'}), ('v4', {'expansion': 'none'})]:
            with self.subTest(payload=payload):
                response = self.post_version(version, released=True, **payload)

                self.assertEqual(response.status_code, 201)
                created = self.collection.versions.get(version=version)
                self.assertIs(created.released, True)
                self.assertIs(created.autoexpand, False)
                self.assertFalse(created.expansions.exists())

    def test_post_201_with_an_expansion_is_as_the_version_then_the_expansion(self):
        """Two calls give what one gives: the first expansion made on a version with no default becomes it, and
        parameters_from HEAD, with a system-version sent beside it, resolves the same in the request either way"""
        Expansion.objects.filter(id=self.expansion.id).update(parameters={'activeOnly': True})
        expansion = {'mnemonic': 'e1', 'parameters_from': 'HEAD',
                     'parameters': {'system-version': 'http://example.org/cs|1.0'}}

        response = self.post_version('v1', expansion=expansion)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.post_version('v2', autoexpand=False).status_code, 201)
        two_step = self.collection.versions.get(version='v2')
        self.assertFalse(two_step.expansions.exists())
        response = self.client.post(
            two_step.uri + 'expansions/', expansion, HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 201)

        one_step = self.collection.versions.get(version='v1')
        two_step.refresh_from_db()
        for version in (one_step, two_step):
            with self.subTest(version=version.version):
                self.assertEqual(version.expansion_uri, version.uri + 'expansions/e1/')
                self.assertEqual(list(version.expansions.values_list('mnemonic', flat=True)), ['e1'])
                self.assertFalse(version.expansion.is_automatic)
                self.assertEqual(
                    version.expansion.parameters, {'activeOnly': True, 'system-version': 'http://example.org/cs|1.0'})
        self.assertEqual(one_step.expansion.built_with, two_step.expansion.built_with)
        self.assertEqual(
            list(one_step.expansion.concepts.values_list('id', flat=True)),
            list(two_step.expansion.concepts.values_list('id', flat=True)))
        self.assertEqual(one_step.expansion.concepts.count(), 1)

    def test_post_the_version_then_its_expansion_gives_the_changelog_one_call_gives(self):
        """The seed compares a version made with no expansion at once; its first default, made later, compares it
        again from what that holds"""
        def compare_now(job, args, **_):
            if job is collection_version_compare:
                Collection.save_changelog_and_comparison(*args[:2])

        self.assertEqual(self.post_version('v1', expansion={'mnemonic': 'e1', 'parameters': {}}).status_code, 201)
        v1 = self.collection.versions.get(version='v1')
        self.assertEqual(v1.expansion.concepts.count(), 1)
        with patch.object(Task, 'queue_on_commit', side_effect=compare_now):
            self.assertEqual(self.post_version('v2', autoexpand=False).status_code, 201)
            v2 = self.collection.versions.get(version='v2')
            self.assertTrue(v2.compares_now)  # as its seed (exporting, outside TEST_MODE) compares it
            stale = Collection.save_changelog_and_comparison(v1.uri, v2.uri)
            self.assertEqual(stale.comparison['concepts']['removed']['total'], 1)  # it has no default yet

            response = self.client.post(
                v2.uri + 'expansions/', {'mnemonic': 'e1', 'parameters': {}},
                HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 201)
        v2.refresh_from_db()
        self.assertEqual(v2.expansion.concepts.count(), 1)
        changelog = VersionChangelog.objects.get(version1_url=v1.uri, version2_url=v2.uri)
        self.assertNotEqual(changelog.id, stale.id)
        self.assertEqual(changelog.comparison['meta']['version2']['concepts'], 1)
        self.assertEqual(
            (changelog.comparison['concepts']['removed'], changelog.comparison['concepts']['same_total']), (0, 1))

    def test_put_a_version_s_default_compares_its_changelog_again(self):
        self.assertEqual(self.post_version('v1', expansion={'mnemonic': 'e1', 'parameters': {}}).status_code, 201)
        self.assertEqual(self.post_version('v2', expansion={'mnemonic': 'e1', 'parameters': {}}).status_code, 201)
        v1, v2 = self.collection.versions.get(version='v1'), self.collection.versions.get(version='v2')
        Collection.save_changelog_and_comparison(v1.uri, v2.uri)
        ExpansionFactory(collection_version=v2, mnemonic='e2')  # holds nothing
        with patch.object(Task, 'queue_on_commit') as queue_on_commit:
            response = self.client.put(
                v2.uri, {'expansion_url': v2.uri + 'expansions/e2/'}, HTTP_AUTHORIZATION='Token ' + self.token,
                format='json')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(VersionChangelog.objects.filter(version2_url=v2.uri).exists())
        self.assertFalse(VersionChecksumMap.objects.filter(version_url=v2.uri).exists())
        self.assertEqual(
            [call.args[1][:2] for call in queue_on_commit.call_args_list if call.args[0] is collection_version_compare],
            [(v1.uri, v2.uri)])

    def test_post_400_with_an_expansion_whose_version_parameter_is_not_readable_entries(self):
        for key, value in (
                ('default-valueset-version', ['http://a.org/vs|1.0']),
                ('wildcard-system-version', 'http://a.org/cs|1|2'),
                ('force-system-version', 'http://a.org/cs|1.0,http://a.org/cs|2.0')):
            with self.subTest(key=key):
                response = self.post_version('v1', expansion={'mnemonic': 'e1', 'parameters': {key: value}})

                self.assertEqual(response.status_code, 400)
                self.assertEqual(list(response.data['expansion']['parameters']), [key])
                self.assertFalse(self.collection.versions.filter(version='v1').exists())

    def test_post_201_without_an_expansion_builds_the_automatic_one(self):
        response = self.post_version('v1')

        self.assertEqual(response.status_code, 201)
        version = self.collection.versions.get(version='v1')
        self.assertTrue(version.autoexpand)
        self.assertEqual(version.references.count(), 1)
        self.assertEqual(version.expansions.count(), 1)
        self.assertEqual(version.expansion.mnemonic, 'autoexpand-v1')
        self.assertTrue(version.expansion.is_automatic)
        self.assertEqual(version.expansion.concepts.count(), 1)

    def test_post_201_with_an_expansion_from_heads_parameters(self):
        self.expansion.parameters = {'activeOnly': True, 'includeDesignations': False}
        self.expansion.save()

        response = self.post_version(
            'v1', expansion={'mnemonic': 'e1', 'parameters_from': 'HEAD', 'parameters': {'activeOnly': False}})

        self.assertEqual(response.status_code, 201)
        version = self.collection.versions.get(version='v1')
        self.assertEqual(version.expansion.mnemonic, 'e1')
        self.assertEqual(version.expansion.parameters['activeOnly'], False)
        self.assertEqual(version.expansion.parameters['includeDesignations'], False)

    def test_post_400_expansion_from_head_without_a_default(self):
        Collection.objects.filter(id=self.collection.id).update(expansion_uri=None)

        response = self.post_version('v1', expansion={'mnemonic': 'e1', 'parameters_from': 'HEAD'})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data, {'expansion': {'parameters_from': [EXPANSION_PARAMETERS_FROM_HEAD_WITHOUT_DEFAULT]}})
        self.assertEqual(self.collection.versions.count(), 1)

    def test_post_400_expansion_invalid(self):
        for expansion in ['rebuild', ['e1'], {'mnemonic': 'e1'}]:
            with self.subTest(expansion=expansion):
                response = self.post_version('v1', expansion=expansion)

                self.assertEqual(response.status_code, 400)
                self.assertIn('expansion', response.data)
                self.assertEqual(self.collection.versions.count(), 1)

        response = self.post_version('v1', expansion='rebuild')
        self.assertEqual(response.data, {'expansion': [VERSION_EXPANSION_NOT_AN_OBJECT]})

    def test_post_400_expansion_extras_that_are_not_an_object(self):
        for extras in [['x'], 'x', 1]:
            with self.subTest(extras=extras):
                response = self.post_version(
                    'v1', expansion={'mnemonic': 'e1', 'parameters_from': 'HEAD', 'extras': extras})

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {'expansion': {'extras': ['Must be an object.']}})
                self.assertEqual(self.collection.versions.count(), 1)

    def test_post_201_deprecated_expansion_choices(self):
        self.expansion.parameters = {'activeOnly': True}
        self.expansion.save()

        for version, choice in (('v1', 'none'), ('v2', 'latest'), ('v3', 'lock')):
            with self.subTest(choice=choice):
                response = self.post_version(version, expansion=choice)

                self.assertEqual(response.status_code, 201)
                created = self.collection.versions.get(version=version)
                self.assertEqual(created.references.count(), 1)
                if choice == 'none':
                    self.assertFalse(created.autoexpand)
                    self.assertFalse(created.expansions.exists())
                    continue
                self.assertTrue(created.autoexpand)
                self.assertEqual(list(created.expansions.values_list('mnemonic', flat=True)), [f'autoexpand-{version}'])
                self.assertTrue(created.expansion.is_automatic)
                self.assertEqual(created.expansion.concepts.count(), 1)
                # lock: HEAD's parameters, as parameters_from HEAD gives them; latest: the default ones
                self.assertIs(bool(created.expansion.parameters.get('activeOnly')), choice == 'lock')

    def test_post_201_deprecated_lock_without_a_head_default_builds_the_automatic_one(self):
        Collection.objects.filter(id=self.collection.id).update(expansion_uri=None)

        response = self.post_version('v1', expansion='lock')

        self.assertEqual(response.status_code, 201)
        version = self.collection.versions.get(version='v1')
        self.assertTrue(version.expansion.is_automatic)
        self.assertEqual(version.expansion.mnemonic, 'autoexpand-v1')

    def test_post_400_expansion_named_as_the_versions_automatic_one(self):
        response = self.post_version('v1', expansion={'mnemonic': 'autoexpand-v1', 'parameters': {}})

        self.assertEqual(response.status_code, 400)
        self.assertIn('mnemonic', response.data['expansion'])
        self.assertEqual(self.collection.versions.count(), 1)

    def test_post_201_uses_head_name_when_older_version_exists(self):
        # Regression for the same class of bug fixed on SourceVersionListView.create(): resolving
        # "head_object" via get_queryset().first() (ordered by -created_at, no version filter) would
        # return the most recently created *version* row rather than HEAD whenever an older version
        # already exists (HEAD is always created first, so it always has the oldest created_at).
        # CollectionVersionListView already resolves via get_queryset().first().head, which should
        # correctly fall back to the true HEAD object regardless of row ordering.
        UserCollectionFactory(
            mnemonic=self.collection.mnemonic, user=self.user, version='v0', name='stale-version-name'
        )
        self.collection.name = 'updated-head-name'
        self.collection.save()

        response = self.client.post(
            self.collection.uri + 'versions/',
            {
                'id': 'v1',
                'description': 'version1'
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['name'], 'updated-head-name')

        new_version = self.collection.versions.get(version='v1')
        self.assertEqual(new_version.name, 'updated-head-name')

    def test_post_201_autoexpand_false(self):
        response = self.client.post(
            self.collection.uri + 'versions/',
            {
                'id': 'v1',
                'description': 'version1',
                'autoexpand': False
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['version'], 'v1')
        self.assertEqual(self.collection.versions.count(), 2)

        last_created_version = self.collection.versions.order_by('created_at').last()
        self.assertEqual(last_created_version, self.collection.get_latest_version())
        self.assertEqual(last_created_version.version, 'v1')
        self.assertEqual(last_created_version.description, 'version1')
        self.assertIsNone(last_created_version.expansion_uri)
        self.assertEqual(last_created_version.expansions.count(), 0)
        self.assertEqual(last_created_version.references.count(), 1)

    def test_post_201_ignores_expansion_uri(self):
        other_expansion = ExpansionFactory(collection_version=UserCollectionFactory())

        for version, expansion_uri, autoexpand in [
                ('v1', 'https://other.example/x/', True), ('v2', other_expansion.uri, False)]:
            with self.subTest(expansion_uri=expansion_uri):
                response = self.client.post(
                    self.collection.uri + 'versions/',
                    {'id': version, 'expansion_uri': expansion_uri, 'autoexpand': autoexpand},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

                self.assertEqual(response.status_code, 201)
                new_version = self.collection.versions.get(version=version)
                own_expansion = new_version.expansions.first()
                self.assertEqual(new_version.expansion_uri, own_expansion.uri if autoexpand else None)


class ExportCollectionTaskTest(OCLAPITestCase):
    @patch('core.common.models.celery_app')
    @patch('core.common.utils.get_export_service')
    def test_export_collection_is_not_processing(self, export_service_mock, celery_app_mock):
        """The file doesn't say processing, though the export's own task is unfinished while it writes"""
        s3_mock = Mock(url_for=Mock(return_value='https://s3-url'))
        export_service_mock.return_value = s3_mock
        celery_app_mock.backend.get_many.return_value = []
        collection = OrganizationCollectionFactory()

        # run with a task id but no worker: celery's tracer clears its Redis lock and closes the db connection
        export_collection.push_request(id='export-task-id')
        try:
            export_collection.run(collection.id)
        finally:
            export_collection.pop_request()

        export_dir = os.path.dirname(s3_mock.upload_file.call_args.kwargs['file_path'])
        with zipfile.ZipFile(export_dir + '/export.zip') as zipped_file:
            exported_data = json.loads(zipped_file.read('export.json').decode('utf-8'))
        self.assertFalse(exported_data['is_processing'])
        collection.add_processing('export-task-id')
        self.assertTrue(CollectionVersionDetailSerializer(collection).data['is_processing'])

    @patch('core.common.utils.get_export_service')
    def test_export_collection(self, export_service_mock):  # pylint: disable=too-many-locals
        s3_mock = Mock()
        export_service_mock.return_value = s3_mock
        s3_mock.url_for = Mock(return_value='https://s3-url')
        s3_mock.upload_file = Mock()
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept2, to_concept=concept1, parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()

        collection.add_expressions(
            data={
                'expressions': [concept1.uri, concept2.uri, mapping.uri]
            }, user=collection.created_by,
            transform='resourceversions'
        )
        collection.refresh_from_db()

        export_collection(collection.id)  # pylint: disable=no-value-for-parameter

        # the folder this export was written to: the newest one in /tmp can be another test's export
        export_dir = os.path.dirname(s3_mock.upload_file.call_args.kwargs['file_path'])
        zipped_file = zipfile.ZipFile(export_dir + '/export.zip')
        exported_data = json.loads(zipped_file.read('export.json').decode('utf-8'))

        self.assertEqual(
            exported_data,
            {
                **CollectionVersionExportSerializer(collection).data,
                'concepts': ANY,
                'mappings': ANY,
                'references': ANY,
                'export_time': ANY
            }
        )

        time_taken = exported_data['export_time']
        self.assertTrue('secs' in time_taken)
        time_taken = float(time_taken.replace('secs', ''))
        self.assertTrue(time_taken > 2)

        exported_concepts = exported_data['concepts']
        expected_concepts = ConceptVersionExportSerializer(
            [concept2.get_latest_version(), concept1.get_latest_version()], many=True
        ).data

        self.assertEqual(len(exported_concepts), 2)
        self.assertIn(expected_concepts[0], exported_concepts)
        self.assertIn(expected_concepts[1], exported_concepts)

        exported_mappings = exported_data['mappings']
        expected_mappings = MappingVersionExportSerializer([mapping.get_latest_version()], many=True).data

        self.assertEqual(len(exported_mappings), 1)
        self.assertEqual(expected_mappings[0]['checksums'], exported_mappings[0]['checksums'])
        self.assertEqual(
            {k: v for k, v in expected_mappings[0].items() if k not in ['checksums', 'updated_on']},
            {k: v for k, v in exported_mappings[0].items() if k not in ['checksums', 'updated_on']}
        )

        exported_references = exported_data['references']
        expected_references = CollectionReferenceDetailSerializer(collection.references.all(), many=True).data

        self.assertEqual(len(exported_references), 3)
        self.assertIn(exported_references[0], expected_references)
        self.assertIn(exported_references[1], expected_references)
        self.assertIn(exported_references[2], expected_references)

        s3_upload_key = collection.version_export_path
        s3_mock.upload_file.assert_called_once_with(
            key=s3_upload_key, file_path=export_dir + '/export.zip', binary=True,
            metadata={'ContentType': 'application/zip'}, headers={'content-type': 'application/zip'}
        )
        s3_mock.url_for.assert_called_once_with(s3_upload_key)

        import shutil
        shutil.rmtree(export_dir)


class CollectionConceptsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.collection = UserCollectionFactory(user=self.user)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get(
            self.collection.concepts_url,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source1, mnemonic='concept')
        concept2 = ConceptFactory(parent=source2, mnemonic='concept')
        concept3 = ConceptFactory(parent=source2, mnemonic='concept3')
        self.collection.add_expressions(
            {'expressions': [concept1.uri, concept2.uri, concept3.uri]}, self.collection.created_by)

        response = self.client.get(
            self.collection.concepts_url,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)
        uuids = [int(item['uuid']) for item in response.data]
        self.assertEqual(uuids, sorted(uuids, reverse=True))
        self.assertEqual(response['num_found'], '3')

        response = self.client.get(
            self.collection.uri + 'concepts/concept3/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], 'concept3')
        self.assertEqual(response.data['url'], concept3.uri)

        response = self.client.get(
            self.collection.uri + 'concepts/concept/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 409)

        response = self.client.get(
            self.collection.uri + f'concepts/concept/?uri={concept2.uri}',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], 'concept')
        self.assertEqual(response.data['url'], concept2.uri)

    def test_get_duplicate_concept_name_from_multiple_sources_200(self):
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source1, mnemonic='concept')
        concept2 = ConceptFactory(parent=source2, mnemonic='concept')
        self.collection.add_expressions({'expressions': [concept1.uri, concept2.uri]}, self.collection.created_by)

        response = self.client.get(
            self.collection.concepts_url + 'concept/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 409)

        response = self.client.get(
            self.collection.concepts_url + 'concept/?uri=' + concept2.uri,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(concept2.id))

        response = self.client.get(
            self.collection.concepts_url + f'concept/{concept2.version}/?uri=' + concept2.uri,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(concept2.id))


class CollectionMappingsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.collection = UserCollectionFactory(user=self.user)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get(
            self.collection.mappings_url,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        mapping1 = MappingFactory(parent=source1, mnemonic='mapping')
        mapping2 = MappingFactory(parent=source2, mnemonic='mapping')
        mapping3 = MappingFactory(parent=source2, mnemonic='mapping3')
        self.collection.add_expressions(
            {'expressions': [mapping1.uri, mapping2.uri, mapping3.uri]}, self.collection.created_by)

        response = self.client.get(
            self.collection.mappings_url,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)
        uuids = [int(item['uuid']) for item in response.data]
        self.assertEqual(uuids, sorted(uuids, reverse=True))
        self.assertEqual(response['num_found'], '3')

        response = self.client.get(
            self.collection.uri + 'mappings/mapping3/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], 'mapping3')
        self.assertEqual(response.data['url'], mapping3.uri)

        response = self.client.get(
            self.collection.uri + 'mappings/mapping/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 409)

        response = self.client.get(
            self.collection.uri + f'mappings/mapping/?uri={mapping2.uri}',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], 'mapping')
        self.assertEqual(response.data['url'], mapping2.uri)

    def test_get_duplicate_mapping_name_from_multiple_sources_200(self):
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        mapping1 = MappingFactory(parent=source1, mnemonic='mapping')
        mapping2 = MappingFactory(parent=source2, mnemonic='mapping')
        self.collection.add_expressions({'expressions': [mapping1.uri, mapping2.uri]}, self.collection.created_by)
        response = self.client.get(
            self.collection.mappings_url + 'mapping/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 409)

        response = self.client.get(
            self.collection.mappings_url + 'mapping/?uri=' + mapping2.uri,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(mapping2.id))

        response = self.client.get(
            self.collection.mappings_url + f'mapping/{mapping2.version}/?uri=' + mapping2.uri,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(mapping2.id))


class CollectionLogoViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory(username='username')
        self.token = self.user.get_token()
        self.collection = UserCollectionFactory(mnemonic='coll1', user=self.user)

    @patch('core.services.storages.cloud.aws.S3.upload_base64')
    def test_post_200(self, upload_base64_mock):
        upload_base64_mock.return_value = 'users/username/collections/coll1/logo.png'
        self.assertIsNone(self.collection.logo_url)
        self.assertIsNone(self.collection.logo_path)

        response = self.client.post(
            self.collection.uri + 'logo/',
            {'base64': 'base64-data'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        expected_logo_url = 'http://oclapi2-dev.s3.amazonaws.com/users/username/collections/coll1/logo.png'
        self.assertEqual(response.data['logo_url'].replace('https://', 'http://'), expected_logo_url)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.logo_url.replace('https://', 'http://'), expected_logo_url)
        self.assertEqual(self.collection.logo_path, 'users/username/collections/coll1/logo.png')
        upload_base64_mock.assert_called_once_with(
            'base64-data', 'users/username/collections/coll1/logo.png', False, True
        )


class CollectionSummaryViewTest(OCLAPITestCase):
    @patch('core.collections.models.Collection.update_children_counts')
    def test_put(self, update_children_counts_mock):
        collection = OrganizationCollectionFactory(version='HEAD')
        admin = UserProfile.objects.get(username='ocladmin')

        response = self.client.put(
            collection.uri + 'summary/',
            HTTP_AUTHORIZATION='Token ' + admin.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        update_children_counts_mock.assert_called_once()


class CollectionVersionSummaryViewTest(OCLAPITestCase):
    @patch('core.collections.models.Collection.update_children_counts')
    def test_put(self, update_children_counts_mock):
        collection = OrganizationCollectionFactory(version='v1')
        admin = UserProfile.objects.get(username='ocladmin')

        response = self.client.put(
            collection.uri + 'summary/',
            HTTP_AUTHORIZATION='Token ' + admin.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        update_children_counts_mock.assert_called_once()

    def test_get(self):
        collection = OrganizationCollectionFactory(version='v1')

        response = self.client.get(
            collection.uri + 'summary/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], collection.version)

    def test_retired_members_of_its_default_expansion_are_counted(self):
        collection = OrganizationCollectionFactory(version='v1')
        self.assertEqual((collection.retired_concepts_count, collection.retired_mappings_count), (0, 0))

        expansion = ExpansionFactory(mnemonic='default', collection_version=collection)
        other = ExpansionFactory(mnemonic='other', collection_version=collection)
        Collection.objects.filter(id=collection.id).update(expansion_uri=expansion.uri)
        collection.refresh_from_db()
        retired = [ConceptFactory(retired=True), ConceptFactory(retired=True)]
        retired_mapping = MappingFactory(retired=True)
        expansion.concepts.set([ConceptFactory(), *retired])
        expansion.mappings.set([MappingFactory(), MappingFactory(), retired_mapping])
        other.concepts.set([retired[0], ConceptFactory(retired=True)])
        other.mappings.set([MappingFactory(retired=True), MappingFactory(retired=True)])

        self.assertEqual((collection.retired_concepts_count, collection.retired_mappings_count), (2, 1))
        with self.assertNumQueries(2):  # the expansion, then one count
            collection.retired_mappings_count  # pylint: disable=pointless-statement

    def test_retired_mappings_are_looked_up_from_the_members(self):
        collection = OrganizationCollectionFactory(version='v1')
        expansion = ExpansionFactory(mnemonic='default', collection_version=collection)
        Collection.objects.filter(id=collection.id).update(expansion_uri=expansion.uri)
        collection.refresh_from_db()

        for count in ('retired_concepts_count', 'retired_mappings_count'):
            with CaptureQueriesContext(connection) as queries:
                getattr(collection, count)
            sql = queries[-1]['sql']
            # in the count's filter, not a join, so the planner can't start from every retired row
            self.assertIn('FILTER (WHERE EXISTS', sql)
            self.assertNotIn('JOIN', sql)


class CollectionLatestVersionSummaryViewTest(OCLAPITestCase):
    def test_get(self):
        collection = OrganizationCollectionFactory(version='HEAD')
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1')
        version2 = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v2')
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v3')

        response = self.client.get(collection.uri + 'latest/summary/')
        self.assertEqual(response.status_code, 404)

        version2.released = True
        version2.save()

        response = self.client.get(collection.uri + 'latest/summary/',)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(version2.id))
        self.assertEqual(response.data['id'], 'v2')


class ReferenceExpressionResolveViewTest(OCLAPITestCase):
    def test_post_200(self):
        admin = UserProfile.objects.get(username='ocladmin')
        token = admin.get_token()
        collection = OrganizationCollectionFactory()
        mapping = MappingFactory()

        response = self.client.post(
            '/$resolveReference/',
            [{'url': collection.uri}, mapping.parent.uri, '/orgs/foobar/'],
            HTTP_AUTHORIZATION='Token ' + token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)

        collection_resolution = response.data[0]
        self.assertTrue(collection_resolution['resolved'])
        self.assertIsNotNone(collection_resolution['timestamp'])
        self.assertEqual(collection_resolution['resolution_url'], collection.uri)
        self.assertEqual(collection_resolution['request'], {'url': collection.uri})
        self.assertEqual(collection_resolution['result']['short_code'], collection.mnemonic)
        self.assertEqual(collection_resolution['result']['id'], collection.mnemonic)
        self.assertEqual(collection_resolution['result']['url'], collection.uri)
        self.assertEqual(collection_resolution['result']['type'], 'Collection')

        source_resolution = response.data[1]
        self.assertTrue(source_resolution['resolved'])
        self.assertIsNotNone(source_resolution['timestamp'])
        self.assertEqual(source_resolution['resolution_url'], mapping.parent.uri)
        self.assertEqual(source_resolution['request'], mapping.parent.uri)
        self.assertEqual(source_resolution['result']['short_code'], mapping.parent.mnemonic)
        self.assertEqual(source_resolution['result']['id'], mapping.parent.mnemonic)
        self.assertEqual(source_resolution['result']['url'], mapping.parent.uri)

        unknown_resolution = response.data[2]
        self.assertFalse(unknown_resolution['resolved'])
        self.assertIsNotNone(unknown_resolution['timestamp'])
        self.assertEqual(unknown_resolution['resolution_url'], '/orgs/foobar/')
        self.assertEqual(unknown_resolution['request'], '/orgs/foobar/')
        self.assertFalse('result' in unknown_resolution)

        response = self.client.post(
            '/$resolveReference/',
            '/orgs/foobar/',
            HTTP_AUTHORIZATION='Token ' + token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        unknown_resolution = response.data[0]
        self.assertFalse(unknown_resolution['resolved'])
        self.assertIsNotNone(unknown_resolution['timestamp'])
        self.assertEqual(unknown_resolution['resolution_url'], '/orgs/foobar/')
        self.assertEqual(unknown_resolution['request'], '/orgs/foobar/')
        self.assertFalse('result' in unknown_resolution)


class CollectionVersionExpansionMappingRetrieveViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.mapping = MappingFactory()
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.reference = CollectionReference(
            expression=self.mapping.url, collection=self.collection, system=self.mapping.parent.uri, version='HEAD')
        self.reference.save()
        self.expansion.mappings.add(self.mapping)
        self.reference.mappings.add(self.mapping)

    def test_get_200(self):
        response = self.client.get(self.expansion.url + f'mappings/{self.mapping.mnemonic}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], str(self.mapping.mnemonic))
        self.assertEqual(response.data['type'], 'Mapping')

    def test_get_404(self):
        response = self.client.get(self.collection.url + f'expansions/e1/mappings/{self.mapping.mnemonic}/')
        self.assertEqual(response.status_code, 404)

        response = self.client.get(self.expansion.url + f'mappings/{self.mapping.mnemonic}/1234/')
        self.assertEqual(response.status_code, 404)

    def test_get_409(self):
        mapping2 = MappingFactory(mnemonic=self.mapping.mnemonic)
        self.expansion.mappings.add(mapping2)
        self.reference.mappings.add(mapping2)

        response = self.client.get(self.expansion.url + f'mappings/{self.mapping.mnemonic}/')
        self.assertEqual(response.status_code, 409)

        response = self.client.get(
            self.expansion.url + f'mappings/{self.mapping.mnemonic}/?uri={mapping2.url}'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(mapping2.id))


class CollectionVersionMappingRetrieveViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.mapping = MappingFactory()
        self.reference = CollectionReference(
            expression=self.mapping.url, collection=self.collection, system=self.mapping.parent.uri, version='HEAD')
        self.reference.save()
        self.reference.mappings.add(self.mapping)

    def test_get_200(self):
        expansion = ExpansionFactory(collection_version=self.collection)
        expansion.mappings.add(self.mapping)
        self.collection.expansion_uri = expansion.uri
        self.collection.save()
        response = self.client.get(self.collection.url + f'mappings/{self.mapping.mnemonic}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], str(self.mapping.mnemonic))
        self.assertEqual(response.data['type'], 'Mapping')

    def test_get_404(self):
        response = self.client.get(self.collection.url + f'/mappings/{self.mapping.mnemonic}/')
        self.assertEqual(response.status_code, 404)

        expansion = ExpansionFactory(collection_version=self.collection)
        expansion.mappings.add(self.mapping)
        self.collection.expansion_uri = expansion.uri
        self.collection.save()

        response = self.client.get(self.collection.url + f'mappings/{self.mapping.mnemonic}/1234/')
        self.assertEqual(response.status_code, 404)


class CollectionVersionExpansionConceptRetrieveViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.concept = ConceptFactory()
        self.reference = CollectionReference(
            expression=self.concept.url, collection=self.collection, system=self.concept.parent.uri, version='HEAD')
        self.reference.save()
        self.expansion.concepts.add(self.concept)
        self.reference.concepts.add(self.concept)

    def test_get_200(self):
        response = self.client.get(self.expansion.url + f'concepts/{self.concept.mnemonic}/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], str(self.concept.mnemonic))
        self.assertEqual(response.data['type'], 'Concept')

    def test_get_404(self):
        response = self.client.get(
            self.collection.url + f'expansions/e1/concepts/{self.concept.mnemonic}/')

        self.assertEqual(response.status_code, 404)

        response = self.client.get(
            self.expansion.url + f'concepts/{self.concept.mnemonic}/1234/')

        self.assertEqual(response.status_code, 404)

    def test_get_409(self):
        concept2 = ConceptFactory(mnemonic=self.concept.mnemonic)
        self.expansion.concepts.add(concept2)
        self.reference.concepts.add(concept2)
        response = self.client.get(
            self.expansion.url + f'concepts/{self.concept.mnemonic}/')

        self.assertEqual(response.status_code, 409)

        response = self.client.get(
            self.expansion.url + f'concepts/{self.concept.mnemonic}/?uri={concept2.uri}'
        )

        self.assertEqual(response.status_code, 200)


class CollectionVersionExpansionConceptMappingsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.org = OrganizationFactory()
        self.source = OrganizationSourceFactory(organization=self.org)
        self.collection = OrganizationCollectionFactory(organization=self.org)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.concept = ConceptFactory(parent=self.source)
        self.mapping = MappingFactory(from_concept=self.concept, parent=self.source)
        self.mapping2 = MappingFactory(from_concept=self.concept) # random owner/parent
        self.reference = CollectionReference(expression=self.concept.url, collection=self.collection)
        self.reference.save()
        self.expansion.concepts.add(self.concept)
        self.reference.concepts.add(self.concept)

    def test_get_200(self):
        response = self.client.get(
            self.expansion.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        self.expansion.mappings.add(self.mapping2)

        response = self.client.get(self.expansion.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['url'], self.mapping2.url)

        self.expansion.mappings.add(self.mapping)

        response = self.client.get(
            self.expansion.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data]),
            sorted([self.mapping.url, self.mapping2.url])
        )

    def test_get_404(self):
        response = self.client.get(
            self.collection.url + f'expansions/e1/concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 404)

        response = self.client.get(
            self.expansion.url + f'concepts/{self.concept.mnemonic}/1234/mappings/?brief=true')

        self.assertEqual(response.status_code, 404)

    def test_get_409(self):
        concept2 = ConceptFactory(mnemonic=self.concept.mnemonic)
        self.expansion.concepts.add(concept2)
        self.reference.concepts.add(concept2)
        response = self.client.get(
            self.expansion.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 409)

        response = self.client.get(
            self.expansion.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true&uri={concept2.uri}'
        )

        self.assertEqual(response.status_code, 200)


class CollectionVersionConceptMappingsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.org = OrganizationFactory()
        self.source = OrganizationSourceFactory(organization=self.org)
        self.collection = OrganizationCollectionFactory(organization=self.org)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.concept = ConceptFactory(parent=self.source)
        self.mapping = MappingFactory(from_concept=self.concept, parent=self.source)
        self.mapping2 = MappingFactory(from_concept=self.concept)  # random owner/parent
        self.reference = CollectionReference(expression=self.concept.url, collection=self.collection)
        self.reference.save()
        self.expansion.concepts.add(self.concept)
        self.reference.concepts.add(self.concept)

    def test_get_200(self):
        response = self.client.get(
            self.collection.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 404)

        self.expansion.mappings.add(self.mapping2)

        response = self.client.get(
            self.collection.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 404)

        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()

        response = self.client.get(
            self.collection.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['url'], self.mapping2.url)

        self.expansion.mappings.add(self.mapping)

        response = self.client.get(
            self.collection.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data]),
            sorted([self.mapping.url, self.mapping2.url])
        )

    def test_retired_mappings_only_with_include_retired(self):
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        retired = MappingFactory(from_concept=self.concept, parent=self.source, retired=True)
        self.expansion.mappings.add(self.mapping, retired)
        url = self.collection.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true'

        for query, expected in (('', [self.mapping]), ('&includeRetired=false', [self.mapping]),
                                ('&includeRetired=true', [self.mapping, retired])):
            response = self.client.get(url + query)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(sorted(data['url'] for data in response.data), sorted(m.url for m in expected), query)

    def test_get_404(self):
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        response = self.client.get(
            self.collection.url + f'concepts/{self.concept.mnemonic}/1234/mappings/?brief=true')

        self.assertEqual(response.status_code, 404)

    def test_get_409(self):
        concept2 = ConceptFactory(mnemonic=self.concept.mnemonic)
        self.expansion.concepts.add(concept2)
        self.reference.concepts.add(concept2)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        response = self.client.get(
            self.collection.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true')

        self.assertEqual(response.status_code, 409)

        response = self.client.get(
            self.collection.url + f'concepts/{self.concept.mnemonic}/mappings/?brief=true&uri={concept2.uri}'
        )

        self.assertEqual(response.status_code, 200)


class CollectionVersionExpansionMappingsViewTest(OCLAPITestCase):
    def test_get(self):
        org = OrganizationFactory()
        source = OrganizationSourceFactory(organization=org)
        collection = OrganizationCollectionFactory(organization=org)
        expansion = ExpansionFactory(collection_version=collection)
        concept = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept, parent=source)
        reference = CollectionReference(expression=concept.url, collection=collection)
        reference.save()
        expansion.concepts.add(concept)
        reference.concepts.add(concept)
        expansion.mappings.add(mapping)

        response = self.client.get(collection.url + 'expansions/e1/mappings/')

        self.assertEqual(response.status_code, 404)

        response = self.client.get(expansion.url + 'mappings/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)


class CollectionVersionExpansionConceptsViewTest(OCLAPITestCase):
    def test_get(self):
        org = OrganizationFactory()
        source = OrganizationSourceFactory(organization=org)
        collection = OrganizationCollectionFactory(organization=org)
        expansion = ExpansionFactory(collection_version=collection)
        concept = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept, parent=source)
        reference = CollectionReference(expression=concept.url, collection=collection)
        reference.save()
        expansion.concepts.add(concept)
        reference.concepts.add(concept)
        expansion.mappings.add(mapping)

        response = self.client.get(collection.url + 'expansions/e1/concepts/')

        self.assertEqual(response.status_code, 404)

        response = self.client.get(expansion.url + 'concepts/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)


class CollectionReferenceViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.reference = CollectionReference(
            expression='/concepts/', collection=self.collection, reference_type='concepts')
        self.reference.save()

    def test_get_404(self):
        response = self.client.get(
            self.collection.parent.url + 'collections/foobar/references/' + str(self.reference.id) + '/')

        self.assertEqual(response.status_code, 404)

        response = self.client.get(
            self.collection.url + 'references/' + str(self.reference.id + 1) + '/')  # not one of its references

        self.assertEqual(response.status_code, 404)

        response = self.client.get(
            self.collection.url + 'v1/references/' + str(self.reference.id) + '/')

        self.assertEqual(response.status_code, 404)

    def test_get_200(self):
        response = self.client.get(self.reference.uri)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uri'], self.reference.uri)
        self.assertEqual(response.data['id'], self.reference.id)

        response = self.client.get(self.collection.url + 'HEAD/references/'  + str(self.reference.id) + '/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uri'], self.reference.uri)
        self.assertEqual(response.data['id'], self.reference.id)

    def test_delete_401(self):
        response = self.client.delete(self.reference.uri)

        self.assertEqual(response.status_code, 401)

    def test_delete_204(self):
        response = self.client.delete(
            self.reference.uri,
            HTTP_AUTHORIZATION='Token ' + self.collection.created_by.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.collection.references.count(), 0)

    def test_delete_collection_version_reference_405(self):
        collection_v1 = OrganizationCollectionFactory(
            mnemonic=self.collection.mnemonic, version='v1', organization=self.collection.organization)
        reference = CollectionReference(
            expression='/concepts/', collection=collection_v1, reference_type='concepts')
        reference.save()

        response = self.client.delete(
            collection_v1.url + 'references/' + str(reference.id) + '/',
            HTTP_AUTHORIZATION='Token ' + self.collection.created_by.get_token(),
        )

        self.assertEqual(response.status_code, 405)
        self.assertEqual(collection_v1.references.count(), 1)


class CollectionReferenceConceptsViewTest(OCLAPITestCase):
    def test_get(self):
        response = self.client.get(
            '/orgs/foo/collections/bar/references/123/concepts/',
            format='json'
        )

        self.assertEqual(response.status_code, 404)

        org = OrganizationFactory()
        collection = OrganizationCollectionFactory(organization=org)
        source = OrganizationSourceFactory(organization=org)
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)

        response = self.client.get(
            collection.uri + 'references/123/concepts/',
            format='json'
        )

        self.assertEqual(response.status_code, 404)

        reference = CollectionReference(collection=collection, expression=source.uri + 'concepts/')
        reference.save()
        reference.concepts.set([concept1, concept2])

        response = self.client.get(
            reference.uri + 'concepts/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(sorted([data['url'] for data in response.data]), sorted([concept1.uri, concept2.uri]))


class CollectionReferenceMappingsViewTest(OCLAPITestCase):
    def test_get(self):
        response = self.client.get(
            '/orgs/foo/collections/bar/references/123/mappings/',
            format='json'
        )

        self.assertEqual(response.status_code, 404)

        org = OrganizationFactory()
        collection = OrganizationCollectionFactory(organization=org)
        source = OrganizationSourceFactory(organization=org)
        mapping1 = MappingFactory(parent=source)
        mapping2 = MappingFactory(parent=source)

        response = self.client.get(
            collection.uri + 'references/123/mappings/',
            format='json'
        )

        self.assertEqual(response.status_code, 404)

        reference = CollectionReference(collection=collection, expression=source.uri + 'mappings/')
        reference.save()
        reference.mappings.set([mapping1, mapping2])

        response = self.client.get(
            reference.uri + 'mappings/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(sorted([data['url'] for data in response.data]), sorted([mapping1.uri, mapping2.uri]))

        response = self.client.get(
            f"{collection.uri}HEAD/references/{reference.id}/mappings/",
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(sorted([data['url'] for data in response.data]), sorted([mapping1.uri, mapping2.uri]))


def valueset_release(valueset, version):
    """A release of the value set whose expansion holds one concept"""
    release = OrganizationCollectionFactory(
        organization=valueset.organization, mnemonic=valueset.mnemonic, version=version, released=True)
    expansion = ExpansionFactory(collection_version=release)
    release.expansion_uri = expansion.uri
    release.save()
    concept = ConceptFactory().get_latest_version()
    expansion.concepts.add(concept)
    return release, concept


def lock_valueset(collection, expansion, release):
    """The expansion locks the value set at the release, and the collection references the value set"""
    expansion.evaluated_collection_versions.add(release)
    valueset = drop_version(release.uri)
    reference = CollectionReference(
        expression=valueset, collection=collection, valueset=[valueset], reference_type='concepts')
    reference.clean()
    reference.save()


class CollectionVersionExpansionViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.expansion_default = ExpansionFactory(collection_version=self.collection)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = self.expansion_default.uri
        self.collection.save()
        self.assertEqual(self.collection.expansions.count(), 2)

    def test_delete_404(self):
        response = self.client.delete(
            self.collection.url + 'expansions/e1/',
            HTTP_AUTHORIZATION='Token ' + self.collection.created_by.get_token(),
        )

        self.assertEqual(response.status_code, 404)

    def test_delete_400(self):
        response = self.client.delete(
            self.expansion_default.url,
            HTTP_AUTHORIZATION='Token ' + self.collection.created_by.get_token(),
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'errors': ['Cannot delete default expansion']})

    @patch('core.common.models.batch_index_resources')
    def test_delete_204(self, batch_index_resources_mock):
        concept = ConceptFactory()
        self.expansion.concepts.add(concept)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(
                self.expansion.url,
                HTTP_AUTHORIZATION='Token ' + self.collection.created_by.get_token(),
            )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.collection.expansions.count(), 1)
        # its member's document drops the expansion
        batch_index_resources_mock.assert_called_once_with('concept', {'id__in': [concept.id]})

    def test_get_summary_counts_retired_members_apart_from_active_ones(self):
        source = OrganizationSourceFactory()
        active = ConceptFactory(parent=source).get_latest_version()
        retired = ConceptFactory(parent=source, retired=True).get_latest_version()
        inactive = ConceptFactory(parent=source).get_latest_version()
        Concept.objects.filter(id=inactive.id).update(is_active=False)
        self.expansion.concepts.add(active, retired, inactive)
        self.expansion.mappings.add(
            MappingFactory(parent=source).get_latest_version(),
            MappingFactory(parent=source, retired=True).get_latest_version())

        response = self.client.get(self.expansion.url + '?includeSummary=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data['summary'],
            {'active_concepts': 1, 'active_mappings': 1, 'retired_concepts': 1, 'retired_mappings': 1})


    def test_post_re_evaluate_keeps_resource_version_held_by_older_release(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='c1')
        old = concept.get_latest_version()
        ConceptFactory(parent=source, mnemonic='c1', versioned_object=concept, version='new')
        old.sources.remove(source)
        v1 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)
        old.sources.add(v1)
        reference = CollectionReference(
            expression=old.uri, collection=self.collection, system=source.uri, code='c1',
            resource_version=old.version)
        reference.evaluate()
        reference.save()
        self.expansion_default.concepts.add(old)

        response = self.client.post(
            self.expansion_default.url + 're-evaluate/',
            HTTP_AUTHORIZATION='Token ' + self.collection.created_by.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(list(self.expansion_default.concepts.all()), [old])
        self.assertEqual(list(self.expansion_default.explicit_source_versions.all()), [v1])

    @patch('core.common.tasks.export_collection')
    def test_post_re_evaluate_keeps_valueset_lock_of_a_version_built_with_lock(self, _):
        valueset = OrganizationCollectionFactory()
        locked, locked_concept = valueset_release(valueset, 'v1')
        lock_valueset(self.collection, self.expansion_default, locked)
        token = self.collection.created_by.get_token()
        version = OrganizationCollectionFactory(
            organization=self.collection.organization, mnemonic=self.collection.mnemonic, version='r1')
        build_with_lock(version)
        self.assertEqual(list(version.expansion.concepts.all()), [locked_concept])
        valueset_release(valueset, 'v2')

        response = self.client.post(version.expansion.url + 're-evaluate/', HTTP_AUTHORIZATION='Token ' + token)

        self.assertEqual(response.status_code, 204)
        expansion = version.expansion
        self.assertEqual(list(expansion.concepts.all()), [locked_concept])
        self.assertEqual(list(expansion.evaluated_collection_versions.all()), [locked])

    @patch('core.common.tasks.export_collection')
    def test_get_shows_how_version_create_built_the_expansion(self, _):
        token = self.collection.created_by.get_token()
        locked = OrganizationCollectionFactory(
            organization=self.collection.organization, mnemonic=self.collection.mnemonic, version='r1')
        build_with_lock(locked)
        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=True):
            response = self.client.post(
                self.collection.url + 'versions/', {'id': 'r2', 'description': 'r2'},
                HTTP_AUTHORIZATION='Token ' + token, format='json')
        self.assertEqual(response.status_code, 201)

        for version, built_with in (('r1', 'lock'), ('r2', 'latest')):
            expansion = self.collection.versions.get(version=version).expansion
            response = self.client.get(expansion.url, HTTP_AUTHORIZATION='Token ' + token)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data['built_with'], built_with)
            response = self.client.get(
                expansion.collection_version.uri + 'expansions/', HTTP_AUTHORIZATION='Token ' + token)
            self.assertEqual([item['built_with'] for item in response.data], [built_with])

        # an expansion made on its own records no choice, and a client can't set one: it changes what a rebuild keeps
        response = self.client.get(self.expansion.url, HTTP_AUTHORIZATION='Token ' + token)
        self.assertIsNone(response.data['built_with'])
        response = self.client.post(
            self.collection.url + 'HEAD/expansions/',
            {'mnemonic': 'e-built-with', 'parameters': {'activeOnly': False}, 'built_with': 'lock'},
            HTTP_AUTHORIZATION='Token ' + token, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertIsNone(response.data['built_with'])
        self.assertIsNone(self.collection.expansions.get(mnemonic='e-built-with').built_with)


class CollectionVersionExpansionsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.token = self.collection.created_by.get_token()

    def test_post(self):
        response = self.client.post(
            self.collection.url + 'HEAD/expansions/',
            {'mnemonic': 'e1'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)

        self.assertIsNone(self.collection.expansion_uri)

        response = self.client.post(
            self.collection.url + 'HEAD/expansions/',
            {'mnemonic': 'e1', 'parameters': {'activeOnly': False}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['mnemonic'], 'e1')
        self.assertIsNotNone(response.data['id'])
        self.assertIsNotNone(response.data['parameters'])

        self.collection.refresh_from_db()
        self.assertEqual(self.collection.expansions.count(), 1)
        self.assertIsNotNone(self.collection.expansion_uri)

    def test_post_parameters_from_head(self):
        default = ExpansionFactory(
            collection_version=self.collection, mnemonic='e0', parameters={'activeOnly': True, 'filter': 'abc'})
        self.collection.expansion_uri = default.uri
        self.collection.save()
        version = OrganizationCollectionFactory(
            organization=self.collection.organization, mnemonic=self.collection.mnemonic, version='v1')

        response = self.client.post(
            version.uri + 'expansions/', {'mnemonic': 'e1', 'parameters_from': 'HEAD', 'parameters': {'filter': ''}},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 201)
        self.assertNotIn('parameters_from', response.data)
        expansion = version.expansions.get(mnemonic='e1')
        self.assertEqual(expansion.parameters['activeOnly'], True)
        self.assertEqual(expansion.parameters['filter'], '')

    def head_default(self, **kwargs):
        default = ExpansionFactory(collection_version=self.collection, mnemonic='e0', **kwargs)
        Collection.objects.filter(id=self.collection.id).update(expansion_uri=default.uri)
        self.collection.refresh_from_db()
        return default

    def post_from(self, version, parameters_from, parameters=None, mnemonic='e1'):
        body = {'mnemonic': mnemonic, 'parameters_from': parameters_from, **(
            {'parameters': parameters} if parameters is not None else {})}
        return self.client.post(
            version.uri + 'expansions/', body, HTTP_AUTHORIZATION='Token ' + self.token, format='json')

    def new_version(self, version='v1'):
        return OrganizationCollectionFactory(
            organization=self.collection.organization, mnemonic=self.collection.mnemonic, version=version)

    def test_post_parameters_from_head_merge_a_version_parameter_entry_by_entry(self):
        self.head_default(parameters={
            'system-version': 'http://a.org/cs|1.0,http://b.org/cs|2.0',
            'default-valueset-version': 'http://a.org/vs|1.0,http://b.org/vs|2.0'})
        version = self.new_version()

        response = self.post_from(version, 'HEAD', {
            'system-version': 'http://a.org/cs|1.1', 'default-valueset-version': 'http://b.org/vs|2.1'})

        self.assertEqual(response.status_code, 201)
        parameters = version.expansions.get(mnemonic='e1').parameters
        self.assertEqual(parameters['system-version'], 'http://a.org/cs|1.1,http://b.org/cs|2.0')
        self.assertEqual(parameters['default-valueset-version'], 'http://b.org/vs|2.1,http://a.org/vs|1.0')

    def test_post_parameters_from_a_version_or_an_expansion_of_the_same_collection(self):
        head_default = self.head_default(parameters={'activeOnly': True})
        other = ExpansionFactory(collection_version=self.collection, mnemonic='e2', parameters={'filter': 'abc'})
        release = self.new_version('v0')
        version = self.new_version()

        response = self.post_from(version, release.uri)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'parameters_from': [f'{release.uri} has no default expansion to take '
                                                             'parameters from.']})
        release_default = ExpansionFactory(collection_version=release, mnemonic='r0', parameters={'filter': 'xyz'})
        Collection.objects.filter(id=release.id).update(expansion_uri=release_default.uri)

        for mnemonic, parameters_from, expected in (
                ('e1', release.uri, {'filter': 'xyz'}), ('e2', release.uri.rstrip('/'), {'filter': 'xyz'}),
                ('e3', other.uri, {'filter': 'abc'}), ('e4', self.collection.uri, {'activeOnly': True}),
                ('e5', head_default.uri, {'activeOnly': True})):
            with self.subTest(parameters_from=parameters_from):
                response = self.post_from(version, parameters_from, mnemonic=mnemonic)

                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual(version.expansions.get(mnemonic=mnemonic).parameters, expected)

        elsewhere = ExpansionFactory(collection_version=OrganizationCollectionFactory(), mnemonic='x0')
        for parameters_from in (elsewhere.uri, elsewhere.collection_version.uri, 'v0', 'latest'):
            with self.subTest(parameters_from=parameters_from):
                response = self.post_from(version, parameters_from, mnemonic='e9')

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {'parameters_from': [EXPANSION_PARAMETERS_FROM_NOT_FOUND]})

    def test_post_parameters_from_one_being_built_409_or_whose_build_failed_400(self):
        default = self.head_default(parameters={'activeOnly': True}, is_processing=True)
        version = self.new_version()

        response = self.post_from(version, 'HEAD')

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {'detail': EXPANSION_PARAMETERS_FROM_PROCESSING.format(default.uri)})
        Expansion.objects.filter(id=default.id).update(is_processing=False, build_failed_at=timezone.now())

        response = self.post_from(version, 'HEAD')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'parameters_from': [EXPANSION_PARAMETERS_FROM_FAILED.format(default.uri)]})
        self.assertFalse(version.expansions.exists())

    def test_post_parameters_from_head_leave_out_a_key_no_longer_accepted_and_check_what_they_give(self):
        self.head_default(parameters={'activeOnly': True, 'versionsMatch': True})  # FHIR's rules are off
        version = self.new_version()

        response = self.post_from(version, 'HEAD')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(version.expansions.get(mnemonic='e1').parameters, {'activeOnly': True})

        Expansion.objects.filter(mnemonic='e0').update(parameters={'system-version': 'http://a.org/cs|1|2'})
        response = self.post_from(version, 'HEAD', mnemonic='e2')

        self.assertEqual(response.status_code, 400)
        self.assertIn('system-version', response.data['parameters'])

    def test_post_version_parameters_that_are_not_readable_entries_400(self):
        version = self.new_version()
        for key, value in (
                ('default-valueset-version', ['http://a.org/vs|1.0']),
                ('wildcard-system-version', 'http://a.org/cs|1|2'),
                ('force-system-version', 'http://a.org/cs|1.0,http://a.org/cs|2.0'), ('system-version', 7)):
            with self.subTest(key=key):
                response = self.client.post(
                    version.uri + 'expansions/', {'mnemonic': 'e1', 'parameters': {key: value}},
                    HTTP_AUTHORIZATION='Token ' + self.token, format='json')

                self.assertEqual(response.status_code, 400)
                self.assertEqual(list(response.data['parameters']), [key])
                self.assertFalse(version.expansions.exists())

    def test_post_the_first_expansion_of_a_version_with_no_default_becomes_it(self):
        version = self.new_version()
        version.autoexpand = False
        version.save()

        response = self.client.post(
            version.uri + 'expansions/', {'mnemonic': 'e1', 'parameters': {}},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 201)
        version.refresh_from_db()
        self.assertEqual(version.expansion_uri, version.uri + 'expansions/e1/')
        response = self.client.post(
            version.uri + 'expansions/', {'mnemonic': 'e2', 'parameters': {}},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 201)
        version.refresh_from_db()
        self.assertEqual(version.expansion_uri, version.uri + 'expansions/e1/')

    def test_post_409_until_the_versions_seed_has_copied_its_references(self):
        version = OrganizationCollectionFactory(
            organization=self.collection.organization, mnemonic=self.collection.mnemonic, version='v1')
        # a source version's seed, with the same id, doesn't hold it back
        Task.new(user=self.collection.created_by, name='seed_children_to_new_version',
                 args=['source', version.id, True, False])
        self.assertEqual(self.post_expansion(version.uri, 'e0').status_code, 201)
        task = Task.new(
            user=self.collection.created_by, name='seed_children_to_new_version',
            args=['collection', version.id, True, False])

        response = self.post_expansion(version.uri, 'e1')

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {'detail': VERSION_SEED_PENDING})
        self.assertFalse(version.expansions.filter(mnemonic='e1').exists())

        for state in ('STARTED', 'SUCCESS'):
            Task.objects.filter(id=task.id).update(state=state)
            response = self.post_expansion(version.uri, 'e1')
        self.assertEqual(response.status_code, 201)
        # another version's seed, or HEAD's, doesn't hold it back
        Task.new(user=self.collection.created_by, name='seed_children_to_new_version',
                 args=['collection', self.collection.id + 10000, True, False])
        self.assertEqual(self.post_expansion(self.collection.url + 'HEAD/', 'e2').status_code, 201)

    def test_post_parameters_from_head_without_a_default_400(self):
        for body in [{'mnemonic': 'e1', 'parameters_from': 'HEAD'},
                     {'mnemonic': 'e1', 'parameters_from': 'HEAD', 'parameters': {'activeOnly': True}}]:
            with self.subTest(body=body):
                response = self.client.post(
                    self.collection.url + 'HEAD/expansions/', body, HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json')

                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.data, {'parameters_from': [EXPANSION_PARAMETERS_FROM_HEAD_WITHOUT_DEFAULT]})
                self.assertFalse(self.collection.expansions.exists())

    def test_post_extras_that_are_not_an_object_400(self):
        for extras in [['x'], 'x', 1]:
            with self.subTest(extras=extras):
                response = self.client.post(
                    self.collection.url + 'HEAD/expansions/', {'mnemonic': 'e1', 'parameters': {}, 'extras': extras},
                    HTTP_AUTHORIZATION='Token ' + self.token, format='json')

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {'extras': ['Must be an object.']})
                self.assertFalse(self.collection.expansions.filter(mnemonic='e1').exists())

        for mnemonic, extras in (('e1', None), ('e2', {'note': 'x'})):
            with self.subTest(extras=extras):
                body = {'mnemonic': mnemonic, 'parameters': {}, 'extras': extras}
                response = self.client.post(
                    self.collection.url + 'HEAD/expansions/', body, HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json')

                self.assertEqual(response.status_code, 201)

    def test_post_parameters_from_anything_but_this_collection_s_versions_or_expansions_400(self):
        response = self.client.post(
            self.collection.url + 'HEAD/expansions/', {'mnemonic': 'e1', 'parameters_from': 'v1'},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'parameters_from': [EXPANSION_PARAMETERS_FROM_NOT_FOUND]})

    def post_expansion(self, version_url, mnemonic):
        return self.client.post(
            version_url + 'expansions/', {'mnemonic': mnemonic, 'parameters': {'activeOnly': False}},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')

    def test_post_mnemonic_the_version_already_uses_400(self):
        head_url = self.collection.url + 'HEAD/'
        self.assertEqual(self.post_expansion(head_url, 'e1').status_code, 201)

        response = self.post_expansion(head_url, 'e1')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data, {'mnemonic': ["This collection version already has an expansion with mnemonic 'e1'."]})
        self.assertEqual(self.collection.expansions.count(), 1)

        # inactive, it still holds the URL
        self.collection.expansions.update(is_active=False)
        response = self.post_expansion(head_url, 'e1')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.collection.expansions.count(), 1)

    def test_post_the_versions_automatic_mnemonic_400(self):
        response = self.post_expansion(self.collection.url + 'HEAD/', 'autoexpand-HEAD')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {'mnemonic': ["'autoexpand-HEAD' is the mnemonic of this collection version's automatic expansion. "
                          "Use another one."]})
        self.assertEqual(self.collection.expansions.count(), 0)

        # another version's automatic name is only a name here
        self.assertEqual(self.post_expansion(self.collection.url + 'HEAD/', 'autoexpand-v1').status_code, 201)

    def test_post_another_mnemonic_201(self):
        head_url = self.collection.url + 'HEAD/'
        self.assertEqual(self.post_expansion(head_url, 'e1').status_code, 201)

        response = self.post_expansion(head_url, 'e2')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(sorted(self.collection.expansions.values_list('mnemonic', flat=True)), ['e1', 'e2'])

    def test_post_mnemonic_another_version_uses_201(self):
        ExpansionFactory(collection_version=self.collection, mnemonic='e1')
        version = OrganizationCollectionFactory(
            organization=self.collection.organization, mnemonic=self.collection.mnemonic, version='v1')

        response = self.post_expansion(version.uri, 'e1')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['url'], version.uri + 'expansions/e1/')
        self.assertEqual(version.expansions.get().mnemonic, 'e1')
        self.assertEqual(self.collection.expansions.get().mnemonic, 'e1')

    def test_post_resolves_valuesets_under_its_own_lock_not_the_default_expansions(self):
        valueset = OrganizationCollectionFactory()
        default_lock, _ = valueset_release(valueset, 'v1')
        _, latest_concept = valueset_release(valueset, 'v2')
        default = ExpansionFactory(collection_version=self.collection, mnemonic='autoexpand-HEAD')
        self.collection.expansion_uri = default.uri
        self.collection.save()
        lock_valueset(self.collection, default, default_lock)

        response = self.client.post(
            self.collection.url + 'HEAD/expansions/', {'mnemonic': 'e1', 'parameters': {'activeOnly': False}},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 201)
        manual = self.collection.expansions.get(mnemonic='e1')
        self.assertEqual(list(manual.concepts.all()), [latest_concept])
        self.assertEqual(list(default.evaluated_collection_versions.all()), [default_lock])

    def test_post_unsupported_parameter_400(self):
        response = self.client.post(
            self.collection.url + 'HEAD/expansions/',
            {'mnemonic': 'e1', 'parameters': {'activeOnly': True, 'systemVersion': 'https://a.org|v1', 'foo': 1}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(sorted(response.data['parameters']), ['foo', 'systemVersion'])
        self.assertIn('Not a supported expansion parameter.', response.data['parameters']['foo'][0])
        self.assertEqual(self.collection.expansions.count(), 0)

    def test_post_parameters_that_arent_an_object_400(self):
        for parameters in (['activeOnly'], 'activeOnly', 1):
            with self.subTest(parameters=parameters):
                response = self.client.post(
                    self.collection.url + 'HEAD/expansions/',
                    {'mnemonic': 'e1', 'parameters': parameters},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {'parameters': ['Must be an object of expansion parameters.']})
        self.assertEqual(self.collection.expansions.count(), 0)

    def test_post_with_every_default_parameter_201(self):
        response = self.client.post(
            self.collection.url + 'HEAD/expansions/',
            {'mnemonic': 'e1', 'parameters': {**default_expansion_parameters(), 'activeOnly': True}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.collection.expansions.get(mnemonic='e1').parameters['activeOnly'], True)

    def test_post_drops_spaces_from_parameter_keys(self):
        source = OrganizationSourceFactory()
        v1 = OrganizationSourceFactory(organization=source.organization, mnemonic=source.mnemonic, version='v1')

        response = self.client.post(
            self.collection.url + 'HEAD/expansions/',
            {'mnemonic': 'e1', 'parameters': {'system - version': v1.uri, 'active Only': True}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            self.collection.expansions.get(mnemonic='e1').parameters, {'system-version': v1.uri, 'activeOnly': True})

    def test_post_system_version_with_an_unreadable_entry_400(self):
        source = OrganizationSourceFactory(canonical_url='https://example.org/fhir/CodeSystem/x')
        OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='1.0', released=True)

        for entries in (
                [f'{source.canonical_url}|1.0|2.0'], [f'{source.uri}|1.0|2.0', source.canonical_url], ['||'],
                [f'{source.uri}|%00'], [f'{source.canonical_url}|1.0%00']):
            with self.subTest(entries=entries):
                response = self.client.post(
                    self.collection.url + 'HEAD/expansions/',
                    {'mnemonic': 'e1', 'parameters': {'system-version': ','.join(entries)}},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {'parameters': {'system-version': [
                    f'Cannot read {entries[0]}. Use at most one | (write a | in a version as %7C) and no NUL '
                    'character.']}})
                self.assertEqual(self.collection.expansions.count(), 0)

        escaped = OrganizationSourceFactory(organization=source.organization, canonical_url='https://example.org/x%00')
        for index, entry in enumerate((
                f'{source.canonical_url}|1.0', f'{source.uri}|', f'{source.uri}|1.0', f'{escaped.canonical_url}|1.0',
                escaped.canonical_url)):
            with self.subTest(entry=entry):
                response = self.client.post(
                    self.collection.url + 'HEAD/expansions/',
                    {'mnemonic': f'e{index}', 'parameters': {'system-version': entry}},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

                self.assertEqual(response.status_code, 201)

    def test_post_system_version_with_two_versions_of_one_source_400(self):
        source = OrganizationSourceFactory()
        v1 = OrganizationSourceFactory(organization=source.organization, mnemonic=source.mnemonic, version='v1')
        v2 = OrganizationSourceFactory(organization=source.organization, mnemonic=source.mnemonic, version='v2')

        response = self.client.post(
            self.collection.url + 'HEAD/expansions/',
            {'mnemonic': 'e1', 'parameters': {'system-version': f'{v1.uri},{v2.uri}'}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {'parameters': {'system-version': [
                f'Names more than one version of {source.uri}: {v1.uri}, {v2.uri}. '
                'Use only one version of a source in system-version.'
            ]}})
        self.assertEqual(self.collection.expansions.count(), 0)

        for value in ([v1.uri], [], {}, 0, False):
            response = self.client.post(
                self.collection.url + 'HEAD/expansions/',
                {'mnemonic': 'e1', 'parameters': {'system-version': value}},
                HTTP_AUTHORIZATION='Token ' + self.token,
                format='json'
            )

            self.assertEqual(response.status_code, 400, value)
            self.assertEqual(self.collection.expansions.count(), 0)

        response = self.client.post(
            self.collection.url + 'HEAD/expansions/',
            {'mnemonic': 'e1', 'parameters': {'system-version': f'{v1.uri},{v1.uri}'}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.collection.expansions.count(), 1)

    def test_get(self):
        response = self.client.get(
            self.collection.url + 'HEAD/expansions/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

        expansion = ExpansionFactory(mnemonic='e1', collection_version=self.collection)

        response = self.client.get(
            self.collection.url + 'HEAD/expansions/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], expansion.id)
        self.assertEqual(response.data[0]['mnemonic'], 'e1')

        response = self.client.get(
            self.collection.url + 'HEAD/expansions/?includeSummary=true',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], expansion.id)
        self.assertEqual(response.data[0]['mnemonic'], 'e1')
        self.assertEqual(
            response.data[0]['summary'],
            {'active_concepts': 0, 'active_mappings': 0, 'retired_concepts': 0, 'retired_mappings': 0})

        response = self.client.get(
            self.collection.url + 'HEAD/expansions/?verbose=true&includeSummary=true',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], expansion.id)
        self.assertEqual(response.data[0]['mnemonic'], 'e1')
        self.assertEqual(response.data[0]['parameters'], expansion.parameters)
        self.assertEqual(
            response.data[0]['summary'],
            {'active_concepts': 0, 'active_mappings': 0, 'retired_concepts': 0, 'retired_mappings': 0})


class CollectionExpansionsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.token = self.collection.created_by.get_token()

    def test_get(self):
        collection_v1 = OrganizationCollectionFactory(
            mnemonic=self.collection.mnemonic, organization=self.collection.organization, version='v1'
        )

        response = self.client.get(
            self.collection.url + 'expansions/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

        ExpansionFactory(mnemonic='e1-head', collection_version=self.collection)
        ExpansionFactory(mnemonic='e1-v1', collection_version=collection_v1)
        ExpansionFactory(mnemonic='e2-head', collection_version=self.collection)

        response = self.client.get(
            self.collection.url + 'expansions/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 3)
        self.assertEqual([expansion['mnemonic'] for expansion in response.data], ['e2-head', 'e1-v1', 'e1-head'])


class CollectionVersionExpansionProcessingViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.token = self.collection.created_by.get_token()

    def test_get_200(self):
        response = self.client.get(
            self.expansion.url + 'processing/',
            HTTP_AUTHORIZATION=f'Token {self.token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'False')

        self.expansion.is_processing = True
        self.expansion.save(update_fields=['is_processing'])

        response = self.client.get(
            self.expansion.url + 'processing/',
            HTTP_AUTHORIZATION=f'Token {self.token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'True')

    def test_post_200(self):
        self.expansion.is_processing = True
        self.expansion.save(update_fields=['is_processing'])

        response = self.client.post(
            self.expansion.url + 'processing/',
            HTTP_AUTHORIZATION=f'Token {self.token}'
        )

        self.assertEqual(response.status_code, 200)
        self.expansion.refresh_from_db()
        self.assertFalse(self.expansion.is_processing)

        response = self.client.post(
            self.expansion.url + 'processing/',
            HTTP_AUTHORIZATION=f'Token {self.token}'
        )

        self.assertEqual(response.status_code, 200)
        self.expansion.refresh_from_db()
        self.assertFalse(self.expansion.is_processing)


class CollectionVersionExpansionResolvedRepoUpdatesViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        self.expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.token = self.collection.created_by.get_token()

    def test_get_200_empty(self):
        # No explicit repo versions linked — response should be an empty dict
        response = self.client.get(
            self.expansion.url + 'resolved-repo-updates/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {})

    def test_get_200_with_updates(self):
        # HEAD source must exist for resolve_reference_expression to find the latest released version
        source_head = OrganizationSourceFactory()
        source_v1 = OrganizationSourceFactory(
            mnemonic=source_head.mnemonic, organization=source_head.organization, version='v1', released=True)
        source_v2 = OrganizationSourceFactory(
            mnemonic=source_head.mnemonic, organization=source_head.organization, version='v2', released=True)
        self.expansion.evaluated_source_versions.add(source_v1)

        response = self.client.get(
            self.expansion.url + 'resolved-repo-updates/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertIn(source_v1.url, response.data)
        self.assertEqual(response.data[source_v1.url], source_v2.url)

    def test_get_401_unauthenticated_private_collection(self):
        # Private collection — unauthenticated request should be denied (403 via custom permission)
        private_collection = OrganizationCollectionFactory(public_access=ACCESS_TYPE_NONE)
        expansion = ExpansionFactory(collection_version=private_collection)

        response = self.client.get(
            expansion.url + 'resolved-repo-updates/',
            format='json'
        )

        self.assertEqual(response.status_code, 401)

    def test_get_403_unauthorized_private_collection(self):
        # Private collection — user not in the owning org should be denied
        private_collection = OrganizationCollectionFactory(public_access=ACCESS_TYPE_NONE)
        expansion = ExpansionFactory(collection_version=private_collection)
        other_user = UserProfileFactory()

        response = self.client.get(
            expansion.url + 'resolved-repo-updates/',
            HTTP_AUTHORIZATION='Token ' + other_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 403)

    def test_delete_400_default_expansion(self):
        response = self.client.delete(
            self.expansion.url + 'resolved-repo-updates/', HTTP_AUTHORIZATION='Token ' + self.token)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'errors': ['Cannot delete default expansion']})
        self.expansion.refresh_from_db()
        self.assertTrue(self.expansion.is_active)

    @patch('core.common.models.batch_index_resources')
    def test_delete_204_other_expansion(self, batch_index_resources_mock):
        expansion = ExpansionFactory(collection_version=self.collection)
        concept, mapping = ConceptFactory(), MappingFactory()
        expansion.concepts.add(concept)
        expansion.mappings.add(mapping)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(
                expansion.url + 'resolved-repo-updates/', HTTP_AUTHORIZATION='Token ' + self.token)

        self.assertEqual(response.status_code, 204)
        expansion.refresh_from_db()
        self.assertFalse(expansion.is_active)
        # its members are indexed again, without it
        self.assertEqual([call_args.args for call_args in batch_index_resources_mock.call_args_list], [
            ('concept', {'id__in': [concept.id]}), ('mapping', {'id__in': [mapping.id]})])


class CollectionVersionsComparisonViewTest(OCLAPITestCase):
    def test_post_200(self):  # pylint: disable=too-many-locals
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1')
        collection_v2 = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v2')
        expansion_v1 = ExpansionFactory(collection_version=collection_v1)
        expansion_v2 = ExpansionFactory(collection_version=collection_v2)
        collection_v1.expansion_uri = expansion_v1.uri
        collection_v1.save()
        collection_v2.expansion_uri = expansion_v2.uri
        collection_v2.save()

        concept1 = ConceptFactory(mnemonic='concept1')
        concept2 = ConceptFactory(mnemonic='concept2')
        concept2_v2 = ConceptFactory(
            parent=concept2.parent, mnemonic=concept2.mnemonic, version='v2', concept_class='Foobar')
        concept3 = ConceptFactory(mnemonic='concept3')

        expansion_v1.concepts.add(concept1, concept2, concept3)
        expansion_v2.concepts.add(concept1, concept2_v2)

        for concept in Concept.objects.all():
            concept.set_checksums()

        token = collection.created_by.get_token()
        response = self.client.post(
            '/collections/$compare/?inline=true',
            {
                'version1': collection_v1.uri,
                'version2': collection_v2.uri,
                'verbosity': 2,
            },
            HTTP_AUTHORIZATION=f'Token {token}',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['meta']['version1']['uri'], collection_v1.uri)
        self.assertEqual(response.data['meta']['version2']['uri'], collection_v2.uri)
        self.assertEqual(response.data['meta']['version1']['concepts'], 3)
        self.assertEqual(response.data['meta']['version2']['concepts'], 2)
        self.assertEqual(response.data['concepts']['removed'], {'total': 1, 'mnemonic': ['concept3']})
        self.assertEqual(response.data['concepts']['changed_major'], {'total': 1, 'mnemonic': ['concept2']})
        self.assertEqual(response.data['concepts']['same_major'], 1)

    def test_post_400_missing_default_expansion(self):
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1')
        collection_v2 = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v2')
        # v1 has a default expansion set; v2 does not
        expansion_v1 = ExpansionFactory(collection_version=collection_v1)
        collection_v1.expansion_uri = expansion_v1.uri
        collection_v1.save()

        token = collection.created_by.get_token()
        response = self.client.post(
            '/collections/$compare/?inline=true',
            {
                'version1': collection_v1.uri,
                'version2': collection_v2.uri,
            },
            HTTP_AUTHORIZATION=f'Token {token}',
            format='json'
        )

        self.assertEqual(response.status_code, 400)


class CollectionVersionsChangelogViewTest(OCLAPITestCase):
    def test_post_200(self):
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1')
        collection_v2 = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v2')
        expansion_v1 = ExpansionFactory(collection_version=collection_v1)
        expansion_v2 = ExpansionFactory(collection_version=collection_v2)
        collection_v1.expansion_uri = expansion_v1.uri
        collection_v1.save()
        collection_v2.expansion_uri = expansion_v2.uri
        collection_v2.save()

        concept1 = ConceptFactory(mnemonic='concept1')
        concept2 = ConceptFactory(mnemonic='concept2')

        expansion_v1.concepts.add(concept1)
        expansion_v2.concepts.add(concept1, concept2)

        for concept in Concept.objects.all():
            concept.set_checksums()

        token = collection.created_by.get_token()
        response = self.client.post(
            '/collections/$changelog/?inline=true',
            {
                'version1': collection_v1.uri,
                'version2': collection_v2.uri,
                'verbosity': 1,
            },
            HTTP_AUTHORIZATION=f'Token {token}',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['meta']['version1']['uri'], collection_v1.uri)
        self.assertEqual(response.data['meta']['version2']['uri'], collection_v2.uri)
        self.assertEqual(list(response.data['concepts']['new'].keys()), [concept2.mnemonic])

    def test_post_200_output_markdown(self):
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1')
        collection_v2 = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v2')
        expansion_v1 = ExpansionFactory(collection_version=collection_v1)
        expansion_v2 = ExpansionFactory(collection_version=collection_v2)
        collection_v1.expansion_uri = expansion_v1.uri
        collection_v1.save()
        collection_v2.expansion_uri = expansion_v2.uri
        collection_v2.save()

        concept1 = ConceptFactory(mnemonic='concept1')
        expansion_v2.concepts.add(concept1)
        concept1.set_checksums()

        token = collection.created_by.get_token()
        response = self.client.post(
            '/collections/$changelog/?inline=true&output=markdown',
            {
                'version1': collection_v1.uri,
                'version2': collection_v2.uri,
            },
            HTTP_AUTHORIZATION=f'Token {token}',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('markdown', response.data)


class ExpansionsComparisonViewTest(OCLAPITestCase):
    def test_post_200(self):
        collection = OrganizationCollectionFactory()
        expansion1 = ExpansionFactory(collection_version=collection)
        expansion2 = ExpansionFactory(collection_version=collection)

        concept1 = ConceptFactory(mnemonic='concept1')
        concept2 = ConceptFactory(mnemonic='concept2')

        expansion1.concepts.add(concept1)
        expansion2.concepts.add(concept1, concept2)

        for concept in Concept.objects.all():
            concept.set_checksums()

        token = collection.created_by.get_token()
        response = self.client.post(
            '/collections/expansions/$compare/?inline=true',
            {
                'expansion1': expansion1.uri,
                'expansion2': expansion2.uri,
                'verbosity': 2,
            },
            HTTP_AUTHORIZATION=f'Token {token}',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['meta']['version1']['uri'], expansion1.uri)
        self.assertEqual(response.data['meta']['version2']['uri'], expansion2.uri)
        self.assertEqual(response.data['concepts']['new'], {'total': 1, 'mnemonic': ['concept2']})

    def test_post_puts_the_older_expansion_first_whichever_is_the_default(self):
        collection = OrganizationCollectionFactory()
        older = ExpansionFactory(collection_version=collection, mnemonic='older')
        newer = ExpansionFactory(collection_version=collection, mnemonic='newer')
        concept1 = ConceptFactory(mnemonic='concept1')
        concept2 = ConceptFactory(mnemonic='concept2')
        older.concepts.add(concept1)
        newer.concepts.add(concept1, concept2)
        for concept in Concept.objects.all():
            concept.set_checksums()
        token = collection.created_by.get_token()

        for default in (older, newer):
            collection.expansion_uri = default.uri
            collection.save()
            for expansion1, expansion2 in ((older, newer), (newer, older)):
                for operation in ('$compare', '$changelog'):
                    with self.subTest(default=default.mnemonic, first=expansion1.mnemonic, operation=operation):
                        response = self.client.post(
                            f'/collections/expansions/{operation}/?inline=true&verbosity=2',
                            {'expansion1': expansion1.uri, 'expansion2': expansion2.uri},
                            HTTP_AUTHORIZATION=f'Token {token}', format='json')

                        self.assertEqual(response.status_code, 200)
                        meta = response.data['meta']
                        self.assertEqual(
                            (meta['version1']['uri'], meta['version2']['uri']), (older.uri, newer.uri))
                        added = response.data['concepts']['new']
                        self.assertEqual(added['mnemonic'] if operation == '$compare' else list(added), ['concept2'])
                        self.assertFalse(response.data['concepts'].get('removed'))


class SameIDFromSeveralSourcesComparisonTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.source_a = OrganizationSourceFactory(mnemonic='A')
        self.source_b = OrganizationSourceFactory(mnemonic='B')
        self.concept_a, self.concept_b = [
            ConceptFactory(parent=source, mnemonic='1') for source in (self.source_a, self.source_b)]
        self.mapping_a, self.mapping_b = [
            MappingFactory(parent=concept.parent, from_concept=concept, mnemonic='7', map_type='SAME-AS')
            for concept in (self.concept_a, self.concept_b)]
        self.collection = OrganizationCollectionFactory()
        self.version1, self.version2 = [
            OrganizationCollectionFactory(
                mnemonic=self.collection.mnemonic, organization=self.collection.organization, version=version)
            for version in ('v1', 'v2')]
        self.older, self.newer = [
            ExpansionFactory(collection_version=version, mnemonic='e') for version in (self.version1, self.version2)]
        for version, expansion in ((self.version1, self.older), (self.version2, self.newer)):
            version.expansion_uri = expansion.uri
            version.save()
        self.older.concepts.add(self.concept_a, self.concept_b)
        self.older.mappings.add(self.mapping_a, self.mapping_b)
        self.token = self.collection.created_by.get_token()

    @staticmethod
    def set_checksums():
        for resource in [*Concept.objects.all(), *Mapping.objects.all()]:
            resource.set_checksums()

    @staticmethod
    def make_changed(resource, version='v2', **changes):
        factory = ConceptFactory if isinstance(resource, Concept) else MappingFactory
        extra = {} if isinstance(resource, Concept) else {'from_concept': resource.from_concept}
        return factory(
            parent=resource.parent, mnemonic=resource.mnemonic, version=version, versioned_object=resource,
            is_latest_version=False, **{**extra, **changes})

    def post(self, operation, versions=False, **params):
        query = '&'.join(f'{key}={value}' for key, value in {'inline': 'true', 'verbosity': 3, **params}.items())
        prefix = '' if versions else 'expansions/'
        data = {'version1': self.version1.uri, 'version2': self.version2.uri} if versions else {
            'expansion1': self.older.uri, 'expansion2': self.newer.uri}
        response = self.client.post(
            f'/collections/{prefix}{operation}/?{query}', data,
            HTTP_AUTHORIZATION=f'Token {self.token}', format='json')
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_a_member_that_one_source_drops_is_removed(self):
        self.newer.concepts.add(self.concept_a)
        self.newer.mappings.add(self.mapping_a)

        self.set_checksums()
        for versions in (False, True):
            result = self.post('$compare', versions)

            self.assertEqual(result['meta']['version1'], {
                'uri': (self.version1 if versions else self.older).uri, 'concepts': 2, 'mappings': 2})
            self.assertEqual((result['meta']['version2']['concepts'], result['meta']['version2']['mappings']), (1, 1))
            self.assertEqual(result['concepts']['removed'], {'total': 1, 'mnemonic': [self.concept_b.uri]})
            self.assertEqual(result['concepts']['same_total'], 1)
            self.assertEqual(result['mappings']['removed'], {'total': 1, 'mnemonic': [self.mapping_b.uri]})
            self.assertEqual(result['mappings']['same_total'], 1)

            result = self.post('$changelog', versions)

            self.assertEqual(result['meta']['diff']['concepts']['removed'], 1)
            self.assertEqual(list(result['concepts']), ['removed'])
            removed = result['concepts']['removed'][self.concept_b.uri]
            self.assertEqual(len(result['concepts']['removed']), 1)
            self.assertEqual((removed['id'], removed['source']), ('1', self.source_b.uri))
            mappings = removed['mappings']['removed']
            self.assertEqual([(m['id'], m['source']) for m in mappings], [('7', self.source_b.uri)])

    def test_a_member_that_one_source_changes_is_changed(self):
        self.newer.concepts.add(self.concept_a, self.make_changed(self.concept_b, concept_class='Other'))
        self.newer.mappings.add(self.mapping_a, self.make_changed(self.mapping_b, map_type='NARROWER-THAN'))

        self.set_checksums()
        for versions in (False, True):
            result = self.post('$compare', versions)

            for resource, uri in (('concepts', self.concept_b.uri), ('mappings', self.mapping_b.uri)):
                self.assertEqual(result[resource]['changed_total'], 1)
                self.assertEqual(result[resource]['changed_major'], {'total': 1, 'mnemonic': [uri]})
                self.assertEqual(result[resource]['same_total'], 1)

            result = self.post('$changelog', versions, verbosity=4)

            changed = result['concepts']['changed_major']
            self.assertEqual(list(changed), [self.concept_b.uri])
            self.assertEqual(changed[self.concept_b.uri]['source'], self.source_b.uri)
            self.assertEqual(changed[self.concept_b.uri]['concept_class'], 'Other')

    def test_a_summary_of_a_collection_version_s_changelog_keeps_the_counts_and_the_first_rows(self):
        self.newer.concepts.add(
            self.concept_a, *[ConceptFactory(parent=self.source_a, mnemonic=f'extra{i}') for i in range(3)])

        self.set_checksums()
        full = self.post('$changelog', True)
        summary = self.post('$changelog', True, summary=2)

        self.assertEqual(len(full['concepts']['new']), 3)
        self.assertEqual(list(summary['concepts']['new']), sorted(full['concepts']['new'])[:2])
        self.assertEqual(summary['meta']['summary']['limit'], 2)
        self.assertEqual(summary['meta']['summary']['concepts']['new'], 3)

    def test_a_member_that_one_source_retires_is_retired(self):
        self.newer.concepts.add(self.concept_a, self.make_changed(self.concept_b, retired=True))

        self.set_checksums()
        for versions in (False, True):
            result = self.post('$compare', versions)

            self.assertEqual(result['concepts']['changed_retired'], {'total': 1, 'mnemonic': [self.concept_b.uri]})
            self.assertEqual(result['concepts']['removed'], 0)

    def test_an_id_from_one_source_stays_as_it_is(self):
        concept = ConceptFactory(parent=self.source_a, mnemonic='only')
        self.newer.concepts.add(self.concept_a, self.concept_b, concept)

        self.set_checksums()
        for versions in (False, True):
            self.assertEqual(
                self.post('$compare', versions)['concepts']['new'], {'total': 1, 'mnemonic': ['only']})
            new = self.post('$changelog', versions)['concepts']['new']
            self.assertEqual(new['only']['id'], 'only')
            self.assertNotIn('source', new['only'])
            self.assertNotIn('version_url', new['only'])

    def test_a_shared_id_with_special_characters_is_listed_by_its_address(self):
        concepts = [
            ConceptFactory(parent=source, mnemonic=mnemonic)
            for mnemonic in ('R63.6', 'a b', 'a%20b', 'a:b@c') for source in (self.source_a, self.source_b)]
        self.newer.concepts.add(self.concept_a, self.concept_b, *concepts)

        self.set_checksums()
        result = self.post('$changelog')['concepts']['new']

        self.assertEqual(set(result), {concept.uri for concept in concepts})
        self.assertEqual({info['id'] for info in result.values()}, {'R63.6', 'a b', 'a%20b', 'a:b@c'})

    def test_an_id_shared_only_across_the_two_sides_is_a_removal_and_an_addition(self):
        self.older.concepts.remove(self.concept_b)
        self.newer.concepts.add(self.concept_b)

        self.set_checksums()
        for versions in (False, True):
            result = self.post('$compare', versions)

            self.assertEqual(result['concepts']['new'], {'total': 1, 'mnemonic': [self.concept_b.uri]})
            self.assertEqual(result['concepts']['removed'], {'total': 1, 'mnemonic': [self.concept_a.uri]})

    def test_a_changed_mapping_is_listed_under_its_own_concept(self):
        self.newer.concepts.add(self.concept_a, self.concept_b)
        self.newer.mappings.add(self.mapping_a)

        self.set_checksums()
        for versions in (False, True):
            concepts = self.post('$changelog', versions)['concepts']

            self.assertEqual(list(concepts), ['changed_mappings_only'])
            self.assertEqual(list(concepts['changed_mappings_only']), [self.concept_b.uri])
            changed = concepts['changed_mappings_only'][self.concept_b.uri]
            self.assertEqual((changed['id'], changed['source']), ('1', self.source_b.uri))
            self.assertEqual(changed['version_url'], self.concept_b.uri)
            self.assertEqual([m['id'] for m in changed['mappings']['removed']], ['7'])

    def test_a_mapping_of_a_concept_that_is_not_a_member_is_not_listed_under_one_with_its_id(self):
        self.older.concepts.remove(self.concept_b)
        self.newer.concepts.add(self.concept_a)
        self.newer.mappings.add(self.mapping_a)

        self.set_checksums()
        for versions in (False, True):
            result = self.post('$changelog', versions)

            self.assertEqual(result['concepts'], {})
            self.assertEqual(list(result['mappings']['removed']), [self.mapping_b.uri])
            self.assertEqual(result['mappings']['removed'][self.mapping_b.uri]['id'], '7')

    def test_markdown_tells_them_apart(self):
        self.newer.concepts.add(self.concept_a)

        self.set_checksums()
        for versions in (False, True):
            markdown = self.post('$changelog', versions, output='markdown')['markdown']

            owner = self.source_b.organization.mnemonic
            self.assertIn(f'[#1 ({owner}/B)]', markdown)
            base = (self.version1 if versions else self.older).uri
            self.assertIn(f'({settings.API_BASE_URL}{base}concepts/1/?uri={self.source_b.uri})', markdown)
            self.assertNotIn('concepts//', markdown)
            self.assertIn('| Mappings removed | 2 |', markdown)

    def test_a_shared_id_has_the_addresses_of_the_compared_revisions(self):
        changed_a = self.make_changed(self.concept_a, version='a2', concept_class='Other')
        old_b = self.make_changed(self.concept_b, version='b1', concept_class='Old')
        concept_c1, concept_c2 = [
            ConceptFactory(parent=source, mnemonic='2') for source in (self.source_a, self.source_b)]
        retired_c1 = self.make_changed(concept_c1, version='c2', retired=True)
        self.older.concepts.set([self.concept_a, old_b, concept_c1])
        self.newer.concepts.set([changed_a, retired_c1, concept_c2])
        self.newer.mappings.add(self.mapping_a)

        self.set_checksums()
        for versions in (False, True):
            result = self.post('$changelog', versions)

            concepts = result['concepts']
            changed = concepts['changed_major'][self.concept_a.uri]
            self.assertEqual(
                (changed['version_url'], changed['prev_version_url']), (changed_a.uri, self.concept_a.uri))
            removed = concepts['removed'][self.concept_b.uri]
            self.assertEqual(removed['version_url'], old_b.uri)
            self.assertNotIn('prev_version_url', removed)
            retired = concepts['changed_retired'][concept_c1.uri]
            self.assertEqual((retired['version_url'], retired['prev_version_url']), (retired_c1.uri, concept_c1.uri))
            self.assertEqual(concepts['new'][concept_c2.uri]['version_url'], concept_c2.uri)

    def test_markdown_links_open_the_compared_revisions_inside_the_collection(self):
        changed_a = self.make_changed(self.concept_a, version='a2', concept_class='Other')
        old_b = self.make_changed(self.concept_b, version='b1', concept_class='Old')
        odd_a, odd_b = [
            ConceptFactory(parent=source, mnemonic='a b') for source in (self.source_a, self.source_b)]
        self.older.concepts.set([self.concept_a, old_b, odd_a])
        self.newer.concepts.set([changed_a, odd_a, odd_b])
        self.set_checksums()
        Source.objects.filter(id__in=[self.source_a.id, self.source_b.id]).update(public_access='None')
        reader = UserProfileFactory().get_token()

        for versions in (False, True):
            older, newer = (self.version1, self.version2) if versions else (self.older, self.newer)
            links = {
                old_b: f'{older.uri}concepts/1/b1/?uri={self.source_b.uri}',
                changed_a: f'{newer.uri}concepts/1/a2/?uri={self.source_a.uri}',
                odd_b: f'{newer.uri}concepts/a%20b/?uri={self.source_b.uri}',
            }

            markdown = self.post('$changelog', versions, output='markdown')['markdown']

            for concept, link in links.items():
                self.assertIn(f'{concept.parent.mnemonic})]({settings.API_BASE_URL}{link})', markdown)
                response = self.client.get(link, HTTP_AUTHORIZATION=f'Token {reader}')
                self.assertEqual(response.status_code, 200, link)
                self.assertEqual(response.data['uuid'], str(concept.id))
                self.assertEqual(
                    self.client.get(concept.uri, HTTP_AUTHORIZATION=f'Token {reader}').status_code, 403)

    def test_a_shared_mapping_id_has_the_addresses_of_the_compared_revisions(self):
        changed = self.make_changed(self.mapping_b, map_type='NARROWER-THAN')
        self.older.concepts.clear()
        self.newer.mappings.add(self.mapping_a, changed)

        self.set_checksums()
        for versions in (False, True):
            summary = self.post('$changelog', versions)['mappings']['changed_major'][self.mapping_b.uri]

            self.assertEqual((summary['version_url'], summary['prev_version_url']), (changed.uri, self.mapping_b.uri))

    def test_a_saved_map_that_names_a_deleted_source_can_be_compared(self):
        self.newer.concepts.add(self.concept_a)
        self.set_checksums()
        for version in (self.version1, self.version2):
            Collection.get_checksum_map(version, 'concepts')
        source_key = f'{self.source_b.id}/1'
        Source.objects.filter(id=self.source_b.id).delete()

        diff = Collection.get_diff(self.version1, self.version2, 'concepts', 2)

        self.assertEqual(diff.result['removed'], {'total': 1, 'mnemonic': [source_key]})

    def test_a_comparison_saved_by_id_alone_is_not_served(self):
        self.newer.concepts.add(self.concept_a)
        self.set_checksums()
        VersionChangelog.objects.create(
            version1_url=self.version1.url, version2_url=self.version2.url,
            changelog={'stale': True}, comparison={'stale': True}, extras={'kept': 1})
        for version in (self.version1, self.version2):
            old_map = {'active': {'1': {'checksums': self.concept_a.checksums, 'id': self.concept_a.id}}, 'retired': {}}
            VersionChecksumMap.objects.create(
                version_url=version.url, concepts_map=old_map, mappings_map={'active': {}, 'retired': {}})

        self.assertEqual(self.post('$compare', True)['concepts']['removed']['total'], 1)
        saved = VersionChangelog.objects.get(version1_url=self.version1.url)
        self.assertEqual(saved.changelog, {})
        self.assertEqual(saved.extras['kept'], 1)
        self.assertIn('removed', self.post('$changelog', True)['concepts'])

        VersionChangelog.objects.filter(id=saved.id).update(changelog={}, comparison={}, extras={})
        Collection.save_changelog_and_comparison(self.version1.uri, self.version2.uri)

        saved.refresh_from_db()
        self.assertEqual(saved.comparison['concepts']['removed']['mnemonic'], [self.concept_b.uri])
        self.assertEqual(saved.comparison['mappings']['removed']['total'], 2)
        with patch.object(Collection, 'compare') as compare_mock:
            self.assertEqual(self.post('$compare', True), saved.comparison)
        compare_mock.assert_not_called()


class CollectionReferencesPreviewPermissionTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.owner = UserProfileFactory()
        self.collection = UserCollectionFactory(user=self.owner, public_access='View')
        self.payload = {'data': {'expressions': ['/orgs/OCL/sources/NoSuchSource/concepts/']}}

    def test_viewer_cannot_preview(self):
        response = self.client.post(
            self.collection.uri + 'references/preview/', self.payload,
            HTTP_AUTHORIZATION='Token ' + UserProfileFactory().get_token(), format='json')
        self.assertEqual(response.status_code, 403)

    def test_owner_can_preview(self):
        response = self.client.post(
            self.collection.uri + 'references/preview/', self.payload,
            HTTP_AUTHORIZATION='Token ' + self.owner.get_token(), format='json')
        self.assertEqual(response.status_code, 200)


class CollectionVersionPrivateHeadAccessTest(PrivateHeadVersionAccessMixin, OCLAPITestCase):
    model = Collection
    org_repo_factory = OrganizationCollectionFactory
    user_repo_factory = UserCollectionFactory

    def add_concept(self, head, version):
        concept = ConceptFactory(parent=OrganizationSourceFactory())
        expansion = ExpansionFactory(collection_version=version)
        expansion.concepts.add(concept)
        version.expansion_uri = expansion.uri
        version.save()
        return concept

    def test_expansion_content_counts_are_hidden_when_head_is_private(self):
        head, version = self.create_org_version()
        self.add_concept(head, version)
        expansion = version.expansions.first()

        urls = [f'{expansion.uri}{suffix}{query}' for suffix in ('concepts/', 'mappings/') for query in ('', '?q=c')]
        for url in urls:
            self.assertEqual(
                self.client.head(url, HTTP_AUTHORIZATION=f'Token {self.outsider.get_token()}').status_code, 403, url)
            self.assertEqual(self.client.head(url).status_code, 401, url)

    def test_expansion_content_counts_of_public_collection_stay_visible(self):
        head = self.org_repo_factory(organization=self.org, public_access=ACCESS_TYPE_VIEW)
        version = self.org_repo_factory(
            mnemonic=head.mnemonic, organization=self.org, version='v1', public_access=ACCESS_TYPE_VIEW)
        self.add_concept(head, version)
        expansion = version.expansions.first()

        for suffix in ('concepts/', 'mappings/'):
            response = self.client.head(
                expansion.uri + suffix, HTTP_AUTHORIZATION=f'Token {self.outsider.get_token()}')
            self.assertEqual(response.status_code, 200, suffix)


@mock_aws
class ExportAfterReEvaluationTest(OCLAPITestCase):
    """A re-evaluated default expansion can hold other members than its version's export file"""
    def setUp(self):
        super().setUp()
        boto3.resource('s3', region_name='us-east-1').create_bucket(Bucket='oclapi2-dev')
        self.head = UserCollectionFactory(mnemonic='coll')
        self.head_expansion = ExpansionFactory(collection_version=self.head)
        self.head.expansion_uri = self.head_expansion.uri
        self.head.save()
        self.release = UserCollectionFactory(mnemonic='coll', user=self.head.user, version='r1', released=True)
        self.release_expansion = ExpansionFactory(collection_version=self.release)
        self.release.expansion_uri = self.release_expansion.uri
        self.release.save()
        self.token = self.head.created_by.get_token()

    @staticmethod
    def upload(*keys):
        for key in keys:
            S3().upload(key, io.BytesIO(b'content'))
        return sorted(keys)

    @staticmethod
    def stored_keys():
        bucket = boto3.resource('s3', region_name='us-east-1').Bucket('oclapi2-dev')
        return sorted(obj.key for obj in bucket.objects.all())

    def upload_release_exports(self):
        """An export at the version's path, and one at the legacy path, which it also serves"""
        return self.upload(
            self.release.get_version_export_path(suffix='2026-10-01_090000.zip'),
            self.release.get_legacy_version_export_path(suffix='2026-10-01_090000.zip'))

    def test_re_evaluating_a_release_s_default_expansion_deletes_its_export(self):
        self.upload_release_exports()
        self.assertTrue(self.release.has_export())

        seed_children_to_expansion(self.release_expansion.id, False, True)

        # a release's export is served whatever its date, so the next request builds a new one
        self.assertEqual(self.stored_keys(), [])
        response = self.client.get(self.release.uri + 'export/', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 204)

    def test_the_export_is_deleted_while_the_expansion_is_still_processing(self):
        # an export requested meanwhile waits until the expansion is processed, so the file it uploads then is kept
        processing = []
        self.release_expansion.is_processing = True  # as the re-evaluate view marks it
        self.release_expansion.save()
        with patch('core.collections.models.Collection.delete_export_keys', autospec=True, side_effect=lambda _: (
                processing.append(Expansion.objects.get(id=self.release_expansion.id).is_processing))):
            seed_children_to_expansion(self.release_expansion.id, False, True)

        self.assertEqual(processing, [True])
        self.assertFalse(Expansion.objects.get(id=self.release_expansion.id).is_processing)

    def test_an_export_the_storage_fails_to_delete_is_logged_and_the_re_evaluation_still_ends(self):
        keys = self.upload_release_exports()
        self.release_expansion.is_processing = True
        self.release_expansion.save()

        with patch('core.services.storages.cloud.aws.S3.delete_objects', side_effect=Exception('storage down')), \
                self.assertLogs('oclapi', level='ERROR') as logs:
            seed_children_to_expansion(self.release_expansion.id, False, True)

        self.assertIn(self.release.uri, logs.output[0])
        self.assertFalse(Expansion.objects.get(id=self.release_expansion.id).is_processing)
        self.assertEqual(self.stored_keys(), keys)

    def test_re_evaluating_another_expansion_of_a_release_keeps_its_export(self):
        keys = self.upload_release_exports()
        expansion = ExpansionFactory(collection_version=self.release, mnemonic='other')

        seed_children_to_expansion(expansion.id, False, True)

        self.assertEqual(self.stored_keys(), keys)

    def test_re_evaluating_an_expansion_that_was_the_default_deletes_its_own_export(self):
        own = self.upload_release_exports()
        other = ExpansionFactory(collection_version=self.release, mnemonic='other')
        self.release.expansion_uri = other.uri
        self.release.save()
        kept = self.upload_release_exports()

        seed_children_to_expansion(self.release_expansion.id, False, True)

        # its files are served again whenever it's the default
        self.assertNotEqual(own, kept)
        self.assertEqual(self.stored_keys(), kept)

    def test_building_a_new_default_expansion_keeps_the_export(self):
        keys = self.upload_release_exports()

        # only a re-evaluation can change what an existing export lists
        seed_children_to_expansion(self.release_expansion.id, False)

        self.assertEqual(self.stored_keys(), keys)

    def test_a_dry_run_of_a_rebuild_keeps_the_export(self):
        keys = self.upload_release_exports()

        self.release_expansion.dry_run_rebuild()

        self.assertEqual(self.stored_keys(), keys)

    def test_re_evaluating_head_s_default_expansion_moves_its_export_key(self):
        # its last change an hour ago: the key counts seconds
        Collection.objects.filter(id=self.head.id).update(updated_at=timezone.now() - timedelta(hours=1))
        keys = self.upload(Collection.objects.get(id=self.head.id).version_export_path)
        before = Collection.objects.get(id=self.head.id).last_child_removal_at

        seed_children_to_expansion(self.head_expansion.id, False, True)

        # HEAD's export is keyed on its last change, which the re-evaluation moves, so the old file stops being served
        head = Collection.objects.get(id=self.head.id)
        self.assertIsNotNone(head.last_child_removal_at)
        self.assertTrue(before is None or head.last_child_removal_at > before)
        self.assertFalse(head.has_export())
        self.assertEqual(self.stored_keys(), keys)

    @patch('core.collections.views.seed_children_to_expansion', Mock(__name__='seed_children_to_expansion'))
    def test_a_request_that_loses_the_race_leaves_the_other_s_mark(self):
        # both read the expansion before either marked it
        stale = Expansion.objects.get(id=self.release_expansion.id)
        Expansion.objects.filter(id=stale.id).update(is_processing=True)

        with patch('core.collections.views.CollectionVersionExpansionReEvaluateView.get_object', return_value=stale), \
                patch('core.collections.models.Collection.is_exporting', new_callable=PropertyMock, return_value=True):
            response = self.client.post(
                self.release_expansion.url + 're-evaluate/', HTTP_AUTHORIZATION='Token ' + self.token)

        self.assertEqual(response.status_code, 409)
        self.assertTrue(Expansion.objects.get(id=stale.id).is_processing)

    @patch('core.collections.views.seed_children_to_expansion', Mock(__name__='seed_children_to_expansion'))
    def test_the_export_check_reads_the_version_after_the_mark(self):
        stale = Expansion.objects.select_related('collection_version').get(id=self.release_expansion.id)
        # an export that marks the version after the request loaded it
        self.release.add_processing('export-task')
        exporting = property(lambda version: 'export-task' in (version._background_process_ids or []))  # pylint: disable=protected-access

        with patch('core.collections.views.CollectionVersionExpansionReEvaluateView.get_object', return_value=stale), \
                patch.object(Collection, 'is_exporting', exporting):
            response = self.client.post(
                self.release_expansion.url + 're-evaluate/', HTTP_AUTHORIZATION='Token ' + self.token)

        self.assertEqual(response.status_code, 409)
        self.assertFalse(Expansion.objects.get(id=stale.id).is_processing)

    def test_a_failed_export_check_takes_the_mark_off(self):
        with patch('core.collections.models.Collection.is_exporting', new_callable=PropertyMock,
                   side_effect=ConnectionError('backend down')), self.assertRaises(ConnectionError):
            self.client.post(self.release_expansion.url + 're-evaluate/', HTTP_AUTHORIZATION='Token ' + self.token)

        self.assertFalse(Expansion.objects.get(id=self.release_expansion.id).is_processing)

    @patch('core.collections.views.seed_children_to_expansion', Mock(__name__='seed_children_to_expansion'))
    def test_re_evaluate_answers_409_while_the_version_is_exporting(self):
        other = ExpansionFactory(collection_version=self.release, mnemonic='other')
        processing = []

        def is_exporting():
            processing.append(Expansion.objects.get(id=self.release_expansion.id).is_processing)
            return True

        with patch('core.collections.models.Collection.is_exporting', new_callable=PropertyMock,
                   side_effect=is_exporting):
            response = self.client.post(
                self.release_expansion.url + 're-evaluate/', HTTP_AUTHORIZATION='Token ' + self.token)
            other_response = self.client.post(other.url + 're-evaluate/', HTTP_AUTHORIZATION='Token ' + self.token)

        # the export would be written from the members before and after, and uploaded after the clean-up
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Expansion.objects.get(id=self.release_expansion.id).is_processing)
        self.assertEqual(other_response.status_code, 204)
        # marked first, so an export that starts after the check waits for the re-evaluation
        self.assertEqual(processing, [True])


@mock_aws
class ExportAfterReleaseChangeTest(OCLAPITestCase):
    """A version's export says whether it's released, and it's served whatever its date"""
    def setUp(self):
        super().setUp()
        boto3.resource('s3', region_name='us-east-1').create_bucket(Bucket='oclapi2-dev')
        self.head = UserCollectionFactory(mnemonic='coll')
        self.version = UserCollectionFactory(mnemonic='coll', user=self.head.user, version='v1')
        expansion = ExpansionFactory(collection_version=self.version)
        self.version.expansion_uri = expansion.uri
        self.version.save()
        self.token = self.head.created_by.get_token()
        patcher = patch('core.common.tasks.export_collection')
        self.export_task = patcher.start()
        self.export_task.__name__ = 'export_collection'
        self.addCleanup(patcher.stop)

    def upload_exports(self):
        """An export at the version's path, and one at the legacy path, which it also serves"""
        keys = [self.version.get_version_export_path(suffix='2026-10-01_090000.zip'),
                self.version.get_legacy_version_export_path(suffix='2026-10-01_090000.zip')]
        for key in keys:
            S3().upload(key, io.BytesIO(b'content'))
        self.assertTrue(self.version.has_export())
        return sorted(keys)

    @staticmethod
    def stored_keys():
        bucket = boto3.resource('s3', region_name='us-east-1').Bucket('oclapi2-dev')
        return sorted(obj.key for obj in bucket.objects.all())

    def stored_export_says_released(self):
        """What the one export stored says of the version's release"""
        bucket = boto3.resource('s3', region_name='us-east-1').Bucket('oclapi2-dev')
        keys = self.stored_keys()
        self.assertEqual(len(keys), 1)
        with zipfile.ZipFile(io.BytesIO(bucket.Object(keys[0]).get()['Body'].read())) as archive:
            return json.loads(archive.read('export.json'))['released']

    def assert_export_queued(self, times=1):
        self.assertEqual(self.export_task.apply_async.call_count, times)
        if times:
            self.export_task.apply_async.assert_called_with(
                (self.version.id,), queue='default', task_id=ANY, persist_args=True)

    def put_version(self, data):
        with self.captureOnCommitCallbacks(execute=True):  # the export goes once the change is saved for good
            response = self.client.put(
                self.version.uri, data, HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 200)
        return response

    def test_releasing_and_un_releasing_a_version_replace_its_export(self):
        for times, released in enumerate([True, False], start=1):
            with self.subTest(released=released):
                self.upload_exports()

                self.put_version({'released': released})

                # deleted, and a new one queued, which says so
                self.assertEqual(self.stored_keys(), [])
                self.assert_export_queued(times)

    def test_releasing_a_version_without_an_export_queues_none(self):
        self.put_version({'released': True})

        self.assert_export_queued(0)
        response = self.client.get(self.version.uri + 'export/', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 204)

    def test_releasing_a_version_deletes_the_exports_of_its_other_expansions(self):
        # it serves the export made from whichever expansion is its default, as it was then
        earlier = self.version.expansion
        self.upload_exports()
        later = ExpansionFactory(collection_version=self.version)
        Collection.objects.filter(id=self.version.id).update(expansion_uri=later.uri)
        self.version.refresh_from_db()
        self.upload_exports()

        self.put_version({'released': True})

        self.assertEqual(self.stored_keys(), [])
        self.assert_export_queued()
        Collection.objects.filter(id=self.version.id).update(expansion_uri=earlier.uri)
        self.assertFalse(Collection.objects.get(id=self.version.id).has_export())

    def test_a_release_that_also_changes_the_default_replaces_the_export_it_deletes(self):
        # the new default has no export of its own, but the one the version served is deleted
        self.upload_exports()
        later = ExpansionFactory(collection_version=self.version)

        self.put_version({'released': True, 'expansion_url': later.uri})

        self.assertEqual(self.stored_keys(), [])
        self.assert_export_queued()

    def test_an_export_written_across_a_release_and_a_new_default_is_written_again_for_it(self):
        later = ExpansionFactory(collection_version=self.version)
        read = Collection.objects.get(id=self.version.id)
        Collection.objects.filter(id=self.version.id).update(released=True, expansion_uri=later.uri)
        waited_for = []

        with patch('core.collections.models.Expansion.wait_until_processed', autospec=True,
                   side_effect=lambda expansion: waited_for.append(expansion.id)):
            write_export_file(
                read, 'collection', 'core.collections.serializers.CollectionVersionExportSerializer', Mock(), 0)

        # once the new default is built, under its key, saying it's released
        self.assertEqual(waited_for, [later.id])
        self.assertTrue(Collection.objects.get(id=self.version.id).has_export())
        self.assertTrue(self.stored_export_says_released())

    def test_an_export_written_across_a_release_to_a_default_whose_build_failed_is_not_written_again(self):
        failed = ExpansionFactory(collection_version=self.version, build_failed_at=timezone.now())

        times = self.write_export_read_before(released=True, expansion_uri=failed.uri)

        # its members may be partial; the file that says it isn't released is deleted all the same
        self.assertEqual(times, 1)
        self.assertEqual(self.stored_keys(), [])

    def test_an_export_still_out_of_date_when_written_again_is_deleted_and_not_written_a_third_time(self):
        def un_release(version):  # while the rewrite waits, the release is undone
            Collection.objects.filter(id=version.id).update(released=False)
            return True

        with patch('core.collections.models.Collection.wait_until_exportable', autospec=True,
                   side_effect=un_release):
            times = self.write_export_read_before(released=True)

        # the un-release queues its own
        self.assertEqual(times, 2)
        self.assertEqual(self.stored_keys(), [])

    def test_an_export_whose_version_is_deleted_before_it_is_written_again_stops(self):
        def delete_version(version):
            Collection.objects.filter(id=version.id).delete()

        with patch('core.common.models.ConceptContainerModel.delete_export_made_before_release_change',
                   autospec=True, side_effect=delete_version):
            times = self.write_export_read_before(released=True)

        self.assertEqual(times, 1)
        self.assertFalse(Collection.objects.filter(id=self.version.id).exists())

    def test_an_export_whose_version_is_deleted_while_its_rewrite_waits_stops(self):
        def delete_version(_expansion):  # its expansions go with it, which ends the wait
            Collection.objects.filter(id=self.version.id).delete()

        with patch('core.collections.models.Expansion.wait_until_processed', autospec=True,
                   side_effect=delete_version):
            times = self.write_export_read_before(released=True)

        self.assertEqual(times, 1)
        self.assertFalse(Collection.objects.filter(id=self.version.id).exists())

    def test_an_export_whose_version_is_deleted_while_it_first_waits_writes_nothing(self):
        def delete_version(_expansion):  # its expansions go with it, which ends the wait
            Collection.objects.filter(id=self.version.id).delete()

        with patch('core.collections.models.Expansion.wait_until_processed', autospec=True,
                   side_effect=delete_version), \
                patch('core.common.tasks.write_export_file') as write_mock:
            export_collection(self.version.id)  # pylint: disable=no-value-for-parameter

        write_mock.assert_not_called()
        self.assertFalse(Collection.objects.filter(id=self.version.id).exists())

    def test_a_release_during_an_export_deletes_its_file_and_queues_nothing_more(self):
        # the export being made writes itself again from the release
        self.upload_exports()
        self.export_task.apply_async.side_effect = AlreadyQueued('already-queued')

        with self.assertNoLogs('oclapi', level='ERROR'):
            self.put_version({'released': True})

        self.assertEqual(self.stored_keys(), [])
        self.assert_export_queued()
        self.assertFalse(Task.objects.filter(name='export_collection').exists())

    def test_an_export_that_cannot_be_looked_for_is_deleted_all_the_same(self):
        self.upload_exports()

        with patch('core.services.storages.cloud.aws.S3.has_path', side_effect=Exception('listing failed')):
            self.put_version({'released': True})

        # it can't be told whether there was one, so a new one is queued
        self.assertEqual(self.stored_keys(), [])
        self.assert_export_queued()

    def test_other_edits_keep_the_export(self):
        keys = self.upload_exports()

        for data in [{'external_id': 'EXT-1'}, {'released': False}]:
            with self.subTest(data=data):
                self.put_version(data)

                self.assertEqual(self.stored_keys(), keys)
        self.assert_export_queued(0)

    def test_an_export_the_storage_fails_to_delete_is_logged_and_the_release_stays(self):
        keys = self.upload_exports()

        with patch('core.services.storages.cloud.aws.S3.delete_objects', side_effect=Exception('storage down')), \
                self.assertLogs('oclapi', level='ERROR') as logs:
            self.put_version({'released': True})

        self.assertIn(self.version.uri, logs.output[0])
        self.version.refresh_from_db()
        self.assertTrue(self.version.released)
        self.assertEqual(self.stored_keys(), keys)
        self.assert_export_queued(0)

    def test_an_export_that_cannot_be_queued_is_logged_and_the_release_stays(self):
        self.upload_exports()
        self.export_task.apply_async.side_effect = Exception('broker down')

        with self.assertLogs('oclapi', level='ERROR') as logs:
            self.put_version({'released': True})

        self.assertIn(self.version.uri, logs.output[0])
        self.assertTrue(Collection.objects.get(id=self.version.id).released)
        self.assertEqual(self.stored_keys(), [])

    def write_export_read_before(self, released, **changes):
        """An export written from the version as it was read, with `released` saved meanwhile. How often it's written"""
        read = Collection.objects.get(id=self.version.id)
        Collection.objects.filter(id=self.version.id).update(released=released, **changes)
        with patch('core.common.utils._write_export_file', wraps=_write_export_file) as write_mock:
            write_export_file(
                read, 'collection', 'core.collections.serializers.CollectionVersionExportSerializer', Mock(), 0)
        return write_mock.call_count

    def test_an_export_written_across_a_release_is_written_again_from_the_release(self):
        self.write_export_read_before(released=True)

        self.assertTrue(self.stored_export_says_released())

    def test_an_export_written_across_a_release_is_deleted_before_its_url_is_made(self):
        with patch('core.services.storages.cloud.aws.S3.url_for', side_effect=Exception('signing failed')), \
                self.assertRaises(Exception):
            self.write_export_read_before(released=True)

        # the first one went before its URL was asked for; the second, written from the release, stays
        self.assertTrue(self.stored_export_says_released())

    def test_a_release_whose_save_fails_after_writing_still_replaces_its_export(self):
        # as when the URL registry's enqueue, which the save runs at once outside a transaction, fails
        self.upload_exports()
        self.client.raise_request_exception = False

        with patch('core.collections.models.Collection.resolve_url_registry_entries_later',
                   side_effect=Exception('broker down')), self.captureOnCommitCallbacks(execute=True):
            response = self.client.put(
                self.version.uri, {'released': True, 'canonical_url': 'https://example.org/ValueSet/new'},
                HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 500)
        self.assertTrue(Collection.objects.get(id=self.version.id).released)
        self.assertEqual(self.stored_keys(), [])
        self.assert_export_queued()

    def test_a_release_whose_save_fails_before_writing_keeps_the_export(self):
        keys = self.upload_exports()

        with patch('core.collections.models.Collection.save', side_effect=IntegrityError('refused')), \
                self.captureOnCommitCallbacks(execute=True):
            response = self.client.put(
                self.version.uri, {'released': True}, HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Collection.objects.get(id=self.version.id).released)
        self.assertEqual(self.stored_keys(), keys)
        self.assert_export_queued(0)

    def test_an_export_written_without_a_release_change_is_kept(self):
        self.write_export_read_before(released=False)

        self.assertFalse(self.stored_export_says_released())
        self.assertTrue(self.version.has_export())
