import io
import json
import os
import tarfile
import tempfile
import threading
import time
import uuid
from json import JSONDecodeError
from unittest.mock import mock_open
from zipfile import ZipFile

import fakeredis
import responses
from billiard.exceptions import WorkerLostError
from celery.exceptions import Ignore, Retry
from celery.signals import task_failure
from celery.states import FAILURE, PENDING, REVOKED, STARTED, SUCCESS
from celery_once import AlreadyQueued
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection, DatabaseError, OperationalError, transaction
from django.db.models import F
from django.http import QueryDict
from django.test import override_settings, tag
from django.test.utils import CaptureQueriesContext
from elasticsearch.helpers import streaming_bulk
from kombu.transport.redis import Channel as RedisChannel
import ijson
from ijson import JSONError
from mock import patch, Mock, ANY, PropertyMock, call
from ocldev.oclcsvtojsonconverter import OclStandardCsvToJsonConverter
from rest_framework.exceptions import ValidationError

from core.celery import app
from core.collections.models import Collection
from core.collections.tests.factories import OrganizationCollectionFactory
from core.common.constants import OPENMRS_VALIDATION_SCHEMA, DEPRECATED_API_HEADER, ACCESS_TYPE_NONE, \
    BULK_INDEXING_PRIORITY
from core.common.tasks import post_import_update_resource_counts, bulk_import_parts_inline, bulk_import_inline, \
    bulk_import, batch_index_resources, bulk_import_parallel_inline, bulk_import_new, index_concepts_mapped_codes, \
    index_dropped_source_children, try_job_lock, POST_IMPORT_COUNTS_LOCK, POST_IMPORT_COUNTS_REQUEUE_SECONDS, \
    import_finisher, bulk_import_queue, seed_children_to_new_version
from core.common.backends import QueueOnceRedisBackend
from core.common.checksums import ChecksumDiff
from core.common.tests import OCLAPITestCase, OCLTestCase, OCLAPITransactionTestCase
from core.common.utils import decode_string, startswith_temp_version, get_bulk_import_celery_once_lock_key, \
    write_export_file
from core.concepts.documents import ConceptDocument, MappedCodes
from core.concepts.models import Concept, HierarchicalConcepts
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.importers.constants import CONCEPT_IMPORT_ID_MATCHES_MANY, \
    IMPORT_STOPPED_WHILE_PREPARED, IMPORT_TYPE_LINE_TYPE, IMPORT_TYPE_DELETE_LINE, \
    IMPORT_TYPE_OCL_LINES
from core.importers.importer import ImporterSubtask, ImportTask, ImportTaskSummary, Importer, ResourceImporter, \
    ResourceKind
from core.importers.input_parsers import ImportContentParser
from core.importers.constants import IMPORT_TARGET_BUSY, IMPORT_TARGET_BUSY_UNNAMED, IMPORT_TASK_GONE
from core.common.exceptions import ImportRefused
from core.importers.models import BulkImport, BulkImportInline, BulkImportParallelRunner, \
    CREATED, UPDATED, DELETED, PERMISSION_DENIED, UNCHANGED, FAILED, NOT_FOUND, EXISTS, \
    BaseImporter, BaseResourceImporter, OrganizationImporter, SourceImporter, SourceVersionImporter, \
    CollectionImporter, CollectionVersionImporter, ConceptImporter, MappingImporter, ReferenceImporter, ImportIndexer, \
    IsolatedVersionCommit, MappingIdentity, MappingMatcher, DeferredImportIndex
from core.importers.views import csv_file_data_to_input_list, ImportRetrieveDestroyMixin
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.orgs.models import Organization
from core.orgs.tests.factories import OrganizationFactory
from core.sources.constants import AUTO_ID_SEQUENTIAL, AUTO_ID_UUID, ISOLATED_VERSION_CONTENT_FAILED, \
    ISOLATED_VERSION_EXISTS, ISOLATED_VERSION_LINE_INVALID, ISOLATED_VERSION_NO_EDIT_ACCESS, \
    ISOLATED_VERSION_LARGE_DROP, ISOLATED_VERSION_TARGET_MISMATCH, ISOLATED_VERSION_DELETE_LINE, \
    ISOLATED_VERSION_META_INVALID, SEED_FROM_IMPORT_NEEDS_UPDATE
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.toggles.models import Toggle
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE
from core.url_registry.factories import GlobalURLRegistryFactory
from core.tasks.models import Task
from core.tasks.serializers import TaskDetailSerializer, TaskListSerializer
from core.capabilities.constants import IMPORTS_FILE_SIZE_CAPABILITY_ID
from core.capabilities.models import UserCapabilityOverride
from core.capabilities.policy import GroupLimitPolicy
from core.users.constants import PREVIEW_GROUP, PREVIEW_GRANDFATHERED_GROUP
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory


def queued_index_resources(batch_index_resources_mock):
    """The resource of each batch indexing task an import queued, in order."""
    return [call_args[0][0][0] for call_args in batch_index_resources_mock.apply_async.call_args_list]


class BulkImportTest(OCLTestCase):
    @patch('core.importers.models.OclFlexImporter')
    def test_run(self, flex_importer_mock):
        user = UserProfile.objects.get(username='ocladmin')
        import_results = Mock(
            to_json=Mock(return_value='{"all": "200"}'),
            get_detailed_summary=Mock(return_value='summary'),
            display_report=Mock(return_value='report')
        )
        flex_importer_instance_mock = Mock(process=Mock(return_value=None), import_results=import_results)
        flex_importer_mock.return_value = flex_importer_instance_mock
        content = '{"foo": "bar"}\n{"foobar": "foo"}'

        bulk_import_instance = BulkImport(content=content, username='ocladmin', update_if_exists=True)
        bulk_import_instance.run()

        self.assertEqual(bulk_import_instance.result.json, {"all": "200"})
        self.assertEqual(bulk_import_instance.result.detailed_summary, 'summary')
        self.assertEqual(bulk_import_instance.result.report, 'report')

        flex_importer_mock.assert_called_once_with(
            input_list=[{"foo": "bar"}, {"foobar": "foo"}],
            api_url_root=ANY,
            api_token=user.get_token(),
            do_update_if_exists=True
        )
        flex_importer_instance_mock.process.assert_called_once()


class BulkImportInlineTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        # the mapped-codes update of pre-existing concepts is queued to celery, which these tests don't run; a test's
        # own patch of it applies over this one
        patcher = patch('core.importers.models.index_concepts_mapped_codes')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_org_import(self):
        self.assertFalse(Organization.objects.filter(mnemonic='DATIM-MOH-BI-FY19').exists())

        OrganizationFactory(mnemonic='DATIM-MOH-BI-FY19', location='blah')
        self.assertTrue(Organization.objects.filter(mnemonic='DATIM-MOH-BI-FY19').exists())

        data = '{"type": "Organization", "__action": "DELETE", "id": "DATIM-MOH-BI-FY19"}\n' \
               '{"name": "DATIM MOH Burundi", "extras": {"datim_moh_country_code": "BI", "datim_moh_period": "FY19",' \
               ' "datim_moh_object": true}, "location": "Burundi", "public_access": "None", "type": "Organization",' \
               ' "id": "DATIM-MOH-BI-FY19"}'
        importer = BulkImportInline(data, 'ocladmin', True)
        importer.run()

        self.assertTrue(Organization.objects.filter(mnemonic='DATIM-MOH-BI-FY19').exists())
        self.assertEqual(importer.processed, 2)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(len(importer.deleted), 1)
        self.assertTrue(importer.elapsed_seconds > 0)

        data = {
            "name": "DATIM MOH Burundi", "extras": {
                "datim_moh_country_code": "BI", "datim_moh_period": "FY19", "datim_moh_object": True
            }, "location": "Burundi", "public_access": "None", "type": "Organization", "id": "DATIM-MOH-BI-FY19"
        }
        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.deleted), 0)
        self.assertEqual(len(importer.exists), 1)
        self.assertEqual(importer.exists[0], data)
        self.assertTrue(importer.elapsed_seconds > 0)

        data = {"type": "Organization", "__action": "DELETE", "id": "FOOBAR"}
        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.deleted), 0)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.not_found), 1)
        self.assertEqual(importer.not_found[0], data)
        self.assertTrue(importer.elapsed_seconds > 0)

    def test_source_import_success(self):
        OrganizationFactory(mnemonic='DemoOrg')
        self.assertFalse(Source.objects.filter(mnemonic='DemoSource').exists())

        data = {
            "type": "Source", "id": "DemoSource", "short_code": "DemoSource", "name": "OCL Demo Source",
            "full_name": "OCL Demo Source", "owner_type": "Organization", "owner": "DemoOrg",
            "description": "Source used for demo purposes", "default_locale": "en", "source_type": "Dictionary",
            "public_access": "View", "supported_locales": "en", "custom_validation_schema": "None"
        }
        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertTrue(Source.objects.filter(mnemonic='DemoSource', version='HEAD').exists())
        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.created[0], data)
        self.assertTrue(importer.elapsed_seconds > 0)

    def test_source_import_failed(self):
        self.assertFalse(Source.objects.filter(mnemonic='DemoSource').exists())

        data = {
            "type": "Source", "id": "DemoSource", "short_code": "DemoSource", "name": "OCL Demo Source",
            "full_name": "OCL Demo Source", "owner_type": "Organization", "owner": "DemoOrg",
            "description": "Source used for demo purposes", "default_locale": "en", "source_type": "Dictionary",
            "public_access": "View", "supported_locales": "en", "custom_validation_schema": "None"
        }
        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertFalse(Source.objects.filter(mnemonic='DemoSource').exists())
        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.failed), 1)
        self.assertEqual(importer.failed[0], {**data, 'errors': {'parent': 'Parent resource cannot be None.'}})
        self.assertTrue(importer.elapsed_seconds > 0)

    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    def test_source_and_version_import(self):
        OrganizationFactory(mnemonic='DemoOrg')
        self.assertFalse(Source.objects.filter(mnemonic='DemoSource').exists())

        data = '{"type": "Source", "id": "DemoSource", "short_code": "DemoSource", "name": "OCL Demo Source", ' \
               '"full_name": "OCL Demo Source", "owner_type": "Organization", "owner": "DemoOrg", "description": ' \
               '"Source used for demo purposes", "default_locale": "en", "source_type": "Dictionary", ' \
               '"public_access": "View", "supported_locales": "en", "custom_validation_schema": "None"}\n' \
               '{"type": "Source Version", "id": "initial", "source": "DemoSource", "description": "Initial empty ' \
               'repository version", "released": true, "owner": "DemoOrg", "owner_type": "Organization"} '

        importer = BulkImportInline(data, 'ocladmin', True)
        importer.run()

        self.assertTrue(Source.objects.filter(mnemonic='DemoSource', version='HEAD').exists())
        self.assertTrue(Source.objects.filter(mnemonic='DemoSource', version='initial').exists())
        self.assertEqual(importer.processed, 2)
        self.assertEqual(len(importer.created), 2)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)

    def test_collection_import_success(self):
        OrganizationFactory(mnemonic='PEPFAR')
        self.assertFalse(Collection.objects.filter(mnemonic='MER-R-MOH-Facility-FY19').exists())

        data = {
            "type": "Collection", "id": "MER-R-MOH-Facility-FY19", "name": "MER R: MOH Facility Based FY19",
            "default_locale": "en", "short_code": "MER-R-MOH-Facility-FY19", "external_id": "OBhi1PUW3OL",
            "extras": {
                "Period": "FY19", "Period Description": "COP18 (FY19Q1)",
                "datim_sync_moh_fy19": True, "DHIS2-Dataset-Code": "MER_R_MOH"
            },
            "collection_type": "Code List", "full_name": "MER Results: MOH Facility Based FY19", "owner": "PEPFAR",
            "public_access": "View", "owner_type": "Organization", "supported_locales": "en"
        }
        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertTrue(Collection.objects.filter(mnemonic='MER-R-MOH-Facility-FY19', version='HEAD').exists())
        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.created[0], data)
        self.assertTrue(importer.elapsed_seconds > 0)

    def test_collection_import_failed(self):
        self.assertFalse(Collection.objects.filter(mnemonic='MER-R-MOH-Facility-FY19').exists())

        data = {
            "type": "Collection", "id": "MER-R-MOH-Facility-FY19", "name": "MER R: MOH Facility Based FY19",
            "default_locale": "en", "short_code": "MER-R-MOH-Facility-FY19", "external_id": "OBhi1PUW3OL",
            "extras": {
                "Period": "FY19", "Period Description": "COP18 (FY19Q1)",
                "datim_sync_moh_fy19": True, "DHIS2-Dataset-Code": "MER_R_MOH"
            },
            "collection_type": "Code List", "full_name": "MER Results: MOH Facility Based FY19", "owner": "PEPFAR",
            "public_access": "View", "owner_type": "Organization", "supported_locales": "en"
        }
        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertFalse(Collection.objects.filter(mnemonic='MER-R-MOH-Facility-FY19').exists())
        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.failed), 1)
        self.assertEqual(importer.failed[0], {**data, 'errors': {'parent': 'Parent resource cannot be None.'}})
        self.assertTrue(importer.elapsed_seconds > 0)

    def test_collection_and_version_import(self):
        OrganizationFactory(mnemonic='PEPFAR')
        self.assertFalse(Collection.objects.filter(mnemonic='MER-R-MOH-Facility-FY19').exists())

        data = '{"type": "Collection", "id": "MER-R-MOH-Facility-FY19", "name": "MER R: MOH Facility Based FY19", ' \
               '"default_locale": "en", "short_code": "MER-R-MOH-Facility-FY19", "external_id": "OBhi1PUW3OL", ' \
               '"extras": {"Period": "FY19", "Period Description": "COP18 (FY19Q1)", "datim_sync_moh_fy19": true, ' \
               '"DHIS2-Dataset-Code": "MER_R_MOH"}, "collection_type": "Code List", "full_name": ' \
               '"MER Results: MOH Facility Based FY19", "owner": "PEPFAR", "public_access": "View", ' \
               '"owner_type": "Organization", "supported_locales": "en"}\n' \
               '{"type": "Collection Version", "id": "FY19.v0", ' \
               '"description": "Initial release of FY19 DATIM-MOH definitions", ' \
               '"collection": "MER-R-MOH-Facility-FY19", "released": true, "owner": "PEPFAR", ' \
               '"owner_type": "Organization"}'

        importer = BulkImportInline(data, 'ocladmin', True)
        importer.run()

        self.assertTrue(Collection.objects.filter(mnemonic='MER-R-MOH-Facility-FY19', version='HEAD').exists())
        self.assertTrue(Collection.objects.filter(mnemonic='MER-R-MOH-Facility-FY19', version='FY19.v0').exists())
        self.assertEqual(importer.processed, 2)
        self.assertEqual(len(importer.created), 2)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)

    @patch('core.importers.models.batch_index_resources')
    def test_concept_import(self, batch_index_resources_mock):  # pylint: disable=too-many-statements
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        self.assertFalse(Concept.objects.filter(mnemonic='Food').exists())

        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )

        data = {
            "type": "Concept", "id": "Food", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)

        self.assertEqual(source.concepts_set.count(), 2)
        self.assertEqual(Concept.objects.filter(mnemonic='Food').count(), 2)
        concept = Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first()
        self.assertEqual(concept.versions.count(), 1)
        self.assertTrue(Concept.objects.filter(mnemonic='Food', is_latest_version=True).exists())
        batch_index_resources_mock.apply_async.assert_called_with(
            ('concept', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)
        self.assertEqual(
            Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first().versions.count(), 1
        )
        self.assertTrue(Concept.objects.filter(mnemonic='Food', is_latest_version=True).exists())
        batch_index_resources_mock.apply_async.assert_called_with(
            ('concept', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)
        self.assertEqual(
            sorted(batch_index_resources_mock.apply_async.mock_calls[0][1][0][1]['id__in']),
            sorted([concept.id, concept.get_latest_version().id])
        )
        self.assertFalse(Concept.objects.filter(mnemonic='Food', _index=False).exists())

        data = {
            "type": "Concept", "id": "Food", "concept_class": "Root",
            "datatype": "Rule", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)
        self.assertEqual(source.concepts_set.count(), 3)
        concept = Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first()
        self.assertEqual(concept.versions.count(), 2)
        self.assertTrue(Concept.objects.filter(mnemonic='Food', is_latest_version=True, datatype='Rule').exists())
        batch_index_resources_mock.apply_async.assert_called_with(
            ('concept', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)
        self.assertEqual(
            sorted(batch_index_resources_mock.apply_async.mock_calls[1][1][0][1]['id__in']),
            sorted([concept.id, concept.get_latest_version().prev_version.id, concept.get_latest_version().id])
        )
        # including the version this update superseded, which unmark_latest_version saved with _index=False
        self.assertFalse(Concept.objects.filter(mnemonic='Food', _index=False).exists())

        data = {
            "type": "Concept", "id": "Food", "concept_class": "Root",
            "datatype": "Foo", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "TRUE", "name_type": "Fully Specified"}],
            "descriptions": [
                {"description": "Food description", "locale": "en", "locale_preferred": "TRUE"}
            ],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)
        self.assertEqual(source.concepts_set.count(), 4)
        concept = Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first()
        self.assertEqual(concept.versions.count(), 3)
        latest = concept.get_latest_version()
        self.assertTrue(Concept.objects.filter(mnemonic='Food', is_latest_version=True, datatype='Foo').exists())
        self.assertTrue(latest.names.filter(name='Food', locale_preferred=True).exists())
        self.assertTrue(latest.descriptions.filter(name='Food description', locale_preferred=True).exists())
        batch_index_resources_mock.apply_async.assert_called_with(
            ('concept', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)
        self.assertEqual(
            sorted(batch_index_resources_mock.apply_async.mock_calls[2][1][0][1]['id__in']),
            sorted([concept.id, concept.get_latest_version().prev_version.id, concept.get_latest_version().id])
        )

        data = {
            "type": "Concept", "id": "NotFood", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "NotFood", "locale": "en", "locale_preferred": "TRUE", "name_type": "Fully Specified"}],
            "descriptions": [
                {"description": "NotFood description", "locale": "en", "locale_preferred": "TRUE"}
            ],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)
        self.assertEqual(source.concepts_set.count(), 6)
        concept = Concept.objects.filter(mnemonic='NotFood', id=F('versioned_object_id')).first()
        self.assertEqual(concept.versions.count(), 1)
        self.assertTrue(concept.names.filter(name='NotFood', locale_preferred=True).exists())
        self.assertTrue(concept.descriptions.filter(name='NotFood description', locale_preferred=True).exists())
        batch_index_resources_mock.apply_async.assert_called_with(
            ('concept', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)
        self.assertEqual(
            sorted(batch_index_resources_mock.apply_async.mock_calls[3][1][0][1]['id__in']),
            sorted([concept.id, concept.get_latest_version().id])
        )

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_concept_import_reports_list_style_persist_new_validation_error(self):
        """A persist_new ValidationError without a message_dict must be included in the failed row."""
        OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )
        data = {
            "type": "Concept", "id": "ValidationProbe", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [
                {"name": "ValidationProbe", "locale": "en", "locale_preferred": "TRUE",
                 "name_type": "Fully Specified"}
            ],
            "descriptions": [],
        }

        with patch.object(Concept, 'full_clean', side_effect=DjangoValidationError('validation boom')):
            importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
            importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.failed), 1)
        self.assertEqual(importer.failed[0]['errors'], {'__all__': ['validation boom']})

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_concept_import_with_nested_mapping_to_concept_code(self):
        """A Concept line's nested mappings must survive the importer's field allowlist (ocl_issues#2683)."""
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )
        ConceptFactory(parent=source, mnemonic='Food')

        data = {
            "type": "Concept", "id": "Papaya", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Papaya", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
            "mappings": [{
                "map_type": "Same As", "to_source_url": "/orgs/DemoOrg/sources/DemoSource/",
                "to_concept_code": "Food"
            }],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        papaya = Concept.objects.filter(mnemonic='Papaya', id=F('versioned_object_id')).first()
        self.assertIsNotNone(papaya)
        mapping = Mapping.objects.filter(parent=source, id=F('versioned_object_id')).first()
        self.assertIsNotNone(mapping)
        self.assertEqual(mapping.map_type, 'Same As')
        self.assertEqual(mapping.from_concept_id, papaya.id)
        self.assertEqual(mapping.to_concept_code, 'Food')

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_concept_import_with_nested_mapping_parent_concept_sentinel(self):
        """An id-less concept line can self-map via to_concept: __parent_concept (ocl_issues#2683)."""
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )

        data = {
            "type": "Concept", "concept_class": "Diagnosis",
            "datatype": "N/A", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{
                "name": "Nested mapping probe", "locale": "en", "locale_preferred": "True",
                "name_type": "Fully Specified"
            }],
            "mappings": [{
                "map_type": "Same As", "to_source_url": "/orgs/DemoOrg/sources/DemoSource/",
                "to_concept": "__parent_concept"
            }],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        concept = source.concepts_set.filter(id=F('versioned_object_id')).first()
        self.assertIsNotNone(concept)
        mapping = Mapping.objects.filter(parent=source, id=F('versioned_object_id')).first()
        self.assertIsNotNone(mapping)
        self.assertEqual(mapping.map_type, 'Same As')
        self.assertEqual(mapping.from_concept_id, concept.id)
        self.assertEqual(mapping.to_concept_id, concept.id)

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_concept_import_update_with_nested_mappings(self):
        """Nested mappings must also apply when update_if_exists=true versions an existing concept."""
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )
        ConceptFactory(parent=source, mnemonic='Food')

        data = {
            "type": "Concept", "id": "Papaya", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Papaya", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
        }
        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(Mapping.objects.filter(parent=source).count(), 0)

        update_data = {
            "type": "Concept", "id": "Papaya", "concept_class": "Root",
            "datatype": "Rule", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Papaya", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
            "mappings": [{
                "map_type": "Same As", "to_source_url": "/orgs/DemoOrg/sources/DemoSource/",
                "to_concept_code": "Food"
            }],
        }
        importer = BulkImportInline(json.dumps(update_data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(importer.failed, [])
        mapping = Mapping.objects.filter(parent=source, id=F('versioned_object_id')).first()
        self.assertIsNotNone(mapping)
        self.assertEqual(mapping.to_concept_code, 'Food')

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_concept_import_nested_mappings_take_only_their_own_fields(self):
        """What picks a row isn't taken from the line: a concept's nested mapping is always a new one."""
        user = UserProfileFactory()
        source = UserSourceFactory(user=user, mnemonic='DemoSource', version='HEAD')
        target = ConceptFactory(parent=source, mnemonic='Food')
        other_mapping = MappingFactory().versioned_object
        self.assertFalse(other_mapping.parent.has_edit_access(user))
        rows = Mapping.objects.filter(versioned_object_id=other_mapping.id).order_by('id')
        other_rows = list(rows.values())
        self.assertEqual(len(other_rows), 2)
        line = {
            "type": "Concept", "id": "Papaya", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": user.username, "owner_type": "User",
            "names": [{"name": "Papaya", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
        }
        fields = {
            'pk': other_mapping.id, 'versioned_object_id': other_mapping.id, 'parent_id': other_mapping.parent_id}

        for is_update, map_type in ((False, 'Same As'), (True, 'Broader Than')):
            for nested, is_valid in (({'to_concept_url': target.uri}, False),  # no map type
                                     ({'to_concept_url': target.uri, 'map_type': map_type}, True)):
                with self.subTest(is_update=is_update, is_valid=is_valid):
                    importer = BulkImportInline(
                        json.dumps({
                            **line, 'datatype': 'Rule' if is_update else 'None', 'mappings': [{**nested, **fields}]}),
                        user.username, True)
                    importer.run()

                    self.assertEqual(len(importer.failed), 0 if is_valid else 1)
                    self.assertEqual(len(importer.updated if is_update else importer.created), 1 if is_valid else 0)
                    self.assertEqual(list(rows.values()), other_rows)
                    made = source.mappings_set.filter(id=F('versioned_object_id'), map_type=map_type)
                    self.assertEqual(made.count(), 1 if is_valid else 0)

    def test_concept_import_with_failing_nested_mapping_is_not_silent(self):
        """A nested mapping that fails validation must fail the concept line, not report a silent success."""
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )
        ConceptFactory(parent=source, mnemonic='Food')

        data = {
            "type": "Concept", "id": "Papaya", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Papaya", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
            "mappings": [{
                "to_source_url": "/orgs/DemoOrg/sources/DemoSource/", "to_concept_code": "Food"
            }],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.failed), 1)
        self.assertIn('mappings', importer.failed[0]['errors'])
        self.assertFalse(Concept.objects.filter(mnemonic='Papaya').exists())
        self.assertEqual(Mapping.objects.filter(parent=source).count(), 0)

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_concept_import_processes_hierarchy_for_inline_import(self):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='DemoOrg'), mnemonic='DemoSource', version='HEAD'
        )
        parent_concept = ConceptFactory(parent=source, mnemonic='Parent')
        data = {
            "type": "Concept", "id": "Child", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Child", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
            "parent_concept_urls": [parent_concept.uri],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        child_concept = Concept.objects.filter(mnemonic='Child', id=F('versioned_object_id')).first()
        self.assertEqual(list(child_concept.parent_concept_urls), [parent_concept.uri])
        parent_concept.refresh_from_db()
        self.assertEqual(list(parent_concept.child_concept_urls), [child_concept.uri])

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_concept_import_processes_hierarchy_for_auto_id_when_skip_hierarchy_tasks(self):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='DemoOrg'), mnemonic='DemoSource', version='HEAD',
            autoid_concept_mnemonic=AUTO_ID_SEQUENTIAL
        )
        parent_concept = ConceptFactory(parent=source, mnemonic='Parent')
        data = {
            "type": "Concept", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Child", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
            "parent_concept_urls": [parent_concept.uri],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True, skip_hierarchy_tasks=True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        child_concept = Concept.objects.filter(parent=source, mnemonic='1', id=F('versioned_object_id')).first()
        self.assertEqual(list(child_concept.parent_concept_urls), [parent_concept.uri])
        parent_concept.refresh_from_db()
        self.assertEqual(list(parent_concept.child_concept_urls), [child_concept.uri])

    @patch('core.importers.models.batch_index_resources')
    def test_concept_import_with_extras_update(self, batch_index_resources_mock):  # pylint: disable=too-many-statements
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        self.assertFalse(Concept.objects.filter(mnemonic='Food').exists())

        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )

        data = {
            "type": "Concept", "id": "Food", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [], 'extras': {'foo': 'bar'}
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)

        self.assertEqual(source.concepts_set.count(), 2)
        self.assertEqual(Concept.objects.filter(mnemonic='Food').count(), 2)
        concept = Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first()
        self.assertEqual(concept.versions.count(), 1)
        self.assertEqual(concept.extras, {'foo': 'bar'})
        self.assertEqual(concept.get_latest_version().extras, {'foo': 'bar'})
        self.assertTrue(Concept.objects.filter(mnemonic='Food', is_latest_version=True).exists())
        batch_index_resources_mock.apply_async.assert_called_once_with(
            ('concept', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)
        self.assertEqual(
            Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first().versions.count(), 1
        )
        self.assertTrue(Concept.objects.filter(mnemonic='Food', is_latest_version=True).exists())

        data = {
            "type": "Concept", "id": "Food", "concept_class": "Root",
            "datatype": "Rule", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": []
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)
        self.assertEqual(source.concepts_set.count(), 3)
        concept = Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first()
        self.assertEqual(concept.versions.count(), 2)
        self.assertEqual(concept.extras, {'foo': 'bar'})
        self.assertEqual(concept.get_latest_version().extras, {'foo': 'bar'})
        self.assertTrue(Concept.objects.filter(mnemonic='Food', is_latest_version=True, datatype='Rule').exists())
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'concept'])

        data = {
            "type": "Concept", "id": "Food", "concept_class": "Root",
            "datatype": "Foo", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [], 'extras': {}
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)
        self.assertEqual(source.concepts_set.count(), 4)
        concept = Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first()
        self.assertEqual(concept.versions.count(), 3)
        self.assertEqual(concept.extras, {})
        self.assertEqual(concept.get_latest_version().extras, {})
        self.assertEqual(concept.get_latest_version().prev_version.extras, {'foo': 'bar'})
        self.assertTrue(Concept.objects.filter(mnemonic='Food', is_latest_version=True, datatype='Foo').exists())
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept'] * 3)

        data = {
            "type": "Concept", "id": "Food", "concept_class": "Root",
            "datatype": "Foo", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [], 'extras': {'foo': 'bar'}
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)
        self.assertEqual(source.concepts_set.count(), 5)
        concept = Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first()
        self.assertEqual(concept.versions.count(), 4)
        self.assertEqual(concept.extras, {'foo': 'bar'})
        self.assertEqual(concept.get_latest_version().extras, {'foo': 'bar'})
        self.assertEqual(concept.get_latest_version().prev_version.extras, {})
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept'] * 4)

        data = {
            "type": "Concept", "id": "Food", "concept_class": "Root",
            "datatype": "Foo", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": []
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.unchanged), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)
        self.assertEqual(source.concepts_set.count(), 5)
        concept = Concept.objects.filter(mnemonic='Food', id=F('versioned_object_id')).first()
        self.assertEqual(concept.versions.count(), 4)
        self.assertEqual(concept.extras, {'foo': 'bar'})
        self.assertEqual(concept.get_latest_version().extras, {'foo': 'bar'})
        self.assertEqual(concept.get_latest_version().prev_version.extras, {})
        self.assertTrue(Concept.objects.filter(mnemonic='Food', is_latest_version=True, datatype='Foo').exists())
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept'] * 4)  # nothing to index

    @patch('core.importers.models.batch_index_resources')
    def test_concept_import_with_auto_assignment_mnemonic(self, batch_index_resources_mock):
        self.assertFalse(Concept.objects.filter(mnemonic='Food').exists())

        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD',
            autoid_concept_mnemonic=AUTO_ID_UUID
        )

        data = {
            "type": "Concept", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)

        self.assertEqual(source.concepts_set.count(), 2)
        concept = source.concepts_set.filter(id=F('versioned_object_id')).first()

        self.assertEqual(len(concept.mnemonic), 36)
        self.assertEqual(
            concept.versions.count(), 1
        )
        self.assertTrue(Concept.objects.filter(mnemonic=concept.mnemonic, is_latest_version=True).exists())

        data = {
            "type": "Concept", "id": concept.mnemonic, "concept_class": "Root",
            "datatype": "Rule", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)

        self.assertEqual(
            Concept.objects.filter(mnemonic=concept.mnemonic, id=F('versioned_object_id')).first().versions.count(), 2
        )
        self.assertTrue(
            Concept.objects.filter(mnemonic=concept.mnemonic, is_latest_version=True, datatype='Rule').exists())
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'concept'])

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_concept_import_without_id(self):
        """An id-less concept line is left to Concept.persist_new (same as mappings) and must not fail the import."""
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )

        def concept_data(mnemonic):
            data = {
                "type": "Concept", "concept_class": "Root",
                "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
                "names": [{
                    "name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"
                }],
                "descriptions": [],
            }
            if mnemonic is not None:
                data['id'] = mnemonic
            return data

        good_line = concept_data('Food')
        no_id_line = concept_data(None)
        blank_id_line = concept_data('')
        another_good_line = concept_data('Drink')

        importer = BulkImportInline(
            '\n'.join(json.dumps(data) for data in [good_line, no_id_line, blank_id_line, another_good_line]),
            'ocladmin', True
        )
        importer.run()

        self.assertEqual(importer.processed, 4)
        self.assertEqual(importer.created, [good_line, no_id_line, blank_id_line, another_good_line])
        self.assertEqual(importer.failed, [])
        self.assertEqual(importer.invalid, [])

        mnemonics = list(source.concepts_set.filter(id=F('versioned_object_id')).values_list('mnemonic', flat=True))
        self.assertEqual(len(mnemonics), 4)
        self.assertTrue({'Food', 'Drink'}.issubset(set(mnemonics)))
        # the source assigns no mnemonics, so Concept.persist_new falls back to the concept's own id
        for mnemonic in set(mnemonics) - {'Food', 'Drink'}:
            self.assertTrue(mnemonic.isdigit())
            self.assertFalse(startswith_temp_version(mnemonic))

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_concept_import_without_id_is_allowed_for_auto_id_source(self):
        """The same id-less line stays valid when the source assigns concept mnemonics itself."""
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD',
            autoid_concept_mnemonic=AUTO_ID_SEQUENTIAL
        )

        data = {
            "type": "Concept", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        self.assertEqual(
            list(source.concepts_set.filter(id=F('versioned_object_id')).values_list('mnemonic', flat=True)), ['1']
        )

    def test_concept_import_permission_denied(self):
        self.assertFalse(Concept.objects.filter(mnemonic='Food').exists())

        org = OrganizationFactory(mnemonic='DemoOrg')
        source = OrganizationSourceFactory(
            organization=org, mnemonic='DemoSource', version='HEAD', public_access='None')
        self.assertFalse(source.public_can_view)

        data = {
            "type": "Concept", "id": "Food", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [],
        }

        random_user = UserProfileFactory(username='random-user')
        self.assertFalse(org.is_member(random_user))

        importer = BulkImportInline(json.dumps(data), 'random-user', True)
        importer.run()

        self.assertEqual(Concept.objects.filter(mnemonic='Food').count(), 0)
        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.permission_denied), 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(importer.permission_denied, [data])

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_mapping_import_without_id(self):
        """Mapping lines carry no "id" in the common case -- the mnemonic is left to Mapping.persist_new.

        This is the behaviour concept lines without an "id" follow too, and chunking must not get in the way of it.
        """
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )
        ConceptFactory(parent=source, mnemonic='Vegetable')
        ConceptFactory(parent=source, mnemonic='Corn')
        ConceptFactory(parent=source, mnemonic='Food')

        def mapping_data(map_type, to_concept):
            return {
                "type": "Mapping", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
                "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
                "to_concept_url": f"/orgs/DemoOrg/sources/DemoSource/concepts/{to_concept}/",
                "map_type": map_type,
            }

        lines = [mapping_data('Has Child', 'Corn'), mapping_data('Same As', 'Food')]

        importer = BulkImportInline('\n'.join(json.dumps(line) for line in lines), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 2)
        self.assertEqual(importer.created, lines)
        self.assertEqual(importer.failed, [])
        self.assertEqual(importer.invalid, [])

        mnemonics = list(
            Mapping.objects.filter(parent=source, id=F('versioned_object_id')).values_list('mnemonic', flat=True))
        self.assertEqual(len(mnemonics), 2)
        # the source assigns no mnemonics, so Mapping.persist_new falls back to the mapping's own id
        for mnemonic in mnemonics:
            self.assertTrue(mnemonic.isdigit())
            self.assertFalse(startswith_temp_version(mnemonic))

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_mapping_import_without_id_for_auto_id_source(self):
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD',
            autoid_mapping_mnemonic=AUTO_ID_SEQUENTIAL
        )
        ConceptFactory(parent=source, mnemonic='Vegetable')
        ConceptFactory(parent=source, mnemonic='Corn')

        data = {
            "type": "Mapping", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
            "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
            "map_type": "Has Child",
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        self.assertEqual(
            list(Mapping.objects.filter(parent=source, id=F('versioned_object_id')).values_list('mnemonic', flat=True)),
            ['1']
        )

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import(self, batch_index_resources_mock):  # pylint: disable=too-many-statements
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        self.assertEqual(Mapping.objects.count(), 0)

        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )
        ConceptFactory(parent=source, mnemonic='Corn')
        ConceptFactory(parent=source, mnemonic='Vegetable')

        data = {
            "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
            "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
            "type": "Mapping", "source": "DemoSource",
            "extras": None, "owner": "DemoOrg", "map_type": "Has Child", "owner_type": "Organization",
            "external_id": None
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(Mapping.objects.filter(map_type='Has Child').count(), 2)
        mapping = Mapping.objects.filter(map_type='Has Child', id=F('versioned_object_id')).first()
        self.assertEqual(mapping.versions.count(), 1)
        self.assertTrue(Mapping.objects.filter(map_type='Has Child', is_latest_version=True).exists())
        batch_index_resources_mock.apply_async.assert_any_call(
            ('mapping', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['mapping'])
        self.assertEqual(
            Mapping.objects.filter(map_type='Has Child', id=F('versioned_object_id')).first().versions.count(), 1
        )
        self.assertTrue(Mapping.objects.filter(map_type='Has Child', is_latest_version=True).exists())
        self.assertEqual(
            sorted(batch_index_resources_mock.apply_async.mock_calls[0][1][0][1]['id__in']),
            sorted([mapping.id, mapping.get_latest_version().id])
        )
        self.assertFalse(Mapping.objects.filter(map_type='Has Child', _index=False).exists())

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)

        data = {
            "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
            "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
            "type": "Mapping", "source": "DemoSource",
            "extras": {"foo": "bar"}, "owner": "DemoOrg", "map_type": "Has Child", "owner_type": "Organization",
            "external_id": None
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        mapping = Mapping.objects.filter(map_type='Has Child', id=F('versioned_object_id')).first()
        self.assertEqual(mapping.versions.count(), 2)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['mapping', 'mapping'])
        self.assertEqual(
            sorted(batch_index_resources_mock.apply_async.mock_calls[1][1][0][1]['id__in']),
            sorted([mapping.id, mapping.get_latest_version().prev_version.id, mapping.get_latest_version().id])
        )
        self.assertFalse(Mapping.objects.filter(map_type='Has Child', _index=False).exists())
        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)
        self.assertFalse(mapping.retired)
        self.assertFalse(mapping.get_latest_version().retired)

        data = {
            "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
            "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
            "type": "Mapping", "source": "DemoSource",
            "extras": {"foo": "bar"}, "owner": "DemoOrg", "map_type": "Has Child", "owner_type": "Organization",
            "external_id": None, "retired": True
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        mapping = Mapping.objects.filter(map_type='Has Child', id=F('versioned_object_id')).first()
        self.assertEqual(mapping.versions.count(), 3)
        self.assertTrue(mapping.retired)
        self.assertTrue(mapping.get_latest_version().retired)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['mapping'] * 3)
        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)

        data = {
            "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
            "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
            "type": "Mapping", "source": "DemoSourceNotExisting",
            "extras": {"foo": "bar"}, "owner": "DemoOrg", "map_type": "Has Child", "owner_type": "Organization",
            "external_id": None, "retired": True
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(mapping.versions.count(), 3)
        self.assertTrue(mapping.retired)
        self.assertTrue(mapping.get_latest_version().retired)
        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.failed), 1)
        self.assertEqual(importer.failed[0]['errors'], {'source': 'Not Found'})
        self.assertTrue(importer.elapsed_seconds > 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['mapping'] * 3)  # nothing to index

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_cache_reuse_correctness(self, batch_index_resources_mock):
        # Several mappings in the same BulkImportInline run sharing the same from/to concepts --
        # mirrors the production case (a mapping chunk resolving concepts that already exist) where
        # the lookup cache introduced for performance should be transparent to correctness: every
        # mapping must resolve to the same from_concept/to_concept regardless of cache hits.
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )
        vegetable = ConceptFactory(parent=source, mnemonic='Vegetable')
        corn = ConceptFactory(parent=source, mnemonic='Corn')
        carrot = ConceptFactory(parent=source, mnemonic='Carrot')

        input_list = [
            {
                "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
                "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
                "type": "Mapping", "source": "DemoSource",
                "owner": "DemoOrg", "map_type": "Has Child", "owner_type": "Organization",
            },
            {
                "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Carrot/",
                "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
                "type": "Mapping", "source": "DemoSource",
                "owner": "DemoOrg", "map_type": "Has Child", "owner_type": "Organization",
            },
            {
                "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
                "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
                "type": "Mapping", "source": "DemoSource",
                "owner": "DemoOrg", "map_type": "Same As", "owner_type": "Organization",
            },
        ]

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=input_list)
        importer.run()

        self.assertEqual(importer.processed, 3)
        self.assertEqual(len(importer.created), 3)
        self.assertEqual(importer.failed, [])

        has_child_corn = Mapping.objects.filter(
            map_type='Has Child', id=F('versioned_object_id'), to_concept_code='Corn'
        ).first()
        has_child_carrot = Mapping.objects.filter(
            map_type='Has Child', id=F('versioned_object_id'), to_concept_code='Carrot'
        ).first()
        same_as_corn = Mapping.objects.filter(
            map_type='Same As', id=F('versioned_object_id'), to_concept_code='Corn'
        ).first()

        self.assertEqual(has_child_corn.from_concept_id, vegetable.id)
        self.assertEqual(has_child_corn.to_concept_id, corn.id)
        self.assertEqual(has_child_carrot.from_concept_id, vegetable.id)
        self.assertEqual(has_child_carrot.to_concept_id, carrot.id)
        self.assertEqual(same_as_corn.from_concept_id, vegetable.id)
        self.assertEqual(same_as_corn.to_concept_id, corn.id)

        # cache was actually exercised and shared across items, not just present and unused
        self.assertEqual(len(importer.cache['source_by_owner']), 1)
        self.assertEqual(len(importer.cache['concept_versioned_id_by_uri']), 3)  # Vegetable, Corn, Carrot
        self.assertEqual(len(importer.cache['concept_by_expr']), 3)

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_cache_stale_after_concept_created_in_same_run(self, batch_index_resources_mock):
        # Documents the invariant called out on BulkImportInline.cache: the lookup cache stores
        # misses too, so if a resource type is created mid-run and an earlier item in the *same* run
        # already cached its absence, a later item referencing it can get a stale miss. This is safe
        # in production because BulkImportParallelRunner only ever puts one resource type per chunk
        # (a mapping chunk never creates the concepts it resolves) -- this test exists so that
        # invariant has an executable tripwire if chunking ever changes to interleave resource types.
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD'
        )
        ConceptFactory(parent=source, mnemonic='Vegetable')

        input_list = [
            {
                "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Sugar/",
                "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
                "type": "Mapping", "source": "DemoSource",
                "owner": "DemoOrg", "map_type": "Has Child", "owner_type": "Organization",
            },
            {
                "id": "Sugar", "type": "Concept", "concept_class": "Misc", "datatype": "None",
                "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
                "names": [
                    {"name": "Sugar", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            },
            {
                "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Sugar/",
                "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
                "type": "Mapping", "source": "DemoSource",
                "owner": "DemoOrg", "map_type": "Same As", "owner_type": "Organization",
            },
        ]

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=input_list)
        importer.run()

        sugar = Concept.objects.filter(mnemonic='Sugar', id=F('versioned_object_id')).first()
        self.assertIsNotNone(sugar)

        same_as_sugar = Mapping.objects.filter(
            map_type='Same As', id=F('versioned_object_id')
        ).first()
        self.assertIsNotNone(same_as_sugar)
        # Known limitation of the invariant above: the third item's lookup hits the stale cached
        # miss from the first item (Sugar didn't exist yet when that mapping resolved it), so the
        # mapping is created without a linked to_concept even though Sugar exists by this point. If
        # this assertion ever starts failing because to_concept_id became non-null, the cache started
        # being invalidated correctly (or chunking changed) -- update this test and the comment on
        # BulkImportInline.cache rather than treating the new behavior as a regression.
        self.assertIsNone(same_as_sugar.to_concept_id)

    @staticmethod
    def external_target_mapping_line(source, **extra):
        """Mapping line with an explicit ID whose target is an external (unresolved) source."""
        return {
            'type': 'Mapping', 'id': 'fixture-map', 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'from_concept_url': source.uri + 'concepts/From/', 'to_source_url': '/orgs/External/sources/Old/',
            'to_concept_code': 'A01', **extra
        }

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_updates_when_to_source_url_changes(self, batch_index_resources_mock):
        """An explicit mapping ID identifies the mapping, so changing its target source versions it (no duplicate)."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='TargetChangeOrg'))
        ConceptFactory(parent=source, mnemonic='From')
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.external_target_mapping_line(source, extras={'keep': 'me'}, external_id='ext-1')]).run()
        mapping = Mapping.objects.get(parent=source, mnemonic='fixture-map', id=F('versioned_object_id'))
        self.assertEqual(mapping.to_source_url, '/orgs/External/sources/Old/')
        self.assertEqual(mapping.versions.count(), 1)

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.external_target_mapping_line(source, to_source_url='/orgs/External/sources/New/')])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.updated), len(importer.failed)), (0, 1, 0))
        self.assertEqual(
            Mapping.objects.filter(parent=source, mnemonic='fixture-map', id=F('versioned_object_id')).count(), 1)
        mapping.refresh_from_db()
        self.assertEqual(mapping.to_source_url, '/orgs/External/sources/New/')
        self.assertEqual(mapping.to_concept_code, 'A01')
        self.assertEqual(mapping.extras, {'keep': 'me'})
        self.assertEqual(mapping.external_id, 'ext-1')
        self.assertEqual(mapping.versions.count(), 2)
        latest_version = mapping.get_latest_version()
        self.assertEqual(latest_version.to_source_url, '/orgs/External/sources/New/')
        self.assertEqual(mapping.versions.exclude(id=latest_version.id).get().to_source_url,
                         '/orgs/External/sources/Old/')

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_repoints_a_resolved_target_to_another_source(self, batch_index_resources_mock):
        """Changing the target to a concept of another repo relinks the mapping instead of failing as a duplicate."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='RepointOrg'), mnemonic='Main')
        other_source = OrganizationSourceFactory(organization=source.organization, mnemonic='Other')
        ConceptFactory(parent=source, mnemonic='From')
        old_target = ConceptFactory(parent=source, mnemonic='Target')
        new_target = ConceptFactory(parent=other_source, mnemonic='Target')
        line = {
            'type': 'Mapping', 'id': 'repoint-map', 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'from_concept_url': source.uri + 'concepts/From/', 'to_concept_url': source.uri + 'concepts/Target/'
        }
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line]).run()
        mapping = Mapping.objects.get(parent=source, mnemonic='repoint-map', id=F('versioned_object_id'))
        self.assertEqual(mapping.to_concept_id, old_target.versioned_object_id)

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            {**line, 'to_concept_url': other_source.uri + 'concepts/Target/'}])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.updated), len(importer.failed)), (0, 1, 0))
        mapping.refresh_from_db()
        self.assertEqual(mapping.to_concept_id, new_target.versioned_object_id)
        self.assertEqual(mapping.to_source_id, other_source.id)
        self.assertEqual(mapping.versions.count(), 2)

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_repoints_a_resolved_target_by_source_url_and_code(
            self, batch_index_resources_mock):
        """A new to_source_url plus to_concept_code must not keep the previously linked target concept."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='RepointCodeOrg'), mnemonic='Main')
        other_source = OrganizationSourceFactory(organization=source.organization, mnemonic='Other')
        ConceptFactory(parent=source, mnemonic='From')
        ConceptFactory(parent=source, mnemonic='Target')
        new_target = ConceptFactory(parent=other_source, mnemonic='Target')
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[{
            'type': 'Mapping', 'id': 'repoint-code-map', 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'from_concept_url': source.uri + 'concepts/From/', 'to_concept_url': source.uri + 'concepts/Target/'
        }]).run()

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[{
            'type': 'Mapping', 'id': 'repoint-code-map', 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'from_concept_url': source.uri + 'concepts/From/', 'to_source_url': other_source.uri,
            'to_concept_code': 'Target'
        }])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.updated), len(importer.failed)), (0, 1, 0))
        mapping = Mapping.objects.get(parent=source, mnemonic='repoint-code-map', id=F('versioned_object_id'))
        self.assertEqual(mapping.to_source_id, other_source.id)
        self.assertEqual(mapping.to_concept_id, new_target.versioned_object_id)

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_in_another_source_is_not_matched(self, batch_index_resources_mock):
        """The ID identifies a mapping only inside its own source: the same ID elsewhere is a new mapping."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='IdScopeOrg'), mnemonic='One')
        other_source = OrganizationSourceFactory(organization=source.organization, mnemonic='Two')
        ConceptFactory(parent=source, mnemonic='From')
        ConceptFactory(parent=other_source, mnemonic='From')
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.external_target_mapping_line(source)]).run()

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.external_target_mapping_line(other_source, to_source_url='/orgs/External/sources/New/')])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.updated), len(importer.failed)), (1, 0, 0))
        self.assertEqual(Mapping.objects.get(
            parent=source, mnemonic='fixture-map', id=F('versioned_object_id')).to_source_url,
            '/orgs/External/sources/Old/')

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_without_update_if_exists_is_left_alone(self, batch_index_resources_mock):
        """Without update_if_exists a mapping the explicit ID finds is left alone, and reported as existing."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='NoUpdateOrg'))
        ConceptFactory(parent=source, mnemonic='From')
        BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[
            self.external_target_mapping_line(source)]).run()

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[
            self.external_target_mapping_line(source, to_source_url='/orgs/External/sources/New/')])
        importer.run()

        self.assertEqual(
            (len(importer.created), len(importer.updated), len(importer.exists), len(importer.failed)), (0, 0, 1, 0))
        self.assertEqual(Mapping.objects.get(
            parent=source, mnemonic='fixture-map', id=F('versioned_object_id')).to_source_url,
            '/orgs/External/sources/Old/')

    @staticmethod
    def concept_line_for(source, mnemonic, **extra):
        return {
            'type': 'Concept', 'id': mnemonic, 'concept_class': 'Misc', 'datatype': 'None',
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'names': [{'name': mnemonic, 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
            **extra
        }

    @patch('core.importers.models.batch_index_resources')
    def test_concept_import_without_update_if_exists_leaves_an_existing_concept_alone(
            self, batch_index_resources_mock):
        """An existing concept isn't versioned, and is reported as existing rather than failed."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='KeepConceptOrg'))
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line_for(source, 'Kept', external_id='before')]).run()

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[
            self.concept_line_for(source, 'Kept', external_id='after')])
        importer.run()

        self.assertEqual(
            (len(importer.created), len(importer.updated), len(importer.exists), len(importer.failed)), (0, 0, 1, 0))
        concept = Concept.objects.get(parent=source, mnemonic='Kept', id=F('versioned_object_id'))
        self.assertEqual(concept.external_id, 'before')
        self.assertEqual(Concept.objects.filter(versioned_object_id=concept.id).count(), 2)  # HEAD, first version

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line_for(source, 'Kept', external_id='after')])
        importer.run()

        self.assertEqual((len(importer.updated), len(importer.exists)), (1, 0))
        concept.refresh_from_db()
        self.assertEqual(concept.external_id, 'after')

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_without_id_or_update_if_exists_leaves_an_existing_mapping_alone(
            self, batch_index_resources_mock):
        """A mapping line without an id that matches an existing mapping adds no second copy."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='KeepMappingOrg'))
        ConceptFactory(parent=source, mnemonic='From')
        line = {**self.external_target_mapping_line(source)}
        line.pop('id')
        BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[line]).run()

        importer = BulkImportInline(
            content=None, username='ocladmin', update_if_exists=False, input_list=[{**line, 'sort_weight': 2}])
        importer.run()

        self.assertEqual(
            (len(importer.created), len(importer.updated), len(importer.exists), len(importer.failed)), (0, 0, 1, 0))
        mappings = Mapping.objects.filter(parent=source, id=F('versioned_object_id'))
        self.assertEqual(mappings.count(), 1)
        self.assertIsNone(mappings.first().sort_weight)

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_without_id_or_update_if_exists_leaves_a_retired_mapping_alone(
            self, batch_index_resources_mock):
        """A retired mapping the line matches is left alone too: no second copy is created."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='KeepRetiredOrg'))
        from_concept = ConceptFactory(parent=source, mnemonic='RetiredFrom')
        to_concept = ConceptFactory(parent=source, mnemonic='RetiredTo')
        MappingFactory(
            parent=source, from_concept=from_concept, to_concept=to_concept, map_type='Same As', retired=True)
        line = {
            'type': 'Mapping', 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'from_concept_url': from_concept.uri, 'to_concept_url': to_concept.uri
        }

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[line])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.exists), len(importer.failed)), (0, 1, 0))
        mappings = Mapping.objects.filter(parent=source, id=F('versioned_object_id'))
        self.assertEqual(mappings.count(), 1)
        self.assertTrue(mappings.first().retired)

    def test_repository_delete_lines_without_update_if_exists_leave_them_alone(self):
        """Organization, source and collection delete lines are reported as existing, and nothing is deleted."""
        org = OrganizationFactory(mnemonic='KeepReposOrg')
        source = OrganizationSourceFactory(organization=org, mnemonic='KeepSource')
        collection = OrganizationCollectionFactory(organization=org, mnemonic='KeepCollection')
        owner = {'owner_type': 'Organization', 'owner': org.mnemonic}

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[
            {'type': 'Source', 'id': source.mnemonic, '__action': 'DELETE', **owner},
            {'type': 'Collection', 'id': collection.mnemonic, '__action': 'DELETE', **owner},
            {'type': 'Organization', 'id': org.mnemonic, '__action': 'DELETE'},
        ])
        importer.run()

        self.assertEqual((len(importer.deleted), len(importer.exists), len(importer.failed)), (0, 3, 0))
        self.assertTrue(Source.objects.filter(id=source.id).exists())
        self.assertTrue(Collection.objects.filter(id=collection.id).exists())
        self.assertTrue(Organization.objects.filter(id=org.id).exists())

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_to_a_source_ocl_does_not_have_matches_only_that_source(self, batch_index_resources_mock):
        """A to_concept_url in another source OCL doesn't have is a different mapping, not one left alone."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='UnresolvedTargetOrg'))
        ConceptFactory(parent=source, mnemonic='From')
        line = {
            'type': 'Mapping', 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'from_concept_url': source.uri + 'concepts/From/', 'to_concept_url': '/orgs/Nowhere/sources/A/concepts/T/'
        }
        other_line = {**line, 'to_concept_url': '/orgs/Nowhere/sources/B/concepts/T/'}
        BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[line]).run()

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[other_line])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.exists), len(importer.failed)), (1, 0, 0))
        mappings = Mapping.objects.filter(parent=source, id=F('versioned_object_id'))
        self.assertEqual(
            sorted(mappings.values_list('to_source_url', flat=True)),
            ['/orgs/Nowhere/sources/A/', '/orgs/Nowhere/sources/B/'])

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[other_line])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.exists)), (0, 1))
        self.assertEqual(mappings.count(), 2)

    @patch('core.importers.models.batch_index_resources')
    def test_seeding_preflight_matches_a_target_code_only_within_its_source(self, batch_index_resources_mock):
        """The preflight tells apart two sources OCL doesn't have, as the import does, counting what a seed drops."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='PreflightTargetOrg'))
        ConceptFactory(parent=source, mnemonic='From')
        line = {
            'type': 'Mapping', 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'from_concept_url': source.uri + 'concepts/From/', 'to_concept_url': '/orgs/Nowhere/sources/A/concepts/T/'
        }
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line]).run()
        mapping = Mapping.objects.get(parent=source, id=F('versioned_object_id'))

        for lines, kept in (
                ([{**line, 'to_concept_url': '/orgs/Nowhere/sources/B/concepts/T/'}], set()),
                ([{**line, 'to_source_url': '/orgs/Nowhere/sources/B/', 'to_concept_code': 'T'}], set()),
                ([line], {mapping.id}),
                ([{**line, 'to_concept_code': 'T'}], {mapping.id}),
        ):
            self.assertEqual(MappingMatcher(source).kept(lines), kept)

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_matches_its_mapping_after_the_target_concept_is_added(self, batch_index_resources_mock):
        """A mapping saved before its target concept existed is the one the line matches once it does: no copy."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        org = OrganizationFactory(mnemonic='LateTargetOrg')
        source = OrganizationSourceFactory(organization=org, mnemonic='From')
        target = OrganizationSourceFactory(organization=org, mnemonic='Target')
        ConceptFactory(parent=source, mnemonic='From')
        line = {
            'type': 'Mapping', 'map_type': 'Same As', 'owner_type': 'Organization', 'owner': org.mnemonic,
            'source': source.mnemonic, 'from_concept_url': source.uri + 'concepts/From/',
            'to_concept_url': target.uri + 'concepts/T/'
        }
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            {**line, 'retired': True}]).run()
        mappings = Mapping.objects.filter(parent=source, id=F('versioned_object_id'))
        self.assertEqual(list(mappings.values_list('to_concept_id', 'retired')), [(None, True)])
        ConceptFactory(parent=target, mnemonic='T')

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[line])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.exists), len(importer.failed)), (0, 1, 0))
        self.assertEqual(list(mappings.values_list('retired', flat=True)), [True])

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.failed)), (0, 0))
        self.assertEqual(mappings.count(), 1)
        self.assertEqual(MappingMatcher(source).kept([line]), {mappings.first().id})

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_by_a_canonical_url_matches_the_mapping_it_saved(self, batch_index_resources_mock):
        """A to_source_url saved as the OCL URL it resolves to still matches the line, retired or not."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        org = OrganizationFactory(mnemonic='CanonicalOrg')
        source = OrganizationSourceFactory(organization=org, mnemonic='From')
        target = OrganizationSourceFactory(
            organization=org, mnemonic='Target', canonical_url='http://example.org/fhir/CodeSystem/target')
        GlobalURLRegistryFactory(url='http://example.org/fhir/CodeSystem/target', namespace=org.uri)
        ConceptFactory(parent=source, mnemonic='From')
        line = {
            'type': 'Mapping', 'map_type': 'Same As', 'owner_type': 'Organization', 'owner': org.mnemonic,
            'source': source.mnemonic, 'from_concept_url': source.uri + 'concepts/From/',
            'to_source_url': 'http://example.org/fhir/CodeSystem/target', 'to_concept_code': 'T1'
        }
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            {**line, 'retired': True}]).run()
        mappings = Mapping.objects.filter(parent=source, id=F('versioned_object_id'))
        self.assertEqual(list(mappings.values_list('to_source_id', 'retired')), [(target.id, True)])

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=[line])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.exists), len(importer.failed)), (0, 1, 0))
        self.assertEqual(list(mappings.values_list('retired', flat=True)), [True])

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.failed)), (0, 0))
        self.assertEqual(mappings.count(), 1)

    @patch('core.importers.models.batch_index_resources')
    def test_delete_lines_without_update_if_exists_leave_existing_content_alone(self, batch_index_resources_mock):
        """A delete line changes nothing that exists when the import isn't told to update; with it, it retires."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='KeepDeleteOrg'))
        ConceptFactory(parent=source, mnemonic='From')
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line_for(source, 'Doomed'), self.external_target_mapping_line(source)]).run()
        delete_lines = [
            {**self.concept_line_for(source, 'Doomed'), '__action': 'DELETE'},
            {**self.external_target_mapping_line(source), '__action': 'DELETE'},
        ]

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=False, input_list=delete_lines)
        importer.run()

        self.assertEqual((len(importer.deleted), len(importer.exists), len(importer.failed)), (0, 2, 0))
        concept = Concept.objects.get(parent=source, mnemonic='Doomed', id=F('versioned_object_id'))
        mapping = Mapping.objects.get(parent=source, mnemonic='fixture-map', id=F('versioned_object_id'))
        self.assertFalse(concept.retired)
        self.assertFalse(mapping.retired)

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=delete_lines)
        importer.run()

        self.assertEqual((len(importer.deleted), len(importer.exists)), (2, 0))
        concept.refresh_from_db()
        mapping.refresh_from_db()
        self.assertTrue(concept.retired)
        self.assertTrue(mapping.retired)

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_relinks_the_target_when_only_its_code_changes(self, batch_index_resources_mock):
        """Same to_source_url, new to_concept_code: the mapping follows the new code, not the previously linked one."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='CodeChangeOrg'))
        ConceptFactory(parent=source, mnemonic='From')
        ConceptFactory(parent=source, mnemonic='CodeA')
        code_b = ConceptFactory(parent=source, mnemonic='CodeB')
        line = {
            'type': 'Mapping', 'id': 'code-map', 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'from_concept_url': source.uri + 'concepts/From/', 'to_source_url': source.uri, 'to_concept_code': 'CodeA'
        }
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line]).run()

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            {**line, 'to_concept_code': 'CodeB'}])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.updated), len(importer.failed)), (0, 1, 0))
        mapping = Mapping.objects.get(parent=source, mnemonic='code-map', id=F('versioned_object_id'))
        self.assertEqual(mapping.to_concept_code, 'CodeB')
        self.assertEqual(mapping.to_concept_id, code_b.versioned_object_id)

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_replaces_the_source_version_of_the_previous_target(
            self, batch_index_resources_mock):
        """A source version recorded for the previous target repo is not carried over to the new one."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='VersionChangeOrg'))
        ConceptFactory(parent=source, mnemonic='From')
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.external_target_mapping_line(source, to_source_url='/orgs/External/sources/Old/v1/')]).run()
        mapping = Mapping.objects.get(parent=source, mnemonic='fixture-map', id=F('versioned_object_id'))
        self.assertEqual((mapping.to_source_url, mapping.to_source_version), ('/orgs/External/sources/Old/', 'v1'))

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.external_target_mapping_line(source, to_source_url='/orgs/External/sources/New/v2/')])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.updated), len(importer.failed)), (0, 1, 0))
        mapping.refresh_from_db()
        self.assertEqual((mapping.to_source_url, mapping.to_source_version), ('/orgs/External/sources/New/', 'v2'))

    @patch('core.importers.models.index_concepts_mapped_codes')
    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_moved_to_another_from_concept_refreshes_the_previous_one(
            self, _, index_concepts_mapped_codes_mock):
        """The concept a mapping moved away from stops advertising it, so its mapped codes are refreshed too."""
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MovedFromOrg'))
        old_from = ConceptFactory(parent=source, mnemonic='OldFrom')
        new_from = ConceptFactory(parent=source, mnemonic='NewFrom')
        ConceptFactory(parent=source, mnemonic='To')
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.mapping_line(source, 'OldFrom', 'To', id='moved-map')]).run()
        index_concepts_mapped_codes_mock.reset_mock()

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.mapping_line(source, 'NewFrom', 'To', id='moved-map')])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.updated), len(importer.failed)), (0, 1, 0))
        mapping = Mapping.objects.get(parent=source, mnemonic='moved-map', id=F('versioned_object_id'))
        self.assertEqual(mapping.from_concept_id, new_from.versioned_object_id)
        self.assertEqual(
            self.queued_mapped_code_ids(index_concepts_mapped_codes_mock) & {
                old_from.versioned_object_id, new_from.versioned_object_id},
            {old_from.versioned_object_id, new_from.versioned_object_id})

    @staticmethod
    def cross_source_mapping(org_mnemonic):
        """
        A mapping in Maps from X in S1 to T/Y, where S1 has no concept X, so a line's from URL doesn't resolve. S2
        exists and has no X either, and S3 doesn't exist.
        """
        org = OrganizationFactory(mnemonic=org_mnemonic)
        maps = OrganizationSourceFactory(organization=org, mnemonic='Maps')
        OrganizationSourceFactory(organization=org, mnemonic='S1')
        OrganizationSourceFactory(organization=org, mnemonic='S2')
        ConceptFactory(parent=OrganizationSourceFactory(organization=org, mnemonic='T'), mnemonic='Y')

        def line(from_source, **extra):
            return {
                'type': 'Mapping', 'map_type': 'Same As', 'owner_type': 'Organization', 'owner': org.mnemonic,
                'source': maps.mnemonic, 'from_concept_url': f'{org.uri}sources/{from_source}/concepts/X/',
                'to_concept_url': f'{org.uri}sources/T/concepts/Y/', **extra
            }

        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line('S1')]).run()
        return Mapping.objects.get(parent=maps, id=F('versioned_object_id')), line

    @staticmethod
    def import_paths():
        """An ordinary inline import's report, and that of one part of a parallel import, as its worker runs it."""
        def inline(lines):
            return BulkImportInline(
                content=None, username='ocladmin', update_if_exists=True, input_list=lines).run()['report']

        def parallel_part(lines):
            return bulk_import_parts_inline(lines, 'ocladmin', True)['report']  # pylint: disable=no-value-for-parameter

        return {'inline': inline, 'parallel': parallel_part}

    @staticmethod
    def register_canonical_url(source, canonical_url):
        Toggle.objects.filter(name=URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE).update(
            dev=True, qa=True, demo=True, staging=True, who_staging=True, production=True)
        Source.objects.filter(id=source.id).update(canonical_url=canonical_url)
        GlobalURLRegistryFactory(url=canonical_url, namespace=source.organization.uri)
        return canonical_url

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_mapping_line_without_id_never_updates_another_sources_mapping_by_code(self):
        for path, run in self.import_paths().items():
            for from_source in ('S2', 'S3'):
                for extra in ({}, {'from_concept_code': 'X'}):
                    with self.subTest(path, from_source=from_source, **extra):
                        mapping, line = self.cross_source_mapping(f'CrossUpdate{path}{from_source}{len(extra)}')
                        versions = Mapping.objects.filter(versioned_object_id=mapping.id).count()

                        report = run([line(from_source, extras={'edited': True}, **extra)])

                        self.assertEqual((report['created'], report['updated'], report['failed']), (1, 0, 0))
                        mapping.refresh_from_db()
                        self.assertEqual((mapping.from_source_url, mapping.extras),
                                         (mapping.parent.organization.uri + 'sources/S1/', {}))
                        self.assertEqual(Mapping.objects.filter(versioned_object_id=mapping.id).count(), versions)

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_mapping_delete_line_without_id_never_retires_another_sources_mapping_by_code(self):
        for path, run in self.import_paths().items():
            with self.subTest(path):
                mapping, line = self.cross_source_mapping(f'CrossDelete{path}')

                reports = [run([{**line(from_source, **extra), '__action': 'DELETE'}])
                           for from_source in ('S2', 'S3') for extra in ({}, {'from_concept_code': 'X'})]

                self.assertEqual([(report['deleted'], report['not_found']) for report in reports], [(0, 1)] * 4)
                mapping.refresh_from_db()
                self.assertFalse(mapping.retired)

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_mapping_line_without_id_still_matches_its_own_sources_mapping_by_code(self):
        for path, run in self.import_paths().items():
            with self.subTest(path):
                mapping, line = self.cross_source_mapping(f'CrossSame{path}')

                reports = [run([line('S1', extras={'edit': 1})]),
                           run([line('S1', extras={'edit': 2}, from_concept_code='X')]),
                           run([{**line('S1', from_concept_code='X'), '__action': 'DELETE'}])]

                self.assertEqual([(report['updated'], report['deleted']) for report in reports],
                                 [(1, 0), (1, 0), (0, 1)])
                mapping.refresh_from_db()
                self.assertEqual((mapping.extras, mapping.retired), ({'edit': 2}, True))

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_mapping_line_without_id_through_a_canonical_url_matches_the_source_it_resolves_to(self):
        """The mapping is saved linked to S1 under S1's own URL, so a line naming S1's canonical URL still finds it."""
        for path, run in self.import_paths().items():
            with self.subTest(path):
                mapping, line = self.cross_source_mapping(f'CrossCanonical{path}')
                canonical_url = self.register_canonical_url(
                    Source.objects.get(organization=mapping.parent.organization, mnemonic='S1', version='HEAD'),
                    f'https://s1-{path}.example.test/')
                canonical_line = {**line('S1'), 'from_concept_url': canonical_url + 'concepts/X/'}

                self.assertEqual(MappingMatcher(mapping.parent).kept([canonical_line]), {mapping.id})
                reports = [run([{**canonical_line, 'extras': {'edit': 1}}]),
                           run([{**canonical_line, 'extras': {'edit': 2}, 'from_concept_code': 'X'}]),
                           run([{**canonical_line, '__action': 'DELETE'}])]

                self.assertEqual([(report['updated'], report['deleted'], report['failed']) for report in reports],
                                 [(1, 0, 0), (1, 0, 0), (0, 1, 0)])
                mapping.refresh_from_db()
                self.assertEqual((mapping.extras, mapping.retired), ({'edit': 2}, True))

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_mapping_delete_line_without_id_never_retires_a_mapping_linked_to_another_source(self):
        """A mapping linked to S1 that still has a URL now registered to S2 isn't S2's to retire."""
        for path, run in self.import_paths().items():
            with self.subTest(path):
                mapping, line = self.cross_source_mapping(f'CrossLinked{path}')
                canonical_url = self.register_canonical_url(
                    Source.objects.get(organization=mapping.parent.organization, mnemonic='S2', version='HEAD'),
                    f'https://s2-{path}.example.test/')
                Mapping.objects.filter(versioned_object_id=mapping.id).update(from_source_url=canonical_url)
                stale_line = {**line('S1'), 'from_concept_url': canonical_url + 'concepts/X/'}

                self.assertEqual(MappingMatcher(mapping.parent).kept([stale_line]), set())
                report = run([{**stale_line, '__action': 'DELETE'}])

                self.assertEqual((report['deleted'], report['not_found']), (0, 1))
                mapping.refresh_from_db()
                self.assertFalse(mapping.retired)

    @patch('core.importers.models.batch_index_resources', Mock())
    def test_seeding_preflight_matches_a_code_only_within_the_from_urls_source(self):
        mapping, line = self.cross_source_mapping('CrossMatcher')

        for lines, kept in (
                ([line(source, **extra) for source in ('S2', 'S3') for extra in ({}, {'from_concept_code': 'X'})],
                 set()),
                ([line('S1')], {mapping.id}),
                ([line('S1', from_concept_code='X')], {mapping.id}),
        ):
            self.assertEqual(MappingMatcher(mapping.parent).kept(lines), kept)

    def cloned_mapping_in_local_source(self):
        """A mapping cloned into a local source before clones fixed source URLs: linked to local concepts, with its
        target URL still on the origin."""
        organization = OrganizationFactory(mnemonic='CloneOrg')
        origin = OrganizationSourceFactory(organization=organization, mnemonic='Origin')
        local = OrganizationSourceFactory(organization=organization, mnemonic='Local')
        ConceptFactory(parent=origin, mnemonic='From')
        local_from = ConceptFactory(parent=local, mnemonic='From')
        origin_to = ConceptFactory(parent=origin, mnemonic='To')
        local_to = ConceptFactory(parent=local, mnemonic='To')
        user = origin_to.created_by
        mapping = MappingFactory.build(
            from_concept=local_from, to_concept=local_to, parent=local, mnemonic='cloned-map', map_type='Same As')
        local.clone_mappings([mapping], user)
        Mapping.objects.filter(parent=local, from_concept_code='From').update(
            from_source_url=origin.uri, to_source_url=origin.uri)
        mapping = Mapping.objects.get(parent=local, from_concept_code='From', id=F('versioned_object_id'))
        self.assertEqual((mapping.to_concept_id, mapping.to_source_url), (local_to.id, origin.uri))
        return origin, local, mapping

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_keeps_the_local_link_of_a_cloned_mapping(self, batch_index_resources_mock):
        """Re-sending the unchanged target of a cloned mapping with an edit must not repoint it to the origin."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        origin, local, mapping = self.cloned_mapping_in_local_source()

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[{
            'type': 'Mapping', 'id': mapping.mnemonic, 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': local.organization.mnemonic, 'source': local.mnemonic,
            'from_concept_url': local.uri + 'concepts/From/', 'to_source_url': origin.uri, 'to_concept_code': 'To',
            'extras': {'edited': 'yes'}
        }])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.updated), len(importer.failed)), (0, 1, 0))
        updated = Mapping.objects.get(parent=local, mnemonic=mapping.mnemonic, id=F('versioned_object_id'))
        self.assertEqual(updated.extras, {'edited': 'yes'})
        self.assertEqual(updated.to_concept_id, mapping.to_concept_id)
        self.assertEqual(updated.to_source_url, origin.uri)

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_id_keeps_the_pinned_version_when_the_canonical_url_now_resolves(
            self, batch_index_resources_mock):
        """A source version pinned under a canonical URL survives once that URL resolves to the same repo."""
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        Toggle.objects.filter(name=URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE).update(
            dev=True, qa=True, demo=True, staging=True, who_staging=True, production=True)
        canonical_url = 'https://target.example.test/'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='CanonicalOrg'))
        target = OrganizationSourceFactory(
            organization=source.organization, mnemonic='Target', version='HEAD', canonical_url=canonical_url)
        ConceptFactory(parent=source, mnemonic='From')
        ConceptFactory(parent=target, mnemonic='To')
        line = {
            'type': 'Mapping', 'id': 'pinned-map', 'map_type': 'Same As', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'from_concept_url': source.uri + 'concepts/From/', 'to_source_url': canonical_url,
            'to_concept_code': 'To'
        }
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line]).run()
        Mapping.objects.filter(parent=source, mnemonic='pinned-map').update(to_source_version='v1')
        mapping = Mapping.objects.get(parent=source, mnemonic='pinned-map', id=F('versioned_object_id'))
        self.assertEqual((mapping.to_source_id, mapping.to_source_url), (None, canonical_url))
        GlobalURLRegistryFactory(url=canonical_url, namespace=target.organization.uri)

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            {**line, 'extras': {'edited': 'yes'}}])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.updated), len(importer.failed)), (0, 1, 0))
        mapping.refresh_from_db()
        self.assertEqual(mapping.to_source_id, target.id)
        self.assertEqual(mapping.to_source_version, 'v1')

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_with_autoid_assignment(self, batch_index_resources_mock):
        self.assertEqual(Mapping.objects.count(), 0)

        source = OrganizationSourceFactory(
            organization=(OrganizationFactory(mnemonic='DemoOrg')), mnemonic='DemoSource', version='HEAD',
            autoid_mapping_mnemonic=AUTO_ID_UUID
        )
        ConceptFactory(parent=source, mnemonic='Corn')
        ConceptFactory(parent=source, mnemonic='Vegetable')

        data = {
            "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
            "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
            "type": "Mapping", "source": "DemoSource",
            "extras": None, "owner": "DemoOrg", "map_type": "Has Child", "owner_type": "Organization",
            "external_id": None
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(Mapping.objects.filter(map_type='Has Child').count(), 2)
        self.assertEqual(
            Mapping.objects.filter(map_type='Has Child', id=F('versioned_object_id')).first().versions.count(), 1
        )
        self.assertEqual(
            len(Mapping.objects.filter(map_type='Has Child', id=F('versioned_object_id')).first().mnemonic), 36
        )
        self.assertTrue(Mapping.objects.filter(map_type='Has Child', is_latest_version=True).exists())
        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(importer.failed, [])
        self.assertTrue(importer.elapsed_seconds > 0)
        batch_index_resources_mock.apply_async.assert_any_call(
            ('mapping', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['mapping'])

    @patch('core.importers.models.batch_index_resources')
    def test_reference_import(self, batch_index_resources_mock):
        importer = BulkImportInline(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/sample_collection_references.json'), 'r'
            ).read(),
            'ocladmin', True
        )
        importer.run()
        self.assertEqual(importer.processed, 9)
        self.assertEqual(len(importer.created), 8)
        self.assertEqual(len(importer.failed), 1)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.unchanged), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        collection = Collection.objects.filter(uri='/orgs/PEPFAR/collections/MER-R-MOH-Facility-FY19/').first()
        self.assertEqual(collection.expansions.count(), 1)
        self.assertEqual(collection.expansion.concepts.count(), 4)
        self.assertEqual(collection.expansion.mappings.count(), 0)
        self.assertEqual(collection.references.count(), 4)

        # duplicate run
        importer = BulkImportInline(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/sample_collection_references.json'), 'r'
            ).read(),
            'ocladmin', True
        )
        importer.run()
        self.assertEqual(importer.processed, 9)
        self.assertEqual(len(importer.failed), 2)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.exists), 3)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.unchanged), 4)  # due to same concept checksum
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        self.assertEqual(len(importer.permission_denied), 0)
        collection = Collection.objects.filter(uri='/orgs/PEPFAR/collections/MER-R-MOH-Facility-FY19/').first()
        self.assertEqual(collection.expansions.count(), 1)
        self.assertEqual(collection.expansion.concepts.count(), 4)
        self.assertEqual(collection.expansion.mappings.count(), 0)
        self.assertEqual(collection.references.count(), 4)
        # the first run's concepts only: references queue nothing, and the unchanged concepts have nothing to index
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept'])

    @patch('core.collections.models.batch_index_resources', Mock())
    @patch('core.importers.models.batch_index_resources')
    def test_reference_import_with_delete(self, batch_index_resources_mock):
        importer = BulkImportInline(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/sample_collection_references_with_delete.json'),
                'r'
            ).read(),
            'ocladmin', True
        )
        importer.run()
        self.assertEqual(importer.processed, 11)
        self.assertEqual(len(importer.created), 8)
        self.assertEqual(len(importer.deleted), 2)
        self.assertEqual(len(importer.failed), 1)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.unchanged), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        collection = Collection.objects.filter(uri='/orgs/PEPFAR/collections/MER-R-MOH-Facility-FY19/').first()
        self.assertEqual(collection.expansions.count(), 1)
        self.assertEqual(collection.expansion.concepts.count(), 2)
        self.assertEqual(collection.expansion.mappings.count(), 0)
        self.assertEqual((collection.active_concepts, collection.active_mappings), (2, 0))
        self.assertEqual(collection.references.count(), 2)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept'])

    @patch('core.collections.models.batch_index_resources', Mock())
    @patch('core.importers.models.batch_index_resources')
    def test_reference_import_with_delete_all(self, batch_index_resources_mock):
        importer = BulkImportInline(
            open(
                os.path.join(
                    os.path.dirname(__file__), '..', 'samples/sample_collection_references_with_delete_all.json'
                ),
                'r'
            ).read(),
            'ocladmin', True
        )
        importer.run()
        self.assertEqual(importer.processed, 10)
        self.assertEqual(len(importer.created), 8)
        self.assertEqual(len(importer.deleted), 1)
        self.assertEqual(len(importer.failed), 1)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.unchanged), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        collection = Collection.objects.filter(uri='/orgs/PEPFAR/collections/MER-R-MOH-Facility-FY19/').first()
        self.assertEqual(collection.expansions.count(), 1)
        self.assertEqual(collection.expansion.concepts.count(), 0)
        self.assertEqual(collection.expansion.mappings.count(), 0)
        self.assertEqual((collection.active_concepts, collection.active_mappings), (0, 0))
        self.assertEqual(collection.references.count(), 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept'])

    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.importers.models.batch_index_resources')
    def test_sample_import(self, batch_index_resources_mock):  # pylint: disable=too-many-statements
        importer = BulkImportInline(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/sample_ocldev.json'), 'r'
            ).read(),
            'ocladmin', True
        )
        importer.run()

        self.assertEqual(importer.processed, 64)
        self.assertEqual(len(importer.created), 49)
        self.assertEqual(len(importer.exists), 3)
        self.assertEqual(len(importer.updated), 1)  # last 11 rows are duplicate rows
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.unchanged), 11)
        self.assertEqual(len(importer.deleted), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        self.assertEqual(len(importer.permission_denied), 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'mapping'])

        food_slash_papaya = Concept.objects.filter(mnemonic='Food%2FPapaya').first()
        self.assertEqual(decode_string(food_slash_papaya.mnemonic), 'Food/Papaya')
        self.assertEqual(food_slash_papaya.uri, "/orgs/DemoOrg/sources/DemoSource/concepts/Food%2FPapaya/")
        self.assertEqual(food_slash_papaya.get_indirect_mappings().count(), 1)

        data = {
            "type": "Concept", "id": "Corn", "concept_class": "Root",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [{"name": "Food", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}],
            "descriptions": [], '__action': 'delete'
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.deleted), 1)
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        self.assertEqual(len(importer.permission_denied), 0)
        # a delete retires through the normal save path, which indexes on its own now that _index is True again
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'mapping'])
        concept = Concept.objects.filter(mnemonic='Corn').first()
        self.assertTrue(concept.get_latest_version().retired)
        self.assertTrue(concept.versioned_object.retired)
        self.assertFalse(concept.get_latest_version().prev_version.retired)

        data = {
            "type": "Concept", "id": "Cherry", "concept_class": "Product",
            "datatype": "None", "source": "DemoSource", "owner": "DemoOrg", "owner_type": "Organization",
            "names": [
                {"name": "Cherry", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified",
                 "retire_reason": "Not needed", "retired": True},
                {"name": "Cherri", "locale": "en", "locale_preferred": "True", "name_type": "Fully Specified"}
            ],
            "descriptions": [],
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(len(importer.deleted), 0)
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        self.assertEqual(len(importer.permission_denied), 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'mapping', 'concept'])
        concept = Concept.objects.filter(mnemonic='Cherry').first()
        latest = concept.get_latest_version()
        prev = latest.prev_version
        self.assertEqual(latest.names.count(), 2)
        self.assertTrue(latest.names.filter(name='Cherry', retired=True, retire_reason='Not needed').exists())
        self.assertTrue(latest.names.filter(name='Cherri', retired=False, retire_reason__isnull=True).exists())
        self.assertTrue(latest.display_name, 'Cherri')
        self.assertEqual(prev.names.count(), 1)
        self.assertFalse(prev.names.filter(name='Cherri').exists())
        self.assertTrue(prev.names.filter(name='Cherry', retired=False, retire_reason__isnull=True).exists())

        data = {
            "to_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
            "from_concept_url": "/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
            "type": "Mapping", "source": "DemoSource",
            "extras": None, "owner": "DemoOrg", "map_type": "Has Child", "owner_type": "Organization",
            "external_id": None, '__action': 'delete'
        }

        importer = BulkImportInline(json.dumps(data), 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 1)
        self.assertEqual(len(importer.created), 0)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.deleted), 1)
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        self.assertEqual(len(importer.permission_denied), 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'mapping', 'concept'])
        mapping = Mapping.objects.filter(
            to_concept__uri="/orgs/DemoOrg/sources/DemoSource/concepts/Corn/",
            from_concept__uri="/orgs/DemoOrg/sources/DemoSource/concepts/Vegetable/",
        ).first()
        self.assertTrue(mapping.get_latest_version().retired)
        self.assertTrue(mapping.versioned_object.retired)
        self.assertFalse(mapping.get_latest_version().prev_version.retired)

    @patch('core.importers.models.batch_index_resources')
    def test_csv_import_with_retired_concepts(self, batch_index_resources_mock):
        file_content = open(
            os.path.join(os.path.dirname(__file__), '..', 'samples/ocl_csv_with_retired_concepts.csv'), 'r').read()
        data = OclStandardCsvToJsonConverter(
            input_list=csv_file_data_to_input_list(file_content), allow_special_characters=True).process()
        importer = BulkImportInline(data, 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 11)
        self.assertEqual(len(importer.created), 11)
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        self.assertEqual(len(importer.permission_denied), 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'mapping'])

        self.assertEqual(Concept.objects.filter(parent__mnemonic='MyDemoSource', is_latest_version=True).count(), 4)
        self.assertEqual(
            Concept.objects.filter(parent__mnemonic='MyDemoSource', is_latest_version=True, retired=True).count(), 1)
        self.assertEqual(
            Concept.objects.filter(parent__mnemonic='MyDemoSource', is_latest_version=True, retired=False).count(), 3)
        self.assertEqual(
            Mapping.objects.filter(
                map_type="Parent-child", parent__mnemonic='MyDemoSource', is_latest_version=True, retired=False
            ).count(), 1)
        self.assertEqual(
            Mapping.objects.filter(
                map_type="Parent-child-retired", parent__mnemonic='MyDemoSource', is_latest_version=True, retired=True
            ).count(), 1)

    @patch('core.importers.models.batch_index_resources')
    def test_csv_import_with_retired_concepts_and_mappings(self, batch_index_resources_mock):
        file_content = open(
            os.path.join(os.path.dirname(__file__), '..', 'samples/ocl_csv_import_example_test_retired.csv'), 'r'
        ).read()
        data = OclStandardCsvToJsonConverter(
            input_list=csv_file_data_to_input_list(file_content), allow_special_characters=True).process()
        importer = BulkImportInline(data, 'ocladmin', True)
        importer.run()

        self.assertEqual(importer.processed, 12)
        self.assertEqual(len(importer.created), 12)
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        self.assertEqual(len(importer.permission_denied), 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'mapping'])

        self.assertTrue(
            Concept.objects.filter(mnemonic='Act', is_latest_version=True, retired=False).exists())
        self.assertTrue(
            Concept.objects.filter(mnemonic='Child', is_latest_version=True, retired=False).exists())
        self.assertTrue(
            Concept.objects.filter(mnemonic='Child_of_child', is_latest_version=True, retired=False).exists())
        self.assertTrue(
            Concept.objects.filter(mnemonic='Ret', is_latest_version=True, retired=True).exists())
        self.assertTrue(
            Concept.objects.filter(mnemonic='Ret-with-mappings', is_latest_version=True, retired=True).exists())
        self.assertTrue(
            Mapping.objects.filter(map_type='Child-Parent', is_latest_version=True, retired=False).exists())
        self.assertTrue(
            Mapping.objects.filter(map_type='SAME-AS', is_latest_version=True, retired=True).exists())
        self.assertTrue(
            Mapping.objects.filter(map_type='Parent-child', is_latest_version=True, retired=False).exists())

    @patch('core.importers.models.batch_index_resources')
    def test_csv_import_mappings_with_sort_weight(self, batch_index_resources_mock):
        file_content = open(
            os.path.join(os.path.dirname(__file__), '..', 'samples/mappings_with_sort_weight.csv'), 'r'
        ).read()
        data = OclStandardCsvToJsonConverter(
            input_list=csv_file_data_to_input_list(file_content), allow_special_characters=True).process()
        importer = BulkImportInline(data, 'ocladmin', True)

        self.assertEqual(len(data), 12)

        importer.run()

        self.assertEqual(importer.processed, 12)
        self.assertEqual(len(importer.created), 12)
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        self.assertEqual(len(importer.permission_denied), 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'mapping'])

        self.assertTrue(
            Concept.objects.filter(mnemonic='Act', is_latest_version=True, retired=False).exists())
        self.assertTrue(
            Concept.objects.filter(mnemonic='Child', is_latest_version=True, retired=False).exists())
        self.assertTrue(
            Concept.objects.filter(mnemonic='Child_of_child', is_latest_version=True, retired=False).exists())
        self.assertTrue(
            Concept.objects.filter(mnemonic='Ret', is_latest_version=True, retired=True).exists())
        self.assertTrue(
            Mapping.objects.filter(map_type='Child-Parent', is_latest_version=True, retired=False).exists())
        self.assertEqual(
            Mapping.objects.filter(map_type='Child-Parent', is_latest_version=True, retired=False).first().sort_weight,
            None
        )
        self.assertEqual(
            Mapping.objects.filter(
                to_concept__uri='/orgs/DemoOrg/sources/MyDemoSource/concepts/Child/', is_latest_version=True
            ).first().sort_weight,
            2.2
        )
        self.assertEqual(
            Mapping.objects.filter(
                to_concept__uri='/orgs/DemoOrg/sources/MyDemoSource/concepts/Child_of_child/', is_latest_version=True
            ).first().sort_weight,
            3.0
        )
        self.assertEqual(
            Mapping.objects.filter(
                to_concept_code='non-existant', is_latest_version=True
            ).first().sort_weight,
            1.0
        )

    @patch('core.importers.models.batch_index_resources')
    def test_openmrs_schema_csv_import(self, batch_index_resources_mock):
        call_command('import_lookup_values')
        org = OrganizationFactory(mnemonic='MSFOCP')
        OrganizationSourceFactory(
            mnemonic='Implementationtest', organization=org, custom_validation_schema=OPENMRS_VALIDATION_SCHEMA)
        file_content = open(
            os.path.join(os.path.dirname(__file__), '..', 'samples/msfocp_concepts.csv'), 'r').read()
        data = OclStandardCsvToJsonConverter(
            input_list=csv_file_data_to_input_list(file_content),
            allow_special_characters=True
        ).process()
        importer = BulkImportInline(data, 'ocladmin', True)
        importer.run()
        self.assertEqual(importer.processed, 31)
        self.assertEqual(len(importer.created), 28)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.failed), 3)
        self.assertEqual(len(importer.permission_denied), 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept'])

    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.importers.models.batch_index_resources')
    def test_pepfar_import(self, batch_index_resources_mock):
        importer = BulkImportInline(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/pepfar_datim_moh_fy19.json'), 'r').read(),
            'ocladmin', True
        )
        importer.run()

        self.assertEqual(importer.processed, 413)
        self.assertEqual(len(importer.created), 413)
        self.assertEqual(len(importer.exists), 0)
        self.assertEqual(len(importer.updated), 0)
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(len(importer.invalid), 0)
        self.assertEqual(len(importer.others), 0)
        self.assertEqual(len(importer.permission_denied), 0)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'mapping'])

    @patch('core.importers.models.batch_index_resources')
    def test_import_with_indexing_off_still_ends_the_deferral(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='NoIndexOrg'))
        ConceptFactory(parent=source, mnemonic='Existing')
        input_list = [
            {
                'type': 'Concept', 'id': 'Imported', 'concept_class': 'Misc', 'datatype': 'None',
                'owner_type': 'Organization', 'owner': 'NoIndexOrg', 'source': source.mnemonic,
                'names': [
                    {'name': 'Imported', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}
                ]
            },
            {
                'type': 'Mapping', 'map_type': 'Same As', 'from_concept_url': source.uri + 'concepts/Imported/',
                'to_concept_url': source.uri + 'concepts/Existing/',
                'owner_type': 'Organization', 'owner': 'NoIndexOrg', 'source': source.mnemonic,
            },
        ]

        importer = BulkImportInline(
            content=None, username='ocladmin', update_if_exists=True, input_list=input_list, index=False)
        importer.run()

        self.assertEqual(len(importer.created), 2)
        batch_index_resources_mock.apply_async.assert_not_called()
        self.assertEqual(Concept.objects.filter(parent=source, mnemonic='Imported').count(), 2)
        self.assertEqual(Mapping.objects.filter(parent=source).count(), 2)
        self.assertFalse(Concept.objects.filter(parent=source, _index=False).exists())
        self.assertFalse(Mapping.objects.filter(parent=source, _index=False).exists())
        self.assertEqual(  # left to the off-peak job
            set(DeferredImportIndex.objects.values_list('resource', flat=True)), {'concept', 'mapping'})

    @patch('core.importers.models.ImportIndexer.CHUNK_SIZE', 3)
    @patch('core.importers.models.batch_index_resources')
    def test_import_queues_indexing_in_chunks(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ChunkOrg'))
        input_list = [
            {
                'type': 'Concept', 'id': mnemonic, 'concept_class': 'Misc', 'datatype': 'None',
                'owner_type': 'Organization', 'owner': 'ChunkOrg', 'source': source.mnemonic,
                'names': [{'name': mnemonic, 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}]
            } for mnemonic in ['Food', 'Drink']
        ]

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=input_list)
        importer.run()

        chunks = [call_args[0][0][1]['id__in'] for call_args in batch_index_resources_mock.apply_async.call_args_list]
        self.assertEqual([len(chunk) for chunk in chunks], [3, 1])  # 2 concepts + their 2 initial versions
        self.assertEqual(
            sorted(chunks[0] + chunks[1]), sorted(Concept.objects.filter(parent=source).values_list('id', flat=True))
        )
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'concept'])
        self.assertFalse(Concept.objects.filter(parent=source, _index=False).exists())

    @staticmethod
    def concept_line(source, mnemonic, **extra):
        return {
            'type': 'Concept', 'id': mnemonic, 'concept_class': 'Misc', 'datatype': 'None',
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'names': [{'name': mnemonic, 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
            **extra
        }

    @staticmethod
    def mapping_line(source, from_mnemonic, to_mnemonic, **extra):
        return {
            'type': 'Mapping', 'map_type': 'Same As', 'from_concept_url': source.uri + f'concepts/{from_mnemonic}/',
            'to_concept_url': source.uri + f'concepts/{to_mnemonic}/', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic, **extra
        }

    @staticmethod
    def queued_ids(batch_index_resources_mock, resource):
        return {
            _id for call_args in batch_index_resources_mock.apply_async.call_args_list
            if call_args[0][0][0] == resource for _id in call_args[0][0][1]['id__in']
        }

    @override_settings(IMPORT_INDEX_MAX_LINES=1)
    @patch('core.importers.models.batch_index_resources')
    def test_import_over_the_index_limit_is_indexed_only_when_asked(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='BigImportOrg'))

        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line(source, 'Food'), self.concept_line(source, 'Drink')]).run()

        batch_index_resources_mock.apply_async.assert_not_called()
        self.assertFalse(Concept.objects.filter(parent=source, _index=False).exists())  # the deferral still ends
        self.assertEqual(  # left to the off-peak job
            set(DeferredImportIndex.objects.values_list('resource', flat=True)), {'concept'})

        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, index=True, input_list=[
            self.concept_line(source, 'Fruit'), self.concept_line(source, 'Water')]).run()
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept'])

        batch_index_resources_mock.reset_mock()
        BulkImportInline(  # one line is within the limit
            content=None, username='ocladmin', update_if_exists=True, input_list=[self.concept_line(source, 'Salt')]
        ).run()
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept'])

    @override_settings(IMPORT_INDEX_MAX_LINES=1)
    @patch('core.importers.models.batch_index_resources')
    def test_seeding_part_over_the_index_limit_reports_the_versions_it_superseded(self, batch_index_resources_mock):
        """
        OpenConceptLab/ocl_online#744: for the seed's commit to index them once the version is created
        (IsolatedVersionCommit), as their documents would still say they're HEAD's latest versions.
        """
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='SeedSupersededOrg'))
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, index=True, input_list=[
            self.concept_line(source, 'Food'), self.concept_line(source, 'Drink')]).run()
        first_food = Concept.objects.get(parent=source, mnemonic='Food', is_latest_version=True)
        batch_index_resources_mock.reset_mock()

        result = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, isolated=True, input_list=[
            self.concept_line(source, 'Food', datatype='Text'), self.concept_line(source, 'Drink'),
            self.concept_line(source, 'Fruit')]).run()

        first_food.refresh_from_db()
        self.assertFalse(first_food.is_latest_version)
        self.assertEqual(result['seen']['superseded'], {'concept': [first_food.id]})
        batch_index_resources_mock.apply_async.assert_not_called()  # left to the commit
        self.assertFalse(Concept.objects.filter(parent=source, _index=False).exists())  # the deferral still ends

        result = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, isolated=True, index=True,
                                  input_list=[self.concept_line(source, 'Food', datatype='Numeric')]).run()
        self.assertEqual(result['seen']['superseded'], {})  # the part indexes them itself

    @patch('core.importers.models.batch_index_resources')
    def test_concept_created_or_updated_then_deleted_in_one_part_is_not_left_deferred(
            self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='RetireOrg'))
        # the delete retires by cloning the latest version, which this part has deferred (_index=False)
        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line(source, 'Food'), self.concept_line(source, 'Food', __action='delete')])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.deleted)), (1, 1))
        rows = Concept.objects.filter(parent=source, mnemonic='Food')
        self.assertEqual(rows.count(), 3)  # versioned object, initial version, retired version
        self.assertTrue(rows.get(is_latest_version=True).retired)
        self.assertFalse(rows.filter(_index=False).exists())
        self.assertEqual(self.queued_ids(batch_index_resources_mock, 'concept'), set(rows.values_list('id', flat=True)))

        BulkImportInline(
            content=None, username='ocladmin', update_if_exists=True, input_list=[self.concept_line(source, 'Drink')]
        ).run()
        batch_index_resources_mock.reset_mock()
        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line(source, 'Drink', datatype='Text'), self.concept_line(source, 'Drink', __action='delete')
        ])
        importer.run()

        self.assertEqual((len(importer.updated), len(importer.deleted)), (1, 1))
        rows = Concept.objects.filter(parent=source, mnemonic='Drink')
        self.assertEqual(rows.count(), 4)  # versioned object, initial, updated and retired versions
        self.assertFalse(rows.filter(_index=False).exists())
        self.assertEqual(self.queued_ids(batch_index_resources_mock, 'concept'), set(rows.values_list('id', flat=True)))

    @patch('core.importers.models.batch_index_resources')
    def test_deleting_a_row_left_deferred_by_an_earlier_import_ends_its_deferral(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='StuckOrg'))
        BulkImportInline(
            content=None, username='ocladmin', update_if_exists=True, input_list=[self.concept_line(source, 'Food')]
        ).run()
        rows = Concept.objects.filter(parent=source, mnemonic='Food')
        rows.update(_index=False)  # as imports left them before ocl_online#245
        batch_index_resources_mock.reset_mock()

        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line(source, 'Food', __action='delete')]).run()

        self.assertEqual(rows.count(), 3)
        self.assertFalse(rows.filter(_index=False).exists())
        self.assertEqual(self.queued_ids(batch_index_resources_mock, 'concept'), set(rows.values_list('id', flat=True)))

    @patch('core.importers.models.batch_index_resources')
    def test_deleting_an_indexed_row_leaves_it_to_the_normal_save_path(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='IndexedOrg'))
        BulkImportInline(
            content=None, username='ocladmin', update_if_exists=True, input_list=[self.concept_line(source, 'Food')]
        ).run()
        batch_index_resources_mock.reset_mock()

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line(source, 'Food', __action='delete')])
        importer.run()

        self.assertEqual(len(importer.deleted), 1)
        batch_index_resources_mock.apply_async.assert_not_called()  # the retire's normal save path indexes it
        self.assertFalse(Concept.objects.filter(parent=source, _index=False).exists())

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_created_then_deleted_in_one_part_is_not_left_deferred(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapRetireOrg'))
        ConceptFactory(parent=source, mnemonic='From')
        ConceptFactory(parent=source, mnemonic='To')

        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.mapping_line(source, 'From', 'To'), self.mapping_line(source, 'From', 'To', __action='delete')])
        importer.run()

        self.assertEqual((len(importer.created), len(importer.deleted)), (1, 1))
        rows = Mapping.objects.filter(parent=source)
        self.assertEqual(rows.count(), 3)  # versioned object, initial version, retired version
        self.assertTrue(rows.get(is_latest_version=True).retired)
        self.assertFalse(rows.filter(_index=False).exists())
        self.assertEqual(self.queued_ids(batch_index_resources_mock, 'mapping'), set(rows.values_list('id', flat=True)))

    @patch('core.importers.models.batch_index_resources')
    def test_import_ends_the_deferral_when_the_part_fails(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='FailOrg'))
        input_list = [
            self.concept_line(source, 'Food'),
            {'type': 'Source', 'id': 'Other', 'owner_type': 'Organization', 'owner': 'FailOrg', 'name': 'Other'},
        ]

        with patch.object(SourceImporter, 'run', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=input_list).run()

        self.assertFalse(Concept.objects.filter(parent=source, _index=False).exists())
        self.assertEqual(
            self.queued_ids(batch_index_resources_mock, 'concept'),
            set(Concept.objects.filter(parent=source).values_list('id', flat=True))
        )

    @patch('core.importers.models.batch_index_resources')
    def test_import_ends_the_deferral_of_every_row_before_queueing(self, batch_index_resources_mock):
        batch_index_resources_mock.apply_async.side_effect = ConnectionError('broker unavailable')
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='BrokerOrg'))
        ConceptFactory(parent=source, mnemonic='To')
        input_list = [self.concept_line(source, 'From'), self.mapping_line(source, 'From', 'To')]

        with self.assertRaises(ConnectionError):
            BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=input_list).run()

        self.assertEqual(Mapping.objects.filter(parent=source).count(), 2)
        self.assertFalse(Concept.objects.filter(parent=source, _index=False).exists())
        self.assertFalse(Mapping.objects.filter(parent=source, _index=False).exists())

    @staticmethod
    def queued_mapped_code_ids(index_concepts_mapped_codes_mock):
        return {
            _id for call_args in index_concepts_mapped_codes_mock.apply_async.call_args_list
            for _id in call_args[0][0][0]
        }

    @patch('core.importers.models.index_concepts_mapped_codes')
    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_refreshes_the_mapped_codes_of_its_from_concepts(
            self, batch_index_resources_mock, index_concepts_mapped_codes_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MappedCodesOrg'))
        from_concept = ConceptFactory(parent=source, mnemonic='From')
        to_concept = ConceptFactory(parent=source, mnemonic='To')

        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.mapping_line(source, 'From', 'To')]).run()

        # the concept document carries the codes its mappings map to (same_as_map_codes etc.), so those fields are
        # updated once the mappings exist, without reindexing (and re-embedding) the whole concept
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['mapping'])
        index_concepts_mapped_codes_mock.apply_async.assert_called_once_with(
            (sorted([from_concept.versioned_object_id, from_concept.get_latest_version().id]),),
            queue='indexing', permanent=False, priority=BULK_INDEXING_PRIORITY
        )
        self.assertNotIn(to_concept.versioned_object_id, self.queued_mapped_code_ids(index_concepts_mapped_codes_mock))

    @patch('core.importers.models.index_concepts_mapped_codes')
    @patch('core.importers.models.batch_index_resources')
    def test_mapping_from_a_concept_version_refreshes_that_version_too(
            self, batch_index_resources_mock, index_concepts_mapped_codes_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MappedVersionOrg'))
        ConceptFactory(parent=source, mnemonic='To')
        for line in [self.concept_line(source, 'From'), self.concept_line(source, 'From', datatype='Text')]:
            BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line]).run()
        concept = Concept.objects.get(parent=source, mnemonic='From', id=F('versioned_object_id'))
        first_version = concept.versions.order_by('id').first()
        self.assertFalse(first_version.is_latest_version)
        batch_index_resources_mock.reset_mock()

        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.mapping_line(source, 'From', 'To', from_concept_url=first_version.uri)]).run()

        # a version's document carries the mappings from that version, besides its versioned object's
        self.assertEqual(
            self.queued_mapped_code_ids(index_concepts_mapped_codes_mock),
            {concept.id, first_version.id, concept.get_latest_version().id}
        )

    def _concept_with_two_versions_flagged_latest(self, mnemonic_org):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic=mnemonic_org))
        for line in [self.concept_line(source, 'C1'), self.concept_line(source, 'C1', datatype='Text')]:
            BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line]).run()
        concept = Concept.objects.get(parent=source, mnemonic='C1', id=F('versioned_object_id'))
        first_version = concept.versions.order_by('id').first()
        Concept.objects.filter(id=first_version.id).update(is_latest_version=True)
        return source, first_version

    @patch('core.importers.models.batch_index_resources')
    def test_update_import_reindexes_every_version_it_demotes(self, batch_index_resources_mock):
        source, first_version = self._concept_with_two_versions_flagged_latest('DemoteUpdateOrg')
        batch_index_resources_mock.reset_mock()

        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line(source, 'C1', datatype='Numeric')]).run()

        first_version.refresh_from_db()
        self.assertFalse(first_version.is_latest_version)
        self.assertTrue(first_version._index)  # pylint: disable=protected-access
        self.assertIn(first_version.id, {
            _id for call_args in batch_index_resources_mock.apply_async.call_args_list
            for _id in call_args[0][0][1]['id__in']
        })

    @patch('core.importers.models.batch_index_resources')
    def test_retire_import_reindexes_every_version_it_demotes(self, batch_index_resources_mock):
        source, first_version = self._concept_with_two_versions_flagged_latest('DemoteRetireOrg')
        Concept.objects.filter(parent=source).update(_index=False)
        batch_index_resources_mock.reset_mock()

        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line(source, 'C1', __action='DELETE')]).run()

        self.assertTrue(Concept.objects.get(parent=source, mnemonic='C1', id=F('versioned_object_id')).retired)
        first_version.refresh_from_db()
        self.assertFalse(first_version.is_latest_version)
        self.assertTrue(first_version._index)  # pylint: disable=protected-access
        self.assertIn(first_version.id, {
            _id for call_args in batch_index_resources_mock.apply_async.call_args_list
            for _id in call_args[0][0][1]['id__in']
        })

    @patch('core.importers.models.batch_index_resources')
    def test_retire_import_reindexes_a_version_written_while_it_waited_for_the_lock(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='DemoteWriterOrg'))
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
            self.concept_line(source, 'C1')]).run()
        Concept.objects.filter(parent=source).update(_index=False)
        batch_index_resources_mock.reset_mock()
        retire = Concept.retire
        written = []

        def retire_after_another_write(instance, *args, **kwargs):
            version = instance.get_latest_version().clone()
            version._index = False  # pylint: disable=protected-access
            version.datatype = 'Text'
            self.assertEqual(version.save_as_new_version(instance.created_by), {})
            written.append(version)
            return retire(instance, *args, **kwargs)

        with patch.object(Concept, 'retire', retire_after_another_write):
            BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
                self.concept_line(source, 'C1', __action='DELETE')]).run()

        written[0].refresh_from_db()
        self.assertFalse(written[0].is_latest_version)
        self.assertTrue(written[0]._index)  # pylint: disable=protected-access
        self.assertIn(written[0].id, {
            _id for call_args in batch_index_resources_mock.apply_async.call_args_list
            for _id in call_args[0][0][1]['id__in']
        })

    @patch('core.importers.models.batch_index_resources')
    def test_mapped_concept_lookup_queries_plain_id_lists(self, _):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MappedLookupOrg'))
        for line in [self.concept_line(source, 'From'), self.concept_line(source, 'From', datatype='Text')]:
            BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[line]).run()
        concept = Concept.objects.get(parent=source, mnemonic='From', id=F('versioned_object_id'))
        first_version = concept.versions.order_by('id').first()
        indexer = ImportIndexer()
        indexer.mapped_concept_ids = {first_version.id}

        with CaptureQueriesContext(connection) as context:
            ids = indexer.get_mapped_concept_ids()

        self.assertEqual(ids, {concept.id, first_version.id, concept.get_latest_version().id})
        # an OR of `IN (SELECT ...)` conditions can't use an index, so on a large concepts table it reads every row
        self.assertEqual([query['sql'] for query in context.captured_queries if '(SELECT' in query['sql'].upper()], [])

    def test_mapped_codes_actions_update_just_the_mapped_codes(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MappedActionsOrg'))
        from_concept = ConceptFactory(parent=source, mnemonic='From')
        ConceptFactory(parent=source, mnemonic='To')
        with patch('core.importers.models.batch_index_resources'), \
                patch('core.importers.models.index_concepts_mapped_codes'):
            BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[
                self.mapping_line(source, 'From', 'To'),
                self.mapping_line(source, 'From', 'To', map_type='Narrower Than'),
                self.mapping_line(source, 'From', 'To', to_concept_url=None, to_source_url='/orgs/WHO/sources/ICD-10/',
                                  to_concept_code='A01'),
            ]).run()

        unmapped = ConceptFactory(parent=source, mnemonic='Unmapped')

        actions = {
            action['_id']: action
            for action in Concept.get_mapped_codes_actions([from_concept.versioned_object_id, unmapped.id])
        }

        self.assertEqual(  # just the mapped codes, emptied when there are none
            actions[unmapped.id]['doc'],
            {'same_as_map_codes': [], 'other_map_codes': [], 'mapped_codes': [], 'release_map_codes': []})
        action = actions[from_concept.versioned_object_id]
        self.assertEqual(action['_op_type'], 'update')
        self.assertEqual(
            set(action['doc']), {'same_as_map_codes', 'other_map_codes', 'mapped_codes', 'release_map_codes'})
        self.assertEqual(sorted(action['doc']['same_as_map_codes']), ['A01', 'To'])
        self.assertEqual(action['doc']['other_map_codes'], ['To'])
        self.assertEqual(
            sorted((code['source'], code['code'], code['map_type']) for code in action['doc']['mapped_codes']),
            [(source.uri, 'To', 'Narrower Than'), (source.uri, 'To', 'Same As'),
             ('/orgs/WHO/sources/ICD-10/', 'A01', 'Same As')]
        )

@tag('es')
class ImportSearchTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.token = UserProfile.objects.get(username='ocladmin').get_token()

    def search(self, url):
        response = self.client.get(url, HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 200)
        return response.data

    @staticmethod
    def run_queued_indexing(batch_index_resources_mock, index_concepts_mapped_codes_mock):
        """Runs the indexing tasks an import queued, for real: batch_index_full does nothing in TEST_MODE."""
        with override_settings(TEST_MODE=False):
            for task_mock, task in [(batch_index_resources_mock, batch_index_resources),
                                    (index_concepts_mapped_codes_mock, index_concepts_mapped_codes)]:
                for call_args in task_mock.apply_async.call_args_list:
                    task(*call_args[0][0])
                task_mock.reset_mock()
        ConceptDocument._index.refresh()  # pylint: disable=protected-access  # import batches don't wait for one
        MappingDocument._index.refresh()  # pylint: disable=protected-access

    # parallel_bulk builds the documents on pool threads, whose DB connections can't see this test's rows
    @patch('core.common.models.parallel_bulk', streaming_bulk)
    @patch('core.importers.models.index_concepts_mapped_codes')
    @patch('core.importers.models.batch_index_resources')
    def test_imported_concepts_and_mappings_are_searchable(
            self, batch_index_resources_mock, index_concepts_mapped_codes_mock):
        org = OrganizationFactory(mnemonic=f'ImportSearch{uuid.uuid4().hex[:8]}')  # no documents from earlier runs
        source = OrganizationSourceFactory(organization=org)
        input_list = [
            {
                'type': 'Concept', 'id': mnemonic, 'concept_class': 'Misc', 'datatype': 'None',
                'owner_type': 'Organization', 'owner': org.mnemonic, 'source': source.mnemonic,
                'names': [{'name': mnemonic, 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}]
            } for mnemonic in ['Zephyranthes', 'Quillwort']
        ]
        input_list.append({
            'type': 'Mapping', 'map_type': 'Same As', 'from_concept_url': source.uri + 'concepts/Zephyranthes/',
            'to_concept_url': source.uri + 'concepts/Quillwort/',
            'owner_type': 'Organization', 'owner': org.mnemonic, 'source': source.mnemonic,
        })
        importer = BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=input_list)
        importer.run()
        self.assertEqual(len(importer.created), 3)
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['concept', 'mapping'])

        concepts_url = source.concepts_url + '?q=Zephyranthes'
        mappings_url = source.mappings_url + '?q=Zephyranthes'
        self.assertEqual((self.search(concepts_url), self.search(mappings_url)), ([], []))  # nothing indexed them yet

        self.run_queued_indexing(batch_index_resources_mock, index_concepts_mapped_codes_mock)

        self.assertEqual([concept['id'] for concept in self.search(concepts_url)], ['Zephyranthes'])
        self.assertEqual(
            [(mapping['from_concept_code'], mapping['to_concept_code']) for mapping in self.search(mappings_url)],
            [('Zephyranthes', 'Quillwort')]
        )

    @patch('core.common.models.parallel_bulk', streaming_bulk)
    @patch('core.importers.models.index_concepts_mapped_codes')
    @patch('core.importers.models.batch_index_resources')
    def test_concept_is_found_by_a_code_that_mappings_imported_later_map_it_to(
            self, batch_index_resources_mock, index_concepts_mapped_codes_mock):
        org = OrganizationFactory(mnemonic=f'ImportCodes{uuid.uuid4().hex[:8]}')
        source = OrganizationSourceFactory(organization=org)
        code = f'ZX{uuid.uuid4().hex[:6].upper()}'
        concepts_url = source.concepts_url + f'?q={code}'

        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[{
            'type': 'Concept', 'id': 'Zephyranthes', 'concept_class': 'Misc', 'datatype': 'None',
            'owner_type': 'Organization', 'owner': org.mnemonic, 'source': source.mnemonic,
            'names': [
                {'name': 'Zephyranthes', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}
            ]
        }]).run()
        self.run_queued_indexing(batch_index_resources_mock, index_concepts_mapped_codes_mock)
        self.assertEqual(self.search(concepts_url), [])

        # a later part, as the parallel importer runs mappings after the concepts they come from
        BulkImportInline(content=None, username='ocladmin', update_if_exists=True, input_list=[{
            'type': 'Mapping', 'map_type': 'SAME-AS', 'from_concept_url': source.uri + 'concepts/Zephyranthes/',
            'to_source_url': '/orgs/External/sources/Codes/', 'to_concept_code': code,
            'owner_type': 'Organization', 'owner': org.mnemonic, 'source': source.mnemonic,
        }]).run()
        self.assertEqual(queued_index_resources(batch_index_resources_mock), ['mapping'])
        self.run_queued_indexing(batch_index_resources_mock, index_concepts_mapped_codes_mock)

        self.assertEqual([concept['id'] for concept in self.search(concepts_url)], ['Zephyranthes'])


@tag('es')
class ReseededVersionSearchTest(OCLAPITestCase):
    """
    OpenConceptLab/ocl_online#744, as LOINC 2.82 on staging: a version is deleted, then seeded again under its name by
    an import too large to index. Searches of the version, `latest` and HEAD find each code once. A page that holds a
    code twice has both rows reindexed (CustomESSearch's address_duplicates), so the counts are read one row a page.
    """
    def setUp(self):
        super().setUp()
        self.token = UserProfile.objects.get(username='ocladmin').get_token()
        org = OrganizationFactory(mnemonic=f'Reseed{uuid.uuid4().hex[:8]}')  # no documents from earlier runs
        self.source = OrganizationSourceFactory(organization=org, mnemonic='LOINC')
        self.owner = {'owner_type': 'Organization', 'owner': org.mnemonic, 'source': self.source.mnemonic}
        self.queued = {}
        for target in ('core.importers.models.batch_index_resources',
                       'core.importers.models.index_concepts_mapped_codes',
                       'core.common.models.batch_index_resources'):
            self.queued[target] = self.start_patch(patch(target))
        for target in ('core.sources.models.index_source_concepts', 'core.sources.models.index_source_mappings'):
            self.start_patch(patch(target, Mock(__name__=target.rsplit('.', 1)[-1])))  # the version's own, see seed
        # parallel_bulk builds the documents on pool threads, whose DB connections can't see this test's rows
        self.start_patch(patch('core.common.models.parallel_bulk', streaming_bulk))
        self.start_patch(patch('core.common.models.delete_s3_objects', Mock()))

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def run_queued_indexing(self):
        """Runs the indexing the imports and the delete queued, for real: batch_index_full does nothing in TEST_MODE."""
        with override_settings(TEST_MODE=False):
            for target, task in (('core.importers.models.batch_index_resources', batch_index_resources),
                                 ('core.importers.models.index_concepts_mapped_codes', index_concepts_mapped_codes)):
                for call_args in self.queued[target].apply_async.call_args_list:
                    task(*call_args[0][0])
            for call_args in self.queued['core.common.models.batch_index_resources'].call_args_list:
                batch_index_resources(*call_args[0])  # called, not queued, in TEST_MODE
        for task_mock in self.queued.values():
            task_mock.reset_mock()
        ConceptDocument._index.refresh()  # pylint: disable=protected-access
        MappingDocument._index.refresh()  # pylint: disable=protected-access

    def import_lines(self, lines, isolated_version=False):
        importer = BulkImportInline(
            content=None, username='ocladmin', update_if_exists=True, input_list=lines,
            isolated_version=isolated_version)
        with self.captureOnCommitCallbacks(execute=True), override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=10):
            importer.run()
        self.run_queued_indexing()
        return importer

    def concept(self, code, label):
        return {'type': 'Concept', 'id': code, 'concept_class': 'Misc', 'datatype': 'None', **self.owner,
                'names': [{'name': f'Zephyr {code} {label}', 'locale': 'en', 'locale_preferred': True}]}

    def seed_lines(self, label, version='v1'):
        """A and M1 take the label, B stays the same."""
        return [
            self.concept('A', label), self.concept('B', 'unchanged'),
            {'type': 'Mapping', 'id': 'M1', 'map_type': 'Same As', 'from_concept_url': f'{self.source.uri}concepts/A/',
             'to_concept_url': f'{self.source.uri}concepts/B/', 'extras': {'label': label}, **self.owner},
            {'type': 'Source Version', 'id': version, 'description': label, 'released': True, **self.owner},
        ]

    def seed(self, label):
        """v1 from an import, indexed as it would be."""
        self.assertEqual(self.import_lines(self.seed_lines(label), isolated_version=True).failed, [])
        version = Source.objects.get(organization=self.source.organization, mnemonic='LOINC', version='v1')
        # as the version's own indexing writes its members' documents
        ConceptDocument().update(version.concepts.all(), refresh=True)
        MappingDocument().update(version.mappings.all(), refresh=True)

    def delete_v1(self):
        with self.captureOnCommitCallbacks(execute=True):
            Source.objects.get(organization=self.source.organization, mnemonic='LOINC', version='v1').delete(force=True)
        self.run_queued_indexing()

    def get(self, path):
        response = self.client.get(f'{self.source.uri}{path}', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 200)
        return response

    def assert_each_code_once(self):
        for version in ('v1/', 'latest/', ''):
            self.assertEqual(int(self.get(f'{version}concepts/?q=Zephyr&limit=1')['num_found']), 2, version)
            self.assertEqual(int(self.get(f'{version}mappings/?q=M1&limit=1')['num_found']), 1, version)
            facets = self.get(f'{version}concepts/?q=Zephyr&facetsOnly=true').data['facets']['fields']
            self.assertEqual(facets['conceptClass'], [('Misc', 2, False)], version)
            facets = self.get(f'{version}mappings/?q=M1&facetsOnly=true').data['facets']['fields']
            self.assertEqual(facets['mapType'], [('same as', 1, False)], version)

    def test_the_rows_the_import_superseded_are_found_no_more(self):
        self.seed('first')
        self.delete_v1()
        with override_settings(IMPORT_INDEX_MAX_LINES=1):
            self.seed('second')

        self.assert_each_code_once()

    def test_a_rejected_seed_leaves_heads_search_as_it_was(self):
        """The rows it superseded are left to the import's deferral, as are the rows that replaced them."""
        self.seed('first')
        invalid = self.concept('C', 'invalid')
        invalid.pop('concept_class')
        *content, version_line = self.seed_lines('second', version='v2')
        with override_settings(IMPORT_INDEX_MAX_LINES=1):
            importer = self.import_lines([*content, invalid, version_line], isolated_version=True)

        self.assertFalse(Source.objects.filter(organization=self.source.organization, version='v2').exists())
        self.assertEqual(len(importer.invalid), 1)
        self.assertEqual(int(self.get('concepts/?q=Zephyr&limit=1')['num_found']), 2)
        self.assertEqual(int(self.get('v1/concepts/?q=Zephyr&limit=1')['num_found']), 2)

    def test_the_rows_the_deleted_version_held_are_found_no_more(self):
        """A's row in the deleted v1 had left HEAD before it, so seeding v1 again doesn't supersede it."""
        self.seed('first')
        self.import_lines([self.concept('A', 'edited')])
        self.delete_v1()
        with override_settings(IMPORT_INDEX_MAX_LINES=1):
            self.seed('second')

        self.assert_each_code_once()


class ResourceImporterModelsTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        # the mapped-codes update of pre-existing concepts is queued to celery, which these tests don't run; a test's
        # own patch of it applies over this one
        patcher = patch('core.importers.models.index_concepts_mapped_codes')
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_base_importer_run_not_implemented(self):
        with self.assertRaises(NotImplementedError):
            BaseImporter(content='{}', username='ocladmin', update_if_exists=False).run()

    def test_base_importer_uses_explicit_user(self):
        user = UserProfileFactory()
        importer = BaseImporter(content='{}', username='ocladmin', update_if_exists=False, user=user)
        self.assertEqual(importer.user, user)

    def test_base_resource_importer_get_resource_type_not_implemented(self):
        with self.assertRaises(NotImplementedError):
            BaseResourceImporter.get_resource_type()

    def test_base_resource_importer_process_not_implemented(self):
        importer = BaseResourceImporter({'id': 'x'}, UserProfileFactory())
        with self.assertRaises(NotImplementedError):
            importer.process()

    def test_base_resource_importer_exists_defaults_false(self):
        importer = BaseResourceImporter({'id': 'x'}, UserProfileFactory())
        self.assertFalse(importer.exists())

    def test_base_resource_importer_get_owner_type_filter_user(self):
        importer = OrganizationImporter({'owner_type': 'User'}, UserProfileFactory())
        self.assertEqual(importer.get_owner_type_filter(), 'user__username')

    def test_base_resource_importer_get_owner_user(self):
        owner_user = UserProfileFactory()
        importer = OrganizationImporter({'owner_type': 'User', 'owner': owner_user.username}, owner_user)
        self.assertEqual(importer.get_owner(), owner_user)

    def test_base_resource_importer_clean_invalid_returns_false(self):
        importer = OrganizationImporter({}, UserProfileFactory())
        self.assertFalse(importer.clean())

    def test_organization_importer_delete_permission_denied(self):
        org = OrganizationFactory(mnemonic='PermOrg')
        user = UserProfileFactory()
        importer = OrganizationImporter({'id': 'PermOrg'}, user)
        self.assertEqual(importer.delete(), PERMISSION_DENIED)
        self.assertTrue(Organization.objects.filter(mnemonic=org.mnemonic).exists())

    def test_organization_importer_delete_refuses_a_plain_member(self):
        org = OrganizationFactory(mnemonic='MemberOrg')
        member = UserProfileFactory(organizations=[org])

        self.assertEqual(OrganizationImporter({'id': 'MemberOrg'}, member).delete(), PERMISSION_DENIED)
        self.assertTrue(Organization.objects.filter(mnemonic='MemberOrg').exists())

    def test_organization_importer_delete_by_an_admin(self):
        admin = UserProfileFactory()
        OrganizationFactory(mnemonic='AdminOrg', created_by=admin, updated_by=admin)

        self.assertEqual(OrganizationImporter({'id': 'AdminOrg'}, admin, False).delete(), None)
        self.assertTrue(Organization.objects.filter(mnemonic='AdminOrg').exists())

        self.assertEqual(OrganizationImporter({'id': 'AdminOrg'}, admin, True).delete(), DELETED)
        self.assertFalse(Organization.objects.filter(mnemonic='AdminOrg').exists())

        OrganizationFactory(mnemonic='FailingOrg', created_by=admin, updated_by=admin)
        with patch('core.importers.models.delete_organization', return_value=False):
            self.assertEqual(OrganizationImporter({'id': 'FailingOrg'}, admin, True).delete(), FAILED)

    def test_organization_importer_does_not_create_org_whose_name_differs_only_in_case(self):
        OrganizationFactory(mnemonic='TwinOrg')
        importer = OrganizationImporter({'id': 'twinorg', 'name': 'Twin'}, UserProfileFactory())
        importer.parse()

        self.assertEqual(importer.process(), FAILED)
        self.assertFalse(Organization.objects.filter(mnemonic='twinorg').exists())

    def test_organization_importer_delete_not_found(self):
        importer = OrganizationImporter({'id': 'DoesNotExist'}, UserProfileFactory())
        self.assertEqual(importer.delete(), NOT_FOUND)

    def test_source_importer_process_permission_denied(self):
        org = OrganizationFactory(mnemonic='PermOrgSrc')
        user = UserProfileFactory()
        importer = SourceImporter(
            {'id': 'perm-src', 'name': 'Perm Source', 'owner_type': 'Organization', 'owner': org.mnemonic}, user
        )
        result = importer.run()
        self.assertEqual(result, PERMISSION_DENIED)

    def test_importers_store_public_edit_as_view(self):
        admin = UserProfile.objects.get(username='ocladmin')

        OrganizationImporter({'id': 'EditOrg', 'name': 'Edit Org', 'public_access': 'Edit'}, admin).run()
        SourceImporter(
            {'id': 'edit-src', 'name': 'Edit Source', 'owner_type': 'Organization', 'owner': 'EditOrg',
             'public_access': 'Edit'},
            admin
        ).run()

        self.assertEqual(Organization.objects.get(mnemonic='EditOrg').public_access, 'View')
        self.assertEqual(Source.objects.get(mnemonic='edit-src').public_access, 'View')

    def test_source_importer_creates_a_supplement(self):
        admin = UserProfile.objects.get(username='ocladmin')
        OrganizationFactory(mnemonic='SuppOrg')
        supplement = {
            'id': 'icd10-fr', 'name': 'ICD-10 fr', 'owner_type': 'Organization', 'owner': 'SuppOrg',
            'content_type': 'supplement', 'supplements': 'http://hl7.org/fhir/sid/icd-10|2019',
            'supplement_type': 'lang-pack', 'supplement_global': False}

        self.assertEqual(SourceImporter(supplement, admin).run(), CREATED)
        source = Source.objects.get(mnemonic='icd10-fr')
        self.assertEqual(
            [source.supplements, source.supplement_type, source.supplement_global],
            ['http://hl7.org/fhir/sid/icd-10|2019', 'lang-pack', False])

        result = SourceImporter({**supplement, 'id': 'icd10-pt', 'supplements': None}, admin).run()
        self.assertIn('supplements', result)
        self.assertFalse(Source.objects.filter(mnemonic='icd10-pt').exists())

    def test_source_importer_delete_not_found(self):
        importer = SourceImporter(
            {'id': 'no-such-source', 'owner_type': 'Organization', 'owner': 'NoSuchOrg'}, UserProfileFactory()
        )
        self.assertEqual(importer.delete(), NOT_FOUND)

    def test_source_importer_delete_permission_denied(self):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PermOrgSrcDel'), mnemonic='PermSrcDel'
        )
        user = UserProfileFactory()
        importer = SourceImporter(
            {'id': source.mnemonic, 'owner_type': 'Organization', 'owner': source.organization.mnemonic}, user
        )
        self.assertEqual(importer.delete(), PERMISSION_DENIED)

    @patch('core.common.models.delete_s3_objects')
    def test_source_importer_delete_success(self, _delete_s3_objects_mock):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='DelOrgSrc'), mnemonic='DelSrc'
        )
        admin = UserProfile.objects.get(username='ocladmin')
        line = {'id': source.mnemonic, 'owner_type': 'Organization', 'owner': source.organization.mnemonic}

        self.assertIsNone(SourceImporter(dict(line), admin, False).delete())
        self.assertTrue(Source.objects.filter(id=source.id).exists())

        self.assertEqual(SourceImporter(dict(line), admin, True).delete(), DELETED)

    def test_source_version_importer_process_permission_denied(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='PermOrgSrcVer'))
        user = UserProfileFactory()
        importer = SourceVersionImporter(
            {
                'id': 'v1', 'source': source.mnemonic, 'owner_type': 'Organization',
                'owner': source.organization.mnemonic},
            user
        )
        self.assertEqual(importer.run(), PERMISSION_DENIED)

    def test_collection_importer_process_permission_denied(self):
        org = OrganizationFactory(mnemonic='PermOrgColl')
        user = UserProfileFactory()
        importer = CollectionImporter(
            {'id': 'perm-coll', 'name': 'Perm Collection', 'owner_type': 'Organization', 'owner': org.mnemonic}, user
        )
        self.assertEqual(importer.run(), PERMISSION_DENIED)

    def test_collection_importer_delete_permission_denied(self):
        collection = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='PermOrgCollDel'), mnemonic='PermCollDel'
        )
        user = UserProfileFactory()
        importer = CollectionImporter(
            {'id': collection.mnemonic, 'owner_type': 'Organization', 'owner': collection.organization.mnemonic}, user
        )
        self.assertEqual(importer.delete(), PERMISSION_DENIED)

    def test_collection_importer_delete_not_found(self):
        importer = CollectionImporter(
            {'id': 'no-such-collection', 'owner_type': 'Organization', 'owner': 'NoSuchOrg'}, UserProfileFactory()
        )
        self.assertEqual(importer.delete(), NOT_FOUND)

    @patch('core.common.models.delete_s3_objects')
    def test_collection_importer_delete_success(self, _delete_s3_objects_mock):
        collection = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='DelOrgColl'), mnemonic='DelColl'
        )
        admin = UserProfile.objects.get(username='ocladmin')
        line = {'id': collection.mnemonic, 'owner_type': 'Organization', 'owner': collection.organization.mnemonic}

        self.assertIsNone(CollectionImporter(dict(line), admin, False).delete())
        self.assertTrue(Collection.objects.filter(id=collection.id).exists())

        self.assertEqual(CollectionImporter(dict(line), admin, True).delete(), DELETED)

    def test_reference_importer_delete_without_update_if_exists_leaves_references_alone(self):
        """A delete line for references that exist changes nothing unless the import may update."""
        reference = Mock(id=1)
        collection = Mock(has_edit_access=Mock(return_value=True))
        collection.references.exists.return_value = True
        collection.references.filter.return_value = [reference]
        for expressions in (['*'], ['/orgs/O/sources/S/concepts/C/']):
            for update_if_exists, result in ((False, None), (True, DELETED)):
                collection.reset_mock()
                importer = ReferenceImporter(
                    {'collection': 'C', 'owner': 'O', 'owner_type': 'Organization',
                     'data': {'expressions': expressions}},
                    UserProfileFactory(), update_if_exists)
                with patch.object(ReferenceImporter, 'get_queryset', return_value=Mock(first=Mock(
                        return_value=collection))), patch.object(ReferenceImporter, 'get_write_refusal',
                                                                 return_value=None):
                    self.assertEqual(importer.delete(), result, (expressions, update_if_exists))
                changed = collection.delete_references.called or collection.remove_references.called
                self.assertEqual(changed, update_if_exists, (expressions, update_if_exists))

    def test_collection_version_importer_process_permission_denied(self):
        collection = OrganizationCollectionFactory(organization=OrganizationFactory(mnemonic='PermOrgCollVer'))
        user = UserProfileFactory()
        importer = CollectionVersionImporter(
            {
                'id': 'v1', 'collection': collection.mnemonic, 'owner_type': 'Organization',
                'owner': collection.organization.mnemonic
            },
            user
        )
        self.assertEqual(importer.run(), PERMISSION_DENIED)

    def test_concept_importer_clean_invalid_returns_false(self):
        importer = ConceptImporter({}, UserProfileFactory(), False)
        self.assertFalse(importer.clean())

    def test_concept_importer_process_parent_not_found(self):
        user = UserProfile.objects.get(username='ocladmin')
        importer = ConceptImporter(
            {
                'id': 'orphan', 'concept_class': 'Misc', 'datatype': 'None', 'owner_type': 'Organization',
                'owner': 'NoSuchOrg', 'source': 'NoSuchSource',
                'names': [{'name': 'orphan', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
            },
            user, False
        )
        result = importer.run()
        self.assertEqual(result, {'source': 'Not Found'})

    def test_concept_importer_delete_invalid_returns_false(self):
        importer = ConceptImporter({}, UserProfileFactory(), False)
        self.assertFalse(importer.delete())

    def test_concept_importer_delete_not_found(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ConceptDelOrg'))
        admin = UserProfile.objects.get(username='ocladmin')
        importer = ConceptImporter(
            {
                'id': 'missing-concept', 'concept_class': 'Misc', 'datatype': 'None',
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            admin, False
        )
        self.assertEqual(importer.delete(), NOT_FOUND)

    def test_concept_importer_delete_permission_denied(self):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='ConceptDelPermOrg'), public_access=ACCESS_TYPE_NONE)
        concept = ConceptFactory(parent=source, mnemonic='ToDelete')
        user = UserProfileFactory()
        importer = ConceptImporter(
            {
                'id': concept.mnemonic, 'concept_class': concept.concept_class, 'datatype': concept.datatype,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            user, False
        )
        self.assertEqual(importer.delete(), PERMISSION_DENIED)

    def test_concept_importer_without_update_if_exists_still_denies_a_user_without_edit_access(self):
        """A user who can't edit the source learns nothing about what it holds: permission denied, not existing."""
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='ConceptNoEditOrg'), public_access=ACCESS_TYPE_NONE)
        concept = ConceptFactory(parent=source, mnemonic='Private')
        importer = ConceptImporter(
            {
                'id': concept.mnemonic, 'concept_class': concept.concept_class, 'datatype': concept.datatype,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            UserProfileFactory(), False
        )
        self.assertEqual(importer.run(), PERMISSION_DENIED)

    def test_concept_importer_process_with_update_comment_and_skip_hierarchy(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ConceptCommentOrg'))
        admin = UserProfile.objects.get(username='ocladmin')
        importer = ConceptImporter(
            {
                'id': 'commented', 'concept_class': 'Misc', 'datatype': 'None',
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
                'update_comment': 'initial import',
                'names': [
                    {'name': 'commented', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
            },
            admin, False, skip_hierarchy_tasks=True
        )
        result = importer.run()
        self.assertEqual(result, CREATED)

    def test_concept_importer_fails_a_line_whose_id_more_than_one_concept_has(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ConceptTwinsOrg'))
        concept = ConceptFactory(parent=source, mnemonic='twin')
        twin = ConceptFactory(parent=source, mnemonic='twin', version='twin')
        admin = UserProfile.objects.get(username='ocladmin')
        line = {
            'id': 'twin', 'concept_class': 'Misc', 'datatype': 'None', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'names': [{'name': 'twin', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
        }
        error = {'__all__': [CONCEPT_IMPORT_ID_MATCHES_MANY.format('twin')]}

        self.assertEqual(ConceptImporter(dict(line), admin, True).run(), error)
        self.assertEqual(ConceptImporter(dict(line), admin, True).delete(), error)

        self.assertEqual(concept.versions.count(), 1)
        self.assertEqual(twin.versions.count(), 1)
        self.assertFalse(concept.get_latest_version().retired)

        Concept.objects.filter(id=twin.id).update(retired=True)  # a retired duplicate leaves no doubt
        self.assertEqual(ConceptImporter(dict(line), admin, True).run(), UPDATED)
        self.assertEqual(concept.versions.count(), 2)
        self.assertEqual(twin.versions.count(), 1)

    def test_concept_importer_writes_the_live_twin_when_the_lower_id_one_is_retired(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='RetiredLowerTwinOrg'))
        lower = ConceptFactory(parent=source, mnemonic='twin')
        higher = ConceptFactory(parent=source, mnemonic='twin', version='twin')
        Concept.objects.filter(id=lower.id).update(retired=True)  # the user retires the lower-id duplicate
        Concept.objects.filter(id=higher.id).update(uri=lower.uri)
        line = {
            'id': 'twin', 'concept_class': 'Misc', 'datatype': 'Text', 'retired': False,
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'names': [{'name': 'twin', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}]}
        admin = UserProfile.objects.get(username='ocladmin')

        self.assertEqual(ConceptImporter(dict(line), admin, True).run(), UPDATED)
        self.assertEqual(ConceptImporter({**line, 'datatype': 'Numeric'}, admin, True).run(), UPDATED)

        self.assertEqual((higher.versions.count(), lower.versions.count()), (3, 1))
        self.assertTrue(Concept.objects.get(id=lower.id).retired)
        self.assertEqual(Concept.get_versioned_objects_by_uri([lower.uri]), {lower.uri: (higher.id, source.id)})
        self.assertEqual(list(Concept.get_hierarchy_concepts([lower.uri])), [higher])

    def test_mapping_line_links_the_concept_a_concept_line_writes(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MappingTwinOrg'))
        dropped = ConceptFactory(parent=source, mnemonic='twin')
        kept = ConceptFactory(parent=source, mnemonic='twin', version='twin')
        Concept.objects.filter(id=kept.id).update(uri=dropped.uri)
        Concept.objects.filter(id=dropped.id).update(is_active=False)
        target = ConceptFactory(parent=source, mnemonic='target')
        line = {
            'map_type': 'Same As', 'from_concept_url': dropped.uri, 'to_concept_url': target.uri,
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic}
        admin = UserProfile.objects.get(username='ocladmin')

        self.assertEqual(MappingImporter(dict(line), admin, True).run(), CREATED)
        mapping = Mapping.objects.get(parent=source, id=F('versioned_object_id'))
        self.assertEqual(mapping.from_concept.versioned_object_id, kept.id)
        self.assertTrue(MappingImporter(dict(line), admin, True).exists())  # its update finds the same mapping

    def test_concept_importer_keeps_a_concepts_own_parents_when_a_retired_twin_has_others(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ConceptTwinParentsOrg'))
        parent, twins_parent = (ConceptFactory(parent=source, mnemonic=mnemonic) for mnemonic in ('P1', 'P2'))
        concept = ConceptFactory(parent=source, mnemonic='twin')
        twin = ConceptFactory(parent=source, mnemonic='twin', version='twin', retired=True)
        line = {
            'id': 'twin', 'concept_class': 'Misc', 'datatype': 'None', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'names': [{'name': 'twin', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
        }
        admin = UserProfile.objects.get(username='ocladmin')
        self.assertEqual(ConceptImporter({**line, 'parent_concept_urls': [parent.uri]}, admin, True).run(), UPDATED)
        twin.get_latest_version().parent_concepts.add(twins_parent.get_latest_version())
        self.assertLess(twin.get_latest_version().id, concept.get_latest_version().id)

        self.assertEqual(ConceptImporter({**line, 'datatype': 'Text'}, admin, True).run(), UPDATED)

        self.assertEqual(concept.get_latest_version().datatype, 'Text')
        self.assertEqual(concept.get_latest_version().parent_concept_urls, [parent.uri])

    def test_concept_importer_reads_the_concepts_with_a_lines_id_once(self):
        concept = ConceptFactory()
        importer = ConceptImporter(
            {'id': concept.mnemonic, 'owner_type': 'Organization', 'owner': concept.parent.organization.mnemonic,
             'source': concept.parent.mnemonic}, UserProfile.objects.get(username='ocladmin'), True)
        self.assertTrue(importer.exists())

        with self.assertNumQueries(1):
            self.assertIsNone(importer.get_twins_error())
            self.assertEqual(importer.get_queryset().first(), concept)

    def test_concept_importer_writes_the_active_concept_its_hierarchy_resolves_to(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ConceptDroppedTwinOrg'))
        dropped = ConceptFactory(parent=source, mnemonic='twin')
        kept = ConceptFactory(parent=source, mnemonic='twin', version='twin')
        Concept.objects.filter(id=kept.id).update(uri=dropped.uri)
        Concept.objects.filter(id=dropped.id).update(is_active=False)
        line = {
            'id': 'twin', 'concept_class': 'Misc', 'datatype': 'None', 'owner_type': 'Organization',
            'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'names': [{'name': 'twin', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
        }

        self.assertEqual(
            ConceptImporter(dict(line), UserProfile.objects.get(username='ocladmin'), True).run(), UPDATED)

        self.assertEqual(kept.versions.count(), 2)
        self.assertEqual(dropped.versions.count(), 1)
        self.assertEqual(Concept.get_versioned_objects_by_uri([dropped.uri]), {dropped.uri: (kept.id, source.id)})
        self.assertEqual(list(Concept.get_hierarchy_concepts([dropped.uri])), [kept])

    def test_concept_importer_writes_the_lowest_id_concept(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ConceptOrderOrg'))
        concept = ConceptFactory(parent=source, mnemonic='c1')
        importer = ConceptImporter(
            {'id': 'c1', 'owner_type': 'Organization', 'owner': source.organization.mnemonic,
             'source': source.mnemonic}, UserProfile.objects.get(username='ocladmin'), True)

        self.assertEqual(importer.get_queryset().query.order_by, ('-is_active', 'retired', 'id'))
        self.assertEqual(list(importer.get_queryset()), [concept])

    def test_mapping_importer_clean_invalid_returns_false(self):
        importer = MappingImporter({}, UserProfileFactory(), False)
        self.assertFalse(importer.clean())

    def test_mapping_importer_delete_invalid_returns_false(self):
        importer = MappingImporter({}, UserProfileFactory(), False)
        self.assertFalse(importer.delete())

    def test_mapping_importer_process_permission_denied(self):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='MapPermOrg'), public_access=ACCESS_TYPE_NONE)
        concept1 = ConceptFactory(parent=source, mnemonic='MapFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='MapTo')
        user = UserProfileFactory()
        importer = MappingImporter(
            {
                'map_type': 'Same As',
                'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            user, False
        )
        self.assertEqual(importer.run(), PERMISSION_DENIED)

    def test_mapping_importer_delete_not_found(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapDelOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='MapDelFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='MapDelTo')
        admin = UserProfile.objects.get(username='ocladmin')
        importer = MappingImporter(
            {
                'map_type': 'Same As',
                'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            admin, False
        )
        self.assertEqual(importer.delete(), NOT_FOUND)

    def test_mapping_importer_delete_permission_denied(self):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='MapDelPermOrg'), public_access=ACCESS_TYPE_NONE)
        concept1 = ConceptFactory(parent=source, mnemonic='MapDelPermFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='MapDelPermTo')
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source, map_type='Same As')
        user = UserProfileFactory()
        importer = MappingImporter(
            {
                'map_type': 'Same As',
                'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            user, False
        )
        self.assertEqual(importer.delete(), PERMISSION_DENIED)

    def test_mapping_importer_process_with_id_and_update_comment(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapIdOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='MapIdFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='MapIdTo')
        admin = UserProfile.objects.get(username='ocladmin')
        importer = MappingImporter(
            {
                'id': 'custom-mapping-id', 'map_type': 'Same As',
                'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
                'to_source_url': source.url,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
                'update_comment': 'initial mapping',
            },
            admin, False
        )
        result = importer.run()
        self.assertEqual(result, CREATED)
        self.assertTrue(Mapping.objects.filter(mnemonic='custom-mapping-id').exists())

    def test_mapping_importer_process_with_concept_codes(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapCodeOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='CodeFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='CodeTo')
        admin = UserProfile.objects.get(username='ocladmin')
        importer = MappingImporter(
            {
                'map_type': 'Same As',
                'from_concept_url': concept1.uri, 'from_concept_code': concept1.mnemonic,
                'to_concept_code': concept2.mnemonic,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            admin, False
        )
        result = importer.run()
        self.assertEqual(result, CREATED)

    def test_mapping_importer_process_returns_unchanged_for_identical_resubmit(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapUnchangedOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='UnchangedFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='UnchangedTo')
        admin = UserProfile.objects.get(username='ocladmin')
        data = {
            'map_type': 'Same As',
            'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
        }
        MappingImporter(dict(data), admin, False).run()

        importer = MappingImporter(dict(data), admin, True)
        result = importer.run()

        self.assertEqual(result, UNCHANGED)

    def test_mapping_importer_process_picks_non_retired_when_multiple_match(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapMultiOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='MultiFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='MultiTo')
        admin = UserProfile.objects.get(username='ocladmin')
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source, map_type='Same As', retired=True)
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source, map_type='Same As', retired=False)

        importer = MappingImporter(
            {
                'map_type': 'Same As', 'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
                'extras': {'note': 'updated'},
            },
            admin, True
        )
        result = importer.run()
        self.assertIn(result, [CREATED, UPDATED, UNCHANGED])

    def test_reference_importer_get_queryset_is_cached(self):
        collection = OrganizationCollectionFactory(organization=OrganizationFactory(mnemonic='RefCacheOrg'))
        importer = ReferenceImporter(
            {
                'data': {'expressions': []}, 'collection': collection.mnemonic, 'owner_type': 'Organization',
                'owner': collection.organization.mnemonic
            },
            UserProfile.objects.get(username='ocladmin')
        )
        first = importer.get_queryset()
        second = importer.get_queryset()
        self.assertIs(first, second)

    def test_reference_importer_process_permission_denied(self):
        collection = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='RefPermOrg'), public_access=ACCESS_TYPE_NONE)
        user = UserProfileFactory()
        importer = ReferenceImporter(
            {
                'data': {'expressions': []}, 'collection': collection.mnemonic, 'owner_type': 'Organization',
                'owner': collection.organization.mnemonic
            },
            user
        )
        self.assertEqual(importer.process(), PERMISSION_DENIED)

    def test_reference_importer_process_not_found(self):
        importer = ReferenceImporter(
            {
                'data': {'expressions': []}, 'collection': 'NoSuchCollection', 'owner_type': 'Organization',
                'owner': 'NoSuchOrg'
            },
            UserProfile.objects.get(username='ocladmin')
        )
        self.assertEqual(importer.process(), NOT_FOUND)

    def test_reference_importer_process_answers_each_side_of_an_included_and_excluded_address(self):
        uri = ConceptFactory().uri
        admin = UserProfile.objects.get(username='ocladmin')

        def add(collection, data):
            return ReferenceImporter(
                {
                    'data': data, 'collection': collection.mnemonic, 'owner_type': 'Organization',
                    'owner': collection.organization.mnemonic
                },
                admin
            ).process()

        def conflicting(result, exclude):
            return [item['message'][uri]['errors'][0]['conflicting_references'] for item in result['added_pairs']
                    if item['exclude'] is exclude]

        pair = [{'expression': uri}, {'expression': uri, 'exclude': True}]

        collection = OrganizationCollectionFactory()
        self.assertEqual(add(collection, pair), CREATED)
        self.assertEqual(
            sorted(collection.references.filter(expression=uri).values_list('include', flat=True)), [False, True])

        # the exclusion is refused, the inclusion saved
        collection = OrganizationCollectionFactory()
        self.assertEqual(add(collection, [pair[1]]), CREATED)
        excluded = collection.references.get(include=False)

        result = add(collection, pair)

        self.assertEqual(result['added_references_expressions'], [uri])
        self.assertEqual(list(result['errors']), [uri])
        self.assertEqual(result['added_pairs'], [
            {'added': True, 'expression': uri, 'exclude': False},
            {'added': False, 'expression': uri, 'exclude': True, 'message': result['errors'][uri]},
        ])
        self.assertEqual(conflicting(result, True), [[excluded.uri]])

        # both refused: each keeps its own refusal, which `errors` can hold only one of
        collection = OrganizationCollectionFactory()
        self.assertEqual(add(collection, pair), CREATED)
        included, excluded = collection.references.get(include=True), collection.references.get(include=False)

        result = add(collection, pair)

        self.assertEqual(result['added_references_expressions'], [])
        self.assertEqual(list(result['errors']), [uri])
        self.assertEqual(
            [(item['added'], item['exclude']) for item in result['added_pairs']], [(False, False), (False, True)])
        self.assertEqual(conflicting(result, False), [[included.uri]])
        self.assertEqual(conflicting(result, True), [[excluded.uri]])

        # without a pair, as before
        other = ConceptFactory().uri
        self.assertEqual(add(collection, [{'expression': other}]), CREATED)
        result = add(collection, [{'expression': other}])
        self.assertEqual(set(result), {'errors', 'added_references_expressions'})
        self.assertEqual(list(result['errors']), [other])

    def test_reference_importer_delete_not_found_no_collection(self):
        importer = ReferenceImporter(
            {'data': {}, 'collection': 'NoSuchCollection', 'owner_type': 'Organization', 'owner': 'NoSuchOrg'},
            UserProfile.objects.get(username='ocladmin')
        )
        self.assertEqual(importer.delete(), NOT_FOUND)

    def test_reference_importer_delete_permission_denied(self):
        collection = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='RefDelPermOrg'), public_access=ACCESS_TYPE_NONE)
        user = UserProfileFactory()
        importer = ReferenceImporter(
            {
                'data': {}, 'collection': collection.mnemonic, 'owner_type': 'Organization',
                'owner': collection.organization.mnemonic
            },
            user
        )
        self.assertEqual(importer.delete(), PERMISSION_DENIED)

    def test_reference_importer_delete_all_not_found_when_no_references(self):
        collection = OrganizationCollectionFactory(organization=OrganizationFactory(mnemonic='RefDelAllOrg'))
        admin = UserProfile.objects.get(username='ocladmin')
        importer = ReferenceImporter(
            {
                'data': {'expressions': ['*']}, 'collection': collection.mnemonic, 'owner_type': 'Organization',
                'owner': collection.organization.mnemonic
            },
            admin
        )
        self.assertEqual(importer.delete(), NOT_FOUND)

    def test_reference_importer_delete_with_cascade_and_transform_filters(self):
        collection = OrganizationCollectionFactory(organization=OrganizationFactory(mnemonic='RefDelCascadeOrg'))
        source = OrganizationSourceFactory(organization=collection.organization, mnemonic='RefDelCascadeSrc')
        concept = ConceptFactory(parent=source, mnemonic='RefDelCascadeConcept')
        admin = UserProfile.objects.get(username='ocladmin')

        add_importer = ReferenceImporter(
            {
                'data': {'expressions': [concept.uri]}, 'collection': collection.mnemonic,
                'owner_type': 'Organization', 'owner': collection.organization.mnemonic
            },
            admin
        )
        add_importer.process()

        delete_importer = ReferenceImporter(
            {
                'data': {'expressions': [concept.uri]}, 'collection': collection.mnemonic,
                'owner_type': 'Organization', 'owner': collection.organization.mnemonic,
                '__cascade': 'sourcemappings', 'transform': 'resourceVersions',
            },
            admin
        )
        result = delete_importer.delete()
        self.assertEqual(result, NOT_FOUND)  # reference has no cascade/transform, so filters exclude it

    def test_handle_item_import_result_invalid(self):
        importer = BulkImportInline('', 'ocladmin', False, input_list=[{'type': 'noop'}])
        importer.handle_item_import_result(False, {'id': 'x'})
        self.assertEqual(importer.invalid, [{'id': 'x', 'errors': {'type': ['This field is required.']}}])

    def test_an_invalid_line_says_which_fields_are_missing(self):
        concept = {'type': 'Concept', 'id': 'T99', 'datatype': 'None', 'owner': 'O', 'source': 'S'}
        mapping = {'type': 'Mapping', 'to_concept_url': '/orgs/O/sources/S/concepts/B/'}
        deletion = {**concept, '__action': 'DELETE'}
        required = ['This field is required.']

        unknown = {**concept, 'type': 'Condept'}

        importer = BulkImportInline('', 'ocladmin', False, input_list=[concept, mapping, deletion, unknown])
        importer.run()

        self.assertEqual(importer.result['json']['invalid'], [
            {**concept, 'errors': {'concept_class': required}},
            {**mapping, 'errors': {'from_concept_url': required, 'map_type': required}},
            {**deletion, 'errors': {'concept_class': required}},
            {**unknown, 'errors': {'type': ['"Condept" can\'t be imported.']}},
        ])
        self.assertEqual(importer.result['report']['invalid'], 4)
        self.assertIn(' | Invalid: 4 | ', importer.result['detailed_summary'])

    def test_handle_item_import_result_failed(self):
        importer = BulkImportInline('', 'ocladmin', False, input_list=[{'type': 'noop'}])
        importer.handle_item_import_result(FAILED, {'id': 'x'})
        self.assertEqual(importer.failed, [{'id': 'x'}])

    def test_handle_item_import_result_unexpected(self):
        importer = BulkImportInline('', 'ocladmin', False, input_list=[{'type': 'noop'}])
        importer.handle_item_import_result('unexpected-value', {'id': 'x'})
        self.assertEqual(importer.others, [{'id': 'x'}])

    def test_run_appends_unknown_item_type(self):
        data = {'no_type_field': True}
        importer = BulkImportInline(json.dumps(data), 'ocladmin', False)
        importer.run()
        self.assertEqual(importer.unknown, [{'no_type_field': True}])

    @patch('core.importers.models.ERRBIT_LOGGER')
    @patch.object(ConceptImporter, 'run', side_effect=Exception('concept boom'))
    def test_run_logs_concept_import_exception(self, _run_mock, errbit_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ExcConceptOrg'))
        data = {
            'type': 'Concept', 'id': 'Boom', 'concept_class': 'Misc', 'datatype': 'None',
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'names': [{'name': 'Boom', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
        }
        importer = BulkImportInline(json.dumps(data), 'ocladmin', False)
        importer.run()

        self.assertEqual(len(importer.failed), 1)
        errbit_mock.log.assert_called_once()

    @patch('core.importers.models.batch_index_resources')
    @patch('core.importers.models.ERRBIT_LOGGER')
    @patch.object(MappingImporter, 'run', side_effect=Exception('mapping boom'))
    def test_run_logs_mapping_import_exception(self, _run_mock, errbit_mock, batch_index_resources_mock):
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ExcMapOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='ExcMapFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='ExcMapTo')
        data = {
            'type': 'Mapping', 'map_type': 'Same As',
            'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
        }
        importer = BulkImportInline(json.dumps(data), 'ocladmin', False)
        importer.run()

        self.assertEqual(len(importer.failed), 1)
        errbit_mock.log.assert_called_once()

    @patch('core.importers.models.batch_index_resources')
    def test_mapping_import_indexes_resources(self, batch_index_resources_mock):
        batch_index_resources_mock.__name__ = 'batch_index_resources'
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapIndexOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='IndexFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='IndexTo')
        data = {
            'type': 'Mapping', 'map_type': 'Same As',
            'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
        }
        importer = BulkImportInline(json.dumps(data), 'ocladmin', False)
        importer.run()

        self.assertEqual(len(importer.created), 1)
        batch_index_resources_mock.apply_async.assert_any_call(
            ('mapping', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)

    def test_organization_importer_process_creates_successfully(self):
        admin = UserProfile.objects.get(username='ocladmin')
        importer = OrganizationImporter({'id': 'NewOrgViaImporter', 'name': 'New Org'}, admin)
        result = importer.run()
        self.assertEqual(result, CREATED)
        self.assertTrue(Organization.objects.filter(mnemonic='NewOrgViaImporter').exists())

    def test_source_importer_delete_records_exception(self):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='SrcDelExcOrg'), mnemonic='SrcDelExc')
        admin = UserProfile.objects.get(username='ocladmin')
        importer = SourceImporter(
            {'id': source.mnemonic, 'owner_type': 'Organization', 'owner': source.organization.mnemonic}, admin, True
        )
        with patch.object(Source, 'delete', side_effect=Exception('delete boom')):
            result = importer.delete()
        self.assertEqual(result, {'errors': ('delete boom',)})

    def test_collection_importer_delete_records_exception(self):
        collection = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='CollDelExcOrg'), mnemonic='CollDelExc'
        )
        admin = UserProfile.objects.get(username='ocladmin')
        importer = CollectionImporter(
            {'id': collection.mnemonic, 'owner_type': 'Organization', 'owner': collection.organization.mnemonic},
            admin, True
        )
        with patch.object(Collection, 'delete', side_effect=Exception('delete boom')):
            result = importer.delete()
        self.assertEqual(result, {'errors': ('delete boom',)})

    def test_concept_importer_delete_records_exception(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ConceptDelExcOrg'))
        concept = ConceptFactory(parent=source, mnemonic='ConceptDelExc')
        admin = UserProfile.objects.get(username='ocladmin')
        importer = ConceptImporter(
            {
                'id': concept.mnemonic, 'concept_class': concept.concept_class, 'datatype': concept.datatype,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            admin, True
        )
        with patch.object(Concept, 'retire', side_effect=Exception('retire boom')):
            result = importer.delete()
        self.assertEqual(result, {'errors': ('retire boom',)})

    def test_mapping_importer_delete_records_exception(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapDelExcOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='MapDelExcFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='MapDelExcTo')
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source, map_type='Same As')
        admin = UserProfile.objects.get(username='ocladmin')
        importer = MappingImporter(
            {
                'map_type': 'Same As', 'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            admin, True
        )
        with patch.object(Mapping, 'retire', side_effect=Exception('retire boom')):
            result = importer.delete()
        self.assertEqual(result, {'errors': ('retire boom',)})

    @patch('core.importers.models.Mapping.persist_new')
    def test_mapping_importer_process_returns_errors_when_persist_fails(self, persist_new_mock):
        persist_new_mock.return_value = Mock(id=None, errors={'to_concept_url': ['invalid']})
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapFailOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='FailFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='FailTo')
        admin = UserProfile.objects.get(username='ocladmin')
        importer = MappingImporter(
            {
                'map_type': 'Same As', 'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            admin, False
        )
        result = importer.run()
        self.assertEqual(result, {'to_concept_url': ['invalid']})

    def test_mapping_importer_process_orders_by_id_when_all_matches_retired(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapAllRetiredOrg'))
        concept1 = ConceptFactory(parent=source, mnemonic='AllRetiredFrom')
        concept2 = ConceptFactory(parent=source, mnemonic='AllRetiredTo')
        admin = UserProfile.objects.get(username='ocladmin')
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source, map_type='Same As', retired=True)
        MappingFactory(from_concept=concept1, to_concept=concept2, parent=source, map_type='Same As', retired=True)

        importer = MappingImporter(
            {
                'map_type': 'Same As', 'from_concept_url': concept1.uri, 'to_concept_url': concept2.uri,
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            admin, True
        )
        result = importer.run()
        self.assertIn(result, [CREATED, UPDATED, UNCHANGED])

    def test_mapping_importer_parse_encodes_concept_codes_with_special_chars(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='MapEncodeOrg2'))
        importer = MappingImporter(
            {
                'map_type': 'Same As', 'from_concept_url': '/x/', 'from_concept_code': 'has/slash',
                'to_concept_code': 'other/slash',
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            },
            UserProfile.objects.get(username='ocladmin'), False
        )
        with patch.object(MappingImporter, 'allowed_fields', MappingImporter.allowed_fields + ['from_concept_code']):
            importer.parse()

        self.assertNotIn('/', importer.data.get('from_concept_code', ''))
        self.assertNotIn('/', importer.data.get('to_concept_code', ''))

    def test_notify_progress_updates_task_summary(self):
        admin = UserProfile.objects.get(username='ocladmin')
        task = Task.objects.create(id='notify-task-id', name='test-task', created_by=admin)
        importer = BulkImportInline('', 'ocladmin', False, input_list=[{'type': 'noop'}])
        importer.self_task_id = task.id
        importer.set_task()
        importer.total = 5
        importer.processed = 2

        importer.notify_progress(force=True)

        task.refresh_from_db()
        self.assertEqual(task.summary['total'], 5)
        self.assertEqual(task.summary['processed'], 2)

    def test_notify_progress_throttled_when_recently_notified(self):
        admin = UserProfile.objects.get(username='ocladmin')
        task = Task.objects.create(id='notify-task-id-2', name='test-task-2', created_by=admin)
        importer = BulkImportInline('', 'ocladmin', False, input_list=[{'type': 'noop'}])
        importer.self_task_id = task.id
        importer.set_task()
        importer.last_progress_notified_at = time.time()

        importer.notify_progress(force=False)

        task.refresh_from_db()
        self.assertIsNone(task.summary)

    def test_organization_importer_process_returns_none_when_already_exists(self):
        org = OrganizationFactory(mnemonic='AlreadyExistsOrg')
        admin = UserProfile.objects.get(username='ocladmin')
        importer = OrganizationImporter({'id': org.mnemonic, 'name': org.name}, admin)
        self.assertIsNone(importer.process())


class BulkImportParallelRunnerTest(OCLTestCase):
    def test_invalid_json(self):
        with self.assertRaises(JSONDecodeError) as ex:
            BulkImportParallelRunner(
                open(
                    os.path.join(os.path.dirname(__file__), '..', 'samples/invalid_import_json.json'), 'r'
                ).read(),
                'ocladmin', True
            )
        self.assertEqual(ex.exception.msg, 'Expecting property name enclosed in double quotes')

    def test_make_parts(self):
        importer = BulkImportParallelRunner(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/sample_ocldev.json'), 'r'
            ).read(),
            'ocladmin', True
        )

        self.assertEqual(len(importer.parts), 7)
        self.assertEqual(len(importer.parts[0]), 2)
        self.assertEqual(len(importer.parts[1]), 2)
        self.assertEqual(len(importer.parts[2]), 1)
        self.assertEqual(len(importer.parts[3]), 23)
        self.assertEqual(len(importer.parts[4]), 22)
        self.assertEqual(len(importer.parts[5]), 2)
        self.assertEqual(len(importer.parts[6]), 12)
        self.assertEqual([part['type'] for part in importer.parts[0]], ['Organization', 'Organization'])
        self.assertEqual([part['type'] for part in importer.parts[1]], ['Source', 'Source'])
        self.assertEqual([part['type'] for part in importer.parts[2]], ['Source Version'])
        self.assertEqual(list({part['type'] for part in importer.parts[3]}), ['Concept'])
        self.assertEqual(list({part['type'] for part in importer.parts[4]}), ['Mapping'])
        self.assertEqual([part['type'] for part in importer.parts[5]], ['Source Version', 'Source Version'])
        self.assertEqual(list({part['type'] for part in importer.parts[6]}), ['Concept'])

    @patch('core.importers.models.app.control')
    def test_is_any_process_alive(self, celery_app_mock):
        importer = BulkImportParallelRunner(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/sample_ocldev.json'), 'r'
            ).read(),
            'ocladmin', True
        )
        self.assertFalse(importer.is_any_process_alive())

        importer.groups = [
            Mock(ready=Mock(return_value=True)),
            Mock(ready=Mock(return_value=True)),
        ]
        self.assertFalse(importer.is_any_process_alive())

        # worker1 and worker2 failed after processing some jobs and/or part of started jobs
        # worker3 finished everything
        importer.tasks = [
            Mock(task_id='task1', worker='worker1', status='SUCCESS'),
            Mock(task_id='task2', worker='worker1', status='FAILED'),
            Mock(task_id='task3', worker='worker1', status='STARTED'),
            Mock(task_id='task4', worker='worker1', status='STARTED'),
            Mock(task_id='task5', worker='worker2', status='PENDING'),
            Mock(task_id='task6', worker='worker2', status='STARTED'),
            Mock(task_id='task7', worker='worker3', status='SUCCESS'),
        ]

        celery_app_mock.ping = Mock(return_value=[])

        importer.groups = [
            Mock(ready=Mock(return_value=True)),
            Mock(ready=Mock(return_value=False)),
        ]
        self.assertFalse(importer.is_any_process_alive())
        self.assertCountEqual(celery_app_mock.ping.call_args[1]['destination'], ['worker1', 'worker2'])

        # worker1 is up
        celery_app_mock.ping = Mock(return_value=[{'worker1': {'ping': 'ok'}}])

        self.assertTrue(importer.is_any_process_alive())
        self.assertCountEqual(celery_app_mock.ping.call_args[1]['destination'], ['worker1', 'worker2'])

        # worker1 and worker2 both are up
        celery_app_mock.ping = Mock(return_value=[{'worker1': {'ping': 'ok'}}, {'worker2': {'ping': 'ok'}}])

        self.assertTrue(importer.is_any_process_alive())
        self.assertCountEqual(celery_app_mock.ping.call_args[1]['destination'], ['worker1', 'worker2'])

    def test_get_overall_tasks_progress(self):
        Task(id='task1', name='sub_task', summary={'processed': 100, 'total': 200}).save()
        Task(id='task2', name='sub_task', summary={'processed': 50, 'total': 100}).save()
        importer = BulkImportParallelRunner(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/sample_ocldev.json'), 'r'
            ).read(),
            'ocladmin', True
        )
        self.assertEqual(importer.get_overall_tasks_progress(), 0)
        importer.tasks = [Mock(task_id='task1'), Mock(task_id='task2')]
        self.assertEqual(importer.get_overall_tasks_progress(), 150)

    def test_update_elapsed_seconds(self):
        importer = BulkImportParallelRunner(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/sample_ocldev.json'), 'r'
            ).read(),
            'ocladmin', True
        )
        self.assertIsNotNone(importer.start_time)
        self.assertEqual(importer.elapsed_seconds, 0)
        importer.update_elapsed_seconds()
        self.assertTrue(importer.elapsed_seconds > 0)

    def test_notify_progress(self):
        task = Task(id='task-id', name='bulk_import')
        task.save()
        Task(id='task-1', name='sub_task', summary={
            'processed': 100, 'total': 200, 'created': 90, 'invalid': 4, 'failed': 1, 'unchanged': 5}).save()
        Task(id='task-2', name='sub_task', summary={
            'processed': 50, 'total': 100, 'created': 30, 'updated': 18, 'deleted': 1, 'invalid': 1}).save()
        Task(id='task-3', name='sub_task').save()  # not started yet

        importer = BulkImportParallelRunner(
            open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/sample_ocldev.json'), 'r'
            ).read(),
            'ocladmin', True, None, 'task-id'
        )
        importer.tasks = [Mock(task_id='task-1'), Mock(task_id='task-2'), Mock(task_id='task-3')]
        importer.isolated_version_results = {'invalid': [{'type': 'Source Version'}]}
        now = 1607346541.793877  # datetime.datetime(2020, 12, 7, 13, 09, 1, 793877) UTC
        importer.start_time = now
        importer.elapsed_seconds = 10.45
        importer.notify_progress()

        task.refresh_from_db()
        self.assertEqual(task.summary, {
            'processed': 151, 'total': 64, 'created': 120, 'updated': 18, 'deleted': 1, 'invalid': 6, 'failed': 1,
            'exists': 0, 'not_found': 0, 'permission_denied': 0, 'unchanged': 5})

    def test_detailed_summary_counts_failed_and_invalid_lines(self):
        importer = BulkImportParallelRunner(json.dumps({'type': 'Concept', 'id': 'A'}), 'ocladmin', True)
        result = {
            'total': 3, 'processed': 3, 'created': [{}], 'updated': [], 'invalid': [{}], 'exists': [], 'failed': [{}],
            'exception': [], 'deleted': [], 'not_found': [{}], 'others': [], 'unknown': [], 'permission_denied': [],
            'unchanged': [], 'elapsed_seconds': 1}
        importer.tasks = [Mock(result={'json': result})]

        self.assertIn(' | Processed: 3/3 | Created: 1 | Invalid: 1 | Failed: 1 | Time: ', importer.detailed_summary)
        self.assertEqual(importer.report['not_found'], 1)

    def test_notify_progress_includes_hierarchy_reconciliation_step(self):
        task = Task(id='task-id', name='bulk_import')
        task.save()
        Task(id='task-1', name='sub_task', summary={'processed': 100, 'total': 200}).save()
        Task(id='task-2', name='sub_task', summary={'processed': 50, 'total': 100}).save()

        content = json.dumps({
            "type": "Concept", "id": "ChildConcept",
            "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
            "parent_concept_urls": ["/orgs/TestOrg/sources/TestSource/concepts/ParentConcept/"]
        })
        importer = BulkImportParallelRunner(content, 'ocladmin', True, None, 'task-id')
        importer.tasks = [Mock(task_id='task-1'), Mock(task_id='task-2')]

        importer.notify_progress()
        task.refresh_from_db()
        self.assertEqual(task.summary, {**task.summary, 'processed': 150, 'total': 2})

        importer.hierarchy_reconciliation_done = True
        importer.notify_progress()
        task.refresh_from_db()
        self.assertEqual(task.summary, {**task.summary, 'processed': 151, 'total': 2})

    @override_settings(IMPORT_INDEX_MAX_LINES=1)
    def test_index_defaults_to_whether_the_import_is_within_the_limit(self):
        Task(id='limit-task-id', name='bulk_import').save()
        one_line = json.dumps({"type": "Concept", "id": "C1", "owner": "TestOrg", "owner_type": "Organization"})
        two_lines = one_line + '\n' + one_line.replace('"C1"', '"C2"')

        self.assertIs(BulkImportParallelRunner(one_line, 'ocladmin', True, None, 'limit-task-id').index, True)
        self.assertIs(BulkImportParallelRunner(two_lines, 'ocladmin', True, None, 'limit-task-id').index, False)
        self.assertIs(BulkImportParallelRunner(two_lines, 'ocladmin', True, None, 'limit-task-id', True).index, True)
        self.assertIs(BulkImportParallelRunner(one_line, 'ocladmin', True, None, 'limit-task-id', False).index, False)

    @patch('core.importers.models.bulk_import_parts_inline')
    def test_queue_tasks_passes_index_to_parts(self, bulk_import_parts_inline_mock):
        Task(id='runner-task-id', name='bulk_import').save()
        concept = {"type": "Concept", "id": "C1", "owner": "TestOrg", "owner_type": "Organization", "source": "S1"}

        for index in [True, False]:
            bulk_import_parts_inline_mock.reset_mock()
            importer = BulkImportParallelRunner(json.dumps(concept), 'ocladmin', True, None, 'runner-task-id', index)
            importer.queue_tasks([concept], True)
            bulk_import_parts_inline_mock.s.assert_called_once_with([concept], 'ocladmin', True, index, False)

    def test_celery_once_lock_key_matches_the_task_key(self):
        """Revoking an import clears its celery_once lock under the key get_bulk_import_celery_once_lock_key rebuilds
        from the task's args, so it must match the key the task locked, whichever args were sent."""
        for task, args, kwargs in [
                (bulk_import_parallel_inline, ('content', 'ocladmin', True, 5, False), {}),
                (bulk_import_parallel_inline, ('content', 'ocladmin', True, 5), {}),  # sent before `index` existed
                (bulk_import_parallel_inline, ('content', 'ocladmin', True), {}),  # threads left to its default
                (bulk_import_parallel_inline, ('content', 'ocladmin', True), {'index': False}),
                (bulk_import_parallel_inline, (), {'to_import': 'content', 'username': 'ocladmin',
                                                   'update_if_exists': True}),
                (bulk_import_inline, ('content', 'ocladmin', True, False), {}),
                (bulk_import_inline, ('content', 'ocladmin', True), {}),
                (bulk_import, ('content', 'ocladmin', True), {}),
                (bulk_import_new, ('path', 'ocladmin', 'users', 'ocladmin', 'npm', False), {}),
        ]:
            result = Mock(args=list(args), kwargs=kwargs)
            result.name = task.name

            self.assertEqual(get_bulk_import_celery_once_lock_key(result), task.get_key(args, kwargs))

        result = Mock(args=['content', 'ocladmin', True, False], kwargs={})
        result.name = bulk_import_parts_inline.name
        self.assertIsNone(get_bulk_import_celery_once_lock_key(result))  # takes no celery_once lock

    def test_chunker_list(self):
        self.assertEqual(
            list(BulkImportParallelRunner.chunker_list([1, 2, 3], 3, False)), [[1], [2], [3]]
        )
        self.assertEqual(
            list(BulkImportParallelRunner.chunker_list([1, 2, 3], 2, False)), [[1, 2], [3]]
        )
        self.assertEqual(
            list(BulkImportParallelRunner.chunker_list([1, 2, 3], 1, False)), [[1, 2, 3]]
        )

        concepts = [
            {"type": "Concept", "id": "A", "update_comment": "A.1"},
            {"type": "Concept", "id": "B", "update_comment": "B.1"},
            {"type": "Concept", "id": "A", "update_comment": "A.2"},
            {"type": "Concept", "id": "C", "update_comment": "C.1"},
            {"type": "Concept", "id": "B", "update_comment": "B.2"},
            {"type": "Concept", "id": "B", "update_comment": "B.3"},
            {"type": "Concept", "id": "A", "update_comment": "A.3"}
        ]

        self.assertEqual(
            list(BulkImportParallelRunner.chunker_list(concepts, 1, True)),
            [
                [
                    {"type": "Concept", "id": "A", "update_comment": "A.1"},
                    {"type": "Concept", "id": "A", "update_comment": "A.2"},
                    {"type": "Concept", "id": "A", "update_comment": "A.3"},
                    {"type": "Concept", "id": "B", "update_comment": "B.1"},
                    {"type": "Concept", "id": "B", "update_comment": "B.2"},
                    {"type": "Concept", "id": "B", "update_comment": "B.3"},
                    {"type": "Concept", "id": "C", "update_comment": "C.1"},
                ],
            ]
        )

        self.assertEqual(
            list(BulkImportParallelRunner.chunker_list(concepts, 2, True)),
            [
                [
                    {"type": "Concept", "id": "A", "update_comment": "A.1"},
                    {"type": "Concept", "id": "A", "update_comment": "A.2"},
                    {"type": "Concept", "id": "A", "update_comment": "A.3"},
                    {"type": "Concept", "id": "B", "update_comment": "B.1"},
                    {"type": "Concept", "id": "B", "update_comment": "B.2"},
                    {"type": "Concept", "id": "B", "update_comment": "B.3"},
                ],
                [
                    {"type": "Concept", "id": "C", "update_comment": "C.1"},
                ]
            ]
        )

        self.assertEqual(
            list(BulkImportParallelRunner.chunker_list(concepts, 3, True)),
            [
                [
                    {"type": "Concept", "id": "A", "update_comment": "A.1"},
                    {"type": "Concept", "id": "A", "update_comment": "A.2"},
                    {"type": "Concept", "id": "A", "update_comment": "A.3"},
                ],
                [
                    {"type": "Concept", "id": "B", "update_comment": "B.1"},
                    {"type": "Concept", "id": "B", "update_comment": "B.2"},
                    {"type": "Concept", "id": "B", "update_comment": "B.3"},
                ],
                [
                    {"type": "Concept", "id": "C", "update_comment": "C.1"},
                ]
            ]
        )

        self.assertEqual(
            list(BulkImportParallelRunner.chunker_list(concepts, 5, True)),
            [
                [
                    {"type": "Concept", "id": "A", "update_comment": "A.1"},
                    {"type": "Concept", "id": "A", "update_comment": "A.2"},
                    {"type": "Concept", "id": "A", "update_comment": "A.3"},
                ],
                [
                    {"type": "Concept", "id": "B", "update_comment": "B.1"},
                    {"type": "Concept", "id": "B", "update_comment": "B.2"},
                    {"type": "Concept", "id": "B", "update_comment": "B.3"},
                ],
                [
                    {"type": "Concept", "id": "C", "update_comment": "C.1"},
                ]
            ]
        )

    def test_chunker_list_with_missing_or_blank_concept_id(self):
        """A concept line without a usable "id" must not blow up the whole chunking (and hence the whole import).

        Such lines are still valid input for sources with auto-id assignment, and for every other source they are
        rejected later, per line, by the resource importer -- so chunking only needs to keep them in the stream.
        """
        concepts = [
            {"type": "Concept", "id": "B", "update_comment": "B.1"},
            {"type": "Concept", "update_comment": "no-id"},
            {"type": "Concept", "id": "A", "update_comment": "A.1"},
            {"type": "Concept", "id": None, "update_comment": "null-id"},
            {"type": "Concept", "id": "B", "update_comment": "B.2"},
        ]

        # lines keep their order in the file, but for an id's later lines, which move up to its first one
        self.assertEqual(
            BulkImportParallelRunner.chunker_list(concepts, 1, True),
            [
                [
                    {"type": "Concept", "id": "B", "update_comment": "B.1"},
                    {"type": "Concept", "id": "B", "update_comment": "B.2"},
                    {"type": "Concept", "update_comment": "no-id"},
                    {"type": "Concept", "id": "A", "update_comment": "A.1"},
                    {"type": "Concept", "id": None, "update_comment": "null-id"},
                ],
            ]
        )

        # id-less lines are not merged with each other, so they stay spread over the chunks
        self.assertEqual(
            BulkImportParallelRunner.chunker_list(concepts, 5, True),
            [
                [
                    {"type": "Concept", "id": "B", "update_comment": "B.1"},
                    {"type": "Concept", "id": "B", "update_comment": "B.2"},
                ],
                [{"type": "Concept", "update_comment": "no-id"}],
                [{"type": "Concept", "id": "A", "update_comment": "A.1"}],
                [{"type": "Concept", "id": None, "update_comment": "null-id"}],
            ]
        )

        # no line is lost, whatever the number of chunks
        for size in range(1, 8):
            chunks_ = BulkImportParallelRunner.chunker_list(concepts, size, True)
            self.assertEqual(
                sorted(json.dumps(line, sort_keys=True) for chunk in chunks_ for line in chunk),
                sorted(json.dumps(line, sort_keys=True) for line in concepts),
                f'lines lost/duplicated for size={size}'
            )

    def test_chunker_list_for_mappings_without_id(self):
        """Id-less mapping lines that write different mappings are spread over the chunks."""
        mappings = [
            {"type": "Mapping", "map_type": "Has Child", "to_concept_code": "C"},
            {"type": "Mapping", "map_type": "Same As", "to_concept_code": "A"},
            {"type": "Mapping", "map_type": "Same As", "to_concept_code": "B"},
        ]

        self.assertEqual(
            BulkImportParallelRunner.chunker_list(mappings, 2, True), [mappings[:2], mappings[2:]]
        )

    def test_chunker_list_keeps_lines_of_one_mapping_in_one_chunk(self):
        mappings = [
            {"type": "Mapping", "id": "M1", "map_type": "Same As", "update_comment": "M1.1"},
            {"type": "Mapping", "id": "M2", "map_type": "Same As"},
            {"type": "Mapping", "map_type": "Same As", "from_concept_url": "/orgs/O/sources/S/concepts/A/",
             "to_concept_url": "/orgs/O/sources/S/concepts/B/", "update_comment": "A-B.1"},
            {"type": "Mapping", "id": "m1", "map_type": "Same As", "update_comment": "M1.2"},
            {"type": "Mapping", "map_type": "Same As", "from_concept_url": "/orgs/O/sources/S/concepts/A/",
             "to_concept_code": "B", "update_comment": "A-B.2"},
        ]

        for size in range(1, 6):
            chunks_ = BulkImportParallelRunner.chunker_list(mappings, size, True)
            for comment in ('M1', 'A-B'):
                holding = [
                    [line['update_comment'] for line in chunk if line.get('update_comment', '').startswith(comment)]
                    for chunk in chunks_]
                self.assertEqual(
                    [comments for comments in holding if comments], [[f'{comment}.1', f'{comment}.2']],
                    f'{comment} split for size={size}')
            self.assertEqual(sum(len(chunk) for chunk in chunks_), len(mappings))

    def test_mapping_line_key(self):
        self.assertEqual(MappingImporter.get_line_key({'id': 'M1', 'map_type': 'Same As'}), 'id:m1')
        self.assertEqual(
            MappingImporter.get_line_key({
                'map_type': 'Same As', 'from_concept_url': '/orgs/O/sources/S/concepts/A/1/',
                'to_source_url': '/orgs/O/sources/T/', 'to_concept_code': 'B'}),
            'identity|same as|a|b')
        self.assertEqual(MappingImporter.get_line_key({'map_type': 'Same As'}), '')
        ends = {'map_type': 'Same As', 'from_concept_code': 'A', 'to_concept_code': 'B'}
        # the importer reads an id of 0 as none, and matches the mapping by its ends
        self.assertEqual(MappingImporter.get_line_key({**ends, 'id': 0}), MappingImporter.get_line_key(ends))

    def test_line_keys_of_a_code_are_one_however_it_is_written(self):
        source_url = '/orgs/O/sources/S/'
        lines = [
            {'map_type': 'Same As', 'from_concept_url': f'{source_url}concepts/A/', **target} for target in (
                {'to_source_url': source_url, 'to_concept_code': 'A B'},
                {'to_source_url': source_url, 'to_concept_code': 'A%20B'},
                {'to_source_url': source_url, 'to_concept_code': 'A+B'},
                {'to_concept_url': f'{source_url}concepts/A%20B/'},
                {'to_concept_url': f'{source_url}concepts/A%2520B/'},
            )]

        self.assertEqual({MappingImporter.get_line_key(line) for line in lines}, {'identity|same as|a|a b'})
        for code in MappingIdentity.variations('A (B)/50%'):
            for importer in (ConceptImporter, MappingImporter):
                self.assertEqual(
                    importer.get_line_key({'id': code}), importer.get_line_key({'id': 'A (B)/50%'}), code)

    def test_chunker_list_with_non_string_concept_id(self):
        concepts = [
            {"type": "Concept", "id": 2, "update_comment": "2.1"},
            {"type": "Concept", "id": "1", "update_comment": "1.1"},
            {"type": "Concept", "id": 2, "update_comment": "2.2"},
        ]

        # both "2" versions end up in the same chunk even though the id is not a string
        self.assertEqual(
            BulkImportParallelRunner.chunker_list(concepts, 2, True),
            [
                [
                    {"type": "Concept", "id": 2, "update_comment": "2.1"},
                    {"type": "Concept", "id": 2, "update_comment": "2.2"},
                ],
                [
                    {"type": "Concept", "id": "1", "update_comment": "1.1"},
                ],
            ]
        )

    def test_chunker_list_keeps_lines_of_different_resources_in_file_order(self):
        def mapping(mnemonic, **fields):
            return {'type': 'Mapping', 'id': mnemonic, 'map_type': 'SAME-AS', 'from_concept_url': '/orgs/O/sources/S/'
                    'concepts/C1/', 'to_concept_url': '/orgs/O/sources/S/concepts/C2/', **fields}
        lines = [mapping('Z', retired=True), mapping('Y'), mapping('X'), mapping('Z', extras={'a': 1}), {
            'type': 'Mapping', 'map_type': 'SAME-AS'}, mapping('0'), mapping(0)]  # a retire, then its replacement

        self.assertEqual(
            BulkImportParallelRunner.chunker_list(lines, 1, True),
            [[lines[0], lines[3], lines[1], lines[2], lines[4], lines[5], lines[6]]])
        self.assertEqual(ConceptImporter.get_line_key({'id': 0}), '0')

    @responses.activate
    def test_import_subtask_single_resource_per_file(self):
        pass

    @patch('core.importers.models.batch_index_resources', Mock())
    @responses.activate
    def test_import_subtask_multiple_resource_per_file(self):
        with open(os.path.join(os.path.dirname(__file__), '..', 'samples/BI-FY19-baseline.json'), 'rb') \
                as file:
            responses.add(responses.GET, 'http://fetch.com/some/npm/package', body=file.read(), status=200,
                          content_type='application/json', stream=True)

            org_result = ImporterSubtask('http://fetch.com/some/npm/package', 'ocladmin', 'organization',
                                         'OCL', 'Organization', [{'start_index': 0, 'end_index': 2}]).run()
            self.assertIn(IMPORT_TYPE_DELETE_LINE, org_result[0])
            self.assertIn(IMPORT_TYPE_OCL_LINES, org_result[1])  # only a seed imports OCL lines

            source_result = ImporterSubtask('http://fetch.com/some/npm/package', 'ocladmin', 'organization',
                                            'OCL', 'Source', [{'start_index': 0, 'end_index': 1}]).run()
            self.assertEqual(len(source_result), 1)
            self.assertIn(IMPORT_TYPE_OCL_LINES, source_result[0])

            concept_result = ImporterSubtask('http://fetch.com/some/npm/package', 'ocladmin', 'organization',
                                             'OCL', 'Concept', [{'start_index': 5, 'end_index': 10}]).run()
            self.assertEqual(len(concept_result), 5)
            self.assertTrue(all(IMPORT_TYPE_OCL_LINES in result for result in concept_result))

    # ── collect_concept_hierarchy_map ────────────────────────────────────────

    def test_collect_concept_hierarchy_map_basic(self):
        """Concepts with parent_concept_urls are collected; those without are ignored."""
        content = '\n'.join([
            json.dumps({
                "type": "Concept", "id": "ChildConcept",
                "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
                "parent_concept_urls": ["/orgs/TestOrg/sources/TestSource/concepts/ParentConcept/"]
            }),
            json.dumps({
                "type": "Concept", "id": "ParentConcept",
                "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
            }),
        ])
        importer = BulkImportParallelRunner(content, 'ocladmin', True)

        self.assertEqual(
            importer.concept_hierarchy_map,
            {
                '/orgs/TestOrg/sources/TestSource/concepts/ChildConcept/':
                    ['/orgs/TestOrg/sources/TestSource/concepts/ParentConcept/']
            }
        )

    def test_collect_concept_hierarchy_map_encodes_special_chars(self):
        """Concept IDs with special characters (e.g. &) are URL-encoded to match persisted URIs (P2)."""
        content = json.dumps({
            "type": "Concept", "id": "1A40.0&XA8UM1",
            "owner": "OpenMRS-OCL-Squad", "owner_type": "Organization", "source": "ICD-11-CIEL-Bridge",
            "parent_concept_urls": ["/orgs/OpenMRS-OCL-Squad/sources/ICD-11-CIEL-Bridge/concepts/BlockL1-1A0/"]
        })
        importer = BulkImportParallelRunner(content, 'ocladmin', True)

        encoded_uri = '/orgs/OpenMRS-OCL-Squad/sources/ICD-11-CIEL-Bridge/concepts/1A40.0%26XA8UM1/'
        raw_uri     = '/orgs/OpenMRS-OCL-Squad/sources/ICD-11-CIEL-Bridge/concepts/1A40.0&XA8UM1/'

        self.assertIn(encoded_uri, importer.concept_hierarchy_map)
        self.assertNotIn(raw_uri, importer.concept_hierarchy_map)

    def test_collect_concept_hierarchy_map_user_owner_type(self):
        """Concepts owned by a User (not an Org) use /users/ prefix in their URI."""
        content = json.dumps({
            "type": "Concept", "id": "MyConcept",
            "owner": "johndoe", "owner_type": "User", "source": "MySource",
            "parent_concept_urls": ["/users/johndoe/sources/MySource/concepts/RootConcept/"]
        })
        importer = BulkImportParallelRunner(content, 'ocladmin', True)

        self.assertIn('/users/johndoe/sources/MySource/concepts/MyConcept/', importer.concept_hierarchy_map)

    def test_collect_concept_hierarchy_map_ignores_non_concepts(self):
        """Only Concept lines are indexed; Source, Mapping, and Reference lines are ignored."""
        content = '\n'.join([
            json.dumps({"type": "Source", "id": "S1", "owner": "O", "owner_type": "Organization",
                        "parent_concept_urls": ["/orgs/O/sources/S1/concepts/Root/"]}),
            json.dumps({"type": "Mapping", "id": "M1", "owner": "O", "owner_type": "Organization",
                        "source": "S1",
                        "parent_concept_urls": ["/orgs/O/sources/S1/concepts/Root/"]}),
            json.dumps({"type": "Concept", "id": "C1", "owner": "O", "owner_type": "Organization",
                        "source": "S1"}),
        ])
        importer = BulkImportParallelRunner(content, 'ocladmin', True)

        self.assertEqual(importer.concept_hierarchy_map, {})

    def test_collect_concept_hierarchy_map_without_update_if_exists_leaves_existing_concepts_out(self):
        """Concepts the import leaves alone get no links: only the ones it creates are reconciled."""
        org = OrganizationFactory(mnemonic='KeepHierarchyOrg')
        source = OrganizationSourceFactory(organization=org, mnemonic='KeepHierarchy', version='HEAD')
        parent = ConceptFactory(parent=source, mnemonic='Parent')
        existing = ConceptFactory(parent=source, mnemonic='Existing')
        content = '\n'.join(json.dumps({
            'type': 'Concept', 'id': mnemonic, 'owner': org.mnemonic, 'owner_type': 'Organization',
            'source': source.mnemonic, 'parent_concept_urls': [parent.uri]
        }) for mnemonic in ('Existing', 'New'))

        unchecked = BulkImportParallelRunner(content, 'ocladmin', False)
        checked = BulkImportParallelRunner(content, 'ocladmin', True)

        self.assertEqual(unchecked.concept_hierarchy_map, {source.uri + 'concepts/New/': [parent.uri]})
        self.assertEqual(set(checked.concept_hierarchy_map), {existing.uri, source.uri + 'concepts/New/'})
        unchecked.reconcile_hierarchy()
        self.assertFalse(existing.parent_concepts.exists())

    def test_reconcile_hierarchy_without_update_if_exists_links_the_row_that_created_the_concept(self):
        """Of two rows for one new concept, the one reported as existing gives it no links: the creating row does."""
        org = OrganizationFactory(mnemonic='DuplicateRowsOrg')
        source = OrganizationSourceFactory(organization=org, mnemonic='DuplicateRows', version='HEAD')
        parent_a = ConceptFactory(parent=source, mnemonic='ParentA')
        parent_b = ConceptFactory(parent=source, mnemonic='ParentB')
        rows = [{
            'type': 'Concept', 'id': 'Dup', 'owner': org.mnemonic, 'owner_type': 'Organization',
            'source': source.mnemonic, 'parent_concept_urls': [parent.uri]
        } for parent in (parent_a, parent_b)]
        runner = BulkImportParallelRunner('\n'.join(json.dumps(row) for row in rows), 'ocladmin', False)
        concept = ConceptFactory(parent=source, mnemonic='Dup')  # what the first row's part created
        runner.tasks = [Mock(result={'json': {'created': [rows[0]], 'exists': [rows[1]]}}), Mock(result=None)]

        runner.reconcile_hierarchy()

        self.assertEqual(list(concept.parent_concepts.values_list('mnemonic', flat=True)), ['ParentA'])

    def test_reconcile_hierarchy_links_no_line_refused_for_its_twins(self):
        org = OrganizationFactory(mnemonic='TwinRefusedOrg')
        source = OrganizationSourceFactory(organization=org, mnemonic='TwinRefused', version='HEAD')
        parent = ConceptFactory(parent=source, mnemonic='Parent')
        rows = [{
            'type': 'Concept', 'id': mnemonic, 'owner': org.mnemonic, 'owner_type': 'Organization',
            'source': source.mnemonic, 'parent_concept_urls': [parent.uri]} for mnemonic in ('Twin', 'Single')]
        runner = BulkImportParallelRunner('\n'.join(json.dumps(row) for row in rows), 'ocladmin', True)
        twins = [ConceptFactory(parent=source, mnemonic='Twin', version=version) for version in ('a', 'b')]
        Concept.objects.filter(id=twins[1].id).update(uri=twins[0].uri)
        single = ConceptFactory(parent=source, mnemonic='Single')
        refused = {**rows[0], 'errors': {'__all__': [CONCEPT_IMPORT_ID_MATCHES_MANY.format('Twin')]}}
        runner.tasks = [Mock(result={'json': {'failed': [refused], 'updated': [rows[1]]}})]

        runner.reconcile_hierarchy()

        self.assertFalse(HierarchicalConcepts.objects.filter(child__versioned_object_id__in=[t.id for t in twins]))
        self.assertEqual(list(single.parent_concepts.values_list('mnemonic', flat=True)), ['Parent'])

    # ── run() hierarchy reconciliation ───────────────────────────────────────

    @patch('core.importers.models.post_import_update_resource_counts.apply_async', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.wait_till_tasks_alive', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.queue_tasks', Mock())
    @patch('core.concepts.models.ImportHierarchy.apply')
    def test_run_reconciles_the_hierarchy_once(self, apply_mock):
        """After all chunks complete, the hierarchy is applied once, with the child linked to its parent."""
        org = OrganizationFactory(mnemonic='TestOrg')
        source = OrganizationSourceFactory(organization=org, mnemonic='TestSource', version='HEAD')
        parent = ConceptFactory(parent=source, mnemonic='ParentConcept')
        child = ConceptFactory(parent=source, mnemonic='ChildConcept')

        # File order: child before parent (the exact scenario the fix targets)
        content = '\n'.join([
            json.dumps({
                "type": "Concept", "id": child.mnemonic,
                "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
                "parent_concept_urls": [parent.uri]
            }),
            json.dumps({
                "type": "Concept", "id": parent.mnemonic,
                "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
            }),
        ])

        with patch('core.concepts.models.Concept.get_versioned_objects_by_uri',
                   wraps=Concept.get_versioned_objects_by_uri) as resolve_mock:
            importer = BulkImportParallelRunner(content, 'ocladmin', True)
            importer.run()

        apply_mock.assert_called_once_with(False)
        resolve_mock.assert_called_once()
        self.assertTrue(importer.hierarchy_reconciliation_done)

    @patch('core.importers.models.post_import_update_resource_counts.apply_async', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.wait_till_tasks_alive', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.queue_tasks', Mock())
    @patch('core.concepts.models.ImportHierarchy.apply')
    def test_run_skips_hierarchy_when_no_hierarchy(self, apply_mock):
        """The hierarchy isn't applied when no concept in the import has parent_concept_urls."""
        content = '\n'.join([
            json.dumps({
                "type": "Concept", "id": "StandaloneConcept",
                "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
            }),
        ])
        importer = BulkImportParallelRunner(content, 'ocladmin', True)
        importer.run()

        apply_mock.assert_not_called()

    @patch('core.importers.models.post_import_update_resource_counts.apply_async', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.wait_till_tasks_alive', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.queue_tasks', Mock())
    def test_run_hierarchy_child_before_parent(self):
        """
        End-to-end: when child appears before parent in the import file, the reconciliation
        step must correctly establish the parent_concepts M2M link in the database.
        This is the primary bug scenario fixed by this PR.
        """
        org    = OrganizationFactory(mnemonic='TestOrg')
        source = OrganizationSourceFactory(organization=org, mnemonic='TestSource', version='HEAD')
        parent = ConceptFactory(parent=source, mnemonic='ParentConcept')
        child  = ConceptFactory(parent=source, mnemonic='ChildConcept')

        # child listed before parent — the exact ordering that broke hierarchy before the fix
        content = '\n'.join([
            json.dumps({
                "type": "Concept", "id": child.mnemonic,
                "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
                "parent_concept_urls": [parent.uri]
            }),
            json.dumps({
                "type": "Concept", "id": parent.mnemonic,
                "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
            }),
        ])

        importer = BulkImportParallelRunner(content, 'ocladmin', True)
        importer.run()

        child.refresh_from_db()
        self.assertIn(parent.get_latest_version(), child.parent_concepts.all())

    @patch('core.importers.models.post_import_update_resource_counts.apply_async', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.wait_till_tasks_alive', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.queue_tasks', Mock())
    def test_run_hierarchy_parent_before_child(self):
        """
        End-to-end: when parent appears before child (natural order), the reconciliation
        must also establish the link correctly — confirming the fix is order-agnostic.
        """
        org = OrganizationFactory(mnemonic='TestOrg')
        source = OrganizationSourceFactory(organization=org, mnemonic='TestSource', version='HEAD')
        parent = ConceptFactory(parent=source, mnemonic='ParentConcept')
        child = ConceptFactory(parent=source, mnemonic='ChildConcept')

        # parent listed before child — normal/expected order
        content = '\n'.join([
            json.dumps({
                "type": "Concept", "id": parent.mnemonic,
                "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
            }),
            json.dumps({
                "type": "Concept", "id": child.mnemonic,
                "owner": "TestOrg", "owner_type": "Organization", "source": "TestSource",
                "parent_concept_urls": [parent.uri]
            }),
        ])

        importer = BulkImportParallelRunner(content, 'ocladmin', True)
        importer.run()

        child.refresh_from_db()
        self.assertIn(parent.get_latest_version(), child.parent_concepts.all())

    @patch('core.importers.models.post_import_update_resource_counts.apply_async', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.wait_till_tasks_alive', Mock())
    @patch('core.importers.models.BulkImportParallelRunner.queue_tasks', Mock())
    def test_run_excludes_inaccessible_concepts(self):
        """
        Concepts from sources the importing user cannot edit must be excluded from the hierarchy,
        even when they exist in the database. This prevents hierarchy changes on foreign sources
        that were denied during import (P1 security fix).
        """
        # OrgA — importing user is a member → has edit access
        org_a = OrganizationFactory(mnemonic='OrgA')
        source_a = OrganizationSourceFactory(organization=org_a, mnemonic='SourceA', version='HEAD')
        parent_a = ConceptFactory(parent=source_a, mnemonic='ParentA')
        child_a = ConceptFactory(parent=source_a, mnemonic='ChildA')

        # OrgB — importing user is NOT a member and source is not publicly editable → no edit access
        org_b = OrganizationFactory(mnemonic='OrgB')
        source_b = OrganizationSourceFactory(
            organization=org_b, mnemonic='SourceB', version='HEAD', public_access='None')
        parent_b = ConceptFactory(parent=source_b, mnemonic='ParentB')
        child_b = ConceptFactory(parent=source_b, mnemonic='ChildB')

        importing_user = UserProfileFactory(username='importer-user')
        org_a.members.add(importing_user)
        self.assertFalse(org_b.is_member(importing_user))

        content = '\n'.join([
            # accessible concept (OrgA)
            json.dumps({
                "type": "Concept", "id": child_a.mnemonic,
                "owner": "OrgA", "owner_type": "Organization", "source": "SourceA",
                "parent_concept_urls": [parent_a.uri]
            }),
            # inaccessible concept (OrgB — user has no permission)
            json.dumps({
                "type": "Concept", "id": child_b.mnemonic,
                "owner": "OrgB", "owner_type": "Organization", "source": "SourceB",
                "parent_concept_urls": [parent_b.uri]
            }),
        ])

        importer = BulkImportParallelRunner(content, importing_user.username, True)
        importer.run()

        self.assertEqual(
            set(child_a.parent_concepts.values_list('id', flat=True)), {parent_a.get_latest_version().id})
        self.assertFalse(child_b.parent_concepts.exists())


class BulkImportViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.superuser = UserProfile.objects.get(username='ocladmin')
        self.token = self.superuser.get_token()

    def test_get_without_task_id(self, ):
        random_user = UserProfileFactory(username='foobar')
        task_id1 = f"{str(uuid.uuid4())}-ocladmin~priority"
        task_id2 = f"{str(uuid.uuid4())}-foobar~normal"
        task_id3 = f"{str(uuid.uuid4())}-foobar~pending"
        Task(
            queue='priority', id=task_id1,
            name='core.common.tasks.bulk_import_parallel_inline', created_by=self.superuser, state='SUCCESS').save()
        Task(
            queue='normal', id=task_id2,
            name='core.common.tasks.bulk_import_parallel_inline', created_by=random_user, state='FAILED').save()
        Task(
            queue='pending', id=task_id3,
            name='core.common.tasks.bulk_import_parallel_inline', created_by=random_user, state='PENDING').save()

        response = self.client.get(
            '/importers/bulk-import/?username=ocladmin&verbose=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [dict(d) for d in response.data],
            [{
                 'id': task_id1,
                 'task': task_id1,
                 'state': 'SUCCESS',
                 'name': 'core.common.tasks.bulk_import_parallel_inline',
                 'queue': 'priority',
                 'username': 'ocladmin',
                 'created_at': ANY,
                 'started_at': None,
                 'finished_at': None,
                 'runtime': None,
                 'summary': None,
                 'file_name': None,
                 'children': [],
                 'message': None
             }]
        )

        response = self.client.get(
            '/importers/bulk-import/?username=foobar',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted([dict(d) for d in response.data], key=lambda x: x['id']),
            sorted([{
                'id': task_id2,
                'task': task_id2,
                'state': 'FAILED',
                'name': 'core.common.tasks.bulk_import_parallel_inline',
                'queue': 'normal',
                'username': 'foobar',
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': None,
                'children': [],
                'message': None
            }, {
                'id': task_id3,
                'task': task_id3,
                'state': 'PENDING',
                'name': 'core.common.tasks.bulk_import_parallel_inline',
                'queue': 'pending',
                'username': 'foobar',
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': None,
                'children': [],
                'message': None
            }], key= lambda x: x['id'])
        )

        response = self.client.get(
            '/importers/bulk-import/priority/?username=ocladmin',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [dict(d) for d in response.data],
            [{
                'id': task_id1,
                'task': task_id1,
                'state': 'SUCCESS',
                'name': 'core.common.tasks.bulk_import_parallel_inline',
                'queue': 'priority',
                'username': 'ocladmin',
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': None,
                'children': [],
                'message': None
            }]
        )

        response = self.client.get(
            '/importers/bulk-import/normal/?username=ocladmin',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_get_task(self):
        task_id = f"{str(uuid.uuid4())}-foobar~normal"
        foobar_user = UserProfileFactory(username='foobar')

        response = self.client.get(
            f'/importers/bulk-import/?task={task_id}',
            HTTP_AUTHORIZATION='Token ' + foobar_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 404)

        Task(
            id=task_id, created_by=foobar_user, queue='normal', state='PENDING',
            name='core.common.tasks.bulk_import_parallel_inline').save()
        response = self.client.get(
            f'/importers/bulk-import/?task={task_id}',
            HTTP_AUTHORIZATION='Token ' + foobar_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data, {
                'id': task_id,
                'task': task_id,
                'state': 'PENDING',
                'name': 'core.common.tasks.bulk_import_parallel_inline',
                'queue': 'normal',
                'username': 'foobar',
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': None,
                'children': [],
                'message': None,
                'kwargs': None,
                'error_message': None,
                'traceback': None,
                'retry': 0,
                'report': None
            }
        )

        response = self.client.get(
            f'/importers/bulk-import/?task={task_id}&result=json',
            HTTP_AUTHORIZATION='Token ' + foobar_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data, {
                'id': task_id,
                'task': task_id,
                'state': 'PENDING',
                'name': 'core.common.tasks.bulk_import_parallel_inline',
                'queue': 'normal',
                'username': 'foobar',
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': None,
                'children': [],
                'message': None,
                'kwargs': None,
                'error_message': None,
                'traceback': None,
                'retry': 0,
                'report': None,
                'result': None
            })

    def test_post_400(self):
        response = self.client.post(
            '/importers/bulk-import/?update_if_exists=1',
            {'data': 'some-data'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': "update_if_exists must be either 'true' or 'false'"})

        response = self.client.post(
            '/importers/bulk-import/?update_if_exists=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': "Invalid input."})

        response = self.client.post(
            '/importers/bulk-import/?update_if_exists=true',
            [{'type': 'Concept', 'id': '1'}],
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': "Invalid input."})

    @patch('core.importers.views.queue_bulk_import')
    def test_post_409(self, queue_bulk_import_mock):
        queue_bulk_import_mock.side_effect = AlreadyQueued('already-queued')

        response = self.client.post(
            '/importers/bulk-import/?update_if_exists=true',
            {'data': 'some-data'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {'exception': "The same import has been already queued"})

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_post_index_param(self, bulk_import_mock):
        bulk_import_mock.__name__ = 'bulk_import_parallel_inline'
        bulk_import_mock.apply_async = Mock(return_value=Mock(id='task-id', state='pending'))

        response = self.client.post(
            "/importers/bulk-import/?update_if_exists=true&index=false",
            {'data': ['some-data']},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(bulk_import_mock.apply_async.call_args[0], ((["some-data"], 'ocladmin', True, 5, False),))

        response = self.client.post(
            "/importers/bulk-import/?update_if_exists=true&index=true",
            {'data': ['some-data']},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(bulk_import_mock.apply_async.call_args[0], ((["some-data"], 'ocladmin', True, 5, True),))

        response = self.client.post(
            "/importers/bulk-import/?update_if_exists=true&index=no",
            {'data': ['some-data']},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': "index must be either 'true' or 'false'"})
        self.assertEqual(bulk_import_mock.apply_async.call_count, 2)

    @patch('core.importers.views.bulk_import_new')
    def test_post_import_type_index_param(self, bulk_import_new_mock):
        bulk_import_new_mock.apply_async = Mock(return_value=Mock(id='task-id', state='PENDING'))

        response = self.client.post(
            '/importers/bulk-import/?index=false',
            {'import_type': 'npm', 'file_url': 'http://fetch/package.zip'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            bulk_import_new_mock.apply_async.call_args[0][0],
            ('http://fetch/package.zip', 'ocladmin', 'user', 'ocladmin', 'npm', False)
        )

        response = self.client.post(
            '/importers/bulk-import/?index=no',
            {'import_type': 'npm', 'file_url': 'http://fetch/package.zip'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': "index must be either 'true' or 'false'"})
        self.assertEqual(bulk_import_new_mock.apply_async.call_count, 1)

    @patch('core.importers.views.bulk_import_new')
    def test_post_import_type_update_if_exists_param(self, bulk_import_new_mock):
        """A package import sends update_if_exists to its task only when it's false."""
        bulk_import_new_mock.apply_async = Mock(return_value=Mock(id='task-id', state='PENDING'))
        data = {'import_type': 'npm', 'file_url': 'http://fetch/package.zip'}

        response = self.client.post(
            '/importers/bulk-import/', data, HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 202)
        self.assertNotIn('kwargs', bulk_import_new_mock.apply_async.call_args[1])

        response = self.client.post(
            '/importers/bulk-import/?update_if_exists=false', data, HTTP_AUTHORIZATION='Token ' + self.token,
            format='json')
        self.assertEqual(response.status_code, 202)
        self.assertEqual(bulk_import_new_mock.apply_async.call_args[1]['kwargs'], {'update_if_exists': False})

        response = self.client.post(
            '/importers/bulk-import/?update_if_exists=no', data, HTTP_AUTHORIZATION='Token ' + self.token,
            format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': "update_if_exists must be either 'true' or 'false'"})
        self.assertEqual(bulk_import_new_mock.apply_async.call_count, 2)

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_post_202(self, bulk_import_mock):
        bulk_import_mock.__name__ = 'bulk_import_parallel_inline'
        task_mock = Mock(id='task-id', state='pending')
        bulk_import_mock.apply_async = Mock(return_value=task_mock)

        response = self.client.post(
            "/importers/bulk-import/?update_if_exists=true",
            {'data': ['some-data']},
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
                'name': 'bulk_import_parallel_inline',
                'queue': 'bulk_import_root',
                'username': 'ocladmin',
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': None,
                'children': [],
                'message': None
            }
        )
        self.assertTrue(DEPRECATED_API_HEADER not in response)
        self.assertEqual(bulk_import_mock.apply_async.call_count, 1)
        self.assertEqual(bulk_import_mock.apply_async.call_args[0], ((["some-data"], 'ocladmin', True, 5, None),))
        self.assertEqual(bulk_import_mock.apply_async.call_args[1]['task_id'][36:], '-ocladmin~bulk_import_root')
        self.assertEqual(bulk_import_mock.apply_async.call_args[1]['queue'], 'bulk_import_root')

        random_user = UserProfileFactory(username='oswell')

        response = self.client.post(
            "/importers/bulk-import/?update_if_exists=true",
            {'data': ['some-data'], 'parallel': 2},
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        task = random_user.async_tasks.order_by('id').last()
        self.assertEqual(
            response.data,
            {
                'id': task.id,
                'task': task.id,
                'state': 'PENDING',
                'name': 'bulk_import_parallel_inline',
                'queue': task.queue,
                'username': random_user.username,
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': None,
                'children': [],
                'message': None
            }
        )
        self.assertEqual(bulk_import_mock.apply_async.call_count, 2)
        self.assertEqual(bulk_import_mock.apply_async.call_args[0], ((["some-data"], 'oswell', True, 2, None),))
        self.assertEqual(bulk_import_mock.apply_async.call_args[1]['task_id'][36:], f'-oswell~{task.queue}')
        self.assertTrue(bulk_import_mock.apply_async.call_args[1]['queue'].startswith('bulk_import_'))

        response = self.client.post(
            "/importers/bulk-import/foobar-queue/?update_if_exists=true",
            {'data': ['some-data'], 'parallel': 10},
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        task = random_user.async_tasks.filter(id__icontains='foobar').order_by('id').last()
        self.assertTrue(task.queue.startswith('bulk_import_'))
        self.assertTrue(task.user_queue, 'foobar-queue')
        self.assertEqual(
            response.data,
            {
                'id': task.id,
                'task': task.id,
                'state': 'PENDING',
                'name': 'bulk_import_parallel_inline',
                'queue': 'foobar-queue',
                'username': random_user.username,
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': None,
                'children': [],
                'message': None
            }
        )
        self.assertEqual(bulk_import_mock.apply_async.call_count, 3)
        # users without bulk_import_priority are held to 5 threads (ocl_online#230)
        self.assertEqual(bulk_import_mock.apply_async.call_args[0], ((["some-data"], 'oswell', True, 5, None),))
        self.assertEqual(bulk_import_mock.apply_async.call_args[1]['task_id'][36:], '-oswell~foobar-queue')
        self.assertTrue(bulk_import_mock.apply_async.call_args[1]['queue'].startswith('bulk_import_'))

    def test_post_file_upload_400(self):
        response = self.client.post(
            "/importers/bulk-import/?update_if_exists=true",
            {'file': ''},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': 'Invalid input.'})

        file = open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/invalid_import_csv.csv'), 'r'
            )
        response = self.client.post(
            "/importers/bulk-import/?update_if_exists=true",
            {'file': file},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': 'Invalid input.'})

    def test_post_file_url_400(self):
        response = self.client.post(
            "/importers/bulk-import/file-url/?update_if_exists=true",
            {'file_url': 'foobar'},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': 'No content to import'})

    def test_post_invalid_csv_400(self):
        file = open(
                os.path.join(os.path.dirname(__file__), '..', 'samples/invalid_import_csv.csv'), 'r'
            )

        response = self.client.post(
            "/importers/bulk-import-inline/?update_if_exists=true",
            {'file': file},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': 'No content to import'})

    @patch('core.common.tasks.bulk_import_parallel_inline')
    @patch('core.importers.input_parsers.download_import_file')
    def test_post_inline_parallel_keeps_the_files_name(self, download_mock, bulk_import_mock):
        bulk_import_mock.__name__ = 'bulk_import_parallel_inline'
        content = '{"type": "Concept"}'
        download_mock.return_value = (Mock(ok=True), content.encode())
        for data, file_name in (
                ({'file': SimpleUploadedFile('Version 1.json', content.encode())}, 'Version 1.json'),
                ({'file_url': 'https://secret@example.org/a/Version%201.json?token=secret#top'}, 'Version 1.json'),
                ({'file_url': 'https://example.org/a%00b.json'}, 'ab.json'),
                ({'file_url': 'https://example.org/exports/'}, 'exports'),
                ({'file_url': 'https://example.org'}, None),
                ({'file_url': ' https://secret@example.org'}, None),
                ({'file_url': 'https://example.org?next=https://example.com/secret'}, None),
                ({'data': content}, None),
        ):
            with self.subTest(data=data):
                response = self.client.post(
                    '/importers/bulk-import-parallel-inline/', data, HTTP_AUTHORIZATION='Token ' + self.token)

                self.assertEqual(response.status_code, 202, response.data)
                self.assertEqual(response.data['file_name'], file_name)
                tasks = self.client.get('/importers/bulk-import/', HTTP_AUTHORIZATION='Token ' + self.token).data
                self.assertEqual(tasks[0]['id'], response.data['id'])
                self.assertEqual(tasks[0]['file_name'], file_name)

    @patch('core.importers.views.bulk_import_new')
    def test_post_import_type_keeps_the_files_name(self, bulk_import_new_mock):
        bulk_import_new_mock.apply_async = Mock(return_value=Mock(id='task-id', state='PENDING'))
        for data, file_name in (
                ({'file': SimpleUploadedFile('package.tgz', b'content')}, 'package.tgz'),
                ({'file_url': 'https://packages.simplifier.net/hl7.fhir.us.core/5.0.0'}, 'hl7.fhir.us.core/5.0.0'),
                ({'file_url': ' https://secret@example.org/core/5.0.0?token=secret'}, 'core/5.0.0'),
                ({'file_url': 'secret@example.org/core/5.0.0'}, None),
                ({'file_url': 'https://example.org/core/5.0.0-ballot'}, 'core/5.0.0-ballot'),
                ({'file_url': 'https://example.org/core/5.0.0-ballot.1'}, 'core/5.0.0-ballot.1'),
                ({'file_url': 'https://example.org/share/secret/core.tgz'}, 'core.tgz'),
                ({'file_url': 'https://example.org/share/secret/5.0.0-ballot.tgz'}, '5.0.0-ballot.tgz'),
                ({'file_url': 'https://example.org/share/secret/5.0.0.tgz'}, '5.0.0.tgz'),
                ({'file_url': 'https://example.org/core/5.0.0', 'file': SimpleUploadedFile('not-used.tgz', b'a')},
                 'core/5.0.0'),
                ({'data': '{"resourceType": "CodeSystem"}', 'file': SimpleUploadedFile('not-used.tgz', b'a')}, None),
                ({'data': '{"resourceType": "CodeSystem"}'}, None),
        ):
            with self.subTest(data=data), patch('core.importers.views.ImportView.store_upload', return_value='/a'):
                response = self.client.post(
                    '/importers/bulk-import/', {**data, 'import_type': 'npm'},
                    HTTP_AUTHORIZATION='Token ' + self.token)

                self.assertEqual(response.status_code, 202, response.data)
                self.assertEqual(
                    Task.objects.get(id=bulk_import_new_mock.apply_async.call_args[1]['task_id']).file_name, file_name)

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_post_inline_parallel_202(self, bulk_import_mock):
        bulk_import_mock.__name__ = 'bulk_import_parallel_inline'
        file = SimpleUploadedFile('file.json', b'{"key": "value"}', "application/json")

        response = self.client.post(
            "/importers/bulk-import-parallel-inline/?update_if_exists=true",
            {'file': file},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data, {
                'id': ANY,
                'task': ANY,
                'state': 'PENDING',
                'name': 'bulk_import_parallel_inline',
                'queue': 'bulk_import_root',
                'username': 'ocladmin',
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': 'file.json',
                'children': [],
                'message': None
            })
        self.assertTrue(DEPRECATED_API_HEADER in response)
        self.assertEqual(response[DEPRECATED_API_HEADER], 'True')
        self.assertEqual(bulk_import_mock.apply_async.call_count, 1)
        self.assertEqual(bulk_import_mock.apply_async.call_args[0], (('{"key": "value"}', 'ocladmin', True, 5, None),))
        self.assertEqual(bulk_import_mock.apply_async.call_args[1]['task_id'][37:], 'ocladmin~bulk_import_root')
        self.assertEqual(bulk_import_mock.apply_async.call_args[1]['queue'], 'bulk_import_root')

    @patch('core.common.tasks.bulk_import_inline')
    def test_post_inline_202(self, bulk_import_mock):
        bulk_import_mock.__name__ = 'bulk_import_inline'
        file = SimpleUploadedFile('file.json', b'{"key": "value"}', "application/json")

        response = self.client.post(
            "/importers/bulk-import-inline/?update_if_exists=true",
            {'file': file},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data, {
                'id': ANY,
                'task': ANY,
                'state': 'PENDING',
                'name': 'bulk_import_inline',
                'queue': 'bulk_import_root',
                'username': self.superuser.username,
                'created_at': ANY,
                'started_at': None,
                'finished_at': None,
                'runtime': None,
                'summary': None,
                'file_name': None,
                'children': [],
                'message': None
            })
        self.assertEqual(bulk_import_mock.apply_async.call_count, 1)
        self.assertEqual(bulk_import_mock.apply_async.call_args[0], (('{"key": "value"}', 'ocladmin', True, None),))
        self.assertEqual(bulk_import_mock.apply_async.call_args[1]['task_id'][37:], 'ocladmin~bulk_import_root')
        self.assertEqual(bulk_import_mock.apply_async.call_args[1]['queue'], 'bulk_import_root')

    @patch('core.tasks.models.QueueOnce.once_backend', new_callable=PropertyMock)
    @patch('core.tasks.models.AsyncResult')
    @patch('core.tasks.models.app')
    def test_delete_parallel_import_204(self, celery_app_mock, async_result_mock, queue_once_backend_mock):
        clear_lock_mock = Mock()
        queue_once_backend_mock.return_value = Mock(clear_lock=clear_lock_mock)
        result_mock = Mock(
            args=['content', 'ocladmin', True, 5], kwargs={}  # content, username, update_if_exists, threads
        )
        result_mock.name = 'core.common.tasks.bulk_import_parallel_inline'
        async_result_mock.return_value = result_mock
        task_id = 'ace5abf4-3b7f-4e4a-b16f-d1c041088c3e-ocladmin~priority'
        Task(
            id=task_id, created_by=self.superuser, queue='priority', state='PENDING',
            name='core.common.tasks.bulk_import_parallel_inline').save()
        response = self.client.delete(
            "/importers/bulk-import/",
            {'task_id': task_id},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 204)
        celery_app_mock.control.revoke.assert_called_once_with(task_id, terminate=True, signal='SIGKILL')
        self.assertTrue(clear_lock_mock.call_args[0][0].endswith(
            'core.common.tasks.bulk_import_parallel_inline_threads-5_to_import-content_update_if_exists-True_username-ocladmin'  # pylint: disable=line-too-long
        ))

    @patch('core.tasks.models.QueueOnce.once_backend', new_callable=PropertyMock)
    @patch('core.tasks.models.AsyncResult')
    @patch('core.tasks.models.app')
    def test_delete_204(self, celery_app_mock, async_result_mock, queue_once_backend_mock):
        clear_lock_mock = Mock()
        queue_once_backend_mock.return_value = Mock(clear_lock=clear_lock_mock)
        result_mock = Mock(
            args=['content', 'ocladmin', True], kwargs={}  # content, username, update_if_exists
        )
        result_mock.name = 'core.common.tasks.bulk_import'
        async_result_mock.return_value = result_mock
        task_id = 'ace5abf4-3b7f-4e4a-b16f-d1c041088c3e-ocladmin~priority'
        Task(
            id=task_id, created_by=self.superuser, queue='priority', state='PENDING',
            name='core.common.tasks.bulk_import').save()
        response = self.client.delete(
            "/importers/bulk-import/",
            {'task_id': task_id},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 204)
        celery_app_mock.control.revoke.assert_called_once_with(task_id, terminate=True, signal='SIGKILL')
        self.assertTrue(clear_lock_mock.call_args[0][0].endswith(
            'core.common.tasks.bulk_import_to_import-content_update_if_exists-True_username-ocladmin'
        ))

    @patch('core.tasks.models.AsyncResult')
    @patch('core.tasks.models.app')
    def test_delete_400(self, celery_app_mock, async_result_mock):
        response = self.client.delete(
            "/importers/bulk-import/",
            {'task_id': ''},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 400)

        result_mock = Mock(
            args=['content', 'ocladmin', True], kwargs={}  # content, username, update_if_exists
        )
        result_mock.name = 'core.common.tasks.bulk_import'
        async_result_mock.return_value = result_mock

        task_id = 'ace5abf4-3b7f-4e4a-b16f-d1c041088c3e-ocladmin~priority'
        Task(
            id=task_id, created_by=self.superuser, queue='priority', state='PENDING',
            name='core.common.tasks.bulk_import').save()
        celery_app_mock.control.revoke.side_effect = Exception('foobar')
        response = self.client.delete(
            "/importers/bulk-import/",
            {'task_id': task_id},
            HTTP_AUTHORIZATION='Token ' + self.token,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'errors': ('foobar',)})
        celery_app_mock.control.revoke.assert_called_once_with(task_id, terminate=True, signal='SIGKILL')

    @patch.object(Task, 'refresh_from_db', side_effect=AlreadyQueued('boom'))
    @patch('core.importers.views.queue_bulk_import')
    def test_post_409_with_existing_task_deletes_it(self, queue_bulk_import_mock, _refresh_mock):
        task = Task.objects.create(id='to-delete-task', name='bulk_import_test', created_by=self.superuser)
        queue_bulk_import_mock.return_value = task

        response = self.client.post(
            '/importers/bulk-import/?update_if_exists=true',
            {'data': 'some-data'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(Task.objects.filter(id='to-delete-task').exists())

    def test_import_retrieve_destroy_mixin_get_throttles(self):
        view = ImportRetrieveDestroyMixin()
        view.request = Mock(user=self.superuser)
        throttles = view.get_throttles()
        self.assertIsNotNone(throttles)

    def test_get_user_not_found(self):
        response = self.client.get(
            '/importers/bulk-import/?username=nonexistent-user',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 404)

    def test_get_forbidden_for_non_staff_different_user(self):
        random_user = UserProfileFactory(username='notstaff')
        other_user = UserProfileFactory(username='someoneelse')
        response = self.client.get(
            f'/importers/bulk-import/?username={other_user.username}',
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )
        self.assertEqual(response.status_code, 403)

    def test_delete_task_not_found(self):
        response = self.client.delete(
            '/importers/bulk-import/',
            {'task_id': 'nonexistent-task-id'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 404)

    def test_delete_task_forbidden(self):
        random_user = UserProfileFactory(username='notowner')
        task = Task.objects.create(id='someones-task', name='bulk_import_test', created_by=self.superuser)
        response = self.client.delete(
            '/importers/bulk-import/',
            {'task_id': task.id},
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )
        self.assertEqual(response.status_code, 403)

    def test_delete_finished_task_rejected(self):
        task = Task.objects.create(
            id='finished-readd-task', name='core.common.tasks.readd_references_to_expansion_on_references_removal',
            state='SUCCESS', created_by=self.superuser)

        with patch.object(Task, 'revoke') as revoke_mock:
            response = self.client.delete(
                '/importers/bulk-import/', {'task_id': task.id}, HTTP_AUTHORIZATION='Token ' + self.token,
                format='json')

        self.assertEqual(response.status_code, 400)
        revoke_mock.assert_not_called()

    def test_delete_succeeded_parent_of_a_running_import_is_revoked(self):
        task = Task.objects.create(
            id='succeeded-import-parent', name='bulk_import_test', state='SUCCESS', created_by=self.superuser)

        with patch.object(Task, 'revoke') as revoke_mock:
            response = self.client.delete(
                '/importers/bulk-import/', {'task_id': task.id}, HTTP_AUTHORIZATION='Token ' + self.token,
                format='json')

        self.assertEqual(response.status_code, 204)
        revoke_mock.assert_called_once_with()

    @patch.object(ImportContentParser, 'parse', side_effect=Exception('parse boom'))
    def test_post_parallel_inline_parse_exception(self, _parse_mock):
        response = self.client.post(
            '/importers/bulk-import-parallel-inline/?update_if_exists=true',
            {'data': 'some-data'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('Failed to parse input', response.data['exception'])

    @patch('core.importers.views.bulk_import_new')
    def test_post_import_type_with_file_url(self, bulk_import_new_mock):
        bulk_import_new_mock.__name__ = 'bulk_import_new'
        task_mock = Mock(id='task-id-url', state='PENDING')
        bulk_import_new_mock.apply_async = Mock(return_value=task_mock)

        response = self.client.post(
            '/importers/bulk-import/',
            {'import_type': 'npm', 'file_url': 'http://fetch/package.zip'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data['task'], 'task-id-url')
        bulk_import_new_mock.apply_async.assert_called_once()
        call_args = bulk_import_new_mock.apply_async.call_args[0][0]
        self.assertEqual(call_args[0], 'http://fetch/package.zip')
        self.assertIsNone(call_args[-1])  # not given: the import's size decides

    @patch('core.importers.views.get_export_service')
    @patch('core.importers.views.bulk_import_new')
    def test_post_import_type_refuses_ocl_lines_unless_they_seed_a_version(self, bulk_import_new_mock, _):
        bulk_import_new_mock.apply_async = Mock(return_value=Mock(id='task-id', state='PENDING'))
        line = b'{"id": "A", "extras": {"resourceType": "x"}, "type": "Concept"}'

        def post(content, import_type, params=''):
            return self.client.post(
                f'/importers/bulk-import/{params}',
                {'import_type': import_type, 'file': SimpleUploadedFile('lines.json', content)},
                HTTP_AUTHORIZATION='Token ' + self.token, format='multipart')

        for import_type in ('default', 'npm'):
            response = post(line, import_type)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.data, {'exception': IMPORT_TYPE_OCL_LINES})
        response = self.client.post(
            '/importers/bulk-import/', {'import_type': 'default', 'data': line.decode()},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 400)
        bulk_import_new_mock.apply_async.assert_not_called()

        self.assertEqual(post(line, 'default', '?seed_from_import=true').status_code, 202)
        self.assertEqual(post(b'{"resourceType": "CodeSystem"}', 'default').status_code, 202)
        self.assertEqual(
            post(b'{"type": "Organization", "resourceType": "StructureDefinition"}', 'default').status_code, 202)
        for content in (b'{"type": "concept"}', b'{"type": "Concept", "resourceType": ""}'):
            self.assertEqual(post(content, 'default').status_code, 400)
        self.assertEqual(post(b'PK\x03\x04 a package', 'npm').status_code, 202)

    @patch('core.importers.views.bulk_import_new')
    def test_post_import_type_with_file_upload_debug_true(self, bulk_import_new_mock):
        bulk_import_new_mock.__name__ = 'bulk_import_new'
        task_mock = Mock(id='task-id-data', state='PENDING')
        bulk_import_new_mock.apply_async = Mock(return_value=task_mock)

        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch('core.settings.DEBUG', True):
                with patch('core.settings.MEDIA_ROOT', tmp_dir):
                    uploaded_file = SimpleUploadedFile('data.json', b'{"resourceType": "CodeSystem"}')
                    response = self.client.post(
                        '/importers/bulk-import/',
                        {'import_type': 'npm', 'file': uploaded_file},
                        HTTP_AUTHORIZATION='Token ' + self.token,
                        format='multipart'
                    )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.data['task'], 'task-id-data')
        call_args = bulk_import_new_mock.apply_async.call_args[0][0]
        self.assertTrue(call_args[0].startswith(tmp_dir))

    @patch('core.importers.views.bulk_import_new')
    def test_post_import_type_with_data_text_debug_false(self, bulk_import_new_mock):
        bulk_import_new_mock.__name__ = 'bulk_import_new'
        task_mock = Mock(id='task-id-upload', state='PENDING')
        bulk_import_new_mock.apply_async = Mock(return_value=task_mock)
        upload_service_mock = Mock()

        with patch('core.settings.DEBUG', False):
            with patch('core.importers.views.get_export_service', return_value=upload_service_mock):
                response = self.client.post(
                    '/importers/bulk-import/',
                    {'import_type': 'npm', 'data': '{"resourceType": "CodeSystem"}'},
                    HTTP_AUTHORIZATION='Token ' + self.token,
                    format='json'
                )

        self.assertEqual(response.status_code, 202)
        upload_service_mock.upload.assert_called_once()
        call_args = bulk_import_new_mock.apply_async.call_args[0][0]
        self.assertTrue(call_args[0].startswith(Importer.IMPORT_CACHE))


class TasksTest(OCLTestCase):
    def test_only_what_a_deletion_retires_is_deleted(self):
        concept = ConceptFactory(names=[ConceptNameFactory.build()])
        line = {
            'type': 'Concept', 'id': concept.mnemonic, 'concept_class': concept.concept_class, '__action': 'DELETE',
            'owner_type': 'Organization', 'owner': concept.parent.organization.mnemonic,
            'source': concept.parent.mnemonic}

        importer = BulkImportInline('', 'ocladmin', True, input_list=[line.copy()])
        with patch.object(Concept, 'retire', return_value={'names': ['Not valid.']}):
            importer.run()
        self.assertEqual((importer.deleted, importer.failed), ([], [{**line, 'errors': {'names': ['Not valid.']}}]))

        importer = BulkImportInline('', 'ocladmin', True, input_list=[line, line])
        importer.run()
        self.assertEqual((importer.deleted, importer.unchanged), ([line], [line]))
        self.assertEqual(concept.versions.count(), 2)

    def test_an_imports_deletions_are_counted(self):
        source = OrganizationSourceFactory()
        concept, other = ConceptFactory.create_batch(2, parent=source)
        mapping = MappingFactory(parent=source, from_concept=concept, to_concept=other)
        source.update_concepts_count()
        source.update_mappings_count()
        self.assertEqual((source.active_concepts, source.active_mappings), (2, 1))
        line = {
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            '__action': 'DELETE'}

        importer = BulkImportInline('', 'ocladmin', True, input_list=[
            {**line, 'type': 'Mapping', 'id': mapping.mnemonic, 'map_type': mapping.map_type,
             'from_concept_url': concept.uri},
            {**line, 'type': 'Concept', 'id': other.mnemonic, 'concept_class': other.concept_class},
        ])
        importer.run()
        self.assertEqual(len(importer.deleted), 2, importer.result)
        post_import_update_resource_counts.run()

        source.refresh_from_db()
        self.assertEqual((source.active_concepts, source.active_mappings), (1, 0))
        self.assertFalse(Concept.objects.filter(_counted__isnull=True).exists())
        self.assertFalse(Mapping.objects.filter(_counted__isnull=True).exists())

    @patch('core.common.tasks.update_active_count')
    def test_post_import_update_resource_counts(self, update_active_count_mock):
        source = OrganizationSourceFactory()
        concept1 = ConceptFactory(_counted=None, parent=source)
        concept2 = ConceptFactory(_counted=True, parent=source)
        mapping1 = MappingFactory(_counted=None, parent=source)
        mapping2 = MappingFactory(_counted=True, parent=source)

        post_import_update_resource_counts.run()
        concept1.refresh_from_db()
        mapping1.refresh_from_db()
        concept2.refresh_from_db()
        mapping2.refresh_from_db()

        self.assertTrue(concept1._counted)  # pylint: disable=protected-access
        self.assertTrue(mapping1._counted)  # pylint: disable=protected-access
        self.assertTrue(concept2._counted)  # pylint: disable=protected-access
        self.assertTrue(mapping2._counted)  # pylint: disable=protected-access

        self.assertEqual(
            update_active_count_mock.call_args_list,
            [call(Source, source.id, 'active_concepts'), call(Source, source.id, 'active_mappings')])

    @patch('core.common.tasks.update_active_count')
    def test_post_import_update_resource_counts_skips_failing_source(self, update_active_count_mock):
        sources = [OrganizationSourceFactory(), OrganizationSourceFactory()]
        for source in sources:
            ConceptFactory(_counted=None, parent=source)
            MappingFactory(_counted=None, parent=source)

        update_active_count_mock.side_effect = [DatabaseError('gone'), None, ValueError('any other error'), None]

        post_import_update_resource_counts.run()

        self.assertEqual(update_active_count_mock.call_count, 4)
        # the first source of each list fails and is skipped, and keeps a row uncounted, so the next pass counts it
        # again; the other is counted
        for model, failed_call in ((Concept, 0), (Mapping, 2)):
            self.assertEqual(
                set(model.objects.filter(
                    parent__in=sources, _counted__isnull=True).values_list('parent_id', flat=True)),
                {update_active_count_mock.call_args_list[failed_call].args[1]})

    @patch('core.common.tasks.logger')
    def test_post_import_update_resource_counts_skips_a_source_deleted_after_the_pass_read_it(self, logger_mock):
        deleted, kept = OrganizationSourceFactory(), OrganizationSourceFactory()
        MappingFactory(_counted=None, parent=deleted)
        kept_concept = ConceptFactory(_counted=None, parent=kept)
        set_active_concepts = Source.set_active_concepts

        def delete_and_count(source):  # another task deletes a source the pass has read
            Source.objects.filter(id=deleted.id).delete()
            set_active_concepts(source)

        with patch.object(Source, 'set_active_concepts', autospec=True, side_effect=delete_and_count), \
                patch.object(Source, 'set_active_mappings') as set_active_mappings_mock:
            post_import_update_resource_counts.run()

        kept_concept.refresh_from_db()
        kept.refresh_from_db()
        self.assertTrue(kept_concept._counted)  # pylint: disable=protected-access
        self.assertEqual(kept.active_concepts, 1)
        set_active_mappings_mock.assert_not_called()
        logger_mock.warning.assert_not_called()

    def test_post_import_update_resource_counts_marks_the_rows_then_counts_under_the_count_tasks_lock(self):
        # the mark holds its rows' locks only while it runs, so the count can't deadlock with a delete in either lock
        # order; and it counts as the source's count tasks do, so neither saves a total read before the other's
        concept = ConceptFactory(_counted=None)

        with CaptureQueriesContext(connection) as queries:
            post_import_update_resource_counts.run()

        statements = [query['sql'] for query in queries.captured_queries]
        mark = next(i for i, sql in enumerate(statements) if sql.startswith('UPDATE "concepts" SET "_counted"'))
        count_lock = statements.index(
            f"SELECT pg_advisory_xact_lock(hashtextextended('Source.active_concepts.{concept.parent_id}', 0))")
        self.assertLess(mark, count_lock)
        self.assertFalse([sql for sql in statements if 'FOR UPDATE' in sql or 'FOR NO KEY UPDATE' in sql])

    @patch('core.common.tasks.update_active_count')
    def test_post_import_update_resource_counts_leaves_rows_added_during_a_pass_to_the_next(
            self, update_active_count_mock):
        source = OrganizationSourceFactory()
        ConceptFactory(_counted=None, parent=source)
        added = []
        update_active_count_mock.side_effect = lambda *_: added.extend([
            ConceptFactory(_counted=None, parent=source), MappingFactory(_counted=None, parent=source)])

        post_import_update_resource_counts.run()

        # rows added once the pass started are counted by the next one, mappings included: each list is read as
        # the pass starts
        update_active_count_mock.assert_called_once_with(Source, source.id, 'active_concepts')
        for resource in added:
            resource.refresh_from_db()
            self.assertIsNone(resource._counted)  # pylint: disable=protected-access

        update_active_count_mock.side_effect = None
        post_import_update_resource_counts.run()

        self.assertEqual(
            update_active_count_mock.call_args_list[1:],
            [call(Source, source.id, 'active_concepts'), call(Source, source.id, 'active_mappings')])
        for resource in added:
            resource.refresh_from_db()
            self.assertTrue(resource._counted)  # pylint: disable=protected-access

    @patch('core.sources.models.update_active_count')
    def test_dropped_children_are_recounted_with_the_count_lock(self, update_active_count_mock):
        source = OrganizationSourceFactory()

        source.index_dropped_children([], [])

        self.assertEqual(
            update_active_count_mock.call_args_list,
            [call(Source, source.id, 'active_concepts'), call(Source, source.id, 'active_mappings')])

    @patch('core.common.tasks.post_import_update_resource_counts.apply_async')
    def test_post_import_update_resource_counts_runs_one_copy_at_a_time(self, apply_async_mock):
        concept = ConceptFactory(_counted=None)

        with try_job_lock(POST_IMPORT_COUNTS_LOCK) as acquired:  # another copy is counting
            self.assertTrue(acquired)
            post_import_update_resource_counts.run()

        concept.refresh_from_db()
        self.assertIsNone(concept._counted)  # pylint: disable=protected-access
        # it doesn't wait on a worker, and doesn't drop its import's rows either: it's queued again
        apply_async_mock.assert_called_once_with(queue='default', countdown=POST_IMPORT_COUNTS_REQUEUE_SECONDS)

        post_import_update_resource_counts.run()

        concept.refresh_from_db()
        self.assertTrue(concept._counted)  # pylint: disable=protected-access
        apply_async_mock.assert_called_once()

    def test_post_import_update_resource_counts_holds_its_lock_while_it_counts(self):
        def lock_is_free():
            with try_job_lock(POST_IMPORT_COUNTS_LOCK) as acquired:
                return acquired

        free_while_counting = []
        with patch('core.common.tasks.count_uncounted_resources',
                   side_effect=lambda: free_while_counting.append(lock_is_free())):
            post_import_update_resource_counts.run()
        self.assertEqual(free_while_counting, [False])
        self.assertTrue(lock_is_free())

        with patch('core.common.tasks.count_uncounted_resources', side_effect=DatabaseError('lookup failed')):
            with self.assertRaises(DatabaseError):
                post_import_update_resource_counts.run()
        self.assertTrue(lock_is_free())

    @patch('core.common.tasks.count_uncounted_resources')
    def test_post_import_update_resource_counts_keeps_one_copy_in_the_queue(self, count_mock):
        with patch.object(QueueOnceRedisBackend, 'redis', new_callable=PropertyMock,
                          return_value=fakeredis.FakeRedis(server=fakeredis.FakeServer())), \
                patch.object(app, 'send_task') as send_task_mock:
            post_import_update_resource_counts.apply_async(queue='default')
            post_import_update_resource_counts.apply_async(queue='default')  # the queued copy will read its rows
            self.assertEqual(send_task_mock.call_count, 1)

            post_import_update_resource_counts()  # a copy releases its queue lock as it starts
            count_mock.assert_called_once()

            post_import_update_resource_counts.apply_async(queue='default')  # may end after the copy read its list
            self.assertEqual(send_task_mock.call_count, 2)

    @patch('core.importers.models.BulkImportInline')
    def test_bulk_import_parts_inline(self, bulk_import_inline_mock):
        bulk_import_inline_mock.run = Mock()

        bulk_import_parts_inline([1, 2], 'username', True)  # pylint: disable=no-value-for-parameter
        bulk_import_inline_mock.assert_called_once_with(
            content=None, username='username', update_if_exists=True, input_list=[1, 2],
            self_task_id=ANY, skip_hierarchy_tasks=True, index=True, isolated=False
        )
        bulk_import_inline_mock().run.assert_called_once()

        bulk_import_inline_mock.reset_mock()
        bulk_import_parts_inline([1, 2], 'username', True, False)  # pylint: disable=no-value-for-parameter
        bulk_import_inline_mock.assert_called_once_with(
            content=None, username='username', update_if_exists=True, input_list=[1, 2],
            self_task_id=ANY, skip_hierarchy_tasks=True, index=False, isolated=False
        )

    @patch('core.importers.models.BulkImportInline')
    def test_bulk_import_inline(self, bulk_import_inline_mock):
        bulk_import_inline_mock.run = Mock()
        bulk_import_inline_mock.return_value.claim_import_targets.return_value = None

        bulk_import_inline([1, 2], 'username', True)  # pylint: disable=no-value-for-parameter
        bulk_import_inline_mock.assert_called_once_with(  # the import's size decides
            content=[1, 2], username='username', update_if_exists=True, index=None, isolated_version=False,
            self_task_id=ANY, prepare=False
        )
        bulk_import_inline_mock().run.assert_called_once()

        bulk_import_inline_mock.reset_mock()
        bulk_import_inline([1, 2], 'username', True, False)  # pylint: disable=no-value-for-parameter
        bulk_import_inline_mock.assert_called_once_with(
            content=[1, 2], username='username', update_if_exists=True, index=False, isolated_version=False,
            self_task_id=ANY, prepare=False
        )

    @patch('core.importers.models.BulkImportParallelRunner')
    def test_bulk_import_parallel_inline(self, runner_mock):
        runner_mock.return_value.claim_import_targets.return_value = None
        bulk_import_parallel_inline('content', 'username', True, 2, False)  # pylint: disable=no-value-for-parameter
        runner_mock.assert_called_once_with(
            content='content', username='username', update_if_exists=True, parallel=2, self_task_id=ANY,
            index=False, isolated_version=False, prepare=False
        )
        runner_mock().run.assert_called_once()

    @patch('core.importers.models.BulkImportInline')
    @patch('core.importers.models.BulkImportParallelRunner')
    def test_an_import_into_a_source_another_import_writes_to_does_not_run(self, runner_mock, inline_mock):
        for importer_mock in (runner_mock, inline_mock):
            importer_mock.return_value.claim_import_targets.return_value = 'busy'

        with self.assertRaisesMessage(ImportRefused, 'busy'):
            bulk_import_parallel_inline('content', 'username', True, 2)  # pylint: disable=no-value-for-parameter
        with self.assertRaisesMessage(ImportRefused, 'busy'):
            bulk_import_inline('content', 'username', True)  # pylint: disable=no-value-for-parameter

        runner_mock().run.assert_not_called()
        inline_mock().run.assert_not_called()
        runner_mock().prepare.assert_not_called()  # a refused import reads none of the sources it names
        inline_mock().prepare.assert_not_called()

    def test_a_refused_import_fails_with_why(self):
        task = Task.new(queue='bulk_import_0', username='ocladmin', name='core.common.tasks.bulk_import_inline')
        Task.objects.filter(id=task.id).update(state=STARTED)

        with self.assertRaises(ImportRefused) as context:
            Task.refuse_import(task.id, 'busy')
        Task.on_failure(context.exception, task.id, [], {}, None)

        task.refresh_from_db()
        self.assertEqual((task.state, task.message, task.error_message), (FAILURE, 'busy', 'busy'))

    @patch('core.importers.importer.Importer')
    def test_a_seed_sent_again_once_it_queued_its_subtasks_is_not_run_again(self, importer_mock):
        task = Task.new(queue='bulk_import_root', username='ocladmin', name=Task.IMPORT_IN_SUBTASKS_TASK_NAME)
        bulk_import_new.push_request(id=task.id)
        try:
            bulk_import_new.run('path', 'ocladmin', 'Organization', 'Org')
            importer_mock.assert_called_once()
            Task.objects.filter(id=task.id).update(state=STARTED, result=json.dumps(
                {'import_task': [['final-task-id', None], None], 'subtask_ids': ['part-1']}))
            with self.assertRaises(Ignore):
                bulk_import_new.run('path', 'ocladmin', 'Organization', 'Org')
        finally:
            bulk_import_new.pop_request()
        importer_mock.assert_called_once()

    def test_an_import_reads_its_sources_once_it_has_claimed_them(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='ClaimFirstOrg'), mnemonic='S')
        lines = [{'type': 'Source Version', 'id': 'v1', 'owner': 'ClaimFirstOrg', 'owner_type': 'Organization',
                  'source': 'S', 'description': 'v1'}]
        for importer_class in (BulkImportInline, BulkImportParallelRunner):
            with self.subTest(importer_class.__name__):
                task = Task.new(queue='bulk_import_0', username='ocladmin')
                with patch('core.importers.models.IsolatedVersionCommit.preflight') as preflight_mock:
                    importer = importer_class(
                        json.dumps(lines[0]), 'ocladmin', True, self_task_id=task.id, isolated_version=True,
                        prepare=False)
                    preflight_mock.assert_not_called()
                    self.assertIsNone(importer.claim_import_targets())
                    preflight_mock.side_effect = lambda *_: self.assertEqual(
                        Task.objects.get(id=task.id).import_targets, [source.uri])  # pylint: disable=cell-var-from-loop
                    importer.prepare()
                preflight_mock.assert_called_once()
                Task.objects.filter(id=task.id).update(state=SUCCESS)

    @patch('core.importers.models.BulkImport')
    def test_bulk_import(self, bulk_import_mock):
        bulk_import_mock.run = Mock()

        bulk_import([1, 2], 'username', True)
        bulk_import_mock.assert_called_once_with(
            content=[1, 2], username='username', update_if_exists=True
        )
        bulk_import_mock().run.assert_called_once()


class ImportTaskTest(OCLTestCase):

    def test_import_task_from_async_result_for_unexisting_task(self):
        async_result = Mock()
        async_result.state = 'PENDING'
        import_task = ImportTask.import_task_from_async_result(async_result)
        self.assertIsNone(import_task)

    def test_import_task_from_async_result_for_other_task(self):
        async_result = Mock()
        async_result.result = {}
        async_result.state = 'SUCCESS'
        import_task = ImportTask.import_task_from_async_result(async_result)
        self.assertIsNone(import_task)

    def test_import_task_from_async_result_for_import_task(self):
        async_result = Mock()
        async_result.result = {'import_task': ('id', '1')}
        async_result.state = 'SUCCESS'
        import_task = ImportTask.import_task_from_async_result(async_result)
        self.assertIsNotNone(import_task)

    def test_import_task_from_json(self):
        json_task = {'import_task': ('id', '1')}
        import_task = ImportTask.import_task_from_json(json_task)
        self.assertIsNotNone(import_task)

    def test_import_task_from_json_without_import_task(self):
        self.assertIsNone(ImportTask.import_task_from_json({}))
        self.assertIsNone(ImportTask.import_task_from_json({'foo': 'bar'}))

    def test_revoke(self):
        import_task = ImportTask()
        mock = Mock()

        import_task.import_async_result = mock
        import_task.revoke()

        mock.revoke.assert_called_once_with()

    def test_revoke_with_subtasks(self):
        import_task = ImportTask(subtask_ids=['sub-1', 'sub-2'])
        import_task.import_async_result = Mock()

        with patch('core.importers.importer.AsyncResult') as async_result_mock:
            import_task.revoke()

        self.assertEqual(async_result_mock.call_count, 2)
        async_result_mock.assert_has_calls([call('sub-1'), call('sub-2')], any_order=True)
        self.assertEqual(async_result_mock.return_value.revoke.call_count, 2)
        async_result_mock.return_value.revoke.assert_called_with(terminate=True, signal='SIGKILL')

    def test_import_async_result_from_import_task_tuple(self):
        import_task = ImportTask(import_task=(('task-id', None), None))
        result = import_task.import_async_result
        self.assertIsNotNone(result)
        self.assertEqual(result.id, 'task-id')
        self.assertIs(import_task.import_async_result, result)  # cached on second access

    def test_time_finished_from_ready_import_async_result(self):
        import_task = ImportTask()
        import_task.import_async_result = Mock(state=SUCCESS, result={'time_finished': 'sometime'})
        self.assertEqual(import_task.time_finished, 'sometime')

    def test_an_import_the_previous_finisher_ended_keeps_its_summary(self):
        import_task = ImportTask(subtask_ids=['a'])
        import_task.import_async_result = Mock(state=SUCCESS, result={
            'time_finished': 'sometime', 'final_summary': {'total': 2, 'processed': 2, 'created': 2}})

        self.assertEqual((import_task.summary.processed, import_task.summary.created), (2, 2))

    @patch('core.importers.importer.AsyncResult')
    def test_a_finisher_run_again_counts_the_subtasks_whatever_the_previous_one_returned(self, async_result_mock):
        subtasks = {'a': Mock(ready=Mock(return_value=True), result=[CREATED, CREATED]),
                    'b': Mock(ready=Mock(return_value=False))}
        async_result_mock.side_effect = lambda task_id: subtasks[task_id]
        for subtask_ids, state in ((['a'], SUCCESS), (['a', 'b'], FAILURE)):  # all ended, or one never started
            lines = [[['Concept', '', 0, 2]], [['Mapping', '', 0, 1]]][:len(subtask_ids)]
            import_task = ImportTask(subtask_ids=subtask_ids, subtask_lines=lines)
            import_task.import_async_result = Mock(state=SUCCESS, result={
                'time_finished': 'sometime', 'final_summary': {'total': 2, 'processed': 2, 'created': 2}})
            task = Task.new(username='ocladmin', state=SUCCESS)

            import_task.finish(task)  # as a redelivered message would run it

            task.refresh_from_db()
            self.assertEqual((task.state, task.json_result['summary']['created']), (state, 2))
        self.assertIn('The import stopped before Mapping 1 to 1.', task.report_result)

    def test_time_finished_of_a_lost_finisher(self):
        import_task = ImportTask()
        import_task.import_async_result = Mock(state=FAILURE, result=WorkerLostError('Lost'))

        self.assertIsNone(import_task.time_finished)
        self.assertEqual(import_task.summary.processed, 0)

    def test_time_finished_setter(self):
        import_task = ImportTask()
        import_task.time_finished = 'explicit-value'
        self.assertEqual(import_task.time_finished, 'explicit-value')

    def test_summary_and_related_computed_fields(self):
        import_task = ImportTask(subtask_ids=['t1', 't2', 't3', 't4', 't5', 't6', 't7'])
        import_task.import_async_result = Mock(ready=Mock(return_value=False))
        import_task._ending = True  # pylint: disable=protected-access  # as the finisher counts them

        def make_child(ready, result):
            return Mock(ready=Mock(return_value=ready), result=result)

        children_by_id = {
            't1': make_child(True, CREATED),
            't2': make_child(True, UPDATED),
            't3': make_child(True, DELETED),
            't4': make_child(True, PERMISSION_DENIED),
            't5': make_child(True, UNCHANGED),
            't6': make_child(True, 'some failure'),
            't7': make_child(False, None),
        }

        with patch('core.importers.importer.AsyncResult', side_effect=lambda tid: children_by_id[tid]):
            summary = import_task.summary

        self.assertEqual(summary.processed, 6)
        self.assertEqual(summary.created, 1)
        self.assertEqual(summary.updated, 1)
        self.assertEqual(summary.deleted, 1)
        self.assertEqual(summary.permission_denied, 1)
        self.assertEqual(summary.unchanged, 1)
        self.assertEqual(summary.failed, 1)
        self.assertEqual(summary.failures, ['some failure'])

        self.assertIsNotNone(import_task.json)
        self.assertIsNotNone(import_task.report)
        self.assertGreaterEqual(import_task.elapsed_seconds, 0)
        self.assertIn('some failure', import_task.detailed_summary)

    def test_summary_counts_resources_left_alone_as_existing(self):
        import_task = ImportTask(subtask_ids=['t1'])
        import_task.import_async_result = Mock(ready=Mock(return_value=False))
        import_task._ending = True  # pylint: disable=protected-access  # as the finisher counts them
        child = Mock(ready=Mock(return_value=True), result=[EXISTS, EXISTS, CREATED])

        with patch('core.importers.importer.AsyncResult', return_value=child):
            summary = import_task.summary

        self.assertEqual((summary.processed, summary.existing, summary.created, summary.failed), (3, 2, 1, 0))
        self.assertIn('Existing: 2', import_task.detailed_summary)

    @patch('core.importers.importer.ResourceImporter.import_resource', return_value=None)
    def test_a_resource_left_alone_is_reported_as_existing(self, _):
        subtask = ImporterSubtask('path', 'ocladmin', 'user', 'ocladmin', 'CodeSystem', [], update_if_exists=False)

        line = io.BytesIO(b'{"resourceType": "CodeSystem", "id": "T99", "url": "http://x"}')
        results = subtask.import_resource(line, 'file.json', 0, 1)

        self.assertEqual(results, [EXISTS])

    @patch('core.importers.importer.ResourceImporter.import_resource', return_value=None)
    def test_an_import_that_updates_reports_an_unhandled_resource_as_before(self, _):
        subtask = ImporterSubtask('path', 'ocladmin', 'user', 'ocladmin', 'CodeSystem', [])

        line = io.BytesIO(b'{"resourceType": "CodeSystem", "id": "T99", "url": "http://x"}')
        results = subtask.import_resource(line, 'file.json', 0, 1)

        self.assertEqual(results, [
            'Failed to import resource with id T99 from path/file.json to user/ocladmin by ocladmin due to: None'])

    @patch('core.importers.importer.ResourceImporter.import_resource', return_value=False)
    def test_an_invalid_resource_says_which_fields_are_missing(self, _):
        subtask = ImporterSubtask('path', 'ocladmin', 'user', 'ocladmin', 'Concept', [], isolated=True)

        results = subtask.import_resource(io.BytesIO(b'{"type": "Concept", "id": "T99"}'), 'file.json', 0, 1)

        self.assertEqual(results, [
            'Failed to import resource with id T99 from path/file.json to user/ocladmin by ocladmin due to: '
            '{"concept_class": ["This field is required."]}'])

    def test_summary_returns_initial_summary_when_no_import_async_result(self):
        import_task = ImportTask(initial_summary=ImportTaskSummary(total=5))
        self.assertEqual(import_task.summary.total, 5)
        self.assertEqual(import_task.summary.processed, 0)


@patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
@patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
@patch('core.importers.models.index_concepts_mapped_codes', Mock())
@patch('core.importers.models.batch_index_resources', Mock(__name__='batch_index_resources'))
class ImportTypeTasksTest(OCLTestCase):
    """
    An import with `import_type`, run through its tasks. `results` stands in for Redis: what each task returned, or the
    error its worker was lost with.
    """
    def setUp(self):
        super().setUp()
        OrganizationFactory(mnemonic='Regen')
        self.results = {}
        self.read_ids = []  # of the results read
        for target, replacement in (
                ('core.importers.importer.AsyncResult', self.get_result),
                ('core.importers.importer.result_from_tuple', lambda as_tuple: self.get_result(as_tuple[0][0])),
                ('core.importers.importer.Importer.MIN_BATCH_SIZE', 2),
        ):
            patcher = patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def get_result(self, task_id):
        self.read_ids.append(task_id)
        result = self.results.get(task_id)
        state = PENDING if task_id not in self.results else FAILURE if isinstance(result, Exception) else SUCCESS
        return Mock(
            state=state, result=result, ready=lambda: state != PENDING, as_tuple=lambda: ((task_id, None), None))

    def run_import(  # pylint: disable=too-many-locals,too-many-arguments
            self, lines, lost_subtask=None, isolated_version=True, finish=True, slow_subtask=None):
        """
        The import's task, once its subtasks ran in turn. The groups after a lost one don't run, as with Celery, nor
        those after a slow one, which still runs (run_rest).
        """
        task = Task.new(username='ocladmin', queue='bulk_import_root', name='core.common.tasks.bulk_import_new')
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as file, \
                self.captureOnCommitCallbacks(execute=True):
            self.addCleanup(os.remove, file.name)  # read again by a slow subtask (run_rest)
            file.write('\n'.join(json.dumps(line) for line in lines))
            file.flush()
            args = (file.name, 'ocladmin', 'Organization', 'Regen', 'default', False, isolated_version)
            bulk_import_new.push_request(id=task.id)  # as a worker runs it, but for its lock, which needs Redis
            try:
                with patch('core.importers.importer.bulk_import_queue') as queue_mock:
                    queue_mock.si.return_value.apply_async.side_effect = lambda **_: setattr(
                        self, 'recorded_plan', Task.objects.get(id=task.id).result_all)
                    result = bulk_import_new.run(*args)
            finally:
                bulk_import_new.pop_request()
            bulk_import_new.on_success(result, task.id, args, {})
            *self.groups, self.finisher = queue_mock.si.call_args[0][0]
            lost_id = 'none' if lost_subtask is None else result['subtask_ids'][lost_subtask]
            slow_id = 'none' if slow_subtask is None else result['subtask_ids'][slow_subtask]
            for group in self.groups:
                task_ids = [part.options.get('task_id') for part in group.tasks]
                for task_id, part in zip(task_ids, group.tasks):
                    if task_id != slow_id:
                        self.results[task_id] = \
                            WorkerLostError('Worker exited prematurely: signal 9 (SIGKILL) Job: 1.') \
                            if task_id == lost_id else json.loads(json.dumps(part()))
                if lost_id in self.results or slow_id in task_ids:
                    break
        if finish:
            self.finisher()
        task.refresh_from_db()
        return task

    def run_rest(self, task):
        """The import's task, once the subtasks that hadn't ended ran, and the finisher"""
        for group in self.groups:
            for part in group.tasks:
                if part.options.get('task_id') not in self.results:
                    self.results[part.options.get('task_id')] = json.loads(json.dumps(part()))
        self.finisher()
        task.refresh_from_db()
        return task

    @staticmethod
    def get_lines(mnemonics, version):
        source = {
            'type': 'Source', 'id': 'LOINC', 'name': 'LOINC', 'owner_type': 'Organization', 'owner': 'Regen',
            'default_locale': 'en', 'supported_locales': 'en'}
        return [
            source, IsolatedVersionImportTest.version(version, released=False),
            *[IsolatedVersionImportTest.concept(mnemonic) for mnemonic in mnemonics],
            IsolatedVersionImportTest.mapping('M1', mnemonics[0], mnemonics[1])]

    @patch('core.tasks.models.app', Mock())
    def test_a_message_sent_again_once_its_import_ended_runs_nothing(self):
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'))
        self.assertEqual((task.state, task.import_targets), (SUCCESS, None))

        self.assertFalse(Task.start_import_subtasks(task.id))  # bulk_import_queue's
        bulk_import_new.push_request(id=task.id)
        try:
            with patch('core.importers.importer.Importer') as importer_mock, self.assertRaises(Ignore):
                bulk_import_new.run('path', 'ocladmin', 'Organization', 'Regen')
        finally:
            bulk_import_new.pop_request()
        importer_mock.assert_not_called()

    @patch('core.tasks.models.app', Mock())
    def test_a_finished_seed_delivered_again_keeps_its_row(self):
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'))
        finished = Task.objects.filter(id=task.id).values('state', 'finished_at', 'result').first()

        with self.assertRaises(Ignore):  # before the row is changed: the guard in the task would be too late
            Task.before_start(task.id, [], {}, name=Task.IMPORT_IN_SUBTASKS_TASK_NAME)

        self.assertEqual(Task.objects.filter(id=task.id).values('state', 'finished_at', 'result').first(), finished)

    def test_a_seed_holds_its_source_until_its_import_ends(self):
        source_uri = '/orgs/Regen/sources/LOINC/'
        other = Task.new(username='ocladmin', queue='bulk_import_0')
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'), finish=False)

        self.assertEqual(task.state, SUCCESS)  # its own task ended once it queued its subtasks
        self.assertEqual(task.import_targets, [source_uri])
        self.assertEqual(Task.claim_import_targets(other.id, [source_uri]), IMPORT_TARGET_BUSY_UNNAMED.format(
            source_uri))

        self.finisher()
        task.refresh_from_db()

        self.assertIsNone(task.import_targets)
        self.assertIsNone(Task.claim_import_targets(other.id, [source_uri]))
        other.refresh_from_db()
        self.assertEqual(other.import_targets, [source_uri])

    def test_a_seed_lost_before_it_queued_its_subtasks_frees_its_source(self):
        task = Task.new(username='ocladmin', queue='bulk_import_root', name=Task.IMPORT_IN_SUBTASKS_TASK_NAME)
        Task.objects.filter(id=task.id).update(state=STARTED, import_targets=['/orgs/Regen/sources/LOINC/'])
        other = Task.new(username='ocladmin', queue='bulk_import_0')
        self.assertEqual(
            Task.claim_import_targets(other.id, ['/orgs/Regen/sources/LOINC/']),
            IMPORT_TARGET_BUSY_UNNAMED.format('/orgs/Regen/sources/LOINC/'))

        Task.fail_lost_import(task.id, WorkerLostError('lost'))

        task.refresh_from_db()
        self.assertEqual(task.state, FAILURE)
        self.assertIsNone(task.import_targets)
        self.assertIsNone(Task.claim_import_targets(other.id, ['/orgs/Regen/sources/LOINC/']))

    def test_a_seed_lost_before_its_subtasks_started_frees_its_source_and_they_never_run(self):
        source_uri = '/orgs/Regen/sources/LOINC/'
        other = Task.new(username='ocladmin', queue='bulk_import_0')
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'), finish=False)
        Task.objects.filter(id=task.id).update(state=STARTED, result=json.dumps(self.recorded_plan))

        Task.fail_lost_import(task.id, WorkerLostError('lost'))

        task.refresh_from_db()
        self.assertEqual((task.state, task.import_targets), (FAILURE, None))
        self.assertEqual(task.message, IMPORT_STOPPED_WHILE_PREPARED.format('lost'))
        self.assertIsNone(Task.claim_import_targets(other.id, [source_uri]))
        with patch('core.common.tasks.chord') as chord_mock:
            bulk_import_queue([*self.groups, self.finisher])  # sent just before its process was lost
        chord_mock.assert_not_called()

    def test_a_seed_lost_after_its_subtasks_started_holds_its_source(self):
        source_uri = '/orgs/Regen/sources/LOINC/'
        other = Task.new(username='ocladmin', queue='bulk_import_0')
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'), finish=False)
        Task.objects.filter(id=task.id).update(state=STARTED, result=json.dumps(self.recorded_plan))
        with patch('core.common.tasks.chord') as chord_mock:
            bulk_import_queue([*self.groups, self.finisher])
        chord_mock.assert_called_once()

        Task.fail_lost_import(task.id, WorkerLostError('lost'))

        self.assertEqual(Task.claim_import_targets(other.id, [source_uri]), IMPORT_TARGET_BUSY_UNNAMED.format(
            source_uri))
        self.finisher()
        self.assertIsNone(Task.claim_import_targets(other.id, [source_uri]))

    def test_a_seed_that_fails_as_it_queues_its_subtasks_frees_its_source_unless_they_started(self):
        for is_started in (False, True):
            with self.subTest(is_started=is_started):
                task = Task.new(
                    username='ocladmin', queue='bulk_import_root', name=Task.IMPORT_IN_SUBTASKS_TASK_NAME)
                Task.objects.filter(id=task.id).update(state=STARTED)

                def send(parts):
                    if is_started:  # pylint: disable=cell-var-from-loop
                        with patch('core.common.tasks.chord'):
                            bulk_import_queue(parts)
                    raise ConnectionError('broker')

                with tempfile.NamedTemporaryFile('w', suffix='.json') as file, \
                        patch('core.importers.importer.bulk_import_queue') as queue_mock:
                    file.write('\n'.join(json.dumps(line) for line in self.get_lines(['A', 'B'], 'v1')))
                    file.flush()
                    queue_mock.si.side_effect = lambda parts: Mock(
                        apply_async=lambda **_: send(list(parts)))  # pylint: disable=cell-var-from-loop
                    with self.assertRaises(ConnectionError):
                        Importer(
                            task.id, file.name, 'ocladmin', 'Organization', 'Regen', isolated_version=True).run()

                task.refresh_from_db()
                self.assertEqual(task.import_targets, ['/orgs/Regen/sources/LOINC/'] if is_started else None)
                self.assertEqual(bool(task.result_all.get('import_task')), is_started)
                Task.objects.filter(id=task.id).update(import_targets=None)

    def test_the_result_is_kept_with_the_import_s_task(self):
        first_task = self.run_import(self.get_lines(['A', 'B', 'C'], 'v1'))
        task = self.run_import(self.get_lines(['A', 'B'], 'v2')[1:])
        self.results.clear()  # Redis keeps them for CELERY_RESULT_EXPIRES

        data = TaskDetailSerializer(
            task, context={'request': Mock(query_params=QueryDict('result=json'))}).data

        self.assertEqual(first_task.json_result['summary']['failures'], [])
        self.assertEqual(first_task.json_result['summary']['created'], 6)
        self.assertEqual(data['state'], SUCCESS)
        self.assertIsNotNone(data['finished_at'])
        self.assertEqual(data['summary'], {
            'total': 4, 'processed': 4, 'created': 1, 'updated': 0, 'deleted': 0, 'exists': 0, 'failed': 0,
            'not_found': 0, 'permission_denied': 0, 'unchanged': 3, 'dependencies': ANY})
        self.assertEqual(data['result']['summary']['dropped'], {'concepts': 1, 'mappings': 0})
        self.assertIn('Processed: 4/4', data['report'])
        self.assertIn("Dropped: {'concepts': 1, 'mappings': 0}", data['report'])
        self.assertEqual(data['message'], data['report'])

    def test_a_lost_worker_fails_the_import_and_the_report_names_the_lines_left_out(self):
        task = self.run_import(self.get_lines(['A', 'B', 'C', 'D', 'E'], 'v1'), lost_subtask=2)
        self.results.clear()

        self.assertEqual(task.state, FAILURE)
        self.assertIsNotNone(task.finished_at)
        self.assertEqual(Concept.objects.filter(id=F('versioned_object_id')).count(), 3)
        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v1').exists())
        data = TaskListSerializer(task).data
        self.assertEqual(data['state'], FAILURE)
        self.assertEqual(data['summary'], {
            'total': 8, 'processed': 6, 'created': 4, 'updated': 0, 'deleted': 0, 'exists': 0, 'failed': 2,
            'not_found': 0, 'permission_denied': 0, 'unchanged': 0, 'dependencies': ANY})
        self.assertEqual(task.json_result['summary']['failures'], [
            'Concept 3 to 4 may not have been imported, due to: '
            'Worker exited prematurely: signal 9 (SIGKILL) Job: 1.',
            'The import stopped before Mapping 1 to 1, Source Version 1 to 1.'])
        self.assertIn('The import stopped before Mapping 1 to 1, Source Version 1 to 1.', data['message'])

    def test_an_import_with_a_lost_worker_still_lists_before_it_ends(self):
        task = self.run_import(self.get_lines(['A', 'B', 'C', 'D', 'E'], 'v1'), lost_subtask=2, finish=False)

        data = json.loads(json.dumps(TaskListSerializer(task).data, default=str))

        self.assertEqual(data['state'], STARTED)  # the finisher counts the lines of the lost subtask as failed
        self.assertEqual((data['summary']['processed'], data['summary']['failed']), (4, 0))
        self.assertIn('Processed: 4/8', data['message'])

    def test_a_running_import_counts_the_subtasks_that_ended_in_any_order_without_reading_their_results(self):
        task = self.run_import(self.get_lines(['A', 'B', 'C', 'D', 'E'], 'v1'), slow_subtask=2, finish=False)
        subtask_ids = task.result_all['subtask_ids']
        self.read_ids.clear()

        data = json.loads(json.dumps(TaskListSerializer(task).data, default=str))

        self.assertEqual(data['state'], STARTED)
        self.assertEqual(data['summary'], {  # the source, and the concepts but those of the slow subtask, C and D
            'total': 8, 'processed': 4, 'created': 4, 'updated': 0, 'deleted': 0, 'invalid': 0, 'failed': 0,
            'exists': 0, 'not_found': 0, 'permission_denied': 0, 'unchanged': 0})
        self.assertIn('Processed: 4/8', data['message'])
        self.assertIsNone(data['finished_at'])
        self.assertEqual(set(self.read_ids) & set(subtask_ids), set())

        task = self.run_rest(task)

        self.assertEqual(task.state, SUCCESS)
        self.assertEqual((task.json_result['summary']['processed'], task.json_result['summary']['created']), (8, 8))

    def test_a_running_import_s_summary_is_that_of_an_import_without_import_type(self):
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'), finish=False)
        old = Task.new(username='ocladmin', name='core.common.tasks.bulk_import_parallel_inline')
        importer = BulkImportInline('', 'ocladmin', False, input_list=[{'type': 'noop'}])
        importer.self_task_id = old.id
        importer.set_task()
        importer.total, importer.processed, importer.not_found = 5, 1, [{'type': 'Concept', 'id': 'X'}]
        importer.notify_progress(force=True)
        old.refresh_from_db()
        ImportTask.add_progress(task.id, [NOT_FOUND])  # a subtask's delete of a missing resource
        task.refresh_from_db()
        summary = dict(task.summary)

        data = TaskListSerializer(task).data

        self.assertEqual(set(summary), {*old.summary, 'dropped'})  # with what the seed dropped
        self.assertEqual((data['state'], data['summary']), (STARTED, summary))
        self.assertEqual((summary['total'], summary['processed'], summary['created']), (5, 6, 5))
        self.assertEqual((summary['not_found'], summary['failed']), (dict(old.summary)['not_found'], 0))

    def test_a_seeding_import_reports_what_it_dropped_as_it_runs_and_keeps_the_finisher_s_summary(self):
        self.run_import(self.get_lines(['A', 'B', 'C'], 'v1'))
        task = self.run_import(self.get_lines(['A', 'B'], 'v2')[1:], finish=False)

        running = TaskListSerializer(task).data

        self.assertEqual((running['state'], running['summary']), (STARTED, {
            'total': 4, 'processed': 4, 'created': 1, 'updated': 0, 'deleted': 0, 'invalid': 0, 'failed': 0,
            'exists': 0, 'not_found': 0, 'permission_denied': 0, 'unchanged': 3,
            'dropped': {'concepts': 1, 'mappings': 0}}))
        self.finisher()
        ImportTask.add_progress(task.id, [CREATED])  # a subtask's message delivered again
        self.results.clear()
        task.refresh_from_db()
        data = TaskListSerializer(task).data
        self.assertEqual((data['state'], data['summary']), (SUCCESS, {
            'total': 4, 'processed': 4, 'created': 1, 'updated': 0, 'deleted': 0, 'exists': 0, 'failed': 0,
            'not_found': 0, 'permission_denied': 0, 'unchanged': 3, 'dependencies': ANY}))
        self.assertIsNotNone(data['finished_at'])
        self.assertIn("Dropped: {'concepts': 1, 'mappings': 0}", data['message'])

    @patch('core.tasks.models.QueueOnce.once_backend', new_callable=PropertyMock)
    def test_an_import_whose_own_task_loses_its_worker_fails(self, once_backend_mock):
        task = Task.new(username='ocladmin', state=STARTED)
        other = Task.new(username='ocladmin', state=STARTED)
        lost = WorkerLostError('Worker exited prematurely: signal 9 (SIGKILL) Job: 1.')
        args = ['/a.json', 'ocladmin', 'Organization', 'Regen', 'default', None, True]

        task_failure.send(sender=bulk_import_new, task_id=task.id, exception=lost, args=args, kwargs={}, einfo=None)
        task_failure.send(sender=bulk_import_new, task_id=other.id, exception=Exception('x'), args=[], kwargs={})
        task_failure.send(sender=import_finisher, task_id=other.id, exception=lost, args=[], kwargs={})

        once_backend_mock.return_value.clear_lock.assert_called_once_with(bulk_import_new.get_key(args, {}))

        task.refresh_from_db()
        self.assertEqual(task.state, FAILURE)
        self.assertIsNotNone(task.finished_at)
        self.assertEqual(task.error_message, str(lost))
        self.assertEqual(task.message, IMPORT_STOPPED_WHILE_PREPARED.format(lost))
        self.assertEqual(task.report_result, task.message)
        for state in (SUCCESS, REVOKED):  # its process lost once it had ended, or once it was cancelled
            ended = Task.new(username='ocladmin', state=state, result=json.dumps({'report': 'Processed: 1/1'}))
            task_failure.send(sender=bulk_import_new, task_id=ended.id, exception=lost, args=args, kwargs={})
            ended.refresh_from_db()
            self.assertEqual((ended.state, ended.report_result), (state, 'Processed: 1/1'))
        other.refresh_from_db()
        self.assertEqual(other.state, STARTED)  # its own process records any other failure, with Task.on_failure

    def test_the_import_s_task_records_its_plan_before_any_subtask_is_queued(self):
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'), finish=False)

        for key in ('import_task', 'subtask_ids', 'subtask_lines'):
            self.assertEqual(self.recorded_plan[key], task.result_all[key])
        self.assertEqual(len(self.recorded_plan['subtask_ids']), 4)

    @patch('core.tasks.models.QueueOnce.once_backend', Mock())
    def test_an_import_whose_own_task_loses_its_worker_after_queuing_its_subtasks_ends_with_them(self):
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'), finish=False)
        Task.objects.filter(id=task.id).update(state=STARTED, result=json.dumps(self.recorded_plan))
        self.assertTrue(Task.start_import_subtasks(task.id))
        lost = WorkerLostError('Worker exited prematurely: signal 9 (SIGKILL) Job: 1.')

        task_failure.send(sender=bulk_import_new, task_id=task.id, exception=lost,
                          args=['/a.json', 'ocladmin', 'Organization', 'Regen'], kwargs={})

        task.refresh_from_db()  # the report says so until the finisher ends the import, if it runs
        self.assertEqual(task.state, FAILURE)
        self.assertEqual(task.message, IMPORT_STOPPED_WHILE_PREPARED.format(lost))
        self.assertEqual(task.result_all['subtask_ids'], self.recorded_plan['subtask_ids'])

        import_finisher.si(task.id)()

        task.refresh_from_db()
        self.assertEqual(task.state, SUCCESS)
        self.assertEqual(task.json_result['summary']['created'], 5)
        self.assertTrue(Source.objects.filter(mnemonic='LOINC', version='v1').exists())

    def test_an_import_scheduled_before_its_lines_were_recorded_still_ends(self):
        task = Task.new(username='ocladmin', state=SUCCESS)
        self.results.update({'a': WorkerLostError('Lost')})
        import_task = ImportTask(import_task=(('final', None), None), subtask_ids=['a', 'b'])

        import_task.finish(task)

        task.refresh_from_db()
        self.assertEqual(task.state, FAILURE)
        self.assertEqual(task.json_result['summary']['failures'], [
            'Some lines may not have been imported, due to: Lost', 'The import stopped before its last lines.'])

    def test_the_lines_of_each_package_file_are_named(self):
        self.assertEqual(
            ImportTask.name_lines([
                ['CodeSystem', 'https://a.org/p/package/a.json', 0, 1],
                ['CodeSystem', 'https://a.org/p/package/b.json', 0, 1], ['Concept', '', 0, 50],
                ['Concept', '', 50, 90]]),
            'CodeSystem 1 to 1 of https://a.org/p/package/a.json, CodeSystem 1 to 1 of https://a.org/p/package/b.json, '
            'Concept 1 to 90')

    def test_an_import_cancelled_while_it_ends_stays_cancelled(self):
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'), finish=False)
        set_result = ImportTask.set_result

        def cancel_then_set_result(import_task, row):
            Task.objects.filter(id=row.id).update(state=REVOKED)
            set_result(import_task, row)

        with patch.object(ImportTask, 'set_result', cancel_then_set_result):
            import_finisher.si(task.id)()

        task.refresh_from_db()
        self.assertEqual(task.state, REVOKED)

    def test_the_finisher_waits_until_the_import_s_own_task_has_ended(self):
        task = self.run_import(self.get_lines(['A', 'B'], 'v1'), finish=False)
        Task.objects.filter(id=task.id).update(state=STARTED)  # with its plan recorded

        with patch.object(import_finisher, 'retry', side_effect=Retry()) as retry_mock, self.assertRaises(Retry):
            import_finisher.si(task.id)()

        retry_mock.assert_called_once()
        task = Task.new(username='ocladmin', state=STARTED)
        for state in (FAILURE, SUCCESS):  # the import ended before it scheduled any part
            Task.objects.filter(id=task.id).update(state=state)
            self.assertIsNone(import_finisher.si(task.id)())
        self.assertIsNone(import_finisher.si('unknown')())

    def test_ocl_lines_are_refused_unless_they_seed_a_version(self):
        lines = self.get_lines(['A', 'B'], 'v1')
        fhir = {'resourceType': 'StructureDefinition', 'type': 'Organization'}

        for content in (lines, [{**lines[2], '__action': 'DELETE'}], [fhir, *lines]):
            with self.assertRaisesMessage(ValidationError, IMPORT_TYPE_OCL_LINES):
                self.run_import(content, isolated_version=False)

        self.assertFalse(Source.objects.filter(mnemonic='LOINC').exists())

    def test_fhir_resources_are_not_taken_for_ocl_lines(self):
        """A non-empty resourceType makes a resource FHIR's, before or after its type"""
        resource_types = ['CodeSystem', 'ValueSet', 'ConceptMap', *ResourceImporter.get_resource_types()]
        for import_type in ('default', 'npm'):
            for profile in (b'{"resourceType": "StructureDefinition", "type": "Organization"}',
                            b'{"type": "Organization", "resourceType": "StructureDefinition"}'):
                for file_path in ('', 'package/a.json'):
                    importer = Importer('id', '/a', 'ocladmin', 'Organization', 'Regen', import_type)
                    resources = {}

                    importer.categorize_resources(io.BytesIO(profile + b'{"resourceType": "CodeSystem"}'),
                                                  '/a', file_path, resource_types, resources)

                    self.assertEqual(resources['Organization'], {})  # nor taken for an OCL organization
                    path_key = '/a/' + file_path if file_path else '/a'
                    self.assertEqual(  # a package's file is one resource
                        resources['CodeSystem'], {} if import_type == 'npm' and file_path else {path_key: 1})
                self.assertFalse(Importer.starts_with_ocl_line(io.BytesIO(profile)))

    def test_a_file_that_isn_t_a_package_s_is_read_whole(self):
        content = b'{"resourceType": "CodeSystem"}{"type": "Concept", "id": "A", "__action": "DELETE"}'
        for import_type in ('default', 'npm'):
            with self.assertRaisesMessage(ValidationError, IMPORT_TYPE_OCL_LINES):
                Importer('id', '/a', 'ocladmin', 'Organization', 'Regen', import_type).categorize_resources(
                    io.BytesIO(content), '/a', '', ['CodeSystem'], {})

    def test_an_ocl_line_can_t_hide_behind_an_object_with_an_empty_key(self):
        hidden = b'{"type": "Concept", "id": "X", "": {}}'
        with self.assertRaisesMessage(ValidationError, IMPORT_TYPE_OCL_LINES):
            Importer('id', '/a', 'ocladmin', 'Organization', 'Regen', 'default').categorize_resources(
                io.BytesIO(hidden + b'{"resourceType": "Concept"}'), '/a', '', ['Concept'], {})
        self.assertTrue(Importer.starts_with_ocl_line(io.BytesIO(hidden)))

        seed = Importer('id', '/a', 'ocladmin', 'Organization', 'Regen', 'default', isolated_version=True)
        resources = {}
        seed.categorize_resources(io.BytesIO(
            b'{"type": "Source Version", "id": "v9", "source": "C", "": {}}{"type": "Source Version", "id": "v1"}'),
            '/a', '', ['Source Version'], resources)
        self.assertEqual(resources['Source Version'], {'/a': 2})  # each version line seen, and built whole
        self.assertEqual([line['id'] for line in seed.version_lines], ['v9', 'v1'])

    def test_a_seed_s_preflight_reads_a_line_s_values_as_its_subtasks_do(self):
        line = b'{"type": "Source Version", "id": 1e2, "owner": "Regen", "source": 1.50}'
        seed = Importer('id', '/a', 'ocladmin', 'Organization', 'Regen', 'default', isolated_version=True)
        seed.categorize_resources(io.BytesIO(line), '/a', '', ['Source Version'], {})

        subtask_line = next(ijson.items(io.BytesIO(line), '', multiple_values=True, use_float=True))
        self.assertEqual(Source.get_import_target(seed.version_lines[0]), Source.get_import_target(subtask_line))
        self.assertEqual(str(seed.version_lines[0]['source']), str(subtask_line['source']))
        self.assertEqual(str(seed.version_lines[0]['id']), str(subtask_line['id']))

        resources = {}  # a package's manifest can hold an integer no float holds
        Importer('id', '/a', 'ocladmin', 'Organization', 'Regen', 'npm').categorize_resources(
            io.BytesIO(b'{"resourceType": "CodeSystem", "buildId": 18446744073709551615}'), '/a', '', ['CodeSystem'],
            resources)
        self.assertEqual(resources['CodeSystem'], {'/a': 1})

    def test_only_a_seed_s_subtask_imports_an_ocl_line(self):
        content = '\n'.join(json.dumps(line) for line in (
            IsolatedVersionImportTest.concept('A'), {'resourceType': '', **IsolatedVersionImportTest.concept('B')},
            {'resourceType': 'CodeSystem', 'type': 'Concept', 'id': 'cs'}))
        for isolated, expected in ((False, ['A', 'B']), (True, [])):
            subtask = ImporterSubtask('path', 'ocladmin', 'Organization', 'Regen', 'Concept', [], isolated=isolated)
            with patch.object(ResourceImporter, 'import_resource', return_value=CREATED) as import_resource_mock:
                results = subtask.import_resource(io.BytesIO(content.encode()), 'a.json', 0, 2)

            refused = [result for result in results if isinstance(result, str) and IMPORT_TYPE_OCL_LINES in result]
            self.assertEqual(len(refused), len(expected))
            self.assertEqual(len(results), 2)
            self.assertEqual(import_resource_mock.call_count, 2 - len(expected))

    def test_a_resource_s_kind_is_read_from_a_stream_as_from_its_dict(self):
        for line in ('{"resourceType": "StructureDefinition", "type": "Concept", "resourceType": ""}',
                     '{"resourceType": "", "type": "Concept", "resourceType": "CodeSystem"}',
                     '{"type": "Concept", "type": {"a": "Mapping"}}', '{"type": "Concept", "type": 1}',
                     '{"resourceType": ["CodeSystem"], "type": "Concept"}', '{"type": "Concept"}',
                     '{"type": "Concept", "": {}}', '{"resourceType": "CodeSystem", "": {"resourceType": ""}}',
                     '{"": [{"type": "Mapping"}], "type": "Concept", "": {"": {}}}'):
            kind = ResourceKind()
            for prefix, event, value in ijson.parse(io.BytesIO(line.encode())):
                kind.read(prefix, event, value)
            expected = ResourceKind.of(json.loads(line))  # a dict keeps a repeated key's last value
            self.assertEqual(kind.value, expected if isinstance(expected, str) else None, line)

    def test_ocl_lines_are_known_by_their_type_whatever_its_case_and_an_empty_resource_type(self):
        for line in (b'{"id": "A", "type": "Concept"}', b'{"type": "Concept", "extras": {"resourceType": "x"}}',
                     b'{"type": "concept"}', b'{"type": "Concept", "resourceType": ""}',
                     b'{"resourceType": null, "type": "Concept"}'):
            self.assertTrue(Importer.starts_with_ocl_line(io.BytesIO(line + b'{"resourceType": "CodeSystem"}')))
            for import_type in ('default', 'npm'):
                with self.assertRaisesMessage(ValidationError, IMPORT_TYPE_OCL_LINES):
                    Importer('id', '/a', 'ocladmin', 'Organization', 'Regen', import_type).categorize_resources(
                        io.BytesIO(line), '/a', '', ['CodeSystem'], {})

    def test_a_seed_refuses_an_ocl_line_whose_type_is_written_otherwise(self):
        self.run_import(self.get_lines(['A', 'B'], 'v1'))
        lines = self.get_lines(['A', 'C'], 'v2')
        lines.insert(2, {**IsolatedVersionImportTest.concept('B'), 'type': 'concept', '__action': 'DELETE'})

        with self.assertRaisesMessage(ValidationError, IMPORT_TYPE_LINE_TYPE):
            self.run_import(lines)

        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())
        self.assertEqual(
            sorted(Source.objects.get(mnemonic='LOINC', version='HEAD').concepts.filter(
                id=F('versioned_object_id')).values_list('mnemonic', flat=True)),
            ['A', 'B'])

    def test_a_subtask_reads_each_resource_by_its_kind(self):
        content = '\n'.join(json.dumps(line) for line in (
            {'resourceType': 'StructureDefinition', 'type': 'Concept', 'id': 'profile'},
            IsolatedVersionImportTest.concept('A'), {'type': 'Concept', 'resourceType': 'CodeSystem', 'id': 'cs'},
            IsolatedVersionImportTest.concept('B'), IsolatedVersionImportTest.concept('C')))
        subtask = ImporterSubtask('path', 'ocladmin', 'Organization', 'Regen', 'Concept', [], isolated=True)

        with patch.object(ResourceImporter, 'import_resource', return_value=CREATED) as import_resource_mock:
            results = subtask.import_resource(io.BytesIO(content.encode()), 'a.json', 1, 3)

        self.assertEqual(results, [CREATED, CREATED])
        self.assertEqual([call[0][0]['id'] for call in import_resource_mock.call_args_list], ['B', 'C'])

    def test_a_delete_line_fails_and_counts_as_one_of_its_part_s_lines(self):
        lines = [json.dumps(line) for line in (
            {**IsolatedVersionImportTest.concept('A'), '__action': 'DELETE'}, IsolatedVersionImportTest.concept('B'),
            IsolatedVersionImportTest.concept('C'))]
        subtask = ImporterSubtask('path', 'ocladmin', 'Organization', 'Regen', 'Concept', [], isolated=True)

        with patch.object(ResourceImporter, 'import_resource', return_value=CREATED) as import_resource_mock:
            results = subtask.import_resource(io.BytesIO('\n'.join(lines).encode()), 'a.json', 0, 2)

        self.assertEqual(results, [
            'Failed to import resource with id A from path/a.json to Organization/Regen by ocladmin due to: '
            f'{IMPORT_TYPE_DELETE_LINE}', CREATED])
        import_resource_mock.assert_called_once()

    def test_collection_versions_import_after_references(self):
        resource_types = ResourceImporter.get_resource_types()

        self.assertLess(resource_types.index('Collection'), resource_types.index('Reference'))
        self.assertLess(resource_types.index('Reference'), resource_types.index('Collection Version'))


class ImporterTest(OCLTestCase):

    @staticmethod
    def get_absolute_path(path):
        module_dir = os.path.dirname(__file__)  # get current directory
        file_path = os.path.join(module_dir, path)
        return file_path

    @patch.object(Importer, 'prepare_resources')
    def test_traverse_dependencies(self, mocked_prepare_resources):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        with patch('builtins.open', mock_open(read_data='{ "dependencies" : '
                                                        '{'
                                                        '"hl7.fhir.r4.core" : "4.0.1",'
                                                        '"hl7.terminology.r4" : "5.3.0",'
                                                        '"hl7.fhir.uv.extensions.r4" : "1.0.0",'
                                                        '"ans.fr.nos" : "1.2.0"'
                                                        '}'
                                                        '}')):
            with open('/dev/null') as package_file:
                importer.traverse_dependencies(package_file, '/', [], [], [], {})
                mocked_prepare_resources.assert_has_calls([
                    call('https://packages.simplifier.net/hl7.terminology.r4/5.3.0/', [],
                         ['https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/', '/'],
                         ['/', 'https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/'], {}),
                    call('https://packages.simplifier.net/hl7.fhir.uv.extensions.r4/1.0.0/', [],
                         ['https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/', '/'],
                         ['/', 'https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/'], {}),
                    call('https://packages.simplifier.net/ans.fr.nos/1.2.0/', [],
                         ['https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/', '/'],
                         ['/', 'https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/'], {})])

    @patch.object(Importer, 'prepare_resources')
    def test_traverse_dependencies_with_circuit(self, mocked_prepare_resources):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        with patch('builtins.open', mock_open(read_data='{ "dependencies" : '
                                                        '{'
                                                        '"hl7.fhir.r4.core" : "4.0.1",'
                                                        '"hl7.terminology.r4" : "5.3.0",'
                                                        '"hl7.fhir.uv.extensions.r4" : "1.0.0",'
                                                        '"ans.fr.nos" : "1.2.0"'
                                                        '}'
                                                        '}')):
            with open('/dev/null') as package_file:
                visited_dependencies = ['https://packages.simplifier.net/hl7.fhir.uv.extensions.r4/1.0.0/']
                importer.traverse_dependencies(package_file, '/', [], [], visited_dependencies, {})
                mocked_prepare_resources.assert_has_calls([
                    call('https://packages.simplifier.net/hl7.terminology.r4/5.3.0/', [],
                         ['https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/', '/'],
                         ['https://packages.simplifier.net/hl7.fhir.uv.extensions.r4/1.0.0/', '/',
                          'https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/'], {}),
                    call('https://packages.simplifier.net/ans.fr.nos/1.2.0/', [],
                         ['https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/', '/'],
                         ['https://packages.simplifier.net/hl7.fhir.uv.extensions.r4/1.0.0/', '/',
                          'https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/'], {})])

    @responses.activate
    @patch.object(Importer, 'prepare_resources')
    def test_traverse_dependencies_with_x(self, mocked_prepare_resources):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        with patch('builtins.open', mock_open(read_data='{ "dependencies" : '
                                                        '{'
                                                        '"hl7.fhir.r4.core" : "4.0.1",'
                                                        '"hl7.terminology.r4" : "5.3.0",'
                                                        '"hl7.fhir.uv.extensions.r4" : "1.0.0",'
                                                        '"ans.fr.nos" : "1.1.x"'
                                                        '}'
                                                        '}')):
            with open('/dev/null') as package_file:
                responses.add(responses.GET, 'https://packages.simplifier.net/ans.fr.nos',
                              body='{"_id":"ans.fr.nos","name":"ans.fr.nos","description":"Les nomenclatures des '
                                   'objets de Sante (built Wed, Feb 28, 2024 14:48+0000+00:00)",'
                                   '"dist-tags":{"latest":"1.2.0"},'
                                   '"versions":{"1.1.0":{"name":"ans.fr.nos","version":"1.1.0",'
                                   '"description":"None.","dist":{"shasum":"65b8a03213e0760e6fd083d89aa5dbaf5dc320a9",'
                                   '"tarball":"https://packages.simplifier.net/ans.fr.nos/1.1.0"},"fhirVersion":"R4",'
                                   '"url":"https://packages.simplifier.net/ans.fr.nos/1.1.0"},'
                                   '"1.2.0":{"name":"ans.fr.nos","version":"1.2.0","description":"None.",'
                                   '"dist":{"shasum":"f881709302cf869fa8159e21550ec5a77e80c1b2","tarball":'
                                   '"https://packages.simplifier.net/ans.fr.nos/1.2.0"},"fhirVersion":"R4",'
                                   '"url":"https://packages.simplifier.net/ans.fr.nos/1.2.0"}}}', status=200,
                              content_type='application/json', stream=True)
                importer.traverse_dependencies(package_file, '/', [], [], [], {})
                mocked_prepare_resources.assert_has_calls([
                    call('https://packages.simplifier.net/hl7.terminology.r4/5.3.0/', [],
                         ['https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/', '/'],
                         ['/', 'https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/'], {}),
                    call('https://packages.simplifier.net/hl7.fhir.uv.extensions.r4/1.0.0/', [],
                         ['https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/', '/'],
                         ['/', 'https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/'], {}),
                    call('https://packages.simplifier.net/ans.fr.nos/1.1.0/', [],
                         ['https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/', '/'],
                         ['/', 'https://packages.simplifier.net/hl7.fhir.r4.core/4.0.1/'], {})])

    @responses.activate
    @patch.object(Importer, 'prepare_resources')
    def test_traverse_dependencies_with_x_without_match(self, _):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        with patch('builtins.open', mock_open(read_data='{ "dependencies" : '
                                                        '{'
                                                        '"hl7.fhir.r4.core" : "4.0.1",'
                                                        '"hl7.terminology.r4" : "5.3.0",'
                                                        '"hl7.fhir.uv.extensions.r4" : "1.0.0",'
                                                        '"ans.fr.nos" : "1.3.x"'
                                                        '}'
                                                        '}')):
            with open('/dev/null') as package_file:
                responses.add(responses.GET, 'https://packages.simplifier.net/ans.fr.nos',
                              body='{"_id":"ans.fr.nos","name":"ans.fr.nos","description":"Les nomenclatures des '
                                   'objets de Sante (built Wed, Feb 28, 2024 14:48+0000+00:00)",'
                                   '"dist-tags":{"latest":"1.2.0"},'
                                   '"versions":{"1.1.0":{"name":"ans.fr.nos","version":"1.1.0",'
                                   '"description":"None.","dist":{"shasum":"65b8a03213e0760e6fd083d89aa5dbaf5dc320a9",'
                                   '"tarball":"https://packages.simplifier.net/ans.fr.nos/1.1.0"},"fhirVersion":"R4",'
                                   '"url":"https://packages.simplifier.net/ans.fr.nos/1.1.0"},'
                                   '"1.2.0":{"name":"ans.fr.nos","version":"1.2.0","description":"None.",'
                                   '"dist":{"shasum":"f881709302cf869fa8159e21550ec5a77e80c1b2","tarball":'
                                   '"https://packages.simplifier.net/ans.fr.nos/1.2.0"},"fhirVersion":"R4",'
                                   '"url":"https://packages.simplifier.net/ans.fr.nos/1.2.0"}}}', status=200,
                              content_type='application/json', stream=True)
                with self.assertRaises(LookupError) as err:
                    importer.traverse_dependencies(package_file, '/', [], [], [], {})
                self.assertEqual("No version matching 1.3.x found in ['1.2.0', '1.1.0'] for package ans.fr.nos",
                                 str(err.exception))

    def test_categorize_resources_all_from_file(self):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        resources = {}
        with open(ImporterTest.get_absolute_path('tests/fhir_resources_01.json')) as json_file:
            importer.categorize_resources(json_file, '/path', 'json', ['CodeSystem', 'ValueSet'], resources)

        self.assertEqual(list(resources.keys()), ['CodeSystem', 'ValueSet'])
        self.assertEqual(resources.get('CodeSystem'),  {'/path/json': 2})
        self.assertEqual(resources.get('ValueSet'),  {'/path/json': 2})

    def test_categorize_resources_none_from_file(self):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        resources = {}
        with open(ImporterTest.get_absolute_path('tests/fhir_resources_01.json')) as json_file:
            importer.categorize_resources(json_file, '/path', 'json', ['ConceptMap'], resources)

        self.assertEqual(list(resources.keys()), ['ConceptMap'])
        self.assertEqual(resources.get('ConceptMap'), {})

    def test_categorize_resources_few_from_file(self):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        resources = {}
        with open(ImporterTest.get_absolute_path('tests/fhir_resources_01.json')) as json_file:
            importer.categorize_resources(json_file, '/path', 'json', ['CodeSystem'], resources)

        self.assertEqual(list(resources.keys()), ['CodeSystem'])
        self.assertEqual(resources.get('CodeSystem'), {'/path/json': 2})

    def test_categorize_resources_for_npm_file(self):
        importer = Importer('1', 'path', 'root', 'users', 'root', 'npm')
        resources = {}
        with open(ImporterTest.get_absolute_path('tests/fhir_resources_01.json')) as json_file:
            importer.categorize_resources(json_file, '/path', 'json', ['ValueSet', 'CodeSystem'], resources)

        self.assertEqual(list(resources.keys()), ['ValueSet', 'CodeSystem'])
        self.assertEqual(resources.get('ValueSet'), {'/path/json': 1})
        self.assertEqual(resources.get('CodeSystem'), {})

    def test_prepare_tasks_keeps_lines_of_one_resource_in_one_subtask(self):
        importer = Importer('1', 'path', 'root', 'users', 'root', 'default', isolated_version=True)
        importer.MIN_BATCH_SIZE = 2
        lines = [
            {'type': 'Concept', 'id': 'A', 'owner': 'O', 'source': 'S'},
            {'type': 'Concept', 'id': 'B', 'owner': 'O', 'source': 'S'},
            {'type': 'Concept', 'id': 'C', 'owner': 'O', 'source': 'S'},
            {'type': 'Concept', 'id': 'D', 'owner': 'O', 'source': 'S'},
            {'type': 'Concept', 'id': 'a', 'owner': 'O', 'source': 'S'},
            {'type': 'Concept', 'id': 'E', 'owner': 'O', 'source': 'S'},
            {'type': 'Mapping', 'id': 'M', 'map_type': 'Same As', 'from_concept_url': '/orgs/O/sources/S/concepts/A/'},
            {'type': 'Mapping', 'id': 'N', 'map_type': 'Same As', 'from_concept_url': '/orgs/O/sources/S/concepts/A/'},
            {'type': 'Mapping', 'id': 'M', 'map_type': 'Same As', 'from_concept_url': '/orgs/O/sources/S/concepts/B/'},
        ]
        resources = {}
        importer.categorize_resources(
            io.BytesIO('\n'.join(json.dumps(line) for line in lines).encode()), '/package', 'lines.json',
            ['Concept', 'Mapping'], resources)
        self.assertEqual(resources, {'Concept': {'/package/lines.json': 6}, 'Mapping': {'/package/lines.json': 3}})

        tasks = importer.prepare_tasks(['Concept', 'Mapping'], ['/package'], resources)

        self.assertEqual(
            [[[(file['start_index'], file['end_index']) for file in subtask['files']] for subtask in group]
             for group in tasks],
            [[[(0, 2), (4, 6)], [(2, 4)]], [[(0, 2), (2, 3)]]])

    def test_an_import_claims_only_the_sources_its_user_can_edit(self):
        user = UserProfileFactory(username='claimer')
        own = UserSourceFactory(user=user, mnemonic='Own')
        others = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='NotMine'), mnemonic='S')
        lines = [{'type': 'Concept', 'id': 'A', 'owner_type': owner_type, 'owner': owner, 'source': source}
                 for owner_type, owner, source in (('User', 'claimer', 'Own'), ('Organization', 'NotMine', 'S'),
                                                   ('Organization', 'NotMine', 'New'))]
        task, other = (Task.new(queue='bulk_import_0', username='ocladmin') for _ in range(2))

        self.assertIsNone(BulkImportInline(lines, user.username, True, self_task_id=task.id).claim_import_targets())

        task.refresh_from_db()
        self.assertEqual(task.import_targets, sorted([own.uri, '/orgs/NotMine/sources/New/']))
        self.assertIsNone(Task.claim_import_targets(other.id, [others.uri]))

        admin_task = Task.new(queue='bulk_import_0', username='ocladmin')
        self.assertEqual(  # the reader didn't start that import: it isn't named
            BulkImportInline(lines[:1], user.username, True, self_task_id=admin_task.id).claim_import_targets(),
            IMPORT_TARGET_BUSY_UNNAMED.format(own.uri))
        self.assertEqual(
            BulkImportInline(lines[:1], 'ocladmin', True, self_task_id=admin_task.id).claim_import_targets(),
            IMPORT_TARGET_BUSY.format(own.uri, task.id))

    def test_an_import_whose_task_row_is_gone_claims_nothing(self):
        task = Task.new(queue='bulk_import_0', username='ocladmin')
        Task.objects.filter(id=task.id).delete()

        self.assertEqual(Task.claim_import_targets(task.id, ['/orgs/O/sources/S/']), IMPORT_TASK_GONE)
        self.assertFalse(Task.start_import_subtasks(task.id))

    def test_a_cancelled_import_starts_no_more_subtasks(self):
        task = Task.new(queue='bulk_import_root', username='ocladmin', name=Task.IMPORT_IN_SUBTASKS_TASK_NAME)
        Task.objects.filter(id=task.id).update(state=REVOKED, result=json.dumps({'import_task': []}))

        self.assertFalse(Task.start_import_subtasks(task.id))

    def test_a_seed_reads_its_source_once_it_has_claimed_it(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='SeedFirstOrg'), mnemonic='S')
        task = Task.new(queue='bulk_import_root', username='ocladmin', name=Task.IMPORT_IN_SUBTASKS_TASK_NAME)
        importer = Importer(
            task.id, '/tmp/seed.json', 'ocladmin', 'Organization', 'SeedFirstOrg', isolated_version=True)

        def read_lines(*_):
            importer.version_lines = [{'type': 'Source Version', 'id': 'v1', 'owner': 'SeedFirstOrg',
                                       'owner_type': 'Organization', 'source': 'S'}]

        def preflight(*_):
            self.assertEqual(Task.objects.get(id=task.id).import_targets, [source.uri])
            raise ValidationError('invalid')

        with patch.object(Importer, 'prepare_resources', side_effect=read_lines), \
                patch.object(Importer, 'validate_versioning', side_effect=preflight), \
                self.assertRaises(ValidationError):
            importer.run()

        task.refresh_from_db()
        self.assertIsNone(task.import_targets)  # an import that stops there frees its source

    @patch('core.importers.importer.settings.DEBUG', False)
    def test_a_url_import_has_its_own_copy_of_the_file(self):
        upload_service = Mock()
        with patch('core.importers.importer.get_export_service', return_value=upload_service), \
                patch('core.importers.importer.requests.get'), \
                patch.object(Importer, 'prepare_resources', side_effect=ValueError('stop')):
            for task_id in ('first-task', 'second-task'):
                importer = Importer(task_id, 'https://example.org/package.tgz', 'ocladmin', 'Organization', 'Org')
                with self.assertRaises(ValueError):
                    importer.run()
                self.assertEqual(importer.path, f'{Importer.IMPORT_CACHE}{task_id}_example.org_package.tgz')
        self.assertEqual([upload.args[0] for upload in upload_service.upload.call_args_list], [
            f'{Importer.IMPORT_CACHE}first-task_example.org_package.tgz',
            f'{Importer.IMPORT_CACHE}second-task_example.org_package.tgz'])

    def test_a_seed_claims_the_sources_of_its_code_systems_and_concept_maps(self):
        org = OrganizationFactory(mnemonic='FhirSeedOrg')
        existing = OrganizationSourceFactory(organization=org, mnemonic='Existing', canonical_url='http://x.org/cs')
        version = OrganizationSourceFactory(organization=org, mnemonic='Seeded')
        task = Task.new(queue='bulk_import_root', username='ocladmin', name=Task.IMPORT_IN_SUBTASKS_TASK_NAME)
        importer = Importer(
            task.id, '/tmp/seed.json', 'ocladmin', 'Organization', 'FhirSeedOrg', isolated_version=True)
        lines = [
            {'type': 'Source Version', 'id': 'v1', 'owner': 'FhirSeedOrg', 'owner_type': 'Organization',
             'source': 'Seeded'},
            {'resourceType': 'CodeSystem', 'id': 'Other', 'url': 'http://x.org/cs'},
            {'resourceType': 'ConceptMap', 'id': 'NewMap', 'url': 'http://x.org/new-map'},
            {'resourceType': 'ValueSet', 'id': 'VS', 'url': 'http://x.org/vs'}]
        importer.categorize_resources(
            io.BytesIO('\n'.join(json.dumps(line) for line in lines).encode()), '/tmp/seed.json', '',
            ['Source Version', 'CodeSystem', 'ConceptMap', 'ValueSet'], {})

        importer.claim_import_targets()

        task.refresh_from_db()
        self.assertEqual(task.import_targets, sorted([version.uri, existing.uri, '/orgs/FhirSeedOrg/sources/NewMap/']))

    def test_a_seed_claims_the_sources_its_source_lines_write(self):
        org = OrganizationFactory(mnemonic='SourceLineOrg')
        version = OrganizationSourceFactory(organization=org, mnemonic='Seeded')
        task = Task.new(queue='bulk_import_root', username='ocladmin', name=Task.IMPORT_IN_SUBTASKS_TASK_NAME)
        importer = Importer(
            task.id, '/tmp/seed.json', 'ocladmin', 'Organization', 'SourceLineOrg', isolated_version=True)
        lines = [
            {'type': 'Source', 'id': 'Second', 'owner': 'SourceLineOrg', 'owner_type': 'Organization',
             'name': 'Second'},
            {'type': 'Source', 'id': 'Third', 'name': 'Third'},  # its subtask gives it the package's owner
            {'type': 'Source Version', 'id': 'v1', 'owner': 'SourceLineOrg', 'owner_type': 'Organization',
             'source': 'Seeded'}]
        importer.categorize_resources(
            io.BytesIO('\n'.join(json.dumps(line) for line in lines).encode()), '/tmp/seed.json', '',
            ['Source', 'Source Version'], {})

        importer.claim_import_targets()

        task.refresh_from_db()
        self.assertEqual(task.import_targets, sorted([
            version.uri, '/orgs/SourceLineOrg/sources/Second/', '/orgs/SourceLineOrg/sources/Third/']))

    def test_a_resource_whose_url_isnt_one_fails_alone_as_its_source_is_claimed(self):
        OrganizationFactory(mnemonic='BadUrlOrg')

        self.assertEqual(
            ResourceImporter.get_fhir_source_uris(
                'Organization', 'BadUrlOrg', [(123, 'Bad'), ({'a': 1}, 'Worse'), ('http://x.org/good', 'Good')]),
            {'/orgs/BadUrlOrg/sources/Good/'})

    def test_a_source_lookup_that_fails_fails_the_claim(self):
        OrganizationFactory(mnemonic='DbErrorOrg')

        with patch.object(ResourceImporter, 'find_existing_source', side_effect=DatabaseError('down')), \
                self.assertRaises(DatabaseError):  # not taken for a resource that fails alone
            ResourceImporter.get_fhir_source_uris('Organization', 'DbErrorOrg', [('http://x.org/cs', 'CS')])

    @patch('core.sources.models.Source.index_children', Mock())
    def test_a_version_copy_sent_again_copies_head_once(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='CopyOnceOrg'), mnemonic='S')
        ConceptFactory(parent=source, mnemonic='A')
        version = OrganizationSourceFactory.build(organization=source.organization, mnemonic='S', version='v1')
        with patch('core.common.models.settings.TEST_MODE', False), \
                patch('core.common.models.seed_children_to_new_version') as copy_mock:
            copy_mock.__name__ = 'seed_children_to_new_version'
            with self.captureOnCommitCallbacks(execute=True):
                Source.persist_new_version(version, source.created_by, holds_import_claim=True)
        copy = Task.objects.get(name='seed_children_to_new_version')

        def copy_head():
            seed_children_to_new_version.push_request(id=copy.id)
            try:
                seed_children_to_new_version.run('source', version.id, False)
            finally:
                seed_children_to_new_version.pop_request()

        copy_head()
        ConceptFactory(parent=source, mnemonic='B')  # the next import, once the copy released the source
        Source.objects.filter(id=source.id).update(name='Renamed')
        version.record_seed_stage(None)  # as its indexing failed, which keeps the copy's mark
        copy_head()  # its message sent again, as when its worker was lost while it indexed

        self.assertEqual(set(version.concepts.values_list('mnemonic', flat=True)), {'A'})
        version.refresh_from_db()
        self.assertEqual(version.snapshot['name'], source.name)  # HEAD's as it was copied

    def test_a_concept_maps_new_version_holds_its_source_until_it_is_copied(self):
        OrganizationFactory(mnemonic='MapCopyOrg')
        resource = {'resourceType': 'ConceptMap', 'id': 'MapX', 'url': 'http://x.org/map-x', 'version': '1.0',
                    'name': 'MapX', 'status': 'active'}
        with patch('core.common.models.settings.TEST_MODE', False), \
                patch('core.sources.models.update_mappings_source', Mock()), \
                patch('core.common.models.seed_children_to_new_version') as copy_mock:
            copy_mock.__name__ = 'seed_children_to_new_version'
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(ResourceImporter().import_resource(
                    resource, 'ocladmin', 'Organization', 'MapCopyOrg'), CREATED)

        copy = Task.objects.get(name='seed_children_to_new_version')
        self.assertEqual(copy.import_targets, ['/orgs/MapCopyOrg/sources/MapX/'])

    def test_a_new_version_holds_its_source_until_it_is_copied(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='CopyClaimOrg'), mnemonic='S')
        line = {'type': 'Source Version', 'id': 'v1', 'owner': 'CopyClaimOrg', 'owner_type': 'Organization',
                'source': 'S', 'description': 'v1'}
        other = Task.new(queue='bulk_import_0', username='ocladmin')
        with patch('core.common.models.settings.TEST_MODE', False), \
                patch('core.common.models.seed_children_to_new_version') as copy_mock:
            copy_mock.__name__ = 'seed_children_to_new_version'
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(SourceVersionImporter(
                    dict(line), UserProfile.objects.get(username='ocladmin'), True).run(), CREATED)
        copy = Task.objects.get(name='seed_children_to_new_version')

        self.assertEqual(copy.import_targets, [source.uri])
        self.assertIsNotNone(Task.claim_import_targets(other.id, [source.uri]))
        seed_children_to_new_version.push_request(id=copy.id)
        try:
            with patch('core.sources.models.Source.index_children') as index_mock:
                seed_children_to_new_version.run('source', Source.objects.get(uri=f'{source.uri}v1/').id, False)
        finally:
            seed_children_to_new_version.pop_request()
        index_mock.assert_called_once()  # the copy ran to its end
        self.assertIsNone(Task.claim_import_targets(other.id, [source.uri]))

    def test_a_seed_and_source_lines_claim_the_sources_they_write(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='SeedClaimOrg'), mnemonic='S')
        version_line = {'type': 'Source Version', 'id': 'v1', 'owner': 'SeedClaimOrg',
                        'owner_type': 'Organization', 'source': 'S'}
        seed_task, task = (Task.new(queue='bulk_import_0', username='ocladmin') for _ in range(2))
        seed = Importer(seed_task.id, 'path', 'ocladmin', 'Organization', 'SeedClaimOrg', isolated_version=True)
        seed.version_lines = [version_line]

        seed.claim_import_targets()

        seed_task.refresh_from_db()
        self.assertEqual(seed_task.import_targets, [source.uri])
        source_line = {'type': 'Source', 'id': 'S', 'owner': 'SeedClaimOrg', 'owner_type': 'Organization',
                       'name': 'S'}
        self.assertEqual(Source.get_import_target_uris([source_line, {**source_line, 'owner_type': 1}]), {
            source.uri, '/orgs/SeedClaimOrg/sources/S/'})
        self.assertEqual(  # the source it makes is '0'
            Source.get_import_target_uris([{**source_line, 'id': 0}]), {'/orgs/SeedClaimOrg/sources/0/'})
        self.assertEqual(
            BulkImportInline([source_line], 'ocladmin', True, self_task_id=task.id).claim_import_targets(),
            IMPORT_TARGET_BUSY.format(source.uri, seed_task.id))

    def test_one_import_per_source_at_a_time(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='OneImportOrg'), mnemonic='S')
        other_source = OrganizationSourceFactory(organization=source.organization, mnemonic='T')
        lines = [
            {'type': 'Concept', 'id': 'A', 'concept_class': 'Misc', 'datatype': 'None', 'owner': 'OneImportOrg',
             'owner_type': 'Organization', 'source': source.mnemonic},
            {'type': 'Mapping', 'map_type': 'Same As', 'owner': 'OneImportOrg', 'owner_type': 'Organization',
             'source': other_source.mnemonic, 'from_concept_url': source.uri + 'concepts/A/'},
        ]
        first, second, third = (Task.new(queue='bulk_import_0', username='ocladmin') for _ in range(3))
        first_import = BulkImportInline(lines, 'ocladmin', True, self_task_id=first.id)
        self.assertIsNone(first_import.claim_import_targets())
        first.refresh_from_db()
        self.assertEqual(first.import_targets, [source.uri, other_source.uri])
        self.assertEqual(first_import.task.import_targets, [source.uri, other_source.uri])

        self.assertEqual(
            BulkImportInline(lines[1:], 'ocladmin', True, self_task_id=second.id).claim_import_targets(),
            IMPORT_TARGET_BUSY.format(other_source.uri, first.id))
        seed = Importer(third.id, 'path', 'ocladmin', 'Organization', 'OneImportOrg', isolated_version=True)
        seed.content_targets = {Source.get_import_target(lines[0])}
        with self.assertRaisesMessage(ValidationError, IMPORT_TARGET_BUSY.format(source.uri, first.id)):
            seed.claim_import_targets()
        second.refresh_from_db()
        self.assertIsNone(second.import_targets)

        version_line = {
            'type': 'Source Version', 'id': 'v1', 'owner': 'OneImportOrg', 'owner_type': 'Organization',
            'source': source.mnemonic, 'description': 'v1'}
        self.assertEqual(
            BulkImportInline([version_line], 'ocladmin', True, self_task_id=second.id).claim_import_targets(),
            IMPORT_TARGET_BUSY.format(source.uri, first.id))

        Task.objects.filter(id=first.id).update(state='SUCCESS')
        seed.claim_import_targets()
        self.assertIsNone(
            BulkImportInline(lines[1:], 'ocladmin', True, self_task_id=second.id).claim_import_targets())

    def test_prepare_tasks(self):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        tasks = importer.prepare_tasks(['CodeSystem', 'ValueSet', 'ConceptMap'], ['/package2', '/package1'], {
                                   'ValueSet': {'/package1/path1': 101, '/package1/path2': 299, '/package2/path3': 50},
                                   'CodeSystem': {'/package1/path4:': 10},
                                   'ConceptMap': {'/package2/path5': 250}
                               })
        self.assertEqual(tasks, [
            [{'path': '/package2', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
             'resource_type': 'ValueSet', 'files': [{'filepath': 'path3', 'start_index': 0, 'end_index': 50}]}],
            [{'path': '/package2', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ConceptMap', 'files': [{'filepath': 'path5', 'start_index': 0, 'end_index': 50}]},
             {'path': '/package2', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ConceptMap', 'files': [{'filepath': 'path5', 'start_index': 50, 'end_index': 100}]},
             {'path': '/package2', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ConceptMap', 'files': [{'filepath': 'path5', 'start_index': 100, 'end_index': 150}]},
             {'path': '/package2', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ConceptMap', 'files': [{'filepath': 'path5', 'start_index': 150, 'end_index': 200}]},
             {'path': '/package2', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ConceptMap', 'files': [{'filepath': 'path5', 'start_index': 200, 'end_index': 250}]}],
            [{'path': '/package1', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'CodeSystem', 'files': [{'filepath': 'path4:', 'start_index': 0, 'end_index': 10}]}],
            [{'path': '/package1', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ValueSet', 'files': [{'filepath': 'path1', 'start_index': 0, 'end_index': 50}]},
             {'path': '/package1', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ValueSet', 'files': [{'filepath': 'path1', 'start_index': 50, 'end_index': 100}]},
             {'path': '/package1', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ValueSet', 'files': [{'filepath': 'path1', 'start_index': 100, 'end_index': 101},
                                                     {'filepath': 'path2', 'start_index': 0, 'end_index': 49}]},
             {'path': '/package1', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ValueSet', 'files': [{'filepath': 'path2', 'start_index': 49, 'end_index': 99}]},
             {'path': '/package1', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ValueSet', 'files': [{'filepath': 'path2', 'start_index': 99, 'end_index': 149}]},
             {'path': '/package1', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ValueSet', 'files': [{'filepath': 'path2', 'start_index': 149, 'end_index': 199}]},
             {'path': '/package1', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ValueSet', 'files': [{'filepath': 'path2', 'start_index': 199, 'end_index': 249}]},
             {'path': '/package1', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ValueSet', 'files': [{'filepath': 'path2', 'start_index': 249, 'end_index': 299}]}]])

    hl7_fhir_fr_core_resources = {
        'CodeSystem': {'http://fetch/npm/package/package/CodeSystem-fr-core-cs-circonstances-sortie.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-contact-relationship.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-fiabilite-identite.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-identifier-type.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-location-identifier-type.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-location-physical-type.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-location-position-room.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-location-type.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-marital-status.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-method-collection.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-mode-validation-identity.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-schedule-type.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-type-admission.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-type-organisation.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-v2-0203.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-v2-0445.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-v2-3307.json': 1,
                       'http://fetch/npm/package/package/CodeSystem-fr-core-cs-v2-3311.json': 1},
        'ValueSet': {'http://fetch/npm/package/package/ValueSet-fr-core-vs-availability-time-day.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-availability-time-rule.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-bp-method.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-civility-exercice-rass.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-civility-rass.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-civility.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-cog-commune-pays.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-contact-relationship.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-email-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-encounter-class.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-encounter-discharge-disposition.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-encounter-identifier-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-encounter-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-height-body-position.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-identity-method-collection.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-identity-reliability.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-insee-code.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-location-identifier-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-location-physical-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-location-position-room.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-location-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-marital-status.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-mode-validation-identity.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-organization-activity-field.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-organization-identifier-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-organization-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-organization-uf-activity-field.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-patient-contact-role.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-patient-gender-INS.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-patient-identifier-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-practitioner-identifier-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-practitioner-qualification.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-practitioner-role-exercice.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-practitioner-role-profession.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-practitioner-specialty.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-relation-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-schedule-type.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-schedule-unavailability-reason.json': 1,
                     'http://fetch/npm/package/package/ValueSet-fr-core-vs-title.json': 1}}

    @patch.object(Importer, 'traverse_dependencies')
    @responses.activate
    def test_prepare_resources_tar_gzip(self, _):
        importer = Importer('1', 'path', 'root', 'users', 'root', 'npm')
        path = ImporterTest.get_absolute_path('tests/hl7.fhir.fr.core-2.0.1.tgz')
        resources = {}
        with open(path, 'rb') as file:
            responses.add(responses.GET, 'http://fetch/npm/package', body=file.read(), status=200,
                          content_type='application/tar+gzip', stream=True)
            importer.prepare_resources('http://fetch/npm/package', ['CodeSystem', 'ValueSet'], [], [], resources)

        self.assertEqual(resources, self.hl7_fhir_fr_core_resources)

    @patch.object(Importer, 'traverse_dependencies')
    @responses.activate
    def test_prepare_resources_zip(self, _):
        importer = Importer('1', 'path', 'root', 'users', 'root', 'npm')
        path = ImporterTest.get_absolute_path('tests/hl7.fhir.fr.core-2.0.1.zip')
        resources = {}
        with open(path, 'rb') as file:
            responses.add(responses.GET, 'http://fetch/npm/package', body=file.read(), status=200,
                          content_type='application/zip', stream=True)
            importer.prepare_resources('http://fetch/npm/package', ['CodeSystem', 'ValueSet'], [], [], resources)

        self.assertEqual(resources, self.hl7_fhir_fr_core_resources)

    @patch.object(Importer, 'traverse_dependencies')
    @responses.activate
    def test_prepare_resources_json(self, _):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        path = ImporterTest.get_absolute_path('tests/fhir_resources_01.json')
        resources = {}
        with open(path, 'rb') as file:
            responses.add(responses.GET, 'http://fetch/json', body=file.read(), status=200,
                          content_type='application/json', stream=True)
            importer.prepare_resources('http://fetch/json', ['CodeSystem', 'ValueSet'], [], [], resources)

        self.assertEqual(resources, {'CodeSystem': {'http://fetch/json': 2}, 'ValueSet': {'http://fetch/json': 2}})

    @patch('core.importers.importer.AsyncResult')
    @patch('core.importers.importer.result_from_tuple')
    @patch.object(Importer, 'schedule_tasks')
    def test_run_local_path_with_tasks(self, schedule_tasks_mock, result_from_tuple_mock, async_result_mock):
        # ImportTask.model_dump() (called by run(), via the `json` computed field which doesn't
        # exclude `summary`) evaluates both import_async_result (reconstructed via result_from_tuple)
        # and, for each subtask id, AsyncResult(...).ready() -- both would hit a real celery result
        # backend (redis) if not mocked, and CI doesn't run redis.
        def schedule_tasks(_, import_task):
            import_task.import_task, import_task.subtask_ids = (('the-id', None), None), ['sub-1']

        schedule_tasks_mock.side_effect = schedule_tasks
        result_from_tuple_mock.return_value = Mock(ready=Mock(return_value=False))
        async_result_mock.return_value = Mock(ready=Mock(return_value=False))

        path = ImporterTest.get_absolute_path('tests/fhir_resources_01.json')
        importer = Importer('task-1', path, 'root', 'users', 'root')

        result = importer.run()

        self.assertEqual(result['initial_summary']['total'], 4)
        self.assertEqual(result['subtask_ids'], ['sub-1'])
        schedule_tasks_mock.assert_called_once()
        self.assertIs(importer.index, True)  # 4 resources are within the index limit

    @patch.object(Importer, 'schedule_tasks')
    def test_run_indexes_only_imports_within_the_limit_unless_asked(self, _):
        path = ImporterTest.get_absolute_path('tests/fhir_resources_01.json')

        with override_settings(IMPORT_INDEX_MAX_LINES=3):
            for index, expected in [(None, False), (True, True), (False, False)]:
                importer = Importer('task-1', path, 'root', 'users', 'root', index=index)
                importer.run()
                self.assertIs(importer.index, expected)

    def test_run_local_path_without_tasks(self):
        path = ImporterTest.get_absolute_path('tests/fhir_resources_01.json')
        importer = Importer('task-2', path, 'root', 'users', 'root')

        with patch.object(Importer, 'prepare_tasks', return_value=[]):
            result = importer.run()

        self.assertIsNotNone(result['time_finished'])
        self.assertEqual(result['initial_summary']['total'], 0)

    @responses.activate
    def test_run_downloads_remote_path_when_debug(self):
        path = ImporterTest.get_absolute_path('tests/fhir_resources_01.json')
        with open(path, 'rb') as file:
            content = file.read()
        responses.add(
            responses.GET, 'http://fetch/remote.json', body=content, status=200,
            content_type='application/json', stream=True
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch('core.importers.importer.settings.DEBUG', True):
                with patch('core.importers.importer.settings.MEDIA_ROOT', tmp_dir):
                    importer = Importer('task-3', 'http://fetch/remote.json', 'root', 'users', 'root')
                    with patch.object(Importer, 'prepare_tasks', return_value=[]):
                        result = importer.run()
                    downloaded_path = importer.path

        self.assertIsNotNone(result['time_finished'])
        self.assertTrue(downloaded_path.startswith(tmp_dir))

    @responses.activate
    def test_run_download_failure_when_debug(self):
        responses.add(responses.GET, 'http://fetch/missing.json', body='not found', status=404)

        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch('core.importers.importer.settings.DEBUG', True):
                with patch('core.importers.importer.settings.MEDIA_ROOT', tmp_dir):
                    importer = Importer('task-3b', 'http://fetch/missing.json', 'root', 'users', 'root')
                    with self.assertRaises(ImportError):
                        importer.run()

    @responses.activate
    def test_run_uploads_remote_path_when_not_debug(self):
        upload_service_mock = Mock()
        upload_service_mock.exists.return_value = False
        responses.add(
            responses.GET, 'http://fetch/remote2.json', body=b'{}', status=200,
            content_type='application/json', stream=True
        )

        with patch('core.importers.importer.settings.DEBUG', False):
            with patch('core.importers.importer.get_export_service', return_value=upload_service_mock):
                importer = Importer('task-4', 'http://fetch/remote2.json', 'root', 'users', 'root')
                with patch.object(Importer, 'prepare_resources'):
                    with patch.object(Importer, 'prepare_tasks', return_value=[]):
                        result = importer.run()

        self.assertIsNotNone(result['time_finished'])
        upload_service_mock.upload.assert_called_once()

    @responses.activate
    def test_run_uploads_remote_path_failure_when_not_debug(self):
        upload_service_mock = Mock()
        upload_service_mock.exists.return_value = False
        responses.add(responses.GET, 'http://fetch/missing2.json', body='not found', status=404)

        with patch('core.importers.importer.settings.DEBUG', False):
            with patch('core.importers.importer.get_export_service', return_value=upload_service_mock):
                importer = Importer('task-4b', 'http://fetch/missing2.json', 'root', 'users', 'root')
                with self.assertRaises(ImportError):
                    importer.run()

    def test_run_uses_import_cache_url_for(self):
        upload_service_mock = Mock()
        upload_service_mock.url_for.return_value = 'http://fetch/cached.json'

        with patch('core.importers.importer.get_export_service', return_value=upload_service_mock):
            importer = Importer('task-5', 'path', 'root', 'users', 'root')
            with patch.object(Importer, 'is_npm_import', return_value=False):
                with patch('core.importers.importer.requests.get') as requests_get_mock:
                    requests_get_mock.return_value = Mock(
                        ok=True, iter_content=Mock(return_value=iter([b'{}']))
                    )
                    importer.prepare_resources(
                        importer.IMPORT_CACHE + 'foo.json', ['CodeSystem'], [], [], {}
                    )

        upload_service_mock.url_for.assert_called_once_with(importer.IMPORT_CACHE + 'foo.json')

    def test_prepare_resources_npm_tar_without_package_json_ignores_key_error(self):
        with tempfile.NamedTemporaryFile(suffix='.tgz', delete=False) as tmp_file:
            with tarfile.open(fileobj=tmp_file, mode='w:gz') as tar:
                data = json.dumps({'resourceType': 'CodeSystem', 'id': 'x'}).encode('utf-8')
                info = tarfile.TarInfo(name='other/file.json')
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            tmp_path = tmp_file.name

        try:
            importer = Importer('1', tmp_path, 'root', 'users', 'root', 'npm')
            resources = {}
            importer.prepare_resources(tmp_path, ['CodeSystem'], [], [], resources)
        finally:
            os.remove(tmp_path)

        self.assertEqual(resources, {})

    def test_calculate_batch_size_large_volume(self):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        batch_size = importer.calculate_batch_size({'ValueSet': {'a': 60000}})
        self.assertEqual(batch_size, 60)

    def test_calculate_batch_size_small_volume(self):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        batch_size = importer.calculate_batch_size({'ValueSet': {'a': 10}})
        self.assertEqual(batch_size, Importer.MIN_BATCH_SIZE)

    @patch('core.importers.importer.bulk_import_queue')
    @patch('core.importers.importer.import_finisher')
    @patch('core.importers.importer.bulk_import_subtask_empty')
    @patch('core.importers.importer.bulk_import_subtask')
    def test_schedule_tasks(self, subtask_mock, empty_mock, finisher_mock, queue_mock):
        subtask_mock.si.return_value = Mock(set=Mock(return_value=Mock()))
        empty_mock.si.return_value = Mock()
        finisher_mock.si.return_value = Mock(set=Mock(return_value=Mock()))
        queue_mock.si.return_value = Mock(apply_async=Mock())

        importer = Importer('task-id', 'path', 'root', 'users', 'root', index=True)
        tasks = [
            [{'path': 'p', 'username': 'root', 'owner_type': 'users', 'owner': 'root',
              'resource_type': 'ValueSet', 'files': []}],
        ]

        final_task, subtask_ids = importer.schedule_tasks(tasks)

        self.assertEqual(len(subtask_ids), 1)
        self.assertIsNotNone(final_task)
        subtask_mock.si.assert_called_once_with(
            'p', 'root', 'users', 'root', 'ValueSet', [], True, import_task_id='task-id')
        queue_mock.si.assert_called_once()
        finisher = finisher_mock.si.return_value.set.return_value
        self.assertIs(queue_mock.si.call_args[0][0][-1], finisher)
        finisher.link_error.assert_called_once_with(finisher.clone.return_value)
        queue_mock.si.return_value.apply_async.assert_called_once_with(queue='concurrent', link_error=finisher)
        empty_mock.si.assert_called_once()  # single-task group padded to avoid celery collapsing it

        subtask_mock.si.reset_mock()
        Importer('task-id', 'path', 'root', 'users', 'root', index=False).schedule_tasks(tasks)
        subtask_mock.si.assert_called_once_with(
            'p', 'root', 'users', 'root', 'ValueSet', [], False, import_task_id='task-id')

        subtask_mock.si.reset_mock()
        Importer('task-id', 'path', 'root', 'users', 'root', index=False, update_if_exists=False).schedule_tasks(tasks)
        subtask_mock.si.assert_called_once_with(
            'p', 'root', 'users', 'root', 'ValueSet', [], False, update_if_exists=False, import_task_id='task-id')

    def test_categorize_resources_json_error(self):
        importer = Importer('1', 'path', 'root', 'users', 'root')
        with patch('core.importers.importer.ijson.parse', side_effect=JSONError('bad json')):
            with self.assertRaises(JSONError):
                importer.categorize_resources(io.BytesIO(b'garbage'), '/path', 'file.json', ['CodeSystem'], {})


class ImporterSubtaskTest(OCLTestCase):

    @staticmethod
    def get_absolute_path(path):
        module_dir = os.path.dirname(__file__)  # get current directory
        file_path = os.path.join(module_dir, path)
        return file_path

    @staticmethod
    def run_concept_subtask(source, mnemonics, index=True):
        lines = [
            json.dumps({
                'type': 'Concept', 'id': mnemonic, 'concept_class': 'Misc', 'datatype': 'None',
                'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
                'names': [{'name': mnemonic, 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}]
            }) for mnemonic in mnemonics
        ]
        with tempfile.NamedTemporaryFile('w', suffix='.json') as file:
            file.write('\n'.join(lines))
            file.flush()
            return [result for result in ImporterSubtask(  # a seed's: only a seed imports OCL lines
                file.name, 'ocladmin', 'organization', source.organization.mnemonic, 'Concept',
                [{'start_index': 0, 'end_index': len(lines)}], index, True
            ).run() if not isinstance(result, dict)]

    @patch('core.importers.models.batch_index_resources')
    def test_run_indexes_imported_concepts(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='SubtaskIndexOrg'))

        self.assertEqual(self.run_concept_subtask(source, ['C1', 'C2']), [CREATED, CREATED])

        batch_index_resources_mock.apply_async.assert_called_once_with(
            ('concept', {'id__in': ANY}, True, False), queue='indexing', permanent=False,
            priority=BULK_INDEXING_PRIORITY)
        self.assertEqual(
            sorted(batch_index_resources_mock.apply_async.call_args[0][0][1]['id__in']),
            sorted(Concept.objects.filter(parent=source).values_list('id', flat=True))
        )
        self.assertFalse(Concept.objects.filter(parent=source, _index=False).exists())

    @patch('core.importers.models.batch_index_resources')
    def test_run_with_indexing_off_still_ends_the_deferral(self, batch_index_resources_mock):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='SubtaskNoIndexOrg'))

        self.assertEqual(self.run_concept_subtask(source, ['C1'], index=False), [CREATED])

        batch_index_resources_mock.apply_async.assert_not_called()
        self.assertEqual(Concept.objects.filter(parent=source).count(), 2)
        self.assertFalse(Concept.objects.filter(parent=source, _index=False).exists())
        self.assertEqual(  # left to the off-peak job
            sorted(DeferredImportIndex.objects.get().ids),
            sorted(Concept.objects.filter(parent=source).values_list('id', flat=True))
        )

    @patch.object(ResourceImporter, 'import_resource')
    @responses.activate
    def test_run(self, mocked_import_resource):
        mocked_import_resource.return_value = 1

        path = 'http://fetch/npm/package'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': 'package/ValueSet-fr-core-vs-location-type.json', 'start_index': 0, 'end_index': 1},
            {'filepath': 'package/ValueSet-fr-core-vs-marital-status.json', 'start_index': 0, 'end_index': 1},
            {'filepath': 'package/ValueSet-fr-core-vs-identity-reliability.json', 'start_index': 0, 'end_index': 1},
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/hl7.fhir.fr.core-2.0.1.tgz'), 'rb') as file:
            responses.add(responses.GET, path, body=file.read(), status=200,
                          content_type='application/tar+gzip', stream=True)
            importer.run()

        mocked_import_resource.assert_has_calls([
            call({'resourceType': 'ValueSet', 'id': 'fr-core-vs-location-type',
                  'meta': {'profile': ['http://hl7.org/fhir/StructureDefinition/shareablevalueset']},
                  'text': {'status': 'generated',
                           'div': '<div xmlns="http://www.w3.org/1999/xhtml"><ul><li>Include all codes defined in '
                                  '<a href="CodeSystem-fr-core-cs-location-type.html"><code>https://hl7.fr/ig/fhir/'
                                  'core/CodeSystem/fr-core-cs-location-type</code></a></li></ul></div>'},
                  'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/valueset-warning',
                                 'valueMarkdown': 'Types are for general categories of identifiers. See [the '
                                                  'identifier registry](identifier-registry.html) for a list of common '
                                                  'identifier systems'},
                                {'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status',
                                 'valueCode': 'informative'},
                                {'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-fmm',
                                 'valueInteger': 1},
                                {'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-wg',
                                 'valueCode': 'fhir'}],
                  'url': 'https://hl7.fr/ig/fhir/core/ValueSet/fr-core-vs-location-type', 'version': '2.0.1',
                  'name': 'FRCoreValueSetLocationType', 'title': 'FR Core ValueSet Location type', 'status': 'active',
                  'experimental': False, 'date': '2024-04-16T11:41:28+02:00', 'publisher': "Interop'Santé", 'contact': [
                    {'name': "Interop'Santé", 'telecom': [{'system': 'url', 'value': 'http://interopsante.org/'}]},
                    {'name': 'InteropSanté',
                     'telecom': [{'system': 'email', 'value': 'fhir@interopsante.org', 'use': 'work'}]}],
                  'description': 'A role for a location | Jeu de valeurs du rôle joué par un lieu',
                  'jurisdiction': [{'coding': [{'system': 'urn:iso:std:iso:3166', 'code': 'FR', 'display': 'France'}]}],
                  'compose': {
                      'include': [{'system': 'https://hl7.fr/ig/fhir/core/CodeSystem/fr-core-cs-location-type'}]}},
                 'root', 'user', 'root'),
            call({'resourceType': 'ValueSet', 'id': 'fr-core-vs-marital-status',
                  'meta': {'profile': ['http://hl7.org/fhir/StructureDefinition/shareablevalueset']},
                  'text': {'status': 'extensions',
                           'div': '<div xmlns="http://www.w3.org/1999/xhtml"><p>This value set includes codes based on '
                                  'the following rules:</p><ul><li>Include all codes defined in <a href="CodeSystem-fr-'
                                  'core-cs-marital-status.html"><code>https://hl7.fr/ig/fhir/core/CodeSystem/fr-core-cs'
                                  '-marital-status</code></a></li><li>Include all codes defined in <a href="http://'
                                  'terminology.hl7.org/5.3.0/CodeSystem-v3-MaritalStatus.html"><code>http://terminology'
                                  '.hl7.org/CodeSystem/v3-MaritalStatus</code></a></li><li>Include these codes as '
                                  'defined in <a href="http://terminology.hl7.org/5.3.0/CodeSystem-v3-NullFlavor.html">'
                                  '<code>http://terminology.hl7.org/CodeSystem/v3-NullFlavor</code></a><table '
                                  'class="none"><tr><td style="white-space:nowrap"><b>XXXX</b></td><td><b>XXXX</b></td>'
                                  '<td><b>XXXX</b></td></tr><tr><td><a href="http://terminology.hl7.org/5.3.0/'
                                  'CodeSystem-v3-NullFlavor.html#v3-NullFlavor-UNK">UNK</a></td><td>unknown</td><td>'
                                  '**Description:**A proper value is applicable, but not known.<br/><br/>**Usage Notes'
                                  '**: This means the actual value is not known. If the only thing that is unknown is '
                                  'how to properly express the value in the necessary constraints (value set, datatype,'
                                  ' etc.), then the OTH or UNC flavor should be used. No properties should be included '
                                  'for a datatype with this property unless:<br/><br/>1.  Those properties themselves '
                                  'directly translate to a semantic of &quot;unknown&quot;. (E.g. a local code sent as '
                                  'a translation that conveys \'unknown\')<br/>2.  Those properties further qualify '
                                  'the nature of what is unknown. (E.g. specifying a use code of &quot;H&quot; and a '
                                  'URL prefix of &quot;tel:&quot; to convey that it is the home phone number that is '
                                  'unknown.)</td></tr></table></li></ul></div>'},
                  'url': 'https://hl7.fr/ig/fhir/core/ValueSet/fr-core-vs-marital-status', 'version': '2.0.1',
                  'name': 'FRCoreValueSetMaritalStatus', 'title': 'FR Core ValueSet Patient gender INS ValueSet',
                  'status': 'active', 'experimental': False, 'date': '2024-04-16T11:41:28+02:00',
                  'publisher': "Interop'Santé", 'contact': [
                    {'name': "Interop'Santé", 'telecom': [{'system': 'url', 'value': 'http://interopsante.org/'}]},
                    {'name': 'InteropSanté',
                     'telecom': [{'system': 'email', 'value': 'fhir@interopsante.org', 'use': 'work'}]}],
                  'description': 'Patient Gender for INS : male | female | unknown',
                  'jurisdiction': [{'coding': [{'system': 'urn:iso:std:iso:3166', 'code': 'FR', 'display': 'France'}]}],
                  'compose': {
                      'include': [{'system': 'https://hl7.fr/ig/fhir/core/CodeSystem/fr-core-cs-marital-status'},
                                  {'system': 'http://terminology.hl7.org/CodeSystem/v3-MaritalStatus'},
                                  {'system': 'http://terminology.hl7.org/CodeSystem/v3-NullFlavor',
                                   'concept': [{'code': 'UNK', 'display': 'unknown'}]}]}}, 'root', 'user', 'root'),
            call({'resourceType': 'ValueSet', 'id': 'fr-core-vs-identity-reliability',
                  'meta': {'profile': ['http://hl7.org/fhir/StructureDefinition/shareablevalueset']},
                  'text': {'status': 'generated',
                           'div': '<div xmlns="http://www.w3.org/1999/xhtml"><ul><li>Include all codes defined in '
                                  '<a href="CodeSystem-fr-core-cs-v2-0445.html"><code>https://hl7.fr/ig/fhir/core/'
                                  'CodeSystem/fr-core-cs-v2-0445</code></a></li></ul></div>'},
                  'url': 'https://hl7.fr/ig/fhir/core/ValueSet/fr-core-vs-identity-reliability', 'version': '2.0.1',
                  'name': 'FRCoreValueSetIdentityReliabilityStatus', 'title': 'FR Core ValueSet Identity reliability',
                  'status': 'active', 'experimental': False, 'date': '2024-04-16T11:41:28+02:00',
                  'publisher': "Interop'Santé", 'contact': [
                    {'name': "Interop'Santé", 'telecom': [{'system': 'url', 'value': 'http://interopsante.org/'}]},
                    {'name': 'InteropSanté',
                     'telecom': [{'system': 'email', 'value': 'fhir@interopsante.org', 'use': 'work'}]}],
                  'description': 'The reliability of the identity.',
                  'jurisdiction': [{'coding': [{'system': 'urn:iso:std:iso:3166', 'code': 'FR', 'display': 'France'}]}],
                  'compose': {'include': [{'system': 'https://hl7.fr/ig/fhir/core/CodeSystem/fr-core-cs-v2-0445'}]}},
                 'root', 'user', 'root')])

    @patch.object(ResourceImporter, 'import_resource')
    @responses.activate
    def test_run_with_start_index(self, mocked_import_resource):
        mocked_import_resource.return_value = 1

        path = 'http://fetch/npm/package'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': '/', 'start_index': 0, 'end_index': 1},
            {'filepath': '/', 'start_index': 1, 'end_index': 2}
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/fhir_resources_01.json'), 'rb') as file:
            responses.add(responses.GET, path, body=file.read(), status=200,
                          content_type='application/json', stream=True)
            importer.run()

        mocked_import_resource.assert_has_calls([
            call({'resourceType': 'ValueSet', 'id': 'fr-core-vs-email-type',
                  'meta': {'profile': ['http://hl7.org/fhir/StructureDefinition/shareablevalueset']},
                  'text': {'status': 'generated',
                           'div': '<div xmlns="http://www.w3.org/1999/xhtml"><ul><li>Include all codes defined in '
                                  '<a href="https://interop.esante.gouv.fr/ig/nos/1.2.0/CodeSystem-TRE-R256-'
                                  'TypeMessagerie.html"><code>https://mos.esante.gouv.fr/NOS/TRE_R256-TypeMessagerie'
                                  '/FHIR/TRE-R256-TypeMessagerie</code></a></li></ul></div>'},
                  'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status',
                                 'valueCode': 'informative'},
                                {'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-fmm',
                                 'valueInteger': 0},
                                {'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-wg',
                                 'valueCode': 'fhir'}],
                  'url': 'https://hl7.fr/ig/fhir/core/ValueSet/fr-core-vs-email-type', 'version': '2.0.1',
                  'name': 'FRCoreValueSetEmailType', 'title': 'FR Core ValueSet Email type', 'status': 'draft',
                  'experimental': False, 'date': '2024-04-16T11:41:28+02:00', 'publisher': "Interop'Santé", 'contact': [
                    {'name': "Interop'Santé", 'telecom': [{'system': 'url', 'value': 'http://interopsante.org/'}]},
                    {'name': 'InteropSanté',
                     'telecom': [{'system': 'email', 'value': 'fhir@interopsante.org', 'use': 'work'}]}],
                  'description': 'The type of email',
                  'jurisdiction': [{'coding': [{'system': 'urn:iso:std:iso:3166', 'code': 'FR', 'display': 'France'}]}],
                  'compose': {'include': [{
                                              'system': 'https://mos.esante.gouv.fr/NOS/TRE_R256-TypeMessagerie/'
                                                        'FHIR/TRE-R256-TypeMessagerie'}]}},
                 'root', 'user', 'root'),
            call({'resourceType': 'ValueSet', 'id': 'fr-core-vs-encounter-class',
                  'meta': {'profile': ['http://hl7.org/fhir/StructureDefinition/shareablevalueset']},
                  'text': {'status': 'generated',
                           'div': '<div xmlns="http://www.w3.org/1999/xhtml"><ul><li>Include these codes as defined '
                                  'in <code>http://terminology.hl7.org/ValueSet/v3-ActEncounterCode</code><table '
                                  'class="none"><tr><td style="white-space:nowrap"><b>XXXX</b></td><td><b>XXXX</b>'
                                  '</td></tr><tr><td>ACUTE</td><td>Inpatient acute</td></tr><tr><td>NONAC</td><td>'
                                  'Inpatient non acute</td></tr><tr><td>PRENC</td><td>Pre-admission</td></tr><tr>'
                                  '<td>SS</td><td>Short stay</td></tr><tr><td>VR</td><td>Virtual</td></tr></table>'
                                  '</li></ul></div>'},
                  'extension': [{'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status',
                                 'valueCode': 'informative'},
                                {'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-fmm',
                                 'valueInteger': 2},
                                {'url': 'http://hl7.org/fhir/StructureDefinition/structuredefinition-wg',
                                 'valueCode': 'pa'}],
                  'url': 'https://hl7.fr/ig/fhir/core/ValueSet/fr-core-vs-encounter-class', 'version': '2.0.1',
                  'name': 'FRCoreValueSetEncounterClass', 'title': 'FR Core ValueSet Encounter class',
                  'status': 'active', 'experimental': False, 'date': '2024-04-16T11:41:28+02:00',
                  'publisher': "Interop'Santé", 'contact': [
                    {'name': "Interop'Santé", 'telecom': [{'system': 'url', 'value': 'http://interopsante.org/'}]},
                    {'name': 'InteropSanté',
                     'telecom': [{'system': 'email', 'value': 'fhir@interopsante.org', 'use': 'work'}]}],
                  'description': 'A set of codes that can be used to indicate the class of the encounter.',
                  'jurisdiction': [{'coding': [{'system': 'urn:iso:std:iso:3166', 'code': 'FR', 'display': 'France'}]}],
                  'compose': {'include': [{'system': 'http://terminology.hl7.org/ValueSet/v3-ActEncounterCode',
                                           'concept': [{'code': 'ACUTE', 'display': 'Inpatient acute'},
                                                       {'code': 'NONAC', 'display': 'Inpatient non acute'},
                                                       {'code': 'PRENC', 'display': 'Pre-admission'},
                                                       {'code': 'SS', 'display': 'Short stay'},
                                                       {'code': 'VR', 'display': 'Virtual'}]}]}}, 'root', 'user',
                 'root')])

    @patch.object(ResourceImporter, 'import_resource')
    @responses.activate
    def test_run_with_import_exception(self, mocked_import_resource):
        path = 'http://fetch/npm/package'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': '/', 'start_index': 0, 'end_index': 1},
            {'filepath': '/', 'start_index': 1, 'end_index': 2}
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/fhir_resources_01.json'), 'rb') as file:
            responses.add(responses.GET, path, body=file.read(), status=200,
                          content_type='application/json', stream=True)

            mocked_import_resource.side_effect = ImportError('Failed to save')
            results = importer.run()

        self.assertEqual(results, ['Failed to import resource with id fr-core-vs-email-type from '
                                    'http://fetch/npm/package// to user/root by root due to: Failed to save',
                                   'Failed to import resource with id fr-core-vs-encounter-class from '
                                    'http://fetch/npm/package// to user/root by root due to: Failed to save'])

    @patch.object(ResourceImporter, 'import_resource')
    @responses.activate
    def test_run_with_request_exception(self, _):
        path = 'http://fetch/npm/package'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': '/', 'start_index': 0, 'end_index': 1},
            {'filepath': '/', 'start_index': 1, 'end_index': 2}
        ])
        responses.add(responses.GET, path, body='Not found', status=404, content_type='application/text', stream=True)
        results = importer.run()

        self.assertEqual(results, ['Failed to GET http://fetch/npm/package, responded with 404',
                                   'Failed to GET http://fetch/npm/package, responded with 404'])

    @responses.activate
    def test_run_with_request_exception_and_missing_end_index_raises(self):
        # Documents existing behaviour: the except-handler in run() does `results_count += count`
        # where count is None when a file entry has no end_index, which raises TypeError.
        path = 'http://fetch/npm/package4'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': '/', 'start_index': 0},
        ])
        responses.add(
            responses.GET, path, body='Not found', status=404, content_type='application/text', stream=True)

        with self.assertRaises(TypeError):
            importer.run()

    @patch('core.importers.importer.get_export_service')
    @patch.object(ResourceImporter, 'import_resource')
    @responses.activate
    def test_run_uses_import_cache_url_for(self, mocked_import_resource, get_export_service_mock):
        mocked_import_resource.return_value = 1
        upload_service_mock = Mock()
        upload_service_mock.url_for.return_value = 'http://fetch/cached-subtask.json'
        get_export_service_mock.return_value = upload_service_mock

        path = Importer.IMPORT_CACHE + 'foo.json'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': '/', 'start_index': 0, 'end_index': 1},
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/fhir_resources_01.json'), 'rb') as file:
            responses.add(
                responses.GET, 'http://fetch/cached-subtask.json', body=file.read(), status=200,
                content_type='application/json', stream=True)
            importer.run()

        upload_service_mock.url_for.assert_called_once_with(path)

    @patch.object(ResourceImporter, 'import_resource')
    @responses.activate
    def test_run_zip_file(self, mocked_import_resource):
        mocked_import_resource.return_value = 1
        path = 'http://fetch/npm/package.zip'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': 'package/ValueSet-fr-core-vs-location-type.json', 'start_index': 0, 'end_index': 1},
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/hl7.fhir.fr.core-2.0.1.zip'), 'rb') as file:
            responses.add(
                responses.GET, path, body=file.read(), status=200, content_type='application/zip', stream=True)
            results = importer.run()

        self.assertEqual(results, [1])

    @patch.object(ResourceImporter, 'import_resource')
    @responses.activate
    def test_run_zip_file_without_end_index(self, mocked_import_resource):
        mocked_import_resource.return_value = 1
        path = 'http://fetch/npm/package1b.zip'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': 'package/ValueSet-fr-core-vs-location-type.json', 'start_index': 0},
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/hl7.fhir.fr.core-2.0.1.zip'), 'rb') as file:
            responses.add(
                responses.GET, path, body=file.read(), status=200, content_type='application/zip', stream=True)
            results = importer.run()

        self.assertEqual(results, [1])

    def test_import_files_records_exception_when_import_resource_raises(self):
        importer = ImporterSubtask('local', 'root', 'user', 'root', 'ValueSet', [
            {'filepath': 'f1', 'start_index': 0},
        ])
        results = []
        with patch.object(ImporterSubtask, 'import_resource', side_effect=Exception('boom')):
            importer.import_files(Mock(), results)

        self.assertEqual(len(results), 1)
        self.assertIn('Failed to process', results[0])

    @responses.activate
    def test_run_zip_file_missing_entry_records_exception(self):
        path = 'http://fetch/npm/package2.zip'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': 'package/does-not-exist.json', 'start_index': 0, 'end_index': 1},
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/hl7.fhir.fr.core-2.0.1.zip'), 'rb') as file:
            responses.add(
                responses.GET, path, body=file.read(), status=200, content_type='application/zip', stream=True)
            results = importer.run()

        self.assertEqual(len(results), 1)
        self.assertIn('Failed to process', results[0])

    @responses.activate
    def test_run_tar_file_missing_entry_records_exception(self):
        path = 'http://fetch/npm/package3'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': 'package/does-not-exist.json'},
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/hl7.fhir.fr.core-2.0.1.tgz'), 'rb') as file:
            responses.add(
                responses.GET, path, body=file.read(), status=200,
                content_type='application/tar+gzip', stream=True)
            results = importer.run()

        self.assertEqual(len(results), 1)
        self.assertIn('Failed to process', results[0])

    @patch.object(ResourceImporter, 'import_resource')
    @responses.activate
    def test_run_local_files_without_end_index(self, mocked_import_resource):
        mocked_import_resource.return_value = 1
        path = 'http://fetch/plain.json'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': '/', 'start_index': 0},
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/fhir_resources_01.json'), 'rb') as file:
            responses.add(
                responses.GET, path, body=file.read(), status=200, content_type='application/json', stream=True)
            results = importer.run()

        self.assertEqual(results, [1, 1])

    @responses.activate
    def test_run_move_to_start_index_no_matching_resource_type(self):
        path = 'http://fetch/plain2.json'
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'NonExistentType', [
            {'filepath': '/', 'start_index': 1, 'end_index': 2},
        ])
        with open(ImporterSubtaskTest.get_absolute_path('tests/fhir_resources_01.json'), 'rb') as file:
            responses.add(
                responses.GET, path, body=file.read(), status=200, content_type='application/json', stream=True)
            results = importer.run()

        self.assertEqual(results, [])

    @responses.activate
    def test_run_injects_owner_fields_for_source_resource_type(self):
        path = 'http://fetch/source.json'
        resource_json = json.dumps({'type': 'source', 'id': 'imported-src', 'name': 'Imported Source'})
        importer = ImporterSubtask(path, 'ocladmin', 'Organization', 'OCL', 'source', [
            {'filepath': '/', 'start_index': 0, 'end_index': 1},
        ], isolated=True)  # a seed's: only a seed imports OCL lines
        responses.add(
            responses.GET, path, body=resource_json, status=200, content_type='application/json', stream=True)
        importer.run()

        source = Source.objects.filter(mnemonic='imported-src').first()
        self.assertIsNotNone(source)
        self.assertEqual(source.organization.mnemonic, 'OCL')

    @patch.object(ResourceImporter, 'import_resource')
    @responses.activate
    def test_run_appends_error_message_when_result_not_int(self, mocked_import_resource):
        mocked_import_resource.return_value = {'id': ['This field is required.']}
        path = 'http://fetch/badresource.json'
        resource_json = json.dumps({'resourceType': 'ValueSet', 'id': 'bad'})
        importer = ImporterSubtask(path, 'root', 'user', 'root', 'ValueSet', [
            {'filepath': '/', 'start_index': 0, 'end_index': 1},
        ])
        responses.add(
            responses.GET, path, body=resource_json, status=200, content_type='application/json', stream=True)
        results = importer.run()

        self.assertEqual(len(results), 1)
        self.assertIn("due to: {'id': ['This field is required.']}", results[0])


class ResourceImporterTest(OCLAPITestCase):

    @patch('core.importers.models.batch_index_resources', Mock(__name__='batch_index_resources'))
    def test_import_resource_without_update_if_exists_leaves_an_existing_concept_alone(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='PackageKeepOrg'))
        concept = ConceptFactory(parent=source, mnemonic='Kept', external_id='before')
        line = {
            'type': 'Concept', 'id': 'Kept', 'concept_class': 'Misc', 'datatype': 'None', 'external_id': 'after',
            'owner_type': 'Organization', 'owner': source.organization.mnemonic, 'source': source.mnemonic,
            'names': [{'name': 'Kept', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
        }

        resource_importer = ResourceImporter(update_if_exists=False)
        result = resource_importer.import_resource(line, 'ocladmin', 'orgs', source.organization.mnemonic)

        self.assertIsNone(result)
        self.assertFalse(resource_importer.importer.update_if_exists)
        concept.refresh_from_db()
        self.assertEqual(concept.external_id, 'before')

        resource_importer = ResourceImporter()
        result = resource_importer.import_resource(dict(line), 'ocladmin', 'orgs', source.organization.mnemonic)

        self.assertEqual(result, UPDATED)

    def test_save_fhir_resource_without_update_if_exists_leaves_an_existing_repository_alone(self):
        serializer_class = Mock()
        existing = Mock(has_edit_access=Mock(return_value=True))

        result = ResourceImporter.save_fhir_resource(
            serializer_class, existing, None, {}, Mock(user=Mock()), update_if_exists=False)

        self.assertIsNone(result)
        serializer_class.assert_not_called()

        existing.has_edit_access.return_value = False
        self.assertEqual(
            ResourceImporter.save_fhir_resource(
                serializer_class, existing, None, {}, Mock(user=Mock()), update_if_exists=False),
            PERMISSION_DENIED)

    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def test_import_code_system(self):
        ResourceImporter().import_resource(
            {"resourceType": "CodeSystem", "id": "fr-core-cs-identifier-type",
             "meta": {"profile": ["http://hl7.org/fhir/StructureDefinition/shareablecodesystem"]},
             "text": {"status": "generated",
                      "div": "<div xmlns=\"http://www.w3.org/1999/xhtml\"><p>ThXXXX</p><table class=\"codes\"><tr>"
                             "<td style=\"white-space:nowrap\"><b>XXXX</b></td><td><b>XXXX</b></td></tr><tr>"
                             "<td style=\"white-space:nowrap\">VN<a name=\"fr-core-cs-identifier-type-VN\"> </a></td>"
                             "<td>Visit Number</td></tr><tr><td style=\"white-space:nowrap\">MN"
                             "<a name=\"fr-core-cs-identifier-type-MN\"> </a></td><td>Movement Number</td></tr>"
                             "</table></div>"},
             "url": "https://hl7.fr/ig/fhir/core/CodeSystem/fr-core-cs-identifier-type", "version": "2.0.1",
             "name": "FRCoreCodeSystemIdentifierType", "title": "FR Core CodeSystem Identifier Type", "status": "draft",
             "experimental": False, "date": "2024-04-16T11:41:28+02:00", "publisher": "Interop'Santé",
             "contact": [{"name": "Interop'Santé", "telecom": [{"system": "url", "value": "http://interopsante.org/"}]},
                         {"name": "InteropSanté",
                          "telecom": [{"system": "email", "value": "fhir@interopsante.org", "use": "work"}]}],
             "description": "Identifier type",
             "jurisdiction": [{"coding": [{"system": "urn:iso:std:iso:3166", "code": "FR", "display": "France"}]}],
             "caseSensitive": True, "content": "complete", "count": 2,
             "concept": [{"code": "VN", "display": "Visit Number"}, {"code": "MN", "display": "Movement Number"}]}
            , 'ocladmin', 'orgs', 'OCL')
        source = Source.objects.filter(mnemonic='fr-core-cs-identifier-type').first()
        self.assertEqual(source.mnemonic, 'fr-core-cs-identifier-type')

    def test_import_value_set(self):
        ResourceImporter().import_resource(
            {"resourceType": "ValueSet", "id": "fr-core-vs-identity-reliability",
             "meta": {"profile": ["http://hl7.org/fhir/StructureDefinition/shareablevalueset"]},
             "text": {"status": "generated",
                      "div": "<div xmlns=\"http://www.w3.org/1999/xhtml\"><ul><li>Include all codes defined in "
                             "<a href=\"CodeSystem-fr-core-cs-v2-0445.html\"><code>https://hl7.fr/ig/fhir/core/"
                             "CodeSystem/fr-core-cs-v2-0445</code></a></li></ul></div>"},
             "url": "https://hl7.fr/ig/fhir/core/ValueSet/fr-core-vs-identity-reliability", "version": "2.0.1",
             "name": "FRCoreValueSetIdentityReliabilityStatus", "title": "FR Core ValueSet Identity reliability",
             "status": "active", "experimental": False, "date": "2024-04-16T11:41:28+02:00",
             "publisher": "Interop'Santé",
             "contact": [{"name": "Interop'Santé", "telecom": [{"system": "url", "value": "http://interopsante.org/"}]},
                         {"name": "InteropSanté",
                          "telecom": [{"system": "email", "value": "fhir@interopsante.org", "use": "work"}]}],
             "description": "The reliability of the identity.",
             "jurisdiction": [{"coding": [{"system": "urn:iso:std:iso:3166", "code": "FR", "display": "France"}]}],
             "compose": {"include": [{"system": "https://hl7.fr/ig/fhir/core/CodeSystem/fr-core-cs-v2-0445"}]}}
            , 'ocladmin', 'orgs', 'OCL')
        collection = Collection.objects.filter(mnemonic='fr-core-vs-identity-reliability').first()
        self.assertEqual(collection.mnemonic, 'fr-core-vs-identity-reliability')

    def test_import_source(self):
        ResourceImporter().import_resource({'type': 'source', 'id': 'full_name', 'name': 'Full name',
                                            'owner_type': 'Organization', 'owner': 'OCL'},
                                           'ocladmin', 'orgs', 'OCL')
        source = Source.objects.filter(mnemonic='full_name').first()
        self.assertEqual(source.mnemonic, 'full_name')

    @patch('core.importers.models.Concept.persist_new')
    def test_import_concept_does_not_skip_hierarchy_tasks_by_default(self, persist_new_mock):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='DemoOrg'), mnemonic='DemoSource', version='HEAD'
        )
        parent_concept = ConceptFactory(parent=source, mnemonic='Parent')
        persist_new_mock.return_value = Mock(id=1, errors={})

        result = ResourceImporter().import_resource(
            {
                'type': 'concept', 'id': 'Child', 'concept_class': 'Root', 'datatype': 'None',
                'source': 'DemoSource', 'owner': 'DemoOrg', 'owner_type': 'Organization',
                'names': [{'name': 'Child', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}],
                'descriptions': [], 'parent_concept_urls': [parent_concept.uri]
            },
            'ocladmin', 'orgs', 'DemoOrg'
        )

        self.assertEqual(result, 1)
        self.assertNotIn('_skip_hierarchy_tasks', persist_new_mock.call_args.kwargs['data'])

    def test_get_resource_types(self):
        resource_types = ResourceImporter.get_resource_types()
        self.assertIn('Source', resource_types)
        self.assertIn('Concept', resource_types)
        self.assertIn('Mapping', resource_types)

    @patch.object(ResourceImporter, 'import_value_set')
    def test_import_resource_dispatches_value_set(self, import_value_set_mock):
        import_value_set_mock.return_value = CREATED
        result = ResourceImporter().import_resource(
            {'resourceType': 'ValueSet', 'url': 'http://x'}, 'ocladmin', 'orgs', 'OCL')
        self.assertEqual(result, CREATED)
        import_value_set_mock.assert_called_once_with(
            'OCL', 'orgs', {'resourceType': 'ValueSet', 'url': 'http://x'}, 'ValueSet', 'http://x', 'ocladmin', True)

    @patch.object(ResourceImporter, 'import_concept_map')
    def test_import_resource_dispatches_concept_map(self, import_concept_map_mock):
        import_concept_map_mock.return_value = CREATED
        result = ResourceImporter().import_resource(
            {'resourceType': 'ConceptMap', 'url': 'http://y'}, 'ocladmin', 'orgs', 'OCL')
        self.assertEqual(result, CREATED)
        import_concept_map_mock.assert_called_once_with(
            'OCL', 'orgs', {'resourceType': 'ConceptMap', 'url': 'http://y'}, 'ConceptMap', 'http://y', 'ocladmin',
            True)

    def test_import_resource_returns_none_for_unhandled_fhir_resource_type(self):
        result = ResourceImporter().import_resource({'resourceType': 'Patient'}, 'ocladmin', 'orgs', 'OCL')
        self.assertIsNone(result)

    def test_import_resource_returns_none_when_no_importer_can_handle(self):
        result = ResourceImporter().import_resource({'type': 'unknown-type'}, 'ocladmin', 'orgs', 'OCL')
        self.assertIsNone(result)

    def test_find_existing_source_org_owner_by_canonical_url(self):
        source = OrganizationSourceFactory(canonical_url='http://find.me/org')
        found = ResourceImporter.find_existing_source(source.organization.mnemonic, 'orgs', 'http://find.me/org')
        self.assertIn(source, list(found))

    def test_find_existing_source_user_owner_by_canonical_url(self):
        user = UserProfileFactory()
        source = OrganizationSourceFactory(organization=None, user=user, canonical_url='http://find.me/user')
        found = ResourceImporter.find_existing_source(user.username, 'users', 'http://find.me/user')
        self.assertIn(source, list(found))

    def test_find_existing_source_raises_when_owner_not_found(self):
        with self.assertRaises(ValidationError):
            ResourceImporter.find_existing_source('missing-owner', 'orgs', 'http://x')

    def test_find_existing_source_falls_back_to_uri_org_owner(self):
        source = OrganizationSourceFactory()
        found = ResourceImporter.find_existing_source(source.organization.mnemonic, 'orgs', source.uri)
        self.assertIn(source, list(found))

    def test_find_existing_source_falls_back_to_uri_user_owner(self):
        user = UserProfileFactory()
        source = OrganizationSourceFactory(organization=None, user=user)
        found = ResourceImporter.find_existing_source(user.username, 'users', source.uri)
        self.assertIn(source, list(found))

    @patch('core.importers.importer.ConceptMapDetailSerializer')
    def test_import_concept_map_creates_when_not_existing(self, serializer_cls_mock):
        serializer_instance = Mock(is_valid=Mock(return_value=True), errors=None)
        serializer_cls_mock.return_value = serializer_instance

        result = ResourceImporter.import_concept_map(
            'OCL', 'orgs', {'resourceType': 'ConceptMap', 'url': 'http://cm.new'}, 'ConceptMap',
            'http://cm.new', 'ocladmin'
        )

        self.assertEqual(result, CREATED)
        serializer_instance.save.assert_called_once()

    @patch('core.importers.importer.ConceptMapDetailSerializer')
    def test_import_concept_map_updates_when_existing(self, serializer_cls_mock):
        source = OrganizationSourceFactory(canonical_url='http://cm.existing')
        serializer_instance = Mock(is_valid=Mock(return_value=True), errors=None)
        serializer_cls_mock.return_value = serializer_instance

        result = ResourceImporter.import_concept_map(
            source.organization.mnemonic, 'orgs', {'resourceType': 'ConceptMap'}, 'ConceptMap',
            'http://cm.existing', 'ocladmin'
        )

        self.assertEqual(result, UPDATED)
        serializer_cls_mock.assert_called_once_with(source, data={'resourceType': 'ConceptMap'}, context=ANY)

    @patch('core.importers.importer.ConceptMapDetailSerializer')
    def test_import_concept_map_returns_errors_when_invalid(self, serializer_cls_mock):
        serializer_instance = Mock(is_valid=Mock(return_value=False), errors={'url': ['bad']})
        serializer_cls_mock.return_value = serializer_instance

        result = ResourceImporter.import_concept_map(
            'OCL', 'orgs', {'resourceType': 'ConceptMap'}, 'ConceptMap', 'http://cm.err', 'ocladmin'
        )

        self.assertEqual(result, {'url': ['bad']})
        serializer_instance.save.assert_not_called()

    def test_import_value_set_raises_when_owner_not_found(self):
        with self.assertRaises(ValidationError):
            ResourceImporter.import_value_set('missing-owner', 'orgs', {}, 'ValueSet', 'http://x', 'ocladmin')

    @patch('core.importers.importer.ValueSetDetailSerializer')
    def test_import_value_set_user_owner_creates(self, serializer_cls_mock):
        user = UserProfileFactory()
        serializer_instance = Mock(is_valid=Mock(return_value=True), errors=None)
        serializer_cls_mock.return_value = serializer_instance

        result = ResourceImporter.import_value_set(
            user.username, 'users', {'resourceType': 'ValueSet'}, 'ValueSet', 'http://newvs.user', 'ocladmin'
        )

        self.assertEqual(result, CREATED)

    @patch('core.importers.importer.ValueSetDetailSerializer')
    def test_import_value_set_updates_when_existing(self, serializer_cls_mock):
        collection = OrganizationCollectionFactory(canonical_url='http://vs.existing')
        serializer_instance = Mock(is_valid=Mock(return_value=True), errors=None)
        serializer_cls_mock.return_value = serializer_instance

        result = ResourceImporter.import_value_set(
            collection.organization.mnemonic, 'orgs', {'resourceType': 'ValueSet'}, 'ValueSet',
            'http://vs.existing', 'ocladmin'
        )

        self.assertEqual(result, UPDATED)
        serializer_cls_mock.assert_called_once_with(collection, data={'resourceType': 'ValueSet'}, context=ANY)

    @patch('core.importers.importer.ValueSetDetailSerializer')
    def test_import_value_set_falls_back_to_uri_org_owner(self, serializer_cls_mock):
        collection = OrganizationCollectionFactory()
        serializer_instance = Mock(is_valid=Mock(return_value=True), errors=None)
        serializer_cls_mock.return_value = serializer_instance

        result = ResourceImporter.import_value_set(
            collection.organization.mnemonic, 'orgs', {'resourceType': 'ValueSet'}, 'ValueSet',
            collection.uri, 'ocladmin'
        )

        self.assertEqual(result, UPDATED)

    @patch('core.importers.importer.ValueSetDetailSerializer')
    def test_import_value_set_falls_back_to_uri_user_owner(self, serializer_cls_mock):
        user = UserProfileFactory()
        collection = OrganizationCollectionFactory(organization=None, user=user)
        serializer_instance = Mock(is_valid=Mock(return_value=True), errors=None)
        serializer_cls_mock.return_value = serializer_instance

        result = ResourceImporter.import_value_set(
            user.username, 'users', {'resourceType': 'ValueSet'}, 'ValueSet', collection.uri, 'ocladmin'
        )

        self.assertEqual(result, UPDATED)

    @patch('core.importers.importer.CodeSystemDetailSerializer')
    def test_import_code_system_updates_when_existing(self, serializer_cls_mock):
        source = OrganizationSourceFactory(canonical_url='http://cs.existing')
        serializer_instance = Mock(is_valid=Mock(return_value=True), errors=None)
        serializer_cls_mock.return_value = serializer_instance

        result = ResourceImporter.import_code_system(
            source.organization.mnemonic, 'orgs', {'resourceType': 'CodeSystem'}, 'CodeSystem',
            'http://cs.existing', 'ocladmin'
        )

        self.assertEqual(result, UPDATED)
        serializer_cls_mock.assert_called_once_with(source, data={'resourceType': 'CodeSystem'}, context=ANY)


class ImportContentParserTest(OCLTestCase):

    def test_parse_content(self):
        parser = ImportContentParser(content='foobar')
        parser.parse()

        self.assertEqual(parser.content, 'foobar')

    def test_parse_json_file(self):
        file = open(os.path.join(os.path.dirname(__file__), '..', 'samples/sample_collection_references.json'), 'r')

        parser = ImportContentParser(file=file)
        parser.parse()

        self.assertIsNotNone(parser.content)

    def test_parse_csv_file(self):
        file = open(os.path.join(os.path.dirname(__file__), '..', 'samples/ocl_csv_with_retired_concepts.csv'), 'r')

        parser = ImportContentParser(file=file)
        parser.parse()

        self.assertEqual(
            parser.content,
            [{
                 'company': 'DemoLand Inc.',
                 'extras': {
                     'Ex_Num': '6'
                 },
                 'id': 'DemoOrg',
                 'location': 'DemoLand',
                 'name': 'My Demo Organization',
                 'public_access': 'View',
                 'type': 'Organization',
                 'website': 'https://www.demoland.fake'
             },
             {
                 'canonical_url': 'https://demo.fake/CodeSystem/Source',
                 'custom_validation_schema': 'None',
                 'default_locale': 'en',
                 'description': 'Using this source just for testing purposes',
                 'external_id': '164531246546-IDK',
                 'extras': {
                     'ex_name': 'Source Name'
                 },
                 'full_name': 'My Demonstrative Test Source',
                 'id': 'MyDemoSource',
                 'name': 'My Test Source',
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'public_access': 'Edit',
                 'short_code': 'MyDemoSource',
                 'source_type': 'Dictionary',
                 'supported_locales': 'en,fk',
                 'type': 'Source',
                 'website': 'https://www.demoland.fake/source'
             },
             {
                 'canonical_url': 'https://demo.fake/CodeSystem/FHIRSource',
                 'custom_validation_schema': 'None',
                 'default_locale': 'en',
                 'description': 'Using this source just for FHIR testing purposes',
                 'external_id': 'FHIR1641246546-IDK',
                 'extras': {
                     'ex_name': 'FHIR Source Name'
                 },
                 'full_name': 'My Demonstrative FHIR Test Source',
                 'id': 'MyFHIRSource',
                 'name': 'My FHIR Source',
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'public_access': 'Edit',
                 'short_code': 'MyFHIRSource',
                 'source_type': 'Dictionary',
                 'supported_locales': 'en,fk',
                 'type': 'Source',
                 'website': 'https://www.demoland.fake/source'
             },
             {
                 'canonical_url': 'https://demo.fake/ValueSet/Collection',
                 'collection_type': 'Value Set',
                 'custom_validation_schema': 'None',
                 'default_locale': 'en',
                 'description': 'Using this collection just for testing purposes',
                 'external_id': '654246546-IDK',
                 'extras': {
                     'ex_name': 'Collection Name'
                 },
                 'full_name': 'My Demonstrative Test Collection',
                 'id': 'MyDemoCollection',
                 'name': 'My Test Collection',
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'public_access': 'Edit',
                 'short_code': 'MyDemoCollection',
                 'supported_locales': 'en,fk',
                 'type': 'Collection',
                 'website': 'https://www.demoland.fake/source'
             },
             {
                 'concept_class': 'Misc',
                 'datatype': 'None',
                 'descriptions': [{
                                      'description': 'Just one description',
                                      'locale': 'en'
                                  }],
                 'external_id': 'HSpL3hSBx6F',
                 'id': 'Act',
                 'names': [{
                               'locale': 'en',
                               'name': 'Active Demo Concept',
                               'name_type': 'Fully Specified'
                           }],
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'retired': False,
                 'source': 'MyDemoSource',
                 'type': 'Concept'
             },
             {
                 'concept_class': 'Misc',
                 'datatype': 'None',
                 'external_id': 'HSpL3hSBx6F',
                 'id': 'Ret',
                 'names': [{
                               'locale': 'en',
                               'name': 'Retired Demo Concept',
                               'name_type': 'Fully Specified'
                           }],
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'retired': True,
                 'source': 'MyDemoSource',
                 'type': 'Concept'
             },
             {
                 'concept_class': 'Misc',
                 'datatype': 'None',
                 'external_id': 'HSpL3hSBx6F',
                 'id': 'Child',
                 'names': [{
                               'locale': 'en',
                               'name': 'Child Demo Concept',
                               'name_type': 'Fully Specified'
                           }],
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'retired': False,
                 'source': 'MyDemoSource',
                 'type': 'Concept'
             },
             {
                 'concept_class': 'Misc',
                 'datatype': 'None',
                 'descriptions': [{
                                      'description': 'Main description',
                                      'locale': 'en'
                                  },
                                  {
                                      'description': 'Secondary description',
                                      'locale': 'en'
                                  }],
                 'external_id': 'asdkfjhasLKfjhsa',
                 'id': 'Child_of_child',
                 'names': [{
                               'locale': 'en',
                               'name': 'Child of the Child Demo Concept',
                               'name_type': 'Fully Specified'
                           }],
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'retired': False,
                 'source': 'MyDemoSource',
                 'type': 'Concept'
             },
             {
                 'from_concept_url': '/orgs/DemoOrg/sources/MyDemoSource/concepts//orgs/DemoOrg/sources/MyDemoSource/concepts/Child_of_child//',  # pylint: disable=line-too-long
                 'map_type': 'Child-Parent',
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'retired': False,
                 'source': 'MyDemoSource',
                 'to_concept_url': '/orgs/DemoOrg/sources/MyDemoSource/concepts//orgs/DemoOrg/sources/MyDemoSource/concepts/Child//',  # pylint: disable=line-too-long
                 'type': 'Mapping'
             },
             {
                 'from_concept_url': '/orgs/DemoOrg/sources/MyDemoSource/concepts/Act/',
                 'map_type': 'Parent-child',
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'source': 'MyDemoSource',
                 'to_concept_url': '/orgs/DemoOrg/sources/MyDemoSource/concepts/Child/',
                 'type': 'Mapping'
             },
             {
                 'from_concept_url': '/orgs/DemoOrg/sources/MyDemoSource/concepts/Act/',
                 'map_type': 'Parent-child-retired',
                 'owner': 'DemoOrg',
                 'owner_type': 'Organization',
                 'retired': True,
                 'source': 'MyDemoSource',
                 'to_concept_url': '/orgs/DemoOrg/sources/MyDemoSource/concepts/Child/',
                 'type': 'Mapping'
             }]
        )

    @patch('core.importers.input_parsers.ZipFile')
    def test_parse_zip_file(self, zipfile_mock):
        file = open(os.path.join(os.path.dirname(__file__), '..', 'samples/DemoSource_v1.0.20230526120030.zip'), 'r')
        real_zipfile = ZipFile(file.name, 'r')
        zipfile_mock.return_value = real_zipfile

        parser = ImportContentParser(file=file)
        parser.parse()

        self.assertIsNotNone(parser.content)
        self.assertEqual(len(parser.content), 48)
        zipfile_mock.assert_called_once_with(file, 'r')

    @patch('core.importers.input_parsers.ZipFile')
    def test_parse_minified_zip_file(self, zipfile_mock):
        file = open(
            os.path.join(
                os.path.dirname(__file__), '..', 'samples/DemoSource_v1.0.20230526120030.minified.zip'), 'r')
        real_zipfile = ZipFile(file.name, 'r')
        zipfile_mock.return_value = real_zipfile

        parser = ImportContentParser(file=file)
        parser.parse()

        self.assertIsNotNone(parser.content)
        self.assertEqual(len(parser.content), 48)
        zipfile_mock.assert_called_once_with(file, 'r')

    @patch('core.importers.input_parsers.ZipFile')
    @patch('requests.get')
    def test_parse_zip_file_url(self, requests_get_mock, zipfile_mock):
        file = open(os.path.join(os.path.dirname(__file__), '..', 'samples/DemoSource_v1.0.20230526120030.zip'), 'r')
        requests_get_mock.return_value = Mock(ok=True, headers={}, iter_content=Mock(return_value=[b'file-content']))
        real_zipfile = ZipFile(file.name, 'r')
        zipfile_mock.return_value = real_zipfile

        parser = ImportContentParser(file_url='https://file.zip')
        parser.parse()

        self.assertIsNotNone(parser.content)

        file = open(os.path.join(os.path.dirname(__file__), '..', 'samples/DemoSource_v1.0.20230526120030.zip'), 'r')
        real_zipfile = ZipFile(file.name, 'r')
        zipfile_mock.return_value = real_zipfile
        parser1 = ImportContentParser(file=file)
        parser1.parse()

        self.assertEqual(parser1.content, parser.content)
        self.assertEqual(len(parser.content), 48)
        requests_get_mock.assert_called_once_with(
            'https://file.zip', headers={'User-Agent': 'OCL'}, stream=True, timeout=30)

    @patch('requests.get')
    def test_fetch_file_from_url_request_exception(self, requests_get_mock):
        requests_get_mock.side_effect = Exception('boom')

        parser = ImportContentParser(file_url='https://file.json')
        parser.parse()

        self.assertEqual(parser.errors, ['Failed to download file from https://file.json, Exception: boom.'])

    @patch('requests.get')
    def test_set_file_from_response_non_zip_sets_file_to_text(self, requests_get_mock):
        requests_get_mock.return_value = Mock(
            ok=True, headers={}, iter_content=Mock(return_value=[b'{"type": "foobar"}']))

        parser = ImportContentParser(file_url='https://file.json')
        parser.set_content_type()
        parser.set_file_from_response(*parser.fetch_file_from_url())

        self.assertEqual(parser.file.read(), '{"type": "foobar"}')

    @patch('requests.get')
    def test_parse_file_url_failed_response(self, requests_get_mock):
        requests_get_mock.return_value = Mock(ok=False, status_code=404)

        parser = ImportContentParser(file_url='https://file.json')
        parser.parse()

        self.assertEqual(parser.errors, ['Failed to download file from https://file.json, Status: 404.'])

    @patch('core.importers.input_parsers.OclStandardCsvToJsonConverter')
    def test_parse_csv_file_processing_exception(self, converter_mock):
        converter_mock.return_value.process.side_effect = Exception('bad csv')
        file = open(os.path.join(os.path.dirname(__file__), '..', 'samples/ocl_csv_with_retired_concepts.csv'), 'r')

        parser = ImportContentParser(file=file)
        parser.parse()

        self.assertEqual(parser.errors, ['Failed to process CSV file: bad csv.'])

    def test_parse_zip_file_with_multiple_files_errors(self):
        buffer = io.BytesIO()
        with ZipFile(buffer, 'w') as zip_file:
            zip_file.writestr('a.json', '{}')
            zip_file.writestr('b.json', '{}')
        buffer.seek(0)

        parser = ImportContentParser(file=buffer)
        parser.file_name = 'multi.zip'
        parser.parse()

        self.assertEqual(parser.errors, ['Zip file must contain exactly one file.'])

    def test_parse_zip_file_with_single_csv_file(self):
        csv_path = os.path.join(os.path.dirname(__file__), '..', 'samples/ocl_csv_with_retired_concepts.csv')
        with open(csv_path, 'r') as csv_file:
            csv_content = csv_file.read()

        buffer = io.BytesIO()
        with ZipFile(buffer, 'w') as zip_file:
            zip_file.writestr('data.csv', csv_content)
        buffer.seek(0)

        parser = ImportContentParser(file=buffer)
        parser.file_name = 'single.csv.zip'
        parser.parse()

        self.assertIsInstance(parser.content, list)
        self.assertTrue(len(parser.content) > 0)


class BulkImportLimitsTest(OCLAPITestCase):
    """Launch guardrails (ocl_online#230): per-group import size, formats, queue and threads."""
    def setUp(self):
        super().setUp()
        self.preview_user = UserProfileFactory(username='preview-importer')
        self.preview_user.groups.add(Group.objects.get(name=PREVIEW_GROUP))
        self.grandfathered_user = UserProfileFactory(username='grandfathered-importer')
        self.grandfathered_user.groups.add(
            Group.objects.get(name=PREVIEW_GROUP), Group.objects.get(name=PREVIEW_GRANDFATHERED_GROUP))

    @staticmethod
    def json_file(size_kb, name='concepts.json'):
        line = b'{"type": "Concept", "id": "c1", "concept_class": "Misc", "datatype": "N/A"}\n'
        return SimpleUploadedFile(name, line * (size_kb * 1024 // len(line) + 1), 'application/json')

    def post(self, user, data, url='/importers/bulk-import-parallel-inline/'):
        return self.client.post(url, data, HTTP_AUTHORIZATION='Token ' + user.get_token())

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_preview_upload_over_limit_403(self, task_mock):
        task_mock.__name__ = 'bulk_import_parallel_inline'
        response = self.post(self.preview_user, {'file': self.json_file(600)})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'imports_file_size_limit_reached')
        self.assertEqual(response.data['limit'], 500)
        self.assertGreaterEqual(response.data['requested'], 600)
        task_mock.apply_async.assert_not_called()

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_grandfathered_upload_same_file_202(self, task_mock):
        task_mock.__name__ = 'bulk_import_parallel_inline'
        response = self.post(self.grandfathered_user, {'file': self.json_file(600)})
        self.assertEqual(response.status_code, 202)
        task_mock.apply_async.assert_called_once()

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_user_without_group_gets_preview_limit(self, task_mock):
        task_mock.__name__ = 'bulk_import_parallel_inline'
        response = self.post(UserProfileFactory(), {'file': self.json_file(600)})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['limit'], 500)

    @patch('core.importers.limits.requests.get')
    def test_preview_file_url_403(self, get_mock):
        response = self.post(self.preview_user, {'file_url': 'https://example.org/concepts.json'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'imports_advanced_not_entitled')
        self.assertEqual(response.data['feature'], 'file_url')
        get_mock.assert_not_called()

    def test_preview_zip_upload_403(self):
        response = self.post(
            self.preview_user, {'file': SimpleUploadedFile('concepts.zip', b'PK\x03\x04', 'application/zip')})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['feature'], 'zip')

    @patch('core.importers.views.bulk_import_new')
    def test_preview_import_type_403(self, bulk_import_new_mock):
        bulk_import_new_mock.apply_async = Mock(return_value=Mock(id='task-id', state='PENDING'))
        response = self.client.post(
            '/importers/bulk-import/', {'import_type': 'npm', 'file_url': 'http://fetch/package.zip'},
            HTTP_AUTHORIZATION='Token ' + self.preview_user.get_token(), format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['feature'], 'import_type')
        bulk_import_new_mock.apply_async.assert_not_called()

    def test_preview_source_version_export_403(self):
        export = SimpleUploadedFile(
            'export.json', b'{"type": "Source Version", "id": "v1", "concepts": [], "mappings": []}',
            'application/json')
        response = self.post(self.preview_user, {'file': export})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['feature'], 'source_version_export')

    @patch('core.common.tasks.bulk_import_parallel_inline')
    @patch('core.importers.limits.requests.get')
    def test_grandfathered_file_url_json_202(self, get_mock, task_mock):
        task_mock.__name__ = 'bulk_import_parallel_inline'
        get_mock.return_value = Mock(
            ok=True, headers={}, iter_content=Mock(return_value=[b'{"type": "Concept"}\n']))
        response = self.post(self.grandfathered_user, {'file_url': 'https://example.org/concepts.json'})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(task_mock.apply_async.call_args[0][0][0], '{"type": "Concept"}\n')

    @patch('core.importers.limits.requests.get')
    def test_grandfathered_file_url_declared_over_limit_403(self, get_mock):
        get_mock.return_value = Mock(
            ok=True, headers={'Content-Length': str(60 * 1024 * 1024)}, iter_content=Mock(return_value=[]))
        response = self.post(self.grandfathered_user, {'file_url': 'https://example.org/concepts.json'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['limit'], 51200)

    @patch('core.importers.limits.requests.get')
    def test_grandfathered_file_url_streamed_over_limit_403(self, get_mock):
        chunk = b'x' * (1024 * 1024)
        get_mock.return_value = Mock(ok=True, headers={}, iter_content=Mock(return_value=iter([chunk] * 51)))
        response = self.post(self.grandfathered_user, {'file_url': 'https://example.org/concepts.json'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'imports_file_size_limit_reached')

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_preview_queue_and_threads_clamped(self, task_mock):
        task_mock.__name__ = 'bulk_import_parallel_inline'
        response = self.post(
            self.preview_user, {'file': self.json_file(1), 'parallel': 20},
            url='/importers/bulk-import-parallel-inline/concurrent/')
        self.assertEqual(response.status_code, 202)
        self.assertEqual(task_mock.apply_async.call_args[0][0][3], 5)
        self.assertNotEqual(task_mock.apply_async.call_args[1]['queue'], 'concurrent')

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_staff_not_limited(self, task_mock):
        task_mock.__name__ = 'bulk_import_parallel_inline'
        staff = UserProfileFactory(is_staff=True)
        response = self.post(
            staff, {'file': self.json_file(600), 'parallel': 8},
            url='/importers/bulk-import-parallel-inline/concurrent/')
        self.assertEqual(response.status_code, 202)
        self.assertEqual(task_mock.apply_async.call_args[0][0][3], 8)
        self.assertEqual(task_mock.apply_async.call_args[1]['queue'], 'concurrent')

    @staticmethod
    def json_text(size_kb):
        line = '{"type": "Concept", "id": "c1", "concept_class": "Misc", "datatype": "N/A"}\n'
        return line * (size_kb * 1024 // len(line))

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_preview_json_body_just_under_limit_202(self, task_mock):
        # JSON escaping makes the request body ~20% bigger than the pasted data; only the data counts
        task_mock.__name__ = 'bulk_import_parallel_inline'
        response = self.client.post(
            '/importers/bulk-import-parallel-inline/', {'data': self.json_text(450), 'parallel': 2},
            HTTP_AUTHORIZATION='Token ' + self.preview_user.get_token(), format='json')
        self.assertEqual(response.status_code, 202)

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_preview_json_body_over_limit_403(self, task_mock):
        task_mock.__name__ = 'bulk_import_parallel_inline'
        response = self.client.post(
            '/importers/bulk-import-parallel-inline/', {'data': self.json_text(510), 'parallel': 2},
            HTTP_AUTHORIZATION='Token ' + self.preview_user.get_token(), format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'imports_file_size_limit_reached')

    @patch('core.importers.limits.requests.get')
    def test_blocked_user_cannot_import_from_url(self, get_mock):
        UserCapabilityOverride.objects.create(
            user=self.grandfathered_user, capability_id=IMPORTS_FILE_SIZE_CAPABILITY_ID, limit=-1)
        for url, data in [
                ('/importers/bulk-import-parallel-inline/', {'file_url': 'https://example.org/concepts.json'}),
                ('/importers/bulk-import/', {'import_type': 'npm', 'file_url': 'https://example.org/package.tgz'}),
                ('/importers/bulk-import/file-url/', {'file_url': 'https://example.org/concepts.json'}),
        ]:
            response = self.post(self.grandfathered_user, data, url=url)
            self.assertEqual(response.status_code, 403, url)
            self.assertEqual(response.data['error_code'], 'imports_file_size_not_entitled', url)
        get_mock.assert_not_called()

    @patch('core.importers.limits.requests.get')
    def test_grandfathered_npm_url_over_limit_403(self, get_mock):
        get_mock.return_value = Mock(
            ok=True, headers={'Content-Length': str(60 * 1024 * 1024)}, iter_content=Mock(return_value=[]))
        response = self.post(
            self.grandfathered_user, {'import_type': 'npm', 'file_url': 'https://example.org/package.tgz'},
            url='/importers/bulk-import/')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'imports_file_size_limit_reached')

    @patch('core.importers.views.get_export_service')
    @patch('core.importers.views.bulk_import_new')
    @patch('core.importers.limits.requests.get')
    def test_grandfathered_npm_url_is_downloaded_and_handed_over_as_upload(
            self, get_mock, bulk_import_new_mock, export_service_mock):
        get_mock.return_value = Mock(ok=True, headers={}, iter_content=Mock(return_value=[b'package-bytes']))
        bulk_import_new_mock.apply_async = Mock(return_value=Mock(id='task-id', state='PENDING'))
        response = self.post(
            self.grandfathered_user, {'import_type': 'npm', 'file_url': 'https://example.org/package.tgz'},
            url='/importers/bulk-import/')
        self.assertEqual(response.status_code, 202)
        key = bulk_import_new_mock.apply_async.call_args[0][0][0]
        self.assertTrue(key.startswith(Importer.IMPORT_CACHE))  # the task gets the capped copy, not the URL
        export_service_mock.return_value.upload.assert_called_once()

    @patch('core.common.tasks.bulk_import_parallel_inline')
    def test_preview_json_object_data_is_measured_compactly(self, task_mock):
        task_mock.__name__ = 'bulk_import_parallel_inline'
        rows = [
            {'type': 'Concept', 'id': f'c{index}', 'concept_class': 'Misc', 'datatype': 'N/A', 'name': 'caf\u00e9'}
            for index in range(5600)
        ]
        self.assertLess(len(json.dumps(rows, separators=(',', ':'), ensure_ascii=False).encode()), 500 * 1024)
        self.assertGreater(len(json.dumps(rows).encode()), 500 * 1024)
        response = self.client.post(
            '/importers/bulk-import-parallel-inline/', {'data': rows},
            HTTP_AUTHORIZATION='Token ' + self.preview_user.get_token(), format='json')
        self.assertEqual(response.status_code, 202)

    @patch('core.importers.limits.requests.get')
    def test_deprecated_file_url_non_utf8_400(self, get_mock):
        get_mock.return_value = Mock(
            ok=True, headers={}, encoding=None, iter_content=Mock(return_value=['caf\u00e9'.encode('latin-1')]))
        response = self.post(
            self.grandfathered_user, {'file_url': 'https://example.org/concepts.json'},
            url='/importers/bulk-import/file-url/')
        self.assertEqual(response.status_code, 400)

    @patch('core.common.tasks.bulk_import_inline')
    def test_deprecated_inline_route_limited_too(self, task_mock):
        task_mock.__name__ = 'bulk_import_inline'
        response = self.post(self.preview_user, {'file': self.json_file(600)}, url='/importers/bulk-import-inline/')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'imports_file_size_limit_reached')


class BulkImportOwnersTest(OCLAPITestCase):
    """
    Under a policy that answers by whose content an import writes: `self.asked` is what it was asked, and it answers
    `self.refusal`. Until an import's lines are read it may have 2,000 KB; the user's own limit is 500.
    """
    url = '/importers/bulk-import/'
    refusal = None

    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory(username='importer')
        self.user.user_permissions.add(Permission.objects.get(
            content_type__app_label='users', codename='bulk_import_advanced'))
        UserCapabilityOverride.objects.create(
            user=self.user, capability_id=IMPORTS_FILE_SIZE_CAPABILITY_ID, limit=500)
        self.org = OrganizationFactory(mnemonic='Mine')
        self.org2 = OrganizationFactory(mnemonic='Mine2')
        for organization in (self.org, self.org2):
            organization.members.add(self.user)

        self.asked = []
        self.patch_policy('get_import_refusal', side_effect=self.get_import_refusal)
        self.patch_policy('get_highest_limit', return_value=2000)

    def patch_policy(self, method, **kwargs):
        patcher = patch.object(GroupLimitPolicy, method, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get_import_refusal(self, user, size_bytes, owners):
        self.asked.append((user, size_bytes, set(owners())))
        return self.refusal

    @staticmethod
    def line(owner, owner_type='Organization', **kwargs):
        return {'type': 'Concept', 'id': 'c', 'owner': owner, 'owner_type': owner_type, 'source': 'S', **kwargs}

    @staticmethod
    def content(*lines, size_kb=0):
        """The lines, with the first one repeated until there are `size_kb`."""
        lines = [json.dumps(line) + '\n' for line in lines]
        return ''.join([*lines, lines[0] * (size_kb * 1024 // len(lines[0]) + 1 if size_kb else 0)])

    def post(self, data, **kwargs):
        with patch('core.common.tasks.bulk_import_parallel_inline') as task_mock:
            task_mock.__name__ = 'bulk_import_parallel_inline'
            response = self.client.post(
                self.url, {'parallel': 2, **data}, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), **kwargs)
        self.assertEqual(task_mock.apply_async.called, response.status_code == 202)
        return response

    def upload(self, content, name='import.json', **kwargs):
        return self.post({'file': SimpleUploadedFile(name, content.encode())}, **kwargs)

    def assert_asked(self, response, *owners, size_bytes=None):
        self.assertEqual(response.status_code, 202)
        user, asked_size, asked_owners = self.asked.pop()
        self.assertEqual((user, asked_owners, self.asked), (self.user, set(owners), []))
        if size_bytes is not None:
            self.assertEqual(asked_size, size_bytes)

    def assert_over_own_limit(self, response):
        self.assertEqual(
            (response.status_code, response.data['error_code'], response.data['limit']),
            (403, 'imports_file_size_limit_reached', 500))
        self.assertEqual(self.asked, [])

    def test_the_policy_decides_once_the_lines_are_read(self):
        content = self.content(self.line('Mine'), size_kb=600)  # more than the user's own limit
        self.assert_asked(self.upload(content), self.org, size_bytes=len(content))

        for self.refusal in ({'detail': 'Not into this one.', 'error_code': 'not_here', 'limit': 5}, {}):
            response = self.upload(content)
            self.assertEqual((response.status_code, response.data), (403, self.refusal))

    def test_the_policy_decides_for_staff_too(self):
        self.user.is_staff = True
        self.user.save()
        self.assert_asked(self.upload(self.content(self.line('Mine'))), self.org)

    def test_every_owner_the_lines_name(self):
        own = self.line('importer', 'User')
        org, org2 = self.line('Mine'), self.line('Mine2')
        self.assert_asked(self.upload(self.content(own)), self.user)
        self.assert_asked(self.upload(self.content(org, org2, org)), self.org, self.org2)
        self.assert_asked(self.upload(self.content(org, own)), self.org, self.user)
        # an Organization line writes no content
        for action in ({'name': 'Mine2'}, {'__action': 'DELETE'}):
            self.assert_asked(
                self.upload(self.content(org, {'type': 'Organization', 'id': 'Mine2', **action})), self.org)

    def test_another_organization_or_no_organization_is_the_user(self):
        OrganizationFactory(mnemonic='NotMine')
        new = {'type': 'Organization', 'id': 'New', 'name': 'New'}
        # an organization's mnemonic isn't a missing owner
        OrganizationFactory(mnemonic='None').members.add(self.user)
        for lines in [
                [self.line('NotMine')], [new], [new, self.line('New')], [self.line(None)],
                [{'type': 'Concept', 'id': 'c', 'source': 'S'}],
        ]:
            self.assert_asked(self.upload(self.content(*lines)), self.user)

        self.user.organizations.clear()
        self.assert_asked(self.upload(self.content(self.line('Mine'))), self.user)

    def test_a_reference_is_its_collections_owners(self):
        def reference(**kwargs):
            return {'type': 'Reference', 'data': {'expressions': ['/orgs/X/sources/Y/concepts/1/']}, **kwargs}

        for line in [
                reference(collection_url='/orgs/Mine/collections/C/'),
                reference(collection='C', owner='Mine', owner_type='Organization'),
        ]:
            self.assert_asked(self.upload(self.content(line)), self.org)
        for line in [
                reference(collection_url='/users/importer/collections/C/'),
                # `collection` is what the importer goes by when a line has both
                reference(collection='C', owner='importer', owner_type='User',
                          collection_url='/orgs/Mine/collections/C/'),
                reference(collection_url='Mine'),
                # and only a reference has a collection
                self.line('importer', 'User', collection_url='/orgs/Mine/collections/C/'),
        ]:
            self.assert_asked(self.upload(self.content(line)), self.user)

    def test_json_and_csv_content_are_read_alike(self):
        rows = [self.line('Mine'), self.line('Mine2')]
        size_bytes = len(json.dumps(rows, separators=(',', ':')))
        self.assert_asked(self.post({'data': rows}, format='json'), self.org, self.org2, size_bytes=size_bytes)

        csv = 'resource_type,id,owner_id,owner_type,source,concept_class,datatype,name\n' \
              'Concept,c,Mine,Organization,S,Misc,N/A,c\n'
        self.assert_asked(self.upload(csv, name='import.csv'), self.org, size_bytes=len(csv))

    def test_content_the_importer_cannot_read_is_the_users(self):
        for content in ['not json\n', '"Mine"\n', '5\n', '{"type": null, "owner": ["Mine"]}\n']:
            self.assert_asked(self.upload(content), self.user)

    def test_a_line_nested_too_deeply_to_read_is_refused(self):
        deep = json.dumps(self.line('Mine2'))[:-1] + ', "extras": ' + '[' * 100000 + ']' * 100000 + '}\n'
        response = self.upload(self.content(self.line('Mine')) + deep)
        self.assertEqual((response.status_code, str(response.data['detail'])), (400, 'A line is nested too deeply.'))

    def test_a_line_without_an_owner_writes_to_no_repository(self):
        source = OrganizationSourceFactory(organization=self.org, mnemonic='S', version='HEAD')
        own_source = UserSourceFactory(user=self.user, mnemonic='S2', version='HEAD')
        collection = OrganizationCollectionFactory(organization=self.org, mnemonic='C', version='HEAD')
        concept = {
            'type': 'Concept', 'id': 'c', 'concept_class': 'Misc', 'datatype': 'N/A',
            'names': [{'name': 'c', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'}]}
        lines = [
            {**concept, 'source': 'S', 'owner_type': 'User'},
            {**concept, 'source': 'S2', 'owner_type': 'Organization'},
            {'type': 'Reference', 'collection': 'C', 'owner_type': 'User', 'data': {'expressions': [source.uri]}},
        ]
        for line in lines:
            for owner in ({}, {'owner': None}):
                with self.subTest(line=line['type'], owner=owner):
                    importer = BulkImportInline(json.dumps({**line, **owner}), self.user.username, True)
                    importer.run()
                    self.assertEqual((importer.created, importer.updated), ([], []))
        self.assertFalse(source.concepts_set.exists())
        self.assertFalse(own_source.concepts_set.exists())
        self.assertFalse(collection.references.exists())

    @patch('core.importers.limits.requests.get')
    def test_a_downloaded_files_size_is_passed_too(self, get_mock):
        content = self.content(self.line('Mine'), size_kb=600)
        get_mock.return_value = Mock(ok=True, headers={}, iter_content=Mock(return_value=[content.encode()]))
        data = {'file_url': 'https://example.org/import.json'}
        # a value the parser ignores doesn't stand in for the size of what's downloaded
        for extra in ({}, {'data': 0}):
            self.assert_asked(self.post({**data, **extra}, format='json'), self.org, size_bytes=len(content))

    @patch('core.importers.views.get_export_service', Mock())
    @patch('core.importers.views.bulk_import_new')
    def test_a_package_goes_by_the_users_own_limit(self, bulk_import_new_mock):
        # its resources can name owners of their own
        bulk_import_new_mock.apply_async = Mock(return_value=Mock(id='task-id', state='PENDING'))

        def post(size_kb, **kwargs):
            package = SimpleUploadedFile('package.tgz', b'x' * size_kb * 1024)
            return self.client.post(
                self.url,
                {'import_type': 'npm', 'owner_type': 'organization', 'owner': 'Mine', 'file': package, **kwargs},
                HTTP_AUTHORIZATION='Token ' + self.user.get_token())

        self.assertEqual(post(400).status_code, 202)
        self.assert_over_own_limit(post(600))

        with patch('core.importers.limits.requests.get') as get_mock:
            for size_kb in (400, 600):
                get_mock.return_value = Mock(
                    ok=True, headers={}, iter_content=Mock(return_value=[b'x' * size_kb * 1024]))
                response = post(0, file='', file_url='https://example.org/package.tgz')
                if size_kb == 400:
                    self.assertEqual(response.status_code, 202)
                else:
                    self.assert_over_own_limit(response)

        # someone who may not import, whatever their organization allows, is refused before anything is queued
        self.user.capability_overrides.update(limit=-1)
        bulk_import_new_mock.apply_async.reset_mock()
        response = post(0, file='', file_url='https://example.org/package.tgz')
        self.assertEqual((response.status_code, response.data['error_code']), (403, 'imports_file_size_not_entitled'))
        bulk_import_new_mock.apply_async.assert_not_called()

    def test_the_older_importer_goes_by_the_users_own_limit(self):
        # it also finds a line's owner in owner_url and source_url
        response = self.client.post(
            '/importers/bulk-import/upload/',
            {'file': SimpleUploadedFile('import.json', self.content(self.line('Mine'), size_kb=600).encode())},
            HTTP_AUTHORIZATION='Token ' + self.user.get_token())
        self.assert_over_own_limit(response)

        # and so does the rest of the body, before it's parsed
        response = self.client.post(
            '/importers/bulk-import/upload/',
            {'file': SimpleUploadedFile('import.json', b'{}'), 'other': 'x' * 1000 * 1024},
            HTTP_AUTHORIZATION='Token ' + self.user.get_token())
        self.assert_over_own_limit(response)

        # a download stops at that limit
        chunks = iter([b'x' * 300 * 1024] * 5)
        with patch('core.importers.limits.requests.get', return_value=Mock(
                ok=True, headers={}, iter_content=Mock(return_value=chunks))):
            response = self.client.post(
                '/importers/bulk-import/file-url/', {'file_url': 'https://example.org/import.json'},
                HTTP_AUTHORIZATION='Token ' + self.user.get_token())
        self.assert_over_own_limit(response)
        self.assertEqual(len(list(chunks)), 3)


LOINC_HEAD_SEED = {'type': 'repo_version', 'url': '/orgs/Regen/sources/LOINC/HEAD/'}


@patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
@patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
@patch('core.importers.models.index_concepts_mapped_codes', Mock())
@patch('core.importers.models.batch_index_resources', Mock(__name__='batch_index_resources'))
class IsolatedVersionImportTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.org = OrganizationFactory(mnemonic='Regen')
        self.source_line = {
            'type': 'Source', 'id': 'LOINC', 'name': 'LOINC', 'owner_type': 'Organization', 'owner': 'Regen',
            'default_locale': 'en', 'supported_locales': 'en'
        }

    @staticmethod
    def concept(mnemonic, parents=None, **kwargs):
        return {
            'type': 'Concept', 'id': mnemonic, 'concept_class': 'LOINC', 'datatype': 'N/A', 'owner': 'Regen',
            'owner_type': 'Organization', 'source': 'LOINC',
            'names': [{'name': f'{mnemonic} name', 'locale': 'en', 'locale_preferred': True}],
            'parent_concept_urls': [f'/orgs/Regen/sources/LOINC/concepts/{parent}/' for parent in parents or []],
            **kwargs
        }

    @staticmethod
    def mapping(mnemonic, from_concept, to_concept):
        return {
            'type': 'Mapping', 'id': mnemonic, 'map_type': 'SAME-AS', 'owner': 'Regen', 'owner_type': 'Organization',
            'source': 'LOINC', 'from_concept_url': f'/orgs/Regen/sources/LOINC/concepts/{from_concept}/',
            'to_concept_url': f'/orgs/Regen/sources/LOINC/concepts/{to_concept}/'
        }

    @staticmethod
    def version(version, **kwargs):
        return {
            'type': 'Source Version', 'id': version, 'source': 'LOINC', 'owner': 'Regen', 'owner_type': 'Organization',
            'description': f'LOINC {version}', 'released': True, **kwargs
        }

    def run_import(self, lines, isolated_version=True, self_task_id=None):
        importer = BulkImportInline(
            '\n'.join(json.dumps(line) for line in [self.source_line, *lines]), 'ocladmin', True,
            isolated_version=isolated_version, self_task_id=self_task_id)
        with self.captureOnCommitCallbacks(execute=True):
            importer.run()
        return importer

    @staticmethod
    def members(version):
        return set(Source.objects.get(mnemonic='LOINC', version=version).concepts.values_list('mnemonic', flat=True))

    def test_isolated_import_drops_unseen_concepts(self):
        self.run_import([self.concept('A'), self.concept('B', extras={'x': 1}), self.version('v1')])
        importer = self.run_import([self.concept('B'), self.concept('C'), self.version('v2')])

        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(self.members('v1'), {'A', 'B'})
        self.assertEqual(self.members('v2'), {'B', 'C'})
        self.assertEqual(
            Source.objects.get(mnemonic='LOINC', version='v2').seeded_from, {'type': 'import', 'task': None})
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        self.assertEqual(head.seeded_from, {'type': 'repo_version', 'url': '/orgs/Regen/sources/LOINC/v2/'})
        self.assertEqual(set(head.concepts.filter(
            id=F('versioned_object_id'), is_active=True).values_list('mnemonic', flat=True)), {'B', 'C'})
        concept_a = Concept.objects.get(mnemonic='A', id=F('versioned_object_id'))
        self.assertFalse(concept_a.is_active)
        self.assertTrue(concept_a.get_latest_version().is_latest_version)
        self.assertTrue(concept_a.get_latest_version().sources.filter(version='v1').exists())
        self.assertEqual(Concept.objects.get(mnemonic='B', is_latest_version=True).extras, {})
        self.assertEqual(head.active_concepts, 2)

    def test_isolated_import_drops_and_revives_mappings(self):
        concepts = [self.concept('A'), self.concept('B')]
        self.run_import([*concepts, self.mapping('M1', 'A', 'B'), self.mapping('M2', 'B', 'A'), self.version('v1')])
        self.run_import([*concepts, self.mapping('M1', 'A', 'B'), self.version('v2')])
        self.run_import([*concepts, self.mapping('M1', 'A', 'B'), self.mapping('M2', 'B', 'A'), self.version('v3')])

        def mapping_members(version):
            return set(Source.objects.get(mnemonic='LOINC', version=version).mappings.values_list(
                'mnemonic', flat=True))

        self.assertEqual(mapping_members('v1'), {'M1', 'M2'})
        self.assertEqual(mapping_members('v2'), {'M1'})
        self.assertEqual(mapping_members('v3'), {'M1', 'M2'})
        self.assertTrue(Mapping.objects.get(mnemonic='M2', id=F('versioned_object_id')).is_active)

    def test_isolated_import_revives_dropped_concept(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        concept_a_v1 = Concept.objects.get(mnemonic='A', is_latest_version=True)
        self.run_import([self.concept('B'), self.version('v2')])
        self.run_import([self.concept('A'), self.concept('B'), self.version('v3')])

        self.assertEqual(self.members('v3'), {'A', 'B'})
        self.assertEqual(self.members('v2'), {'B'})
        concept_a = Concept.objects.get(mnemonic='A', id=F('versioned_object_id'))
        self.assertTrue(concept_a.is_active)
        self.assertEqual(concept_a.id, concept_a_v1.versioned_object_id)
        self.assertTrue(Source.objects.get(mnemonic='LOINC', version='v1').concepts.filter(
            id=concept_a_v1.id).exists())

    def test_isolated_import_moves_child_without_leaking_old_parent(self):
        self.run_import([
            self.concept('P1'), self.concept('P2'), self.concept('C', parents=['P1']), self.version('v1')])
        self.run_import([
            self.concept('P1'), self.concept('P2'), self.concept('C', parents=['P2']), self.version('v2')])

        concept = Concept.objects.get(mnemonic='C', id=F('versioned_object_id'))
        v1 = Source.objects.get(mnemonic='LOINC', version='v1')
        v2 = Source.objects.get(mnemonic='LOINC', version='v2')
        self.assertEqual(
            set(concept.get_version_hierarchy_queryset('parent_concepts', v1).values_list('mnemonic', flat=True)),
            {'P1'})
        self.assertEqual(
            set(concept.get_version_hierarchy_queryset('parent_concepts', v2).values_list('mnemonic', flat=True)),
            {'P2'})
        parent_one = Concept.objects.get(mnemonic='P1', id=F('versioned_object_id'))
        self.assertFalse(parent_one.get_version_hierarchy_queryset('child_concepts', v2).exists())
        self.assertEqual(
            set(parent_one.get_version_hierarchy_queryset('child_concepts', v1).values_list('mnemonic', flat=True)),
            {'C'})
        self.assertEqual(concept.parent_concept_urls, ['/orgs/Regen/sources/LOINC/concepts/P2/'])

    @staticmethod
    def add_duplicate_head(mnemonic):
        """A second versioned object at the same URL, with a retired latest version, as an old load left some codes."""
        concept = Concept.objects.get(mnemonic=mnemonic, id=F('versioned_object_id'))
        duplicate = ConceptFactory(
            parent=concept.parent, mnemonic=mnemonic, version='duplicate', retired=True, concept_class='LOINC',
            datatype='N/A')
        Concept.objects.filter(id=duplicate.id).update(version=str(duplicate.id), uri=concept.uri)
        return concept, duplicate.get_latest_version()

    @staticmethod
    def version_hierarchy(concept, relation, version):
        return set(concept.get_version_hierarchy_queryset(
            relation, Source.objects.get(mnemonic='LOINC', version=version)).values_list('mnemonic', flat=True))

    def test_isolated_import_links_codes_that_have_two_head_rows(self):
        self.run_import([
            self.concept('P'), self.concept('Q'), self.concept('C', parents=['P']), self.version('v1')])
        child, _ = self.add_duplicate_head('C')
        parent, parent_duplicate_version = self.add_duplicate_head('Q')

        self.run_import([
            self.concept('P'), self.concept('Q'), self.concept('C', parents=['Q']), self.concept('D', parents=['Q']),
            self.concept('E', parent_concept_urls=[parent_duplicate_version.uri]), self.version('v2')])

        for mnemonic in ('C', 'D', 'E'):
            concept = Concept.objects.filter(mnemonic=mnemonic, id=F('versioned_object_id')).order_by('id').first()
            self.assertEqual(self.version_hierarchy(concept, 'parent_concepts', 'v2'), {'Q'})
        self.assertEqual(self.version_hierarchy(parent, 'child_concepts', 'v2'), {'C', 'D', 'E'})
        self.assertEqual(self.version_hierarchy(child, 'parent_concepts', 'v1'), {'P'})
        self.assertEqual(
            sorted(child.parent_concept_urls), ['/orgs/Regen/sources/LOINC/concepts/Q/'])

    def test_isolated_import_keeps_the_version_a_url_names_outside_the_import(self):
        other = ConceptFactory(
            parent=OrganizationSourceFactory(organization=self.org, mnemonic='B'), mnemonic='X',
            concept_class='LOINC', datatype='N/A')
        duplicate = ConceptFactory(
            parent=other.parent, mnemonic='X', version='duplicate', concept_class='LOINC', datatype='N/A')
        Concept.objects.filter(id=duplicate.id).update(version=str(duplicate.id), uri=other.uri)
        duplicate_version = duplicate.get_latest_version()

        self.run_import([self.concept('C', parent_concept_urls=[duplicate_version.uri]), self.version('v1')])

        child = Concept.objects.get(mnemonic='C', id=F('versioned_object_id'))
        self.assertEqual(
            set(child.parent_concepts.values_list('versioned_object_id', flat=True)), {duplicate.id})

    def test_hierarchy_repair_keeps_the_version_a_url_names(self):
        from core.common.tasks import make_hierarchy
        self.run_import([self.concept('Q'), self.concept('C'), self.version('v1')])
        _, duplicate_version = self.add_duplicate_head('Q')

        make_hierarchy({duplicate_version.uri: ['/orgs/Regen/sources/LOINC/concepts/C/']})

        child = Concept.objects.get(mnemonic='C', id=F('versioned_object_id'))
        self.assertEqual(
            set(child.parent_concepts.values_list('versioned_object_id', flat=True)),
            {duplicate_version.versioned_object_id})

    @staticmethod
    def export_concepts(version):
        source = Source.objects.get(mnemonic='LOINC', version=version)
        export_service = Mock(upload_file=Mock(return_value=200), url_for=Mock(return_value='http://export.url'))
        with patch('core.common.utils.get_export_service', return_value=export_service):
            write_export_file(
                source, 'source', 'core.sources.serializers.SourceVersionExportSerializer', Mock(), time.time())
        with ZipFile(export_service.upload_file.call_args.kwargs['file_path']) as export:
            return json.loads(export.read('export.json'))['concepts']

    def export_hierarchy(self, version):
        """Each concept's parent and child codes in the version's export; a URL that isn't the version's row says so."""
        concepts = self.export_concepts(version)
        rows = dict(Source.objects.get(mnemonic='LOINC', version=version).concepts.values_list('uri', 'mnemonic'))

        def codes(urls):
            return sorted(rows.get(url, f'not in {version}: {url}') for url in urls)

        return {
            concept['id']: {'parents': codes(concept['parent_concept_urls']),
                            'children': codes(concept['child_concept_urls'])}
            for concept in concepts}

    def test_version_export_lists_only_its_own_hierarchy(self):
        concepts = [self.concept('P1'), self.concept('P2')]
        self.run_import([*concepts, self.concept('C', parents=['P1']), self.version('v1')])
        v1_before = self.export_hierarchy('v1')
        other_source_child = ConceptFactory(parent=OrganizationSourceFactory(organization=self.org, mnemonic='B'))
        other_source_child.parent_concepts.add(Concept.objects.get(mnemonic='P1', is_latest_version=True))

        self.run_import([*concepts, self.concept('C', parents=['P2']), self.version('v2')])

        self.assertEqual(self.export_hierarchy('v1'), v1_before)
        self.assertEqual(v1_before, {
            'P1': {'parents': [], 'children': ['C']}, 'P2': {'parents': [], 'children': []},
            'C': {'parents': ['P1'], 'children': []}})
        self.assertEqual(self.export_hierarchy('v2'), {
            'P1': {'parents': [], 'children': []}, 'P2': {'parents': [], 'children': ['C']},
            'C': {'parents': ['P2'], 'children': []}})

    def test_version_export_lists_children_that_link_an_older_row_of_their_parent(self):
        self.run_import([self.concept('P'), self.concept('C', parents=['P']), self.version('v1')])
        self.run_import([self.concept('P', extras={'changed': True}), self.version('v2')], isolated_version=False)

        parent = Concept.objects.get(mnemonic='P', id=F('versioned_object_id'))
        self.assertEqual(self.version_hierarchy(parent, 'child_concepts', 'v2'), {'C'})
        self.assertEqual(self.export_hierarchy('v2'), {
            'P': {'parents': [], 'children': ['C']}, 'C': {'parents': ['P'], 'children': []}})

    def test_version_export_links_every_row_it_holds_and_no_other(self):
        self.run_import([
            self.concept('P'), self.concept('C', parents=['P']), self.concept('D', parents=['P']), self.version('v1')])
        v1 = Source.objects.get(mnemonic='LOINC', version='v1')
        parent_row = v1.concepts.get(mnemonic='P')
        second_parent_row = ConceptFactory(
            parent=parent_row.parent, mnemonic='P', version='second', versioned_object=parent_row.versioned_object,
            concept_class='LOINC', datatype='N/A')
        Concept.objects.filter(id=second_parent_row.id).update(
            version=str(second_parent_row.id), uri=f'/orgs/Regen/sources/LOINC/concepts/P/{second_parent_row.id}/')
        second_parent_row.refresh_from_db()
        v1.concepts.add(second_parent_row)
        Concept.objects.filter(id=v1.concepts.get(mnemonic='D').id).update(is_active=False)

        concepts = self.export_concepts('v1')

        exported = {concept['version_url'] for concept in concepts}
        self.assertEqual(exported, set(v1.concepts.filter(is_active=True).values_list('uri', flat=True)))
        child = next(concept for concept in concepts if concept['id'] == 'C')
        self.assertEqual(set(child['parent_concept_urls']), {parent_row.uri, second_parent_row.uri})
        for concept in concepts:
            self.assertTrue(set(concept['parent_concept_urls'] + concept['child_concept_urls']) <= exported)

    def test_isolated_import_fails_when_hierarchy_root_is_dropped(self):
        self.run_import([self.concept('ROOT'), self.concept('A', parents=['ROOT']), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        head.hierarchy_root = Concept.objects.get(mnemonic='ROOT', id=F('versioned_object_id'))
        head.save()

        with self.assertRaises(DjangoValidationError) as ex:
            self.run_import([self.concept('A'), self.version('v2')])

        self.assertIn('hierarchy_root', ex.exception.message_dict)
        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())
        self.assertTrue(Concept.objects.get(mnemonic='ROOT', id=F('versioned_object_id')).is_active)

    @override_settings(IMPORT_INDEX_MAX_LINES=1)
    def test_seed_over_the_index_limit_indexes_the_versions_it_superseded_once_created(self):
        """
        OpenConceptLab/ocl_online#744: their documents would still say they're HEAD's latest versions. A rejected seed
        leaves them to the import's deferral, as it does the versions that replaced them.
        """
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        a_in_v1 = Concept.objects.get(mnemonic='A', is_latest_version=True)
        invalid = self.concept('C')
        invalid.pop('concept_class')
        with patch('core.common.models.batch_index_resources') as batch_index_resources_mock:
            self.run_import([self.concept('A', extras={'x': 1}), self.concept('B'), invalid, self.version('v2')])
            self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())
            batch_index_resources_mock.assert_not_called()

            a_in_rejected = Concept.objects.get(mnemonic='A', is_latest_version=True)
            with patch.object(Source, 'queue_reindex', autospec=True, side_effect=Source.queue_reindex) as reindex_mock:
                self.run_import([self.concept('A', extras={'x': 2}), self.concept('B'), self.version('v2')])
            self.assertEqual(reindex_mock.call_args[1]['user'].username, 'ocladmin')  # the importer, who can cancel

        self.assertNotEqual(a_in_rejected.id, a_in_v1.id)
        # Source.queue_reindex, which calls the task rather than queue it in TEST_MODE
        batch_index_resources_mock.assert_called_once_with('concept', {'id__in': [a_in_rejected.id]})

    def test_isolated_import_skips_version_when_content_fails(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        invalid = self.concept('C')
        invalid.pop('concept_class')

        importer = self.run_import([self.concept('A'), invalid, self.version('v2')])

        self.assertEqual(len(importer.invalid), 1)
        self.assertEqual(importer.failed[0]['errors'], {'__all__': [ISOLATED_VERSION_CONTENT_FAILED]})
        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())
        self.assertTrue(Concept.objects.get(mnemonic='B', id=F('versioned_object_id')).is_active)

    def test_isolated_import_needs_one_source_version_after_content(self):
        for lines in (
                [self.concept('A')],
                [self.concept('A'), self.version('v1'), self.version('v2')],
                [self.version('v1'), self.concept('A')],
        ):
            with self.assertRaises(DjangoValidationError):
                self.run_import(lines)

    def test_carry_forward_import_keeps_unseen_concepts(self):
        self.run_import([self.concept('A'), self.concept('B', extras={'x': 1}), self.version('v1')], False)
        self.run_import([self.concept('B'), self.version('v2')], False)

        self.assertEqual(self.members('v2'), {'A', 'B'})
        self.assertEqual(Concept.objects.get(mnemonic='B', is_latest_version=True).extras, {'x': 1})
        self.assertEqual(Source.objects.get(mnemonic='LOINC', version='v2').seeded_from, LOINC_HEAD_SEED)
        self.assertIsNone(Source.objects.get(mnemonic='LOINC', version='HEAD').seeded_from)

    @staticmethod
    def head_concepts():
        return set(Source.objects.get(mnemonic='LOINC', version='HEAD').concepts.filter(
            id=F('versioned_object_id'), is_active=True).values_list('mnemonic', flat=True))

    @staticmethod
    def head_parents(mnemonic):
        return set(HierarchicalConcepts.objects.filter(
            child__mnemonic=mnemonic, child_id=F('child__versioned_object_id')).values_list(
                'parent__mnemonic', flat=True))

    @patch('core.sources.models.Source.batch_index')
    def test_rejected_version_leaves_head_unchanged(self, batch_index_mock):
        self.run_import([
            self.concept('P1'), self.concept('P2'), self.concept('C', parents=['P1']), self.concept('A'),
            self.version('v1')])
        batch_index_mock.reset_mock()

        with patch('core.sources.models.Source.persist_new_version', return_value={'version': ['Not saved']}):
            importer = self.run_import([
                self.concept('P1'), self.concept('P2'), self.concept('C', parents=['P2']), self.version('v2')])

        self.assertEqual(importer.failed[0]['errors'], {'version': ['Not saved']})
        self.assertIsNone(importer.dropped)  # nothing was dropped: the rollback kept A in HEAD
        self.assertNotIn('dropped', importer.json_result)
        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())
        self.assertEqual(self.head_concepts(), {'P1', 'P2', 'C', 'A'})
        batch_index_mock.assert_not_called()

    def test_existing_version_changes_nothing(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])

        with self.assertRaises(DjangoValidationError) as context:
            self.run_import([self.concept('B'), self.concept('NEW'), self.version('v1')])

        self.assertEqual(context.exception.message_dict, {'__all__': [ISOLATED_VERSION_EXISTS]})
        self.assertFalse(Concept.objects.filter(mnemonic='NEW').exists())
        self.assertEqual(self.head_concepts(), {'A', 'B'})

    def test_preflight_rejects_a_version_before_content_imports(self):
        self.run_import([self.concept('A'), self.version('v1')])
        user = UserProfileFactory()
        for line, message in (
                ({'source': 'LOINC', 'owner': 'Regen', 'owner_type': 'Organization'}, ISOLATED_VERSION_LINE_INVALID),
                (self.version('v2'), ISOLATED_VERSION_NO_EDIT_ACCESS),
        ):
            with self.assertRaises(DjangoValidationError) as context:
                IsolatedVersionCommit(line, user, True).preflight()
            self.assertEqual(context.exception.message_dict, {'__all__': [message]})
        self.assertIsNone(IsolatedVersionCommit(
            {**self.version('v2'), 'source': 'NEW'}, UserProfile.objects.get(username='ocladmin'), True).preflight())

    @patch('core.sources.models.Source.batch_index', side_effect=Exception('ES down'))
    def test_failed_search_update_does_not_undo_a_committed_version(self, batch_index_mock):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])

        importer = self.run_import([self.concept('B'), self.version('v2')])

        self.assertTrue(batch_index_mock.called)
        self.assertEqual(len(importer.created), 1)
        self.assertEqual(self.members('v2'), {'B'})
        self.assertEqual(self.head_concepts(), {'B'})

    def test_release_flags_are_taken_before_the_imports_bulk_indexing(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        concepts, mappings = Mock(__name__='index_source_concepts'), Mock(__name__='index_source_mappings')
        with patch('core.sources.models.index_source_concepts', concepts), \
                patch('core.sources.models.index_source_mappings', mappings), \
                patch('core.importers.models.batch_index_resources') as bulk:
            self.run_import([self.concept('B'), self.concept('C'), self.version('v2')])

        def polled_rank(options):
            """Where a worker's BRPOP finds this message on its queue, as kombu's Redis transport orders them."""
            steps = RedisChannel.priority_steps
            return steps.index(RedisChannel.priority(Mock(priority_steps=steps), options.get('priority') or 0))

        v1, v2 = (Source.objects.get(mnemonic='LOINC', version=version) for version in ('v1', 'v2'))
        flags = [*concepts.apply_async.call_args_list, *mappings.apply_async.call_args_list]
        self.assertEqual(sorted((call[0][0][0], call[0][0][1]['is_in_latest_source_version']) for call in flags), [
            (v1.id, False), (v1.id, False), (v2.id, True), (v2.id, True)])
        self.assertTrue(bulk.apply_async.called)
        flag_ranks = {(call[1]['queue'], polled_rank(call[1])) for call in flags}
        bulk_ranks = {(call[1]['queue'], polled_rank(call[1])) for call in bulk.apply_async.call_args_list}
        self.assertEqual(flag_ranks, {('indexing', 0)})
        self.assertEqual(bulk_ranks, {('indexing', len(RedisChannel.priority_steps) - 1)})

    @patch('core.sources.models.index_dropped_source_children.apply_async')
    def test_dropped_codes_are_repaired_by_a_queued_task(self, apply_async_mock):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        dropped = Concept.objects.get(mnemonic='A', id=F('versioned_object_id'))
        kept = Concept.objects.get(mnemonic='B', id=F('versioned_object_id'))

        with override_settings(TEST_MODE=False), self.captureOnCommitCallbacks(execute=True):
            head.drop_unseen_children([kept.id], [])

        task = Task.objects.get(name=index_dropped_source_children.name)
        args = [head.id, [dropped.id, dropped.get_latest_version().id], [], True]
        self.assertEqual(task.args, args)
        apply_async_mock.assert_called_once_with(
            args, task_id=task.id, queue='indexing', persist_args=True, priority=BULK_INDEXING_PRIORITY)

    @patch('core.sources.models.DROPPED_CHILDREN_CHUNK_SIZE', 2)
    @patch('core.sources.models.index_dropped_source_children.apply_async')
    def test_dropped_codes_repair_is_queued_in_chunks(self, apply_async_mock):
        self.run_import([self.concept('A'), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')

        with override_settings(TEST_MODE=False):
            tasks = head.queue_index_dropped_children([1, 2, 3, 4, 5], [6])

        self.assertEqual([task.args for task in tasks], [
            [head.id, [1, 2], [6], True], [head.id, [3, 4], [], False], [head.id, [5], [], False]])
        self.assertEqual(apply_async_mock.call_count, 3)

    @patch('core.sources.models.index_dropped_source_children.apply_async', side_effect=Exception('broker down'))
    def test_dropped_codes_repair_that_cannot_be_queued_is_a_failed_task_that_reruns(self, _):
        self.run_import([self.concept('A'), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')

        with override_settings(TEST_MODE=False):
            task, = head.queue_index_dropped_children([1], [2])

        task.refresh_from_db()
        self.assertEqual(task.state, 'FAILURE')
        self.assertEqual(task.error_message, 'broker down')
        with patch('core.common.tasks.index_dropped_source_children.apply_async') as rerun_mock, \
                patch.object(Task, 'clear_celery_once_lock'):
            task.rerun()
        rerun_mock.assert_called_once_with(
            args=[head.id, [1], [2], True], kwargs={}, queue='indexing', task_id=task.id, persist_args=True)

    def test_dropped_codes_repair_task_retries_and_reindexes(self):
        self.assertEqual(index_dropped_source_children.max_retries, 5)
        self.assertIn(Exception, index_dropped_source_children.autoretry_for)
        self.run_import([self.concept('A'), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')

        with patch('core.sources.models.Source.index_dropped_children') as index_mock:
            index_dropped_source_children(head.id, [1], [2])
            index_dropped_source_children(head.id, [3], [], False)
            index_dropped_source_children(0, [1], [2])

        self.assertEqual(index_mock.call_args_list, [call([1], [2], True), call([3], [], False)])

    def test_failed_or_missing_parallel_part_blocks_the_version(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        content = '\n'.join(json.dumps(line) for line in [self.source_line, self.concept('B'), self.version('v2')])
        runner = BulkImportParallelRunner(content, 'ocladmin', True, None, 'task-id', isolated_version=True)
        done = Mock(result={'seen': {'concepts': [Concept.objects.get(mnemonic='B', id=F('versioned_object_id')).id]},
                            'json': {}})
        for failed_part in (Mock(result=Exception('worker lost'), successful=Mock(return_value=False)),
                            Mock(result=None)):
            runner.tasks = [done, failed_part]
            runner.commit_isolated_version(self.version('v2'))

        self.assertEqual(len(runner.isolated_version_results['failed']), 2)
        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())
        self.assertEqual(self.head_concepts(), {'A', 'B'})

    def test_hierarchy_root_drop_rolls_back_the_hierarchy(self):
        self.run_import([
            self.concept('ROOT'), self.concept('P1'), self.concept('C', parents=['P1']), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        head.hierarchy_root = Concept.objects.get(mnemonic='ROOT', id=F('versioned_object_id'))
        head.save()

        with self.assertRaises(DjangoValidationError) as ex:
            self.run_import([self.concept('P1'), self.concept('C'), self.version('v2')])

        self.assertIn('hierarchy_root', ex.exception.message_dict)
        self.assertEqual(self.head_concepts(), {'ROOT', 'P1', 'C'})
        self.assertEqual(self.head_parents('C'), {'P1'})

    def test_rejected_version_leaves_new_and_moved_children_unlinked(self):
        release = [self.concept('P1'), self.concept('P2'), self.concept('C', parents=['P1'])]
        self.run_import([*release, self.version('v1')])
        self.run_import([*release, self.version('v1.1')])  # a parent's first re-import versions it once
        failing_line = self.concept('BAD')
        failing_line.pop('concept_class')

        importer = self.run_import([
            self.concept('P1'), self.concept('P2'), self.concept('C', parents=['P2']),
            self.concept('N', parents=['P1']), failing_line, self.version('v2')])

        self.assertEqual(importer.failed[-1]['errors'], {'__all__': [ISOLATED_VERSION_CONTENT_FAILED]})
        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())
        p1 = Concept.objects.get(mnemonic='P1', id=F('versioned_object_id'))
        p2 = Concept.objects.get(mnemonic='P2', id=F('versioned_object_id'))
        self.assertEqual(set(p1.child_concept_queryset().values_list('mnemonic', flat=True)), {'C'})
        self.assertFalse(p2.child_concept_queryset().exists())
        self.assertEqual(self.head_parents('C'), {'P1'})
        self.assertEqual(self.head_parents('N'), set())

    def test_content_must_be_in_the_version_source(self):
        self.run_import([self.concept('A'), self.version('v1')])
        OrganizationFactory(mnemonic='Other')

        for line in (self.concept('B', source='LOINC-Staging'), self.concept('B', owner='Other'),
                     {**self.mapping('M', 'A', 'A'), 'owner_type': 'User'}):
            with self.assertRaises(DjangoValidationError) as ex:
                self.run_import([line, self.version('v2')])
            self.assertEqual(ex.exception.messages, [ISOLATED_VERSION_TARGET_MISMATCH])
        self.assertEqual(self.head_concepts(), {'A'})
        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())

    def test_ordinary_import_brings_a_dropped_concept_back(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        self.run_import([self.concept('B'), self.version('v2')])
        self.assertEqual(self.head_concepts(), {'B'})

        importer = self.run_import([self.concept('A', names=[
            {'name': 'A renamed', 'locale': 'en', 'locale_preferred': True}])], isolated_version=False)

        self.assertEqual(len(importer.updated), 1)
        self.assertEqual(self.head_concepts(), {'A', 'B'})
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        self.assertTrue(head.concepts.filter(mnemonic='A', is_latest_version=True).exists())

    def test_version_takes_what_the_line_leaves_out_from_head(self):
        self.run_import([self.concept('A'), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        head.properties = [{'code': 'p1', 'type': 'string'}]
        head.filters = [{'code': 'f1', 'operator': ['='], 'value': 'x'}]
        head.meta = {'profile': ['x']}
        head.save()

        self.run_import([self.concept('A'), self.version('v2')])
        response_version = Source.objects.get(mnemonic='LOINC', version='v2')
        self.assertEqual(response_version.properties, [{'code': 'p1', 'type': 'string'}])
        self.assertEqual(response_version.filters, [{'code': 'f1', 'operator': ['='], 'value': 'x'}])
        self.assertEqual(response_version.meta, {'profile': ['x']})
        self.assertEqual(response_version.match_algorithms, ['es'])

        self.run_import([self.concept('A'), self.version('v3', properties=[{'code': 'p2', 'type': 'string'}])])
        head.refresh_from_db()
        self.assertEqual(head.properties, [{'code': 'p2', 'type': 'string'}])
        version = Source.objects.get(mnemonic='LOINC', version='v3')
        self.assertEqual(version.properties, [{'code': 'p2', 'type': 'string'}])
        self.assertEqual(version.filters, [{'code': 'f1', 'operator': ['='], 'value': 'x'}])

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=2, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=50)
    def test_large_drop_needs_allow_large_drop(self):
        self.run_import([self.concept('A'), self.concept('B'), self.concept('C'), self.version('v1')])

        with self.assertRaises(DjangoValidationError) as ex:
            self.run_import([self.concept('A'), self.version('v2')])

        self.assertEqual(ex.exception.message_dict, {'__all__': [ISOLATED_VERSION_LARGE_DROP.format(
            concepts=2, mappings=0)]})
        self.assertEqual(self.head_concepts(), {'A', 'B', 'C'})
        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())

        importer = self.run_import([self.concept('A'), self.version('v2', allow_large_drop=True)])

        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(importer.json_result['dropped'], {'concepts': 2, 'mappings': 0})
        self.assertEqual(self.head_concepts(), {'A'})
        self.assertNotIn('allow_large_drop', Source.objects.get(mnemonic='LOINC', version='v2').extras or {})

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=2, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=50)
    def test_refused_drop_leaves_head_content_unchanged(self):
        self.run_import([self.concept('P'), self.concept('C', parents=['P']), self.concept('D'), self.concept('E'),
                         self.version('v1')])

        with self.assertRaises(DjangoValidationError):
            self.run_import([self.concept('P', names=[{'name': 'P renamed', 'locale': 'en', 'locale_preferred': True}]),
                             self.concept('N', parents=['P']), self.version('v2')])

        self.assertEqual(self.head_concepts(), {'P', 'C', 'D', 'E'})
        self.assertEqual(Concept.objects.get(mnemonic='P', id=F('versioned_object_id')).display_name, 'P name')
        self.assertFalse(Concept.objects.filter(mnemonic='N').exists())
        self.assertEqual(self.head_parents('C'), {'P'})

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=2, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=50)
    def test_new_codes_do_not_dilute_the_drop(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])

        with self.assertRaises(DjangoValidationError) as ex:
            self.run_import([self.concept(f'N{index}') for index in range(5)] + [self.version('v2')])

        self.assertEqual(ex.exception.message_dict, {'__all__': [ISOLATED_VERSION_LARGE_DROP.format(
            concepts=2, mappings=0)]})
        self.assertEqual(self.head_concepts(), {'A', 'B'})

    def test_concept_with_an_assigned_id_keeps_its_parents(self):
        self.run_import([self.concept('P'), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        head.autoid_concept_mnemonic = AUTO_ID_SEQUENTIAL
        head.save()  # creates the sequence
        line = self.concept('ignored', parents=['P'])
        line.pop('id')

        importer = self.run_import([self.concept('P'), line, self.version('v2')])

        self.assertEqual(len(importer.failed), 0)
        new = Concept.objects.get(id=F('versioned_object_id'), parent__mnemonic='LOINC', mnemonic__regex=r'^[0-9]+$')
        self.assertEqual(self.head_parents(new.mnemonic), {'P'})
        self.assertEqual(self.members('v2'), {'P', new.mnemonic})
        self.assertEqual(set(new.get_version_hierarchy_queryset(
            'parent_concepts', Source.objects.get(mnemonic='LOINC', version='v2')).values_list('mnemonic', flat=True)),
            {'P'})

    def test_parent_url_naming_a_concept_version_links_the_concept(self):
        self.run_import([self.concept('P'), self.version('v1')])
        version_uri = Concept.objects.get(mnemonic='P', is_latest_version=True).uri

        self.run_import([self.concept('P'), {**self.concept('C'), 'parent_concept_urls': [version_uri]},
                         self.version('v2')])

        self.assertEqual(self.head_parents('C'), {'P'})

    def test_version_line_metadata_is_validated_before_content(self):
        self.run_import([self.concept('A'), self.version('v1')])

        with self.assertRaises(DjangoValidationError) as ex:
            self.run_import([self.concept('A'), self.concept('B'), self.version('v2', filters=['status'])])

        self.assertIn('filters', ex.exception.message_dict)
        self.assertEqual(self.head_concepts(), {'A'})
        self.assertEqual(Source.objects.get(mnemonic='LOINC', version='HEAD').filters, [])
        importer = self.run_import([self.version('v2', filters=['status'])], isolated_version=False)
        self.assertIn('filters', importer.failed[0]['errors'])
        self.assertFalse(Source.objects.filter(mnemonic='LOINC', version='v2').exists())

    @patch('core.sources.models.Source.sync_concept_vectors_async', autospec=True)
    def test_seeding_line_match_algorithms_stay_off_head(self, sync_mock):
        self.run_import([self.concept('A'), self.version('v1')])

        for version, head_algorithms, line_algorithms in (('v2', ['es'], ['es', 'llm']), ('v3', ['es', 'llm'], ['es'])):
            Source.objects.filter(mnemonic='LOINC', version='HEAD').update(match_algorithms=head_algorithms)

            self.run_import([self.concept('A'), self.version(version, match_algorithms=line_algorithms)])

            self.assertEqual(
                sorted(Source.objects.get(mnemonic='LOINC', version='HEAD').match_algorithms), head_algorithms)
            self.assertEqual(
                sorted(Source.objects.get(mnemonic='LOINC', version=version).match_algorithms), line_algorithms)
        # the semantic version syncs its own vectors; HEAD's aren't touched
        self.assertNotIn('HEAD', [call_args.args[0].version for call_args in sync_mock.call_args_list])

    def test_plural_user_owner_type_is_read_as_the_importers_read_it(self):
        users_line = {'owner_type': 'users', 'owner': 'Regen', 'source': 'LOINC'}
        self.assertEqual(Source.get_import_target(users_line), ('org', 'Regen', 'LOINC'))
        self.assertEqual(Source.get_import_target({**users_line, 'owner_type': 'User'}), ('user', 'Regen', 'LOINC'))

    @staticmethod
    def unnamed_mapping(from_concept, to_concept, map_type='SAME-AS'):
        line = {**IsolatedVersionImportTest.mapping('ignored', from_concept, to_concept), 'map_type': map_type}
        line.pop('id')
        return line

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=2, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=10)
    def test_unnamed_mappings_count_toward_the_drop(self):
        concepts = [self.concept(code) for code in 'ABC']
        pairs = (('A', 'B'), ('B', 'C'), ('A', 'C'))
        self.run_import([*concepts, *(self.unnamed_mapping(*pair) for pair in pairs), self.version('v1')])

        importer = self.run_import([*concepts, *(self.unnamed_mapping(*pair) for pair in pairs), self.version('v2')])
        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(importer.json_result['dropped'], {'concepts': 0, 'mappings': 0})

        with self.assertRaises(DjangoValidationError) as ex:
            self.run_import([*concepts, *(self.unnamed_mapping(*pair, map_type='NARROWER-THAN') for pair in pairs),
                             self.version('v3')])
        self.assertEqual(ex.exception.message_dict, {'__all__': [ISOLATED_VERSION_LARGE_DROP.format(
            concepts=0, mappings=3)]})

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=2, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=10)
    def test_unnamed_mapping_keeps_only_the_mapping_the_importer_updates(self):
        concepts = [self.concept(code) for code in 'ABC']
        pairs = (('A', 'B'), ('B', 'C'), ('A', 'C'))
        self.run_import([*concepts, *(
            line for index, pair in enumerate(pairs) for line in (
                {**self.mapping(f'R{index}', *pair), 'retired': True}, self.mapping(f'M{index}', *pair))),
            self.version('v1')])

        with self.assertRaises(DjangoValidationError) as ex:
            self.run_import([*concepts, *(self.unnamed_mapping(*pair) for pair in pairs), self.version('v2')])

        self.assertEqual(ex.exception.message_dict, {'__all__': [ISOLATED_VERSION_LARGE_DROP.format(
            concepts=0, mappings=3)]})

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=1, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=10)
    def test_unnamed_mapping_naming_its_target_by_code_keeps_it(self):
        concepts = [self.concept(code) for code in 'ABC']
        pairs = (('A', 'B'), ('B', 'C'), ('A', 'C'))
        self.run_import([*concepts, *(self.mapping(f'M{index}', *pair) for index, pair in enumerate(pairs)),
                         self.version('v1')])
        lines = []
        for from_concept, to_concept in pairs:
            line = self.unnamed_mapping(from_concept, to_concept)
            line.pop('to_concept_url')
            lines.append({**line, 'to_concept_code': to_concept})

        importer = self.run_import([*concepts, *lines, self.version('v2')])

        self.assertEqual(importer.json_result['dropped'], {'concepts': 0, 'mappings': 0})

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=1, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=10)
    def test_unnamed_mapping_naming_its_from_code_keeps_it(self):
        concepts = [self.concept(code) for code in 'ABC']
        pairs = (('A', 'B'), ('B', 'C'), ('A', 'C'))
        self.run_import([*concepts, *(self.mapping(f'M{index}', *pair) for index, pair in enumerate(pairs)),
                         self.version('v1')])
        lines = []
        for from_concept, to_concept in pairs:
            line = self.unnamed_mapping(from_concept, to_concept)
            line.pop('to_concept_url')
            lines.append({**line, 'from_concept_code': from_concept, 'to_concept_code': to_concept})

        importer = self.run_import([*concepts, *lines, self.version('v2')])

        self.assertEqual(importer.json_result['dropped'], {'concepts': 0, 'mappings': 0})
        self.assertEqual(Mapping.objects.filter(parent__mnemonic='LOINC', id=F('versioned_object_id')).count(), 3)

    def test_seeding_needs_update_if_exists(self):
        self.run_import([self.concept('A'), self.version('v1')])
        content = '\n'.join(json.dumps(line) for line in [self.source_line, self.concept('A'), self.version('v2')])

        with self.assertRaises(DjangoValidationError) as ex:
            BulkImportInline(content, 'ocladmin', False, isolated_version=True)

        self.assertEqual(ex.exception.message_dict, {'__all__': [SEED_FROM_IMPORT_NEEDS_UPDATE]})

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=1, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=10)
    def test_unnamed_mappings_choose_in_file_order(self):
        concepts = [self.concept(code) for code in 'ABC']
        pairs = (('A', 'B'), ('B', 'C'))
        self.run_import([*concepts, *(
            line for index, pair in enumerate(pairs) for line in (
                self.mapping(f'O{index}', *pair), {**self.mapping(f'N{index}', *pair), 'retired': True})),
            self.version('v1')])
        retired_lines = [{**self.unnamed_mapping(*pair), 'retired': True} for pair in pairs for _ in range(2)]

        importer = self.run_import([*concepts, *retired_lines, self.version('v2')])

        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(importer.json_result['dropped'], {'concepts': 0, 'mappings': 0})

    def test_largest_dropped_id_counts_even_past_integer_range(self):
        self.run_import([self.concept('A'), self.concept('B'), self.mapping('1', 'A', 'B'),
                         self.mapping('3000000000', 'B', 'A'), self.version('v1')])
        self.run_import([self.concept('A'), self.concept('B'), self.mapping('1', 'A', 'B'), self.version('v2')])

        self.assertEqual(Source.objects.get(mnemonic='LOINC', version='HEAD').get_max_mapping_mnemonic(), 3000000000)

    def test_older_concept_version_indexes_its_releases_mappings(self):
        def get_codes(row):
            fields = MappedCodes([row]).get_fields(row)
            return fields['same_as_map_codes'], [(
                list(Source.objects.filter(id__in=entry['source_version_id']).values_list('version', flat=True)),
                entry['same_as_map_codes']) for entry in fields['release_map_codes']]

        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        self.run_import([self.concept('A', names=[{'name': 'A edited', 'locale': 'en', 'locale_preferred': True}]),
                         self.concept('B'), self.mapping('M', 'A', 'B'), self.version('v2')])
        v1_row = Source.objects.get(mnemonic='LOINC', version='v1').concepts.get(mnemonic='A')
        self.assertFalse(v1_row.is_latest_version)
        self.assertEqual(get_codes(v1_row), ([], []))

        self.run_import([self.concept('A', names=[{'name': 'A edited', 'locale': 'en', 'locale_preferred': True}]),
                         self.concept('B'), self.version('v3')])

        self.assertEqual(get_codes(v1_row), ([], []))
        v2_row = Source.objects.get(mnemonic='LOINC', version='v2').concepts.get(mnemonic='A')
        self.assertEqual(  # HEAD and v3 share v2's row, without the mapping v3 dropped
            get_codes(v2_row), ([], [(['v2'], ['B'])]) if v2_row.is_latest_version else (['B'], []))

    def test_new_ids_skip_those_of_dropped_codes(self):
        self.run_import([self.concept('A'), self.concept('B'), self.mapping('1', 'A', 'B'), self.mapping('2', 'B', 'A'),
                         self.version('v1')])
        self.run_import([self.concept('A'), self.concept('B'), self.mapping('1', 'A', 'B'), self.version('v2')])

        self.run_import([self.unnamed_mapping('A', 'A')], isolated_version=False)

        new = Mapping.objects.get(parent__mnemonic='LOINC', id=F('versioned_object_id'), from_concept__mnemonic='A',
                                  to_concept__mnemonic='A')
        self.assertNotIn(new.mnemonic, ('1', '2'))

    def test_restoring_a_dropped_code_moves_heads_last_update(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        self.run_import([self.concept('A'), self.version('v2')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        last_update = head.last_child_update

        self.run_import([self.concept('B')], isolated_version=False)

        self.assertEqual(self.head_concepts(), {'A', 'B'})
        self.assertGreater(Source.objects.get(id=head.id).last_child_update, last_update)

    def test_list_valued_metadata_must_be_lists(self):
        self.run_import([self.concept('A'), self.version('v1')])

        for field in ('properties', 'filters', 'match_algorithms'):
            with self.assertRaises(DjangoValidationError) as ex:
                self.run_import([self.concept('A'), self.version('v2', **{field: 5})])
            self.assertEqual(ex.exception.message_dict, {field: [f'{field} must be a list.']})

    def test_hierarchy_repair_ignores_a_parent_version_that_does_not_exist(self):
        from core.common.tasks import make_hierarchy
        self.run_import([self.concept('P'), self.concept('C'), self.version('v1')])
        child_version = Concept.objects.get(mnemonic='C', is_latest_version=True)

        make_hierarchy({'/orgs/Regen/sources/LOINC/concepts/P/999999/': [child_version.uri]})

        self.assertFalse(HierarchicalConcepts.objects.filter(child__mnemonic='C').exists())

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=1, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=1)
    def test_numeric_ids_match_their_stored_codes(self):
        self.run_import([self.concept('A'), self.concept('B'), self.mapping('3', 'A', 'B'), self.version('v1')])

        importer = self.run_import([self.concept('A'), self.concept('B'), {**self.mapping('3', 'A', 'B'), 'id': 3},
                                    self.version('v2')])

        self.assertEqual(importer.json_result['dropped'], {'concepts': 0, 'mappings': 0})

    def test_delete_lines_are_refused(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])

        with self.assertRaises(DjangoValidationError) as ex:
            self.run_import([self.concept('A'), {**self.concept('B'), '__action': 'DELETE'}, self.version('v2')])

        self.assertEqual(ex.exception.message_dict, {'__all__': [ISOLATED_VERSION_DELETE_LINE]})
        self.assertEqual(self.head_concepts(), {'A', 'B'})

    def test_malformed_display_metadata_is_refused(self):
        self.run_import([self.concept('A'), self.version('v1')])

        for meta in ({'display': {'concept_filter_order': 1}}, {'display': 'x'}, ['x']):
            with self.assertRaises(DjangoValidationError) as ex:
                self.run_import([self.concept('A'), self.version('v2', meta=meta)])
            self.assertEqual(ex.exception.message_dict, {'meta': [ISOLATED_VERSION_META_INVALID]})
        self.run_import([self.concept('A'), self.version('v2', meta={'display': {'concept_filter_order': ['x']}})])
        self.assertEqual(Source.objects.get(mnemonic='LOINC', version='HEAD').concept_filter_order, ['x'])

    def test_dropped_codes_leave_heads_queries_and_bump_its_last_update(self):
        self.run_import([self.concept('A'), self.concept('B'), self.mapping('M1', 'A', 'B'), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        last_update = head.last_child_update

        self.run_import([self.concept('A'), self.version('v2')])

        head.refresh_from_db()
        self.assertEqual(set(head.get_concepts_queryset().values_list('mnemonic', flat=True)), {'A'})
        self.assertFalse(head.get_mappings_queryset().exists())
        self.assertGreater(head.last_child_update, last_update)

    def test_hierarchy_repair_links_a_child_version_url(self):
        from core.common.tasks import make_hierarchy
        self.run_import([self.concept('P'), self.concept('C'), self.version('v1')])
        child_version = Concept.objects.get(mnemonic='C', is_latest_version=True)

        make_hierarchy({'/orgs/Regen/sources/LOINC/concepts/P/': [child_version.uri]})

        parent_latest = Concept.objects.get(mnemonic='P', is_latest_version=True)
        self.assertTrue(HierarchicalConcepts.objects.filter(child=child_version, parent=parent_latest).exists())

    def test_archive_preflight_reads_each_line_whole(self):
        importer = Importer('task-id', '/tmp/x.zip', 'ocladmin', 'Organization', 'Regen', isolated_version=True)
        content = '\n'.join(json.dumps(line) for line in [
            self.concept('A', extras={'nested': {'x': 1}}), {**self.concept('B'), '__action': 'DELETE'},
            self.version('v1', filters=['status'])])
        importer.categorize_resources(
            io.BytesIO(content.encode()), 'path', 'file.json', ['Concept', 'Source Version'], {})

        self.assertEqual(importer.version_lines[0]['filters'], ['status'])
        self.assertEqual([line['__action'] for line in importer.content_lines], [None, 'DELETE'])

    @override_settings(SEED_FROM_IMPORT_LARGE_DROP_MIN=2, SEED_FROM_IMPORT_LARGE_DROP_PERCENT=50)
    def test_small_drop_needs_no_confirmation(self):
        self.run_import([self.concept(code) for code in 'ABCDE'] + [self.version('v1')])

        importer = self.run_import([self.concept(code) for code in 'ABC'] + [self.version('v2')])

        self.assertEqual(len(importer.failed), 0)
        self.assertEqual(self.head_concepts(), {'A', 'B', 'C'})

    @patch('core.importers.models.post_import_update_resource_counts', Mock())
    def test_parallel_commits_the_source_version_after_lines_grouped_before_it(self):
        from collections import deque
        content = '\n'.join(json.dumps(line) for line in [self.source_line, self.concept('A'), self.version('v1')])
        runner = BulkImportParallelRunner(content, 'ocladmin', True, None, 'task-id', isolated_version=True)
        collection_version = {'type': 'Collection Version', 'id': 'v1', 'collection': 'C', 'owner': 'Regen'}
        runner.parts = deque([[collection_version, self.version('v1')]])
        calls = []
        commit = Mock(side_effect=lambda line: calls.append(('commit', line)))
        with patch.object(runner, 'queue_tasks', side_effect=lambda part, _: calls.append(('queue', part))), \
                patch.object(runner, 'wait_till_tasks_alive'), patch.object(runner, 'commit_isolated_version', commit):
            runner.run()

        self.assertEqual(calls, [('queue', [collection_version]), ('commit', self.version('v1'))])

    def test_commit_rolls_back_the_hierarchy_with_the_version(self):
        self.run_import([
            self.concept('P1'), self.concept('P2'), self.concept('C', parents=['P1']), self.version('v1')])
        version_line = self.version('v2')
        version_line.pop('type')
        prefix = '/orgs/Regen/sources/LOINC/concepts/'

        def commit():
            with self.captureOnCommitCallbacks(execute=True):
                return IsolatedVersionCommit(
                    version_line, UserProfile.objects.get(username='ocladmin'),
                    hierarchy_map={f'{prefix}C/': [f'{prefix}P2/'], f'{prefix}P1/': [], f'{prefix}P2/': []},
                    seen_concept_ids=Concept.objects.filter(
                        mnemonic__in=['P1', 'P2', 'C'], id=F('versioned_object_id')).values_list('id', flat=True)
                ).run()

        with patch('core.sources.models.Source.persist_new_version', return_value={'version': ['Not saved']}):
            self.assertEqual(commit(), {'version': ['Not saved']})
        self.assertEqual(self.head_parents('C'), {'P1'})

        self.assertEqual(commit(), CREATED)
        self.assertEqual(self.head_parents('C'), {'P2'})

    def test_seeded_from_records_the_import_task_and_survives_a_later_head_version(self):
        self.run_import([self.concept('A'), self.version('v1')], self_task_id='import-task-id')
        self.run_import([self.concept('B'), self.version('v2', versioning_mode='isolated')], False)

        self.assertEqual(
            Source.objects.get(mnemonic='LOINC', version='v1').seeded_from,
            {'type': 'import', 'task': 'import-task-id'})
        self.assertEqual(Source.objects.get(mnemonic='LOINC', version='v2').seeded_from, LOINC_HEAD_SEED)
        self.assertEqual(
            Source.objects.get(mnemonic='LOINC', version='HEAD').seeded_from,
            {'type': 'repo_version', 'url': '/orgs/Regen/sources/LOINC/v1/'})
        self.assertEqual(self.members('v2'), {'A', 'B'})

    def test_plain_version_importer_ignores_versioning_mode(self):
        self.run_import([self.concept('A'), self.version('v1')])
        version_line = self.version('v2', versioning_mode='isolated')
        version_line.pop('type')

        result = SourceVersionImporter(version_line, UserProfile.objects.get(username='ocladmin')).run()

        self.assertEqual(result, CREATED)
        self.assertEqual(Source.objects.get(mnemonic='LOINC', version='v2').seeded_from, LOINC_HEAD_SEED)

    def test_commit_needs_edit_access_to_head(self):
        self.run_import([self.concept('A'), self.concept('B'), self.version('v1')])
        version_line = self.version('v2')
        version_line.pop('type')

        result = IsolatedVersionCommit(
            version_line, UserProfileFactory(), seen_concept_ids=[
                Concept.objects.get(mnemonic='B', id=F('versioned_object_id')).id]).run()

        self.assertEqual(result, PERMISSION_DENIED)
        self.assertEqual(self.head_concepts(), {'A', 'B'})

    def test_isolated_version_merges_metadata_into_head(self):
        self.run_import([self.concept('A'), self.version('v1')])
        head = Source.objects.get(mnemonic='LOINC', version='HEAD')
        head.website = 'https://loinc.org'
        head.publisher = 'Old'
        head.save()

        self.run_import([self.concept('A'), self.version('v2', publisher='Regenstrief', description='2.82')])

        head.refresh_from_db()
        version = Source.objects.get(mnemonic='LOINC', version='v2')
        self.assertEqual(head.publisher, 'Regenstrief')
        self.assertEqual(head.description, '2.82')
        self.assertEqual(head.website, 'https://loinc.org')
        self.assertEqual(version.publisher, 'Regenstrief')
        self.assertEqual(version.website, 'https://loinc.org')
        self.assertEqual(head.name, 'LOINC')


@patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
@patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
@patch('core.importers.models.index_concepts_mapped_codes', Mock())
@patch('core.importers.models.batch_index_resources', Mock(__name__='batch_index_resources'))
class IsolatedVersionAPITest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.token = UserProfile.objects.get(username='ocladmin').get_token()
        OrganizationFactory(mnemonic='Regen')

    def run_import(self, lines):
        with self.captureOnCommitCallbacks(execute=True):
            BulkImportInline(
                '\n'.join(json.dumps(line) for line in [
                    {'type': 'Source', 'id': 'LOINC', 'name': 'LOINC', 'owner_type': 'Organization', 'owner': 'Regen',
                     'default_locale': 'en', 'supported_locales': 'en'}, *lines]),
                'ocladmin', True, isolated_version=True).run()

    def test_version_hierarchy_endpoints(self):
        concept = IsolatedVersionImportTest.concept
        version = IsolatedVersionImportTest.version
        self.run_import([concept('P1'), concept('P2'), concept('C', parents=['P1']), version('v1')])
        self.run_import([concept('P1'), concept('P2'), concept('C', parents=['P2']), version('v2')])

        for repo_version, parent in (('v1', 'P1'), ('v2', 'P2')):
            response = self.client.get(
                f'/orgs/Regen/sources/LOINC/{repo_version}/concepts/C/parents/',
                HTTP_AUTHORIZATION='Token ' + self.token)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([item['id'] for item in response.data], [parent])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/v2/concepts/P1/children/', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/concepts/C/parents/', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual([item['id'] for item in response.data], ['P2'])

    def test_version_create_records_head_as_its_seed(self):
        self.run_import([IsolatedVersionImportTest.concept('A'), IsolatedVersionImportTest.version('v1')])
        response = self.client.post(
            '/orgs/Regen/sources/LOINC/versions/',
            {'id': 'v2', 'description': 'v2', 'seeded_from': {'type': 'import', 'task': 'other'}},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['seeded_from'], LOINC_HEAD_SEED)
        self.assertNotIn('versioning_mode', response.data)
        response = self.client.get('/orgs/Regen/sources/LOINC/', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(
            response.data['seeded_from'], {'type': 'repo_version', 'url': '/orgs/Regen/sources/LOINC/v1/'})

    @patch('core.importers.views.queue_bulk_import')
    def test_import_passes_seed_from_import(self, queue_bulk_import_mock):
        queue_bulk_import_mock.return_value = Task.new(queue='default', username='ocladmin', name='bulk_import')
        response = self.client.post(
            '/importers/bulk-import/?update_if_exists=true&seed_from_import=true', {'data': '{"type": "Concept"}'},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 202)
        self.assertTrue(queue_bulk_import_mock.call_args.kwargs['isolated_version'])

        response = self.client.post(
            '/importers/bulk-import/?isolated_version=true', {'data': '{"type": "Concept"}'},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 202)
        self.assertFalse(queue_bulk_import_mock.call_args.kwargs['isolated_version'])

        response = self.client.post(
            '/importers/bulk-import/?seed_from_import=maybe', {'data': '{"type": "Concept"}'},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 400)

        response = self.client.post(
            '/importers/bulk-import/?seed_from_import=true', {'data': '{}', 'import_type': 'npm'},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 400)

    @patch('core.common.tasks.bulk_import')
    def test_deprecated_upload_rejects_seed_from_import(self, bulk_import_mock):
        response = self.client.post(
            '/importers/bulk-import/upload/?seed_from_import=true',
            {'file': SimpleUploadedFile('file.json', b'{"type": "Concept"}', 'application/json')},
            HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': 'seed_from_import is not supported by this endpoint.'})
        bulk_import_mock.apply_async.assert_not_called()

    def test_hierarchy_endpoints_follow_each_version(self):
        concept = IsolatedVersionImportTest.concept
        version = IsolatedVersionImportTest.version
        self.run_import([concept('P'), concept('A', parents=['P']), concept('B', parents=['P']), version('v1')])
        self.run_import([concept('P'), concept('A', parents=['P']), version('v2')])

        def get_ids(url):
            response = self.client.get(url, HTTP_AUTHORIZATION='Token ' + self.token)
            self.assertEqual(response.status_code, 200)
            return sorted(item['id'] for item in response.data)

        self.assertEqual(get_ids('/orgs/Regen/sources/LOINC/v1/concepts/P/children/'), ['A', 'B'])
        self.assertEqual(get_ids('/orgs/Regen/sources/LOINC/v2/concepts/P/children/'), ['A'])
        self.assertEqual(get_ids('/orgs/Regen/sources/LOINC/concepts/P/children/'), ['A'])
        self.assertEqual(get_ids('/orgs/Regen/sources/LOINC/v1/concepts/B/parents/'), ['P'])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/v1/concepts/P/?includeChildConceptURLs=true',
            HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(
            sorted(response.data['child_concept_urls']),
            ['/orgs/Regen/sources/LOINC/concepts/A/', '/orgs/Regen/sources/LOINC/concepts/B/'])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/concepts/B/', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 404)

    def test_version_detail_keeps_parents_dropped_from_head(self):
        concept = IsolatedVersionImportTest.concept
        version = IsolatedVersionImportTest.version
        self.run_import([concept('P'), concept('C', parents=['P']), version('v1')])
        self.run_import([concept('C'), version('v2')])

        response = self.client.get(
            '/orgs/Regen/sources/LOINC/v1/concepts/C/?includeParentConceptURLs=true',
            HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['parent_concept_urls'], ['/orgs/Regen/sources/LOINC/concepts/P/'])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/concepts/C/?includeParentConceptURLs=true',
            HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.data['parent_concept_urls'], [])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/concepts/P/', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.status_code, 404)

    def test_nested_hierarchy_fields_follow_the_version(self):
        concept = IsolatedVersionImportTest.concept
        version = IsolatedVersionImportTest.version
        self.run_import([concept('P'), concept('X', parents=['P']), concept('B', parents=['X']), version('v1')])
        self.run_import([concept('P'), concept('X', parents=['P']), version('v2')])

        def get_child(repo_version):
            response = self.client.get(
                f'/orgs/Regen/sources/LOINC/{repo_version}/concepts/P/children/?includeChildConcepts=true',
                HTTP_AUTHORIZATION='Token ' + self.token)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([item['id'] for item in response.data], ['X'])
            return response.data[0]

        self.assertEqual(get_child('v1')['children'], ['/orgs/Regen/sources/LOINC/concepts/B/'])
        self.assertTrue(get_child('v1')['has_children'])
        self.assertEqual([item['id'] for item in get_child('v1')['child_concepts']], ['B'])
        self.assertEqual(get_child('v2')['children'], [])
        self.assertFalse(get_child('v2')['has_children'])
        self.assertEqual(get_child('v2')['child_concepts'], [])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/v2/concepts/P/children/?includeChildConceptURLs=true',
            HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.data[0]['child_concept_urls'], [])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/v1/concepts/B/parents/?includeParentConcepts=true',
            HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.data[0]['parents'], ['/orgs/Regen/sources/LOINC/concepts/P/'])

    def test_dropped_mappings_leave_head_and_newer_versions_concepts(self):
        concept = IsolatedVersionImportTest.concept
        version = IsolatedVersionImportTest.version
        self.run_import([concept('A'), concept('B'), IsolatedVersionImportTest.mapping('M1', 'A', 'B'), version('v1')])
        self.run_import([concept('A'), concept('B'), version('v2')])

        def get_mapping_ids(url):
            response = self.client.get(url, HTTP_AUTHORIZATION='Token ' + self.token)
            self.assertEqual(response.status_code, 200)
            return [item['id'] for item in response.data]

        self.assertEqual(get_mapping_ids('/orgs/Regen/sources/LOINC/concepts/A/mappings/'), [])
        self.assertEqual(get_mapping_ids('/orgs/Regen/sources/LOINC/v2/concepts/A/mappings/'), [])
        self.assertEqual(get_mapping_ids('/orgs/Regen/sources/LOINC/v1/concepts/A/mappings/'), ['M1'])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/concepts/A/?includeMappings=true', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(response.data['mappings'], [])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/v1/concepts/A/?includeMappings=true', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual([item['id'] for item in response.data['mappings']], ['M1'])

        response = self.client.get(
            '/orgs/Regen/sources/LOINC/v1/concepts/A/?includeMappings=true&mappingBrief=true',
            HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual(
            [item['url'] for item in response.data['mappings']], ['/orgs/Regen/sources/LOINC/mappings/M1/'])
        response = self.client.get(
            '/orgs/Regen/sources/LOINC/v1/concepts/?includeMappings=true', HTTP_AUTHORIZATION='Token ' + self.token)
        self.assertEqual({item['id']: [mapping['id'] for mapping in item['mappings']] for item in response.data},
                         {'A': ['M1'], 'B': []})

        Source.objects.get(mnemonic='LOINC', version='v1').mappings.update(is_active=False)  # an admin soft-delete
        self.assertEqual(get_mapping_ids('/orgs/Regen/sources/LOINC/v1/concepts/A/mappings/'), [])

    def test_latest_that_is_head_embeds_each_mapping_once(self):
        concept = IsolatedVersionImportTest.concept
        BulkImportInline('\n'.join(json.dumps(line) for line in [
            {'type': 'Source', 'id': 'LOINC', 'name': 'LOINC', 'owner_type': 'Organization', 'owner': 'Regen',
             'default_locale': 'en', 'supported_locales': 'en'}, concept('A'), concept('B'),
            IsolatedVersionImportTest.mapping('M1', 'A', 'B')]), 'ocladmin', True).run()
        Source.objects.filter(mnemonic='LOINC', version='HEAD').update(released=True)

        response = self.client.get(
            '/orgs/Regen/sources/LOINC/latest/concepts/A/?includeMappings=true',
            HTTP_AUTHORIZATION='Token ' + self.token)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.data['mappings']], ['M1'])

    def test_seed_from_import_refuses_create_only(self):
        response = self.client.post(
            '/importers/bulk-import/?seed_from_import=true&update_if_exists=false', {'data': '{"type": "Concept"}'},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'exception': SEED_FROM_IMPORT_NEEDS_UPDATE})


@patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
@patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
@patch('core.importers.models.index_concepts_mapped_codes', Mock())
@patch('core.importers.models.batch_index_resources', Mock(__name__='batch_index_resources'))
class IsolatedVersionZipImportTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        OrganizationFactory(mnemonic='Regen')
        BulkImportInline(json.dumps({
            'type': 'Source', 'id': 'LOINC', 'name': 'LOINC', 'owner_type': 'Organization', 'owner': 'Regen',
            'default_locale': 'en', 'supported_locales': 'en'}), 'ocladmin', True).run()

    def import_zip(self, concepts, mappings, version):
        concept = IsolatedVersionImportTest.concept
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, 'loinc.zip')
        with ZipFile(path, 'w') as package:
            package.writestr('concepts.json', '\n'.join(json.dumps(concept(*args)) for args in concepts))
            package.writestr('mappings.json', '\n'.join(
                json.dumps(IsolatedVersionImportTest.mapping(*args)) for args in mappings))
            package.writestr('version.json', json.dumps(IsolatedVersionImportTest.version(version)))
        results = []
        for resource_type, filepath, count in (
                ('Concept', 'concepts.json', len(concepts)), ('Mapping', 'mappings.json', len(mappings))):
            if count:
                results += ImporterSubtask(
                    path, 'ocladmin', 'Organization', 'Regen', resource_type,
                    [{'filepath': filepath, 'start_index': 0, 'end_index': count}], False, True).run()
        with patch.object(ImporterSubtask, 'iter_previous_results', return_value=[results]), \
                self.captureOnCommitCallbacks(execute=True):
            return ImporterSubtask(
                path, 'ocladmin', 'Organization', 'Regen', 'Source Version',
                [{'filepath': 'version.json', 'start_index': 0, 'end_index': 1}], False, True, True,
                import_task_id='zip-task-id').run()

    def test_isolated_version_zip_import(self):
        self.assertEqual(
            self.import_zip([('A',), ('B',)], [('M1', 'A', 'B')], 'v1'),
            [CREATED, {'dropped': {'concepts': 0, 'mappings': 0}}])
        self.assertEqual(
            self.import_zip([('B',), ('C', ['B'])], [], 'v2'), [CREATED, {'dropped': {'concepts': 1, 'mappings': 1}}])

        self.assertEqual(IsolatedVersionImportTest.members('v1'), {'A', 'B'})
        self.assertEqual(IsolatedVersionImportTest.members('v2'), {'B', 'C'})
        self.assertEqual(Source.objects.get(mnemonic='LOINC', version='v2').mappings.count(), 0)
        self.assertEqual(
            Source.objects.get(mnemonic='LOINC', version='v2').seeded_from, {'type': 'import', 'task': 'zip-task-id'})
        self.assertEqual(
            Concept.objects.get(mnemonic='C', id=F('versioned_object_id')).parent_concept_urls,
            ['/orgs/Regen/sources/LOINC/concepts/B/'])

    def test_isolated_version_zip_import_skips_version_when_content_fails(self):
        self.import_zip([('A',), ('B',)], [], 'v1')
        with patch.object(ImporterSubtask, 'iter_previous_results', return_value=[[CREATED], ['Failed to import']]):
            result = ImporterSubtask(
                '/dev/null', 'ocladmin', 'Organization', 'Regen', 'Source Version', [], False, True, True
            ).commit_isolated_version(IsolatedVersionImportTest.version('v2'))
        self.assertEqual(result, {'__all__': [ISOLATED_VERSION_CONTENT_FAILED]})

    def test_zip_import_with_numeric_extras(self):
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, 'loinc.zip')
        with ZipFile(path, 'w') as package:
            package.writestr('concepts.json', '\n'.join(
                json.dumps(IsolatedVersionImportTest.concept(mnemonic, extras={'rank': 1.5, 'order': 2}))
                for mnemonic in ('N1', 'N2', 'N3')))
        results = []
        for start_index, end_index in ((0, 1), (1, 3)):
            results += [result for result in ImporterSubtask(  # a seed's, which ends with what it saw
                path, 'ocladmin', 'Organization', 'Regen', 'Concept',
                [{'filepath': 'concepts.json', 'start_index': start_index, 'end_index': end_index}], False, True
            ).run() if not isinstance(result, dict)]

        self.assertEqual(results, [CREATED, CREATED, CREATED])
        self.assertEqual(
            Concept.objects.get(mnemonic='N3', id=F('versioned_object_id')).extras, {'rank': 1.5, 'order': 2})

    def test_import_summary_round_trips_with_or_without_drop_counts(self):
        for dropped in (None, {'concepts': 1, 'mappings': 0}):
            summary = ImportTaskSummary(dropped=dropped)
            self.assertEqual(ImportTaskSummary(**json.loads(summary.model_dump_json())).dropped, dropped)

    def test_categorize_resources_keeps_only_source_version_lines(self):
        importer = Importer('task-id', '/tmp/loinc.zip', 'ocladmin', 'Organization', 'Regen', isolated_version=True)
        resources = {}
        lines = [
            {'type': 'Source', 'id': 'LOINC', 'name': 'LOINC', 'extras': {'type': 'x'}},
            {**IsolatedVersionImportTest.version('v1'), 'name': 'v1', 'extras': {'a': [1]}},
        ]
        importer.categorize_resources(
            io.BytesIO('\n'.join(json.dumps(line) for line in lines).encode()),
            '/tmp/loinc.zip', 'lines.json', ['Source', 'Source Version'], resources)

        self.assertEqual(importer.version_lines, [{
            **IsolatedVersionImportTest.version('v1'), 'name': 'v1', 'extras': {'a': [1]}}])
        self.assertEqual(
            importer.validate_versioning(resources, ['Source', 'Source Version', 'Concept', 'Mapping']),
            ['Source', 'Concept', 'Mapping', 'Source Version'])

    def test_validate_versioning_rejects_before_content_imports(self):
        self.import_zip([('A',)], [], 'v1')
        resources = {'Source Version': {'/tmp/loinc.zip/version.json': 1}}
        for line, isolated_version, errors in (
                (IsolatedVersionImportTest.version('v1'), True, {'__all__': [ISOLATED_VERSION_EXISTS]}),
        ):
            importer = Importer(
                'task-id', '/tmp/loinc.zip', 'ocladmin', 'Organization', 'Regen', isolated_version=isolated_version)
            importer.version_lines = [line]
            with self.assertRaises(ValidationError) as context:
                importer.validate_versioning(resources, ['Source Version', 'Concept', 'Mapping'])
            self.assertEqual(context.exception.detail, errors)

    @patch('core.importers.importer.bulk_import_queue')
    @patch('core.importers.importer.bulk_import_subtask')
    def test_version_subtask_gets_the_import_task_id(self, subtask_mock, _):
        importer = Importer('zip-task-id', '/tmp/loinc.zip', 'ocladmin', 'Organization', 'Regen', isolated_version=True)
        task = {'path': '/tmp/loinc.zip', 'username': 'ocladmin', 'owner_type': 'Organization', 'owner': 'Regen',
                'files': []}

        _, subtask_ids = importer.schedule_tasks([
            [{**task, 'resource_type': 'Concept'}], [{**task, 'resource_type': 'Source Version'}]])

        (concept_args, concept_kwargs), (version_args, version_kwargs) = [
            (call_.args, call_.kwargs) for call_ in subtask_mock.si.call_args_list]
        self.assertEqual((concept_args[-2:], concept_kwargs), ((True, False), {'import_task_id': 'zip-task-id'}))
        self.assertEqual((version_args[-4:], version_kwargs), ((True, True, [subtask_ids[0]], 'zip-task-id'), {}))

    def test_isolated_version_resource_types(self):
        self.assertEqual(
            Importer.get_isolated_version_resource_types(
                ['Source', 'Source Version', 'Concept', 'Mapping', 'Reference']),
            ['Source', 'Concept', 'Mapping', 'Source Version', 'Reference'])



class RowLockOrderMixin:
    """
    An import's index flags and a version comparison's checksum repair update the same HEAD rows at once. Each must
    lock its rows in id order, whatever order the scan reads them in, or the two can deadlock.
    """
    def setUp(self):
        super().setUp()
        source = OrganizationSourceFactory()
        self.low, self.high = ConceptFactory(parent=source), ConceptFactory(parent=source)
        # updated last, the low id's row now comes after the high one in a scan in table order
        for concept in (self.high, self.low):
            Concept.objects.filter(id=concept.id).update(_index=False, checksums={})

    def assert_waits_on_the_low_row_holding_no_other(self, write):
        errors = []

        def run():
            try:
                with connection.cursor() as cursor:
                    cursor.execute('SET enable_indexscan = off; SET enable_bitmapscan = off')
                write()
            except Exception as ex:  # pylint: disable=broad-except
                errors.append(ex)
            finally:
                connection.close()

        writer = threading.Thread(target=run)
        with transaction.atomic():
            Concept.objects.select_for_update().get(id=self.low.id)
            writer.start()
            self.wait_for_a_lock_wait(writer, errors)
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute('SELECT id FROM concepts WHERE id = %s FOR UPDATE NOWAIT', [self.high.id])
                high_was_free = True
            except OperationalError:
                high_was_free = False
        writer.join(10)
        self.assertTrue(high_was_free, 'the writer locked the higher id before the lower one')
        self.assertEqual(errors, [])

    @staticmethod
    def wait_for_a_lock_wait(writer, errors):
        deadline = time.monotonic() + 10
        with connection.cursor() as cursor:
            while time.monotonic() < deadline and writer.is_alive():
                cursor.execute('SELECT count(*) FROM pg_locks WHERE NOT granted')  # live, unlike pg_stat_activity
                if cursor.fetchone()[0]:
                    return
                time.sleep(0.05)
        raise AssertionError(f'the writer never waited on a lock: {errors}')


class ImportIndexFlagsRowLockOrderTest(RowLockOrderMixin, OCLAPITransactionTestCase):
    def test_import_index_flags_lock_rows_in_id_order(self):
        indexer = ImportIndexer(False)
        indexer.ids['concept'] = {self.low.id, self.high.id}
        self.assert_waits_on_the_low_row_holding_no_other(indexer.finish)
        self.assertFalse(Concept.objects.filter(id__in=[self.low.id, self.high.id], _index=False).exists())


class ChecksumRepairRowLockOrderTest(RowLockOrderMixin, OCLAPITransactionTestCase):
    def test_checksum_repair_locks_rows_in_id_order(self):
        self.assert_waits_on_the_low_row_holding_no_other(
            lambda: ChecksumDiff._repair_incomplete_checksums(  # pylint: disable=protected-access
                list(Concept.objects.filter(id__in=[self.high.id, self.low.id]))))
        for concept in Concept.objects.filter(id__in=[self.low.id, self.high.id]):
            self.assertTrue(concept.has_all_checksums())
