import json
import os
import select
import socket
from datetime import timedelta
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from unittest.mock import ANY, Mock, patch

import aiohttp
import factory
import fakeredis
from elasticsearch_dsl.utils import AttrDict
from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.http import Http404, QueryDict
from django.test import override_settings, tag
import redis
from pydash import omit
from rest_framework.test import APIClient

from core.collections.models import CollectionReference
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.common.constants import OPENMRS_VALIDATION_SCHEMA, HEAD, ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW, LATEST
from core.common.search import (
    CustomESSearch, Reranker, RerankerUnavailable, RerankScoreCache, RerankBudget, RerankEndpointStatus)
from core.common.mixins import SourceChildMixin
from core.common.tasks import process_hierarchy_for_new_concept, process_hierarchy_for_concept_version
from core.common.tests import OCLTestCase, OCLAPITestCase, OCLAPITransactionTestCase, PREVIEW_GROUP_NAME
from core.concepts.constants import (
    HEADER_RERANKED,
    MAX_LOCALES_LIMIT,
    OPENMRS_MUST_HAVE_EXACTLY_ONE_PREFERRED_NAME,
    OPENMRS_FULLY_SPECIFIED_NAME_UNIQUE_PER_SOURCE_LOCALE, OPENMRS_AT_LEAST_ONE_FULLY_SPECIFIED_NAME,
    OPENMRS_PREFERRED_NAME_UNIQUE_PER_SOURCE_LOCALE, OPENMRS_SHORT_NAME_CANNOT_BE_PREFERRED,
    SHORT, INDEX_TERM, OPENMRS_NAMES_EXCEPT_SHORT_MUST_BE_UNIQUE, OPENMRS_ONE_FULLY_SPECIFIED_NAME_PER_LOCALE,
    OPENMRS_NO_MORE_THAN_ONE_SHORT_NAME_PER_LOCALE, CONCEPT_IS_ALREADY_RETIRED, CONCEPT_IS_ALREADY_NOT_RETIRED,
    OPENMRS_CONCEPT_CLASS, OPENMRS_DATATYPE, OPENMRS_DESCRIPTION_TYPE, OPENMRS_NAME_LOCALE)
from core.concepts.documents import ConceptDocument
from core.concepts.models import AbstractLocalizedText, Concept, ConceptName
from core.concepts.serializers import ConceptListSerializer, ConceptVersionListSerializer, ConceptDetailSerializer, \
    ConceptVersionDetailSerializer, ConceptMinimalSerializer, ConceptCascadeMinimalSerializer, \
    ConceptLocaleSerializer, ConceptDescriptionSerializer, ConceptLookupListSerializer, \
    ConceptVersionExportSerializer, ConceptChildrenSerializer, ConceptParentsSerializer
from core.concepts.tests.factories import ConceptNameFactory, ConceptFactory, ConceptDescriptionFactory, \
    release_with_a_link_to_an_older_row
from core.concepts.validators import ValidatorSpecifier
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory


@tag('es')
class ConceptViewsAPITest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.admin = UserProfile.objects.get(username='ocladmin')
        self.admin_token = self.admin.get_token()
        self.source = OrganizationSourceFactory(created_by=self.admin, updated_by=self.admin)

    def test_list_checksums_brief(self):
        response = self.client.get(
            f'{self.source.uri}concepts/?brief=true&checksums=true',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)

    def test_list_only_hierarchy_root(self):
        response = self.client.get(
            f'{self.source.uri}concepts/?onlyHierarchyRoot=true',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)

    def test_list_only_parent_less(self):
        response = self.client.get(
            f'{self.source.uri}concepts/?onlyParentLess=true',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)

    def test_list_non_head_source_version(self):
        source_v1 = OrganizationSourceFactory(
            organization=self.source.organization, mnemonic=self.source.mnemonic, version='v1',
            created_by=self.admin, updated_by=self.admin
        )
        concept = ConceptFactory(parent=self.source)
        concept.sources.add(source_v1)

        response = self.client.get(
            f'{source_v1.uri}concepts/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 200)

    def test_list_anonymous_excludes_private(self):
        response = self.client.get('/concepts/')
        self.assertEqual(response.status_code, 200)

    def test_list_authenticated_non_staff_applies_user_criteria(self):
        user = UserProfileFactory()
        response = self.client.get('/concepts/', HTTP_AUTHORIZATION=f"Token {user.get_token()}")
        self.assertEqual(response.status_code, 200)

    def test_list_fuzzy_search_with_source_version(self):
        response = self.client.get(
            f'{self.source.uri}concepts/?fuzzy=true&q=test&source_version={self.source.uri}',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)

    def test_post_list_data_404(self):
        response = self.client.post(
            f'{self.source.uri}concepts/', [], format='json', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_summary_view_collection_kwarg_405(self):
        from core.concepts.views import ConceptSummaryView
        view = ConceptSummaryView()
        view.kwargs = {'collection': 'some-collection'}

        response = view.get_object()

        self.assertEqual(response.status_code, 405)

    def test_summary_view_not_found_404(self):
        response = self.client.get(
            f'{self.source.uri}concepts/does-not-exist/summary/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_collection_membership_not_found_404(self):
        response = self.client.get(
            f'{self.source.uri}concepts/does-not-exist/collection-versions/',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_update_version_specified_405(self):
        source_v1 = OrganizationSourceFactory(
            organization=self.source.organization, mnemonic=self.source.mnemonic, version='v1',
            created_by=self.admin, updated_by=self.admin
        )
        concept = ConceptFactory(parent=self.source)
        concept.sources.add(source_v1)

        response = self.client.put(
            f'{source_v1.uri}concepts/{concept.mnemonic}/', {}, format='json',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 405)

    def test_update_parent_not_latest_400(self):
        from core.concepts.constants import PARENT_VERSION_NOT_LATEST_CANNOT_UPDATE_CONCEPT
        from core.concepts.views import ConceptRetrieveUpdateDestroyView

        stale_parent = Mock()
        stale_parent.head = Mock()
        concept_mock = Mock(parent=stale_parent)
        view = ConceptRetrieveUpdateDestroyView()
        view.kwargs = {}
        view.get_object = Mock(return_value=concept_mock)
        view.request = Mock(data={})

        response = view.update(view.request)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data, {'non_field_errors': PARENT_VERSION_NOT_LATEST_CANNOT_UPDATE_CONCEPT})

    def test_db_hard_delete_not_found_404(self):
        response = self.client.delete(
            f'{self.source.uri}concepts/does-not-exist/?hardDelete=true&db=true',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    @patch('core.collections.models.batch_index_resources', Mock())
    def test_db_hard_delete_recounts_the_collections_holding_it(self):
        concept = ConceptFactory(parent=self.source)
        collection = OrganizationCollectionFactory()
        collection.expansion_uri = ExpansionFactory(collection_version=collection).uri
        collection.save()
        collection.add_expressions({'expressions': [concept.uri]}, collection.created_by)
        collection.refresh_from_db()
        self.assertEqual(collection.active_concepts, 1)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(
                f'{self.source.uri}concepts/{concept.mnemonic}/?hardDelete=true&db=true',
                HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )

        self.assertEqual(response.status_code, 204)
        collection.refresh_from_db()
        self.assertEqual(collection.expansion.concepts.count(), 0)
        self.assertEqual(collection.active_concepts, 0)

    def test_hard_delete_versioned_concept_not_found_404(self):
        from core.concepts.views import ConceptRetrieveUpdateDestroyView
        concept = ConceptFactory(parent=self.source)
        view = ConceptRetrieveUpdateDestroyView()
        view.request = Mock(user=self.admin)

        with patch('core.concepts.views.Concept.objects.select_for_update') as select_for_update_mock:
            select_for_update_mock.return_value.filter.return_value = []
            with self.assertRaises(Http404):
                view._hard_delete(view.request, concept)  # pylint: disable=protected-access

    def test_cascade_uri_param_filters(self):
        concept = ConceptFactory(parent=self.source)

        response = self.client.get(
            f'{self.source.uri}concepts/{concept.mnemonic}/cascade/?uri={self.source.uri}',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)

    def test_cascade_response_flags_truncation(self):
        root = ConceptFactory(parent=self.source)
        for _ in range(3):
            MappingFactory(from_concept=root, to_concept=ConceptFactory(parent=self.source), parent=self.source)
        url = f'{self.source.uri}concepts/{root.mnemonic}/cascade/?cascadeLevels=1'

        for view, method in [('', 'cascade'), ('&view=hierarchy', 'cascade_as_hierarchy')]:
            response = self.client.get(url + view, HTTP_AUTHORIZATION=f"Token {self.admin_token}")
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.data['truncated'])

            original = getattr(Concept, method)
            with patch.object(
                    Concept, method, autospec=True,
                    side_effect=lambda self, _original=original, **kw: _original(self, **{**kw, 'max_results': 2})):
                response = self.client.get(url + view, HTTP_AUTHORIZATION=f"Token {self.admin_token}")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data['truncated'])

    def test_cascade_not_found_404(self):
        response = self.client.get(
            f'{self.source.uri}concepts/does-not-exist/cascade/',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_children_not_found_404(self):
        response = self.client.get(
            f'{self.source.uri}concepts/does-not-exist/children/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_parents_not_found_404(self):
        response = self.client.get(
            f'{self.source.uri}concepts/does-not-exist/parents/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_reactivate_not_found_404(self):
        response = self.client.put(
            f'{self.source.uri}concepts/does-not-exist/reactivate/', {}, format='json',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_versions_not_found_404(self):
        response = self.client.get(
            f'{self.source.uri}concepts/does-not-exist/versions/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_mappings_not_found_404(self):
        response = self.client.get(
            f'{self.source.uri}concepts/does-not-exist/mappings/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_names_list_not_found_404(self):
        response = self.client.get(
            f'{self.source.uri}concepts/does-not-exist/names/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_label_list_create_view_no_parent_list_attribute(self):
        from core.concepts.views import ConceptLabelListCreateView
        view = ConceptLabelListCreateView()
        view.parent_list_attribute = None

        self.assertIsNone(view.get_queryset())

    def test_locale_retrieve_update_destroy_view_no_parent_list_attribute(self):
        from core.concepts.views import ConceptLocaleRetrieveUpdateDestroyView
        view = ConceptLocaleRetrieveUpdateDestroyView()
        view.parent_list_attribute = None

        self.assertIsNone(view.get_queryset())

    def test_create_description(self):
        concept = ConceptFactory(parent=self.source)
        ConceptNameFactory(concept=concept)

        response = self.client.post(
            f'{self.source.uri}concepts/{concept.mnemonic}/descriptions/',
            {'description': 'Some description', 'locale': 'en'}, format='json',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 201)

    def test_create_description_errors_400(self):
        concept = ConceptFactory(parent=self.source)

        with patch('core.concepts.models.Concept.save_as_new_version') as save_mock:
            save_mock.return_value = {'errors': ['some error']}
            response = self.client.post(
                f'{self.source.uri}concepts/{concept.mnemonic}/descriptions/',
                {'description': 'Some description', 'locale': 'en'}, format='json',
                HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )

        self.assertEqual(response.status_code, 400)

    def test_update_name_invalid_400(self):
        concept = ConceptFactory(parent=self.source)
        name = ConceptNameFactory(concept=concept)

        response = self.client.put(
            f'{self.source.uri}concepts/{concept.mnemonic}/names/{name.id}/', {'name': ''}, format='json',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 400)

    @patch('core.concepts.views.Reranker')
    def test_rerank_concepts_success(self, reranker_mock):
        reranker_instance_mock = Mock()
        reranker_instance_mock.rerank.return_value = [{'id': 1}]
        reranker_mock.return_value = reranker_instance_mock
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))

        response = self.client.post(
            '/concepts/$rerank/', {'rows': [{'id': 1}], 'q': 'some text'}, format='json',
            HTTP_AUTHORIZATION=f"Token {user.get_token()}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            reranker_instance_mock.rerank.call_args.kwargs['synonyms_key'], ['synonyms', 'names'])

        self.client.post(
            '/concepts/$rerank/', {'rows': [{'id': 1}], 'q': 'some text', 'synonyms_key': 'aliases'},
            format='json', HTTP_AUTHORIZATION=f"Token {user.get_token()}"
        )

        self.assertEqual(reranker_instance_mock.rerank.call_args.kwargs['synonyms_key'], 'aliases')

    def test_rerank_concepts_access_denied_403(self):
        user = UserProfileFactory()
        user.groups.clear()

        response = self.client.post(
            '/concepts/$rerank/', {'rows': [{'id': 1}], 'q': 'some text'}, format='json',
            HTTP_AUTHORIZATION=f"Token {user.get_token()}"
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'mapper_access_denied')

    def test_rerank_concepts_missing_rows_400(self):
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))

        response = self.client.post(
            '/concepts/$rerank/', {'rows': [], 'q': 'some text'}, format='json',
            HTTP_AUTHORIZATION=f"Token {user.get_token()}"
        )

        self.assertEqual(response.status_code, 400)

    def test_rerank_concepts_missing_query_400(self):
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))

        response = self.client.post(
            '/concepts/$rerank/', {'rows': [{'id': 1}]}, format='json',
            HTTP_AUTHORIZATION=f"Token {user.get_token()}"
        )

        self.assertEqual(response.status_code, 400)

    @patch('core.concepts.views.Reranker')
    def test_rerank_concepts_reranker_error_400(self, reranker_mock):
        reranker_mock.side_effect = ValueError('bad model')
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))

        response = self.client.post(
            '/concepts/$rerank/', {'rows': [{'id': 1}], 'q': 'some text'}, format='json',
            HTTP_AUTHORIZATION=f"Token {user.get_token()}"
        )

        self.assertEqual(response.status_code, 400)

    @patch('core.concepts.views.Reranker')
    def test_rerank_concepts_unexpected_error_500(self, reranker_mock):
        reranker_instance_mock = Mock()
        reranker_instance_mock.rerank.side_effect = KeyError('boom')
        reranker_mock.return_value = reranker_instance_mock
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))

        response = self.client.post(
            '/concepts/$rerank/', {'rows': [{'id': 1}], 'q': 'some text'}, format='json',
            HTTP_AUTHORIZATION=f"Token {user.get_token()}"
        )

        self.assertEqual(response.status_code, 500)

    def test_match_knn_params(self):
        from core.concepts.views import MetadataToConceptsListView as View
        self.assertEqual(View.get_knn_params(QueryDict('')), (500, 100))
        self.assertEqual(View.get_knn_params(QueryDict('numCandidates=3000&kNearest=50')), (3000, 50))
        self.assertEqual(View.get_knn_params(QueryDict('numCandidates=99999&kNearest=500')), (3000, 100))
        self.assertEqual(View.get_knn_params(QueryDict('numCandidates=50')), (50, 50))
        self.assertEqual(View.get_knn_params(QueryDict('numCandidates=-5&kNearest=x')), (1, 1))

    def test_match_concepts_access_denied_403(self):
        user = UserProfileFactory()
        user.groups.clear()

        response = self.client.post(
            '/concepts/$match/', {'rows': [{'id': 1}], 'target_repo_url': '/orgs/org/sources/src/'},
            format='json', HTTP_AUTHORIZATION=f"Token {user.get_token()}"
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'mapper_access_denied')

    @patch('core.concepts.views.MetadataToConceptsListView.filter_queryset', return_value=[])
    def test_match_concepts_consumption_attributed_from_event_metadata(self, _filter_queryset_mock):
        from core.capabilities.models import UsageEvent
        from core.map_projects.tests.factories import MapProjectFactory
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))
        org = OrganizationFactory()
        org.members.add(user)
        project = MapProjectFactory(organization=org, created_by=user)

        response = self.client.post(
            '/concepts/$match/',
            {'rows': [{'id': 1}], 'target_repo_url': '/orgs/org/sources/src/'},
            format='json', HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            HTTP_X_OCL_EVENT_METADATA=json.dumps({'algorithm_id': 'ocl-semantic', 'map_project_id': str(project.id)}),
        )

        self.assertEqual(response.status_code, 200)
        event = UsageEvent.objects.get(user=user, action='match_concepts')
        self.assertEqual(event.algorithm, 'ocl-semantic')
        self.assertEqual(event.map_project_id, project.id)

    @override_settings(CAPABILITY_POLICY='core.capabilities.tests.tests.OwnerRecordingPolicy')
    @patch('core.concepts.views.MetadataToConceptsListView.filter_queryset', return_value=[])
    def test_match_concepts_is_for_the_owner_of_a_project_a_member_works_on(self, _filter_queryset_mock):
        # any member may edit an organization's project, not only the member who created it
        from core.capabilities.models import UsageEvent
        from core.capabilities.tests.tests import OwnerRecordingPolicy
        from core.map_projects.tests.factories import MapProjectFactory
        OwnerRecordingPolicy.calls = []
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))
        org = OrganizationFactory()
        org.members.add(user)
        project = MapProjectFactory(organization=org, created_by=UserProfileFactory())

        response = self.client.post(
            '/concepts/$match/',
            {'rows': [{'id': 1}], 'target_repo_url': '/orgs/org/sources/src/'},
            format='json', HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            HTTP_X_OCL_EVENT_METADATA=json.dumps({'map_project_id': str(project.id)}),
        )

        self.assertEqual(response.status_code, 200)
        event = UsageEvent.objects.get(user=user, action='match_concepts')
        self.assertEqual(event.map_project_id, project.id)
        self.assertIsNone(event.organization_id)
        self.assertEqual(OwnerRecordingPolicy.owners('consume'), [org])

    @override_settings(CAPABILITY_POLICY='core.capabilities.tests.tests.OwnerRecordingPolicy')
    @patch('core.concepts.views.MetadataToConceptsListView.filter_queryset', return_value=[])
    def test_match_concepts_ignores_map_project_id_the_user_may_not_edit(self, _filter_queryset_mock):
        # A client-supplied map_project_id from this header must not let a caller
        # attribute usage to (or pollute the audit trail of) a project it may not edit,
        # nor make the use count for that project's owner - it stays the user's own.
        from core.capabilities.models import UsageEvent
        from core.capabilities.tests.tests import OwnerRecordingPolicy
        from core.map_projects.tests.factories import MapProjectFactory
        OwnerRecordingPolicy.calls = []
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))
        other_user = UserProfileFactory()
        org = OrganizationFactory()
        org.members.add(other_user)
        someone_elses_project = MapProjectFactory(organization=org, created_by=user)

        response = self.client.post(
            '/concepts/$match/',
            {'rows': [{'id': 1}], 'target_repo_url': '/orgs/org/sources/src/'},
            format='json', HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            HTTP_X_OCL_EVENT_METADATA=json.dumps(
                {'algorithm_id': 'ocl-semantic', 'map_project_id': str(someone_elses_project.id)}),
        )

        self.assertEqual(response.status_code, 200)
        event = UsageEvent.objects.get(user=user, action='match_concepts')
        self.assertIsNone(event.map_project_id)
        self.assertEqual(OwnerRecordingPolicy.owners('consume'), [None])

    @patch('core.concepts.views.MetadataToConceptsListView.filter_queryset', return_value=[])
    def test_match_concepts_consumption_without_event_metadata_leaves_attribution_null(self, _filter_queryset_mock):
        from core.capabilities.models import UsageEvent
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))

        response = self.client.post(
            '/concepts/$match/', {'rows': [{'id': 1}], 'target_repo_url': '/orgs/org/sources/src/'},
            format='json', HTTP_AUTHORIZATION=f"Token {user.get_token()}"
        )

        self.assertEqual(response.status_code, 200)
        event = UsageEvent.objects.get(user=user, action='match_concepts')
        self.assertIsNone(event.algorithm)
        self.assertIsNone(event.map_project_id)


class LocalizedTextTest(OCLTestCase):
    def test_clone(self):
        saved_locale = ConceptNameFactory.build()
        cloned_locale = saved_locale.clone()
        self.assertEqual(
            omit(saved_locale.__dict__, ['_state', 'id', 'created_at']),
            omit(cloned_locale.__dict__, ['_state', 'id', 'created_at'])
        )

    def test_build_base_is_a_noop(self):
        # AbstractLocalizedText._build is only reached when a concrete subclass fails to override it.
        self.assertIsNone(AbstractLocalizedText._build({}))  # pylint: disable=protected-access

    def test_is_fully_specified_after_clean(self):
        self.assertTrue(ConceptNameFactory.build(type='Fully Specified').is_fully_specified_after_clean)
        self.assertFalse(ConceptNameFactory.build(type=None).is_fully_specified_after_clean)


class ConceptTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        no_endpoint = override_settings(RERANKER_SERVICE_URL='', RERANKER_SERVICE_TOKEN='')  # tests pick their own
        no_endpoint.enable()
        self.addCleanup(no_endpoint.disable)
        RerankEndpointStatus.reset()
        self.addCleanup(RerankEndpointStatus.reset)
        no_shared_status = patch.object(RerankEndpointStatus, '_get_shared_client', return_value=None)
        no_shared_status.start()
        self.addCleanup(no_shared_status.stop)

    def test_concept(self):
        self.assertEqual(Concept().concept, '')
        self.assertEqual(Concept(mnemonic='foobar').concept, 'foobar')

    def test_get_search_document(self):
        self.assertEqual(Concept.get_search_document(), ConceptDocument)

    def test_is_versioned(self):
        self.assertTrue(Concept().is_versioned)

    def test_display_name_is_same_with_prefetched_names(self):
        source = OrganizationSourceFactory(default_locale='en', supported_locales=['fr'])
        concept = ConceptFactory(parent=source)
        ConceptNameFactory(concept=concept, name='Bonjour', locale='fr')
        ConceptNameFactory(concept=concept, name='Hola', locale='es')

        from_db = Concept.objects.get(id=concept.id)
        prefetched = Concept.objects.filter(
            id=concept.id).select_related('parent').prefetch_related('names')[0]

        self.assertEqual(from_db.display_name, 'Bonjour')
        self.assertEqual(prefetched.display_name, from_db.display_name)
        self.assertEqual(prefetched.display_locale, from_db.display_locale)

    def test_display_name(self):
        source = OrganizationSourceFactory(default_locale='fr', supported_locales=['fr', 'ti'])
        concept = ConceptFactory(
            parent=source, names=1, names__locale_preferred=True, names__locale='ch', names__name='ch')
        en_locale = ConceptNameFactory(locale_preferred=True, locale='en', concept=concept, name='en')

        self.assertEqual(concept.display_name, en_locale.name)  # locale preferred order by created at desc

        source.supported_locales = ['fr', 'ti', 'ch']
        source.save()
        self.assertEqual(concept.display_name, 'ch')  # locale preferred parent's supported locale

        # taking scenarios for ciel 1366 concept
        concept = ConceptFactory(
            parent=source,
            names=[
                ConceptNameFactory.build(locale_preferred=True, locale='en', name='MALARIA SMEAR, QUALITATIVE'),
                ConceptNameFactory.build(type='SHORT', locale_preferred=False, locale='en', name='malaria sm, qual'),
                ConceptNameFactory.build(locale_preferred=False, locale='en', name='Jungle fever smear'),
                ConceptNameFactory.build(locale_preferred=True, locale='fr', name='FROTTIS POUR DÉTECTER PALUDISME'),
                ConceptNameFactory.build(locale_preferred=False, locale='ht', name='tès MALARYA , kalitatif'),
                ConceptNameFactory.build(locale_preferred=False, locale='es', name='frotis de malaria (cualitativo)'),
                ConceptNameFactory.build(locale_preferred=False, locale='es', name='Frotis de paludismo'),
            ]
        )

        source.default_locale = 'en'
        source.supported_locales = ['en']
        source.save()
        self.assertEqual(concept.display_name, 'MALARIA SMEAR, QUALITATIVE')

        source.default_locale = 'fr'
        source.supported_locales = ['fr', 'en']
        source.save()
        self.assertEqual(concept.display_name, 'FROTTIS POUR DÉTECTER PALUDISME')

        source.default_locale = 'es'
        source.supported_locales = ['es']
        source.save()
        self.assertEqual(concept.display_name, 'Frotis de paludismo')

        source.default_locale = 'ht'
        source.supported_locales = ['ht', 'en']
        source.save()
        self.assertEqual(concept.display_name, 'tès MALARYA , kalitatif')

        source.default_locale = 'ti'
        source.supported_locales = ['ti']
        source.save()
        self.assertEqual(concept.display_name, 'MALARIA SMEAR, QUALITATIVE')  # system default locale = en

        source.default_locale = 'ti'
        source.supported_locales = ['ti', 'en']
        source.save()
        self.assertEqual(concept.display_name, 'MALARIA SMEAR, QUALITATIVE')

    def test_display_locale(self):
        preferred_locale = ConceptNameFactory.build(locale_preferred=True)
        concept = ConceptFactory(names=(preferred_locale,))

        self.assertEqual(concept.display_locale, preferred_locale.locale)

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_uses_finite_fallback_score_for_missing_candidate_text(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = {'encoder': None, 'predict_lock': Mock()}
        reranker = Reranker()

        scores = reranker._predict_scores(  # pylint: disable=protected-access
            hits=[{'_source': {'name': '  '}}, {'_source': {'name': None}}],
            txt='malaria',
            name_key='name',
            source_attr='_source',
            should_convert_source_to_dict=True,
        )

        self.assertEqual(scores, [Reranker.MISSING_SCORE, Reranker.MISSING_SCORE])

    @override_settings(RERANKER_SCORE_CACHE_SECONDS=0)
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_scores_hit_by_best_of_name_and_synonyms(self, get_encoder_state_mock):
        encoder_mock = Mock()
        encoder_mock.predict.side_effect = lambda pairs, **_: [0.99 if doc == 'Carbagen' else 0.2 for _, doc in pairs]
        get_encoder_state_mock.return_value = {'encoder': encoder_mock, 'predict_lock': threading.Lock()}
        reranker = Reranker()

        scores = reranker._predict_scores(  # pylint: disable=protected-access
            hits=[
                {'_source': {'name': 'Carbamazepine', 'synonyms': ['Tegretol', 'Carbagen', 'carbagen']}},
                {'_source': {'name': 'Carbomer', 'synonyms': None}},
            ],
            txt='Carbagen',
            name_key='name',
            source_attr='_source',
            should_convert_source_to_dict=True,
            synonyms_key='synonyms',
        )

        self.assertEqual(scores, [0.99, 0.2])
        pairs = encoder_mock.predict.call_args[0][0]
        self.assertEqual(
            pairs, [('Carbagen', 'Carbamazepine'), ('Carbagen', 'Carbagen'), ('Carbagen', 'Tegretol'),
                    ('Carbagen', 'Carbomer')])

    def test_reranker_candidate_texts_reads_synonyms_or_name_objects(self):
        names = [
            {'name': 'Carbamazepine', 'locale': 'en'}, {'name': 'Carbagen', 'locale': 'en'},
            {'name': 'Tegretol', 'locale': 'en', 'retired': True}, {'locale': 'en'}, 'Epitol'
        ]
        keys = ['synonyms', 'names']

        self.assertEqual(
            Reranker._get_candidate_texts(  # pylint: disable=protected-access
                'carbagen', {'display_name': 'Carbamazepine', 'names': names}, 'display_name', keys),
            ['Carbamazepine', 'Carbagen', 'Epitol'])
        self.assertEqual(
            Reranker._get_candidate_texts(  # pylint: disable=protected-access
                'carbagen', {'display_name': 'Carbamazepine', 'synonyms': ['Fabra'], 'names': names},
                'display_name', keys),
            ['Carbamazepine', 'Fabra'])

    def test_reranker_candidate_texts_reads_es_attr_types(self):
        hit = AttrDict({'_source': {
            'name': 'Carbamazepine', 'synonyms': ['Tegretol', 'Carbagen'],
            'names': [{'name': 'Carbagen'}, {'name': 'Epitol', 'retired': True}]}})
        source = Reranker._get_source(hit, '_source', True)  # pylint: disable=protected-access

        self.assertEqual(
            Reranker._get_candidate_texts(  # pylint: disable=protected-access
                'carbagen', source, 'name', 'synonyms'),
            ['Carbamazepine', 'Carbagen', 'Tegretol'])
        self.assertEqual(
            Reranker._get_candidate_texts(  # pylint: disable=protected-access
                'carbagen', source, 'name', 'names'),
            ['Carbamazepine', 'Carbagen'])

    @override_settings(RERANKER_MAX_SYNONYMS=3)
    def test_reranker_candidate_texts_caps_synonyms_by_spelling_similarity(self):
        synonyms = [f'Brand{i}' for i in range(10)] + ['Carbagen']

        texts = Reranker._get_candidate_texts(  # pylint: disable=protected-access
            'carbagen', {'name': 'Carbamazepine', 'synonyms': synonyms}, 'name', 'synonyms')

        self.assertEqual(len(texts), 1 + 3)
        self.assertEqual(texts[:2], ['Carbamazepine', 'Carbagen'])
        self.assertEqual(
            Reranker._get_candidate_texts(  # pylint: disable=protected-access
                'carbagen', {'name': 'Carbamazepine', 'synonyms': synonyms}, 'name', None),
            ['Carbamazepine'])

    @override_settings(RERANKER_SCORE_CACHE_SECONDS=0, RERANKER_MAX_SYNONYMS=2)
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_scores_each_distinct_text_once(self, get_encoder_state_mock):
        encoder_mock = Mock()
        encoder_mock.predict.side_effect = lambda pairs, **_: [0.9 if doc == 'Carbagen' else 0.1 for _, doc in pairs]
        get_encoder_state_mock.return_value = {'encoder': encoder_mock, 'predict_lock': threading.Lock()}

        scores = Reranker()._predict_scores(  # pylint: disable=protected-access
            hits=[
                {'_source': {'name': 'Carbamazepine', 'synonyms': ['Carbagen']}},
                {'_source': {'name': 'Carbagen', 'synonyms': ['Carbamazepine']}},
            ],
            txt='carbagen', name_key='name', source_attr='_source', should_convert_source_to_dict=True,
            synonyms_key='synonyms',
        )

        self.assertEqual(scores, [0.9, 0.9])
        encoder_mock.predict.assert_called_once()
        self.assertEqual(
            encoder_mock.predict.call_args[0][0], [('carbagen', 'Carbamazepine'), ('carbagen', 'Carbagen')])

    @override_settings(RERANKER_SCORE_CACHE_SECONDS=600)
    @patch.object(RerankScoreCache, 'get_client')
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_scores_only_uncached_texts_and_caches_them(self, get_encoder_state_mock, get_client_mock):
        RerankScoreCache.unavailable_until = 0.0
        encoder_mock = Mock()
        encoder_mock.predict.return_value = [0.3]
        get_encoder_state_mock.return_value = {'encoder': encoder_mock, 'predict_lock': threading.Lock()}
        client = get_client_mock.return_value
        client.mget.return_value = [b'0.8', None]
        reranker = Reranker()
        cached_key = reranker._get_score_cache_key('malaria', 'Malaria')  # pylint: disable=protected-access
        new_key = reranker._get_score_cache_key('malaria', 'Malaria smear')  # pylint: disable=protected-access

        scores = reranker._predict_scores(  # pylint: disable=protected-access
            hits=[{'_source': {'name': 'Malaria'}}, {'_source': {'name': 'Malaria smear'}}],
            txt='malaria', name_key='name', source_attr='_source', should_convert_source_to_dict=True,
        )

        self.assertEqual(scores, [0.8, 0.3])
        client.mget.assert_called_once_with([cached_key, new_key])
        encoder_mock.predict.assert_called_once_with([('malaria', 'Malaria smear')])
        client.pipeline.return_value.set.assert_called_once_with(new_key, '0.3', ex=600)
        client.pipeline.return_value.execute.assert_called_once_with()

    @override_settings(RERANKER_SCORE_CACHE_SECONDS=600, RERANKER_SCORE_CACHE_RETRY_SECONDS=30)
    @patch.object(RerankScoreCache, 'get_client')
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_skips_score_cache_after_redis_fails(self, get_encoder_state_mock, get_client_mock):
        RerankScoreCache.unavailable_until = 0.0
        encoder_mock = Mock()
        encoder_mock.predict.return_value = [0.3]
        get_encoder_state_mock.return_value = {'encoder': encoder_mock, 'predict_lock': threading.Lock()}
        client = get_client_mock.return_value
        client.mget.side_effect = redis.TimeoutError('Timeout reading from socket')

        for _ in range(3):
            scores = Reranker()._predict_scores(  # pylint: disable=protected-access
                hits=[{'_source': {'name': 'Malaria'}}],
                txt='malaria', name_key='name', source_attr='_source', should_convert_source_to_dict=True,
            )
            self.assertEqual(scores, [0.3])

        # one failed read, then Redis is skipped: no more reads and no writes, the model scoring every call
        client.mget.assert_called_once()
        client.pipeline.assert_not_called()
        self.assertEqual(encoder_mock.predict.call_count, 3)
        self.assertFalse(RerankScoreCache.is_enabled())
        RerankScoreCache.unavailable_until = 0.0
        self.assertTrue(RerankScoreCache.is_enabled())

    @override_settings(RERANKER_SCORE_CACHE_TIMEOUT_SECONDS=0.2)
    @patch('core.capacity.limiter.build_redis_client')
    def test_rerank_score_cache_client_fails_fast(self, build_redis_client_mock):
        RerankScoreCache.client = None

        self.assertIs(RerankScoreCache.get_client(), build_redis_client_mock.return_value)
        self.assertIs(RerankScoreCache.get_client(), build_redis_client_mock.return_value)
        build_redis_client_mock.assert_called_once_with(timeout=0.2)
        RerankScoreCache.client = None

    def _start_rerank_endpoint(self, answer):
        """A real TEI-like endpoint on localhost: answer(handler, payload) writes each response; requests are kept."""
        received = []

        class RerankEndpoint(BaseHTTPRequestHandler):
            def do_POST(self):  # pylint: disable=invalid-name
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                received.append({'path': self.path, 'payload': payload, 'authorization': self.headers['Authorization']})
                answer(self, payload)

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), RerankEndpoint)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}', received

    @staticmethod
    def _respond(handler, body, status=200):
        data = json.dumps(body).encode('utf-8')
        handler.send_response(status)
        handler.send_header('Content-Type', 'application/json')
        handler.send_header('Content-Length', str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    @classmethod
    def _score_texts_by(cls, scores):
        """Answers each batch with the given score of each text, listed out of order as TEI may."""
        return lambda handler, payload: cls._respond(
            handler, [{'index': i, 'score': scores[text]} for i, text in reversed(list(enumerate(payload['texts'])))])

    @classmethod
    def _fail(cls, status=503):
        return lambda handler, _: cls._respond(handler, {'error': 'unavailable'}, status)

    @staticmethod
    def _encoder_state(*scores):
        encoder = Mock()
        encoder.predict.side_effect = lambda pairs, **_: list(scores) or [0.6] * len(pairs)
        return {'encoder': encoder, 'predict_lock': threading.Lock()}

    @staticmethod
    def _endpoint_settings(url, **extra):
        return override_settings(**{
            'RERANKER_SERVICE_URL': url, 'RERANKER_SCORE_CACHE_SECONDS': 0, 'ENCODER_MODEL_NAME': 'default/model',
            **extra})

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_scores_with_endpoint_in_batches(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = {'encoder': None, 'predict_lock': threading.Lock()}
        url, received = self._start_rerank_endpoint(self._score_texts_by({'A': 0.9, 'B': 0.2, 'C': 0.5}))

        with self._endpoint_settings(url, RERANKER_SERVICE_TOKEN='secret', RERANKER_SERVICE_BATCH_SIZE=2):
            scores = Reranker()._predict_scores(  # pylint: disable=protected-access
                hits=[{'name': 'A'}, {'name': 'B'}, {'name': 'C'}], txt='a', name_key='name', source_attr=None,
                should_convert_source_to_dict=True)

        self.assertEqual(scores, [0.9, 0.2, 0.5])
        self.assertEqual([request['path'] for request in received], ['/rerank', '/rerank'])
        self.assertEqual(
            [request['payload'] for request in received],
            [{'query': 'a', 'texts': ['A', 'B'], 'truncate': True, 'raw_scores': False},
             {'query': 'a', 'texts': ['C'], 'truncate': True, 'raw_scores': False}])
        self.assertEqual({request['authorization'] for request in received}, {'Bearer secret'})

    @patch.object(RerankScoreCache, 'get_many', return_value={})
    @patch.object(RerankScoreCache, 'set_many')
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_rejects_a_malformed_endpoint_answer(self, get_encoder_state_mock, set_many_mock, _):
        get_encoder_state_mock.return_value = {'encoder': None, 'predict_lock': threading.Lock()}
        for answer in [
                {'scores': [0.5, 0.5]},
                [{'index': 0, 'score': 0.5}],
                [{'index': 0, 'score': 0.5}, {'index': -1, 'score': 0.5}],
                [{'index': 0, 'score': 0.5}, {'index': 0, 'score': 0.5}],
                [{'index': 0, 'score': 0.5}, {'index': 2, 'score': 0.5}],
                [{'index': 0, 'score': 0.5}, {'index': 1.0, 'score': 0.5}],
                [{'index': 0, 'score': 0.5}, {'index': True, 'score': 0.5}],
                [{'index': 0, 'score': 0.5}, {'index': 1, 'score': float('inf')}],
                [{'index': 0, 'score': 0.5}, {'index': 1, 'score': float('nan')}],
                [{'index': 0, 'score': 0.5}, {'index': 1, 'score': 3.2}],
                [{'index': 0, 'score': 0.5}, {'index': 1, 'score': -0.1}],
                [{'index': 0, 'score': 0.5}, {'index': 1, 'score': 10 ** 400}],
                [{'index': 0, 'score': 0.5}, {'index': 1, 'score': '0.5'}],
                [{'index': 0, 'score': 0.5}, {'index': 1, 'score': True}],
                [{'index': 0, 'score': 0.5}, {'index': 1}],
                [{'index': 0, 'score': 0.5}, 'B'],
        ]:
            with self.subTest(answer=answer):
                url, received = self._start_rerank_endpoint(
                    lambda handler, _, answer=answer: self._respond(handler, answer))
                with self._endpoint_settings(
                        url, RERANKER_SCORE_CACHE_SECONDS=600, RERANKER_SERVICE_BATCH_SIZE=2), \
                        self.assertRaises(RerankerUnavailable):
                    Reranker().rerank(hits=[{'name': 'A'}, {'name': 'B'}, {'name': 'C'}, {'name': 'D'}], txt='a')
                self.assertEqual(len(received), 1)  # the bad first batch stops the second being sent
                set_many_mock.assert_not_called()

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_with_an_empty_model_name_uses_the_endpoint(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = {'encoder': None, 'predict_lock': threading.Lock()}
        url, received = self._start_rerank_endpoint(self._score_texts_by({'A': 0.9}))

        with self._endpoint_settings(url):
            reranker = Reranker(model_name='')
            scores = reranker._predict_scores(  # pylint: disable=protected-access
                hits=[{'name': 'A'}], txt='a', name_key='name', source_attr=None, should_convert_source_to_dict=True)

        self.assertIsNone(reranker.model_name)
        self.assertEqual(scores, [0.9])
        self.assertEqual(len(received), 1)

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_is_unavailable_when_endpoint_fails_and_no_model_is_loaded(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = {'encoder': None, 'predict_lock': threading.Lock()}
        for answer in [self._fail(503), lambda handler, _: self._respond(handler, [])]:  # an error, too few scores
            url, received = self._start_rerank_endpoint(answer)
            with self._endpoint_settings(url), self.assertRaises(RerankerUnavailable):
                Reranker().rerank(hits=[{'name': 'A'}], txt='a')
            self.assertEqual(len(received), 1)

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_scores_in_process_when_endpoint_fails_and_model_is_loaded(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state(0.7)
        url, _ = self._start_rerank_endpoint(self._fail(503))

        with self._endpoint_settings(url):
            scores = Reranker()._predict_scores(  # pylint: disable=protected-access
                hits=[{'name': 'A'}], txt='a', name_key='name', source_attr=None, should_convert_source_to_dict=True)

        self.assertEqual(scores, [0.7])
        get_encoder_state_mock.return_value['encoder'].predict.assert_called_once_with([('a', 'A')])

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_uses_endpoint_only_for_default_model(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state(0.4)
        url, received = self._start_rerank_endpoint(self._score_texts_by({'A': 0.9}))

        with self._endpoint_settings(url):
            self.assertTrue(Reranker().uses_service)
            self.assertTrue(Reranker(model_name='default/model').uses_service)
            custom = Reranker(model_name='custom/model')
            self.assertFalse(custom.uses_service)
            self.assertEqual(
                custom._predict_scores(  # pylint: disable=protected-access
                    hits=[{'name': 'A'}], txt='a', name_key='name', source_attr=None,
                    should_convert_source_to_dict=True),
                [0.4])
            with override_settings(RERANKER_SERVICE_URL=''):
                self.assertFalse(Reranker().uses_service)
        self.assertEqual(received, [])

    @patch('core.common.search.Reranker')
    def test_search_skips_reranking_when_reranker_is_unavailable(self, reranker_mock):
        hits = [{'_id': 1}, {'_id': 2}]
        search = CustomESSearch(None)
        reranker_mock.return_value.rerank.return_value = list(reversed(hits))

        self.assertEqual(
            search._rerank_hits(hits, 'malaria', None), (list(reversed(hits)), True))  # pylint: disable=protected-access
        self.assertTrue(search.reranked)

        reranker_mock.return_value.rerank.side_effect = RerankerUnavailable('endpoint down')

        self.assertEqual(search._rerank_hits(hits, 'malaria', None), (hits, False))  # pylint: disable=protected-access
        self.assertFalse(search.reranked)

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_stops_calling_a_slow_endpoint_when_the_request_budget_is_spent(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = {'encoder': None, 'predict_lock': threading.Lock()}

        def slow(handler, payload):  # each batch takes 0.3 s of the 0.5 s budget
            time.sleep(0.3)
            self._score_texts_by({'A': 0.5, 'B': 0.5, 'C': 0.5, 'D': 0.5})(handler, payload)
        url, received = self._start_rerank_endpoint(slow)
        budget = RerankBudget(seconds=0.5)

        with self._endpoint_settings(url, RERANKER_SERVICE_BATCH_SIZE=1):
            started_at = time.monotonic()
            with self.assertRaises(RerankerUnavailable):
                Reranker(budget=budget).rerank(hits=[{'name': 'A'}, {'name': 'B'}, {'name': 'C'}], txt='a')
            self.assertLess(time.monotonic() - started_at, 0.9)
            self.assertEqual(len(received), 2)  # the second batch was cut off at the budget, the third never sent
            self.assertTrue(budget.failed)

            # the next row of the same request doesn't call the endpoint again
            with self.assertRaises(RerankerUnavailable):
                Reranker(budget=budget).rerank(hits=[{'name': 'D'}], txt='d')
            self.assertEqual(len(received), 2)

    @staticmethod
    def _hang(disconnected=None):
        """Answers nothing for 3 s, or until the client hangs up."""
        def answer(handler, _):
            for _ in range(60):
                readable, _, _ = select.select([handler.connection], [], [], 0.05)
                if readable and not handler.connection.recv(1, socket.MSG_PEEK):
                    if disconnected:
                        disconnected.set()
                    return
        return answer

    def _rank_with_endpoint(self, budget_seconds=0.3):
        """Ranks one hit with a fresh request budget, returning its scores and how long it took."""
        started_at = time.monotonic()
        scores = Reranker(budget=RerankBudget(seconds=budget_seconds))._predict_scores(  # pylint: disable=protected-access
            hits=[{'name': 'A'}], txt='a', name_key='name', source_attr=None, should_convert_source_to_dict=True)
        return scores, time.monotonic() - started_at

    @patch.object(Reranker, 'DOWN_AFTER_TIMEOUT_SECONDS', 0.1)
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_skips_a_hung_endpoint_until_its_retry_time(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state(0.6)
        url, received = self._start_rerank_endpoint(self._hang())

        with self._endpoint_settings(url, RERANKER_SERVICE_RETRY_SECONDS=30):
            scores, seconds = self._rank_with_endpoint()
            self.assertEqual(scores, [0.6])
            self.assertLess(seconds, 1)
            self.assertEqual(len(received), 1)

            # the next requests fall back at once, without calling it
            for _ in range(3):
                scores, seconds = self._rank_with_endpoint()
                self.assertEqual(scores, [0.6])
                self.assertLess(seconds, 0.1)
            self.assertEqual(len(received), 1)

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_keeps_calling_an_endpoint_that_fails_fast_or_runs_out_of_a_short_budget(
            self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state(0.6)
        for answer in [self._fail(503), self._hang()]:  # a 503, and a timeout of a budget under 5 s
            url, received = self._start_rerank_endpoint(answer)
            with self.subTest(answer=answer), self._endpoint_settings(url):
                self._rank_with_endpoint()
                self._rank_with_endpoint()
                self.assertEqual(len(received), 2)
                self.assertIsNone(RerankEndpointStatus.local_down_until)

    @patch.object(Reranker, 'DOWN_AFTER_TIMEOUT_SECONDS', 0.1)
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_lets_one_request_retry_the_endpoint_when_its_retry_time_comes(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state(0.6)
        healthy = threading.Event()
        hang = self._hang()

        def answer(handler, payload):
            if healthy.is_set():
                self._score_texts_by({'A': 0.9})(handler, payload)
            else:
                hang(handler, payload)
        url, received = self._start_rerank_endpoint(answer)

        with self._endpoint_settings(url, RERANKER_SERVICE_RETRY_SECONDS=0.2):
            RerankEndpointStatus.mark_down()
            self.assertEqual(self._rank_with_endpoint()[0], [0.6])
            self.assertEqual(len(received), 0)

            time.sleep(0.25)  # retry time: the one request that retries it hangs, so it's skipped again
            self.assertEqual(RerankEndpointStatus.check(probe_seconds=5)[0], RerankEndpointStatus.PROBE)
            self.assertEqual(RerankEndpointStatus.check(probe_seconds=5)[0], RerankEndpointStatus.DOWN)
            RerankEndpointStatus.local_probe_until = 0.0  # as if that probe were abandoned and its claim ran out
            self.assertEqual(self._rank_with_endpoint()[0], [0.6])
            self.assertEqual(len(received), 1)
            self.assertEqual(self._rank_with_endpoint()[0], [0.6])
            self.assertEqual(len(received), 1)

            healthy.set()
            time.sleep(0.25)  # this time the retry succeeds, and every request uses it again
            self.assertEqual(self._rank_with_endpoint()[0], [0.9])
            self.assertIsNone(RerankEndpointStatus.local_down_until)
            self.assertEqual(self._rank_with_endpoint()[0], [0.9])
            self.assertEqual(len(received), 3)

    @patch.object(Reranker, 'DOWN_AFTER_TIMEOUT_SECONDS', 0.5)
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_retry_that_times_out_starts_a_new_cooldown_in_redis(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state(0.6)
        url, received = self._start_rerank_endpoint(self._hang())
        client = fakeredis.FakeRedis()
        client.set(RerankEndpointStatus.DOWN_KEY, repr(time.time() - 1))  # its retry time has come

        with patch.object(RerankEndpointStatus, '_get_shared_client', return_value=client), \
                self._endpoint_settings(url, RERANKER_SERVICE_RETRY_SECONDS=30):
            self.assertEqual(self._rank_with_endpoint(budget_seconds=1)[0], [0.6])  # the claim is in whole seconds
            self.assertEqual(len(received), 1)
            self.assertGreater(float(client.get(RerankEndpointStatus.DOWN_KEY)), time.time() + 25)

            scores, seconds = self._rank_with_endpoint(budget_seconds=1)
            self.assertEqual(scores, [0.6])
            self.assertLess(seconds, 0.5)
            self.assertEqual(len(received), 1)

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_doesnt_skip_an_endpoint_that_answers_an_error_or_drops_a_connection(
            self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state(0.6)

        def drop(*_):
            """Closes the connection without answering."""
        for name, answer in [('503', self._fail(503)), ('413', self._fail(413)), ('dropped', drop)]:
            for retrying in [False, True]:
                url, received = self._start_rerank_endpoint(answer)
                RerankEndpointStatus.reset()
                if retrying:
                    RerankEndpointStatus.local_down_until = time.time() - 1
                with self.subTest(answer=name, retrying=retrying), self._endpoint_settings(url):
                    self.assertEqual(self._rank_with_endpoint(budget_seconds=5)[0], [0.6])
                    self.assertEqual(len(received), 1)
                    self.assertEqual(RerankEndpointStatus.check(probe_seconds=5), (RerankEndpointStatus.UP, None))

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_skips_an_endpoint_it_cant_connect_to(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state(0.6)
        with socket.socket() as unused:
            unused.bind(('127.0.0.1', 0))  # bound but not listening, so connections are refused
            with self._endpoint_settings(f'http://127.0.0.1:{unused.getsockname()[1]}'):
                self.assertEqual(self._rank_with_endpoint(budget_seconds=5)[0], [0.6])
        self.assertEqual(RerankEndpointStatus.check(probe_seconds=5), (RerankEndpointStatus.DOWN, None))

    def test_rerank_endpoint_status_is_shared_through_redis(self):
        client = fakeredis.FakeRedis()
        with patch.object(RerankEndpointStatus, '_get_shared_client', return_value=client), \
                override_settings(RERANKER_SERVICE_RETRY_SECONDS=30):
            RerankEndpointStatus.mark_down()
            RerankEndpointStatus.reset()  # as another process sees it

            self.assertEqual(RerankEndpointStatus.check(probe_seconds=5), (RerankEndpointStatus.DOWN, None))
            self.assertGreater(client.ttl(RerankEndpointStatus.DOWN_KEY), 30)

            client.set(RerankEndpointStatus.DOWN_KEY, repr(time.time() - 1))  # its retry time has come
            status, probe = RerankEndpointStatus.check(probe_seconds=5)
            self.assertEqual(status, RerankEndpointStatus.PROBE)
            self.assertEqual(RerankEndpointStatus.check(probe_seconds=5), (RerankEndpointStatus.DOWN, None))

            RerankEndpointStatus.mark_up(probe)
            self.assertEqual(RerankEndpointStatus.check(probe_seconds=5), (RerankEndpointStatus.UP, None))
            self.assertEqual(client.keys('rerank_endpoint:*'), [])

    def test_rerank_endpoint_probe_applies_only_to_the_cooldown_it_claimed(self):
        for shared in [True, False]:
            with self.subTest(shared=shared), patch.object(
                    RerankEndpointStatus, '_get_shared_client', return_value=fakeredis.FakeRedis() if shared else None
            ), override_settings(RERANKER_SERVICE_RETRY_SECONDS=0.05):
                RerankEndpointStatus.reset()

                # a stale probe's success doesn't clear a cooldown set after it claimed its own
                RerankEndpointStatus.mark_down()
                time.sleep(0.06)
                status, stale_probe = RerankEndpointStatus.check(probe_seconds=5)
                self.assertEqual(status, RerankEndpointStatus.PROBE)
                with override_settings(RERANKER_SERVICE_RETRY_SECONDS=30):
                    RerankEndpointStatus.mark_down()  # another request found it down meanwhile
                RerankEndpointStatus.mark_up(stale_probe)
                self.assertEqual(RerankEndpointStatus.check(probe_seconds=5)[0], RerankEndpointStatus.DOWN)

                # nor does its failure shorten or replace that newer cooldown
                RerankEndpointStatus.mark_down(stale_probe)
                time.sleep(0.06)  # past the cooldown the stale failure would have set
                self.assertEqual(RerankEndpointStatus.check(probe_seconds=5)[0], RerankEndpointStatus.DOWN)

    def test_rerank_endpoint_probe_isnt_claimed_from_a_stale_read(self):
        client = fakeredis.FakeRedis()
        with patch.object(RerankEndpointStatus, '_get_shared_client', return_value=client), \
                override_settings(RERANKER_SERVICE_RETRY_SECONDS=0.05):
            RerankEndpointStatus.mark_down()
            time.sleep(0.06)
            stale_read = client.get(RerankEndpointStatus.DOWN_KEY)  # a worker reads the expired cooldown, then pauses

            status, probe = RerankEndpointStatus.check(probe_seconds=5)  # another worker probes, and succeeds
            self.assertEqual(status, RerankEndpointStatus.PROBE)
            RerankEndpointStatus.mark_up(probe)

            original_get = client.get
            reads = iter([stale_read])
            with patch.object(client, 'get', side_effect=lambda key: next(reads, None) or original_get(key)):
                self.assertEqual(RerankEndpointStatus.check(probe_seconds=5), (RerankEndpointStatus.DOWN, None))
            self.assertIsNone(client.get(RerankEndpointStatus.PROBE_KEY))

    @patch.object(RerankScoreCache, 'mark_unavailable')
    def test_rerank_endpoint_status_is_kept_in_process_when_redis_fails(self, mark_unavailable_mock):
        client = Mock()
        client.get.side_effect = client.set.side_effect = client.pipeline.side_effect = ConnectionError('down')
        with patch.object(RerankEndpointStatus, '_get_shared_client', return_value=client), \
                override_settings(RERANKER_SERVICE_RETRY_SECONDS=30):
            RerankEndpointStatus.mark_down()

            self.assertEqual(RerankEndpointStatus.check(probe_seconds=5)[0], RerankEndpointStatus.DOWN)
        mark_unavailable_mock.assert_called()

        # once Redis is back, a cooldown it couldn't record still holds until it ends
        with patch.object(RerankEndpointStatus, '_get_shared_client', return_value=fakeredis.FakeRedis()):
            self.assertEqual(RerankEndpointStatus.check(probe_seconds=5)[0], RerankEndpointStatus.DOWN)
            RerankEndpointStatus.local_down_until = time.time() - 1
            self.assertEqual(RerankEndpointStatus.check(probe_seconds=5)[0], RerankEndpointStatus.UP)

    @patch.object(Reranker, 'DOWN_AFTER_TIMEOUT_SECONDS', 0.5)
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_doesnt_skip_an_endpoint_whose_last_batch_ran_into_the_request_deadline(
            self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state()
        hang = self._hang()

        def answer(handler, payload):
            if payload['texts'] == ['C']:
                hang(handler, payload)
            else:
                time.sleep(0.35)
                self._score_texts_by({'A': 0.9, 'B': 0.8})(handler, payload)
        for retrying in [False, True]:
            url, received = self._start_rerank_endpoint(answer)
            RerankEndpointStatus.local_down_until = time.time() - 1 if retrying else None
            with self.subTest(retrying=retrying), self._endpoint_settings(
                    url, RERANKER_SERVICE_BATCH_SIZE=1, RERANKER_SERVICE_RETRY_SECONDS=30):
                Reranker(budget=RerankBudget(seconds=1.0)).rerank(  # C starts at ~0.7 s, with ~0.3 s left
                    hits=[{'name': 'A'}, {'name': 'B'}, {'name': 'C'}], txt='a')

                self.assertEqual(len(received), 3)
                self.assertIsNone(RerankEndpointStatus.local_down_until)

    def test_reranker_describes_an_endpoint_error_without_its_text(self):
        error = aiohttp.ClientResponseError(Mock(), (), status=401, message='Bearer secret was rejected')

        self.assertEqual(Reranker._describe_error(error), 'ClientResponseError 401')  # pylint: disable=protected-access
        self.assertEqual(Reranker._describe_error(TimeoutError('x')), 'TimeoutError')  # pylint: disable=protected-access

    def test_reranker_number_settings_fall_back_on_blank_and_reject_invalid_values(self):
        from core.settings import get_positive_number_from_env
        for value, expected in [(None, 20.0), ('', 20.0), (' ', 20.0), ('2.5', 2.5)]:
            with patch.dict(os.environ, {} if value is None else {'TEST_RERANK_NUMBER': value}):
                self.assertEqual(get_positive_number_from_env('TEST_RERANK_NUMBER', 20.0), expected)
        for value in ['abc', 'inf', 'nan', '0', '-1']:
            with patch.dict(os.environ, {'TEST_RERANK_NUMBER': value}), self.assertRaises(ImproperlyConfigured):
                get_positive_number_from_env('TEST_RERANK_NUMBER', 20.0)
        with patch.dict(os.environ, {'TEST_RERANK_NUMBER': '1.5'}), self.assertRaises(ImproperlyConfigured):
            get_positive_number_from_env('TEST_RERANK_NUMBER', 32, int)

    def test_reranker_service_url_setting_is_checked(self):
        from core.settings import get_reranker_service_url
        for url, token, expected in [
                (None, '', ''), ('', 'secret', ''),
                ('https://abc.endpoints.huggingface.cloud/', 'secret', 'https://abc.endpoints.huggingface.cloud'),
                ('https://proxy.example.org/reranker', 'secret', 'https://proxy.example.org/reranker'),
                ('http://reranker:8080', '', 'http://reranker:8080'),
                ('http://localhost:8080', 'secret', 'http://localhost:8080')]:
            self.assertEqual(get_reranker_service_url(url, token), expected)
        for url, token in [
                ('https://abc.endpoints.huggingface.cloud/rerank', ''), ('abc.endpoints.huggingface.cloud', ''),
                ('ftp://reranker', ''), ('http://abc.endpoints.huggingface.cloud', 'secret'),
                ('https://example.org/proxy?region=us', ''), ('https://example.org/proxy#rerank', ''),
                ('https://example.org/?', ''), ('https://example.org/proxy#', '')]:
            with self.assertRaises(ImproperlyConfigured):
                get_reranker_service_url(url, token)

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_gives_up_on_a_stalled_endpoint_and_its_next_call_goes_through(self, get_encoder_state_mock):
        for stage in ['headers', 'body']:
            with self.subTest(stalled=stage):
                get_encoder_state_mock.return_value = self._encoder_state(0.6)
                disconnected = threading.Event()

                def answer(handler, payload, stage=stage, disconnected=disconnected):
                    if payload['query'] != 'slow':
                        self._score_texts_by({'B': 0.42})(handler, payload)
                        return
                    if stage == 'body':  # headers, then a body that trickles in for 3 s
                        handler.send_response(200)
                        handler.send_header('Content-Length', '1000')
                        handler.end_headers()
                    for _ in range(60):
                        try:
                            if stage == 'body':
                                handler.wfile.write(b' ')
                                handler.wfile.flush()
                            readable, _, _ = select.select([handler.connection], [], [], 0.05)
                            if readable and not handler.connection.recv(1, socket.MSG_PEEK):
                                disconnected.set()  # the client closed the connection
                                return
                        except OSError:
                            disconnected.set()
                            return
                url, received = self._start_rerank_endpoint(answer)

                with self._endpoint_settings(url):
                    started_at = time.monotonic()
                    scores = Reranker(budget=RerankBudget(seconds=0.3))._predict_scores(  # pylint: disable=protected-access
                        hits=[{'name': 'A'}], txt='slow', name_key='name', source_attr=None,
                        should_convert_source_to_dict=True)

                    self.assertLess(time.monotonic() - started_at, 1)
                    self.assertEqual(scores, [0.6])  # scored in-process instead
                    self.assertTrue(disconnected.wait(1))

                    started_at = time.monotonic()
                    scores = Reranker(budget=RerankBudget())._predict_scores(  # pylint: disable=protected-access
                        hits=[{'name': 'B'}], txt='fast', name_key='name', source_attr=None,
                        should_convert_source_to_dict=True)

                    self.assertLess(time.monotonic() - started_at, 1)
                    self.assertEqual(scores, [0.42])
                    self.assertEqual(len(received), 2)

    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_rows_after_an_endpoint_failure_score_in_process(self, get_encoder_state_mock):
        get_encoder_state_mock.return_value = self._encoder_state()
        url, received = self._start_rerank_endpoint(self._fail(503))
        budget = RerankBudget()

        with self._endpoint_settings(url):
            for name in ['A', 'B', 'C']:
                Reranker(budget=budget).rerank(hits=[{'name': name}], txt='a')

        self.assertEqual(len(received), 1)
        self.assertEqual(get_encoder_state_mock.return_value['encoder'].predict.call_count, 3)

    @patch.object(RerankScoreCache, 'get_many')
    @patch.object(RerankScoreCache, 'set_many')
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_never_mixes_endpoint_and_in_process_scores(
            self, get_encoder_state_mock, set_many_mock, get_many_mock):
        get_encoder_state_mock.return_value = self._encoder_state(0.1, 0.2)
        url, _ = self._start_rerank_endpoint(self._fail(503))

        with self._endpoint_settings(url, RERANKER_SCORE_CACHE_SECONDS=600):
            reranker = Reranker()
            endpoint_key = reranker._get_score_cache_key(  # pylint: disable=protected-access
                'a', 'A', reranker.service_backend)
            # the endpoint scored A earlier; it fails on B
            get_many_mock.side_effect = lambda keys: {endpoint_key: 0.9} if endpoint_key in keys else {}

            scores = reranker._predict_scores(  # pylint: disable=protected-access
                hits=[{'name': 'A'}, {'name': 'B'}], txt='a', name_key='name', source_attr=None,
                should_convert_source_to_dict=True)
            local_keys = [reranker._get_score_cache_key('a', doc) for doc in ['A', 'B']]  # pylint: disable=protected-access

        self.assertEqual(scores, [0.1, 0.2])
        get_encoder_state_mock.return_value['encoder'].predict.assert_called_once_with([('a', 'A'), ('a', 'B')])
        self.assertEqual(set_many_mock.call_args.args[0], dict(zip(local_keys, [0.1, 0.2])))

    @override_settings(RERANKER_SERVICE_URL='http://reranker')
    def test_reranker_score_cache_key_differs_by_backend(self):
        with patch.object(Reranker, '_get_encoder_state', return_value={'encoder': None, 'predict_lock': None}):
            reranker = Reranker()

        self.assertNotEqual(
            reranker._get_score_cache_key('a', 'A', reranker.service_backend),  # pylint: disable=protected-access
            reranker._get_score_cache_key('a', 'A'))  # pylint: disable=protected-access
        self.assertEqual(
            reranker._get_score_cache_key('a', 'A'),  # pylint: disable=protected-access
            reranker._get_score_cache_key('a', 'A', Reranker.LOCAL_BACKEND))  # pylint: disable=protected-access

    def test_reranked_header_is_exposed_to_browsers(self):
        self.assertIn(HEADER_RERANKED, settings.CORS_EXPOSE_HEADERS)

    def test_reranker_score_cache_key_differs_by_model_query_and_text(self):
        with patch.object(Reranker, '_get_encoder_state', return_value={'encoder': None, 'predict_lock': None}):
            default = Reranker()
            custom = Reranker(model_name='Qwen/Qwen3-Reranker-0.6B')
        key = default._get_score_cache_key('malaria', 'Malaria')  # pylint: disable=protected-access

        self.assertTrue(key.startswith(Reranker.SCORE_CACHE_KEY_PREFIX))
        self.assertEqual(key, default._get_score_cache_key('malaria', 'Malaria'))  # pylint: disable=protected-access
        self.assertNotEqual(key, custom._get_score_cache_key('malaria', 'Malaria'))  # pylint: disable=protected-access
        self.assertNotEqual(key, default._get_score_cache_key('malaria ', 'Malaria'))  # pylint: disable=protected-access
        self.assertNotEqual(key, default._get_score_cache_key('malaria', 'Malaria smear'))  # pylint: disable=protected-access
        self.assertNotEqual(
            default._get_score_cache_key('a\x00b', 'c'),  # pylint: disable=protected-access
            default._get_score_cache_key('a', 'b\x00c'))  # pylint: disable=protected-access
        self.assertNotEqual(
            default._get_score_cache_key('a", "b', 'c'),  # pylint: disable=protected-access
            default._get_score_cache_key('a', 'b", "c'))  # pylint: disable=protected-access

    @override_settings(RERANKER_SCORE_CACHE_SECONDS=0)
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_uses_sigmoid_activation_for_qwen_models(self, get_encoder_state_mock):
        encoder_mock = Mock()
        encoder_mock.predict.return_value = [0.42]
        get_encoder_state_mock.return_value = {'encoder': encoder_mock, 'predict_lock': threading.Lock()}
        reranker = Reranker(model_name='Qwen/Qwen3-Reranker-0.6B')

        scores = reranker._predict_scores(  # pylint: disable=protected-access
            hits=[{'_source': {'name': 'malaria test'}}],
            txt='malaria',
            name_key='name',
            source_attr='_source',
            should_convert_source_to_dict=True,
        )

        self.assertEqual(scores, [0.42])
        _, kwargs = encoder_mock.predict.call_args
        self.assertIsNotNone(kwargs['activation_fn'])
        self.assertEqual(kwargs['activation_fn'].__class__.__name__, 'Sigmoid')

    @override_settings(RERANKER_SIGMOID_MODEL_PREFIXES=['myorg/qwen3-reranker-ft'], RERANKER_SCORE_CACHE_SECONDS=0)
    @patch.object(Reranker, '_get_encoder_state')
    def test_reranker_uses_configured_sigmoid_prefixes(self, get_encoder_state_mock):
        encoder_mock = Mock()
        encoder_mock.predict.return_value = [0.42]
        get_encoder_state_mock.return_value = {'encoder': encoder_mock, 'predict_lock': threading.Lock()}
        reranker = Reranker(model_name='myorg/qwen3-reranker-ft-v1')

        scores = reranker._predict_scores(  # pylint: disable=protected-access
            hits=[{'_source': {'name': 'malaria test'}}],
            txt='malaria',
            name_key='name',
            source_attr='_source',
            should_convert_source_to_dict=True,
        )

        self.assertEqual(scores, [0.42])
        _, kwargs = encoder_mock.predict.call_args
        self.assertIsNotNone(kwargs['activation_fn'])
        self.assertEqual(kwargs['activation_fn'].__class__.__name__, 'Sigmoid')

    @override_settings(RERANKER_CUSTOM_ENCODER_CACHE_SIZE=1, RERANKER_CUSTOM_ENCODER_CACHE_TTL=300)
    @patch.object(Reranker, '_load_encoder')
    def test_custom_reranker_encoder_is_cached_between_requests(self, load_encoder_mock):
        encoder = Mock()
        load_encoder_mock.return_value = encoder
        Reranker.CUSTOM_ENCODER_CACHE.clear()

        first = Reranker(model_name='Qwen/Qwen3-Reranker-0.6B')
        second = Reranker(model_name='Qwen/Qwen3-Reranker-0.6B')

        self.assertIs(first.encoder, second.encoder)
        load_encoder_mock.assert_called_once_with('Qwen/Qwen3-Reranker-0.6B')
        Reranker.CUSTOM_ENCODER_CACHE.clear()

    @override_settings(RERANKER_CUSTOM_ENCODER_CACHE_SIZE=1, RERANKER_CUSTOM_ENCODER_CACHE_TTL=300)
    @patch.object(Reranker, '_release_memory')
    @patch.object(Reranker, '_load_encoder')
    def test_custom_reranker_encoder_eviction_releases_previous_model(self, load_encoder_mock, release_memory_mock):
        old_encoder = Mock()
        new_encoder = Mock()
        load_encoder_mock.side_effect = [old_encoder, new_encoder]
        Reranker.CUSTOM_ENCODER_CACHE.clear()

        first = Reranker(model_name='Qwen/Qwen3-Reranker-0.6B')
        second = Reranker(model_name='BAAI/bge-reranker-v2-m3-custom')

        self.assertIs(first.encoder, old_encoder)
        self.assertIs(second.encoder, new_encoder)
        release_memory_mock.assert_called_once_with()
        self.assertEqual(list(Reranker.CUSTOM_ENCODER_CACHE.keys()), ['BAAI/bge-reranker-v2-m3-custom'])
        Reranker.CUSTOM_ENCODER_CACHE.clear()

    @override_settings(RERANKER_CUSTOM_ENCODER_CACHE_SIZE=1, RERANKER_CUSTOM_ENCODER_CACHE_TTL=10)
    @patch.object(Reranker, '_release_memory')
    @patch.object(Reranker, '_load_encoder')
    def test_custom_reranker_encoder_ttl_expiry_reloads_model(
            self, load_encoder_mock, release_memory_mock):
        first_encoder = Mock()
        second_encoder = Mock()
        load_encoder_mock.side_effect = [first_encoder, second_encoder]
        Reranker.CUSTOM_ENCODER_CACHE.clear()

        first = Reranker(model_name='Qwen/Qwen3-Reranker-0.6B')
        Reranker.CUSTOM_ENCODER_CACHE['Qwen/Qwen3-Reranker-0.6B']['expires_at'] = 0
        second = Reranker(model_name='Qwen/Qwen3-Reranker-0.6B')

        self.assertIs(first.encoder, first_encoder)
        self.assertIs(second.encoder, second_encoder)
        release_memory_mock.assert_called_once_with()
        self.assertEqual(load_encoder_mock.call_count, 2)
        Reranker.CUSTOM_ENCODER_CACHE.clear()

    def test_default_name_locales(self):
        es_locale = ConceptNameFactory.build(locale='es')
        en_locale = ConceptNameFactory.build(locale='en')
        concept = ConceptFactory(names=(es_locale, en_locale))

        default_name_locales = concept.default_name_locales

        self.assertEqual(default_name_locales.count(), 1)
        self.assertEqual(default_name_locales.first(), en_locale)

    def test_default_description_locales(self):
        es_locale = ConceptDescriptionFactory.build(locale='es')
        en_locale = ConceptDescriptionFactory.build(locale='en')
        concept = ConceptFactory(descriptions=(es_locale, en_locale))

        default_description_locales = concept.default_description_locales

        self.assertEqual(default_description_locales.count(), 1)
        self.assertEqual(default_description_locales.first(), en_locale)

    def test_names_for_default_locale(self):
        es_locale = ConceptNameFactory.build(locale='es', name='Not English')
        en_locale = ConceptNameFactory.build(locale='en', name='English')
        concept = ConceptFactory(names=(es_locale, en_locale))

        self.assertEqual(concept.names_for_default_locale, [en_locale.name])

    def test_descriptions_for_default_locale(self):
        es_locale = ConceptDescriptionFactory.build(locale='es', name='Not English')
        en_locale = ConceptDescriptionFactory.build(locale='en', name='English')
        concept = ConceptFactory(descriptions=(es_locale, en_locale))

        self.assertEqual(concept.descriptions_for_default_locale, [en_locale.name])

    def test_persist_new(self):
        source = OrganizationSourceFactory(version=HEAD)
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)
        self.assertEqual(concept.version, str(concept.id))
        self.assertEqual(source.concepts_set.count(), 2)
        self.assertEqual(source.concepts.count(), 2)
        self.assertEqual(
            concept.uri,
            f'/orgs/{source.organization.mnemonic}/sources/{source.mnemonic}/concepts/{concept.mnemonic}/'
        )

    @patch('core.concepts.models.process_hierarchy_for_new_concept')
    def test_persist_new_with_skip_hierarchy_tasks_flag(self, process_hierarchy_mock):
        source = OrganizationSourceFactory(version=HEAD)
        parent_concept = ConceptFactory(parent=source)
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'parent_concept_urls': [parent_concept.uri],
            '_skip_hierarchy_tasks': True,
        })

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)
        process_hierarchy_mock.assert_not_called()

    def test_persist_new_with_autoid_sequential_goes_past_ids_set_by_hand_and_dropped(self):
        source = OrganizationSourceFactory(version=HEAD, autoid_concept_mnemonic='sequential')

        def persist(**kwargs):
            return Concept.persist_new({
                **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'parent': source, 'mnemonic': None,
                'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)], **kwargs
            })

        self.assertEqual(persist().mnemonic, '1')
        self.assertEqual(persist(mnemonic='40').mnemonic, '40')
        self.assertEqual(persist().mnemonic, '41')
        dropped = ConceptFactory(parent=source, mnemonic='80')
        dropped.sources.clear()
        self.assertEqual(persist().mnemonic, '81')
        self.assertEqual(persist().mnemonic, '82')

    def test_persist_new_with_autoid_sequential(self):
        source = OrganizationSourceFactory(
            version=HEAD, autoid_concept_mnemonic='sequential', autoid_concept_external_id='sequential')
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'parent': source, 'mnemonic': None,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)
        self.assertEqual(concept.mnemonic, '1')
        self.assertEqual(concept.external_id, '1')

        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'parent': source, 'mnemonic': None,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)
        self.assertEqual(concept.mnemonic, '2')
        self.assertEqual(concept.external_id, '2')

        for concept in Concept.objects.filter(mnemonic='1'):
            concept.delete()

        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory),
            'parent': source,
            'mnemonic': None,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)
        self.assertEqual(concept.mnemonic, '3')
        self.assertEqual(concept.external_id, '3')

        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory),
            'mnemonic': '1',
            'external_id': '1',
            'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)
        self.assertEqual(concept.mnemonic, '1')
        self.assertEqual(concept.external_id, '1')

        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory),
            'mnemonic': None,
            'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)
        self.assertEqual(concept.mnemonic, '4')
        self.assertEqual(concept.external_id, '4')

        source.autoid_concept_mnemonic_start_from = 100
        source.save()

        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory),
            'mnemonic': None,
            'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)
        self.assertEqual(concept.mnemonic, '100')
        self.assertEqual(concept.external_id, '5')

        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory),
            'mnemonic': None,
            'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)
        self.assertEqual(concept.mnemonic, '101')
        self.assertEqual(concept.external_id, '6')

    def test_persist_new_with_autoid_uuid(self):
        source = OrganizationSourceFactory(
            version=HEAD, autoid_concept_mnemonic='uuid', autoid_concept_external_id='uuid')
        concept1 = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'parent': source, 'mnemonic': None,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept1.errors, {})
        self.assertIsNotNone(concept1.id)
        self.assertTrue(len(concept1.mnemonic), 36)
        self.assertTrue(len(concept1.external_id), 36)

        concept2 = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'parent': source, 'mnemonic': None,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept2.errors, {})
        self.assertIsNotNone(concept2.id)
        self.assertTrue(len(concept2.mnemonic), 36)
        self.assertTrue(len(concept2.external_id), 36)
        self.assertIsNone(concept2.names.first().external_id)

        self.assertNotEqual(concept1.mnemonic, concept2.mnemonic)
        self.assertNotEqual(concept1.external_id, concept2.external_id)

    def test_persist_new_with_locale_autoid_uuid(self):
        source = OrganizationSourceFactory(
            version=HEAD, autoid_concept_mnemonic='uuid', autoid_concept_external_id='uuid',
            autoid_concept_name_external_id='uuid', autoid_concept_description_external_id='uuid'
        )
        concept1 = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'parent': source, 'mnemonic': None,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'descriptions': [ConceptDescriptionFactory.build(locale='en', name='English', locale_preferred=True)]
        })

        self.assertEqual(concept1.errors, {})
        self.assertIsNotNone(concept1.id)
        self.assertTrue(len(concept1.mnemonic), 36)
        self.assertTrue(len(concept1.external_id), 36)
        self.assertTrue(len(concept1.names.first().external_id), 36)
        self.assertTrue(len(concept1.descriptions.first().external_id), 36)

        concept2 = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'parent': source, 'mnemonic': None,
            'names': [
                ConceptNameFactory.build(locale='en', name='English', locale_preferred=True, external_id=None)
            ],
            'descriptions': [
                ConceptDescriptionFactory.build(locale='en', name='English', locale_preferred=True, external_id=None)
            ]
        })

        self.assertEqual(concept2.errors, {})
        self.assertIsNotNone(concept2.id)
        self.assertTrue(len(concept2.mnemonic), 36)
        self.assertTrue(len(concept2.external_id), 36)
        self.assertTrue(len(concept2.names.first().external_id), 36)
        self.assertTrue(len(concept2.descriptions.first().external_id), 36)

        self.assertNotEqual(concept1.mnemonic, concept2.mnemonic)
        self.assertNotEqual(concept1.external_id, concept2.external_id)
        self.assertNotEqual(concept1.names.first().external_id, concept2.names.first().external_id)
        self.assertNotEqual(concept1.descriptions.first().external_id, concept2.descriptions.first().external_id)

        concept3 = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'parent': source, 'mnemonic': None,
            'names': [
                ConceptNameFactory.build(
                    locale='en', name='English', locale_preferred=True, external_id='name-ext-id')
            ],
            'descriptions': [
                ConceptDescriptionFactory.build(
                    locale='en', name='English', locale_preferred=True, external_id='desc-ext-id')
            ]
        })

        self.assertEqual(concept3.errors, {})
        self.assertTrue(concept3.names.first().external_id, 'name-ext-id')
        self.assertTrue(concept3.descriptions.first().external_id, 'desc-ext-id')

    def test_hierarchy_one_parent_child(self):
        parent_concept = ConceptFactory(
            names=[ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)])
        source = parent_concept.parent
        child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'parent_concept_urls': [parent_concept.uri]
        })

        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertEqual(child_concept.errors, {})
        self.assertIsNotNone(child_concept.id)
        self.assertEqual(list(child_concept.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_concept.get_latest_version().parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_concept.child_concept_urls), [])
        self.assertEqual(list(parent_concept.child_concept_urls), [child_concept.uri])
        self.assertEqual(list(parent_concept_latest_version.child_concept_urls), [child_concept.uri])
        self.assertEqual(list(parent_concept_latest_version.prev_version.child_concept_urls), [])

        another_child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c2', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'parent_concept_urls': [parent_concept.uri]
        })

        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertEqual(another_child_concept.errors, {})
        self.assertIsNotNone(another_child_concept.id)
        self.assertEqual(list(child_concept.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_concept.get_latest_version().parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_concept.child_concept_urls), [])
        self.assertEqual(list(another_child_concept.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(another_child_concept.get_latest_version().parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(another_child_concept.child_concept_urls), [])
        self.assertEqual(
            sorted(list(parent_concept.child_concept_urls)),
            sorted([child_concept.uri, another_child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.child_concept_urls)),
            sorted([child_concept.uri, another_child_concept.uri])
        )
        self.assertEqual(list(parent_concept_latest_version.prev_version.child_concept_urls), [child_concept.uri])

    @staticmethod
    def _parent_with_name(source):
        return ConceptFactory(
            parent=source, names=[ConceptNameFactory.build(locale='en', name='parent', locale_preferred=True)])

    def _link_then_unlink_parent(self, user, parent, child_source):
        child = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'child', 'parent': child_source,
            'names': [ConceptNameFactory.build(locale='en', name='child', locale_preferred=True)],
            'parent_concept_urls': [parent.uri]
        }, user)
        self.assertEqual(child.errors, {})
        versions_before = parent.versions.count()
        errors = Concept.create_new_version_for(
            child.clone(),
            {'names': [{'locale': 'en', 'name': 'child2', 'locale_preferred': True}], 'parent_concept_urls': []},
            user
        )
        self.assertEqual(errors, {})
        return versions_before

    def test_removing_parent_does_not_version_parent_in_public_repo_user_cannot_edit(self):
        parent = self._parent_with_name(OrganizationSourceFactory(public_access=ACCESS_TYPE_VIEW))
        outsider = UserProfileFactory()

        versions_before = self._link_then_unlink_parent(outsider, parent, UserSourceFactory(user=outsider))

        self.assertEqual(parent.versions.count(), versions_before)

    def test_removing_parent_does_not_version_parent_in_private_repo_user_cannot_edit(self):
        private_source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        parent = self._parent_with_name(private_source)
        editor = UserProfileFactory()
        editor_source = UserSourceFactory(user=editor)
        # the editor already has the private parent linked, without access to its repo
        child = ConceptFactory(parent=editor_source, mnemonic='child', created_by=editor)
        child.get_latest_version().parent_concepts.add(parent)
        versions_before = parent.versions.count()

        errors = Concept.create_new_version_for(
            child.clone(),
            {'names': [{'locale': 'en', 'name': 'child2', 'locale_preferred': True}], 'parent_concept_urls': []},
            editor
        )

        self.assertEqual(errors, {})
        self.assertEqual(parent.versions.count(), versions_before)

    def test_removing_parent_versions_parent_when_user_can_edit_its_repo(self):
        org = OrganizationFactory()
        member = UserProfileFactory()
        org.members.add(member)
        source = OrganizationSourceFactory(organization=org)
        parent = self._parent_with_name(source)

        versions_before = self._link_then_unlink_parent(member, parent, source)

        self.assertEqual(parent.versions.count(), versions_before + 1)
        self.assertEqual(parent.get_latest_version().created_by, member)

    def test_hierarchy(self):  # pylint: disable=too-many-statements
        # Av1
        parent_concept = ConceptFactory(
            mnemonic='A', names=[ConceptNameFactory.build(locale='en', name='Av1', locale_preferred=True)])
        self.assertEqual(parent_concept.versions.count(), 1)
        source = parent_concept.parent

        # Av1 -> None and Av2 -> Bv1
        child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'B', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='Bv1', locale_preferred=True)],
            'parent_concept_urls': [parent_concept.uri]
        })

        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertEqual(child_concept.errors, {})
        self.assertIsNotNone(child_concept.id)
        self.assertEqual(parent_concept.versions.count(), 2)
        self.assertEqual(child_concept.versions.count(), 1)
        self.assertEqual(list(child_concept.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_concept.child_concept_urls), [])
        self.assertEqual(list(parent_concept.child_concept_urls), [child_concept.uri])
        self.assertEqual(list(parent_concept_latest_version.child_concept_urls), [child_concept.uri])
        self.assertEqual(list(parent_concept_latest_version.prev_version.child_concept_urls), [])

        # Av1 -> None and Av2 -> Bv1,Bv2 and Bv2 -> Cv1
        child_child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'C', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='Cv1', locale_preferred=True)],
            'parent_concept_urls': [child_concept.uri]
        })

        self.assertEqual(child_child_concept.errors, {})
        self.assertIsNotNone(child_child_concept.id)
        self.assertEqual(parent_concept.versions.count(), 2)
        self.assertEqual(child_concept.versions.count(), 2)
        self.assertEqual(child_child_concept.versions.count(), 1)
        self.assertEqual(list(child_child_concept.parent_concept_urls), [child_concept.uri])
        self.assertEqual(list(child_child_concept.get_latest_version().parent_concept_urls), [child_concept.uri])
        self.assertEqual(list(child_child_concept.child_concept_urls), [])
        self.assertEqual(list(child_concept.child_concept_urls), [child_child_concept.uri])
        self.assertEqual(list(child_concept.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_concept.get_latest_version().child_concept_urls), [child_child_concept.uri])
        self.assertEqual(list(child_concept.get_latest_version().parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(parent_concept.child_concept_urls), [child_concept.uri])
        # Av1 -> None and Av2 -> Bv1,Bv2 -> Cv1 and Av3 -> Bv3,Cv2
        Concept.create_new_version_for(
            instance=child_child_concept.clone(),
            data={
                'parent_concept_urls': [parent_concept.uri],
                'names': [{'locale': 'en', 'name': 'Cv2', 'locale_preferred': True}]
            },
            user=child_child_concept.created_by
        )

        self.assertEqual(parent_concept.versions.count(), 3)
        self.assertEqual(child_concept.versions.count(), 3)
        self.assertEqual(child_child_concept.versions.count(), 2)

        child_child_latest_version = child_child_concept.get_latest_version()
        self.assertEqual(list(child_child_concept.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_child_latest_version.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_child_latest_version.prev_version.parent_concept_urls), [child_concept.url])

        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertListEqual(
            sorted(list(parent_concept.child_concept_urls)),
            sorted([child_concept.uri, child_child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.child_concept_urls)),
            sorted([child_concept.uri, child_child_concept.uri])
        )
        self.assertEqual(list(parent_concept_latest_version.prev_version.child_concept_urls), [child_concept.url])

        child_latest_version = child_concept.get_latest_version()

        self.assertEqual(list(child_concept.child_concept_urls), [])
        self.assertEqual(list(child_latest_version.child_concept_urls), [])

        self.assertEqual(list(child_latest_version.prev_version.child_concept_urls), [child_child_concept.uri])

        # Av1 -> None and Av2 -> Bv1,Bv2 -> Cv1 and Av3 -> Bv3,Cv2 and Av4 -> Bv4 -> Cv3
        Concept.create_new_version_for(
            instance=child_child_concept.clone(),
            data={
                'parent_concept_urls': [child_concept.uri],
                'names': [{'locale': 'en', 'name': 'Cv3', 'locale_preferred': True}]
            },
            user=child_child_concept.created_by
        )

        self.assertEqual(parent_concept.versions.count(), 4)
        self.assertEqual(child_concept.versions.count(), 4)
        self.assertEqual(child_child_concept.versions.count(), 3)

        child_child_latest_version = child_child_concept.get_latest_version()
        self.assertEqual(
            list(child_child_concept.parent_concept_urls), [child_concept.uri])
        self.assertEqual(
            list(child_child_latest_version.parent_concept_urls), [child_concept.uri])
        self.assertEqual(
            list(child_child_latest_version.prev_version.parent_concept_urls), [parent_concept.url])
        self.assertEqual(
            list(child_child_latest_version.prev_version.prev_version.parent_concept_urls), [child_concept.url])

        child_latest_version = child_concept.get_latest_version()
        self.assertEqual(list(child_concept.child_concept_urls), [child_child_concept.uri])
        self.assertEqual(list(child_latest_version.child_concept_urls), [child_child_concept.uri])
        self.assertEqual(
            list(child_latest_version.prev_version.child_concept_urls), []
        )
        self.assertEqual(
            list(child_latest_version.prev_version.prev_version.child_concept_urls),
            [child_child_concept.uri]
        )
        self.assertEqual(
            list(child_latest_version.prev_version.prev_version.prev_version.child_concept_urls),
            []
        )

        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertListEqual(
            sorted(list(parent_concept.child_concept_urls)),
            sorted([child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.child_concept_urls)),
            sorted([child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.prev_version.child_concept_urls)),
            sorted([child_concept.uri, child_child_concept.uri])
        )
        self.assertEqual(
            list(parent_concept_latest_version.prev_version.prev_version.child_concept_urls),
            [child_concept.uri]
        )
        self.assertEqual(
            list(parent_concept_latest_version.prev_version.prev_version.prev_version.child_concept_urls),
            []
        )

        # Av1 -> None and Av2 -> Bv1,Bv2 -> Cv1 and Av3 -> Bv3,Cv2 and Av4 -> Bv4 -> Cv3 and Av4 -> Bv5 -> None and Cv4
        Concept.create_new_version_for(
            instance=child_child_concept.clone(),
            data={
                'parent_concept_urls': [],
                'names': [{'locale': 'en', 'name': 'Cv4', 'locale_preferred': True}]
            },
            user=child_child_concept.created_by
        )

        self.assertEqual(parent_concept.versions.count(), 4)
        self.assertEqual(child_concept.versions.count(), 5)
        self.assertEqual(child_child_concept.versions.count(), 4)

        child_child_latest_version = child_child_concept.get_latest_version()
        self.assertEqual(
            list(child_child_concept.parent_concept_urls), [])
        self.assertEqual(
            list(child_child_latest_version.parent_concept_urls), [])
        self.assertEqual(
            list(child_child_latest_version.prev_version.parent_concept_urls), [child_concept.uri])
        self.assertEqual(
            list(child_child_latest_version.prev_version.prev_version.parent_concept_urls), [parent_concept.url])
        self.assertEqual(
            list(child_child_latest_version.prev_version.prev_version.prev_version.parent_concept_urls),
            [child_concept.url]
        )

        child_latest_version = child_concept.get_latest_version()
        self.assertEqual(list(child_concept.child_concept_urls), [])
        self.assertEqual(list(child_latest_version.child_concept_urls), [])
        self.assertEqual(list(child_latest_version.prev_version.child_concept_urls), [child_child_concept.uri])
        self.assertEqual(
            list(child_latest_version.prev_version.prev_version.child_concept_urls), []
        )
        self.assertEqual(
            list(child_latest_version.prev_version.prev_version.prev_version.child_concept_urls),
            [child_child_concept.uri]
        )
        self.assertEqual(
            list(child_latest_version.prev_version.prev_version.prev_version.prev_version.child_concept_urls),
            []
        )

        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertListEqual(
            sorted(list(parent_concept.child_concept_urls)),
            sorted([child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.child_concept_urls)),
            sorted([child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.prev_version.child_concept_urls)),
            sorted([child_concept.uri, child_child_concept.uri])
        )
        self.assertEqual(
            list(parent_concept_latest_version.prev_version.prev_version.child_concept_urls),
            [child_concept.uri]
        )
        self.assertEqual(
            list(parent_concept_latest_version.prev_version.prev_version.prev_version.child_concept_urls),
            []
        )

    def test_hierarchy_without_multiple_parent_versions(self):  # pylint: disable=too-many-statements
        # Av1
        parent_concept = ConceptFactory(mnemonic='A',
            names=[ConceptNameFactory.build(locale='en', name='Av1', locale_preferred=True)])
        self.assertEqual(parent_concept.versions.count(), 1)
        self.assertEqual(list(parent_concept.get_latest_version().child_concept_urls), [])
        source = parent_concept.parent

        # Av1 to Av1 -> Bv1
        child_concept = Concept.persist_new(data={
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'B', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='Bv1', locale_preferred=True)],
            'parent_concept_urls': [parent_concept.uri]
        }, create_parent_version=False)

        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertEqual(child_concept.errors, {})
        self.assertIsNotNone(child_concept.id)
        self.assertEqual(parent_concept.versions.count(), 1)
        self.assertEqual(child_concept.versions.count(), 1)
        self.assertEqual(list(child_concept.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_concept.child_concept_urls), [])
        self.assertEqual(list(parent_concept.child_concept_urls), [child_concept.uri])
        self.assertEqual(list(parent_concept_latest_version.child_concept_urls), [child_concept.uri])

        # Av1 to Av1 -> Bv1 to Av1 -> Bv1 -> Cv1
        child_child_concept = Concept.persist_new(data={
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'C', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='Cv1', locale_preferred=True)],
            'parent_concept_urls': [child_concept.uri]
        }, create_parent_version=False)

        self.assertEqual(child_child_concept.errors, {})
        self.assertIsNotNone(child_child_concept.id)
        self.assertEqual(parent_concept.versions.count(), 1)
        self.assertEqual(child_concept.versions.count(), 1)
        self.assertEqual(child_child_concept.versions.count(), 1)
        self.assertEqual(list(child_child_concept.parent_concept_urls), [child_concept.uri])
        self.assertEqual(list(child_child_concept.get_latest_version().parent_concept_urls), [child_concept.uri])
        self.assertEqual(list(child_child_concept.child_concept_urls), [])
        self.assertEqual(list(child_concept.child_concept_urls), [child_child_concept.uri])
        self.assertEqual(list(child_concept.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_concept.get_latest_version().child_concept_urls), [child_child_concept.uri])
        self.assertEqual(list(child_concept.get_latest_version().parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(parent_concept.child_concept_urls), [child_concept.uri])

        # Av1 to Av1 -> Bv1 to Av1 -> Bv1 -> Cv1 to Av1 -> Bv2,Cv2 and Bv1 -> Cv1
        Concept.create_new_version_for(
            instance=child_child_concept.clone(),
            data={
                'parent_concept_urls': [parent_concept.uri],
                'names': [{'locale': 'en', 'name': 'Cv2', 'locale_preferred': True}]
            },
            user=child_child_concept.created_by,
            create_parent_version=False
        )

        self.assertEqual(parent_concept.versions.count(), 1)
        self.assertEqual(child_concept.versions.count(), 2)
        self.assertEqual(child_child_concept.versions.count(), 2)

        child_child_latest_version = child_child_concept.get_latest_version()
        self.assertEqual(list(child_child_concept.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_child_latest_version.parent_concept_urls), [parent_concept.uri])
        self.assertEqual(list(child_child_latest_version.prev_version.parent_concept_urls), [child_concept.url])

        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertListEqual(
            sorted(list(parent_concept.child_concept_urls)),
            sorted([child_concept.uri, child_child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.child_concept_urls)),
            sorted([child_concept.uri, child_child_concept.uri])
        )

        child_latest_version = child_concept.get_latest_version()
        self.assertEqual(list(child_concept.child_concept_urls), [])
        self.assertEqual(list(child_latest_version.child_concept_urls), [])
        self.assertEqual(list(child_latest_version.prev_version.child_concept_urls), [child_child_concept.uri])

        # Av1 -> Bv1 -> Cv1 to Av1 -> Bv2,Cv2 and Bv1 -> Cv1 to Av2 -> Bv2 -> Cv3 and Av1 -> Bv1, Cv2 and Bv1 -> Cv1
        Concept.create_new_version_for(
            instance=child_child_concept.clone(),
            data={
                'parent_concept_urls': [child_concept.uri],
                'names': [{'locale': 'en', 'name': 'Cv3', 'locale_preferred': True}]
            },
            user=child_child_concept.created_by,
            create_parent_version=False
        )

        self.assertEqual(parent_concept.versions.count(), 2)
        self.assertEqual(child_concept.versions.count(), 2)
        self.assertEqual(child_child_concept.versions.count(), 3)

        child_child_latest_version = child_child_concept.get_latest_version()
        self.assertEqual(
            list(child_child_concept.parent_concept_urls), [child_concept.uri])
        self.assertEqual(
            list(child_child_latest_version.parent_concept_urls), [child_concept.uri])
        self.assertEqual(
            list(child_child_latest_version.prev_version.parent_concept_urls), [parent_concept.url])
        self.assertEqual(
            list(child_child_latest_version.prev_version.prev_version.parent_concept_urls), [child_concept.url])

        child_latest_version = child_concept.get_latest_version()
        self.assertEqual(list(child_concept.child_concept_urls), [child_child_concept.uri])
        self.assertEqual(list(child_latest_version.child_concept_urls), [child_child_concept.uri])
        self.assertEqual(
            list(child_latest_version.prev_version.child_concept_urls), [child_child_concept.uri]
        )
        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertListEqual(
            sorted(list(parent_concept.child_concept_urls)),
            sorted([child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.child_concept_urls)),
            sorted([child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.prev_version.child_concept_urls)),
            sorted([child_concept.uri, child_child_concept.uri])
        )

        # Av1 -> Bv1 -> Cv1 to Av1 -> Bv2,Cv2 and Bv1 -> Cv1 to Av2 -> Bv2 -> Cv3 and Av1 -> Bv1, Cv2 and Bv1 -> Cv1 to
        # Av2 -> Bv3 and Bv2 -> Cv3 and Av1 -> Bv1, Cv2 and Bv1 -> Cv1 and Cv4
        Concept.create_new_version_for(
            instance=child_child_concept.clone(),
            data={
                'parent_concept_urls': [],
                'names': [{'locale': 'en', 'name': 'Cv4', 'locale_preferred': True}]
            },
            user=child_child_concept.created_by,
            create_parent_version=False
        )

        self.assertEqual(parent_concept.versions.count(), 2)
        self.assertEqual(child_concept.versions.count(), 3)
        self.assertEqual(child_child_concept.versions.count(), 4)

        child_child_latest_version = child_child_concept.get_latest_version()
        self.assertEqual(
            list(child_child_concept.parent_concept_urls), [])
        self.assertEqual(
            list(child_child_latest_version.parent_concept_urls), [])
        self.assertEqual(
            list(child_child_latest_version.prev_version.parent_concept_urls), [child_concept.uri])
        self.assertEqual(
            list(child_child_latest_version.prev_version.prev_version.parent_concept_urls), [parent_concept.url])
        self.assertEqual(
            list(child_child_latest_version.prev_version.prev_version.prev_version.parent_concept_urls),
            [child_concept.url]
        )

        child_latest_version = child_concept.get_latest_version()
        self.assertEqual(list(child_concept.child_concept_urls), [])
        self.assertEqual(list(child_latest_version.child_concept_urls), [])
        self.assertEqual(list(child_latest_version.prev_version.child_concept_urls), [child_child_concept.uri])
        self.assertEqual(
            list(child_latest_version.prev_version.prev_version.child_concept_urls), [child_child_concept.uri]
        )

        parent_concept_latest_version = parent_concept.get_latest_version()
        self.assertListEqual(
            sorted(list(parent_concept.child_concept_urls)),
            sorted([child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.child_concept_urls)),
            sorted([child_concept.uri])
        )
        self.assertEqual(
            sorted(list(parent_concept_latest_version.prev_version.child_concept_urls)),
            sorted([child_concept.uri, child_child_concept.uri])
        )

    def test_clone(self):
        en_locale = ConceptNameFactory.build(locale='en', name='English')
        es_locale_description = ConceptDescriptionFactory.build(locale='es', name='Not English')
        en_locale_description = ConceptDescriptionFactory.build(locale='en', name='English')

        concept = ConceptFactory(
            descriptions=(es_locale_description, en_locale_description), names=(en_locale,), released=True)
        cloned_concept = concept.clone()

        self.assertTrue(cloned_concept.version.startswith('--TEMP--'))
        self.assertEqual(cloned_concept.mnemonic, concept.mnemonic)
        self.assertEqual(cloned_concept.parent, concept.parent)
        self.assertEqual(len(cloned_concept.cloned_names), concept.names.count())
        self.assertEqual(len(cloned_concept.cloned_descriptions), concept.descriptions.count())
        self.assertTrue(cloned_concept.released)

    def test_version_for_concept(self):
        concept = ConceptFactory(released=True)
        source = OrganizationSourceFactory()

        concept_version = Concept.version_for_concept(concept, 'v1.0', source)

        self.assertEqual(concept_version.parent, source)
        self.assertEqual(concept_version.version, 'v1.0')
        self.assertEqual(concept_version.created_by_id, concept.created_by_id)
        self.assertEqual(concept_version.updated_by_id, concept.updated_by_id)
        self.assertEqual(concept_version.mnemonic, concept.mnemonic)
        self.assertFalse(concept_version.released)

    def test_save_as_new_version(self):
        es_description = ConceptDescriptionFactory.build(locale='es', name='Not English')
        en_description = ConceptDescriptionFactory.build(locale='en', name='English')
        en_name = ConceptNameFactory.build(locale='en', name='English')

        source_head = OrganizationSourceFactory(version=HEAD)
        source_version0 = OrganizationSourceFactory(
            version='v0', mnemonic=source_head.mnemonic, organization=source_head.organization
        )

        self.assertEqual(source_head.versions.count(), 2)

        concept = ConceptFactory(
            descriptions=(es_description, en_description),
            names=(en_name,),
            parent=source_head
        )
        source_version0.concepts.add(concept)
        cloned_concept = Concept.version_for_concept(concept, 'v1', source_head)
        cloned_concept.datatype = 'foobar'

        self.assertEqual(cloned_concept.save_as_new_version(concept.created_by), {})

        persisted_concept = Concept.objects.filter(
            mnemonic=cloned_concept.mnemonic, version=cloned_concept.version
        ).first()
        self.assertEqual(persisted_concept.names.count(), 1)
        self.assertEqual(persisted_concept.descriptions.count(), 2)
        self.assertEqual(persisted_concept.parent, source_head)
        self.assertEqual(persisted_concept.sources.count(), 1)
        self.assertEqual(
            persisted_concept.uri,
            f'/orgs/{source_head.organization.mnemonic}/sources/{source_head.mnemonic}/'
            f'concepts/{persisted_concept.mnemonic}/{persisted_concept.version}/'
        )
        self.assertEqual(
            persisted_concept.version_url, persisted_concept.uri
        )

    def test_retire(self):
        source = OrganizationSourceFactory(version=HEAD)
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })
        concept_v1 = concept.clone()
        concept_v1.datatype = 'foobar'
        concept_v1.save_as_new_version(concept.created_by)
        concept_v1 = Concept.objects.order_by('-created_at').first()
        concept.refresh_from_db()

        self.assertEqual(concept.versions.count(), 2)
        self.assertFalse(concept.retired)
        self.assertFalse(concept.is_latest_version)
        self.assertTrue(concept.is_versioned_object)
        self.assertTrue(concept_v1.is_latest_version)

        concept_v1.retire(concept_v1.created_by, None, 'Forceful retirement')  # concept will become old/prev version
        concept.refresh_from_db()
        concept_v1.refresh_from_db()

        self.assertFalse(concept_v1.is_latest_version)
        self.assertEqual(concept.versions.count(), 3)
        self.assertTrue(concept.retired)
        latest_version = concept.get_latest_version()
        self.assertTrue(latest_version.retired)
        self.assertEqual(latest_version.retire_reason, 'Forceful retirement')
        self.assertEqual(latest_version.comment, 'Concept was retired')

        self.assertEqual(
            concept.retire(concept.created_by),
            {'__all__': CONCEPT_IS_ALREADY_RETIRED}
        )

    def test_retire_without_retire_reason(self):
        source = OrganizationSourceFactory(version=HEAD)
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })
        concept_v1 = concept.clone()
        concept_v1.datatype = 'foobar'
        concept_v1.save_as_new_version(concept.created_by)
        concept_v1 = Concept.objects.order_by('-created_at').first()
        concept.refresh_from_db()

        self.assertEqual(concept.versions.count(), 2)
        self.assertFalse(concept.retired)
        self.assertFalse(concept.is_latest_version)
        self.assertTrue(concept.is_versioned_object)
        self.assertTrue(concept_v1.is_latest_version)

        concept_v1.retire(concept_v1.created_by, 'Forceful retirement')  # concept will become old/prev version
        concept.refresh_from_db()
        concept_v1.refresh_from_db()

        self.assertFalse(concept_v1.is_latest_version)
        self.assertEqual(concept.versions.count(), 3)
        self.assertTrue(concept.retired)
        latest_version = concept.get_latest_version()
        self.assertTrue(latest_version.retired)
        self.assertEqual(latest_version.retire_reason, None)
        self.assertEqual(latest_version.comment, 'Forceful retirement')

        self.assertEqual(
            concept.retire(concept.created_by),
            {'__all__': CONCEPT_IS_ALREADY_RETIRED}
        )

    def test_retire_with_default_comment(self):
        source = OrganizationSourceFactory(version=HEAD)
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })
        concept_v1 = concept.clone()
        concept_v1.datatype = 'foobar'
        concept_v1.save_as_new_version(concept.created_by)
        concept_v1 = Concept.objects.order_by('-created_at').first()
        concept.refresh_from_db()

        self.assertEqual(concept.versions.count(), 2)
        self.assertFalse(concept.retired)
        self.assertFalse(concept.is_latest_version)
        self.assertTrue(concept.is_versioned_object)
        self.assertTrue(concept_v1.is_latest_version)

        concept_v1.retire(concept_v1.created_by)  # concept will become old/prev version
        concept.refresh_from_db()
        concept_v1.refresh_from_db()

        self.assertFalse(concept_v1.is_latest_version)
        self.assertEqual(concept.versions.count(), 3)
        self.assertTrue(concept.retired)
        latest_version = concept.get_latest_version()
        self.assertTrue(latest_version.retired)
        self.assertEqual(latest_version.retire_reason, None)
        self.assertEqual(latest_version.comment, 'Concept was retired')

        self.assertEqual(
            concept.retire(concept.created_by),
            {'__all__': CONCEPT_IS_ALREADY_RETIRED}
        )

    def test_unretire(self):
        source = OrganizationSourceFactory(version=HEAD)
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'retire_reason': 'unwanted', 'retired': True
        })
        concept_v1 = concept.clone()
        concept_v1.datatype = 'foobar'
        concept_v1.save_as_new_version(concept.created_by)
        concept_v1 = Concept.objects.order_by('-created_at').first()
        concept.refresh_from_db()

        self.assertEqual(concept.versions.count(), 2)
        self.assertTrue(concept.retired)
        self.assertFalse(concept.is_latest_version)
        self.assertTrue(concept.is_versioned_object)
        self.assertTrue(concept_v1.is_latest_version)

        concept_v1.unretire(concept.created_by, 'World needs you!')  # concept will become old/prev version
        concept.refresh_from_db()
        concept_v1.refresh_from_db()

        self.assertFalse(concept_v1.is_latest_version)
        self.assertEqual(concept.versions.count(), 3)
        self.assertFalse(concept.retired)
        latest_version = concept.get_latest_version()
        self.assertFalse(latest_version.retired)
        self.assertEqual(latest_version.comment, 'World needs you!')
        self.assertEqual(latest_version.retire_reason, 'unwanted')

        self.assertEqual(
            concept.unretire(concept.created_by),
            {'__all__': CONCEPT_IS_ALREADY_NOT_RETIRED}
        )

    def _concept_with_two_latest_versions(self):
        """A concept whose last two versions are both flagged latest, as two concurrent writers used to leave it."""
        source = OrganizationSourceFactory(version=HEAD)
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })
        first_version = concept.get_latest_version()
        new_version = first_version.clone()
        new_version.datatype = 'foo'
        self.assertEqual(new_version.save_as_new_version(concept.created_by), {})
        Concept.objects.filter(id=first_version.id).update(is_latest_version=True)
        self.assertEqual(concept.versions.filter(is_latest_version=True).count(), 2)
        return concept, first_version, concept.versions.order_by('-id').first()

    def test_save_as_new_version_demotes_every_version_flagged_latest(self):
        concept, _, second_version = self._concept_with_two_latest_versions()

        new_version = second_version.clone()
        new_version.datatype = 'bar'
        self.assertEqual(new_version.save_as_new_version(concept.created_by), {})

        self.assertEqual(
            list(concept.versions.filter(is_latest_version=True).values_list('id', flat=True)), [new_version.id])

    def test_repair_duplicate_latest_versions_keeps_the_active_one(self):
        concept, first_version, second_version = self._concept_with_two_latest_versions()
        second_version.soft_delete()

        call_command('repair_duplicate_latest_versions', stdout=StringIO())

        self.assertEqual(concept.get_latest_version().id, first_version.id)
        second_version.refresh_from_db()
        self.assertFalse(second_version.is_latest_version)

    def test_repair_duplicate_latest_versions_keeps_the_newest(self):
        concept, first_version, second_version = self._concept_with_two_latest_versions()

        out = StringIO()
        call_command('repair_duplicate_latest_versions', '--dry-run', stdout=out)
        self.assertIn(
            f'would be repaired: {concept.uri} keeps {second_version.version}, demotes {first_version.version}',
            out.getvalue())
        self.assertEqual(concept.versions.filter(is_latest_version=True).count(), 2)

        out = StringIO()
        call_command('repair_duplicate_latest_versions', stdout=out)
        self.assertIn(f'repaired: {concept.uri} keeps {second_version.version}', out.getvalue())
        self.assertEqual(
            list(concept.versions.filter(is_latest_version=True).values_list('id', flat=True)), [second_version.id])
        first_version.refresh_from_db()
        self.assertFalse(first_version.sources.filter(id=concept.parent_id).exists())

        out = StringIO()
        call_command('repair_duplicate_latest_versions', stdout=out)
        self.assertIn('0 concept(s) repaired', out.getvalue())

    @patch.object(Concept, 'index', autospec=True)
    def test_edit_and_retire_index_versions_cloned_from_deferred_rows(  # pylint: disable=protected-access
            self, index_mock):
        source = OrganizationSourceFactory(version=HEAD)
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })
        rows = Concept.objects.filter(versioned_object_id=concept.id)

        for action in ('edit', 'retire', 'unretire'):
            rows.update(_index=False)  # as bulk imports leave them
            concept.refresh_from_db()
            prev_latest = concept.get_latest_version()
            index_mock.reset_mock()

            with self.captureOnCommitCallbacks(execute=True):
                if action == 'edit':
                    new_version = concept.clone()
                    new_version.datatype = 'foobar'
                    self.assertEqual(new_version.save_as_new_version(concept.created_by), {})
                else:
                    self.assertEqual(getattr(concept, action)(concept.created_by), {})

            prev_latest.refresh_from_db()
            latest = concept.get_latest_version()
            self.assertNotEqual(latest.id, prev_latest.id)
            self.assertTrue(latest._index)
            self.assertTrue(prev_latest._index)
            self.assertFalse(prev_latest.is_latest_version)
            self.assertEqual(
                {call.args[0].id for call in index_mock.call_args_list}, {latest.id, prev_latest.id, concept.id})

        self.assertFalse(concept.get_latest_version().retired)

    def test_concept_access_changes_with_source(self):
        source = OrganizationSourceFactory(version=HEAD, public_access=ACCESS_TYPE_NONE)
        concept = ConceptFactory(parent=source, public_access=ACCESS_TYPE_NONE)

        self.assertEqual(concept.public_access, ACCESS_TYPE_NONE)

        source.public_access = ACCESS_TYPE_VIEW
        source._should_update_public_access = True  # pylint: disable=protected-access
        source.save()
        concept.refresh_from_db()

        self.assertEqual(source.public_access, ACCESS_TYPE_VIEW)
        self.assertEqual(source.public_access, concept.public_access)

    def test_get_latest_versions_for_queryset(self):  # pylint: disable=too-many-locals
        self.assertEqual(Concept.get_latest_versions_for_queryset(Concept.objects.none()).count(), 0)

        source1 = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source1, mnemonic='common-name-1')
        concept1_latest = concept1.get_latest_version()
        ConceptFactory(version='v1', parent=source1, is_latest_version=False, mnemonic=concept1.mnemonic)

        concept2 = ConceptFactory(parent=source1)
        concept2_latest = concept2.get_latest_version()
        ConceptFactory(version='v1', parent=source1, is_latest_version=False, mnemonic=concept2.mnemonic)

        concept3 = ConceptFactory(parent=source1, mnemonic='common-name-2')
        concept3_latest = concept3.get_latest_version()
        ConceptFactory(version='v1', parent=source1, is_latest_version=False, mnemonic=concept3.mnemonic)

        source2 = OrganizationSourceFactory()

        concept4 = ConceptFactory(parent=source2, mnemonic='common-name-1')
        concept4_latest = concept4.get_latest_version()
        ConceptFactory(version='v1', parent=source2, is_latest_version=False, mnemonic=concept4.mnemonic)

        concept5 = ConceptFactory(parent=source2)
        concept5_latest = concept5.get_latest_version()
        ConceptFactory(version='v1', parent=source2, is_latest_version=False, mnemonic=concept5.mnemonic)

        concept6 = ConceptFactory(parent=source2, mnemonic='common-name-2')
        concept6_latest = concept6.get_latest_version()
        ConceptFactory(version='v1', parent=source2, is_latest_version=False, mnemonic=concept6.mnemonic)

        latest_versions = Concept.get_latest_versions_for_queryset(Concept.objects.filter(parent=source1))

        self.assertEqual(latest_versions.count(), 3)
        self.assertEqual(
            list(latest_versions.order_by('created_at')),
            [concept1_latest, concept2_latest, concept3_latest]
        )

        latest_versions = Concept.get_latest_versions_for_queryset(Concept.objects.filter(parent=source2))

        self.assertEqual(latest_versions.count(), 3)
        self.assertEqual(
            list(latest_versions.order_by('created_at')),
            [concept4_latest, concept5_latest, concept6_latest]
        )

        latest_versions = Concept.get_latest_versions_for_queryset(Concept.objects.filter(mnemonic='common-name-1'))

        self.assertEqual(latest_versions.count(), 2)
        self.assertEqual(
            list(latest_versions.order_by('created_at')),
            [concept1_latest, concept4_latest]
        )

        latest_versions = Concept.get_latest_versions_for_queryset(
            Concept.objects.filter(mnemonic='common-name-2', version='v1')
        )

        self.assertEqual(latest_versions.count(), 2)
        self.assertEqual(
            list(latest_versions.order_by('created_at')),
            [concept3_latest, concept6_latest]
        )

    def test_custom_validation_schema(self):
        self.assertEqual(
            Concept(parent=Source(custom_validation_schema='foobar')).custom_validation_schema,
            'foobar'
        )

    def test_get_mappings(self):   # pylint: disable=too-many-locals
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source1)
        concept2 = ConceptFactory(parent=source1)
        concept3 = ConceptFactory(parent=source2)
        concept4 = ConceptFactory(parent=source2)

        mapping1 = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source1)
        mapping2 = MappingFactory(from_concept=concept1, to_concept=concept3, parent=source1)
        mapping3 = MappingFactory(from_concept=concept1, to_concept=concept3, parent=source2)
        mapping4 = MappingFactory(from_concept=concept4, to_concept=concept1, parent=source1)
        mapping5 = MappingFactory(from_concept=concept4, to_concept=concept1, parent=source2)
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source2)

        mappings = concept1.get_unidirectional_mappings()
        self.assertCountEqual(list(mappings), [mapping2, mapping1])

        mappings = concept1.get_indirect_mappings()
        self.assertCountEqual(list(mappings), [mapping4])

        mappings = concept1.get_bidirectional_mappings()
        self.assertCountEqual(list(mappings), [mapping4, mapping2, mapping1])

        mappings = concept2.get_unidirectional_mappings()
        self.assertEqual(mappings.count(), 0)

        mappings = concept2.get_indirect_mappings()
        self.assertCountEqual(list(mappings), [mapping1])

        mappings = concept3.get_unidirectional_mappings()
        self.assertEqual(mappings.count(), 0)

        mappings = concept3.get_indirect_mappings()
        self.assertCountEqual(list(mappings), [mapping3])

        mappings = concept4.get_unidirectional_mappings()
        self.assertCountEqual(list(mappings), [mapping5])

        mappings = concept4.get_indirect_mappings()
        self.assertEqual(mappings.count(), 0)

    def test_get_parent_and_owner_filters_from_uri(self):
        self.assertEqual(Concept.get_parent_and_owner_filters_from_uri(None), {})
        self.assertEqual(Concept.get_parent_and_owner_filters_from_uri(''), {})
        self.assertEqual(Concept.get_parent_and_owner_filters_from_uri('/bar/'), {})
        self.assertEqual(Concept.get_parent_and_owner_filters_from_uri('/concepts/'), {})
        self.assertEqual(Concept.get_parent_and_owner_filters_from_uri('/concepts/concept1/'), {})

        self.assertEqual(
            Concept.get_parent_and_owner_filters_from_uri('/users/foo/sources/bar/concepts/'),
            {
                'parent__mnemonic': 'bar',
                'parent__user__username': 'foo'
            }
        )
        self.assertEqual(
            Concept.get_parent_and_owner_filters_from_uri('/users/foo/sources/bar/concepts/concept1/'),
            {
                'parent__mnemonic': 'bar',
                'parent__user__username': 'foo'
            }
        )
        self.assertEqual(
            Concept.get_parent_and_owner_filters_from_uri('/orgs/foo/sources/bar/concepts/concept1/'),
            {
                'parent__mnemonic': 'bar',
                'parent__organization__mnemonic': 'foo'
            }
        )

    def test_get_hierarchy_path(self):
        parent_concept = ConceptFactory()
        self.assertEqual(parent_concept.get_hierarchy_path(), [])

        child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': parent_concept.parent,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'parent_concept_urls': [parent_concept.uri]
        })

        self.assertEqual(parent_concept.get_hierarchy_path(), [])
        self.assertEqual(child_concept.get_hierarchy_path(), [parent_concept.uri])

        child_child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c2', 'parent': parent_concept.parent,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'parent_concept_urls': [child_concept.uri]
        })

        self.assertEqual(parent_concept.get_hierarchy_path(), [])
        self.assertEqual(child_concept.get_hierarchy_path(), [parent_concept.uri])
        self.assertEqual(child_child_concept.get_hierarchy_path(), [parent_concept.uri, child_concept.uri])

    def test_child_concept_queryset(self):
        parent_concept = ConceptFactory()
        self.assertEqual(parent_concept.child_concept_queryset().count(), 0)
        self.assertEqual(parent_concept.parent_concept_urls, [])

        child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': parent_concept.parent,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'parent_concept_urls': [parent_concept.uri]
        })
        self.assertEqual(
            list(parent_concept.child_concept_queryset().values_list('uri', flat=True)), [child_concept.uri])
        self.assertEqual(
            list(child_concept.child_concept_queryset().values_list('uri', flat=True)), [])
        self.assertEqual(child_concept.parent_concept_urls, [parent_concept.uri])

        child_child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c2', 'parent': parent_concept.parent,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'parent_concept_urls': [child_concept.uri]
        })
        self.assertEqual(
            list(parent_concept.child_concept_queryset().values_list('uri', flat=True)), [child_concept.uri])
        self.assertEqual(
            list(child_concept.child_concept_queryset().values_list('uri', flat=True)), [child_child_concept.uri])
        self.assertEqual(
            list(child_child_concept.child_concept_queryset().values_list('uri', flat=True)), [])
        self.assertEqual(child_child_concept.parent_concept_urls, [child_concept.uri])
        self.assertEqual(parent_concept.children_concepts_count, 1)

    def test_parent_concept_queryset(self):
        parent_concept = ConceptFactory()
        self.assertEqual(parent_concept.parent_concept_queryset().count(), 0)
        self.assertEqual(parent_concept.parent_concept_urls, [])

        child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': parent_concept.parent,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'parent_concept_urls': [parent_concept.uri]
        })
        self.assertEqual(
            list(parent_concept.parent_concept_queryset().values_list('uri', flat=True)), [])
        self.assertEqual(
            list(child_concept.parent_concept_queryset().values_list('uri', flat=True)), [parent_concept.uri])
        self.assertEqual(child_concept.parent_concept_urls, [parent_concept.uri])

        child_child_concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c2', 'parent': parent_concept.parent,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
            'parent_concept_urls': [child_concept.uri]
        })
        self.assertEqual(
            list(parent_concept.parent_concept_queryset().values_list('uri', flat=True)), [])
        self.assertEqual(
            list(child_concept.parent_concept_queryset().values_list('uri', flat=True)), [parent_concept.uri])
        self.assertEqual(
            list(child_child_concept.parent_concept_queryset().values_list('uri', flat=True)), [child_concept.uri])
        self.assertEqual(child_child_concept.parent_concept_urls, [child_concept.uri])
        self.assertEqual(child_child_concept.parent_concepts_count, 1)

    def test_has_children(self):
        concept = ConceptFactory()

        self.assertFalse(concept.has_children)

        concept2 = ConceptFactory()
        concept2.parent_concepts.add(concept)

        self.assertTrue(concept.has_children)
        self.assertFalse(concept2.has_children)

    def test_get_serializer_class(self):
        self.assertEqual(Concept.get_serializer_class(), ConceptListSerializer)
        self.assertEqual(Concept.get_serializer_class(version=True), ConceptVersionListSerializer)
        self.assertEqual(Concept.get_serializer_class(verbose=True), ConceptDetailSerializer)
        self.assertEqual(Concept.get_serializer_class(verbose=True, version=True), ConceptVersionDetailSerializer)
        self.assertEqual(Concept.get_serializer_class(brief=True), ConceptMinimalSerializer)

    def test_from_uri_queryset_for_source_and_source_version(self):
        source = OrganizationSourceFactory()
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
        })
        self.assertEqual(concept.versions.count(), 1)

        concepts = Concept.from_uri_queryset(source.uri + 'concepts/')
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept.get_latest_version().id)

        source_version1 = OrganizationSourceFactory(
            version='v1', mnemonic=source.mnemonic, organization=source.organization)
        source_version1.seed_concepts(index=False)
        self.assertEqual(source_version1.concepts.count(), 1)

        concepts = Concept.from_uri_queryset(source_version1.uri + 'concepts/')
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept.get_latest_version().id)

        source_version2 = OrganizationSourceFactory(
            version='v2', mnemonic=source.mnemonic, organization=source.organization)

        cloned_concept = Concept.version_for_concept(concept, 'v1', source)
        cloned_concept.datatype = 'foobar'
        cloned_concept.save_as_new_version(concept.created_by)

        self.assertEqual(concept.versions.count(), 2)

        concept_v1 = concept.get_latest_version()
        self.assertTrue(concept_v1.is_latest_version)
        concepts = Concept.from_uri_queryset(concept_v1.version_url)
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept_v1.id)

        concept_prev_version = concept_v1.prev_version
        self.assertFalse(concept_prev_version.is_latest_version)
        concepts = Concept.from_uri_queryset(concept_prev_version.version_url)
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept_prev_version.id)

        concepts = Concept.from_uri_queryset(source.uri + 'concepts/')
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept_v1.id)

        concepts = Concept.from_uri_queryset(source_version2.uri + 'concepts/')

        self.assertEqual(concepts.count(), 0)

        concepts = Concept.from_uri_queryset(source_version1.uri + 'concepts/')
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept_prev_version.id)

    def test_from_uri_queryset_for_collection_and_collection_version(self):
        source = OrganizationSourceFactory()
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
        })
        source_version1 = OrganizationSourceFactory(
            version='v1', mnemonic=source.mnemonic, organization=source.organization)
        source_version1.seed_concepts(index=False)
        OrganizationSourceFactory(
            version='v2', mnemonic=source.mnemonic, organization=source.organization)
        cloned_concept = Concept.version_for_concept(concept, 'v1', source)
        cloned_concept.datatype = 'foobar'
        cloned_concept.save_as_new_version(concept.created_by)
        self.assertEqual(concept.versions.count(), 2)

        concept_v1 = concept.get_latest_version()
        collection = OrganizationCollectionFactory()
        reference = CollectionReference(
            expression=concept_v1.version_url, collection=collection, system=concept_v1.parent.uri, version='HEAD',
            code=concept_v1.mnemonic, resource_version=concept_v1.version
        )
        reference.clean()
        reference.save()

        collection_version1 = OrganizationCollectionFactory(
            version='v1', mnemonic=collection.mnemonic, organization=collection.organization)
        collection_version1.seed_references()
        expansion = ExpansionFactory(collection_version=collection_version1)
        expansion.seed_children(index=False)

        self.assertEqual(expansion.concepts.count(), 1)

        concepts = Concept.from_uri_queryset(expansion.uri + 'concepts/')
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept_v1.id)

        concepts = Concept.from_uri_queryset(collection_version1.uri + 'concepts/')
        self.assertEqual(concepts.count(), 0)

        collection_version1.expansion_uri = expansion.uri
        collection_version1.save()

        concepts = Concept.from_uri_queryset(collection_version1.uri + 'concepts/')
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept_v1.id)

        concepts = Concept.from_uri_queryset(collection.uri + 'concepts/')
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept_v1.id)

    def test_cascade_strict_max_results_stops_inside_a_level(self):
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source)
        for _ in range(3):
            child = ConceptFactory(parent=source)
            MappingFactory(from_concept=root, to_concept=child, parent=source, map_type='Q-AND-A')
            for _ in range(3):
                MappingFactory(
                    from_concept=child, to_concept=ConceptFactory(parent=source), parent=source, map_type='Q-AND-A')

        result = root.cascade(repo_version=source, max_results=10)
        self.assertEqual(result['concepts'].count() + result['mappings'].count(), 25)  # checked only between levels

        result = root.cascade(repo_version=source, max_results=10, max_results_strict=True)
        self.assertEqual(result['concepts'].count() + result['mappings'].count(), 10)  # stops after the first child

    def test_cascade_strict_max_results_caps_wide_first_level(self):
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source)
        for _ in range(8):
            MappingFactory(
                from_concept=root, to_concept=ConceptFactory(parent=source), parent=source, map_type='Q-AND-A')

        result = root.cascade(repo_version=source, max_results=5, cascade_levels=1)
        self.assertEqual(result['concepts'].count(), 9)  # first level is never capped when not strict

        result = root.cascade(repo_version=source, max_results=5, cascade_levels=1, max_results_strict=True)
        self.assertEqual(result['concepts'].count() + result['mappings'].count(), 5)
        self.assertTrue(result['concepts'].filter(id=root.id).exists())
        self.assertTrue(result['truncated'])

    def test_cascade_strict_max_results_not_hit_returns_everything(self):
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source)
        for _ in range(2):
            MappingFactory(
                from_concept=root, to_concept=ConceptFactory(parent=source), parent=source, map_type='Q-AND-A')

        result = root.cascade(repo_version=source, max_results=50, max_results_strict=True)
        self.assertEqual(result['concepts'].count(), 3)
        self.assertEqual(result['mappings'].count(), 2)
        self.assertFalse(result['truncated'])

    def test_cascade_as_hierarchy_strict_max_results(self):
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source)
        for _ in range(3):
            child = ConceptFactory(parent=source)
            MappingFactory(from_concept=root, to_concept=child, parent=source, map_type='Q-AND-A')
            for _ in range(3):
                MappingFactory(
                    from_concept=child, to_concept=ConceptFactory(parent=source), parent=source, map_type='Q-AND-A')

        def total(concept):
            entries = concept.cascaded_entries
            if not entries:
                return 0
            children = list(entries['concepts'])
            return len(children) + entries['mappings'].count() + sum(total(child) for child in children)

        unbounded = root.cascade_as_hierarchy(repo_version=source)
        self.assertGreater(total(unbounded), 10)

        root = Concept.objects.get(id=root.id)
        capped = root.cascade_as_hierarchy(repo_version=source, max_results=10, max_results_strict=True)
        self.assertLessEqual(total(capped) + 1, 10)

        root = Concept.objects.get(id=root.id)
        wide = root.cascade_as_hierarchy(repo_version=source, max_results=2, cascade_levels=1, max_results_strict=True)
        self.assertLessEqual(total(wide) + 1, 2)
        self.assertTrue(wide.cascade_truncated)

        root = Concept.objects.get(id=root.id)
        self.assertFalse(root.cascade_as_hierarchy(
            repo_version=source, max_results=100, max_results_strict=True).cascade_truncated)

    def test_cascade_strict_max_results_keeps_mappings_over_concepts_reverse(self):
        source = OrganizationSourceFactory()
        answer = ConceptFactory(parent=source)
        for _ in range(30):
            MappingFactory(
                from_concept=ConceptFactory(parent=source), to_concept=answer, parent=source, map_type='Q-AND-A')

        result = answer.cascade(
            repo_version=source, reverse=True, cascade_levels=1, max_results=40, max_results_strict=True)
        self.assertEqual(result['mappings'].count(), 30)
        self.assertEqual(result['concepts'].count(), 10)  # the root and 9 referring concepts
        self.assertTrue(result['truncated'])

        answer = Concept.objects.get(id=answer.id)
        capped = answer.cascade_as_hierarchy(
            repo_version=source, reverse=True, cascade_levels=1, max_results=40, max_results_strict=True)
        self.assertEqual(capped.cascaded_entries['mappings'].count(), 30)
        self.assertEqual(len(capped.cascaded_entries['concepts']), 9)
        self.assertTrue(capped.cascade_truncated)

    def test_cascade_as_hierarchy_trimmed_concept_is_not_terminal(self):
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source)
        child = ConceptFactory(parent=source)
        MappingFactory(from_concept=root, to_concept=child, parent=source, map_type='Q-AND-A')
        MappingFactory(
            from_concept=child, to_concept=ConceptFactory(parent=source), parent=source, map_type='Q-AND-A')

        capped = root.cascade_as_hierarchy(repo_version=source, max_results=3, max_results_strict=True)  # exact fit
        trimmed = list(capped.cascaded_entries['concepts'])[0]
        self.assertTrue(capped.cascade_truncated)
        self.assertFalse(trimmed.terminal)  # it has descendants that were cut, so not a leaf

    def test_cascade_as_hierarchy(self):
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source, mnemonic='root')
        root_child = ConceptFactory(parent=source, mnemonic='root-child')
        root_child.parent_concepts.add(root)
        root_child_child1 = ConceptFactory(parent=source, mnemonic='root-child-child1')
        root_child_child1.parent_concepts.add(root_child)
        root_child_child2 = ConceptFactory(parent=source, mnemonic='root-child-child2')
        root_child_child2.parent_concepts.add(root_child)
        root_child_child2_child = ConceptFactory(parent=source, mnemonic='root-child-child2-child')
        root_child_child2_child.parent_concepts.add(root_child_child2)

        root_cascaded = root.cascade_as_hierarchy(root.sources.filter(version='HEAD').first())

        self.assertTrue(isinstance(root_cascaded, Concept))
        self.assertEqual(root_cascaded.uri, root.uri)

        root_cascaded_children = root_cascaded.cascaded_entries
        self.assertEqual(len(root_cascaded_children['concepts']), 1)
        self.assertEqual(root_cascaded_children['mappings'].count(), 0)

        root_child_cascaded = root_cascaded_children['concepts'][0]
        root_child_cascaded_children = root_child_cascaded.cascaded_entries
        self.assertEqual(len(root_child_cascaded_children['concepts']), 2)
        self.assertEqual(root_child_cascaded_children['mappings'].count(), 0)

        root_child_child1_cascaded_children = [
            child for child in root_child_cascaded_children['concepts'] if child.mnemonic == 'root-child-child1'
        ][0].cascaded_entries
        root_child_child2_cascaded_children = [
            child for child in root_child_cascaded_children['concepts'] if child.mnemonic == 'root-child-child2'
        ][0].cascaded_entries

        self.assertEqual(len(root_child_child1_cascaded_children['concepts']), 0)
        self.assertEqual(len(root_child_child1_cascaded_children['mappings']), 0)

        self.assertEqual(len(root_child_child2_cascaded_children['concepts']), 1)
        self.assertEqual(len(root_child_child2_cascaded_children['mappings']), 0)

    def test_cascade_as_hierarchy_reverse(self):
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source, mnemonic='root')
        root_child = ConceptFactory(parent=source, mnemonic='root-child')
        root_child.parent_concepts.add(root)
        root_child_child1 = ConceptFactory(parent=source, mnemonic='root-child-child1')
        root_child_child1.parent_concepts.add(root_child)
        root_child_child2 = ConceptFactory(parent=source, mnemonic='root-child-child2')
        root_child_child2.parent_concepts.add(root_child)
        root_child_child2_child = ConceptFactory(parent=source, mnemonic='root-child-child2-child')
        root_child_child2_child.parent_concepts.add(root_child_child2)

        root_child_child2_child_cascaded = root_child_child2_child.cascade_as_hierarchy(
            root_child_child2_child.sources.filter(version='HEAD').first(), reverse=True)

        self.assertEqual(root_child_child2_child_cascaded.uri, root_child_child2_child.uri)
        root_child_child2_child_cascaded_entries = root_child_child2_child_cascaded.cascaded_entries
        self.assertEqual(len(root_child_child2_child_cascaded_entries['concepts']), 1)
        self.assertEqual(len(root_child_child2_child_cascaded_entries['mappings']), 0)
        self.assertEqual(root_child_child2_child_cascaded_entries['concepts'][0].url, root_child_child2.url)
        self.assertEqual(
            root_child_child2_child_cascaded_entries['concepts'][0].cascaded_entries['concepts'][0].url,
            root_child.url
        )
        self.assertEqual(
            root_child_child2_child_cascaded_entries['concepts'][0].cascaded_entries['concepts'][
                0].cascaded_entries['concepts'][0].url,
            root.url
        )

    @patch('core.common.checksums.ChecksumBase.generate')
    def test_checksum(self, checksum_generate_mock):
        checksum_generate_mock.side_effect = [
            'standard-checksum', 'smart-checksum'
        ]
        concept = ConceptFactory()

        self.assertEqual(concept.checksums, {})
        self.assertEqual(concept.checksum, 'standard-checksum')
        self.assertEqual(
            concept.checksums,
            {
                'standard': 'standard-checksum',
                'smart': 'smart-checksum',
            }
        )
        checksum_generate_mock.assert_called()

    def test_get_checksums(self):
        parent = OrganizationSourceFactory()
        concept = ConceptFactory(parent=parent)
        ConceptDescriptionFactory(concept=concept)
        ConceptNameFactory(concept=concept)
        MappingFactory(from_concept=concept, parent=parent)

        checksums = concept.get_checksums()
        concept.refresh_from_db()

        self.assertEqual(
            checksums,
            {'standard': ANY, 'smart': ANY}
        )
        self.assertTrue(checksums['standard'] == concept.checksums['standard'] == concept.checksum)
        self.assertTrue(checksums['smart'] == concept.checksums['smart'])

    def test_properties_and_filters(self):  # pylint: disable=too-many-statements
        source = OrganizationSourceFactory(properties=[], filters=[])
        concept1 = ConceptFactory(parent=source, concept_class='Diagnosis', datatype='N/A')

        concept1.refresh_from_db()

        for concept in [concept1, concept1.get_latest_version()]:
            self.assertEqual(concept.extras, {})
            self.assertEqual(concept.properties, [])
            self.assertEqual(concept.datatype, 'N/A')
            self.assertEqual(concept.concept_class, 'Diagnosis')

        source.properties = [
            {
                "code": "concept_class",
                "description": "Type of concept",
                "type": "code",   # e.g. from /orgs/OCL/collections/Classes/
            },
            {
                "code": "datatype",
                "description": "Type of data captured for this concept",
                "type": "code",   # e.g. from /orgs/OCL/collections/Datatypes/
            },
            {
                "code": "units",
                "description": "Units of measurement",
                "type": "string"
            }
        ]
        source.filters = [
            {'code': 'concept_class', 'operator': ['='], 'value': 'blah'},
            {'code': 'datatype', 'operator': ['='], 'value': 'blah'},
        ]

        source.meta = {
            'display': {
                'concept_summary_properties': ['datatype', 'concept_class'],
                'concept_filter_order': ['concept_class', 'datatype'],
            }
        }
        source.save()

        self.assertEqual(
            source.filters_ordered,
            [
                {'code': 'concept_class', 'operator': ['='], 'value': 'blah'},
                {'code': 'datatype', 'operator': ['='], 'value': 'blah'},
            ]
        )

        concept2 = ConceptFactory(parent=source, concept_class='Diagnosis', datatype='N/A')
        concept3 = ConceptFactory(
            parent=source, concept_class='Diagnosis', datatype='N/A', extras={'foo': 'bar', 'units': 'parts/microliter'}
        )

        concept2_latest_version = concept2.get_latest_version()
        concept3_latest_version = concept3.get_latest_version()

        concept2s = [concept2, concept2_latest_version]
        concept3s = [concept3, concept3_latest_version]

        for concept in concept2s:
            concept.refresh_from_db()
            self.assertEqual(concept.extras, {})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                [
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                ]
            )
            self.assertEqual(
                concept.filters_ordered,
                [
                    {'code': 'concept_class', 'operator': ['='], 'value': 'blah'},
                    {'code': 'datatype', 'operator': ['='], 'value': 'blah'},
                ]
            )
        for concept in concept3s:
            concept.refresh_from_db()
            self.assertEqual(
                concept.extras,
                {'foo': 'bar', 'units': 'parts/microliter'})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'units', 'valueString': 'parts/microliter', 'display': 'units'}
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                [
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                ]
            )
            self.assertEqual(
                concept.filters_ordered,
                [
                    {'code': 'concept_class', 'operator': ['='], 'value': 'blah'},
                    {'code': 'datatype', 'operator': ['='], 'value': 'blah'},
                ]
            )

        source.meta = {
            'display': {
                'concept_summary_properties': ['concept_class', 'datatype'],
                'concept_filter_order': ['datatype', 'concept_class'],
            }
        }
        source.save()

        self.assertEqual(
            source.filters_ordered,
            [
                {'code': 'datatype', 'operator': ['='], 'value': 'blah'},
                {'code': 'concept_class', 'operator': ['='], 'value': 'blah'},
            ]
        )

        for concept in concept2s:
            concept.refresh_from_db()
            self.assertEqual(concept.extras, {})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                ]
            )
        self.assertEqual(
            concept.filters_ordered,
            [
                {'code': 'datatype', 'operator': ['='], 'value': 'blah'},
                {'code': 'concept_class', 'operator': ['='], 'value': 'blah'},
            ]
        )
        for concept in concept3s:
            concept.refresh_from_db()
            self.assertEqual(
                concept.extras,
                {'foo': 'bar', 'units': 'parts/microliter'})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'units', 'valueString': 'parts/microliter', 'display': 'units'}
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                ]
            )
            self.assertEqual(
                concept.filters_ordered,
                [
                    {'code': 'datatype', 'operator': ['='], 'value': 'blah'},
                    {'code': 'concept_class', 'operator': ['='], 'value': 'blah'},
                ]
            )

        source.meta = {
            'display': {
                'concept_summary_properties': ['concept_class', 'datatype', 'foobar'],
                'concept_filter_order': ['datatype', 'concept_class', 'foobar', 'barbar', 'bar1'],
            },
        }
        source.filters = [
            {'code': 'concept_class', 'operator': ['='], 'value': 'blah'},
            {'code': 'datatype', 'operator': ['='], 'value': 'blah'},
            {'code': 'bar2', 'operator': ['='], 'value': 'blah'},
            {'code': 'bar0', 'operator': ['='], 'value': 'blah'},
            {'code': 'bar1', 'operator': ['='], 'value': 'blah'},
            {'code': 'barbar', 'operator': ['='], 'value': 'blah'},
        ]
        source.save()
        self.assertEqual(
            source.filters_ordered,
            [
                {'code': 'datatype', 'operator': ['='], 'value': 'blah'},
                {'code': 'concept_class', 'operator': ['='], 'value': 'blah'},
                {'code': 'barbar', 'operator': ['='], 'value': 'blah'},
                {'code': 'bar1', 'operator': ['='], 'value': 'blah'},
                {'code': 'bar0', 'operator': ['='], 'value': 'blah'},
                {'code': 'bar2', 'operator': ['='], 'value': 'blah'},
            ]
        )

        for concept in concept2s:
            concept.refresh_from_db()
            self.assertEqual(concept.extras, {})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'}
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                ]
            )
        for concept in concept3s:
            concept.refresh_from_db()
            self.assertEqual(
                concept.extras,
                {'foo': 'bar', 'units': 'parts/microliter'})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'units', 'valueString': 'parts/microliter', 'display': 'units'}
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                ]
            )

        source.meta = {'display': {'concept_summary_properties': []}}
        source.save()

        for concept in concept2s:
            concept.refresh_from_db()
            self.assertEqual(concept.extras, {})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'}
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                []
            )
        for concept in concept3s:
            concept.refresh_from_db()
            self.assertEqual(
                concept.extras,
                {'foo': 'bar', 'units': 'parts/microliter'})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'units', 'valueString': 'parts/microliter', 'display': 'units'}
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                []
            )

    def test_properties_with_display(self):  # pylint: disable=too-many-statements
        source = OrganizationSourceFactory(properties=[], filters=[])
        concept1 = ConceptFactory(parent=source, concept_class='Diagnosis', datatype='N/A')

        concept1.refresh_from_db()

        source.properties = [
            {
                "code": "concept_class",
                "description": "Type of concept",
                "type": "code",   # e.g. from /orgs/OCL/collections/Classes/
            },
            {
                "code": "datatype",
                "description": "Type of data captured for this concept",
                "type": "code",   # e.g. from /orgs/OCL/collections/Datatypes/
            },
            {
                "code": "units",
                "description": "Units of measurement",
                "type": "string",
                "display": "UoM"
            }
        ]

        source.meta = {
            'display': {
                'concept_summary_properties': ['datatype', 'concept_class', 'units'],
            }
        }
        source.save()

        concept2 = ConceptFactory(parent=source, concept_class='Diagnosis', datatype='N/A')
        concept3 = ConceptFactory(
            parent=source, concept_class='Diagnosis', datatype='N/A', extras={'foo': 'bar', 'units': 'parts/microliter'}
        )

        concept2_latest_version = concept2.get_latest_version()
        concept3_latest_version = concept3.get_latest_version()

        concept2s = [concept2, concept2_latest_version]
        concept3s = [concept3, concept3_latest_version]

        for concept in concept2s:
            concept.refresh_from_db()
            self.assertEqual(concept.extras, {})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'}
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                [
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                ]
            )
        for concept in concept3s:
            concept.refresh_from_db()
            self.assertEqual(
                concept.extras,
                {'foo': 'bar', 'units': 'parts/microliter'})
            self.assertEqual(
                concept.properties,
                [
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'units', 'valueString': 'parts/microliter', 'display': 'UoM'}
                ]
            )
            self.assertEqual(
                concept.summary_properties,
                [
                    {'code': 'datatype', 'valueCode': 'N/A', 'display': 'datatype'},
                    {'code': 'concept_class', 'valueCode': 'Diagnosis', 'display': 'concept_class'},
                    {'code': 'units', 'valueString': 'parts/microliter', 'display': 'UoM'},
                ]
            )

    def test_properties_with_extras_reference_value(self):
        source = OrganizationSourceFactory(
            properties=[
                {
                    "code": "reference",
                    "description": "A reference to something",
                    "type": "string",
                    "display": "Reference"
                }
            ],
            filters=[]
        )

        concept_without_extra = ConceptFactory(parent=source)
        concept_with_plain_extra = ConceptFactory(parent=source, extras={'reference': 'plain-value'})
        concept_with_reference_extra = ConceptFactory(
            parent=source,
            extras={
                'reference': {
                    'display': 'Concept Reference Display',
                    'type': 'Default value type, can be replaced by property type in the definition',
                    'value': 'the-actual-value',
                    'anything_else': 'my-precious-description-uuid'
                }
            }
        )

        self.assertEqual(concept_without_extra.properties, [])
        self.assertEqual(
            concept_with_plain_extra.properties,
            [{'code': 'reference', 'valueString': 'plain-value', 'display': 'Reference'}]
        )
        self.assertEqual(
            concept_with_reference_extra.properties,
            [{'code': 'reference', 'valueString': 'the-actual-value', 'display': 'Reference'}]
        )

    def test_prepare_properties_indexes_value_not_display(self):
        source = OrganizationSourceFactory(
            properties=[
                {'code': 'is_set', 'type': 'boolean', 'display': 'Is set'},
                {'code': 'units', 'type': 'string', 'display': 'UoM'},
            ],
            filters=[{'code': 'is_set'}, {'code': 'units'}]
        )
        concept = ConceptFactory(parent=source, extras={'is_set': 1, 'units': 'parts/microliter'})

        self.assertEqual(
            ConceptDocument.prepare_properties(concept),
            {'is_set': 1, 'units': 'parts/microliter'}
        )

    def test_get_resource_url_kwarg(self):
        self.assertEqual(Concept.get_resource_url_kwarg(), 'concept')

    def test_get_version_url_kwarg(self):
        self.assertEqual(Concept.get_version_url_kwarg(), 'concept_version')

    def test_get_brief_serializer(self):
        self.assertEqual(Concept.get_brief_serializer(), ConceptMinimalSerializer)

    def test_get_serializer_class_brief_cascade(self):
        self.assertEqual(Concept.get_serializer_class(brief=True, cascade=True), ConceptCascadeMinimalSerializer)

    def test_preferred_locale_returns_none_on_exception(self):
        concept = ConceptFactory()
        with patch.object(
                Concept, '_Concept__get_parent_default_locale_name', side_effect=Exception('boom')):
            self.assertIsNone(concept.preferred_locale)

    def test_retired_descriptions(self):
        concept = ConceptFactory(descriptions=[ConceptDescriptionFactory.build(retired=True)])
        self.assertEqual(concept.retired_descriptions.count(), 1)

    def test_saved_unsaved_descriptions_without_id(self):
        concept = Concept()
        concept.cloned_descriptions = [ConceptDescriptionFactory.build()]
        self.assertEqual(len(concept.saved_unsaved_descriptions), 1)

    def test_saved_unsaved_names_without_id(self):
        concept = Concept()
        concept.cloned_names = [ConceptNameFactory.build()]
        self.assertEqual(len(concept.saved_unsaved_names), 1)

    def test_get_base_queryset_latest_released_source(self):
        source = OrganizationSourceFactory()
        source_v1 = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v1', released=True)
        concept = ConceptFactory(parent=source)
        latest_concept_version = concept.get_latest_version()
        latest_concept_version.sources.add(source_v1)

        queryset = Concept.get_base_queryset({
            'org': source.organization.mnemonic, 'source': source.mnemonic, 'version': LATEST
        })

        self.assertIn(latest_concept_version.id, queryset.values_list('id', flat=True))

    def test_get_base_queryset_latest_released_not_found_returns_none(self):
        queryset = Concept.get_base_queryset({
            'org': 'NoSuchOrg', 'source': 'NoSuchSource', 'version': LATEST
        })
        self.assertEqual(queryset.count(), 0)

    def test_get_base_queryset_latest_released_collection(self):
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1', released=True)
        expansion = ExpansionFactory(collection_version=collection_v1)
        concept = ConceptFactory()
        expansion.concepts.add(concept)

        queryset = Concept.get_base_queryset({
            'org': collection.organization.mnemonic, 'collection': collection.mnemonic, 'version': LATEST
        })

        self.assertIn(concept.id, queryset.values_list('id', flat=True))

    def test_create_mappings_handles_unexpected_exception(self):
        concept = ConceptFactory()

        results, any_with_errors = concept.create_mappings(['not-a-dict'])

        self.assertTrue(any_with_errors)
        self.assertIn('__all__', results[0]['errors'])

    def test_create_mappings_appends_generic_error_when_creation_silently_fails(self):
        concept = ConceptFactory()
        fake_mapping = Mock(errors={}, id=None)
        with patch.object(Concept, '_create_mapping_from_self', return_value=fake_mapping):
            results, any_with_errors = concept.create_mappings([{'map_type': 'Same As'}])

        self.assertTrue(any_with_errors)
        self.assertEqual(results[0]['errors'], {'__all__': ['Something bad happened while creating the mapping.']})

    def test_persist_new_never_takes_the_id_of_a_row(self):
        other = ConceptFactory(names=[ConceptNameFactory.build()])
        source = OrganizationSourceFactory()
        rows = Concept.objects.filter(versioned_object_id=other.id).order_by('id')
        other_rows = list(rows.values())
        self.assertEqual(len(other_rows), 2)
        name = {'name': 'Any', 'locale': 'en', 'name_type': 'Fully Specified', 'locale_preferred': True}

        for key in ('id', 'pk'):
            for names, is_valid in (([], False), ([name], True)):
                with self.subTest(key=key, is_valid=is_valid):
                    concept = Concept.persist_new({
                        key: other.id, 'mnemonic': f'new-{key}', 'parent': source, 'concept_class': 'Diagnosis',
                        'datatype': 'None', 'names': names
                    }, source.created_by)

                    self.assertEqual(bool(concept.errors), not is_valid)
                    self.assertNotEqual(concept.id, other.id)
                    self.assertEqual(list(rows.values()), other_rows)
                    self.assertEqual(other.names.count(), 1)

    def test_validate_mapping_create_from_self(self):
        # _validate_mapping_create_from_self never sets `version` on the candidate Mapping,
        # so full_clean() always raises -- there are no callers of this method anywhere.
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)

        with self.assertRaises(ValidationError) as context:
            concept1._validate_mapping_create_from_self(  # pylint: disable=protected-access
                {'map_type': 'Same As', 'to_concept_url': concept2.uri}, concept1.created_by
            )
        self.assertIn('version', context.exception.message_dict)

    def test_validate_mapping_create_from_self_with_parent_concept_sentinel(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)

        with self.assertRaises(ValidationError) as context:
            concept._validate_mapping_create_from_self(  # pylint: disable=protected-access
                {'map_type': 'Same As', 'to_concept': '__parent_concept'}, concept.created_by
            )
        self.assertIn('version', context.exception.message_dict)

    def test_rollback_mapping_operations(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)

        Concept._rollback_mapping_operations([mapping.versioned_object])  # pylint: disable=protected-access

        self.assertFalse(Mapping.objects.filter(versioned_object_id=mapping.versioned_object_id).exists())

    @staticmethod
    def _update(concept, mappings=None, **data):
        """What one request does: `concept` as it's now, with `data` changed."""
        return Concept.create_new_version_for(
            Concept.objects.get(id=concept.id).clone(), {**data, 'mappings_payload': mappings}, concept.created_by,
            is_patch=True)

    def assert_versions(self, resource, field, *values):
        """The values of `field` in its versions, oldest first. The last one is the latest, and HEAD is as it is."""
        versions = list(resource.versions.order_by('id').values_list(field, 'is_latest_version'))
        self.assertEqual(versions, [(value, value == values[-1]) for value in values])
        resource.refresh_from_db()
        self.assertEqual(getattr(resource, field), values[-1])

    def test_a_failed_update_leaves_another_updates_version(self):
        for method in ('save_as_new_version', 'upsert_or_delete_mappings'):  # theirs comes before mine, or after it
            concept = ConceptFactory(datatype='first', names=[ConceptNameFactory.build()])
            others = iter([{'datatype': 'theirs'}])

            def run_after_another_update(
                    *args, concept=concept, others=others, original=getattr(Concept, method), **kwargs):
                for other in others:
                    self.assertEqual(self._update(concept, **other), {})
                return original(*args, **kwargs)

            with self.subTest(method), patch.object(Concept, method, run_after_another_update):
                errors = self._update(concept, datatype='mine', mappings=[{'action': '__delete'}])
                self.assertIn('mappings', errors)
                self.assert_versions(concept, 'datatype', 'first', 'theirs')

    def test_a_failed_update_leaves_a_newer_version_of_a_mapping(self):
        find = Concept.find_direct_mapping

        for mine in ({'map_type': 'mine'}, {'action': '__delete'}):
            concept = ConceptFactory(names=[ConceptNameFactory.build()])
            mapping = MappingFactory(
                from_concept=concept, to_concept=ConceptFactory(), parent=concept.parent, map_type='first'
            ).versioned_object

            def find_after_another_update(instance, mapping_id, mapping=mapping, user=concept.created_by):
                if mapping_id == 'unknown':
                    theirs = mapping.get_latest_version().clone()
                    self.assertEqual(Mapping.create_new_version_for(theirs, {'map_type': 'theirs'}, user), {})
                return find(instance, mapping_id)

            with self.subTest(mine=mine), patch.object(Concept, 'find_direct_mapping', find_after_another_update):
                errors = self._update(concept, mappings=[{'id': mapping.mnemonic, **mine}, {'id': 'unknown'}])
                self.assertIn("Mapping 'unknown' not found", str(errors['mappings']))
                self.assert_versions(mapping, 'map_type', 'first', 'theirs')

    def test_a_failed_update_leaves_heads_external_id(self):
        for head_id, version_id in ((None, None), ('', ''), ('A', ''), ('A', 'A')):
            with self.subTest(head=head_id, version=version_id):
                concept = ConceptFactory(names=[ConceptNameFactory.build()])
                mapping = MappingFactory(from_concept=concept, to_concept=ConceptFactory(), parent=concept.parent)
                for resource in (concept, mapping.versioned_object):
                    resource.versions.update(external_id=version_id)
                    resource.__class__.objects.filter(id=resource.id).update(external_id=head_id)

                errors = self._update(concept, external_id='B', mappings=[
                    {'id': mapping.mnemonic, 'external_id': 'B'}, {'action': '__delete'}])

                self.assertIn('mappings', errors)
                for resource in (concept, mapping.versioned_object):
                    resource.refresh_from_db()
                    self.assertEqual(
                        (resource.external_id, resource.get_latest_version().external_id), (head_id, version_id))

    def test_two_failed_updates_go_back_to_the_version_before_both(self):
        for is_active in (True, False):
            with self.subTest(is_active=is_active):
                concept = ConceptFactory(datatype='first', names=[ConceptNameFactory.build()])
                concept.versions.update(is_active=is_active)
                saved = []
                for datatype in ('mine', 'theirs'):
                    version = concept.versions.get(is_latest_version=True).clone()
                    version.datatype = datatype
                    self.assertEqual(version.save_as_new_version(concept.created_by), {})
                    saved.append(version)

                saved[0].take_back()
                self.assert_versions(concept, 'datatype', 'first', 'theirs')

                saved[1].take_back()
                self.assert_versions(concept, 'datatype', 'first')

    def test_a_failed_update_indexes_the_concepts_as_they_were(self):
        concept = ConceptFactory(names=[ConceptNameFactory.build()])
        other = ConceptFactory(parent=concept.parent)
        mapping = MappingFactory(from_concept=concept, to_concept=ConceptFactory(), parent=concept.parent)

        def state():
            return (
                list(concept.parent.mappings_set.order_by('id').values_list(
                    'id', 'map_type', 'retired', 'from_concept__versioned_object_id')),
                concept.versions.get(is_latest_version=True).id)
        before = state()

        for saved, concepts in (
                ({'map_type': 'mine', 'to_concept_url': '/orgs/a/sources/b/concepts/new/'}, {concept.id}),
                ({'id': mapping.mnemonic, 'map_type': 'mine'}, {concept.id}),
                ({'id': mapping.mnemonic, 'from_concept_url': other.uri}, {concept.id, other.id}),
                ({'id': mapping.mnemonic, 'action': '__delete'}, {concept.id}),
        ):
            indexed = {}  # the last state each concept was indexed in
            with self.subTest(saved=saved), self.captureOnCommitCallbacks(execute=True), patch(
                    'core.mappings.models.batch_index_resources',
                    lambda _, filters, indexed=indexed: indexed.update({filters['versioned_object_id']: state()})):
                self.assertIn('mappings', self._update(concept, mappings=[saved, {'action': '__delete'}]))
                self.assertEqual(indexed, {concept_id: before for concept_id in concepts})

    def test_a_failed_update_of_a_concept_without_an_active_version(self):
        for change, expected in (
                (lambda versions: versions.update(is_active=False), 'first'),
                (lambda versions: versions.all().delete(), 'mine'),  # there's none to go back to
        ):
            with self.subTest(expected):
                concept = ConceptFactory(datatype='first', names=[ConceptNameFactory.build()])
                change(concept.versions)

                errors = Concept.create_new_version_for(
                    Concept.objects.get(id=concept.id).clone(),
                    {'datatype': 'mine', 'names': [{'locale': 'en', 'name': 'One'}], 'mappings_payload': [{}]},
                    concept.created_by)

                self.assertIn('mappings', errors)
                self.assert_versions(concept, 'datatype', expected)

    def test_upsert_or_delete_mappings_mapping_not_found(self):
        concept = ConceptFactory()

        results, any_with_errors = concept.upsert_or_delete_mappings(
            [{'id': 'no-such-mapping-id', 'action': '__delete'}], concept.created_by
        )

        self.assertTrue(any_with_errors)
        self.assertIn('id', results[0]['errors'])

    def test_upsert_or_delete_mappings_delete_missing_id_raises(self):
        concept = ConceptFactory()

        results, any_with_errors = concept.upsert_or_delete_mappings(
            [{'action': '__delete'}], concept.created_by
        )

        self.assertTrue(any_with_errors)
        self.assertIn('id', results[0]['errors'])

    def test_upsert_or_delete_mappings_generic_exception(self):
        concept = ConceptFactory()
        source = OrganizationSourceFactory()
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept, to_concept=concept2, parent=concept.parent)

        with patch.object(Concept, 'find_direct_mapping', side_effect=Exception('boom')):
            results, any_with_errors = concept.upsert_or_delete_mappings(
                [{'id': mapping.mnemonic}], concept.created_by
            )

        self.assertTrue(any_with_errors)
        self.assertEqual(results[0]['errors'], {'__all__': ['boom']})

    def test_remove_mappings_just_created_ignores_integrity_error(self):
        fake_instance = Mock(id=1)
        fake_instance.delete = Mock(side_effect=IntegrityError('boom'))

        Concept._remove_mappings_just_created(  # pylint: disable=protected-access
            [{'instance': fake_instance}]
        )

        fake_instance.delete.assert_called_once()

    def test_validate_locales_limit_allows_up_to_the_limit(self):
        self.assertEqual(MAX_LOCALES_LIMIT, 600)
        locales = [{'name': 'x'}] * MAX_LOCALES_LIMIT
        Concept.validate_locales_limit(locales, locales)

    def test_validate_locales_limit_raises_for_too_many_names(self):
        with self.assertRaises(ValidationError) as ctx:
            Concept.validate_locales_limit([{'name': 'x'}] * (MAX_LOCALES_LIMIT + 1), [])
        self.assertEqual(ctx.exception.message_dict, {'names': ['max limit 600 of names exceeded']})

    def test_validate_locales_limit_raises_for_too_many_descriptions(self):
        with self.assertRaises(ValidationError) as ctx:
            Concept.validate_locales_limit([], [{'name': 'x'}] * (MAX_LOCALES_LIMIT + 1))
        self.assertEqual(ctx.exception.message_dict, {'descriptions': ['max limit 600 of descriptions exceeded']})

    def test_get_unidirectional_mappings_for_collection(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.mappings.add(mapping)

        twin_mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)
        twin = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic=collection.organization.mnemonic.upper()),
            mnemonic=collection.mnemonic.upper())
        ExpansionFactory(collection_version=twin).mappings.add(twin_mapping)

        results = concept1.get_unidirectional_mappings_for_collection(collection.uri)

        self.assertIn(mapping.id, results.values_list('id', flat=True))
        # a collection whose URL differs only in case is another collection
        self.assertNotIn(twin_mapping.id, results.values_list('id', flat=True))

    def test_get_indirect_mappings_for_collection(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.mappings.add(mapping)

        twin_mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)
        twin = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic=collection.organization.mnemonic.upper()),
            mnemonic=collection.mnemonic.upper())
        ExpansionFactory(collection_version=twin).mappings.add(twin_mapping)

        results = concept2.get_indirect_mappings_for_collection(collection.uri)

        self.assertIn(mapping.id, results.values_list('id', flat=True))
        # a collection whose URL differs only in case is another collection
        self.assertNotIn(twin_mapping.id, results.values_list('id', flat=True))

    def test_has_children_via_versioned_object(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        child_concept = ConceptFactory(parent=source)
        latest_parent = parent_concept.get_latest_version()
        latest_child = child_concept.get_latest_version()
        latest_child.parent_concepts.add(latest_parent)

        self.assertTrue(latest_parent.versioned_object.has_children)

    def test_hierarchy_querysets_via_versions_match_urls(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        child_concept = ConceptFactory(parent=source)
        latest_parent = parent_concept.get_latest_version()
        child_concept.get_latest_version().parent_concepts.add(latest_parent)

        for concept in (parent_concept, latest_parent):
            self.assertEqual(
                list(concept.child_concept_queryset().values_list('uri', flat=True)), concept.child_concept_urls)
            self.assertEqual(concept.child_concept_urls, [child_concept.uri])
        for concept in (child_concept, child_concept.get_latest_version()):
            self.assertEqual(
                list(concept.parent_concept_queryset().values_list('uri', flat=True)), [parent_concept.uri])

    def test_get_hierarchy_queryset_matches_a_version_s_rows_by_concept(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        child_concept = ConceptFactory(parent=source)
        latest_parent, latest_child = parent_concept.get_latest_version(), child_concept.get_latest_version()
        latest_child.parent_concepts.add(latest_parent)
        child_concept.parent_concepts.add(parent_concept)
        version = OrganizationSourceFactory(
            version='v1', mnemonic=source.mnemonic, organization=source.organization)
        in_version = {'sources': version}

        def ids(concept, relation):
            return list(concept.get_hierarchy_queryset(relation, version, in_version).values_list('id', flat=True))

        self.assertEqual(ids(parent_concept, 'child_concepts'), [])  # the version holds neither

        version.concepts.add(latest_parent, latest_child)

        for parent in (parent_concept, latest_parent):  # from any row of the concept: the version's rows
            self.assertEqual(ids(parent, 'child_concepts'), [latest_child.id])
        for child in (child_concept, latest_child):
            self.assertEqual(ids(child, 'parent_concepts'), [latest_parent.id])
        # HEAD: the linked concepts' HEAD rows
        self.assertEqual(
            list(parent_concept.get_hierarchy_queryset(
                'child_concepts', source, {'sources': source}).values_list('uri', flat=True)),
            [child_concept.uri])

    def test_version_views_read_the_parents_of_the_first_row_the_version_holds_as_before(self):
        """The version views' parents are unchanged: a later, deleted row of the concept in the release, the only one
        linking to the parent, isn't read."""
        _, release, rows = release_with_a_link_to_an_older_row()
        rows['child'].parent_concepts.clear()
        ConceptFactory(
            parent=rows['child'].parent, mnemonic='child', version='v2.deleted', is_active=False,
            versioned_object=rows['child'].versioned_object, is_latest_version=False, sources=[release]
        ).parent_concepts.add(rows['parent'])

        self.assertEqual(list(rows['child'].get_version_hierarchy_queryset('parent_concepts', release)), [])
        rows['child'].parent_concepts.add(rows['parent'])
        self.assertEqual(
            list(rows['child'].get_version_hierarchy_queryset('parent_concepts', release)), [rows['parent']])

    def test_cascade_in_a_release_follows_a_link_to_an_older_row_of_a_parent(self):
        """
        Child's row in the release links to an older row of its parent, one the release doesn't hold (LOINC 2.81's
        shape). The cascade answers with the release's row of each concept, down and up, flat and as a hierarchy.
        """
        _, release, rows = release_with_a_link_to_an_older_row()
        self.assert_cascade_reaches_every_row(release, rows)

    def test_cascade_in_a_collection_follows_a_link_to_an_older_row_of_a_parent(self):
        """A collection's expansion holding a release's rows, at HEAD (which walked HEAD rows, none of them in the
        expansion) and in a version."""
        _, _, rows = release_with_a_link_to_an_older_row()
        for version in (HEAD, 'v1'):
            self.assert_cascade_reaches_every_row(self.collection_holding(rows.values(), version), rows)

    def test_cascade_in_a_collection_holding_head_rows_reads_their_latest_versions_links(self):
        """
        An expansion holding HEAD rows whose links are on their latest versions only (as many LOINC HEAD rows have):
        each member is read as at HEAD, its own links and its latest version's, at HEAD (as before) and in a version
        (which found none of them).
        """
        source = OrganizationSourceFactory()
        heads = {code: ConceptFactory(parent=source, mnemonic=code) for code in ('top', 'parent', 'child')}
        heads['parent'].get_latest_version().parent_concepts.add(heads['top'].get_latest_version())
        heads['child'].get_latest_version().parent_concepts.add(heads['parent'].get_latest_version())
        for version in (HEAD, 'v1'):
            self.assert_cascade_reaches_every_row(self.collection_holding(heads.values(), version), heads)

    def test_cascade_up_in_a_release_reads_the_release_s_rows_only_not_the_root_s_head(self):
        """A release's hierarchy is its own rows' links: a parent link only the root's HEAD row has is no part of it,
        even when the root is the latest version. At the source's HEAD, the HEAD's link still counts."""
        source = OrganizationSourceFactory()
        child, parent = ConceptFactory(parent=source), ConceptFactory(parent=source)
        child_latest, parent_latest = child.get_latest_version(), parent.get_latest_version()
        self.assertTrue(child_latest.is_latest_version)
        release = OrganizationSourceFactory(version='v1', mnemonic=source.mnemonic, organization=source.organization)
        release.concepts.add(child_latest, parent_latest)
        child.parent_concepts.add(parent_latest)  # on the HEAD row only

        self.assertEqual(list(child_latest.cascade(repo_version=release, reverse=True)['concepts']), [child_latest])
        self.assertEqual(
            sorted(child.cascade(repo_version=source, reverse=True)['concepts'].values_list('id', flat=True)),
            sorted([child.id, parent.id]))

    def test_cascade_in_a_release_leaves_out_a_deleted_row(self):
        """The links of a deleted row a release holds are no part of its hierarchy, nor is the row."""
        _, release, rows = release_with_a_link_to_an_older_row()
        deleted_row = ConceptFactory(
            parent=rows['child'].parent, mnemonic='child', version='v2.deleted', is_active=False,
            versioned_object=rows['child'].versioned_object, is_latest_version=False, sources=[release])
        rows['child'].parent_concepts.clear()
        deleted_row.parent_concepts.add(rows['parent'])

        self.assertEqual(list(rows['child'].cascade(repo_version=release, reverse=True)['concepts']), [rows['child']])
        self.assertEqual(
            sorted(rows['parent'].cascade(repo_version=release)['concepts'].values_list('id', flat=True)),
            [rows['parent'].id])

    @staticmethod
    def collection_holding(rows, version=HEAD):
        collection = OrganizationCollectionFactory(version=version)
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(*rows)
        return collection

    def test_cascade_in_a_collection_reads_its_default_expansion_only(self):
        _, _, rows = release_with_a_link_to_an_older_row()
        collection = self.collection_holding([rows['top'], rows['parent']])
        ExpansionFactory(collection_version=collection).concepts.add(rows['child'])  # another expansion

        result = rows['parent'].cascade(repo_version=collection)

        self.assertEqual(list(result['concepts'].values_list('id', flat=True)), [rows['parent'].id])

    def test_cascade_up_in_a_collection_reads_a_root_from_another_expansion(self):
        """A root the route found in another expansion of the version: its own links, to parents in the expansion
        walked."""
        source = OrganizationSourceFactory()
        parent, child = ConceptFactory(parent=source), ConceptFactory(parent=source)
        child.parent_concepts.add(parent)
        collection = self.collection_holding([parent])
        ExpansionFactory(collection_version=collection).concepts.add(child)

        self.assertEqual(
            sorted(child.cascade(repo_version=collection, reverse=True)['concepts'].values_list('id', flat=True)),
            sorted([child.id, parent.id]))

        Concept.objects.filter(id=child.id).update(is_active=False)  # a deleted root's links don't count either
        child.refresh_from_db()
        self.assertEqual(list(child.cascade(repo_version=collection, reverse=True)['concepts']), [child])

    def test_cascade_in_a_collection_leaves_out_a_deleted_member(self):
        source = OrganizationSourceFactory()
        parent, child = ConceptFactory(parent=source), ConceptFactory(parent=source)
        child.get_latest_version().parent_concepts.add(parent.get_latest_version())
        collection = self.collection_holding([parent, child])

        self.assertEqual(parent.cascade(repo_version=collection)['concepts'].count(), 2)

        Concept.objects.filter(id=child.id).update(is_active=False)  # dropped from HEAD by an import

        self.assertEqual(list(parent.cascade(repo_version=collection)['concepts']), [parent])

    def test_cascade_in_a_collection_reads_a_head_member_s_newest_active_latest_version(self):
        """A HEAD member has its newest active latest version's links, as get_level_hierarchy_ids reads it, not those
        of an older row still flagged latest (as some imported concepts have)."""
        source = OrganizationSourceFactory()
        old_parent, new_parent, child = (ConceptFactory(parent=source) for _ in range(3))
        older_latest = child.get_latest_version()
        newer_latest = ConceptFactory(
            parent=source, mnemonic=child.mnemonic, version='newer', versioned_object=child, is_latest_version=True)
        Concept.objects.filter(id=older_latest.id).update(created_at=newer_latest.created_at - timedelta(days=1))
        older_latest.parent_concepts.add(old_parent)
        newer_latest.parent_concepts.add(new_parent)
        collection = self.collection_holding([old_parent, new_parent, child])

        parents = child.cascade(repo_version=collection, reverse=True)['concepts']
        self.assertEqual(sorted(parents.values_list('id', flat=True)), sorted([child.id, new_parent.id]))
        for parent, expected in ((new_parent, 2), (old_parent, 1)):
            self.assertEqual(parent.cascade(repo_version=collection)['concepts'].count(), expected)

        Concept.objects.filter(id=newer_latest.id).update(is_active=False)  # then the older one is the newest active

        self.assertEqual(list(new_parent.cascade(repo_version=collection)['concepts']), [new_parent])
        self.assertEqual(old_parent.cascade(repo_version=collection)['concepts'].count(), 2)

    def test_collection_child_step_runs_no_subquery_per_link(self):
        """A wide parent has a link from every row of each child: the step finds a HEAD member's newest latest version
        with a join and NOT EXISTS, never with an ORDER BY ... LIMIT 1 subquery run once per link."""
        source = OrganizationSourceFactory()
        parent, child = ConceptFactory(parent=source), ConceptFactory(parent=source)
        collection = self.collection_holding([parent, child])

        step = parent.get_hierarchy_queryset('child_concepts', collection, {'expansion_set': collection.expansion})

        sql = str(step.query)
        self.assertIn('NOT EXISTS', sql)
        self.assertNotIn('ORDER BY', sql)

    def assert_cascade_reaches_every_row(self, repo_version, rows):
        every_row = {row.id for row in rows.values()}
        for root, reverse in ((rows['top'], False), (rows['child'], True)):
            result = root.cascade(repo_version=repo_version, reverse=reverse)
            self.assertEqual(set(result['concepts'].values_list('id', flat=True)), every_row, root.mnemonic)

        for root, reverse, last in ((rows['top'], False, rows['child']), (rows['child'], True, rows['top'])):
            tree = Concept.objects.get(id=root.id).cascade_as_hierarchy(repo_version=repo_version, reverse=reverse)
            [parent] = tree.cascaded_entries['concepts']
            self.assertEqual(parent.id, rows['parent'].id)
            self.assertEqual([concept.id for concept in parent.cascaded_entries['concepts']], [last.id])

    def test_get_hierarchy_queryset_for_a_collection_version(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        latest_child = ConceptFactory(parent=source).get_latest_version()
        latest_child.parent_concepts.add(parent_concept.get_latest_version())
        collection_version = OrganizationCollectionFactory(version='v1')
        expansion = ExpansionFactory(collection_version=collection_version)
        filters = {'expansion_set__collection_version': collection_version}

        self.assertEqual(
            parent_concept.get_hierarchy_queryset('child_concepts', collection_version, filters).count(), 0)

        expansion.concepts.add(latest_child)

        self.assertEqual(
            list(parent_concept.get_hierarchy_queryset(
                'child_concepts', collection_version, filters).values_list('uri', flat=True)),
            [latest_child.uri])

    def test_get_hierarchy_related_queryset_rejects_an_unknown_relation(self):
        with self.assertRaises(KeyError):
            ConceptFactory().get_hierarchy_related_queryset('children_concepts')

    def test_hierarchy_counts_match_urls(self):
        parent_concept = ConceptFactory()
        child_concept = ConceptFactory()
        child_concept.parent_concepts.add(parent_concept)

        self.assertEqual(parent_concept.children_concepts_count, len(parent_concept.child_concept_urls))
        self.assertEqual(child_concept.parent_concepts_count, len(child_concept.parent_concept_urls))
        self.assertEqual(parent_concept.children_concepts_count, 1)

    def test_annotate_has_children_uses_the_newest_latest_version(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        older_latest = parent_concept.get_latest_version()
        newer_latest = ConceptFactory(
            parent=source, mnemonic=parent_concept.mnemonic, version='newer',
            versioned_object=parent_concept, is_latest_version=True)
        Concept.objects.filter(id=older_latest.id).update(created_at=newer_latest.created_at - timedelta(days=1))
        child_concept = ConceptFactory(parent=source)
        child_concept.parent_concepts.add(older_latest)

        def annotated():
            return Concept.annotate_has_children(Concept.objects.filter(id=parent_concept.id)).get()

        self.assertFalse(Concept.objects.get(id=parent_concept.id).has_children)
        self.assertFalse(annotated().has_children)

        child_concept.parent_concepts.add(newer_latest)

        self.assertTrue(Concept.objects.get(id=parent_concept.id).has_children)
        self.assertTrue(annotated().has_children)

    def test_annotate_has_children_matches_property(self):
        source = OrganizationSourceFactory()
        own_parent = ConceptFactory(parent=source)
        ConceptFactory(parent=source).parent_concepts.add(own_parent)
        version_parent = ConceptFactory(parent=source)
        ConceptFactory(parent=source).get_latest_version().parent_concepts.add(version_parent.get_latest_version())
        leaf = ConceptFactory(parent=source)

        concepts = Concept.annotate_has_children(Concept.objects.filter(parent=source))

        self.assertTrue(concepts.filter(has_children_annotated=True).exists())
        for concept in concepts:
            self.assertEqual(concept.has_children, Concept.objects.get(id=concept.id).has_children, concept.uri)
        self.assertFalse(concepts.get(id=leaf.id).has_children)
        self.assertTrue(concepts.get(id=version_parent.id).has_children)

    def test_cascade_returns_self_without_repo_version(self):
        concept = ConceptFactory()
        result = concept.cascade(repo_version=None)
        self.assertEqual(list(result['concepts'].values_list('id', flat=True)), [concept.id])

    def test_cascade_with_string_repo_version_no_match_returns_self(self):
        concept = ConceptFactory()
        result = concept.cascade(repo_version='no-such-version')
        self.assertEqual(list(result['concepts'].values_list('id', flat=True)), [concept.id])

    def test_cascade_as_hierarchy_with_string_repo_version_no_match(self):
        concept = ConceptFactory()
        result = concept.cascade_as_hierarchy(repo_version='no-such-version')
        self.assertEqual(result, concept)

    def test_cascaded_resources_reverse_for_collection_version_without_expansion(self):
        collection = OrganizationCollectionFactory()
        concept = ConceptFactory()

        result = concept.get_cascaded_resources(repo_version=collection, is_collection=True, reverse=True)

        self.assertEqual(list(result['concepts'].values_list('id', flat=True)), [concept.id])

    @patch('core.common.models.ConceptContainerModel.update_concepts_count')
    @patch('core.common.models.handle_m2m_changed')
    @patch('core.common.models.handle_save')
    @patch('core.concepts.models.update_mappings_concept')
    def test_persist_new_queues_update_mappings_concept_task(
            self, update_mappings_concept_mock, _handle_save_mock, _handle_m2m_mock,
            _update_concepts_count_mock):
        source = OrganizationSourceFactory(version=HEAD)
        with patch('core.concepts.models.settings.TEST_MODE', False):
            Concept.persist_new({
                **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'queued-c1', 'parent': source,
                'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
            })

        update_mappings_concept_mock.apply_async.assert_called_once_with(
            (ANY,), queue='default', permanent=False)

    @patch('core.common.models.ConceptContainerModel.update_concepts_count')
    @patch('core.common.models.handle_m2m_changed')
    @patch('core.common.models.handle_save')
    @patch('core.concepts.models.process_hierarchy_for_new_concept')
    @patch('core.concepts.models.update_mappings_concept')
    def test_persist_new_queues_process_hierarchy_task(
            self, _update_mappings_mock, process_hierarchy_mock, _handle_save_mock, _handle_m2m_mock,
            _update_concepts_count_mock):
        source = OrganizationSourceFactory(version=HEAD)
        parent_concept = ConceptFactory(parent=source)
        with patch('core.concepts.models.settings.TEST_MODE', False), self.captureOnCommitCallbacks(execute=True):
            concept = Concept.persist_new({
                **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'queued-c2', 'parent': source,
                'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
                'parent_concept_urls': [parent_concept.uri],
            })
            process_hierarchy_mock.apply_async.assert_not_called()  # not before the new concept is committed

        process_hierarchy_mock.apply_async.assert_called_once_with(
            (concept.id, concept.get_latest_version().id, [parent_concept.uri], True),
            queue='concurrent', permanent=False)

    def test_persist_new_rolls_back_on_integrity_error(self):
        source = OrganizationSourceFactory(version=HEAD)
        with patch.object(Concept, 'full_clean', side_effect=IntegrityError('boom')):
            concept = Concept.persist_new({
                **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'ie-c1', 'parent': source,
                'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
            })

        self.assertEqual(concept.errors, {'__all__': ('boom',)})
        self.assertIsNone(concept.id)

    @override_settings(TEST_MODE=False)
    @patch('core.concepts.models.process_hierarchy_for_new_parent_concept_version')
    def test_process_prev_latest_version_hierarchy_queues_task(self, process_hierarchy_mock):
        source = OrganizationSourceFactory(version=HEAD)
        concept = ConceptFactory(parent=source)
        prev_latest = concept.get_latest_version()

        with self.captureOnCommitCallbacks(execute=True):
            concept._process_prev_latest_version_hierarchy(prev_latest)  # pylint: disable=protected-access
            process_hierarchy_mock.apply_async.assert_not_called()  # not before the new version is committed

        process_hierarchy_mock.apply_async.assert_called_once_with(
            (prev_latest.id, concept.id), queue='concurrent', permanent=False)

    def test_hierarchy_task_a_broker_refuses_leaves_the_other_commit_callbacks_to_run(self):
        source = OrganizationSourceFactory(version=HEAD)
        concept = ConceptFactory(parent=source)
        parent_concept = ConceptFactory(parent=source)
        queue = {
            'new concept': lambda: Concept.persist_new({
                **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'refused', 'parent': source,
                'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)],
                'parent_concept_urls': [parent_concept.uri]}),
            'new version': lambda: concept._process_latest_version_hierarchy(None),  # pylint: disable=protected-access
            'new parent version': lambda: concept._process_prev_latest_version_hierarchy(  # pylint: disable=protected-access
                concept.get_latest_version()),
        }
        for name, make in queue.items():
            refused = Mock(apply_async=Mock(side_effect=ConnectionError('broker')))
            with self.subTest(name), patch('core.concepts.models.settings.TEST_MODE', False), \
                    patch('core.concepts.models.update_mappings_concept'), \
                    patch('core.concepts.models.process_hierarchy_for_new_concept', refused), \
                    patch('core.concepts.models.process_hierarchy_for_concept_version', refused), \
                    patch('core.concepts.models.process_hierarchy_for_new_parent_concept_version', refused):
                later = Mock()
                with self.captureOnCommitCallbacks(execute=True):
                    make()
                    transaction.on_commit(later)
                later.assert_called_once()
                refused.apply_async.assert_called_once()

    @override_settings(TEST_MODE=False)
    @patch('core.concepts.models.process_hierarchy_for_concept_version')
    def test_process_latest_version_hierarchy_queues_task(self, process_hierarchy_mock):
        source = OrganizationSourceFactory(version=HEAD)
        concept = ConceptFactory(parent=source)

        with self.captureOnCommitCallbacks(execute=True):
            concept._process_latest_version_hierarchy(None)  # pylint: disable=protected-access
            process_hierarchy_mock.apply_async.assert_not_called()  # not before the new version is committed

        process_hierarchy_mock.apply_async.assert_called_once_with(
            (concept.id, None, None, True), queue='concurrent', permanent=False)


class ConceptConcurrentNewVersionTest(OCLAPITransactionTestCase):
    """Saves two new versions of one concept at once, on separate connections."""

    def test_two_new_versions_at_once_leave_one_latest_version(self):
        source = OrganizationSourceFactory(version=HEAD)
        concept = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })
        clones = []
        for datatype in ('foo', 'bar'):
            clone = concept.get_latest_version().clone()
            clone.datatype = datatype
            clones.append(clone)
        post_version_create = Concept.post_version_create

        def slow_post_version_create(instance, *args):
            post_version_create(instance, *args)
            time.sleep(0.5)  # widens the gap between reading the latest version and demoting it

        barrier = threading.Barrier(2, timeout=30)
        results = []

        def save(clone):
            try:
                barrier.wait()
                results.append(clone.save_as_new_version(concept.created_by))
            finally:
                connection.close()

        with patch.object(Concept, 'post_version_create', slow_post_version_create):
            threads = [threading.Thread(target=save, args=(clone,), daemon=True) for clone in clones]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            self.assertFalse(any(thread.is_alive() for thread in threads))

        self.assertEqual(results, [{}, {}])
        self.assertEqual(concept.versions.count(), 3)
        self.assertEqual(
            list(concept.versions.filter(is_latest_version=True).values_list('id', flat=True)),
            [concept.versions.order_by('-id').first().id]
        )


class ConceptHierarchyConcurrentTest(OCLAPITransactionTestCase):
    """Runs the hierarchy tasks of two concepts at once, on separate connections."""

    def test_two_concepts_that_swap_parents_do_not_deadlock(self):  # pylint: disable=too-many-locals
        source = OrganizationSourceFactory(version=HEAD)

        def persist(mnemonic, parent_concept_urls=None):
            return Concept.persist_new({
                **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': mnemonic, 'parent': source,
                'names': [ConceptNameFactory.build(locale='en', name=mnemonic, locale_preferred=True)],
                'parent_concept_urls': parent_concept_urls or []
            })

        parents = [persist('parent1'), persist('parent2')]
        children = [persist('child1', [parents[0].uri]), persist('child2', [parents[1].uri])]
        tasks = []
        with patch.object(Concept, '_process_latest_version_hierarchy'):
            for child, new_parent in zip(children, reversed(parents)):
                prev_version = child.get_latest_version()
                new_version = prev_version.clone()
                self.assertEqual(Concept.create_new_version_for(new_version, {
                    'names': [name.to_dict() for name in prev_version.names.all()],
                    'parent_concept_urls': [new_parent.uri]
                }, child.created_by), {})
                tasks.append((new_version.id, prev_version.id, [new_parent.uri], True))
        create_new_versions_for_removed_parents = Concept.create_new_versions_for_removed_parents
        barrier = threading.Barrier(2)
        errors = []

        def version_removed_parents(concept, uris):
            try:
                barrier.wait(timeout=2)  # each holds the parent it added, if the other got this far
            except threading.BrokenBarrierError:
                pass
            create_new_versions_for_removed_parents(concept, uris)

        def run(args):
            try:
                process_hierarchy_for_concept_version(*args)
            except Exception as ex:  # pylint: disable=broad-except
                errors.append(ex)
            finally:
                connection.close()

        with patch.object(Concept, 'create_new_versions_for_removed_parents', version_removed_parents):
            threads = [threading.Thread(target=run, args=(args,), daemon=True) for args in tasks]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            self.assertFalse(any(thread.is_alive() for thread in threads))

        self.assertEqual(errors, [])
        self.assertEqual(
            [list(parent.get_latest_version().child_concept_urls) for parent in parents],
            [[children[1].uri], [children[0].uri]])


class ConceptHierarchyNewSiblingsTest(OCLAPITransactionTestCase):
    """Two new children of one parent, their hierarchy tasks run at once on separate connections."""

    def test_parent_keeps_both_new_children(self):  # pylint: disable=too-many-locals
        source = OrganizationSourceFactory(version=HEAD)

        def persist(mnemonic):
            return Concept.persist_new({
                **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': mnemonic, 'parent': source,
                'names': [ConceptNameFactory.build(locale='en', name=mnemonic, locale_preferred=True)],
                'parent_concept_urls': []})

        parent, children = persist('parent'), [persist('child1'), persist('child2')]
        a_versioned, b_read = threading.Event(), threading.Event()
        add_children, is_child_of = Concept.add_children, Concept.is_child_of

        def add_children_then_wait(concept, uris):
            add_children(concept, uris)
            if threading.current_thread().name == 'A':  # holding the parent's lock
                a_versioned.set()
                b_read.wait(timeout=3)

        def is_child_of_and_signal(concept, parent_version):
            if threading.current_thread().name == 'B':
                b_read.set()
            return is_child_of(concept, parent_version)

        def run(child):
            try:
                process_hierarchy_for_new_concept(child.id, child.get_latest_version().id, [parent.uri], True)
            finally:
                connection.close()

        with patch.object(Concept, 'add_children', add_children_then_wait), \
                patch.object(Concept, 'is_child_of', is_child_of_and_signal):
            thread_a = threading.Thread(target=run, args=(children[0],), name='A', daemon=True)
            thread_a.start()
            self.assertTrue(a_versioned.wait(timeout=10))
            thread_b = threading.Thread(target=run, args=(children[1],), name='B', daemon=True)
            thread_b.start()
            thread_a.join(timeout=30)
            thread_b.join(timeout=30)
            self.assertFalse(thread_a.is_alive() or thread_b.is_alive())

        self.assertEqual(
            sorted(parent.get_latest_version().child_concept_urls), sorted(child.uri for child in children))


class ConceptHierarchyRetryTest(OCLTestCase):
    """A hierarchy task run again, as a retry or a redelivery does, makes no more parent versions."""

    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory(version=HEAD)

    def persist(self, mnemonic, parent_concept_urls=None):
        return Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': mnemonic, 'parent': self.source,
            'names': [ConceptNameFactory.build(locale='en', name=mnemonic, locale_preferred=True)],
            'parent_concept_urls': parent_concept_urls or []
        })

    def test_process_hierarchy_for_new_concept_run_again_makes_no_parent_version(self):
        parent = self.persist('parent')
        child = self.persist('child', [parent.uri])
        self.assertEqual(parent.versions.count(), 2)

        process_hierarchy_for_new_concept(child.id, child.get_latest_version().id, [parent.uri], True)

        self.assertEqual(parent.versions.count(), 2)
        self.assertEqual(list(parent.get_latest_version().child_concept_urls), [child.uri])
        self.assertEqual(list(child.get_latest_version().parent_concept_urls), [parent.uri])

    def test_process_hierarchy_for_new_concept_failed_attempt_leaves_nothing_for_its_retry(self):
        parent = self.persist('parent')
        child = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'child', 'parent': self.source,
            'names': [ConceptNameFactory.build(locale='en', name='child', locale_preferred=True)],
            'parent_concept_urls': [parent.uri], '_skip_hierarchy_tasks': True
        })
        set_parent_concepts_from_uris = Concept.set_parent_concepts_from_uris

        def fail_on_initial_version(concept, create_parent_version=True):
            if not create_parent_version:
                raise ValueError('worker lost')
            return set_parent_concepts_from_uris(concept, create_parent_version)

        with patch.object(Concept, 'set_parent_concepts_from_uris', autospec=True,
                          side_effect=fail_on_initial_version):
            with self.assertRaises(ValueError):
                process_hierarchy_for_new_concept(child.id, child.get_latest_version().id, [parent.uri], True)
        self.assertEqual(parent.versions.count(), 1)

        process_hierarchy_for_new_concept(child.id, child.get_latest_version().id, [parent.uri], True)

        self.assertEqual(parent.versions.count(), 2)
        self.assertEqual(list(child.get_latest_version().parent_concept_urls), [parent.uri])

    def test_process_hierarchy_for_concept_version_run_again_makes_no_parent_version(self):
        old_parent = self.persist('old-parent')
        new_parent = self.persist('new-parent')
        child = self.persist('child', [old_parent.uri])
        prev_version = child.get_latest_version()
        new_version = prev_version.clone()
        self.assertEqual(Concept.create_new_version_for(
            new_version, {
                'names': [name.to_dict() for name in prev_version.names.all()], 'parent_concept_urls': [new_parent.uri]
            }, child.created_by), {})
        old_parent_versions, new_parent_versions = old_parent.versions.count(), new_parent.versions.count()
        self.assertEqual(list(old_parent.get_latest_version().child_concept_urls), [])

        process_hierarchy_for_concept_version(new_version.id, prev_version.id, [new_parent.uri], True)

        self.assertEqual(old_parent.versions.count(), old_parent_versions)
        self.assertEqual(new_parent.versions.count(), new_parent_versions)
        self.assertEqual(list(new_parent.get_latest_version().child_concept_urls), [child.uri])

    def test_a_parents_children_are_linked_to_its_new_version_together(self):
        parents = [self.persist('parent1'), self.persist('parent2')]
        for count, parent in zip((1, 4), parents):
            for index in range(count):
                self.persist(f'{parent.mnemonic}-child{index}', [parent.uri])
        queries = []
        for parent in parents:
            children = parent.get_latest_version().child_concept_urls
            new_version = parent.get_latest_version().clone()
            new_version.save()
            with CaptureQueriesContext(connection) as context:
                new_version.add_children(children)
            queries.append(len(context))
            self.assertEqual(
                set(new_version.child_concepts.values_list('id', flat=True)),
                {Concept.objects.get(uri=uri).get_latest_version().id for uri in children})

        self.assertEqual(len(children), 4)
        self.assertEqual(queries[0], queries[1])

    def test_parent_versions_keep_their_other_children(self):
        old_parent, new_parent = self.persist('old-parent'), self.persist('new-parent')
        child = self.persist('child', [old_parent.uri])
        kept = [self.persist('old-sibling', [old_parent.uri]), self.persist('new-sibling', [new_parent.uri])]
        new_version = child.get_latest_version().clone()

        self.assertEqual(Concept.create_new_version_for(new_version, {
            'names': [name.to_dict() for name in child.names.all()], 'parent_concept_urls': [new_parent.uri]
        }, child.created_by), {})

        self.assertEqual(old_parent.get_latest_version().child_concept_urls, [kept[0].uri])
        self.assertEqual(
            set(new_parent.get_latest_version().child_concept_urls), {kept[1].uri, child.uri})
        for sibling, parent in zip(kept, (old_parent, new_parent)):
            self.assertIn(parent.get_latest_version(), sibling.get_latest_version().parent_concepts.all())

    def test_process_hierarchy_for_new_concept_run_again_after_a_sibling_makes_no_parent_version(self):
        parent = self.persist('parent')
        child = self.persist('child', [parent.uri])
        self.persist('sibling', [parent.uri])  # its task links the parent's next version to child's latest version
        self.assertEqual(parent.versions.count(), 3)

        process_hierarchy_for_new_concept(child.id, child.get_latest_version().id, [parent.uri], True)

        self.assertEqual(parent.versions.count(), 3)

    def edit_parents(self, concept, parent_concept_urls=None):
        """
        A new version of the concept with these parents, or without any, the ones it inherits, its hierarchy task held
        back: returns the task's args.
        """
        latest = concept.get_latest_version()
        new_version = latest.clone()
        new_version.external_id = f'edit-{concept.versions.count()}'  # not a duplicate of the version before
        data = {'names': [name.to_dict() for name in latest.names.all()]}
        if parent_concept_urls is not None:
            data['parent_concept_urls'] = parent_concept_urls
        with patch('core.concepts.models.process_hierarchy_for_concept_version') as task_mock:
            Concept.create_new_version_for(new_version, data, concept.created_by)
        return task_mock.call_args.args if task_mock.call_args else None

    def test_an_edit_saved_before_the_last_edits_task_runs_inherits_its_parents(self):
        parent, new_parent = self.persist('parent'), self.persist('new-parent')
        child = self.persist('child', [parent.uri])
        first = self.edit_parents(child, [new_parent.uri])

        second = self.edit_parents(child)

        self.assertEqual(child.get_latest_version().parent_concept_urls, [new_parent.uri])
        self.assertEqual(second[2], [new_parent.uri])
        process_hierarchy_for_concept_version(*first)
        self.assertEqual(set(new_parent.get_latest_version().child_concept_urls), {child.uri})

    def test_an_older_versions_task_run_late_leaves_the_concepts_parents(self):
        parents = [self.persist(f'parent{index}') for index in range(3)]
        child = self.persist('child', [parents[0].uri])
        older, newer = self.edit_parents(child, [parents[1].uri]), self.edit_parents(child, [parents[2].uri])

        process_hierarchy_for_concept_version(*newer)
        process_hierarchy_for_concept_version(*older)

        self.assertEqual(list(child.parent_concepts.values_list('versioned_object_id', flat=True)), [parents[2].id])
        self.assertEqual(child.get_latest_version().parent_concept_urls, [parents[2].uri])

    def test_two_children_that_drop_their_only_parent_leave_it(self):
        parent = self.persist('parent')
        children = [self.persist(f'child{index}', [parent.uri]) for index in range(2)]
        tasks = [self.edit_parents(child, []) for child in children]

        for args in tasks:
            process_hierarchy_for_concept_version(*args)

        self.assertEqual(parent.get_latest_version().child_concept_urls, [])
        for child in children:
            self.assertEqual(child.get_latest_version().parent_concept_urls, [])
            self.assertFalse(child.parent_concepts.exists())

    def test_a_seeds_hierarchy_links_no_dropped_parent(self):
        dropped, kept = self.persist('dropped'), self.persist('kept')
        child = self.persist('child')
        Concept.objects.filter(id=dropped.id).update(is_active=False)  # as drop_unseen_children leaves it

        Concept.reconcile_import_hierarchy({child.uri: [dropped.uri, kept.uri]}, None, replace_head=True)

        self.assertEqual(child.get_latest_version().parent_concept_urls, [kept.uri])

    def test_hierarchy_concepts_of_a_version_url_are_its_own_concept(self):
        parent = self.persist('parent')
        twin = ConceptFactory(parent=self.source, mnemonic='parent', version='twin')
        Concept.objects.filter(id=twin.id).update(uri=parent.uri)
        twins_version = ConceptFactory(
            parent=self.source, mnemonic='parent', version='v1', versioned_object=twin, is_latest_version=True)

        self.assertEqual(list(Concept.get_hierarchy_concepts([twins_version.uri])), [twin])
        self.assertEqual(list(Concept.get_hierarchy_concepts([parent.uri])), [parent])
        self.assertEqual(list(Concept.get_hierarchy_concepts([f'{parent.uri}999999/'])), [])

    def test_a_new_version_takes_the_parents_of_the_latest_version_as_get_latest_version_picks_it(self):
        parents = [self.persist('parent1'), self.persist('parent2')]
        child = self.persist('child', [parents[0].uri])
        latest = child.get_latest_version()
        extra = latest.clone()  # a race's second row flagged latest: a higher id, saved earlier
        extra.is_latest_version = True
        extra.save()
        extra.parent_concepts.set([parents[1].get_latest_version()])
        Concept.objects.filter(id=extra.id).update(created_at=latest.created_at - timedelta(minutes=1))
        self.assertEqual(child.get_latest_version(), latest)
        new_version = latest.clone()

        self.assertEqual(Concept.create_new_version_for(
            new_version, {'names': [name.to_dict() for name in latest.names.all()]}, child.created_by), {})

        self.assertEqual(list(new_version.parent_concept_urls), [parents[0].uri])

    def test_hierarchy_versions_one_active_concept_per_url(self):
        parent = self.persist('parent')
        twin = ConceptFactory(parent=self.source, mnemonic='parent', version='twin')
        twin.uri = parent.uri
        twin.save()
        removed = ConceptFactory(parent=self.source, mnemonic='removed', is_active=False)

        self.assertEqual(list(Concept.get_hierarchy_concepts(
            [parent.uri, parent.get_latest_version().uri, removed.uri])), [parent])

        child = self.persist('child', [parent.uri])

        self.assertEqual(parent.versions.count(), 2)
        self.assertEqual(twin.versions.count(), 1)
        self.assertEqual(
            list(child.get_latest_version().parent_concepts.values_list('id', flat=True)),
            [parent.get_latest_version().id])


