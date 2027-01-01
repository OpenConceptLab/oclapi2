import csv
import io
import json
import threading
import uuid
import zipfile
from unittest.mock import patch, Mock

import factory
import fakeredis
import numpy

from celery.states import PENDING
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.db import connection
from django.db.models import F
from django.test import override_settings, tag
from django.test.utils import CaptureQueriesContext
from mock import ANY
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from core.bundles.models import Bundle
from core.capabilities.constants import CLONE_RESOURCES_PER_CALL_CAPABILITY_ID
from core.capabilities.exceptions import CapabilityExceeded
from core.capabilities.policy import GroupLimitPolicy
from core.capabilities.tests.tests import OwnerRecordingPolicy
from core.capacity.config import clear_cache, save_config
from core.capacity.constants import HEADER_DECISION
from core.capacity.limiter import RedisLanes
from core.sources.models import CloneLimitExceeded
from core.collections.models import Collection, CollectionReference
from core.collections.views import CollectionVersionResourceRetrieveView
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory, UserCollectionFactory
from core.common.constants import ACCESS_TYPE_NONE, OPENMRS_VALIDATION_SCHEMA, HEAD
from core.common.mixins import FACETS_CACHE_SUFFIX
from core.common.search import Reranker, RerankerUnavailable
from core.common.tests import OCLAPITestCase, PREVIEW_GROUP_NAME
from core.concepts.constants import CONCEPT_HARD_DELETE_REQUIRES_HEAD_ONLY, HEADER_RERANKED
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.search import ConceptFuzzySearch
from core.concepts.serializers import ConceptListSerializer, ConceptDetailSerializer, ConceptAbstractSerializer
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory, ConceptDescriptionFactory, \
    release_with_a_link_to_an_older_row
from core.concepts.views import MetadataToConceptsListView
from core.integration_tests.test_utils import SourceChildListQueryCountMixin
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.orgs.models import Organization
from core.orgs.tests.factories import OrganizationFactory
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.tasks.models import Task
from core.users.constants import CORE_USER_GROUP
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory


