import datetime
import importlib
import json
import os
import random
import tempfile
import threading
from datetime import timedelta
from io import StringIO

from celery_once import AlreadyQueued
from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.management import call_command, CommandError
from django.http import QueryDict
from django.test import override_settings, tag
from django.test.utils import CaptureQueriesContext
from django.db import OperationalError, IntegrityError, connection, transaction, models
from django.db.models import F
from django.utils import timezone
from mock import patch, Mock, call, PropertyMock
from mock.mock import ANY
from pydash import find
from rest_framework import status
from rest_framework.response import Response

from core.collections.constants import SOURCE_TO_CONCEPTS, SOURCE_MAPPINGS, TRANSFORM_TO_RESOURCE_VERSIONS, \
    TRANSFORM_TO_EXTENSIONAL, \
    EXPANSION_LOCKED_REPO_VERSION_TOGGLE, RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE, REFERENCE_FOUND_NOTHING, \
    REFERENCE_SEARCH_OPTIONS_TOGGLE, EXPANSION_FHIR_RULES_TOGGLE, \
    REFERENCE_VERSION_NOT_HELD, REFERENCE_EXCLUDED_BY_PARAMETERS, VERSION_EXPANSION_LOCK, VERSION_EXPANSION_LATEST, \
    REFERENCE_VALUESET_NOT_FOUND, REFERENCE_VALUESET_NOT_EXPANDED, REFERENCE_ALREADY_EXISTS, \
    REFERENCE_FILTER_NOT_APPLIED
from core.collections.dry_runs import ExpansionDryRun
from core.collections.evaluation import ExpansionEvaluation
from core.collections.documents import CollectionDocument
from core.collections.models import CollectionReference, Collection, Expansion, CascadeReleases
from core.collections.models import ExpansionParameters, ExpansionSystemParameter, default_expansion_parameters
from core.collections.parsers import CollectionReferenceExpressionStringParser, \
    CollectionReferenceSourceAllExpressionParser, CollectionReferenceOldStyleToExpandedStructureParser, \
    CollectionReferenceParser
from core.collections.serializers import CollectionVersionListSerializer, CollectionCreateSerializer, \
    CollectionDetailSerializer, CollectionVersionDetailSerializer, CollectionReferenceSerializer, \
    CollectionSummaryFieldDistributionSerializer, CollectionListSerializer
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory, UserCollectionFactory, \
    parameters_from_head, build_with_lock
from core.collections.utils import is_mapping, is_concept, is_version_specified, \
    get_concept_by_expression
from core.common.constants import OPENMRS_VALIDATION_SCHEMA, ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW, \
    RETIRED_ACCESS_TYPE_EDIT, HEAD, SUPER_ADMIN_USER_ID, ALL
from core.common.tasks import add_references, seed_children_to_new_version, seed_children_to_expansion, \
    delete_collection, export_collection, collection_version_compare, index_expansion_concepts, index_expansion_mappings
from core.common.tasks import update_collection_active_concepts_count
from core.common.tasks import update_collection_active_mappings_count
from core.common.tasks import update_source_active_concepts_count, update_source_active_mappings_count, \
    update_active_count
from core.common.search import CustomESSearch
from core.common.exceptions import BatchIndexingError
from core.common.tests import OCLTestCase, OCLAPITestCase, OCLAPITransactionTestCase
from core.common.utils import to_owner_uri, get_falsy_values, drop_version, get_export_key_pattern, \
    to_snake_case, es_to_pks, encode_string
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept, HierarchicalConcepts
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory, release_with_a_link_to_an_older_row
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.repos.models import VersionChangelog
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.tasks.models import Task, AsyncTask, QueueOnceCustomTask
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.url_registry.factories import GlobalURLRegistryFactory, OrganizationURLRegistryFactory
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory


def serialization_cause():
    cause = Exception('could not serialize access')
    cause.pgcode = '40001'
    return cause


class CollectionTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.maxDiff = None

    def test_canonical_url_field(self):
        collection = OrganizationCollectionFactory.build()
        for uri in [
            'https://coll.com', 'http://coll.com', 'ws:coll.com', 'mailto:foo@bar.com', 'tox:skyzohkey@ricin.im',
            'tox:DFB4958A86122ACF81BB852DBC767DB8A3A7281A8EDBC83121B30C294E295869121B298FEEA2',
            'urn:oid:2.16.840.1.113883.6.238', 'telnet://192.0.2.16:80/', 'localhost:9000',
            'news:comp.infosystems.www.servers.unix', 'ldap://[2001:db8::7]/c=GB?objectClass?on',
            'ftp://ftp.is.co.za/rfc/rfc1808.txt', 'urn:oasis:names:specification:docbook:dtd:xml:4.1.2',
            '123.432.12.19:9000'
        ]:
            collection.canonical_url = uri
            collection.full_clean()

        for uri in [
            'foobar', 'foobar.com', '123.432.12.19'
        ]:
            collection.canonical_url = uri
            with self.assertRaises(ValidationError) as ex:
                collection.full_clean()
            self.assertEqual(ex.exception.message_dict, {'canonical_url': ['Enter a valid URI.']})

    def test_resource_version_type(self):
        self.assertEqual(Collection().resource_version_type, 'Collection Version')

    def test_resource_type(self):
        self.assertEqual(Collection().resource_type, 'Collection')

    def test_get_search_document(self):
        self.assertEqual(Collection.get_search_document(), CollectionDocument)

    def test_collection(self):
        self.assertEqual(Collection(mnemonic='coll').collection, 'coll')
        self.assertEqual(Collection().collection, '')

    def test_is_versioned(self):
        self.assertTrue(Collection().is_versioned)

    @patch('core.common.models.delete_s3_objects', Mock())
    @patch('core.collections.models.Collection.clear_cache')
    def test_delete_head_clears_cache_for_all_versions(self, clear_cache_mock):
        head = OrganizationCollectionFactory()
        OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=head.organization, version='v1')
        OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=head.organization, version='v2')

        head.delete(force=True)

        # once for HEAD itself (post_delete_actions) and once each for v1 and v2
        self.assertEqual(clear_cache_mock.call_count, 3)

    @patch('core.common.models.delete_s3_objects', Mock())
    @patch('core.common.models.batch_index_resources')
    def test_deleting_a_collection_indexes_its_former_members_again(self, batch_index_resources_mock):
        """OpenConceptLab/ocl_online#740: their documents would keep the deleted version's name and URLs."""
        source = OrganizationSourceFactory()
        in_head, in_v1, in_v1_other = [ConceptFactory(parent=source) for _ in range(3)]
        mapping = MappingFactory(parent=source)
        head = OrganizationCollectionFactory()
        v1 = OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=head.organization, version='v1')
        ExpansionFactory(collection_version=head).concepts.add(in_head)
        expansion = ExpansionFactory(collection_version=v1)
        expansion.concepts.add(in_v1, in_v1.get_latest_version())
        expansion.mappings.add(mapping)
        ExpansionFactory(collection_version=v1).concepts.add(in_v1_other)  # v1's other expansion

        with self.captureOnCommitCallbacks(execute=True):
            v1.delete(force=True)
            batch_index_resources_mock.assert_not_called()  # the rows still belong to v1 until the delete commits

        self.assertEqual(batch_index_resources_mock.call_args_list, [
            call('concept', {'id__in': sorted({in_v1.id, in_v1.get_latest_version().id, in_v1_other.id})}),
            call('mapping', {'id__in': [mapping.id]}),
        ])

        # the API's delete takes HEAD and every version left, with their expansions
        batch_index_resources_mock.reset_mock()
        v2 = OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=head.organization, version='v2')
        ExpansionFactory(collection_version=v2).mappings.add(mapping)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(delete_collection(head.id))

        self.assertFalse(Collection.objects.filter(mnemonic=head.mnemonic, organization=head.organization).exists())
        self.assertEqual(batch_index_resources_mock.call_args_list, [
            call('concept', {'id__in': [in_head.id]}), call('mapping', {'id__in': [mapping.id]})])

        # a failure after the rows are deleted (here, queueing the export cleanup) still reindexes the members
        batch_index_resources_mock.reset_mock()
        head = OrganizationCollectionFactory()
        ExpansionFactory(collection_version=head).concepts.add(in_head)
        with patch('core.common.models.delete_s3_objects', Mock(apply_async=Mock(side_effect=ConnectionError))), \
                self.assertRaises(ConnectionError), self.captureOnCommitCallbacks(execute=True):
            head.delete(force=True)
        batch_index_resources_mock.assert_called_once_with('concept', {'id__in': [in_head.id]})

    @patch('core.common.models.batch_index_resources')
    def test_deleting_an_expansion_indexes_its_former_members_again(self, batch_index_resources_mock):
        """Their documents would keep the deleted expansion's name and URL."""
        source = OrganizationSourceFactory()
        concept, kept = ConceptFactory(parent=source), ConceptFactory(parent=source)
        mapping = MappingFactory(parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.add(concept, concept.get_latest_version())
        expansion.mappings.add(mapping)
        ExpansionFactory(collection_version=collection).concepts.add(kept)  # the version's other expansion stays

        with self.captureOnCommitCallbacks(execute=True):
            expansion.delete()
            batch_index_resources_mock.assert_not_called()  # the rows still belong to it until the delete commits

        self.assertFalse(Expansion.objects.filter(id=expansion.id).exists())
        self.assertEqual(batch_index_resources_mock.call_args_list, [
            call('concept', {'id__in': sorted({concept.id, concept.get_latest_version().id})}),
            call('mapping', {'id__in': [mapping.id]}),
        ])

        # a rolled back delete reindexes nothing
        batch_index_resources_mock.reset_mock()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.add(concept)
        expansion_id = expansion.id  # the delete clears it on the instance, rolled back or not
        with self.captureOnCommitCallbacks(execute=True), self.assertRaises(IntegrityError), transaction.atomic():
            expansion.delete()
            raise IntegrityError()
        self.assertTrue(Expansion.objects.filter(id=expansion_id).exists())
        batch_index_resources_mock.assert_not_called()

    @patch('core.common.models.delete_s3_objects', Mock())
    @patch('core.common.models.batch_index_resources')
    def test_deleting_an_organization_indexes_its_collections_former_members_again(self, batch_index_resources_mock):
        """Organization.delete deletes every collection row in one transaction, so the reindex follows its commit."""
        concept = ConceptFactory()  # another owner's, which outlives the organization
        org = OrganizationFactory()
        head = OrganizationCollectionFactory(organization=org)
        v1 = OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=org, version='v1')
        ExpansionFactory(collection_version=head).concepts.add(concept)
        ExpansionFactory(collection_version=v1).concepts.add(concept.get_latest_version())

        with self.captureOnCommitCallbacks(execute=True):
            org.delete()
            batch_index_resources_mock.assert_not_called()

        self.assertEqual(
            {id_ for call_args in batch_index_resources_mock.call_args_list for id_ in call_args[0][1]['id__in']},
            {concept.id, concept.get_latest_version().id})
        self.assertEqual({call_args[0][0] for call_args in batch_index_resources_mock.call_args_list}, {'concept'})

    @patch('core.common.models.batch_index_resources')
    def test_soft_deleting_an_expansion_indexes_its_members_again_without_it(self, batch_index_resources_mock):
        """Their documents leave out an inactive expansion, so they drop it once indexed again."""
        concept, mapping = ConceptFactory(), MappingFactory()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.add(concept)
        expansion.mappings.add(mapping)
        self.assertEqual(ConceptDocument().prepare(concept)['expansion_url'], [expansion.uri])
        self.assertEqual(MappingDocument().prepare(mapping)['expansion_url'], [expansion.uri])

        with self.captureOnCommitCallbacks(execute=True):
            expansion.soft_delete()
            batch_index_resources_mock.assert_not_called()

        self.assertEqual(batch_index_resources_mock.call_args_list, [
            call('concept', {'id__in': [concept.id]}), call('mapping', {'id__in': [mapping.id]})])
        concept_document, mapping_document = ConceptDocument().prepare(concept), MappingDocument().prepare(mapping)
        for document in (concept_document, mapping_document):
            for field in ('expansion', 'expansion_url', 'collection', 'collection_url', 'collection_version'):
                self.assertEqual(document[field], [], field)

        # a second soft delete changes nothing; an undelete gives them it back
        batch_index_resources_mock.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            expansion.soft_delete()
        batch_index_resources_mock.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            expansion.undelete()
        self.assertEqual(batch_index_resources_mock.call_args_list, [
            call('concept', {'id__in': [concept.id]}), call('mapping', {'id__in': [mapping.id]})])
        self.assertEqual(ConceptDocument().prepare(concept)['expansion_url'], [expansion.uri])

    @patch('core.common.models.BatchIndexRun.refresh', Mock())
    @patch('core.common.models.BatchIndexRun.bulk')
    def test_indexing_an_expansion_after_its_soft_delete_commits_writes_none_of_its_tags(self, bulk_mock):
        """Its index tasks, queued before the delete, would append its tags back to its members' documents."""
        sent = []
        bulk_mock.side_effect = lambda doc, actions, parallel: sent.extend(actions)
        concept, mapping = ConceptFactory(), MappingFactory()
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        expansion.concepts.add(concept)
        expansion.mappings.add(mapping)
        loaded = Expansion.objects.get(id=expansion.id)  # as a task already running holds it

        with override_settings(TEST_MODE=False):
            loaded.batch_index(loaded.concepts.all(), ConceptDocument)
            self.assertEqual([action['_id'] for action in sent], [concept.id])  # active: its tags are written
            sent.clear()

            with self.captureOnCommitCallbacks(execute=True), \
                    patch('core.common.models.batch_index_resources'):
                expansion.soft_delete()

            with patch.object(Expansion, 'batch_index') as batch_index_mock:
                index_expansion_concepts(expansion.id)
                index_expansion_mappings(expansion.id)
            batch_index_mock.assert_not_called()  # a task that starts now skips it

            with self.captureOnCommitCallbacks() as callbacks:
                loaded.batch_index(loaded.concepts.all(), ConceptDocument)
                loaded.batch_index(loaded.mappings.all(), MappingDocument)
        self.assertEqual(sent, [])  # one that loaded it before writes no batch after
        self.assertEqual(callbacks, [])  # and, having written nothing, queues no repair

    @patch('core.common.models.BatchIndexRun.refresh', Mock())
    @patch('core.common.models.batch_index_resources')
    @patch('core.common.models.BatchIndexRun.bulk')
    def test_an_expansion_batch_whose_bulk_call_fails_after_its_delete_still_queues_a_repair(
            self, bulk_mock, batch_index_resources_mock):
        """Some of its appends may have landed before the failure"""
        concept = ConceptFactory()
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        expansion.concepts.add(concept)

        def fail_after_the_delete(_, actions, __):
            list(actions)
            with self.captureOnCommitCallbacks(execute=True):
                Expansion.objects.get(id=expansion.id).soft_delete()
            raise ConnectionError('bulk failed partway')

        bulk_mock.side_effect = fail_after_the_delete
        batch_index_resources_mock.name = 'core.common.tasks.batch_index_resources'
        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks() as callbacks, \
                self.assertRaises(BatchIndexingError):
            Expansion.objects.get(id=expansion.id).batch_index(expansion.concepts.all(), ConceptDocument)

        self.assertEqual(len(callbacks), 2)  # the soft delete's own reindex, then the repair
        batch_index_resources_mock.apply_async.reset_mock()
        with override_settings(TEST_MODE=False):
            callbacks[-1]()
        batch_index_resources_mock.apply_async.assert_called_once_with(
            ['concept', {'id__in': [concept.id]}], task_id=ANY, queue='indexing', persist_args=True)

    @patch('core.common.models.batch_index_resources')
    def test_hard_deleting_a_user_indexes_its_collections_former_members_again(self, batch_index_resources_mock):
        """The cascade from the user skips Collection.delete and Expansion.delete, so the user's delete reindexes."""
        concept, mapping = ConceptFactory(), MappingFactory()  # another owner's, which outlive the user
        user = UserProfileFactory()
        head = UserCollectionFactory(user=user)
        v1 = UserCollectionFactory(mnemonic=head.mnemonic, user=user, version='v1')
        ExpansionFactory(collection_version=head).concepts.add(concept)
        expansion = ExpansionFactory(collection_version=v1)
        expansion.concepts.add(concept.get_latest_version())
        expansion.mappings.add(mapping)
        ExpansionFactory(collection_version=OrganizationCollectionFactory()).concepts.add(ConceptFactory())  # not its

        with self.captureOnCommitCallbacks(execute=True):
            user.delete()
            batch_index_resources_mock.assert_not_called()

        self.assertFalse(Expansion.objects.filter(id=expansion.id).exists())
        self.assertEqual(batch_index_resources_mock.call_args_list, [
            call('concept', {'id__in': sorted({concept.id, concept.get_latest_version().id})}),
            call('mapping', {'id__in': [mapping.id]}),
        ])

        # queued, the Tasks belong to the super admin, as the user is gone
        batch_index_resources_mock.name = 'core.common.tasks.batch_index_resources'
        user = UserProfileFactory()
        ExpansionFactory(collection_version=UserCollectionFactory(user=user)).concepts.add(concept)
        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks(execute=True):
            user.delete()
        args = ['concept', {'id__in': [concept.id]}]
        batch_index_resources_mock.apply_async.assert_called_once_with(
            args, task_id=ANY, queue='indexing', persist_args=True)
        task = Task.objects.get(id=batch_index_resources_mock.apply_async.call_args.kwargs['task_id'])
        self.assertEqual(task.created_by_id, SUPER_ADMIN_USER_ID)

    @patch('core.common.models.delete_s3_objects')
    def test_delete_head_clears_export_and_external_export_s3_objects_for_all_versions(
            self, delete_s3_objects_mock
    ):
        from core.repos.models import RepoExternalExport
        head = OrganizationCollectionFactory()
        v1 = OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=head.organization, version='v1')
        v2 = OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=head.organization, version='v2')
        RepoExternalExport.objects.create(resource=v1, key='ext1', file_path='v1/external/report.zip')
        RepoExternalExport.objects.create(resource=v2, key='ext2', file_path='v2/external/report.zip')

        expected_paths = sorted([
            head.get_version_export_path(suffix=None),
            v1.get_version_export_path(suffix=None),
            v2.get_version_export_path(suffix=None),
            head.get_legacy_version_export_path(suffix=None),
            v1.get_legacy_version_export_path(suffix=None),
            v2.get_legacy_version_export_path(suffix=None),
            'v1/external/report.zip',
            'v2/external/report.zip',
        ])

        head.delete(force=True, sync=True)

        called_paths = sorted(call.args[0] for call in delete_s3_objects_mock.call_args_list)
        self.assertEqual(called_paths, expected_paths)

    @patch('core.common.models.delete_s3_objects')
    def test_delete_version_clears_its_exports_with_and_without_its_default_expansion(self, delete_s3_objects_mock):
        head = OrganizationCollectionFactory()
        v1 = OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=head.organization, version='v1')
        bare = [  # where an export made before it had an expansion went
            v1.get_version_export_path(suffix=None), v1.get_legacy_version_export_path(suffix=None)]
        v1.expansion_uri = ExpansionFactory(collection_version=v1).uri
        v1.save()
        expanded = [v1.get_version_export_path(suffix=None), v1.get_legacy_version_export_path(suffix=None)]
        self.assertFalse(set(expanded) & set(bare))

        v1.delete(force=True, sync=True)

        for prefix in bare + expanded:
            delete_s3_objects_mock.assert_any_call(prefix, get_export_key_pattern(prefix))

    @patch('core.common.models.delete_s3_objects')
    def test_delete_head_clears_an_old_format_export_prefix_only_its_versions_build(self, delete_s3_objects_mock):
        """Version a with expansion b and version a_b build the same old prefix; deleting HEAD deletes both."""
        head = OrganizationCollectionFactory()
        versions = {}
        for version, expansion in (('a', 'b'), ('a_b', 'c')):
            versions[version] = OrganizationCollectionFactory(
                mnemonic=head.mnemonic, organization=head.organization, version=version)
            versions[version].expansion_uri = ExpansionFactory(
                collection_version=versions[version], mnemonic=expansion).uri
            versions[version].save()
        shared = versions['a'].get_legacy_version_export_path(suffix=None)
        self.assertEqual(shared, versions['a_b'].get_legacy_version_export_path(suffix=None, with_expansion=False))
        self.assertFalse(versions['a'].owns_legacy_export_path())

        head.delete(force=True, sync=True)

        delete_s3_objects_mock.assert_any_call(shared, get_export_key_pattern(shared))

    @patch('core.common.models.delete_s3_objects')
    def test_delete_version_leaves_an_old_format_export_prefix_another_version_builds(self, delete_s3_objects_mock):
        """The old format has no repo type: source C v1 builds collection C v1's old prefix without its expansion."""
        head = OrganizationCollectionFactory()
        v1 = OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=head.organization, version='v1')
        OrganizationSourceFactory(mnemonic=head.mnemonic, organization=head.organization, version='v1')
        shared = v1.get_legacy_version_export_path(suffix=None)
        v1.expansion_uri = ExpansionFactory(collection_version=v1).uri
        v1.save()
        own = [v1.get_version_export_path(suffix=None), v1.get_legacy_version_export_path(suffix=None),
               v1.get_version_export_path(suffix=None, with_expansion=False)]
        self.assertNotIn(shared, own)

        v1.delete(force=True, sync=True)

        called = [call_args.args[0] for call_args in delete_s3_objects_mock.call_args_list]
        self.assertNotIn(shared, called)
        self.assertLessEqual(set(own), set(called))

    def test_add_expressions(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()

        self.assertEqual(collection.expansion.concepts.count(), 0)
        self.assertEqual(collection.references.count(), 0)
        self.assertEqual(collection.active_concepts, None)

        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, sources=[source])
        collection.add_expressions({'expressions': [concept.uri]}, collection.created_by)
        collection.refresh_from_db()

        self.assertEqual(collection.expansion.concepts.count(), 1)
        self.assertEqual(collection.references.count(), 1)
        self.assertEqual(collection.references.first().expression, concept.uri)
        self.assertEqual(collection.expansion.concepts.first().id, concept.id)
        self.assertEqual(collection.active_concepts, 1)
        self.assertEqual(concept.references.count(), 1)

        _, errors = collection.add_expressions({'concepts': [concept.uri]}, collection.created_by)
        self.assertEqual(
            errors, {
                concept.uri: {
                    concept.uri: {
                        'errors': [{
                            'description': 'Concept or Mapping reference name must be unique in a collection.',
                            'conflicting_references': [collection.references.first().uri]
                        }]
                    }
                }
            }
        )
        collection.refresh_from_db()
        self.assertEqual(collection.expansion.concepts.count(), 1)
        self.assertEqual(collection.references.count(), 1)
        self.assertEqual(collection.active_concepts, 1)
        self.assertEqual(concept.references.count(), 1)

    def test_add_expressions_unexpected_error_is_json_serializable(self):
        collection = OrganizationCollectionFactory()
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, sources=[source])

        with patch.object(
                CollectionReference, 'save',
                side_effect=AttributeError("'NoneType' object has no attribute 'foo'")
        ):
            _, errors = collection.add_expressions({'expressions': [concept.uri]}, collection.created_by)

        self.assertEqual(errors, {concept.uri: "'NoneType' object has no attribute 'foo'"})

    def test_add_expressions_selects_only_the_resource_whose_id_is_also_a_route(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        source = OrganizationSourceFactory()
        concepts = {code: ConceptFactory(parent=source, mnemonic=code, sources=[source])
                    for code in ('indexes', 'lookup', 'other')}
        mappings = {code: MappingFactory(parent=source, mnemonic=code) for code in ('indexes', 'other')}

        _, errors = collection.add_expressions(
            {'expressions': [f'{source.uri}concepts/indexes/', f'{source.uri}mappings/indexes/']},
            collection.created_by)

        self.assertEqual(errors, {})
        self.assertEqual(list(expansion.concepts.all()), [concepts['indexes']])
        self.assertEqual(list(expansion.mappings.all()), [mappings['indexes']])

        _, errors = collection.add_expressions(
            {'expressions': [f'{source.uri}concepts/', f'{source.uri}mappings/']}, collection.created_by)
        self.assertEqual(errors, {})
        _, errors = collection.add_expressions(
            {'expressions': [f'{source.uri}concepts/lookup/', f'{source.uri}mappings/indexes/'], 'exclude': True},
            collection.created_by)

        self.assertEqual(errors, {})
        self.assertEqual(
            set(expansion.concepts.values_list('mnemonic', flat=True)), {'indexes', 'other'})
        self.assertEqual(list(expansion.mappings.all()), [mappings['other']])

    def test_add_expressions_openmrs_schema(self):
        collection = OrganizationCollectionFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()

        self.assertEqual(collection.expansion.concepts.count(), 0)
        self.assertEqual(collection.references.count(), 0)

        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, sources=[source])
        concept_expression = concept.uri

        collection.add_expressions({'expressions': [concept_expression]}, collection.created_by)

        self.assertEqual(collection.references.count(), 1)
        self.assertEqual(collection.references.first().expression, concept.uri)
        self.assertEqual(collection.expansion.concepts.count(), 1)
        self.assertEqual(collection.expansion.concepts.first(), concept)

        concept2 = ConceptFactory(parent=source, sources=[source])
        collection.add_expressions({'expressions': [concept2.uri]}, collection.created_by)

        self.assertEqual(collection.expansion.concepts.count(), 2)
        self.assertEqual(collection.references.count(), 2)

    @patch('core.collections.models.batch_index_resources')
    def test_delete_references(self, batch_index_resources_mock):
        batch_index_resources_mock.apply_async = Mock()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)
        collection.add_expressions({'expressions': [concept1.uri, concept2.uri, mapping.uri]}, collection.created_by)

        self.assertEqual(collection.expansion.concepts.count(), 2)
        self.assertEqual(collection.expansion.mappings.count(), 1)
        self.assertEqual(collection.references.count(), 3)

        with self.captureOnCommitCallbacks(execute=True):
            collection.delete_references(
                [concept2.get_latest_version().uri, concept2.uri, mapping.get_latest_version().uri, mapping.uri])

        self.assertEqual(collection.expansion.concepts.count(), 1)
        self.assertEqual(collection.expansion.mappings.count(), 0)
        self.assertEqual(collection.references.count(), 1)
        self.assertEqual(collection.expansion.concepts.first().uri, concept1.uri)
        self.assertEqual(collection.references.first().expression, concept1.uri)
        batch_index_resources_mock.apply_async.assert_called()

    def collection_with_counted_members(self):
        """A collection with two concepts and a mapping referenced, counted as its expansion holds them"""
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)
        collection.add_expressions({'expressions': [concept1.uri, concept2.uri, mapping.uri]}, collection.created_by)
        collection.refresh_from_db()
        self.assertEqual((collection.active_concepts, collection.active_mappings), (2, 1))
        return collection, concept1, concept2, mapping

    def assert_counts(self, collection, concepts, mappings):
        """Stored counts, as saved, are the expansion's"""
        collection = Collection.objects.get(id=collection.id)
        self.assertEqual(collection.expansion.concepts.count(), concepts)
        self.assertEqual(collection.expansion.mappings.count(), mappings)
        self.assertEqual((collection.active_concepts, collection.active_mappings), (concepts, mappings))

    @patch('core.collections.models.batch_index_resources', Mock())
    def test_delete_references_by_expression_recounts(self):
        collection, _, concept2, mapping = self.collection_with_counted_members()

        with self.captureOnCommitCallbacks(execute=True):
            collection.delete_references([concept2.uri, mapping.uri])

        self.assert_counts(collection, 1, 0)

    @patch('core.collections.models.batch_index_resources', Mock())
    def test_remove_references_by_id_recounts(self):
        collection, concept1, _, _ = self.collection_with_counted_members()

        with self.captureOnCommitCallbacks(execute=True):
            collection.remove_references(collection.references.filter(expression=concept1.uri))

        self.assert_counts(collection, 1, 1)

    @patch('core.collections.models.batch_index_resources', Mock())
    def test_delete_all_references_recounts(self):
        collection, _, _, _ = self.collection_with_counted_members()

        with self.captureOnCommitCallbacks(execute=True):
            collection.delete_references(ALL)

        self.assert_counts(collection, 0, 0)

    def test_remove_references_of_nothing_does_not_recount(self):
        collection, _, _, _ = self.collection_with_counted_members()

        with patch.object(Collection, 'update_children_counts') as update_children_counts_mock:
            collection.remove_references(collection.references.none())

        update_children_counts_mock.assert_not_called()

    @patch('core.collections.models.batch_index_resources', Mock())
    def test_hard_deleting_a_concept_recounts_the_collections_holding_it(self):
        collection, _, concept2, _ = self.collection_with_counted_members()

        with self.captureOnCommitCallbacks(execute=True):
            concept2.delete()

        self.assert_counts(collection, 1, 1)

    @patch('core.collections.models.batch_index_resources', Mock())
    def test_hard_deleting_a_mapping_recounts_the_collections_holding_it(self):
        collection, _, _, mapping = self.collection_with_counted_members()

        with self.captureOnCommitCallbacks(execute=True):
            mapping.delete()

        self.assert_counts(collection, 2, 0)

    def test_hard_deleting_a_member_of_a_non_default_expansion_does_not_recount(self):
        collection = OrganizationCollectionFactory()
        collection.expansion_uri = ExpansionFactory(collection_version=collection).uri
        collection.save()
        concept = ConceptFactory()
        ExpansionFactory(collection_version=collection).concepts.add(concept)

        with patch.object(Collection, 'update_concepts_count') as update_concepts_count_mock, \
                self.captureOnCommitCallbacks(execute=True):
            concept.delete()

        update_concepts_count_mock.assert_not_called()

    @patch('core.collections.models.batch_index_resources', Mock())
    def test_hard_delete_recounts_a_version_whose_default_became_the_expansion_holding_it_before_the_delete(self):
        concept = ConceptFactory()
        collection = OrganizationCollectionFactory()
        collection.expansion_uri = ExpansionFactory(collection_version=collection).uri
        collection.save()
        holder = ExpansionFactory(collection_version=collection)
        holder.concepts.add(concept)
        Collection.objects.filter(id=collection.id).update(active_concepts=1)
        before_members_delete = Expansion.before_members_delete

        def switch_after_the_lookup(resource_type, member_ids):
            after_delete = before_members_delete(resource_type, member_ids)
            Collection.objects.filter(id=collection.id).update(expansion_uri=holder.uri)
            return after_delete

        with patch.object(Expansion, 'before_members_delete', side_effect=switch_after_the_lookup), \
                self.captureOnCommitCallbacks(execute=True):
            concept.delete()

        collection.refresh_from_db()
        self.assertEqual(collection.expansion.id, holder.id)
        self.assertEqual(collection.expansion.concepts.count(), 0)
        self.assertEqual(collection.active_concepts, 0)

    def test_seed_references(self):
        collection1 = OrganizationCollectionFactory()
        expansion1 = ExpansionFactory(collection_version=collection1)
        collection1.expansion_uri = expansion1.uri
        collection1.save()
        collection2 = OrganizationCollectionFactory(
            version='v1', mnemonic=collection1.mnemonic, organization=collection1.organization
        )
        expansion2 = ExpansionFactory(collection_version=collection2)
        collection2.expansion_uri = expansion2.uri
        collection2.save()

        self.assertTrue(collection1.is_head)
        self.assertFalse(collection2.is_head)

        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, sources=[source])
        concept_expression = concept.uri

        collection1.add_expressions({'expressions': [concept_expression]}, collection1.created_by)

        self.assertEqual(collection1.references.count(), 1)
        self.assertEqual(collection2.references.count(), 0)

        collection2.seed_references()

        self.assertEqual(collection1.references.count(), 1)
        self.assertEqual(collection2.references.count(), 1)
        self.assertEqual(collection1.references.first().expression, collection2.references.first().expression)
        self.assertNotEqual(collection1.references.first().id, collection2.references.first().id)

    def test_seed_references_copies_head_last_resolved_at(self):
        head = OrganizationCollectionFactory()
        version = OrganizationCollectionFactory(version='v1', mnemonic=head.mnemonic, organization=head.organization)
        resolved_at = timezone.now() - timedelta(days=3)
        resolved = CollectionReference(
            expression='/orgs/a/sources/a/concepts/c1/', collection=head, last_resolved_at=resolved_at)
        resolved.save()
        unresolved = CollectionReference(
            expression='/orgs/missing/sources/missing/concepts/c1/', collection=head, last_resolved_at=None)
        unresolved.save()

        version.seed_references()

        self.assertEqual(
            dict(version.references.values_list('expression', 'last_resolved_at')),
            {resolved.expression: resolved_at, unresolved.expression: None})

    def test_validate_reference_already_exists(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        ch_locale = ConceptNameFactory.build(locale_preferred=True, locale='ch')
        en_locale = ConceptNameFactory.build(locale_preferred=True, locale='en')
        concept = ConceptFactory(names=[ch_locale, en_locale])
        reference = CollectionReference(expression=concept.uri, collection=collection)
        reference.save()

        self.assertEqual(collection.references.count(), 1)

        errors = collection.validate(reference)

        self.assertEqual(
            errors,
            {
                concept.uri: {
                    'errors': [{
                        'description': 'Concept or Mapping reference name must be unique in a collection.',
                        'conflicting_references': [reference.uri]
                    }]
                }
            }
        )

    def test_validate_openmrs_schema_duplicate_locale_type(self):
        ch_locale = ConceptNameFactory.build(locale_preferred=True, locale='ch')
        en_locale = ConceptNameFactory.build(locale_preferred=True, locale='en')
        concept1 = ConceptFactory(names=[ch_locale, en_locale])
        collection = OrganizationCollectionFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(concept1)
        concept1_reference = CollectionReference(
            expression=concept1.uri, collection=collection, system=concept1.parent.uri, version='HEAD')
        concept1_reference.evaluate()
        concept1_reference.save()

        duplicate_ch_locale = ConceptNameFactory.build(name=ch_locale.name, locale_preferred=True, locale='ch')
        duplicate_en_locale = ConceptNameFactory.build(name=en_locale.name, locale_preferred=True, locale='en')
        concept2 = ConceptFactory(names=[duplicate_ch_locale, duplicate_en_locale])
        concept2_reference = CollectionReference(
            expression=concept2.uri, collection=collection, system=concept2.parent.uri, version='HEAD')

        self.assertEqual(
            collection.validate(concept2_reference),
            {
                concept2.uri: {
                    'errors': [
                        {
                            'description': 'Concept fully specified name must be unique for same collection and '
                                           'locale.',
                            'conflicting_concept_url': concept1.uri,
                            'conflicting_concept_id': concept1.mnemonic,
                            'conflicting_concept_name': concept1.display_name,
                            'conflicting_name_url': f"{concept1.uri}names/{en_locale.id}/",
                            'conflicting_name': en_locale.name,
                            'conflicting_references': [concept1_reference.uri]
                        },
                        {
                            'description': 'Concept fully specified name must be unique for same collection and '
                                           'locale.',
                            'conflicting_concept_url': concept1.uri,
                            'conflicting_concept_id': concept1.mnemonic,
                            'conflicting_concept_name': concept1.display_name,
                            'conflicting_name_url': f"{concept1.uri}names/{ch_locale.id}/",
                            'conflicting_name': ch_locale.name,
                            'conflicting_references': [concept1_reference.uri]
                        },
                        {
                            'description': 'Concept preferred name must be unique for same collection and locale.',
                            'conflicting_concept_url': concept1.uri,
                            'conflicting_concept_id': concept1.mnemonic,
                            'conflicting_concept_name': concept1.display_name,
                            'conflicting_name_url': f"{concept1.uri}names/{en_locale.id}/",
                            'conflicting_name': en_locale.name,
                            'conflicting_references': [concept1_reference.uri]
                        },
                        {
                            'description': 'Concept preferred name must be unique for same collection and locale.',
                            'conflicting_concept_url': concept1.uri,
                            'conflicting_concept_id': concept1.mnemonic,
                            'conflicting_concept_name': concept1.display_name,
                            'conflicting_name_url': f"{concept1.uri}names/{ch_locale.id}/",
                            'conflicting_name': ch_locale.name,
                            'conflicting_references': [concept1_reference.uri]
                        },
                    ]
                }
            }
        )

    def test_validate_openmrs_schema_matching_name_locale(self):
        ch_locale = ConceptNameFactory.build(locale_preferred=False, locale='ch')
        concept1 = ConceptFactory(names=[ch_locale])
        collection = OrganizationCollectionFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        collection.expansion.concepts.add(concept1)
        concept1_reference = CollectionReference(
            expression=concept1.uri, collection=collection, system=concept1.parent.uri, version='HEAD')
        concept1_reference.evaluate()
        concept1_reference.save()

        en_locale1 = ConceptNameFactory.build(locale='en', locale_preferred=False, name='name')
        en_locale2 = ConceptNameFactory.build(locale='en', locale_preferred=True, name='name')
        concept2 = ConceptFactory(names=[en_locale1, en_locale2])
        concept2_reference = CollectionReference(
            expression=concept2.uri, collection=collection, system=concept2.parent.uri, version='HEAD')

        self.assertEqual(
            collection.validate(concept2_reference),
            {
                concept2.uri: {
                    'errors': [
                        {
                            'description': 'Concept fully specified name must be unique for same collection and '
                                           'locale.',
                            'conflicting_concept_url': concept2.uri,
                            'conflicting_concept_id': concept2.mnemonic,
                            'conflicting_concept_name': 'name',
                            'conflicting_name_url': f'{concept2.uri}names/{en_locale1.id}/',
                            'conflicting_name': 'name',
                            'conflicting_references': []
                        }
                    ]
                }
            }
        )

    def test_parent_id(self):
        self.assertIsNone(Collection().parent_id)
        self.assertEqual(Collection(user_id=1).parent_id, 1)
        self.assertEqual(Collection(organization_id=1).parent_id, 1)

    def test_last_concept_update(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        self.assertIsNone(collection.last_concept_update)
        concept = ConceptFactory()
        collection.expansion.concepts.add(concept)
        self.assertEqual(collection.last_concept_update, concept.updated_at)

    def test_last_mapping_update(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        self.assertIsNone(collection.last_mapping_update)
        mapping = MappingFactory()
        collection.expansion.mappings.add(mapping)
        self.assertEqual(collection.last_mapping_update, mapping.updated_at)

    def test_last_child_update(self):
        collection = OrganizationCollectionFactory()
        self.assertEqual(collection.last_child_update, collection.updated_at)

        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        self.assertEqual(collection.last_child_update, collection.updated_at)

        mapping = MappingFactory()
        collection.expansion.mappings.add(mapping)
        self.assertEqual(collection.last_child_update, mapping.updated_at)

        concept = ConceptFactory()
        collection.expansion.concepts.add(concept)
        self.assertEqual(collection.last_child_update, concept.updated_at)

    def test_get_cascaded_mapping_uris_from_concept_expressions(self):
        concept1 = ConceptFactory()
        concept2 = ConceptFactory(parent=concept1.parent)
        mapping1 = MappingFactory(
            from_concept=concept1, to_concept=concept2, parent=concept1.parent)
        mapping2 = MappingFactory(from_concept=concept1)
        mapping3 = MappingFactory(to_concept=concept2, parent=concept1.parent)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.mappings.set([mapping1, mapping2, mapping3])

        expressions = [concept1.get_latest_version().url, concept2.get_latest_version().url]

        self.assertEqual(collection.get_cascaded_mapping_uris_from_concept_expressions(expressions), [])

        collection.expansion_uri = expansion.url
        collection.save()

        self.assertEqual(
            sorted(collection.get_cascaded_mapping_uris_from_concept_expressions(expressions)),
            sorted([mapping1.url, mapping2.url])
        )

    def test_references_distribution(self):
        collection = OrganizationCollectionFactory()
        reference1 = CollectionReference(expression='/foo/concepts/', collection=collection, reference_type='concepts')
        reference2 = CollectionReference(expression='/foo/mappings', collection=collection, reference_type='mappings')
        reference3 = CollectionReference(
            expression='/bar/concepts', collection=collection, reference_type='mappings', include=False)
        reference1.save()
        reference2.save()
        reference3.save()

        self.assertEqual(collection.references.count(), 3)

        distribution = collection.references_distribution

        self.assertEqual(distribution, {'concepts': 1, 'mappings': 2, 'include': 2, 'exclude': 1, 'total': 3})

    def test_referenced_sources_distribution(self):
        self.maxDiff = None
        collection = OrganizationCollectionFactory()
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        source2_v1 = OrganizationSourceFactory(mnemonic=source2.mnemonic, version='v1', organization=source2.parent)
        concept1 = ConceptFactory(parent=source1)
        concept2 = ConceptFactory(parent=source2)
        concept3 = ConceptFactory(parent=source2)
        mapping = MappingFactory(parent=source2)
        concept2_latest_version = concept2.get_latest_version()
        concept2_latest_version.sources.add(source2_v1)
        reference1 = CollectionReference(
            expression=concept1.uri, collection=collection, system=source1.uri, code=concept1.mnemonic
        )
        reference2 = CollectionReference(
            expression=concept2_latest_version.uri, collection=collection, system=source2_v1.uri,
            code=concept2.mnemonic, resource_version=concept2_latest_version.version
        )
        reference3 = CollectionReference(
            expression=concept3.uri, collection=collection, system=source2.uri,
            code=concept3.mnemonic
        )
        reference4 = CollectionReference(
            expression=mapping.uri, collection=collection, system=source2.uri, reference_type='mappings'
        )
        reference1.clean()
        reference1.save()
        reference2.clean()
        reference2.save()
        reference3.clean()
        reference3.save()
        reference4.clean()
        reference4.save()

        distribution = collection.referenced_sources_distribution

        self.assertCountEqual(
            distribution,
            [{
                 'id': 'HEAD',
                 'version': 'HEAD',
                 'version_url': source1.uri,
                 'type': 'Source Version',
                 'short_code': source1.mnemonic,
                 'released': False,
                 'description': ANY,
                 'name': ANY,
                 'distribution': {
                     'include_reference': True,
                     'concepts': 1,
                     'mappings': 0,
                     'references': 1
                 }
             }, {
                 'id': 'v1',
                 'version': 'v1',
                 'version_url': source2_v1.uri,
                 'type': 'Source Version',
                 'short_code': source2.mnemonic,
                 'released': False,
                 'description': ANY,
                 'name': ANY,
                 'distribution': {
                     'include_reference': True,
                     'concepts': 1,
                     'mappings': 0,
                     'references': 1
                 }
             }, {
                'id': 'HEAD',
                'version': 'HEAD',
                'version_url': source2.uri,
                'type': 'Source Version',
                'short_code': source2.mnemonic,
                'released': False,
                'description': ANY,
                'name': ANY,
                'distribution': {
                    'include_reference': True,
                    'concepts': 1,
                    'mappings': 1,
                    'references': 2
                }
            }]
        )

    def test_referenced_collections_distribution(self):  # pylint: disable=too-many-locals
        self.maxDiff = None
        collection = OrganizationCollectionFactory()
        collection2 = OrganizationCollectionFactory()
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory()
        source2_v1 = OrganizationSourceFactory(mnemonic=source2.mnemonic, version='v1', organization=source2.parent)
        concept1 = ConceptFactory(parent=source1)
        concept2 = ConceptFactory(parent=source2)
        concept3 = ConceptFactory(parent=source2)
        mapping = MappingFactory(parent=source2)
        concept2_latest_version = concept2.get_latest_version()
        concept2_latest_version.sources.add(source2_v1)
        reference1 = CollectionReference(
            expression=concept1.uri, collection=collection, system=source1.uri, code=concept1.mnemonic
        )
        reference2 = CollectionReference(
            expression=concept2_latest_version.uri, collection=collection, system=source2_v1.uri,
            code=concept2.mnemonic, resource_version=concept2_latest_version.version
        )
        reference3 = CollectionReference(
            expression=concept3.uri, collection=collection, system=source2.uri,
            code=concept3.mnemonic
        )
        reference4 = CollectionReference(
            expression=mapping.uri, collection=collection, system=source2.uri, reference_type='mappings'
        )
        reference1.clean()
        reference1.save()
        reference2.clean()
        reference2.save()
        reference3.clean()
        reference3.save()
        reference4.clean()
        reference4.save()

        reference5 = CollectionReference(
            expression=collection.uri, collection=collection2, valueset=[collection.uri], reference_type='concepts'
        )
        reference6 = CollectionReference(
            expression=collection.uri, collection=collection2, valueset=[collection.uri], reference_type='mappings'
        )
        reference5.clean()
        reference5.save()
        reference6.clean()
        reference6.save()

        distribution = collection2.referenced_collections_distribution

        self.assertCountEqual(
            distribution,
            [{
                 'id': 'HEAD',
                 'version': 'HEAD',
                 'version_url': collection.uri,
                 'type': 'Collection Version',
                 'short_code': collection.mnemonic,
                 'released': False,
                 'autoexpand': True,
                 'description': ANY,
                 'name': ANY,
                 'distribution': {
                     'include_reference': True,
                     'concepts': 0,  # no expansion
                     'mappings': 0,
                     'references': 2
                 }
             }]
        )

    def test_save_triggers_resolve_url_registry_entries_when_canonical_url_dirty(self):
        from core.url_registry.models import URLRegistry  # pylint: disable=import-outside-toplevel
        collection = OrganizationCollectionFactory(canonical_url='http://old.canonical.url')
        URLRegistry.objects.create(url='http://foo-registry.com', repo=collection, is_active=True)

        with patch('core.common.models.resolve_url_registry_entries') as resolve_mock, \
                self.captureOnCommitCallbacks(execute=True):
            collection.canonical_url = 'http://new.canonical.url'
            collection.save()

        resolve_mock.apply_async.assert_called_once_with(
            (collection.id, collection.resource_type), queue='default', permanent=False
        )

    def test_validate_openmrs_schema_no_concepts_resolved_returns_none(self):
        collection = OrganizationCollectionFactory(custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()

        reference = CollectionReference(expression='/concepts/', collection=collection, reference_type='concepts')

        self.assertIsNone(collection.validate(reference))

    def test_get_brief_serializer(self):
        from core.collections.serializers import (  # pylint: disable=import-outside-toplevel
            CollectionVersionMinimalSerializer, CollectionMinimalSerializer)
        head_collection = OrganizationCollectionFactory()
        version_collection = OrganizationCollectionFactory(
            organization=head_collection.organization, mnemonic=head_collection.mnemonic, version='v1')

        self.assertEqual(head_collection.get_brief_serializer(), CollectionMinimalSerializer)
        self.assertEqual(version_collection.get_brief_serializer(), CollectionVersionMinimalSerializer)

    def test_get_resource_facet_filters(self):
        collection = OrganizationCollectionFactory(version='v1')
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        collection.expansion_uri = expansion.uri
        collection.save()

        filters = collection._get_resource_facet_filters()  # pylint: disable=protected-access

        self.assertEqual(
            filters,
            {
                'collection': collection.mnemonic,
                'collection_owner_url': to_owner_uri(collection.uri),
                'expansion': 'e1',
                'retired': False,
                'collection_version': 'v1',
            }
        )

        filters = collection._get_resource_facet_filters({'retired': True})  # pylint: disable=protected-access
        self.assertTrue(filters['retired'])

    def test_get_tasks(self):
        collection_v0 = OrganizationCollectionFactory(version='v0')
        collection = OrganizationCollectionFactory(
            organization=collection_v0.organization, mnemonic=collection_v0.mnemonic, version='v1')
        expansion = ExpansionFactory(collection_version=collection)
        if expansion.id == collection.id:  # apart, so a lookup by the version's id can't find the build
            expansion = ExpansionFactory(collection_version=collection)
        self.assertNotEqual(expansion.id, collection.id)
        collection.expansion_uri = expansion.uri
        collection.save()

        self.assertIsNone(collection.get_export_task())
        self.assertIsNone(collection.get_index_concepts_task())
        self.assertIsNone(collection.get_index_mappings_task())
        self.assertIsNone(collection.get_seed_new_version_task())
        self.assertIsNone(collection.get_changelog_task())
        self.assertEqual(
            collection.get_tasks(),
            {
                'seeded_concepts': None, 'seeded_mappings': None,
                'indexed_concepts': None, 'indexed_mappings': None, 'exported': None,
                'changelog': None,
            }
        )

        export_task = Task.objects.create(
            id='task-export', name='core.common.tasks.export_collection', args=[collection.id],
            created_by=collection.created_by
        )
        index_concepts_task = Task.objects.create(
            id='task-index-concepts', name='core.collections.models.index_expansion_concepts',
            args=[expansion.id], created_by=collection.created_by
        )
        index_mappings_task = Task.objects.create(
            id='task-index-mappings', name='core.collections.models.index_expansion_mappings',
            args=[expansion.id], created_by=collection.created_by
        )
        seed_task = Task.objects.create(
            id='task-seed', name='core.collections.models.seed_children_to_expansion',
            args=[expansion.id, True], created_by=collection.created_by
        )
        # another expansion's build, whose id is the version's
        Task.objects.create(
            id='task-other-seed', name='core.collections.models.seed_children_to_expansion',
            args=[collection.id, True], created_by=collection.created_by
        )
        changelog_task = Task.objects.create(
            id='task-changelog', name='core.common.tasks.collection_version_compare',
            args=[collection_v0.uri, collection.uri, True, 4, 'json', True], created_by=collection.created_by
        )

        self.assertEqual(collection.get_export_task().id, export_task.id)
        self.assertEqual(collection.get_index_concepts_task().id, index_concepts_task.id)
        self.assertEqual(collection.get_index_mappings_task().id, index_mappings_task.id)
        self.assertEqual(collection.get_seed_new_version_task().id, seed_task.id)
        self.assertEqual(collection.get_changelog_task().id, changelog_task.id)

        tasks = collection.get_tasks()
        self.assertEqual(tasks['exported'].id, export_task.id)
        self.assertEqual(tasks['indexed_concepts'].id, index_concepts_task.id)
        self.assertEqual(tasks['indexed_mappings'].id, index_mappings_task.id)
        self.assertEqual(tasks['seeded_concepts'].id, seed_task.id)
        self.assertEqual(tasks['seeded_mappings'].id, seed_task.id)
        self.assertEqual(tasks['changelog'].id, changelog_task.id)

    def test_persist_new_version_does_not_copy_export_time_from_head(self):
        collection = OrganizationCollectionFactory(
            version='HEAD', extras={'foo': 'bar', '__export_time': '693.04'})

        version1 = OrganizationCollectionFactory.build(
            name='version1', version='v1', mnemonic=collection.mnemonic, organization=collection.organization
        )
        Collection.persist_new_version(version1, collection.created_by)

        version1.refresh_from_db()
        self.assertEqual(version1.extras, {'foo': 'bar'})

        collection.refresh_from_db()
        self.assertEqual(collection.extras, {'foo': 'bar', '__export_time': '693.04'})


    def test_persist_new_version_with_invalid_mnemonic_chars_in_version(self):
        collection = OrganizationCollectionFactory(version='HEAD', autoexpand_head=True, autoexpand=True)

        version1 = OrganizationCollectionFactory.build(
            name='version1', version='seemr Cv1', mnemonic=collection.mnemonic,
            organization=collection.organization, autoexpand=True
        )
        errors = Collection.persist_new_version(version1, collection.created_by)

        self.assertEqual(errors, {})
        version1.refresh_from_db()
        self.assertEqual(version1.expansions.count(), 1)
        self.assertEqual(version1.expansion.mnemonic, 'autoexpand-seemr-Cv1')
        self.assertTrue(version1.expansion.is_auto_generated)


def search_options_toggle(on=True):
    """REFERENCE_SEARCH_OPTIONS_TOGGLE on (or off) for a test or a block"""
    return patch.object(CollectionReference, 'is_search_options_on', staticmethod(lambda: on))


@tag('es')
class CollectionReferenceTest(OCLTestCase):
    def test_uri(self):
        org = OrganizationFactory(mnemonic='MyOrg')
        collection = OrganizationCollectionFactory(organization=org, mnemonic='MyCollection', version='HEAD')
        reference = CollectionReference(expression='/foo/bar', collection=collection)
        reference.save()
        self.assertEqual(reference.uri, f'/orgs/MyOrg/collections/MyCollection/references/{reference.id}/')

        collection_v1 = OrganizationCollectionFactory(organization=org, mnemonic='MyCollection', version='v1')
        reference = CollectionReference(expression='/foo/bar', collection=collection_v1)
        reference.save()
        self.assertEqual(reference.uri, f'/orgs/MyOrg/collections/MyCollection/v1/references/{reference.id}/')

    def test_invalid_expression(self):
        reference = CollectionReference(expression='', collection=OrganizationCollectionFactory())

        with self.assertRaises(ValidationError) as ex:
            reference.full_clean()

        self.assertEqual(
            ex.exception.message_dict,
            {'expression': ['This field cannot be blank.']}
        )

    def test_reference_type(self):
        reference = CollectionReference(expression='')
        self.assertEqual(reference.reference_type, 'concepts')

        reference = CollectionReference(expression=None)
        self.assertEqual(reference.reference_type, 'concepts')

        reference = CollectionReference(
            expression='/parent/parent-mnemonic/sources/source-mnemonic/concepts/concept-mnemonic/',
            reference_type=None
        )
        reference.clean()
        self.assertEqual(reference.reference_type, 'concepts')

        reference = CollectionReference(
            expression='/parent/parent-mnemonic/sources/source-mnemonic/concepts/concept-mnemonic/',
            reference_type='mappings'  # if you set wrong it stays as is
        )
        reference.clean()
        self.assertEqual(reference.reference_type, 'mappings')

        reference = CollectionReference(
            expression='/parent/parent-mnemonic/sources/source-mnemonic/mappings/mapping-mnemonic/',
            reference_type=None
        )
        reference.clean()
        self.assertEqual(reference.reference_type, 'mappings')

        reference = CollectionReference(
            expression='/parent/parent-mnemonic/sources/source-mnemonic/mappings/mapping-mnemonic/',
            reference_type='mappings'
        )
        reference.clean()
        self.assertEqual(reference.reference_type, 'mappings')

    def test_get_resolved_repo_versions_serialized(self):
        collection = OrganizationCollectionFactory()
        system = OrganizationSourceFactory()
        valueset = OrganizationCollectionFactory()

        system_reference = CollectionReference(
            expression=f'{system.uri}concepts/foo/', collection=collection, system=system.uri, version='HEAD'
        )
        valueset_reference = CollectionReference(
            expression=f'{valueset.uri}concepts/foo/', collection=collection, valueset=[valueset.uri]
        )
        combined_reference = CollectionReference(
            expression=f'{system.uri}concepts/foo/', collection=collection, system=system.uri,
            version='HEAD', valueset=[valueset.uri]
        )
        empty_reference = CollectionReference(expression='/concepts/foo/', collection=collection)

        system_data = system_reference.get_resolved_repo_versions_serialized()
        valueset_data = valueset_reference.get_resolved_repo_versions_serialized()
        combined_data = combined_reference.get_resolved_repo_versions_serialized()

        self.assertEqual([item['version_url'] for item in system_data], [system.uri])
        self.assertEqual([item['version_url'] for item in valueset_data], [valueset.uri])
        self.assertCountEqual([item['version_url'] for item in combined_data], [system.uri, valueset.uri])
        self.assertEqual(empty_reference.get_resolved_repo_versions_serialized(), [])

    def test_get_resolved_repo_versions_serialized_uses_cache(self):
        collection = OrganizationCollectionFactory()
        system = OrganizationSourceFactory()
        first_reference = CollectionReference(
            expression=f'{system.uri}concepts/foo/', collection=collection, system=system.uri, version='HEAD'
        )
        second_reference = CollectionReference(
            expression=f'{system.uri}concepts/bar/', collection=collection, system=system.uri, version='HEAD'
        )
        system_version_cache = {}

        with patch.object(Source, 'resolve_reference_expression', wraps=Source.resolve_reference_expression) as mock:
            first_reference.get_resolved_repo_versions_serialized(system_version_cache=system_version_cache)
            second_reference.get_resolved_repo_versions_serialized(system_version_cache=system_version_cache)

        self.assertEqual(mock.call_count, 1)

    @staticmethod
    def source_with_replaced_concept_version():
        """old: the concept version only v1 holds; new: its replacement, in HEAD and v2"""
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='c1')
        old = concept.get_latest_version()
        new = ConceptFactory(parent=source, mnemonic='c1', versioned_object=concept, version='new')
        old.sources.remove(source)
        v1 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        v2 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)
        old.sources.add(v1)
        new.sources.add(v2)
        return source, old, v1, v2

    @staticmethod
    def _resource_version_reference(source, concept_version, **kwargs):
        return CollectionReference(**{
            'expression': concept_version.uri, 'collection': OrganizationCollectionFactory(), 'system': source.uri,
            'code': concept_version.mnemonic, 'resource_version': concept_version.version, **kwargs})

    def test_resolve_system_version_to_release_with_resource_version(self):
        source, old, v1, _ = self.source_with_replaced_concept_version()
        reference = self._resource_version_reference(source, old)

        self.assertEqual(reference.resolve_system_version, v1)
        self.assertEqual(list(reference.get_concepts()[0]), [old])

    def test_resolve_system_version_to_latest_release_with_toggle_off(self):
        source, old, _, v2 = self.source_with_replaced_concept_version()
        reference = self._resource_version_reference(source, old)

        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=False):
            self.assertEqual(reference.resolve_system_version, v2)
            self.assertEqual(list(reference.get_concepts()[0]), [])

    def test_resolve_system_version_to_head_then_retired_or_unreleased(self):
        source, old, v1, _ = self.source_with_replaced_concept_version()
        old.sources.add(source)
        self.assertEqual(self._resource_version_reference(source, old).resolve_system_version, v1)

        old.sources.remove(v1)
        self.assertEqual(self._resource_version_reference(source, old).resolve_system_version, source)

        old.sources.set([v1])
        Source.objects.filter(id=v1.id).update(retired=True)
        self.assertEqual(self._resource_version_reference(source, old).resolve_system_version.id, v1.id)

        Source.objects.filter(id=v1.id).update(retired=False, released=False)
        self.assertEqual(self._resource_version_reference(source, old).resolve_system_version.id, v1.id)

    def test_resolve_system_version_keeps_a_repo_version_its_system_names_without_a_trailing_slash(self):
        source, old, _, v2 = self.source_with_replaced_concept_version()
        for system in (v2.uri, v2.uri.rstrip('/')):
            with self.subTest(system=system):
                reference = self._resource_version_reference(source, old, system=system)
                self.assertFalse(reference.can_resolve_to_repo_version_with_resource_version)
                self.assertEqual(reference.resolve_system_version.id, v2.id)

    def test_resolve_system_version_without_any_version_holding_resource_version(self):
        source, old, v1, v2 = self.source_with_replaced_concept_version()
        old.sources.remove(v1)

        self.assertEqual(self._resource_version_reference(source, old).resolve_system_version, v2)

    def test_resolve_system_version_keeps_named_repo_version(self):
        source, old, _, v2 = self.source_with_replaced_concept_version()

        self.assertEqual(self._resource_version_reference(source, old, version='v2').resolve_system_version, v2)
        self.assertEqual(
            self._resource_version_reference(Source.objects.get(id=v2.id), old).resolve_system_version, v2)

    def test_find_repo_version_with_resource_version_prefers_locked_version(self):
        source, old, v1, v2 = self.source_with_replaced_concept_version()
        old.sources.add(v2)
        reference = self._resource_version_reference(source, old)

        self.assertEqual(reference.find_repo_version_with_resource_version(source), v2)
        self.assertEqual(reference.find_repo_version_with_resource_version(source, [v1]), v1)

    def test_resolve_system_version_to_expansion_locked_version(self):
        source, _, v1, v2 = self.source_with_replaced_concept_version()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.evaluated_source_versions.add(v1)

        def resolve(**kwargs):
            return CollectionReference(
                system=source.uri, collection=Collection.objects.get(id=collection.id), **kwargs
            ).resolve_system_version

        self.assertEqual(resolve(), v1)
        self.assertEqual(resolve(version='v2'), v2)
        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            self.assertEqual(resolve(), v2)

        expansion.evaluated_source_versions.set([source])
        self.assertEqual(resolve(), source)

    def test_get_repo_versions_holding_resource_versions_matches_lookup_per_reference(self):
        source, old, v1, v2 = self.source_with_replaced_concept_version()
        new = Concept.objects.get(versioned_object_id=old.versioned_object_id, version='new')
        old.sources.add(v2)
        mapping = MappingFactory(parent=source)
        mapping_version = mapping.get_latest_version()
        mapping_version.sources.add(v1)
        references = [
            self._resource_version_reference(source, old),
            self._resource_version_reference(source, new),
            self._resource_version_reference(source, old),
            CollectionReference(
                expression=mapping_version.uri, collection=OrganizationCollectionFactory(), system=source.uri,
                code=str(mapping.mnemonic), resource_version=mapping_version.version, reference_type='mappings'),
        ]
        references[2].resource_version = 'missing'

        holding_versions = CollectionReference.get_repo_versions_holding_resource_versions(references, source)

        self.assertEqual(holding_versions[references[0].resource_version_key], [v2, v1])
        self.assertEqual(holding_versions[references[3].resource_version_key], [v1, source])
        self.assertNotIn(references[2].resource_version_key, holding_versions)
        for reference in references:
            self.assertEqual(
                holding_versions.get(reference.resource_version_key, []),
                list(reference.get_repo_versions_with_resource_version(source)))
            self.assertEqual(
                reference.find_repo_version_with_resource_version(source, [v1], holding_versions),
                reference.find_repo_version_with_resource_version(source, [v1]))

    def test_get_resolved_repo_versions_serialized_from_expansion(self):
        source = OrganizationSourceFactory()
        v1 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        v2 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)
        collection = OrganizationCollectionFactory()
        reference = CollectionReference(
            expression=f'{source.uri}concepts/foo/', collection=collection, system=source.uri, code='foo')

        self.assertEqual([item['version_url'] for item in reference.get_resolved_repo_versions_serialized()], [v2.uri])

        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.evaluated_source_versions.add(v1)

        self.assertEqual([item['version_url'] for item in reference.get_resolved_repo_versions_serialized()], [v1.uri])

    def test_get_resolved_repo_versions_serialized_from_expansion_without_evaluated_versions(self):
        source, old, v1, v2 = self.source_with_replaced_concept_version()
        reference = self._resource_version_reference(source, old)
        versionless_reference = CollectionReference(
            expression=f'{source.uri}concepts/c1/', collection=reference.collection, system=source.uri, code='c1')
        expansion = ExpansionFactory(collection_version=reference.collection)
        reference.collection.expansion_uri = expansion.uri
        reference.collection.save()
        expansion.explicit_source_versions.add(v1, v2)

        self.assertEqual(
            [item['version_url'] for item in reference.get_resolved_repo_versions_serialized()], [v1.uri])
        self.assertCountEqual(
            [item['version_url'] for item in versionless_reference.get_resolved_repo_versions_serialized()],
            [v1.uri, v2.uri])

    @staticmethod
    def valueset_with_releases():
        valueset = OrganizationCollectionFactory()
        v1 = OrganizationCollectionFactory(
            mnemonic=valueset.mnemonic, organization=valueset.organization, version='v1', released=True)
        v2 = OrganizationCollectionFactory(
            mnemonic=valueset.mnemonic, organization=valueset.organization, version='v2', released=True)
        return valueset, v1, v2

    def test_get_resolved_repo_versions_serialized_reads_valueset_versions_from_expansion(self):
        valueset, v1, v2 = self.valueset_with_releases()
        collection = OrganizationCollectionFactory()
        reference = CollectionReference(expression=valueset.uri, collection=collection, valueset=[valueset.uri])

        def resolved(**caches):
            return [item['version_url'] for item in reference.get_resolved_repo_versions_serialized(**caches)]

        self.assertEqual(resolved(), [v2.uri])

        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.evaluated_collection_versions.add(v1)

        self.assertEqual(resolved(), [v1.uri])
        self.assertEqual(resolved(valueset_version_cache={}, expansion_cache={}), [v1.uri])

    def test_get_resolved_repo_versions_serialized_valueset_named_with_a_version_or_not_recorded(self):
        _, v1, v2 = self.valueset_with_releases()
        other, _, other_v2 = self.valueset_with_releases()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.evaluated_collection_versions.add(v1)
        named = CollectionReference(expression=v2.uri, collection=collection, valueset=[v2.uri])
        unrecorded = CollectionReference(expression=other.uri, collection=collection, valueset=[other.uri])

        for caches in ({}, {'valueset_version_cache': {}, 'expansion_cache': {}}):
            with self.subTest(caches=bool(caches)):
                self.assertEqual(
                    [item['version_url'] for item in named.get_resolved_repo_versions_serialized(**caches)], [v2.uri])
                self.assertEqual(
                    [item['version_url'] for item in unrecorded.get_resolved_repo_versions_serialized(**caches)],
                    [other_v2.uri])

    def test_get_resolved_repo_versions_serialized_valueset_without_a_version_ignores_explicit_versions(self):
        valueset, v1, v2 = self.valueset_with_releases()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.explicit_collection_versions.add(v1)
        reference = CollectionReference(expression=valueset.uri, collection=collection, valueset=[valueset.uri])

        with patch.object(
                CollectionReference, 'get_default_expansion', autospec=True,
                side_effect=CollectionReference.get_default_expansion) as expansion_mock:
            self.assertEqual(
                [item['version_url'] for item in reference.get_resolved_repo_versions_serialized()], [v2.uri])

        # sources and value sets share one expansion cache, so the default expansion is loaded once
        caches = [call.args[1] for call in expansion_mock.call_args_list]
        self.assertEqual(len(caches), 2)
        self.assertIs(caches[0], caches[1])
        self.assertEqual(caches[0], {collection.id: expansion})

    def test_reference_as_concept_version(self):
        collection = OrganizationCollectionFactory()
        concept = ConceptFactory()
        expression = concept.uri

        reference = CollectionReference(
            expression=expression, collection=collection, system=concept.parent.uri, version='HEAD')
        reference.full_clean()

        self.assertEqual(len(reference._concepts), 1)  # pylint: disable=protected-access
        self.assertTrue(isinstance(reference._concepts[0], Concept))  # pylint: disable=protected-access
        self.assertEqual(reference._concepts[0].id, concept.id)  # pylint: disable=protected-access

    def test_concept_filter_schema(self):
        ref = CollectionReference(expression='/concepts/', filter=None)
        ref.clean()
        ref = CollectionReference(expression='/concepts/', filter='')
        ref.clean()
        ref = CollectionReference(expression='/concepts/', filter=[])
        ref.clean()

        with self.assertRaises(ValidationError):
            ref = CollectionReference(expression='/concepts/', filter=[{}, {}])
            ref.clean()

        with self.assertRaises(ValidationError):
            ref = CollectionReference(expression='/concepts/', filter=[{'foo': 'bar'}])
            ref.clean()
        with self.assertRaises(ValidationError) as ex:
            ref = CollectionReference(expression='/concepts/', filter=[{'property': 'bar'}])
            ref.clean()
        self.assertEqual(ex.exception.message_dict, {'filter': ['Invalid filter schema.']})

        ref = CollectionReference(
            expression='/concepts/', filter=[{'property': 'concept_class', 'value': 'foobar', 'op': '='}])
        ref.clean()
        ref = CollectionReference(
            expression='/concepts/', filter=[{'property': 'external_id', 'value': 'foobar', 'op': 'in'}])
        ref.clean()

    def test_mapping_filter_schema(self):
        mapping = MappingFactory()
        MappingDocument().update([mapping])  # to create mappings index in ES

        ref = CollectionReference(expression='/mappings/', filter=None, reference_type='mappings')
        ref.clean()
        ref = CollectionReference(expression='/mappings/', filter='', reference_type='mappings')
        ref.clean()
        ref = CollectionReference(expression='/mappings/', filter=[], reference_type='mappings')
        ref.clean()

        with self.assertRaises(ValidationError):
            ref = CollectionReference(expression='/mappings/', filter=[{}, {}], reference_type='mappings')
            ref.clean()

        with self.assertRaises(ValidationError):
            ref = CollectionReference(expression='/mappings/', filter=[{'foo': 'bar'}], reference_type='mappings')
            ref.clean()
        with self.assertRaises(ValidationError) as ex:
            ref = CollectionReference(expression='/mappings/', filter=[{'property': 'bar'}], reference_type='mappings')
            ref.clean()

        self.assertEqual(ex.exception.message_dict, {'filter': ['Invalid filter schema.']})

        ref = CollectionReference(
            expression='/mappings/',
            reference_type='mappings',
            filter=[{'property': 'map_type', 'value': 'foobar', 'op': '='}])
        ref.clean()
        ref = CollectionReference(
            expression='/mappings/',
            reference_type='mappings',
            filter=[{'property': 'external_id', 'value': 'foobar', 'op': 'in'}])
        ref.clean()

    def test_get_concepts(self):  # pylint: disable=too-many-locals,too-many-statements
        source = OrganizationSourceFactory()
        source_v1 = OrganizationSourceFactory(organization=source.organization, mnemonic=source.mnemonic, version='v1')
        coll1 = OrganizationCollectionFactory()
        coll1_v1 = OrganizationCollectionFactory(organization=coll1.organization, mnemonic=coll1.mnemonic, version='v1')
        coll2 = OrganizationCollectionFactory()
        coll2_v1 = OrganizationCollectionFactory(organization=coll2.organization, mnemonic=coll2.mnemonic, version='v1')

        concept1 = ConceptFactory(parent=source)
        prev_latest_version = concept1.get_latest_version()
        prev_latest_version.is_latest_version = True
        prev_latest_version.save()
        Concept.create_new_version_for(concept1.clone(), {}, concept1.created_by)
        concept1_latest = concept1.get_latest_version()

        concept1.sources.add(source)
        concept1_latest.sources.add(source)
        prev_latest_version.sources.add(source_v1)
        expansion_coll1 = ExpansionFactory(collection_version=coll1)
        coll1.expansion_uri = expansion_coll1.uri
        coll1.save()
        expansion_coll1_v1 = ExpansionFactory(collection_version=coll1_v1)
        coll1_v1.expansion_uri = expansion_coll1_v1.uri
        coll1_v1.save()

        concept2 = ConceptFactory(parent=source)
        expansion_coll1_v1.concepts.add(concept1_latest)

        mapping1 = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)

        reference = CollectionReference(system=source.uri, created_by=source.created_by)
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 2)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))), sorted([concept1.id, concept2.id])
        )
        self.assertEqual(mappings.count(), 0)

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by, cascade={'method': 'sourcemappings'}
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 2)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))), sorted([concept1.id, concept2.id])
        )
        self.assertEqual(mappings.count(), 1)
        self.assertEqual(mappings.first().id, mapping1.id)

        reference = CollectionReference(
            system=source.uri,
            code=concept1.mnemonic,
            created_by=source.created_by,
            cascade={'method': 'sourcemappings'}
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 1)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))), sorted([concept1.id])
        )
        self.assertEqual(mappings.count(), 1)
        self.assertEqual(mappings.first().id, mapping1.id)

        reference = CollectionReference(
            system=source.uri,
            code=concept1.mnemonic,
            created_by=source.created_by,
            cascade={'method': 'sourcetoconcepts'}
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 2)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))), sorted([concept1.id, concept2.id])
        )
        self.assertEqual(mappings.count(), 1)
        self.assertEqual(mappings.first().id, mapping1.id)

        reference = CollectionReference(
            system=source.uri,
            code=concept1.mnemonic,
            created_by=source.created_by,
            cascade={'method': 'sourcetoconcepts'},
            transform='resourceVersions'
        )
        concepts, mappings = reference.get_concepts()
        concepts = concepts.distinct('id')
        self.assertEqual(concepts.count(), 2)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))),
            sorted([concept1_latest.id, concept2.get_latest_version().id])
        )
        self.assertEqual(mappings.count(), 1)
        self.assertEqual(mappings.first().id, mapping1.get_latest_version().id)

        reference = CollectionReference(
            system=source.uri,
            code=concept1.mnemonic,
            created_by=source.created_by,
            cascade={'method': 'sourcetoconcepts'},
            transform='extensional'
        )
        concepts, mappings = reference.get_concepts()
        concepts = concepts.distinct('id')
        self.assertEqual(concepts.count(), 2)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))),
            sorted([concept1_latest.versioned_object_id, concept2.versioned_object_id])
        )
        self.assertEqual(mappings.count(), 1)
        self.assertEqual(mappings.first().versioned_object_id, mapping1.versioned_object_id)

        reference = CollectionReference(
            system=source.uri,
            valueset=[coll1_v1.uri, coll2_v1.uri],
            created_by=source.created_by
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 0)
        self.assertEqual(mappings.count(), 0)

        reference = CollectionReference(
            system=source.uri,
            valueset=[coll1_v1.uri],
            created_by=source.created_by,
            transform='resourceversions'
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 1)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))), sorted([concept1_latest.id])
        )
        self.assertEqual(mappings.count(), 0)

        reference = CollectionReference(
            system=source.uri,
            valueset=[coll1_v1.uri],
            created_by=source.created_by,
            transform='extensional'
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 0)  # coll_v1 has latest version of concept1
        self.assertEqual(mappings.count(), 0)

        reference = CollectionReference(
            system=source.uri,
            created_by=source.created_by,
            code=concept1.mnemonic,
            transform='resourceversions'
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 1)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))), sorted([concept1_latest.id])
        )
        self.assertEqual(mappings.count(), 0)

        reference = CollectionReference(
            system=source.uri,
            created_by=source.created_by,
            code=concept1.mnemonic,
            transform='extensional'
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 1)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))), sorted([concept1_latest.versioned_object_id])
        )
        self.assertEqual(mappings.count(), 0)

        reference = CollectionReference(
            system=source.uri,
            created_by=source.created_by,
            code=concept1.mnemonic,
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 1)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))), sorted([concept1.id])
        )
        self.assertEqual(mappings.count(), 0)

        reference = CollectionReference(
            system=f"{source.uri}|v1",
            created_by=source.created_by,
            code=concept1.mnemonic,
            resource_version=prev_latest_version.version
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 1)
        self.assertEqual(
            sorted(list(concepts.values_list('id', flat=True))), sorted([prev_latest_version.id])
        )
        self.assertEqual(mappings.count(), 0)

        parser = CollectionReferenceParser({'expression': '/concepts/'})
        parser.parse()
        parser.to_reference_structure()
        references = parser.to_objects()
        reference = references[0]
        self.assertEqual(reference.expression, '/concepts/')
        concepts, mappings = reference.get_concepts()
        self.assertEqual(concepts.count(), 0)
        self.assertEqual(mappings.count(), 0)

    def test_build_expression(self):
        self.assertEqual(
            CollectionReference(expression='/foobar/').build_expression(), '/foobar/')
        self.assertEqual(
            CollectionReference(expression='/foobar/', system='http://foo.com').build_expression(), '/foobar/')

        reference = CollectionReference(
            system='http://source.com',
            version='v1',
            valueset=['http//coll.com', 'https://coll-global.com'],
            namespace='/orgs/MyOrg/',
            code='c1',
            reference_type='concepts',
            resource_version='123'
        )
        self.assertEqual(reference.build_expression(), 'http://source.com|v1/concepts/c1/123/')

        reference = CollectionReference(
            system='http://source.com',
            version='v1',
            namespace='/orgs/MyOrg/',
            code='c1',
            reference_type='concepts',
            resource_version='123'
        )
        self.assertEqual(reference.build_expression(), 'http://source.com|v1/concepts/c1/123/')

        reference = CollectionReference(
            system='http://source.com',
            namespace='/orgs/MyOrg/',
            version='v1',
        )
        self.assertEqual(reference.build_expression(), 'http://source.com|v1')

        reference = CollectionReference(
            system='http://source.com',
            namespace='/orgs/MyOrg/',
        )
        self.assertEqual(reference.build_expression(), 'http://source.com')

        reference = CollectionReference(
            system='/orgs/MyOrg/sources/MySource/',
            version='v1',
            valueset=['http//coll.com', 'https://coll-global.com'],
            namespace='/orgs/MyOrg/',
            code='c1',
            reference_type='concepts',
            resource_version='123'
        )
        self.assertEqual(reference.build_expression(), '/orgs/MyOrg/sources/MySource/v1/concepts/c1/123/')

        reference = CollectionReference(
            system='/orgs/MyOrg/sources/MySource/',
            reference_type='concepts',
        )
        self.assertEqual(reference.build_expression(), '/orgs/MyOrg/sources/MySource/concepts/')

        reference = CollectionReference(
            reference_type='concepts',
        )
        self.assertEqual(reference.build_expression(), '/concepts/')

        reference = CollectionReference(
            reference_type='mappings',
        )
        self.assertEqual(reference.build_expression(), '/mappings/')

        reference = CollectionReference(
            system='/orgs/MyOrg/sources/MySource/',
            reference_type='concepts',
            filter=[{'property': 'q', 'value': 'foo', 'op': '='}, {'property': 'name', 'value': 'foobar', 'op': '='}]
        )
        self.assertEqual(
            reference.build_expression(), '/orgs/MyOrg/sources/MySource/concepts/?q=foo&name=foobar'
        )

        reference = CollectionReference(
            valueset=['/orgs/MyOrg/collections/Coll/'],
            reference_type='concepts',
            filter=[{'property': 'q', 'value': 'foo', 'op': '='}, {'property': 'name', 'value': 'foobar', 'op': '='}]
        )
        self.assertEqual(
            reference.build_expression(), '/orgs/MyOrg/collections/Coll/concepts/?q=foo&name=foobar'
        )

        reference = CollectionReference(
            valueset=['/orgs/MyOrg/collections/Coll/', '/orgs/MyOrg/collections/Coll1/'],
            reference_type='concepts',
            filter=[{'property': 'q', 'value': 'foo', 'op': '='}, {'property': 'name', 'value': 'foobar', 'op': '='}]
        )
        self.assertEqual(
            reference.build_expression(), '/orgs/MyOrg/collections/Coll/concepts/?q=foo&name=foobar'
        )

    def test_get_static_references_criteria(self):
        collection = OrganizationCollectionFactory()
        static_ref = CollectionReference(expression='/concepts/', collection=collection, resource_version='1')
        static_ref.save()
        non_static_ref = CollectionReference(expression='/concepts/other/', collection=collection)
        non_static_ref.save()

        matched_ids = list(
            CollectionReference.objects.filter(
                CollectionReference.get_static_references_criteria()
            ).values_list('id', flat=True)
        )

        self.assertIn(static_ref.id, matched_ids)
        self.assertNotIn(non_static_ref.id, matched_ids)

    def test_parent(self):
        collection = OrganizationCollectionFactory()
        reference = CollectionReference(collection=collection)
        self.assertEqual(reference.parent, collection)

    def test_can_compute_against_other_system_version(self):
        self.assertTrue(CollectionReference(system='http://sys.com').can_compute_against_other_system_version)
        self.assertFalse(
            CollectionReference(system='http://sys.com', version='v1').can_compute_against_other_system_version)
        self.assertFalse(
            CollectionReference(
                system='http://sys.com', resource_version='1').can_compute_against_other_system_version)
        self.assertTrue(CollectionReference().can_compute_against_other_system_version)
        # a version in the system URL is named too, so system-version doesn't override it
        self.assertFalse(
            CollectionReference(system='/orgs/O/sources/S/v1/').can_compute_against_other_system_version)
        self.assertFalse(CollectionReference(system='http://sys.com|v1').can_compute_against_other_system_version)

    def test_names_repo_version_reads_the_system_as_the_resolver_does(self):
        for system, version, expected in (
                ('/orgs/O/sources/S/', None, False),
                ('/orgs/O/sources/S', None, False),
                ('/orgs/O/sources/S/', 'v1', True),
                ('/orgs/O/sources/S/v1/', None, True),
                ('/orgs/O/sources/S/v1', None, True),
                ('/orgs/O/sources/S/v1/?q=a', None, True),
                ('/users/u/collections/C/v1/', None, True),
                ('/orgs/O/sources/S/|v1', None, True),
                ('/orgs/O/sources/S/HEAD/', None, False),
                ('/orgs/sources/sources/S/', None, False),
                ('http://example.org/fhir/CodeSystem/S', None, False),
                ('http://example.org/fhir/CodeSystem/S|v1', None, True),
                ('http://example.org/orgs/O/sources/S/v1/', None, False),
                ('/orgs/O/sources/S/concepts/c1/123/', None, False),
                ('/orgs/O/sources/S/v1/concepts/c1/', None, True),
                (None, None, False),
        ):
            with self.subTest(system=system, version=version):
                reference = CollectionReference(system=system, version=version)
                self.assertEqual(reference.names_repo_version, expected)
                self.assertEqual(reference.is_versionless_expression, not expected)

    def test_makes_head_rows(self):
        for code, resource_version, transform, expected in (
                (None, None, None, True),
                ('c1', None, None, True),
                ('c1', '123', None, False),
                (None, '123', None, True),  # without a code the build ignores a resource version
                (None, None, 'resourceversions', False),
                (None, None, 'ResourceVersions', False),
                ('c1', '123', 'resourceversions', False),
                (None, '123', 'resourceversions', True),
                (None, None, 'extensional', True),
        ):
            with self.subTest(code=code, resource_version=resource_version, transform=transform):
                reference = CollectionReference(
                    system='/orgs/O/sources/S/', code=code, resource_version=resource_version, transform=transform)
                self.assertIs(reference.makes_head_rows, expected)

    def test_can_compute_against_system_version(self):
        source = OrganizationSourceFactory()
        other_source = OrganizationSourceFactory()

        reference = CollectionReference(system=source.uri, created_by=source.created_by)

        self.assertTrue(reference.can_compute_against_system_version(source))
        self.assertFalse(reference.can_compute_against_system_version(other_source))
        self.assertFalse(reference.can_compute_against_system_version(None))

        pinned_reference = CollectionReference(system=source.uri, version='v1', created_by=source.created_by)
        self.assertFalse(pinned_reference.can_compute_against_system_version(source))

    def test_get_concepts_applies_es_filter(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, concept_class='Diagnosis')
        other_concept = ConceptFactory(parent=source, concept_class='Procedure')
        ConceptDocument().update([concept, other_concept])

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by,
            filter=[{'property': 'concept_class', 'value': 'Diagnosis', 'op': '='}]
        )
        concepts, mappings = reference.get_concepts()

        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept.id])
        self.assertEqual(mappings.count(), 0)

        no_match_reference = CollectionReference(
            system=source.uri, created_by=source.created_by,
            filter=[{'property': 'concept_class', 'value': 'NoSuchClass', 'op': '='}]
        )
        no_match_concepts, _ = no_match_reference.get_concepts()
        self.assertEqual(no_match_concepts.count(), 0)

    def test_get_concepts_applies_es_filter_to_more_matches_than_a_page(self):
        source = OrganizationSourceFactory()
        concepts = [ConceptFactory(parent=source, concept_class='Diagnosis') for _ in range(30)]
        other_concept = ConceptFactory(parent=source, concept_class='Procedure')
        ConceptDocument().update([*concepts, other_concept])

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by,
            filter=[{'property': 'concept_class', 'value': 'Diagnosis', 'op': '='}]
        )
        matched, _ = reference.get_concepts()

        self.assertEqual(sorted(matched.values_list('id', flat=True)), sorted(concept.id for concept in concepts))

    def test_get_concepts_applies_es_filter_with_case_switch_extras_and_search_url_parameters(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, concept_class='Diagnosis', extras={'nested': 'val1'})
        other_concept = ConceptFactory(parent=source, concept_class='Procedure')
        ConceptDocument().update([concept, other_concept])

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by, version='HEAD',
            filter=[
                {'property': 'conceptClass', 'value': 'Diagnosis', 'op': '='},
                {'property': 'extras.nested', 'value': 'val1', 'op': '='},
                {'property': 'page', 'value': '2', 'op': '='},
                {'property': 'limit', 'value': '25', 'op': '='},
            ]
        )
        concepts, _mappings = reference.get_concepts()

        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept.id])

        # one entry it can't apply makes the whole filter find nothing, whatever the others match
        reference = CollectionReference(
            system=source.uri, created_by=source.created_by, version='HEAD',
            filter=[
                {'property': 'conceptClass', 'value': 'Diagnosis', 'op': '='},
                {'property': 'nonsense_prop', 'value': 'x', 'op': '='},
            ]
        )
        concepts, _mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 0)

    def test_get_concepts_applies_in_op(self):
        source = OrganizationSourceFactory()
        diagnosis = ConceptFactory(parent=source, concept_class='Diagnosis', mnemonic='renal-failure')
        procedure = ConceptFactory(parent=source, concept_class='Procedure', mnemonic='headache')
        other = ConceptFactory(parent=source, concept_class='Misc', mnemonic='fever')
        ConceptDocument().update([diagnosis, procedure, other])

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by,
            filter=[{'property': 'concept_class', 'value': 'Diagnosis, Procedure', 'op': 'in'}]
        )
        concepts, _ = reference.get_concepts()

        self.assertEqual(sorted(concepts.values_list('id', flat=True)), sorted([diagnosis.id, procedure.id]))

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by,
            filter=[{'property': 'q', 'value': f'{diagnosis.mnemonic},{other.mnemonic}', 'op': 'in'}]
        )
        concepts, _ = reference.get_concepts()

        self.assertEqual(sorted(concepts.values_list('id', flat=True)), sorted([diagnosis.id, other.id]))

    def test_get_concepts_with_no_filter_clause_it_can_apply_finds_nothing(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, concept_class='Diagnosis')
        ConceptDocument().update([concept])

        for filters in (
                [{'property': 'nonsense_prop', 'value': 'x', 'op': '='}],
                [{'property': 'concept_class', 'value': 'Diagnosis', 'op': 'is-a'}],
                [{'property': 'concept', 'value': 'Diagnosis', 'op': 'is-a'},
                 {'property': 'verbose', 'value': 'true', 'op': '='}],
                [{'property': 'concept_class', 'value': ' , ', 'op': 'in'}]):
            with self.subTest(filters=filters):
                reference = CollectionReference(system=source.uri, created_by=source.created_by, filter=filters)

                concepts, _ = reference.get_concepts()

                self.assertEqual(concepts.count(), 0)

    def test_get_filter_clause_property(self):
        reference = CollectionReference(reference_type='concepts')
        for filter_def, expected in (
                ({'property': 'concept_class', 'op': '='}, 'concept_class'),
                ({'property': 'conceptClass', 'op': 'in', 'value': 'a,b'}, 'concept_class'),
                ({'property': 'extras.nested', 'op': '='}, 'extras.nested'),
                ({'property': 'q', 'op': 'in', 'value': 'a,b'}, 'q'),
                ({'property': 'exact_match', 'op': '='}, None),
                ({'property': 'excludeWildcard', 'op': 'is-a'}, False),
                ({'property': 'exclude__wildcard', 'op': '='}, False),
                ({'property': 'excludewildcard', 'op': '='}, False),
                ({'property': 'ExcludeFuzzy', 'op': '='}, False),
                ({'property': 'verbose', 'op': '='}, None),
                ({'property': 'verbose', 'op': 'regex'}, False),
                ({'property': 'exact_match', 'op': 'is-a'}, False),
                ({'property': 'page', 'op': '='}, None),
                ({'property': 'limit', 'op': 'in', 'value': '1,2'}, None),
                ({'property': 'nonsense_prop', 'op': '='}, False),
                ({'property': '', 'op': '='}, False),
                ({'property': 'concept_class', 'op': 'is-a'}, False),
                ({'property': 'extras.nested', 'op': 'regex'}, False),
                ({'property': 'concept_class', 'op': 'in', 'value': ''}, False)):
            for toggle in (False, True):
                with self.subTest(filter_def=filter_def, toggle=toggle), search_options_toggle(toggle):
                    self.assertEqual(reference.get_filter_clause_property(filter_def), expected)
        # search options: set aside with the toggle on; with it off, matched as fields, as before
        for prop, field in (
                ('exactMatch', 'exact_match'), ('excludeWildcard', 'exclude_wildcard'),
                ('exclude_wildcard', 'exclude_wildcard'), ('excludeFuzzy', 'exclude_fuzzy'),
                ('exclude_fuzzy', 'exclude_fuzzy'), ('includeSearchMeta', 'include_search_meta'),
                ('include_search_meta', 'include_search_meta'), ('searchMapCodes', 'search_map_codes'),
                ('search_map_codes', 'search_map_codes')):
            for toggle, expected in ((False, field), (True, None)):
                with self.subTest(prop=prop, toggle=toggle), search_options_toggle(toggle):
                    self.assertEqual(reference.get_filter_clause_property({'property': prop, 'op': '='}), expected)
        # another spelling of exactMatch: set aside as before; with the toggle on, only the two spellings count
        for toggle, expected in ((False, None), (True, False)):
            with self.subTest(prop='ExactMatch', toggle=toggle), search_options_toggle(toggle):
                self.assertEqual(reference.get_filter_clause_property({'property': 'ExactMatch', 'op': '='}), expected)
        odd = CollectionReference(
            system='/orgs/MyOrg/sources/MySource/', filter=[{'property': 'ExactMatch', 'value': 'true', 'op': '='}])
        with search_options_toggle():
            self.assertEqual(odd.get_filter_errors(), ["Filter property 'ExactMatch' is not supported."])
            self.assertEqual(odd.unapplied_filters, [{'property': 'ExactMatch', 'op': '='}])

    def test_get_filter_errors(self):
        reference = CollectionReference(reference_type='concepts', filter=[
            {'property': 'concept_class', 'value': 'Diagnosis', 'op': '='},
            {'property': 'conceptclass', 'value': 'Diagnosis', 'op': '='},
            {'property': 'datatype', 'value': 'N/A', 'op': 'is-a'},
            {'property': 'excludeFuzzy', 'value': 'false', 'op': '='},
            {'property': 'exclude_wildcard', 'value': 'true', 'op': '='},
            {'property': 'includeSearchMeta', 'value': 'true', 'op': 'is-a'},
            {'property': 'concept', 'value': 'x', 'op': 'is-a'},
            {'property': 'external_id', 'value': ' , ', 'op': 'in'},
        ])

        for toggle in (False, True):
            with self.subTest(toggle=toggle), search_options_toggle(toggle):
                self.assertEqual(reference.get_filter_errors(), [
                    "Filter property 'conceptclass' is not supported.",
                    "Filter op 'is-a' is not supported for property 'datatype'. Use one of: =, in.",
                    "Filter op 'is-a' is not supported for property 'includeSearchMeta'. Use one of: =, in.",
                    "Filter property 'concept' is not supported.",
                    "Filter op 'is-a' is not supported for property 'concept'. Use one of: =, in.",
                    "Filter op 'in' for property 'external_id' has no values.",
                ])
        self.assertEqual(CollectionReference(filter=None).get_filter_errors(), [])
        self.assertEqual(CollectionReference(filter=[
            {'property': 'q', 'value': 'x', 'op': '='}, {'property': 'page', 'value': '2', 'op': '='},
            {'property': 'sortAsc', 'value': 'name', 'op': '='}]).get_filter_errors(), [])
        self.assertEqual(CollectionReference(code='c1', filter=[
            {'property': 'includeMappings', 'value': 'true', 'op': '='}]).get_filter_errors(), [])
        self.assertEqual(CollectionReference(filter=[{'property': 'bar'}]).get_filter_errors(), [])

    def test_get_concepts_applies_es_filter_with_q_property(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='renal-failure')
        other_concept = ConceptFactory(parent=source, mnemonic='headache')
        ConceptDocument().update([concept, other_concept])

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by,
            filter=[{'property': 'q', 'value': concept.mnemonic, 'op': '='}]
        )

        concepts, _mappings = reference.get_concepts()

        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept.id])

    def test_get_concepts_applies_es_filter_with_q_property_under_release_returns_its_resource_versions(self):
        source, _, concept, concept_version = self.released_source_with_concepts()
        reference = CollectionReference(
            system=source.uri, created_by=source.created_by,
            filter=[{'property': 'q', 'value': concept.mnemonic, 'op': '='}]
        )

        concepts, _ = reference.get_concepts()

        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept_version.id])

    def test_get_concepts_returns_empty_queryset_when_filters_return_none(self):
        source = OrganizationSourceFactory()
        ConceptFactory(parent=source)

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by,
            filter=[{'property': 'concept_class', 'value': 'Diagnosis', 'op': '='}]
        )

        with patch.object(CollectionReference, '_apply_filters', return_value=None):
            concepts, mappings = reference.get_concepts()

        self.assertEqual(concepts.count(), 0)
        self.assertEqual(mappings.count(), 0)

    def test_get_mappings_applies_es_filter(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(
            from_concept=concept1, to_concept=concept2, parent=source, map_type='SAME-AS')
        other_mapping = MappingFactory(
            from_concept=concept1, to_concept=concept2, parent=source, map_type='NARROWER-THAN')
        MappingDocument().update([mapping, other_mapping])

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by, reference_type='mappings',
            filter=[{'property': 'map_type', 'value': 'SAME-AS', 'op': '='}]
        )
        mappings = reference.get_mappings()

        self.assertEqual(list(mappings.values_list('id', flat=True)), [mapping.id])

    # what a pasted search URL's options look like (TBv2's reference form adds its search's URL)
    SEARCH_URL_OPTIONS = [
        {'property': 'excludeWildcard', 'value': 'true', 'op': '='},
        {'property': 'excludeFuzzy', 'value': 'true', 'op': '='},
        {'property': 'includeSearchMeta', 'value': 'true', 'op': '='},
    ]

    @staticmethod
    def snake_cased(filters):
        return [{**filter_def, 'property': to_snake_case(filter_def['property'])} for filter_def in filters]

    @search_options_toggle()
    def test_get_concepts_search_options_without_q_select_the_whole_version(self):
        source = OrganizationSourceFactory()
        concepts = [ConceptFactory(parent=source), ConceptFactory(parent=source, concept_class='Procedure')]
        retired = ConceptFactory(parent=source, retired=True)
        ConceptDocument().update([*concepts, retired])
        everything = [*concepts, retired]

        def select(filters):
            reference = CollectionReference(system=source.uri, created_by=source.created_by, filter=filters)
            return sorted(reference.get_concepts()[0].values_list('id', flat=True))

        with override_settings(ES_SYNC=False):  # saved, not indexed
            unindexed = ConceptFactory(parent=source)
        with patch('core.collections.models.es_to_pks') as searched:  # all it has, indexed or not
            self.assertEqual(
                select(self.SEARCH_URL_OPTIONS), sorted(c.id for c in [*everything, unindexed]))
        searched.assert_not_called()
        everything.append(unindexed)

        for prop in (
                'excludeWildcard', 'exclude_wildcard', 'excludeFuzzy', 'exclude_fuzzy', 'includeSearchMeta',
                'include_search_meta', 'searchMapCodes', 'search_map_codes', 'exactMatch', 'exact_match', 'verbose'):
            for value in ('true', 'false'):
                with self.subTest(prop=prop, value=value):
                    self.assertEqual(
                        select([{'property': prop, 'value': value, 'op': '='}]), sorted(c.id for c in everything))
        for filters in (self.SEARCH_URL_OPTIONS, self.snake_cased(self.SEARCH_URL_OPTIONS)):
            with self.subTest(filters=filters):
                self.assertEqual(select(filters), sorted(c.id for c in everything))
                self.assertEqual(
                    select([*filters, {'property': 'retired', 'value': 'false', 'op': '='}]),
                    sorted(c.id for c in concepts))
                self.assertEqual(
                    select([*filters, {'property': 'conceptClass', 'value': 'Procedure', 'op': '='}]),
                    [concepts[1].id])

    @search_options_toggle()
    def test_get_concepts_search_options_without_q_select_what_no_filter_selects(self):
        source, release, _, _ = self.released_source_with_concepts()
        for system, toggle in ((source.uri, True), (release.uri, True), (release.uri, False)):
            with self.subTest(system=system, toggle=toggle), patch.object(
                    CollectionReference, 'is_intensional_resource_versions_on', return_value=toggle):
                unfiltered, _ = CollectionReference(system=system, created_by=release.created_by).get_concepts()
                concepts, _ = CollectionReference(
                    system=system, created_by=release.created_by, filter=self.SEARCH_URL_OPTIONS).get_concepts()
                ids = sorted(concepts.values_list('id', flat=True))
                self.assertEqual(ids, sorted(release.concepts.values_list('id', flat=True)))
                self.assertEqual(ids, sorted(unfiltered.values_list('id', flat=True)))

    @search_options_toggle()
    def test_get_mappings_search_options_without_q_select_the_whole_version(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mappings = [
            MappingFactory(from_concept=concept1, to_concept=concept2, parent=source, map_type=map_type)
            for map_type in ('SAME-AS', 'NARROWER-THAN')]
        MappingDocument().update(mappings)

        for filters in (self.SEARCH_URL_OPTIONS, self.snake_cased(self.SEARCH_URL_OPTIONS)):
            with self.subTest(filters=filters):
                reference = CollectionReference(
                    system=source.uri, created_by=source.created_by, reference_type='mappings', filter=filters)
                self.assertEqual(
                    sorted(reference.get_mappings().values_list('id', flat=True)), sorted(m.id for m in mappings))

    @search_options_toggle()
    def test_get_concepts_q_applies_search_options_as_the_search_does(self):
        source = OrganizationSourceFactory()
        named = ConceptFactory(parent=source, mnemonic='c1', names=1, names__name='12345')
        coded = ConceptFactory(parent=source, mnemonic='xyz12345', names=1, names__name='Alpha')
        headache = ConceptFactory(parent=source, mnemonic='c3', names=1, names__name='Headache')
        ConceptDocument().update([named, coded, headache])

        def select(q, *options):
            reference = CollectionReference(
                system=source.uri, created_by=source.created_by,
                filter=[{'property': 'q', 'value': q, 'op': '='}, *options])
            return sorted(reference.get_concepts()[0].values_list('id', flat=True))

        def option(prop, value):
            return {'property': prop, 'value': value, 'op': '='}

        for options in ([], self.SEARCH_URL_OPTIONS, self.snake_cased(self.SEARCH_URL_OPTIONS)):
            with self.subTest(options=options):
                self.assertEqual(select('12345', *options), [named.id])  # exact matches only
                self.assertEqual(select('Headache', *options), [headache.id])
                self.assertEqual(select('Headacke', *options), [])
        for prop in ('excludeWildcard', 'exclude_wildcard'):
            with self.subTest(prop=prop):  # or-ed with the exact matches, as the search API does
                self.assertEqual(select('12345', option(prop, 'false')), sorted([named.id, coded.id]))
                self.assertEqual(select(' "12345" ', option(prop, 'false')), sorted([named.id, coded.id]))
        self.assertEqual(select('"Headacke"', option('excludeFuzzy', 'false')), [headache.id])
        for prop in ('excludeFuzzy', 'exclude_fuzzy'):
            with self.subTest(prop=prop):
                self.assertEqual(select('Headacke', option(prop, 'false')), [headache.id])
                self.assertEqual(select('HEADACKE', option(prop, 'false')), [headache.id])
                self.assertEqual(select('12345', option(prop, 'false')), [named.id])
        # a repeated parameter, as a pasted URL's is parsed: its last value
        self.assertEqual(
            select('Headacke', {'property': 'excludeFuzzy', 'value': 'true,false', 'op': 'in'}), [headache.id])
        self.assertEqual(select('Headacke', {'property': 'excludeFuzzy', 'value': 'false,true', 'op': 'in'}), [])
        parser = CollectionReferenceExpressionStringParser(expression=(
            f'{source.uri}concepts/?q=Headacke&excludeWildcard=true&excludeFuzzy=true&excludeFuzzy=false'
            '&includeSearchMeta=true'))
        parser.parse()
        reference = CollectionReference(
            system=source.uri, created_by=source.created_by, filter=parser.to_reference_structure()[0]['filter'])
        self.assertEqual(list(reference.get_concepts()[0].values_list('id', flat=True)), [headache.id])

    @search_options_toggle()
    def test_get_concepts_q_with_search_map_codes_false_leaves_out_map_codes(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='c1', names=1, names__name='Alpha')
        target = ConceptFactory(parent=OrganizationSourceFactory(), mnemonic='MAPCODE9')
        MappingFactory(
            from_concept=concept, to_concept=target, to_concept_code=target.mnemonic, parent=source, map_type='SAME-AS')
        ConceptDocument().update([concept])

        def select(*options):
            reference = CollectionReference(
                system=source.uri, created_by=source.created_by,
                filter=[{'property': 'q', 'value': 'MAPCODE9', 'op': '='}, *options])
            return list(reference.get_concepts()[0].values_list('id', flat=True))

        self.assertEqual(select(), [concept.id])
        self.assertEqual(select({'property': 'searchMapCodes', 'value': 'true', 'op': '='}), [concept.id])
        for prop in ('searchMapCodes', 'search_map_codes'):
            with self.subTest(prop=prop):
                self.assertEqual(select({'property': prop, 'value': 'false', 'op': '='}), [])

    @search_options_toggle()
    def test_get_concepts_q_alone_matches_its_text_as_it_is(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='c1', names=1, names__name='Alpha')
        target = ConceptFactory(parent=OrganizationSourceFactory(), mnemonic="AB'12")
        MappingFactory(
            from_concept=concept, to_concept=target, to_concept_code=target.mnemonic, parent=source, map_type='SAME-AS')
        ConceptDocument().update([concept])

        def select(q, *options):
            reference = CollectionReference(
                system=source.uri, created_by=source.created_by,
                filter=[{'property': 'q', 'value': q, 'op': '='}, *options])
            return list(reference.get_concepts()[0].values_list('id', flat=True))

        self.assertEqual(select("AB'12"), [concept.id])
        self.assertEqual(select('"AB\'12"'), [])
        # from a search URL: read as the search reads it, quotes dropped (AB12 isn't the code)
        self.assertEqual(select("AB'12", *self.SEARCH_URL_OPTIONS), [])

    @search_options_toggle()
    def test_get_concepts_q_from_a_search_url_reads_its_text_as_the_search_does(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='c1', names=1, names__name='Alpha')
        target = ConceptFactory(parent=OrganizationSourceFactory(), mnemonic='MAPCODE9')
        MappingFactory(
            from_concept=concept, to_concept=target, to_concept_code=target.mnemonic, parent=source, map_type='SAME-AS')
        ConceptDocument().update([concept])

        def select(*options):
            reference = CollectionReference(
                system=source.uri, created_by=source.created_by,
                filter=[{'property': 'q', 'value': ' "MAPCODE9" ', 'op': '='}, *options])
            return list(reference.get_concepts()[0].values_list('id', flat=True))

        self.assertEqual(select(), [])  # a q alone is matched as it is
        for options in (self.SEARCH_URL_OPTIONS, self.snake_cased(self.SEARCH_URL_OPTIONS)):
            with self.subTest(options=options):
                self.assertEqual(select(*options), [concept.id])

    @search_options_toggle(False)
    def test_get_concepts_search_options_with_the_toggle_off_select_as_before(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='c1', names=1, names__name='Alpha')
        target = ConceptFactory(parent=OrganizationSourceFactory(), mnemonic='MAPCODE9')
        MappingFactory(
            from_concept=concept, to_concept=target, to_concept_code=target.mnemonic, parent=source, map_type='SAME-AS')
        ConceptDocument().update([concept])
        verbose = {'property': 'verbose', 'value': 'true', 'op': '='}
        quoted_q = {'property': 'q', 'value': ' "MAPCODE9" ', 'op': '='}

        def select(*filters):
            reference = CollectionReference(system=source.uri, created_by=source.created_by, filter=list(filters))
            return list(reference.get_concepts()[0].values_list('id', flat=True))

        # matched as fields the index doesn't have, so they select nothing, with a `q` or without
        for options in (self.SEARCH_URL_OPTIONS, self.snake_cased(self.SEARCH_URL_OPTIONS)):
            with self.subTest(options=options):
                self.assertEqual(select(*options), [])
                self.assertEqual(select({'property': 'q', 'value': 'MAPCODE9', 'op': '='}, *options), [])
        # verbose is set aside, and the rest is still searched in the index; `q` is read as it is
        with patch('core.collections.models.es_to_pks', wraps=es_to_pks) as searched:
            self.assertEqual(select(verbose), [concept.id])
        searched.assert_called()
        self.assertEqual(select(quoted_q, verbose), [])
        with search_options_toggle():
            self.assertEqual(select(quoted_q, verbose), [concept.id])
        # `q`'s matches as master builds them: an option read in its search API spelling only, the matches AND-ed
        exact = CustomESSearch.get_exact_match_criterion(
            'MAPCODE9', ConceptDocument.get_match_phrase_attrs(), ConceptDocument.get_exact_match_attrs())
        wildcard = CustomESSearch.get_wildcard_match_criterion('MAPCODE9', ConceptDocument.get_wildcard_search_attrs())
        for prop, expected in (('exclude_wildcard', exact), ('excludeWildcard', exact & wildcard)):
            with self.subTest(prop=prop):
                reference = CollectionReference(filter=[
                    {'property': 'q', 'value': 'MAPCODE9', 'op': '='}, {'property': prop, 'value': 'false', 'op': '='}])
                criterion = reference._get_search_criterion(  # pylint: disable=protected-access
                    'MAPCODE9', ConceptDocument)
                self.assertEqual(criterion.to_dict(), expected.to_dict())

    def test_get_concepts_a_filter_without_search_options_never_reads_the_toggle(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        ConceptDocument().update([concept])

        with patch.object(CollectionReference, 'is_search_options_on') as is_on:
            for filters in ([{'property': 'page', 'value': '2', 'op': '='}],
                            [{'property': 'q', 'value': concept.mnemonic, 'op': '='}]):
                with self.subTest(filters=filters):
                    reference = CollectionReference(system=source.uri, created_by=source.created_by, filter=filters)
                    self.assertEqual(list(reference.get_concepts()[0].values_list('id', flat=True)), [concept.id])
                    self.assertTrue(reference.translation.startswith('Include latest concepts from'))
        is_on.assert_not_called()

    @patch('core.common.tasks.export_collection')
    def test_search_options_alone_in_an_expansion_by_the_toggle(self, _):
        source = OrganizationSourceFactory()
        active = ConceptFactory(parent=source)
        retired = ConceptFactory(parent=source, retired=True)
        ConceptDocument().update([active, retired])
        head = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
        head.expansion_uri = expansion.uri
        head.save()

        def members():
            return sorted(expansion.concepts.values_list('versioned_object_id', flat=True))

        with search_options_toggle(False):
            head.add_references([CollectionReference(
                system=source.uri, reference_type='concepts', created_by=head.created_by,
                filter=self.SEARCH_URL_OPTIONS)], head.created_by)
        self.assertEqual(members(), [])  # as before: nothing
        with search_options_toggle():
            expansion.seed_children(index=False, force_reevaluate=True)
        # a rebuild with the toggle on: the whole version, retired included, as references held before Jul 2025
        self.assertEqual(members(), sorted([active.versioned_object_id, retired.versioned_object_id]))
        with search_options_toggle(False):
            expansion.seed_children(index=False, force_reevaluate=True)
        self.assertEqual(members(), [])  # a rebuild with it off empties it, as on master

    def test_search_options_toggle_is_on_everywhere(self):
        with open('core/fixtures/toggles.json', encoding='utf-8') as file:
            fields = next(
                toggle['fields'] for toggle in json.load(file)
                if toggle['fields']['name'] == REFERENCE_SEARCH_OPTIONS_TOGGLE)
        self.assertEqual(
            [env for env in ('dev', 'qa', 'demo', 'staging', 'who_staging', 'production') if not fields[env]], [])
        self.assertTrue(CollectionReference.is_search_options_on())
        Toggle.objects.filter(name=REFERENCE_SEARCH_OPTIONS_TOGGLE).update(
            dev=False, qa=False, demo=False, staging=False, who_staging=False, production=False)
        self.assertFalse(CollectionReference.is_search_options_on())

    @staticmethod
    def released_source_with_concepts():
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, concept_class='Diagnosis')
        other_concept = ConceptFactory(parent=source, concept_class='Procedure')
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        versions = [concept.get_latest_version(), other_concept.get_latest_version()]
        release.concepts.add(*versions)
        ConceptDocument().update([concept, other_concept, *versions])
        return source, release, concept, versions[0]

    def test_get_concepts_applies_es_filter_under_release_returns_its_resource_versions(self):
        source, _, concept, concept_version = self.released_source_with_concepts()
        reference = CollectionReference(
            system=source.uri, created_by=source.created_by,
            filter=[{'property': 'concept_class', 'value': 'Diagnosis', 'op': '='}]
        )

        concepts, _ = reference.get_concepts()
        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept_version.id])

        with patch.object(CollectionReference, 'is_intensional_resource_versions_on', return_value=False):
            concepts, _ = reference.get_concepts()
        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept.id])

    def test_get_concepts_applies_es_filter_under_head_returns_head_concepts(self):
        source, _, concept, _ = self.released_source_with_concepts()
        reference = CollectionReference(
            system=source.uri, version='HEAD', created_by=source.created_by,
            filter=[{'property': 'concept_class', 'value': 'Diagnosis', 'op': '='}]
        )

        concepts, _ = reference.get_concepts()

        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept.id])

    def test_get_concepts_applies_es_filter_under_release_with_cascade(self):
        source, release, concept, concept_version = self.released_source_with_concepts()
        mapping = MappingFactory(
            parent=source, from_concept=concept, to_concept=ConceptFactory(parent=source), map_type='SAME-AS')
        mapping_version = mapping.get_latest_version()
        release.mappings.add(mapping_version)
        reference = CollectionReference(
            system=source.uri, created_by=source.created_by, cascade='sourcemappings',
            filter=[{'property': 'concept_class', 'value': 'Diagnosis', 'op': '='}]
        )

        concepts, mappings = reference.get_concepts()

        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept_version.id])
        self.assertEqual(list(mappings.values_list('id', flat=True)), [mapping_version.id])

    def test_get_mappings_applies_es_filter_under_release_returns_its_resource_versions(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept, to_concept=concept, parent=source, map_type='SAME-AS')
        mapping_version = mapping.get_latest_version()
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        release.mappings.add(mapping_version)
        MappingDocument().update([mapping, mapping_version])
        reference = CollectionReference(
            system=source.uri, created_by=source.created_by, reference_type='mappings',
            filter=[{'property': 'map_type', 'value': 'SAME-AS', 'op': '='}]
        )

        mappings = reference.get_mappings()

        self.assertEqual(list(mappings.values_list('id', flat=True)), [mapping_version.id])

    def test_get_mappings_returns_empty_queryset_when_filters_return_none(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by, reference_type='mappings',
            filter=[{'property': 'map_type', 'value': 'SAME-AS', 'op': '='}]
        )

        with patch.object(CollectionReference, '_apply_filters', return_value=None):
            mappings = reference.get_mappings()

        self.assertEqual(mappings.count(), 0)

    def test_apply_transform_to_versioned_for_pinned_system(self):
        source = OrganizationSourceFactory()
        source_v1 = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v1', released=True)
        concept = ConceptFactory(parent=source)
        concept_latest = concept.get_latest_version()
        concept_latest.sources.add(source_v1)

        reference = CollectionReference(
            system=f'{source.uri}|v1', created_by=source.created_by, transform='extensional'
        )
        concepts, _mappings = reference.get_concepts()

        self.assertEqual(reference.version, 'HEAD')
        self.assertEqual(concepts.count(), 1)
        self.assertEqual(concepts.first().id, concept.versioned_object_id)

    def test_cascade_over_a_release_follows_a_link_to_an_older_row(self):
        """A cascade reference over a release whose child links to an older row of its parent (LOINC 2.81's shape)."""
        source, release, rows = release_with_a_link_to_an_older_row(released=True)
        for code, reverse in (('top', False), ('child', True)):
            reference = CollectionReference(
                system=source.uri, version=release.version, code=code, created_by=source.created_by,
                cascade={'method': SOURCE_TO_CONCEPTS, 'reverse': reverse})
            concepts, _ = reference.get_concepts()
            self.assertEqual(
                sorted(concepts.values_list('id', flat=True)), sorted(row.id for row in rows.values()), code)

    def test_apply_cascade_skips_already_traversed_concept_uri(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        Concept.create_new_version_for(concept.clone(), {}, concept.created_by)
        concept_v1 = concept.get_latest_version()

        reference = CollectionReference(
            system=source.uri, created_by=source.created_by, cascade={'method': 'sourcemappings'})
        concept_queryset = Concept.objects.filter(id__in=[concept.id, concept_v1.id])

        concepts, _mappings = reference._apply_cascade(  # pylint: disable=protected-access
            concept_queryset, Mapping.objects.none(), reference.resolve_system_version, []
        )

        self.assertTrue(concepts.filter(id=concept.id).exists())
        self.assertTrue(concepts.filter(id=concept_v1.id).exists())

    def test_get_repo_and_resource_version_static_transform_head(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        reference = CollectionReference(system=source.uri, created_by=source.created_by, transform='resourceVersions')

        repo_version, resource_version = (
            reference._CollectionReference__get_repo_and_resource_version(  # pylint: disable=protected-access
                concept, True, releases=CascadeReleases(reference)
            )
        )

        self.assertEqual(repo_version, 'HEAD')
        self.assertEqual(resource_version, concept.version)

    @staticmethod
    def source_whose_head_moved_on_since_its_release(released=True):
        """A source with a concept, its child and the mapping between them, released as v1 (when `released`), after
        which HEAD moved on: a new version of the concept, in no release"""
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        child = ConceptFactory(parent=source)
        mapping = MappingFactory(parent=source, from_concept=concept, to_concept=child, map_type='SAME-AS')
        release = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v1', released=released)
        release.concepts.add(concept.get_latest_version(), child.get_latest_version())
        release.mappings.add(mapping.get_latest_version())
        errors = Concept.create_new_version_for(
            concept.clone(), {'names': [{'locale': 'en', 'name': 'edited'}]}, concept.created_by,
            create_parent_version=False)
        assert not errors, errors
        return source, release, concept, child, mapping

    @staticmethod
    def cascade_and_transform(source, concept, transform, **kwargs):
        return CollectionReference(
            system=source.uri, code=concept.mnemonic, created_by=source.created_by,
            cascade={'method': 'sourcetoconcepts'}, transform=transform, **kwargs).generate_references()

    def test_generate_references_versionless_extensional_transform_names_the_latest_release(self):
        source, _, concept, child, mapping = self.source_whose_head_moved_on_since_its_release()

        references = self.cascade_and_transform(source, concept, 'extensional')

        self.assertEqual(
            sorted((ref.expression, ref.version, ref.resource_version) for ref in references),
            sorted([(concept.uri, 'v1', None), (child.uri, 'v1', None), (mapping.uri, 'v1', None)]))

    def test_generate_references_versionless_static_transform_names_the_latest_release_and_its_resource_versions(self):
        source, release, concept, _, _ = self.source_whose_head_moved_on_since_its_release()

        references = self.cascade_and_transform(source, concept, 'resourceVersions')

        self.assertEqual(
            sorted((ref.expression, ref.version, ref.resource_version) for ref in references),
            sorted((row.uri, 'v1', None) for row in [*release.concepts.all(), *release.mappings.all()]))
        # the concept version the release holds, not HEAD's newer one
        self.assertNotIn(Concept.objects.filter(versioned_object_id=concept.id).latest('id').uri,
                         [ref.expression for ref in references])

    def test_added_extensional_cascade_keeps_a_mapping_whose_released_revision_has_a_new_id(self):
        """A mapping updated with a new id and map type: its HEAD row keeps the old id, the release holds the revision
        named by the new one. The reference to it names the release's id, so it's in the expansion"""
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        child = ConceptFactory(parent=source)
        mapping = MappingFactory(parent=source, from_concept=concept, to_concept=child, map_type='SAME-AS')
        errors = Mapping.create_new_version_for(
            mapping.clone(), {'mnemonic': 'renamed', 'map_type': 'NARROWER-THAN'}, mapping.created_by)
        assert not errors, errors
        revision = Mapping.objects.get(versioned_object_id=mapping.id, mnemonic='renamed')
        self.assertNotEqual(str(mapping.mnemonic), revision.mnemonic)
        self.assertEqual(Mapping.objects.get(id=mapping.id).mnemonic, str(mapping.mnemonic))  # HEAD's row keeps its id
        release = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v1', released=True)
        release.concepts.add(concept.get_latest_version(), child.get_latest_version())
        release.mappings.add(revision)
        head = OrganizationCollectionFactory(version='HEAD')
        head_expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
        head.expansion_uri = head_expansion.uri
        head.save()
        reference = CollectionReference(
            system=source.uri, code=concept.mnemonic, created_by=head.created_by,
            cascade={'method': 'sourcetoconcepts'}, transform='extensional')

        added, errors = head.add_references([reference], head.created_by)

        self.assertEqual(errors, {})
        self.assertEqual({ref.version for ref in added}, {'v1'})
        self.assertEqual(
            sorted((ref.reference_type, ref.code) for ref in added),
            sorted([('concepts', concept.mnemonic), ('concepts', child.mnemonic), ('mappings', 'renamed')]))
        self.assertEqual(  # the address names the release's revision, as the code does
            {ref.expression for ref in added if ref.reference_type == 'mappings'},
            {mapping.uri.replace(f'/{mapping.mnemonic}/', '/renamed/')})
        self.assertEqual(
            {ref.expression for ref in added if ref.reference_type == 'concepts'}, {concept.uri, child.uri})
        version1 = OrganizationCollectionFactory.build(
            name='version1', version='v1', mnemonic=head.mnemonic, organization=head.organization)
        Collection.persist_new_version(version1, head.created_by)
        version1.refresh_from_db()
        self.assertEqual(
            list(version1.expansion.mappings.values_list('id', flat=True)), [revision.id])

    def test_extensional_cascade_names_a_mapping_by_its_id_when_the_release_holds_the_same_row(self):
        source, _, concept, _, mapping = self.source_whose_head_moved_on_since_its_release()

        references = self.cascade_and_transform(source, concept, 'extensional')

        self.assertEqual(
            sorted((ref.reference_type, ref.code) for ref in references if ref.reference_type == 'mappings'),
            [('mappings', str(mapping.mnemonic))])

    def test_generate_references_names_a_long_multibyte_release_as_it_is_stored(self):
        """A release name that percent-encoded would exceed the version column (43 of 'é' make 258 characters)"""
        source, release, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
        long_name = 'é' * 43
        release.version = long_name
        release.save()
        head = OrganizationCollectionFactory(version='HEAD')
        head_expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
        head.expansion_uri = head_expansion.uri
        head.save()
        for transform in ('extensional', 'resourceVersions'):
            with self.subTest(transform=transform):
                reference = CollectionReference(
                    system=source.uri, code=concept.mnemonic, created_by=head.created_by,
                    cascade={'method': 'sourcetoconcepts'}, transform=transform)

                added, errors = head.add_references([reference], head.created_by)

                self.assertEqual(errors, {})
                self.assertEqual(len(added), 3)
                self.assertEqual({ref.version for ref in added}, {long_name})
                self.assertGreater(len(encode_string(long_name, safe='')), 255)
                head.references.all().delete()

    def test_cascade_releases_store_a_name_as_it_is_unless_reading_it_back_would_change_it(self):
        name_in_a_version = CascadeReleases.name_in_a_version
        self.assertEqual(name_in_a_version('v1.0-é'), 'v1.0-é')
        self.assertEqual(name_in_a_version('v1+rc'), 'v1%2Brc')
        self.assertEqual(name_in_a_version('100%25'), '100%2525')
        self.assertEqual(name_in_a_version('v1|rc'), 'v1%7Crc')
        self.assertEqual(name_in_a_version('a/b?c#d'), 'a%2Fb%3Fc%23d')

    def test_added_cascade_on_a_release_name_that_needs_escaping_and_does_not_fit_is_refused(self):
        source, release, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
        release.version = 'é' * 43 + '+'  # read back, a plus is a space: it has to be escaped, and that's too long
        release.save()
        for auto_expand in (True, False):
            with self.subTest(auto_expand=auto_expand):
                head = OrganizationCollectionFactory(version='HEAD', autoexpand_head=auto_expand)
                reference = CollectionReference(
                    system=source.uri, code=concept.mnemonic, created_by=head.created_by,
                    cascade={'method': 'sourcetoconcepts'}, transform='extensional')

                added, errors = head.add_references([reference], head.created_by)

                self.assertEqual(added, [])
                self.assertEqual(len(errors), 3)  # the concept, its child and the mapping, each refused
                for error in errors.values():
                    self.assertIn('over 255 characters (once escaped) and can\'t be saved', str(error))
                self.assertEqual(head.references.count(), 0)

    def test_added_versionless_cascade_with_a_transform_is_expanded_in_the_release_it_names(self):
        """From the add to a version's expansion: the saved references name the release, and the version built from
        them expands in that release, not in HEAD, which has moved on"""
        for transform in ('extensional', 'resourceVersions'):
            with self.subTest(transform=transform):
                source, release, concept, child, mapping = self.source_whose_head_moved_on_since_its_release()
                head = OrganizationCollectionFactory(version='HEAD')
                head_expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
                head.expansion_uri = head_expansion.uri
                head.save()
                reference = CollectionReference(
                    system=source.uri, code=concept.mnemonic, created_by=head.created_by,
                    cascade={'method': 'sourcetoconcepts'}, transform=transform)

                added, errors = head.add_references([reference], head.created_by)

                self.assertEqual(errors, {})
                self.assertEqual({ref.version for ref in added}, {'v1'})
                self.assertEqual(len(added), 3)  # the concept, its child and the mapping between them

                version1 = OrganizationCollectionFactory.build(
                    name='version1', version='v1', mnemonic=head.mnemonic, organization=head.organization)
                Collection.persist_new_version(version1, head.created_by)
                version1.refresh_from_db()
                expansion = version1.expansion

                self.assertEqual(
                    sorted(expansion.concepts.values_list('versioned_object_id', flat=True)),
                    sorted([concept.id, child.id]))
                self.assertEqual(
                    sorted(expansion.concepts.values_list('id', flat=True)),
                    sorted(release.concepts.values_list('id', flat=True)))  # the release's rows, not HEAD's newer one
                self.assertEqual(
                    list(expansion.mappings.values_list('versioned_object_id', flat=True)), [mapping.id])
                self.assertEqual({ref.version for ref in version1.references.all()}, {'v1'})

    def test_expressions_added_with_a_string_cascade_and_a_transform_name_the_release_and_expand_in_it(self):
        """The API's way in: a concept URL with cascade and transformReferences as parameters"""
        for transform, cascade in (('extensional', SOURCE_TO_CONCEPTS), ('resourceVersions', SOURCE_TO_CONCEPTS),
                                   ('extensional', SOURCE_MAPPINGS)):
            with self.subTest(transform=transform, cascade=cascade):
                _, release, concept, child, _ = self.source_whose_head_moved_on_since_its_release()
                head = OrganizationCollectionFactory(version='HEAD')
                head_expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
                head.expansion_uri = head_expansion.uri
                head.save()

                _, errors = head.add_expressions({'expressions': [concept.uri]}, head.created_by, cascade, transform)

                self.assertEqual(errors, {})
                self.assertEqual({ref.version for ref in head.references.all()}, {'v1'})
                self.assertEqual(
                    sorted(head_expansion.concepts.values_list('id', flat=True)),
                    sorted(release.concepts.filter(versioned_object_id__in=[
                        concept.id, *([child.id] if cascade == SOURCE_TO_CONCEPTS else [])
                    ]).values_list('id', flat=True)))

    def test_an_exclusion_with_a_cascade_and_a_transform_saves_only_exclusions(self):
        """Whatever an exclusion cascades to is excluded too, never added: by the string cascade parameter and by the
        structured one, with either transform, however the expression is sent"""
        cascades = (('string', SOURCE_TO_CONCEPTS), ('mappings string', SOURCE_MAPPINGS),
                    ('structured', {'method': SOURCE_TO_CONCEPTS, 'cascade_levels': '*', 'return_map_types': '*'}))
        for transform in ('extensional', 'resourceVersions'):
            for label, cascade in cascades:
                for key in ('expressions', 'expression'):
                    with self.subTest(transform=transform, cascade=label, sent_as=key):
                        _, _, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
                        head = OrganizationCollectionFactory(version='HEAD')
                        data = {key: concept.uri if key == 'expression' else [concept.uri], 'exclude': True}

                        _, errors = head.add_expressions(data, head.created_by, cascade, transform)

                        self.assertEqual(errors, {})
                        references = head.references.all()
                        self.assertEqual(references.filter(include=True).count(), 0)
                        self.assertEqual(references.filter(include=False).count(), {
                            'string': 3, 'mappings string': 2, 'structured': 1}[label])

    def test_an_exclusion_of_all_a_sources_mappings_with_a_concept_saves_only_exclusions(self):
        for transform in ('extensional', 'resourceVersions'):
            with self.subTest(transform=transform):
                source, _, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
                head = OrganizationCollectionFactory(version='HEAD')

                _, errors = head.add_expressions(
                    {'uri': source.uri, 'mappings': '*', 'concepts': [concept.uri], 'exclude': True},
                    head.created_by, SOURCE_TO_CONCEPTS, transform)

                self.assertEqual(errors, {})
                self.assertTrue(head.references.exists())
                self.assertFalse(head.references.filter(include=True).exists())

    def test_an_exclusion_with_a_cascade_and_a_transform_removes_what_the_same_inclusion_added(self):
        for transform, cascade in (('extensional', SOURCE_TO_CONCEPTS), ('resourceVersions', SOURCE_TO_CONCEPTS),
                                   ('extensional', SOURCE_MAPPINGS)):
            with self.subTest(transform=transform, cascade=cascade):
                _, _, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
                head = OrganizationCollectionFactory(version='HEAD')
                head_expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
                head.expansion_uri = head_expansion.uri
                head.save()

                _, errors = head.add_expressions({'expressions': [concept.uri]}, head.created_by, cascade, transform)
                self.assertEqual(errors, {})
                self.assertTrue(head_expansion.concepts.exists())

                _, errors = head.add_expressions(
                    {'expressions': [concept.uri], 'exclude': True}, head.created_by, cascade, transform)

                self.assertEqual(errors, {})
                self.assertFalse(head_expansion.concepts.exists())
                self.assertFalse(head_expansion.mappings.exists())

    def test_an_inclusion_and_an_exclusion_of_one_address_in_one_request_are_both_saved(self):
        source = OrganizationSourceFactory()
        parent = ConceptFactory(parent=source)
        child = ConceptFactory(parent=source)
        MappingFactory(parent=source, from_concept=parent, to_concept=child, map_type='SAME-AS')
        other = ConceptFactory(parent=source)  # stays, so the expansion is seen to be built
        include = [{'expression': child.uri}, {'expression': other.uri}]
        exclusions = (
            ({'expression': child.uri, 'exclude': True}, False, False),  # the same address as written
            ({'expression': parent.uri, 'exclude': True}, SOURCE_TO_CONCEPTS, 'extensional'),  # reached by a cascade
        )
        for exclude, cascade, transform in exclusions:
            for data in ([*include, exclude], [exclude, *include]):
                with self.subTest(cascade=cascade, data=data):
                    head = OrganizationCollectionFactory(version='HEAD')
                    head_expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
                    head.expansion_uri = head_expansion.uri
                    head.save()

                    _, errors = head.add_expressions(data, head.created_by, cascade, transform)

                    self.assertEqual(errors, {})
                    self.assertEqual(
                        sorted(head.references.filter(expression=child.uri).values_list('include', flat=True)),
                        [False, True])
                    # the exclusion applies to what the inclusion selects
                    self.assertEqual(
                        list(head_expansion.concepts.values_list('versioned_object_id', flat=True)), [other.id])

    def test_an_include_sent_as_true_and_as_1_is_one_reference(self):
        uri = ConceptFactory().uri
        head = OrganizationCollectionFactory(version='HEAD')

        _, errors = head.add_expressions(
            [{'expression': uri, 'include': True}, {'expression': uri, 'include': 1}], head.created_by)

        self.assertEqual(errors, {})
        self.assertEqual(head.references.count(), 1)

    @patch('core.collections.models.es_to_pks')
    def test_add_references_skips_a_held_reference_without_evaluating_it(self, es_to_pks_mock):
        source = OrganizationSourceFactory()
        ConceptFactory(parent=source)
        head = OrganizationCollectionFactory(version='HEAD')

        def reference():
            return CollectionReference(
                system=source.uri, filter=[{'property': 'q', 'op': '=', 'value': 'foo'}], reference_type='concepts')

        es_to_pks_mock.return_value = []
        _, errors = head.add_references([reference()], head.created_by, skip_held=True)
        self.assertEqual(errors, {})
        self.assertEqual(head.references.count(), 1)
        self.assertTrue(es_to_pks_mock.called)  # the search is what a held one must not need

        es_to_pks_mock.reset_mock()
        es_to_pks_mock.side_effect = Exception('search timed out')
        added, errors = head.add_references([reference()], head.created_by, skip_held=True)

        self.assertEqual((added, errors), ([], {}))
        self.assertEqual(head.references.count(), 1)
        es_to_pks_mock.assert_not_called()

    def test_an_include_sent_as_1_is_paired_with_its_exclusion_without_auto_expansion(self):
        uri = ConceptFactory().uri
        head = OrganizationCollectionFactory(version='HEAD', autoexpand_head=False)

        _, errors = head.add_expressions(
            [{'expression': uri, 'include': 1}, {'expression': uri, 'exclude': True}], head.created_by)

        self.assertEqual(errors, {})
        self.assertEqual(head.added_pairs, [[uri, None, None]])

    def test_an_include_value_that_is_not_a_boolean_is_refused_for_its_own_reference(self):
        source = OrganizationSourceFactory()
        first, second = ConceptFactory(parent=source), ConceptFactory(parent=source)
        head = OrganizationCollectionFactory(version='HEAD')

        _, errors = head.add_expressions(
            [{'expression': first.uri}, {'expression': second.uri, 'include': []}], head.created_by)

        self.assertEqual(list(errors), [second.uri])
        self.assertEqual(list(head.references.values_list('expression', flat=True)), [first.uri])

    def test_an_exclusions_own_reference_names_the_resource_it_selected_not_one_its_cascade_reached(self):
        """Its code needs decoding, or matches in another case, and the resource the cascade reaches was made first"""
        for code, named_as in (('foo%2Fbar', 'foo%252Fbar'), ('Foo', 'foo')):
            for cascade in (SOURCE_TO_CONCEPTS, {'method': SOURCE_TO_CONCEPTS}):
                with self.subTest(code=code, cascade=cascade):
                    source = OrganizationSourceFactory(case_sensitive=code != 'Foo')
                    target = ConceptFactory(parent=source)
                    named = ConceptFactory(parent=source, mnemonic=code)
                    MappingFactory(parent=source, from_concept=named, to_concept=target, map_type='SAME-AS')
                    head = OrganizationCollectionFactory(version='HEAD')

                    with patch.object(  # codes are matched ignoring case under FHIR's rules only
                            ExpansionEvaluation, 'fhir_rules', new_callable=PropertyMock, return_value=code == 'Foo'):
                        _, errors = head.add_expressions(
                            {'expressions': [f'{source.uri}concepts/{named_as}/'], 'exclude': True},
                            head.created_by, cascade, 'resourceVersions')

                        self.assertEqual(errors, {})
                        reference = head.references.filter(reference_type='concepts').exclude(
                            code=target.mnemonic).get()
                        latest = named.get_latest_version()
                        self.assertEqual(
                            (reference.expression, reference.resource_version), (latest.uri, latest.version))

                        saved = head.references.get(id=reference.id)
                        saved.fetch_concepts()  # what a later build removes for it
                        removed = set(saved._concepts.values_list('id', flat=True))  # pylint: disable=protected-access
                        self.assertIn(latest.id, removed)
                        self.assertNotIn(target.get_latest_version().id, removed)

    def test_an_exclusions_own_reference_keeps_its_source_when_its_cascade_reaches_the_same_code_in_another(self):
        other_source = OrganizationSourceFactory()
        other = ConceptFactory(parent=other_source, mnemonic='X')
        other_child = ConceptFactory(parent=other_source, mnemonic='Y')
        source = OrganizationSourceFactory()
        named = ConceptFactory(parent=source, mnemonic='X')
        mappings = [
            MappingFactory(parent=source, from_concept=named, to_concept=other, map_type='SAME-AS'),
            MappingFactory(parent=other_source, from_concept=other, to_concept=other_child, map_type='SAME-AS'),
        ]
        holder = OrganizationCollectionFactory(version='HEAD')
        holder_expansion = ExpansionFactory(collection_version=holder, mnemonic='autoexpand-HEAD')
        holder.expansion_uri = holder_expansion.uri
        holder.save()
        holder_expansion.concepts.set(
            [concept.get_latest_version() for concept in (other, other_child, named)])
        holder_expansion.mappings.set([mapping.get_latest_version() for mapping in mappings])

        reference = CollectionReference(
            valueset=[holder.uri], code='X', reference_type='concepts', include=False,
            cascade={'method': SOURCE_TO_CONCEPTS, 'cascade_levels': 1}, transform='resourceVersions')
        reference.fetch_concepts()

        latest = named.get_latest_version()
        self.assertEqual((reference.expression, reference.resource_version), (latest.uri, latest.version))

    def test_an_exclusions_own_reference_keeps_the_revision_it_selected_when_its_cascade_reaches_an_older_one(self):
        source = OrganizationSourceFactory()
        other = ConceptFactory(parent=source)
        named = ConceptFactory(parent=source, mnemonic='X')
        older = named.get_latest_version()
        errors = Concept.create_new_version_for(
            named.clone(), {'names': [{'locale': 'en', 'name': 'edited'}]}, named.created_by,
            create_parent_version=False)
        self.assertFalse(errors)
        newer = named.get_latest_version()
        mappings = [
            MappingFactory(parent=source, from_concept=named, to_concept=other, map_type='SAME-AS'),
            MappingFactory(parent=source, from_concept=other, to_concept=named, map_type='SAME-AS'),
        ]
        holder = OrganizationCollectionFactory(version='HEAD')
        holder_expansion = ExpansionFactory(collection_version=holder, mnemonic='autoexpand-HEAD')
        holder.expansion_uri = holder_expansion.uri
        holder.save()
        holder_expansion.concepts.set([older, newer, other.get_latest_version()])
        holder_expansion.mappings.set([mapping.get_latest_version() for mapping in mappings])

        reference = CollectionReference(
            valueset=[holder.uri], code='X', reference_type='concepts', include=False,
            cascade={'method': SOURCE_TO_CONCEPTS, 'cascade_levels': 2}, transform='resourceVersions')
        reference.fetch_concepts()

        self.assertEqual((reference.expression, reference.resource_version), (newer.uri, newer.version))

    def test_generate_references_the_version_a_reference_names_is_the_one_named(self):
        source, _, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
        later = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v2', released=True)
        later.concepts.add(*Concept.objects.filter(parent=source).exclude(id=F('versioned_object_id')))
        for system, version in ((source.uri, 'v1'), (f'{source.uri}|v1', None), (f'{source.uri}v1/', None)):
            for transform in ('extensional', 'resourceVersions'):
                with self.subTest(system=system, version=version, transform=transform):
                    references = CollectionReference(
                        system=system, version=version, code=concept.mnemonic, created_by=source.created_by,
                        cascade={'method': 'sourcetoconcepts'}, transform=transform).generate_references()

                    self.assertEqual(len(references), 3)
                    self.assertEqual({ref.version for ref in references}, {'v1'})

    def test_expressions_naming_a_version_added_with_a_string_cascade_and_a_transform_are_expanded_in_it(self):
        """What a pinned add sends: the concept's URL within the version"""
        for transform in ('extensional', 'resourceVersions'):
            with self.subTest(transform=transform):
                source, release, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
                later = OrganizationSourceFactory(
                    organization=source.organization, mnemonic=source.mnemonic, version='v2', released=True)
                later.concepts.add(*Concept.objects.filter(parent=source).exclude(id=F('versioned_object_id')))
                head = OrganizationCollectionFactory(version='HEAD')
                head_expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
                head.expansion_uri = head_expansion.uri
                head.save()

                _, errors = head.add_expressions(
                    {'expressions': [f'{source.uri}v1/concepts/{concept.mnemonic}/']}, head.created_by,
                    SOURCE_TO_CONCEPTS, transform)

                self.assertEqual(errors, {})
                self.assertEqual({ref.version for ref in head.references.all()}, {'v1'})
                self.assertEqual(
                    sorted(head_expansion.concepts.values_list('id', flat=True)),
                    sorted(release.concepts.values_list('id', flat=True)))

    def test_exclusions_added_with_a_string_cascade_and_a_transform_are_saved_as_the_transform_leaves_them(self):
        """An exclusion splits out nothing: it isn't restored to what it was sent as, and is saved as on master"""
        for transform, version, is_pinned in (('extensional', 'HEAD', False), ('resourceVersions', 'v1', True)):
            with self.subTest(transform=transform):
                _, _, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
                head = OrganizationCollectionFactory(version='HEAD')

                head.add_expressions(
                    {'exclude': True, 'expressions': [concept.uri]}, head.created_by, SOURCE_TO_CONCEPTS, transform)

                excluded = head.references.get(reference_type='concepts', code=concept.mnemonic)
                self.assertFalse(excluded.include)
                self.assertEqual(excluded.version, version)
                self.assertEqual(excluded.expression != concept.uri, is_pinned)  # a resource version in the expression

    def test_generate_references_pins_a_resource_a_cascade_walked_in_head_to_head(self):
        """With a source_version override the walk isn't in the release: what it reached there may be in no release"""
        source, _, _, concept, _ = self.source_whose_head_moved_on_since_its_release()  # the concept HEAD didn't edit
        added = ConceptFactory(parent=source)  # after the release
        MappingFactory(parent=source, from_concept=concept, to_concept=added, map_type='SAME-AS')

        references = CollectionReference(
            system=source.uri, code=concept.mnemonic, created_by=source.created_by, transform='extensional',
            cascade={'method': 'sourcetoconcepts', 'source_version': 'HEAD'}).generate_references()

        versions = {ref.expression: ref.version for ref in references if ref.reference_type == 'concepts'}
        self.assertEqual(versions[concept.uri], 'v1')
        self.assertEqual(versions[added.uri], 'HEAD')

    def test_cascade_releases_pin_a_resource_of_another_repository_to_head(self):
        source, _, _, _, _ = self.source_whose_head_moved_on_since_its_release()
        other = OrganizationSourceFactory()
        held = ConceptFactory(parent=other)
        OrganizationSourceFactory(
            organization=other.organization, mnemonic=other.mnemonic, version='r1', released=True
        ).concepts.add(held.get_latest_version())

        releases = CascadeReleases(CollectionReference(system=source.uri, created_by=source.created_by))

        self.assertEqual(releases.name_for(held), HEAD)

    def test_generate_references_encodes_a_release_name_as_a_version_is_read(self):
        source, release, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
        release.version = 'v1+build'
        release.save()

        for transform in ('extensional', 'resourceVersions'):
            with self.subTest(transform=transform):
                references = self.cascade_and_transform(source, concept, transform)

                self.assertEqual({ref.version for ref in references}, {'v1%2Bbuild'})

    def test_generate_references_versionless_transform_names_the_release_not_a_newer_unreleased_version(self):
        source, _, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
        draft = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='draft', released=False)
        draft.concepts.add(*Concept.objects.filter(parent=source).exclude(id=F('versioned_object_id')))

        for transform in ('extensional', 'resourceVersions'):
            with self.subTest(transform=transform):
                references = self.cascade_and_transform(source, concept, transform)

                self.assertEqual({ref.version for ref in references}, {'v1'})

    def test_generate_references_versionless_transform_without_a_release_names_head(self):
        source, _, concept, _, _ = self.source_whose_head_moved_on_since_its_release(released=False)

        extensional = self.cascade_and_transform(source, concept, 'extensional')
        static = self.cascade_and_transform(source, concept, 'resourceVersions')

        self.assertEqual({(ref.version, ref.resource_version) for ref in extensional}, {('HEAD', None)})
        self.assertEqual({ref.version for ref in static}, {'HEAD'})
        self.assertTrue(all(ref.resource_version for ref in static))
        self.assertTrue(all(ref.resource_version in ref.expression for ref in static))

    def test_generate_references_versionless_transform_under_a_lock_names_the_locked_version(self):
        source, release, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
        later = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v2', released=True)
        later.concepts.add(*Concept.objects.filter(parent=source).exclude(id=F('versioned_object_id')))

        with patch.object(CollectionReference, 'get_locked_system_versions', return_value=[release]):
            references = self.cascade_and_transform(source, concept, 'extensional')

        self.assertEqual({ref.version for ref in references}, {'v1'})

    @staticmethod
    def release_holding_a_renamed_mapping(release_name='v1'):
        """A source whose mapping was updated with a new id: its HEAD row keeps the old id, the release (named
        `release_name`) holds the revision with the new one"""
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        child = ConceptFactory(parent=source)
        mapping = MappingFactory(parent=source, from_concept=concept, to_concept=child, map_type='SAME-AS')
        errors = Mapping.create_new_version_for(
            mapping.clone(), {'mnemonic': 'renamed', 'map_type': 'NARROWER-THAN'}, mapping.created_by)
        assert not errors, errors
        revision = Mapping.objects.get(versioned_object_id=mapping.id, mnemonic='renamed')
        release = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version=release_name, released=True)
        release.concepts.add(concept.get_latest_version(), child.get_latest_version())
        release.mappings.add(revision)
        return source, release, concept, child, mapping, revision

    def test_added_extensional_cascade_under_a_lock_names_the_locked_releases_own_mapping_id(self):
        source, release, concept, child, mapping, revision = self.release_holding_a_renamed_mapping()
        head = ExpansionTest.locked_auto_expansion(release)
        reference = CollectionReference(
            system=source.uri, code=concept.mnemonic, created_by=head.created_by,
            cascade={'method': 'sourcetoconcepts'}, transform='extensional')

        added, errors = head.add_references([reference], head.created_by)

        self.assertEqual(errors, {})
        self.assertEqual({ref.version for ref in added}, {'v1'})
        self.assertEqual(
            sorted((ref.reference_type, ref.code) for ref in added),
            sorted([('concepts', concept.mnemonic), ('concepts', child.mnemonic), ('mappings', 'renamed')]))
        self.assertEqual(
            {ref.expression for ref in added if ref.reference_type == 'mappings'},
            {mapping.uri.replace(f'/{mapping.mnemonic}/', '/renamed/')})
        self.assertEqual(
            list(Expansion.objects.get(uri=head.expansion_uri).mappings.values_list('id', flat=True)),
            [revision.id])

    def test_generate_references_names_the_locked_release_as_an_unlocked_one_is_stored(self):
        for name, stored in (('v1+rc', 'v1%2Brc'), ('v1.0-é', 'v1.0-é'), ('v1|rc', 'v1%7Crc')):
            with self.subTest(release=name):
                source, release, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
                release.version = name
                release.save()

                with patch.object(CollectionReference, 'get_locked_system_versions', return_value=[release]):
                    references = self.cascade_and_transform(source, concept, 'extensional')

                self.assertEqual(len(references), 3)
                self.assertEqual({ref.version for ref in references}, {stored})

    def test_added_cascade_under_a_lock_on_a_release_name_that_does_not_fit_once_escaped_is_refused(self):
        source, release, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
        release.version = 'é' * 43 + '+'
        release.save()
        for auto_expand in (True, False):
            with self.subTest(auto_expand=auto_expand):
                head = ExpansionTest.locked_auto_expansion(release)
                head.autoexpand_head = auto_expand
                head.save()
                reference = CollectionReference(
                    system=source.uri, code=concept.mnemonic, created_by=head.created_by,
                    cascade={'method': 'sourcetoconcepts'}, transform='extensional')

                added, errors = head.add_references([reference], head.created_by)

                self.assertEqual(added, [])
                self.assertEqual(len(errors), 3)
                self.assertEqual(head.references.count(), 0)

    def test_a_string_cascade_with_a_transform_saves_one_reference_to_a_renamed_mapping(self):
        """Not also the one the HEAD address names, which a build would read as another mapping (the old id)"""
        _, _, concept, _, _, revision = self.release_holding_a_renamed_mapping()
        for locked in (False, True):
            with self.subTest(locked=locked):
                head = OrganizationCollectionFactory(version='HEAD')
                head_expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
                head.expansion_uri = head_expansion.uri
                head.save()
                if locked:
                    head_expansion.evaluated_source_versions.add(revision.sources.get(version='v1'))

                _, errors = head.add_expressions(
                    {'expressions': [concept.uri]}, head.created_by, SOURCE_TO_CONCEPTS, 'extensional')

                self.assertEqual(errors, {})
                self.assertEqual(
                    sorted(head.references.filter(reference_type='mappings').values_list('code', 'version')),
                    [('renamed', 'v1')])
                self.assertEqual(list(head_expansion.mappings.values_list('id', flat=True)), [revision.id])
                head.references.all().delete()
                head_expansion.mappings.clear()
                head_expansion.concepts.clear()

    def test_an_exclusion_with_a_cascade_names_a_renamed_mapping_as_the_release_holds_it(self):
        """An exclusion names a renamed mapping by its id in the release, as the matching inclusion does"""
        _, _, concept, _, _, revision = self.release_holding_a_renamed_mapping()
        for transform in ('extensional', 'resourceVersions'):
            for locked in (False, True):
                with self.subTest(transform=transform, locked=locked):
                    head = OrganizationCollectionFactory(version='HEAD')
                    head_expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
                    head.expansion_uri = head_expansion.uri
                    head.save()
                    if locked:
                        head_expansion.evaluated_source_versions.add(revision.sources.get(version='v1'))
                    _, errors = head.add_expressions(
                        {'expressions': [concept.uri]}, head.created_by, SOURCE_TO_CONCEPTS, transform)
                    self.assertEqual(errors, {})
                    self.assertEqual(list(head_expansion.mappings.values_list('id', flat=True)), [revision.id])

                    _, errors = head.add_expressions(
                        {'expressions': [concept.uri], 'exclude': True},
                        head.created_by, SOURCE_TO_CONCEPTS, transform)

                    self.assertEqual(errors, {})
                    self.assertFalse(head_expansion.mappings.exists())
                    self.assertFalse(head_expansion.concepts.exists())
                    excluded = head.references.filter(include=False, reference_type='mappings')
                    # under a lock the exclusion keeps its cascade itself: no mapping reference of its own is saved
                    self.assertEqual(
                        list(excluded.values_list('code', flat=True)), [] if locked else ['renamed'])
                    for reference in excluded:
                        self.assertIn('/mappings/renamed/', reference.expression)

    def test_an_exclusion_naming_an_older_release_saves_its_renamed_mapping_as_found_there(self):
        source, _, concept, child, mapping, _ = self.release_holding_a_renamed_mapping()
        later = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v2', released=True)
        later.concepts.add(concept.get_latest_version(), child.get_latest_version())
        head = OrganizationCollectionFactory(version='HEAD')

        _, errors = head.add_expressions(
            {'expressions': [f'{source.uri}v1/concepts/{concept.mnemonic}/'], 'exclude': True},
            head.created_by, SOURCE_TO_CONCEPTS, 'extensional')

        self.assertEqual(errors, {})
        reference = head.references.get(reference_type='mappings')
        self.assertEqual((reference.code, reference.version), ('renamed', 'v1'))
        self.assertEqual(
            list(reference.get_mappings().values_list('versioned_object_id', flat=True)), [mapping.id])

    def test_cascade_releases_read_a_concepts_id_and_a_mappings_apart(self):
        releases = CascadeReleases(CollectionReference())
        releases.release_name = 'v1'
        releases.key = 'versioned_object_id'
        releases.codes['concepts'][7] = 'concept-in-v1'
        resource = Mapping(mnemonic='head-id', versioned_object_id=7)

        self.assertEqual(releases.code_for(resource, 'v1', 'mappings'), 'head-id')
        self.assertEqual(releases.code_for(resource, 'v1', 'concepts'), 'concept-in-v1')

    def test_generate_references_under_a_lock_on_a_long_multibyte_release_stores_it_as_it_is(self):
        source, release, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
        release.version = 'é' * 43  # 258 characters percent-encoded, 43 as it is
        release.save()

        with patch.object(CollectionReference, 'get_locked_system_versions', return_value=[release]):
            references = self.cascade_and_transform(source, concept, 'extensional')

        self.assertEqual({ref.version for ref in references}, {'é' * 43})

    def test_generate_references_under_a_lock_on_head_names_head(self):
        source, _, concept, _, _ = self.source_whose_head_moved_on_since_its_release()
        head_version = Source.objects.get(uri=source.uri)

        with patch.object(CollectionReference, 'get_locked_system_versions', return_value=[head_version]):
            references = self.cascade_and_transform(source, concept, 'extensional')

        self.assertEqual({ref.version for ref in references}, {'HEAD'})

    def test_generate_references_extensional_transform_with_an_unreleased_version_names_head(self):
        """An unreleased version holding the resource isn't what an unversioned reference resolves to"""
        source = OrganizationSourceFactory()
        draft = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v1')
        concept = ConceptFactory(parent=source)
        concept.sources.add(draft)

        references = self.cascade_and_transform(source, concept, 'extensional')

        concept_refs = [ref for ref in references if ref.reference_type == 'concepts']
        self.assertEqual(len(concept_refs), 1)
        self.assertEqual(concept_refs[0].version, 'HEAD')
        self.assertIsNone(concept_refs[0].resource_version)

    def test_get_concept_cascade_params_async_removes_max_results(self):
        reference = CollectionReference(cascade={'method': 'sourcemappings', 'max_results': 100})
        reference._async = True  # pylint: disable=protected-access

        params = reference.get_concept_cascade_params()

        self.assertIsNone(params['max_results'])

    def test_has_param_in_filter(self):
        reference = CollectionReference(filter=[{'property': 'excludeWildcard', 'value': 'false', 'op': '='}])
        self.assertTrue(reference.has_param_in_filter('excludeWildcard', get_falsy_values()))
        self.assertFalse(reference.has_param_in_filter('excludeFuzzy', get_falsy_values()))
        self.assertFalse(reference.has_param_in_filter('excludeWildcard', ['true']))
        self.assertFalse(reference.has_param_in_filter('q', get_falsy_values()))

    def test_apply_search_wildcard_and_fuzzy(self):
        reference = CollectionReference(
            filter=[
                {'property': 'excludeWildcard', 'value': 'false', 'op': '='},
                {'property': 'excludeFuzzy', 'value': 'false', 'op': '='},
                {'property': 'searchMapCodes', 'value': 'false', 'op': '='},
            ]
        )
        search = ConceptDocument.search()

        result = reference._apply_search(search, 'diabetes', ConceptDocument)  # pylint: disable=protected-access

        self.assertIsNotNone(result)

    def test_get_concepts_valueset_only_no_system(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(concept.get_latest_version())

        reference = CollectionReference(valueset=[collection.uri], created_by=collection.created_by)
        concepts, mappings = reference.get_concepts()

        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept.get_latest_version().id])
        self.assertEqual(mappings.count(), 0)

    @staticmethod
    def source_and_valueset_reference(valueset_uri, created_by=None):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        ConceptFactory(parent=source)
        reference = CollectionReference(
            system=source.uri, valueset=[valueset_uri], created_by=created_by or source.created_by)
        return concept, reference

    def test_get_concepts_system_and_expanded_valueset_narrows_to_the_valueset(self):
        valueset = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=valueset)
        valueset.expansion_uri = expansion.uri
        valueset.save()
        concept, reference = self.source_and_valueset_reference(valueset.uri)
        expansion.concepts.add(concept)

        concepts, _ = reference.get_concepts()

        self.assertEqual(list(concepts.values_list('id', flat=True)), [concept.id])
        self.assertEqual(reference.unapplied_valuesets, [])

    def test_get_concepts_system_and_valueset_that_cant_be_applied_finds_nothing(self):
        unexpanded = OrganizationCollectionFactory()
        private = OrganizationCollectionFactory(public_access=ACCESS_TYPE_NONE)
        expansion = ExpansionFactory(collection_version=private)
        private.expansion_uri = expansion.uri
        private.save()
        dangling = OrganizationCollectionFactory(expansion_uri='/orgs/nobody/collections/none/HEAD/expansions/e1/')
        outsider = UserProfileFactory()
        for valueset_uri, reason in (
                ('/orgs/nobody/collections/none/', REFERENCE_VALUESET_NOT_FOUND),
                (unexpanded.uri, REFERENCE_VALUESET_NOT_EXPANDED),
                (dangling.uri, REFERENCE_VALUESET_NOT_EXPANDED),
                (private.uri, REFERENCE_VALUESET_NOT_FOUND)):
            with self.subTest(valueset=valueset_uri):
                concept, reference = self.source_and_valueset_reference(valueset_uri, outsider)
                expansion.concepts.add(concept)

                concepts, mappings = reference.get_concepts()

                self.assertEqual(concepts.count(), 0)
                self.assertEqual(mappings.count(), 0)
                self.assertEqual(reference.unapplied_valuesets, [(valueset_uri, reason)])
                entry = {'url': valueset_uri, 'namespace': None, 'type': 'reference.valueset'}
                if reason == REFERENCE_VALUESET_NOT_EXPANDED:
                    entry['reason'] = reason
                self.assertEqual(reference.resolve_valueset_versions_with_unresolved[2], [entry])

    def test_get_concepts_one_valueset_that_cant_be_applied_among_others_finds_nothing(self):
        valueset = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=valueset)
        valueset.expansion_uri = expansion.uri
        valueset.save()
        concept = ConceptFactory().get_latest_version()
        expansion.concepts.add(concept)
        unexpanded = OrganizationCollectionFactory()

        reference = CollectionReference(valueset=[valueset.uri, unexpanded.uri], created_by=valueset.created_by)
        concepts, _ = reference.get_concepts()

        self.assertEqual(concepts.count(), 0)
        self.assertEqual(reference.unapplied_valuesets, [(unexpanded.uri, REFERENCE_VALUESET_NOT_EXPANDED)])

    def test_add_references_a_filter_saved_before_escaping_is_still_a_duplicate(self):
        source = OrganizationSourceFactory()
        collection = OrganizationCollectionFactory(autoexpand_head=False)
        earlier = CollectionReference(
            expression=f'{source.uri}concepts/?q=heart failure', collection=collection, system=source.uri,
            filter=[{'property': 'q', 'op': '=', 'value': 'heart failure'}])
        earlier.save()
        again = CollectionReference(system=source.uri, filter=[{'property': 'q', 'op': '=', 'value': 'heart failure'}])

        added, errors = collection.add_references([again], source.created_by)

        self.assertEqual(added, [])
        self.assertEqual(again.expression, earlier.expression)
        self.assertEqual(
            errors[earlier.expression][earlier.expression]['errors'][0]['description'], REFERENCE_ALREADY_EXISTS)
        self.assertEqual(collection.references.count(), 1)

    def test_add_references_cascade_and_transform_with_a_valueset_that_cant_be_applied_says_why(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        unexpanded = OrganizationCollectionFactory()
        collection = OrganizationCollectionFactory()
        reference = CollectionReference(
            system=source.uri, code=concept.mnemonic, valueset=[unexpanded.uri], cascade='sourcemappings',
            transform='resourceversions', created_by=source.created_by)
        self.assertTrue(reference.should_generate_multiple_references())

        added, errors = collection.add_references([reference], source.created_by)

        self.assertEqual(added, [])
        self.assertEqual(errors, {reference.expression: [
            f'The reference is not saved in collection {collection.name}: it would add nothing, as value set '
            f'{unexpanded.uri} has no default expansion']})
        self.assertEqual(collection.references.count(), 0)

    def test_get_unresolved_repo_versions_for_shows_the_reason_only_to_those_who_can_view_the_valueset(self):
        private = OrganizationCollectionFactory(public_access=ACCESS_TYPE_NONE)
        public = OrganizationCollectionFactory()
        member = UserProfileFactory()
        private.organization.members.add(member)
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory(), unresolved_repo_versions=[
            {'url': private.uri, 'namespace': None, 'type': 'reference.valueset', 'reason': 'valueset_not_expanded'},
            {'url': public.uri, 'namespace': None, 'type': 'reference.valueset', 'reason': 'valueset_not_expanded'},
            {'url': '/orgs/nobody/collections/none/', 'namespace': None, 'type': 'reference.valueset'},
        ])
        expansion.evaluated_collection_versions.add(private, public)  # as the build records the versions it resolved

        self.assertEqual(
            [entry.get('reason') for entry in expansion.get_unresolved_repo_versions_for(member)],
            ['valueset_not_expanded', 'valueset_not_expanded', None])
        self.assertEqual(
            [entry.get('reason') for entry in expansion.get_unresolved_repo_versions_for(UserProfileFactory())],
            [None, 'valueset_not_expanded', None])
        self.assertEqual(
            [entry.get('reason') for entry in expansion.get_unresolved_repo_versions_for(None)],
            [None, 'valueset_not_expanded', None])

        # judged by the version the build recorded: a private release of the public value set
        release = OrganizationCollectionFactory(
            organization=public.organization, mnemonic=public.mnemonic, version='v1', public_access=ACCESS_TYPE_NONE)
        expansion.evaluated_collection_versions.add(release)
        self.assertEqual(
            [entry.get('reason') for entry in expansion.get_unresolved_repo_versions_for(None)], [None, None, None])
        # a public recorded version of it too doesn't make the private one's reason readable: every one must be
        expansion.explicit_collection_versions.add(public)
        self.assertEqual(
            [entry.get('reason') for entry in expansion.get_unresolved_repo_versions_for(None)], [None, None, None])
        expansion.evaluated_collection_versions.remove(release)
        self.assertEqual(
            [entry.get('reason') for entry in expansion.get_unresolved_repo_versions_for(None)],
            [None, 'valueset_not_expanded', None])
        # one the build recorded no version of names nothing it found: not found, even to a member of its owner
        expansion.evaluated_collection_versions.clear()
        expansion.explicit_collection_versions.clear()
        self.assertEqual(
            [entry.get('reason') for entry in expansion.get_unresolved_repo_versions_for(member)], [None, None, None])

    def test_get_recorded_valueset_versions_are_those_the_build_recorded_that_the_entry_names(self):
        head = OrganizationCollectionFactory()
        v1, v2 = (OrganizationCollectionFactory(organization=head.organization, mnemonic=head.mnemonic, version=version)
                  for version in ('v1', 'v2'))
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        expansion.evaluated_collection_versions.add(v1, v2, OrganizationCollectionFactory())

        def versions(url, recorded=None):
            return {_version.id for _version in expansion.get_recorded_valueset_versions(
                {'url': url, 'namespace': None}, recorded)}

        self.assertEqual(versions(head.uri), {v1.id, v2.id})  # each version of it the build recorded
        self.assertEqual(versions(v1.uri), {v1.id})  # the one a URL names, alone
        self.assertEqual(versions(OrganizationCollectionFactory().uri), set())  # none recorded: not the one it is now
        self.assertEqual(versions('/orgs/nobody/collections/none/'), set())
        self.assertEqual(versions(v1.uri, [v2]), set())  # the recorded versions already read, when given
        # a canonical URL that names nothing now can't tell what failed, though a recorded value set carries it
        gone = 'https://example.org/fhir/ValueSet/gone'
        expansion.evaluated_collection_versions.add(OrganizationCollectionFactory(canonical_url=gone))
        with patch.object(Collection, 'resolve_reference_expression', return_value=(Collection(), None)):
            self.assertEqual(versions(gone), set())

    def test_get_reference_systems_resolves_each_reference_of_an_expression_includes_first(self):
        source = OrganizationSourceFactory()
        collection = OrganizationCollectionFactory()
        expression = f'{source.uri}concepts/fever/'

        def reference(include, system, expression_=expression):
            return CollectionReference.objects.create(
                collection=collection, expression=expression_, reference_type='concepts', system=system, code='fever',
                include=include)

        exclude, include = reference(False, source.uri), reference(True, source.uri)
        missing = reference(True, '/orgs/nobody/sources/none/')
        for system in (None, ''):  # no system: not one of them
            reference(True, system)
        reference(True, source.uri, f'{source.uri}concepts/cough/')  # another expression
        self.assertEqual(
            [(_reference.id, system.id if system else None)
             for _reference, system in collection.get_reference_systems(expression)],
            [(include.id, source.id), (missing.id, None), (exclude.id, source.id)])

    def test_add_references_a_direct_add_answers_for_a_cascade_that_cant_be_applied_with_the_same_expression(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        unexpanded = OrganizationCollectionFactory()
        collection = OrganizationCollectionFactory()
        cascading = CollectionReference(
            system=source.uri, code=concept.mnemonic, valueset=[unexpanded.uri], cascade='sourcemappings',
            transform='resourceversions', created_by=source.created_by)
        direct = CollectionReference(
            system=source.uri, code=concept.mnemonic, valueset=[unexpanded.uri], created_by=source.created_by)

        added, errors = collection.add_references([cascading, direct], source.created_by)

        self.assertEqual(cascading.expression, direct.expression)
        self.assertEqual([reference.id for reference in added], [direct.id])
        self.assertEqual(errors, {})

        # an exclusion of the same expression doesn't answer for the include
        cascading = CollectionReference(
            system=source.uri, code=concept.mnemonic, valueset=[unexpanded.uri], cascade='sourcemappings',
            transform='resourceversions', created_by=source.created_by)
        exclusion = CollectionReference(
            system=source.uri, code=concept.mnemonic, valueset=[unexpanded.uri], include=False,
            created_by=source.created_by)

        head = OrganizationCollectionFactory()
        added, errors = head.add_references([cascading, exclusion], source.created_by)

        self.assertEqual([reference.id for reference in added], [exclusion.id])
        self.assertEqual(list(errors), [cascading.expression])
        self.assertEqual(head.added_pairs, [[cascading.expression, errors[cascading.expression], None]])

    def test_add_references_records_a_filter_ocl_cant_apply_apart_from_one_that_matched_nothing(self):
        source = OrganizationSourceFactory()
        ConceptFactory(parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        reference = CollectionReference(
            system=source.uri, collection=collection, created_by=source.created_by, filter=[
                {'property': 'concept', 'op': 'is-a', 'value': 'x'},
                {'property': 'concept_class', 'op': 'regex', 'value': 'D.*'},
                {'property': 'datatype', 'op': '=', 'value': 'N/A'}])
        reference.expression = reference.build_expression()

        expansion.add_references([reference])

        self.assertEqual(expansion.concepts.count(), 0)
        self.assertEqual(reference.unresolved_reason, REFERENCE_FILTER_NOT_APPLIED)
        self.assertIn({
            'url': reference.expression, 'namespace': None, 'type': 'reference.filter', 'include': True,
            'reason': 'filter_not_applied',
            'filter': [{'property': 'concept', 'op': 'is-a'}, {'property': 'concept_class', 'op': 'regex'}]
        }, expansion.unresolved_repo_versions)
        # an exclusion building the same expression keeps the include's entry, and records its own
        exclusion = CollectionReference(
            system=source.uri, collection=collection, created_by=source.created_by, include=False,
            filter=reference.filter, expression=reference.expression)

        expansion.add_references([exclusion])

        self.assertEqual(
            sorted(entry['include'] for entry in expansion.unresolved_repo_versions
                   if entry['type'] == 'reference.filter'), [False, True])
        # a well-specified filter is evaluated: whatever it matches, it isn't one OCL couldn't apply
        evaluated = CollectionReference(
            system=source.uri, filter=[{'property': 'datatype', 'op': 'in', 'value': 'N/A,Text'}])
        self.assertEqual(evaluated.unapplied_filters, [])

    def test_add_references_on_an_auto_generated_expansion_ignores_saved_results_it_cant_apply(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        kept = ConceptFactory(parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='autoexpand-HEAD')
        self.assertTrue(expansion.is_auto_generated)
        expansion.concepts.add(kept)
        unexpanded = OrganizationCollectionFactory()
        for include, kwargs in (
                (True, {'filter': [{'property': 'concept', 'op': 'is-a', 'value': 'x'}], 'code': None}),
                (True, {'valueset': [unexpanded.uri]}),
                (False, {'filter': [{'property': 'concept', 'op': 'is-a', 'value': 'x'}], 'code': None}),
                (False, {'valueset': [unexpanded.uri], 'code': kept.mnemonic})):
            with self.subTest(include=include, kwargs=kwargs):
                # saved before references that can't be applied resolved to nothing
                reference = CollectionReference(
                    system=source.uri, collection=collection, created_by=source.created_by, include=include,
                    **{'code': concept.mnemonic, **kwargs})
                reference.expression = reference.build_expression()
                reference.save()
                reference.concepts.add(kept if not include else concept)

                expansion.add_references([reference])

                self.assertEqual(list(expansion.concepts.all()), [kept])
                reference.delete()

    def test_add_references_records_a_valueset_that_cant_be_applied(self):
        source = OrganizationSourceFactory()
        ConceptFactory(parent=source)
        unexpanded = OrganizationCollectionFactory()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        reference = CollectionReference(
            system=source.uri, valueset=[unexpanded.uri], collection=collection, created_by=source.created_by)

        expansion.add_references([reference])

        self.assertEqual(expansion.concepts.count(), 0)
        self.assertEqual(reference.unresolved_reason, REFERENCE_VALUESET_NOT_EXPANDED)
        self.assertIn(
            {'url': unexpanded.uri, 'namespace': reference.resolution_namespace, 'type': 'reference.valueset',
             'reason': REFERENCE_VALUESET_NOT_EXPANDED},
            expansion.unresolved_repo_versions)

    def test_resolve_valueset_versions_with_unresolved_resolves_explicit_and_evaluated(self):
        collection = OrganizationCollectionFactory()
        valueset_collection = OrganizationCollectionFactory()
        valueset_collection_v1 = OrganizationCollectionFactory(
            organization=valueset_collection.organization, mnemonic=valueset_collection.mnemonic, version='v1')
        for version in (valueset_collection, valueset_collection_v1):
            version.expansion_uri = ExpansionFactory(collection_version=version).uri
            version.save()

        reference = CollectionReference(
            collection=collection,
            valueset=[valueset_collection.uri, valueset_collection_v1.uri, None]
        )

        explicit, evaluated, unresolved = reference.resolve_valueset_versions_with_unresolved

        self.assertEqual(unresolved, [])
        self.assertEqual([version.id for version in evaluated], [valueset_collection.id])
        self.assertEqual([version.id for version in explicit], [valueset_collection_v1.id])

    def test_clean_builds_expression_when_none(self):
        reference = CollectionReference(expression=None, reference_type='concepts')
        reference.clean()
        self.assertEqual(reference.expression, '/concepts/')

    def test_filter_to_querystring_invalid_and_empty(self):
        self.assertIsNone(CollectionReference(filter='not-a-list').filter_to_querystring())
        self.assertIsNone(CollectionReference(filter=[]).filter_to_querystring())

    def test_get_allowed_filter_properties(self):
        concept_props = CollectionReference(reference_type='concepts').get_allowed_filter_properties()
        self.assertIn('concept_class', concept_props)
        self.assertIn('q', concept_props)

        mapping_props = CollectionReference(reference_type='mappings').get_allowed_filter_properties()
        self.assertIn('map_type', mapping_props)
        self.assertIn('q', mapping_props)

    def test_get_allowed_filter_properties_but_need_case_switch(self):
        props = list(
            CollectionReference(reference_type='concepts').get_allowed_filter_properties_but_need_case_switch())
        self.assertIn('conceptClass', props)
        self.assertIn('excludeWildcard', props)

    def test_get_related_uris(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        reference = CollectionReference(system=source.uri, created_by=source.created_by, code=concept.mnemonic)

        uris = reference.get_related_uris()

        self.assertEqual(uris, [concept.uri])

    def test_get_resolved_repo_versions_serialized_uses_valueset_cache(self):
        collection = OrganizationCollectionFactory()
        valueset_collection = OrganizationCollectionFactory()
        first_reference = CollectionReference(
            expression=f'{valueset_collection.uri}concepts/foo/', collection=collection,
            valueset=[valueset_collection.uri]
        )
        second_reference = CollectionReference(
            expression=f'{valueset_collection.uri}concepts/bar/', collection=collection,
            valueset=[valueset_collection.uri]
        )
        valueset_version_cache = {}

        with patch.object(
                Collection, 'resolve_reference_expression', wraps=Collection.resolve_reference_expression) as mock:
            first_reference.get_resolved_repo_versions_serialized(valueset_version_cache=valueset_version_cache)
            second_reference.get_resolved_repo_versions_serialized(valueset_version_cache=valueset_version_cache)

        self.assertEqual(mock.call_count, 1)

    def test_apply_filters_returns_queryset_unchanged_when_no_filter(self):
        reference = CollectionReference(filter=None)
        queryset = Concept.objects.none()

        result = reference._apply_filters(queryset, Concept)  # pylint: disable=protected-access

        self.assertIs(result, queryset)


class CollectionUtilsTest(OCLTestCase):
    def test_is_mapping(self):
        self.assertFalse(is_mapping(None))
        self.assertFalse(is_mapping(''))
        self.assertFalse(is_mapping('orgs/org-1/sources/source-1/mapping/'))

        self.assertTrue(is_mapping('orgs/org-1/sources/source-1/mappings/'))
        self.assertTrue(is_mapping('users/user-1/sources/source-1/mappings/'))
        self.assertTrue(is_mapping('users/user-1/collections/coll-1/mappings/'))
        self.assertTrue(is_mapping('/mappings/'))

    def test_is_concept(self):
        self.assertFalse(is_concept(None))
        self.assertFalse(is_concept(''))
        self.assertFalse(is_concept('orgs/org-1/sources/source-1/concept/'))

        self.assertTrue(is_concept('orgs/org-1/sources/source-1/concepts/'))
        self.assertTrue(is_concept('users/user-1/sources/source-1/concepts/'))
        self.assertTrue(is_concept('users/user-1/collections/coll-1/concepts/'))
        self.assertTrue(is_concept('/concepts/'))

    def test_is_version_specified(self):
        concept_head = ConceptFactory()
        concept_v1 = ConceptFactory(
            parent=concept_head.parent, version='v1', mnemonic=concept_head.mnemonic, versioned_object=concept_head
        )

        self.assertTrue(is_version_specified(concept_v1.uri))
        self.assertFalse(is_version_specified(concept_head.uri))

    def test_get_concept_by_expression(self):
        concept_head = ConceptFactory()
        concept_v1 = ConceptFactory(
            parent=concept_head.parent, version='v1', mnemonic=concept_head.mnemonic, versioned_object=concept_head
        )

        self.assertEqual(get_concept_by_expression(concept_head.uri), concept_head)
        self.assertEqual(get_concept_by_expression(concept_v1.uri), concept_v1)
        self.assertIsNone(get_concept_by_expression('/foobar/'))


class CollectionReferenceParserCascadeTest(OCLTestCase):
    def test_to_objects_cascades_related_references_now(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(parent=source, from_concept=concept1, to_concept=concept2, map_type='Same As')

        collection = OrganizationCollectionFactory()
        user = collection.created_by

        references = Collection.parse_expressions(
            {'expressions': [concept1.uri]}, user, cascade=SOURCE_TO_CONCEPTS, transform='extensional'
        )

        expressions = [reference.expression for reference in references]
        self.assertIn(concept2.uri, expressions)
        self.assertIn(mapping.uri, expressions)
        self.assertTrue(len(references) > 1)


class CollectionSerializersTest(OCLTestCase):
    @staticmethod
    def _request(query_string=''):
        request = Mock()
        request.query_params = QueryDict(query_string)
        request.path = '/collections/'
        return request

    def test_get_external_exports(self):
        collection = OrganizationCollectionFactory()
        self.assertEqual(CollectionVersionListSerializer.get_external_exports(collection), [])

    def test_collection_list_get_latest_released_version(self):
        collection = OrganizationCollectionFactory()
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1', released=True)

        serializer_included = CollectionListSerializer(
            context={'request': self._request('includeLatestReleasedVersion=true')})
        self.assertEqual(serializer_included.get_latest_released_version(collection), 'v1')

        serializer_excluded = CollectionListSerializer()
        self.assertIsNone(serializer_excluded.get_latest_released_version(collection))

    def test_collection_list_get_latest_released_version_returns_latest_of_many(self):
        collection = OrganizationCollectionFactory()
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1', released=True)
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v2', released=False)
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v3', released=True)

        serializer = CollectionListSerializer(
            context={'request': self._request('includeLatestReleasedVersion=true')})
        self.assertEqual(serializer.get_latest_released_version(collection), 'v3')

    def test_collection_list_get_latest_released_version_none_for_non_head(self):
        collection = OrganizationCollectionFactory()
        version = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1', released=True)

        serializer = CollectionListSerializer(
            context={'request': self._request('includeLatestReleasedVersion=true')})
        self.assertIsNone(serializer.get_latest_released_version(version))

    def test_collection_list_get_latest_released_version_none_when_no_released_version(self):
        collection = OrganizationCollectionFactory()
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1', released=False)

        serializer = CollectionListSerializer(
            context={'request': self._request('includeLatestReleasedVersion=true')})
        self.assertIsNone(serializer.get_latest_released_version(collection))

    def test_collection_list_latest_released_version_field_popped_unless_requested(self):
        self.assertNotIn('latest_released_version', CollectionListSerializer().fields)
        self.assertIn(
            'latest_released_version',
            CollectionListSerializer(context={'request': self._request('includeLatestReleasedVersion=true')}).fields
        )

    def test_prepare_object_supported_locales_as_comma_separated_string(self):
        serializer = CollectionCreateSerializer()
        collection = serializer.prepare_object(
            {'mnemonic': 'coll-locales', 'name': 'Coll Locales', 'supported_locales': 'en,es,fr'})
        self.assertEqual(collection.supported_locales, ['en', 'es', 'fr'])

    def test_prepare_object_invalid_json_string_kept_as_is(self):
        serializer = CollectionCreateSerializer()
        collection = serializer.prepare_object(
            {'mnemonic': 'coll-json', 'name': 'Coll Json', 'jurisdiction': 'not-json{'})
        self.assertEqual(collection.jurisdiction, 'not-json{')

    def test_update_invalid_expansion_url_skips_persist(self):
        collection = OrganizationCollectionFactory()
        collection.expansion_uri = f'{collection.uri}expansions/does-not-exist/'
        collection.save()

        serializer = CollectionDetailSerializer()
        serializer._errors = {}  # pylint: disable=protected-access
        result = serializer.update(collection, {})

        self.assertIn('expansion_url', serializer._errors)  # pylint: disable=protected-access
        self.assertIs(result, collection)

    def test_create_serializer_validate_invalid_released_value(self):
        serializer = CollectionCreateSerializer(data={
            'id': 'coll-invalid-released', 'name': 'Coll Invalid Released', 'released': 'notabool'
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn('released', serializer.errors)

    def test_get_distribution(self):
        collection = OrganizationCollectionFactory()
        serializer = CollectionSummaryFieldDistributionSerializer(
            context={'request': self._request('distribution=datatype,unknownField')})
        self.assertEqual(serializer.get_distribution(collection), {'datatype': []})

    def test_get_client_configs(self):
        collection = OrganizationCollectionFactory()
        serializer_included = CollectionDetailSerializer(
            context={'request': self._request('includeClientConfigs=true')})
        self.assertEqual(serializer_included.get_client_configs(collection), [])

        serializer_excluded = CollectionDetailSerializer()
        self.assertIsNone(serializer_excluded.get_client_configs(collection))

    def test_get_states_included(self):
        collection = OrganizationCollectionFactory()
        serializer = CollectionVersionDetailSerializer(
            context={'request': self._request('includeStates=true')})
        self.assertEqual(serializer.get_states(collection), collection.states)

    def test_get_tasks_included(self):
        collection = OrganizationCollectionFactory()
        serializer = CollectionVersionDetailSerializer(
            context={'request': self._request('includeTasks=true')})
        self.assertEqual(serializer.get_tasks(collection), collection.get_tasks_info())

    def test_version_tasks_and_states_show_its_expansion_build(self):
        version = OrganizationCollectionFactory(version='v1')
        expansion = ExpansionFactory(collection_version=version)
        if expansion.id == version.id:  # apart, so a lookup by the version's id can't find the build
            expansion = ExpansionFactory(collection_version=version)
        self.assertNotEqual(expansion.id, version.id)
        version.expansion_uri = expansion.uri
        version.save()
        build = Task.objects.create(
            id='task-build', name='core.common.tasks.seed_children_to_expansion', args=[expansion.id, True, True],
            state='STARTED', created_by=version.created_by)
        # newer: another expansion's build, whose id is the version's, and a task with the expansion's id first
        Task.objects.create(
            id='task-other-build', name='core.common.tasks.seed_children_to_expansion', args=[version.id, True],
            state='SUCCESS', created_by=version.created_by)
        Task.objects.create(
            id='task-other-name', name='core.common.tasks.delete_expansion', args=[expansion.id],
            state='FAILURE', created_by=version.created_by)

        tasks = CollectionVersionDetailSerializer(
            context={'request': self._request('includeTasks=true')}).get_tasks(version)
        states = CollectionVersionDetailSerializer(
            context={'request': self._request('includeStates=true')}).get_states(version)

        self.assertEqual(tasks['seeded_concepts']['id'], build.id)
        self.assertEqual(tasks['seeded_mappings']['id'], build.id)
        self.assertEqual(states['seeded_concepts'], 'STARTED')
        self.assertEqual(states['seeded_mappings'], 'STARTED')

    def test_get_resolved_repo_versions_not_included(self):
        serializer = CollectionReferenceSerializer()
        self.assertIsNone(serializer.get_resolved_repo_versions(Mock()))


class TasksTest(OCLTestCase):
    def test_count_tasks_release_their_lock_as_they_start(self):
        for task in [update_collection_active_concepts_count, update_collection_active_mappings_count,
                     update_source_active_concepts_count, update_source_active_mappings_count]:
            self.assertTrue(task.unlock_before_run(), task.name)

    # not a user an earlier test's request left behind
    @patch('core.common.models.get_current_authorized_user', Mock(return_value=None))
    @patch('core.common.tasks.update_collection_active_mappings_count.apply_async')
    @patch('core.common.tasks.update_collection_active_concepts_count.apply_async',
           side_effect=ConnectionError('broker unreachable'))
    def test_update_children_counts_a_failed_publish_stops_neither_the_caller_nor_the_other_count(
            self, concepts_apply_async_mock, mappings_apply_async_mock):
        collection = OrganizationCollectionFactory()

        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks(execute=True):
            collection.update_children_counts()

        concepts_apply_async_mock.assert_called_once_with((collection.id,), task_id=ANY, queue='concurrent')
        mappings_apply_async_mock.assert_called_once_with((collection.id,), task_id=ANY, queue='concurrent')
        # the one that wasn't queued leaves no task behind
        self.assertFalse(Task.objects.filter(id=concepts_apply_async_mock.call_args.kwargs['task_id']).exists())
        self.assertTrue(Task.objects.filter(id=mappings_apply_async_mock.call_args.kwargs['task_id']).exists())

    @patch('core.common.models.get_current_authorized_user', Mock(return_value=None))
    @patch('core.common.tasks.delete_search_documents.apply_async', Mock())
    @patch('core.common.tasks.update_source_active_concepts_count.apply_async', Mock())
    @patch('core.common.tasks.update_collection_active_mappings_count.apply_async')
    @patch('core.common.tasks.update_collection_active_concepts_count.apply_async')
    def test_a_purge_recounts_each_collection_version_holding_its_members_once(
            self, concepts_apply_async_mock, mappings_apply_async_mock):
        concepts = [ConceptFactory(parent=OrganizationSourceFactory()) for _ in range(3)]
        holders = []
        for _ in range(2):
            collection = OrganizationCollectionFactory()
            expansion = ExpansionFactory(collection_version=collection)
            collection.expansion_uri = expansion.uri
            collection.save()
            expansion.concepts.add(*concepts)
            holders.append(collection)
        ExpansionFactory(collection_version=holders[0]).concepts.add(*concepts)  # not a default: no recount of its own

        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks(execute=True):
            Concept.batch_delete(Concept.objects.filter(id__in=[concept.id for concept in concepts]))

        self.assertEqual(
            sorted(queued.args[0] for queued in concepts_apply_async_mock.call_args_list),
            sorted((holder.id,) for holder in holders))
        mappings_apply_async_mock.assert_not_called()
        self.assertFalse(Concept.objects.filter(id__in=[concept.id for concept in concepts]).exists())

    def test_a_rolled_back_savepoint_drops_its_recounts_and_the_rest_run_once(self):
        expansions, concepts = {}, {}
        for name in 'ABC':
            collection = OrganizationCollectionFactory()
            expansions[name] = ExpansionFactory(collection_version=collection)
            collection.expansion_uri = expansions[name].uri
            collection.save()
            concepts[name] = ConceptFactory()
            expansions[name].concepts.add(concepts[name])

        def queue(*names):  # what a hard delete of these expansions' members registers once it has run
            Expansion.before_members_delete('concepts', [concepts[name].id for name in names])()

        with patch.object(Collection, 'update_concepts_count', autospec=True) as update_concepts_count_mock, \
                self.captureOnCommitCallbacks(execute=True):
            queue('A')
            try:
                with transaction.atomic():
                    queue('B')
                    raise IntegrityError('rolled back')
            except IntegrityError:
                pass
            queue('A', 'C')

        self.assertEqual(
            sorted(recounted.args[0].id for recounted in update_concepts_count_mock.call_args_list),
            sorted([expansions['A'].collection_version_id, expansions['C'].collection_version_id]))

    def test_a_rolled_back_savepoint_that_registered_first_does_not_stop_the_later_recounts(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        concept = ConceptFactory()
        expansion.concepts.add(concept)

        with patch.object(Collection, 'update_concepts_count', autospec=True) as update_concepts_count_mock, \
                self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    Expansion.before_members_delete('concepts', [concept.id])()
                    raise IntegrityError('rolled back')
            except IntegrityError:
                pass
            Expansion.before_members_delete('concepts', [concept.id])()
            Expansion.before_members_delete('concepts', [concept.id])()

        self.assertEqual([recounted.args[0].id for recounted in update_concepts_count_mock.call_args_list],
                         [collection.id])

    def test_update_active_count_takes_its_turn_for_an_id_past_32_bits(self):
        # raises if the lock can't take the id
        self.assertIsNone(update_active_count(Collection, 2 ** 31 + 1, 'active_concepts'))

    def test_add_references_task(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        concept1 = ConceptFactory()
        concept2 = ConceptFactory()
        mapping1 = MappingFactory(
            parent=concept2.parent,
            from_concept=concept2.get_latest_version(),
            to_concept=concept1.get_latest_version()
        )
        mapping2 = MappingFactory()

        added_references, errors, unresolved = add_references(
            collection.created_by.id,
            {
                'expressions': [obj.get_latest_version().url for obj in [concept1, concept2, mapping2]]
            },
            collection.id,
            'sourcemappings'
        )

        self.assertEqual(len(added_references), 3)
        self.assertEqual(errors, {})
        self.assertEqual(unresolved, [])
        self.assertListEqual(
            sorted(list(
                collection.references.values_list('expression', flat=True)
            )),
            sorted([
                concept1.get_latest_version().url, concept2.get_latest_version().url,
                mapping2.get_latest_version().url,
            ])
        )
        self.assertEqual(mapping1.references.count(), 1)
        self.assertEqual(
            sorted(list(expansion.concepts.values_list('uri', flat=True))),
            sorted([concept1.get_latest_version().url, concept2.get_latest_version().url])
        )
        self.assertEqual(
            sorted(list(expansion.mappings.values_list('uri', flat=True))),
            sorted([mapping1.url, mapping2.get_latest_version().url])
        )
        self.assertEqual(expansion.unresolved_repo_versions, [])
        self.assertEqual(expansion.explicit_collection_versions.count(), 0)
        self.assertEqual(expansion.explicit_source_versions.count(), 3)
        self.assertEqual(
            sorted(list(expansion.explicit_source_versions.values_list('uri', flat=True))),
            sorted([concept1.parent.uri, concept2.parent.uri, mapping2.parent.uri])
        )

        added_references, errors, _ = add_references(
            collection.created_by.id,
            [
                {'system': 'http://foo-system.com', 'namespace': 'barbar', 'code': 'bar'},
                {'system': 'http://foo-system2.com|v1',
                 'valueset': ['http://foo-valueset.com', '/orgs/Org/collections/Collection/123/'],
                 'code': 'bar'},
            ],
            collection.id,
            'sourcemappings'
        )
        expansion.refresh_from_db()

        self.assertEqual(len(added_references), 2)
        self.assertEqual(errors, {})
        self.assertListEqual(
            sorted(list(
                collection.references.values_list('expression', flat=True)
            )),
            sorted([
                concept1.get_latest_version().url,
                concept2.get_latest_version().url,
                mapping2.get_latest_version().url,
                'http://foo-system.com/concepts/bar/',
                'http://foo-system2.com|v1/concepts/bar/'
            ])
        )
        self.assertEqual(
            sorted(list(expansion.concepts.values_list('uri', flat=True))),
            sorted([concept1.get_latest_version().url, concept2.get_latest_version().url])
        )
        self.assertEqual(
            sorted(list(expansion.mappings.values_list('uri', flat=True))),
            sorted([mapping1.url, mapping2.get_latest_version().url])
        )
        self.assertEqual(
            expansion.unresolved_repo_versions,
            [
                {'url': 'http://foo-system.com', 'type': 'reference.system', 'version': None, 'namespace': 'barbar'},
                {'url': 'http://foo-valueset.com', 'type': 'reference.valueset', 'namespace': collection.parent_url},
                {'url': '/orgs/Org/collections/Collection/123/', 'type': 'reference.valueset',
                 'namespace': collection.parent_url},
                {'url': 'http://foo-system2.com|v1', 'type': 'reference.system', 'version': None,
                 'namespace': collection.parent_url}
            ]
        )
        self.assertEqual(expansion.explicit_collection_versions.count(), 0)
        self.assertEqual(expansion.explicit_source_versions.count(), 3)
        self.assertEqual(
            sorted(list(expansion.explicit_source_versions.values_list('uri', flat=True))),
            sorted([concept1.parent.uri, concept2.parent.uri, mapping2.parent.uri])
        )

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task(self, export_collection_task):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        concept = ConceptFactory()
        mapping = MappingFactory()
        concept_latest_version = concept.get_latest_version()
        mapping_latest_version = mapping.get_latest_version()
        collection.add_expressions(
            {
                'expressions': [concept_latest_version.version_url, mapping_latest_version.version_url]
            },
            collection.created_by
        )

        self.assertEqual(collection.references.count(), 2)
        self.assertEqual(collection.expansion.concepts.count(), 1)
        self.assertEqual(collection.expansion.mappings.count(), 1)

        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, version='v1', mnemonic=collection.mnemonic
        )
        self.assertEqual(collection_v1.expansions.count(), 0)
        self.assertEqual(collection_v1.references.count(), 0)

        seed_children_to_new_version('collection', collection_v1.id, False)  # pylint: disable=no-value-for-parameter
        collection_v1.refresh_from_db()

        self.assertEqual(collection_v1.expansions.count(), 1)
        self.assertEqual(collection_v1.references.count(), 2)
        expansion = collection_v1.expansion
        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.mappings.count(), 1)
        export_collection_task.apply_async.assert_not_called()

    @staticmethod
    def head_locked_to_v1():
        """HEAD's expansion locks v1, whose concept version a later release v2 replaced"""
        source, old, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        head = ExpansionTest.locked_auto_expansion(v1)
        Expansion.objects.filter(uri=head.expansion_uri).update(parameters={'activeOnly': True})
        head.add_expressions({'expressions': [old.versioned_object.uri]}, head.created_by)
        version = OrganizationCollectionFactory(
            organization=head.organization, version='v1', mnemonic=head.mnemonic)
        return source, old, v1, v2, head, version

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_parameters_from_head_keep_heads_versions_through_a_rebuild(self, _):
        source, old, v1, _, head, version = self.head_locked_to_v1()
        self.assertEqual(list(head.expansion.concepts.all()), [old])

        seed_children_to_new_version('collection', version.id, False, expansion=parameters_from_head(version))  # pylint: disable=no-value-for-parameter

        version.refresh_from_db()
        expansion = version.expansion
        self.assertEqual(list(expansion.concepts.all()), [old])
        self.assertEqual(list(expansion.evaluated_source_versions.all()), [v1])
        self.assertEqual(expansion.parameters, {'activeOnly': True, 'system-version': f'{source.uri}|v1'})
        self.assertEqual(expansion.built_with, VERSION_EXPANSION_LATEST)
        self.assertFalse(expansion.is_automatic)
        self.assertEqual(list(version.references.first().concepts.all()), [old])

        expansion.seed_children(index=False, force_reevaluate=True)

        self.assertEqual(list(expansion.concepts.all()), [old])
        self.assertEqual(list(expansion.evaluated_source_versions.all()), [v1])

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_without_an_expansion_evaluates_the_default_parameters(self, _):
        _, old, _, v2, _, version = self.head_locked_to_v1()
        new = old.versioned_object.get_latest_version()

        seed_children_to_new_version('collection', version.id, False)  # pylint: disable=no-value-for-parameter

        version.refresh_from_db()
        expansion = version.expansion
        self.assertEqual(list(expansion.concepts.all()), [new])
        self.assertEqual(list(expansion.evaluated_source_versions.all()), [v2])
        self.assertEqual(expansion.parameters, {})
        self.assertTrue(expansion.is_automatic)
        self.assertEqual(list(version.references.first().concepts.all()), [new])

    @staticmethod
    def released_after_v0():
        """A collection with one reference, its v0, and its v1, not seeded yet"""
        collection = OrganizationCollectionFactory()
        collection.add_expressions(
            {'expressions': [ConceptFactory().get_latest_version().version_url]}, collection.created_by)
        OrganizationCollectionFactory(organization=collection.organization, mnemonic=collection.mnemonic, version='v0')
        return OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1')

    @staticmethod
    def changelogs_queued(queue_on_commit, version):
        return [call.args[1] for call in queue_on_commit.call_args_list
                if call.args[0] is collection_version_compare and call.args[1][1] == version.uri]

    @patch('core.common.tasks.export_collection')
    def test_a_version_s_changelog_waits_for_its_default_expansion_s_queued_build(self, _):
        version = self.released_after_v0()
        with override_settings(TEST_MODE=False), patch.object(seed_children_to_expansion, 'apply_async') as build, \
                patch.object(Task, 'queue_on_commit') as queue_on_commit, self.captureOnCommitCallbacks(execute=True):
            seed_children_to_new_version('collection', version.id)  # pylint: disable=no-value-for-parameter

        version.refresh_from_db()
        expansion = version.expansion
        self.assertTrue(expansion.is_processing)
        self.assertFalse(version.compares_now)
        self.assertEqual(self.changelogs_queued(queue_on_commit, version), [])

        def run_build():
            with patch.object(Task, 'queue_on_commit') as queued:
                seed_children_to_expansion.push_request(id=None, called_directly=False)  # as a worker runs it
                try:
                    seed_children_to_expansion.run(*build.call_args.args[0])
                finally:
                    seed_children_to_expansion.pop_request()
            return self.changelogs_queued(queued, version)

        prev_version_uri = version.prev_version.uri
        self.assertEqual(run_build(), [(prev_version_uri, version.uri, True, 4, 'json', True)])
        self.assertTrue(version.compares_now)
        saved = VersionChangelog.objects.create(
            version1_url=prev_version_uri, version2_url=version.uri, changelog={'x': 1})
        # a rebuild compares it again: what was saved was read from the members it held before
        self.assertEqual(run_build(), [(prev_version_uri, version.uri, True, 4, 'json', True)])
        self.assertFalse(VersionChangelog.objects.filter(id=saved.id).exists())

    @patch('core.common.tasks.export_collection')
    def test_a_version_s_changelog_is_queued_by_its_seed_when_its_default_is_built_inline(self, _):
        version = self.released_after_v0()
        with patch.object(Task, 'queue_on_commit') as queue_on_commit:
            seed_children_to_new_version('collection', version.id)  # pylint: disable=no-value-for-parameter

        self.assertEqual(len(self.changelogs_queued(queue_on_commit, version)), 1)

    def test_a_version_s_references_are_copied_whole_or_not_at_all(self):
        version = self.released_after_v0()
        head = version.head
        head.add_expressions({'expressions': [ConceptFactory().get_latest_version().version_url]}, head.created_by)
        self.assertEqual(head.references.count(), 2)
        clone = CollectionReference.clone
        calls = []

        def stops_on_the_second(reference, **kwargs):
            calls.append(reference.id)
            if len(calls) == 2:
                raise RuntimeError('worker stopped')
            return clone(reference, **kwargs)

        with patch.object(CollectionReference, 'clone', autospec=True, side_effect=stops_on_the_second), \
                self.assertRaises(RuntimeError):
            version.seed_references()

        self.assertEqual(version.references.count(), 0)
        version.seed_references()  # the rerun finds none, so copies all
        self.assertEqual(version.references.count(), 2)

    @patch('core.common.tasks.export_collection')
    def test_a_rerun_of_a_version_s_seed_copies_its_references_once_and_replaces_an_abandoned_default(self, _):
        version = self.released_after_v0()
        version.seed_references()
        abandoned = ExpansionFactory(
            collection_version=version, mnemonic='autoexpand-v1', is_automatic=True, is_processing=True)
        Collection.objects.filter(id=version.id).update(expansion_uri=abandoned.uri)
        self.assertTrue(abandoned.is_build_abandoned)

        seed_children_to_new_version('collection', version.id, False)  # pylint: disable=no-value-for-parameter

        version.refresh_from_db()
        self.assertEqual(version.references.count(), 1)
        self.assertNotEqual(version.expansion_uri, abandoned.uri)
        self.assertTrue(version.expansion.is_automatic)
        self.assertEqual(version.expansion.concepts.count(), 1)

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_evaluates_the_automatic_expansion_with_the_lock_toggle_off_too(self, _):
        _, old, _, _, head, version = self.head_locked_to_v1()
        new = old.versioned_object.get_latest_version()
        self.assertEqual(list(head.references.first().concepts.all()), [old])  # the results its copy would hold

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            seed_children_to_new_version('collection', version.id, False)  # pylint: disable=no-value-for-parameter
            version.refresh_from_db()
            fresh = version.cascade_children_to_expansion(
                expansion_data={'mnemonic': 'fresh', 'parameters': {}}, index=False)

        automatic = version.expansion
        self.assertTrue(automatic.is_automatic)
        self.assertEqual(
            list(automatic.concepts.values_list('id', flat=True)), list(fresh.concepts.values_list('id', flat=True)))
        self.assertEqual(list(automatic.concepts.all()), [new])

    @staticmethod
    def locked_system_version(expansion):
        return expansion.get_locked_system_version_parameter(
            Expansion.get_system_version_namespace(expansion.collection_version.parent_url), ExpansionEvaluation())

    def test_locked_system_version_parameter_keeps_sources_the_parameters_name(self):
        source, _, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        other = OrganizationSourceFactory()
        expansion = ExpansionFactory(
            collection_version=OrganizationCollectionFactory(),
            parameters={'system-version': f'{source.uri}|v2'})
        expansion.evaluated_source_versions.add(v1, other)

        self.assertEqual(self.locked_system_version(expansion), f'{source.uri}|v2,{other.uri}|HEAD')

    def test_locked_system_version_parameter_locks_a_source_only_an_unreadable_entry_names(self):
        source, _, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        for entry in (f'{source.uri}|v1|v2', f'{source.uri}|%00'):
            with self.subTest(entry=entry):
                expansion = ExpansionFactory(
                    collection_version=OrganizationCollectionFactory(), parameters={'system-version': entry})
                expansion.evaluated_source_versions.add(v1)

                self.assertEqual(self.locked_system_version(expansion), f'{entry},{source.uri}|v1')

    def test_locked_system_version_parameter_encodes_a_version_with_a_pipe(self):
        collection = OrganizationCollectionFactory()
        for canonical_url in (None, 'https://piped.example.org/cs'):
            with self.subTest(canonical_url=canonical_url):
                head = OrganizationSourceFactory(organization=collection.organization, canonical_url=canonical_url)
                piped = OrganizationSourceFactory(
                    mnemonic=head.mnemonic, organization=head.organization, canonical_url=canonical_url,
                    version='v1|v2', released=True)
                OrganizationSourceFactory(
                    mnemonic=head.mnemonic, organization=head.organization, canonical_url=canonical_url,
                    version='v3', released=True)
                expansion = ExpansionFactory(collection_version=collection, parameters={})
                expansion.evaluated_source_versions.add(piped)

                locked = self.locked_system_version(expansion)
                self.assertEqual(locked, f'{canonical_url or head.uri}|v1%7Cv2')
                self.assertEqual(Expansion.resolve_system_version_entries(
                    locked, Expansion.get_system_version_namespace(collection.parent_url))[0][1].id, piped.id)

    def test_locked_system_version_parameter_reads_a_stored_key_with_spaces(self):
        source, _, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        other = OrganizationSourceFactory()
        expansion = ExpansionFactory(
            collection_version=OrganizationCollectionFactory(),
            parameters={'system - version': f'{source.uri}|v2'})
        expansion.evaluated_source_versions.add(v1, other)

        self.assertEqual(self.locked_system_version(expansion), f'{source.uri}|v2,{other.uri}|HEAD')

    def test_locked_system_version_parameter_keeps_a_source_named_with_a_version_that_doesnt_resolve(self):
        source, _, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        for entry in (f'{source.uri}|v9', f'{source.uri}v9/'):
            with self.subTest(entry=entry):
                expansion = ExpansionFactory(
                    collection_version=OrganizationCollectionFactory(), parameters={'system-version': entry})
                expansion.evaluated_source_versions.add(v1)

                self.assertEqual(self.locked_system_version(expansion), entry)

    def test_locked_system_version_parameter_never_adds_a_conflict(self):
        source, _, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        expansion = ExpansionFactory(
            collection_version=OrganizationCollectionFactory(), parameters={'system-version': 'https://a.org|v1'})
        expansion.evaluated_source_versions.add(v1)

        def conflicts(value, namespace=None):  # pylint: disable=unused-argument
            return {source.uri: []} if source.uri in value else {}

        with patch.object(Expansion, 'get_system_version_conflicts', side_effect=conflicts):
            self.assertEqual(self.locked_system_version(expansion), 'https://a.org|v1')

    def test_locked_system_version_parameter_names_the_ocl_url_when_the_canonical_url_resolves_elsewhere(self):
        source = OrganizationSourceFactory(canonical_url='https://example.com/cs')
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        expansion.evaluated_source_versions.add(source)

        with patch.object(ExpansionEvaluation, 'resolve', return_value=(Mock(id=None), None)):
            self.assertEqual(self.locked_system_version(expansion), f'{source.uri}|HEAD')

    @staticmethod
    def head_with_head_concept_member():
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='autoexpand-HEAD')
        collection.expansion_uri = expansion.uri
        collection.save()
        concept = ConceptFactory()
        collection.add_expressions({'expressions': [concept.uri]}, collection.created_by)
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, version='v1', mnemonic=collection.mnemonic)
        return expansion, concept, collection_v1

    @patch('core.collections.models.batch_index_resources')
    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_swaps_head_resources_in_references(self, _, batch_index_resources_mock):
        expansion, concept, collection_v1 = self.head_with_head_concept_member()
        self.assertEqual(list(expansion.concepts.all()), [concept])

        seed_children_to_new_version('collection', collection_v1.id, False)  # pylint: disable=no-value-for-parameter

        collection_v1.refresh_from_db()
        latest = concept.get_latest_version()
        reference = collection_v1.references.first()
        self.assertEqual(list(collection_v1.expansion.concepts.all()), [latest])
        self.assertEqual(list(reference.concepts.all()), [latest])

        with self.captureOnCommitCallbacks(execute=True):
            collection_v1.delete_references([reference.expression])
        self.assertFalse(collection_v1.expansion.concepts.exists())
        batch_index_resources_mock.apply_async.assert_called_once_with(
            ('concept', {'id__in': [latest.id]}), queue='indexing', permanent=False)

    @staticmethod
    def head_cascading_past_the_cap():
        """HEAD references a root with 3 children, one with a child, capped at 3: a capped cascade stops before it"""
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source, mnemonic='root')
        children = [ConceptFactory(parent=source, mnemonic=f'child{index}') for index in range(3)]
        HierarchicalConcepts.objects.bulk_create(
            [HierarchicalConcepts(child_id=child.id, parent_id=root.id) for child in children])
        grandchild = ConceptFactory(parent=source, mnemonic='grandchild')
        HierarchicalConcepts.objects.create(child_id=grandchild.id, parent_id=children[0].id)
        head = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
        head.expansion_uri = expansion.uri
        head.save()
        head.add_references([CollectionReference(
            system=source.uri, code=root.mnemonic, reference_type='concepts', created_by=head.created_by,
            cascade={'method': SOURCE_TO_CONCEPTS, 'max_results': 3})], head.created_by)
        version = OrganizationCollectionFactory(organization=head.organization, version='v1', mnemonic=head.mnemonic)
        return grandchild, version

    @patch('core.common.tasks.export_collection')
    def test_rebuild_keeps_members_past_the_cascade_cap_as_creation_does(self, _):
        grandchild, version = self.head_cascading_past_the_cap()

        seed_children_to_new_version('collection', version.id, False)  # pylint: disable=no-value-for-parameter
        version.refresh_from_db()
        expansion = version.expansion
        self.assertEqual(expansion.concepts.count(), 5)
        self.assertTrue(expansion.concepts.filter(versioned_object_id=grandchild.versioned_object_id).exists())

        expansion.seed_children(index=False, force_reevaluate=True)

        self.assertEqual(expansion.concepts.count(), 5)
        self.assertTrue(expansion.concepts.filter(versioned_object_id=grandchild.versioned_object_id).exists())

    @patch('core.common.tasks.export_collection')
    def test_rebuild_keeps_valueset_only_members_after_the_toggle_is_turned_off(self, _):
        valueset = OrganizationCollectionFactory()
        _, concept = self.valueset_release(valueset, 'v1')
        head = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
        head.expansion_uri = expansion.uri
        head.save()
        reference = CollectionReference(
            expression=valueset.uri, collection=head, valueset=[valueset.uri], reference_type='concepts')
        reference.clean()
        reference.save()
        version = OrganizationCollectionFactory(organization=head.organization, version='v1', mnemonic=head.mnemonic)
        seed_children_to_new_version('collection', version.id, False)  # pylint: disable=no-value-for-parameter
        version.refresh_from_db()
        expansion = version.expansion
        self.assertEqual(list(expansion.concepts.all()), [concept])

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            expansion.seed_children(index=False, force_reevaluate=True)

        self.assertEqual(list(expansion.concepts.all()), [concept])

    @patch('core.common.tasks.export_collection')
    def test_rebuild_keeps_members_past_the_cascade_cap_after_the_toggle_is_turned_off(self, _):
        grandchild, version = self.head_cascading_past_the_cap()
        seed_children_to_new_version('collection', version.id, False)  # pylint: disable=no-value-for-parameter
        version.refresh_from_db()
        expansion = version.expansion
        member_ids = set(expansion.concepts.values_list('id', flat=True))

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            expansion.seed_children(index=False, force_reevaluate=True)

        self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), member_ids)
        self.assertTrue(expansion.concepts.filter(versioned_object_id=grandchild.versioned_object_id).exists())

    @patch('core.common.tasks.export_collection')
    def test_rebuild_of_an_expansion_built_with_the_toggle_off_stays_capped_once_it_is_on(self, _):
        grandchild, version = self.head_cascading_past_the_cap()
        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            seed_children_to_new_version('collection', version.id, False)  # pylint: disable=no-value-for-parameter
        version.refresh_from_db()
        expansion = version.expansion
        self.assertIsNone(expansion.built_with)
        member_ids = set(expansion.concepts.values_list('id', flat=True))
        self.assertFalse(expansion.concepts.filter(versioned_object_id=grandchild.versioned_object_id).exists())
        other = ExpansionFactory(collection_version=version, mnemonic='other')
        Collection.objects.filter(id=version.id).update(expansion_uri=other.uri)
        expansion = Expansion.objects.get(id=expansion.id)

        expansion.seed_children(index=False, force_reevaluate=True)

        self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), member_ids)

    @patch('core.common.tasks.export_collection')
    def test_rebuild_keeps_members_past_the_cascade_cap_when_another_expansion_is_the_default(self, _):
        grandchild, version = self.head_cascading_past_the_cap()
        seed_children_to_new_version('collection', version.id, False)  # pylint: disable=no-value-for-parameter
        version.refresh_from_db()
        expansion = version.expansion
        member_ids = set(expansion.concepts.values_list('id', flat=True))
        other = ExpansionFactory(collection_version=version, mnemonic='other')
        Collection.objects.filter(id=version.id).update(expansion_uri=other.uri)
        expansion = Expansion.objects.get(id=expansion.id)
        self.assertFalse(expansion.is_default)

        expansion.seed_children(index=False, force_reevaluate=True)

        self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), member_ids)
        self.assertTrue(expansion.concepts.filter(versioned_object_id=grandchild.versioned_object_id).exists())

    @patch('core.common.tasks.export_collection')
    def test_rebuild_cascades_without_a_result_cap_as_creation_does(self, _):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='root')
        head = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
        head.expansion_uri = expansion.uri
        head.save()
        head.add_references([CollectionReference(
            system=source.uri, code=concept.mnemonic, reference_type='concepts', created_by=head.created_by,
            cascade={'method': SOURCE_TO_CONCEPTS})], head.created_by)
        version = OrganizationCollectionFactory(organization=head.organization, version='v1', mnemonic=head.mnemonic)
        cascade = Concept.cascade

        with patch.object(Concept, 'cascade', autospec=True, side_effect=cascade) as cascade_mock:
            seed_children_to_new_version('collection', version.id, False)  # pylint: disable=no-value-for-parameter
            version.refresh_from_db()
            created = [call.kwargs.get('max_results', 1000) for call in cascade_mock.call_args_list]
            cascade_mock.reset_mock()
            version.expansion.seed_children(index=False, force_reevaluate=True)
            rebuilt = [call.kwargs.get('max_results', 1000) for call in cascade_mock.call_args_list]

        self.assertTrue(created)
        self.assertEqual(set(created), {None})
        self.assertEqual(set(rebuilt), {None})

    @patch('core.common.tasks.export_collection')
    def test_rebuild_keeps_the_resource_versions_a_head_resolved_version_was_created_with(self, _):
        for built_with in (VERSION_EXPANSION_LOCK, VERSION_EXPANSION_LATEST):
            with self.subTest(built_with=built_with):
                _, concept, collection_v1 = self.head_with_head_concept_member()
                if built_with == VERSION_EXPANSION_LOCK:
                    build_with_lock(collection_v1)
                else:
                    seed_children_to_new_version('collection', collection_v1.id, False)  # pylint: disable=no-value-for-parameter
                collection_v1.refresh_from_db()
                latest = concept.get_latest_version()
                expansion = collection_v1.expansion
                self.assertEqual(list(expansion.concepts.all()), [latest])

                expansion.seed_children(index=False, force_reevaluate=True)

                self.assertEqual(expansion.built_with, built_with)
                self.assertEqual(list(expansion.concepts.all()), [latest])
                self.assertEqual(list(collection_v1.references.first().concepts.all()), [latest])

                with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
                    expansion.seed_children(index=False, force_reevaluate=True)
                self.assertEqual(list(expansion.concepts.all()), [latest])

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_evaluates_references_while_head_expansion_is_processing(self, _):
        for from_head in (False, True):
            with self.subTest(from_head=from_head):
                expansion, concept, collection_v1 = self.head_with_head_concept_member()
                Expansion.objects.filter(id=expansion.id).update(parameters={'activeOnly': True})
                # the request took HEAD's parameters; HEAD's rebuild started before the seed ran
                expansion_data = parameters_from_head(collection_v1) if from_head else None
                Expansion.objects.filter(id=expansion.id).update(is_processing=True)

                seed_children_to_new_version(  # pylint: disable=no-value-for-parameter
                    'collection', collection_v1.id, False, expansion=expansion_data)

                collection_v1.refresh_from_db()
                latest = concept.get_latest_version()
                built = collection_v1.expansion
                self.assertFalse(built.is_processing)
                # nothing sent: the default parameters, not HEAD's
                self.assertEqual(
                    built.parameters,
                    {'activeOnly': True, 'system-version': f'{concept.parent.uri}|HEAD'} if from_head else {})
                self.assertEqual(list(built.concepts.all()), [latest])
                self.assertEqual(list(collection_v1.references.first().concepts.all()), [latest])

    @patch('core.collections.models.Expansion.is_health_on', Mock(return_value=False))
    @patch('core.collections.models.batch_index_resources')
    @patch('core.collections.models.readd_references_to_expansion_on_references_removal')
    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_evaluates_references_while_a_removal_awaits_its_readd(self, _, readd_mock, __):
        readd_mock.name = 'core.common.tasks.readd_references_to_expansion_on_references_removal'
        source = OrganizationSourceFactory()
        shared = ConceptFactory(parent=source, mnemonic='shared')
        other = ConceptFactory(parent=source, mnemonic='other')
        head = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
        head.expansion_uri = expansion.uri
        head.save()
        head.add_expressions({'expressions': [shared.uri]}, head.created_by)
        head.add_expressions({'expressions': [source.uri + 'concepts/']}, head.created_by)

        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks(execute=True):
            head.delete_references([shared.uri])
        self.assertTrue(readd_mock.apply_async.called)
        self.assertTrue(Task.unfinished_readd_references_tasks().filter(args__0=expansion.id).exists())
        self.assertEqual(list(expansion.concepts.values_list('mnemonic', flat=True)), ['other'])

        collection_v1 = OrganizationCollectionFactory(
            organization=head.organization, version='v1', mnemonic=head.mnemonic)
        seed_children_to_new_version('collection', collection_v1.id, False)  # pylint: disable=no-value-for-parameter

        collection_v1.refresh_from_db()
        self.assertEqual(
            sorted(collection_v1.expansion.concepts.values_list('id', flat=True)),
            sorted([shared.get_latest_version().id, other.get_latest_version().id]))

    def test_readd_stays_unfinished_until_it_succeeds(self):
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        task = Task.new(
            user=expansion.collection_version.created_by,
            name='readd_references_to_expansion_on_references_removal', args=[expansion.id, [1]])
        self.assertTrue(Task.unfinished_readd_references_tasks().filter(args__0=expansion.id).exists())

        Task.objects.filter(id=task.id).update(state='FAILURE')
        self.assertTrue(Task.unfinished_readd_references_tasks().filter(args__0=expansion.id).exists())

        Task.objects.filter(id=task.id).update(state='SUCCESS')
        self.assertFalse(Task.unfinished_readd_references_tasks().filter(args__0=expansion.id).exists())

    def test_successful_readd_clears_only_older_unfinished_readds_of_that_expansion(self):
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        other = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        name = 'core.common.tasks.readd_references_to_expansion_on_references_removal'
        user = expansion.collection_version.created_by
        older = Task.new(user=user, name=name, args=[expansion.id, [1]], state='FAILURE')
        older_running = Task.new(user=user, name=name, args=[expansion.id, [4]], state='STARTED')
        older_other = Task.new(user=user, name=name, args=[other.id, [1]], state='FAILURE')
        current = Task.new(user=user, name=name, args=[expansion.id, [2]], state='STARTED')
        newer = Task.new(user=user, name=name, args=[expansion.id, [3]], state='PENDING')

        current.clear_superseded_readd_references_tasks()

        remaining = set(Task.objects.filter(
            id__in=[older.id, older_running.id, older_other.id, current.id, newer.id]).values_list('id', flat=True))
        self.assertEqual(remaining, {older_running.id, older_other.id, current.id, newer.id})

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_evaluates_valueset_references_while_head_expansion_is_processing(self, _):
        valueset = OrganizationCollectionFactory()
        valueset_expansion = ExpansionFactory(collection_version=valueset)
        valueset.expansion_uri = valueset_expansion.uri
        valueset.save()
        concept = ConceptFactory().get_latest_version()
        valueset_expansion.concepts.add(concept)
        head = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD', is_processing=True)
        head.expansion_uri = expansion.uri
        head.save()
        reference = CollectionReference(
            expression=valueset.uri, collection=head, valueset=[valueset.uri], reference_type='concepts')
        reference.clean()
        reference.save()
        reference.concepts.add(concept)
        collection_v1 = OrganizationCollectionFactory(
            organization=head.organization, version='v1', mnemonic=head.mnemonic)

        seed_children_to_new_version('collection', collection_v1.id, False)  # pylint: disable=no-value-for-parameter

        collection_v1.refresh_from_db()
        self.assertEqual(list(collection_v1.expansion.concepts.all()), [concept])
        self.assertEqual(list(collection_v1.references.first().concepts.all()), [concept])

    @staticmethod
    def valueset_release(valueset, version):
        release = OrganizationCollectionFactory(
            organization=valueset.organization, mnemonic=valueset.mnemonic, version=version, released=True)
        expansion = ExpansionFactory(collection_version=release)
        release.expansion_uri = expansion.uri
        release.save()
        concept = ConceptFactory().get_latest_version()
        expansion.concepts.add(concept)
        return release, concept

    def head_locking_a_valueset_while_processing(self):
        """HEAD's expansion, still processing, locks the value set at v1; v2 is newer"""
        valueset = OrganizationCollectionFactory()
        locked, locked_concept = self.valueset_release(valueset, 'v1')
        newer, newer_concept = self.valueset_release(valueset, 'v2')
        head = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD', is_processing=True)
        expansion.evaluated_collection_versions.add(locked)
        head.expansion_uri = expansion.uri
        head.save()
        reference = CollectionReference(
            expression=valueset.uri, collection=head, valueset=[valueset.uri], reference_type='concepts')
        reference.clean()
        reference.save()
        collection_v1 = OrganizationCollectionFactory(
            organization=head.organization, version='v1', mnemonic=head.mnemonic)
        return collection_v1, (locked, locked_concept), (newer, newer_concept)

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_without_an_expansion_evaluates_valuesets_afresh_while_head_expansion_is_processing(
            self, _):
        collection_v1, _, (newer, newer_concept) = self.head_locking_a_valueset_while_processing()

        seed_children_to_new_version('collection', collection_v1.id, False)  # pylint: disable=no-value-for-parameter

        collection_v1.refresh_from_db()
        built = collection_v1.expansion
        self.assertEqual(list(built.concepts.all()), [newer_concept])
        self.assertEqual(list(built.evaluated_collection_versions.all()), [newer])

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_parameters_from_head_keep_heads_valueset_lock_under_the_rules(self, _):
        Toggle.objects.update_or_create(
            name=EXPANSION_FHIR_RULES_TOGGLE, defaults={'dev': True, 'is_active': True})
        collection_v1, (locked, locked_concept), (newer, _) = self.head_locking_a_valueset_while_processing()
        head_expansion = collection_v1.head.expansion
        Expansion.objects.filter(id=head_expansion.id).update(is_processing=False)
        expansion_data = parameters_from_head(collection_v1)  # the request read HEAD before its rebuild started
        Expansion.objects.filter(id=head_expansion.id).update(is_processing=True)

        seed_children_to_new_version(  # pylint: disable=no-value-for-parameter
            'collection', collection_v1.id, False, expansion=expansion_data)

        collection_v1.refresh_from_db()
        built = collection_v1.expansion
        self.assertEqual(built.parameters['default-valueset-version'], f'{locked.versioned_object_url}|v1')
        self.assertEqual(list(built.concepts.all()), [locked_concept])
        self.assertEqual(list(built.evaluated_collection_versions.all()), [locked])
        self.assertNotIn(newer, built.evaluated_collection_versions.all())

    def head_with_valueset_reference(self, lock):
        head = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
        expansion.evaluated_collection_versions.add(lock)
        head.expansion_uri = expansion.uri
        head.save()
        valueset = drop_version(lock.uri)
        reference = CollectionReference(
            expression=valueset, collection=head, valueset=[valueset], reference_type='concepts')
        reference.clean()
        reference.save()
        return head, expansion

    @patch('core.common.tasks.export_collection')
    def test_rebuild_keeps_the_valueset_locks_a_version_was_created_with(self, _):
        valueset = OrganizationCollectionFactory()
        locked, locked_concept = self.valueset_release(valueset, 'v1')
        head, _ = self.head_with_valueset_reference(locked)
        version = OrganizationCollectionFactory(organization=head.organization, version='v1', mnemonic=head.mnemonic)
        build_with_lock(version)
        self.valueset_release(valueset, 'v2')
        version.refresh_from_db()

        for is_locked in (True, False):
            with self.subTest(is_locked=is_locked), \
                    patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=is_locked):
                expansion = Expansion.objects.get(uri=version.expansion_uri)
                expansion.seed_children(index=False, force_reevaluate=True)

                self.assertEqual(list(expansion.concepts.all()), [locked_concept])
                self.assertEqual(list(expansion.evaluated_collection_versions.all()), [locked])

    @patch('core.common.tasks.export_collection')
    def test_a_failed_rebuild_keeps_the_valueset_locks_a_version_was_created_with(self, _):
        valueset = OrganizationCollectionFactory()
        locked, locked_concept = self.valueset_release(valueset, 'v1')
        head, _ = self.head_with_valueset_reference(locked)
        version = OrganizationCollectionFactory(organization=head.organization, version='v1', mnemonic=head.mnemonic)
        build_with_lock(version)
        self.valueset_release(valueset, 'v2')
        version.refresh_from_db()
        expansion = Expansion.objects.get(uri=version.expansion_uri)

        with patch.object(
                CollectionReference, 'resolve_valueset_versions_with_unresolved', new_callable=PropertyMock,
                side_effect=ValueError('evaluation failed')), self.assertRaises(ValueError):
            seed_children_to_expansion(expansion.id, False, True)

        expansion.refresh_from_db()
        self.assertIsNotNone(expansion.build_failed_at)
        self.assertEqual(list(expansion.evaluated_collection_versions.all()), [locked])

        seed_children_to_expansion(expansion.id, False, True)

        expansion.refresh_from_db()
        self.assertIsNone(expansion.build_failed_at)
        self.assertEqual(list(expansion.concepts.all()), [locked_concept])
        self.assertEqual(list(expansion.evaluated_collection_versions.all()), [locked])

    def lock_built_version(self):
        """A version built with lock from a HEAD that references a value set, then a newer release of it. Its
        expansion also holds a value set lock and a source version lock that its references don't use"""
        valueset = OrganizationCollectionFactory()
        locked, locked_concept = self.valueset_release(valueset, 'v1')
        head, _ = self.head_with_valueset_reference(locked)
        version = OrganizationCollectionFactory(organization=head.organization, version='v1', mnemonic=head.mnemonic)
        build_with_lock(version)
        self.valueset_release(valueset, 'v2')
        version.refresh_from_db()
        expansion = Expansion.objects.get(uri=version.expansion_uri)
        unused, _ = self.valueset_release(OrganizationCollectionFactory(), 'v1')
        source_version = OrganizationSourceFactory(version='v1')
        expansion.evaluated_collection_versions.add(unused)
        expansion.evaluated_source_versions.add(source_version)
        return expansion, locked_concept, (locked, unused, source_version)

    @staticmethod
    def locks(expansion):
        return (sorted(expansion.evaluated_collection_versions.values_list('id', flat=True)),
                sorted(expansion.evaluated_source_versions.values_list('id', flat=True)))

    @staticmethod
    def failing_evaluation():
        return patch.object(
            CollectionReference, 'resolve_valueset_versions_with_unresolved', new_callable=PropertyMock,
            side_effect=ValueError('evaluation failed'))

    @patch('core.common.tasks.export_collection')
    def test_a_rebuild_that_keeps_its_locks_keeps_every_one(self, _):
        """keep_locks, a rebuild for new rules: it drops no lock, failed or not, and adds those it evaluated"""
        expansion, locked_concept, (locked, unused, source_version) = self.lock_built_version()
        every_one = (sorted([locked.id, unused.id]), [source_version.id])

        with self.failing_evaluation(), self.assertRaises(ValueError):
            expansion.seed_children(index=False, force_reevaluate=True, keep_locks=True)
        self.assertEqual(self.locks(expansion), every_one)

        expansion.seed_children(index=False, force_reevaluate=True, keep_locks=True)
        self.assertEqual(list(expansion.concepts.all()), [locked_concept])
        self.assertEqual(self.locks(expansion), every_one)

    @patch('core.common.tasks.export_collection')
    def test_any_other_rebuild_replaces_its_valueset_locks_only_once_it_succeeds(self, _):
        """Without keep_locks: a failed rebuild leaves the value set locks it was created with, and one that succeeds
        keeps those it evaluated, no others. Its source version locks are dropped first"""
        expansion, locked_concept, (locked, unused, _) = self.lock_built_version()

        with self.failing_evaluation(), self.assertRaises(ValueError):
            expansion.seed_children(index=False, force_reevaluate=True)
        self.assertEqual(self.locks(expansion)[0], sorted([locked.id, unused.id]))

        expansion.seed_children(index=False, force_reevaluate=True)
        self.assertEqual(list(expansion.concepts.all()), [locked_concept])
        self.assertEqual(self.locks(expansion), ([locked.id], []))

    def test_only_a_rebuild_of_a_failed_build_reindexes_former_members(self):
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())

        with patch.object(Expansion, 'reindex_former_members') as reindex_former_members_mock:
            expansion.seed_children(index=True, force_reevaluate=True)
            reindex_former_members_mock.assert_not_called()

            expansion.build_failed_at = timezone.now()
            expansion.seed_children(index=False, force_reevaluate=True)
            reindex_former_members_mock.assert_not_called()

            expansion.seed_children(index=True, force_reevaluate=True)
            reindex_former_members_mock.assert_called_once()

    def test_reindex_former_members_reindexes_only_those_tagged_in_the_index_that_left(self):
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        member = ConceptFactory()
        former = ConceptFactory()
        expansion.concepts.add(member)

        def tagged(document):
            return {member.id, former.id} if document is ConceptDocument else set()

        with patch.object(Expansion, 'get_ids_tagged_in_index', side_effect=tagged), \
                patch.object(Expansion, 'full_index_resources') as full_index_resources_mock:
            expansion.reindex_former_members()

        full_index_resources_mock.assert_called_once_with([former.id], [])

    @patch('core.common.tasks.write_export_file')
    def test_export_collection_does_not_export_a_failed_build(self, write_export_file_mock):
        collection = OrganizationCollectionFactory(version='v1')
        expansion = ExpansionFactory(collection_version=collection, build_failed_at=timezone.now())
        collection.expansion_uri = expansion.uri
        collection.save()

        with patch.object(Collection, 'remove_processing') as remove_processing_mock:
            export_collection(collection.id)  # pylint: disable=no-value-for-parameter

        write_export_file_mock.assert_not_called()
        remove_processing_mock.assert_called_once()

        Expansion.objects.filter(id=expansion.id).update(build_failed_at=None)
        export_collection(collection.id)  # pylint: disable=no-value-for-parameter

        write_export_file_mock.assert_called_once()

    def test_rebuild_of_an_expansion_not_built_with_lock_resolves_valuesets_again(self):
        valueset = OrganizationCollectionFactory()
        locked, _ = self.valueset_release(valueset, 'v1')
        newer, newer_concept = self.valueset_release(valueset, 'v2')
        _, expansion = self.head_with_valueset_reference(locked)

        expansion.seed_children(index=False, force_reevaluate=True)

        self.assertEqual(list(expansion.concepts.all()), [newer_concept])
        self.assertEqual(list(expansion.evaluated_collection_versions.all()), [newer])

    def test_manual_expansion_resolves_valuesets_under_its_own_lock(self):
        valueset = OrganizationCollectionFactory()
        default_lock, _ = self.valueset_release(valueset, 'v1')
        own_lock, own_concept = self.valueset_release(valueset, 'v2')
        self.valueset_release(valueset, 'v3')
        head, _ = self.head_with_valueset_reference(default_lock)

        for is_locked, expected in ((True, [own_concept]), (False, [])):
            with self.subTest(is_locked=is_locked), \
                    patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=is_locked):
                manual = ExpansionFactory(collection_version=head, mnemonic=f'manual-{is_locked}')
                manual.evaluated_collection_versions.add(own_lock)
                references = list(head.references.all())

                manual.add_references(references, index=False)

                # with the toggle off a value-set-only reference isn't evaluated, as before
                self.assertEqual(list(manual.concepts.all()), expected)
                self.assertIsNone(references[0]._valueset_locks)  # pylint: disable=protected-access

    @patch('core.collections.models.Expansion.is_health_on', Mock(return_value=False))
    @patch('core.collections.models.Collection.update_children_counts', Mock())
    @override_settings(TEST_MODE=False)
    @patch('core.collections.models.batch_index_resources')
    @patch('core.collections.models.readd_references_to_expansion_on_references_removal')
    def test_remove_references_queues_readd_after_the_references_are_gone(self, readd_mock, _):
        readd_mock.name = 'core.common.tasks.readd_references_to_expansion_on_references_removal'
        concept = ConceptFactory()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(concept)
        reference = CollectionReference(expression=concept.uri, collection=collection)
        reference.save()
        reference.concepts.add(concept)

        with self.captureOnCommitCallbacks() as callbacks:
            collection.remove_references(collection.references.all())
            self.assertFalse(readd_mock.apply_async.called)

        self.assertFalse(collection.references.exists())
        self.assertFalse(expansion.concepts.exists())
        for callback in callbacks:
            callback()
        self.assertTrue(readd_mock.apply_async.called)

    @staticmethod
    def collection_with_referenced_member():
        concept = ConceptFactory()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(concept)
        reference = CollectionReference(expression=concept.uri, collection=collection)
        reference.save()
        reference.concepts.add(concept)
        return collection, expansion, reference

    @patch('core.collections.models.Expansion.is_health_on', Mock(return_value=False))
    @override_settings(TEST_MODE=False)
    @patch('core.collections.models.batch_index_resources')
    @patch('core.collections.models.readd_references_to_expansion_on_references_removal')
    def test_remove_references_with_toggle_off_queues_at_once_before_deleting(self, readd_mock, batch_index_mock):
        collection, _, reference = self.collection_with_referenced_member()
        reference_existed = []
        readd_mock.apply_async.side_effect = lambda *args, **kwargs: reference_existed.append(
            CollectionReference.objects.filter(id=reference.id).exists())

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False), \
                patch.object(Collection, 'update_children_counts') as recount_mock, \
                self.captureOnCommitCallbacks() as callbacks:
            collection.remove_references(collection.references.all())

        self.assertEqual(callbacks, [])
        recount_mock.assert_called_once()
        self.assertTrue(batch_index_mock.apply_async.called)
        readd_mock.apply_async.assert_called_once_with(
            (collection.expansion.id, [reference.id]), queue='default', permanent=False)
        self.assertEqual(reference_existed, [True])
        self.assertFalse(
            Task.objects.filter(name__iendswith='readd_references_to_expansion_on_references_removal').exists())

    @patch('core.collections.models.Expansion.is_health_on', Mock(return_value=False))
    @override_settings(TEST_MODE=False)
    @patch('core.collections.models.batch_index_resources')
    @patch('core.collections.models.readd_references_to_expansion_on_references_removal')
    def test_remove_references_queues_readd_when_indexing_fails(self, readd_mock, batch_index_mock):
        readd_mock.name = 'core.common.tasks.readd_references_to_expansion_on_references_removal'
        batch_index_mock.apply_async.side_effect = Exception('broker down')
        collection, _, _ = self.collection_with_referenced_member()

        with self.captureOnCommitCallbacks(execute=True):
            collection.remove_references(collection.references.all())

        self.assertTrue(batch_index_mock.apply_async.called)
        self.assertTrue(readd_mock.apply_async.called)

    @patch('core.collections.models.transaction.atomic')
    def test_atomic_when_locked(self, atomic_mock):
        CollectionReference.atomic_when_locked()
        atomic_mock.assert_called_once()

        atomic_mock.reset_mock()
        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            CollectionReference.atomic_when_locked()
        atomic_mock.assert_not_called()

    @staticmethod
    def context_when_generating(concept, is_locked):
        collection = OrganizationCollectionFactory()
        seen = {}

        def generate(reference):
            seen.update(collection_id=reference.collection_id, is_async=bool(getattr(reference, '_async', False)))
            return [reference]

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=is_locked), \
                patch.object(CollectionReference, 'generate_references', autospec=True, side_effect=generate):
            collection.add_references(
                [CollectionReference(expression=concept.uri, created_by=collection.created_by)],
                collection.created_by, True)
        return collection, seen

    def test_add_references_sets_the_collection_before_generating_and_async_only_with_toggle_on(self):
        concept = ConceptFactory()
        for is_locked in (True, False):
            collection, seen = self.context_when_generating(concept, is_locked)
            self.assertEqual(seen, {'collection_id': collection.id, 'is_async': is_locked})

    def test_cascade_children_to_expansion_claims_default_only_with_toggle_on(self):
        for is_locked in (True, False):
            collection = OrganizationCollectionFactory()
            Collection.objects.filter(id=collection.id).update(expansion_uri=None)
            collection.refresh_from_db()
            with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=is_locked), \
                    patch.object(Expansion, 'persist', wraps=Expansion.persist) as persist_mock:
                expansion = collection.cascade_children_to_expansion(index=False)
            self.assertEqual(persist_mock.call_args.kwargs['claim_default'], is_locked)
            collection.refresh_from_db()
            self.assertEqual(collection.expansion_uri, expansion.uri)

    @staticmethod
    def another_seed_makes(mnemonic, made):
        """A lock_for_new_expansion that waits for another seed, which made the auto-expansion and committed"""
        def lock_for_new_expansion(version):
            made.append(ExpansionFactory(collection_version=version, mnemonic=mnemonic))
        return lock_for_new_expansion

    def test_cascade_children_to_expansion_reuses_the_auto_expansion_another_seed_made(self):
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1')
        made = []

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False), \
                patch.object(Collection, 'lock_for_new_expansion', autospec=True,
                             side_effect=self.another_seed_makes('autoexpand-v1', made)):
            expansion = collection_v1.cascade_children_to_expansion(index=False)

        self.assertEqual(expansion, made[0])
        self.assertEqual(list(collection_v1.expansions.all()), made)
        collection_v1.refresh_from_db()
        self.assertEqual(collection_v1.expansion_uri, made[0].uri)

    def test_cascade_children_to_expansion_reuses_its_replacement_of_an_inactive_auto_expansion(self):
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1')
        inactive = ExpansionFactory(collection_version=collection_v1, mnemonic='autoexpand-v1', is_active=False)

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            first = collection_v1.cascade_children_to_expansion(index=False)
            second = collection_v1.cascade_children_to_expansion(index=False)

        self.assertNotEqual(first.id, inactive.id)
        self.assertEqual(first.mnemonic, str(first.id))
        self.assertTrue(first.is_automatic)
        self.assertEqual(second, first)
        self.assertEqual(collection_v1.expansions.count(), 2)

    def test_cascade_children_to_expansion_names_an_unnamed_request_by_its_id_not_the_automatic_name(self):
        collection = OrganizationCollectionFactory()

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            expansion = collection.cascade_children_to_expansion(
                expansion_data={'parameters': {'activeOnly': True}}, index=False)

        expansion.refresh_from_db()
        self.assertEqual(expansion.mnemonic, str(expansion.id))
        self.assertEqual(collection.expansions.count(), 1)

    def test_cascade_children_to_expansion_refuses_a_request_for_the_automatic_name(self):
        collection = OrganizationCollectionFactory()

        with self.assertRaises(ValidationError) as context:
            collection.cascade_children_to_expansion(
                expansion_data={'mnemonic': 'autoexpand-HEAD', 'parameters': {'activeOnly': True}}, index=False)

        self.assertEqual(
            context.exception.message_dict,
            {'mnemonic': ["'autoexpand-HEAD' is the mnemonic of this collection version's automatic expansion. "
                          "Use another one."]})
        self.assertEqual(collection.expansions.count(), 0)

    def test_cascade_children_to_expansion_makes_the_automatic_expansion_beside_a_requested_one(self):
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1')
        requested = ExpansionFactory(collection_version=collection_v1, mnemonic='e1')

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            expansion = collection_v1.cascade_children_to_expansion(index=False)

        self.assertNotEqual(expansion, requested)
        self.assertEqual(sorted(collection_v1.expansions.values_list('mnemonic', flat=True)), ['autoexpand-v1', 'e1'])

    def test_persist_suffixes_an_unnamed_ones_id_that_another_expansion_is_named(self):
        collection = OrganizationCollectionFactory()
        get_id_mnemonic = Expansion.get_id_mnemonic

        def named_after_its_id_meanwhile(instance):
            for mnemonic in (str(instance.id), f'{instance.id}-1'):
                ExpansionFactory(collection_version=collection, mnemonic=mnemonic)
            return get_id_mnemonic(instance)

        with patch.object(Expansion, 'get_id_mnemonic', autospec=True, side_effect=named_after_its_id_meanwhile):
            expansion = Expansion.persist(index=False, collection_version=collection)

        self.assertEqual(expansion.mnemonic, f'{expansion.id}-2')
        self.assertEqual(expansion.uri, collection.uri + f'HEAD/expansions/{expansion.id}-2/')
        self.assertEqual(len(set(collection.expansions.values_list('uri', flat=True))), 3)

    @override_settings(TEST_MODE=False)
    @patch.object(Expansion, 'is_build_queued_in_transaction', Mock(return_value=True))
    @patch('core.collections.models.seed_children_to_expansion')
    def test_persist_queues_the_build_inside_its_transaction(self, seed_children_mock):
        seed_children_mock.__name__ = 'seed_children_to_expansion'
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1')
        tasks = Task.objects.filter(name='seed_children_to_expansion')
        seen = []

        def queue(args, **kwargs):  # pylint: disable=unused-argument
            seen.append((hold_mock.called, Expansion.objects.filter(id=args[0]).exists()))

        # the worker that queues it is lost: neither the expansion nor its task is committed
        seed_children_mock.apply_async.side_effect = ConnectionError('broker unreachable')
        with patch.object(Expansion, 'hold_until_committed', autospec=True) as hold_mock, \
                self.assertRaises(ConnectionError):
            Expansion.persist(index=False, collection_version=collection_v1, auto_mnemonic='autoexpand-v1')
        self.assertEqual(collection_v1.expansions.count(), 0)
        self.assertEqual(tasks.count(), 0)

        # so the version's seed, run again, makes it and queues its build
        seed_children_mock.apply_async.side_effect = queue
        with patch.object(Expansion, 'hold_until_committed', autospec=True) as hold_mock:
            expansion = Expansion.persist(index=False, collection_version=collection_v1, auto_mnemonic='autoexpand-v1')

        self.assertEqual(expansion.mnemonic, 'autoexpand-v1')
        self.assertEqual(seen, [(True, True)])
        hold_mock.assert_called_once_with(expansion)
        self.assertEqual(seed_children_mock.apply_async.call_args.args, ((expansion.id, False),))
        self.assertEqual(tasks.count(), 1)
        self.assertIsNotNone(Expansion.objects.get(id=expansion.id).build_queued_at)  # committed with it

    @staticmethod
    def queue_build_callback(callbacks):
        """The one of the captured on-commit callbacks that publishes the build (Expansion.persist)"""
        return find(callbacks, lambda callback: getattr(callback, '__name__', None) == 'queue_build')

    @override_settings(TEST_MODE=False)
    @patch.object(Expansion, 'is_build_queued_in_transaction', Mock(return_value=False))
    @patch('core.collections.models.seed_children_to_expansion')
    def test_persist_queues_the_build_once_committed_until_the_toggle_is_on(self, seed_children_mock):
        seed_children_mock.__name__ = 'seed_children_to_expansion'
        collection = OrganizationCollectionFactory()

        with patch.object(Expansion, 'hold_until_committed', autospec=True) as hold_mock, \
                self.captureOnCommitCallbacks() as callbacks:
            expansion = Expansion.persist(index=False, collection_version=collection, mnemonic='e1')
            seed_children_mock.apply_async.assert_not_called()

        self.assertIsNone(Expansion.objects.get(id=expansion.id).build_queued_at)
        self.queue_build_callback(callbacks)()
        seed_children_mock.apply_async.assert_called_once_with(
            (expansion.id, False), queue='indexing', task_id=ANY, persist_args=True)
        hold_mock.assert_not_called()
        self.assertIsNotNone(Expansion.objects.get(id=expansion.id).build_queued_at)  # once published

    @override_settings(TEST_MODE=False)
    @patch('core.collections.models.seed_children_to_expansion')
    def test_a_seed_rerun_once_the_toggle_is_on_skips_one_whose_publish_after_commit_was_lost(self, seed_children_mock):
        seed_children_mock.__name__ = 'seed_children_to_expansion'
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1')

        # toggle off: committed, then its publish is lost
        seed_children_mock.apply_async.side_effect = ConnectionError('worker lost')
        with patch.object(Expansion, 'is_build_queued_in_transaction', return_value=False), \
                self.captureOnCommitCallbacks() as callbacks:
            stranded = Expansion.persist(index=False, collection_version=collection_v1, auto_mnemonic='autoexpand-v1')
        with self.assertRaises(ConnectionError):
            self.queue_build_callback(callbacks)()
        stranded.refresh_from_db()
        self.assertTrue(stranded.is_processing)
        self.assertIsNone(stranded.build_queued_at)

        # toggle on: the seed run again doesn't take it for one being built, but builds its own
        seed_children_mock.apply_async.side_effect = None
        with patch.object(Expansion, 'is_build_queued_in_transaction', return_value=True), \
                patch.object(Expansion, 'hold_until_committed', autospec=True):
            expansion = Expansion.persist(index=False, collection_version=collection_v1, auto_mnemonic='autoexpand-v1')

        self.assertNotEqual(expansion, stranded)
        self.assertEqual(expansion.mnemonic, str(expansion.id))
        self.assertEqual(seed_children_mock.apply_async.call_args.args, ((expansion.id, False),))
        self.assertIsNotNone(Expansion.objects.get(id=expansion.id).build_queued_at)

    def legacy_auto_named(self, **kwargs):
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1')
        return collection_v1, ExpansionFactory(collection_version=collection_v1, mnemonic='autoexpand-v1', **kwargs)

    def test_cascade_children_to_expansion_builds_its_own_beside_an_auto_named_one_it_cant_reuse(self):
        # still building, its build not recorded as queued: under either toggle
        for kwargs, toggle in (({'is_active': False}, False), ({'parameters': {'activeOnly': True}}, False),
                               ({'is_processing': True}, False), ({'is_processing': True}, True)):
            with self.subTest(toggle=toggle, **kwargs):
                collection_v1, legacy = self.legacy_auto_named(**kwargs)

                with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False), \
                        patch.object(Expansion, 'is_build_queued_in_transaction', return_value=toggle):
                    expansion = collection_v1.cascade_children_to_expansion(index=False)

                expansion.refresh_from_db()
                legacy.refresh_from_db()
                self.assertNotEqual(expansion, legacy)
                self.assertEqual(expansion.mnemonic, str(expansion.id))
                self.assertFalse(expansion.is_processing)  # built
                self.assertEqual(legacy.mnemonic, 'autoexpand-v1')
                collection_v1.refresh_from_db()
                self.assertEqual(collection_v1.expansion_uri, expansion.uri)
                self.assertEqual(len(set(collection_v1.expansions.values_list('uri', flat=True))), 2)

    def test_cascade_children_to_expansion_reuses_one_still_building_whose_build_is_queued(self):
        for toggle in (False, True):
            with self.subTest(toggle=toggle):
                collection_v1, building = self.legacy_auto_named(is_processing=True, build_queued_at=timezone.now())

                # a seed running beside the one that made it, then its redeliveries
                with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False), \
                        patch.object(Expansion, 'is_build_queued_in_transaction', return_value=toggle):
                    reused = [collection_v1.cascade_children_to_expansion(index=False) for _ in range(3)]

                self.assertEqual(reused, [building] * 3)
                self.assertEqual(list(collection_v1.expansions.all()), [building])
                building.refresh_from_db()
                self.assertTrue(building.is_processing)  # left to its own build

    def test_a_build_that_ends_clears_its_queued_record(self):
        collection = OrganizationCollectionFactory()
        built = ExpansionFactory(collection_version=collection, is_processing=True, build_queued_at=timezone.now())
        failed = ExpansionFactory(collection_version=collection, is_processing=True, build_queued_at=timezone.now())

        seed_children_to_expansion(built.id, False)
        failed.record_build_failed()

        for expansion in (built, failed):
            expansion.refresh_from_db()
            self.assertFalse(expansion.is_processing)
            self.assertIsNone(expansion.build_queued_at)

    def test_seed_children_to_expansion_marks_its_task_started_when_before_start_found_none(self):
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        task = Task.new(user=expansion.created_by, name='core.common.tasks.seed_children_to_expansion')

        seed_children_to_expansion.push_request(id=task.id)
        try:
            seed_children_to_expansion.run(expansion.id, False)
        finally:
            seed_children_to_expansion.pop_request()

        task.refresh_from_db()
        self.assertEqual(task.state, 'STARTED')
        self.assertIsNotNone(task.started_at)

    def test_persist_refuses_a_mnemonic_its_version_uses(self):
        collection = OrganizationCollectionFactory()
        ExpansionFactory(collection_version=collection, mnemonic='e1', is_active=False)

        with self.assertRaises(ValidationError) as context:
            Expansion.persist(index=False, collection_version=collection, mnemonic='e1')

        self.assertEqual(
            context.exception.message_dict,
            {'mnemonic': ["This collection version already has an expansion with mnemonic 'e1'."]})
        self.assertEqual(collection.expansions.count(), 1)

    def test_add_references_keeps_an_explicitly_named_valueset_version_against_a_lock(self):
        valueset = OrganizationCollectionFactory()
        locked, _ = self.valueset_release(valueset, 'r1')
        named, named_concept = self.valueset_release(valueset, 'r2')
        Collection.objects.filter(id=named.id).update(released=False)
        head = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=head, mnemonic='autoexpand-HEAD')
        expansion.evaluated_collection_versions.add(locked)
        head.expansion_uri = expansion.uri
        head.save()

        head.add_expressions({'expressions': [named.uri + 'concepts/']}, head.created_by)

        self.assertEqual(list(expansion.concepts.all()), [named_concept])
        self.assertEqual(list(head.references.first().concepts.all()), [named_concept])

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_converts_head_resources_held_only_by_references(self, _):
        expansion, concept, collection_v1 = self.head_with_head_concept_member()
        latest = concept.get_latest_version()
        expansion.concepts.set([latest])
        head_reference = expansion.collection_version.references.first()
        head_reference.concepts.add(latest)
        self.assertEqual(sorted(head_reference.concepts.values_list('id', flat=True)), sorted([concept.id, latest.id]))

        seed_children_to_new_version('collection', collection_v1.id, False)  # pylint: disable=no-value-for-parameter

        collection_v1.refresh_from_db()
        reference = collection_v1.references.first()
        self.assertEqual(list(reference.concepts.values_list('id', flat=True)), [latest.id])
        self.assertEqual(list(collection_v1.expansion.concepts.all()), [latest])

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.seed_children_to_new_version')
    def test_persist_new_version_sync_seeds_inline(self, seed_mock):
        collection = OrganizationCollectionFactory()
        collection_v1 = Collection(
            version='v1', mnemonic=collection.mnemonic, organization=collection.organization)

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            Collection.persist_new_version(collection_v1, collection.created_by, sync=True)

        seed_mock.assert_called_once_with('collection', collection_v1.id, True, True, expansion=None)
        self.assertEqual(callbacks, [])

    def test_persist_new_version_sync_queues_index_export_and_compare_once_the_version_commits(self):
        collection = OrganizationCollectionFactory()
        concept = ConceptFactory()
        mapping = MappingFactory()
        collection.add_expressions(
            {'expressions': [concept.get_latest_version().version_url, mapping.get_latest_version().version_url]},
            collection.created_by)
        OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v0')
        collection_v1 = Collection(version='v1', mnemonic=collection.mnemonic, organization=collection.organization)
        published = []

        def record(task, *args, **kwargs):
            published.append((task.name.rsplit('.', 1)[-1], args[0] if args else kwargs.get('args')))

        def published_names():
            return sorted(name for name, _ in published if name in (
                'index_expansion_concepts', 'index_expansion_mappings', 'export_collection',
                'collection_version_compare'))

        # as the bulk import creates a collection version
        with override_settings(TEST_MODE=False), \
                patch.object(AsyncTask, 'apply_async', autospec=True, side_effect=record), \
                patch.object(QueueOnceCustomTask, 'apply_async', autospec=True, side_effect=record):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                errors = Collection.persist_new_version(collection_v1, collection.created_by, sync=True)
            published_before_commit = published_names()
            for callback in callbacks:
                callback()

        self.assertEqual(errors, {})
        self.assertEqual(published_before_commit, [])
        self.assertEqual(
            published_names(),
            ['collection_version_compare', 'export_collection', 'index_expansion_concepts',
             'index_expansion_mappings'])
        expansion = collection_v1.expansions.get()
        self.assertEqual(expansion.concepts.count(), 1)
        args_by_name = dict(published)
        self.assertEqual(args_by_name['index_expansion_concepts'][0], expansion.id)
        self.assertEqual(args_by_name['index_expansion_mappings'][0], expansion.id)
        self.assertEqual(args_by_name['export_collection'], (collection_v1.id,))
        self.assertEqual(args_by_name['collection_version_compare'][1], collection_v1.uri)
        self.assertEqual(
            sorted(Task.objects.filter(name__in=[
                'index_expansion_concepts', 'index_expansion_mappings', 'export_collection',
                'collection_version_compare']).values_list('name', flat=True)),
            ['collection_version_compare', 'export_collection', 'index_expansion_concepts',
             'index_expansion_mappings'])

    @override_settings(TEST_MODE=False)
    @patch('core.collections.models.index_expansion_concepts')
    def test_index_concepts_in_a_transaction_queues_once_it_commits(self, index_expansion_concepts_mock):
        index_expansion_concepts_mock.__name__ = 'index_expansion_concepts'
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        expansion.concepts.add(ConceptFactory())

        with self.captureOnCommitCallbacks(execute=True):
            expansion.index_concepts()
            index_expansion_concepts_mock.apply_async.assert_not_called()
            self.assertFalse(Task.objects.filter(name='index_expansion_concepts').exists())

        index_expansion_concepts_mock.apply_async.assert_called_once_with(
            (expansion.id, 1, None), task_id=ANY, queue='indexing', persist_args=True)

    @override_settings(TEST_MODE=False)
    @patch('core.collections.models.index_expansion_concepts')
    def test_index_concepts_a_failed_publish_in_a_transaction_leaves_no_task(self, index_expansion_concepts_mock):
        index_expansion_concepts_mock.__name__ = 'index_expansion_concepts'
        index_expansion_concepts_mock.apply_async.side_effect = ConnectionError('broker unreachable')
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        expansion.concepts.add(ConceptFactory())

        with self.captureOnCommitCallbacks(execute=True):
            expansion.index_concepts()

        index_expansion_concepts_mock.apply_async.assert_called_once()
        self.assertFalse(Task.objects.filter(name='index_expansion_concepts').exists())

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.handle_m2m_changed', Mock())
    @patch('core.common.models.handle_save', Mock())
    @patch('core.common.models.seed_children_to_new_version.apply_async')
    def test_persist_new_version_records_the_expansion_with_the_task_not_in_its_message(self, apply_async):
        collection = OrganizationCollectionFactory()
        collection_v1 = Collection(version='v1', mnemonic=collection.mnemonic, organization=collection.organization)
        expansion = {'mnemonic': 'e1', 'parameters': {'activeOnly': True}}

        with self.captureOnCommitCallbacks(execute=True):
            Collection.persist_new_version(collection_v1, collection.created_by, expansion=expansion)

        task = Task.objects.get(name='seed_children_to_new_version')
        self.assertEqual(task.args, ['collection', collection_v1.id, True, False])
        self.assertEqual(task.kwargs, {'expansion': expansion})
        apply_async.assert_called_once_with(
            ('collection', collection_v1.id, True, False), task_id=task.id, queue='default', persist_args=True)

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.handle_m2m_changed', Mock())
    @patch('core.common.models.handle_save', Mock())
    @patch('core.common.models.seed_children_to_new_version.apply_async', Mock())
    @patch('core.common.tasks.export_collection')
    def test_parameters_from_head_are_resolved_in_the_request_so_a_later_change_to_head_leaves_them(self, _):
        source, old, _, _, head, _ = self.head_locked_to_v1()
        collection_v2 = Collection(version='v2', mnemonic=head.mnemonic, organization=head.organization)
        expansion = {'mnemonic': 'e1', 'parameters': collection_v2.resolve_expansion_parameters(None, HEAD)}

        with self.captureOnCommitCallbacks(execute=True):
            Collection.persist_new_version(collection_v2, head.created_by, expansion=expansion)

        task = Task.objects.get(name='seed_children_to_new_version', args__1=collection_v2.id)
        self.assertEqual(task.kwargs, {'expansion': expansion})  # finished parameters: the worker reads no HEAD
        self.assertIn(f'{source.uri}|v1', expansion['parameters']['system-version'])
        self.assertTrue(collection_v2.is_seeding_references)
        with override_settings(TEST_MODE=True):
            # HEAD changes before the seed runs: its references are copied then, but not into the parameters
            other_source = OrganizationSourceFactory()
            other = ConceptFactory(parent=other_source)
            head.add_expressions({'expressions': [other.uri]}, head.created_by)

            seed_children_to_new_version.push_request(id=task.id)
            try:
                seed_children_to_new_version.run('collection', collection_v2.id, False)
            finally:
                seed_children_to_new_version.pop_request()
        Task.objects.filter(id=task.id).update(state='SUCCESS')

        collection_v2.refresh_from_db()
        self.assertFalse(collection_v2.is_seeding_references)
        self.assertEqual(collection_v2.references.count(), 2)
        built = collection_v2.expansion
        self.assertEqual(built.mnemonic, 'e1')
        self.assertEqual(built.parameters, expansion['parameters'])
        self.assertIn(old, built.concepts.all())

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_reads_the_expansion_from_its_task(self, _):
        _, _, _, v2, _, version = self.head_locked_to_v1()
        expansion = {'mnemonic': 'e1', 'parameters': {}}
        task = Task.new(user=version.created_by, name='seed_children_to_new_version', kwargs={'expansion': expansion})
        Task.before_start(task.id, ['collection', version.id, False], {}, name='seed_children_to_new_version')

        seed_children_to_new_version.push_request(id=task.id)
        try:
            seed_children_to_new_version.run('collection', version.id, False)
        finally:
            seed_children_to_new_version.pop_request()

        version.refresh_from_db()
        self.assertEqual(version.expansion.mnemonic, 'e1')
        self.assertEqual(list(version.expansion.evaluated_source_versions.all()), [v2])
        task.refresh_from_db()
        self.assertEqual(task.kwargs, {'expansion': expansion})

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_reads_a_choice_older_code_queued_as_version_create_reads_it(self, _):
        for choice in ('lock', 'latest'):
            with self.subTest(choice=choice):
                source, old, v1, v2, _, version = self.head_locked_to_v1()
                task = Task.new(
                    user=version.created_by, name='seed_children_to_new_version', kwargs={'expansion': choice})
                Task.before_start(task.id, ['collection', version.id, False], {}, name='seed_children_to_new_version')

                seed_children_to_new_version.push_request(id=task.id)
                try:
                    seed_children_to_new_version.run('collection', version.id, False)
                finally:
                    seed_children_to_new_version.pop_request()

                version.refresh_from_db()
                expansion = version.expansion
                self.assertTrue(expansion.is_automatic)
                if choice == 'lock':  # HEAD's parameters, as parameters_from HEAD gives them
                    self.assertEqual(expansion.parameters, {'activeOnly': True, 'system-version': f'{source.uri}|v1'})
                    self.assertEqual(list(expansion.concepts.all()), [old])
                    self.assertEqual(list(expansion.evaluated_source_versions.all()), [v1])
                else:
                    self.assertEqual(expansion.parameters, {})
                    self.assertEqual(list(expansion.evaluated_source_versions.all()), [v2])

    def test_expansion_created_later_does_not_copy_head_expansion(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(ConceptFactory())
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, version='v1', mnemonic=collection.mnemonic)

        later = Expansion.persist(index=False, collection_version=collection_v1, mnemonic='autoexpand-v1')

        self.assertFalse(later.concepts.exists())

    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_builds_from_references_with_toggle_off(self, _):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(ConceptFactory())
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, version='v1', mnemonic=collection.mnemonic)

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            seed_children_to_new_version('collection', collection_v1.id, False)  # pylint: disable=no-value-for-parameter

        collection_v1.refresh_from_db()
        self.assertEqual(collection_v1.expansion.concepts.count(), 0)

    @patch('core.collections.models.index_expansion_mappings')
    @patch('core.collections.models.index_expansion_concepts')
    @patch('core.common.tasks.collection_version_compare')
    @patch('core.common.tasks.export_collection')
    def test_seed_children_task_with_export(
            self, export_collection_task, collection_version_compare_task, index_expansion_concepts_task,
            index_expansion_mappings_task):
        export_collection_task.__name__ = 'export_collection'
        collection_version_compare_task.__name__ = 'collection_version_compare'
        index_expansion_concepts_task.__name__ = 'index_expansion_concepts'
        index_expansion_mappings_task.__name__ = 'index_expansion_mappings'
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        concept = ConceptFactory()
        mapping = MappingFactory()
        concept_latest_version = concept.get_latest_version()
        mapping_latest_version = mapping.get_latest_version()
        collection.add_expressions(
            {
                'expressions': [concept_latest_version.version_url, mapping_latest_version.version_url]
            },
            collection.created_by
        )

        self.assertEqual(collection.references.count(), 2)
        self.assertEqual(collection.expansion.concepts.count(), 1)
        self.assertEqual(collection.expansion.mappings.count(), 1)

        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, version='v1', mnemonic=collection.mnemonic
        )

        self.assertEqual(collection_v1.expansions.count(), 0)
        self.assertEqual(collection_v1.references.count(), 0)

        with self.captureOnCommitCallbacks(execute=True):
            seed_children_to_new_version('collection', collection_v1.id)  # pylint: disable=no-value-for-parameter
        collection_v1.refresh_from_db()

        self.assertEqual(collection_v1.expansions.count(), 1)
        self.assertEqual(collection_v1.references.count(), 2)
        expansion = collection_v1.expansions.first()
        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.mappings.count(), 1)
        export_collection_task.apply_async.assert_called_once_with(
            (collection_v1.id,), queue='default', task_id=ANY, persist_args=True)

        index_expansion_concepts_task.assert_called()
        index_expansion_mappings_task.assert_called()

    def test_update_collection_active_mappings_count(self):
        mapping1 = MappingFactory()
        mapping2 = MappingFactory(retired=True)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.url
        expansion.mappings.add(mapping1)
        expansion.mappings.add(mapping2)
        collection.save()

        self.assertEqual(collection.active_mappings, None)

        update_collection_active_mappings_count.run(collection.id)

        collection.refresh_from_db()
        self.assertEqual(collection.active_mappings, 1)

    def test_update_collection_active_concepts_count(self):
        concept1 = ConceptFactory()
        concept2 = ConceptFactory(retired=True)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.add(concept1)
        expansion.concepts.add(concept2)
        collection.expansion_uri = expansion.url
        collection.save()

        self.assertEqual(collection.active_concepts, None)

        update_collection_active_concepts_count.run(collection.id)

        collection.refresh_from_db()
        self.assertEqual(collection.active_concepts, 1)


class ActiveCountConcurrencyTest(OCLAPITransactionTestCase):
    """Two counts of one collection at once, on separate connections. One test per class, as a transaction test's
    flush removes the fixtures."""

    def test_a_count_that_starts_after_a_write_saves_after_one_that_started_before(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(ConceptFactory())
        concept2 = ConceptFactory()
        set_active_concepts = Collection.set_active_concepts
        first_counted, first_may_save = threading.Event(), threading.Event()

        def paused_set_active_concepts(instance):
            set_active_concepts(instance)
            if threading.current_thread().name == 'first':
                first_counted.set()
                first_may_save.wait(30)

        def count():
            try:
                update_collection_active_concepts_count.run(collection.id)
            finally:
                connection.close()

        with patch.object(Collection, 'set_active_concepts', paused_set_active_concepts):
            first = threading.Thread(target=count, name='first', daemon=True)
            first.start()
            self.assertTrue(first_counted.wait(30))
            expansion.concepts.add(concept2)
            second = threading.Thread(target=count, name='second', daemon=True)
            second.start()
            second.join(timeout=1)  # waits for the first count's turn, else it saves 2 here and the first then 1
            first_may_save.set()
            for thread in (first, second):
                thread.join(timeout=30)
            self.assertFalse(first.is_alive() or second.is_alive())

        collection.refresh_from_db()
        self.assertEqual(collection.active_concepts, 2)


class AutoExpansionConcurrencyTest(OCLAPITransactionTestCase):
    """Two seeds expanding one version at once, on separate connections. One test per class, as a transaction test's
    flush removes the fixtures."""

    @patch('core.collections.models.seed_children_to_expansion')
    def test_a_seed_that_waits_for_another_reuses_its_auto_expansion(self, seed_children_to_expansion_mock):
        seed_children_to_expansion_mock.__name__ = 'seed_children_to_expansion'
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1')
        take_mnemonic = Expansion.take_mnemonic
        first_holds_lock, first_may_save = threading.Event(), threading.Event()
        expansions = {}

        def paused_take_mnemonic(instance, *args, **kwargs):
            result = take_mnemonic(instance, *args, **kwargs)
            if threading.current_thread().name == 'first':
                instance.build_queued_at = timezone.now()  # its build published, as record_build_queued records
                first_holds_lock.set()
                first_may_save.wait(30)
            return result

        def seed():
            try:
                version = Collection.objects.get(id=collection_v1.id)
                expansions[threading.current_thread().name] = version.cascade_children_to_expansion(index=False)
            finally:
                connection.close()

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False), \
                patch.object(Expansion, 'is_build_queued_in_transaction', return_value=False), \
                patch.object(Expansion, 'take_mnemonic', paused_take_mnemonic):
            first = threading.Thread(target=seed, name='first', daemon=True)
            first.start()
            self.assertTrue(first_holds_lock.wait(30))
            second = threading.Thread(target=seed, name='second', daemon=True)
            second.start()
            second.join(timeout=1)
            self.assertTrue(second.is_alive())  # waits for the first seed's lock
            first_may_save.set()
            for thread in (first, second):
                thread.join(timeout=30)
            self.assertFalse(first.is_alive() or second.is_alive())

        self.assertEqual(list(collection_v1.expansions.values_list('mnemonic', flat=True)), ['autoexpand-v1'])
        self.assertEqual(expansions['first'].id, expansions['second'].id)
        seed_children_to_expansion_mock.assert_called_once()


class PostCommitDispatchConcurrencyTest(OCLAPITransactionTestCase):
    """Two seeds of one version, the first queuing its build once committed (the toggle off), on separate connections.
    One test per class, as a transaction test's flush removes the fixtures."""

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch.object(Expansion, 'hold_until_committed', Mock())
    @patch.object(Expansion, 'is_build_queued_in_transaction')
    @patch('core.collections.models.seed_children_to_expansion')
    def test_a_seed_entering_before_the_first_records_its_build_reuses_it_across_a_toggle_switch(
            self, seed_children_mock, toggle_mock):
        seed_children_mock.__name__ = 'seed_children_to_expansion'
        collection = OrganizationCollectionFactory()
        collection_v1 = OrganizationCollectionFactory(
            organization=collection.organization, mnemonic=collection.mnemonic, version='v1')
        first_published, first_may_record = threading.Event(), threading.Event()
        expansions = {}
        toggle_mock.return_value = False

        def publish(*args, **kwargs):  # pylint: disable=unused-argument
            # in the first seed's on_commit callback: committed and published, not yet recorded. The toggle goes on
            if threading.current_thread().name == 'first':
                toggle_mock.return_value = True
                first_published.set()
                first_may_record.wait(30)

        def seed():
            try:
                version = Collection.objects.get(id=collection_v1.id)
                expansions[threading.current_thread().name] = Expansion.persist(
                    index=False, collection_version=version, auto_mnemonic='autoexpand-v1',
                    created_by_id=version.created_by_id, updated_by_id=version.created_by_id)
            finally:
                connection.close()

        seed_children_mock.apply_async.side_effect = publish
        first = threading.Thread(target=seed, name='first', daemon=True)
        first.start()
        self.assertTrue(first_published.wait(30))
        committed = Expansion.objects.get(collection_version_id=collection_v1.id)
        self.assertTrue(committed.is_processing)
        self.assertIsNone(committed.build_queued_at)
        second = threading.Thread(target=seed, name='second', daemon=True)
        second.start()
        second.join(timeout=1)
        self.assertTrue(second.is_alive())  # waits for the first seed's dispatch, though it reads the toggle on
        first_may_record.set()
        for thread in (first, second):
            thread.join(timeout=30)
        self.assertFalse(first.is_alive() or second.is_alive())

        self.assertEqual(list(collection_v1.expansions.values_list('mnemonic', flat=True)), ['autoexpand-v1'])
        self.assertEqual(expansions['first'].id, expansions['second'].id)
        seed_children_mock.apply_async.assert_called_once()
        self.assertIsNotNone(Expansion.objects.get(id=expansions['first'].id).build_queued_at)


class ExpansionBuildWaitTest(OCLAPITransactionTestCase):
    """A build queued inside the transaction making its expansion, run on another connection. One test per class, as a
    transaction test's flush removes the fixtures."""

    def test_a_build_reads_its_expansion_only_once_the_transaction_making_it_has_committed(self):
        collection = OrganizationCollectionFactory()
        queued, may_commit = threading.Event(), threading.Event()
        made, seen = [], []

        def make():
            try:
                with transaction.atomic():
                    expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
                    expansion.hold_until_committed()
                    made.append(expansion.id)
                    queued.set()
                    may_commit.wait(30)
            finally:
                connection.close()

        def build():
            try:
                Expansion.wait_until_committed(made[0])
                seen.append(Expansion.objects.filter(id=made[0]).exists())
            finally:
                connection.close()

        maker = threading.Thread(target=make, daemon=True)
        maker.start()
        self.assertTrue(queued.wait(30))
        builder = threading.Thread(target=build, daemon=True)
        builder.start()
        builder.join(timeout=1)
        self.assertTrue(builder.is_alive())  # waits for the commit
        may_commit.set()
        for thread in (maker, builder):
            thread.join(timeout=30)
        self.assertFalse(maker.is_alive() or builder.is_alive())

        self.assertEqual(seen, [True])


@tag('es')
class ExpansionTest(OCLTestCase):
    def test_get_ids_tagged_in_index_are_those_the_index_tags_with_the_expansion(self):
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        member = ConceptFactory()
        other = ConceptFactory()
        expansion.concepts.add(member)
        ConceptDocument().update([member, other], refresh=True)
        # the rollback leaves the index as it is, and a later run's factories make the same expansion URI
        self.addCleanup(ConceptDocument().update, [member, other], refresh=True, action='delete', raise_on_error=False)

        tagged_ids = expansion.get_ids_tagged_in_index(ConceptDocument)

        self.assertIn(member.id, tagged_ids)
        self.assertNotIn(other.id, tagged_ids)

    @patch('core.collections.models.seed_children_to_expansion')
    def test_persist_without_mnemonic(self, seed_children_to_expansion_mock):
        seed_children_to_expansion_mock.__name__ = 'seed_children_to_expansion'
        collection = OrganizationCollectionFactory()

        expansion = Expansion.persist(index=False, collection_version=collection)

        self.assertIsNotNone(expansion.id)
        self.assertEqual(expansion.mnemonic, str(expansion.id))
        self.assertEqual(expansion.collection_version, collection)
        seed_children_to_expansion_mock.assert_called_once_with(expansion.id, False)

    @staticmethod
    def locked_auto_expansion(lock):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='autoexpand-HEAD')
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.evaluated_source_versions.add(lock)
        return collection

    def test_add_references_generates_cascaded_references_within_locked_version(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        v1 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        v2 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)
        concept.get_latest_version().sources.add(v1, v2)
        collection = self.locked_auto_expansion(v1)

        collection.add_references([CollectionReference(
            system=source.uri, code=concept.mnemonic, reference_type='concepts', created_by=collection.created_by,
            cascade={'method': SOURCE_TO_CONCEPTS}, transform=TRANSFORM_TO_RESOURCE_VERSIONS)], collection.created_by)

        self.assertEqual(list(collection.references.values_list('version', flat=True)), ['v1'])

    def test_string_cascade_gives_the_members_of_the_equivalent_dict_cascade_under_a_lock(self):
        for lock_name in ('release', 'retired release', 'HEAD'):
            for transform in (TRANSFORM_TO_RESOURCE_VERSIONS, TRANSFORM_TO_EXTENSIONAL):
                with self.subTest(lock=lock_name, transform=transform):
                    source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
                    if lock_name == 'retired release':
                        Source.objects.filter(id=v1.id).update(retired=True)
                        v1.refresh_from_db()
                    lock = source if lock_name == 'HEAD' else v1
                    string_cascade = self.locked_auto_expansion(lock)
                    string_cascade.add_expressions(
                        {'expressions': [old.versioned_object.uri]}, string_cascade.created_by,
                        cascade=SOURCE_TO_CONCEPTS, transform=transform)
                    dict_cascade = self.locked_auto_expansion(lock)
                    dict_cascade.add_references([CollectionReference(
                        system=source.uri, code=old.mnemonic, reference_type='concepts',
                        created_by=dict_cascade.created_by, cascade={'method': SOURCE_TO_CONCEPTS},
                        transform=transform)], dict_cascade.created_by)

                    members = sorted(dict_cascade.expansion.concepts.values_list('id', flat=True))
                    self.assertTrue(members)
                    self.assertEqual(sorted(string_cascade.expansion.concepts.values_list('id', flat=True)), members)
                    self.assertEqual(
                        list(string_cascade.references.values_list('version', flat=True)),
                        list(dict_cascade.references.values_list('version', flat=True)))

    def test_add_references_resolves_within_locked_version(self):
        source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        expression = {'expressions': [old.versioned_object.uri]}

        collection = self.locked_auto_expansion(v1)
        collection.add_expressions(expression, collection.created_by)
        self.assertEqual(list(collection.expansion.concepts.all()), [old])
        self.assertEqual(list(collection.expansion.evaluated_source_versions.all()), [v1])

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            collection = self.locked_auto_expansion(v1)
            collection.add_expressions(expression, collection.created_by)
            self.assertNotIn(old, collection.expansion.concepts.all())
            self.assertEqual(list(collection.expansion.evaluated_source_versions.all()), [v1])

        collection = self.locked_auto_expansion(source)
        collection.add_expressions(expression, collection.created_by)
        self.assertEqual(list(collection.expansion.evaluated_source_versions.all()), [source])

    def test_rebuild_writes_resolved_resources_back_to_references(self):
        _, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = self.locked_auto_expansion(v1)
        collection.add_expressions({'expressions': [old.versioned_object.uri]}, collection.created_by)
        reference = collection.references.first()
        self.assertEqual(list(reference.concepts.all()), [old])

        collection.expansion.seed_children(index=False, force_reevaluate=True)

        self.assertEqual(list(reference.concepts.all()), list(collection.expansion.concepts.all()))
        self.assertNotIn(old, reference.concepts.all())

    def test_rebuild_keeps_references_resolved_resources_with_toggle_off(self):
        _, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = self.locked_auto_expansion(v1)
        collection.add_expressions({'expressions': [old.versioned_object.uri]}, collection.created_by)
        reference = collection.references.first()

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            collection.expansion.seed_children(index=False, force_reevaluate=True)

        self.assertEqual(list(reference.concepts.all()), [old])

    def test_reevaluating_a_manual_expansion_without_default_keeps_references_resolved_resources(self):
        _, old, _, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = OrganizationCollectionFactory(autoexpand_head=False)
        collection.add_expressions({'expressions': [old.versioned_object.uri]}, collection.created_by)
        reference = collection.references.first()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='manual')

        expansion.add_references(collection.references.all())

        self.assertTrue(expansion.concepts.exists())
        self.assertFalse(expansion.is_default)
        self.assertFalse(reference.concepts.exists())

    def test_replace_head_rows(self):
        concept = ConceptFactory()
        duplicated = ConceptFactory()
        other = ConceptFactory().get_latest_version()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.add(concept, duplicated, duplicated.get_latest_version(), other)
        rows = Expansion.concepts.through.objects.filter(expansion_id=expansion.id)

        Expansion.replace_head_rows(rows, 'expansion', 'concept', Concept)

        self.assertEqual(
            sorted(rows.values_list('concept_id', flat=True)),
            sorted([concept.get_latest_version().id, duplicated.get_latest_version().id, other.id]))

    def test_replace_head_rows_drops_a_duplicate_only_in_the_reference_holding_it(self):
        concepts = [ConceptFactory() for _ in range(3)]
        collection = OrganizationCollectionFactory()
        holding, other = (
            CollectionReference(expression=f'/concepts/{index}/', collection=collection) for index in range(2))
        holding.save()
        other.save()
        holding.concepts.add(*concepts, *[concept.get_latest_version() for concept in concepts])
        other.concepts.add(*concepts)
        rows = CollectionReference.concepts.through.objects.filter(reference__collection_id=collection.id)

        with CaptureQueriesContext(connection) as queries:
            Expansion.replace_head_rows(rows, 'reference', 'concept', Concept)

        # a correlated EXISTS over an owner's rows is quadratic in their number
        self.assertFalse([query['sql'] for query in queries.captured_queries if 'EXISTS' in query['sql']])
        latest_ids = sorted(concept.get_latest_version().id for concept in concepts)
        self.assertEqual(sorted(holding.concepts.values_list('id', flat=True)), latest_ids)
        self.assertEqual(sorted(other.concepts.values_list('id', flat=True)), latest_ids)

    def test_replace_head_rows_drops_a_repeated_head_row_in_one_owner(self):
        concepts = [ConceptFactory() for _ in range(2)]
        collection = OrganizationCollectionFactory()
        reference = CollectionReference(expression='/concepts/', collection=collection)
        reference.save()
        through = CollectionReference.concepts.through
        through.objects.bulk_create(
            [through(reference=reference, concept=concept) for concept in [*concepts, concepts[0]]])
        rows = through.objects.filter(reference__collection_id=collection.id)

        for size in (10000, 1):
            with self.subTest(size=size), transaction.atomic():
                with patch.object(Expansion, 'REPLACE_HEAD_ROWS_BATCH_SIZE', size):
                    Expansion.replace_head_rows(rows, 'reference', 'concept', Concept)

                self.assertEqual(
                    sorted(rows.values_list('concept_id', flat=True)),
                    sorted(concept.get_latest_version().id for concept in concepts))
                transaction.set_rollback(True)

    def test_replace_head_rows_of_mappings_in_batches(self):
        mappings = [MappingFactory() for _ in range(2)]
        collection = OrganizationCollectionFactory()
        holding, other = (
            CollectionReference(expression=f'/mappings/{index}/', collection=collection) for index in range(2))
        holding.save()
        other.save()
        holding.mappings.add(*mappings, mappings[0].get_latest_version())
        other.mappings.add(*mappings)
        rows = CollectionReference.mappings.through.objects.filter(reference__collection_id=collection.id)

        with patch.object(Expansion, 'REPLACE_HEAD_ROWS_BATCH_SIZE', 1):
            Expansion.replace_head_rows(rows, 'reference', 'mapping', Mapping)

        latest_ids = sorted(mapping.get_latest_version().id for mapping in mappings)
        self.assertEqual(sorted(holding.mappings.values_list('id', flat=True)), latest_ids)
        self.assertEqual(sorted(other.mappings.values_list('id', flat=True)), latest_ids)
        self.assertEqual(rows.count(), 4)

    def test_is_explicit_valueset(self):
        uri = '/orgs/org/collections/coll/'
        for valueset in (f'{uri}|r2', f'{uri}r2/', f'{uri}r2', 'http://x.org/vs|r2'):
            self.assertTrue(CollectionReference.is_explicit_valueset(valueset), valueset)
        for valueset in (uri, uri[:-1], 'http://x.org/vs', 'http://x.org/vs|'):
            self.assertFalse(CollectionReference.is_explicit_valueset(valueset), valueset)

        self.assertFalse(CollectionReference.is_explicit_valueset(f'{uri}|r2', all_forms=False))
        self.assertTrue(CollectionReference.is_explicit_valueset(f'{uri}r2/', all_forms=False))

    def test_persist_claims_default_only_when_asked_and_unset(self):
        collection = OrganizationCollectionFactory()
        Collection.objects.filter(id=collection.id).update(expansion_uri=None)
        manual = Expansion.persist(index=False, collection_version=collection, mnemonic='manual')
        self.assertFalse(manual.is_default)

        custom = Expansion.persist(index=False, collection_version=collection, mnemonic='custom', claim_default=True)
        self.assertTrue(Expansion.objects.get(id=custom.id).is_default)

        other = Expansion.persist(index=False, collection_version=collection, mnemonic='other', claim_default=True)
        self.assertFalse(Expansion.objects.get(id=other.id).is_default)
        self.assertTrue(Expansion.objects.get(id=custom.id).is_default)

    def test_rebuild_clears_references_resolved_resources_when_named_version_is_gone(self):
        _, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = self.locked_auto_expansion(v1)
        collection.add_expressions({'expressions': [f'{v1.uri}concepts/{old.mnemonic}/']}, collection.created_by)
        reference = collection.references.first()

        collection.expansion.seed_children(index=False, force_reevaluate=True)
        reference.refresh_from_db()
        self.assertEqual(list(reference.concepts.all()), [old])
        self.assertIsNotNone(reference.last_resolved_at)

        Source.objects.filter(id=v1.id).delete()
        collection.expansion.seed_children(index=False, force_reevaluate=True)
        reference.refresh_from_db()
        self.assertFalse(reference.concepts.exists())
        self.assertIsNone(reference.last_resolved_at)

    @patch('core.collections.models.seed_children_to_expansion')
    def test_persist_with_mnemonic(self, seed_children_to_expansion_mock):
        seed_children_to_expansion_mock.__name__ = 'seed_children_to_expansion'
        collection = OrganizationCollectionFactory()

        expansion = Expansion.persist(index=True, mnemonic='e1', collection_version=collection)

        self.assertIsNotNone(expansion.id)
        self.assertEqual(expansion.mnemonic, 'e1')
        self.assertNotEqual(expansion.id, expansion.mnemonic)
        self.assertEqual(expansion.collection_version, collection)
        seed_children_to_expansion_mock.assert_called_once_with(expansion.id, True)

    def test_owner_url(self):
        self.assertEqual(
            Expansion(uri='/orgs/org/collections/coll/HEAD/expansions/e1/').owner_url, '/orgs/org/')
        self.assertEqual(
            Expansion(uri='/users/user/collections/coll/HEAD/expansions/e1/').owner_url, '/users/user/')
        self.assertEqual(
            Expansion(uri='/orgs/org/collections/coll/v1/expansions/e1/').owner_url, '/orgs/org/')
        self.assertEqual(
            Expansion(uri='/orgs/org/collections/coll/expansions/e1/').owner_url, '/orgs/org/')

    def test_expansion(self):
        self.assertEqual(Expansion(mnemonic='e1').expansion, 'e1')

    def test_get_url_kwarg(self):
        self.assertEqual(Expansion().get_url_kwarg(), 'expansion')

    def test_get_resource_url_kwarg(self):
        self.assertEqual(Expansion().get_resource_url_kwarg(), 'expansion')

    def test_is_default(self):
        self.assertTrue(Expansion(uri='foobar', collection_version=Collection(expansion_uri='foobar')).is_default)
        self.assertFalse(Expansion(uri='foobar', collection_version=Collection(expansion_uri='foo')).is_default)
        self.assertFalse(Expansion(uri='foobar', collection_version=Collection(expansion_uri=None)).is_default)

    def test_clean(self):
        expansion = Expansion(parameters=None)

        expansion.clean()

        self.assertIsNotNone(expansion.parameters)

    def test_clean_drops_spaces_from_parameter_keys(self):
        expansion = Expansion(parameters={'system - version': 'https://a.org|v1', 'exclude - system': 'https://b.org'})

        expansion.clean()

        self.assertEqual(
            expansion.parameters, {'system-version': 'https://a.org|v1', 'exclude-system': 'https://b.org'})

        expansion = Expansion(parameters={'system - version': 'https://a.org|v2', 'system-version': 'https://a.org|v1'})

        expansion.clean()

        self.assertEqual(expansion.parameters, {'system-version': 'https://a.org|v1'})

    def test_delete_expressions_all(self):
        collection = OrganizationCollectionFactory()
        concept1 = ConceptFactory()
        concept2 = ConceptFactory(parent=concept1.parent)
        mapping = MappingFactory(
            from_concept=concept1, to_concept=concept2, parent=concept1.parent)
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.set([concept1, concept2])
        expansion.mappings.set([mapping])

        expansion.delete_expressions('*')

        self.assertEqual(expansion.concepts.count(), 0)
        self.assertEqual(expansion.mappings.count(), 0)

    def test_delete_expressions_specific(self):
        collection = OrganizationCollectionFactory()
        concept1 = ConceptFactory()
        concept2 = ConceptFactory(parent=concept1.parent)
        mapping1 = MappingFactory(
            from_concept=concept1, to_concept=concept2, parent=concept1.parent)
        mapping2 = MappingFactory(
            to_concept=concept1, from_concept=concept2, parent=concept1.parent)
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.set([concept1, concept2])
        expansion.mappings.set([mapping1, mapping2])

        expansion.delete_expressions(
            [concept1.url, mapping1.url]
        )

        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.mappings.count(), 1)
        self.assertEqual(expansion.concepts.first().id, concept2.id)
        self.assertEqual(expansion.mappings.first().id, mapping2.id)

    def test_is_auto_generated(self):
        self.assertFalse(Expansion().is_auto_generated)
        self.assertFalse(Expansion(mnemonic=None).is_auto_generated)
        self.assertFalse(Expansion(mnemonic='').is_auto_generated)
        self.assertFalse(Expansion(mnemonic='foobar').is_auto_generated)
        self.assertFalse(Expansion(mnemonic='autoexpand-v1').is_auto_generated)
        self.assertFalse(
            Expansion(mnemonic='autoexpand-v1', collection_version=Collection(version='v2')).is_auto_generated)
        self.assertTrue(
            Expansion(mnemonic='autoexpand-v2', collection_version=Collection(version='v2')).is_auto_generated)
        self.assertTrue(
            Expansion(mnemonic='autoexpand-HEAD', collection_version=Collection(version='HEAD')).is_auto_generated)

    def test_is_auto_generated_follows_what_made_it(self):
        version = Collection(version='v1')
        # recorded: whatever it's named
        self.assertTrue(Expansion(mnemonic='123', collection_version=version, is_automatic=True).is_auto_generated)
        self.assertFalse(
            Expansion(mnemonic='autoexpand-v1', collection_version=version, is_automatic=False).is_auto_generated)
        # not recorded: a request's own parameters under the name, unless the seed set them from HEAD's
        own = {'activeOnly': True}
        self.assertFalse(
            Expansion(mnemonic='autoexpand-v1', collection_version=version, parameters=own).is_auto_generated)
        self.assertTrue(Expansion(
            mnemonic='autoexpand-v1', collection_version=version, parameters=own,
            built_with=VERSION_EXPANSION_LOCK).is_auto_generated)
        self.assertFalse(Expansion(mnemonic='123', collection_version=version).is_auto_generated)

    def test_get_auto_expand_mnemonic(self):
        self.assertEqual(Expansion.get_auto_expand_mnemonic('HEAD'), 'autoexpand-HEAD')
        self.assertEqual(Expansion.get_auto_expand_mnemonic('v1.0_beta@2'), 'autoexpand-v1.0_beta@2')
        self.assertEqual(Expansion.get_auto_expand_mnemonic(None), 'autoexpand-None')
        # characters not allowed in a mnemonic are replaced with a hyphen
        self.assertEqual(Expansion.get_auto_expand_mnemonic('seemr Cv1'), 'autoexpand-seemr-Cv1')
        self.assertEqual(Expansion.get_auto_expand_mnemonic('07/14/2020'), 'autoexpand-07-14-2020')
        self.assertEqual(Expansion.get_auto_expand_mnemonic('d\u00eda'), 'autoexpand-d-a')
        # consecutive hyphens are collapsed into one
        self.assertEqual(Expansion.get_auto_expand_mnemonic('v1 (draft)'), 'autoexpand-v1-draft-')
        self.assertEqual(Expansion.get_auto_expand_mnemonic('v1  rc1'), 'autoexpand-v1-rc1')
        self.assertEqual(Expansion.get_auto_expand_mnemonic(' v1'), 'autoexpand-v1')
        self.assertEqual(Expansion.get_auto_expand_mnemonic('v1--rc1'), 'autoexpand-v1-rc1')

    def test_is_auto_generated_for_sanitized_version(self):
        self.assertTrue(
            Expansion(
                mnemonic='autoexpand-seemr-Cv1', collection_version=Collection(version='seemr Cv1')
            ).is_auto_generated
        )
        # version comes url-encoded when derived from the expansion's uri
        self.assertTrue(
            Expansion(
                mnemonic='autoexpand-seemr-Cv1',
                uri='/users/foo/collections/bar/seemr%20Cv1/expansions/autoexpand-seemr-Cv1/'
            ).is_auto_generated
        )

    def test_get_mappings_for_concept(self):
        concept1 = ConceptFactory()
        concept2 = ConceptFactory(parent=concept1.parent)
        mapping1 = MappingFactory(parent=concept1.parent, from_concept=concept1, to_concept=concept2)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.set([concept1, concept2])
        expansion.mappings.set([mapping1])

        mappings = expansion.get_mappings_for_concept(concept1)
        self.assertEqual(mappings.count(), 1)
        self.assertEqual(mappings.first().id, mapping1.id)

        mappings = expansion.get_mappings_for_concept(concept2)
        self.assertEqual(mappings.count(), 0)

        mappings = expansion.get_mappings_for_concept(concept=concept2, include_indirect=True)
        self.assertEqual(mappings.count(), 1)
        self.assertEqual(mappings.first().id, mapping1.id)

    def test_get_should_link_repo_versions_criteria(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        concept = ConceptFactory()
        mapping = MappingFactory()

        criteria = Expansion.get_should_link_repo_versions_criteria()

        self.assertFalse(Expansion.objects.filter(criteria).exists())

        expansion.concepts.add(concept)

        expansions = Expansion.objects.filter(criteria)
        self.assertTrue(expansions.exists())
        self.assertEqual(expansions.count(), 1)
        self.assertTrue(expansions.first(), expansion)

        expansion.concepts.clear()
        expansion.mappings.add(mapping)

        expansions = Expansion.objects.filter(criteria)
        self.assertTrue(expansions.exists())
        self.assertEqual(expansions.count(), 1)
        self.assertTrue(expansions.first(), expansion)

        expansion.explicit_source_versions.add(mapping.parent)

        expansions = Expansion.objects.filter(criteria)
        self.assertFalse(expansions.exists())

    def test_link_repo_versions(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        concept = ConceptFactory()
        mapping = MappingFactory()
        expansion.concepts.add(concept)
        expansion.mappings.add(mapping)

        self.assertFalse(expansion.explicit_source_versions.exists())

        expansion.link_repo_versions()

        self.assertTrue(expansion.explicit_source_versions.exists())
        self.assertEqual(expansion.explicit_source_versions.first(), concept.parent)

    def test_get_resolved_repo_version_diff_with_latest_updates(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)

        # No repo versions linked yet — diff should be empty
        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

        # HEAD must exist so resolve_reference_expression can find the latest released version
        source_head = OrganizationSourceFactory()
        source_v1 = OrganizationSourceFactory(
            mnemonic=source_head.mnemonic, organization=source_head.organization, version='v1', released=True)
        source_v2 = OrganizationSourceFactory(
            mnemonic=source_head.mnemonic, organization=source_head.organization, version='v2', released=True)
        expansion.evaluated_source_versions.add(source_v1)

        diff = expansion.get_resolved_repo_version_diff_with_latest_updates()

        # source_v1 has a newer released version (source_v2), so it should appear in the diff
        self.assertEqual(len(diff), 1)
        self.assertIn(source_v1.url, diff)
        self.assertEqual(diff[source_v1.url], source_v2.url)

        # A source version that is already the latest released should not appear in the diff
        source2_head = OrganizationSourceFactory()
        source2_v1 = OrganizationSourceFactory(
            mnemonic=source2_head.mnemonic, organization=source2_head.organization, version='v1', released=True)
        expansion.evaluated_source_versions.add(source2_v1)

        diff = expansion.get_resolved_repo_version_diff_with_latest_updates()

        self.assertEqual(len(diff), 1)
        self.assertIn(source_v1.url, diff)
        self.assertNotIn(source2_v1.url, diff)

    def test_batch_index(self):
        collection = OrganizationCollectionFactory(version='v1')
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        concept1 = ConceptFactory()
        concept2 = ConceptFactory(parent=concept1.parent)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=concept1.parent)
        expansion.concepts.set([concept1, concept2])
        expansion.mappings.set([mapping])

        with override_settings(TEST_MODE=False):
            with patch('core.common.models.parallel_bulk', return_value=[]) as concept_bulk_mock:
                expansion.batch_index(expansion.concepts, ConceptDocument)
                self.assertEqual(concept_bulk_mock.call_count, 1)
                actions = list(concept_bulk_mock.call_args[0][1])
                self.assertEqual(len(actions), 2)
                for action in actions:
                    self.assertEqual(action['_op_type'], 'update')
                    self.assertEqual(action['_index'], 'concepts')
                    self.assertIn(action['_id'], [concept1.id, concept2.id])
                    self.assertEqual(action['script']['params']['expansion'], [expansion.mnemonic])
                    self.assertEqual(
                        action['script']['params']['collection_version'], [expansion.collection_version_name])
                    self.assertEqual(
                        action['script']['params']['collection'], [expansion.collection_version_mnemonic])
                    self.assertEqual(
                        action['script']['params']['collection_url'], [expansion.collection_version_url])
                    self.assertEqual(
                        action['script']['params']['collection_owner_url'], [expansion.owner_url])
                    self.assertEqual(action['retry_on_conflict'], 3)
                    self.assertNotIn('upsert', action)
                    self.assertNotIn('scripted_upsert', action)

            with patch('core.common.models.parallel_bulk', return_value=[]) as mapping_bulk_mock:
                expansion.batch_index(expansion.mappings, MappingDocument)
                self.assertEqual(mapping_bulk_mock.call_count, 1)
                actions = list(mapping_bulk_mock.call_args[0][1])
                self.assertEqual(len(actions), 1)
                self.assertEqual(actions[0]['_id'], mapping.id)
                self.assertEqual(actions[0]['script']['params']['expansion'], [expansion.mnemonic])

    def test_batch_index_empty_queryset(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)

        with patch('core.common.models.parallel_bulk') as bulk_mock:
            expansion.batch_index(Concept.objects.none(), ConceptDocument)
            bulk_mock.assert_not_called()

    def test_parent(self):
        collection = Collection(mnemonic='coll')
        self.assertEqual(Expansion(collection_version=collection).parent, collection)

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch('core.collections.models.index_expansion_concepts')
    def test_index_concepts_not_test_mode(self, index_expansion_concepts_mock):
        index_expansion_concepts_mock.__name__ = 'index_expansion_concepts'
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        concept = ConceptFactory()
        expansion.concepts.add(concept)

        with self.captureOnCommitCallbacks(execute=True):
            expansion.index_concepts()

        index_expansion_concepts_mock.apply_async.assert_called_once_with(
            (expansion.id, 1, None), task_id=ANY, queue='indexing', persist_args=True)
        self.assertTrue(Task.objects.filter(name='index_expansion_concepts').exists())

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch('core.collections.models.index_expansion_concepts')
    def test_index_concepts_not_test_mode_already_queued_deletes_task(self, index_expansion_concepts_mock):
        index_expansion_concepts_mock.__name__ = 'index_expansion_concepts'
        index_expansion_concepts_mock.apply_async.side_effect = AlreadyQueued(60)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        concept = ConceptFactory()
        expansion.concepts.add(concept)

        task_count_before = Task.objects.count()
        with self.captureOnCommitCallbacks(execute=True):
            expansion.index_concepts()

        self.assertEqual(Task.objects.count(), task_count_before)

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch('core.collections.models.index_expansion_mappings')
    def test_index_mappings_not_test_mode(self, index_expansion_mappings_mock):
        index_expansion_mappings_mock.__name__ = 'index_expansion_mappings'
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        concept1 = ConceptFactory()
        concept2 = ConceptFactory(parent=concept1.parent)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=concept1.parent)
        expansion.mappings.add(mapping)

        with self.captureOnCommitCallbacks(execute=True):
            expansion.index_mappings()

        index_expansion_mappings_mock.apply_async.assert_called_once_with(
            (expansion.id, 1, None), task_id=ANY, queue='indexing', persist_args=True)
        self.assertTrue(Task.objects.filter(name='index_expansion_mappings').exists())

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch('core.collections.models.index_expansion_mappings')
    def test_index_mappings_not_test_mode_already_queued_deletes_task(self, index_expansion_mappings_mock):
        index_expansion_mappings_mock.__name__ = 'index_expansion_mappings'
        index_expansion_mappings_mock.apply_async.side_effect = AlreadyQueued(60)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        concept1 = ConceptFactory()
        concept2 = ConceptFactory(parent=concept1.parent)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=concept1.parent)
        expansion.mappings.add(mapping)

        task_count_before = Task.objects.count()
        with self.captureOnCommitCallbacks(execute=True):
            expansion.index_mappings()

        self.assertEqual(Task.objects.count(), task_count_before)

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch('core.collections.models.readd_references_to_expansion_on_references_removal')
    @patch('core.collections.models.batch_index_resources')
    def test_delete_references_not_test_mode_queues_readd_task(self, batch_index_mock, readd_task_mock):
        readd_task_mock.name = 'core.common.tasks.readd_references_to_expansion_on_references_removal'
        batch_index_mock.apply_async = Mock()
        collection = OrganizationCollectionFactory()
        concept1 = ConceptFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.set([concept1])
        reference = CollectionReference(expression=concept1.uri, collection=collection)
        reference.save()
        reference.concepts.set([concept1])

        with self.captureOnCommitCallbacks(execute=True):
            expansion.delete_references(reference)

        task = Task.objects.get(
            name='core.common.tasks.readd_references_to_expansion_on_references_removal', args__0=expansion.id)
        readd_task_mock.apply_async.assert_called_once_with(
            (expansion.id, [reference.id]), queue='default', task_id=task.id, persist_args=True)
        self.assertTrue(Task.unfinished_readd_references_tasks().filter(args__0=expansion.id).exists())

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch('core.collections.models.readd_references_to_expansion_on_references_removal')
    @patch('core.collections.models.batch_index_resources')
    def test_delete_references_not_test_mode_queues_readd_task_with_toggle_off(
            self, batch_index_mock, readd_task_mock):
        batch_index_mock.apply_async = Mock()
        collection = OrganizationCollectionFactory()
        concept1 = ConceptFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.set([concept1])
        reference = CollectionReference(expression=concept1.uri, collection=collection)
        reference.save()
        reference.concepts.set([concept1])

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False), \
                self.captureOnCommitCallbacks(execute=True):
            expansion.delete_references(reference)

        readd_task_mock.apply_async.assert_called_once_with(
            (expansion.id, [reference.id]), queue='default', permanent=False)

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch('core.collections.models.batch_index_resources')
    def test_delete_expressions_not_test_mode_queues_batch_index(self, batch_index_mock):
        collection = OrganizationCollectionFactory()
        concept = ConceptFactory()
        mapping = MappingFactory()
        expansion = ExpansionFactory(collection_version=collection)
        expansion.concepts.set([concept])
        expansion.mappings.set([mapping])

        with self.captureOnCommitCallbacks(execute=True):
            expansion.delete_expressions([concept.url, mapping.url])

        self.assertEqual(batch_index_mock.apply_async.call_count, 2)
        batch_index_mock.apply_async.assert_any_call(
            ('concept', {'uri__in': [concept.url]}), queue='indexing', permanent=False)
        batch_index_mock.apply_async.assert_any_call(
            ('mapping', {'uri__in': [mapping.url]}), queue='indexing', permanent=False)

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch('core.collections.models.seed_children_to_expansion')
    def test_persist_not_test_mode_queues_seed_children_task(self, seed_children_mock):
        seed_children_mock.__name__ = 'seed_children_to_expansion'
        collection = OrganizationCollectionFactory()

        with self.captureOnCommitCallbacks(execute=True):
            expansion = Expansion.persist(index=False, collection_version=collection)

        seed_children_mock.apply_async.assert_called_once_with(
            (expansion.id, False), queue='indexing', task_id=ANY, persist_args=True)

    def test_get_resolved_repo_version_diff_skips_duplicate_url(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        source_head = OrganizationSourceFactory()
        source_v1 = OrganizationSourceFactory(
            mnemonic=source_head.mnemonic, organization=source_head.organization, version='v1', released=True)
        source_v2 = OrganizationSourceFactory(
            mnemonic=source_head.mnemonic, organization=source_head.organization, version='v2', released=True)
        expansion.explicit_source_versions.add(source_v1)
        expansion.evaluated_source_versions.add(source_v1)

        diff = expansion.get_resolved_repo_version_diff_with_latest_updates()

        self.assertEqual(diff, {source_v1.url: source_v2.url})

    def test_get_resolved_repo_version_diff_skips_a_repository_that_no_longer_resolves(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        # a release whose repository has no HEAD
        orphan = OrganizationCollectionFactory(version='v1', released=True)
        expansion.evaluated_collection_versions.add(orphan)

        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

    @staticmethod
    def _released_versions(factory, *versions):
        head = factory()
        return head, [
            factory(mnemonic=head.mnemonic, organization=head.organization, version=version, released=True)
            for version in versions
        ]

    def test_resolved_repo_updates_leave_out_a_version_a_reference_names(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        source, (source_v1, source_v2) = self._released_versions(OrganizationSourceFactory, 'v1', 'v2')
        expansion.explicit_source_versions.add(source_v1)
        # no reference names it any more, so a rebuild drops it
        self.assertEqual(
            expansion.get_resolved_repo_version_diff_with_latest_updates(), {source_v1.url: source_v2.url})

        CollectionReference(
            expression=f'{source.uri}v1/concepts/c1/', collection=collection, system=source.uri, version='v1',
            code='c1').save()

        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

    def test_resolved_repo_updates_keep_a_pin_after_an_unreadable_entry_for_its_source(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        source, (source_v1, _) = self._released_versions(OrganizationSourceFactory, 'v1', 'v2')
        CollectionReference(
            expression=f'{source.uri}concepts/c1/', collection=collection, system=source.uri, code='c1').save()
        expansion.evaluated_source_versions.add(source_v1)

        for value in (f'{source.uri}|v1', f'{source.uri}|v1|v2,{source.uri}|v1', f'{source.uri}|%00,{source.uri}|v1'):
            with self.subTest(value=value):
                Expansion.objects.filter(id=expansion.id).update(parameters={'system-version': value})
                expansion.refresh_from_db()
                with patch.object(ExpansionEvaluation, 'fhir_rules', True):
                    self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

    def test_resolved_repo_updates_leave_out_a_version_a_reference_s_system_names(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        _, (source_v1, _) = self._released_versions(OrganizationSourceFactory, 'v1', 'v2')
        CollectionReference(
            expression=f'{source_v1.uri}concepts/c1/', collection=collection, system=source_v1.uri, code='c1').save()
        # a rebuild evaluates it in that version and records it as explicit
        expansion.explicit_source_versions.add(source_v1)

        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

    def test_resolved_repo_updates_leave_out_the_release_holding_a_concept_version(self):
        source, old, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        _, expansion, _ = self._expansion_with_resource_version_reference(source, old)
        expansion.explicit_source_versions.add(v1)

        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True):
            self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

        # with the toggle off a rebuild records the latest release instead
        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=False):
            self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {v1.url: v2.url})

    def test_resolved_repo_updates_leave_out_a_version_a_concept_version_reference_s_system_names(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        source, (source_v1, _) = self._released_versions(OrganizationSourceFactory, 'v1', 'v2')
        CollectionReference(
            expression=f'{source.uri}v1/concepts/c1/1/', collection=collection, system=source.uri, version='v1',
            code='c1', resource_version='1').save()
        expansion.explicit_source_versions.add(source_v1)

        for resolution_on in (False, True):
            with patch.object(
                    CollectionReference, 'is_resource_version_repo_resolution_on', return_value=resolution_on):
                self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

    def test_resolved_repo_updates_with_no_parameters(self):
        collection = OrganizationCollectionFactory()
        _, (source_v1, source_v2) = self._released_versions(OrganizationSourceFactory, 'v1', 'v2')
        expansion = ExpansionFactory(collection_version=collection)
        expansion.evaluated_source_versions.add(source_v1)
        Expansion.objects.filter(id=expansion.id).update(parameters=None)
        expansion.refresh_from_db()

        self.assertEqual(
            expansion.get_resolved_repo_version_diff_with_latest_updates(), {source_v1.url: source_v2.url})

    def test_resolved_repo_updates_leave_out_a_version_system_version_names(self):
        collection = OrganizationCollectionFactory()
        source, (source_v1, _) = self._released_versions(OrganizationSourceFactory, 'v1', 'v2')
        other, (other_v1, other_v2) = self._released_versions(OrganizationSourceFactory, 'v1', 'v2')
        expansion = ExpansionFactory(
            collection_version=collection, parameters={'system-version': f'{source.uri}|v1,{other.uri}'})
        expansion.evaluated_source_versions.add(source_v1, other_v1)

        # a repository's bare URL resolves again on a rebuild
        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {other_v1.url: other_v2.url})

    def test_resolved_repo_updates_leave_out_what_system_version_names_beside_a_concept_version(self):
        """A reference to a concept version takes the release its source's other references are evaluated in, so what
        system-version names is what a rebuild records for both, however the entry names the source. The mix found
        on staging: versionless concept references, one naming an older release and one a concept version"""
        source = OrganizationSourceFactory(canonical_url='http://example.org/CodeSystem/named')
        concepts = [ConceptFactory(parent=source) for _ in range(3)]

        def release(version):
            repo = OrganizationSourceFactory(
                mnemonic=source.mnemonic, organization=source.organization, version=version, released=True,
                canonical_url=source.canonical_url)
            for concept in concepts:
                concept.get_latest_version().sources.add(repo)
            return repo

        v0, v1, v2 = release('v0'), release('v1'), release('v2')
        # of the source's owner, in whose namespace its canonical URL resolves
        collection = OrganizationCollectionFactory(organization=source.organization)
        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True):
            collection.add_expressions({'expressions': [
                f'{source.uri}concepts/{concepts[0].mnemonic}/',
                f'{source.uri}v0/concepts/{concepts[1].mnemonic}/',
                concepts[2].get_latest_version().uri,
            ]}, collection.created_by)

            for mnemonic, parameters, rules, kept in [
                    ('url', {'system-version': f'{source.uri}|v1'}, (False, True), {v0, v1}),
                    ('canonical', {'system-version': f'{source.canonical_url}|v1'}, (False, True), {v0, v1}),
                    ('spaced-key', {'system - version': f'{source.uri}|v1'}, (False, True), {v0, v1}),
                    # decides the version a reference names too, under FHIR's rules only
                    ('forced', {'force-system-version': f'{source.uri}|v1'}, (True,), {v1})]:
                for fhir_rules in rules:
                    with self.subTest(entry=mnemonic, fhir_rules=fhir_rules), patch.object(
                            ExpansionEvaluation, 'fhir_rules', new_callable=PropertyMock, return_value=fhir_rules):
                        expansion = Expansion.persist(
                            index=False, collection_version=collection, mnemonic=f'{mnemonic}-{fhir_rules}',
                            parameters=parameters)

                        self.assertEqual(set(expansion.explicit_source_versions.all()), kept)
                        self.assertEqual(list(expansion.evaluated_source_versions.all()), [v1])
                        expansion.parameters = parameters  # saving drops the spaces from a key; older rows have them
                        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

            # without system-version both are in the latest release, and a release after it is news
            expansion = Expansion.persist(index=False, collection_version=collection, mnemonic='latest')
            v3 = release('v3')
            self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {v2.url: v3.url})

    def test_resolved_repo_updates_keep_news_of_a_source_system_version_doesnt_name(self):
        named_source, unnamed_source = OrganizationSourceFactory(), OrganizationSourceFactory()
        concepts = {
            source: [ConceptFactory(parent=source) for _ in range(2)] for source in (named_source, unnamed_source)}

        def release(source, version):
            repo = OrganizationSourceFactory(
                mnemonic=source.mnemonic, organization=source.organization, version=version, released=True)
            for concept in concepts[source]:
                concept.get_latest_version().sources.add(repo)
            return repo

        release(named_source, 'v1')
        release(named_source, 'v2')
        unnamed_v1 = release(unnamed_source, 'v1')
        collection = OrganizationCollectionFactory()
        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True):
            collection.add_expressions({'expressions': [
                expression for source in (named_source, unnamed_source) for expression in (
                    f'{source.uri}concepts/{concepts[source][0].mnemonic}/',
                    concepts[source][1].get_latest_version().uri,
                )
            ]}, collection.created_by)
            expansion = Expansion.persist(
                index=False, collection_version=collection, mnemonic='named',
                parameters={'system-version': f'{named_source.uri}|v1'})

            unnamed_v2 = release(unnamed_source, 'v2')

            self.assertEqual(
                expansion.get_resolved_repo_version_diff_with_latest_updates(), {unnamed_v1.url: unnamed_v2.url})

    def test_resolved_repo_updates_for_concept_version_exclusions_follow_the_build_s_order(self):  # pylint: disable=too-many-locals
        """A build takes its exclusions in the order they were added, so a concept version exclusion picks among the
        releases of the includes and of the exclusions before it, and the preview agrees with a rebuild"""
        def release(source, version, *concepts):
            repo = OrganizationSourceFactory(
                mnemonic=source.mnemonic, organization=source.organization, version=version, released=True)
            for concept in concepts:
                concept.get_latest_version().sources.add(repo)
            return repo

        def recorded(expansion):
            return {
                version.url for relation in Expansion.REPO_VERSION_RELATIONS
                for version in getattr(expansion, relation).all()}

        for version_first in (True, False):
            source = OrganizationSourceFactory()
            by_version, by_code, kept = (ConceptFactory(parent=source) for _ in range(3))
            v1, v2 = release(source, 'v1', by_version, by_code, kept), release(source, 'v2', by_version)
            collection = OrganizationCollectionFactory()
            exclusions = [by_version.get_latest_version().uri, f'{source.uri}concepts/{by_code.mnemonic}/']
            with self.subTest(version_first=version_first), patch.object(
                    CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True):
                collection.add_expressions({'expressions': [
                    kept.get_latest_version().uri, by_code.get_latest_version().uri]}, collection.created_by)
                for expression in exclusions if version_first else reversed(exclusions):
                    collection.add_expressions({'exclude': True, 'expressions': [expression]}, collection.created_by)
                # stored out of the order they were added, as updates can leave rows: an unordered scan, by index too,
                # reads the later one first
                first, later = collection.references.exclude(include=True).order_by('id')
                for user in (UserProfileFactory(), first.created_by):
                    CollectionReference.objects.filter(id=first.id).update(created_by=user)
                self.assertEqual(list(
                    collection.references.exclude(include=True).values_list('id', flat=True)), [later.id, first.id])
                expansion = Expansion.persist(
                    index=False, collection_version=collection, mnemonic='named',
                    parameters={'system-version': f'{source.uri}|v1'})
                # added first, the concept version exclusion has no release of its source to pick among yet
                self.assertEqual(set(expansion.explicit_source_versions.all()), {v1, v2} if version_first else {v1})
                members = set(expansion.concepts.values_list('id', flat=True))
                self.assertEqual(members, {kept.get_latest_version().id})
                release(source, 'v3')

                before = recorded(expansion)
                diff = expansion.get_resolved_repo_version_diff_with_latest_updates()
                self.assertEqual(diff, {})
                expansion.seed_children(index=False, force_reevaluate=True)
                self.assertEqual(recorded(expansion), {diff.get(url, url) for url in before})
                self.assertEqual(set(expansion.concepts.values_list('id', flat=True)), members)

    def test_a_concept_version_exclusion_s_cascade_walks_the_release_its_include_s_walked(self):
        """Exclusions keep the order they were added in: a concept version exclusion added before a versionless one
        picks the release its include picked, so its cascade takes out all the include's brought in"""
        source = OrganizationSourceFactory()
        concept, target, other = (ConceptFactory(parent=source) for _ in range(3))
        mapping = MappingFactory(parent=source, from_concept=concept, to_concept=target, map_type='SAME-AS')

        def release(version, *resources):
            repo = OrganizationSourceFactory(
                mnemonic=source.mnemonic, organization=source.organization, version=version, released=True)
            for resource in resources:
                resource.get_latest_version().sources.add(repo)
            return repo

        release('v1', concept, target, other)
        release('v2', concept, target, mapping)
        collection = OrganizationCollectionFactory()
        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True):
            collection.add_expressions(
                {'expressions': [concept.get_latest_version().uri]}, collection.created_by, cascade='sourcetoconcepts')
            collection.add_expressions(
                {'exclude': True, 'expressions': [concept.get_latest_version().uri]}, collection.created_by,
                cascade='sourcetoconcepts')
            collection.add_expressions(
                {'exclude': True, 'expressions': [f'{source.uri}concepts/{other.mnemonic}/']}, collection.created_by)
            expansion = Expansion.persist(
                index=False, collection_version=collection, mnemonic='named',
                parameters={'system-version': f'{source.uri}|v1'})

            self.assertEqual(list(expansion.concepts.all()), [])
            self.assertEqual(list(expansion.mappings.all()), [])

    def test_resolved_repo_updates_pick_for_an_include_without_an_exclusion_s_version(self):
        """A build takes its includes first, so the version forced on an exclusion doesn't count for the release a
        concept version reference picks"""
        source = OrganizationSourceFactory()
        concept, excluded = ConceptFactory(parent=source), ConceptFactory(parent=source)

        def release(version, *concepts):
            repo = OrganizationSourceFactory(
                mnemonic=source.mnemonic, organization=source.organization, version=version, released=True)
            for _concept in concepts:
                _concept.get_latest_version().sources.add(repo)
            return repo

        _, v2 = release('v1', concept, excluded), release('v2', concept, excluded)
        collection = OrganizationCollectionFactory()
        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True), \
                patch.object(ExpansionEvaluation, 'fhir_rules', new_callable=PropertyMock, return_value=True):
            collection.add_expressions({'expressions': [concept.get_latest_version().uri]}, collection.created_by)
            collection.add_expressions(
                {'exclude': True, 'expressions': [f'{source.uri}concepts/{excluded.mnemonic}/']},
                collection.created_by)
            self.assertEqual(
                list(collection.references.filter(include=False).values_list('system', flat=True)), [source.uri])
            expansion = Expansion.persist(
                index=False, collection_version=collection, mnemonic='forced',
                parameters={'force-system-version': f'{source.uri}|v1'})
            release('v3', excluded)

            self.assertEqual(list(expansion.explicit_source_versions.all()), [v2])
            self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

    def test_resolved_repo_updates_for_concept_versions_alone_follow_what_the_build_picks(self):
        """system-version doesn't decide the release a concept version reference picks, so with no versionless
        reference to its source a rebuild picks the newest release holding it, named or not"""
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)

        def release(version, *concepts):
            repo = OrganizationSourceFactory(
                mnemonic=source.mnemonic, organization=source.organization, version=version, released=True)
            for _concept in concepts:
                _concept.get_latest_version().sources.add(repo)
            return repo

        _, v2 = release('v1', concept), release('v2', concept)
        collection = OrganizationCollectionFactory()
        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True):
            collection.add_expressions({'expressions': [concept.get_latest_version().uri]}, collection.created_by)
            expansion = Expansion.persist(
                index=False, collection_version=collection, mnemonic='named',
                parameters={'system-version': f'{source.uri}|v1'})

            self.assertEqual(list(expansion.explicit_source_versions.all()), [v2])
            self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

            release('v3')  # without the concept: a rebuild still picks v2
            self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})
            expansion.seed_children(index=False, force_reevaluate=True)
            self.assertEqual(list(expansion.explicit_source_versions.all()), [v2])

            v4 = release('v4', concept)  # with it: a rebuild moves to it, which is news
            self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {v2.url: v4.url})

    def test_resolved_repo_updates_leave_out_a_lock_built_expansion_s_value_set_locks(self):
        collection = OrganizationCollectionFactory()
        _, (value_set_v1, value_set_v2) = self._released_versions(OrganizationCollectionFactory, 'v1', 'v2')
        expansion = ExpansionFactory(collection_version=collection, built_with=VERSION_EXPANSION_LOCK)
        expansion.evaluated_collection_versions.add(value_set_v1)

        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

        Expansion.objects.filter(id=expansion.id).update(built_with=VERSION_EXPANSION_LATEST)
        expansion.refresh_from_db()
        self.assertEqual(
            expansion.get_resolved_repo_version_diff_with_latest_updates(), {value_set_v1.url: value_set_v2.url})

    def test_resolved_repo_updates_leave_out_head_where_it_is_named(self):
        collection = OrganizationCollectionFactory()
        source, _ = self._released_versions(OrganizationSourceFactory, 'v1')
        other, (other_v1,) = self._released_versions(OrganizationSourceFactory, 'v1')
        expansion = ExpansionFactory(collection_version=collection, parameters={'system-version': f'{other.uri}|HEAD'})
        # HEAD named by a reference's version, and by system-version
        CollectionReference(
            expression=f'{source.uri}HEAD/concepts/c1/', collection=collection, system=source.uri, version='HEAD',
            code='c1').save()
        expansion.explicit_source_versions.add(source)
        expansion.evaluated_source_versions.add(other)

        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {})

        expansion.parameters = {}
        self.assertEqual(expansion.get_resolved_repo_version_diff_with_latest_updates(), {other.url: other_v1.url})

    def test_filter_queryset_not_implemented(self):
        with self.assertRaises(NotImplementedError):
            ExpansionSystemParameter.filter_queryset(
                Concept.objects.none(), Source.objects.none(), Collection.objects.none())

    @override_settings(TEST_MODE=False, ES_SYNC=False)
    @patch('core.collections.models.batch_index_resources')
    def test_add_references_excludes_via_queryset_with_include_system_versions(self, batch_index_mock):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        expansion.parameters = {'system-version': source.uri}
        expansion.save()
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(concept1.get_latest_version())
        expansion.mappings.add(mapping)

        exclude_concept_ref = CollectionReference(
            expression=concept1.uri, collection=collection, system=source.uri,
            code=concept1.mnemonic, include=False
        )
        exclude_concept_ref.evaluate()
        exclude_concept_ref.save()
        exclude_mapping_ref = CollectionReference(
            expression=mapping.uri, collection=collection, system=source.uri,
            code=mapping.mnemonic, reference_type='mappings', include=False
        )
        exclude_mapping_ref.evaluate()
        exclude_mapping_ref.save()

        expansion.add_references(
            collection.references.all(), index=True, is_adding_all=False, force_reevaluate=True
        )

        self.assertTrue(batch_index_mock.apply_async.called)
        self.assertEqual(expansion.concepts.count(), 0)
        self.assertEqual(expansion.mappings.count(), 0)

    def test_add_references_excludes_in_test_mode(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        mapping = MappingFactory(from_concept=concept1, to_concept=concept2, parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(concept1.get_latest_version())
        expansion.mappings.add(mapping)

        exclude_concept_ref = CollectionReference(
            expression=concept1.uri, collection=collection, system=source.uri,
            code=concept1.mnemonic, include=False
        )
        exclude_concept_ref.evaluate()
        exclude_concept_ref.save()
        exclude_mapping_ref = CollectionReference(
            expression=mapping.uri, collection=collection, system=source.uri,
            code=mapping.mnemonic, reference_type='mappings', include=False
        )
        exclude_mapping_ref.evaluate()
        exclude_mapping_ref.save()

        expansion.add_references(
            collection.references.all(), index=True, is_adding_all=False, force_reevaluate=True
        )

        self.assertEqual(expansion.concepts.count(), 0)
        self.assertEqual(expansion.mappings.count(), 0)

    def test_add_references_reference_without_system_resolves_none_system_version(self):
        collection = OrganizationCollectionFactory()
        valueset_collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()

        reference = CollectionReference(
            expression=valueset_collection.uri, collection=collection, valueset=[valueset_collection.uri]
        )
        reference.evaluate()
        reference.save()

        expansion.add_references(
            collection.references.all(), index=False, is_adding_all=True, force_reevaluate=True
        )

        self.assertEqual(expansion.concepts.count(), 0)
        self.assertEqual(expansion.mappings.count(), 0)


    def _evaluated_expansion(self, source, references):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        collection.expansion_uri = expansion.uri
        collection.save()
        for expression in references:
            reference = CollectionReference(
                expression=expression, collection=collection, system=source.uri, cascade='sourcetoconcepts')
            reference.evaluate()
            reference.save()
        return collection, expansion

    def test_re_evaluate_moves_to_newer_release_and_drops_stale_members(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='c1')
        old_version = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        collection, expansion = self._evaluated_expansion(source, [source.uri + 'concepts/'])
        stale = ConceptFactory(parent=source, mnemonic='stale')
        expansion.concepts.add(stale)
        expansion.evaluated_source_versions.add(old_version)
        new_version = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)

        with patch('core.collections.models.batch_index_resources') as batch_index_mock, \
                patch.object(Expansion, 'index_resources'):
            expansion.add_references(
                collection.references.all(), index=True, is_adding_all=True, force_reevaluate=True)

        self.assertEqual(expansion.id, Expansion.objects.get(mnemonic='e1', collection_version=collection).id)
        self.assertNotIn(old_version.id, expansion.evaluated_source_versions.values_list('id', flat=True))
        self.assertNotIn(stale.id, expansion.concepts.values_list('id', flat=True))
        self.assertNotIn(
            old_version.id, expansion.evaluated_source_versions.values_list('id', flat=True))
        for version in expansion.evaluated_source_versions.all():
            self.assertEqual(version.id, new_version.id)
        batch_index_mock.assert_any_call('concept', {'id__in': [stale.id]})
        self.assertIsNotNone(concept)

    def test_unreleased_or_retired_version_never_picked_implicitly(self):
        source = OrganizationSourceFactory()
        released = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=False)
        OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v3', released=True, retired=True)

        self.assertEqual(source.get_latest_released_version().id, released.id)

    def test_add_references_indexes_only_post_dedupe_members(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, mnemonic='c1')
        latest = concept.get_latest_version()
        collection, expansion = self._evaluated_expansion(source, [concept.uri, latest.uri])
        by_expression = {concept.uri: concept, latest.uri: latest}

        def get_concepts(reference, *args, **kwargs):  # pylint: disable=unused-argument
            return Concept.objects.filter(id=by_expression[reference.expression].id), Mapping.objects.none()

        with patch.object(CollectionReference, 'get_concepts', get_concepts), \
                patch.object(Expansion, 'index_resources') as index_mock, \
                patch.object(Expansion, 'full_index_resources') as full_index_mock:
            expansion.add_references(
                collection.references.all(), index=True, is_adding_all=True, force_reevaluate=True)

        self.assertEqual(list(expansion.concepts.values_list('id', flat=True)), [latest.id])
        self.assertEqual(index_mock.call_args[0][0], [latest.id])
        full_index_mock.assert_called_once_with([concept.id], [])


    @staticmethod
    def _expansion_with_resource_version_reference(source, concept_version, mnemonic='e1'):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic=mnemonic)
        collection.expansion_uri = expansion.uri
        collection.save()
        reference = CollectionReference(
            expression=concept_version.uri, collection=collection, system=source.uri,
            code=concept_version.mnemonic, resource_version=concept_version.version)
        reference.evaluate()
        reference.save()
        return collection, expansion, reference

    @staticmethod
    def _toggles_off_in_production():
        """These dry runs compare production with the toggles under test on, whatever the fixture says"""
        Toggle.objects.filter(
            name__in=[RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE, EXPANSION_LOCKED_REPO_VERSION_TOGGLE]
        ).update(production=False)

    @staticmethod
    def _rebuild(collection, expansion):
        with patch.object(Expansion, 'index_resources'), patch.object(Expansion, 'full_index_resources'):
            expansion.add_references(
                collection.references.all(), index=True, is_adding_all=True, force_reevaluate=True)

    def test_rebuild_keeps_resource_version_held_by_older_release(self):
        source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, _ = self._expansion_with_resource_version_reference(source, old)

        self._rebuild(collection, expansion)

        self.assertEqual(list(expansion.concepts.all()), [old])
        self.assertEqual(list(expansion.explicit_source_versions.all()), [v1])
        self.assertEqual(expansion.unresolved_repo_versions, [])

    def test_rebuild_keeps_a_retired_version_system_version_names_by_its_url(self):
        source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        for entry in (f'{source.uri}v1/', f'{source.uri}|v1'):
            with self.subTest(entry=entry):
                collection = OrganizationCollectionFactory()
                expansion = ExpansionFactory(
                    collection_version=collection, mnemonic='e1', parameters={'system-version': entry})
                collection.expansion_uri = expansion.uri
                collection.save()
                CollectionReference(
                    expression=source.uri + 'concepts/c1/', collection=collection, system=source.uri,
                    code='c1').save()
                Source.objects.filter(id=v1.id).update(retired=True)

                self._rebuild(collection, expansion)

                self.assertEqual(list(expansion.concepts.all()), [old])
                self.assertEqual(list(expansion.evaluated_source_versions.all()), [v1])
                self.assertEqual(expansion.unresolved_repo_versions, [])

    def test_rebuild_resolves_a_reference_whose_system_names_a_retired_version_by_its_url(self):
        _, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        collection.expansion_uri = expansion.uri
        collection.save()
        CollectionReference(expression=v1.uri + 'concepts/c1/', collection=collection, system=v1.uri, code='c1').save()
        Source.objects.filter(id=v1.id).update(retired=True)

        self._rebuild(collection, expansion)

        self.assertEqual(list(expansion.concepts.all()), [old])
        # a version its system URL names is explicit, as a version field is
        self.assertEqual(list(expansion.explicit_source_versions.all()), [v1])
        self.assertEqual(expansion.evaluated_source_versions.count(), 0)
        self.assertEqual(expansion.unresolved_repo_versions, [])

    @staticmethod
    def _expansion_locked_to(version):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.evaluated_source_versions.add(version)
        return collection, expansion

    def test_add_references_evaluates_a_reference_in_the_version_its_system_names(self):
        _, old, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        for system in (v1.uri, v1.uri.rstrip('/')):
            with self.subTest(system=system):
                collection, expansion = self._expansion_locked_to(v2)
                reference = CollectionReference(
                    expression=v1.uri + 'concepts/c1/', collection=collection, system=system, code='c1')
                reference.save()

                with patch.object(Expansion, 'index_resources'), patch.object(Expansion, 'full_index_resources'):
                    expansion.add_references([reference])

                self.assertEqual(list(expansion.concepts.all()), [old])
                self.assertEqual(list(expansion.explicit_source_versions.all()), [v1])
                self.assertEqual(list(expansion.evaluated_source_versions.all()), [v2])
                self.assertEqual(expansion.get_source_versions_resolved_by(reference, v1), [v1])

    def test_a_later_unversioned_reference_takes_the_latest_release_not_a_version_another_reference_names(self):
        source, _, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        collection.expansion_uri = expansion.uri
        collection.save()
        named = CollectionReference(expression=v1.uri + 'concepts/c1/', collection=collection, system=v1.uri, code='c1')
        unversioned = CollectionReference(
            expression=source.uri + 'concepts/c1/', collection=collection, system=source.uri, code='c1')

        with patch.object(Expansion, 'index_resources'), patch.object(Expansion, 'full_index_resources'):
            for reference in (named, unversioned):
                reference.save()
                expansion.add_references([reference])

        self.assertEqual(list(expansion.explicit_source_versions.all()), [v1])
        self.assertEqual(list(expansion.evaluated_source_versions.all()), [v2])

    def test_a_named_version_its_creator_cannot_view_adds_nothing_as_a_missing_one_does(self):
        source, _, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        Source.objects.filter(id=v2.id).update(public_access=ACCESS_TYPE_NONE)
        for system in (v2.uri, f'{source.uri}v3/'):
            with self.subTest(system=system):
                collection, expansion = self._expansion_locked_to(v1)
                reference = CollectionReference(
                    expression=system + 'concepts/c1/', collection=collection, system=system, code='c1',
                    created_by=UserProfileFactory())
                reference.save()

                with patch.object(Expansion, 'index_resources'), patch.object(Expansion, 'full_index_resources'):
                    expansion.add_references([reference])

                self.assertEqual(expansion.concepts.count(), 0)

    def test_system_version_parameter_does_not_override_a_version_the_system_names(self):
        source, old, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(
            collection_version=collection, mnemonic='e1', parameters={'system-version': f'{source.uri}|v2'})
        collection.expansion_uri = expansion.uri
        collection.save()
        CollectionReference(expression=v1.uri + 'concepts/c1/', collection=collection, system=v1.uri, code='c1').save()

        self._rebuild(collection, expansion)

        self.assertEqual(list(expansion.concepts.all()), [old])
        self.assertEqual(list(expansion.explicit_source_versions.all()), [v1])
        self.assertNotIn(v2.id, expansion.evaluated_source_versions.values_list('id', flat=True))

    def test_rebuild_drops_resource_version_held_by_older_release_with_toggle_off(self):
        source, old, _, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, _ = self._expansion_with_resource_version_reference(source, old)

        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=False):
            self._rebuild(collection, expansion)

        self.assertEqual(expansion.concepts.count(), 0)
        self.assertEqual(list(expansion.explicit_source_versions.all()), [v2])

    def test_rebuild_keeps_resource_version_no_version_holds_as_unresolved(self):
        source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, reference = self._expansion_with_resource_version_reference(source, old)
        old.sources.remove(v1)

        self._rebuild(collection, expansion)

        self.assertEqual(list(expansion.concepts.all()), [old])
        self.assertEqual(expansion.explicit_source_versions.count(), 0)
        self.assertEqual(expansion.unresolved_repo_versions, [{
            'url': reference.expression, 'namespace': None, 'version': old.version,
            'type': 'reference.resource_version'
        }])

    def test_add_references_marks_pinned_reference_no_version_holds(self):
        source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        _, expansion, reference = self._expansion_with_resource_version_reference(source, old)
        old.sources.remove(v1)

        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True), \
                patch.object(Expansion, 'index_resources'):
            expansion.add_references([reference])

        self.assertEqual(reference.unresolved_reason, REFERENCE_VERSION_NOT_HELD)
        self.assertEqual(list(expansion.concepts.all()), [old])

    def test_add_references_marks_pinned_reference_no_version_holds_on_an_auto_generated_expansion(self):
        source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        old.sources.remove(v1)

        for is_resolution_on, reason in ((True, REFERENCE_VERSION_NOT_HELD), (False, REFERENCE_FOUND_NOTHING)):
            with self.subTest(is_resolution_on=is_resolution_on), patch.object(
                    CollectionReference, 'is_resource_version_repo_resolution_on', return_value=is_resolution_on), \
                    patch.object(Expansion, 'index_resources'):
                _, expansion, reference = self._expansion_with_resource_version_reference(
                    source, old, 'autoexpand-HEAD')
                self.assertTrue(expansion.is_auto_generated)
                expansion.add_references([reference])

                self.assertEqual(reference.unresolved_reason, reason)
                self.assertEqual(expansion.concepts.count(), 0)

    def test_release_added_after_is_the_release_missing_what_head_holds(self):
        source = OrganizationSourceFactory()
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        concept = ConceptFactory(parent=source, mnemonic='c1')
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        user = collection.created_by

        def reference(**kwargs):
            return CollectionReference(collection=collection, system=source.uri, **kwargs)

        self.assertEqual(reference(code='c1').get_release_added_after(expansion, user), release)
        # with the resolution toggle on, it would resolve in HEAD instead
        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=False):
            self.assertEqual(
                reference(code='c1', resource_version=concept.get_latest_version().version).get_release_added_after(
                    expansion, user),
                release)
        self.assertIsNone(reference(code='c2').get_release_added_after(expansion, user))
        self.assertIsNone(reference(code='c1', version='v1').get_release_added_after(expansion, user))
        self.assertIsNone(reference(filter=[{'property': 'q', 'value': 'c1'}]).get_release_added_after(
            expansion, user))

        release.released = False
        release.save()
        self.assertIsNone(reference(code='c1').get_release_added_after(expansion, user))

    def test_release_added_after_checks_a_release_s_access_and_head_once(self):
        source = OrganizationSourceFactory()
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        ConceptFactory(parent=source, mnemonic='c1')
        ConceptFactory(parent=source, mnemonic='c2')
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        system_version_cache, release_head_cache = {}, {}

        with patch.object(Source, 'has_view_access', autospec=True, return_value=True) as has_view_access:
            for code in ('c1', 'c2', 'c3'):
                reference = CollectionReference(collection=collection, system=source.uri, code=code)
                found = reference.get_release_added_after(
                    expansion, collection.created_by, system_version_cache, release_head_cache)
                self.assertEqual(found, None if code == 'c3' else release)

        has_view_access.assert_called_once()
        self.assertEqual(release_head_cache[release.id].id, source.id)

    def test_add_references_a_pinned_reference_whose_valueset_cant_be_applied_says_so(self):
        source, old, _, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        _, expansion, reference = self._expansion_with_resource_version_reference(source, old)
        reference.valueset = [OrganizationCollectionFactory().uri]
        reference.clear_resolution_cache()

        with patch.object(CollectionReference, 'is_resource_version_repo_resolution_on', return_value=True), \
                patch.object(Expansion, 'index_resources'):
            expansion.add_references([reference])

        self.assertEqual(reference.unresolved_reason, REFERENCE_VALUESET_NOT_EXPANDED)
        self.assertEqual(expansion.concepts.count(), 0)
        self.assertNotIn(
            'reference.resource_version', [entry['type'] for entry in expansion.unresolved_repo_versions])

    @staticmethod
    def _system_reference(collection, system, version):
        reference = CollectionReference(
            expression=f'{system}{version}/concepts/c1/', collection=collection, system=system, version=version,
            code='c1')
        reference.save()
        return reference

    def test_add_references_keeps_earlier_unresolved_entries(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        first = self._system_reference(collection, '/orgs/missing/sources/one/', 'v1')
        second = self._system_reference(collection, '/orgs/missing/sources/two/', 'v1')

        expansion.add_references([first], index=False)
        expansion.add_references([second], index=False)
        expansion.add_references([CollectionReference.objects.get(id=first.id)], index=False)

        entries = Expansion.objects.get(id=expansion.id).unresolved_repo_versions
        self.assertEqual(
            [(entry['url'], entry['version']) for entry in entries],
            [('/orgs/missing/sources/one/', 'v1'), ('/orgs/missing/sources/two/', 'v1')])

    def test_add_references_merges_into_the_stored_entries_not_a_stale_copy(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        expansion.add_references(
            [self._system_reference(collection, '/orgs/missing/sources/one/', 'v1')], index=False)
        stale = Expansion.objects.get(id=expansion.id)
        # what a delete of that reference writes while the add runs
        Expansion.objects.filter(id=expansion.id).update(unresolved_repo_versions=[])

        stale.add_references([self._system_reference(collection, '/orgs/missing/sources/two/', 'v1')], index=False)

        entries = Expansion.objects.get(id=expansion.id).unresolved_repo_versions
        self.assertEqual([entry['url'] for entry in entries], ['/orgs/missing/sources/two/'])

    def test_merge_unresolved_entries_keeps_their_order(self):
        def entry(url):
            return {'url': url, 'namespace': None, 'version': 'v1', 'type': 'reference.system'}
        evaluated = {('reference.system', '/b/', 'v1'), ('reference.system', '/d/', 'v1')}

        merged = Expansion.merge_unresolved_entries(
            [entry('/a/'), entry('/b/'), entry('/c/')], [entry('/d/'), entry('/b/'), entry('/b/')], evaluated)

        self.assertEqual([item['url'] for item in merged], ['/a/', '/b/', '/c/', '/d/'])

    def test_add_references_drops_an_unresolved_entry_once_it_resolves(self):
        source = OrganizationSourceFactory()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        resolving = self._system_reference(collection, source.uri, 'v1')
        missing = self._system_reference(collection, '/orgs/missing/sources/two/', 'v1')
        expansion.add_references([resolving, missing], index=False)
        self.assertEqual(len(Expansion.objects.get(id=expansion.id).unresolved_repo_versions), 2)
        OrganizationSourceFactory(mnemonic=source.mnemonic, organization=source.organization, version='v1')

        expansion.add_references([CollectionReference.objects.get(id=resolving.id)], index=False)

        entries = Expansion.objects.get(id=expansion.id).unresolved_repo_versions
        self.assertEqual([entry['url'] for entry in entries], ['/orgs/missing/sources/two/'])

    def test_add_references_marks_health_not_current_when_the_unresolved_entries_change(self):
        source = OrganizationSourceFactory()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        resolving = self._system_reference(collection, source.uri, 'v1')
        expansion.add_references([resolving], index=False)

        def store_current_health():
            Expansion.objects.filter(id=expansion.id).update(health_is_current=True)
            return Expansion.objects.get(id=expansion.id).health_revision

        revision = store_current_health()
        expansion.add_references([CollectionReference.objects.get(id=resolving.id)], index=False)
        unchanged = Expansion.objects.get(id=expansion.id)
        self.assertEqual((unchanged.health_revision, unchanged.health_is_current), (revision, True))

        OrganizationSourceFactory(mnemonic=source.mnemonic, organization=source.organization, version='v1')
        revision = store_current_health()
        expansion.add_references([CollectionReference.objects.get(id=resolving.id)], index=False)

        changed = Expansion.objects.get(id=expansion.id)
        self.assertEqual(changed.unresolved_repo_versions, [])
        self.assertGreater(changed.health_revision, revision)
        self.assertIsNone(changed.health_is_current)

    def test_merge_unresolved_entries_treats_a_null_and_a_blank_version_as_one(self):
        def entry(version):
            return {'url': '/a/', 'namespace': None, 'version': version, 'type': 'reference.system'}

        merged = Expansion.merge_unresolved_entries([entry(None)], [entry('')], set())

        self.assertEqual(len(merged), 1)

    def test_rebuild_starts_unresolved_entries_from_empty(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        expansion.add_references(
            [self._system_reference(collection, '/orgs/missing/sources/one/', 'v1')], index=False)
        CollectionReference.objects.filter(collection=collection).delete()

        expansion.add_references(collection.references.all(), index=False, is_adding_all=True, force_reevaluate=True)

        self.assertEqual(Expansion.objects.get(id=expansion.id).unresolved_repo_versions, [])

    def test_add_references_marks_include_references_that_add_nothing(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        found = CollectionReference(
            expression=concept.uri, collection=collection, system=source.uri, code=concept.mnemonic)
        missing_mapping = CollectionReference(
            expression=f'{source.uri}mappings/nothing/', collection=collection, system=source.uri, code='nothing',
            reference_type='mappings')
        missing_exclude = CollectionReference(
            expression=f'{source.uri}concepts/nothing/', collection=collection, system=source.uri, code='nothing',
            include=False)
        for reference in (found, missing_mapping, missing_exclude):
            reference.save()

        with patch.object(Expansion, 'index_resources'):
            expansion.add_references([found, missing_mapping, missing_exclude])

        self.assertIsNone(found.unresolved_reason)
        self.assertEqual(missing_mapping.unresolved_reason, REFERENCE_FOUND_NOTHING)
        self.assertIsNone(missing_exclude.unresolved_reason)

    def test_add_references_marks_reference_whose_members_the_parameters_filter_out(self):
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, retired=True)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        expansion.parameters = {**expansion.parameters, 'activeOnly': True}
        expansion.save()
        reference = CollectionReference(
            expression=concept.uri, collection=collection, system=source.uri, code=concept.mnemonic)
        reference.save()

        with patch.object(Expansion, 'index_resources'):
            expansion.add_references([reference])

        self.assertEqual(reference.unresolved_reason, REFERENCE_EXCLUDED_BY_PARAMETERS)
        self.assertEqual(expansion.concepts.count(), 0)

    def test_evaluated_repo_version_urls_name_the_repository_when_no_version_resolves(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        reference = CollectionReference(
            expression='/orgs/nobody/sources/nothing/concepts/c1/', collection=collection,
            system='/orgs/nobody/sources/nothing/', code='c1')

        self.assertEqual(
            reference.get_evaluated_repo_version_urls(expansion, None), ['/orgs/nobody/sources/nothing/'])

    def test_evaluated_repo_version_urls_name_only_versions_the_user_can_view(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True,
            public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory()
        source.organization.members.add(member)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        reference = CollectionReference(
            expression=f'{source.uri}concepts/c1/', collection=collection, system=source.uri, code='c1')

        self.assertEqual(reference.get_evaluated_repo_version_urls(expansion, member), [release.uri])
        self.assertEqual(reference.get_evaluated_repo_version_urls(expansion, UserProfileFactory()), [source.uri])

    def test_evaluated_repo_version_urls_treat_a_named_version_the_user_cannot_view_as_missing(self):
        # an org named like a repository type, so only the segment's position tells a version
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='sources'))
        recorded = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        private = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True,
            public_access=ACCESS_TYPE_NONE)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        expansion.evaluated_source_versions.add(recorded)
        user = UserProfileFactory()

        def evaluated_urls(system):
            reference = CollectionReference(
                expression=f"{system.rstrip('/')}/concepts/c1/", collection=collection, system=system, code='c1')
            return reference.get_evaluated_repo_version_urls(expansion, user)

        for suffix in ('', '?q=a/b/'):  # the resolver drops the query string
            for system in (f'{source.uri}v3', f'{source.uri}v3/', private.uri.rstrip('/'), private.uri):
                self.assertEqual(evaluated_urls(system + suffix), [system + suffix])
            # versionless, it names the release the expansion recorded, whatever newer release it can't view exists
            self.assertEqual(evaluated_urls(source.uri + suffix), [recorded.uri])
        self.assertEqual(evaluated_urls('/orgs/acme//catalog/'), ['/orgs/acme//catalog/'])

    def test_rebuild_with_filter_reference_under_release_adds_its_resource_versions(self):
        source, release, _, concept_version = CollectionReferenceTest.released_source_with_concepts()
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        reference = CollectionReference(
            expression=source.uri, collection=collection, system=source.uri, created_by=source.created_by,
            filter=[{'property': 'concept_class', 'value': 'Diagnosis', 'op': '='}])
        reference.save()

        self._rebuild(collection, expansion)

        self.assertEqual(list(expansion.concepts.all()), [concept_version])
        self.assertEqual(list(expansion.evaluated_source_versions.all()), [release])

    def test_add_references_reuses_locked_version_holding_resource_version(self):
        source, old, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        old.sources.add(v2)
        collection, expansion, _ = self._expansion_with_resource_version_reference(source, old)
        expansion.evaluated_source_versions.add(v1)

        with patch.object(Expansion, 'index_resources'):
            expansion.add_references(collection.references.all())

        self.assertEqual(list(expansion.concepts.all()), [old])
        self.assertEqual(list(expansion.explicit_source_versions.all()), [v1])

    def test_add_references_looks_up_holding_versions_once_per_repository(self):
        source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, _ = self._expansion_with_resource_version_reference(source, old)
        other = ConceptFactory(parent=source, mnemonic='c2').get_latest_version()
        other.sources.add(v1)
        reference = CollectionReference(
            expression=other.uri, collection=collection, system=source.uri, code=other.mnemonic,
            resource_version=other.version)
        reference.evaluate()
        reference.save()

        with patch.object(
                CollectionReference, 'get_repo_versions_holding_resource_versions',
                wraps=CollectionReference.get_repo_versions_holding_resource_versions) as lookup:
            self._rebuild(collection, expansion)

        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(sorted(expansion.concepts.values_list('id', flat=True)), sorted([old.id, other.id]))
        self.assertEqual(list(expansion.explicit_source_versions.all()), [v1])

    def test_dry_run_rebuild_reports_changes_per_reference_without_saving(self):
        source, old, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, reference = self._expansion_with_resource_version_reference(source, old)
        self._rebuild(collection, expansion)
        self._toggles_off_in_production()

        with override_settings(ENV='production'):
            report = expansion.dry_run_rebuild()

        removed = {'type': 'concepts', 'status': 'removed', 'before': old.uri, 'after': None}
        self.assertEqual(report['expansion'], expansion.uri)
        self.assertEqual(report['concepts'], {'added': 0, 'removed': 1, 'changed': 0})
        self.assertEqual(report['references'], {reference.expression: [removed]})
        self.assertEqual(report['unattributed'], [])
        self.assertEqual(report['explicit_source_versions'], {'before': [v1.uri], 'after': [v2.uri]})
        self.assertEqual(list(expansion.concepts.all()), [old])
        self.assertEqual(list(expansion.explicit_source_versions.all()), [v1])

    def test_dry_run_rebuild_without_changes(self):
        source, old, _, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, _ = self._expansion_with_resource_version_reference(source, old)
        self._rebuild(collection, expansion)

        report = expansion.dry_run_rebuild()

        self.assertEqual(report['concepts'], {'added': 0, 'removed': 0, 'changed': 0})
        self.assertEqual(report['references'], {})
        self.assertNotIn('explicit_source_versions', report)

    def test_diff_members(self):
        self.assertEqual(
            Expansion.diff_members(
                {1: '/c/1/v1/', 2: '/c/2/v1/', 3: '/c/3/v1/'}, {1: '/c/1/v1/', 2: '/c/2/v2/', 4: '/c/4/'}),
            {
                2: {'status': 'changed', 'before': '/c/2/v1/', 'after': '/c/2/v2/'},
                3: {'status': 'removed', 'before': '/c/3/v1/', 'after': None},
                4: {'status': 'added', 'before': None, 'after': '/c/4/'},
            }
        )

    def test_dry_run_expansions_command(self):
        source, old, _, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, reference = self._expansion_with_resource_version_reference(source, old)
        self._rebuild(collection, expansion)
        self._toggles_off_in_production()
        out = StringIO()

        call_command(
            'dry_run_expansions', collection.uri, '--env', 'production', stdout=out)

        output = out.getvalue()
        self.assertIn(expansion.uri, output)
        self.assertIn('concepts: 0 added, 1 removed, 0 changed', output)
        self.assertIn(f'{reference.expression}: 1 member(s) would change', output)
        self.assertEqual(list(expansion.concepts.all()), [old])

        with self.assertRaises(CommandError):
            call_command('dry_run_expansions', stdout=out)
        with self.assertRaises(CommandError):
            call_command('dry_run_expansions', collection.uri, '--env', 'nowhere', stdout=out)

    def test_dry_run_rolls_back_and_queues_no_task(self):
        self._toggles_off_in_production()
        dry_run = ExpansionDryRun([EXPANSION_LOCKED_REPO_VERSION_TOGGLE])

        with dry_run.rolled_back(set()):
            OrganizationCollectionFactory(mnemonic='dry')
            seed_children_to_expansion.apply_async((0,))
            self.assertFalse(Toggle.get(EXPANSION_LOCKED_REPO_VERSION_TOGGLE))
        with dry_run.rolled_back(dry_run.toggles):
            self.assertTrue(Toggle.get(EXPANSION_LOCKED_REPO_VERSION_TOGGLE))

        self.assertFalse(Collection.objects.filter(mnemonic='dry').exists())
        self.assertEqual(dry_run.blocked_tasks, {seed_children_to_expansion.name: 1})
        self.assertEqual(ExpansionDryRun.unknown_toggles([EXPANSION_LOCKED_REPO_VERSION_TOGGLE, 'NOPE']), ['NOPE'])

    def test_dry_run_rebuild_with_toggle(self):
        source, old, _, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, reference = self._expansion_with_resource_version_reference(source, old)
        self._rebuild(collection, expansion)
        self._toggles_off_in_production()

        report = ExpansionDryRun([RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE]).rebuild(expansion)

        added = {'type': 'concepts', 'status': 'added', 'before': None, 'after': old.uri}
        self.assertEqual(report['key'], expansion.uri)
        self.assertEqual(report['concepts'], {'added': 1, 'removed': 0, 'changed': 0})
        self.assertEqual(report['references'], {reference.expression: [added]})
        self.assertEqual(len(report['seconds']), 2)
        self.assertEqual(list(expansion.concepts.all()), [old])

    def test_dry_run_add_with_lock_toggle(self):
        _, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = self.locked_auto_expansion(v1)
        collection.add_expressions({'expressions': [old.versioned_object.uri]}, collection.created_by)
        reference = collection.references.get()

        self._toggles_off_in_production()
        report = ExpansionDryRun([EXPANSION_LOCKED_REPO_VERSION_TOGGLE]).add(collection, reference)

        self.assertEqual(report['key'], f'{collection.uri} {reference.expression}')
        changes = report['references'][reference.expression]
        self.assertEqual(len(changes), 1)
        self.assertNotEqual(changes[0]['before'], old.uri)
        self.assertEqual(changes[0]['after'], old.uri)
        self.assertEqual(report['errors'], [{}, {}])
        self.assertEqual(list(collection.references.all()), [reference])
        self.assertEqual(list(collection.expansion.concepts.all()), [old])

    def test_dry_run_create_version_with_lock_toggle(self):
        _, old, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = self.locked_auto_expansion(v1)
        collection.add_expressions({'expressions': [old.versioned_object.uri]}, collection.created_by)
        Concept.objects.filter(id=old.id).update(is_latest_version=False)

        self._toggles_off_in_production()
        report = ExpansionDryRun([EXPANSION_LOCKED_REPO_VERSION_TOGGLE]).create_version(collection)

        self.assertEqual(report['key'], collection.uri)
        # the version's own expansion is evaluated with its parameters, not seeded from HEAD's locks
        for label in ('off', 'on'):  # HEAD's pinned v1 replaced in both builds
            self.assertEqual(report[label]['evaluated_source_versions'], [v2.uri])
        self.assertEqual(report['on']['parameters'], report['off']['parameters'])
        self.assertEqual(report['on']['newest_not_in_source_versions'], 0)
        self.assertFalse(Collection.objects.filter(mnemonic=collection.mnemonic, version='dry-run').exists())

    def test_dry_run_import_with_lock_toggle(self):
        source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = self.locked_auto_expansion(v1)
        source_uris = ExpansionDryRun.get_source_concept_uris(source)
        self.assertEqual(source_uris, [old.versioned_object.uri])
        self.assertEqual(ExpansionDryRun.get_import_expressions(collection, source_uris, 5), source_uris)
        self.assertEqual(
            ExpansionDryRun.get_import_expressions(collection, source_uris, 5, random.Random('1 a')), source_uris)
        expressions = source_uris

        self._toggles_off_in_production()
        report = ExpansionDryRun([EXPANSION_LOCKED_REPO_VERSION_TOGGLE]).import_references(collection, expressions)

        self.assertEqual(report['key'], f'{collection.uri} 1')
        self.assertEqual(report['added'], [1, 1])
        self.assertEqual(report['errors'], [0, 0])
        self.assertEqual([change['after'] for change in report['unattributed']], [old.uri])
        self.assertFalse(collection.references.exists())

    def test_dry_run_expansions_command_with_toggle(self):
        source, old, _, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, _ = self._expansion_with_resource_version_reference(source, old)
        self._rebuild(collection, expansion)
        self._toggles_off_in_production()
        out = StringIO()

        toggle = RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE

        call_command('dry_run_expansions', f'{collection.uri}HEAD/', '--toggle', toggle, stdout=out)

        self.assertIn('concepts: 1 added, 0 removed, 0 changed', out.getvalue())
        for args in (
                ['--mode', 'add'], ['--toggle', 'NOPE'], ['--toggle', toggle, '--env', 'production'],
                ['--mode', 'import', '--toggle', toggle], ['--mode', 'version', '--toggle', toggle, '--loose-locks']):
            with self.assertRaises(CommandError):
                call_command('dry_run_expansions', collection.uri, *args, stdout=out)

    def test_dry_run_expansions_command_add_mode_resumes_from_output(self):
        _, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = self.locked_auto_expansion(v1)
        collection.add_expressions({'expressions': [old.versioned_object.uri]}, collection.created_by)
        reference = collection.references.get()
        args = ['dry_run_expansions', collection.uri, '--mode', 'add', '--toggle', EXPANSION_LOCKED_REPO_VERSION_TOGGLE]

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'report.jsonl')
            out = StringIO()
            call_command(*args, '--output', path, stdout=out)
            self.assertIn(f'{collection.uri} {reference.expression} (', out.getvalue())
            out = StringIO()
            call_command(*args, '--output', path, stdout=out)
            self.assertIn(f'1 already in {path}', out.getvalue())
            with open(path) as file:
                reports = [json.loads(line) for line in file]

        self.assertEqual([report['key'] for report in reports], [f'{collection.uri} {reference.expression}'])
        self.assertEqual(reports[0]['toggles'], [EXPANSION_LOCKED_REPO_VERSION_TOGGLE])

    def test_dry_run_heads_with_loose_locks_are_locked_at_versions_other_than_latest_release(self):
        value_set = OrganizationCollectionFactory()
        older = OrganizationCollectionFactory(
            mnemonic=value_set.mnemonic, organization=value_set.organization, version='v1', released=True,
            is_latest_version=False)
        latest = OrganizationCollectionFactory(
            mnemonic=value_set.mnemonic, organization=value_set.organization, version='v2', released=True)
        locked_older = self.locked_auto_expansion(OrganizationSourceFactory(version='v1', released=True))
        locked_older.expansion.evaluated_collection_versions.add(older)
        locked_latest = self.locked_auto_expansion(OrganizationSourceFactory(version='v1', released=True))
        locked_latest.expansion.evaluated_collection_versions.add(latest)

        source = OrganizationSourceFactory()
        source_v1 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', released=True)
        source_v2 = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v2', released=True)
        locked_older_source = self.locked_auto_expansion(source_v1)
        locked_latest_source = self.locked_auto_expansion(source_v2)
        locked_head_source = self.locked_auto_expansion(source)

        heads = list(ExpansionDryRun.get_heads_with_loose_locks())

        self.assertIn(locked_older, heads)
        self.assertNotIn(locked_latest, heads)
        self.assertIn(locked_older_source, heads)
        self.assertNotIn(locked_latest_source, heads)
        self.assertIn(locked_head_source, heads)

    def test_dry_run_toggle_column(self):
        self.assertEqual(ExpansionDryRun.get_toggle_column('development'), 'dev')
        self.assertEqual(ExpansionDryRun.get_toggle_column('who-staging'), 'who_staging')
        self.assertEqual(ExpansionDryRun.get_toggle_column('staging'), 'staging')
        self.assertIsNone(ExpansionDryRun.get_toggle_column('local'))
        self.assertIsNone(ExpansionDryRun([], base_env='local').get_toggle(EXPANSION_LOCKED_REPO_VERSION_TOGGLE, set()))

    def test_dry_run_expansions_command_rejects_head_without_expansion(self):
        collection = OrganizationCollectionFactory()
        collection.expansion_uri = f'{collection.uri}HEAD/expansions/gone/'
        collection.save()

        with self.assertRaises(CommandError):
            call_command(
                'dry_run_expansions', collection.uri, '--mode', 'add', '--toggle',
                EXPANSION_LOCKED_REPO_VERSION_TOGGLE, stdout=StringIO())

    def test_dry_run_expansions_command_retries_failures_and_rejects_other_files(self):
        _, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection = self.locked_auto_expansion(v1)
        collection.add_expressions({'expressions': [old.versioned_object.uri]}, collection.created_by)
        key = f'{collection.uri} {collection.references.get().expression}'
        args = ['dry_run_expansions', collection.uri, '--mode', 'add', '--toggle', EXPANSION_LOCKED_REPO_VERSION_TOGGLE]

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'report.jsonl')
            with open(path, 'w') as file:
                file.write(json.dumps({'key': key, 'error': 'OperationalError()'}) + '\n')
            out = StringIO()
            call_command(*args, '--output', path, stdout=out)
            self.assertIn('0 already in', out.getvalue())
            self.assertIn(f'{key} (', out.getvalue())

            old_format = os.path.join(directory, 'report.json')
            with open(old_format, 'w') as file:
                json.dump([{'expansion': collection.expansion.uri}], file, indent=2)
            with self.assertRaises(CommandError):
                call_command(*args, '--output', old_format, stdout=StringIO())

    def _source_with_pins_in_releases(self):
        """c1's pinned version is held by v1 and v3, c2's only by v1"""
        source = OrganizationSourceFactory()
        c1 = ConceptFactory(parent=source, mnemonic='c1').get_latest_version()
        c2 = ConceptFactory(parent=source, mnemonic='c2').get_latest_version()
        kwargs = {'mnemonic': source.mnemonic, 'organization': source.organization, 'released': True}
        v1 = OrganizationSourceFactory(version='v1', **kwargs)
        v3 = OrganizationSourceFactory(version='v3', **kwargs)
        c1.sources.add(v1, v3)
        c2.sources.add(v1)
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection, mnemonic='e1')
        collection.expansion_uri = expansion.uri
        collection.save()
        return source, collection, expansion, c1, c2, v1, v3

    @staticmethod
    def _pin(collection, source, concept_version):
        reference = CollectionReference(
            expression=concept_version.uri, collection=collection, system=source.uri,
            code=concept_version.mnemonic, resource_version=concept_version.version)
        reference.evaluate()
        reference.save()
        return reference

    def test_resolved_repo_versions_of_pinned_reference_match_rebuild(self):
        source, collection, expansion, c1, c2, v1, v3 = self._source_with_pins_in_releases()
        reference = self._pin(collection, source, c1)
        self._pin(collection, source, c2)

        self._rebuild(collection, expansion)

        self.assertEqual(
            sorted(expansion.explicit_source_versions.values_list('id', flat=True)), sorted([v1.id, v3.id]))
        reference = CollectionReference.objects.get(id=reference.id)
        self.assertEqual(reference.resolve_system_version, v3)
        self.assertEqual(
            [version['version'] for version in reference.get_resolved_repo_versions_serialized()], ['v3'])

    def test_resolved_repo_versions_of_unresolved_pinned_reference_are_empty(self):
        source, old, v1, _ = CollectionReferenceTest.source_with_replaced_concept_version()
        collection, expansion, reference = self._expansion_with_resource_version_reference(source, old)
        old.sources.remove(v1)
        other = ConceptFactory(parent=source, mnemonic='c2').get_latest_version()
        other.sources.add(v1)
        self._pin(collection, source, other)

        self._rebuild(collection, expansion)

        self.assertTrue(expansion.is_unresolved_resource_version(reference))
        self.assertEqual(list(expansion.explicit_source_versions.all()), [v1])
        reference = CollectionReference.objects.get(id=reference.id)
        self.assertEqual(reference.get_resolved_repo_versions_serialized(), [])

    def test_load_collection_source_versions_prefers_locked_holder(self):
        source, collection, expansion, c1, _, v1, v3 = self._source_with_pins_in_releases()
        expansion.evaluated_source_versions.add(v1)
        c3 = ConceptFactory(parent=source, mnemonic='c3').get_latest_version()
        c3.sources.add(v3)
        self._pin(collection, source, c1)
        self._pin(collection, source, c3)

        with patch.object(Expansion, 'index_resources'):
            expansion.add_references(collection.references.all())

        self.assertEqual(
            sorted(expansion.explicit_source_versions.values_list('id', flat=True)), sorted([v1.id, v3.id]))
        member = Concept.objects.get(id=c1.id)
        Concept.load_collection_source_versions([member], collection)
        self.assertEqual(member._collection_source_version, v1)  # pylint: disable=protected-access

    def test_load_collection_source_versions_from_expansion(self):
        source, old, v1, v2 = CollectionReferenceTest.source_with_replaced_concept_version()
        new = Concept.objects.get(versioned_object_id=old.versioned_object_id, version='new')
        collection, expansion, _ = self._expansion_with_resource_version_reference(source, old)
        expansion.concepts.add(old, new)
        expansion.explicit_source_versions.add(v1)

        old.sources.add(v2)
        Concept.load_collection_source_versions([old, new], collection)

        self.assertEqual(old._collection_source_version, v1)  # pylint: disable=protected-access
        self.assertEqual(new._collection_source_version, v2)  # pylint: disable=protected-access

        new.sources.remove(v2)
        Concept.load_collection_source_versions([new], collection)
        self.assertIsNone(new._collection_source_version)  # pylint: disable=protected-access


class ExpansionParametersKeysTest(OCLTestCase):
    def test_normalize_keys(self):
        self.assertEqual(
            ExpansionParameters.normalize_keys({'system - version': 'a', 'exclude - system': 'b', 'activeOnly': True}),
            {'system-version': 'a', 'exclude-system': 'b', 'activeOnly': True})
        # a key already written without spaces wins, whichever comes first
        for parameters in (
                {'system-version': 'a', 'system - version': 'b'}, {'system - version': 'b', 'system-version': 'a'}):
            self.assertEqual(ExpansionParameters.normalize_keys(parameters), {'system-version': 'a'})
        self.assertEqual(ExpansionParameters.normalize_keys({}), {})
        self.assertIsNone(ExpansionParameters.normalize_keys(None))

    def test_get_system_version(self):
        self.assertEqual(ExpansionParameters.get_system_version({'system-version': 'a'}), 'a')
        self.assertEqual(ExpansionParameters.get_system_version({'system - version': 'a'}), 'a')
        self.assertEqual(ExpansionParameters.get_system_version({' system-version ': 'a'}), 'a')
        self.assertIsNone(ExpansionParameters.get_system_version({'systemversion': 'a'}))
        self.assertIsNone(ExpansionParameters.get_system_version({}))
        self.assertIsNone(ExpansionParameters.get_system_version(None))

    def test_get_unsupported_keys(self):
        self.assertEqual(ExpansionParameters.get_unsupported_keys(default_expansion_parameters()), [])
        self.assertEqual(
            ExpansionParameters.get_unsupported_keys({'activeOnly': True, 'systemVersion': 'a', 'foo': 1}),
            ['systemVersion', 'foo'])
        self.assertEqual(ExpansionParameters.get_unsupported_keys(None), [])


@tag('es')
class ExpansionParametersTest(OCLTestCase):
    def test_apply_active_only(self):
        ConceptFactory(id=1, retired=False, mnemonic='active')
        ConceptFactory(id=2, retired=True, mnemonic='retired')
        queryset = Concept.objects.filter(id__in=[1, 2])

        result = ExpansionParameters({'activeOnly': True}).apply(queryset)
        self.assertEqual(result.count(), 1)
        self.assertEqual(result.first().id, 1)

        result = ExpansionParameters({'activeOnly': False}).apply(queryset)
        self.assertEqual(result.count(), 2)
        self.assertEqual(
            list(result.order_by('id').values_list('id', flat=True)),
            [1, 2]
        )

    def test_apply_text_filter(self):
        ConceptFactory(id=1, mnemonic='foobar bar')
        ConceptFactory(id=2, mnemonic='bar')
        queryset = Concept.objects.filter(id__in=[1, 2])
        ConceptDocument().update(queryset)  # needed for parallel test execution

        result = ExpansionParameters({'filter': 'foobar'}).apply(queryset)
        self.assertEqual(result.count(), 1)
        self.assertEqual(result.first().id, 1)

        result = ExpansionParameters({'filter': 'foobar'}).apply(queryset)
        self.assertEqual(result.count(), 1)
        self.assertEqual(result.first().id, 1)

        result = ExpansionParameters({'filter': 'bar'}).apply(queryset)
        self.assertEqual(result.count(), 2)
        self.assertEqual(
            list(result.order_by('id').values_list('id', flat=True)),
            [1, 2]
        )

    def test_apply_exclude_system_filter_reads_past_an_unreadable_entry(self):
        source = OrganizationSourceFactory(canonical_url='https://s1.com')
        piped = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, canonical_url='https://s1.com',
            version='v1|v2')
        concept = ConceptFactory(parent=source)
        concept.sources.set([source, piped])
        queryset = Concept.objects.filter(id=concept.id)

        for value in ('https://s1.com|v1|v2', 'https://s1.com|v1|v2,https://s2.com', 'https://s1.com|%00'):
            with self.subTest(value=value):
                self.assertEqual(ExpansionParameters({'exclude-system': value}).apply(queryset).count(), 1)
        self.assertEqual(ExpansionParameters({'exclude-system': 'https://s1.com|v1|v2,https://s1.com'}).apply(
            queryset).count(), 0)

    def test_apply_exclude_system_filter_compares_a_version_label_as_written(self):
        source = OrganizationSourceFactory(canonical_url='https://s1.com')
        escaped = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, canonical_url='https://s1.com',
            version='v1%00')
        concept = ConceptFactory(parent=source)
        concept.sources.set([source, escaped])
        queryset = Concept.objects.filter(id=concept.id)

        self.assertEqual(ExpansionParameters({'exclude-system': 'https://s1.com|v1%00'}).apply(queryset).count(), 0)
        self.assertEqual(ExpansionParameters({'exclude-system': 'https://s1.com|v1'}).apply(queryset).count(), 1)

    def test_apply_exclude_system_filter(self):  # pylint: disable=too-many-locals,too-many-statements
        source1 = OrganizationSourceFactory(
            mnemonic='s1', version='HEAD', canonical_url='https://s1.com')
        source1_v1 = OrganizationSourceFactory(
            mnemonic='s1', version='v1', canonical_url='https://s1.com', organization=source1.organization)
        source2 = OrganizationSourceFactory(
            mnemonic='s2', version='HEAD', canonical_url='https://s2.com')
        source2_v1 = OrganizationSourceFactory(
            mnemonic='s2', version='v1', canonical_url='https://s2.com', organization=source2.organization)

        concept1 = ConceptFactory(id=1, parent=source1)
        concept2 = ConceptFactory(id=2, parent=source1)  # pylint: disable=unused-variable
        concept3 = ConceptFactory(id=3, parent=source2)
        concept4 = ConceptFactory(id=4, parent=source2)  # pylint: disable=unused-variable
        concept1.sources.set([source1, source1_v1])
        concept3.sources.set([source2, source2_v1])

        collection = OrganizationCollectionFactory(
            mnemonic='c1', canonical_url='http://c1.com', version='HEAD')
        collection_v1 = OrganizationCollectionFactory(
            mnemonic='c1', canonical_url='http://c1.com', version='v1', organization=collection.organization)
        expansion = ExpansionFactory(mnemonic='e1', collection_version=collection)
        expansion_v1 = ExpansionFactory(mnemonic='e2', collection_version=collection_v1)

        concept5 = ConceptFactory(id=5)
        concept6 = ConceptFactory(id=6)
        expansion_v1.concepts.add(concept5)
        expansion.concepts.add(concept5, concept6)

        queryset = Concept.objects.filter(id__in=[1, 2, 3, 4, 5, 6])

        result = ExpansionParameters({'exclude-system': ''}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 6)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 2, 3, 4, 5, 6])

        result = ExpansionParameters({'exclude-system': None}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 6)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 2, 3, 4, 5, 6])

        result = ExpansionParameters({'exclude-system': 'https://s1.com'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 4)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [3, 4, 5, 6])

        result = ExpansionParameters({'exclude-system': 'https://s1.com|HEAD'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 4)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [3, 4, 5, 6])

        result = ExpansionParameters({'exclude-system': 'https://s1.com|v1'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 5)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [2, 3, 4, 5, 6])

        result = ExpansionParameters({'exclude-system': 'https://s1.com|v1,https://s2.com|v1'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 4)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [2, 4, 5, 6])

        result = ExpansionParameters({'exclude-system': 'https://s1.com,https://s2.com'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 2)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [5, 6])

        result = ExpansionParameters({'exclude-system': 'https://s1.com,https://s2.com|v1'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 3)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [4, 5, 6])

        result = ExpansionParameters({'exclude - system': 'https://s1.com,https://s2.com|v1'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 3)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [4, 5, 6])

        result = ExpansionParameters(
            {'exclude-system': 'https://s1.com,https://s2.com|v1,http://c1.com'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 1)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [4])

        result = ExpansionParameters(
            {'exclude-system': 'https://s1.com,https://s2.com,http://c1.com'}).apply(queryset)
        self.assertEqual(result.count(), 0)

        result = ExpansionParameters(
            {'exclude-system': 'http://c1.com'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 4)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 2, 3, 4])

        result = ExpansionParameters(
            {'exclude-system': 'http://c1.com|v1'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 5)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 2, 3, 4, 6])

        result = ExpansionParameters(
            {'exclude-system': 'http://c2.com|v1'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 6)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 2, 3, 4, 5, 6])

    def test_include_system_filter(self):  # pylint: disable=too-many-locals,too-many-statements
        source1 = OrganizationSourceFactory(
            mnemonic='s1', version='HEAD', canonical_url='https://s1.com')
        source2 = OrganizationSourceFactory(
            mnemonic='s2', version='HEAD', canonical_url='https://s2.com')
        source1_v1 = OrganizationSourceFactory(
            mnemonic='s1', version='v1', canonical_url='https://s1.com', organization=source1.organization)
        source1_latest = OrganizationSourceFactory(
            mnemonic='s1', version='latest', canonical_url='https://s1.com', organization=source1.organization,
            released=True)
        source2_latest = OrganizationSourceFactory(
            mnemonic='s2', version='latest', canonical_url='https://s2.com', organization=source2.organization,
            released=True)
        concept1 = ConceptFactory(mnemonic='c1', parent=source1)
        concept2 = ConceptFactory(mnemonic='c1', parent=source2)
        initial_version = concept1.get_latest_version()

        errors = Concept.create_new_version_for(
            concept1.clone(),
            {
                'extras': {'version': 'c1.1'},
                'names': [{
                              'locale': 'en',
                              'name': 'English',
                              'locale_preferred': True
                          }]
            },
            concept1.created_by
        )
        self.assertEqual(errors, {})
        concept1_v1 = concept1.get_latest_version()
        errors = Concept.create_new_version_for(
            concept1.clone(),
            {
                'extras': 'c1.2',
                'names': [{
                              'locale': 'en',
                              'name': 'English',
                              'locale_preferred': True
                          }]
            },
            concept1.created_by
        )
        self.assertEqual(errors, {})
        concept1_latest = concept1.get_latest_version()

        initial_version.sources.set([source1_v1])
        concept1_v1.sources.set([source1_latest])
        concept1_latest.sources.set([source1])
        concept2.sources.set([source2, source2_latest])

        collection = OrganizationCollectionFactory(
            mnemonic='c1', canonical_url='http://c1.com', version='HEAD')
        expansion = ExpansionFactory(mnemonic='e1', collection_version=collection)

        ref1 = CollectionReference(system='https://s1.com', code=concept1.mnemonic, namespace=source1.organization.uri)
        expansion.parameters['system-version'] = 'https://s1.com|v1'
        expansion.add_references(ref1)

        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.concepts.first().mnemonic, initial_version.mnemonic)   # v1 source version concept c1

        expansion.concepts.clear()

        ref2 = CollectionReference(system='https://s1.com', code=concept1.mnemonic, namespace=source1.organization.uri)
        expansion.parameters['system-version'] = None
        expansion.add_references(ref2)

        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.concepts.first().id, concept1_v1.id)  # latest source version concept c1

        expansion.concepts.clear()

        ref2 = CollectionReference(
            system='https://s1.com', code=concept1.mnemonic, version='HEAD', namespace=source1.organization.uri)
        expansion.parameters['system-version'] = None
        expansion.add_references(ref2)

        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.concepts.first().id, concept1.id)  # HEAD source version concept c1

        expansion.concepts.clear()

        ref2 = CollectionReference(system='https://s1.com', code=concept1.mnemonic, namespace=source1.organization.uri)
        expansion.parameters['system-version'] = None
        expansion.add_references(ref2)

        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.concepts.first().id, concept1_v1.id)  # latest source version concept c1

        expansion.concepts.clear()

        ref2 = CollectionReference(
            system='https://s1.com', code=concept1.mnemonic, resource_version=concept1_v1.version,
            namespace=source1.organization.uri)
        expansion.parameters['system-version'] = 'https://s1.com|v1'
        expansion.add_references(ref2)

        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.concepts.first().id, concept1_v1.id)  # locked resource version

        expansion.concepts.clear()

        ref2 = CollectionReference(
            system='https://s2.com', code=concept2.mnemonic, namespace=source2.organization.uri)
        expansion.parameters['system-version'] = 'https://s1.com|v1'
        expansion.add_references(ref2)

        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.concepts.first().id, concept2.id)

        ref2 = CollectionReference(
            system='https://s2.com', code=concept2.mnemonic, namespace=source2.organization.uri)
        expansion.parameters['system-version'] = 'https://s1.com|v1,https://s2.com|latest'
        expansion.add_references(ref2)

        self.assertEqual(expansion.concepts.count(), 1)
        self.assertEqual(expansion.concepts.first().id, concept2.id)

        ref2 = CollectionReference(
            system='https://s1.com', code=concept1.mnemonic, namespace=source1.organization.uri)
        expansion.parameters['system-version'] = 'https://s1.com|v1,https://s1.com|latest'
        expansion.add_references(ref2)

        self.assertEqual(expansion.concepts.count(), 2)
        self.assertEqual(
            list(expansion.concepts.order_by('id').values_list('mnemonic', flat=True)),
            sorted([concept2.mnemonic, concept1_latest.mnemonic])
        )

    def test_apply_date_filter(self):  # pylint: disable=too-many-locals,too-many-statements
        source1 = OrganizationSourceFactory(
            mnemonic='s1', version='HEAD', canonical_url='https://s1.com')
        source1_v1 = OrganizationSourceFactory(
            mnemonic='s1', version='v1', canonical_url='https://s1.com', organization=source1.organization,
            revision_date='2020-02-01'
        )
        collection = OrganizationCollectionFactory(
            mnemonic='c1', canonical_url='http://c1.com', version='HEAD')
        collection_v1 = OrganizationCollectionFactory(
            mnemonic='c1', canonical_url='http://c1.com', version='v1', organization=collection.organization,
            revision_date='2021-03-01 10:09:08'
        )
        expansion_v1 = ExpansionFactory(mnemonic='e2', collection_version=collection_v1)

        concept1 = ConceptFactory(id=1, parent=source1)
        concept2 = ConceptFactory(id=2, parent=source1)
        concept3 = ConceptFactory(id=3)
        concept4 = ConceptFactory(id=4)
        concept1.sources.set([source1, source1_v1])
        concept2.sources.set([source1])
        expansion_v1.concepts.add(concept1, concept3, concept4)

        queryset = Concept.objects.filter(id__in=[1, 2, 3, 4])
        result = ExpansionParameters({'date': ''}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 4)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 2, 3, 4])

        result = ExpansionParameters({'date': '2020'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 1)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1])

        result = ExpansionParameters({'date': '2021'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 3)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 3, 4])

        result = ExpansionParameters({'date': '2021-03'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 3)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 3, 4])

        result = ExpansionParameters({'date': '2020-02-01'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 1)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1])

        result = ExpansionParameters({'date': '2020,2021'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 3)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 3, 4])

        result = ExpansionParameters({'date': '2020,2022'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 1)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1])

        result = ExpansionParameters({'date': '2020-02,2021-03'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 3)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1, 3, 4])

        result = ExpansionParameters({'date': '2021-03-02'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 0)

        result = ExpansionParameters({'date': '2020-02-01 00:00:00'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 1)
        self.assertEqual(list(result.order_by('id').values_list('id', flat=True)), [1])

        result = ExpansionParameters({'date': '2020-02-01 00:00:01'}).apply(queryset)
        result = result.distinct('id')
        self.assertEqual(result.count(), 0)


class CollectionReferenceExpressionStringParserTest(OCLTestCase):
    @staticmethod
    def get_structure(**kwargs):
        parser = CollectionReferenceExpressionStringParser(**kwargs)
        parser.parse()
        return parser.to_reference_structure()[0]

    def test_filter_round_trips_through_its_expression(self):
        filters = [
            {'property': 'q', 'op': '=', 'value': 'fever'},
            {'property': 'concept_class', 'op': 'in', 'value': 'Diagnosis,Procedure'},
            {'property': 'datatype', 'op': '=', 'value': 'N/A'},
            {'property': 'external_id', 'op': '=', 'value': 'a&b=c d'},
            {'property': 'name', 'op': '=', 'value': 'SYS?123'},
            {'property': 'locale', 'op': '=', 'value': 'en'},
        ]
        reference = CollectionReference(
            system='/orgs/MyOrg/sources/MySource/', reference_type='concepts', filter=filters)

        expression = reference.build_expression()

        self.assertEqual(
            expression,
            '/orgs/MyOrg/sources/MySource/concepts/?q=fever&concept_class=Diagnosis&concept_class=Procedure'
            '&datatype=N/A&external_id=a%26b%3Dc d&name=SYS%3F123&locale=en')
        self.assertEqual(self.get_structure(expression=expression)['filter'], filters)

    def test_parse_removes_only_the_version_part_of_the_address(self):
        for owner, repo, version in [
                ('users/jontest1', 'Dict', '1'), ('orgs/WHO', 'ICD-10', '10'), ('users/jontest1', 'Dict-1', '1'),
                ('orgs/1', '1', '1'), ('orgs/OCL', 'CIEL', 'v1'), ('orgs/v1', 'CIEL', 'HEAD'),
                ('users/HEAD', 'HEAD', 'HEAD')]:
            for suffix in ('', 'concepts/', 'concepts/1/', 'concepts/1/1/', 'mappings/', 'mappings/1/'):
                with self.subTest(owner=owner, repo=repo, version=version, suffix=suffix):
                    source = f'/{owner}/sources/{repo}/'
                    reference = self.get_structure(expression=f'{source}{version}/{suffix}')
                    self.assertEqual((reference['system'], reference['version']), (source, version))
                    self.assertIsNone(reference['valueset'])

                    collection = f'/{owner}/collections/{repo}/'
                    reference = self.get_structure(expression=f'{collection}{version}/{suffix}')
                    self.assertEqual(reference['valueset'], [f'{collection}|{version}'])
                    self.assertIsNone(reference['system'])

    def test_parse_keeps_an_address_without_a_version(self):
        for owner, repo in [('users/jontest1', 'Dict'), ('orgs/WHO', 'ICD-10'), ('orgs/1', '1')]:
            for suffix in ('concepts/', 'concepts/1/', 'mappings/', 'mappings/1/'):
                with self.subTest(owner=owner, repo=repo, suffix=suffix):
                    source = f'/{owner}/sources/{repo}/'
                    reference = self.get_structure(expression=f'{source}{suffix}')
                    self.assertEqual((reference['system'], reference['version']), (source, None))

                    collection = f'/{owner}/collections/{repo}/'
                    self.assertEqual(self.get_structure(expression=f'{collection}{suffix}')['valueset'], [collection])

    def test_parse_reads_an_id_that_is_also_the_last_part_of_a_route(self):
        for owner in ('orgs/MyOrg', 'users/jontest1'):
            for code in ('indexes', 'cache', 'lookup', 'mapped-sources', 'atom', 'summary', 'export', 'abc'):
                for reference_type in ('concepts', 'mappings'):
                    for version in (None, 'v1'):
                        version_part = f'{version}/' if version else ''
                        with self.subTest(owner=owner, code=code, reference_type=reference_type, version=version):
                            source = f'/{owner}/sources/MySource/'
                            reference = self.get_structure(
                                expression=f'{source}{version_part}{reference_type}/{code}/')
                            self.assertEqual(
                                (reference['system'], reference['version'], reference['reference_type'],
                                 reference['code'], reference['resource_version']),
                                (source, version, reference_type, code, None))

                            reference = self.get_structure(
                                expression=f'{source}{version_part}{reference_type}/{code}/1/')
                            self.assertEqual((reference['code'], reference['resource_version']), (code, '1'))

                            collection = f'/{owner}/collections/Coll/'
                            reference = self.get_structure(
                                expression=f'{collection}{version_part}{reference_type}/{code}/')
                            self.assertEqual(
                                (reference['valueset'], reference['reference_type'], reference['code']),
                                ([f'{collection}|{version}' if version else collection], reference_type, code))

    def test_parse_keeps_a_repo_named_concepts_or_mappings(self):
        reference = self.get_structure(expression='/orgs/MyOrg/sources/mappings/indexes/')

        self.assertEqual((reference['version'], reference['code']), ('indexes', None))

    def test_parse_concept_expressions(self):
        reference = self.get_structure(expression='/concepts/')
        self.assertEqual(
            reference,
            {
                'expression': '/concepts/',
                'system': None,
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'concepts',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/concepts/?q=foobar&conceptClass=drug')
        self.assertEqual(
            reference,
            {
                'expression': '/concepts/?q=foobar&conceptClass=drug',
                'system': None,
                'valueset': None,
                'filter': [
                    {'property': 'q', 'value': 'foobar', 'op': '='},
                    {'property': 'conceptClass', 'value': 'drug', 'op': '='},
                ],
                'cascade': None,
                'reference_type': 'concepts',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/concepts/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/concepts/',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'concepts',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/v1/concepts/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/v1/concepts/',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'concepts',
                'version': 'v1',
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/v1/concepts/1234/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/v1/concepts/1234/',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'concepts',
                'version': 'v1',
                'code': '1234',
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/concepts/1234/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/concepts/1234/',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'concepts',
                'version': None,
                'code': '1234',
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(
            expression='/orgs/MyOrg/sources/MySource/concepts/1234/', cascade='sourceToConcept')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/concepts/1234/',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': None,
                'cascade': 'sourceToConcept',
                'reference_type': 'concepts',
                'version': None,
                'code': '1234',
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/concepts/?q=foo&external_id=alpha,beta')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/concepts/?q=foo&external_id=alpha,beta',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': [
                    {
                        'property': 'q',
                        'value': 'foo',
                        'op': '='
                    },
                    {
                        'property': 'external_id',
                        'value': 'alpha,beta',
                        'op': '='
                    },
                ],
                'cascade': None,
                'reference_type': 'concepts',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/collections/Coll/concepts/?q=foo&external_id=alpha,beta')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/collections/Coll/concepts/?q=foo&external_id=alpha,beta',
                'system': None,
                'valueset': [
                    '/orgs/MyOrg/collections/Coll/'
                ],
                'filter': [
                    {
                        'property': 'q',
                        'value': 'foo',
                        'op': '='
                    },
                    {
                        'property': 'external_id',
                        'value': 'alpha,beta',
                        'op': '='
                    },
                ],
                'cascade': None,
                'reference_type': 'concepts',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )
        reference = self.get_structure(expression='/orgs/MyOrg/collections/Coll/v1/concepts/1234/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/collections/Coll/v1/concepts/1234/',
                'system': None,
                'valueset': [
                    '/orgs/MyOrg/collections/Coll/|v1'
                ],
                'filter': None,
                'cascade': None,
                'reference_type': 'concepts',
                'version': None,
                'code': '1234',
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/collections/Coll/v1/concepts/1234/3456/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/collections/Coll/v1/concepts/1234/3456/',
                'system': None,
                'valueset': [
                    '/orgs/MyOrg/collections/Coll/|v1'
                ],
                'filter': None,
                'cascade': None,
                'reference_type': 'concepts',
                'version': None,
                'code': '1234',
                'resource_version': '3456',
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

    def test_parse_mapping_expressions(self):
        reference = self.get_structure(expression='/mappings/')
        self.assertEqual(
            reference,
            {
                'expression': '/mappings/',
                'system': None,
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'mappings',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/mappings/?q=foobar&mapType=Q-AND-A')
        self.assertEqual(
            reference,
            {
                'expression': '/mappings/?q=foobar&mapType=Q-AND-A',
                'system': None,
                'valueset': None,
                'filter': [
                    {
                        'property': 'q',
                        'value': 'foobar',
                        'op': '='
                    },
                    {
                        'property': 'mapType',
                        'value': 'Q-AND-A',
                        'op': '='
                    },
                ],
                'cascade': None,
                'reference_type': 'mappings',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/mappings/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/mappings/',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'mappings',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/v1/mappings/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/v1/mappings/',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'mappings',
                'version': 'v1',
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/v1/mappings/1234/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/v1/mappings/1234/',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'mappings',
                'version': 'v1',
                'code': '1234',
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/mappings/1234/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/mappings/1234/',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': None,
                'cascade': None,
                'reference_type': 'mappings',
                'version': None,
                'code': '1234',
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/sources/MySource/mappings/?q=foo&external_id=alpha,beta')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/sources/MySource/mappings/?q=foo&external_id=alpha,beta',
                'system': '/orgs/MyOrg/sources/MySource/',
                'valueset': None,
                'filter': [
                    {
                        'property': 'q',
                        'value': 'foo',
                        'op': '='
                    },
                    {
                        'property': 'external_id',
                        'value': 'alpha,beta',
                        'op': '='
                    },
                ],
                'cascade': None,
                'reference_type': 'mappings',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/collections/Coll/mappings/?q=foo&external_id=alpha,beta')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/collections/Coll/mappings/?q=foo&external_id=alpha,beta',
                'system': None,
                'valueset': [
                    '/orgs/MyOrg/collections/Coll/'
                ],
                'filter': [
                    {
                        'property': 'q',
                        'value': 'foo',
                        'op': '='
                    },
                    {
                        'property': 'external_id',
                        'value': 'alpha,beta',
                        'op': '='
                    },
                ],
                'cascade': None,
                'reference_type': 'mappings',
                'version': None,
                'code': None,
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )
        reference = self.get_structure(expression='/orgs/MyOrg/collections/Coll/v1/mappings/1234/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/collections/Coll/v1/mappings/1234/',
                'system': None,
                'valueset': [
                    '/orgs/MyOrg/collections/Coll/|v1'
                ],
                'filter': None,
                'cascade': None,
                'reference_type': 'mappings',
                'version': None,
                'code': '1234',
                'resource_version': None,
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )

        reference = self.get_structure(expression='/orgs/MyOrg/collections/Coll/v1/mappings/1234/3456/')
        self.assertEqual(
            reference,
            {
                'expression': '/orgs/MyOrg/collections/Coll/v1/mappings/1234/3456/',
                'system': None,
                'valueset': [
                    '/orgs/MyOrg/collections/Coll/|v1'
                ],
                'filter': None,
                'cascade': None,
                'reference_type': 'mappings',
                'version': None,
                'code': '1234',
                'resource_version': '3456',
                'transform': None,
                'created_by': None,
                'display': None,
                'include': True
            }
        )


class CollectionReferenceSourceAllExpressionParserTest(OCLTestCase):
    @staticmethod
    def get_structure(**kwargs):
        parser = CollectionReferenceSourceAllExpressionParser(**kwargs)
        parser.parse()
        return parser.to_reference_structure()

    def test_parse(self):
        reference = self.get_structure(
            expression={
                'uri': "/users/Me/sources/MySource/",
                'concepts': "*",
                'mappings': "*"
            })
        self.assertEqual(
            reference,
            [
                {
                    'expression': '/users/Me/sources/MySource/concepts/',
                    'system': '/users/Me/sources/MySource/',
                    'valueset': None,
                    'filter': None,
                    'cascade': None,
                    'reference_type': 'concepts',
                    'version': None,
                    'code': None,
                    'resource_version': None,
                    'transform': None,
                    'created_by': None,
                    'display': None,
                    'include': True
                },
                {
                    'expression': '/users/Me/sources/MySource/mappings/',
                    'system': '/users/Me/sources/MySource/',
                    'valueset': None,
                    'filter': None,
                    'cascade': None,
                    'reference_type': 'mappings',
                    'version': None,
                    'code': None,
                    'resource_version': None,
                    'transform': None,
                    'created_by': None,
                    'display': None,
                    'include': True
                }
            ]
        )
        reference = self.get_structure(
            expression={
                'uri': "/users/Me/sources/MySource/v1/",
                'concepts': "*",
                'mappings': "*"
            })
        self.assertEqual(
            reference,
            [
                {
                    'expression': '/users/Me/sources/MySource/v1/concepts/',
                    'system': '/users/Me/sources/MySource/',
                    'valueset': None,
                    'filter': None,
                    'cascade': None,
                    'reference_type': 'concepts',
                    'version': 'v1',
                    'code': None,
                    'resource_version': None,
                    'transform': None,
                    'created_by': None,
                    'display': None,
                    'include': True
                },
                {
                    'expression': '/users/Me/sources/MySource/v1/mappings/',
                    'system': '/users/Me/sources/MySource/',
                    'valueset': None,
                    'filter': None,
                    'cascade': None,
                    'reference_type': 'mappings',
                    'version': 'v1',
                    'code': None,
                    'resource_version': None,
                    'transform': None,
                    'created_by': None,
                    'display': None,
                    'include': True
                }
            ]
        )

        reference = self.get_structure(
            expression={
                'uri': "/users/Me/sources/MySource/v1/",
                'concepts': "*"
            })
        self.assertEqual(
            reference,
            [
                {
                    'expression': '/users/Me/sources/MySource/v1/concepts/',
                    'system': '/users/Me/sources/MySource/',
                    'valueset': None,
                    'filter': None,
                    'cascade': None,
                    'reference_type': 'concepts',
                    'version': 'v1',
                    'code': None,
                    'resource_version': None,
                    'transform': None,
                    'created_by': None,
                    'display': None,
                    'include': True
                },
            ]
        )
        reference = self.get_structure(
            expression={
                'uri': "/users/Me/sources/MySource/v1/",
                'mappings': "*"
            })
        self.assertEqual(
            reference,
            [
                {
                    'expression': '/users/Me/sources/MySource/v1/mappings/',
                    'system': '/users/Me/sources/MySource/',
                    'valueset': None,
                    'filter': None,
                    'cascade': None,
                    'reference_type': 'mappings',
                    'version': 'v1',
                    'code': None,
                    'resource_version': None,
                    'transform': None,
                    'created_by': None,
                    'display': None,
                    'include': True
                },
            ]
        )
        reference = self.get_structure(
            expression={
                'uri': "/users/Me/sources/MySource/",
                'concepts': "*"
            })
        self.assertEqual(
            reference,
            [
                {
                    'expression': '/users/Me/sources/MySource/concepts/',
                    'system': '/users/Me/sources/MySource/',
                    'valueset': None,
                    'filter': None,
                    'cascade': None,
                    'reference_type': 'concepts',
                    'version': None,
                    'code': None,
                    'resource_version': None,
                    'transform': None,
                    'created_by': None,
                    'display': None,
                    'include': True
                },
            ]
        )
        reference = self.get_structure(
            expression={
                'uri': "/users/Me/sources/MySource/",
                'mappings': "*"
            })
        self.assertEqual(
            reference,
            [
                {
                    'expression': '/users/Me/sources/MySource/mappings/',
                    'system': '/users/Me/sources/MySource/',
                    'valueset': None,
                    'filter': None,
                    'cascade': None,
                    'reference_type': 'mappings',
                    'version': None,
                    'code': None,
                    'resource_version': None,
                    'transform': None,
                    'created_by': None,
                    'display': None,
                    'include': True
                },
            ]
        )


class CollectionReferenceOldStyleToExpandedStructureParserTest(OCLTestCase):
    @staticmethod
    def get_expanded_references(**kwargs):
        parser = CollectionReferenceOldStyleToExpandedStructureParser(**kwargs)
        parser.parse()
        parser.to_reference_structure()
        return parser.to_objects()

    def test_parse_string_expression_generic(self):  # pylint: disable=too-many-statements
        references = self.get_expanded_references(
            expression=[
                "/orgs/MyOrg/sources/MySource/concepts/c-1234/",
            ]
        )
        self.assertEqual(len(references), 1)
        reference = references[0]
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/concepts/c-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "c-1234")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)

        references = self.get_expanded_references(
            expression="/orgs/MyOrg/sources/MySource/concepts/c-1234/"
        )
        self.assertEqual(len(references), 1)
        reference = references[0]
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/concepts/c-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "c-1234")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)

        references = self.get_expanded_references(
            expression={
                'expressions': [
                    "/orgs/MyOrg/sources/MySource/concepts/c-1234/",
                    "/orgs/MyOrg/sources/MySource/mappings/m-1234/",
                    "/users/Me/sources/MySource/concepts/?q=foobar",
                    "/users/Me/sources/MySource/v1/concepts/?q=foobar&datatype=rule",
                    "/users/Me/collections/MyColl/v1/mappings/?mapType=Q-AND-A",
                ]
            }
        )
        self.assertEqual(len(references), 5)

        reference = references[0]
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/concepts/c-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "c-1234")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)

        reference = references[1]
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/mappings/m-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "m-1234")
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)

        reference = references[2]
        self.assertEqual(reference.expression, "/users/Me/sources/MySource/concepts/?q=foobar")
        self.assertEqual(reference.system, "/users/Me/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertEqual(reference.filter, [{'property': 'q', 'value': 'foobar', 'op': '='}])
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)

        reference = references[3]
        self.assertEqual(reference.expression, "/users/Me/sources/MySource/v1/concepts/?q=foobar&datatype=rule")
        self.assertEqual(reference.system, "/users/Me/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertEqual(
            reference.filter,
            [{'property': 'q', 'value': 'foobar', 'op': '='}, {'property': 'datatype', 'value': 'rule', 'op': '='}]
        )
        self.assertEqual(reference.version, 'v1')
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)

        reference = references[4]
        self.assertEqual(reference.expression, "/users/Me/collections/MyColl/v1/mappings/?mapType=Q-AND-A")
        self.assertEqual(reference.valueset, ["/users/Me/collections/MyColl/|v1"])
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertEqual(
            reference.filter,
            [{'property': 'mapType', 'value': 'Q-AND-A', 'op': '='}]
        )
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.system)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)

    def test_parse_string_expression_concepts_mappings_explicit(self):  # pylint: disable=too-many-statements
        references = self.get_expanded_references(
            expression={
                'concepts': [
                    "/orgs/MyOrg/sources/MySource/concepts/c-1234/",
                    "/users/Me/sources/MySource/concepts/?q=foobar",
                    "/users/Me/sources/MySource/v1/concepts/?q=foobar&datatype=rule",
                ],
                'mappings': [
                    "/orgs/MyOrg/sources/MySource/mappings/m-1234/",
                    "/users/Me/collections/MyColl/v1/mappings/?mapType=Q-AND-A",
                ]
            }
        )
        self.assertEqual(len(references), 5)

        reference = references[0]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/concepts/c-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "c-1234")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)

        reference = references[1]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/users/Me/sources/MySource/concepts/?q=foobar")
        self.assertEqual(reference.system, "/users/Me/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertEqual(reference.filter, [{'property': 'q', 'value': 'foobar', 'op': '='}])
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)

        reference = references[2]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/users/Me/sources/MySource/v1/concepts/?q=foobar&datatype=rule")
        self.assertEqual(reference.system, "/users/Me/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertEqual(
            reference.filter,
            [{'property': 'q', 'value': 'foobar', 'op': '='}, {'property': 'datatype', 'value': 'rule', 'op': '='}])
        self.assertEqual(reference.version, 'v1')
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)

        reference = references[3]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/mappings/m-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "m-1234")
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)

        reference = references[4]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/users/Me/collections/MyColl/v1/mappings/?mapType=Q-AND-A")
        self.assertEqual(reference.valueset, ["/users/Me/collections/MyColl/|v1"])
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertEqual(
            reference.filter,
            [{'property': 'mapType', 'value': 'Q-AND-A', 'op': '='}])
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.system)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)

    def test_parse_source_all_resources_expression(self):
        references = self.get_expanded_references(
            expression={
                'concepts': "*",
                'mappings': "*",
                'uri': '/orgs/MyOrg/sources/MySource/'
            }
        )
        self.assertEqual(len(references), 2)

        reference = references[0]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/concepts/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.code)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)

        reference = references[1]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/mappings/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.code)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)


class CollectionReferenceParserTest(OCLTestCase):
    @staticmethod
    def get_expanded_references(**kwargs):
        parser = CollectionReferenceParser(**kwargs)
        parser.parse()
        parser.to_reference_structure()
        return parser.to_objects()

    def test_parse_string_expression_generic(self):  # pylint: disable=too-many-statements
        references = self.get_expanded_references(
            expression={
                'expressions': [
                    "/orgs/MyOrg/sources/MySource/concepts/c-1234/",
                    "/orgs/MyOrg/sources/MySource/mappings/m-1234/",
                    "/users/Me/sources/MySource/concepts/?q=foobar",
                    "/users/Me/sources/MySource/v1/concepts/?q=foobar&datatype=rule",
                    "/users/Me/collections/MyColl/v1/mappings/?mapType=Q-AND-A",
                    "/orgs/MyOrg/sources/MySource/concepts/foo%252Fbar/",
                ]
            }
        )
        self.assertEqual(len(references), 6)

        reference = references[0]
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/concepts/c-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "c-1234")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)
        self.assertEqual(reference.translation, 'Include latest concept "c-1234" from MyOrg/MySource')

        reference = references[1]
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/mappings/m-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "m-1234")
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)
        self.assertEqual(reference.translation, 'Include latest mapping "m-1234" from MyOrg/MySource')

        reference = references[2]
        self.assertEqual(reference.expression, "/users/Me/sources/MySource/concepts/?q=foobar")
        self.assertEqual(reference.system, "/users/Me/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertEqual(reference.filter, [{'property': 'q', 'value': 'foobar', 'op': '='}])
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)
        self.assertEqual(reference.translation, 'Include latest concepts from Me/MySource containing "foobar"')

        reference = references[3]
        self.assertEqual(reference.expression, "/users/Me/sources/MySource/v1/concepts/?q=foobar&datatype=rule")
        self.assertEqual(reference.system, "/users/Me/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertEqual(
            reference.filter,
            [{'property': 'q', 'value': 'foobar', 'op': '='}, {'property': 'datatype', 'value': 'rule', 'op': '='}])
        self.assertEqual(reference.version, 'v1')
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)
        self.assertEqual(
            reference.translation,
            'Include concepts from version "v1" of Me/MySource containing "foobar" & having datatype equal to "rule"'
        )

        reference = references[4]
        self.assertEqual(reference.expression, "/users/Me/collections/MyColl/v1/mappings/?mapType=Q-AND-A")
        self.assertEqual(reference.valueset, ["/users/Me/collections/MyColl/|v1"])
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertEqual(
            reference.filter,
            [{'property': 'mapType', 'value': 'Q-AND-A', 'op': '='}])
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.system)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)
        self.assertEqual(
            reference.translation,
            'Include mappings from version "v1" of Me/MyColl having mapType equal to "Q-AND-A"'
        )

        reference = references[5]
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/concepts/foo%252Fbar/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "foo%252Fbar")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)
        self.assertEqual(reference.translation, 'Include latest concept "foo/bar" from MyOrg/MySource')

    def test_parse_string_expression_concepts_mappings_explicit(self):  # pylint: disable=too-many-statements
        references = self.get_expanded_references(
            expression={
                'concepts': [
                    "/orgs/MyOrg/sources/MySource/concepts/c-1234/",
                    "/users/Me/sources/MySource/concepts/?q=foobar",
                    "/users/Me/sources/MySource/v1/concepts/?q=foobar&datatype=rule",
                ],
                'mappings': [
                    "/orgs/MyOrg/sources/MySource/mappings/m-1234/",
                    "/users/Me/collections/MyColl/v1/mappings/?mapType=Q-AND-A",
                ]
            }
        )
        self.assertEqual(len(references), 5)

        reference = references[0]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/concepts/c-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "c-1234")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)
        self.assertEqual(reference.translation, 'Include latest concept "c-1234" from MyOrg/MySource')

        reference = references[1]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/users/Me/sources/MySource/concepts/?q=foobar")
        self.assertEqual(reference.system, "/users/Me/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertEqual(reference.filter, [{'property': 'q', 'value': 'foobar', 'op': '='}])
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)
        self.assertEqual(reference.translation, 'Include latest concepts from Me/MySource containing "foobar"')

        reference = references[2]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/users/Me/sources/MySource/v1/concepts/?q=foobar&datatype=rule")
        self.assertEqual(reference.system, "/users/Me/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertEqual(
            reference.filter,
            [{'property': 'q', 'value': 'foobar', 'op': '='}, {'property': 'datatype', 'value': 'rule', 'op': '='}])
        self.assertEqual(reference.version, 'v1')
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)
        self.assertEqual(
            reference.translation,
            'Include concepts from version "v1" of Me/MySource containing "foobar" & having datatype equal to "rule"'
        )

        reference = references[3]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/mappings/m-1234/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.code, "m-1234")
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)
        self.assertEqual(reference.translation, 'Include latest mapping "m-1234" from MyOrg/MySource')

        reference = references[4]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/users/Me/collections/MyColl/v1/mappings/?mapType=Q-AND-A")
        self.assertEqual(reference.valueset, ["/users/Me/collections/MyColl/|v1"])
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertEqual(
            reference.filter,
            [{'property': 'mapType', 'value': 'Q-AND-A', 'op': '='}])
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.system)
        self.assertIsNone(reference.cascade)
        self.assertIsNone(reference.code)
        self.assertEqual(
            reference.translation,
            'Include mappings from version "v1" of Me/MyColl having mapType equal to "Q-AND-A"'
        )

    def test_parse_source_all_resources_expression(self):
        references = self.get_expanded_references(
            expression={
                'concepts': "*",
                'mappings': "*",
                'uri': '/orgs/MyOrg/sources/MySource/'
            }
        )
        self.assertEqual(len(references), 2)

        reference = references[0]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/concepts/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.reference_type, 'concepts')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.code)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)
        self.assertEqual(reference.translation, 'Include latest concepts from MyOrg/MySource')

        reference = references[1]
        self.assertTrue(isinstance(reference, CollectionReference))
        self.assertEqual(reference.expression, "/orgs/MyOrg/sources/MySource/mappings/")
        self.assertEqual(reference.system, "/orgs/MyOrg/sources/MySource/")
        self.assertEqual(reference.reference_type, 'mappings')
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.code)
        self.assertIsNone(reference.valueset)
        self.assertIsNone(reference.filter)
        self.assertIsNone(reference.cascade)
        self.assertEqual(reference.translation, 'Include latest mappings from MyOrg/MySource')

    def test_parse_new_style(self):  # pylint: disable=too-many-statements
        references = self.get_expanded_references(
            expression={"url": "http://hl7.org/fhir/ValueSet/my-valueset|0.8", "code": "1948"}
        )
        self.assertEqual(len(references), 1)
        self.assertEqual(references[0].system, "http://hl7.org/fhir/ValueSet/my-valueset|0.8")
        self.assertEqual(references[0].code, "1948")
        self.assertIsNone(references[0].version)
        self.assertEqual(
            references[0].build_expression(), "http://hl7.org/fhir/ValueSet/my-valueset|0.8/concepts/1948/")

        references = self.get_expanded_references(
            expression={"system": "http://hl7.org/fhir/CodeSystem/my-codeystem", "code": "1948"}
        )
        self.assertEqual(len(references), 1)
        self.assertEqual(references[0].system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertEqual(references[0].code, "1948")
        self.assertIsNone(references[0].version)
        self.assertEqual(
            references[0].build_expression(), "http://hl7.org/fhir/CodeSystem/my-codeystem/concepts/1948/")
        self.assertEqual(
            references[0].translation,
            'Include latest concept "1948" from http://hl7.org/fhir/CodeSystem/my-codeystem'
        )

        references = self.get_expanded_references(
            expression={
              "system": "http://hl7.org/fhir/CodeSystem/my-codeystem",
              "version": "0.8",
              "namespace": "/orgs/foobar/",
              "filter": [
                {
                  "property": "datatype",
                  "op": "=",
                  "value": "Numeric"
                }
              ],
              "valueSet": [
                "http://hl7.org/fhir/ValueSet/my-valueset1",
                "http://hl7.org/fhir/ValueSet/my-valueset2"
              ]
            }
        )
        self.assertEqual(len(references), 1)
        self.assertEqual(references[0].system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertEqual(references[0].version, "0.8")
        self.assertEqual(references[0].namespace, "/orgs/foobar/")
        self.assertEqual(
            references[0].valueset,
            ["http://hl7.org/fhir/ValueSet/my-valueset1", "http://hl7.org/fhir/ValueSet/my-valueset2"]
        )
        self.assertEqual(
            references[0].filter,
            [
                {
                    "property": "datatype",
                    "op": "=",
                    "value": "Numeric"
                }
            ]
        )
        self.assertEqual(references[0].reference_type, 'concepts')
        self.assertIsNone(references[0].code)
        self.assertEqual(
            references[0].build_expression(),
            "http://hl7.org/fhir/CodeSystem/my-codeystem|0.8/concepts/?datatype=Numeric"
        )
        self.assertEqual(
            references[0].translation,
            'Include concepts from version "0.8" of http://hl7.org/fhir/CodeSystem/my-codeystem intersection with http://hl7.org/fhir/ValueSet/my-valueset1 intersection with http://hl7.org/fhir/ValueSet/my-valueset2 having datatype equal to "Numeric"'  # pylint: disable=line-too-long
        )

        references = self.get_expanded_references(
            expression={
              "system": "http://hl7.org/fhir/CodeSystem/my-codeystem",
              "filter": [
                {
                  "property": "datatype",
                  "op": "=",
                  "value": "Numeric"
                }
              ],
            }
        )
        self.assertEqual(len(references), 1)
        self.assertEqual(references[0].system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertIsNone(references[0].version)
        self.assertEqual(
            references[0].filter,
            [
                {
                    "property": "datatype",
                    "op": "=",
                    "value": "Numeric"
                }
            ]
        )
        self.assertIsNone(references[0].code)
        self.assertEqual(references[0].reference_type, 'concepts')
        self.assertEqual(
            references[0].build_expression(),
            "http://hl7.org/fhir/CodeSystem/my-codeystem/concepts/?datatype=Numeric"
        )
        self.assertEqual(
            references[0].translation,
            'Include latest concepts from http://hl7.org/fhir/CodeSystem/my-codeystem having datatype equal to "Numeric"'  # pylint: disable=line-too-long
        )

        references = self.get_expanded_references(
            expression={
              "valueSet": "http://hl7.org/fhir/ValueSet/my-valueset1",
              "filter": [
                {
                  "property": "datatype",
                  "op": "=",
                  "value": "Numeric"
                }
              ],
            }
        )
        self.assertEqual(len(references), 1)
        self.assertEqual(references[0].valueset, ["http://hl7.org/fhir/ValueSet/my-valueset1"])
        self.assertIsNone(references[0].version)
        self.assertEqual(
            references[0].filter,
            [
                {
                    "property": "datatype",
                    "op": "=",
                    "value": "Numeric"
                }
            ]
        )
        self.assertIsNone(references[0].code)
        self.assertEqual(references[0].reference_type, 'concepts')
        self.assertEqual(
            references[0].build_expression(),
            "http://hl7.org/fhir/ValueSet/my-valueset1/concepts/?datatype=Numeric"
        )
        self.assertEqual(
            references[0].translation,
            'Include latest concepts from http://hl7.org/fhir/ValueSet/my-valueset1 having datatype equal to "Numeric"'
        )

        references = self.get_expanded_references(
            expression={
              "system": "http://hl7.org/fhir/CodeSystem/my-codeystem",
              "concept": [
                {"code": "1948", "display": "abcd"},
                {"code": "1234"}
              ],
              "mapping": ["93", "urjdk"]
            }
        )

        self.assertEqual(len(references), 4)
        reference = references[0]
        self.assertEqual(reference.system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertEqual(reference.code, "1948")
        self.assertEqual(reference.display, "abcd")
        self.assertEqual(reference.reference_type, "concepts")
        self.assertIsNone(reference.version)
        self.assertEqual(
            reference.translation,
            'Include latest concept "1948" from http://hl7.org/fhir/CodeSystem/my-codeystem'
        )

        reference = references[1]
        self.assertEqual(reference.system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertEqual(reference.code, "1234")
        self.assertEqual(reference.reference_type, "concepts")
        self.assertIsNone(reference.display)
        self.assertIsNone(reference.version)
        self.assertEqual(
            reference.translation,
            'Include latest concept "1234" from http://hl7.org/fhir/CodeSystem/my-codeystem'
        )

        reference = references[2]
        self.assertEqual(reference.system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertEqual(reference.code, "93")
        self.assertEqual(reference.reference_type, "mappings")
        self.assertIsNone(reference.version)
        self.assertEqual(
            reference.translation,
            'Include latest mapping "93" from http://hl7.org/fhir/CodeSystem/my-codeystem'
        )

        reference = references[3]
        self.assertEqual(reference.system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertEqual(reference.code, "urjdk")
        self.assertEqual(reference.reference_type, "mappings")
        self.assertIsNone(reference.version)
        self.assertEqual(
            reference.translation,
            'Include latest mapping "urjdk" from http://hl7.org/fhir/CodeSystem/my-codeystem'
        )

        references = self.get_expanded_references(expression={
            "valueSet": "http://hl7.org/fhir/ValueSet/my-valueset1",
            "code": "1948"
        })
        self.assertEqual(len(references), 1)
        self.assertIsNone(references[0].system)
        self.assertIsNone(references[0].version)
        self.assertIsNone(references[0].resource_version)
        self.assertEqual(references[0].valueset, ["http://hl7.org/fhir/ValueSet/my-valueset1"])
        self.assertEqual(references[0].reference_type, "concepts")
        self.assertEqual(references[0].code, "1948")
        self.assertEqual(references[0].build_expression(), "http://hl7.org/fhir/ValueSet/my-valueset1/concepts/1948/")
        self.assertEqual(
            references[0].translation,
            'Include latest concept "1948" from http://hl7.org/fhir/ValueSet/my-valueset1'
        )

        references = self.get_expanded_references(
            expression={
              "system": "http://hl7.org/fhir/CodeSystem/my-codeystem",
              "concept": "1948",
              "mapping": "93"
            }
        )

        self.assertEqual(len(references), 2)
        reference = references[0]
        self.assertEqual(reference.system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertEqual(reference.code, "1948")
        self.assertEqual(reference.reference_type, "concepts")
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.display)
        self.assertEqual(
            references[0].translation,
            'Include latest concept "1948" from http://hl7.org/fhir/CodeSystem/my-codeystem'
        )

        reference = references[1]
        self.assertEqual(reference.system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertEqual(reference.code, "93")
        self.assertEqual(reference.reference_type, "mappings")
        self.assertIsNone(reference.version)
        self.assertEqual(
            references[1].translation,
            'Include latest mapping "93" from http://hl7.org/fhir/CodeSystem/my-codeystem'
        )

        references = self.get_expanded_references(
            expression=[{
              "system": "http://hl7.org/fhir/CodeSystem/my-codeystem",
              "concept": "1948",
            }, {
              "system": "http://hl7.org/fhir/CodeSystem/my-codeystem2",
              "mapping": "93"
            }]
        )

        self.assertEqual(len(references), 2)
        reference = references[0]
        self.assertEqual(reference.system, "http://hl7.org/fhir/CodeSystem/my-codeystem")
        self.assertEqual(reference.code, "1948")
        self.assertEqual(reference.reference_type, "concepts")
        self.assertIsNone(reference.version)
        self.assertIsNone(reference.display)
        self.assertEqual(
            reference.translation,
            'Include latest concept "1948" from http://hl7.org/fhir/CodeSystem/my-codeystem'
        )

        reference = references[1]
        self.assertEqual(reference.system, "http://hl7.org/fhir/CodeSystem/my-codeystem2")
        self.assertEqual(reference.code, "93")
        self.assertEqual(reference.reference_type, "mappings")
        self.assertIsNone(reference.version)
        self.assertEqual(
            reference.translation,
            'Include latest mapping "93" from http://hl7.org/fhir/CodeSystem/my-codeystem2'
        )


class CollectionReferenceTranslatorTest(OCLTestCase):
    def test_translate_cascade_as_dict_with_method(self):
        reference = CollectionReference(
            expression='/orgs/MyOrg/sources/MySource/concepts/c1/',
            code='c1',
            system='/orgs/MyOrg/sources/MySource/',
            reference_type='concepts',
            cascade={'method': SOURCE_TO_CONCEPTS}
        )
        self.assertEqual(
            reference.translation,
            'Include latest concept "c1" from MyOrg/MySource PLUS its mappings and their target concepts'
        )

    def test_translate_cascade_as_dict_without_method(self):
        reference = CollectionReference(
            expression='/orgs/MyOrg/sources/MySource/concepts/c1/',
            code='c1',
            system='/orgs/MyOrg/sources/MySource/',
            reference_type='concepts',
            cascade={'foo': 'bar'}
        )
        self.assertEqual(
            reference.translation,
            'Include latest concept "c1" from MyOrg/MySource'
        )

    def test_translate_is_static_transform(self):
        reference = CollectionReference(
            expression='/orgs/MyOrg/sources/MySource/concepts/c1/',
            code='c1',
            system='/orgs/MyOrg/sources/MySource/',
            reference_type='concepts',
            transform='resourceversions'
        )
        self.assertEqual(
            reference.translation,
            'Include latest latest version of concept "c1" from MyOrg/MySource'
        )

    def test_translate_search_options(self):
        reference = CollectionReference(
            expression='/orgs/MyOrg/sources/MySource/concepts/',
            system='/orgs/MyOrg/sources/MySource/',
            reference_type='concepts',
            filter=[
                {'property': 'q', 'value': 'foo', 'op': '='},
                {'property': 'excludeWildcard', 'value': 'true', 'op': '='},
                {'property': 'exclude_fuzzy', 'value': 'true', 'op': '='},
                {'property': 'conceptClass', 'value': 'Diagnosis', 'op': '='},
            ]
        )
        options_only = CollectionReference(
            expression='/orgs/MyOrg/sources/MySource/concepts/',
            system='/orgs/MyOrg/sources/MySource/',
            reference_type='concepts',
            filter=[
                {'property': 'excludeWildcard', 'value': 'true', 'op': '='},
                {'property': 'includeSearchMeta', 'value': 'true', 'op': '='},
            ]
        )
        with search_options_toggle(False):  # as before: matched as fields
            self.assertEqual(
                reference.translation,
                'Include latest concepts from MyOrg/MySource containing "foo" & having excludeWildcard equal to '
                '"true" & having exclude_fuzzy equal to "true" & having conceptClass equal to "Diagnosis"'
            )
        with search_options_toggle():  # search options only change how `q` matches
            self.assertEqual(
                reference.translation,
                'Include latest concepts from MyOrg/MySource containing "foo" & having conceptClass equal to '
                '"Diagnosis"'
            )
            self.assertEqual(options_only.translation, 'Include latest concepts from MyOrg/MySource')

    def test_translate_filter_multiple_ampersand_joins(self):
        reference = CollectionReference(
            expression='/orgs/MyOrg/sources/MySource/concepts/',
            system='/orgs/MyOrg/sources/MySource/',
            reference_type='concepts',
            filter=[
                {'property': 'q', 'value': 'foo', 'op': '='},
                {'property': 'exact_match', 'value': 'true', 'op': '='},
                {'property': 'q', 'value': 'bar', 'op': '='},
            ]
        )
        self.assertEqual(
            reference.translation,
            'Include latest concepts from MyOrg/MySource containing "foo" & containing "bar"'
        )
        with search_options_toggle(False):  # as before: the option is described too
            self.assertEqual(
                reference.translation,
                'Include latest concepts from MyOrg/MySource containing "foo" '
                '& matching exactly with "true" & containing "bar"'
            )


class CollectionViewsAPITest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.admin = UserProfile.objects.get(username='ocladmin')
        self.admin_token = self.admin.get_token()

    def test_verify_scope_no_kwargs_non_get_raises_404(self):
        response = self.client.post('/collections/', {}, format='json')
        self.assertEqual(response.status_code, 404)

    def test_create_rejects_conflicting_body_owner_collection(self):
        user = UserProfileFactory()
        org = OrganizationFactory()
        org.members.add(user)
        other_org = OrganizationFactory()
        other_user = UserProfileFactory()
        token = f"Token {user.get_token()}"
        cases = (
            (f'/users/{user.username}/collections/', {'organization_id': other_org.id}),
            (f'/users/{user.username}/collections/', {'organization': org.id}),
            (f'/users/{user.username}/collections/', {'user_id': other_user.id}),
            (f'/users/{user.username}/collections/', {'user': other_user.id}),
            (f'/orgs/{org.mnemonic}/collections/', {'organization_id': other_org.id}),
            (f'/orgs/{org.mnemonic}/collections/', {'user_id': user.id}),
        )
        for index, (url, owner_data) in enumerate(cases):
            response = self.client.post(
                url, {'id': f'collection-{index}', 'name': 'n', **owner_data}, HTTP_AUTHORIZATION=token, format='json'
            )
            self.assertEqual(response.status_code, 400)
            self.assertFalse({'Source': Source, 'Collection': Collection}['Collection'].objects.filter(
                mnemonic=f'collection-{index}').exists())

    def test_create_accepts_omitted_or_matching_body_owner_collection(self):
        user = UserProfileFactory()
        org = OrganizationFactory()
        org.members.add(user)
        token = f"Token {user.get_token()}"
        for index, (url, owner_data) in enumerate((
                (f'/users/{user.username}/collections/', {}),
                (f'/users/{user.username}/collections/', {'user_id': user.id}),
                (f'/orgs/{org.mnemonic}/collections/', {'organization': org.id}),
        )):
            response = self.client.post(
                url, {'id': f'collection-ok-{index}', 'name': 'n', **owner_data},
                HTTP_AUTHORIZATION=token, format='json'
            )
            self.assertEqual(response.status_code, 201)

    def test_verify_scope_no_owner_scope_raises_404(self):
        response = self.client.get('/collections/some-collection/')
        self.assertEqual(response.status_code, 404)

    def test_collection_logo_view_get_permission(self):
        collection = OrganizationCollectionFactory()
        response = self.client.get(f'{collection.uri}logo/')
        self.assertIn(response.status_code, [200, 400, 404, 405])

    @patch('core.common.tasks.update_collection_active_mappings_count.apply_async')
    @patch('core.common.tasks.update_collection_active_concepts_count.apply_async')
    def test_get_object_updates_active_counts_when_not_test_mode(
            self, update_concepts_apply_async_mock, update_mappings_apply_async_mock):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(
                collection.uri, HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )
        self.assertEqual(response.status_code, 200)
        update_concepts_apply_async_mock.assert_called()
        update_mappings_apply_async_mock.assert_called()

    def test_delete_collection_failure(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        with patch('core.collections.views.delete_collection') as delete_collection_mock:
            delete_collection_mock.return_value = False
            response = self.client.delete(
                collection.uri, HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )
        self.assertEqual(response.status_code, 400)

    def test_reference_destroy_with_expansion(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        expansion = ExpansionFactory(collection_version=collection, created_by=self.admin)
        collection.expansion_uri = expansion.uri
        collection.save()
        concept = ConceptFactory()
        reference = CollectionReference.objects.create(
            collection=collection, expression=concept.uri, reference_type='concepts', created_by=self.admin
        )

        response = self.client.delete(
            f'{collection.uri}references/{reference.id}/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(CollectionReference.objects.filter(id=reference.id).exists())

    def test_references_list_apply_filters(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        concept = ConceptFactory()
        CollectionReference.objects.create(
            collection=collection, expression=concept.uri, reference_type='concepts', created_by=self.admin,
            version='v1', cascade={'method': 'sourcetoconcepts'}, transform=TRANSFORM_TO_RESOURCE_VERSIONS
        )

        param_sets = [
            'empty=&repo_version=v1&versioning=unversioned&cascade=any&definition_type=intensional&'
            'inclusion_type=include&verbose=true',
            'versioning=repository&cascade=false&definition_type=extensional&inclusion_type=exclude',
            'versioning=resource&cascade=SourceToConcepts&definition_type=false',
            'cascade=sourcetoconcepts',
        ]
        for params in param_sets:
            response = self.client.get(
                f'{collection.uri}references/?{params}', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )
            self.assertEqual(response.status_code, 200, params)

    def test_destroy_references_cascades_mappings(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        MappingFactory(parent=source, from_concept=concept1, to_concept=concept2, map_type='Same As')
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        collection.add_expressions({'expressions': [concept1.uri]}, self.admin)

        response = self.client.delete(
            f'{collection.uri}references/?cascade=sourcemappings', {'expressions': [concept1.uri]},
            format='json', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 204)

    def test_add_references_cascade_and_transform(self):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=source)
        concept2 = ConceptFactory(parent=source)
        MappingFactory(parent=source, from_concept=concept1, to_concept=concept2, map_type='Same As')
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)

        response = self.client.put(
            f'{collection.uri}references/?cascade=sourcetoconcepts&transformReferences=extensional',
            {'data': {'expressions': [concept1.uri]}}, format='json',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(len(response.data) >= 1)

    def test_add_references_collection_not_found(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        with patch(
                'core.tasks.mixins.TaskMixin.perform_task', return_value=([], {'error': 'Collection not found'})):
            response = self.client.put(
                f'{collection.uri}references/', {'data': {'expressions': ['/foo/']}}, format='json',
                HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'error': 'Collection not found'})

    def test_references_preview_verbose(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        concept = ConceptFactory()

        response = self.client.post(
            f'{collection.uri}references/preview/?verbose=true', {'data': {'expressions': [concept.uri]}},
            format='json', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 200)

    def test_version_references_list(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        concept = ConceptFactory()
        CollectionReference.objects.create(
            collection=collection, expression=concept.uri, reference_type='concepts', created_by=self.admin
        )

        response = self.client.get(
            f'{collection.uri}HEAD/references/?verbose=true', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 200)

    def test_collection_versions_brief(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        response = self.client.get(
            f'{collection.uri}versions/?brief=true', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)

    def test_create_version_duplicate_id_conflict(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        payload = {'id': 'v1', 'released': False}

        first = self.client.post(
            f'{collection.uri}versions/', payload, format='json', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(first.status_code, 201)

        second = self.client.post(
            f'{collection.uri}versions/', payload, format='json', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(second.status_code, 409)

    @patch('core.common.tasks.update_collection_active_mappings_count.apply_async')
    @patch('core.common.tasks.update_collection_active_concepts_count.apply_async')
    def test_version_get_object_updates_active_counts_when_not_test_mode(
            self, update_concepts_apply_async_mock, update_mappings_apply_async_mock):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        version = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1',
            created_by=self.admin, updated_by=self.admin
        )
        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(
                version.uri, HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )
        self.assertEqual(response.status_code, 200)
        update_concepts_apply_async_mock.assert_called()
        update_mappings_apply_async_mock.assert_called()

    def test_version_delete_failure(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        version = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1',
            created_by=self.admin, updated_by=self.admin
        )
        with patch('core.collections.views.delete_collection') as delete_collection_mock:
            delete_collection_mock.return_value = False
            response = self.client.delete(
                version.uri, HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )
        self.assertEqual(response.status_code, 400)

    def test_version_delete_already_queued(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        version = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1',
            created_by=self.admin, updated_by=self.admin
        )
        with patch(
                'core.tasks.mixins.TaskMixin.perform_task',
                return_value=Response({'detail': 'Already Queued'}, status=status.HTTP_409_CONFLICT)):
            response = self.client.delete(
                version.uri, HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )
        self.assertEqual(response.status_code, 409)

    def test_expansions_list_verbose(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        response = self.client.get(
            f'{collection.uri}expansions/?verbose=true', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)

    def test_expansions_list_leaves_out_private_versions_the_requester_cannot_view(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        head_expansion = ExpansionFactory(collection_version=collection, mnemonic='autoexpand-HEAD')
        private = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1',
            public_access=ACCESS_TYPE_NONE, created_by=self.admin, updated_by=self.admin)
        private_expansion = ExpansionFactory(collection_version=private, mnemonic='autoexpand-v1')
        member = UserProfileFactory()
        collection.organization.members.add(member)
        url = f'{collection.uri}expansions/'

        def listed(token=None):
            response = self.client.get(url, **({'HTTP_AUTHORIZATION': f'Token {token}'} if token else {}))
            self.assertEqual(response.status_code, 200)
            return sorted(item['url'] for item in response.data)

        both = sorted([head_expansion.uri, private_expansion.uri])
        self.assertEqual(listed(), [head_expansion.uri])
        self.assertEqual(listed(UserProfileFactory().get_token()), [head_expansion.uri])
        self.assertEqual(listed(member.get_token()), both)
        self.assertEqual(listed(self.admin_token), both)

    def test_version_expansion_not_found(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        response = self.client.get(
            f'{collection.uri}HEAD/expansions/does-not-exist/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_expansion_re_evaluate_already_processing(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        expansion = ExpansionFactory(collection_version=collection, created_by=self.admin, is_processing=True)

        response = self.client.post(
            f'{collection.uri}HEAD/expansions/{expansion.mnemonic}/re-evaluate/', {},
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 409)

    def test_expansion_re_evaluate_starts_processing(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        expansion = ExpansionFactory(collection_version=collection, created_by=self.admin, is_processing=False)

        with patch('core.collections.views.seed_children_to_expansion'):
            response = self.client.post(
                f'{collection.uri}HEAD/expansions/{expansion.mnemonic}/re-evaluate/', {},
                HTTP_AUTHORIZATION=f"Token {self.admin_token}"
            )

        self.assertEqual(response.status_code, 204)

    def test_a_failed_build_clears_processing_says_so_and_can_be_re_evaluated(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        expansion = ExpansionFactory(collection_version=collection, created_by=self.admin, is_processing=False)
        url = f'{collection.uri}HEAD/expansions/{expansion.mnemonic}/'
        auth = {'HTTP_AUTHORIZATION': f"Token {self.admin_token}"}

        with patch.object(Expansion, 'seed_children', side_effect=OperationalError('canceling statement')):
            with self.assertRaisesMessage(OperationalError, 'canceling statement'):
                self.client.post(url + 're-evaluate/', {}, **auth)

        expansion.refresh_from_db()
        self.assertFalse(expansion.is_processing)
        self.assertIsNotNone(expansion.build_failed_at)
        self.assertIsNotNone(self.client.get(url, **auth).data['build_failed_at'])
        self.assertIsNotNone(self.client.get(f'{collection.uri}HEAD/expansions/', **auth).data[0]['build_failed_at'])

        with patch.object(Expansion, 'reindex_former_members') as reindex_former_members_mock:
            response = self.client.post(url + 're-evaluate/', {}, **auth)

        self.assertEqual(response.status_code, 204)
        reindex_former_members_mock.assert_called_once()
        expansion.refresh_from_db()
        self.assertFalse(expansion.is_processing)
        self.assertIsNone(expansion.build_failed_at)
        self.assertIsNone(self.client.get(url, **auth).data['build_failed_at'])

    def test_a_new_expansion_whose_build_fails_is_not_left_processing(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)

        with patch.object(Expansion, 'seed_children', side_effect=ValueError('build')):
            with self.assertRaisesMessage(ValueError, 'build'):
                Expansion.persist(index=False, collection_version=collection, mnemonic='e1', sync=True)

        expansion = collection.expansions.get(mnemonic='e1')
        self.assertFalse(expansion.is_processing)
        self.assertIsNotNone(expansion.build_failed_at)

    def test_a_build_failure_that_cannot_be_recorded_still_raises_its_own_error(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        expansion = ExpansionFactory(collection_version=collection, created_by=self.admin, is_processing=True)

        with patch.object(Expansion, 'seed_children', side_effect=ValueError('build')), \
                patch.object(Expansion, 'record_build_failed', side_effect=OperationalError('broken')), \
                patch('core.common.tasks.logger') as logger:
            with self.assertRaisesMessage(ValueError, 'build'):
                seed_children_to_expansion(expansion.id)

        logger.exception.assert_called_once_with('Could not record the failed build of expansion %s', expansion.id)

    def test_expansion_re_evaluate_forbidden_for_non_member(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        expansion = ExpansionFactory(collection_version=collection, created_by=self.admin, is_processing=False)
        outsider = UserProfileFactory()

        with patch('core.collections.views.seed_children_to_expansion') as seed_mock:
            response = self.client.post(
                f'{collection.uri}HEAD/expansions/{expansion.mnemonic}/re-evaluate/', {},
                HTTP_AUTHORIZATION=f"Token {outsider.get_token()}"
            )

        self.assertEqual(response.status_code, 403)
        seed_mock.assert_not_called()

    def test_expansion_children_not_found(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        response = self.client.get(
            f'{collection.uri}HEAD/expansions/does-not-exist/concepts/',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 404)

    def test_collection_summary_distribution(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        response = self.client.get(
            f'{collection.uri}summary/?verbose=true&distribution=datatype',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)

    def test_collection_version_summary_distribution(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        version = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1',
            created_by=self.admin, updated_by=self.admin
        )
        response = self.client.get(
            f'{version.uri}summary/?verbose=true&distribution=datatype',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)

    def test_get_filter_params_resolves_latest_version(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1', released=True,
            created_by=self.admin, updated_by=self.admin
        )

        response = self.client.get(
            f'{collection.uri}latest/concepts/', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 200)

    def test_collection_list_staff_sees_all(self):
        OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        response = self.client.get('/collections/', HTTP_AUTHORIZATION=f"Token {self.admin_token}")
        self.assertEqual(response.status_code, 200)

    def test_collection_list_authenticated_non_staff_sees_own_private(self):
        user = UserProfileFactory(username='collections-view-user')
        OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin, public_access=ACCESS_TYPE_NONE)

        response = self.client.get('/collections/', HTTP_AUTHORIZATION=f"Token {user.get_token()}")

        self.assertEqual(response.status_code, 200)

    def test_version_update_records_released_event(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        version = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1', released=False,
            created_by=self.admin, updated_by=self.admin
        )

        response = self.client.put(
            version.uri, {'released': True}, format='json', HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )

        self.assertEqual(response.status_code, 200)
        version.refresh_from_db()
        self.assertTrue(version.released)

    def test_collection_latest_version_summary_distribution(self):
        collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1', released=True,
            created_by=self.admin, updated_by=self.admin
        )
        response = self.client.get(
            f'{collection.uri}latest/summary/?verbose=true&distribution=datatype',
            HTTP_AUTHORIZATION=f"Token {self.admin_token}"
        )
        self.assertEqual(response.status_code, 200)


class ExpansionConceptsIndexViewTest(OCLAPITestCase):
    @patch('core.collections.views.index_expansion_concepts')
    def test_post_200(self, index_expansion_concepts_task_mock):
        index_expansion_concepts_task_mock.__name__ = 'index_expansion_concepts_task_mock'
        admin = UserProfile.objects.get(username='ocladmin')
        collection = UserCollectionFactory(user=admin, created_by=admin, updated_by=admin)
        expansion = ExpansionFactory(collection_version=collection, created_by=admin)
        collection.expansion_uri = expansion.uri
        collection.save()

        response = self.client.post(
            f"{expansion.uri}concepts/index/",
            {},
            HTTP_AUTHORIZATION=f"Token {admin.get_token()}",
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.data,
            {
                'id': ANY,
                'task': ANY,
                'state': 'PENDING',
                'name': 'index_expansion_concepts_task_mock',
                'queue': 'indexing',
                'username': 'ocladmin',
            }
        )
        index_expansion_concepts_task_mock.apply_async.assert_called_once_with(
            (expansion.id,), task_id=ANY, queue='indexing')


class ExpansionMappingsIndexViewTest(OCLAPITestCase):
    @patch('core.collections.views.index_expansion_mappings')
    def test_post_200(self, index_expansion_mappings_task_mock):
        index_expansion_mappings_task_mock.__name__ = 'index_expansion_mappings_task_mock'
        admin = UserProfile.objects.get(username='ocladmin')
        collection = UserCollectionFactory(user=admin, created_by=admin, updated_by=admin)
        expansion = ExpansionFactory(collection_version=collection, created_by=admin)
        collection.expansion_uri = expansion.uri
        collection.save()

        response = self.client.post(
            f"{expansion.uri}mappings/index/",
            {},
            HTTP_AUTHORIZATION=f"Token {admin.get_token()}",
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.data,
            {
                'id': ANY,
                'task': ANY,
                'state': 'PENDING',
                'name': 'index_expansion_mappings_task_mock',
                'queue': 'indexing',
                'username': 'ocladmin',
            }
        )
        index_expansion_mappings_task_mock.apply_async.assert_called_once_with(
            (expansion.id,), task_id=ANY, queue='indexing')


class RetirePublicEditMigrationTest(OCLTestCase):
    def test_migration_moves_public_edit_collections_and_expansions_to_view(self):
        migration = importlib.import_module('core.collections.migrations.0071_retire_public_edit_access')
        collection = OrganizationCollectionFactory()
        collection_version = OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=collection.organization, version='v1')
        expansion = ExpansionFactory(collection_version=collection_version)
        private = OrganizationCollectionFactory(public_access=ACCESS_TYPE_NONE)
        Collection.objects.filter(id__in=[collection.id, collection_version.id]).update(
            public_access=RETIRED_ACCESS_TYPE_EDIT)
        Expansion.objects.filter(id=expansion.id).update(public_access=RETIRED_ACCESS_TYPE_EDIT)

        migration.retire_public_edit_access(apps, None)

        for instance in [collection, collection_version, expansion]:
            instance.refresh_from_db()
            self.assertEqual(instance.public_access, ACCESS_TYPE_VIEW)
        private.refresh_from_db()
        self.assertEqual(private.public_access, ACCESS_TYPE_NONE)


class ExpansionSystemVersionNamespaceTest(OCLTestCase):
    URL = 'https://registry-only.org/cs'

    @staticmethod
    def set_registry_toggle(on):
        Toggle.objects.filter(name=URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE).update(
            dev=on, qa=on, demo=on, staging=on, who_staging=on, production=on)

    def setUp(self):
        super().setUp()
        self.owner = OrganizationFactory(mnemonic='owner')
        self.other = OrganizationFactory(mnemonic='other')
        self.publisher = OrganizationFactory(mnemonic='publisher')
        # the lowest-id repository with the URL, found without the owner's registry
        self.other_source = OrganizationSourceFactory(
            organization=self.other, mnemonic='cs', canonical_url=self.URL)
        self.other_source_v1 = OrganizationSourceFactory(
            organization=self.other, mnemonic='cs', version='v1', canonical_url=self.URL)
        self.source = OrganizationSourceFactory(organization=self.publisher, mnemonic='cs', canonical_url=self.URL)
        self.source_v1 = OrganizationSourceFactory(
            organization=self.publisher, mnemonic='cs', version='v1', canonical_url=self.URL)
        self.source_v2 = OrganizationSourceFactory(
            organization=self.publisher, mnemonic='cs', version='v2', canonical_url=self.URL)
        self.collection = OrganizationCollectionFactory(organization=self.owner, mnemonic='vs')
        self.expansion = ExpansionFactory(mnemonic='e1', collection_version=self.collection)

    def tearDown(self):
        self.set_registry_toggle(False)
        super().tearDown()

    def add_owner_registry_entry(self):
        OrganizationURLRegistryFactory(organization=self.owner, url=self.URL, namespace=self.publisher.uri)

    def evaluate(self, system_version, namespace=None):
        self.expansion.parameters = {'system-version': system_version}
        self.expansion.add_references(CollectionReference(system=self.URL, code='c1', namespace=namespace))

    def unresolved_system_versions(self):
        return [
            entry['url'] for entry in self.expansion.unresolved_repo_versions or []
            if entry['type'] == 'expansion.parameters.system-version'
        ]

    def test_resolves_in_owner_registry_with_toggle_on(self):
        self.set_registry_toggle(True)
        self.add_owner_registry_entry()

        self.evaluate(f'{self.URL}|v1', self.owner.uri)

        self.assertEqual(self.unresolved_system_versions(), [])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.source_v1])

    def test_owner_registry_ignored_with_toggle_off(self):
        self.set_registry_toggle(False)
        self.add_owner_registry_entry()

        self.evaluate(f'{self.URL}|v1')

        self.assertEqual(self.unresolved_system_versions(), [])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.other_source_v1])

    def test_unresolved_without_any_registry_entry_with_toggle_on(self):
        self.set_registry_toggle(True)

        self.evaluate(f'{self.URL}|v1', self.owner.uri)

        self.assertEqual(self.unresolved_system_versions(), [f'{self.URL}|v1'])

    def test_resolves_in_global_registry_with_toggle_on(self):
        self.set_registry_toggle(True)
        GlobalURLRegistryFactory(url=self.URL, namespace=self.publisher.uri)

        self.evaluate(f'{self.URL}|v2', self.owner.uri)

        self.assertEqual(self.unresolved_system_versions(), [])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.source_v2])

    def test_entry_applies_whether_or_not_the_reference_names_the_owner_namespace(self):
        self.set_registry_toggle(True)
        self.add_owner_registry_entry()
        GlobalURLRegistryFactory(url=self.URL, namespace=self.other.uri)

        for namespace in (self.owner.uri, None):
            with self.subTest(namespace=namespace):
                self.expansion.evaluated_source_versions.clear()
                self.expansion.parameters = {'system-version': f'{self.URL}|v1'}
                self.expansion.add_references(CollectionReference(
                    system=self.URL, code='c1', namespace=namespace, collection=self.collection))

                self.assertEqual(self.unresolved_system_versions(), [])
                self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.source_v1])

    def test_a_stored_key_with_spaces_locks_the_version(self):
        self.set_registry_toggle(False)
        self.expansion.parameters = {'system - version': f'{self.URL}|v1'}

        self.expansion.add_references(CollectionReference(system=self.URL, code='c1'))

        self.assertEqual(self.unresolved_system_versions(), [])
        self.assertEqual(list(self.expansion.evaluated_source_versions.all()), [self.other_source_v1])

    def test_reference_resolution_namespace(self):
        reference = CollectionReference(system=self.URL, code='c1', collection=self.collection)
        own = CollectionReference(system=self.URL, code='c1', namespace=self.other.uri, collection=self.collection)

        self.set_registry_toggle(False)
        self.assertIsNone(reference.resolution_namespace)
        self.assertEqual(own.resolution_namespace, self.other.uri)

        reference.clear_resolution_cache()
        self.set_registry_toggle(True)
        self.assertEqual(reference.resolution_namespace, self.owner.uri)
        self.assertEqual(CollectionReference(system=self.URL, code='c1').resolution_namespace, None)

    def test_unresolved_entry_matching_a_references_system_leaves_it_unresolved(self):
        self.set_registry_toggle(True)
        for namespace in (self.owner.uri, None):
            with self.subTest(namespace=namespace):
                expansion = ExpansionFactory(collection_version=self.collection)
                expansion.parameters = {'system-version': 'https://example.org/cs|v1'}

                expansion.add_references(CollectionReference(
                    system='https://example.org/cs|v1', code='c1', namespace=namespace, collection=self.collection))

                self.assertEqual(
                    sorted(entry['type'] for entry in expansion.unresolved_repo_versions),
                    ['expansion.parameters.system-version', 'reference.system'])
                self.assertFalse(expansion.evaluated_source_versions.exists())

    def test_get_system_version_conflicts_counts_versions_that_dont_resolve(self):
        self.set_registry_toggle(True)
        self.add_owner_registry_entry()
        namespace = Expansion.get_system_version_namespace(self.owner.uri)

        self.assertEqual(
            Expansion.get_system_version_conflicts(f'{self.URL}|v1,{self.URL}|v9', namespace),
            {self.source.uri: [f'{self.URL}|v1', f'{self.URL}|v9']})
        self.assertEqual(
            Expansion.get_system_version_conflicts(f'{self.source_v1.uri},{self.URL}|v9', namespace),
            {self.source.uri: [self.source_v1.uri, f'{self.URL}|v9']})
        self.assertEqual(
            Expansion.get_system_version_conflicts(f'{self.source.uri}v8/,{self.source_v1.uri}', namespace),
            {self.source.uri: [f'{self.source.uri}v8/', self.source_v1.uri]})
        self.assertEqual(
            Expansion.get_system_version_conflicts('https://none.org/cs|v8,https://none.org/cs|v9', namespace),
            {'https://none.org/cs': ['https://none.org/cs|v8', 'https://none.org/cs|v9']})
        self.assertEqual(
            Expansion.get_system_version_conflicts('https://none.org/cs|v8,https://none.org/cs|v8', namespace), {})

    def test_get_system_version_conflicts_matches_missing_versions_across_url_forms(self):
        self.set_registry_toggle(True)
        self.add_owner_registry_entry()
        namespace = Expansion.get_system_version_namespace(self.owner.uri)

        self.assertEqual(
            Expansion.get_system_version_conflicts(f'{self.URL}|v8,{self.source.uri}v9/', namespace),
            {self.source.uri: [f'{self.URL}|v8', f'{self.source.uri}v9/']})
        self.assertEqual(
            Expansion.get_system_version_conflicts(f'{self.URL}|v8,{self.source.uri}v8/', namespace), {})
        self.assertEqual(
            Expansion.get_system_version_conflicts(f'{self.URL}|v1,{self.source.uri}v1/', namespace), {})

    def add_cascade_reference(self, **kwargs):
        ConceptFactory(parent=self.source, mnemonic='c1')
        ConceptFactory(parent=self.other_source, mnemonic='c1')
        GlobalURLRegistryFactory(url=self.URL, namespace=self.other.uri)
        self.add_owner_registry_entry()
        self.collection.add_references([CollectionReference(
            system=self.URL, code='c1', reference_type='concepts', created_by=self.collection.created_by,
            cascade={'method': SOURCE_TO_CONCEPTS}, transform=TRANSFORM_TO_RESOURCE_VERSIONS, **kwargs)],
            self.collection.created_by)
        return list(self.collection.references.values_list('expression', flat=True))

    def test_cascade_generates_from_the_owners_repository_with_the_lock_toggle_off(self):
        self.set_registry_toggle(True)

        with patch.object(CollectionReference, 'is_expansion_locked_repo_version_on', return_value=False):
            expressions = self.add_cascade_reference()

        self.assertTrue(expressions)
        self.assertTrue(all(expression.startswith(self.source.uri) for expression in expressions), expressions)

    def test_cascade_while_parsing_resolves_in_the_owner_namespace(self):
        self.set_registry_toggle(True)
        ConceptFactory(parent=self.source, mnemonic='c1')
        ConceptFactory(parent=self.other_source, mnemonic='c1')
        GlobalURLRegistryFactory(url=self.URL, namespace=self.other.uri)
        self.add_owner_registry_entry()

        self.collection.add_expressions(
            {'system': self.URL, 'code': 'c1'}, self.collection.created_by, cascade=SOURCE_TO_CONCEPTS,
            transform='extensional')

        expressions = list(self.collection.references.values_list('expression', flat=True))
        self.assertTrue(expressions)
        self.assertFalse([expression for expression in expressions if expression.startswith(self.other_source.uri)])

    def test_cascade_keeps_an_explicit_global_namespace_on_generated_references(self):
        self.set_registry_toggle(True)

        expressions = self.add_cascade_reference(namespace='/')

        self.assertTrue(expressions)
        self.assertTrue(all(expression.startswith(self.other_source.uri) for expression in expressions), expressions)
        self.assertEqual(set(self.collection.references.values_list('namespace', flat=True)), {'/'})

    @patch('core.common.tasks.export_collection')
    def test_lock_keeps_heads_version_when_the_owner_registry_maps_its_canonical_url_elsewhere(self, _):
        self.set_registry_toggle(True)
        self.add_owner_registry_entry()
        GlobalURLRegistryFactory(url=self.URL, namespace=self.other.uri)
        concept = ConceptFactory(parent=self.other_source, mnemonic='c1')
        old = concept.get_latest_version()
        new = ConceptFactory(parent=self.other_source, mnemonic='c1', versioned_object=concept, version='new')
        old.sources.remove(self.other_source)
        old.sources.add(self.other_source_v1)
        other_v2 = OrganizationSourceFactory(
            organization=self.other, mnemonic='cs', version='v2', canonical_url=self.URL, released=True)
        new.sources.add(other_v2)
        Source.objects.filter(id=self.other_source_v1.id).update(released=True)
        self.collection.expansion_uri = self.expansion.uri
        self.collection.save()
        self.expansion.evaluated_source_versions.add(self.other_source_v1)
        self.collection.add_expressions({'expressions': [concept.uri]}, self.collection.created_by)
        self.assertEqual(list(self.collection.expansion.concepts.all()), [old])
        version = OrganizationCollectionFactory(organization=self.owner, mnemonic='vs', version='v1')

        seed_children_to_new_version('collection', version.id, False, expansion=parameters_from_head(version))  # pylint: disable=no-value-for-parameter

        version.refresh_from_db()
        self.assertEqual(version.expansion.parameters['system-version'], f'{self.other_source.uri}|v1')
        self.assertEqual(list(version.expansion.concepts.all()), [old])
        self.assertEqual(list(version.expansion.evaluated_source_versions.all()), [self.other_source_v1])

    def test_get_system_version_conflicts(self):
        self.set_registry_toggle(True)
        self.add_owner_registry_entry()
        namespace = Expansion.get_system_version_namespace(self.owner.uri)
        self.assertEqual(namespace, self.owner.uri)

        self.assertEqual(Expansion.get_system_version_conflicts(f'{self.URL}|v1', namespace), {})
        self.assertEqual(
            Expansion.get_system_version_conflicts(f'{self.URL}|v1, {self.source_v1.uri}', namespace), {})
        self.assertEqual(
            Expansion.get_system_version_conflicts(f'{self.URL}|v1,{self.URL}|v2', namespace),
            {self.source.uri: [f'{self.URL}|v1', f'{self.URL}|v2']})
        self.assertEqual(
            Expansion.get_system_version_conflicts(f'{self.URL}|v1,https://unknown.org|v1', namespace), {})

        self.set_registry_toggle(False)
        self.assertIsNone(Expansion.get_system_version_namespace(self.owner.uri))


class CollectionHeadExportKeyTest(OCLTestCase):
    """A HEAD export is served while a file with its key (last_child_update) exists, so a removal must move the key"""
    def setUp(self):
        super().setUp()
        self.collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = expansion.uri
        self.collection.save()
        self.source = OrganizationSourceFactory()
        self.older = ConceptFactory(parent=self.source)
        self.newer = ConceptFactory(parent=self.source)
        self.collection.add_expressions(
            {'expressions': [self.older.uri, self.newer.uri]}, self.collection.created_by)
        self.later = self.collection.last_child_update + datetime.timedelta(minutes=1)

    def get_head(self):
        return Collection.objects.get(id=self.collection.id)

    def get_older_member(self):
        return self.get_head().expansion.concepts.get(versioned_object_id=self.older.id)

    def later_clock(self):
        return patch('core.common.models.timezone', **{'now.return_value': self.later})

    @patch('core.common.models.get_export_service')
    def test_removing_a_member_that_isnt_the_newest_stops_serving_the_head_export(self, export_service_mock):
        head = self.get_head()
        stale_key = head.version_export_path
        export_service_mock.return_value.exists.side_effect = lambda key: key == stale_key
        self.assertTrue(head.has_export())

        with self.later_clock(), self.captureOnCommitCallbacks(execute=True):
            head.delete_references([self.older.uri])

        head = self.get_head()
        self.assertEqual(
            list(head.expansion.concepts.values_list('versioned_object_id', flat=True)), [self.newer.id])
        self.assertEqual(head.last_child_update, self.later)
        self.assertNotEqual(head.version_export_path, stale_key)
        self.assertFalse(head.has_export())

    def test_removing_a_reference_without_members_moves_the_key(self):
        self.collection.add_expressions(
            {'expressions': [f'{self.source.uri}concepts/unknown/']}, self.collection.created_by)
        head = self.get_head()
        stale_key = head.version_export_path

        with self.later_clock(), self.captureOnCommitCallbacks(execute=True):
            head.delete_references([f'{self.source.uri}concepts/unknown/'])

        self.assertEqual(self.get_head().last_child_update, self.later)
        self.assertNotEqual(self.get_head().version_export_path, stale_key)

    def test_the_instance_that_removed_references_gives_the_new_key(self):
        head = self.get_head()
        stale_key = head.version_export_path

        with self.later_clock(), self.captureOnCommitCallbacks(execute=True):
            head.delete_references([self.older.uri])

        self.assertEqual(head.last_child_update, self.later)
        self.assertEqual(head.version_export_path, self.get_head().version_export_path)
        self.assertNotEqual(head.version_export_path, stale_key)

    @patch('core.common.models.delete_s3_objects')
    def test_deleting_another_repo_s_source_moves_the_key_of_the_collection_listing_its_concepts(self, _):
        with self.later_clock():
            self.source.delete(force=True)
        self.assertEqual(self.get_head().last_child_update, self.later)

    def test_removing_members_from_the_expansion_moves_the_key(self):
        member = self.get_older_member()
        with self.later_clock():
            self.get_head().expansion.concepts.remove(member)
        self.assertEqual(self.get_head().last_child_update, self.later)

    def test_clearing_a_concept_s_expansions_moves_their_collection_s_key(self):
        member = self.get_older_member()
        with self.later_clock():
            member.expansion_set.clear()
        self.assertEqual(self.get_head().last_child_update, self.later)

    def test_hard_deleting_a_member_moves_the_key_of_the_collection_listing_it(self):
        member = self.get_older_member()
        with self.later_clock():
            Concept.objects.filter(id=member.id).delete()
        self.assertEqual(self.get_head().last_child_update, self.later)

    def test_switching_the_expansion_moves_the_key(self):
        head = self.get_head()
        head.expansion_uri = ExpansionFactory(collection_version=head).uri
        with patch('core.collections.models.timezone', **{'now.return_value': self.later}):
            head.save()
        self.assertEqual(self.get_head().last_child_removal_at, self.later)

    def test_switching_the_expansion_with_update_fields_moves_the_key(self):
        head = self.get_head()
        head.expansion_uri = ExpansionFactory(collection_version=head).uri
        with patch('core.collections.models.timezone', **{'now.return_value': self.later}):
            head.save(update_fields=['expansion_uri'])
        self.assertEqual(self.get_head().last_child_removal_at, self.later)

    def test_a_value_set_update_saving_a_version_over_head_keeps_the_key(self):
        """It saves a version instance with HEAD's id and expansion, which is no switch, and carries no mark of HEAD"""
        version = OrganizationCollectionFactory(
            organization=self.collection.organization, mnemonic=self.collection.mnemonic, version='v1')
        version.expansion_uri = ExpansionFactory(collection_version=version).uri
        version.save()
        version = Collection.objects.get(id=version.id)
        head = self.get_head()
        head.mark_own_child_removal()
        marked_at = self.get_head().last_child_removal_at

        version.id, version.version, version.released = head.id, HEAD, False
        version.expansion_uri = head.expansion_uri
        with self.later_clock(), patch('core.collections.models.timezone', **{'now.return_value': self.later}):
            errors = Collection.persist_changes(version, version.created_by, None, keep_private=True)

        self.assertEqual(errors, {})
        self.assertEqual(self.get_head().last_child_removal_at, marked_at)

    def test_a_save_from_an_older_copy_keeps_a_removal_mark(self):
        for update_fields in (None, self.get_head().get_fields_but_access()):
            with self.subTest(update_fields=update_fields):
                older_copy = self.get_head()
                self.get_head().mark_own_child_removal()
                marked_at = self.get_head().last_child_removal_at
                older_copy.name = 'Renamed'

                older_copy.save(update_fields=update_fields)

                head = self.get_head()
                self.assertEqual((head.name, head.last_child_removal_at), ('Renamed', marked_at))

    def test_adding_a_member_older_than_a_removal_moves_the_key(self):
        middle = ConceptFactory(parent=self.source)  # newer than the member left, older than the removal
        with self.later_clock(), self.captureOnCommitCallbacks(execute=True):
            self.get_head().delete_references([self.newer.uri])
        added_at = self.later + datetime.timedelta(minutes=1)

        with patch('core.collections.models.timezone', **{'now.return_value': added_at}):
            self.get_head().add_expressions({'expressions': [middle.uri]}, self.collection.created_by)

        head = self.get_head()
        self.assertIn(middle.id, head.expansion.concepts.values_list('versioned_object_id', flat=True))
        self.assertEqual(head.last_child_update, added_at)

    def test_an_edit_of_an_empty_collection_after_a_removal_moves_the_key(self):
        collection = OrganizationCollectionFactory()
        removed_at = timezone.now() - datetime.timedelta(minutes=5)
        Collection.objects.filter(id=collection.id).update(
            last_child_removal_at=removed_at, updated_at=removed_at + datetime.timedelta(minutes=1))

        self.assertEqual(
            Collection.objects.get(id=collection.id).last_child_update, removed_at + datetime.timedelta(minutes=1))


class ExpansionPinsTest(OCLTestCase):
    def test_wildcard_picks_read_no_reference_without_fhir_s_rules(self):
        expansion = ExpansionFactory(
            collection_version=OrganizationCollectionFactory(), parameters={'force-system-version': 'http://a.org|1'})

        with self.assertNumQueries(0):
            self.assertEqual(
                expansion.get_wildcard_pick_parameters('/orgs/x/', ExpansionEvaluation(fhir_rules=False)),
                ('http://a.org|1', ''))

    def test_an_unresolved_entry_names_its_parameter_only_to_a_reader_who_may_see_it(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        release = OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=source.organization, version='v1', public_access=ACCESS_TYPE_NONE)
        entry = {'url': source.uri, 'namespace': None, 'version': None, 'type': 'reference.system',
                 'parameter': release.uri}
        expansion = ExpansionFactory(
            collection_version=OrganizationCollectionFactory(), unresolved_repo_versions=[entry],
            parameters={'system-version': release.uri})

        self.assertEqual(expansion.get_unresolved_repo_versions_for(UserProfileFactory()), [
            {key: value for key, value in entry.items() if key != 'parameter'}])
        self.assertEqual(
            expansion.get_unresolved_repo_versions_for(UserProfile.objects.get(username='ocladmin')), [entry])

    def test_a_rebuild_keeps_the_value_set_version_default_valueset_version_gives_without_fhir_s_rules(self):
        value_set = OrganizationCollectionFactory(canonical_url='http://a.org/vs')
        releases = [
            OrganizationCollectionFactory(
                mnemonic=value_set.mnemonic, organization=value_set.organization, version=version, released=True,
                canonical_url='http://a.org/vs')
            for version in ('1.0', '2.0')]
        collection = OrganizationCollectionFactory(organization=value_set.organization)
        CollectionReference(collection=collection, expression='http://a.org/vs', valueset=['http://a.org/vs']).save()
        expansion = ExpansionFactory(
            collection_version=collection, parameters={'default-valueset-version': 'http://a.org/vs|1.0'})

        kept = expansion.get_repo_version_ids_a_rebuild_keeps(ExpansionEvaluation(fhir_rules=False))

        self.assertIn(releases[0].id, kept['evaluated_collection_versions'])
        self.assertNotIn(releases[1].id, kept['evaluated_collection_versions'])

    @patch('core.common.tasks.export_collection')
    def test_an_expansion_made_on_a_version_writes_only_its_default(self, _):
        head = OrganizationCollectionFactory()
        version = OrganizationCollectionFactory(
            organization=head.organization, mnemonic=head.mnemonic, version='v1', autoexpand=False)
        Collection.objects.filter(id=version.id).update(name='edited meanwhile')

        version.cascade_children_to_expansion(expansion_data={'mnemonic': 'e1', 'parameters': {}}, index=False)

        version.refresh_from_db()
        self.assertEqual(version.name, 'edited meanwhile')
        self.assertEqual(version.expansion_uri, version.uri + 'expansions/e1/')


class ExpansionDeleteConcurrencyTest(OCLAPITransactionTestCase):
    """A member joining an expansion while it's deleted, on separate connections. One test per class, as a transaction
    test's flush removes the fixtures."""

    @patch('core.common.models.batch_index_resources')
    def test_a_member_joining_after_the_delete_reads_members_fails_to_join(self, batch_index_resources_mock):  # pylint: disable=too-many-locals
        source = OrganizationSourceFactory()
        member, joining = ConceptFactory(parent=source), ConceptFactory(parent=source)
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        expansion.concepts.add(member)
        head = Collection.head
        members_read, delete_may_go_on = threading.Event(), threading.Event()
        errors = {}

        def head_once_members_are_read(version):  # read by Expansion.delete between its members and its delete
            members_read.set()
            delete_may_go_on.wait(30)
            return head.fget(version)

        def delete():
            try:
                Expansion.objects.get(id=expansion.id).delete()
            finally:
                connection.close()

        def join():
            try:
                with transaction.atomic():
                    Expansion.concepts.through.objects.create(expansion_id=expansion.id, concept_id=joining.id)
            except IntegrityError as ex:
                errors['join'] = ex
            finally:
                connection.close()

        with patch.object(Collection, 'head', property(head_once_members_are_read)):
            deleting = threading.Thread(target=delete, daemon=True)
            deleting.start()
            self.assertTrue(members_read.wait(30))
            joining_thread = threading.Thread(target=join, daemon=True)
            joining_thread.start()
            joining_thread.join(timeout=1)
            self.assertTrue(joining_thread.is_alive())  # it can't commit while the delete holds the expansion's row
            delete_may_go_on.set()
            for thread in (deleting, joining_thread):
                thread.join(timeout=30)
            self.assertFalse(deleting.is_alive() or joining_thread.is_alive())

        self.assertFalse(Expansion.objects.filter(id=expansion.id).exists())
        self.assertIsInstance(errors.get('join'), IntegrityError)  # its expansion is gone by then
        self.assertFalse(Expansion.concepts.through.objects.filter(concept_id=joining.id).exists())
        batch_index_resources_mock.assert_called_once_with('concept', {'id__in': [member.id]})


class UserDeleteConcurrencyTest(OCLAPITransactionTestCase):
    """A member joining one of a user's expansions while the user is hard deleted, on separate connections"""

    @patch('core.common.models.batch_index_resources')
    def test_a_member_joining_after_the_user_delete_reads_members_fails_to_join(self, batch_index_resources_mock):  # pylint: disable=too-many-locals
        member, joining = ConceptFactory(), ConceptFactory()  # another owner's
        user = UserProfileFactory()
        expansion = ExpansionFactory(collection_version=UserCollectionFactory(user=user))
        expansion.concepts.add(member)
        model_delete = models.Model.delete
        members_read, delete_may_go_on = threading.Event(), threading.Event()
        errors = {}

        def delete_once_members_are_read(instance, *args, **kwargs):  # the cascade, after UserProfile.delete's read
            if isinstance(instance, UserProfile):
                members_read.set()
                delete_may_go_on.wait(30)
            return model_delete(instance, *args, **kwargs)

        def delete():
            try:
                UserProfile.objects.get(id=user.id).delete()
            finally:
                connection.close()

        def join():
            try:
                with transaction.atomic():
                    Expansion.concepts.through.objects.create(expansion_id=expansion.id, concept_id=joining.id)
            except IntegrityError as ex:
                errors['join'] = ex
            finally:
                connection.close()

        with patch.object(models.Model, 'delete', delete_once_members_are_read):
            deleting = threading.Thread(target=delete, daemon=True)
            deleting.start()
            self.assertTrue(members_read.wait(30))
            joining_thread = threading.Thread(target=join, daemon=True)
            joining_thread.start()
            joining_thread.join(timeout=1)
            self.assertTrue(joining_thread.is_alive())  # it can't commit while the delete holds the expansion's row
            delete_may_go_on.set()
            for thread in (deleting, joining_thread):
                thread.join(timeout=30)
            self.assertFalse(deleting.is_alive() or joining_thread.is_alive())

        self.assertFalse(UserProfile.objects.filter(id=user.id).exists())
        self.assertIsInstance(errors.get('join'), IntegrityError)  # its expansion is gone by then
        self.assertFalse(Expansion.concepts.through.objects.filter(concept_id=joining.id).exists())
        batch_index_resources_mock.assert_called_once_with('concept', {'id__in': [member.id]})


class ExpansionIndexDuringSoftDeleteTest(OCLAPITransactionTestCase):
    """An expansion's tag write already generated when its soft delete commits, and lands after the delete's reindex"""

    @patch('core.common.models.BatchIndexRun.refresh', Mock())
    @patch('core.common.models.batch_index_resources')
    @patch('core.common.models.BatchIndexRun.bulk')
    def test_a_tag_write_landing_after_the_soft_delete_s_reindex_is_cleaned_up_after_it(
            self, bulk_mock, batch_index_resources_mock):
        concept, mapping = ConceptFactory(), MappingFactory()
        expansion = ExpansionFactory(collection_version=OrganizationCollectionFactory())
        expansion.concepts.add(concept)
        expansion.mappings.add(mapping)
        tags = {}  # (resource, id): the expansion URLs in its search document

        def full_index(args, **_):  # batch_index_resources' task: the documents built from the rows
            resource, filters = args
            model, document = (Concept, ConceptDocument) if resource == 'concept' else (Mapping, MappingDocument)
            for instance in model.objects.filter(**filters):
                tags[(resource, instance.id)] = set(document().prepare(instance)['expansion_url'])

        def write_after_the_delete(doc, actions, _):  # generated while it's active, applied once it's reindexed
            actions = list(actions)
            Expansion.objects.get(id=expansion.id).soft_delete()
            resource = 'concept' if isinstance(doc, ConceptDocument) else 'mapping'
            for action in actions:
                tags.setdefault((resource, action['_id']), set()).update(action['script']['params']['expansion_url'])

        batch_index_resources_mock.name = 'core.common.tasks.batch_index_resources'
        batch_index_resources_mock.apply_async.side_effect = full_index
        bulk_mock.side_effect = write_after_the_delete
        with override_settings(TEST_MODE=False):
            for key, queryset, document in ((('concept', concept.id), expansion.concepts.all(), ConceptDocument),
                                            (('mapping', mapping.id), expansion.mappings.all(), MappingDocument)):
                Expansion.objects.get(id=expansion.id).undelete()
                bulk_mock.reset_mock()
                Expansion.objects.get(id=expansion.id).batch_index(queryset, document)
                bulk_mock.assert_called_once()
                self.assertEqual(tags[key], set(), key)  # the delete's reindex, then the write, then another reindex


class UserDeleteCollectionCreateConcurrencyTest(OCLAPITransactionTestCase):
    """A collection, its expansion and a member made for a user while it's hard deleted, on separate connections"""

    @patch('core.common.models.batch_index_resources')
    def test_a_collection_made_after_the_user_delete_reads_members_fails_to_commit(self, batch_index_resources_mock):  # pylint: disable=too-many-locals
        member, joining = ConceptFactory(), ConceptFactory()  # another owner's
        user = UserProfileFactory()
        ExpansionFactory(collection_version=UserCollectionFactory(user=user)).concepts.add(member)
        model_delete = models.Model.delete
        members_read, delete_may_go_on = threading.Event(), threading.Event()
        errors = {}

        def delete_once_members_are_read(instance, *args, **kwargs):  # the cascade, after UserProfile.delete's read
            if isinstance(instance, UserProfile):
                members_read.set()
                delete_may_go_on.wait(30)
            return model_delete(instance, *args, **kwargs)

        def delete():
            try:
                UserProfile.objects.get(id=user.id).delete()
            finally:
                connection.close()

        def create():
            try:
                with transaction.atomic():
                    expansion = ExpansionFactory(collection_version=UserCollectionFactory(user_id=user.id))
                    Expansion.concepts.through.objects.create(expansion_id=expansion.id, concept_id=joining.id)
            except IntegrityError as ex:
                errors['create'] = ex
            finally:
                connection.close()

        with patch.object(models.Model, 'delete', delete_once_members_are_read):
            deleting = threading.Thread(target=delete, daemon=True)
            deleting.start()
            self.assertTrue(members_read.wait(30))
            creating = threading.Thread(target=create, daemon=True)
            creating.start()
            creating.join(timeout=1)
            self.assertTrue(creating.is_alive())  # it can't commit while the delete holds the user's row
            delete_may_go_on.set()
            for thread in (deleting, creating):
                thread.join(timeout=30)
            self.assertFalse(deleting.is_alive() or creating.is_alive())

        self.assertFalse(UserProfile.objects.filter(id=user.id).exists())
        self.assertIsInstance(errors.get('create'), IntegrityError)  # its user is gone by then
        self.assertFalse(Expansion.concepts.through.objects.filter(concept_id=joining.id).exists())
        batch_index_resources_mock.assert_called_once_with('concept', {'id__in': [member.id]})


class ExpansionIndexDuringUserDeleteTest(OCLAPITransactionTestCase):
    """An expansion's tag write already generated when its user's hard delete takes its collection, and lands after
    the delete's reindex"""

    @patch('core.common.models.BatchIndexRun.refresh', Mock())
    @patch('core.common.models.batch_index_resources')
    @patch('core.common.models.BatchIndexRun.bulk')
    def test_a_tag_write_landing_after_the_user_delete_s_reindex_is_cleaned_up_after_it(
            self, bulk_mock, batch_index_resources_mock):
        concept = ConceptFactory()  # another owner's, which outlives the user
        user = UserProfileFactory()
        expansion = ExpansionFactory(collection_version=UserCollectionFactory(user=user))
        expansion.concepts.add(concept)
        tags = {}  # concept id: the expansion URLs in its search document
        owners = []

        def full_index(args, task_id, **_):  # batch_index_resources' task: the documents built from the rows
            owners.append(Task.objects.get(id=task_id).created_by_id)
            for instance in Concept.objects.filter(**args[1]):
                tags[instance.id] = set(ConceptDocument().prepare(instance)['expansion_url'])

        def write_after_the_delete(_, actions, __):  # generated while it's there, applied once it's reindexed
            actions = list(actions)
            UserProfile.objects.get(id=user.id).delete()
            for action in actions:
                tags.setdefault(action['_id'], set()).update(action['script']['params']['expansion_url'])

        batch_index_resources_mock.name = 'core.common.tasks.batch_index_resources'
        batch_index_resources_mock.apply_async.side_effect = full_index
        bulk_mock.side_effect = write_after_the_delete
        with override_settings(TEST_MODE=False):
            index_expansion_concepts(expansion.id)

        bulk_mock.assert_called_once()
        self.assertFalse(Expansion.objects.filter(id=expansion.id).exists())
        self.assertEqual(tags, {concept.id: set()})  # the delete's reindex, then the write, then another reindex
        self.assertEqual(owners, [SUPER_ADMIN_USER_ID, SUPER_ADMIN_USER_ID])