class NewResourceSourceAccessTest(OCLAPITransactionTestCase):
    """Outside a transaction, as a request is: what runs on commit runs while the resource is still being made."""

    def setUp(self):
        super().setUp()
        self.user = UserProfile.objects.get(username='ocladmin')
        self.concept = ConceptFactory(names=[ConceptNameFactory.build()])
        self.mapping_data = {
            'map_type': 'Same As', 'from_concept_url': self.concept.uri, 'to_concept_url': ConceptFactory().uri}
        self.mapping = Mapping.persist_new({**self.mapping_data, 'parent_id': self.concept.parent_id}, self.user)
        self.assertEqual(self.mapping.errors, {})

    def post(self, url, data):
        response = self.client.post(
            url, data, HTTP_AUTHORIZATION=f'Token {self.user.get_token()}', format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.public_can_view = response.data['public_can_view']

    def clone(self, source, resource):
        cloned = resource.get_latest_version().clone()
        cloned.parent = source
        cloned.save_cloned()
        self.assertEqual(cloned.errors, {})

    def get_accesses(self, make, edit_at):
        """The accesses of the two rows that `make` adds to a source, whose access is edited at that one moment."""
        source = OrganizationSourceFactory(version=HEAD)
        keep_source_access_on_commit = SourceChildMixin.keep_source_access_on_commit
        moments = iter(range(4))

        def edit_access():
            if next(moments) == edit_at:
                for rows in (Source.objects.filter(id=source.id), source.concepts_set, source.mappings_set):
                    rows.update(public_access=ACCESS_TYPE_NONE)

        def keep_with_an_access_edit(resource):
            edit_access()
            keep_source_access_on_commit(resource)
            edit_access()

        with patch.object(SourceChildMixin, 'keep_source_access_on_commit', keep_with_an_access_edit):
            make(source)
        return [
            *source.concepts_set.values_list('public_access', flat=True),
            *source.mappings_set.values_list('public_access', flat=True)]

    def test_a_new_resource_has_its_sources_access(self):
        concept_data = {'id': 'c', 'concept_class': 'Misc', 'datatype': 'N/A', 'names': [{'locale': 'en', 'name': 'C'}]}
        for name, make in {
                'new concept': lambda source: self.post(source.concepts_url, concept_data),
                'new mapping': lambda source: self.post(source.mappings_url, self.mapping_data),
                'cloned concept': lambda source: self.clone(source, self.concept),
                'cloned mapping': lambda source: self.clone(source, self.mapping),
        }.items():
            for edit_at in range(4):
                with self.subTest(name, edit_at=edit_at):
                    self.assertEqual(self.get_accesses(make, edit_at), [ACCESS_TYPE_NONE, ACCESS_TYPE_NONE])
                    if name.startswith('new') and edit_at == 0:  # HEAD, which the response shows, took it
                        self.assertFalse(self.public_can_view)


class ConceptLocaleEditLockMixin:
    """Locale edits on another connection. One test per class, as a transaction test's flush removes the fixtures."""

    def setUp(self):
        super().setUp()
        self.token = UserProfile.objects.get(username='ocladmin').get_token()  # committed before any test takes a lock

    @staticmethod
    def _concept_for_locale_edit():
        source = OrganizationSourceFactory(version=HEAD)
        return Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [ConceptNameFactory.build(locale='en', name='English', locale_preferred=True)]
        })

    def _start_locale_edit(self, concept, name, responses):
        """PATCHes the locale from another connection, while the caller holds the concept's HEAD lock."""
        def patch_name():
            try:
                responses.append(APIClient().patch(
                    f'{concept.uri}names/{name.id}/', {'name': 'Edited'},
                    HTTP_AUTHORIZATION=f'Token {self.token}', format='json'))
            finally:
                connection.close()

        thread = threading.Thread(target=patch_name, daemon=True)
        thread.start()
        return thread

    def _wait_until_blocked_by_this_connection(self):
        with connection.cursor() as cursor:
            for _ in range(300):
                cursor.execute('SELECT count(*) FROM pg_locks WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))')
                if cursor.fetchone()[0]:
                    return
                time.sleep(0.1)
        self.fail('The locale edit never waited for the HEAD lock')