class ConceptRetrieveUpdateDestroyViewTest(OCLAPITestCase):
    def setUp(self):
        self.organization = Organization.objects.first()
        self.user = UserProfile.objects.filter(is_superuser=True).first()
        self.token = self.user.get_token()
        self.source = OrganizationSourceFactory(organization=self.organization)
        self.concept_payload = {
            'datatype': 'Coded',
            'concept_class': 'Procedure',
            'extras': {'foo': 'bar'},
            'descriptions': [{
                'locale': 'en', 'locale_preferred': True, 'description': 'c1 desc', 'description_type': 'None'
            }],
            'external_id': '',
            'id': 'c1',
            'names': [{
                'locale': 'en', 'locale_preferred': True, 'name': 'c1 name', 'name_type': 'Fully Specified'
            }]
        }

    def test_get_200(self):
        response = self.client.get(
            self.source.concepts_url,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        ConceptFactory(parent=self.source)

        response = self.client.get(
            self.source.concepts_url,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

    def test_post_201(self):
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/"

        response = self.client.post(
            concepts_url,
            self.concept_payload,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertListEqual(
            sorted(list(response.data.keys())),
            sorted([
                'uuid',
                'id',
                'external_id',
                'concept_class',
                'datatype',
                'url',
                'retired',
                'source',
                'owner',
                'owner_type',
                'owner_url',
                'display_name',
                'display_locale',
                'names',
                'descriptions',
                'created_on',
                'updated_on',
                'versions_url',
                'version',
                'extras',
                'type',
                'update_comment',
                'retire_reason',
                'version_url',
                'updated_by',
                'created_by',
                'public_can_view',
                'checksums',
                'property',
                'versioned_object_id',
                'latest_source_version'
            ])
        )

        concept = Concept.objects.first()
        latest_version = Concept.objects.last()

        self.assertFalse(latest_version.is_versioned_object)
        self.assertTrue(latest_version.is_latest_version)

        self.assertTrue(concept.is_versioned_object)
        self.assertFalse(concept.is_latest_version)

        self.assertEqual(concept.versions.count(), 1)
        self.assertEqual(response.data['uuid'], str(concept.id))
        self.assertEqual(response.data['datatype'], 'Coded')
        self.assertEqual(response.data['concept_class'], 'Procedure')
        self.assertEqual(response.data['url'], concept.uri)
        self.assertFalse(response.data['retired'])
        self.assertEqual(response.data['source'], self.source.mnemonic)
        self.assertEqual(response.data['owner'], self.organization.mnemonic)
        self.assertEqual(response.data['owner_type'], "Organization")
        self.assertEqual(response.data['owner_url'], self.organization.uri)
        self.assertEqual(response.data['display_name'], 'c1 name')
        self.assertEqual(response.data['display_locale'], 'en')
        self.assertEqual(response.data['versions_url'], concept.uri + 'versions/')
        self.assertEqual(response.data['version'], str(concept.id))
        self.assertEqual(response.data['extras'], {'foo': 'bar'})
        self.assertEqual(response.data['type'], 'Concept')
        self.assertEqual(response.data['version_url'], latest_version.uri)

        response = self.client.post(
            concepts_url,
            self.concept_payload,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'__all__': ['Concept ID must be unique within a source.']})

    def test_post_201_with_mappings(self):
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/"
        random_concept = ConceptFactory()

        mappings = [
            # 1 to target concept that doesnt exists with __parent_concept as substitution
            {
                'from_concept': '__parent_concept',
                'to_concept_url': '/orgs/random-org/sources/random-source/concepts/target-concept/',
                'map_type': 'Same As'
            },
            # 2 to target concept that doesnt exists with parent concept as direct url
            {
                'from_concept_url': concepts_url + 'c1/',
                'to_concept_url': '/orgs/random-org/sources/random-source/concepts/target-concept/',
                'map_type': 'BROADER-THAN'
            },
            # 3 to target concept that exists
            {
                'from_concept_url': concepts_url + 'c1/',
                'to_concept_url': random_concept.url,
                'map_type': 'NARROWER-THAN'
            },
            # 4 self mapping without from_concept
            {
                'to_concept_url': concepts_url + 'c1/',
                'map_type': 'Same As'
            },
        ]

        response = self.client.post(
            concepts_url,
            {**self.concept_payload, 'mappings': mappings},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertListEqual(
            sorted(list(response.data.keys())),
            sorted([
                'uuid',
                'id',
                'external_id',
                'concept_class',
                'datatype',
                'url',
                'retired',
                'source',
                'owner',
                'owner_type',
                'owner_url',
                'display_name',
                'display_locale',
                'names',
                'descriptions',
                'created_on',
                'updated_on',
                'versions_url',
                'version',
                'extras',
                'type',
                'update_comment',
                'retire_reason',
                'version_url',
                'updated_by',
                'created_by',
                'public_can_view',
                'checksums',
                'property',
                'versioned_object_id',
                'latest_source_version'
            ])
        )

        concept = Concept.objects.filter(mnemonic='c1').first().versioned_object
        latest_version = concept.get_latest_version()

        self.assertFalse(latest_version.is_versioned_object)
        self.assertTrue(latest_version.is_latest_version)

        self.assertTrue(concept.is_versioned_object)
        self.assertFalse(concept.is_latest_version)

        self.assertEqual(concept.versions.count(), 1)
        self.assertEqual(response.data['uuid'], str(concept.id))
        self.assertEqual(response.data['datatype'], 'Coded')
        self.assertEqual(response.data['concept_class'], 'Procedure')
        self.assertEqual(response.data['url'], concept.uri)
        self.assertFalse(response.data['retired'])
        self.assertEqual(response.data['source'], self.source.mnemonic)
        self.assertEqual(response.data['owner'], self.organization.mnemonic)
        self.assertEqual(response.data['owner_type'], "Organization")
        self.assertEqual(response.data['owner_url'], self.organization.uri)
        self.assertEqual(response.data['display_name'], 'c1 name')
        self.assertEqual(response.data['display_locale'], 'en')
        self.assertEqual(response.data['versions_url'], concept.uri + 'versions/')
        self.assertEqual(response.data['version'], str(concept.id))
        self.assertEqual(response.data['extras'], {'foo': 'bar'})
        self.assertEqual(response.data['type'], 'Concept')
        self.assertEqual(response.data['version_url'], latest_version.uri)
        self.assertEqual(latest_version.get_bidirectional_mappings().count(), 4)
        self.assertEqual(concept.get_bidirectional_mappings().count(), 4)
        self.assertEqual(concept.parent.get_mappings_queryset().count(), 4)
        self.assertEqual(self.source.get_mappings_queryset().count(), 4)

    def get_rows_of_another_source(self):
        """Signs in a member of the organization. Returns a mapping of a private source they can't open, and its rows"""
        self.user = UserProfileFactory()
        self.organization.members.add(self.user)
        self.token = self.user.get_token()
        source = UserSourceFactory(user=UserProfileFactory(), public_access=ACCESS_TYPE_NONE)
        mapping = MappingFactory(
            parent=source, from_concept=ConceptFactory(parent=source), public_access=ACCESS_TYPE_NONE
        ).versioned_object
        self.assertEqual(Mapping.create_new_version_for(
            mapping.clone(), {'map_type': 'BROADER-THAN'}, source.user), {})
        response = self.client.get(mapping.uri, HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 403)
        return mapping, lambda: list(Mapping.objects.filter(
            versioned_object_id=mapping.id).order_by('id').values())

    def send_with_mappings(self, method, url, mappings, **fields):
        return getattr(self.client, method)(
            url, {**self.concept_payload, 'update_comment': 'with a mapping', 'mappings': mappings, **fields},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')

    def test_mappings_of_a_concept_take_only_their_own_fields(self):  # pylint: disable=too-many-locals
        """What picks a row isn't taken from the caller: a mapping made inside a concept is always a new one."""
        url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/"
        target = ConceptFactory(parent=self.source)
        other_mapping, get_other_rows = self.get_rows_of_another_source()
        other_rows = get_other_rows()
        self.assertEqual(len(other_rows), 3)
        latest = other_mapping.get_latest_version()
        row_fields = [
            {'pk': other_mapping.id}, {'pk': latest.id}, {'pk': other_mapping.id, 'id': ''}, {'uuid': other_mapping.id},
            {'versioned_object_id': other_mapping.id}, {'versioned_object': other_mapping.id},
            {'latest_version_id': latest.id}, {'parent_id': other_mapping.parent_id},
            {'parent': other_mapping.parent_id}, {'to_concept_id': other_mapping.from_concept_id},
            {'to_source_id': other_mapping.parent_id}, {'created_by_id': other_mapping.created_by_id},
        ]
        for method in ('post', 'put', 'patch'):
            for index, fields in enumerate(row_fields):
                with self.subTest(method=method, fields=list(fields)):
                    mnemonic = f'{method}-{index}'
                    concept_url = url
                    if method != 'post':
                        ConceptFactory(parent=self.source, mnemonic=mnemonic)
                        concept_url = f'{url}{mnemonic}/'
                    made_before = self.source.mappings_set.filter(id=F('versioned_object_id')).count()

                    response = self.send_with_mappings(
                        method, concept_url, [{'map_type': 'Same As', 'to_concept_url': target.url, **fields}],
                        id=mnemonic)

                    self.assertEqual(response.status_code, 201 if method == 'post' else 200, response.data)
                    self.assertEqual(get_other_rows(), other_rows)
                    concept = Concept.objects.get(
                        mnemonic=mnemonic, parent=self.source, id=F('versioned_object_id'))
                    made = self.source.mappings_set.filter(id=F('versioned_object_id'))
                    self.assertEqual(made.count(), made_before + 1)
                    made = made.get(from_concept=concept)
                    self.assertEqual(made.to_concept_id, target.id)
                    self.assertEqual(made.created_by.username, self.user.username)

    def test_mappings_of_a_concept_that_fail_delete_only_what_they_made(self):
        url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/"
        existing = MappingFactory(parent=self.source, from_concept=ConceptFactory(parent=self.source)).versioned_object
        other_mapping, get_other_rows = self.get_rows_of_another_source()
        other_rows = get_other_rows()
        ConceptFactory(parent=self.source, mnemonic='c2')
        rows = set(Mapping.objects.values_list('id', flat=True))
        failing = [
            {'pk': other_mapping.id},  # no map type
            {'pk': other_mapping.id, 'map_type': 'Same As', 'mnemonic': existing.mnemonic},  # an id in use
            {'pk': other_mapping.id, 'map_type': 'Same As', 'to_concept': other_mapping.from_concept_id},
        ]
        for method, concept_url, mnemonic in (('post', url, 'c1'), ('put', url + 'c2/', 'c2')):
            for mapping in failing:
                with self.subTest(method=method, mapping=list(mapping)):
                    response = self.send_with_mappings(
                        method, concept_url,
                        [{'map_type': 'Same As', 'to_concept_url': existing.from_concept.url}, mapping], id=mnemonic)

                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertEqual(get_other_rows(), other_rows)
                    self.assertEqual(set(Mapping.objects.values_list('id', flat=True)), rows)
        self.assertFalse(Concept.objects.filter(mnemonic='c1').exists())

    def test_mappings_of_a_concept_update_and_retire_only_its_own(self):
        concept = ConceptFactory(parent=self.source)
        sibling_mapping = MappingFactory(
            parent=self.source, from_concept=ConceptFactory(parent=self.source)).versioned_object
        other_mapping, get_other_rows = self.get_rows_of_another_source()
        other_rows = get_other_rows()
        for mapping in (sibling_mapping, other_mapping):
            for mapping_id in (mapping.mnemonic, mapping.id):
                for action in ({'action': '__delete'}, {'map_type': 'NARROWER-THAN'}):
                    with self.subTest(mapping=mapping.uri, mapping_id=mapping_id, action=action):
                        response = self.send_with_mappings(
                            'put', concept.uri, [{'id': mapping_id, 'pk': mapping.id, **action}])

                        self.assertEqual(response.status_code, 400, response.data)
                        self.assertEqual(get_other_rows(), other_rows)
                        sibling_mapping.refresh_from_db()
                        self.assertFalse(sibling_mapping.retired)
                        self.assertEqual(sibling_mapping.versions.count(), 1)

    def test_post_400_with_mappings_everything_or_nothing(self):
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/"
        random_concept = ConceptFactory()

        mappings = [
            # 1 to target concept that doesnt exists with __parent_concept as substitution
            {
                'to_concept_url': '/orgs/random-org/sources/random-source/concepts/target-concept/',
                'map_type': 'Same As'
            },
            # 2 to target concept that doesnt exists with parent concept as direct url -- must fail for duplicate
            {
                'from_concept_url': concepts_url + 'c1/',
                'to_concept_url': '/orgs/random-org/sources/random-source/concepts/target-concept/',
                'map_type': 'Same As'
            },
            # 3 to target concept that exists
            {
                'from_concept_url': concepts_url + 'c1/',
                'to_concept_url': random_concept.url,
                'map_type': 'NARROWER-THAN'
            },
            # 4 parent concept not involved - must pass and from_concept_url is ignored and set to parent concept url
            {
                'from_concept_url': concepts_url + 'c2/',
                'to_concept_url': random_concept.url,
                'map_type': 'Same-As'
            },
            # 5 parent concept not involved - must fail for parent concept not from concept
            {
                'from_concept_url': random_concept.url,
                'to_concept_url': concepts_url + 'c1/',
                'map_type': 'Same-As'
            },
        ]

        response = self.client.post(
            concepts_url,
            {**self.concept_payload, 'mappings': mappings},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {
                'mappings': [
                    {
                        **mappings[1],
                        'errors': {
                            '__all__': ['Parent, map_type, from_concept, to_source, to_concept_code must be unique.']
                        }
                    }
                ]
            }
        )
        self.assertFalse(Concept.objects.filter(mnemonic='c1').exists())
        self.assertFalse(self.source.get_concepts_queryset().exists())
        self.assertFalse(self.source.get_mappings_queryset().exists())
        self.assertEqual(Mapping.objects.count(), 0)

    def test_post_400(self):
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/"

        response = self.client.post(
            concepts_url,
            {**self.concept_payload.copy(), 'datatype': ''},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertListEqual(
            list(response.data.keys()),
            ['datatype']
        )

    def test_put_200(self):  # pylint: disable=too-many-statements
        concept = ConceptFactory(parent=self.source)
        self.assertEqual(concept.versions.count(), 1)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.put(
            concepts_url,
            {**self.concept_payload, 'datatype': 'None', 'update_comment': 'Updated datatype'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertListEqual(
            sorted(list(response.data.keys())),
            sorted(['uuid',
                    'id',
                    'external_id',
                    'concept_class',
                    'datatype',
                    'url',
                    'retired',
                    'source',
                    'owner',
                    'owner_type',
                    'owner_url',
                    'display_name',
                    'display_locale',
                    'names',
                    'descriptions',
                    'created_on',
                    'updated_on',
                    'versions_url',
                    'version',
                    'extras',
                    'type',
                    'update_comment',
                    'retire_reason',
                    'version_url',
                    'updated_by',
                    'created_by',
                    'public_can_view',
                    'checksums',
                    'property',
                    'latest_source_version',
                    'versioned_object_id'])
        )

        version = Concept.objects.last()
        concept.refresh_from_db()

        self.assertFalse(version.is_versioned_object)
        self.assertTrue(version.is_latest_version)
        self.assertEqual(version.versions.count(), 2)
        self.assertEqual(response.data['uuid'], str(version.id))
        self.assertEqual(response.data['datatype'], 'None')
        self.assertEqual(response.data['update_comment'], 'Updated datatype')
        self.assertEqual(response.data['concept_class'], 'Procedure')
        self.assertEqual(response.data['url'], concept.uri)
        self.assertEqual(response.data['url'], version.versioned_object.uri)
        self.assertEqual(response.data['version_url'], version.uri)
        self.assertFalse(response.data['retired'])
        self.assertEqual(response.data['source'], self.source.mnemonic)
        self.assertEqual(response.data['owner'], self.organization.mnemonic)
        self.assertEqual(response.data['owner_type'], "Organization")
        self.assertEqual(response.data['owner_url'], self.organization.uri)
        self.assertEqual(response.data['display_name'], 'c1 name')
        self.assertEqual(response.data['display_locale'], 'en')
        self.assertEqual(response.data['versions_url'], concept.uri + 'versions/')
        self.assertEqual(response.data['version'], str(version.id))
        self.assertEqual(response.data['extras'], {'foo': 'bar'})
        self.assertEqual(response.data['type'], 'Concept')
        self.assertEqual(response.data['version_url'], version.uri)
        self.assertTrue(concept.is_versioned_object)
        self.assertEqual(concept.datatype, "None")

        response = self.client.put(
            concepts_url,
            {**self.concept_payload, 'datatype': 'None', 'update_comment': 'Updated Nothing'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 208)
        self.assertEqual(
            response.data,
            {
                '__all__': ['No changes detected. Standard checksum is same as last version.']
            }
        )

        response = self.client.put(
            concepts_url,
            {'datatype': 'N/A', 'update_comment': 'Updated datatype only'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'names': ['A concept must have at least one name']})

        response = self.client.patch(
            concepts_url,
            {'datatype': 'N/A', 'update_comment': 'Updated datatype only'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertListEqual(
            sorted(list(response.data.keys())),
            sorted(['uuid',
                    'id',
                    'external_id',
                    'concept_class',
                    'datatype',
                    'url',
                    'retired',
                    'source',
                    'owner',
                    'owner_type',
                    'owner_url',
                    'display_name',
                    'display_locale',
                    'names',
                    'descriptions',
                    'created_on',
                    'updated_on',
                    'versions_url',
                    'version',
                    'extras',
                    'type',
                    'update_comment',
                    'retire_reason',
                    'version_url',
                    'updated_by',
                    'created_by',
                    'public_can_view',
                    'checksums',
                    'property',
                    'latest_source_version',
                    'versioned_object_id'])
        )
        version = Concept.objects.last()
        prev_version = version.prev_version
        concept.refresh_from_db()

        self.assertFalse(version.is_versioned_object)
        self.assertTrue(version.is_latest_version)
        self.assertEqual(version.versions.count(), 3)
        self.assertEqual(response.data['uuid'], str(version.id))
        self.assertEqual(response.data['datatype'], 'N/A')
        self.assertEqual(response.data['update_comment'], 'Updated datatype only')
        self.assertEqual(response.data['concept_class'], prev_version.concept_class)
        self.assertEqual(response.data['url'], concept.uri)
        self.assertEqual(response.data['url'], version.versioned_object.uri)
        self.assertEqual(response.data['version_url'], version.uri)
        self.assertFalse(response.data['retired'])
        self.assertEqual(response.data['source'], self.source.mnemonic)
        self.assertEqual(response.data['owner'], self.organization.mnemonic)
        self.assertEqual(response.data['owner_type'], "Organization")
        self.assertEqual(response.data['owner_url'], self.organization.uri)
        self.assertEqual(response.data['display_name'], prev_version.display_name)
        self.assertEqual(concept.datatype, "N/A")

    def test_put_200_with_mappings(self):  # pylint: disable=too-many-statements
        concept = ConceptFactory(parent=self.source, datatype="N/A")
        self.assertEqual(concept.versions.count(), 1)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"
        random_concept = ConceptFactory()

        mappings = [
            {
                'from_concept': '__parent_concept',
                'to_concept_url': '/orgs/random-org/sources/random-source/concepts/target-concept/',
                'map_type': 'Same As'
            },
            {
                'from_concept_url': concepts_url,
                'to_concept_url': '/orgs/random-org/sources/random-source/concepts/target-concept/',
                'map_type': 'BROADER-THAN'
            },
            {
                'from_concept_url': concepts_url,
                'to_concept_url': random_concept.url,
                'map_type': 'NARROWER-THAN'
            },
            {
                'to_concept_url': concepts_url,
                'map_type': 'Same As'
            },
        ]

        response = self.client.put(
            concepts_url,
            {
                **self.concept_payload,
                'datatype': 'None', 'update_comment': 'Updated datatype', 'mappings': mappings
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertListEqual(
            sorted(list(response.data.keys())),
            sorted(['uuid',
                    'id',
                    'external_id',
                    'concept_class',
                    'datatype',
                    'url',
                    'retired',
                    'source',
                    'owner',
                    'owner_type',
                    'owner_url',
                    'display_name',
                    'display_locale',
                    'names',
                    'descriptions',
                    'created_on',
                    'updated_on',
                    'versions_url',
                    'version',
                    'extras',
                    'type',
                    'update_comment',
                    'retire_reason',
                    'version_url',
                    'updated_by',
                    'created_by',
                    'public_can_view',
                    'checksums',
                    'property',
                    'latest_source_version',
                    'versioned_object_id'])
        )
        concept.refresh_from_db()
        latest_version = concept.get_latest_version()
        self.assertEqual(concept.datatype, 'None')
        self.assertEqual(latest_version.datatype, 'None')
        self.assertEqual(latest_version.prev_version.datatype, 'N/A')
        self.assertEqual(latest_version.get_bidirectional_mappings().count(), 4)
        self.assertEqual(concept.get_bidirectional_mappings().count(), 4)
        self.assertEqual(concept.parent.get_mappings_queryset().count(), 4)
        self.assertEqual(self.source.get_mappings_queryset().count(), 4)

    def test_put_200_with_mappings_upsert_and_delete(self):
        concept = ConceptFactory(parent=self.source)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"
        update_target = ConceptFactory(parent=self.source)
        update_target_new = ConceptFactory(parent=self.source)
        delete_target = ConceptFactory(parent=self.source)
        new_target = ConceptFactory(parent=self.source)

        mapping_to_update = MappingFactory(
            parent=self.source, from_concept=concept, to_concept=update_target, map_type='Same As'
        ).versioned_object
        mapping_to_delete = MappingFactory(
            parent=self.source, from_concept=concept, to_concept=delete_target, map_type='BROADER-THAN'
        ).versioned_object

        response = self.client.put(
            concepts_url,
            {
                **self.concept_payload,
                'datatype': 'None',
                'update_comment': 'Updated concept with mapping operations',
                'mappings': [
                    {
                        'id': mapping_to_update.mnemonic,
                        'map_type': 'NARROWER-THAN',
                        'update_comment': 'updated map type',
                        'to_concept_url': update_target_new.url
                    },
                    {
                        'to_concept_url': new_target.url,
                        'map_type': 'Same As'
                    },
                    {
                        'id': mapping_to_delete.mnemonic,
                        'action': '__delete',
                        'update_comment': 'Deleted from concept update'
                    }
                ]
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        mapping_to_update.refresh_from_db()
        mapping_to_delete.refresh_from_db()
        concept.refresh_from_db()
        self.assertEqual(mapping_to_update.map_type, 'NARROWER-THAN')
        self.assertEqual(mapping_to_update.to_concept_id, update_target_new.id)
        self.assertEqual(mapping_to_update.versions.count(), 2)
        self.assertTrue(mapping_to_delete.retired)
        self.assertTrue(mapping_to_delete.get_latest_version().retired)
        self.assertFalse(mapping_to_delete.get_latest_version().prev_version.retired)
        self.assertEqual(mapping_to_delete.versions.count(), 2)
        self.assertTrue(
            concept.get_unidirectional_mappings().filter(
                to_concept_id=new_target.id,
                map_type='Same As',
                retired=False
            ).exists()
        )
        self.assertEqual(concept.get_unidirectional_mappings().filter(retired=False).count(), 2)

    def test_patch_200_with_mappings_only_upsert_and_delete(self):
        concept = ConceptFactory(
            parent=self.source,
            names=[ConceptNameFactory.build(locale='en', locale_preferred=True)]
        )
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"
        update_target = ConceptFactory(parent=self.source)
        update_target_new = ConceptFactory(parent=self.source)
        delete_target = ConceptFactory(parent=self.source)
        new_target = ConceptFactory(parent=self.source)

        mapping_to_update = MappingFactory(
            parent=self.source, from_concept=concept, to_concept=update_target, map_type='Same As'
        ).versioned_object
        mapping_to_delete = MappingFactory(
            parent=self.source, from_concept=concept, to_concept=delete_target, map_type='BROADER-THAN'
        ).versioned_object

        initial_versions_count = concept.versions.count()

        response = self.client.patch(
            concepts_url,
            {
                'mappings': [
                    {
                        'id': mapping_to_update.mnemonic,
                        'map_type': 'NARROWER-THAN',
                        'update_comment': 'updated map type',
                        'to_concept_url': update_target_new.url
                    },
                    {
                        'to_concept_url': new_target.url,
                        'map_type': 'Same As'
                    },
                    {
                        'id': mapping_to_delete.mnemonic,
                        'action': '__delete',
                        'update_comment': 'Deleted from concept patch'
                    }
                ]
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)
        mapping_to_update.refresh_from_db()
        mapping_to_delete.refresh_from_db()
        concept.refresh_from_db()

        self.assertEqual(mapping_to_update.map_type, 'NARROWER-THAN')
        self.assertEqual(mapping_to_update.to_concept_id, update_target_new.id)
        self.assertEqual(mapping_to_update.versions.count(), 2)
        self.assertTrue(mapping_to_delete.retired)
        self.assertEqual(concept.versions.count(), initial_versions_count + 1)
        self.assertTrue(
            concept.get_unidirectional_mappings().filter(
                to_concept_id=new_target.id,
                map_type='Same As',
                retired=False
            ).exists()
        )
        self.assertEqual(concept.get_unidirectional_mappings().filter(retired=False).count(), 2)

    def test_put_400_with_mappings_everything_or_nothing(self):
        concept = ConceptFactory(parent=self.source)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"
        existing_target = ConceptFactory(parent=self.source)
        new_target = ConceptFactory(parent=self.source)
        existing_mapping = MappingFactory(
            parent=self.source, from_concept=concept, to_concept=existing_target, map_type='Same As'
        ).versioned_object

        initial_versions_count = concept.versions.count()
        initial_datatype = concept.datatype
        initial_active_mappings_count = concept.get_bidirectional_mappings().filter(retired=False).count()

        response = self.client.put(
            concepts_url,
            {
                **self.concept_payload,
                'datatype': 'None',
                'update_comment': 'Should fail and rollback all',
                'mappings': [
                    {
                        'id': existing_mapping.mnemonic,
                        'to_concept_url': new_target.url,
                        'map_type': 'NARROWER-THAN'
                    },
                    {
                        'action': '__delete'
                    }
                ]
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('mappings', response.data)

        concept.refresh_from_db()
        existing_mapping.refresh_from_db()
        self.assertEqual(concept.versions.count(), initial_versions_count)
        self.assertEqual(concept.datatype, initial_datatype)
        self.assertEqual(existing_mapping.to_concept_id, existing_target.id)
        self.assertEqual(existing_mapping.map_type, 'Same As')
        self.assertFalse(existing_mapping.retired)
        self.assertEqual(
            concept.get_bidirectional_mappings().filter(retired=False).count(),
            initial_active_mappings_count
        )

    def test_put_400_with_mappings_leaves_the_others_as_they_were(self):
        concept = ConceptFactory(parent=self.source)
        mapping = MappingFactory(
            parent=self.source, from_concept=concept, to_concept=ConceptFactory(parent=self.source)).versioned_object
        self.source.update_mappings_count()

        def state():
            self.source.refresh_from_db()
            return [
                list(rows.order_by('id').values_list('id', 'is_latest_version', 'retired'))
                for rows in (Concept.objects.filter(versioned_object_id=concept.id), self.source.mappings_set)
            ], self.source.active_mappings

        before = state()
        new = {'to_concept_url': '/orgs/a/sources/b/concepts/c/', 'map_type': 'Same As'}
        retired = {'id': mapping.mnemonic, 'action': '__delete'}
        for mappings in (
                [new, retired, {'action': '__delete'}], [retired, new, {'action': '__delete'}],
                [new, retired, 'text'], [new, retired, ['text']]
        ):
            with self.subTest(mappings=mappings):
                response = self.client.put(
                    concept.uri,
                    {**self.concept_payload, 'mappings': mappings},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn('mappings', response.data)
                self.assertEqual(state(), before)

    def test_put_200_openmrs_schema(self):  # pylint: disable=too-many-statements
        self.create_lookup_concept_classes()
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        name = ConceptNameFactory.build(locale='fr')
        concept = ConceptFactory(parent=source, names=[name])
        self.assertEqual(concept.versions.count(), 1)
        response = self.client.put(
            concept.uri,
            {**self.concept_payload, 'datatype': 'None', 'update_comment': 'Updated datatype'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertListEqual(
            sorted(list(response.data.keys())),
            sorted(['uuid',
                    'id',
                    'external_id',
                    'concept_class',
                    'datatype',
                    'url',
                    'retired',
                    'source',
                    'owner',
                    'owner_type',
                    'owner_url',
                    'display_name',
                    'display_locale',
                    'names',
                    'descriptions',
                    'created_on',
                    'updated_on',
                    'versions_url',
                    'version',
                    'extras',
                    'type',
                    'update_comment',
                    'retire_reason',
                    'version_url',
                    'updated_by',
                    'created_by',
                    'public_can_view',
                    'checksums',
                    'property',
                    'latest_source_version',
                    'versioned_object_id'])
        )

        names = response.data['names']

        version = Concept.objects.last()
        concept.refresh_from_db()

        self.assertFalse(version.is_versioned_object)
        self.assertTrue(version.is_latest_version)
        self.assertEqual(version.versions.count(), 2)
        self.assertEqual(response.data['uuid'], str(version.id))
        self.assertEqual(response.data['datatype'], 'None')
        self.assertEqual(response.data['update_comment'], 'Updated datatype')
        self.assertEqual(response.data['concept_class'], 'Procedure')
        self.assertEqual(response.data['url'], concept.uri)
        self.assertEqual(response.data['url'], version.versioned_object.uri)
        self.assertEqual(response.data['version_url'], version.uri)
        self.assertFalse(response.data['retired'])
        self.assertEqual(response.data['source'], source.mnemonic)
        self.assertEqual(response.data['owner'], source.organization.mnemonic)
        self.assertEqual(response.data['owner_type'], "Organization")
        self.assertEqual(response.data['owner_url'], source.organization.uri)
        self.assertEqual(response.data['display_name'], 'c1 name')
        self.assertEqual(response.data['display_locale'], 'en')
        self.assertEqual(response.data['versions_url'], concept.uri + 'versions/')
        self.assertEqual(response.data['version'], str(version.id))
        self.assertEqual(response.data['extras'], {'foo': 'bar'})
        self.assertEqual(response.data['type'], 'Concept')
        self.assertEqual(response.data['version_url'], version.uri)
        self.assertTrue(concept.is_versioned_object)
        self.assertEqual(concept.datatype, "None")

        # same names in update
        names[0]['uuid'] = str(name.id)
        [name.pop('type', None) for name in names]  # pylint: disable=expression-not-assigned
        response = self.client.put(
            concept.uri,
            {**self.concept_payload, 'names': names, 'datatype': 'Numeric', 'update_comment': 'Updated datatype'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)

        concept.refresh_from_db()
        self.assertEqual(concept.datatype, "Numeric")
        self.assertEqual(concept.names.count(), 1)

        latest_version = concept.get_latest_version()
        prev_version = latest_version.prev_version
        self.assertEqual(latest_version.names.count(), 1)
        self.assertEqual(prev_version.names.count(), 1)
        self.assertEqual(prev_version.names.first().name, latest_version.names.first().name)
        self.assertEqual(prev_version.names.first().locale, latest_version.names.first().locale)

    def test_put_400(self):
        concept = ConceptFactory(parent=self.source)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.put(
            concepts_url,
            {**self.concept_payload, 'concept_class': '', 'update_comment': 'Updated concept_class'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(list(response.data.keys()), ['concept_class'])

    # `parent_concept_urls` is only serialized on reads when asked for, so GETs below carry the
    # query param. Writes must not need it - the payload alone has to drive the hierarchy.
    PARENT_CONCEPT_URLS_PARAM = '?includeParentConceptURLs=true'

    def _concept_with_parent(self, mnemonic='child'):
        """Create a child concept under a parent the way the model supports it."""
        parent_concept = ConceptFactory(
            parent=self.source, names=[ConceptNameFactory.build(locale='en', locale_preferred=True)])
        child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': mnemonic,
            'parent': self.source,
            'names': [ConceptNameFactory.build(locale='en', locale_preferred=True)],
            'parent_concept_urls': [parent_concept.uri]
        }, self.user)
        self.assertEqual(child_concept.errors, {})
        self.assertEqual(child_concept.parent_concept_urls, [parent_concept.uri])
        return parent_concept, child_concept

    def test_post_201_with_parent_concept_urls(self):
        parent_concept = ConceptFactory(parent=self.source)
        another_parent_concept = ConceptFactory(parent=self.source)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/"
        expected_parents = sorted([parent_concept.uri, another_parent_concept.uri])

        response = self.client.post(
            concepts_url,
            {**self.concept_payload, 'parent_concept_urls': [parent_concept.uri, another_parent_concept.uri]},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn('parent_concept_urls', response.data)

        concept = Concept.objects.filter(mnemonic='c1', id=F('versioned_object_id')).first()
        self.assertEqual(sorted(concept.parent_concept_urls), expected_parents)
        self.assertEqual(sorted(concept.get_latest_version().parent_concept_urls), expected_parents)

        response = self.client.get(
            concept.uri + self.PARENT_CONCEPT_URLS_PARAM,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(sorted(response.data['parent_concept_urls']), expected_parents)

    def test_post_201_without_parent_concept_urls(self):
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/"

        response = self.client.post(
            concepts_url,
            self.concept_payload,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201, response.data)
        concept = Concept.objects.filter(mnemonic='c1', id=F('versioned_object_id')).first()
        self.assertEqual(concept.parent_concept_urls, [])

    def test_put_200_with_parent_concept_urls(self):
        _, concept = self._concept_with_parent()
        new_parent_concept = ConceptFactory(parent=self.source)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.put(
            concepts_url,
            {
                **self.concept_payload,
                'id': concept.mnemonic,
                'update_comment': 'Updated parents',
                'parent_concept_urls': [new_parent_concept.uri]
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)

        concept.refresh_from_db()
        self.assertEqual(concept.parent_concept_urls, [new_parent_concept.uri])
        self.assertEqual(concept.get_latest_version().parent_concept_urls, [new_parent_concept.uri])

    def test_put_200_removes_parent_concept_urls(self):
        _, concept = self._concept_with_parent()
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.put(
            concepts_url,
            {
                **self.concept_payload,
                'id': concept.mnemonic,
                'update_comment': 'Removed parents',
                'parent_concept_urls': []
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)

        concept.refresh_from_db()
        self.assertEqual(concept.parent_concept_urls, [])
        self.assertEqual(concept.get_latest_version().parent_concept_urls, [])

    def test_put_200_keeps_parent_concept_urls_when_omitted(self):
        parent_concept, concept = self._concept_with_parent()
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.put(
            concepts_url,
            {
                **self.concept_payload,
                'id': concept.mnemonic,
                'datatype': 'None',
                'update_comment': 'Updated datatype'
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)

        concept.refresh_from_db()
        self.assertEqual(concept.datatype, 'None')
        self.assertEqual(concept.parent_concept_urls, [parent_concept.uri])
        self.assertEqual(concept.get_latest_version().parent_concept_urls, [parent_concept.uri])

    def test_patch_200_with_parent_concept_urls(self):
        _, concept = self._concept_with_parent()
        new_parent_concept = ConceptFactory(parent=self.source)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.patch(
            concepts_url,
            {'parent_concept_urls': [new_parent_concept.uri], 'update_comment': 'Updated parents'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)

        concept.refresh_from_db()
        self.assertEqual(concept.parent_concept_urls, [new_parent_concept.uri])
        self.assertEqual(concept.get_latest_version().parent_concept_urls, [new_parent_concept.uri])

    def test_patch_200_removes_parent_concept_urls(self):
        _, concept = self._concept_with_parent()
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.patch(
            concepts_url,
            {'parent_concept_urls': [], 'update_comment': 'Removed parents'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)

        concept.refresh_from_db()
        self.assertEqual(concept.parent_concept_urls, [])
        self.assertEqual(concept.get_latest_version().parent_concept_urls, [])

    def test_patch_200_keeps_parent_concept_urls_when_omitted(self):
        parent_concept, concept = self._concept_with_parent()
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.patch(
            concepts_url,
            {'datatype': 'None', 'update_comment': 'Updated datatype'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)

        concept.refresh_from_db()
        self.assertEqual(concept.datatype, 'None')
        self.assertEqual(concept.parent_concept_urls, [parent_concept.uri])
        self.assertEqual(concept.get_latest_version().parent_concept_urls, [parent_concept.uri])

    def test_put_404(self):
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/foobar/"

        response = self.client.put(
            concepts_url,
            {**self.concept_payload, 'concept_class': '', 'update_comment': 'Updated concept_class'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_delete_204(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.delete(
            concepts_url,
            {
                'retire_reason': "Deprecated 5/1/2026, replaced by more granular MySource:A1b2C3",
                'comment': 'Retired'
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)

        concept.refresh_from_db()

        self.assertEqual(concept.versions.count(), 2)
        latest = concept.versions.order_by('-created_at').first()
        self.assertTrue(latest.retired)
        self.assertTrue(concept.retired)
        self.assertTrue(latest.retire_reason, "Deprecated 5/1/2026, replaced by more granular MySource:A1b2C3")
        self.assertTrue(latest.comment, 'Retired')

    def test_delete_204_without_retire_reason(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.delete(
            concepts_url,
            {'update_comment': 'Retired'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)

        concept.refresh_from_db()

        self.assertEqual(concept.versions.count(), 2)
        latest_version = concept.versions.order_by('-created_at').first()
        self.assertTrue(latest_version.retired)
        self.assertTrue(concept.retired)
        self.assertEqual(latest_version.retire_reason, None)
        self.assertEqual(latest_version.comment, 'Retired')

    def test_delete_204_without_payload(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.delete(
            concepts_url,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)

        concept.refresh_from_db()

        self.assertEqual(concept.versions.count(), 2)
        latest_version = concept.versions.order_by('-created_at').first()
        self.assertTrue(latest_version.retired)
        self.assertTrue(concept.retired)
        self.assertEqual(latest_version.retire_reason, None)
        self.assertEqual(latest_version.comment, 'Concept was retired')

    def test_retire_update_and_unretire_preserves_version_metadata(self):  # pylint: disable=too-many-statements
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names)
        retire_reason = "Deprecated 5/1/2026, replaced by more granular MySource:A1b2C3"
        retire_comment = 'Retired for replacement'
        retired_update_comment = 'Updated while retired'
        unretire_comment = 'Reactivated for reuse'

        response = self.client.delete(
            concept.uri,
            {'retire_reason': retire_reason, 'update_comment': retire_comment},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)

        concept.refresh_from_db()
        retired_version = concept.get_latest_version()
        initial_version = retired_version.prev_version

        self.assertTrue(retired_version.retired)
        self.assertTrue(concept.retired)
        self.assertEqual(retired_version.retire_reason, retire_reason)
        self.assertEqual(concept.retire_reason, retire_reason)
        self.assertEqual(retired_version.comment, retire_comment)
        self.assertIsNone(initial_version.retire_reason)
        self.assertIsNone(initial_version.comment)

        response = self.client.patch(
            concept.uri,
            {'datatype': 'Text', 'update_comment': retired_update_comment},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)

        concept.refresh_from_db()
        retired_updated_version = concept.get_latest_version()
        retired_prev_version = retired_updated_version.prev_version

        self.assertTrue(retired_updated_version.retired)
        self.assertTrue(concept.retired)
        self.assertEqual(retired_updated_version.retire_reason, retire_reason)
        self.assertEqual(concept.retire_reason, retire_reason)
        self.assertEqual(retired_updated_version.comment, retired_update_comment)
        self.assertEqual(retired_prev_version.retire_reason, retire_reason)
        self.assertEqual(retired_prev_version.comment, retire_comment)
        self.assertIsNone(retired_prev_version.prev_version.retire_reason)
        self.assertIsNone(retired_prev_version.prev_version.comment)

        response = self.client.put(
            concept.uri + 'reactivate/',
            {'update_comment': unretire_comment},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)

        concept.refresh_from_db()
        unretired_version = concept.get_latest_version()
        unretired_prev_version = unretired_version.prev_version

        self.assertFalse(unretired_version.retired)
        self.assertFalse(concept.retired)
        self.assertEqual(unretired_version.retire_reason, retire_reason)
        self.assertEqual(concept.retire_reason, retire_reason)
        self.assertEqual(unretired_version.comment, unretire_comment)
        self.assertTrue(unretired_prev_version.retired)
        self.assertEqual(unretired_prev_version.retire_reason, retire_reason)
        self.assertEqual(unretired_prev_version.comment, retired_update_comment)
        self.assertTrue(unretired_prev_version.prev_version.retired)
        self.assertEqual(unretired_prev_version.prev_version.retire_reason, retire_reason)
        self.assertEqual(unretired_prev_version.prev_version.comment, retire_comment)
        self.assertIsNone(unretired_prev_version.prev_version.prev_version.retire_reason)
        self.assertIsNone(unretired_prev_version.prev_version.prev_version.comment)

    def test_db_hard_delete_204(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.delete(
            concepts_url + '?db=true&hardDelete=true',
            {'update_comment': 'Deleting it'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(id=concept.id).exists())
        self.assertFalse(Concept.objects.filter(mnemonic=concept.mnemonic).exists())

    def test_hard_delete_204(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.delete(
            concepts_url + '?hardDelete=true',
            {'update_comment': 'Deleting it'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(id=concept.id).exists())
        self.assertFalse(Concept.objects.filter(mnemonic=concept.mnemonic).exists())

    @patch('core.concepts.views.delete_concept')
    def test_async_hard_delete_204(self, delete_concept_task_mock):
        delete_concept_task_mock.__name__ = 'delete_concept'
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.delete(
            concepts_url + '?async=true&hardDelete=true',
            {'update_comment': 'Deleting it'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        delete_concept_task_mock.apply_async.assert_called_once_with((concept.id,), queue='default', task_id=ANY)

    def test_delete_404(self):
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/foobar/"

        response = self.client.delete(
            concepts_url,
            {'update_comment': 'Deleting it'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_delete_400(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names, retired=True)
        concepts_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/"

        response = self.client.delete(
            concepts_url + '?includeRetired=true',
            {'update_comment': 'Deleting it'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'__all__': 'Concept is already retired'})

    def test_extras_get_200(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names, extras={'foo': 'bar'})
        extras_url = f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}" \
            f"/concepts/{concept.mnemonic}/extras/"

        response = self.client.get(
            extras_url,
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'bar'})

    def test_extra_get_200(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names, extras={'foo': 'bar', 'tao': 'ching'})

        def extra_url(extra):
            return f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}" \
                f"/concepts/{concept.mnemonic}/extras/{extra}/"

        response = self.client.get(
            extra_url('tao'),
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'tao': 'ching'})

        response = self.client.get(
            extra_url('foo'),
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'bar'})

        response = self.client.get(
            extra_url('bar'),
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.data, {'detail': 'Not found.'})

    def test_extra_put_200(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names, extras={'foo': 'bar', 'tao': 'ching'})

        def extra_url(extra):
            return f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}" \
                f"/concepts/{concept.mnemonic}/extras/{extra}/"

        response = self.client.put(
            extra_url('tao'),
            {'tao': 'te-ching'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)

        concept.refresh_from_db()
        self.assertTrue(concept.extras['tao'] == response.data['tao'] == 'te-ching')
        self.assertEqual(concept.versions.count(), 2)

        latest_version = concept.versions.order_by('-created_at').first()
        self.assertEqual(latest_version.extras, {'foo': 'bar', 'tao': 'te-ching'})
        self.assertEqual(latest_version.comment, 'Updated extras: tao=te-ching.')

    def test_extra_put_400(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names, extras={'foo': 'bar', 'tao': 'ching'})

        def extra_url(extra):
            return f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}" \
                f"/concepts/{concept.mnemonic}/extras/{extra}/"

        response = self.client.put(
            extra_url('tao'),
            {'tao': None},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, ['Must specify tao param in body.'])
        concept.refresh_from_db()
        self.assertEqual(concept.extras, {'foo': 'bar', 'tao': 'ching'})

    def test_extra_delete_204(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names, extras={'foo': 'bar', 'tao': 'ching'})
        self.assertEqual(concept.versions.count(), 1)

        def extra_url(extra):
            return f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}" \
                f"/concepts/{concept.mnemonic}/extras/{extra}/"

        response = self.client.delete(
            extra_url('tao'),
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)

        concept.refresh_from_db()
        self.assertFalse('tao' in concept.extras)
        self.assertEqual(concept.versions.count(), 2)

        latest_version = concept.get_latest_version()
        self.assertEqual(latest_version.extras, {'foo': 'bar'})
        self.assertEqual(latest_version.comment, 'Deleted extra tao.')

    def test_extra_delete_404(self):
        names = [ConceptNameFactory.build()]
        concept = ConceptFactory(parent=self.source, names=names, extras={'foo': 'bar', 'tao': 'ching'})

        def extra_url(extra):
            return f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}" \
                f"/concepts/{concept.mnemonic}/extras/{extra}/"

        response = self.client.delete(
            extra_url('bar'),
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_names_get_200(self):
        name = ConceptNameFactory.build()
        concept = ConceptFactory(parent=self.source, names=[name])

        response = self.client.get(
            f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/names/",
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            dict(response.data[0]),
            {
                "uuid": str(name.id),
                "external_id": None,
                "type": 'ConceptName',
                "locale": name.locale,
                "locale_preferred": False,
                "name": name.name,
                "name_type": "FULLY_SPECIFIED",
                "retired": False,
                "retire_reason": None,
            }
        )

    def test_names_post_201(self):
        name = ConceptNameFactory.build()
        concept = ConceptFactory(parent=self.source, names=[name])

        response = self.client.post(
            f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/names/",
            {
                "type": 'ConceptName',
                "locale": 'en',
                "locale_preferred": False,
                "name": 'foo',
                "name_type": "Fully Specified"
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.data,
            {
                "uuid": ANY,
                "external_id": None,
                "type": 'ConceptName',
                "locale": 'en',
                "locale_preferred": False,
                "name": 'foo',
                "name_type": "Fully Specified",
                "retired": False,
                "retire_reason": None,
            }
        )
        self.assertEqual(concept.names.count(), 2)

    def test_names_post_400(self):
        name = ConceptNameFactory.build()
        concept = ConceptFactory(parent=self.source, names=[name])

        response = self.client.post(
            f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/concepts/{concept.mnemonic}/names/",
            {
                "type": 'ConceptName',
                "name": name.name,
                "name_type": "Fully Specified"
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(list(response.data.keys()), ['locale'])

    def test_name_delete_204(self):
        name1 = ConceptNameFactory.build()
        name2 = ConceptNameFactory.build()
        concept = ConceptFactory(parent=self.source, names=[name1, name2])
        response = self.client.delete(
            f"/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}"
            f"/concepts/{concept.mnemonic}/names/{name2.id}/",
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(concept.versions.count(), 2)
        self.assertEqual(concept.names.count(), 2)
        self.assertEqual(concept.active_names.count(), 1)
        self.assertEqual(concept.active_names.first().name, name1.name)
        self.assertEqual(concept.retired_names.count(), 1)
        self.assertEqual(concept.retired_names.first().name, name2.name)

        latest_version = concept.get_latest_version()
        self.assertEqual(latest_version.names.count(), 2)
        self.assertEqual(latest_version.active_names.count(), 1)
        self.assertEqual(latest_version.retired_names.count(), 1)
        self.assertEqual(latest_version.active_names.first().name, name1.name)
        self.assertEqual(latest_version.retired_names.first().name, name2.name)
        self.assertEqual(latest_version.comment, f'Retired {name2.name} in names.')

        prev_latest = concept.get_latest_version().prev_version
        self.assertEqual(prev_latest.active_names.count(), 2)
        self.assertEqual(prev_latest.retired_names.count(), 0)
        self.assertEqual(
            sorted(prev_latest.names.values_list('name', flat=True)), sorted([name1.name, name2.name]))

    def test_get_200_with_response_modes(self):
        ConceptFactory(parent=self.source, mnemonic='conceptA')
        response = self.client.get(
            "/concepts/",
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(response.data[0].keys()),
            sorted(['uuid', 'id', 'external_id', 'concept_class', 'datatype', 'url', 'retired', 'source',
                    'owner', 'owner_type', 'owner_url', 'display_name', 'display_locale', 'version', 'update_comment',
                    'locale', 'version_created_by', 'version_created_on', 'is_latest_version', 'latest_source_version',
                    'versions_url', 'version_url', 'type', 'versioned_object_id',
                    'version_updated_on', 'version_updated_by', 'checksums', 'property', 'retire_reason', 'verified',
                    'verified_source_version'])
        )

        response = self.client.get(
            "/concepts/?verbose=true",
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(response.data[0].keys()),
            sorted(['uuid', 'id', 'external_id', 'concept_class', 'datatype', 'url', 'retired', 'source',
                    'owner', 'owner_type', 'owner_url', 'display_name', 'display_locale', 'names', 'descriptions',
                    'created_on', 'updated_on', 'versions_url', 'version', 'extras', 'type', 'latest_source_version',
                    'update_comment', 'version_url', 'updated_by', 'created_by',
                    'public_can_view', 'versioned_object_id', 'checksums', 'property', 'retire_reason'])
        )

        response = self.client.get(
            "/concepts/?brief=true",
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(response.data[0].keys()),
            sorted(['uuid', 'id', 'url', 'version_url', 'type', 'retired', 'checksums', 'display_name'])
        )

    def test_get_200_with_mappings(self):
        concept1 = ConceptFactory(parent=self.source, mnemonic='conceptA')
        concept2 = ConceptFactory(parent=self.source, mnemonic='conceptB')
        mapping = MappingFactory(
            parent=self.source, from_concept=concept2.get_latest_version(), to_concept=concept1.get_latest_version()
        )

        response = self.client.get(
            "/concepts/",
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            [response.data[0]['id'], response.data[1]['id']],
            [concept2.mnemonic, concept1.mnemonic]
        )
        self.assertEqual(response['num_found'], '2')
        self.assertEqual(response['num_returned'], '2')
        self.assertFalse(response.has_header('previous'))
        self.assertFalse(response.has_header('next'))

        response = self.client.get(
            "/concepts/?limit=1&verbose=true&includeMappings=true",
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], concept2.mnemonic)
        self.assertEqual(len(response.data[0]['mappings']), 1)
        self.assertEqual(response.data[0]['mappings'][0]['uuid'], str(mapping.id))
        self.assertEqual(response['num_found'], '2')
        self.assertEqual(response['num_returned'], '1')
        self.assertTrue('/concepts/?limit=1&verbose=true&includeMappings=true&page=2' in response['next'])
        self.assertFalse(response.has_header('previous'))

        response = self.client.get(
            "/concepts/?page=2&limit=1&verbose=true&includeInverseMappings=true",
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], concept1.mnemonic)
        self.assertEqual(response['num_found'], '2')
        self.assertEqual(response['num_returned'], '1')
        self.assertEqual(len(response.data[0]['mappings']), 1)
        self.assertEqual(response.data[0]['mappings'][0]['uuid'], str(mapping.id))
        self.assertTrue('/concepts/?page=1&limit=1&verbose=true&includeInverseMappings=true' in response['previous'])
        self.assertFalse(response.has_header('next'))


class ConceptHeadOnlyHardDeleteTest(OCLAPITestCase):
    def _create_private_user_source_concept(self):
        owner = UserProfileFactory()
        source = UserSourceFactory(user=owner, public_access=ACCESS_TYPE_NONE)
        concept = ConceptFactory(
            parent=source,
            names=[ConceptNameFactory.build(name='Head-only concept')],
            descriptions=[ConceptDescriptionFactory.build(name='Head-only description')],
        )
        return owner, source, concept

    @staticmethod
    def _create_source_version(source, concept, *, released):
        source_version = OrganizationSourceFactory(
            organization=source.organization,
            mnemonic=source.mnemonic,
            version='released-v1' if released else 'draft-v1',
            released=released,
        )
        source_version.concepts.add(concept.get_latest_version())
        return source_version

    def test_user_source_owner_can_hard_delete_head_only_concept(self):
        owner, source, concept = self._create_private_user_source_concept()
        source.update_concepts_count(sync=True)
        self.assertEqual(source.active_concepts, 1)

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + owner.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(parent_id=source.id, mnemonic=concept.mnemonic).exists())
        source.refresh_from_db()
        self.assertEqual(source.active_concepts, 0)

    def test_organization_member_can_hard_delete_head_only_concept(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(id=concept.id).exists())

    def test_outsider_cannot_hard_delete_from_public_source(self):
        source = OrganizationSourceFactory()
        user = UserProfileFactory()
        concept = ConceptFactory(parent=source)

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_same_mnemonic_in_versioned_different_source_does_not_block_delete(self):
        source = OrganizationSourceFactory()
        other_source = OrganizationSourceFactory()
        user = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source, mnemonic='shared-id')
        other_concept = ConceptFactory(parent=other_source, mnemonic='shared-id')
        self._create_source_version(other_source, other_concept, released=True)

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(id=concept.id).exists())
        self.assertTrue(Concept.objects.filter(id=other_concept.id).exists())

    def test_hard_delete_removes_all_head_only_concept_versions(self):
        source = OrganizationSourceFactory()
        user = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(
            parent=source,
            names=[ConceptNameFactory.build(name='Edited HEAD-only concept')],
        )

        for index in range(4):
            response = self.client.patch(
                concept.uri,
                {'extras': {'edit': index}},
                HTTP_AUTHORIZATION='Token ' + user.get_token(),
                format='json',
            )
            self.assertEqual(response.status_code, 200, response.data)

        concept_versions = Concept.objects.filter(
            parent_id=source.id,
            versioned_object_id=concept.id,
        )
        self.assertEqual(concept_versions.count(), 6)
        self.assertFalse(concept.belongs_to_non_head_source_version())

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(
            parent_id=source.id,
            versioned_object_id=concept.id,
        ).exists())

    def test_user_without_write_access_cannot_hard_delete(self):
        _, _, concept = self._create_private_user_source_concept()
        user = UserProfileFactory()

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_anonymous_user_cannot_hard_delete_from_public_edit_source(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)

        response = self.client.delete(concept.uri + '?hardDelete=true')

        self.assertEqual(response.status_code, 401)
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_editor_cannot_hard_delete_concept_in_released_source_version(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)
        self._create_source_version(source, concept, released=True)

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {'detail': CONCEPT_HARD_DELETE_REQUIRES_HEAD_ONLY})
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_editor_cannot_hard_delete_concept_in_draft_source_version(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)
        self._create_source_version(source, concept, released=False)

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {'detail': CONCEPT_HARD_DELETE_REQUIRES_HEAD_ONLY})
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_editor_cannot_hard_delete_while_source_version_seed_is_pending(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)
        source_version = OrganizationSourceFactory(
            organization=source.organization,
            mnemonic=source.mnemonic,
            version='pending-v1',
        )
        Task.new(
            user=member,
            name='seed_children_to_new_version',
            args=('source', source_version.id, True, False),
            state=PENDING,
        )

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {'detail': CONCEPT_HARD_DELETE_REQUIRES_HEAD_ONLY})
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_pending_seed_does_not_block_concept_created_after_source_version(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        source_version = OrganizationSourceFactory(
            organization=source.organization,
            mnemonic=source.mnemonic,
            version='pending-v1',
        )
        Task.new(
            user=member,
            name='seed_children_to_new_version',
            args=('source', source_version.id, True, False),
            state=PENDING,
        )
        concept = ConceptFactory(parent=source)

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(id=concept.id).exists())

    def test_historical_concept_version_in_release_blocks_hard_delete(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(
            parent=source,
            names=[ConceptNameFactory.build(name='Historically released concept')],
        )
        released_version = self._create_source_version(source, concept, released=True)
        released_concept_version_id = concept.get_latest_version().id

        update_response = self.client.patch(
            concept.uri,
            {'datatype': 'Text'},
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
            format='json',
        )
        self.assertEqual(update_response.status_code, 200, update_response.data)
        self.assertNotEqual(concept.get_latest_version().id, released_concept_version_id)
        self.assertTrue(released_version.concepts.filter(id=released_concept_version_id).exists())

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 409)
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_blocked_hard_delete_preserves_related_data(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(
            parent=source,
            names=[ConceptNameFactory.build(name='Published concept')],
            descriptions=[ConceptDescriptionFactory.build(name='Published description')],
        )
        target = ConceptFactory(parent=source)
        mapping = MappingFactory(
            parent=source,
            from_concept=concept.get_latest_version(),
            to_concept=target.get_latest_version(),
        )
        source_version = self._create_source_version(source, concept, released=True)
        concept_ids = list(Concept.objects.filter(
            parent_id=source.id,
            versioned_object_id=concept.id,
        ).values_list('id', flat=True))
        counts_before = {
            'concepts': Concept.objects.filter(id__in=concept_ids).count(),
            'names': sum(Concept.objects.get(id=cid).names.count() for cid in concept_ids),
            'descriptions': sum(Concept.objects.get(id=cid).descriptions.count() for cid in concept_ids),
            'source_associations': Concept.sources.through.objects.filter(concept_id__in=concept_ids).count(),
            'mappings': Mapping.objects.filter(id=mapping.id).count(),
        }

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            {
                'concepts': Concept.objects.filter(id__in=concept_ids).count(),
                'names': sum(Concept.objects.get(id=cid).names.count() for cid in concept_ids),
                'descriptions': sum(Concept.objects.get(id=cid).descriptions.count() for cid in concept_ids),
                'source_associations': Concept.sources.through.objects.filter(concept_id__in=concept_ids).count(),
                'mappings': Mapping.objects.filter(id=mapping.id).count(),
            },
            counts_before,
        )
        self.assertTrue(source_version.concepts.filter(id__in=concept_ids).exists())

    def test_admin_can_hard_delete_concept_in_released_source_version(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        self._create_source_version(source, concept, released=True)
        admin = UserProfile.objects.get(username='ocladmin')

        response = self.client.delete(
            concept.uri + '?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + admin.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(id=concept.id).exists())

    @patch('core.concepts.views.delete_concept')
    def test_editor_can_async_hard_delete_head_only_concept(self, delete_concept_task_mock):
        delete_concept_task_mock.__name__ = 'delete_concept'
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)

        response = self.client.delete(
            concept.uri + '?async=true&hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        delete_concept_task_mock.apply_async.assert_called_once_with(
            (concept.id,), queue='default', task_id=ANY)

    @patch('core.concepts.views.delete_concept')
    def test_editor_cannot_async_hard_delete_concept_in_released_source_version(self, delete_concept_task_mock):
        delete_concept_task_mock.__name__ = 'delete_concept'
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)
        self._create_source_version(source, concept, released=True)

        response = self.client.delete(
            concept.uri + '?async=true&hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {'detail': CONCEPT_HARD_DELETE_REQUIRES_HEAD_ONLY})
        delete_concept_task_mock.apply_async.assert_not_called()
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_anonymous_user_cannot_async_hard_delete(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        concept = ConceptFactory(parent=source)

        response = self.client.delete(concept.uri + '?async=true&hardDelete=true')

        self.assertEqual(response.status_code, 401)
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_non_member_editor_cannot_use_db_hard_delete(self):
        source = OrganizationSourceFactory()  # public edit access
        user = UserProfileFactory()
        concept = ConceptFactory(parent=source)

        response = self.client.delete(
            concept.uri + '?db=true&hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    @patch('core.concepts.views.delete_concept')
    def test_non_member_editor_cannot_use_async_hard_delete(self, delete_concept_task_mock):
        delete_concept_task_mock.__name__ = 'delete_concept'
        source = OrganizationSourceFactory()  # public edit access
        user = UserProfileFactory()
        concept = ConceptFactory(parent=source)

        response = self.client.delete(
            concept.uri + '?async=true&hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
        )

        self.assertEqual(response.status_code, 403)
        delete_concept_task_mock.apply_async.assert_not_called()
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_org_member_can_db_hard_delete_head_only_concept(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)

        response = self.client.delete(
            concept.uri + '?db=true&hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(id=concept.id).exists())

    def test_org_member_cannot_db_hard_delete_concept_in_released_source_version(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)
        self._create_source_version(source, concept, released=True)

        response = self.client.delete(
            concept.uri + '?db=true&hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + member.get_token(),
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {'detail': CONCEPT_HARD_DELETE_REQUIRES_HEAD_ONLY})
        self.assertTrue(Concept.objects.filter(id=concept.id).exists())

    def test_editor_cannot_hard_delete_individual_concept_version(self):
        source = OrganizationSourceFactory()
        user = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)
        concept_version = concept.get_latest_version()

        response = self.client.delete(
            f'{concept.uri}{concept_version.version}/?hardDelete=true',
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Concept.objects.filter(id=concept_version.id).exists())

    def test_regular_delete_still_retires_for_editor(self):
        source = OrganizationSourceFactory()
        user = UserProfileFactory(organizations=[source.organization])
        concept = ConceptFactory(parent=source)

        response = self.client.delete(
            concept.uri,
            {'comment': 'Retired instead of deleted'},
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json',
        )

        self.assertEqual(response.status_code, 204)
        concept.refresh_from_db()
        self.assertTrue(concept.retired)
        self.assertEqual(concept.get_latest_version().comment, 'Retired instead of deleted')


class ConceptVersionRetrieveViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.source = UserSourceFactory(user=self.user)
        self.concept = ConceptFactory(parent=self.source)

    def test_get_200(self):
        latest_version = self.concept.get_latest_version()

        response = self.client.get(self.concept.url + f'{latest_version.id}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['is_latest_version'], True)
        self.assertEqual(response.data['version_url'], latest_version.uri)
        self.assertEqual(response.data['versioned_object_id'], self.concept.id)

    def test_get_404(self):
        response = self.client.get(self.concept.url + 'unknown/')

        self.assertEqual(response.status_code, 404)

    def test_soft_delete_204(self):
        admin_token = UserProfile.objects.get(username='ocladmin').get_token()
        concept_v1 = ConceptFactory(
            parent=self.source, version='v1', mnemonic=self.concept.mnemonic
        )

        response = self.client.delete(
            self.concept.url + f'{concept_v1.version}/',
            HTTP_AUTHORIZATION=f'Token {admin_token}',
        )

        self.assertEqual(response.status_code, 204)
        self.assertTrue(Concept.objects.filter(id=concept_v1.id).exists())
        concept_v1.refresh_from_db()
        self.assertFalse(concept_v1.is_active)

    def test_hard_delete_204(self):
        admin_token = UserProfile.objects.get(username='ocladmin').get_token()
        concept_v1 = ConceptFactory(
            parent=self.source, version='v1', mnemonic=self.concept.mnemonic
        )

        response = self.client.delete(
            f'{self.concept.url}{concept_v1.version}/?hardDelete=true',
            HTTP_AUTHORIZATION=f'Token {admin_token}',
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Concept.objects.filter(id=concept_v1.id).exists())


class ConceptExtrasViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.extras = {'foo': 'bar', 'tao': 'ching'}
        self.concept = ConceptFactory(extras=self.extras)
        self.user = UserProfileFactory(organizations=[self.concept.parent.organization])
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get(self.concept.uri + 'extras/', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.extras)


class ConceptExtraRetrieveUpdateDestroyViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.extras = {'foo': 'bar', 'tao': 'ching'}
        self.concept = ConceptFactory(extras=self.extras, names=[ConceptNameFactory.build()])
        self.user = UserProfileFactory(organizations=[self.concept.parent.organization])
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get(self.concept.uri + 'extras/foo/', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'bar'})

    def test_get_404(self):
        response = self.client.get(self.concept.uri + 'extras/bar/', format='json')

        self.assertEqual(response.status_code, 404)

    def test_put_200(self):
        self.assertEqual(self.concept.versions.count(), 1)
        self.assertEqual(self.concept.get_latest_version().extras, self.extras)
        self.assertEqual(self.concept.extras, self.extras)

        response = self.client.put(
            self.concept.uri + 'extras/foo/',
            {'foo': 'foobar'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'foobar'})
        self.assertEqual(self.concept.versions.count(), 2)
        self.assertEqual(self.concept.get_latest_version().extras, {'foo': 'foobar', 'tao': 'ching'})
        self.concept.refresh_from_db()
        self.assertEqual(self.concept.extras, {'foo': 'foobar', 'tao': 'ching'})

    def test_put_400(self):
        self.assertEqual(self.concept.versions.count(), 1)
        self.assertEqual(self.concept.get_latest_version().extras, self.extras)
        self.assertEqual(self.concept.extras, self.extras)

        response = self.client.put(
            self.concept.uri + 'extras/foo/',
            {'tao': 'foobar'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, ['Must specify foo param in body.'])
        self.assertEqual(self.concept.versions.count(), 1)
        self.assertEqual(self.concept.get_latest_version().extras, self.extras)
        self.concept.refresh_from_db()
        self.assertEqual(self.concept.extras, self.extras)

    def test_delete_204(self):
        self.assertEqual(self.concept.versions.count(), 1)
        self.assertEqual(self.concept.get_latest_version().extras, self.extras)
        self.assertEqual(self.concept.extras, self.extras)

        response = self.client.delete(
            self.concept.uri + 'extras/foo/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.concept.versions.count(), 2)
        self.assertEqual(self.concept.get_latest_version().extras, {'tao': 'ching'})
        self.assertEqual(self.concept.versions.first().extras, {'foo': 'bar', 'tao': 'ching'})
        self.concept.refresh_from_db()
        self.assertEqual(self.concept.extras, {'tao': 'ching'})


class ConceptVersionsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.concept = ConceptFactory(names=[ConceptNameFactory.build()])
        self.user = UserProfileFactory(organizations=[self.concept.parent.organization])
        self.token = self.user.get_token()

    def test_get_200(self):
        self.assertEqual(self.concept.versions.count(), 1)

        response = self.client.get(self.concept.versions_url)

        self.assertEqual(response.status_code, 200)
        versions = response.data
        self.assertEqual(len(versions), 1)
        version = versions[0]
        latest_version = self.concept.get_latest_version()
        self.assertEqual(version['uuid'], str(latest_version.id))
        self.assertEqual(version['id'], self.concept.mnemonic)
        self.assertEqual(version['url'], self.concept.uri)
        self.assertEqual(version['version_url'], latest_version.uri)
        self.assertTrue(version['is_latest_version'])
        self.assertIsNone(version['previous_version_url'])

        response = self.client.put(
            self.concept.uri,
            {'names': [{
                'locale': 'ab', 'locale_preferred': True, 'name': 'c1 name', 'name_type': 'Fully Specified'
            }], 'datatype': 'foobar', 'update_comment': 'Updated datatype'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.concept.versions.count(), 2)

        response = self.client.get(self.concept.versions_url)

        self.assertEqual(response.status_code, 200)
        versions = response.data
        self.assertEqual(len(versions), 2)

        prev_latest_version = [v for v in versions if v['uuid'] == version['uuid']][0]
        new_latest_version = [v for v in versions if v['uuid'] != version['uuid']][0]
        latest_version = self.concept.get_latest_version()

        self.assertEqual(new_latest_version['version_url'], latest_version.uri)
        self.assertEqual(str(latest_version.id), str(new_latest_version['uuid']))
        self.assertEqual(prev_latest_version['uuid'], version['uuid'])
        self.assertEqual(new_latest_version['previous_version_url'], prev_latest_version['version_url'])
        self.assertEqual(new_latest_version['previous_version_url'], version['version_url'])
        self.assertIsNone(prev_latest_version['previous_version_url'])
        self.assertFalse(prev_latest_version['is_latest_version'])
        self.assertTrue(new_latest_version['is_latest_version'])
        self.assertEqual(new_latest_version['datatype'], 'foobar')
        self.assertEqual(prev_latest_version['datatype'], 'None')


class ConceptMappingsViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.concept = ConceptFactory(names=[ConceptNameFactory.build()])

    def test_get_200_for_concept(self):
        mappings_url = self.concept.uri + 'mappings/'
        response = self.client.get(mappings_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        direct_mapping = MappingFactory(parent=self.concept.parent, from_concept=self.concept)
        indirect_mapping = MappingFactory(parent=self.concept.parent, to_concept=self.concept)

        response = self.client.get(mappings_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['uuid'], str(direct_mapping.id))

        response = self.client.get(mappings_url + '?includeInverseMappings=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([mapping['uuid'] for mapping in response.data]),
            sorted([str(direct_mapping.id), str(indirect_mapping.id)])
        )

    def test_get_200_for_concept_version(self):
        concept_latest_version = self.concept.get_latest_version()

        mappings_url = concept_latest_version.uri + 'mappings/'
        response = self.client.get(mappings_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        direct_mapping = MappingFactory(parent=self.concept.parent, from_concept=concept_latest_version)
        indirect_mapping = MappingFactory(parent=self.concept.parent, to_concept=concept_latest_version)

        response = self.client.get(mappings_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['uuid'], str(direct_mapping.id))

        response = self.client.get(mappings_url + '?includeInverseMappings=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([mapping['uuid'] for mapping in response.data]),
            sorted([str(direct_mapping.id), str(indirect_mapping.id)])
        )

    def test_retired_mappings_only_with_include_retired(self):
        active = MappingFactory(parent=self.concept.parent, from_concept=self.concept)
        retired = MappingFactory(parent=self.concept.parent, from_concept=self.concept, retired=True)
        mappings_url = self.concept.uri + 'mappings/'

        for query, expected in (('', [active]), ('?includeRetired=false', [active]),
                                ('?includeRetired=true', [active, retired])):
            response = self.client.get(mappings_url + query)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                sorted(mapping['uuid'] for mapping in response.data), sorted(str(m.id) for m in expected), query)


class ConceptCascadeViewTest(OCLAPITestCase):
    def test_a_collection_version_s_named_expansion_is_the_one_walked(self):
        """Under a named expansion, $cascade walks that expansion, its hierarchy and its mappings; the version's own
        route walks its default expansion."""
        source = OrganizationSourceFactory()
        parent, child, target = (ConceptFactory(parent=source) for _ in range(3))
        child.parent_concepts.add(parent)
        mapping = MappingFactory(from_concept=parent, to_concept=target, parent=source, map_type='Q-AND-A')
        collection = OrganizationCollectionFactory(version='v1')
        default = ExpansionFactory(collection_version=collection, mnemonic='default')
        collection.expansion_uri = default.uri
        collection.save()
        default.concepts.add(target)
        named = ExpansionFactory(collection_version=collection, mnemonic='named')
        named.concepts.add(parent, child, target)
        named.mappings.add(mapping)

        def urls(path, query=''):
            response = self.client.get(
                f'{collection.uri}{path}concepts/{parent.mnemonic}/$cascade/?method=sourceToConcepts{query}')
            self.assertEqual(response.status_code, 200, response.data)
            return sorted(entry['url'] for entry in response.data['entry'])

        find_expansion = CollectionVersionResourceRetrieveView.find_expansion
        with patch.object(CollectionVersionResourceRetrieveView, 'find_expansion', autospec=True,
                          side_effect=find_expansion) as found:
            self.assertEqual(urls('expansions/named/'), sorted([parent.uri, child.uri, target.uri, mapping.uri]))
        found.assert_called_once()  # the version looked up and checked once per request
        self.assertEqual(urls(''), [parent.uri])  # the default expansion holds neither the child nor the mapping
        self.assertEqual(self.client.get(
            f'{collection.uri}expansions/unknown/concepts/{parent.mnemonic}/$cascade/').status_code, 404)
        response = self.client.get(
            f'{collection.uri}expansions/named/concepts/{parent.mnemonic}/$cascade/?method=sourceToConcepts'
            '&view=hierarchy')
        self.assertEqual(sorted(entry['url'] for entry in response.data['entry']['entries']),
                         sorted([child.uri, target.uri, mapping.uri]))

    def test_a_release_whose_child_links_to_an_older_row_of_its_parent(self):
        """$cascade over a release in LOINC 2.81's shape: child's row links to a row of parent the release doesn't hold.
        Each concept's release row is reached, down and up, flat and as a hierarchy."""
        _, release, rows = release_with_a_link_to_an_older_row(released=True)
        every_concept = sorted(row.versioned_object.uri for row in rows.values())  # $cascade lists versionless urls

        def get(code, query):
            response = self.client.get(f'{release.uri}concepts/{code}/$cascade/?method=sourceToConcepts&{query}')
            self.assertEqual(response.status_code, 200, response.data)
            return response.data

        for code, query in (('top', 'cascadeLevels=*'), ('child', 'cascadeLevels=*&reverse=true')):
            self.assertEqual(sorted(entry['url'] for entry in get(code, query)['entry']), every_concept, code)
        for code, query, last in (('top', 'view=hierarchy', 'child'), ('child', 'view=hierarchy&reverse=true', 'top')):
            [parent] = get(code, query)['entry']['entries']
            self.assertEqual(parent['url'], rows['parent'].uri)  # the hierarchy view names the release's rows
            self.assertEqual([entry['url'] for entry in parent['entries']], [rows[last].uri])

    def test_get_200_for_source_version(self):  # pylint: disable=too-many-statements
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source1)
        concept2 = ConceptFactory(parent=source1)
        concept3 = ConceptFactory(parent=source2)
        mapping1 = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source1, map_type='map_type1')
        mapping2 = MappingFactory(from_concept=concept2, to_concept=concept1, parent=source1, map_type='map_type1')
        mapping3 = MappingFactory(from_concept=concept2, to_concept=concept3, parent=source1, map_type='map_type1')
        mapping4 = MappingFactory(from_concept=concept1, to_concept=concept3, parent=source1, map_type='map_type2')
        mapping6 = MappingFactory(from_concept=concept3, to_concept=concept1, parent=source2, map_type='map_type2')

        response = self.client.get(concept1.uri + '$cascade/?method=sourceMappings&cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 3)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                mapping1.uri,
                mapping4.uri,
            ])
        )

        response = self.client.get(concept1.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 4)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
                mapping1.uri,
                mapping4.uri,
            ])
        )

        response = self.client.get(concept1.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=*')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 6)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
                mapping1.uri,
                mapping2.uri,
                mapping3.uri,
                mapping4.uri,
            ])
        )

        response = self.client.get(
            concept1.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=1&returnMapTypes=false')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
            ])
        )

        response = self.client.get(
            concept1.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=1&'
                           'cascadeMappings=false&cascadeHierarchy=false')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
            ])
        )

        response = self.client.get(
            concept1.uri +
            '$cascade/?method=sourceToConcepts&mapTypes=map_type1&cascadeLevels=1&returnMapTypes=map_type1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 3)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
                mapping1.uri,
            ])
        )

        response = self.client.get(
            concept1.uri +
            '$cascade/?method=sourceToConcepts&excludeMapTypes=map_type1&cascadeLevels=1&returnMapTypes=map_type2')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                mapping4.uri,
            ])
        )

        response = self.client.get(concept2.uri + '$cascade/?method=sourceMappings&cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 3)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept2.uri,
                mapping2.uri,
                mapping3.uri,
            ])
        )

        response = self.client.get(concept2.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 4)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept2.uri,
                concept1.uri,
                mapping2.uri,
                mapping3.uri,
            ])
        )

        response = self.client.get(concept3.uri + '$cascade/?method=sourceMappings&cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
                mapping6.uri,
            ])
        )

        response = self.client.get(concept3.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
                mapping6.uri,
            ])
        )

        response = self.client.get(
            concept3.uri + '$cascade/?method=sourceToConcepts&mapTypes=foobar&cascadeLevels=1&returnMapTypes=foobar')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
            ])
        )

        # bundle response
        response = self.client.get(concept3.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['resourceType'], 'Bundle')
        self.assertEqual(response.data['total'], 2)
        self.assertEqual(len(response.data['entry']), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
                mapping6.uri,
            ])
        )

        response = self.client.get(
            concept3.uri + '$cascade/?method=sourceToConcepts&mapTypes=foobar&cascadeLevels=1&returnMapTypes=foobar')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['resourceType'], 'Bundle')
        self.assertEqual(response.data['total'], 1)
        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
            ])
        )

        # hierarchy response
        response = self.client.get(concept1.uri + '$cascade/?view=hierarchy&returnMapTypes=false')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['resourceType'], 'Bundle')

        entry = response.data['entry']
        self.assertCountEqual(
            list(entry.keys()),
            ['id', 'type', 'url', 'version_url', 'terminal', 'entries', 'display_name', 'retired', 'checksums',
             'concept_class', 'datatype']
        )
        self.assertEqual(entry['id'], concept1.mnemonic)
        self.assertEqual(entry['type'], 'Concept')
        self.assertEqual(len(entry['entries']), 1)
        self.assertEqual(entry['entries'][0]['url'], concept2.url)

        # reverse ($cascade up)
        response = self.client.get(concept3.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=*&reverse=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
            ])
        )

        # reverse ($cascade up)
        response = self.client.get(concept2.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=*&reverse=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 4)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
                mapping1.uri,
                mapping2.uri,
            ])
        )

        # reverse ($cascade up)
        response = self.client.get(concept1.uri + '$cascade/?method=sourceToConcepts&cascadeLevels=*&reverse=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 4)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
                mapping1.uri,
                mapping2.uri,
            ])
        )

        # reverse hierarchy response
        response = self.client.get(concept2.uri + '$cascade/?view=hierarchy&reverse=true&returnMapTypes=false')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['resourceType'], 'Bundle')

        entry = response.data['entry']
        self.assertCountEqual(
            list(entry.keys()),
            ['id', 'type', 'url', 'version_url', 'terminal', 'entries', 'display_name', 'retired', 'checksums',
             'concept_class', 'datatype']
        )
        self.assertEqual(entry['id'], concept2.mnemonic)
        self.assertEqual(entry['type'], 'Concept')
        self.assertEqual(len(entry['entries']), 1)
        self.assertEqual(entry['entries'][0]['url'], concept1.url)

        # cascade 0
        response = self.client.get(concept3.uri + '$cascade/?cascadeLevels=0')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['resourceType'], 'Bundle')
        self.assertEqual(response.data['total'], 1)
        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
            ])
        )

        # $cascade 0 - reverse ($cascade up)
        response = self.client.get(concept1.uri + '$cascade/?cascadeLevels=0&reverse=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
            ])
        )

        # $cascade 0 - hierarchy response
        response = self.client.get(concept1.uri + '$cascade/?view=hierarchy&cascadeLevels=0')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['resourceType'], 'Bundle')

        entry = response.data['entry']
        self.assertCountEqual(
            list(entry.keys()),
            ['id', 'type', 'url', 'version_url', 'terminal', 'entries', 'display_name', 'retired', 'checksums',
             'concept_class', 'datatype']
        )
        self.assertEqual(entry['id'], concept1.mnemonic)
        self.assertEqual(entry['type'], 'Concept')
        self.assertEqual(len(entry['entries']), 0)

        # $cascade 0 - reverse hierarchy response
        response = self.client.get(concept2.uri + '$cascade/?view=hierarchy&reverse=true&cascadeLevels=0')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['resourceType'], 'Bundle')

        entry = response.data['entry']
        self.assertCountEqual(
            list(entry.keys()),
            ['id', 'type', 'url', 'version_url', 'terminal', 'entries', 'display_name', 'retired', 'checksums',
             'concept_class', 'datatype']
        )
        self.assertEqual(entry['id'], concept2.mnemonic)
        self.assertEqual(entry['type'], 'Concept')
        self.assertEqual(len(entry['entries']), 0)

        # $cascade all forward with omitIfExistsIn
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(concept2.get_latest_version())
        expansion.concepts.add(concept3)
        expansion.mappings.add(mapping2)
        expansion.mappings.add(mapping6)

        response = self.client.get(
            concept1.uri + '$cascade/?omitIfExistsIn=' + collection.uri
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 3)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                mapping1.uri,
                mapping4.uri,
            ])
        )

        response = self.client.get(
            concept1.uri + '$cascade/?view=hierarchy&omitIfExistsIn=' + collection.uri
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['entry']['url'], concept1.uri)
        self.assertEqual(len(response.data['entry']['entries']), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']['entries']]),
            sorted([
                mapping1.uri,
                mapping4.uri,
            ])
        )

        response = self.client.get(
            concept1.uri + '$cascade/?includeSelf=false&includeRetired=true&omitIfExistsIn=' + collection.uri
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 3)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                mapping1.uri,
                mapping4.uri,
            ])
        )

    def test_get_200_for_collection_version(self):  # pylint: disable=too-many-locals,too-many-statements
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source1)
        concept2 = ConceptFactory(parent=source1)
        concept3 = ConceptFactory(parent=source2)
        mapping1 = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source1, map_type='map_type1')
        mapping2 = MappingFactory(from_concept=concept2, to_concept=concept1, parent=source1, map_type='map_type1')
        mapping3 = MappingFactory(from_concept=concept2, to_concept=concept3, parent=source1, map_type='map_type1')
        mapping4 = MappingFactory(from_concept=concept1, to_concept=concept3, parent=source1, map_type='map_type2')
        mapping5 = MappingFactory(from_concept=concept3, to_concept=concept1, parent=source2, map_type='map_type2')

        collection1 = OrganizationCollectionFactory()
        expansion1 = ExpansionFactory(collection_version=collection1)
        collection2 = OrganizationCollectionFactory()
        expansion2 = ExpansionFactory(collection_version=collection2)
        expansion1.concepts.set([concept1, concept3])
        expansion1.mappings.set([mapping1, mapping4, mapping5])
        expansion2.concepts.set([concept1, concept2, concept3])
        expansion2.mappings.set([mapping1, mapping2, mapping3, mapping4, mapping5])

        response = self.client.get(
            collection1.uri + 'HEAD/concepts/' + concept1.mnemonic + '/$cascade/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([concept1.uri])
        )

        collection1.expansion_uri = expansion1.uri
        collection1.save()

        response = self.client.get(
            collection1.uri + 'HEAD/concepts/' + concept1.mnemonic + '/$cascade/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 5)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept3.uri,
                mapping1.uri,
                mapping4.uri,
                mapping5.uri
            ])
        )

        response = self.client.get(
            collection1.uri + 'HEAD/concepts/' + concept1.mnemonic + '/$cascade/?cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 4)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept3.uri,
                mapping1.uri,
                mapping4.uri,
            ])
        )

        response = self.client.get(
            collection1.uri + 'HEAD/concepts/' + concept2.mnemonic + '/$cascade/')

        self.assertEqual(response.status_code, 404)

        response = self.client.get(
            collection1.uri + 'HEAD/concepts/' + concept3.mnemonic + '/$cascade/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 5)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
                concept1.uri,
                mapping1.uri,
                mapping4.uri,
                mapping5.uri
            ])
        )

        response = self.client.get(
            collection1.uri + 'HEAD/concepts/' + concept3.mnemonic +
            '/$cascade/?mapTypes=map_type1&returnMapTypes=map_type1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 1)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
            ])
        )

        response = self.client.get(
            collection1.uri + 'HEAD/concepts/' + concept3.mnemonic + '/$cascade/?cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 3)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept3.uri,
                concept1.uri,
                mapping5.uri
            ])
        )

        collection2.expansion_uri = expansion2.uri
        collection2.save()

        response = self.client.get(
            collection2.uri + 'HEAD/concepts/' + concept1.mnemonic + '/$cascade/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 8)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
                concept3.uri,
                mapping1.uri,
                mapping2.uri,
                mapping3.uri,
                mapping4.uri,
                mapping5.uri,
            ])
        )

        response = self.client.get(
            collection2.uri +
            'HEAD/concepts/' +
            concept2.mnemonic +
            '/$cascade/?excludeMapTypes=map_type2&returnMapTypes=map_type1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 6)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
                concept3.uri,
                mapping1.uri,
                mapping2.uri,
                mapping3.uri,
            ])
        )

        response = self.client.get(
            collection2.uri + 'HEAD/concepts/' + concept2.mnemonic + '/$cascade/?reverse=true&cascadeLevels=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 3)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
                mapping1.uri,
            ])
        )

        response = self.client.get(
            collection2.uri + 'HEAD/concepts/' + concept2.mnemonic + '/$cascade/?reverse=true&cascadeLevels=2')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data['entry']), 6)
        self.assertEqual(
            sorted([data['url'] for data in response.data['entry']]),
            sorted([
                concept1.uri,
                concept2.uri,
                concept3.uri,
                mapping1.uri,
                mapping2.uri,
                mapping5.uri,
            ])
        )