class ConceptLocaleEditLockOrderTest(ConceptLocaleEditLockMixin, OCLAPITransactionTestCase):
    def test_locale_edit_waits_for_the_head_lock_before_touching_the_locale(self):
        concept = self._concept_for_locale_edit()
        name = concept.names.first()
        responses = []

        with transaction.atomic():
            concept.lock_versioned_object()
            thread = self._start_locale_edit(concept, name, responses)
            self._wait_until_blocked_by_this_connection()
            # nowait raises if the waiting edit already holds the locale: the deadlock a concurrent edit would hit
            list(ConceptName.objects.select_for_update(nowait=True).filter(id=name.id))

        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(responses[0].status_code, 200)
        self.assertTrue(concept.get_latest_version().names.filter(name='Edited').exists())


class ConceptLocaleEditReplacedLocaleTest(ConceptLocaleEditLockMixin, OCLAPITransactionTestCase):
    def test_locale_edit_is_not_found_once_a_new_version_replaced_the_locale(self):
        concept = self._concept_for_locale_edit()
        name = concept.names.first()
        responses = []

        with transaction.atomic():
            concept.lock_versioned_object()
            thread = self._start_locale_edit(concept, name, responses)
            self._wait_until_blocked_by_this_connection()
            new_version = concept.get_latest_version().clone()
            new_version.datatype = 'foo'
            self.assertEqual(new_version.save_as_new_version(concept.created_by), {})

        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(responses[0].status_code, 404)
        self.assertEqual(concept.versions.count(), 2)
        self.assertFalse(ConceptName.objects.filter(name='Edited').exists())


class ConceptSerializersTest(OCLTestCase):
    @staticmethod
    def build_context(query_string='', instance=None, view_kwargs=None):
        request = Mock(query_params=QueryDict(query_string), instance=instance, path='/concepts/')
        return {'request': request, 'view': Mock(kwargs=view_kwargs or {})}

    @staticmethod
    def create_reference(collection, concept):
        reference = CollectionReference(expression=concept.uri, collection=collection)
        reference.save()
        reference.concepts.add(concept)
        return reference

    def test_concept_locale_serializer_get_locale_type_ignores_wrapper_type(self):
        locale = ConceptNameFactory.build(type='Short')
        result = ConceptLocaleSerializer.get_locale_type({'type': 'ConceptName'}, locale)
        self.assertEqual(result, 'Short')

    def test_concept_description_serializer_to_representation(self):
        description = ConceptDescriptionFactory.build()
        serializer = ConceptDescriptionSerializer(context=self.build_context())
        ret = serializer.to_representation(description)
        self.assertEqual(ret['type'], 'ConceptDescription')

    def test_concept_detail_serializer_create_parent_version_defaults_true(self):
        serializer = ConceptDetailSerializer(context=self.build_context())
        self.assertTrue(serializer.create_parent_version)

    def test_get_references_returns_none_without_collection_instance(self):
        concept = ConceptFactory()
        serializer = ConceptListSerializer(context=self.build_context(instance=None))
        self.assertIsNone(serializer.get_references(concept))

    def test_get_references_verbose(self):
        collection = OrganizationCollectionFactory()
        concept = ConceptFactory()
        self.create_reference(collection, concept)
        serializer = ConceptListSerializer(
            context=self.build_context('includeReferences=true', instance=collection))
        result = serializer.get_references(concept)
        self.assertEqual(len(result), 1)

    def test_get_references_non_verbose(self):
        collection = OrganizationCollectionFactory()
        concept = ConceptFactory()
        reference = self.create_reference(collection, concept)
        serializer = ConceptListSerializer(context=self.build_context(instance=collection))
        result = serializer.get_references(concept)
        self.assertEqual(result, [f"{collection.uri}references/{reference.id}/"])

    def test_get_mappings_direct_with_map_types_and_target_repo_urls_filters(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source, map_type='Same As')

        serializer = ConceptListSerializer(context=self.build_context('includeMappings=true&mapTypes=Same As'))
        result = serializer.get_mappings(concept1)
        self.assertEqual(len(result), 1)

        serializer = ConceptListSerializer(context=self.build_context(
            'includeMappings=true&mapTypes=Different Type'))
        result = serializer.get_mappings(concept1)
        self.assertEqual(result, [])

        serializer = ConceptListSerializer(context=self.build_context(
            'includeMappings=true&targetRepoUrls=https://example.com/no-such-source/'))
        result = serializer.get_mappings(concept1)
        self.assertEqual(result, [])

    def test_list_serializer_loads_page_mappings_once(self):
        source = OrganizationSourceFactory()
        concepts = [ConceptFactory(parent=source) for _ in range(6)]
        for concept in concepts[:5]:
            MappingFactory(from_concept=concept, to_concept=concepts[5], parent=source, map_type='Same As')
            MappingFactory(from_concept=concept, to_concept=concepts[5], parent=source, map_type='Other')
        query = 'includeMappings=true&mapTypes=Same As,Other'
        context = self.build_context(query)

        rows = [ConceptListSerializer(concept, context=context).data['mappings'] for concept in concepts]
        with CaptureQueriesContext(connection) as small:
            page = ConceptListSerializer(concepts[:2], many=True, context=context).data
        with CaptureQueriesContext(connection) as large:
            page = ConceptListSerializer(concepts, many=True, context=context).data

        def by_id(mappings):
            return sorted(mappings, key=lambda mapping: mapping['uuid'])

        self.assertEqual([by_id(row['mappings']) for row in page], [by_id(row) for row in rows])
        self.assertEqual(len(rows[0]), 2)
        self.assertLess(len(large) - len(small), 4 * 4)

    def test_get_mappings_returns_empty_list_by_default(self):
        concept = ConceptFactory()
        serializer = ConceptListSerializer(context=self.build_context())
        self.assertEqual(serializer.get_mappings(concept), [])

    def test_get_child_concepts(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        child_concept = ConceptFactory(parent=source)
        parent_concept.child_concepts.add(child_concept)

        serializer = ConceptListSerializer(context=self.build_context('includeChildConcepts=true'))
        self.assertEqual(len(serializer.get_child_concepts(parent_concept)), 1)

        serializer = ConceptListSerializer(context=self.build_context())
        self.assertIsNone(serializer.get_child_concepts(parent_concept))

    def test_get_parent_concepts(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        child_concept = ConceptFactory(parent=source)
        child_concept.parent_concepts.add(parent_concept)

        serializer = ConceptListSerializer(context=self.build_context('includeParentConcepts=true'))
        self.assertEqual(len(serializer.get_parent_concepts(child_concept)), 1)

        serializer = ConceptListSerializer(context=self.build_context())
        self.assertIsNone(serializer.get_parent_concepts(child_concept))

    def test_get_hierarchy_path(self):
        concept = ConceptFactory()

        serializer = ConceptListSerializer(context=self.build_context('includeHierarchyPath=true'))
        self.assertEqual(serializer.get_hierarchy_path(concept), concept.get_hierarchy_path())

        serializer = ConceptListSerializer(context=self.build_context())
        self.assertIsNone(serializer.get_hierarchy_path(concept))

    def test_get_summary(self):
        concept = ConceptFactory()

        serializer = ConceptListSerializer(context=self.build_context('includeSummary=true'))
        self.assertIsNotNone(serializer.get_summary(concept))

        serializer = ConceptListSerializer(context=self.build_context())
        self.assertIsNone(serializer.get_summary(concept))

    def test_concept_lookup_list_serializer_verbose(self):
        concept = ConceptFactory()
        serializer = ConceptLookupListSerializer(concept, context=self.build_context('verbose=true'))
        self.assertIn('display_name', serializer.data)
        self.assertIn('locale', serializer.data)

    def test_concept_lookup_list_serializer_non_verbose(self):
        concept = ConceptFactory()
        serializer = ConceptLookupListSerializer(concept, context=self.build_context())
        self.assertNotIn('display_name', serializer.data)
        self.assertNotIn('locale', serializer.data)

    def test_concept_version_export_serializer_get_previous_version_url_fallback(self):
        concept = ConceptFactory()
        serializer = ConceptVersionExportSerializer(context={})
        self.assertEqual(serializer.get_previous_version_url(concept), concept.prev_version_uri)

    def test_concept_version_detail_serializer_get_references(self):
        collection = OrganizationCollectionFactory()
        concept = ConceptFactory()
        reference = self.create_reference(collection, concept)

        serializer = ConceptVersionDetailSerializer(context=self.build_context(
            'includeReferences=true', instance=collection))
        result = serializer.get_references(concept)
        self.assertEqual(len(result), 1)

        serializer = ConceptVersionDetailSerializer(context=self.build_context(instance=collection))
        result = serializer.get_references(concept)
        self.assertEqual(result, [f"{collection.uri}references/{reference.id}/"])

        serializer = ConceptVersionDetailSerializer(context=self.build_context(instance=None))
        self.assertIsNone(serializer.get_references(concept))

    def test_concept_version_detail_serializer_get_mappings(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)

        serializer = ConceptVersionDetailSerializer(context=self.build_context('includeInverseMappings=true'))
        self.assertEqual(len(serializer.get_mappings(concept2)), 1)

        serializer = ConceptVersionDetailSerializer(context=self.build_context('includeMappings=true'))
        self.assertEqual(len(serializer.get_mappings(concept1)), 1)

    def test_concept_version_detail_serializer_get_child_concepts(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        child_concept = ConceptFactory(parent=source)
        parent_concept.child_concepts.add(child_concept)

        serializer = ConceptVersionDetailSerializer(context=self.build_context('includeChildConcepts=true'))
        self.assertEqual(len(serializer.get_child_concepts(parent_concept)), 1)

        serializer = ConceptVersionDetailSerializer(context=self.build_context())
        self.assertIsNone(serializer.get_child_concepts(parent_concept))

    def test_concept_version_detail_serializer_get_parent_concepts(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        child_concept = ConceptFactory(parent=source)
        child_concept.parent_concepts.add(parent_concept)

        serializer = ConceptVersionDetailSerializer(context=self.build_context('includeParentConcepts=true'))
        self.assertEqual(len(serializer.get_parent_concepts(child_concept)), 1)

        serializer = ConceptVersionDetailSerializer(context=self.build_context())
        self.assertIsNone(serializer.get_parent_concepts(child_concept))

    def test_concept_children_serializer_get_children(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        child_concept = ConceptFactory(parent=source)
        parent_concept.child_concepts.add(child_concept)

        serializer = ConceptChildrenSerializer(context=self.build_context('includeChildConcepts=true'))
        self.assertEqual(serializer.get_children(parent_concept), parent_concept.child_concept_urls)

        serializer = ConceptChildrenSerializer(context=self.build_context())
        self.assertIsNone(serializer.get_children(parent_concept))

    def test_concept_parents_serializer_get_parents(self):
        source = OrganizationSourceFactory()
        parent_concept = ConceptFactory(parent=source)
        child_concept = ConceptFactory(parent=source)
        child_concept.parent_concepts.add(parent_concept)

        serializer = ConceptParentsSerializer(context=self.build_context('includeParentConcepts=true'))
        self.assertEqual(serializer.get_parents(child_concept), child_concept.parent_concept_urls)

        serializer = ConceptParentsSerializer(context=self.build_context())
        self.assertIsNone(serializer.get_parents(child_concept))


class OpenMRSConceptValidatorTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.create_lookup_concept_classes()

    def test_concept_class_is_valid_attribute_negative(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept = Concept.persist_new(
            {
                'mnemonic': 'concept1',
                'version': HEAD,
                'parent': source,
                'concept_class': 'XYZQWERT',
                'datatype': 'None',
                'names': [ConceptNameFactory.build(name='Grip', locale='es', locale_preferred=True)]
            }
        )

        self.assertEqual(concept.errors, {'concept_class': [OPENMRS_CONCEPT_CLASS]})

    def test_data_type_is_valid_attribute_negative(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept = Concept.persist_new(
            {
                'mnemonic': 'concept1',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'XYZWERRTR',
                'names': [ConceptNameFactory.build(name='Grip', locale='es', locale_preferred=True)]
            }
        )
        self.assertEqual(
            concept.errors,
            {'data_type': [OPENMRS_DATATYPE]}
        )

    def test_description_type_is_valid_attribute_negative(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept = Concept.persist_new(
            {
                'mnemonic': 'concept1',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [ConceptNameFactory.build(locale_preferred=True)],
                'descriptions': [ConceptDescriptionFactory.build(type='XYZWERRTR')]
            }
        )

        self.assertEqual(
            concept.errors,
            {'descriptions': [OPENMRS_DESCRIPTION_TYPE]}
        )

    def test_name_locale_is_valid_attribute_negative(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept = Concept.persist_new(
            {
                'mnemonic': 'concept1',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [ConceptNameFactory.build(locale_preferred=True, locale='FOOBAR')],
                'descriptions': [ConceptDescriptionFactory.build(locale_preferred=True, type='Definition')]
            }
        )

        self.assertEqual(
            concept.errors,
            {'names': [OPENMRS_NAME_LOCALE]}
        )

    def test_description_locale_is_valid_attribute_negative(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept = Concept.persist_new(
            {
                'mnemonic': 'concept1',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [ConceptNameFactory.build(locale_preferred=True)],
                'descriptions': [ConceptDescriptionFactory.build(locale_preferred=True, locale='FOOBAR')]
            }
        )
        self.assertEqual(
            concept.errors,
            {'descriptions': [OPENMRS_DESCRIPTION_TYPE]}
        )

    def test_concept_should_have_exactly_one_preferred_name_per_locale(self):
        name_en1 = ConceptNameFactory.build(name='PreferredName1', locale_preferred=True)
        name_en2 = ConceptNameFactory.build(name='PreferredName2', locale_preferred=True)
        name_tr = ConceptNameFactory.build(name='PreferredName3', locale="tr", locale_preferred=True)
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)

        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [name_en1, name_en2, name_tr]
            }
        )

        self.assertEqual(
            concept.errors,
            {
                'names': [
                    OPENMRS_MUST_HAVE_EXACTLY_ONE_PREFERRED_NAME + ': PreferredName2 (locale: en, preferred: yes)']
            }
        )

    def test_concepts_should_have_unique_fully_specified_name_per_locale(self):
        name_fully_specified1 = ConceptNameFactory.build(name='FullySpecifiedName1')

        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)
        concept1_data = {
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c1', 'parent': source,
            'names': [name_fully_specified1]
        }
        concept2_data = {
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'c2', 'parent': source,
            'names': [name_fully_specified1]
        }
        concept1 = Concept.persist_new(concept1_data)
        concept2 = Concept.persist_new(concept2_data)

        self.assertEqual(concept1.errors, {})
        self.assertEqual(
            concept2.errors,
            {
                'names': [OPENMRS_FULLY_SPECIFIED_NAME_UNIQUE_PER_SOURCE_LOCALE +
                          ': FullySpecifiedName1 (locale: en, preferred: no)' +
                          f', conflicts with {source.mnemonic}:c1']
            }
        )

    def test_duplicate_fully_specified_name_should_not_fail_when_existing_name_is_retired(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept1 = Concept.persist_new(
            {
                'mnemonic': 'c1',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(
                        name='FullySpecifiedName1', locale='en', locale_preferred=True,
                        type='Fully Specified', retired=True
                    ),
                    ConceptNameFactory.build(
                        name='FullySpecifiedName2', locale='en', locale_preferred=False,
                        type='Fully Specified'
                    ),
                ]
            }
        )
        concept2 = Concept.persist_new(
            {
                'mnemonic': 'c2',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(
                        name='FullySpecifiedName1', locale='en', locale_preferred=False, type='Fully Specified'
                    ),
                ]
            }
        )

        self.assertEqual(concept1.errors, {})
        self.assertTrue(concept1.id is not None)
        self.assertTrue(
            concept1.names.filter(name='FullySpecifiedName1', retired=True).exists()
        )
        self.assertEqual(concept2.errors, {})
        self.assertTrue(concept2.id is not None)

    def test_duplicate_fully_specified_name_per_source_should_fail_case_insensitively_even_with_null_typed_name(self):
        """Regression for #2794: duplicate FSNs must be rejected case-insensitively even with NULL-typed names."""
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept1 = Concept.persist_new(
            {
                'mnemonic': 'cerebral-malaria-existing',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(
                        name='Cerebral malaria', locale='en', locale_preferred=True, type='Fully Specified'
                    ),
                    ConceptNameFactory.build(
                        name='Unrelated synonym with NULL type', locale='en', locale_preferred=False, type=None
                    ),
                ]
            }
        )
        concept2 = Concept.persist_new(
            {
                'mnemonic': 'cerebral-malaria-duplicate',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(
                        name='cerebral malaria', locale='en', locale_preferred=True, type='Fully Specified'
                    ),
                ]
            }
        )

        self.assertEqual(concept1.errors, {})
        self.assertEqual(
            concept2.errors,
            {
                'names': [OPENMRS_FULLY_SPECIFIED_NAME_UNIQUE_PER_SOURCE_LOCALE +
                          ': cerebral malaria (locale: en, preferred: yes)' +
                          f', conflicts with {source.mnemonic}:cerebral-malaria-existing']
            }
        )

    def test_duplicate_fully_specified_name_per_source_should_fail_accent_insensitively(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        def build_concept(mnemonic, name, locale='en'):
            return Concept.persist_new(
                {
                    'mnemonic': mnemonic,
                    'version': HEAD,
                    'parent': source,
                    'concept_class': 'Diagnosis',
                    'datatype': 'None',
                    'names': [
                        ConceptNameFactory.build(
                            name=name, locale=locale, locale_preferred=True, type='Fully Specified'
                        ),
                    ]
                }
            )

        concept1 = build_concept('cafe-existing', 'Café')
        self.assertEqual(concept1.errors, {})

        for mnemonic, name in [('cafe-lower', 'cafe'), ('cafe-upper', 'CAFE'), ('cafe-upper-accent', 'CAFÉ')]:
            concept = build_concept(mnemonic, name)
            self.assertEqual(
                concept.errors,
                {
                    'names': [OPENMRS_FULLY_SPECIFIED_NAME_UNIQUE_PER_SOURCE_LOCALE +
                              f': {name} (locale: en, preferred: yes), conflicts with {source.mnemonic}:cafe-existing']
                }
            )
            self.assertIsNone(concept.id)

        concept_fr = build_concept('cafe-fr', 'cafe', 'fr')
        self.assertEqual(concept_fr.errors, {})
        self.assertIsNotNone(concept_fr.id)

    def test_duplicate_preferred_name_per_source_should_fail_accent_insensitively(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)
        concept1 = Concept.persist_new(
            {
                'mnemonic': 'concept1',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(
                        name='Déjà vu', locale='en', locale_preferred=True, type='Fully Specified'
                    ),
                ]
            }
        )
        concept2 = Concept.persist_new(
            {
                'mnemonic': 'concept2',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(
                        name='deja vu', locale='en', locale_preferred=True, type='None'
                    ),
                    ConceptNameFactory.build(
                        name='any name', locale='en', locale_preferred=False, type='Fully Specified'
                    ),
                ]
            }
        )

        self.assertEqual(concept1.errors, {})
        self.assertEqual(
            concept2.errors,
            {
                'names': [OPENMRS_PREFERRED_NAME_UNIQUE_PER_SOURCE_LOCALE +
                          f': deja vu (locale: en, preferred: yes), conflicts with {source.mnemonic}:concept1']
            }
        )

    def test_at_least_one_fully_specified_name_per_concept_negative(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(name='Fully Specified Name 1', locale='tr', type='Short'),
                    ConceptNameFactory.build(name='Fully Specified Name 2', locale='en', type='Short')
                ]
            }
        )
        self.assertEqual(
            concept.errors,
            {'names': [OPENMRS_AT_LEAST_ONE_FULLY_SPECIFIED_NAME]}
        )

    def test_duplicate_preferred_name_per_source_should_fail(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)
        concept1 = Concept.persist_new(
            {
                'mnemonic': 'concept1',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(
                        name='Concept Non Unique Preferred Name', locale='en',
                        locale_preferred=True, type='Fully Specified'
                    ),
                ]
            }
        )
        concept2 = Concept.persist_new(
            {
                'mnemonic': 'concept2',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(
                        name='Concept Non Unique Preferred Name', locale='en', locale_preferred=True, type='None'
                    ),
                    ConceptNameFactory.build(
                        name='any name', locale='en', locale_preferred=False, type='Fully Specified'
                    ),
                ]
            }
        )

        self.assertEqual(concept1.errors, {})
        self.assertEqual(
            concept2.errors,
            {
                'names': [OPENMRS_PREFERRED_NAME_UNIQUE_PER_SOURCE_LOCALE +
                          ': Concept Non Unique Preferred Name (locale: en, preferred: yes)' +
                          f', conflicts with {source.mnemonic}:concept1']
            }
        )

    def test_unique_preferred_name_per_locale_within_concept_negative(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept = Concept.persist_new(
            {
                'mnemonic': 'concept1',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(
                        name='Concept Non Unique Preferred Name', locale='es',
                        locale_preferred=True, type='FULLY_SPECIFIED'
                    ),
                    ConceptNameFactory.build(
                        name='Concept Non Unique Preferred Name', locale='es',
                        locale_preferred=True, type='FULLY_SPECIFIED'
                    ),
                ]
            }
        )

        self.assertEqual(
            concept.errors,
            {'names': ['A concept may not have more than one preferred name (per locale): '
                       'Concept Non Unique Preferred Name (locale: es, preferred: yes)']}
        )

    def test_a_preferred_name_can_not_be_a_short_name(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(name="ShortName", locale_preferred=True, type="Short", locale='fr'),
                    ConceptNameFactory.build(name='Fully Specified Name'),
                ]
            }
        )
        self.assertEqual(
            concept.errors,
            {
                'names': [OPENMRS_SHORT_NAME_CANNOT_BE_PREFERRED + ': ShortName (locale: fr, preferred: yes)']
            }
        )

    def test_a_preferred_name_can_not_be_an_index_search_term(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)
        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(name="IndexTermName", locale_preferred=True, type=INDEX_TERM),
                    ConceptNameFactory.build(name='Fully Specified Name'),
                ]
            }
        )
        self.assertEqual(
            concept.errors,
            {
                'names': [OPENMRS_SHORT_NAME_CANNOT_BE_PREFERRED + ': IndexTermName (locale: en, preferred: yes)']
            }
        )

    def test_a_name_can_be_equal_to_a_short_name(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(name="aName", type=SHORT),
                    ConceptNameFactory.build(name='aName'),
                ]
            }
        )

        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)

    def test_a_name_should_be_unique(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(name="aName"),
                    ConceptNameFactory.build(name='aName'),
                ]
            }
        )
        self.assertEqual(
            concept.errors,
            {
                'names': [OPENMRS_NAMES_EXCEPT_SHORT_MUST_BE_UNIQUE]
            }
        )

    def test_only_one_fully_specified_name_per_locale(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(name="fully specified name1", locale='en'),
                    ConceptNameFactory.build(name='fully specified name2', locale='en'),
                    ConceptNameFactory.build(name='fully specified name3', locale='fr'),
                ]
            }
        )
        self.assertEqual(
            concept.errors,
            {
                'names': [OPENMRS_ONE_FULLY_SPECIFIED_NAME_PER_LOCALE +
                          ': fully specified name2 (locale: en, preferred: no)']
            }
        )

    def test_no_more_than_one_short_name_per_locale(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(name="fully specified name1", locale='en', type='Short'),
                    ConceptNameFactory.build(name='fully specified name2', locale='en', type='Short'),
                    ConceptNameFactory.build(name='fully specified name3', locale='fr'),
                ]
            }
        )
        self.assertEqual(
            concept.errors,
            {
                'names': [OPENMRS_NO_MORE_THAN_ONE_SHORT_NAME_PER_LOCALE +
                          ': fully specified name2 (locale: en, preferred: no)']
            }
        )

    def test_locale_preferred_name_uniqueness_doesnt_apply_to_shorts(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)

        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(name="mg", locale='en', locale_preferred=True),
                    ConceptNameFactory.build(name='mg', locale='en', type='Short'),
                ]
            }
        )
        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)

    def test_external_id_length(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept = Concept.persist_new({
            'mnemonic': 'concept',
            'version': HEAD,
            'parent': source,
            'external_id': '1' * 37,
            'concept_class': 'Diagnosis',
            'datatype': 'None',
            'names': [
                ConceptNameFactory.build(name="mg", locale='en', locale_preferred=True)
            ]
        })
        self.assertEqual(concept.errors, {'external_id': ['Concept External ID cannot be more than 36 characters.']})
        self.assertIsNone(concept.id)

        concept = Concept.persist_new({
            'mnemonic': 'concept',
            'version': HEAD,
            'parent': source,
            'external_id': '1' * 36,
            'concept_class': 'Diagnosis',
            'datatype': 'None',
            'names': [
                ConceptNameFactory.build(name="mg", locale='en', locale_preferred=True),
            ]
        })
        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept.id)

        concept1 = Concept.persist_new({
            'mnemonic': 'concept1',
            'version': HEAD,
            'parent': source,
            'external_id': '1' * 10,
            'concept_class': 'Diagnosis',
            'datatype': 'None',
            'names': [
                ConceptNameFactory.build(name="mg1", locale='en', locale_preferred=True),
            ]
        })
        self.assertEqual(concept.errors, {})
        self.assertIsNotNone(concept1.id)

    def test_names_external_id_length(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept = Concept.persist_new({
            'mnemonic': 'concept',
            'version': HEAD,
            'parent': source,
            'external_id': '1' * 36,
            'concept_class': 'Diagnosis',
            'datatype': 'None',
            'names': [
                ConceptNameFactory.build(name="mg", locale='en', locale_preferred=True, external_id='2' * 37),
            ]
        })
        self.assertEqual(
            concept.errors,
            {
                "names": ["Concept name's External ID cannot be more than 36 characters.: "
                          "mg (locale: en, preferred: yes)"],
            }
        )
        self.assertIsNone(concept.id)

    def test_description_external_id_length(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        concept = Concept.persist_new(
            {
                'mnemonic': 'concept',
                'version': HEAD,
                'parent': source,
                'external_id': '1' * 36,
                'concept_class': 'Diagnosis',
                'datatype': 'None',
                'names': [
                    ConceptNameFactory.build(name="mg", locale='en', locale_preferred=True, external_id='2' * 36),
                ],
                'descriptions': [
                    ConceptDescriptionFactory.build(name="mg", locale='en', external_id='2' * 37),
                ]
            }
        )
        self.assertEqual(
            concept.errors,
            {
                "descriptions": ["Concept description's External ID cannot be more than 36 characters.: "
                                 "mg (locale: ""en, preferred: no)"],
            }
        )
        self.assertIsNone(concept.id)


class ValidatorSpecifierTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.create_lookup_concept_classes()

    def test_specifier_should_initialize_openmrs_validator_with_reference_values(self):
        source = OrganizationSourceFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, version=HEAD)
        expected_reference_values = {
            'DescriptionTypes': ['None', 'FULLY_SPECIFIED', 'Definition'],
            'Datatypes': ['None', 'N/A', 'Numeric', 'Coded', 'Text'],
            'Classes': ['Diagnosis', 'Drug', 'Test', 'Procedure'],
            'Locales': ['en', 'es', 'fr', 'tr', 'Abkhazian', 'English'],
            'NameTypes': ['FULLY_SPECIFIED', 'Fully Specified', 'Short', 'SHORT', 'INDEX_TERM', 'Index Term', 'None']}

        validator = ValidatorSpecifier().with_validation_schema(
            OPENMRS_VALIDATION_SCHEMA
        ).with_repo(source).with_reference_values().get()

        actual_reference_values = validator.reference_values

        self.assertEqual(sorted(expected_reference_values['Datatypes']), sorted(actual_reference_values['Datatypes']))
        self.assertEqual(sorted(expected_reference_values['Classes']), sorted(actual_reference_values['Classes']))
        self.assertEqual(sorted(expected_reference_values['Locales']), sorted(actual_reference_values['Locales']))
        self.assertEqual(sorted(expected_reference_values['NameTypes']), sorted(actual_reference_values['NameTypes']))
        self.assertEqual(
            sorted(expected_reference_values['DescriptionTypes']), sorted(actual_reference_values['DescriptionTypes'])
        )