@tag('es')
class ConceptListViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.patch_concept_es_mapping_for_ci()
        self.source = OrganizationSourceFactory(mnemonic='MySource')
        self.source_v1 = OrganizationSourceFactory(
            version='v1', mnemonic='MySource', organization=self.source.parent,
            released=True
        )
        self.concept1 = ConceptFactory(
            mnemonic='MyConcept1', parent=self.source, concept_class='classA', extras={'foo': 'bar'}
        )
        self.concept2 = ConceptFactory(
            mnemonic='MyConcept2', parent=self.source, concept_class='classB', extras={'bar': 'foo'}
        )
        self.source.concepts.add(self.concept1.get_latest_version())
        self.source.concepts.add(self.concept2.get_latest_version())
        self.source_v1.concepts.add(self.concept2.get_latest_version())
        ConceptDocument().update(self.source.concepts_set.all())  # needed for parallel test execution
        self.user = UserProfile.objects.filter(is_superuser=True).first()
        self.token = self.user.get_token()
        self.random_user = UserProfileFactory()

    def test_search(self):  # pylint: disable=too-many-statements
        ConceptDocument().update(self.source.concepts_set.all())

        response = self.client.get(self.source.concepts_url + '?q=MyConcept2')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept2')
        self.assertEqual(response.data[0]['uuid'], str(self.concept2.get_latest_version().id))
        self.assertEqual(response.data[0]['versioned_object_id'], self.concept2.id)

        response = self.client.get(self.source.concepts_url + '?q=MyConcept1')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept1')

        response = self.client.get(self.source.concepts_url + '?q=MyConcept1&exact_match=on')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept1')

        response = self.client.get(self.source.concepts_url + '?q=MyConcept&conceptClass=classA')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept1')

        response = self.client.get(self.source.concepts_url + '?q=MyConcept1&conceptClass=classB')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        response = self.client.get(self.source.concepts_url + '?conceptClass=classA')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept1')

        response = self.client.get(self.source.concepts_url + '?extras.foo=bar')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept1')

        response = self.client.get(self.source.concepts_url + '?extras.exists=bar')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept2')

        response = self.client.get(
            self.source.concepts_url + '?q=MyConcept&extras.exact.foo=bar&includeSearchMeta=true')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept1')
        self.assertEqual(
            response.data[0]['search_meta']['search_highlight'],
            {
                'extras.foo': ['<em>bar</em>'],
                'id': ['<em>MyConcept1</em>']
            }
        )

        response = self.client.get(
            self.source.uri + 'v1/concepts/?q=MyConcept&sortAsc=last_update',
            HTTP_AUTHORIZATION='Token ' + self.random_user.get_token(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept2')

        response = self.client.get(
            self.source.concepts_url + '?q=MyConcept&searchStatsOnly=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {
                    'name': 'high',
                    'threshold': ANY,
                    'confidence': ANY,
                    'total': ANY
                },
                {
                    'name': 'medium',
                    'threshold': ANY,
                    'confidence': ANY,
                    'total': 0
                },
                {
                    'name': 'low',
                    'threshold': 0.01,
                    'confidence': '<50.0%',
                    'total': 0
                }
            ]
        )
        self.assertTrue(response.data[0]['total'] >= 2)

        response = self.client.get(
            self.source.concepts_url + '?q=MyConcept',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)

    def test_search_with_latest_released_repo_search(self):  # pylint: disable=too-many-statements
        ConceptDocument().update(self.source.concepts_set.all())

        response = self.client.get(
            f'/concepts/?q=MyConcept&owner={self.source.parent.mnemonic}&ownerType=Organization',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept2')
        self.assertEqual(response.data[0]['uuid'], str(self.concept2.get_latest_version().id))
        self.assertEqual(response.data[0]['versioned_object_id'], self.concept2.id)

        response = self.client.get(
            f'/concepts/?q=MyConcept1&owner={self.source.parent.mnemonic}&ownerType=Organization',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        response = self.client.get(
            f'/concepts/?q=MyConcept&conceptClass=classA&owner={self.source.parent.mnemonic}&ownerType=Organization',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        response = self.client.get(
            f'/concepts/?q=MyConcept2&conceptClass=classB&owner={self.source.parent.mnemonic}&ownerType=Organization',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept2')
        self.assertEqual(response.data[0]['uuid'], str(self.concept2.get_latest_version().id))
        self.assertEqual(response.data[0]['versioned_object_id'], self.concept2.id)

        response = self.client.get(
            f'/concepts/?conceptClass=classA&owner={self.source.parent.mnemonic}&ownerType=Organization',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        response = self.client.get(
            f'/concepts/?extras.foo=bar&owner={self.source.parent.mnemonic}&ownerType=Organization',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        response = self.client.get(
            f'/concepts/?extras.exists=bar&owner={self.source.parent.mnemonic}&ownerType=Organization',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept2')

        response = self.client.get(
            self.source.concepts_url + '?q=MyConcept&extras.exact.bar=foo&includeSearchMeta=true',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept2')
        self.assertEqual(
            response.data[0]['search_meta']['search_highlight'],
            {'extras.bar': ['<em>foo</em>'], 'id': ['<em>MyConcept2</em>']}
        )

        response = self.client.get(
            self.source.uri + 'v1/concepts/?q=MyConcept&sortAsc=last_update',
            HTTP_AUTHORIZATION='Token ' + self.random_user.get_token(),
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], 'MyConcept2')

        response = self.client.get(
            self.source.concepts_url + '?q=MyConcept&searchStatsOnly=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            [
                {'name': 'high', 'threshold': ANY, 'confidence': ANY, 'total': ANY},
                {'name': 'medium', 'threshold': ANY, 'confidence': ANY, 'total': 0},
                {'name': 'low', 'threshold': 0.01, 'confidence': '<50.0%', 'total': 0}
            ]
        )
        self.assertTrue(response.data[0]['total'] >= 1)

        response = self.client.get(
            self.source.concepts_url + '?q=MyConcept',  # assumes HEAD
            HTTP_AUTHORIZATION='Token ' + self.token,
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['id'] for data in response.data]),
            sorted(['MyConcept1', 'MyConcept2'])
        )

        response = self.client.get(
            self.source.uri + 'HEAD/concepts/?q=MyConcept',
            HTTP_AUTHORIZATION='Token ' + self.token,
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['id'] for data in response.data]),
            sorted(['MyConcept1', 'MyConcept2'])
        )

        response = self.client.get(
            self.source.uri + 'v1/concepts/?q=MyConcept',
            HTTP_AUTHORIZATION='Token ' + self.token,
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

    def test_facets(self):
        ConceptDocument().update(self.source.concepts_set.all())

        response = self.client.get(
            self.source.concepts_url + '?facetsOnly=true'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data.keys()), ['facets'])
        class_a_facet = [x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classA'][0]
        self.assertEqual(class_a_facet[0], 'classA')
        self.assertTrue(class_a_facet[1] >= 1)
        self.assertFalse(class_a_facet[2])

        class_b_facet = [x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classB'][0]
        self.assertEqual(class_b_facet[0], 'classB')
        self.assertTrue(class_b_facet[1] >= 1)
        self.assertFalse(class_b_facet[2])

    def test_facets_with_latest_released_repo_search(self):
        ConceptDocument().update(self.source.concepts_set.all())

        response = self.client.get(
            f'/concepts/?facetsOnly=true&owner={self.source.parent.mnemonic}&ownerType=Organization',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data.keys()), ['facets'])

        class_b_facet = [x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classB'][0]
        self.assertEqual(class_b_facet[0], 'classB')
        self.assertTrue(class_b_facet[1] >= 1)
        self.assertFalse(class_b_facet[2])
        self.assertEqual([x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classA'], [])

        response = self.client.get(
            self.source.uri + 'HEAD/concepts/?facetsOnly=true',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data.keys()), ['facets'])

        class_a_facet = [x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classA'][0]
        self.assertEqual(class_a_facet[0], 'classA')
        self.assertTrue(class_a_facet[1] >= 1)
        self.assertFalse(class_a_facet[2])

        class_b_facet = [x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classB'][0]
        self.assertEqual(class_b_facet[0], 'classB')
        self.assertTrue(class_b_facet[1] >= 1)
        self.assertFalse(class_b_facet[2])

        response = self.client.get(
            self.source.concepts_url + '?facetsOnly=true',  # assumes HEAD
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data.keys()), ['facets'])

        class_b_facet = [x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classB'][0]
        class_a_facet = [x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classA'][0]
        self.assertEqual(class_b_facet[0], 'classB')
        self.assertTrue(class_b_facet[1] >= 1)
        self.assertFalse(class_b_facet[2])
        self.assertEqual(class_a_facet[0], 'classA')
        self.assertTrue(class_a_facet[1] >= 1)
        self.assertFalse(class_a_facet[2])

        response = self.client.get(
            self.source.uri + 'v1/concepts/?facetsOnly=true',
            HTTP_INCLUDESEARCHLATEST=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.data.keys()), ['facets'])

        class_b_facet = [x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classB'][0]
        self.assertEqual(class_b_facet[0], 'classB')
        self.assertTrue(class_b_facet[1] >= 1)
        self.assertFalse(class_b_facet[2])
        self.assertEqual([x for x in response.data['facets']['fields']['conceptClass'] if x[0] == 'classA'], [])

    def follow_pages(self, url, **headers):
        ids, pages = [], 0
        while url:
            response = self.client.get(url, **headers)
            self.assertEqual(response.status_code, 200)
            self.assertLessEqual(len(response.data), 1)
            self.assertEqual(int(response['num_returned']), len(response.data))
            ids += [concept['id'] for concept in response.data]
            pages += 1
            url = response.get('next')
        return sorted(ids), pages

    @override_settings(LIST_MAX_LIMIT=1)
    def test_page_size_capped(self):
        response = self.client.get(self.source.concepts_url + '?limit=1000')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response['num_found'], '2')
        self.assertEqual(response['pages'], '2')
        self.assertIn('limit=1000', response['next'])
        self.assertEqual(self.follow_pages(self.source.concepts_url + '?limit=1000'), (['MyConcept1', 'MyConcept2'], 2))

        # without a limit too, the default page is under the max
        self.assertEqual(self.follow_pages(self.source.concepts_url), (['MyConcept1', 'MyConcept2'], 2))
        response = self.client.get('/concepts/', HTTP_AUTHORIZATION='Token ' + self.random_user.get_token())
        self.assertEqual(len(response.data), 1)

        # search (ES) and the global list are capped the same way
        response = self.client.get(self.source.concepts_url + '?q=MyConcept&limit=1000')
        self.assertLessEqual(len(response.data), 1)
        self.assertEqual(response['pages'], response['num_found'])  # pages of one row
        response = self.client.get('/concepts/?limit=1000', HTTP_AUTHORIZATION='Token ' + self.random_user.get_token())
        self.assertEqual(len(response.data), 1)

        # a released version: later pages start where the first ended, not at the raw limit
        self.source_v1.concepts.add(self.concept1.get_latest_version())
        self.assertEqual(
            self.follow_pages(self.source.uri + 'v1/concepts/?limit=1000'), (['MyConcept1', 'MyConcept2'], 2))

        response = self.client.get(self.concept1.uri + 'versions/?limit=1000')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

    def test_page_size_up_to_max_unchanged(self):
        response = self.client.get(self.source.concepts_url + '?limit=1')
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response['pages'], '2')

        response = self.client.get(self.source.concepts_url + '?limit=100')
        self.assertEqual(len(response.data), 2)
        self.assertEqual(response['num_returned'], '2')

        response = self.client.get(self.source.concepts_url)
        self.assertEqual(len(response.data), 2)

    @override_settings(LIST_MAX_LIMIT=1)
    def test_page_size_brief_checksums_not_capped(self):
        response = self.client.get(self.source.concepts_url + '?limit=1000&brief=true&checksums=true')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)

    @override_settings(LIST_MAX_LIMIT=1)
    def test_compress_over_max_page_size_needs_permission(self):
        response = self.client.get(
            self.source.concepts_url, HTTP_COMPRESS='true', HTTP_AUTHORIZATION='Token ' + self.random_user.get_token())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'list_unpaginated_limit_reached')
        self.assertEqual(response.data['limit'], 1)
        self.assertEqual(response.data['requested'], 2)

        # someone allowed any size gets the whole list, not one capped page of it
        self.source_v1.concepts.add(self.concept1.get_latest_version())
        for url in (self.source.concepts_url + '?q=MyConcept&limit=1000', self.source.uri + 'v1/concepts/?limit=1000'):
            response = self.client.get(url, HTTP_COMPRESS='true', HTTP_AUTHORIZATION='Token ' + self.token)
            self.assertEqual(response.status_code, 200, url)
            content = json.loads(
                zipfile.ZipFile(response.rendered_content.filelike).read('export.json').decode('utf-8'))
            self.assertEqual(sorted(concept['id'] for concept in content), ['MyConcept1', 'MyConcept2'], url)


@tag('es')
@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class ConceptListCacheTest(OCLAPITestCase):
    """
    Only a default (unsearched/unfiltered) listing of a non-HEAD repo version is cached -- a version is
    frozen in time so anything is safe to cache, but caching is kept narrow on purpose (fast landing page,
    bounded redis footprint). See ListWithHeadersMixin.__can_cache and
    BaseAPIView.is_repo_version_children_request_without_any_search.
    """

    def setUp(self):
        super().setUp()
        self.patch_concept_es_mapping_for_ci()
        self.source = OrganizationSourceFactory(mnemonic='MySource')
        self.org = self.source.parent.mnemonic
        self.source_v1 = OrganizationSourceFactory(
            version='v1', mnemonic='MySource', organization=self.source.parent, released=True
        )
        self.concept = ConceptFactory(mnemonic='MyConcept1', parent=self.source)
        self.source.concepts.add(self.concept.get_latest_version())
        self.source_v1.concepts.add(self.concept.get_latest_version())
        ConceptDocument().update(self.source.concepts_set.all())
        cache.clear()

    def test_head_version_concepts_are_not_cached(self):
        body_key, headers_key = self.source.get_concepts_cache_keys()

        response = self.client.get(f'/orgs/{self.org}/sources/MySource/HEAD/concepts/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertIsNone(cache.get(body_key))
        self.assertIsNone(cache.get(headers_key))

    def test_implicit_head_concepts_are_not_cached(self):
        body_key, headers_key = self.source.get_concepts_cache_keys()

        response = self.client.get(f'/orgs/{self.org}/sources/MySource/concepts/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertIsNone(cache.get(body_key))
        self.assertIsNone(cache.get(headers_key))

    def test_repo_version_concepts_are_cached(self):
        body_key, headers_key = self.source_v1.get_concepts_cache_keys()
        self.assertIsNone(cache.get(body_key))

        response = self.client.get(f'/orgs/{self.org}/sources/MySource/v1/concepts/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(len(cache.get(body_key)), 1)
        self.assertEqual(cache.get(body_key)[0]['id'], 'MyConcept1')
        self.assertIsNotNone(cache.get(headers_key))

    def test_repo_version_concepts_are_served_from_cache(self):
        url = f'/orgs/{self.org}/sources/MySource/v1/concepts/'
        body_key, _ = self.source_v1.get_concepts_cache_keys()

        self.assertEqual(self.client.get(url).status_code, 200)

        cache.set(body_key, [{'id': 'FromCache'}])
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [{'id': 'FromCache'}])

    def test_repo_version_concepts_with_hierarchy_includes_are_not_cached(self):
        body_key, _ = self.source_v1.get_concepts_cache_keys()

        for param in ['includeParentConcepts', 'includeChildConcepts', 'includeParentConceptURLs',
                      'includeChildConceptURLs', 'includeHierarchyPath', 'includeSummary']:
            key = f'{body_key}?{param}=true'
            url = f'/orgs/{self.org}/sources/MySource/v1/concepts/?{param}=true'

            response = self.client.get(url)

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data[0]['id'], 'MyConcept1')
            self.assertIsNone(cache.get(key))

            # hierarchy fields are filtered per requester, so a cached response is never served
            cache.set(key, [{'id': 'FromCache'}])
            response = self.client.get(url)

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data[0]['id'], 'MyConcept1')

    def test_repo_version_concepts_facets_are_cached(self):
        body_key, _ = self.source_v1.get_concepts_cache_keys()
        facets_key = body_key + '?facetsOnly=true' + FACETS_CACHE_SUFFIX

        response = self.client.get(f'/orgs/{self.org}/sources/MySource/v1/concepts/?facetsOnly=true')

        self.assertEqual(response.status_code, 200)
        self.assertIn('facets', response.data)
        # cached as anyone sees them; answered as this requester (signed out: no updatedBy) sees them
        cached = cache.get(facets_key)['facets']['fields']
        self.assertLessEqual(response.data['facets']['fields'].items(), cached.items())
        self.assertIsNone(cache.get(body_key))  # facets do not collide with the plain listing

    def test_repo_version_concepts_facets_are_served_from_cache(self):
        url = f'/orgs/{self.org}/sources/MySource/v1/concepts/?facetsOnly=true'
        body_key, _ = self.source_v1.get_concepts_cache_keys()

        self.assertEqual(self.client.get(url).status_code, 200)

        cache.set(body_key + '?facetsOnly=true' + FACETS_CACHE_SUFFIX, {'facets': {'fields': {'fromCache': []}}})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'facets': {'fields': {'fromCache': []}}})

    def test_repo_version_concepts_facets_ignore_answers_cached_before(self):
        """An answer cached for one requester before facets were cached for anyone isn't read for another."""
        body_key, _ = self.source_v1.get_concepts_cache_keys()
        cache.set(body_key + '?facetsOnly=true', {'facets': {'fields': {'fromCache': []}}})

        response = self.client.get(f'/orgs/{self.org}/sources/MySource/v1/concepts/?facetsOnly=true')

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('fromCache', response.data['facets']['fields'])

    def test_head_version_concepts_facets_are_not_cached(self):
        body_key, _ = self.source.get_concepts_cache_keys()

        response = self.client.get(f'/orgs/{self.org}/sources/MySource/concepts/?facetsOnly=true')

        self.assertEqual(response.status_code, 200)
        self.assertIn('facets', response.data)
        self.assertIsNone(cache.get(body_key + '?facetsOnly=true' + FACETS_CACHE_SUFFIX))

    def test_repo_version_concepts_with_search_are_not_cached(self):
        body_key, headers_key = self.source_v1.get_concepts_cache_keys()

        response = self.client.get(f'/orgs/{self.org}/sources/MySource/v1/concepts/?q=123')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)
        self.assertIsNone(cache.get(body_key))
        self.assertIsNone(cache.get(headers_key))
        self.assertIsNone(cache.get(body_key + '?q=123'))


@tag('es')
class ConceptPropertyFilterViewTest(OCLAPITestCase):
    """
    Property filtering must follow the type declared on the source. A property declared boolean
    reaches Elasticsearch as `boolean` when extras hold `false` and as `long` when they hold `0`,
    and neither has a `.keyword` sub-field -- see OpenConceptLab/ocl_issues#2692.
    """

    def setUp(self):
        super().setUp()
        self.patch_concept_es_mapping_for_ci()
        self.source = OrganizationSourceFactory(mnemonic='PropSource')
        self.source.properties = [
            {'code': 'pt_bool', 'type': 'boolean'},
            {'code': 'pt_intbool', 'type': 'boolean'},
            {'code': 'pt_boolstr', 'type': 'boolean'},
            {'code': 'pt_str', 'type': 'string'},
            {'code': 'PtMixedCase', 'type': 'string'},
        ]
        self.source.filters = [
            {'code': 'pt_bool', 'operator': '='},
            {'code': 'pt_intbool', 'operator': '='},
            {'code': 'pt_boolstr', 'operator': '='},
            {'code': 'pt_str', 'operator': '='},
            {'code': 'PtMixedCase', 'operator': '='},
        ]
        self.source.save()

        self.false_concept = ConceptFactory(mnemonic='BoolFalse', parent=self.source, extras={'pt_bool': False})
        self.true_concept = ConceptFactory(mnemonic='BoolTrue', parent=self.source, extras={'pt_bool': True})
        self.zero_concept = ConceptFactory(mnemonic='IntZero', parent=self.source, extras={'pt_intbool': 0})
        self.one_concept = ConceptFactory(mnemonic='IntOne', parent=self.source, extras={'pt_intbool': 1})
        self.boolstr_false_concept = ConceptFactory(
            mnemonic='BoolStrFalse', parent=self.source, extras={'pt_boolstr': 'false'})
        self.boolstr_true_concept = ConceptFactory(
            mnemonic='BoolStrTrue', parent=self.source, extras={'pt_boolstr': 'true'})
        self.str_concept = ConceptFactory(mnemonic='StrFalse', parent=self.source, extras={'pt_str': 'false'})
        self.str_prefix_concept = ConceptFactory(
            mnemonic='StrPrefix', parent=self.source, extras={'pt_str': 'abcdef'})
        self.mixed_case_a_concept = ConceptFactory(
            mnemonic='MixedA', parent=self.source, extras={'PtMixedCase': 'alpha'})
        self.mixed_case_b_concept = ConceptFactory(
            mnemonic='MixedB', parent=self.source, extras={'PtMixedCase': 'beta'})
        self.bare_concept = ConceptFactory(mnemonic='NoProperty', parent=self.source, extras={})
        for concept in (
                self.false_concept, self.true_concept, self.zero_concept,
                self.one_concept, self.boolstr_false_concept, self.boolstr_true_concept,
                self.str_concept, self.str_prefix_concept,
                self.mixed_case_a_concept, self.mixed_case_b_concept, self.bare_concept
        ):
            self.source.concepts.add(concept.get_latest_version())
        ConceptDocument().update(self.source.concepts_set.all())

    def get_ids(self, query):
        response = self.client.get(self.source.concepts_url + query)
        self.assertEqual(response.status_code, 200)
        return sorted(data['id'] for data in response.data)

    def get_ordered_ids(self, query):
        response = self.client.get(self.source.concepts_url + query)
        self.assertEqual(response.status_code, 200)
        return [data['id'] for data in response.data]

    def test_boolean_property_value_match(self):
        self.assertEqual(self.get_ids('?properties__pt_bool=false'), ['BoolFalse'])
        self.assertEqual(self.get_ids('?properties__pt_bool=0'), ['BoolFalse'])
        self.assertEqual(self.get_ids('?properties__pt_bool=true'), ['BoolTrue'])
        self.assertEqual(self.get_ids('?properties__pt_bool=1'), ['BoolTrue'])

    def test_boolean_property_negation_includes_concepts_without_the_attribute(self):
        self.assertEqual(
            self.get_ids('?properties__pt_bool=!false'),
            ['BoolStrFalse', 'BoolStrTrue', 'BoolTrue', 'IntOne', 'IntZero', 'MixedA', 'MixedB',
             'NoProperty', 'StrFalse', 'StrPrefix']
        )

    def test_boolean_property_empty_value_returns_concepts_without_the_attribute(self):
        self.assertEqual(
            self.get_ids('?properties__pt_bool='),
            ['BoolStrFalse', 'BoolStrTrue', 'IntOne', 'IntZero', 'MixedA', 'MixedB', 'NoProperty',
             'StrFalse', 'StrPrefix']
        )

    def test_boolean_property_unparseable_value_does_not_error(self):
        self.assertEqual(self.get_ids('?properties__pt_bool=abc'), [])

    def test_boolean_property_facet_buckets(self):
        response = self.client.get(self.source.concepts_url + '?facetsOnly=true')

        self.assertEqual(response.status_code, 200)
        buckets = sorted(response.data['facets']['fields']['properties__pt_bool'], key=lambda bucket: bucket[0])
        self.assertEqual([bucket[0] for bucket in buckets], ['false', 'true'])
        self.assertTrue(all(bucket[1] >= 1 for bucket in buckets))

    def test_integer_valued_boolean_property_value_match(self):
        self.assertEqual(self.get_ids('?properties__pt_intbool=false'), ['IntZero'])
        self.assertEqual(self.get_ids('?properties__pt_intbool=0'), ['IntZero'])
        self.assertEqual(self.get_ids('?properties__pt_intbool=true'), ['IntOne'])
        self.assertEqual(self.get_ids('?properties__pt_intbool=1'), ['IntOne'])

    def test_integer_valued_boolean_property_negation(self):
        self.assertEqual(
            self.get_ids('?properties__pt_intbool=!false'),
            ['BoolFalse', 'BoolStrFalse', 'BoolStrTrue', 'BoolTrue', 'IntOne', 'MixedA', 'MixedB',
             'NoProperty', 'StrFalse', 'StrPrefix']
        )

    def test_integer_valued_boolean_property_does_not_error(self):
        """The declared type says boolean but the field is mapped long -- must degrade, not 400."""
        response = self.client.get(self.source.concepts_url + '?properties__pt_intbool=abc')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_integer_valued_boolean_property_facet_buckets(self):
        response = self.client.get(self.source.concepts_url + '?facetsOnly=true')

        self.assertEqual(response.status_code, 200)
        buckets = sorted(response.data['facets']['fields']['properties__pt_intbool'], key=lambda bucket: bucket[0])
        self.assertEqual([bucket[0] for bucket in buckets], ['false', 'true'])
        self.assertTrue(all(bucket[1] >= 1 for bucket in buckets))

    def test_string_property_is_unchanged(self):
        self.assertEqual(self.get_ids('?properties__pt_str=false'), ['StrFalse'])
        self.assertEqual(
            self.get_ids('?properties__pt_str=!false'),
            ['BoolFalse', 'BoolStrFalse', 'BoolStrTrue', 'BoolTrue', 'IntOne', 'IntZero', 'MixedA',
             'MixedB', 'NoProperty', 'StrPrefix']
        )

        response = self.client.get(self.source.concepts_url + '?facetsOnly=true')

        self.assertEqual(response.status_code, 200)
        buckets = sorted(response.data['facets']['fields']['properties__pt_str'], key=lambda bucket: bucket[0])
        self.assertEqual([bucket[0] for bucket in buckets], ['abcdef', 'false'])
        self.assertTrue(all(bucket[1] >= 1 for bucket in buckets))

    def test_string_valued_boolean_property_value_match(self):
        """
        A boolean-declared property whose concepts store the literal string 'true'/'false'
        (rather than a JSON boolean or 0/1) is mapped by Elasticsearch as `text`. See
        OpenConceptLab/ocl_issues#2699.
        """
        self.assertEqual(self.get_ids('?properties__pt_boolstr=false'), ['BoolStrFalse'])
        self.assertEqual(self.get_ids('?properties__pt_boolstr=0'), ['BoolStrFalse'])
        self.assertEqual(self.get_ids('?properties__pt_boolstr=true'), ['BoolStrTrue'])
        self.assertEqual(self.get_ids('?properties__pt_boolstr=1'), ['BoolStrTrue'])

    def test_string_valued_boolean_property_negation(self):
        self.assertEqual(
            self.get_ids('?properties__pt_boolstr=!false'),
            ['BoolFalse', 'BoolStrTrue', 'BoolTrue', 'IntOne', 'IntZero', 'MixedA', 'MixedB',
             'NoProperty', 'StrFalse', 'StrPrefix']
        )

    def test_string_valued_boolean_property_facet_buckets(self):
        """
        Regression test for OpenConceptLab/ocl_issues#2699: aggregating a boolean-declared
        property mapped as `text` used to raise a 400 ('Fielddata is disabled on text fields')
        because the facet aggregated the bare field instead of its `.keyword` sub-field.
        """
        response = self.client.get(self.source.concepts_url + '?facetsOnly=true')

        self.assertEqual(response.status_code, 200)
        buckets = sorted(response.data['facets']['fields']['properties__pt_boolstr'], key=lambda bucket: bucket[0])
        self.assertEqual([bucket[0] for bucket in buckets], ['false', 'true'])
        self.assertTrue(all(bucket[1] >= 1 for bucket in buckets))

    def test_property_prefix_filter_matches_same_field_as_exact_filter(self):
        """
        Regression test for OpenConceptLab/ocl_issues#2693: the prefix branch of the property
        filter queried `properties.<code>` (elasticsearch-dsl expands `properties__<code>` to
        that dotted path), while the exact-match branch queries `properties.<code>.keyword`.
        A prefix filter on a property therefore hit the wrong field.
        """
        self.assertEqual(self.get_ids('?properties__pt_str=fals*'), ['StrFalse'])

    def test_property_prefix_filter_ticket_example(self):
        """
        The literal scenario from ocl_issues#2693's acceptance criteria: a string property
        valued 'abcdef', queried as `?properties__<code>=abc*`. A trailing '*' is now treated as
        a glob-style "starts with" match (converted to a `.*` regex suffix internally, with the
        rest of the value escaped) rather than passed straight through as a raw Elasticsearch
        regexp -- otherwise `abc*` would mean "a, b, then zero-or-more c's" under regexp's
        full-string-anchored semantics, and would never match 'abcdef'.
        """
        self.assertEqual(self.get_ids('?properties__pt_str=abc*'), ['StrPrefix'])

    def test_property_prefix_filter_on_non_string_property_does_not_error(self):
        """
        Before the fix, a prefix filter on a non-string property raised a 400 ('regexp' query
        against a boolean/long field) because it targeted the raw field instead of `.keyword`.
        """
        response = self.client.get(self.source.concepts_url + '?properties__pt_bool=true*')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_non_property_prefix_filter_uses_glob_semantics_too(self):
        """
        The trailing-'*' to '.*' conversion applies to every faceted field, not just properties:
        `id` goes through the exact same regexp code path (via `additional_fields=['id', ...]`
        in get_faceted_criterion) once Elasticsearch search is engaged, and was equally unable to
        do a genuine "starts with" match before this fix (a raw regexp value of 'strpre*' does
        not match 'strprefix' under Elasticsearch's full-string-anchored regexp semantics).

        Two caveats, both out of scope for this fix and unrelated to the '*'-vs-'.*' bug:
        - `retired=false` is added here only to force the ES search path -- a bare `?id=` filter
          on a HEAD source's concept list doesn't reach get_faceted_criterion at all.
        - `id` is an analyzed field indexed lowercase, and `regexp` queries are not run through
          the field's analyzer, so the filter value must already be lowercase to match (hence
          'strpre*', not 'StrPre*'). Properties don't have this problem since they filter against
          the raw `.keyword` sub-field.
        """
        self.assertEqual(self.get_ids('?id=strpre*&retired=false'), ['StrPrefix'])

    def test_sort_by_property_uses_keyword_field(self):
        """
        Regression test for OpenConceptLab/ocl_issues#2695: sorting by `properties.<code>` used
        to return a 400 ('Fielddata is disabled on [properties.<code>]') because is_valid_sort
        accepted any `properties.`-prefixed field and passed it straight to Elasticsearch,
        without appending `.keyword` -- the only sortable variant, since a `properties.*` leaf
        with no numeric/boolean value is mapped as `text`.
        """
        response = self.client.get(self.source.concepts_url + '?sort=properties.pt_str')
        self.assertEqual(response.status_code, 200)

        ordered = self.get_ordered_ids('?sort=properties.pt_str&limit=100')
        relevant = [_id for _id in ordered if _id in ('StrFalse', 'StrPrefix')]
        self.assertEqual(relevant, ['StrPrefix', 'StrFalse'])  # 'abcdef' < 'false'

    def test_sort_by_property_explicit_keyword_is_unchanged(self):
        response = self.client.get(self.source.concepts_url + '?sort=properties.pt_str.keyword')
        self.assertEqual(response.status_code, 200)

        ordered = self.get_ordered_ids('?sort=properties.pt_str.keyword&limit=100')
        relevant = [_id for _id in ordered if _id in ('StrFalse', 'StrPrefix')]
        self.assertEqual(relevant, ['StrPrefix', 'StrFalse'])

    def test_sort_by_property_preserves_original_case(self):
        """
        The sort string used to be lowercased in full before use, so a mixed-case property code
        like 'PtMixedCase' would be turned into 'properties.ptmixedcase' -- a field name that
        doesn't exist, since Elasticsearch field names are case-sensitive and the actual indexed
        field is 'properties.PtMixedCase'.
        """
        response = self.client.get(self.source.concepts_url + '?sort=properties.PtMixedCase')
        self.assertEqual(response.status_code, 200)

        ordered = self.get_ordered_ids('?sort=properties.PtMixedCase&limit=100')
        relevant = [_id for _id in ordered if _id in ('MixedA', 'MixedB')]
        self.assertEqual(relevant, ['MixedA', 'MixedB'])  # 'alpha' < 'beta'

        ordered_desc = self.get_ordered_ids('?sort=-properties.PtMixedCase&limit=100')
        relevant_desc = [_id for _id in ordered_desc if _id in ('MixedA', 'MixedB')]
        self.assertEqual(relevant_desc, ['MixedB', 'MixedA'])

    def test_sort_by_non_property_field_is_unchanged(self):
        ordered = self.get_ordered_ids('?sort=id&limit=100')
        relevant = [_id for _id in ordered if _id in ('BoolFalse', 'BoolTrue')]
        self.assertEqual(relevant, ['BoolFalse', 'BoolTrue'])


@tag('es')
class ConceptRetiredFacetCountsTest(OCLAPITestCase):
    """
    Facet counts follow the retired rule the results follow, and the retired facet counts both values.
    See OpenConceptLab/ocl_issues#3057.
    """
    def setUp(self):
        super().setUp()
        self.patch_concept_es_mapping_for_ci()
        org = OrganizationFactory()
        self.source = OrganizationSourceFactory(organization=org, mnemonic='RetiredFacetsSource')
        concepts = [
            ConceptFactory(mnemonic='ActiveA', parent=self.source, concept_class='classA'),
            ConceptFactory(mnemonic='ActiveB', parent=self.source, concept_class='classB'),
            ConceptFactory(mnemonic='RetiredA', parent=self.source, concept_class='classA', retired=True),
        ]
        versions = [concept.get_latest_version() for concept in concepts]
        self.source.concepts.add(*versions)
        self.collection = OrganizationCollectionFactory(organization=org, mnemonic='RetiredFacetsCollection')
        self.expansion = ExpansionFactory(mnemonic='e1', collection_version=self.collection)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.expansion.concepts.add(*versions)
        ConceptDocument().update(self.source.concepts_set.all())

    def get_facet_counts(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        facets = response.data['facets']['fields']
        return (
            {value: count for value, count, _ in facets['conceptClass']},
            {value: count for value, count, _ in facets['retired']}
        )

    def get_ids(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return sorted(concept['id'] for concept in response.data)

    def test_source_facets(self):
        url = self.source.concepts_url + '?facetsOnly=true'
        both = {'false': 2, 'true': 1}

        self.assertEqual(self.get_facet_counts(url), ({'classA': 1, 'classB': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&includeRetired=false'), ({'classA': 1, 'classB': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&includeRetired=true'), ({'classA': 2, 'classB': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&retired=false'), ({'classA': 1, 'classB': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&retired=true'), ({'classA': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '&conceptClass=classA&retired=false'),
            ({'classA': 1}, {'false': 1, 'true': 1}))
        self.assertEqual(
            self.get_facet_counts(url + '&q=Active&includeRetired=true'), ({'classA': 1, 'classB': 1}, {'false': 2}))
        self.assertEqual(self.get_facet_counts(url + '&retired=1'), ({'classA': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&retired=False'), ({'classA': 1, 'classB': 1}, both))
        # the OCL Mapper sends includeRetired=false with its Retired filter
        self.assertEqual(self.get_facet_counts(url + '&includeRetired=false&retired=true'), ({'classA': 1}, both))

    def test_source_facets_agree_with_results(self):
        url = self.source.concepts_url + '?conceptClass=classA'

        self.assertEqual(self.get_ids(url), ['ActiveA'])
        self.assertEqual(self.get_ids(url + '&includeRetired=false'), ['ActiveA'])
        self.assertEqual(self.get_ids(url + '&retired=false'), ['ActiveA'])
        self.assertEqual(self.get_ids(url + '&includeRetired=true'), ['ActiveA', 'RetiredA'])
        self.assertEqual(self.get_ids(url + '&retired=true'), ['RetiredA'])
        self.assertEqual(self.get_ids(url + '&retired=True'), ['RetiredA'])
        self.assertEqual(self.get_ids(url + '&retired=0'), ['ActiveA'])
        self.assertEqual(self.get_ids(url + '&includeRetired=false&retired=true'), ['RetiredA'])

    def test_expansion_facets(self):
        url = self.expansion.url + 'concepts/?facetsOnly=true'
        both = {'false': 2, 'true': 1}

        self.assertEqual(self.get_facet_counts(url), ({'classA': 2, 'classB': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&includeRetired=true'), ({'classA': 2, 'classB': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&includeRetired=false'), ({'classA': 1, 'classB': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&retired=false'), ({'classA': 1, 'classB': 1}, both))

    def test_expansion_results(self):
        url = self.expansion.url + 'concepts/'

        self.assertEqual(self.get_ids(url), ['ActiveA', 'ActiveB', 'RetiredA'])
        self.assertEqual(self.get_ids(url + '?includeRetired=false'), ['ActiveA', 'ActiveB'])
        self.assertEqual(self.get_ids(url + '?conceptClass=classA'), ['ActiveA', 'RetiredA'])
        self.assertEqual(self.get_ids(url + '?conceptClass=classA&includeRetired=false'), ['ActiveA'])
        self.assertEqual(self.get_ids(url + '?conceptClass=classA&retired=false'), ['ActiveA'])
        self.assertEqual(self.get_ids(url + '?includeRetired=false&retired=true'), ['RetiredA'])

    def test_collection_facets_agree_with_results(self):
        url = self.collection.concepts_url
        both = {'false': 2, 'true': 1}

        self.assertEqual(self.get_ids(url), ['ActiveA', 'ActiveB', 'RetiredA'])
        self.assertEqual(self.get_facet_counts(url + '?facetsOnly=true'), ({'classA': 2, 'classB': 1}, both))
        self.assertEqual(self.get_ids(url + '?includeRetired=false'), ['ActiveA', 'ActiveB'])
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&includeRetired=false'), ({'classA': 1, 'classB': 1}, both))
        self.assertEqual(self.get_ids(url + '?conceptClass=classA'), ['ActiveA', 'RetiredA'])
        self.assertEqual(self.get_ids(url + '?conceptClass=classA&includeRetired=false'), ['ActiveA'])
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&includeRetired=true'), ({'classA': 2, 'classB': 1}, both))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&retired=false'), ({'classA': 1, 'classB': 1}, both))
        self.assertEqual(self.get_ids(url + '?conceptClass=classA&retired=false'), ['ActiveA'])

    def test_collection_search_is_its_default_expansion(self):
        other_member = ConceptFactory(mnemonic='OtherA', parent=self.source, concept_class='classA', retired=True)
        ExpansionFactory(mnemonic='e2', collection_version=self.collection).concepts.add(
            other_member.get_latest_version())
        ConceptDocument().update(self.source.concepts_set.all())
        url = self.collection.concepts_url

        self.assertEqual(self.get_ids(url + '?conceptClass=classA'), ['ActiveA', 'RetiredA'])
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true'), ({'classA': 2, 'classB': 1}, {'false': 2, 'true': 1}))

    def test_reference_search_is_not_limited_to_the_default_expansion(self):
        other_member = ConceptFactory(
            mnemonic='OtherA', parent=self.source, concept_class='classA').get_latest_version()
        ExpansionFactory(mnemonic='e2', collection_version=self.collection).concepts.add(other_member)
        reference = CollectionReference(expression=other_member.uri, collection=self.collection)
        reference.save()
        reference.concepts.add(other_member)
        ConceptDocument().update(self.source.concepts_set.all())

        self.assertIn(
            'OtherA', self.get_ids(self.collection.uri + f'references/{reference.id}/concepts/?conceptClass=classA'))
        versioned_url = self.collection.uri + f'HEAD/references/{reference.id}/concepts/?conceptClass=classA'
        self.assertNotIn('OtherA', self.get_ids(versioned_url))  # a version in the URL: its default expansion

    def test_reference_members_follow_include_retired(self):
        members = list(self.expansion.concepts.filter(mnemonic__in=['ActiveA', 'RetiredA']))
        reference = CollectionReference(expression=members[0].uri, collection=self.collection)
        reference.save()
        reference.concepts.add(*members)
        url = self.collection.uri + f'references/{reference.id}/concepts/'

        self.assertEqual(self.get_ids(url), ['ActiveA', 'RetiredA'])  # the database list
        self.assertEqual(self.get_ids(url + '?includeRetired=false'), ['ActiveA'])

    def test_global_facets(self):
        url = f'/concepts/?facetsOnly=true&owner={self.source.organization.mnemonic}'
        both = {'false': 2, 'true': 1}

        self.assertEqual(self.get_facet_counts(url), ({'classA': 1, 'classB': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&includeRetired=true'), ({'classA': 2, 'classB': 1}, both))
        self.assertEqual(self.get_facet_counts(url + '&includeRetired=false&retired=true'), ({'classA': 1}, both))

    def test_user_shortcut_collection_search_is_its_default_expansion(self):
        user = UserProfileFactory()
        collection = UserCollectionFactory(user=user, mnemonic='RetiredFacetsUserCollection')
        expansion = ExpansionFactory(mnemonic='e1', collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(*self.expansion.concepts.all())
        ExpansionFactory(mnemonic='e2', collection_version=collection).concepts.add(ConceptFactory(
            mnemonic='OtherA', parent=self.source, concept_class='classA', retired=True).get_latest_version())
        ConceptDocument().update(self.source.concepts_set.all())
        self.client.credentials(HTTP_AUTHORIZATION='Token ' + user.get_token())
        url = '/user/collections/RetiredFacetsUserCollection/concepts/'

        self.assertEqual(self.get_ids(url + '?conceptClass=classA'), ['ActiveA', 'RetiredA'])
        self.assertEqual(self.get_ids(url + '?conceptClass=classA&includeRetired=false'), ['ActiveA'])
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true'), ({'classA': 2, 'classB': 1}, {'false': 2, 'true': 1}))

    def test_collection_facet_viewable_recount_follows_the_retired_rule(self):
        url = self.source.concepts_url + '?facetsOnly=true'
        name = self.collection.mnemonic

        def collection_count(query):
            response = self.client.get(url + query)  # not staff: the collection facet is recounted
            self.assertEqual(response.status_code, 200)
            return {value: count for value, count, _ in response.data['facets']['fields']['collection']}.get(name)

        self.assertEqual(collection_count(''), 2)
        self.assertEqual(collection_count('&includeRetired=false'), 2)
        self.assertEqual(collection_count('&includeRetired=true'), 3)

    def test_retired_filter_key_in_any_case(self):
        url = self.source.concepts_url

        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&Retired=false'),
            ({'classA': 1, 'classB': 1}, {'false': 2, 'true': 1}))
        self.assertEqual(
            self.get_facet_counts(url + '?facetsOnly=true&Retired=true'), ({'classA': 1}, {'false': 2, 'true': 1}))
        self.assertEqual(self.get_ids(url + '?conceptClass=classA&Retired=true'), ['RetiredA'])
        self.assertEqual(self.get_ids(url + '?conceptClass=classA&Retired=false&retired=true'), ['RetiredA'])


class ConceptNameRetrieveUpdateDestroyViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.name = ConceptNameFactory.build(locale='fr', name='froobar')
        self.concept = ConceptFactory(names=[self.name])
        self.name = self.concept.names.first()
        self.token = self.concept.created_by.get_token()
        self.url = f'{self.concept.url}names/{self.name.id}/'

    def test_get_404(self):
        response = self.client.get(
            '/orgs/foo/sources/source/concepts/1234/names/1234/',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 404)
        response = self.client.get(
            self.concept.url + 'names/1234/',
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 404)

    def test_get_200(self):
        self.assertEqual(self.concept.versions.count(), 1)

        response = self.client.get(
            self.url,
            HTTP_AUTHORIZATION='Token ' + self.token,

        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.name.id))
        self.assertEqual(response.data['type'], 'ConceptName')
        self.assertEqual(response.data['name'], 'froobar')
        self.assertEqual(response.data['locale'], 'fr')

    def test_put_200(self):
        self.assertEqual(self.concept.versions.count(), 1)

        response = self.client.put(
            self.url,
            {'name': 'brar'},
            HTTP_AUTHORIZATION='Token ' + self.token,

        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.concept.versions.count(), 2)
        self.assertEqual(self.concept.get_latest_version().names.first().name, 'brar')
        self.assertEqual(self.concept.get_latest_version().names.first().retired, False)
        self.assertEqual(self.concept.get_latest_version().prev_version.names.first().name, 'froobar')
        self.assertEqual(self.concept.get_latest_version().prev_version.names.first().retired, False)
        self.assertEqual(self.concept.names.first().name, 'brar')
        self.assertEqual(self.concept.names.first().retired, False)

    def test_a_label_stays_on_its_concept(self):
        ConceptDescriptionFactory(concept=self.concept, name='desc', locale='en')
        other = ConceptFactory(
            public_access=ACCESS_TYPE_NONE, names=[ConceptNameFactory.build()],
            descriptions=[ConceptDescriptionFactory.build()])
        others = [other, other.get_latest_version()]

        def get_labels():
            return [list(labels.values()) for concept in others for labels in (concept.names, concept.descriptions)]

        labels = get_labels()
        for kind, field in (('names', 'name'), ('descriptions', 'description')):
            for method in ('put', 'patch'):
                for concept in others:
                    text = f'{method} {concept.id}'
                    with self.subTest(kind=kind, method=method, concept=concept.version):
                        response = getattr(self.client, method)(
                            f'{self.concept.url}{kind}/{getattr(self.concept, kind).first().id}/',
                            {field: text, 'concept_id': concept.id, 'concept': concept.id},
                            HTTP_AUTHORIZATION='Token ' + self.token)

                        self.assertEqual(response.status_code, 200, response.data)
                        self.assertEqual(get_labels(), labels)
                        self.assertEqual([row.name for row in getattr(self.concept, kind).all()], [text])

    def test_put_200_name_type(self):
        self.assertEqual(self.concept.versions.count(), 1)

        response = self.client.put(
            self.url,
            {'name_type': 'Fully Specified', 'name': 'brar'},
            HTTP_AUTHORIZATION='Token ' + self.token,

        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['name'], 'brar')
        self.assertEqual(response.data['name_type'], 'Fully Specified')
        self.assertEqual(self.concept.versions.count(), 2)
        self.assertEqual(self.concept.get_latest_version().names.first().type, 'Fully Specified')
        self.assertEqual(self.concept.names.first().type, 'Fully Specified')

    def test_patch_200_name_type(self):
        self.assertEqual(self.concept.versions.count(), 1)

        response = self.client.patch(
            self.url,
            {'name_type': 'Short'},
            HTTP_AUTHORIZATION='Token ' + self.token,

        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['name'], 'froobar')
        self.assertEqual(response.data['name_type'], 'Short')
        self.assertEqual(self.concept.versions.count(), 2)
        self.assertEqual(self.concept.get_latest_version().names.first().type, 'Short')
        self.assertEqual(self.concept.names.first().type, 'Short')

    def test_put_200_retired(self):
        self.assertEqual(self.concept.versions.count(), 1)
        self.assertEqual(self.concept.names.count(), 1)
        self.assertEqual(self.concept.active_names.count(), 1)

        response = self.client.put(
            self.url,
            {'retired': True},
            HTTP_AUTHORIZATION='Token ' + self.token,

        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'names': ['A concept must have at least one name']})
        self.assertEqual(self.concept.versions.count(), 1)

        name2 = ConceptNameFactory(locale='fr', name='retraité', concept=self.concept)
        ConceptNameFactory(locale='fr', name='retraité', concept=self.concept.get_latest_version())
        self.assertEqual(self.concept.names.count(), 2)
        self.assertEqual(self.concept.active_names.count(), 2)

        response = self.client.put(
            self.concept.uri + f'names/{name2.id}/',
            {'retired': True},
            HTTP_AUTHORIZATION='Token ' + self.token,

        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.concept.versions.count(), 2)
        self.assertEqual(self.concept.get_latest_version().active_names.count(), 1)
        self.assertEqual(self.concept.get_latest_version().active_names.first().name, 'froobar')
        self.assertEqual(self.concept.get_latest_version().active_names.first().retired, False)
        self.assertEqual(self.concept.get_latest_version().active_names.first().retire_reason, None)
        self.assertEqual(self.concept.get_latest_version().retired_names.first().name, 'retraité')
        self.assertEqual(self.concept.get_latest_version().retired_names.first().retired, True)
        self.assertEqual(self.concept.get_latest_version().retired_names.first().retire_reason, None)
        self.assertEqual(self.concept.get_latest_version().prev_version.active_names.count(), 2)
        self.assertEqual(self.concept.active_names.count(), 1)
        self.assertEqual(self.concept.active_names.first().name, 'froobar')
        self.assertEqual(self.concept.retired_names.first().name, 'retraité')

    def test_put_200_retired_with_reason(self):
        self.assertEqual(self.concept.versions.count(), 1)
        self.assertEqual(self.concept.names.count(), 1)
        self.assertEqual(self.concept.active_names.count(), 1)

        response = self.client.put(
            self.url,
            {'retired': True, 'retire_reason': 'Not needed!'},
            HTTP_AUTHORIZATION='Token ' + self.token,

        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'names': ['A concept must have at least one name']})
        self.assertEqual(self.concept.versions.count(), 1)

        name2 = ConceptNameFactory(locale='fr', name='retraité', concept=self.concept)
        ConceptNameFactory(locale='fr', name='retraité', concept=self.concept.get_latest_version())
        self.assertEqual(self.concept.names.count(), 2)
        self.assertEqual(self.concept.active_names.count(), 2)

        response = self.client.put(
            self.concept.uri + f'names/{name2.id}/',
            {'retired': True, 'retire_reason': 'Not needed!'},
            HTTP_AUTHORIZATION='Token ' + self.token,

        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.concept.versions.count(), 2)
        self.assertEqual(self.concept.get_latest_version().active_names.count(), 1)
        self.assertEqual(self.concept.get_latest_version().active_names.first().name, 'froobar')
        self.assertEqual(self.concept.get_latest_version().active_names.first().retired, False)
        self.assertEqual(self.concept.get_latest_version().active_names.first().retire_reason, None)
        self.assertEqual(self.concept.get_latest_version().retired_names.first().name, 'retraité')
        self.assertEqual(self.concept.get_latest_version().retired_names.first().retired, True)
        self.assertEqual(self.concept.get_latest_version().retired_names.first().retire_reason, 'Not needed!')
        self.assertEqual(self.concept.get_latest_version().prev_version.active_names.count(), 2)
        self.assertEqual(self.concept.active_names.count(), 1)
        self.assertEqual(self.concept.active_names.first().name, 'froobar')
        self.assertEqual(self.concept.retired_names.first().name, 'retraité')

    def test_put_retire_update_and_unretire_preserves_name_retire_reason(self):  # pylint: disable=too-many-statements
        self.assertEqual(self.concept.versions.count(), 1)

        name2 = ConceptNameFactory(locale='fr', name='retraité', concept=self.concept)
        ConceptNameFactory(locale='fr', name='retraité', concept=self.concept.get_latest_version())
        retire_reason = 'Not needed!'

        response = self.client.put(
            self.concept.uri + f'names/{name2.id}/',
            {'retired': True, 'retire_reason': retire_reason},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)

        latest_version = self.concept.get_latest_version()
        retired_name = latest_version.retired_names.get(locale='fr')
        prev_version = latest_version.prev_version
        prev_active_name = prev_version.active_names.get(locale='fr', name='retraité')

        self.assertEqual(self.concept.versions.count(), 2)
        self.assertTrue(retired_name.retired)
        self.assertEqual(retired_name.retire_reason, retire_reason)
        self.assertTrue(self.concept.retired_names.get(locale='fr').retired)
        self.assertEqual(self.concept.retired_names.get(locale='fr').retire_reason, retire_reason)
        self.assertFalse(prev_active_name.retired)
        self.assertIsNone(prev_active_name.retire_reason)

        response = self.client.patch(
            self.concept.uri + f'names/{self.concept.retired_names.get(locale="fr").id}/',
            {'name_type': 'Short'},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)

        latest_version = self.concept.get_latest_version()
        updated_retired_name = latest_version.retired_names.get(locale='fr')
        retired_prev_version = latest_version.prev_version
        retired_prev_name = retired_prev_version.retired_names.get(locale='fr')
        original_prev_name = retired_prev_version.prev_version.active_names.get(locale='fr', name='retraité')

        self.assertEqual(self.concept.versions.count(), 3)
        self.assertTrue(updated_retired_name.retired)
        self.assertEqual(updated_retired_name.retire_reason, retire_reason)
        self.assertEqual(updated_retired_name.type, 'Short')
        self.assertTrue(self.concept.retired_names.get(locale='fr').retired)
        self.assertEqual(self.concept.retired_names.get(locale='fr').retire_reason, retire_reason)
        self.assertEqual(self.concept.retired_names.get(locale='fr').type, 'Short')
        self.assertTrue(retired_prev_name.retired)
        self.assertEqual(retired_prev_name.retire_reason, retire_reason)
        self.assertIsNone(original_prev_name.retire_reason)
        self.assertFalse(original_prev_name.retired)

        response = self.client.patch(
            self.concept.uri + f'names/{self.concept.retired_names.get(locale="fr").id}/',
            {'retired': False},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 200)

        latest_version = self.concept.get_latest_version()
        unretired_name = latest_version.active_names.get(locale='fr', name='retraité')
        unretired_prev_version = latest_version.prev_version
        unretired_prev_name = unretired_prev_version.retired_names.get(locale='fr')
        original_prev_name = unretired_prev_version.prev_version.retired_names.get(locale='fr')

        self.assertEqual(self.concept.versions.count(), 4)
        self.assertFalse(unretired_name.retired)
        self.assertEqual(unretired_name.retire_reason, 'Not needed!')
        self.assertEqual(unretired_name.type, 'Short')
        self.assertFalse(self.concept.active_names.get(locale='fr', name='retraité').retired)
        self.assertEqual(self.concept.active_names.get(locale='fr', name='retraité').retire_reason, 'Not needed!')
        self.assertEqual(self.concept.active_names.get(locale='fr', name='retraité').type, 'Short')
        self.assertTrue(unretired_prev_name.retired)
        self.assertEqual(unretired_prev_name.retire_reason, retire_reason)
        self.assertTrue(original_prev_name.retired)
        self.assertEqual(original_prev_name.retire_reason, retire_reason)

    def test_delete_204(self):
        self.assertEqual(self.concept.versions.count(), 1)

        response = self.client.delete(
            self.url,
            HTTP_AUTHORIZATION='Token ' + self.token,

        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'names': ['A concept must have at least one name']})

        name2 = ConceptNameFactory(locale='fr', name='retraité', concept=self.concept)
        ConceptNameFactory(locale='fr', name='retraité', concept=self.concept.get_latest_version())
        self.assertEqual(self.concept.names.count(), 2)

        response = self.client.delete(
            self.concept.uri + f'names/{name2.id}/',
            HTTP_AUTHORIZATION='Token ' + self.token,

        )
        self.assertEqual(response.status_code, 204)

        self.assertEqual(self.concept.versions.count(), 2)
        self.assertEqual(self.concept.get_latest_version().active_names.count(), 1)
        self.assertEqual(self.concept.get_latest_version().active_names.first().name, 'froobar')
        self.assertEqual(self.concept.get_latest_version().active_names.first().retired, False)
        self.assertEqual(self.concept.get_latest_version().active_names.first().retire_reason, None)
        self.assertEqual(self.concept.get_latest_version().retired_names.first().name, 'retraité')
        self.assertEqual(self.concept.get_latest_version().retired_names.first().retired, True)
        self.assertEqual(self.concept.get_latest_version().retired_names.first().retire_reason, None)
        self.assertEqual(self.concept.get_latest_version().prev_version.active_names.count(), 2)
        self.assertEqual(self.concept.active_names.count(), 1)
        self.assertEqual(self.concept.active_names.first().name, 'froobar')
        self.assertEqual(self.concept.retired_names.first().name, 'retraité')

    def test_delete_204_with_retire_reason(self):
        self.assertEqual(self.concept.versions.count(), 1)

        response = self.client.delete(
            self.url,
            {'retire_reason': 'Not needed!'},
            HTTP_AUTHORIZATION='Token ' + self.token,

        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'names': ['A concept must have at least one name']})

        name2 = ConceptNameFactory(locale='fr', name='retraité', concept=self.concept)
        ConceptNameFactory(locale='fr', name='retraité', concept=self.concept.get_latest_version())
        self.assertEqual(self.concept.names.count(), 2)

        response = self.client.delete(
            self.concept.uri + f'names/{name2.id}/',
            {'retire_reason': 'Not needed!'},
            HTTP_AUTHORIZATION='Token ' + self.token,

        )
        self.assertEqual(response.status_code, 204)

        self.assertEqual(self.concept.versions.count(), 2)
        self.assertEqual(self.concept.get_latest_version().active_names.count(), 1)
        self.assertEqual(self.concept.get_latest_version().active_names.first().name, 'froobar')
        self.assertEqual(self.concept.get_latest_version().active_names.first().retired, False)
        self.assertEqual(self.concept.get_latest_version().active_names.first().retire_reason, None)
        self.assertEqual(self.concept.get_latest_version().retired_names.first().name, 'retraité')
        self.assertEqual(self.concept.get_latest_version().retired_names.first().retired, True)
        self.assertEqual(self.concept.get_latest_version().retired_names.first().retire_reason, 'Not needed!')
        self.assertEqual(self.concept.get_latest_version().prev_version.active_names.count(), 2)
        self.assertEqual(self.concept.active_names.count(), 1)
        self.assertEqual(self.concept.active_names.first().name, 'froobar')
        self.assertEqual(self.concept.retired_names.first().name, 'retraité')


class ConceptReactivateViewTest(OCLAPITestCase):
    def test_put(self):
        name = ConceptNameFactory.build()
        concept = ConceptFactory(retired=True, names=[name])
        self.assertTrue(concept.retired)
        self.assertTrue(concept.get_latest_version().retired)
        token = concept.created_by.get_token()

        response = self.client.put(
            concept.url + 'reactivate/',
            HTTP_AUTHORIZATION='Token ' + token,
        )

        self.assertEqual(response.status_code, 204)
        concept.refresh_from_db()
        self.assertFalse(concept.retired)
        self.assertFalse(concept.get_latest_version().retired)
        self.assertTrue(concept.get_latest_version().prev_version.retired)

        response = self.client.put(
            concept.url + 'reactivate/',
            HTTP_AUTHORIZATION='Token ' + token,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'__all__': 'Concept is already not retired'})


class ConceptParentsViewTest(OCLAPITestCase):
    def test_get_200_source_version_preserves_parent_before_move(self):
        source = OrganizationSourceFactory()
        old_parent = ConceptFactory(parent=source, mnemonic='old-parent')
        new_parent = ConceptFactory(parent=source, mnemonic='new-parent')
        child = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'child', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', locale_preferred=True)],
            'parent_concept_urls': [old_parent.uri]
        })
        version1 = OrganizationSourceFactory(version='v1', mnemonic=source.mnemonic, organization=source.organization)
        version1.seed_concepts(index=False)
        token = UserProfile.objects.filter(is_superuser=True).first().get_token()
        updated = self.client.patch(
            child.uri, {'parent_concept_urls': [new_parent.uri], 'update_comment': 'Move parent'},
            HTTP_AUTHORIZATION='Token ' + token, format='json'
        )
        self.assertEqual(updated.status_code, 200, updated.data)

        version_parents = self.client.get(f'{version1.uri}concepts/{child.mnemonic}/parents/')
        head_parents = self.client.get(f'{source.uri}concepts/{child.mnemonic}/parents/')
        self.assertEqual(version_parents.status_code, 200)
        self.assertEqual(head_parents.status_code, 200)
        self.assertEqual([data['id'] for data in version_parents.data], ['old-parent'])
        self.assertEqual([data['id'] for data in head_parents.data], ['new-parent'])

    def test_get_200(self):
        parent_concept1 = ConceptFactory()
        parent_concept2 = ConceptFactory()
        child_concept = ConceptFactory()
        child_concept.parent_concepts.set([parent_concept1, parent_concept2])

        response = self.client.get(child_concept.url + 'parents/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data]),
            sorted([parent_concept1.uri, parent_concept2.uri])
        )

        response = self.client.get(parent_concept1.url + 'parents/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

    def test_get_200_paged(self):
        child_concept = ConceptFactory()
        parents = [ConceptFactory() for _ in range(3)]
        child_concept.parent_concepts.set(parents)

        first_page = self.client.get(child_concept.url + 'parents/?limit=2')
        second_page = self.client.get(child_concept.url + 'parents/?limit=2&page=2')

        self.assertEqual(first_page.status_code, 200)
        self.assertEqual(first_page['num_found'], '3')
        self.assertEqual(len(first_page.data), 2)
        self.assertEqual(len(second_page.data), 1)
        self.assertEqual(
            sorted(data['url'] for data in [*first_page.data, *second_page.data]),
            sorted(parent.uri for parent in parents)
        )


class ConceptChildrenViewTest(OCLAPITestCase):
    def test_get_200_source_version_lists_only_its_own_children(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)

        def new_child(mnemonic):
            return Concept.persist_new({
                **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': mnemonic, 'parent': source,
                'names': [ConceptNameFactory.build(locale='en', locale_preferred=True)],
                'parent_concept_urls': [parent_concept.uri]
            })

        new_child('old-child')
        version1 = OrganizationSourceFactory(version='v1', mnemonic=source.mnemonic, organization=source.organization)
        version1.seed_concepts(index=False)
        new_child('new-child')  # added after v1, under the unchanged parent that v1 shares with HEAD

        version1_children = self.client.get(f'{version1.uri}concepts/{parent_concept.mnemonic}/children/')
        head_children = self.client.get(f'{source.uri}concepts/{parent_concept.mnemonic}/children/')

        self.assertEqual([data['id'] for data in version1_children.data], ['old-child'])
        self.assertEqual(sorted(data['id'] for data in head_children.data), ['new-child', 'old-child'])

    def test_get_200(self):
        parent_concept = ConceptFactory()
        child_concept1 = ConceptFactory()
        child_concept2 = ConceptFactory()
        child_concept1.parent_concepts.set([parent_concept])
        child_concept2.parent_concepts.set([parent_concept])

        response = self.client.get(parent_concept.url + 'children/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data]),
            sorted([child_concept1.uri, child_concept2.uri])
        )

        response = self.client.get(child_concept1.url + 'children/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

    def test_get_200_paged_with_has_children(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        children = [ConceptFactory(parent=source, mnemonic=f'c{i}') for i in range(3)]
        for child in children:
            child.parent_concepts.set([parent_concept])
        ConceptFactory(parent=source).parent_concepts.set([children[0]])

        response = self.client.get(parent_concept.url + 'children/?limit=2')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['num_found'], '3')
        self.assertEqual(response['num_returned'], '2')
        self.assertIn('page=2', response['next'])
        self.assertEqual([data['id'] for data in response.data], ['c0', 'c1'])
        self.assertEqual([data['has_children'] for data in response.data], [True, False])

        response = self.client.get(parent_concept.url + 'children/?limit=2&page=2')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['num_returned'], '1')
        self.assertEqual([data['id'] for data in response.data], ['c2'])
        self.assertEqual([data['has_children'] for data in response.data], [False])

    def test_get_200_pages_are_stable_for_the_same_mnemonic(self):
        parent_concept = ConceptFactory()
        children = [ConceptFactory(mnemonic='same') for _ in range(3)]  # each in its own source
        for child in children:
            child.parent_concepts.set([parent_concept])

        with CaptureQueriesContext(connection) as queries:
            pages = [self.client.get(f'{parent_concept.url}children/?limit=1&page={page}') for page in (1, 2, 3)]

        self.assertTrue(
            any('ORDER BY "concepts"."mnemonic" ASC, "concepts"."id" ASC' in query['sql'] for query in queries))
        self.assertEqual(
            [page.data[0]['uuid'] for page in pages], [str(child.id) for child in sorted(children, key=lambda c: c.id)])

    @patch('core.common.mixins.write_csv_to_s3', return_value='https://csv-url')
    def test_csv_has_no_has_children_column(self, write_csv_mock):
        parent_concept = ConceptFactory()
        ConceptFactory().parent_concepts.set([parent_concept])

        self.client.get(parent_concept.url + 'children/?csv=true')

        write_csv_mock.assert_called_once()
        rows = list(write_csv_mock.call_args.args[0])
        self.assertEqual(len(rows), 1)
        self.assertNotIn('has_children_annotated', rows[0])

    def test_get_200_includes_retired_children(self):
        parent_concept = ConceptFactory()
        retired_child = ConceptFactory(retired=True)
        retired_child.parent_concepts.set([parent_concept])

        response = self.client.get(parent_concept.url + 'children/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual([data['url'] for data in response.data], [retired_child.uri])
        self.assertTrue(response.data[0]['retired'])


class ConceptCollectionMembershipViewTest(OCLAPITestCase):
    def test_get_200(self):
        parent = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=parent)
        concept2 = ConceptFactory()  # random owner/parent
        collection1 = OrganizationCollectionFactory(organization=parent.organization)
        expansion1 = ExpansionFactory(collection_version=collection1)
        collection1.expansion_uri = expansion1.uri
        collection1.save()
        collection2 = OrganizationCollectionFactory(organization=parent.organization)
        expansion2 = ExpansionFactory(collection_version=collection2)
        collection2.expansion_uri = expansion2.uri
        collection2.save()
        collection3 = OrganizationCollectionFactory()  # random owner/parent
        expansion3 = ExpansionFactory(collection_version=collection3)
        collection3.expansion_uri = expansion3.uri
        collection3.save()
        expansion1.concepts.add(concept1)
        expansion2.concepts.add(concept1)
        expansion3.concepts.add(concept1)
        expansion1.concepts.add(concept2)
        expansion2.concepts.add(concept2)
        expansion3.concepts.add(concept2)

        response = self.client.get(concept1.url + 'collection-versions/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data]),
            sorted([collection2.url, collection1.url])
        )

        response = self.client.get(concept2.url + 'collection-versions/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)


class ConceptCollectionMembershipFiltersTest(OCLAPITestCase):
    """A concept's collection versions by owner, released state and concept version (ownerUrl, released,
    anyConceptVersion), each saying which of the concept's rows it holds."""
    def setUp(self):
        super().setUp()
        self.org = OrganizationFactory(mnemonic='MemberOrg')
        self.other_org = OrganizationFactory(mnemonic='OtherOrg')
        self.source = OrganizationSourceFactory(organization=self.org, mnemonic='MemberSource')
        self.concept = ConceptFactory(parent=self.source, mnemonic='c1')
        self.latest = self.concept.get_latest_version()
        self.old = ConceptFactory(
            parent=self.source, mnemonic='c1', version='old', versioned_object=self.concept, is_latest_version=False)

    @staticmethod
    def make_version(concepts, owner=None, mnemonic='coll', version='v1', released=True, **kwargs):
        collection_factory = UserCollectionFactory if isinstance(owner, UserProfile) else OrganizationCollectionFactory
        owner_kwargs = {'user': owner} if isinstance(owner, UserProfile) else {'organization': owner}
        collection_version = collection_factory(
            **owner_kwargs, mnemonic=mnemonic, version=version, released=released, **kwargs)
        expansion = ExpansionFactory(collection_version=collection_version)
        expansion.concepts.add(*concepts)
        collection_version.expansion_uri = expansion.uri
        collection_version.save()
        return collection_version

    def get(self, url, user=None, **params):
        headers = {'HTTP_AUTHORIZATION': 'Token ' + user.get_token()} if user else {}
        response = self.client.get(url + 'collection-versions/', params, **headers)
        self.assertEqual(response.status_code, 200, response.data)
        return sorted((data['version_url'], data['concept_version_url']) for data in response.data)

    def test_default_lists_the_source_owner_s_versions_holding_this_content(self):
        """A version pinned to a source release holds the latest version row, which has HEAD's content."""
        pinned = self.make_version([self.latest], self.org, 'pinned')
        live = self.make_version([self.concept], self.org, 'live', version=HEAD, released=False)
        self.make_version([self.old], self.org, 'older')
        self.make_version([self.concept], self.other_org, 'elsewhere')

        self.assertEqual(self.get(self.concept.uri), sorted([
            (pinned.uri, self.latest.uri), (live.uri, self.concept.uri)]))
        self.assertEqual(self.get(self.latest.uri), self.get(self.concept.uri))

    def test_an_older_version_matches_only_versions_holding_it(self):
        older = self.make_version([self.old], self.org, 'older')
        self.make_version([self.latest], self.org, 'pinned')

        self.assertEqual(self.get(self.old.uri), [(older.uri, self.old.uri)])

    def test_any_concept_version_adds_versions_holding_its_other_rows(self):
        pinned = self.make_version([self.latest], self.org, 'pinned')
        older = self.make_version([self.old], self.org, 'older')

        expected = sorted([(pinned.uri, self.latest.uri), (older.uri, self.old.uri)])
        self.assertEqual(self.get(self.concept.uri, anyConceptVersion='true'), expected)
        self.assertEqual(self.get(self.old.uri, anyConceptVersion='true'), expected)

    def test_a_version_holding_several_rows_names_the_one_with_this_content(self):
        both = self.make_version([self.old, self.latest], self.org, 'both')

        self.assertEqual(self.get(self.concept.uri, anyConceptVersion='true'), [(both.uri, self.latest.uri)])
        self.assertEqual(self.get(self.old.uri, anyConceptVersion='true'), [(both.uri, self.old.uri)])

    def test_released_keeps_released_or_unreleased_versions(self):
        released = self.make_version([self.concept], self.org, 'coll', version='v1')
        unreleased = self.make_version([self.concept], self.org, 'coll', version='v2', released=False)
        head = self.make_version([self.concept], self.org, 'coll', version=HEAD, released=False)

        self.assertEqual(self.get(self.concept.uri, released='true'), [(released.uri, self.concept.uri)])
        self.assertEqual(self.get(self.concept.uri, released='false'), sorted([
            (unreleased.uri, self.concept.uri), (head.uri, self.concept.uri)]))
        self.assertEqual(len(self.get(self.concept.uri)), 3)

    def test_head_is_unreleased_whatever_its_stored_flag(self):
        head = self.make_version([self.concept], self.org, 'coll', version=HEAD, released=True)
        unset = self.make_version([self.concept], self.org, 'coll', version='v1', released=None)

        self.assertEqual(self.get(self.concept.uri, released='true'), [])
        self.assertEqual(self.get(self.concept.uri, released='false'), sorted([
            (head.uri, self.concept.uri), (unset.uri, self.concept.uri)]))

    def test_q_narrows_the_list_to_collections_matching_it_newest_first(self):
        older = self.make_version([self.concept], self.other_org, 'diabetes-set', version='v1')
        newer = self.make_version([self.concept], self.org, 'lab', version='v1', name='Diabetes labs')
        self.make_version([self.concept], self.org, 'other', version='v1')

        response = self.client.get(self.concept.uri + 'collection-versions/', {'ownerUrl': '*', 'q': 'diab'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [(data['version_url'], data['concept_version_url']) for data in response.data],
            [(newer.uri, self.concept.uri), (older.uri, self.concept.uri)])

    def test_q_also_matches_the_owner(self):
        other = self.make_version([self.concept], self.other_org, 'labs', version='v1')
        self.make_version([self.concept], self.org, 'labs', version='v1')

        self.assertEqual(self.get(self.concept.uri, ownerUrl='*', q='otherorg'), [(other.uri, self.concept.uri)])

    def test_any_concept_version_leaves_out_a_deleted_row(self):
        self.make_version([self.old], self.org, 'older')
        Concept.objects.filter(id=self.old.id).update(is_active=False)

        self.assertEqual(self.get(self.concept.uri, anyConceptVersion='true'), [])

    def csv_export(self, **params):
        """The rows of the CSV export of this concept's collection versions, its header first."""
        exports = {}

        def upload(key, file_path=None, **kwargs):  # pylint: disable=unused-argument
            with open(file_path, 'rb') as file:
                exports[key] = file.read()

        export_service = Mock(upload_file=upload, url_for=lambda key: 'https://exports.test/' + key)
        with patch('core.common.utils.get_export_service', return_value=export_service):
            response = self.client.get(self.concept.uri + 'collection-versions/', {'csv': 'true', **params})
        self.assertEqual(response.status_code, 200, response.data)
        with zipfile.ZipFile(io.BytesIO(exports[response.data['url'].removeprefix('https://exports.test/')])) \
                as zip_file, zip_file.open(zip_file.namelist()[0]) as csv_file:
            return list(csv.reader(io.TextIOWrapper(csv_file, 'utf-8-sig')))

    def test_any_concept_version_keeps_what_this_version_lists(self):
        """HEAD dropped by an import is inactive, but a collection version can still hold it."""
        release = OrganizationSourceFactory(version='v1', mnemonic=self.source.mnemonic, organization=self.org)
        release.seed_concepts(index=False)
        live = self.make_version([self.concept], self.org, 'live')
        Concept.objects.filter(id=self.concept.id).update(is_active=False)

        url = f'{release.uri}concepts/{self.concept.mnemonic}/'
        self.assertEqual(self.get(url), [(live.uri, self.concept.uri)])
        self.assertEqual(self.get(url, anyConceptVersion='true'), [(live.uri, self.concept.uri)])

    def test_a_csv_export_lists_the_versions(self):
        self.make_version([self.concept], self.org, 'coll', version='v1')
        self.make_version([self.concept], self.other_org, 'coll', version='v1')

        header, *rows = self.csv_export(ownerUrl='*', released='true')

        self.assertEqual(sorted(row[header.index('uri')] for row in rows), sorted([
            '/orgs/MemberOrg/collections/coll/v1/', '/orgs/OtherOrg/collections/coll/v1/']))

    def test_a_source_release_lists_versions_holding_the_row_it_holds(self):
        release = OrganizationSourceFactory(version='v1', mnemonic=self.source.mnemonic, organization=self.org)
        release.seed_concepts(index=False)
        pinned = self.make_version([self.latest], self.org, 'pinned')
        older = self.make_version([self.old], self.org, 'older')

        url = f'{release.uri}concepts/{self.concept.mnemonic}/'
        self.assertEqual(self.get(url), [(pinned.uri, self.latest.uri)])
        self.assertEqual(self.get(url, anyConceptVersion='true'), sorted([
            (pinned.uri, self.latest.uri), (older.uri, self.old.uri)]))

    def test_newest_first_whatever_was_updated_last(self):
        older = self.make_version([self.concept], self.org, 'coll', version='v1')
        newer = self.make_version([self.concept], self.org, 'coll', version='v2')
        older.save()  # updated after the newer one was made

        response = self.client.get(self.concept.uri + 'collection-versions/', {'limit': 1})

        self.assertEqual([data['version_url'] for data in response.data], [newer.uri])
        response = self.client.get(self.concept.uri + 'collection-versions/', {'limit': 1, 'page': 2})
        self.assertEqual([data['version_url'] for data in response.data], [older.uri])

    def test_a_search_pages_in_the_database_and_reports_no_concept_facets_or_stats(self):
        for index in range(3):
            self.make_version([self.concept], self.org, 'diabetes', version=f'v{index}')

        with CaptureQueriesContext(connection) as context:
            response = self.client.get(self.concept.uri + 'collection-versions/', {'q': 'diab', 'limit': 2})
        self.assertEqual(len(response.data), 2)
        self.assertEqual(response['num_found'], '3')
        self.assertTrue(any(
            'FROM "collections"' in query['sql'] and 'LIMIT 2' in query['sql'] for query in context.captured_queries))

        response = self.client.get(self.concept.uri + 'collection-versions/', {'q': 'diab'}, HTTP_INCLUDEFACETS='true')
        self.assertEqual(response.data['facets'], {'fields': {}})
        response = self.client.get(
            self.concept.uri + 'collection-versions/', {'q': 'diab'}, HTTP_INCLUDESEARCHSTATS='true')
        self.assertEqual(len(response.data), 3)

    def test_an_empty_typed_csv_export_has_collection_columns(self):
        self.assertIn('collection type', self.csv_export(type='Collection Version')[0])

    def test_owner_url_names_an_owner_or_every_owner(self):
        user = UserProfileFactory(username='memberuser')
        own = self.make_version([self.concept], self.org, 'own')
        other = self.make_version([self.concept], self.other_org, 'other')
        users = self.make_version([self.concept], user, 'mine')

        self.assertEqual(self.get(self.concept.uri, ownerUrl='/orgs/OtherOrg/'), [(other.uri, self.concept.uri)])
        self.assertEqual(self.get(self.concept.uri, ownerUrl='/users/memberuser/'), [(users.uri, self.concept.uri)])
        self.assertEqual(self.get(self.concept.uri, ownerUrl='*'), sorted([
            (own.uri, self.concept.uri), (other.uri, self.concept.uri), (users.uri, self.concept.uri)]))
        self.assertEqual(self.get(self.concept.uri, ownerUrl='/orgs/NoSuchOrg/'), [])

        response = self.client.get(self.concept.uri + 'collection-versions/', {'ownerUrl': 'OtherOrg'})
        self.assertEqual(response.status_code, 400)

    def test_an_expansion_the_version_no_longer_uses_is_left_out(self):
        collection_version = self.make_version([], self.org, 'rebuilt')
        ExpansionFactory(collection_version=collection_version).concepts.add(self.concept)

        self.assertEqual(self.get(self.concept.uri), [])

    def test_a_private_collection_version_only_for_those_who_can_view_it(self):
        member = UserProfileFactory(username='othermember')
        self.other_org.members.add(member)
        outsider = UserProfileFactory(username='outsider')
        private = self.make_version([self.concept], self.other_org, 'private', public_access=ACCESS_TYPE_NONE)

        for user, expected in [(None, []), (outsider, []), (member, [(private.uri, self.concept.uri)])]:
            self.assertEqual(self.get(self.concept.uri, user, ownerUrl='*'), expected, user)

    def test_the_field_is_left_out_of_other_version_lists(self):
        self.make_version([self.concept], self.org, 'coll', version=HEAD, released=False)
        self.make_version([self.concept], self.org, 'coll', version='v1')

        response = self.client.get('/orgs/MemberOrg/collections/coll/versions/')

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data)
        self.assertTrue(all('concept_version_url' not in data for data in response.data))

    def test_each_version_names_its_previous_version_as_its_own_page_does(self):
        self.make_version([], self.org, 'coll', version=HEAD, released=False)
        for version in ['v1', 'v2']:
            self.make_version([self.concept], self.org, 'coll', version=version)
        self.make_version([self.concept], self.other_org, 'coll', version='v3')

        response = self.client.get(self.concept.uri + 'collection-versions/', {'ownerUrl': '*'})

        self.assertEqual(
            sorted((data['version_url'], data['previous_version_url']) for data in response.data),
            sorted((version.uri, version.prev_version_uri) for version in Collection.objects.filter(
                mnemonic='coll').exclude(version=HEAD)))
        self.assertEqual(
            [data['previous_version_url'] for data in response.data if data['id'] == 'v2'],
            ['/orgs/MemberOrg/collections/coll/v1/'])

    def test_the_previous_version_named_is_one_the_reader_can_view(self):
        self.make_version([], self.org, 'coll', version=HEAD, released=False)
        self.make_version([self.concept], self.org, 'coll', version='v1')
        self.make_version([self.concept], self.org, 'coll', version='v2', public_access=ACCESS_TYPE_NONE)
        self.make_version([self.concept], self.org, 'coll', version='v3')

        response = self.client.get(self.concept.uri + 'collection-versions/')

        self.assertEqual(
            [data['previous_version_url'] for data in response.data if data['id'] == 'v3'],
            ['/orgs/MemberOrg/collections/coll/v1/'])

    def test_the_list_s_queries_do_not_grow_with_its_rows(self):
        def count_queries(size):
            for index in range(size):
                self.make_version([self.concept], self.org, f'coll{size}', version=f'v{index}')
            with CaptureQueriesContext(connection) as context:
                response = self.client.get(
                    self.concept.uri + 'collection-versions/', {'ownerUrl': '*', 'released': 'true'})
            self.assertEqual(len(response.data), size)
            Collection.objects.filter(mnemonic=f'coll{size}').update(is_active=False)
            return len(context.captured_queries)

        self.assertEqual(count_queries(2), count_queries(6))


class ConceptSummaryViewTest(OCLAPITestCase):
    def test_get_200(self):
        parent_concept = ConceptFactory(
            names=[ConceptNameFactory.build(), ConceptNameFactory.build()])
        child_concept = ConceptFactory(
            names=[ConceptNameFactory.build(), ConceptNameFactory.build()],
            descriptions=[ConceptDescriptionFactory.build()]
        )
        child_concept.parent_concepts.add(parent_concept)

        response = self.client.get(parent_concept.url + 'summary/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(parent_concept.id))
        self.assertEqual(response.data['id'], parent_concept.mnemonic)
        self.assertEqual(response.data['descriptions'], 0)
        self.assertEqual(response.data['names'], 2)
        self.assertEqual(response.data['versions'], 1)
        self.assertEqual(response.data['children'], 1)
        self.assertEqual(response.data['parents'], 0)

        response = self.client.get(child_concept.url + 'summary/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(child_concept.id))
        self.assertEqual(response.data['id'], child_concept.mnemonic)
        self.assertEqual(response.data['descriptions'], 1)
        self.assertEqual(response.data['names'], 2)
        self.assertEqual(response.data['versions'], 1)
        self.assertEqual(response.data['children'], 0)
        self.assertEqual(response.data['parents'], 1)


class ConceptCloneViewTest(OCLAPITestCase):
    def setUp(self):
        self.concept = ConceptFactory()
        self.clone_to_source = OrganizationSourceFactory()
        self.user = UserProfileFactory(organizations=[self.clone_to_source.organization])
        self.token = self.user.get_token()

    @patch('core.concepts.views.Bundle.clone')
    def test_post_over_limit_403(self, bundle_clone_mock):
        bundle_clone_mock.side_effect = CloneLimitExceeded(100, 101)
        response = self.client.post(
            self.concept.uri + '$clone/',
            {'source_uri': self.clone_to_source.uri, 'parameters': {'mapTypes': 'Q-AND-A'}},
            HTTP_AUTHORIZATION=f"Token {self.token}", format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'clone_resources_per_call_limit_reached')
        self.assertEqual(response.data['limit'], 100)

    @override_settings(CAPABILITY_POLICY='core.capabilities.tests.tests.OwnerRecordingPolicy')
    @patch('core.concepts.views.Bundle.clone', side_effect=CloneLimitExceeded(100, 101))
    def test_post_budget_is_for_the_owner_of_the_source_cloned_to(self, _bundle_clone_mock):
        OwnerRecordingPolicy.calls = []
        self.client.post(
            self.concept.uri + '$clone/', {'source_uri': self.clone_to_source.uri},
            HTTP_AUTHORIZATION=f"Token {self.token}", format='json')
        self.assertEqual(
            OwnerRecordingPolicy.owners('get_limit', CLONE_RESOURCES_PER_CALL_CAPABILITY_ID),
            [self.clone_to_source.organization])

    @patch('core.concepts.views.Bundle.clone')
    def test_post_ignores_budget_sent_in_parameters(self, bundle_clone_mock):
        bundle_clone_mock.return_value = Bundle(
            root=self.concept, repo_version=self.concept.parent, params={}, verbose=False)
        self.client.post(
            self.concept.uri + '$clone/',
            {'source_uri': self.clone_to_source.uri, 'parameters': {'resource_budget': 999999}},
            HTTP_AUTHORIZATION=f"Token {self.token}", format='json')
        self.assertEqual(bundle_clone_mock.call_args[1]['resource_budget'], 100)

    def test_post_bad_requests(self):
        response = self.client.post(
            self.concept.uri + '$clone/',
            {'foo': 'bar'},
            HTTP_AUTHORIZATION=f"Token {self.token}",
            format='json'
        )
        self.assertEqual(response.status_code, 400)

        response = self.client.post(
            self.concept.uri + '$clone/',
            {'source_uri': 'foobar'},
            HTTP_AUTHORIZATION=f"Token {self.token}",
            format='json'
        )
        self.assertEqual(response.status_code, 404)

        self.clone_to_source.public_access = 'None'
        self.clone_to_source.save()

        response = self.client.post(
            self.concept.uri + '$clone/',
            {'source_uri': self.clone_to_source.uri},
            HTTP_AUTHORIZATION=f"Token {UserProfileFactory().get_token()}",
            format='json'
        )
        self.assertEqual(response.status_code, 403)

    @patch('core.concepts.views.Bundle.clone')
    def test_post_success(self, bundle_clone_mock):
        parameters = {'mapTypes': 'Q-AND-A,CONCEPT-SET'}
        bundle_clone_mock.return_value = Bundle(
            root=self.concept, repo_version=self.concept.parent, params=parameters, verbose=False
        )

        response = self.client.post(
            self.concept.uri + '$clone/',
            {'source_uri': self.clone_to_source.uri, 'parameters': parameters},
            HTTP_AUTHORIZATION=f"Token {self.token}",
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                'resourceType': 'Bundle',
                'type': 'searchset',
                'meta': ANY,
                'total': None,
                'truncated': False,
                'entry': [],
                'requested_url': None,
                'repo_version_url': self.concept.parent.uri + 'HEAD/'
            }
        )
        bundle_clone_mock.assert_called_once_with(
            self.concept, self.concept.parent, self.clone_to_source, self.user, ANY, False,
            resource_budget=100, **parameters  # no group: the preview per-call budget (ocl_online#230)
        )


class ConceptListQueryCountTest(SourceChildListQueryCountMixin, OCLAPITestCase):
    """A page of concepts costs the same number of queries whatever its size, and serializes as row by row did."""
    model = Concept
    relation = 'concepts'
    list_serializer = ConceptListSerializer
    detail_serializer = ConceptDetailSerializer

    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory()
        for _ in range(4):
            ConceptFactory(
                parent=self.source,
                names=[
                    ConceptNameFactory.build(locale='en', locale_preferred=True), ConceptNameFactory.build(locale='fr')
                ],
                descriptions=[ConceptDescriptionFactory.build(locale='en')])
        concepts = Concept.objects.filter(parent=self.source)
        for concept in concepts:  # a GET calculates and saves missing checksums, one row at a time
            concept.set_checksums()
            for locale in [*concept.names.all(), *concept.descriptions.all()]:
                locale.set_checksums()
        self.set_released_versions(concepts)

    def test_revisions_in_no_released_version(self):
        """Search results can hold revisions saved since the last release: no per-row lookup for those either."""
        self.v1.concepts.clear()
        self.v2.concepts.clear()
        revisions = list(Concept.objects.filter(parent=self.source, is_latest_version=True).exclude(
            id=F('versioned_object_id')).order_by('id'))
        context = {'request': Request(APIRequestFactory().get('/'))}

        def serialize(rows):  # fetched as search results are: by id, names prefetched
            rows = list(
                Concept.objects.filter(id__in=[row.id for row in rows]).prefetch_related('names').order_by('id'))
            with CaptureQueriesContext(connection) as queries:
                data = ConceptListSerializer(rows, many=True, context=context).data
            return data, len(queries.captured_queries)

        _, small_page_queries = serialize(revisions[:2])
        data, page_queries = serialize(revisions)
        self.assertEqual(page_queries, small_page_queries)
        self.assertEqual(data, [ConceptListSerializer(row, context=context).data for row in revisions])
        self.assertEqual({row['latest_source_version'] for row in data}, {None})


class CapacityRedisMockMixin:
    """$match/$rerank heavy calls go through the capacity gate, which needs Redis: use a fake one."""
    def setUp(self):
        super().setUp()
        RedisLanes.use_client(fakeredis.FakeRedis(server=fakeredis.FakeServer()))
        clear_cache()
        self.emit_patches = [patch('core.capacity.limiter.emit').start(), patch('core.capacity.config.emit').start()]

    def tearDown(self):
        patch.stopall()
        RedisLanes.use_client(None)
        clear_cache()
        super().tearDown()


@tag('es')
class MetadataToConceptsListViewTest(CapacityRedisMockMixin, OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.patch_concept_es_mapping_for_ci()
        self.user = UserProfileFactory()
        self.user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))
        # a unique owner, so docs left in ES by earlier runs never match
        self.source = OrganizationSourceFactory(
            mnemonic='MatchSource', organization=OrganizationFactory(mnemonic=f'MatchOrg{uuid.uuid4().hex[:8]}'))
        self.malaria = ConceptFactory(
            parent=self.source, mnemonic='malaria-match', names=[ConceptNameFactory.build(name='Malaria')])
        self.fever = ConceptFactory(
            parent=self.source, mnemonic='fever-match', names=[ConceptNameFactory.build(name='Fever')])
        self.retired = ConceptFactory(
            parent=self.source, mnemonic='retired-match', retired=True,
            names=[ConceptNameFactory.build(name='Retired Malaria')])
        for concept in [self.malaria, self.fever, self.retired]:
            self.source.concepts.add(concept.get_latest_version())
        ConceptDocument().update(Concept.objects.filter(parent=self.source), refresh=True)

    def match(self, data=None, query='', user=None):
        payload = {'rows': [{'name': 'Malaria'}], 'target_repo_url': self.source.uri}
        payload.update(data or {})
        return self.client.post(
            f'/concepts/$match/{query}', payload, format='json',
            HTTP_AUTHORIZATION='Token ' + (user or self.user).get_token())

    @staticmethod
    def result_ids(result):
        return [concept['id'] for concept in result['results']]

    def test_post_401(self):
        response = self.client.post(
            '/concepts/$match/', {'rows': [{'name': 'Malaria'}], 'target_repo_url': self.source.uri}, format='json')

        self.assertEqual(response.status_code, 401)

    def test_post_400_without_rows_or_target_repo(self):
        for data in [{'rows': []}, {'rows': None}, {'target_repo_url': None}]:
            response = self.match(data)
            self.assertEqual(response.status_code, 400, data)

    def test_post_400_unresolvable_target_repo(self):
        response = self.match({'target_repo_url': '/orgs/NoSuchOrg/sources/NoSuchSource/'})
        self.assertEqual(response.status_code, 400)

        response = self.match(
            {'target_repo_url': None, 'target_repo': {'owner': 'NoSuchOrg', 'source': 'NoSuchSource'}})
        self.assertEqual(response.status_code, 400)

    def test_post_400_semantic_on_repo_without_semantic_algorithm(self):
        response = self.match(query='?semantic=true')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['detail'], 'This repo version does not support semantic search')

    def test_post_200_lexical_match_by_target_repo_url(self):
        response = self.match({'map_config': [{'input': 'name'}], 'filter': {'concept_class': 'Diagnosis'}})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        result = response.data[0]
        self.assertEqual(result['row'], {'name': 'Malaria'})
        self.assertEqual(result['map_config'], [{'input': 'name'}])
        self.assertEqual(result['filter'], {'concept_class': 'Diagnosis'})
        self.assertEqual(self.result_ids(result), ['malaria-match'])  # default limit is 1
        search_meta = result['results'][0]['search_meta']
        self.assertEqual(search_meta['algorithm'], 'ocl-search')
        self.assertEqual(search_meta['match_type'], 'very_high')  # always very_high for limit 1
        self.assertEqual(search_meta['search_normalized_score'], 100.0)
        self.assertEqual(response['num_returned'], '1')
        self.assertFalse(response.has_header(HEADER_DECISION))  # lexical match isn't a heavy call

    def test_post_200_lexical_match_by_target_repo_params(self):
        response = self.match({
            'target_repo_url': None,
            'target_repo': {
                'owner': self.source.parent.mnemonic, 'owner_type': 'Organization', 'source': 'MatchSource'}
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.result_ids(response.data[0]), ['malaria-match'])

    def test_post_200_one_result_set_per_row(self):
        response = self.match({'rows': [{'name': 'Malaria'}, {'name': 'Fever'}]}, query='?limit=1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual([result['row'] for result in response.data], [{'name': 'Malaria'}, {'name': 'Fever'}])
        self.assertEqual(self.result_ids(response.data[0]), ['malaria-match'])
        self.assertEqual(self.result_ids(response.data[1]), ['fever-match'])
        self.assertEqual(response['num_returned'], '2')

    def test_post_200_limit_ranks_by_score_with_match_types(self):
        response = self.match(query='?limit=10')

        self.assertEqual(response.status_code, 200)
        results = response.data[0]['results']
        self.assertEqual(results[0]['id'], 'malaria-match')
        self.assertEqual(results[0]['search_meta']['match_type'], 'very_high')  # name highlight
        self.assertNotIn('retired-match', self.result_ids(response.data[0]))
        scores = [result['search_meta']['search_normalized_score'] for result in results]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_post_200_include_retired(self):
        response = self.match(query='?limit=10&includeRetired=true')

        self.assertEqual(response.status_code, 200)
        self.assertIn('retired-match', self.result_ids(response.data[0]))

    def test_post_200_head_target_matches_each_concept_once(self):
        """HEAD holds each concept and its newest concept version: $match returns the latter only."""
        head_target_repo = {
            'owner': self.source.parent.mnemonic, 'owner_type': 'Organization', 'source': 'MatchSource',
            'source_version': 'HEAD'}
        malaria_version_id = str(self.malaria.get_latest_version().id)
        self.assertNotEqual(malaria_version_id, str(self.malaria.id))

        for data in [
                {},  # the bare URL of a source with no release
                {'target_repo_url': self.source.uri + 'HEAD/'},
                {'target_repo': head_target_repo},  # what the Mapper sends for a HEAD project
                {'target_repo_url': None, 'target_repo': head_target_repo}]:
            response = self.match(data, query='?limit=10')

            self.assertEqual(response.status_code, 200, data)
            self.assertEqual(
                [concept['uuid'] for concept in response.data[0]['results']], [malaria_version_id], data)

    def test_filter_criteria_keep_head_to_latest_concept_versions(self):
        """The filter keyword and semantic (knn) $match share keeps HEAD to each concept's newest version."""
        latest_clause = {'match': {'is_latest_version': True}}
        repo_params = {'owner': 'O', 'source': 'S'}

        def must(version, head_latest_only=True):
            return ConceptFuzzySearch.get_filter_criteria(
                {}, False, {**repo_params, 'source_version': version}, None,
                head_latest_only=head_latest_only).to_dict()['bool']['must']

        self.assertIn(latest_clause, must('HEAD'))
        self.assertNotIn(latest_clause, must('v1'))
        self.assertNotIn(latest_clause, must('HEAD', head_latest_only=False))

    def test_collection_filter_keeps_head_concept_rows(self):
        """A collection's versionless reference holds HEAD's own concept row, so a collection filter keeps it."""
        for filters, head_latest_only in [
                ({}, True), ({'concept_class': 'Diagnosis'}, True), ({'collection': 'C'}, False),
                ({'collectionOwnerUrl': '/orgs/O/'}, False), ({'expansion': 'e1'}, False)]:
            with patch.object(ConceptFuzzySearch, 'search', wraps=ConceptFuzzySearch.search) as search_mock:
                self.match({'filter': filters})
            self.assertEqual(search_mock.call_args.kwargs['head_latest_only'], head_latest_only, filters)

    def test_post_200_best_match_drops_low_matches(self):
        malaria_version_id = self.malaria.get_latest_version().id
        with patch.object(MetadataToConceptsListView, 'apply_score', autospec=True) as apply_score_mock:
            def apply_score(concept, *_args):
                concept._match_type = 'very_high' if concept.id == malaria_version_id else 'low'  # pylint: disable=protected-access
                concept._score = concept._normalized_score = 1  # pylint: disable=protected-access
            apply_score_mock.side_effect = apply_score

            response = self.match({'rows': [{'name': 'Malaria Fever'}]}, query='?limit=10&bestMatch=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.result_ids(response.data[0]), ['malaria-match'])

    def test_post_200_verbose(self):
        response = self.match(query='?verbose=true')

        self.assertEqual(response.status_code, 200)
        self.assertIn('descriptions', response.data[0]['results'][0])

        response = self.match()

        self.assertNotIn('descriptions', response.data[0]['results'][0])

    def test_post_200_reranker_orders_by_rerank_score(self):
        fever_ids = {str(self.fever.id), str(self.fever.get_latest_version().id)}

        def rerank(hits, **_kwargs):
            return [
                {'_id': hit['_id'], '_score': hit['_score'],
                 'highlight': hit['highlight'] if 'highlight' in hit else None,
                 'search_rerank_score': 0.95 if hit['_id'] in fever_ids else 0.4}
                for hit in hits
            ]

        with patch('core.common.search.Reranker') as reranker_mock:
            reranker_mock.return_value.rerank.side_effect = rerank
            response = self.match({'rows': [{'name': 'Malaria Fever'}]}, query='?limit=10&reranker=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(reranker_mock.return_value.rerank.call_args.kwargs['txt'], 'Malaria Fever')
        results = response.data[0]['results']
        self.assertEqual(list(dict.fromkeys(self.result_ids(response.data[0]))), ['fever-match', 'malaria-match'])
        self.assertEqual(results[0]['search_meta']['search_rerank_score'], 0.95)
        self.assertEqual(results[-1]['search_meta']['search_rerank_score'], 0.4)
        self.assertEqual(response[HEADER_DECISION], 'admitted')  # reranked match is a heavy call

    def test_post_200_reranker_reranks_only_rows_with_a_name(self):
        with patch('core.common.search.Reranker') as reranker_mock:
            reranker_mock.return_value.rerank.side_effect = lambda hits, **_: [
                {**hit, 'search_rerank_score': 0.5} for hit in hits]
            response = self.match(
                {'rows': [{'name': 'Malaria Fever'}, {'id': 'malaria-match'}]}, query='?limit=10&reranker=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [call.kwargs['txt'] for call in reranker_mock.return_value.rerank.call_args_list], ['Malaria Fever'])
        self.assertNotIn(HEADER_RERANKED, response)
        unreranked = [result['search_meta']['search_normalized_score'] for result in response.data[1]['results']]
        self.assertTrue(unreranked)
        self.assertEqual(unreranked, sorted(unreranked, reverse=True))

    def test_post_200_falls_back_unreranked_when_reranking_is_unavailable(self):
        with patch('core.common.search.Reranker') as reranker_mock:
            reranker_mock.return_value.rerank.side_effect = RerankerUnavailable('endpoint down')
            response = self.match({'rows': [{'name': 'Malaria Fever'}]}, query='?limit=10&reranker=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response[HEADER_RERANKED], 'false')
        scores = [result['search_meta']['search_normalized_score'] for result in response.data[0]['results']]
        self.assertTrue(scores)
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_post_200_reranker_with_an_empty_encoder_model_uses_the_endpoint(self):
        with override_settings(RERANKER_SERVICE_URL='http://reranker', RERANKER_SCORE_CACHE_SECONDS=0), \
                patch.object(Reranker, '_get_encoder_state',
                             return_value={'encoder': None, 'predict_lock': threading.Lock()}), \
                patch.object(Reranker, '_predict_with_service',
                             side_effect=lambda txt, docs: [0.5] * len(docs)) as predict_mock:
            response = self.match({'rows': [{'name': 'Malaria'}]}, query='?limit=10&reranker=true&encoder_model=')

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(HEADER_RERANKED, response)
        predict_mock.assert_called()

    def test_post_429_heavy_call_refused_by_capacity_limit(self):
        save_config({'mode': 'enforce', 'enforce_for': 'all', 'per_user': {'preview': 0}})

        with patch.object(MetadataToConceptsListView, 'filter_queryset') as filter_queryset_mock:
            response = self.match(query='?reranker=true')

        self.assertEqual(response.status_code, 429)
        filter_queryset_mock.assert_not_called()

    def test_post_403_match_operation_limit_reached(self):
        with patch.object(
                GroupLimitPolicy, 'consume', side_effect=CapabilityExceeded('mapper.match_operations', 10, 10)):
            response = self.match()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['detail'], 'Match operation limit reached.')
        self.assertEqual((response.data['limit'], response.data['used']), (10, 10))

    def test_post_refunds_consumed_units_when_search_fails(self):
        with patch.object(MetadataToConceptsListView, 'filter_queryset', side_effect=ValueError('es down')), \
                patch.object(GroupLimitPolicy, 'reverse') as reverse_mock:
            with self.assertRaises(ValueError):
                self.match({'rows': [{'name': 'Malaria'}, {'name': 'Fever'}]})

        reverse_mock.assert_called_once_with(ANY, 2)
        self.assertEqual(reverse_mock.call_args.args[0].user, self.user)

    def test_variants_are_only_for_core_users(self):
        with patch.object(ConceptFuzzySearch, 'search', wraps=ConceptFuzzySearch.search) as search_mock:
            self.match({'variants': '/orgs/OCL/sources/Variants/'})
            self.assertIsNone(search_mock.call_args.kwargs['variants_repo'])

            self.user.groups.add(Group.objects.get(name=CORE_USER_GROUP))
            self.match({'variants': '/orgs/OCL/sources/Variants/'})
            self.assertEqual(search_mock.call_args.kwargs['variants_repo'], '/orgs/OCL/sources/Variants/')

    @override_settings(DEFAULT_LEXICAL_VARIANTS_REPO='/orgs/OCL/sources/DefaultVariants/')
    def test_resolve_variants_repo(self):
        resolve = MetadataToConceptsListView._resolve_variants_repo  # pylint: disable=protected-access
        for value in [None, False, 'false', '0', '', '  ', 123]:
            self.assertIsNone(resolve(value), value)
        for value in [True, 'true', ' TRUE ', '1']:
            self.assertEqual(resolve(value), '/orgs/OCL/sources/DefaultVariants/', value)
        self.assertEqual(resolve(' /orgs/foo/sources/bar/ '), '/orgs/foo/sources/bar/')

    def test_apply_score(self):
        def score(highlight, scores=None, is_semantic=False, reranker=False, limit=10):
            concept = Concept(mnemonic='c')
            concept._highlight = highlight  # pylint: disable=protected-access
            MetadataToConceptsListView.apply_score(concept, is_semantic, scores or {}, 0.9, reranker, limit)
            return concept._match_type  # pylint: disable=protected-access

        self.assertEqual(score({}, limit=1), 'very_high')
        self.assertEqual(score({'name': ['x']}), 'very_high')
        self.assertEqual(score({'synonyms': ['x']}), 'high')
        self.assertEqual(score({'description': ['x']}), 'medium')
        self.assertEqual(score({}), 'low')
        self.assertEqual(score({}, {'normalized': 0.95}, is_semantic=True), 'very_high')
        self.assertEqual(score({'name': ['x']}, {'normalized': 0.1}, is_semantic=True), 'very_high')
        self.assertEqual(score({'synonyms': ['x']}, {'normalized': 0.1}, is_semantic=True), 'high')
        self.assertEqual(score({'description': ['x']}, {'normalized': 0.1}, is_semantic=True), 'medium')
        self.assertEqual(score({}, {'normalized': 0.1}, is_semantic=True), 'low')
        for normalized, match_type in [(0.9, 'very_high'), (0.65, 'high'), (0.5, 'medium'), (0.49, 'low')]:
            self.assertEqual(
                score({'name': ['x']}, {'normalized': normalized}, is_semantic=True, reranker=True), match_type)

        concept = Concept(mnemonic='c')
        concept._highlight = {}  # pylint: disable=protected-access
        MetadataToConceptsListView.apply_score(
            concept, False, {'raw': 3, 'normalized': 0.5, 'rerank': 0.7}, 0.9, True, 10)
        self.assertEqual(
            (concept._score, concept._normalized_score, concept._rerank_score), (3, 0.5, 0.7))  # pylint: disable=protected-access

    def test_get_target_repos_from_params(self):
        user_source = UserSourceFactory(user=self.user, mnemonic='MatchSource')
        org = self.source.parent.mnemonic

        def get_repos(**params):
            return list(MetadataToConceptsListView.get_target_repos_from_params({'source': 'MatchSource', **params}))

        self.assertEqual(get_repos(owner=org, owner_type='orgs'), [self.source])
        self.assertEqual(get_repos(owner=org, owner_type='users'), [])
        self.assertEqual(get_repos(owner=self.user.username, owner_type='User'), [user_source])
        self.assertEqual(get_repos(owner=self.user.username), [user_source])
        self.assertEqual(get_repos(owner=org, source_version='v1'), [])


@tag('es')
class SemanticMatchRankingTest(CapacityRedisMockMixin, OCLAPITestCase):
    """
    Semantic $match ranks each concept by its best-matching name (OpenConceptLab/ocl_online#592). The language model
    is a stand-in that gives each text a set vector, so the test decides how similar each name is to the input.
    """
    def setUp(self):
        super().setUp()
        query, other, unrelated, synonym = numpy.linalg.qr(
            numpy.random.default_rng(592).standard_normal((384, 4)))[0].T
        weaker = 0.6 * query + 0.8 * other  # cosine 0.6 with the input
        self.vectors = {
            'vacina contra raiva': query,
            'Rabies vaccine': query,
            'Rabies immune globulin': weaker,
            'Rabies immunoglobulin': weaker,
            'Imunizante antirrábico': weaker,
            'Soro antirrábico': 0.3 * query + numpy.sqrt(0.91) * other,  # cosine 0.3
            'vacina antirrábica': synonym,
            'Rabies vaccine, inactivated': (query + synonym) / numpy.sqrt(2),  # cosine 0.71 with each
            'Rabies vaccine, live': 0.8 * query + 0.6 * other,  # cosine 0.8 with the name, 0 with the synonym
        }

        def encode(text):  # a doc saved before its names exist encodes '' too
            return self.vectors.get(text, unrelated)
        patch('core.concepts.embeddings.encode_texts', lambda texts: [encode(text) for text in texts]).start()
        self.get_embeddings = patch('core.concepts.search.get_embeddings', side_effect=encode).start()
        self.user = UserProfileFactory()
        self.user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))
        self.source = OrganizationSourceFactory(
            mnemonic='SemanticSource', organization=OrganizationFactory(mnemonic=f'SemOrg{uuid.uuid4().hex[:8]}'),
            match_algorithms=['es', 'llm'], default_locale='en', supported_locales=['en', 'pt'])

    def create_concept(self, mnemonic, *names, locale='en'):
        concept = ConceptFactory(
            parent=self.source, mnemonic=mnemonic,
            names=[ConceptNameFactory.build(name=name, locale=locale, locale_preferred=index == 0)
                   for index, name in enumerate(names)])
        latest = concept.get_latest_version()
        self.source.concepts.add(latest)
        return latest

    def match(self, name, data=None, synonyms=None, params=''):
        row = {'name': name, **({'synonyms': synonyms} if synonyms else {})}
        response = self.client.post(
            f'/concepts/$match/?semantic=true&limit=5{params}',
            {'rows': [row], 'target_repo_url': self.source.uri, **(data or {})},
            format='json', HTTP_AUTHORIZATION='Token ' + self.user.get_token())
        self.assertEqual(response.status_code, 200)
        # each concept's versioned object and latest version both match
        return list(dict.fromkeys(result['id'] for result in response.data[0]['results']))

    def test_one_name_that_matches_exactly_outranks_two_names_that_match_less_well(self):
        one_name = self.create_concept('one-name', 'Rabies vaccine')
        two_names = self.create_concept('two-names', 'Rabies immune globulin', 'Rabies immunoglobulin')
        ConceptDocument().update([one_name, two_names], refresh=True, parallel=False)

        self.assertEqual(self.match('vacina contra raiva'), ['one-name', 'two-names'])

    def test_input_synonyms_add_to_the_name(self):
        both = self.create_concept('both', 'Rabies vaccine, inactivated')
        name_only = self.create_concept('name-only', 'Rabies vaccine, live')
        ConceptDocument().update([both, name_only], refresh=True, parallel=False)

        self.assertEqual(self.match('vacina contra raiva'), ['name-only', 'both'])
        self.assertEqual(self.match('vacina contra raiva', synonyms=['vacina antirrábica']), ['both', 'name-only'])

    def test_encodes_each_input_text_once(self):
        self.match('vacina contra raiva', synonyms=['vacina antirrábica', 'vacina contra raiva'])

        self.assertEqual(
            sorted(call.args[0] for call in self.get_embeddings.call_args_list),
            ['vacina antirrábica', 'vacina contra raiva'])

    def test_scores_with_global_term_statistics(self):
        # Without a DFS phase each shard scores the lexical clauses with its own term statistics, and on a
        # multi-shard index that noise outweighs the kNN part. The test index has one shard: check the request.
        search = ConceptFuzzySearch.search(
            {'name': 'vacina contra raiva'}, self.source.uri, ConceptFuzzySearch.get_repo_params(self.source),
            is_semantic=True)

        self.assertEqual(search._params.get('search_type'), 'dfs_query_then_fetch')  # pylint: disable=protected-access

    def test_locale_filter_keeps_concepts_with_a_name_in_that_locale(self):
        english = self.create_concept('english', 'Rabies vaccine')
        portuguese = self.create_concept('portuguese', 'Imunizante antirrábico', locale='pt')
        ConceptDocument().update([english, portuguese], refresh=True, parallel=False)

        self.assertEqual(self.match('vacina contra raiva'), ['english', 'portuguese'])
        self.assertEqual(self.match('vacina contra raiva', {'filter': {'locale': 'pt'}}), ['portuguese'])

    def test_target_repo_filter_with_a_collection_keeps_the_row_in_the_collection(self):
        # HEAD holds both rows of a concept, under one mnemonic, and only the latest version is in the collection: the
        # versioned object, indexed first, mustn't take the kNN slot and then fail the collection filter
        target = OrganizationSourceFactory(organization=self.source.organization, mnemonic='Target')
        latest = self.create_concept('rabies', 'Rabies vaccine')
        target_concept = ConceptFactory(parent=target)
        MappingFactory(
            parent=self.source, from_concept=latest, to_concept=target_concept, to_source_url=target.uri,
            to_concept_code=target_concept.mnemonic)
        collection = OrganizationCollectionFactory(organization=self.source.organization)
        ExpansionFactory(collection_version=collection).concepts.add(latest)
        ConceptDocument().update(
            [Concept.objects.get(id=latest.versioned_object_id), latest], refresh=True, parallel=False)

        filters = {'collection': collection.mnemonic, 'target_repo': target.uri}
        self.assertEqual(self.match('vacina contra raiva', {'filter': filters}, params='&kNearest=1'), ['rabies'])

    def test_target_repo_filter_keeps_concepts_mapped_to_it_ranked_by_best_name(self):
        target = OrganizationSourceFactory(organization=self.source.organization, mnemonic='Target')
        one_name = self.create_concept('one-name', 'Rabies vaccine')
        two_names = self.create_concept('two-names', 'Rabies immune globulin', 'Rabies immunoglobulin')
        unmapped = self.create_concept('unmapped', 'Soro antirrábico')
        for concept in [one_name, two_names]:
            target_concept = ConceptFactory(parent=target)
            MappingFactory(
                parent=self.source, from_concept=concept, to_concept=target_concept, to_source_url=target.uri,
                to_concept_code=target_concept.mnemonic)
        ConceptDocument().update([one_name, two_names, unmapped], refresh=True, parallel=False)

        self.assertEqual(self.match('vacina contra raiva'), ['one-name', 'two-names', 'unmapped'])
        self.assertEqual(
            self.match('vacina contra raiva', {'filter': {'target_repo': target.uri}}), ['one-name', 'two-names'])


class RerankConceptsListViewTest(CapacityRedisMockMixin, OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))
        self.rows = [{'id': 1, 'display_name': 'Fever'}, {'id': 2, 'display_name': 'Malaria'}]

    def rerank(self, data=None, user=None):
        payload = {'rows': self.rows, 'q': 'malaria'}
        payload.update(data or {})
        return self.client.post(
            '/concepts/$rerank/', payload, format='json', HTTP_AUTHORIZATION='Token ' + (user or self.user).get_token())

    def test_post_401(self):
        response = self.client.post('/concepts/$rerank/', {'rows': self.rows, 'q': 'malaria'}, format='json')

        self.assertEqual(response.status_code, 401)

    def test_post_403_without_mapper_access(self):
        self.user.groups.clear()

        response = self.rerank()

        self.assertEqual(response.status_code, 403)

    @patch('core.concepts.views.Reranker')
    def test_post_400_invalid_rows_or_query(self, reranker_mock):
        for data, detail in [
                ({'rows': {'id': 1}}, 'Invalid or missing "rows" in request body.'),
                ({'rows': []}, 'Invalid or missing "rows" in request body.'),
                ({'q': ''}, 'Missing "q" in request body.')]:
            response = self.rerank(data)
            self.assertEqual(response.status_code, 400, data)
            self.assertEqual(response.data['detail'], detail)
        reranker_mock.assert_not_called()

    @patch('core.concepts.views.Reranker')
    def test_post_200(self, reranker_mock):
        reranked = [{**self.rows[1], 'search_rerank_score': 0.9}, {**self.rows[0], 'search_rerank_score': 0.1}]
        reranker_mock.return_value.rerank.return_value = reranked

        response = self.rerank()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, reranked)
        reranker_mock.assert_called_once_with(model_name=None)
        reranker_mock.return_value.rerank.assert_called_once_with(
            hits=self.rows, name_key='display_name', txt='malaria', score_key=None, order_results=True,
            synonyms_key=['synonyms', 'names'])
        self.assertEqual(response[HEADER_DECISION], 'admitted')

    @patch('core.concepts.views.Reranker')
    def test_post_200_with_custom_keys(self, reranker_mock):
        reranker_mock.return_value.rerank.return_value = []

        response = self.rerank({'name_key': 'name', 'synonyms_key': 'aliases', 'score_key': 'my_score'})

        self.assertEqual(response.status_code, 200)
        kwargs = reranker_mock.return_value.rerank.call_args.kwargs
        self.assertEqual(
            (kwargs['name_key'], kwargs['synonyms_key'], kwargs['score_key']), ('name', 'aliases', 'my_score'))

    @patch('core.concepts.views.Reranker')
    def test_post_custom_encoder_model_is_only_for_core_users(self, reranker_mock):
        reranker_mock.return_value.rerank.return_value = []

        response = self.rerank({'encoder_model': 'custom/model'})

        self.assertEqual(response.status_code, 403)
        reranker_mock.assert_not_called()

        with override_settings(ENCODER_MODEL_NAME='default/model'):
            response = self.rerank({'encoder_model': 'default/model'})
        self.assertEqual(response.status_code, 200)
        reranker_mock.assert_called_with(model_name='default/model')

        self.user.groups.add(Group.objects.get(name=CORE_USER_GROUP))
        response = self.rerank({'encoder_model': 'custom/model'})

        self.assertEqual(response.status_code, 200)
        reranker_mock.assert_called_with(model_name='custom/model')

    @patch('core.concepts.views.Reranker')
    def test_post_400_on_reranker_errors(self, reranker_mock):
        for error in [ValueError('bad model'), RuntimeError('cuda'), OSError('no model file')]:
            reranker_mock.return_value.rerank.side_effect = error

            response = self.rerank()

            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data['detail'], str(error))

    def test_match_without_reranking_says_so_to_a_cross_origin_browser(self):
        def match_without_reranking(view, *_):
            view.rerank_skipped = True
            return []

        with patch.object(
                MetadataToConceptsListView, 'filter_queryset', autospec=True, side_effect=match_without_reranking):
            response = self.client.post(
                '/concepts/$match/?semantic=true&reranker=true',
                {'rows': [{'name': 'malaria'}], 'target_repo_url': '/orgs/org/sources/src/'}, format='json',
                HTTP_AUTHORIZATION='Token ' + self.user.get_token(), HTTP_ORIGIN='https://app.openconceptlab.org')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response[HEADER_RERANKED], 'false')
        self.assertIn(HEADER_RERANKED, response['Access-Control-Expose-Headers'])

    @patch('core.concepts.views.Reranker')
    def test_post_503_when_reranking_is_unavailable(self, reranker_mock):
        reranker_mock.return_value.rerank.side_effect = RerankerUnavailable('endpoint down')

        response = self.rerank()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data['detail'], 'Reranking is unavailable right now. Please try again shortly.')
        self.assertEqual(response['Retry-After'], '30')

    def test_post_200_with_an_empty_encoder_model_uses_the_endpoint(self):
        with override_settings(RERANKER_SERVICE_URL='http://reranker', RERANKER_SCORE_CACHE_SECONDS=0), \
                patch.object(Reranker, '_get_encoder_state',
                             return_value={'encoder': None, 'predict_lock': threading.Lock()}), \
                patch.object(Reranker, '_predict_with_service',
                             side_effect=lambda txt, docs: [0.5] * len(docs)) as predict_mock:
            response = self.rerank({'encoder_model': ''})

        self.assertEqual(response.status_code, 200)
        predict_mock.assert_called()

    @patch('core.concepts.views.ERRBIT_LOGGER')
    @patch('core.concepts.views.Reranker')
    def test_post_500_on_unexpected_error(self, reranker_mock, errbit_logger_mock):
        reranker_mock.return_value.rerank.side_effect = KeyError('boom')

        response = self.rerank()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.data['detail'], 'An error occurred while processing the rerank request.')
        errbit_logger_mock.log.assert_called_once()

    @patch('core.concepts.views.Reranker')
    def test_post_429_refused_by_capacity_limit(self, reranker_mock):
        save_config({'mode': 'enforce', 'enforce_for': 'all', 'per_user': {'preview': 0}})

        response = self.rerank()

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data['error_code'], 'capacity_exceeded')
        reranker_mock.assert_not_called()


class ConceptListIncludeMappingsTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory()
        self.other_source = OrganizationSourceFactory()
        self.concepts = [ConceptFactory(parent=self.source) for _ in range(3)]
        self.other_concept = ConceptFactory(parent=self.other_source)
        self.mappings = {}
        for concept in self.concepts:
            self.mappings[concept.mnemonic] = {
                MappingFactory(
                    parent=self.source, from_concept=concept, to_concept=self.concepts[0], map_type=f'type{index}'
                ).id for index in range(2)
            }
        self.mappings[self.other_concept.mnemonic] = {MappingFactory(
            parent=self.other_source, from_concept=self.other_concept, to_concept=self.other_concept).id}

    def mappings_by_concept(self, url):
        response = self.client.get(url + ('&' if '?' in url else '?') + 'verbose=true&includeMappings=true')
        self.assertEqual(response.status_code, 200)
        return {row['id']: sorted(mapping['uuid'] for mapping in row['mappings']) for row in response.data}

    def assert_same_with_and_without_batching(self, url, expected=None):
        batched = self.mappings_by_concept(url)
        with patch.object(ConceptAbstractSerializer, 'preload_page', lambda *args: None):
            per_concept = self.mappings_by_concept(url)
        self.assertEqual(batched, per_concept)
        if expected is not None:
            self.assertEqual(
                batched, {mnemonic: sorted(str(_id) for _id in ids) for mnemonic, ids in expected.items()})

    def test_source_head_list(self):
        self.assert_same_with_and_without_batching(
            self.source.uri + 'concepts/', {c.mnemonic: self.mappings[c.mnemonic] for c in self.concepts})

    def test_global_list_across_sources(self):
        batched = self.mappings_by_concept('/concepts/')
        self.assertEqual(len(batched), 4)
        self.assert_same_with_and_without_batching('/concepts/', dict(self.mappings))

    def test_source_version_list(self):
        version = OrganizationSourceFactory(
            organization=self.source.organization, mnemonic=self.source.mnemonic, version='v1')
        for concept in self.concepts:
            version.concepts.add(concept.get_latest_version())
        for mapping in Mapping.objects.filter(parent=self.source, is_latest_version=True):
            version.mappings.add(mapping)  # a version's concepts embed its own mappings
        self.assert_same_with_and_without_batching(version.uri + 'concepts/')
        self.assertTrue(any(self.mappings_by_concept(version.uri + 'concepts/').values()))

    def test_concept_versions_list(self):
        self.assert_same_with_and_without_batching(
            self.concepts[1].versions_url, {self.concepts[1].mnemonic: self.mappings[self.concepts[1].mnemonic]})

    def test_collection_list_ignores_mappings_outside_expansion(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        concept = self.concepts[0]
        kept = Mapping.objects.filter(parent=self.source, from_concept=concept).first()
        expansion.concepts.add(concept.get_latest_version())
        expansion.mappings.add(kept)

        url = collection.uri + 'HEAD/concepts/'
        self.assert_same_with_and_without_batching(url)
        shown = {uuid for uuids in self.mappings_by_concept(url).values() for uuid in uuids}
        self.assertLessEqual(shown, {str(kept.id)})

    def test_inverse_mappings_are_unchanged(self):
        url = self.source.uri + 'concepts/?verbose=true&includeInverseMappings=true'
        batched = self.client.get(url).data
        with patch.object(ConceptAbstractSerializer, 'preload_page', lambda *args: None):
            per_concept = self.client.get(url).data
        # plain lists, so a failure shows the differing element
        self.assertEqual(list(batched), list(per_concept))
        for row in batched:
            mapping_ids = [int(mapping['uuid']) for mapping in row['mappings']]
            self.assertEqual(mapping_ids, sorted(mapping_ids))
