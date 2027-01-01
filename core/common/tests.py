import datetime
import importlib
import json
import os
import shutil
import sys
import threading
import time
import unittest
import uuid
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import patch, Mock, MagicMock, ANY, PropertyMock
from zipfile import ZipFile

import django
import factory
from celery_once import AlreadyQueued
from colour_runner.django_runner import ColourRunnerMixin
from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.contrib.auth.models import AnonymousUser, Group
from django.core import mail
from django.core.cache.backends.dummy import DummyCache
from django.core.files.base import File
from django.core.management import call_command, CommandError
from django.db import connection, transaction
from django.http import HttpResponse
from django.test import TestCase, override_settings, RequestFactory, tag
from django.test.runner import DiscoverRunner
from django.urls import clear_url_caches, resolve
from django.utils import timezone
from elastic_transport import Transport
from elasticsearch_dsl import Search, connections as es_connections
from mock.mock import call
from pydash import compact
from requests import ConnectTimeout
from requests.auth import HTTPBasicAuth
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase, APITransactionTestCase

from core.capacity import config as capacity_config
from core.capacity.constants import MODE_OFF
from core.collections.models import CollectionReference, Expansion
from core.collections.tests.factories import ExpansionFactory, OrganizationCollectionFactory, \
    UserCollectionFactory
from core.common.cache import RefusingWrites
from core.common.checksums import VersionCompareMixin, ChecksumDiff, COMPARE_RULES, summarize_changelog
from core.common.constants import HEAD, ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW
from core.common.es import ESScript
from core.common.exceptions import BatchIndexingError, DeactivatedAccountLoginRefused
from core.common.models import BaseModel, INDEXING_SETTINGS
from core.common.tasks import delete_s3_objects, bulk_import_parallel_inline, resources_report, calculate_checksums, \
    delete_organization, delete_source, delete_collection, add_references, handle_m2m_changed, handle_pre_delete, \
    populate_indexes, rebuild_indexes, bulk_import_subtask_empty, import_finisher, \
    process_hierarchy_for_new_parent_concept_version, batch_index_resources, index_expansion_concepts, \
    index_expansion_mappings, vacuum_and_analyze_db, resolve_url_registry_entries, expire_old_celery_tasks, \
    source_version_compare, bulk_import_new, bulk_import_subtask, bulk_import_queue, \
    collection_version_compare, expansion_compare, index_concepts_mapped_codes
from core.common.throttling import (
    CoreDayThrottle,
    CoreMinuteThrottle,
    GuestDayThrottle,
    GuestMinuteThrottle,
    MatchCoreDayThrottle,
    MatchCoreMinuteThrottle,
    MatchStandardDayThrottle,
    MatchStandardMinuteThrottle,
    StandardDayThrottle,
    StandardMinuteThrottle,
    ThrottleUtil,
)
from core.common.utils import (
    compact_dict_by_values, to_snake_case, flower_get,
    to_camel_case,
    drop_version, is_versioned_uri, separate_version, to_parent_uri, jsonify_safe, es_get,
    get_resource_class_from_resource_name, flatten_dict, flatten_extras, is_csv_file, is_url_encoded_string,
    to_parent_uri_from_kwargs,
    set_current_user, get_current_user, set_request_url, get_request_url, nested_dict_values, chunks, api_get,
    split_list_by_condition, is_zip_file, get_date_range_label, get_prev_month, from_string_to_date, get_end_of_month,
    get_start_of_month, es_id_in, es_to_pks, id_batches, web_url, get_queue_task_names,
    get_resource_class_from_resource_uri, encode_string,
    to_parent_kwargs_from_uri, reverse_resource, reverse_resource_version, write_export_file, queue_bulk_import,
    get_bulk_import_celery_once_lock_key, generic_sort, get_embeddings, encode_texts, get_lm_model, cap_page_size,
    write_csv_to_s3, write_rows_to_csv, cd_temp, canonical_url_to_url_and_version, split_canonical,
    is_unreadable_canonical)
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.mappings.models import Mapping
from core.mappings.documents import MappingDocument
from core.middlewares.middlewares import RequireAuthenticationMiddleware
from core.orgs.models import Organization
from core.sources.models import Source
from core.users.constants import CORE_USER_GROUP, GUEST_GROUP
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory
from .backends import OCLOIDCAuthenticationBackend
from .exceptions import SSOIdentityMismatchRefused, SSOUnlinkedAccountRefused, SSOUsernameCaseMismatchRefused
from .checksums import Checksum
from .serializers import IdentifierSerializer
from .validators import URIValidator
from ..concepts.serializers import ConceptDetailSerializer
from ..concepts.tests.factories import ConceptFactory, ConceptNameFactory
from ..mappings.serializers import MappingDetailSerializer
from ..mappings.tests.factories import MappingFactory
from ..sources.tests.factories import OrganizationSourceFactory, UserSourceFactory

PREVIEW_GROUP_NAME = 'preview'
TEST_GROUPS_CONFIG_FILE = 'core/capabilities/tests/groups.test.yaml'


class CustomTestRunner(ColourRunnerMixin, DiscoverRunner):
    pass


# Unset: tests index and search ES. 'off': nothing indexes and any ES request fails, so tests not tagged 'es' can run
# in parallel. 'record': nothing indexes and ES requests go through; the classes making them are appended to
# TEST_ES_RECORD_FILE, to find the ones to tag.
TEST_ES = os.environ.get('TEST_ES')
TEST_ES_RECORD_FILE = os.environ.get('TEST_ES_RECORD_FILE', 'es_tests.txt')


def es_test_class():
    """The test class on the call stack, as module.QualName, or None."""
    frame = sys._getframe(1)  # pylint: disable=protected-access
    while frame:
        for name in ('self', 'cls'):
            owner = frame.f_locals.get(name)
            klass = owner if isinstance(owner, type) else type(owner)
            if owner is not None and issubclass(klass, unittest.TestCase):
                return f'{klass.__module__}.{klass.__qualname__}'
        frame = frame.f_back
    return None


def guard_es_requests(record):
    perform_request = Transport.perform_request

    def guarded(transport, method, target, *args, **kwargs):
        test = es_test_class()
        if not record:
            raise AssertionError(
                f"{test or 'This test'} sends {method} {target} to Elasticsearch, which TEST_ES=off forbids: "
                "tag its class @tag('es')")
        with open(TEST_ES_RECORD_FILE, 'a', encoding='utf-8') as file:
            file.write(f'{test}\t{method} {target.split("?")[0]}\n')
        return perform_request(transport, method, target, *args, **kwargs)

    Transport.perform_request = guarded


class SetupTestEnvironment:
    settings.TEST_MODE = True
    settings.ELASTICSEARCH_DSL_AUTOSYNC = True
    settings.ES_SYNC = True
    if TEST_ES in ('off', 'record'):
        settings.ELASTICSEARCH_DSL_AUTOSYNC = False
        settings.ES_SYNC = False
        guard_es_requests(record=TEST_ES == 'record')
    if settings.ENV == 'ci':
        # No redis service available on CI; use a no-op cache so cache reads/writes are harmless no-ops
        # instead of raising connection errors. Its writes are refused at request time, as the deployed cache's are.
        settings.CACHES = {'default': {'BACKEND': 'core.common.tests.RefusingDummyCache'}}
        settings.RERANKER_SCORE_CACHE_SECONDS = 0


class RefusingDummyCache(RefusingWrites, DummyCache):
    """The no-op test cache, with the deployed cache's guard (core.common.cache)"""


class BaseTestCase(SetupTestEnvironment):
    @staticmethod
    def leave_fhir_unlimited():
        """The capacity limit's defaults, as read, with FHIR's lane off: test processes that share a Redis would share
        its slots, and no test's queries include reading them. A test of the limit clears this (clear_cache)."""
        config = capacity_config.get_defaults()
        config['fhir']['mode'] = MODE_OFF
        capacity_config._cache.update(config=config, expires_at=float('inf'))  # pylint: disable=protected-access

    @staticmethod
    def patch_concept_es_mapping_for_ci():
        """
        On a freshly created CI Elasticsearch index, `*_text` fields are plain `text` fields with no
        `.keyword` multi-field, unlike long-lived indexes (local/staging/prod) where this sub-field
        already exists. Facet/filter assertions need it, so patch it in additively for CI test runs
        only, rather than declaring it in the Document mapping itself.
        """
        if settings.ENV != 'ci':
            return
        from elasticsearch_dsl.connections import connections  # pylint: disable=import-outside-toplevel
        connections.get_connection().indices.put_mapping(
            index='concepts',
            body={
                'properties': {
                    field: {'type': 'text', 'fields': {'keyword': {'type': 'keyword'}}}
                    for field in ('concept_class_text', 'datatype_text', 'source_text', 'owner_text')
                }
            }
        )

    @staticmethod
    def create_lookup_concept_classes(user=None, org=None):
        org = org or Organization.objects.get(mnemonic='OCL')
        user = user or UserProfile.objects.get(username='ocladmin')

        classes_source = OrganizationSourceFactory(updated_by=user, organization=org, mnemonic="Classes", version=HEAD)
        datatypes_source = OrganizationSourceFactory(
            updated_by=user, organization=org, mnemonic="Datatypes", version=HEAD
        )
        nametypes_source = OrganizationSourceFactory(
            updated_by=user, organization=org, mnemonic="NameTypes", version=HEAD
        )
        descriptiontypes_source = OrganizationSourceFactory(
            updated_by=user, organization=org, mnemonic="DescriptionTypes", version=HEAD
        )
        maptypes_source = OrganizationSourceFactory(
            updated_by=user, organization=org, mnemonic="MapTypes", version=HEAD
        )
        locales_source = OrganizationSourceFactory(updated_by=user, organization=org, mnemonic="Locales", version=HEAD)

        ConceptFactory(
            version=HEAD, updated_by=user, parent=classes_source, concept_class="Concept Class",
            names=[ConceptNameFactory.build(name="Diagnosis")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=classes_source, concept_class="Concept Class",
            names=[ConceptNameFactory.build(name="Drug")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=classes_source, concept_class="Concept Class",
            names=[ConceptNameFactory.build(name="Test")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=classes_source, concept_class="Concept Class",
            names=[ConceptNameFactory.build(name="Procedure")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=datatypes_source, concept_class="Datatype",
            names=[ConceptNameFactory.build(name="None"), ConceptNameFactory.build(name="N/A")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=datatypes_source, concept_class="Datatype",
            names=[ConceptNameFactory.build(name="Numeric")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=datatypes_source, concept_class="Datatype",
            names=[ConceptNameFactory.build(name="Coded")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=datatypes_source, concept_class="Datatype",
            names=[ConceptNameFactory.build(name="Text")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=nametypes_source, concept_class="NameType",
            names=[ConceptNameFactory.build(name="FULLY_SPECIFIED"), ConceptNameFactory.build(name="Fully Specified")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=nametypes_source, concept_class="NameType",
            names=[ConceptNameFactory.build(name="Short"), ConceptNameFactory.build(name="SHORT")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=nametypes_source, concept_class="NameType",
            names=[ConceptNameFactory.build(name="INDEX_TERM"), ConceptNameFactory.build(name="Index Term")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=nametypes_source, concept_class="NameType",
            names=[ConceptNameFactory.build(name="None")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=descriptiontypes_source, concept_class="DescriptionType",
            names=[ConceptNameFactory.build(name="None")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=descriptiontypes_source, concept_class="DescriptionType",
            names=[ConceptNameFactory.build(name="FULLY_SPECIFIED")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=descriptiontypes_source, concept_class="DescriptionType",
            names=[ConceptNameFactory.build(name="Definition")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=maptypes_source, concept_class="MapType",
            names=[ConceptNameFactory.build(name="SAME-AS"), ConceptNameFactory.build(name="Same As")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=maptypes_source, concept_class="MapType",
            names=[ConceptNameFactory.build(name="Is Subset of")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=maptypes_source, concept_class="MapType",
            names=[ConceptNameFactory.build(name="Different")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=maptypes_source, concept_class="MapType",
            names=[
                ConceptNameFactory.build(name="BROADER-THAN"), ConceptNameFactory.build(name="Broader Than"),
                ConceptNameFactory.build(name="BROADER_THAN")
            ]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=maptypes_source, concept_class="MapType",
            names=[
                ConceptNameFactory.build(name="NARROWER-THAN"), ConceptNameFactory.build(name="Narrower Than"),
                ConceptNameFactory.build(name="NARROWER_THAN")
            ]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=maptypes_source, concept_class="MapType",
            names=[ConceptNameFactory.build(name="Q-AND-A")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=maptypes_source, concept_class="MapType",
            names=[ConceptNameFactory.build(name="More specific than")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=maptypes_source, concept_class="MapType",
            names=[ConceptNameFactory.build(name="Less specific than")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=maptypes_source, concept_class="MapType",
            names=[ConceptNameFactory.build(name="Something Else")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=locales_source, concept_class="Locale",
            names=[ConceptNameFactory.build(name="en")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=locales_source, concept_class="Locale",
            names=[ConceptNameFactory.build(name="es")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=locales_source, concept_class="Locale",
            names=[ConceptNameFactory.build(name="fr")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=locales_source, concept_class="Locale",
            names=[ConceptNameFactory.build(name="tr")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=locales_source, concept_class="Locale",
            names=[ConceptNameFactory.build(name="Abkhazian")]
        )
        ConceptFactory(
            version=HEAD, updated_by=user, parent=locales_source, concept_class="Locale",
            names=[ConceptNameFactory.build(name="English")]
        )


class OCLAPITransactionTestCase(APITransactionTestCase, BaseTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        call_command("loaddata", "core/fixtures/base_entities.yaml", "core/fixtures/ocl_org.yaml")
        call_command("loaddata", "core/fixtures/auth_groups.yaml")
        call_command("loaddata", "core/fixtures/capabilities.yaml")
        call_command("loaddata", "core/fixtures/roles.yaml")
        call_command("loaddata", "core/fixtures/toggles.json")
        call_command("seed_group_capabilities", file=TEST_GROUPS_CONFIG_FILE)
        org = Organization.objects.get(id=1)
        org.members.add(1)

    def setUp(self):
        super().setUp()
        Mapping.reset_map_type_relationships({})  # none, as read: query counts don't hang on an earlier test's read
        self.leave_fhir_unlimited()


class OCLAPITestCase(APITestCase, BaseTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        call_command("loaddata", "core/fixtures/base_entities.yaml", "core/fixtures/ocl_org.yaml")
        call_command("loaddata", "core/fixtures/auth_groups.yaml")
        call_command("loaddata", "core/fixtures/capabilities.yaml")
        call_command("loaddata", "core/fixtures/roles.yaml")
        call_command("loaddata", "core/fixtures/toggles.json")
        call_command("seed_group_capabilities", file=TEST_GROUPS_CONFIG_FILE)
        org = Organization.objects.get(id=1)
        org.members.add(1)

    def setUp(self):
        super().setUp()
        self.maxDiff = None
        set_current_user(lambda self: None)  # an earlier test's request leaves its user on the thread
        Mapping.reset_map_type_relationships({})  # none, as read: query counts don't hang on an earlier test's read
        self.leave_fhir_unlimited()


class OCLTestCase(TestCase, BaseTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        call_command("loaddata", "core/fixtures/base_entities.yaml", "core/fixtures/ocl_org.yaml")
        call_command("loaddata", "core/fixtures/auth_groups.yaml")
        call_command("loaddata", "core/fixtures/capabilities.yaml")
        call_command("loaddata", "core/fixtures/roles.yaml")
        call_command("loaddata", "core/fixtures/toggles.json")
        call_command("seed_group_capabilities", file=TEST_GROUPS_CONFIG_FILE)

    @staticmethod
    def factory_to_params(factory_klass, **kwargs):
        return {
            **factory.build(dict, FACTORY_CLASS=factory_klass),
            **kwargs
        }

    def setUp(self):
        super().setUp()
        self.maxDiff = None
        set_current_user(lambda self: None)  # an earlier test's request leaves its user on the thread
        Mapping.reset_map_type_relationships({})  # none, as read: query counts don't hang on an earlier test's read
        self.leave_fhir_unlimited()


class IdentifierSerializerTest(OCLTestCase):
    def test_deserialize(self):
        data = {'system': '/org/OCL/test',
                'value': '1',
                'type': {
                    'text': 'Accession ID',
                    'coding': [{
                        'system': 'http://hl7.org/fhir/v2/0203',
                        'code': 'ACSN',
                        'display': 'ACSN'
                    }]
                }}
        serializer = IdentifierSerializer(data=data)
        valid = serializer.is_valid()
        self.assertTrue(valid, serializer.errors)
        self.assertDictEqual(serializer.validated_data, OrderedDict([
            ('system', '/org/OCL/test'),
            ('value', '1'),
            ('type', OrderedDict([
                ('text', 'Accession ID'),
                ('coding', [OrderedDict([
                    ('system', 'http://hl7.org/fhir/v2/0203'),
                    ('code', 'ACSN'),
                    ('display', 'ACSN')])])]))]))

    def test_include_ocl_identifier(self):
        rep = {}
        IdentifierSerializer.include_ocl_identifier('/orgs/OCL/test/1', 'org', rep)

        self.assertDictEqual(rep, {'identifier': [
            {'system': 'http://localhost:8000',
             'type': {
                 'coding': [{
                     'code': 'ACSN',
                     'display': 'Accession ID',
                     'system': 'http://hl7.org/fhir/v2/0203'}],
                 'text': 'Accession ID'},
             'value': '/orgs/OCL/test/1/'}]})

    def test_validate_identifier(self):
        IdentifierSerializer.validate_identifier([
            {'system': 'http://localhost:8000',
             'type': {
                 'coding': [{
                     'code': 'ACSN',
                     'display': 'Accession ID',
                     'system': 'http://hl7.org/fhir/v2/0203'}],
                 'text': 'Accession ID'},
             'value': '/orgs/OCL/CodeSystem/1/'}])

    def test_validate_identifier_with_wrong_owner(self):
        with self.assertRaisesRegex(ValidationError, "Owner type='org' is invalid. It must be 'users' or 'orgs'"):
            IdentifierSerializer.validate_identifier([
                {'system': 'http://localhost:8000',
                 'type': {
                     'coding': [{
                         'code': 'ACSN',
                         'display': 'Accession ID',
                         'system': 'http://hl7.org/fhir/v2/0203'}],
                     'text': 'Accession ID'},
                 'value': '/org/OCL/CodeSystem/1/'}])

    def test_validate_identifier_with_wrong_type(self):
        with self.assertRaisesRegex(ValidationError, "Resource type='Code' is invalid. "
                                                     "It must be 'CodeSystem' or 'ValueSet' or 'ConceptMap'"):
            IdentifierSerializer.validate_identifier([
                {'system': 'http://localhost:8000',
                 'type': {
                     'coding': [{
                         'code': 'ACSN',
                         'display': 'Accession ID',
                         'system': 'http://hl7.org/fhir/v2/0203'}],
                     'text': 'Accession ID'},
                 'value': '/orgs/OCL/Code/1/'}])

    def test_convert_ocl_uri_to_fhir_url_renames_only_the_repository_type_segment(self):
        convert = IdentifierSerializer.convert_ocl_uri_to_fhir_url
        for uri, resource_type, expected in (
                ('/orgs/Acme/sources/collections/', 'CodeSystem', '/orgs/Acme/CodeSystem/collections/'),
                ('/orgs/Acme/collections/sources/', 'ValueSet', '/orgs/Acme/ValueSet/sources/'),
                ('/orgs/sources/sources/codes/', 'CodeSystem', '/orgs/sources/CodeSystem/codes/'),
                ('/users/collections/collections/set/v1/', 'ValueSet', '/users/collections/ValueSet/set/'),
                # as before for every other name
                ('/orgs/CIEL/sources/CIEL/', 'CodeSystem', '/orgs/CIEL/CodeSystem/CIEL/'),
                ('/orgs/CIEL/sources/CIEL/v1/concepts/1/', 'ConceptMap', '/orgs/CIEL/ConceptMap/CIEL/'),
                ('/users/jo/collections/vs/', 'ValueSet', '/users/jo/ValueSet/vs/'),
                ('/orgs/CIEL/CodeSystem/CIEL/', 'CodeSystem', '/orgs/CIEL/CodeSystem/CIEL/'),
                ('http://example.org/fhir/CodeSystem/x', 'CodeSystem', 'http://example.org/fhir/CodeSystem/x'),
                (None, 'CodeSystem', None)):
            self.assertEqual(convert(uri, resource_type), expected, uri)
        with self.assertRaisesMessage(ValidationError, 'given: /orgs/CIEL/sources/'):
            convert('/orgs/CIEL/sources/', 'CodeSystem')

    def test_convert_fhir_url_to_ocl_uri_renames_only_the_resource_type_segment(self):
        convert = IdentifierSerializer.convert_fhir_url_to_ocl_uri
        for url, kind, expected in (
                ('/orgs/CIEL/CodeSystem/CIEL/', 'sources', '/orgs/CIEL/sources/CIEL/'),
                ('/users/jo/ValueSet/vs/v1/', 'collections', '/users/jo/collections/vs/v1/'),
                ('/orgs/CIEL/ConceptMap/CIEL', 'sources', '/orgs/CIEL/sources/CIEL'),
                # an owner or a repository with a resource type's name keeps it
                ('/orgs/CodeSystem/ConceptMap/ValueSet/', 'sources', '/orgs/CodeSystem/sources/ValueSet/'),
                ('/orgs/CIEL/sources/CIEL/', 'sources', '/orgs/CIEL/sources/CIEL/'),
                ('http://example.org/fhir/CodeSystem/x', 'sources', 'http://example.org/fhir/CodeSystem/x'),
                (None, 'sources', None)):
            self.assertEqual(convert(url, kind), expected, url)


class ExportUploadFailure(Exception):
    """Raised by a fake storage service so a test can tell an upload failure from any other error"""


def fake_csv_file_for(*_, **__):
    """Stands in for djqscsv.csv_file_for: writes data.csv in the current directory and returns its handle"""
    with open('data.csv', 'w', encoding='utf-8') as csv_file:
        csv_file.write('a,b\n1,2\n')
    return SimpleNamespace(name='data.csv', close=lambda: None)


class UtilsTest(OCLTestCase):
    def test_set_and_get_current_user(self):
        set_current_user(lambda self: 'foo')
        self.assertEqual(get_current_user(), 'foo')

    def test_set_and_get_request_url(self):
        set_request_url(lambda self: 'https://foobar.org/foo')
        self.assertEqual(get_request_url(), 'https://foobar.org/foo')

    def test_compact_dict_by_values(self):
        self.assertEqual(compact_dict_by_values({}), {})
        self.assertEqual(compact_dict_by_values({'foo': None}), {})
        self.assertEqual(compact_dict_by_values({'foo': None, 'bar': None}), {})
        self.assertEqual(compact_dict_by_values({'foo': None, 'bar': 1}), {'bar': 1})
        self.assertEqual(compact_dict_by_values({'foo': 2, 'bar': 1}), {'foo': 2, 'bar': 1})
        self.assertEqual(compact_dict_by_values({'foo': 2, 'bar': ''}), {'foo': 2})

    def test_to_snake_case(self):
        self.assertEqual(to_snake_case(""), "")
        self.assertEqual(to_snake_case("foobar"), "foobar")
        self.assertEqual(to_snake_case("foo_bar"), "foo_bar")
        self.assertEqual(to_snake_case("fooBar"), "foo_bar")

    def test_to_camel_case(self):
        self.assertEqual(to_camel_case(""), "")
        self.assertEqual(to_camel_case("foobar"), "foobar")
        self.assertEqual(to_camel_case("foo_bar"), "fooBar")
        self.assertEqual(to_camel_case("fooBar"), "fooBar")

    @patch('core.common.utils.requests.get')
    def test_flower_get(self, http_get_mock):
        http_get_mock.return_value = 'foo-task-response'

        self.assertEqual(flower_get('some-url'), 'foo-task-response')

        http_get_mock.assert_called_once_with(
            'http://flower:5555/some-url',
            auth=HTTPBasicAuth(settings.FLOWER_USER, settings.FLOWER_PASSWORD)
        )

    @patch('core.common.utils.requests.get')
    def test_api_get(self, http_get_mock):
        user = UserProfileFactory()
        http_get_mock.return_value = Mock(json=Mock(return_value='api-response'))

        self.assertEqual(api_get('/some-url', user), 'api-response')

        http_get_mock.assert_called_once_with(
            'http://localhost:8000/some-url',
            headers={'Authorization': f'Token {user.get_token()}'}
        )

    @patch('core.common.utils.settings')
    @patch('core.common.utils.requests.get')
    def test_es_get(self, http_get_mock, settings_mock):
        settings_mock.ES_USER = 'es-user'
        settings_mock.ES_PASSWORD = 'es-password'
        settings_mock.ES_HOSTS = 'es:9200'
        settings_mock.ES_SCHEME = 'http'
        http_get_mock.return_value = 'dummy-response'

        self.assertEqual(es_get('some-url', timeout=1), 'dummy-response')

        http_get_mock.assert_called_with(
            'http://es:9200/some-url',
            auth=HTTPBasicAuth('es-user', 'es-password'),
            timeout=1
        )

        settings_mock.ES_HOSTS = None
        settings_mock.ES_HOST = 'es'
        settings_mock.ES_PORT = '9201'

        self.assertEqual(es_get('some-url', timeout=1), 'dummy-response')

        http_get_mock.assert_called_with(
            'http://es:9201/some-url',
            auth=HTTPBasicAuth('es-user', 'es-password'),
            timeout=1
        )

    def test_drop_version(self):
        self.assertEqual(drop_version(None), None)
        self.assertEqual(drop_version(''), '')
        self.assertEqual(drop_version('/foo/bar'), '/foo/bar')
        self.assertEqual(drop_version('/users/username/'), '/users/username/')
        # user-source-concept
        self.assertEqual(
            drop_version("/users/user/sources/source/concepts/concept/"),
            "/users/user/sources/source/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/users/user/sources/source/concepts/concept/version/"),
            "/users/user/sources/source/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/users/user/sources/source/concepts/concept/1.23/"),
            "/users/user/sources/source/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/users/user/sources/source/source-version/concepts/concept/1.23/"),
            "/users/user/sources/source/source-version/concepts/concept/"
        )
        # org-source-concept
        self.assertEqual(
            drop_version("/orgs/org/sources/source/concepts/concept/"),
            "/orgs/org/sources/source/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/orgs/org/sources/source/concepts/concept/version/"),
            "/orgs/org/sources/source/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/orgs/org/sources/source/concepts/concept/1.24/"),
            "/orgs/org/sources/source/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/orgs/org/sources/source/source-version/concepts/concept/1.24/"),
            "/orgs/org/sources/source/source-version/concepts/concept/"
        )
        # user-collection-concept
        self.assertEqual(
            drop_version("/users/user/collections/coll/concepts/concept/"),
            "/users/user/collections/coll/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/users/user/collections/coll/concepts/concept/version/"),
            "/users/user/collections/coll/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/users/user/collections/coll/concepts/concept/1.23/"),
            "/users/user/collections/coll/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/users/user/collections/coll/coll-version/concepts/concept/1.23/"),
            "/users/user/collections/coll/coll-version/concepts/concept/"
        )
        # org-collection-concept
        self.assertEqual(
            drop_version("/orgs/org/collections/coll/concepts/concept/"),
            "/orgs/org/collections/coll/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/orgs/org/collections/coll/concepts/concept/version/"),
            "/orgs/org/collections/coll/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/orgs/org/collections/coll/concepts/concept/1.24/"),
            "/orgs/org/collections/coll/concepts/concept/"
        )
        self.assertEqual(
            drop_version("/orgs/org/collections/coll/coll-version/concepts/concept/1.24/"),
            "/orgs/org/collections/coll/coll-version/concepts/concept/"
        )
        # user-source
        self.assertEqual(drop_version("/users/user/sources/source/"), "/users/user/sources/source/")
        self.assertEqual(drop_version("/users/user/sources/source/1.2/"), "/users/user/sources/source/")
        # org-source
        self.assertEqual(drop_version("/orgs/org/sources/source/"), "/orgs/org/sources/source/")
        self.assertEqual(drop_version("/orgs/org/sources/source/version/"), "/orgs/org/sources/source/")

    def test_is_versioned_uri(self):
        self.assertFalse(is_versioned_uri("/users/user/sources/source/"))
        self.assertFalse(is_versioned_uri("/orgs/org/sources/source/"))
        self.assertFalse(is_versioned_uri("/orgs/org/collections/coll/concepts/concept/"))

        self.assertTrue(is_versioned_uri("/orgs/org/sources/source/version/"))
        self.assertTrue(is_versioned_uri("/users/user/sources/source/1.2/"))
        self.assertTrue(is_versioned_uri("/orgs/org/sources/source/concepts/concept/1.24/"))
        self.assertTrue(is_versioned_uri("/orgs/org/sources/source/source-version/concepts/concept/1.24/"))
        self.assertTrue(is_versioned_uri("/orgs/org/collections/coll/concepts/concept/1.24/"))
        self.assertTrue(is_versioned_uri("/orgs/org/collections/coll/concepts/concept/version/"))
        self.assertTrue(is_versioned_uri("/orgs/org/collections/coll/coll-version/concepts/concept/1.24/"))
        self.assertTrue(is_versioned_uri("/users/user/collections/coll/coll-version/concepts/concept/1.23/"))
        self.assertTrue(is_versioned_uri("/users/user/collections/coll/concepts/concept/1.23/"))

    def test_canonical_url_to_url_and_version(self):
        for split in (canonical_url_to_url_and_version, split_canonical):
            self.assertEqual(split('https://example.org/cs'), ('https://example.org/cs', None))
            self.assertEqual(split('https://example.org/cs|1.0'), ('https://example.org/cs', '1.0'))
            self.assertEqual(split('https://example.org/cs|'), ('https://example.org/cs', ''))
            # a second | stays in the version, which then names none
            self.assertEqual(split('https://example.org/cs|1.0|2.0'), ('https://example.org/cs', '1.0|2.0'))
            self.assertEqual(split('||'), ('', '|'))

    def test_is_unreadable_canonical(self):
        for value, unreadable in (
                ('https://example.org/cs', False), ('https://example.org/cs|1.0', False),
                ('/orgs/O/sources/S/|v1%7Cv2', False), ('https://example.org/cs%00', False),
                ('https://example.org/cs%00|1.0', False), ('https://example.org/cs|1.0|2.0', True), ('||', True),
                ('https://example.org/cs|%00', True), ('https://example.org/cs|1.0%00', True),
                ('https://example.org/cs%00|%00', True), ('https://example.org/cs\x00|1.0', True)):
            with self.subTest(value=value):
                self.assertEqual(is_unreadable_canonical(value), unreadable)

        # a reader comparing a version as written: only a second | or a literal NUL
        for value, unreadable in (
                ('https://example.org/cs|%00', False), ('https://example.org/cs|v1%00', False),
                ('https://example.org/cs|v1|v2', True), ('https://example.org/cs|v1\x00', True)):
            with self.subTest(value=value):
                self.assertEqual(is_unreadable_canonical(value, decodes_version=False), unreadable)

    def test_separate_version(self):
        self.assertEqual(
            separate_version("/orgs/org/collections/coll/coll-version/concepts/concept/1.24/"),
            ("1.24", "/orgs/org/collections/coll/coll-version/concepts/concept/")
        )
        self.assertEqual(
            separate_version("/orgs/org/collections/coll/concepts/concept/1.24/"),
            ("1.24", "/orgs/org/collections/coll/concepts/concept/")
        )
        self.assertEqual(
            separate_version("/orgs/org/collections/coll/concepts/concept/"),
            (None, "/orgs/org/collections/coll/concepts/concept/")
        )
        self.assertEqual(
            separate_version("/orgs/org/collections/coll/123/"),
            ("123", "/orgs/org/collections/coll/")
        )
        self.assertEqual(
            separate_version("/orgs/org/sources/source/HEAD/"),
            ("HEAD", "/orgs/org/sources/source/")
        )
        self.assertEqual(
            separate_version("/orgs/org/sources/source/"),
            (None, "/orgs/org/sources/source/")
        )

    def test_to_parent_uri(self):
        self.assertEqual(
            to_parent_uri("/orgs/org/collections/coll/coll-version/concepts/concept/1.24/"),
            "/orgs/org/collections/coll/coll-version/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/collections/coll/coll-version/mappings/M1234/1.24/"),
            "/users/user/collections/coll/coll-version/"
        )
        self.assertEqual(
            to_parent_uri("/orgs/org/collections/coll/coll-version/concepts/concept"),
            "/orgs/org/collections/coll/coll-version/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/collections/coll/coll-version/"),
            "/users/user/collections/coll/coll-version/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/collections/coll/coll-version/references/r1/"),
            "/users/user/collections/coll/coll-version/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/collections/coll/references/r1/"),
            "/users/user/collections/coll/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/collections/coll/references/"),
            "/users/user/collections/coll/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/collections/coll/coll-version/expansions/e1/"),
            "/users/user/collections/coll/coll-version/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/collections/coll/expansions/e1/"),
            "/users/user/collections/coll/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/collections/coll/expansions/"),
            "/users/user/collections/coll/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/collections/coll/"),
            "/users/user/collections/coll/"
        )
        self.assertEqual(
            to_parent_uri("/users/user/"),
            "/users/user/"
        )
        self.assertEqual(
            to_parent_uri("https://foobar.com/users/user/"),
            "https://foobar.com/users/user/"
        )
        self.assertEqual(
            to_parent_uri("https://foobar.com/users/user/sources/source/"),
            "https://foobar.com/users/user/sources/source/"
        )
        self.assertEqual(
            to_parent_uri("https://foobar.com/users/user/sources/source/mappings/mapping1/v1/"),
            "https://foobar.com/users/user/sources/source/"
        )
        self.assertEqual(
            to_parent_uri("/concepts/"),
            "/"
        )

    def test_jsonify_safe(self):
        self.assertEqual(jsonify_safe(None), None)
        self.assertEqual(jsonify_safe({}), {})
        self.assertEqual(jsonify_safe({'a': 1}), {'a': 1})
        self.assertEqual(jsonify_safe('foobar'), 'foobar')
        self.assertEqual(jsonify_safe('{"foo": "bar"}'), {'foo': 'bar'})

    def test_get_resource_class_from_resource_name(self):
        self.assertEqual(get_resource_class_from_resource_name(None), None)
        self.assertEqual(get_resource_class_from_resource_name('mappings').__name__, 'Mapping')
        self.assertEqual(get_resource_class_from_resource_name('concepts').__name__, 'Concept')
        self.assertEqual(get_resource_class_from_resource_name('sources').__name__, 'Source')
        self.assertEqual(get_resource_class_from_resource_name('source').__name__, 'Source')
        self.assertEqual(get_resource_class_from_resource_name('collections').__name__, 'Collection')
        self.assertEqual(get_resource_class_from_resource_name('collection').__name__, 'Collection')
        self.assertEqual(get_resource_class_from_resource_name('expansion').__name__, 'Expansion')
        self.assertEqual(get_resource_class_from_resource_name('reference').__name__, 'CollectionReference')
        for name in ['orgs', 'organizations', 'org', 'ORG']:
            self.assertEqual(get_resource_class_from_resource_name(name).__name__, 'Organization')
        for name in ['user', 'USer', 'user_profile', 'USERS']:
            self.assertEqual(get_resource_class_from_resource_name(name).__name__, 'UserProfile')

    def test_get_resource_class_from_resource_uri(self):
        self.assertEqual(get_resource_class_from_resource_uri(None), None)
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/sources/source/mappings/mapping/').__name__, 'Mapping'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/sources/source/concepts/concept/').__name__, 'Concept'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/collections/collection/concepts/concept/').__name__, 'Concept'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/collections/collection/expansions/expansion/concepts/concept/').__name__, 'Concept'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/collections/collection/expansions/expansion/').__name__, 'Expansion'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/collections/collection/references/ref/').__name__, 'CollectionReference'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/collections/collection/1/').__name__, 'Collection'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/collections/collection/').__name__, 'Collection'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/sources/source/').__name__, 'Source'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/orgs/org/blah').__name__, 'Organization'
        )
        self.assertEqual(
            get_resource_class_from_resource_uri(
                '/users/user/orgs/').__name__, 'UserProfile'
        )

    def test_flatten_dict(self):
        self.assertEqual(flatten_dict({'foo': 'bar'}), {'foo': 'bar'})
        self.assertEqual(flatten_dict({'foo': 1}), {'foo': '1'})
        self.assertEqual(flatten_dict({'foo': 1.1}), {'foo': '1.1'})
        self.assertEqual(flatten_dict({'foo': True}), {'foo': 'True'})
        self.assertEqual(
            flatten_dict({'foo': True, 'bar': {'tao': {'te': 'ching'}}}),
            {'foo': 'True', 'bar__tao__te': 'ching'})
        self.assertEqual(
            flatten_dict({'foo': True, 'bar': {'tao': {'te': 'tao-te-ching'}}}),
            {'foo': 'True', 'bar__tao__te': 'tao_te_ching'}
        )
        # self.assertEqual(
        #     flatten_dict(
        #         {
        #             'path': [
        #                 {'text': 'MedicationStatement', 'linkid': '/MedicationStatement'},
        #                 {'text': 'Family Planning Modern Method', 'linkid': '/MedicationStatement/method'}
        #             ],
        #             'header_concept_id': 'ModernMethod',
        #             'questionnaire_choice_value': 'LA27919-2'
        #         }
        #     ),
        #     dict(
        #         path__0__text='MedicationStatement', path__0__linkid='/MedicationStatement',
        #         path__1__text='Family Planning Modern Method', path__1__linkid='/MedicationStatement/method',
        #         header_concept_id='ModernMethod', questionnaire_choice_value='LA27919-2'
        #     )
        # )
        #
        # self.assertEqual(
        #     flatten_dict(
        #         {
        #             'path': [
        #                 {'text': 'MedicationStatement', 'linkid': '/MedicationStatement'},
        #                 {'text': 'Family Planning Modern Method', 'linkid': '/MedicationStatement/method'}
        #             ],
        #             'Applicable Periods': ['FY19', 'FY18'],
        #             'foobar': [1],
        #             'bar': [],
        #             'header_concept_id': 'ModernMethod',
        #             'questionnaire_choice_value': 'LA27919-2'
        #         }
        #     ),
        #     {
        #         'path__0__text': 'MedicationStatement',
        #         'path__0__linkid': '/MedicationStatement',
        #         'path__1__text': 'Family Planning Modern Method',
        #         'path__1__linkid': '/MedicationStatement/method',
        #         'Applicable Periods__0': 'FY19',
        #         'Applicable Periods__1': 'FY18',
        #         'foobar__0': '1',
        #         'header_concept_id': 'ModernMethod',
        #         'questionnaire_choice_value': 'LA27919-2',
        #     }
        # )

    def test_flatten_extras(self):
        self.assertEqual(flatten_extras({'foo': 'bar'}), {'foo': 'bar'})
        self.assertEqual(flatten_extras({'foo': 1}), {'foo': '1'})
        self.assertEqual(
            flatten_extras({'foo': True, 'bar': {'tao': {'te': 'ching'}}}),
            {'foo': 'True', 'bar__tao__te': 'ching'}
        )
        self.assertEqual(
            flatten_extras(
                {
                    'is_clinical': False,
                    'tao': {'te': 'ching'},
                    'reference': {
                        'display': 'Reference',
                        'type': 'Default value type, can be replaced by property type in the definition',
                        'value': 'The reference value to index here',
                        'anything_else': 'my-precious-description-uuid'
                    }
                }
            ),
            {
                'is_clinical': 'False',
                'tao__te': 'ching',
                'reference': 'The reference value to index here'
            }
        )
        self.assertEqual(
            flatten_extras(
                {
                    'reference': {
                        'display': 'Reference',
                        'value': {'code': 'foo', 'system': 'bar'}
                    }
                }
            ),
            {'reference__code': 'foo', 'reference__system': 'bar'}
        )

    def test_is_csv_file(self):
        self.assertFalse(is_csv_file(name='foo/bar'))
        self.assertTrue(is_csv_file(name='foo/bar.csv'))
        self.assertFalse(is_csv_file(name='foo.zip'))

        file_mock = Mock(spec=File)

        file_mock.name = 'unknown_file'
        self.assertFalse(is_csv_file(file=file_mock))

        file_mock.name = 'unknown_file.json'
        self.assertFalse(is_csv_file(file=file_mock))

        file_mock.name = 'unknown_file.csv'
        self.assertTrue(is_csv_file(file=file_mock))

    def test_is_zip_file(self):
        self.assertFalse(is_zip_file(name='foo/bar'))
        self.assertFalse(is_zip_file(name='foo/bar.csv'))
        self.assertTrue(is_zip_file(name='foo.zip'))
        self.assertTrue(is_zip_file(name='foo.csv.zip'))
        self.assertTrue(is_zip_file(name='foo.json.zip'))

        file_mock = Mock(spec=File)

        file_mock.name = 'unknown_file'
        self.assertFalse(is_zip_file(file=file_mock))

        file_mock.name = 'unknown_file.json'
        self.assertFalse(is_zip_file(file=file_mock))

        file_mock.name = 'unknown_file.csv'
        self.assertFalse(is_zip_file(file=file_mock))

        file_mock.name = 'unknown_file.csv.zip'
        self.assertTrue(is_zip_file(file=file_mock))

        file_mock.name = 'unknown_file.json.zip'
        self.assertTrue(is_zip_file(file=file_mock))

    def test_is_url_encoded_string(self):
        self.assertTrue(is_url_encoded_string('foo'))
        self.assertFalse(is_url_encoded_string('foo/bar'))
        self.assertTrue(is_url_encoded_string('foo%2Fbar'))
        self.assertTrue(is_url_encoded_string('foo%2Fbar', False))

    def test_to_parent_uri_from_kwargs(self):
        self.assertEqual(
            to_parent_uri_from_kwargs({'org': 'OCL', 'collection': 'c1'}),
            '/orgs/OCL/collections/c1/'
        )
        self.assertEqual(
            to_parent_uri_from_kwargs({'org': 'OCL', 'collection': 'c1', 'version': 'v1'}),
            '/orgs/OCL/collections/c1/v1/'
        )
        self.assertEqual(
            to_parent_uri_from_kwargs({'user': 'admin', 'collection': 'c1', 'version': 'v1'}),
            '/users/admin/collections/c1/v1/'
        )
        self.assertEqual(
            to_parent_uri_from_kwargs({'user': 'admin', 'source': 's1', 'version': 'v1'}),
            '/users/admin/sources/s1/v1/'
        )
        self.assertEqual(
            to_parent_uri_from_kwargs({'org': 'OCL', 'source': 's1'}),
            '/orgs/OCL/sources/s1/'
        )
        self.assertEqual(
            to_parent_uri_from_kwargs({'org': 'OCL', 'source': 's1', 'concept': 'c1', 'concept_version': 'v1'}),
            '/orgs/OCL/sources/s1/'
        )
        self.assertEqual(
            to_parent_uri_from_kwargs(
                {'org': 'OCL', 'source': 's1', 'version': 'v1', 'concept': 'c1', 'concept_version': 'v1'}),
            '/orgs/OCL/sources/s1/v1/'
        )
        self.assertEqual(to_parent_uri_from_kwargs({'org': 'OCL'}), '/orgs/OCL/')
        self.assertEqual(to_parent_uri_from_kwargs({'user': 'admin'}), '/users/admin/')
        self.assertIsNone(to_parent_uri_from_kwargs({}))
        self.assertIsNone(to_parent_uri_from_kwargs(None))

    def test_nested_dict_values(self):
        self.assertEqual(list(nested_dict_values({})), [])
        self.assertEqual(list(nested_dict_values({'a': 1})), [1])
        self.assertEqual(list(nested_dict_values({'a': 1, 'b': 'foobar'})), [1, 'foobar'])
        self.assertEqual(
            list(nested_dict_values({'a': 1, 'b': 'foobar', 'c': {'a': 1, 'b': 'foobar'}})),
            [1, 'foobar', 1, 'foobar']
        )
        self.assertEqual(
            list(
                nested_dict_values(
                    {'a': 1, 'b': 'foobar', 'c': {'a': 1, 'b': 'foobar', 'c': {'d': [{'a': 1}, {'b': 'foobar'}]}}}
                )
            ),
            [1, 'foobar', 1, 'foobar', [{'a': 1}, {'b': 'foobar'}]]
        )

    def test_cap_page_size(self):
        self.assertEqual(cap_page_size('1000'), 100)
        self.assertEqual(cap_page_size('100'), 100)
        self.assertEqual(cap_page_size(40), 40)
        self.assertEqual(cap_page_size(None), 25)
        self.assertEqual(cap_page_size('0'), 25)
        with override_settings(LIST_MAX_LIMIT=1):
            self.assertEqual(cap_page_size('10'), 1)

    def test_chunks(self):
        self.assertEqual(list(chunks([], 1000)), [])
        self.assertEqual(list(chunks([1, 2, 3, 4], 3)), [[1, 2, 3], [4]])
        self.assertEqual(list(chunks([1, 2, 3, 4], 2)), [[1, 2], [3, 4]])
        self.assertEqual(list(chunks([1, 2, 3, 4], 7)), [[1, 2, 3, 4]])
        self.assertEqual(list(chunks([1, 2, 3, 4], 4)), [[1, 2, 3, 4]])

    def test_split_list_by_condition(self):
        even, odd = split_list_by_condition([2, 3, 4, 5, 6, 7], lambda x: x % 2 == 0)
        self.assertEqual(even, [2, 4, 6])
        self.assertEqual(odd, [3, 5, 7])

        even, odd = split_list_by_condition([3, 5, 7], lambda num: num % 2 == 0)
        self.assertEqual(even, [])
        self.assertEqual(odd, [3, 5, 7])

        ref1 = CollectionReference(id=1, include=True)
        ref2 = CollectionReference(id=2, include=False)
        ref3 = CollectionReference(id=3, include=False)
        ref4 = CollectionReference(id=3, include=True)

        include, exclude = split_list_by_condition([ref1, ref2, ref3, ref4], lambda ref: ref.include)

        self.assertEqual(include, [ref1, ref4])
        self.assertEqual(exclude, [ref2, ref3])

    def test_get_date_range_label(self):
        self.assertEqual(
            get_date_range_label('2019-01-01', '2019-01-31'),
            '01 - 31 January 2019'
        )
        self.assertEqual(
            get_date_range_label('2019-01-01 10:00:00', '2019-01-01 11:00:00'),
            '01 - 01 January 2019'
        )
        self.assertEqual(
            get_date_range_label('2019-01-02 10:10:00', '2019-01-01'),
            '02 - 01 January 2019'
        )
        self.assertEqual(
            get_date_range_label('2019-02-01 10:10:00', '2019-01-01'),
            '01 February - 01 January 2019'
        )
        self.assertEqual(
            get_date_range_label('2019-01-01', '2020-01-01'),
            '01 January 2019 - 01 January 2020'
        )

    def test_get_prev_month(self):
        self.assertEqual(get_prev_month(from_string_to_date('2023-01-01')), from_string_to_date('2022-12-31'))
        self.assertEqual(get_prev_month(from_string_to_date('2024-12-01')), from_string_to_date('2024-11-30'))
        self.assertEqual(get_prev_month(from_string_to_date('2024-12-05')), from_string_to_date('2024-11-30'))

    def test_get_end_of_month(self):
        self.assertEqual(get_end_of_month(from_string_to_date('2023-01-01')), from_string_to_date('2023-01-31'))
        self.assertEqual(get_end_of_month(from_string_to_date('2024-12-01')), from_string_to_date('2024-12-31'))
        self.assertEqual(get_end_of_month(from_string_to_date('2024-12-05')), from_string_to_date('2024-12-31'))
        self.assertEqual(get_end_of_month(from_string_to_date('2024-11-05')), from_string_to_date('2024-11-30'))
        self.assertEqual(get_end_of_month(from_string_to_date('2024-02-05')), from_string_to_date('2024-02-29'))
        self.assertEqual(
            get_end_of_month(from_string_to_date('2024-11-30 11:00')), from_string_to_date('2024-11-30 11:00'))
        self.assertEqual(
            get_end_of_month(from_string_to_date('2024-11-15 11:00')), from_string_to_date('2024-11-30 11:00'))

    def test_get_start_of_month(self):
        self.assertEqual(get_start_of_month(from_string_to_date('2023-01-01')), from_string_to_date('2023-01-01'))
        self.assertEqual(get_start_of_month(from_string_to_date('2024-12-31')), from_string_to_date('2024-12-01'))
        self.assertEqual(get_start_of_month(from_string_to_date('2024-02-05')), from_string_to_date('2024-02-01'))
        self.assertEqual(get_start_of_month(from_string_to_date('2023-02-28')), from_string_to_date('2023-02-01'))

    def test_es_id_in(self):
        search = Mock(query=Mock(return_value='search'))

        self.assertEqual(es_id_in(search, []), search)

        self.assertEqual(es_id_in(search, [1, 2, 3]), 'search')
        search.query.assert_called_once_with("terms", _id=[1, 2, 3])

    def search_with_client(self, ids, total=None):
        """A Search on a connection, registered for this test only, whose client answers with these hit ids"""
        hits = [{'_index': 'concepts', '_id': _id} for _id in ids]
        body = {'hits': {'total': {'value': len(ids) if total is None else total, 'relation': 'eq'}, 'hits': hits}}
        client = Mock(search=Mock(return_value=Mock(body=body)))
        es_connections.add_connection('es_to_pks_test', client)
        self.addCleanup(es_connections.remove_connection, 'es_to_pks_test')
        return Search(using='es_to_pks_test', index='concepts'), client

    def test_es_to_pks(self):
        search, client = self.search_with_client(['1', '2'])

        self.assertEqual(es_to_pks(es_id_in(search, [1, 2, 3]).params(request_timeout=300), 3), ['1', '2'])

        client.search.assert_called_once()
        kwargs = client.search.call_args.kwargs
        sent = {**kwargs.get('body', {}), **kwargs}  # the query goes as body= or as keyword arguments
        self.assertEqual(sent['request_timeout'], 300)
        self.assertFalse(sent['allow_partial_search_results'])
        self.assertEqual(sent['_source'], False)
        self.assertEqual(sent['size'], 3)
        self.assertEqual(sent.get('from', sent.get('from_')), 0)
        self.assertEqual(sent['query'], {'terms': {'_id': [1, 2, 3]}})

    def test_es_to_pks_raises_when_hits_exceed_size(self):
        search, _ = self.search_with_client(['1', '2'], total=5)

        with self.assertRaisesMessage(ValueError, '5 hits, more than the 2 read at once'):
            es_to_pks(search, 2)

    def test_id_batches(self):
        from core.orgs.tests.factories import OrganizationFactory
        ids = sorted(OrganizationFactory().id for _ in range(5))
        queryset = Organization.objects.filter(id__in=ids)

        self.assertEqual(list(id_batches(queryset, 2)), [ids[:2], ids[2:4], ids[4:]])
        self.assertEqual(list(id_batches(queryset.none(), 2)), [])

        batches = id_batches(queryset, 2)
        self.assertEqual(next(batches), ids[:2])
        Organization.objects.filter(id=ids[0]).delete()  # an offset would now skip ids[2]
        self.assertEqual(list(batches), [ids[2:4], ids[4:]])

    def test_id_batches_pages_a_union_by_offset(self):
        from core.orgs.tests.factories import OrganizationFactory
        ids = sorted(OrganizationFactory().id for _ in range(5))
        union = Organization.objects.filter(id__in=ids[:3]).union(Organization.objects.filter(id__in=ids[3:]))

        self.assertEqual(list(id_batches(union, 2)), [ids[:2], ids[2:4], ids[4:]])

    @patch('core.common.utils.settings')
    def test_web_url(self, settings_mock):
        settings_mock.WEB_URL = 'https://ocl.org'
        self.assertEqual(web_url(), 'https://ocl.org')

        settings_mock.WEB_URL = None

        for env in [None, 'development', 'ci']:
            settings_mock.ENV = env
            self.assertEqual(web_url(), 'http://localhost:4000')

        settings_mock.ENV = 'production'
        self.assertEqual(web_url(), 'https://app.openconceptlab.org')

        settings_mock.ENV = 'staging'
        self.assertEqual(web_url(), 'https://app.staging.openconceptlab.org')

        settings_mock.ENV = 'foo'
        self.assertEqual(web_url(), 'https://app.foo.openconceptlab.org')

    def test_from_string_to_date(self):
        self.assertEqual(
            from_string_to_date('2023-02-28'), datetime.datetime(2023, 2, 28))
        self.assertEqual(
            from_string_to_date('2023-02-28 10:00:00'), datetime.datetime(2023, 2, 28, 10))
        self.assertEqual(
            from_string_to_date('2023-02-29'), None)

    @patch('core.tasks.models.Task.new')
    def test_get_queue_task_names(self, task_new_mock):
        task_new_mock.return_value = 'task'

        self.assertEqual(get_queue_task_names(None, 'ocladmin'), 'task')
        self.assertEqual(
            task_new_mock.mock_calls[0],
            call(queue='bulk_import_root', username='ocladmin', import_queue=None)
        )

        self.assertEqual(get_queue_task_names('foobar', 'ocladmin'), 'task')
        self.assertEqual(
            task_new_mock.mock_calls[1],
            call(queue='bulk_import_root', username='ocladmin', import_queue='foobar')
        )

        self.assertEqual(get_queue_task_names('concurrent', 'ocladmin'), 'task')
        self.assertEqual(
            task_new_mock.mock_calls[2],
            call(queue='concurrent', username='ocladmin', import_queue='concurrent')
        )

        self.assertEqual(
            get_queue_task_names('concurrent', 'ocladmin', foo='bar'), 'task')
        self.assertEqual(
            task_new_mock.mock_calls[3],
            call(queue='concurrent', username='ocladmin', import_queue='concurrent', foo='bar')
        )

        self.assertEqual(get_queue_task_names(None, 'datim-admin'), 'task')
        self.assertEqual(
            task_new_mock.mock_calls[4],
            call(queue=ANY, username='datim-admin', import_queue=None)
        )

        self.assertEqual(get_queue_task_names('merfy24', 'datim-admin'), 'task') # first
        self.assertEqual(
            task_new_mock.mock_calls[5],
            call(queue='bulk_import_3', username='datim-admin', import_queue='merfy24')
        )

        self.assertEqual(get_queue_task_names('merfy24', 'datim-admin'), 'task') # second
        self.assertEqual(
            task_new_mock.mock_calls[6],
            call(queue='bulk_import_3', username='datim-admin', import_queue='merfy24')
        )

        self.assertEqual(get_queue_task_names('merfy24', 'datim-admin'), 'task') # third
        self.assertEqual(
            task_new_mock.mock_calls[7],
            call(queue='bulk_import_3', username='datim-admin', import_queue='merfy24')
        )

        self.assertEqual(get_queue_task_names('merfy25', 'datim-admin'), 'task')
        self.assertEqual(
            task_new_mock.mock_calls[8],
            call(queue='bulk_import_1', username='datim-admin', import_queue='merfy25')
        )

        self.assertEqual(get_queue_task_names('merfy25', 'datim-admin'), 'task')
        self.assertEqual(
            task_new_mock.mock_calls[9],
            call(queue='bulk_import_1', username='datim-admin', import_queue='merfy25')
        )

    def test_to_parent_kwargs_from_uri(self):
        self.assertEqual(
            to_parent_kwargs_from_uri('/orgs/o/collections/c/HEAD/expansions/e1/'),
            {'owner_type': 'Organization', 'owner': 'o', 'repo_type': 'Collections',
             'repo': 'c', 'version': 'HEAD', 'url': '/orgs/o/collections/c/HEAD/'}
        )
        self.assertEqual(
            to_parent_kwargs_from_uri('/orgs/OCL/collections/MyCol/v1.0/expansions/e1/'),
            {'owner_type': 'Organization', 'owner': 'OCL', 'repo_type': 'Collections',
             'repo': 'MyCol', 'version': 'v1.0', 'url': '/orgs/OCL/collections/MyCol/v1.0/'}
        )
        self.assertEqual(
            to_parent_kwargs_from_uri('/users/admin/collections/c1/v2/'),
            {'owner_type': 'User', 'owner': 'admin', 'repo_type': 'Collections',
             'repo': 'c1', 'version': 'v2', 'url': '/users/admin/collections/c1/v2/'}
        )
        self.assertEqual(
            to_parent_kwargs_from_uri('/users/admin/collections/c1/'),
            {'owner_type': 'User', 'owner': 'admin', 'repo_type': 'Collections',
             'repo': 'c1', 'version': HEAD, 'url': '/users/admin/collections/c1/'}
        )
        self.assertEqual(
            to_parent_kwargs_from_uri('/orgs/CIEL/sources/CIEL/v2026-02-26/'),
            {'owner_type': 'Organization', 'owner': 'CIEL', 'repo_type': 'Sources',
             'repo': 'CIEL', 'version': 'v2026-02-26', 'url': '/orgs/CIEL/sources/CIEL/v2026-02-26/'}
        )
        self.assertEqual(
            to_parent_kwargs_from_uri('/orgs/CIEL/sources/CIEL/v2026-02-26/concepts/123/456/'),
            {'owner_type': 'Organization', 'owner': 'CIEL', 'repo_type': 'Sources',
             'repo': 'CIEL', 'version': 'v2026-02-26', 'url': '/orgs/CIEL/sources/CIEL/v2026-02-26/'}
        )
        self.assertEqual(
            to_parent_kwargs_from_uri('/orgs/CIEL/sources/CIEL/v2026-02-26/mappings/123/456/'),
            {'owner_type': 'Organization', 'owner': 'CIEL', 'repo_type': 'Sources',
             'repo': 'CIEL', 'version': 'v2026-02-26', 'url': '/orgs/CIEL/sources/CIEL/v2026-02-26/'}
        )
        self.assertEqual(
            to_parent_kwargs_from_uri('/orgs/CIEL/sources/CIEL/concepts/123/456/'),
            {'owner_type': 'Organization', 'owner': 'CIEL', 'repo_type': 'Sources',
             'repo': 'CIEL', 'version': 'HEAD', 'url': '/orgs/CIEL/sources/CIEL/'}
        )
        self.assertEqual(
            to_parent_kwargs_from_uri('/orgs/CIEL/sources/CIEL/mappings/123/456/'),
            {'owner_type': 'Organization', 'owner': 'CIEL', 'repo_type': 'Sources',
             'repo': 'CIEL', 'version': 'HEAD', 'url': '/orgs/CIEL/sources/CIEL/'}
        )
        self.assertEqual(to_parent_kwargs_from_uri(''), {})
        self.assertEqual(to_parent_kwargs_from_uri(None), {})

    def test_to_parent_kwargs_from_uri_too_short(self):
        self.assertEqual(to_parent_kwargs_from_uri('/orgs/CIEL/'), {})

    def test_reverse_resource_non_source_collection_uses_head_property(self):
        concept = ConceptFactory()
        concept_v1 = ConceptFactory(
            parent=concept.parent, mnemonic=concept.mnemonic, version='v1', versioned_object=concept
        )
        url = reverse_resource(concept_v1, concept_v1.view_name)
        self.assertIsNotNone(url)

    def test_reverse_resource_version_non_source_collection_uses_head_property(self):
        concept = ConceptFactory()
        concept_v1 = ConceptFactory(
            parent=concept.parent, mnemonic=concept.mnemonic, version='v1', versioned_object=concept
        )
        url = reverse_resource_version(concept_v1, concept_v1.view_name)
        self.assertIsNotNone(url)

    @patch('core.common.utils.get_export_service')
    def test_write_export_file_head_version(self, get_export_service_mock):
        export_service_mock = Mock()
        export_service_mock.upload_file.return_value = 200
        export_service_mock.url_for.return_value = 'http://export.url/export.zip'
        export_service_mock.delete_objects = Mock()
        get_export_service_mock.return_value = export_service_mock

        source = OrganizationSourceFactory()
        ConceptFactory(parent=source)

        with override_settings(TEST_MODE=False):
            write_export_file(
                source, 'source', 'core.sources.serializers.SourceVersionExportSerializer', Mock(), time.time()
            )

        export_service_mock.upload_file.assert_called_once()

    @patch('core.common.utils.get_export_service')
    def test_write_export_file_restores_process_state_after_upload(self, get_export_service_mock):
        """A successful export leaves the working directory as it was and removes its temp directory"""
        export_dirs = []
        export_service = get_export_service_mock.return_value
        export_service.upload_file.side_effect = lambda **_: export_dirs.append(os.getcwd())
        cwd = os.getcwd()

        with override_settings(TEST_MODE=False):
            write_export_file(
                OrganizationSourceFactory(), 'source', 'core.sources.serializers.SourceVersionExportSerializer',
                Mock(), time.time()
            )

        self.assertEqual(os.getcwd(), cwd)
        self.assertEqual(len(export_dirs), 1)
        self.assertNotEqual(export_dirs[0], cwd)
        self.assertFalse(os.path.exists(export_dirs[0]))

    @patch('core.common.utils.get_export_service')
    def test_write_export_file_restores_process_state_when_upload_raises(self, get_export_service_mock):
        """A failed upload reaches the caller, and still restores the working directory and removes the temp files"""
        export_dirs = []

        def failing_upload(**_):
            export_dirs.append(os.getcwd())
            raise ExportUploadFailure()

        get_export_service_mock.return_value.upload_file.side_effect = failing_upload
        cwd = os.getcwd()

        with override_settings(TEST_MODE=False):
            with self.assertRaises(ExportUploadFailure):
                write_export_file(
                    OrganizationSourceFactory(), 'source', 'core.sources.serializers.SourceVersionExportSerializer',
                    Mock(), time.time()
                )

        self.assertEqual(os.getcwd(), cwd)
        self.assertEqual(len(export_dirs), 1)
        self.assertFalse(os.path.exists(export_dirs[0]))

    def test_write_rows_to_csv(self):
        """Rows are written under the headers with their serializers; None is blank and datetimes are ISO"""
        cwd = cd_temp()
        temp_dir = os.getcwd()
        try:
            csv_file = write_rows_to_csv(
                [{'Name': 'a', 'Tags': ['x', 'y'], 'At': datetime.datetime(2026, 1, 2, 3, 4, 5), 'Note': None}],
                ['Name', 'Tags', 'At', 'Note'], 'rows', {'Tags': ','.join})
            with open(csv_file.name, encoding='utf-8-sig', newline='') as file:
                content = file.read()
        finally:
            os.chdir(cwd)
            shutil.rmtree(temp_dir)

        self.assertEqual(csv_file.name, 'rows.csv')
        self.assertEqual(content, 'Name,Tags,At,Note\r\na,"x,y",2026-01-02T03:04:05,\r\n')

    @patch('core.common.utils.get_export_service')
    @patch('core.common.utils.csv_file_for')
    def test_write_csv_to_s3_restores_working_directory(self, csv_file_for_mock, get_export_service_mock):
        """The zipped CSV is uploaded from a temp directory, then the working directory is restored and the temp
        directory removed"""
        export_dirs = []
        csv_file_for_mock.side_effect = lambda *args, **kwargs: export_dirs.append(os.getcwd()) or fake_csv_file_for()
        get_export_service_mock.return_value.url_for.return_value = 'https://csv-url'
        cwd = os.getcwd()

        self.assertEqual(write_csv_to_s3([], 'ocladmin'), 'https://csv-url')

        self.assertEqual(os.getcwd(), cwd)
        self.assertFalse(os.path.exists(export_dirs[0]))
        upload_kwargs = get_export_service_mock.return_value.upload_file.call_args.kwargs
        self.assertTrue(upload_kwargs['key'].startswith('downloads/reader/ocladmin/'))

    @patch('core.common.utils.get_export_service')
    @patch('core.common.utils.csv_file_for')
    def test_write_csv_to_s3_restores_working_directory_when_upload_raises(
            self, csv_file_for_mock, get_export_service_mock):
        """A failed CSV upload reaches the caller, restores the working directory and removes the temp directory"""
        export_dirs = []
        csv_file_for_mock.side_effect = lambda *args, **kwargs: export_dirs.append(os.getcwd()) or fake_csv_file_for()
        get_export_service_mock.return_value.upload_file.side_effect = ExportUploadFailure()
        cwd = os.getcwd()

        with self.assertRaises(ExportUploadFailure):
            write_csv_to_s3([], 'ocladmin')

        self.assertEqual(os.getcwd(), cwd)
        self.assertFalse(os.path.exists(export_dirs[0]))

    @patch('core.common.utils.settings')
    @patch('core.common.utils.requests.get')
    def test_es_get_connect_timeout_on_all_hosts_returns_none(self, http_get_mock, settings_mock):
        settings_mock.ES_USER = None
        settings_mock.ES_PASSWORD = None
        settings_mock.ES_HOSTS = 'es1:9200,es2:9200'
        settings_mock.ES_SCHEME = 'http'
        http_get_mock.side_effect = ConnectTimeout()

        self.assertIsNone(es_get('some-url', timeout=1))
        self.assertEqual(http_get_mock.call_count, 2)

    @patch('core.common.tasks.bulk_import.apply_async')
    def test_queue_bulk_import_not_inline(self, apply_async_mock):
        task = queue_bulk_import('{}', 'default', 'ocladmin', False)
        self.assertIsNotNone(task)
        apply_async_mock.assert_called_once()

    @patch('core.common.tasks.bulk_import.apply_async')
    def test_queue_bulk_import_already_queued_deletes_task_and_raises(self, apply_async_mock):
        apply_async_mock.side_effect = AlreadyQueued(10)
        with self.assertRaises(AlreadyQueued):
            queue_bulk_import('{}', 'default', 'ocladmin', False)

    def test_get_bulk_import_celery_once_lock_key_no_args(self):
        async_result = Mock(args=None)
        self.assertIsNone(get_bulk_import_celery_once_lock_key(async_result))

    def test_generic_sort(self):
        self.assertEqual(generic_sort([3, 1, 2]), [1, 2, 3])
        self.assertEqual(generic_sort(['b', 'a', {'x': 1}]), ['a', 'b', {'x': 1}])

    @patch('core.common.utils.settings')
    def test_get_embeddings_ci_env_returns_none(self, settings_mock):
        settings_mock.LM_DISABLED = True
        self.assertIsNone(get_embeddings('some text'))
        settings_mock.LM.encode.assert_not_called()

    @patch('sentence_transformers.SentenceTransformer')
    @patch('core.common.utils.settings')
    def test_get_embeddings_loads_model_when_not_ci(self, settings_mock, sentence_transformer_mock):
        settings_mock.LM_DISABLED = False
        settings_mock.LM = None
        settings_mock.LM_MODEL_NAME = 'some-model'
        model_instance_mock = Mock()
        model_instance_mock.encode.return_value = [0.1, 0.2]
        sentence_transformer_mock.return_value = model_instance_mock

        result = get_embeddings('some text')

        sentence_transformer_mock.assert_called_once_with('some-model')
        model_instance_mock.encode.assert_called_once_with('some text')
        self.assertEqual(result, [0.1, 0.2])

    @patch('core.common.utils.settings')
    def test_get_lm_model_is_the_loaded_model(self, settings_mock):
        self.assertIs(get_lm_model(), settings_mock.LM)

    @patch('sentence_transformers.SentenceTransformer')
    @patch('core.common.utils.settings')
    def test_get_lm_model_loads_it_when_not_loaded(self, settings_mock, sentence_transformer_mock):
        settings_mock.LM = None
        settings_mock.LM_MODEL_NAME = 'some-model'

        self.assertIs(get_lm_model(), sentence_transformer_mock.return_value)

        sentence_transformer_mock.assert_called_once_with('some-model')

    @patch('core.common.utils.settings')
    def test_encode_texts_returns_none_for_each_text_when_the_model_is_disabled(self, settings_mock):
        settings_mock.LM_DISABLED = True
        self.assertEqual(encode_texts(['a', 'b']), [None, None])
        self.assertEqual(encode_texts([]), [])
        settings_mock.LM.encode.assert_not_called()

    @patch('core.common.utils.settings')
    def test_encode_texts_encodes_in_one_batched_call(self, settings_mock):
        settings_mock.LM_DISABLED = False
        settings_mock.LM_ENCODE_BATCH_SIZE = 32
        settings_mock.LM.encode.return_value = [[0.1], [0.2]]
        texts = ['a', 2]

        self.assertEqual(encode_texts(texts), [[0.1], [0.2]])

        settings_mock.LM.encode.assert_called_once_with(['a', '2'], batch_size=32)
        self.assertEqual(texts, ['a', 2])
        self.assertEqual(encode_texts([]), [])
        settings_mock.LM.encode.assert_called_once()  # not for no texts

    @patch('sentence_transformers.SentenceTransformer')
    @patch('core.common.utils.settings')
    def test_encode_texts_loads_model_when_not_loaded(self, settings_mock, sentence_transformer_mock):
        settings_mock.LM_DISABLED = False
        settings_mock.LM = None
        settings_mock.LM_MODEL_NAME = 'some-model'
        settings_mock.LM_ENCODE_BATCH_SIZE = 64
        sentence_transformer_mock.return_value.encode.return_value = [[0.1]]

        self.assertEqual(encode_texts(['a']), [[0.1]])

        sentence_transformer_mock.assert_called_once_with('some-model')
        sentence_transformer_mock.return_value.encode.assert_called_once_with(['a'], batch_size=64)


class HeadExportSnapshotTest(OCLTestCase):
    """
    A HEAD export lists the repo as it was when the export started, however it's edited while the export runs:
    each member exactly once, as the version it had then, and the export's key names that point in time.
    The page size is patched down so the edits land between pages.
    """
    past = timezone.now().replace(microsecond=0) - datetime.timedelta(days=1)

    @staticmethod
    def export(version, on_log=None):
        resource_type = version.resource_type.lower()
        serializer = f'core.{resource_type}s.serializers.{version.resource_type}VersionExportSerializer'
        export_service = Mock(upload_file=Mock(return_value=200), url_for=Mock(return_value='http://export.url'))
        logger = Mock()
        if on_log:
            logger.info.side_effect = on_log
        with patch('core.common.utils.get_export_service', return_value=export_service):
            write_export_file(version, resource_type, serializer, logger, time.time())
        upload = export_service.upload_file.call_args.kwargs
        with ZipFile(upload['file_path']) as export:
            return json.loads(export.read('export.json')), upload['key']

    @staticmethod
    def on_page(edits):
        """A logger.info that runs edits[message] once, when the export logs that message (the start of a page)"""
        def info(message, *_):
            edit = edits.pop(message, None)
            if edit:
                edit()
        return info

    @staticmethod
    def edit_concept(concept):
        errors = Concept.create_new_version_for(
            instance=concept.clone(), data={'names': [{'locale': 'en', 'name': f'edited {concept.mnemonic}'}]},
            user=concept.created_by, create_parent_version=False)
        assert not errors, errors

    @staticmethod
    def edit_mapping(mapping):
        errors = Mapping.create_new_version_for(
            mapping.clone(), {'map_type': mapping.map_type, 'extras': {'edited': True}}, mapping.created_by)
        assert not errors, errors

    @patch('core.common.utils.EXPORT_BATCH_SIZE', 2)
    def test_source_head_edited_between_pages(self):
        source = OrganizationSourceFactory()
        concepts = [ConceptFactory(parent=source, names=1) for _ in range(5)]
        mappings = [MappingFactory(parent=source) for _ in range(5)]
        Concept.objects.filter(parent=source).update(updated_at=self.past)
        Mapping.objects.filter(parent=source).update(updated_at=self.past)
        before, _ = self.export(source)

        exported, key = self.export(source, self.on_page({
            'Serializing concepts 1 - 2...': lambda: [
                self.edit_concept(concepts[0]), self.edit_concept(concepts[3]), ConceptFactory(parent=source)],
            'Serializing concepts 3 - 4...': lambda: self.edit_concept(concepts[1]),
            'Serializing mappings 1 - 2...': lambda: [self.edit_mapping(mappings[0]), self.edit_mapping(mappings[3])],
            'Serializing mappings 3 - 4...': lambda: self.edit_mapping(mappings[1]),
        }))

        self.assertEqual(len(before['concepts']), 5)
        self.assertEqual(len(before['mappings']), 5)
        self.assertEqual(exported['concepts'], before['concepts'])
        self.assertEqual(exported['mappings'], before['mappings'])
        self.assertEqual(key, source.get_version_export_path(suffix=f"{self.past.strftime('%Y-%m-%d_%H%M%S')}.zip"))
        self.assertGreater(source.last_child_update, self.past)
        self.assertEqual(source.get_active_concepts().count(), 6)

    def test_source_head_lists_one_version_when_two_are_flagged_latest(self):
        """Earlier concurrent edits can leave two latest versions; the export lists the newer, as repair keeps"""
        source = OrganizationSourceFactory()
        concept = ConceptFactory(parent=source, names=1)
        mapping = MappingFactory(parent=source)
        older_concept, older_mapping = concept.get_latest_version(), mapping.get_latest_version()
        self.edit_concept(concept)
        self.edit_mapping(mapping)
        newer_concept, newer_mapping = concept.get_latest_version(), mapping.get_latest_version()
        for older in (older_concept, older_mapping):
            older.is_latest_version = True
            older.save()
            older.sources.add(source)

        exported, _ = self.export(source)

        self.assertNotEqual(older_concept.id, newer_concept.id)
        self.assertEqual([entry['version'] for entry in exported['concepts']], [newer_concept.version])
        self.assertEqual([entry['version'] for entry in exported['mappings']], [newer_mapping.version])

    def test_source_head_lists_each_row_without_a_versioned_object(self):
        source = OrganizationSourceFactory()
        concepts = [ConceptFactory(parent=source, names=1).get_latest_version() for _ in range(2)]
        Concept.objects.filter(id__in=[concept.id for concept in concepts]).update(versioned_object_id=None)

        exported, _ = self.export(source)

        self.assertEqual(
            sorted(entry['version'] for entry in exported['concepts']), sorted(concept.version for concept in concepts))

    @patch('core.common.utils.EXPORT_BATCH_SIZE', 2)
    @patch('core.collections.models.batch_index_resources', Mock())
    def test_collection_head_references_changed_between_pages(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        source = OrganizationSourceFactory()
        concepts = [ConceptFactory(parent=source, names=1) for _ in range(5)]
        added = ConceptFactory(parent=source, names=1)
        collection.add_expressions({'expressions': [concept.uri for concept in concepts]}, collection.created_by)
        before, _ = self.export(collection)

        exported, _ = self.export(collection, self.on_page({
            'Serializing concepts 1 - 2...': lambda: collection.add_expressions(
                {'expressions': [added.uri]}, collection.created_by),
            'Serializing concepts 3 - 4...': lambda: collection.delete_references([concepts[4].uri]),
            'Serializing references 1 - 2...': lambda: collection.delete_references([concepts[3].uri]),
        }))

        self.assertEqual(len(before['concepts']), 5)
        self.assertEqual(len(before['references']), 5)
        self.assertEqual(exported['concepts'], before['concepts'])
        # a reference deleted before its page is read can't be exported; none is listed twice or added
        deleted = {concepts[3].uri, concepts[4].uri}
        self.assertEqual(
            exported['references'], [ref for ref in before['references'] if ref['expression'] not in deleted])
        self.assertEqual(collection.expansion.concepts.count(), 4)


class ExportLinkedNamesTest(OCLTestCase):
    """
    An export is one file for all its readers, so it looks up the names of public concepts and of those it holds itself.
    What's saved on a mapping is always in it.
    """
    @staticmethod
    def concept(source, name):
        return ConceptFactory(
            parent=source, public_access=source.public_access,
            names=[ConceptNameFactory.build(name=name, locale_preferred=True)])

    def exported_names(self, source, from_concept, to_concept, **saved):
        mapping = MappingFactory(parent=source, from_concept=from_concept, to_concept=to_concept)
        Mapping.objects.filter(versioned_object_id=mapping.id).update(
            **{'from_concept_name': None, 'to_concept_name': None, **saved})
        mapping.refresh_from_db()
        exported, _ = HeadExportSnapshotTest.export(source)
        data = next(item for item in exported['mappings'] if item['id'] == mapping.mnemonic)
        return [data.get(field) for field in (
            'from_concept_name', 'from_concept_name_resolved', 'to_concept_name', 'to_concept_name_resolved')]

    def test_export_of_a_public_source(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_VIEW)
        public = self.concept(source, 'Public name')
        private = self.concept(OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE), 'Private name')

        self.assertEqual(self.exported_names(source, public, private), [None, 'Public name', None, None])
        self.assertEqual(self.exported_names(source, private, public), [None, None, None, 'Public name'])
        self.assertEqual(
            self.exported_names(source, public, private, to_concept_name='Saved name'),
            [None, 'Public name', 'Saved name', None])

    def test_export_of_a_private_source(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        held = self.concept(source, 'Held name')
        private = self.concept(OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE), 'Private name')

        self.assertEqual(self.exported_names(source, held, private), [None, 'Held name', None, None])
        self.assertEqual(self.exported_names(source, private, held), [None, None, None, 'Held name'])

    def linked_both_ways(self, concept, **saved):
        """A mapping to `concept` and one from it, with no saved names: a public source's, for a collection to hold."""
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_VIEW)
        other = self.concept(source, 'Public name')
        mappings = [MappingFactory(parent=source, from_concept=other, to_concept=concept),
                    MappingFactory(parent=source, from_concept=concept, to_concept=other)]
        Mapping.objects.filter(versioned_object_id__in=[mapping.id for mapping in mappings]).update(
            **{'from_concept_name': None, 'to_concept_name': None, **saved})
        return [mapping.get_latest_version() for mapping in mappings]

    @staticmethod
    def collection(concepts, mappings, **kwargs):
        """A public collection version whose expansion holds exactly these rows."""
        collection = OrganizationCollectionFactory(public_access=ACCESS_TYPE_VIEW, **kwargs)
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.set(concepts)
        expansion.mappings.set(mappings)
        return collection

    def names_in_export(self, version, on_log=None):
        """
        (the names an export looks up for its concept linked to and from, its concepts' names): one it looks up from a
        private concept is always one of its own concepts' names.
        """
        exported, _ = HeadExportSnapshotTest.export(version, on_log)
        self.assertEqual(len(exported['mappings']), 2)
        to_mapping, from_mapping = sorted(exported['mappings'], key=lambda item: int(item['versioned_object_id']))
        looked_up = [to_mapping['to_concept_name_resolved'], from_mapping['from_concept_name_resolved']]
        written = [concept['display_name'] for concept in exported['concepts']]
        self.assertTrue(set(compact(looked_up)).issubset(written), (looked_up, written))
        return looked_up, written

    def private_concept(self, name='First name'):
        return self.concept(OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE), name)

    @staticmethod
    def rename(concept):
        HeadExportSnapshotTest.edit_concept(concept)
        return f'edited {concept.mnemonic}'

    def test_a_held_version_gives_its_own_name(self):
        for kwargs in ({}, {'version': 'v1', 'released': True}):
            with self.subTest(**kwargs):
                concept = self.private_concept()
                held = concept.get_latest_version()
                collection = self.collection([held], self.linked_both_ways(concept), **kwargs)
                self.assertEqual(self.names_in_export(collection), (['First name'] * 2, ['First name']))
                self.rename(concept)
                self.assertEqual(self.names_in_export(collection), (['First name'] * 2, ['First name']))

    def test_a_source_release_gives_its_own_version_s_name(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        concept, other = self.concept(source, 'First name'), self.concept(source, 'Other name')
        mappings = [MappingFactory(parent=source, from_concept=other, to_concept=concept),
                    MappingFactory(parent=source, from_concept=concept, to_concept=other)]
        release = OrganizationSourceFactory(
            organization=source.organization, mnemonic=source.mnemonic, version='v1', released=True,
            public_access=ACCESS_TYPE_NONE)
        for resource in (concept, *mappings):
            resource.get_latest_version().sources.add(release)
        self.rename(concept)
        self.assertEqual(self.names_in_export(release), (['First name'] * 2, ['First name']))

    def test_a_source_s_head_edited_during_its_export(self):
        source = OrganizationSourceFactory(public_access=ACCESS_TYPE_NONE)
        concept = self.concept(source, 'First name')
        mappings = [MappingFactory(parent=source, from_concept=self.private_concept(), to_concept=concept),
                    MappingFactory(parent=source, from_concept=concept, to_concept=self.private_concept())]
        self.assertEqual(len(mappings), 2)
        self.assertEqual(
            self.names_in_export(source, HeadExportSnapshotTest.on_page(
                {'Serializing mappings 1 - 2...': lambda: self.rename(concept)})),
            (['First name'] * 2, ['First name']))
        name = f'edited {concept.mnemonic}'
        self.assertEqual(self.names_in_export(source), ([name] * 2, [name]))

    def test_a_collection_s_head_holding_a_concept_edited_during_its_export(self):
        """It holds the concept's current row: once that's renamed, the name written is gone, so none is looked up"""
        for message, concept_name, looked_up in [
                ('Serializing concepts 1 - 1...', 'new', 'new'), ('Serializing mappings 1 - 2...', 'First name', None)]:
            with self.subTest(message=message):
                concept = self.private_concept()
                name = f'edited {concept.mnemonic}'
                collection = self.collection([concept], self.linked_both_ways(concept))
                self.assertEqual(
                    self.names_in_export(collection, HeadExportSnapshotTest.on_page(
                        {message: lambda: self.rename(concept)})),  # pylint: disable=cell-var-from-loop
                    ([name if looked_up else None] * 2, [name if concept_name == 'new' else concept_name]))

    def test_a_concept_that_leaves_or_joins_a_collection_s_head_during_its_export(self):
        concept = self.private_concept()
        held = concept.get_latest_version()
        collection = self.collection([held], self.linked_both_ways(concept))
        self.assertEqual(
            self.names_in_export(collection, HeadExportSnapshotTest.on_page(
                {'Serializing mappings 1 - 2...': lambda: collection.expansion.concepts.remove(held)})),
            (['First name'] * 2, ['First name']))
        self.assertEqual(
            self.names_in_export(collection, HeadExportSnapshotTest.on_page(
                {'Serializing mappings 1 - 2...': lambda: collection.expansion.concepts.add(held)})),
            ([None] * 2, []))

    def test_versions_that_agree_give_their_name_and_others_none(self):
        concept = self.private_concept()
        first = concept.get_latest_version()
        mappings = self.linked_both_ways(concept)
        self.rename(concept)
        second = concept.get_latest_version()
        name = f'edited {concept.mnemonic}'
        errors = Concept.create_new_version_for(
            concept.clone(), {'datatype': 'Numeric', 'names': [{'locale': 'en', 'name': name}]}, concept.created_by)
        self.assertFalse(errors)
        third = concept.get_latest_version()
        for held, looked_up in [
                ([], None), ([first], 'First name'), ([first, second], None), ([second, first], None),
                ([second, third], name), ([first, concept], name)]:  # the last holds the linked row itself
            with self.subTest(held=[row.version for row in held]):
                self.assertEqual(self.names_in_export(self.collection(held, mappings))[0], [looked_up] * 2)

    def test_a_link_to_a_version_takes_that_version_s_name_only(self):
        concept = self.private_concept()
        first = concept.get_latest_version()
        self.rename(concept)
        second = concept.get_latest_version()
        mappings = self.linked_both_ways(first)
        self.assertEqual(self.names_in_export(self.collection([first, second], mappings))[0], ['First name'] * 2)
        self.assertEqual(self.names_in_export(self.collection([second], mappings))[0], [None] * 2)

    def test_a_saved_name_shows_whatever_the_export_holds(self):
        concept = self.private_concept()
        mappings = self.linked_both_ways(concept, from_concept_name='Saved from', to_concept_name='Saved to')
        self.rename(concept)
        exported, _ = HeadExportSnapshotTest.export(self.collection([], mappings))
        for item in exported['mappings']:
            self.assertEqual([item['from_concept_name'], item['to_concept_name']], ['Saved from', 'Saved to'])

    def test_a_batch_takes_the_same_number_of_queries_for_more_links(self):
        concepts = [self.private_concept(f'Name {index}') for index in range(4)]
        held = [concept.get_latest_version() for concept in concepts]
        exported_names = {row.id: hash(row.display_name) for row in held}
        ids = [mapping.id for concept in concepts for mapping in self.linked_both_ways(concept)]
        for count in (2, 8):
            mappings = list(Mapping.objects.filter(id__in=ids[:count]).select_related('from_concept', 'to_concept'))
            with self.subTest(count=count), self.assertNumQueries(4):
                Mapping.load_export_links(mappings, exported_names)


class HeadExportSnapshotTransactionTest(OCLAPITransactionTestCase):
    def test_snapshot_reads_in_one_read_only_repeatable_read_transaction(self):
        """
        Outside a transaction, as in the export task, the snapshot's member lookups share one read-only REPEATABLE READ
        transaction; the key's timestamp is read before it, and the pages after it
        """
        source = OrganizationSourceFactory()
        ConceptFactory(parent=source, names=1)
        seen = []

        def record(label):
            with connection.cursor() as cursor:
                cursor.execute('SHOW transaction_isolation')
                isolation = cursor.fetchone()[0]
                cursor.execute('SHOW transaction_read_only')
                seen.append((label, isolation, cursor.fetchone()[0], connection.in_atomic_block))

        def timestamp():
            record('timestamp')
            return timezone.now()

        def lookup_chunks(items, size):
            record('lookup')
            return chunks(items, size)

        with patch.object(Source, 'last_child_update', new_callable=PropertyMock, side_effect=timestamp), \
                patch('core.common.utils.chunks', side_effect=lookup_chunks):
            exported, _ = HeadExportSnapshotTest.export(source)

        self.assertEqual(seen[:2], [
            ('timestamp', 'read committed', 'off', False), ('lookup', 'repeatable read', 'on', True)])
        self.assertEqual(seen[-1], ('lookup', 'read committed', 'off', False))
        self.assertEqual(len(exported['concepts']), 1)
        self.assertTrue(transaction.get_autocommit())


@tag('es')
class BaseModelTest(OCLTestCase):
    @staticmethod
    def get_indexing_settings():
        return {name: getattr(settings, name) for name in INDEXING_SETTINGS}

    @override_settings(ES_SYNC=True, ELASTICSEARCH_DSL_AUTOSYNC=True, ELASTICSEARCH_DSL_AUTO_REFRESH=True)
    def test_resume_indexing_puts_back_what_pause_found(self):
        Concept.pause_indexing()
        Mapping.pause_indexing()  # nested: keeps what the first one found
        self.assertEqual(set(self.get_indexing_settings().values()), {False})

        Mapping.resume_indexing()  # the outer pause is still open
        self.assertEqual(set(self.get_indexing_settings().values()), {False})

        Concept.resume_indexing()
        self.assertEqual(set(self.get_indexing_settings().values()), {True})

        Mapping.resume_indexing()  # nothing paused: no change
        self.assertEqual(set(self.get_indexing_settings().values()), {True})

    @override_settings(ES_SYNC=True, ELASTICSEARCH_DSL_AUTOSYNC=True, ELASTICSEARCH_DSL_AUTO_REFRESH=True)
    def test_overlapping_pauses_across_threads(self):
        errors, barrier = [], threading.Barrier(8)

        def pause_and_resume():
            try:
                barrier.wait()
                for _ in range(200):
                    Concept.pause_indexing()
                    Concept.resume_indexing()
            except Exception as ex:  # pylint: disable=broad-except
                errors.append(ex)

        threads = [threading.Thread(target=pause_and_resume) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(set(self.get_indexing_settings().values()), {True})

    @override_settings(ES_SYNC=False, ELASTICSEARCH_DSL_AUTOSYNC=False, ELASTICSEARCH_DSL_AUTO_REFRESH=True)
    def test_resume_indexing_leaves_indexing_off_when_it_was(self):
        Concept.pause_indexing()
        Concept.resume_indexing()

        self.assertEqual(self.get_indexing_settings(), {
            'ES_SYNC': False, 'ELASTICSEARCH_DSL_AUTOSYNC': False, 'ELASTICSEARCH_DSL_AUTO_REFRESH': True})

    @staticmethod
    def get_mapping_clone():
        mapping = MappingFactory()
        cloned_mapping = mapping.clone(mapping.created_by)
        cloned_mapping.extras = {'foo': 'bar'}
        return mapping, cloned_mapping

    def test_save_as_new_version_leaves_indexing_as_it_found_it(self):
        before = self.get_indexing_settings()
        mapping, cloned_mapping = self.get_mapping_clone()

        self.assertEqual(cloned_mapping.save_as_new_version(mapping.created_by), {})
        self.assertEqual(self.get_indexing_settings(), before)

    def test_save_as_new_version_inside_a_pause_leaves_it_open(self):
        before = self.get_indexing_settings()
        mapping, cloned_mapping = self.get_mapping_clone()

        Concept.pause_indexing()
        try:
            self.assertEqual(cloned_mapping.save_as_new_version(mapping.created_by), {})
            self.assertEqual(set(self.get_indexing_settings().values()), {False})
        finally:
            Concept.resume_indexing()
        self.assertEqual(self.get_indexing_settings(), before)

    def test_save_as_new_version_failing_before_its_pause_leaves_an_open_one(self):
        before = self.get_indexing_settings()
        mapping, cloned_mapping = self.get_mapping_clone()

        Concept.pause_indexing()
        try:
            with patch.object(
                    Mapping, '_lock_and_get_latest_versions', side_effect=DjangoValidationError({'foo': ['bar']})):
                self.assertEqual(cloned_mapping.save_as_new_version(mapping.created_by), {'foo': ['bar']})
            self.assertEqual(set(self.get_indexing_settings().values()), {False})
        finally:
            Concept.resume_indexing()
        self.assertEqual(self.get_indexing_settings(), before)

    def test_is_public_access(self):
        for value in ('View', 'view', 'Edit', 'EDIT'):
            self.assertTrue(BaseModel.is_public_access(value), value)
        for value in ('None', None, ''):
            self.assertFalse(BaseModel.is_public_access(value), value)
        # the stored values a queryset reads as public are those it reads as public
        for value in BaseModel.PUBLIC_ACCESS_VALUES:
            self.assertTrue(BaseModel.is_public_access(value), value)
        self.assertTrue(OrganizationSourceFactory(public_access='Edit').public_can_view)

    def test_model_name(self):
        self.assertEqual(Concept().model_name, 'Concept')
        self.assertEqual(Source().model_name, 'Source')

    def test_app_name(self):
        self.assertEqual(Concept().app_name, 'concepts')
        self.assertEqual(Source().app_name, 'sources')

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[])
    def test_batch_index_full_streams_batches_without_parallel_bulk(self, parallel_bulk_mock):
        ordered_queryset = MagicMock()

        def get_batch(batch_slice):
            if batch_slice == slice(0, 500, None):
                return [1, 2]
            return []

        ordered_queryset.__getitem__.side_effect = get_batch

        queryset = Mock()
        queryset.order_by.return_value = ordered_queryset
        queryset.prefetch_related.return_value = queryset
        queryset.select_related.return_value = queryset

        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)

        BaseModel.batch_index_full(False, queryset, document, None, None)

        queryset.order_by.assert_called_with('-id')
        self.assertEqual(ordered_queryset.__getitem__.call_args_list, [
            call(slice(0, 500, None)),
            call(slice(500, 1000, None)),
        ])
        doc_instance._get_actions.assert_called_once_with([1, 2], 'index')  # pylint: disable=protected-access
        parallel_bulk_mock.assert_called_once_with(
            doc_instance._get_connection.return_value,  # pylint: disable=protected-access
            doc_instance._get_actions.return_value,  # pylint: disable=protected-access
            raise_on_error=False
        )

    @staticmethod
    def get_batched_full_index_mocks(batches):
        """queryset/document mocks for batch_index_full whose 500-slices are `batches`."""
        def get_batch(batch_slice):
            index = batch_slice.start // 500
            return batches[index] if index < len(batches) else []

        ordered_queryset = MagicMock()
        ordered_queryset.__getitem__.side_effect = get_batch

        queryset = Mock()
        queryset.order_by.return_value = ordered_queryset
        queryset.prefetch_related.return_value = queryset
        queryset.select_related.return_value = queryset

        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)
        document.__name__ = 'ConceptDocument'
        return queryset, doc_instance, document

    @staticmethod
    def get_bulk_failures(ids, status=429, error_type='cluster_block_exception', reason=None):
        """What the ES bulk helpers yield (raise_on_error=False) for items of `ids` that failed."""
        reason = reason or ('index [concepts] blocked by: [TOO_MANY_REQUESTS/12/disk usage exceeded flood-stage '
                            'watermark, index has read-only-allow-delete block];')
        return [
            (False, {'update': {'_index': 'concepts', '_id': str(_id), 'status': status,
                                'error': {'type': error_type, 'reason': reason}}})
            for _id in ids
        ]

    @staticmethod
    def get_actions_batches(doc_instance):
        return [args[0][0] for args in doc_instance._get_actions.call_args_list]  # pylint: disable=protected-access

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[])
    def test_batch_index_full_refreshes_once_after_the_last_batch(self, parallel_bulk_mock):
        queryset, doc_instance, document = self.get_batched_full_index_mocks([[1, 2], [3]])
        doc_instance.django.auto_refresh = True

        BaseModel.batch_index_full(False, queryset, document, None, None)

        self.assertEqual(parallel_bulk_mock.call_count, 2)
        for bulk_call in parallel_bulk_mock.call_args_list:
            self.assertNotIn('refresh', bulk_call[1])
        doc_instance._index.refresh.assert_called_once_with()  # pylint: disable=protected-access

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[])
    def test_batch_index_full_can_skip_the_refresh(self, parallel_bulk_mock):
        queryset, doc_instance, document = self.get_batched_full_index_mocks([[1, 2]])
        doc_instance.django.auto_refresh = True

        BaseModel.batch_index_full(False, queryset, document, None, None, refresh=False)

        self.assertNotIn('refresh', parallel_bulk_mock.call_args[1])
        doc_instance._index.refresh.assert_not_called()  # pylint: disable=protected-access

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[])
    def test_batch_index_full_does_not_refresh_when_nothing_was_sent(self, _):
        queryset, doc_instance, document = self.get_batched_full_index_mocks([])
        doc_instance.django.auto_refresh = True

        BaseModel.batch_index_full(False, queryset, document, None, None)

        doc_instance._index.refresh.assert_not_called()  # pylint: disable=protected-access

    @override_settings(TEST_MODE=False)
    def test_batch_index_full_refreshes_even_when_a_batch_failed(self):
        queryset, doc_instance, document = self.get_batched_full_index_mocks([[1, 2], [3]])
        doc_instance.django.auto_refresh = True

        with patch('core.common.models.parallel_bulk', side_effect=[Exception('mapping conflict'), []]), \
                patch('core.common.models.ERRBIT_LOGGER'):
            with self.assertRaises(BatchIndexingError):
                BaseModel.batch_index_full(False, queryset, document, None, None)

        doc_instance._index.refresh.assert_called_once_with()  # pylint: disable=protected-access

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[])
    def test_batch_index_full_refresh_error_does_not_fail_the_run(self, _):
        queryset, doc_instance, document = self.get_batched_full_index_mocks([[1, 2]])
        doc_instance.django.auto_refresh = True
        doc_instance._index.refresh.side_effect = Exception('timeout')  # pylint: disable=protected-access

        summary = BaseModel.batch_index_full(False, queryset, document, None, None)

        self.assertEqual(summary['failed_batches'], 0)
        self.assertEqual(summary['docs'], 2)

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[])
    def test_batch_index_partial_by_ids_refreshes_once_after_the_last_batch(self, parallel_bulk_mock):
        id_queryset = MagicMock()
        id_queryset.query.combinator = None
        id_queryset.__getitem__.return_value = [2, 1]
        id_queryset.filter.return_value.__getitem__.return_value = []
        queryset = Mock()
        queryset.order_by.return_value.values_list.return_value = id_queryset
        doc_instance = Mock()
        doc_instance.django.auto_refresh = True
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)

        BaseModel.batch_index_partial_by_ids(queryset, document, lambda ids: iter([]))

        self.assertNotIn('refresh', parallel_bulk_mock.call_args[1])
        doc_instance._index.refresh.assert_called_once_with()  # pylint: disable=protected-access
        id_queryset.filter.assert_called_once_with(id__lt=1)

    def _paged_ids(self, queryset):
        pages = []

        def get_actions(ids):
            pages.append(list(ids))
            return iter([])

        with override_settings(TEST_MODE=False), patch('core.common.models.INDEX_BATCH_SIZE', 2), \
                patch('core.common.models.BatchIndexRun.bulk'):
            BaseModel.batch_index_partial_by_ids(queryset, ConceptDocument, get_actions, refresh=False)
        return pages

    def test_batch_index_partial_by_ids_pages_by_keyset(self):
        source = OrganizationSourceFactory()
        concepts = [ConceptFactory(parent=source) for _ in range(5)]
        ids = sorted((concept.id for concept in concepts), reverse=True)

        self.assertEqual(self._paged_ids(Concept.objects.filter(id__in=ids)), [ids[0:2], ids[2:4], ids[4:]])

    def test_batch_index_partial_by_ids_pages_a_union_by_offset(self):
        source = OrganizationSourceFactory()
        concepts = [ConceptFactory(parent=source) for _ in range(5)]
        ids = sorted((concept.id for concept in concepts), reverse=True)
        queryset = Concept.objects.filter(id__in=ids[:3]).union(Concept.objects.filter(id__in=ids[3:]))

        self.assertEqual(self._paged_ids(queryset), [ids[0:2], ids[2:4], ids[4:]])

    @override_settings(TEST_MODE=False)
    def test_batch_index_full_continues_remaining_batches_after_error(self):
        # A failing batch must not abort the remaining batches (ocl_issues#2694), and must still fail the run once
        # they've all been attempted (ocl_online#241).
        queryset, doc_instance, document = self.get_batched_full_index_mocks([[1, 2], [3]])

        with patch('core.common.models.parallel_bulk', side_effect=[Exception('mapping conflict'), []]), \
                patch('core.common.models.ERRBIT_LOGGER') as errbit_mock:
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_full(False, queryset, document, None, None)

        self.assertEqual(doc_instance._get_actions.call_args_list, [  # pylint: disable=protected-access
            call([1, 2], 'index'),
            call([3], 'index'),
        ])
        errbit_mock.log.assert_called_once()
        self.assertEqual(
            str(context.exception),
            'ConceptDocument indexing failed: 1 of 2 batch(es) and 2 of 3 document(s) failed to index'
        )
        self.assertEqual(
            context.exception.summary, {'batches': 2, 'failed_batches': 1, 'docs': 3, 'failed_docs': 2})
        self.assertFalse(context.exception.rejected)

    @override_settings(TEST_MODE=False)
    def test_batch_index_full_logs_first_item_errors_without_documents(self):
        queryset, _, document = self.get_batched_full_index_mocks([list(range(1, 8))])
        errors = [
            {'index': {'_index': 'concepts', '_id': str(_id), 'status': 400,
                       'error': {'type': 'mapper_parsing_exception', 'reason': f'failed to parse field [x] of {_id}'},
                       'data': {'id': _id, '_embeddings': {'vector': [0.123456789] * 3}}}}
            for _id in range(1, 8)
        ]

        with patch('core.common.models.parallel_bulk', return_value=[(False, e) for e in errors]) as bulk_mock, \
                patch('core.common.models.ERRBIT_LOGGER') as errbit_mock, \
                patch('core.common.models.logger') as logger_mock, \
                patch('core.common.models.time.sleep') as sleep_mock:
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_full(False, queryset, document, None, None)

        sleep_mock.assert_not_called()  # a mapping error isn't worth a retry
        self.assertEqual(bulk_mock.call_count, 1)
        message = logger_mock.error.call_args[0][0]
        self.assertTrue(message.startswith(
            'ConceptDocument batch (start=0, size=7) failed to index 7 document(s): '
            '7 document(s) failed to index, first 5: '
        ))
        for _id in range(1, 6):
            self.assertIn(
                str({'id': str(_id), 'status': 400, 'type': 'mapper_parsing_exception',
                     'reason': f'failed to parse field [x] of {_id}'}),
                message
            )
        self.assertNotIn("'id': '6'", message)
        self.assertNotIn('0.123456789', message)
        self.assertNotIn('_embeddings', message)
        errbit_exception = errbit_mock.log.call_args[0][0]
        self.assertIsInstance(errbit_exception, BatchIndexingError)
        self.assertEqual(str(errbit_exception), message)
        self.assertEqual(context.exception.summary, {'batches': 1, 'failed_batches': 1, 'docs': 7, 'failed_docs': 7})

    @override_settings(TEST_MODE=False)
    def test_batch_index_full_retries_bulk_request_rejected_by_circuit_breaker(self):
        from elastic_transport import ApiResponseMeta, HttpHeaders, NodeConfig
        from elasticsearch import ApiError
        queryset, doc_instance, document = self.get_batched_full_index_mocks([[1, 2]])
        meta = ApiResponseMeta(
            status=429, http_version='1.1', headers=HttpHeaders(), duration=0.0, node=NodeConfig('http', 'es', 9200))
        rejection = ApiError(
            'circuit_breaking_exception', meta=meta, body={'error': {'type': 'circuit_breaking_exception'}})

        with patch('core.common.models.parallel_bulk', side_effect=[rejection, []]) as bulk_mock, \
                patch('core.common.models.ERRBIT_LOGGER') as errbit_mock, \
                patch('core.common.models.time.sleep') as sleep_mock:
            summary = BaseModel.batch_index_full(False, queryset, document, None, None)

        self.assertEqual(bulk_mock.call_count, 2)
        self.assertEqual(self.get_actions_batches(doc_instance), [[1, 2]] * 2)
        sleep_mock.assert_called_once_with(10)
        errbit_mock.log.assert_not_called()
        self.assertEqual(summary, {'batches': 1, 'failed_batches': 0, 'docs': 2, 'failed_docs': 0})

    @override_settings(TEST_MODE=False)
    def test_batch_index_full_gives_one_attempt_per_batch_while_es_keeps_rejecting(self):
        # Once a batch has outlasted its retries, later batches don't each wait the whole backoff again: a
        # read-only index should fail a LOINC-size run in minutes. The first batch ES takes resets that.
        queryset, doc_instance, document = self.get_batched_full_index_mocks([[1, 2], [3], [4], [5]])
        results = [self.get_bulk_failures([1, 2])] * 5 + [
            self.get_bulk_failures([3]), [], self.get_bulk_failures([5]), []
        ]

        with patch('core.common.models.parallel_bulk', side_effect=results), \
                patch('core.common.models.ERRBIT_LOGGER'), patch('core.common.models.time.sleep') as sleep_mock:
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_full(False, queryset, document, None, None)

        self.assertEqual(self.get_actions_batches(doc_instance), [[1, 2]] * 5 + [[3], [4], [5], [5]])
        self.assertEqual([args[0][0] for args in sleep_mock.call_args_list], [10, 20, 40, 80, 10])
        self.assertTrue(context.exception.rejected)
        self.assertEqual(context.exception.summary, {'batches': 4, 'failed_batches': 2, 'docs': 5, 'failed_docs': 3})
        self.assertEqual(
            str(context.exception),
            'ConceptDocument indexing failed: 2 of 4 batch(es) and 3 of 5 document(s) failed to index, '
            '2 batch(es) still rejected by Elasticsearch after retries'
        )

    @override_settings(TEST_MODE=False)
    def test_batch_index_full_with_no_failures_is_unchanged(self):
        ordered_queryset = MagicMock()
        ordered_queryset.__getitem__.side_effect = lambda s: [1, 2] if s == slice(0, 500, None) else []

        queryset = Mock()
        queryset.order_by.return_value = ordered_queryset
        queryset.prefetch_related.return_value = queryset
        queryset.select_related.return_value = queryset

        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)
        document.__name__ = 'ConceptDocument'

        with patch('core.common.models.parallel_bulk', return_value=[]), \
                patch('core.common.models.ERRBIT_LOGGER') as errbit_mock:
            summary = BaseModel.batch_index_full(False, queryset, document, None, None)

        self.assertEqual(self.get_actions_batches(doc_instance), [[1, 2]])
        errbit_mock.log.assert_not_called()
        self.assertEqual(summary, {'batches': 1, 'failed_batches': 0, 'docs': 2, 'failed_docs': 0})

    @override_settings(TEST_MODE=False)
    def test_batch_index_full_single_batch_is_one_retried_batch(self):
        queryset = Mock()
        queryset.all.return_value = [1, 2, 3]
        doc_instance = Mock()
        doc_instance.django.auto_refresh = True
        document = Mock(return_value=doc_instance)
        document.__name__ = 'ConceptDocument'

        with patch('core.common.models.streaming_bulk', side_effect=[self.get_bulk_failures([2]), []]) as bulk_mock, \
                patch('core.common.models.parallel_bulk') as parallel_bulk_mock, \
                patch('core.common.models.time.sleep') as sleep_mock:
            summary = BaseModel.batch_index_full(True, queryset, document, None, None, parallel=False)

        parallel_bulk_mock.assert_not_called()
        self.assertEqual(bulk_mock.call_args_list, [call(
            doc_instance._get_connection.return_value,  # pylint: disable=protected-access
            doc_instance._get_actions.return_value,  # pylint: disable=protected-access
            raise_on_error=False
        )] * 2)
        doc_instance._index.refresh.assert_called_once_with()  # pylint: disable=protected-access
        self.assertEqual(self.get_actions_batches(doc_instance), [[1, 2, 3]] * 2)
        sleep_mock.assert_called_once_with(10)
        self.assertEqual(summary, {'batches': 1, 'failed_batches': 0, 'docs': 3, 'failed_docs': 0})

    def test_batch_index_routes_append_source_version_partial_doc(self):
        queryset, document = Mock(), Mock()
        with patch.object(BaseModel, 'batch_index_source_version_append') as append_mock:
            with patch.object(BaseModel, 'batch_index_partial') as partial_mock:
                with patch.object(BaseModel, 'batch_index_full') as full_mock:
                    BaseModel.batch_index(
                        queryset, document,
                        partial_doc={'_append_source_version': 'v1', 'is_in_latest_source_version': True}
                    )
        append_mock.assert_called_once_with(queryset, document, 'v1', True, False, True, None)
        partial_mock.assert_not_called()
        full_mock.assert_not_called()

    def test_batch_index_routes_the_verified_flag_of_a_partial_doc_to_the_scripted_append(self):
        queryset, document = Mock(), Mock()
        with patch.object(BaseModel, 'batch_index_source_version_append') as append_mock:
            BaseModel.batch_index(
                queryset, document,
                partial_doc={'_append_source_version': 'v1', 'is_in_latest_source_version': True, 'verified': True}
            )
        append_mock.assert_called_once_with(queryset, document, 'v1', True, False, True, True)

    def test_batch_index_routes_flag_only_partial_doc_to_scripted_append(self):
        queryset, document = Mock(), Mock()
        with patch.object(BaseModel, 'batch_index_source_version_append') as append_mock:
            with patch.object(BaseModel, 'batch_index_partial') as partial_mock:
                with patch.object(BaseModel, 'batch_index_full') as full_mock:
                    BaseModel.batch_index(queryset, document, partial_doc={'is_in_latest_source_version': True})
        append_mock.assert_called_once_with(queryset, document, None, True, False, True, None)
        partial_mock.assert_not_called()
        full_mock.assert_not_called()

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[])
    def test_batch_index_partial_streams_batches_without_parallel_bulk(self, parallel_bulk_mock):
        # The document bulk helper stores index metadata on protected members.
        ids_queryset = MagicMock()

        def get_batch(batch_slice):
            if batch_slice == slice(0, 500, None):
                return [10, 11]
            return []

        ids_queryset.__getitem__.side_effect = get_batch

        queryset = Mock()
        ordered_queryset = Mock()
        ordered_queryset.values_list.return_value = ids_queryset
        queryset.order_by.return_value = ordered_queryset

        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)

        BaseModel.batch_index_partial(queryset, document, False, {'flag': True})

        queryset.order_by.assert_called_once_with('-id')
        ordered_queryset.values_list.assert_called_once_with('id', flat=True)
        self.assertEqual(ids_queryset.__getitem__.call_args_list, [
            call(slice(0, 500, None)),
            call(slice(500, 1000, None)),
        ])
        bulk_calls = parallel_bulk_mock.call_args_list
        self.assertEqual(len(bulk_calls), 1)
        self.assertEqual(
            bulk_calls[0].args[0], doc_instance._get_connection.return_value)  # pylint: disable=protected-access
        self.assertEqual(list(bulk_calls[0].args[1]), [
            {
                '_op_type': 'update',
                '_index': doc_instance._index._name,  # pylint: disable=protected-access
                '_id': 10,
                'doc': {'flag': True},
            },
            {
                '_op_type': 'update',
                '_index': doc_instance._index._name,  # pylint: disable=protected-access
                '_id': 11,
                'doc': {'flag': True},
            }
        ])
        self.assertEqual([call.kwargs for call in bulk_calls], [{'raise_on_error': False}])

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[(False, {'update': {'_id': 11, 'status': 404}})])
    def test_batch_index_partial_full_indexes_missing_docs_instead_of_upserting(self, _):
        ids_queryset = MagicMock()
        ids_queryset.__getitem__.side_effect = lambda s: [10, 11] if s == slice(0, 500, None) else []

        queryset = Mock()
        ordered_queryset = Mock()
        ordered_queryset.values_list.return_value = ids_queryset
        queryset.order_by.return_value = ordered_queryset
        missing_queryset = Mock()
        queryset.filter.return_value = missing_queryset

        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)

        with patch.object(BaseModel, 'batch_index_full') as batch_index_full_mock:
            BaseModel.batch_index_partial(queryset, document, False, {'public_can_view': False})

        queryset.filter.assert_called_once_with(id__in={11})
        batch_index_full_mock.assert_called_once_with(
            single_batch=False, queryset=missing_queryset, document=document, prefetch=[], select_related=[],
            refresh=False
        )

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[])
    def test_batch_index_source_version_append_streams_batches_without_parallel_bulk(self, parallel_bulk_mock):
        ids_queryset = MagicMock()

        def get_batch(batch_slice):
            if batch_slice == slice(0, 500, None):
                return [10, 11]
            return []

        ids_queryset.__getitem__.side_effect = get_batch

        queryset = Mock()
        ordered_queryset = Mock()
        ordered_queryset.values_list.return_value = ids_queryset
        queryset.order_by.return_value = ordered_queryset

        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)

        BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        bulk_calls = parallel_bulk_mock.call_args_list
        self.assertEqual(len(bulk_calls), 1)
        actions = list(bulk_calls[0].args[1])
        expected_script = {
            'source': ESScript.APPEND_SOURCE_VERSION_SCRIPT,
            'params': {'version': 'v1', 'is_in_latest_source_version': True}
        }
        self.assertEqual(actions, [
            {
                '_op_type': 'update',
                '_index': doc_instance._index._name,  # pylint: disable=protected-access
                '_id': 10,
                'retry_on_conflict': 3,
                'script': expected_script,
            },
            {
                '_op_type': 'update',
                '_index': doc_instance._index._name,  # pylint: disable=protected-access
                '_id': 11,
                'retry_on_conflict': 3,
                'script': expected_script,
            }
        ])
        for action in actions:
            self.assertNotIn('doc_as_upsert', action)
            self.assertNotIn('upsert', action)

    @override_settings(TEST_MODE=False)
    @patch('core.common.models.parallel_bulk', return_value=[(False, {'update': {'_id': 11, 'status': 404}})])
    def test_batch_index_source_version_append_falls_back_to_full_index_for_missing_docs(self, _):
        ids_queryset = MagicMock()
        ids_queryset.__getitem__.side_effect = lambda s: [10, 11] if s == slice(0, 500, None) else []

        queryset = Mock()
        ordered_queryset = Mock()
        ordered_queryset.values_list.return_value = ids_queryset
        queryset.order_by.return_value = ordered_queryset
        missing_queryset = Mock()
        queryset.filter.return_value = missing_queryset

        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)

        with patch.object(BaseModel, 'batch_index_full') as batch_index_full_mock:
            BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        queryset.filter.assert_called_once_with(id__in={11})
        batch_index_full_mock.assert_called_once_with(
            single_batch=False, queryset=missing_queryset, document=document, prefetch=[], select_related=[],
            refresh=False
        )

    @override_settings(TEST_MODE=False)
    def test_batch_index_source_version_append_continues_remaining_batches_after_bulk_error(self):
        # A BulkIndexError (missing docs) on an earlier batch must not stop later batches
        # from being attempted.
        ids_queryset = MagicMock()

        def get_batch(batch_slice):
            if batch_slice == slice(0, 500, None):
                return [10, 11]
            if batch_slice == slice(500, 1000, None):
                return [20]
            return []

        ids_queryset.__getitem__.side_effect = get_batch

        queryset = Mock()
        ordered_queryset = Mock()
        ordered_queryset.values_list.return_value = ids_queryset
        queryset.order_by.return_value = ordered_queryset
        missing_queryset = Mock()
        queryset.filter.return_value = missing_queryset

        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)

        with patch('core.common.models.parallel_bulk', side_effect=[
            [(False, {'update': {'_id': 11, 'status': 404}})], []
        ]) as bulk_mock, patch.object(BaseModel, 'batch_index_full') as batch_index_full_mock:
            BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        self.assertEqual(bulk_mock.call_count, 2)
        queryset.filter.assert_called_once_with(id__in={11})
        batch_index_full_mock.assert_called_once_with(
            single_batch=False, queryset=missing_queryset, document=document, prefetch=[], select_related=[],
            refresh=False
        )

    @override_settings(TEST_MODE=False)
    def test_batch_index_source_version_append_fails_on_real_errors(self):
        ids_queryset = MagicMock()
        ids_queryset.__getitem__.side_effect = lambda s: [10] if s == slice(0, 500, None) else []

        queryset = Mock()
        ordered_queryset = Mock()
        ordered_queryset.values_list.return_value = ids_queryset
        queryset.order_by.return_value = ordered_queryset

        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        document = Mock(return_value=doc_instance)
        results = [(False, {'update': {'_id': 10, 'status': 500}})]

        with patch('core.common.models.parallel_bulk', return_value=results), \
                patch.object(BaseModel, 'batch_index_full') as batch_index_full_mock, \
                patch('core.common.models.ERRBIT_LOGGER'), patch('core.common.models.time.sleep') as sleep_mock:
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        batch_index_full_mock.assert_not_called()
        sleep_mock.assert_not_called()
        self.assertFalse(context.exception.rejected)
        self.assertEqual(context.exception.summary, {'batches': 1, 'failed_batches': 1, 'docs': 1, 'failed_docs': 1})

    @staticmethod
    def get_append_mocks(ids):
        ids_queryset = MagicMock()
        ids_queryset.__getitem__.side_effect = lambda s: ids if s == slice(0, 500, None) else []
        queryset = Mock()
        ordered_queryset = Mock()
        ordered_queryset.values_list.return_value = ids_queryset
        queryset.order_by.return_value = ordered_queryset
        doc_instance = Mock()
        doc_instance.django.auto_refresh = False
        doc_instance.django.queryset_pagination = None
        doc_instance._index._name = 'concepts'  # pylint: disable=protected-access
        document = Mock(return_value=doc_instance)
        document.__name__ = 'ConceptDocument'
        return queryset, doc_instance, document

    @override_settings(TEST_MODE=False)
    def test_batch_index_source_version_append_retries_read_only_index_then_succeeds(self):
        queryset, _, document = self.get_append_mocks([10, 11])
        actions_sent = []

        def bulk(client, actions, **kwargs):  # pylint: disable=unused-argument
            actions_sent.append([action['_id'] for action in actions])
            if len(actions_sent) == 1:
                return self.get_bulk_failures([10, 11])
            if len(actions_sent) == 2:
                return self.get_bulk_failures([11], error_type='es_rejected_execution_exception', reason='queue full')
            return []

        with patch('core.common.models.parallel_bulk', side_effect=bulk), \
                patch.object(BaseModel, 'batch_index_full') as batch_index_full_mock, \
                patch('core.common.models.ERRBIT_LOGGER') as errbit_mock, \
                patch('core.common.models.logger') as logger_mock, \
                patch('core.common.models.time.sleep') as sleep_mock:
            summary = BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        self.assertEqual(actions_sent, [[10, 11]] * 3)  # every retry re-sends the whole batch
        self.assertEqual([args[0][0] for args in sleep_mock.call_args_list], [10, 20])
        self.assertEqual(logger_mock.warning.call_count, 2)
        self.assertIn('cluster_block_exception', logger_mock.warning.call_args_list[0][0][2])
        logger_mock.error.assert_not_called()
        errbit_mock.log.assert_not_called()
        batch_index_full_mock.assert_not_called()
        self.assertEqual(summary, {'batches': 1, 'failed_batches': 0, 'docs': 2, 'failed_docs': 0})

    @override_settings(TEST_MODE=False, ES_BULK_RETRY_MAX_ATTEMPTS=3)
    def test_batch_index_source_version_append_fails_rejected_when_index_stays_read_only(self):
        queryset, _, document = self.get_append_mocks([10, 11])

        with patch('core.common.models.parallel_bulk', return_value=self.get_bulk_failures([10, 11])) as bulk_mock, \
                patch.object(BaseModel, 'batch_index_full') as batch_index_full_mock, \
                patch('core.common.models.ERRBIT_LOGGER') as errbit_mock, \
                patch('core.common.models.time.sleep') as sleep_mock:
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        self.assertEqual(bulk_mock.call_count, 3)
        self.assertEqual([args[0][0] for args in sleep_mock.call_args_list], [10, 20])
        batch_index_full_mock.assert_not_called()
        errbit_mock.log.assert_called_once()
        self.assertIn('read-only-allow-delete', str(errbit_mock.log.call_args[0][0]))
        self.assertTrue(context.exception.rejected)
        self.assertEqual(context.exception.summary, {'batches': 1, 'failed_batches': 1, 'docs': 2, 'failed_docs': 2})

    @override_settings(TEST_MODE=False)
    def test_batch_index_source_version_append_indexes_missing_docs_before_failing_on_real_errors(self):
        # One doc missing from ES (404) and one real error: the missing doc still gets its full index.
        queryset, _, document = self.get_append_mocks([10, 11])
        missing_queryset = Mock()
        queryset.filter.return_value = missing_queryset
        results = [(False, {'update': {'_id': '11', 'status': 404}})] + self.get_bulk_failures(
            [10], status=400, error_type='mapper_parsing_exception', reason='failed to parse')

        with patch('core.common.models.parallel_bulk', return_value=results), \
                patch.object(BaseModel, 'batch_index_full') as batch_index_full_mock, \
                patch('core.common.models.ERRBIT_LOGGER'), patch('core.common.models.time.sleep') as sleep_mock:
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        queryset.filter.assert_called_once_with(id__in={'11'})
        batch_index_full_mock.assert_called_once_with(
            single_batch=False, queryset=missing_queryset, document=document, prefetch=[], select_related=[],
            refresh=False
        )
        sleep_mock.assert_not_called()
        self.assertFalse(context.exception.rejected)
        self.assertEqual(context.exception.summary, {'batches': 1, 'failed_batches': 1, 'docs': 2, 'failed_docs': 1})

    @override_settings(TEST_MODE=False)
    def test_batch_index_source_version_append_counts_missing_docs_whose_full_index_failed(self):
        queryset, _, document = self.get_append_mocks([10, 11])
        results = [(False, {'update': {'_id': '11', 'status': 404}})] + self.get_bulk_failures(
            [10], status=400, error_type='mapper_parsing_exception', reason='failed to parse')

        with patch('core.common.models.parallel_bulk', return_value=results), \
                patch.object(BaseModel, 'batch_index_full', side_effect=BatchIndexingError(
                    'ConceptDocument indexing failed',
                    {'batches': 1, 'failed_batches': 1, 'docs': 1, 'failed_docs': 1})) as batch_index_full_mock, \
                patch('core.common.models.ERRBIT_LOGGER'):
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        batch_index_full_mock.assert_called_once()
        self.assertEqual(context.exception.summary, {'batches': 1, 'failed_batches': 1, 'docs': 2, 'failed_docs': 2})

    @override_settings(TEST_MODE=False)
    def test_batch_index_source_version_append_keeps_rejection_from_missing_docs_full_index(self):
        # A 400 next to missing docs whose full index ES then rejected: the run still counts as rejected, so the task
        # doesn't fall back to a full reindex against an index that refuses writes.
        queryset, _, document = self.get_append_mocks([10, 11, 12])
        results = [(False, {'update': {'_id': _id, 'status': 404}}) for _id in ['11', '12']] + self.get_bulk_failures(
            [10], status=400, error_type='mapper_parsing_exception', reason='failed to parse')

        with patch('core.common.models.parallel_bulk', return_value=results), \
                patch.object(BaseModel, 'batch_index_full', side_effect=BatchIndexingError(
                    'ConceptDocument indexing failed', {'batches': 1, 'failed_batches': 1, 'docs': 2, 'failed_docs': 2},
                    rejected=True)), \
                patch('core.common.models.ERRBIT_LOGGER'), patch('core.common.models.time.sleep'):
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        self.assertTrue(context.exception.rejected)
        self.assertEqual(context.exception.summary, {'batches': 1, 'failed_batches': 1, 'docs': 3, 'failed_docs': 3})

    @override_settings(TEST_MODE=False)
    def test_batch_index_source_version_append_counts_missing_docs_recovered_by_full_index(self):
        # A 400 next to two missing docs, and the full index recovers one of them: 2 docs failed, not 3.
        queryset, _, document = self.get_append_mocks([10, 11, 12])
        results = [(False, {'update': {'_id': _id, 'status': 404}}) for _id in ['11', '12']] + self.get_bulk_failures(
            [10], status=400, error_type='mapper_parsing_exception', reason='failed to parse')

        with patch('core.common.models.parallel_bulk', return_value=results), \
                patch.object(BaseModel, 'batch_index_full', side_effect=BatchIndexingError(
                    'ConceptDocument indexing failed',
                    {'batches': 1, 'failed_batches': 1, 'docs': 2, 'failed_docs': 1})), \
                patch('core.common.models.ERRBIT_LOGGER') as errbit_mock, patch('core.common.models.time.sleep'):
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        self.assertFalse(context.exception.rejected)
        self.assertEqual(context.exception.summary, {'batches': 1, 'failed_batches': 1, 'docs': 3, 'failed_docs': 2})
        self.assertIn('mapper_parsing_exception', str(errbit_mock.log.call_args[0][0]))  # the real error's reason

    @override_settings(TEST_MODE=False, ES_BULK_RETRY_MAX_ATTEMPTS=2)
    def test_batch_index_source_version_append_leaves_missing_docs_failed_while_es_rejects(self):
        # A 404 next to a 429: the missing doc's full index would be rejected too (and restart the backoff), so it
        # is counted as failed with the rejected one instead.
        queryset, _, document = self.get_append_mocks([10, 11])
        results = [(False, {'update': {'_id': '11', 'status': 404}})] + self.get_bulk_failures([10])

        with patch('core.common.models.parallel_bulk', return_value=results) as bulk_mock, \
                patch.object(BaseModel, 'batch_index_full') as batch_index_full_mock, \
                patch('core.common.models.ERRBIT_LOGGER'), patch('core.common.models.time.sleep') as sleep_mock:
            with self.assertRaises(BatchIndexingError) as context:
                BaseModel.batch_index_source_version_append(queryset, document, 'v1', True, False)

        self.assertEqual(bulk_mock.call_count, 2)
        sleep_mock.assert_called_once_with(10)
        batch_index_full_mock.assert_not_called()
        self.assertTrue(context.exception.rejected)
        self.assertEqual(context.exception.summary, {'batches': 1, 'failed_batches': 1, 'docs': 2, 'failed_docs': 2})

    @override_settings(TEST_MODE=False)
    def test_batch_index_partial_by_ids_counts_failed_items_in_every_bulk_chunk(self):
        # One logical batch of 1,200 docs goes out in three helper chunks (500, 500, 200). Every chunk must be sent
        # and every failed item counted: the helpers' own raise_on_error stops at the first failed chunk.
        from elasticsearch import Elasticsearch
        queryset = Mock()
        queryset.all.return_value.values_list.return_value = list(range(1, 1201))
        chunk_sizes = []

        def bulk(operations=None, **kwargs):  # pylint: disable=unused-argument
            headers = [json.loads(line) for line in operations[::2]]  # each action here has a body line
            chunk_sizes.append(len(headers))
            return Mock(body={'errors': True, 'items': [
                {'update': {'_index': 'concepts', '_id': str(header['update']['_id']), 'status': 400,
                            'error': {'type': 'mapper_parsing_exception', 'reason': 'failed to parse'}}}
                for header in headers
            ]})

        def get_actions(ids):
            for _id in ids:
                yield {'_op_type': 'update', '_index': 'concepts', '_id': _id, 'doc': {'flag': True}}

        for parallel in (True, False):
            chunk_sizes.clear()
            with self.subTest(parallel=parallel), patch.object(Elasticsearch, 'bulk', side_effect=bulk), \
                    patch('core.common.models.ERRBIT_LOGGER'):
                with self.assertRaises(BatchIndexingError) as context:
                    BaseModel.batch_index_partial_by_ids(
                        queryset, ConceptDocument, get_actions, single_batch=True, parallel=parallel)

                self.assertEqual(sorted(chunk_sizes), [200, 500, 500])
                self.assertEqual(
                    context.exception.summary, {'batches': 1, 'failed_batches': 1, 'docs': 1200, 'failed_docs': 1200})


class TaskTest(OCLTestCase):
    @patch('core.common.tasks.get_export_service')
    def test_delete_s3_objects(self, export_service_mock):
        s3_mock = Mock(delete_objects=Mock())
        export_service_mock.return_value = s3_mock
        delete_s3_objects('/some/path')
        s3_mock.delete_objects.assert_called_once_with('/some/path', key_pattern=None)

    @patch('core.importers.models.BulkImportParallelRunner.run')
    def test_bulk_import_parallel_inline_invalid_json(self, import_run_mock):
        content = open(os.path.join(os.path.dirname(__file__), '..', 'samples/invalid_import_json.json'), 'r').read()

        result = bulk_import_parallel_inline(to_import=content, username='ocladmin', update_if_exists=False)  # pylint: disable=no-value-for-parameter

        self.assertEqual(result, {
            'error': 'Invalid JSON (Expecting property name enclosed in double quotes)'
        })
        import_run_mock.assert_not_called()

    @patch('core.importers.models.BulkImportParallelRunner.run')
    def test_bulk_import_parallel_inline_invalid_without_resource_type(self, import_run_mock):
        content = open(
            os.path.join(os.path.dirname(__file__), '..', 'samples/invalid_import_without_type.json'), 'r').read()

        result = bulk_import_parallel_inline(to_import=content, username='ocladmin', update_if_exists=False)  # pylint: disable=no-value-for-parameter

        self.assertEqual(result, {
            'error': 'Invalid Input ("type" should be present in each line)'
        })
        import_run_mock.assert_not_called()

    @patch('core.importers.models.BulkImportParallelRunner.run')
    def test_bulk_import_parallel_inline_valid_json(self, import_run_mock):
        import_run_mock.return_value = 'Import Result'
        content = open(os.path.join(os.path.dirname(__file__), '..', 'samples/sample_ocldev.json'), 'r').read()

        result = bulk_import_parallel_inline(to_import=content, username='ocladmin', update_if_exists=False)  # pylint: disable=no-value-for-parameter

        self.assertEqual(result, 'Import Result')
        import_run_mock.assert_called_once()

    @patch('core.common.tasks.EmailMessage')
    def test_resources_report(self, email_message_mock):
        email_message_instance_mock = Mock(send=Mock(return_value=1))
        email_message_mock.return_value = email_message_instance_mock
        res = resources_report()

        email_message_mock.assert_called_once()
        email_message_instance_mock.send.assert_called_once()
        email_message_instance_mock.attach.assert_called_once_with(ANY, ANY, 'text/csv')
        self.assertTrue('_resource_report_' in email_message_instance_mock.attach.call_args[0][0])
        self.assertTrue('.csv' in email_message_instance_mock.attach.call_args[0][0])
        self.assertTrue(b'OCL Usage Report' in email_message_instance_mock.attach.call_args[0][1])

        self.assertEqual(res, 1)
        call_args = email_message_mock.call_args[1]
        self.assertTrue("Monthly Resources Report" in call_args['subject'])
        self.assertEqual(call_args['to'], ['admin@openconceptlab.org'])
        self.assertTrue('Please find attached resources report of' in call_args['body'])
        self.assertTrue('for the period of' in call_args['body'])

    def test_calculate_checksums(self):
        concept = ConceptFactory()
        concept_prev_latest = concept.get_latest_version()
        Concept.create_new_version_for(
            instance=concept.clone(),
            data={
                'names': [{'locale': 'en', 'name': 'English', 'locale_preferred': True}]
            },
            user=concept.created_by,
            create_parent_version=False
        )
        concept_latest = concept.get_latest_version()

        Concept.objects.filter(id__in=[concept.id, concept_latest.id, concept_prev_latest.id]).update(checksums={})

        concept.refresh_from_db()
        concept_prev_latest.refresh_from_db()
        concept_latest.refresh_from_db()

        self.assertEqual(concept.checksums, {})
        self.assertEqual(concept_prev_latest.checksums, {})
        self.assertEqual(concept_latest.checksums, {})

        calculate_checksums('concepts', concept_prev_latest.id)

        concept.refresh_from_db()
        concept_prev_latest.refresh_from_db()
        concept_latest.refresh_from_db()

        self.assertEqual(concept_prev_latest.checksums, {'smart': ANY, 'standard': ANY})
        self.assertEqual(concept_latest.checksums, {'smart': ANY, 'standard': ANY})
        self.assertEqual(concept.checksums, {'smart': ANY, 'standard': ANY})

    def test_delete_organization_not_found(self):
        self.assertIsNone(delete_organization(999999999))

    @patch('core.orgs.models.Organization.delete')
    def test_delete_organization_exception(self, delete_mock):
        from core.orgs.tests.factories import OrganizationFactory
        delete_mock.side_effect = Exception('boom')
        org = OrganizationFactory()

        self.assertFalse(delete_organization(org.id))

    def test_delete_source_not_found(self):
        self.assertIsNone(delete_source(999999999))

    @patch('core.sources.models.Source.delete')
    def test_delete_source_exception(self, delete_mock):
        delete_mock.side_effect = Exception('boom')
        source = OrganizationSourceFactory()

        self.assertFalse(delete_source(source.id))

    def test_delete_collection_not_found(self):
        self.assertIsNone(delete_collection(999999999))

    @patch('core.collections.models.Collection.delete')
    def test_delete_collection_exception(self, delete_mock):
        delete_mock.side_effect = Exception('boom')
        collection = OrganizationCollectionFactory()

        self.assertFalse(delete_collection(collection.id))

    def test_add_references_collection_not_found(self):
        user = UserProfileFactory()

        added_references, errors, unresolved = add_references(  # pylint: disable=no-value-for-parameter
            user.id, {'expressions': []}, 999999999, False, False
        )

        self.assertEqual(added_references, [])
        self.assertEqual(errors, {'error': 'Collection not found'})
        self.assertEqual(unresolved, [])

    def test_handle_pre_delete_task(self):
        concept = ConceptFactory()
        handle_pre_delete('concepts', 'concept', concept.id)

    def test_handle_m2m_changed_pre_remove(self):
        concept = ConceptFactory()
        handle_m2m_changed('concepts', 'concept', concept.id, 'pre_remove')

    def test_handle_m2m_changed_unknown_action_noop(self):
        concept = ConceptFactory()
        handle_m2m_changed('concepts', 'concept', concept.id, 'unknown_action')

    @patch('core.common.tasks.call_command')
    def test_populate_indexes_with_app_names(self, call_command_mock):
        populate_indexes(['concepts'])
        call_command_mock.assert_called_once_with(
            'search_index', '--populate', '-f', '--models', 'concepts', '--parallel', refresh=False)

    @patch('core.common.tasks.call_command')
    def test_populate_indexes_without_app_names(self, call_command_mock):
        populate_indexes(None)
        call_command_mock.assert_called_once_with('search_index', '--populate', '-f', '--parallel', refresh=False)

    @patch('core.common.tasks.call_command')
    def test_rebuild_indexes_with_app_names(self, call_command_mock):
        rebuild_indexes(['concepts'])
        call_command_mock.assert_called_once_with(
            'search_index', '--rebuild', '-f', '--models', 'concepts', '--parallel', '--use-alias', refresh=False)

    @patch('core.common.tasks.call_command')
    def test_rebuild_indexes_without_app_names(self, call_command_mock):
        rebuild_indexes(None)
        call_command_mock.assert_called_once_with(
            'search_index', '--rebuild', '-f', '--parallel', '--use-alias', refresh=False)

    @patch('core.common.tasks.call_command')
    def test_rebuild_indexes_restores_the_index_names(self, call_command_mock):
        def rename(*_, **__):  # as django_elasticsearch_dsl's _rebuild does with --use-alias
            ConceptDocument._index._name = 'concepts-20261006000000000000'  # pylint: disable=protected-access
            MappingDocument._index._name = 'mappings-20261006000000000000'  # pylint: disable=protected-access

        call_command_mock.side_effect = rename
        rebuild_indexes(['concepts', 'mappings'])
        self.assertEqual(ConceptDocument._index._name, 'concepts')  # pylint: disable=protected-access
        self.assertEqual(MappingDocument._index._name, 'mappings')  # pylint: disable=protected-access

        def rename_and_fail(*args, **kwargs):
            rename(*args, **kwargs)
            raise CommandError('populate failed')

        call_command_mock.side_effect = rename_and_fail
        with self.assertRaisesMessage(CommandError, 'populate failed'):
            rebuild_indexes(['concepts'])
        self.assertEqual(ConceptDocument._index._name, 'concepts')  # pylint: disable=protected-access

    @patch('core.importers.importer.Importer.run')
    def test_bulk_import_new(self, run_mock):
        run_mock.return_value = 'import-result'

        result = bulk_import_new(  # pylint: disable=no-value-for-parameter
            'some/path', 'ocladmin', 'Organization', 'org1', 'default'
        )

        self.assertEqual(result, 'import-result')
        run_mock.assert_called_once()

    @patch('core.importers.importer.ImporterSubtask.run')
    def test_bulk_import_subtask(self, run_mock):
        run_mock.return_value = 'import-result'

        result = bulk_import_subtask('some/path', 'ocladmin', 'Organization', 'org1', 'concepts', ['f1.json'])

        self.assertEqual(result, 'import-result')
        run_mock.assert_called_once()

    @patch('core.importers.importer.Importer')
    def test_bulk_import_new_passes_index(self, importer_mock):
        bulk_import_new(  # pylint: disable=no-value-for-parameter
            'some/path', 'ocladmin', 'Organization', 'org1', 'npm', False
        )

        importer_mock.assert_called_once_with(
            ANY, 'some/path', 'ocladmin', 'Organization', 'org1', 'npm', False, False, True)

    @patch('core.importers.importer.Importer')
    def test_bulk_import_new_passes_update_if_exists(self, importer_mock):
        bulk_import_new(  # pylint: disable=no-value-for-parameter
            'some/path', 'ocladmin', 'Organization', 'org1', 'npm', None, update_if_exists=False
        )

        importer_mock.assert_called_once_with(
            ANY, 'some/path', 'ocladmin', 'Organization', 'org1', 'npm', None, False, False)

    @patch('core.importers.importer.ImporterSubtask')
    def test_bulk_import_subtask_passes_index(self, subtask_mock):
        bulk_import_subtask('some/path', 'ocladmin', 'Organization', 'org1', 'Concept', ['f1.json'], False)

        subtask_mock.assert_called_once_with(
            'some/path', 'ocladmin', 'Organization', 'org1', 'Concept', ['f1.json'], False, False, False, None, None,
            True)

    @patch('core.importers.importer.ImporterSubtask')
    def test_bulk_import_subtask_passes_update_if_exists(self, subtask_mock):
        bulk_import_subtask(
            'some/path', 'ocladmin', 'Organization', 'org1', 'Concept', ['f1.json'], True, update_if_exists=False)

        subtask_mock.assert_called_once_with(
            'some/path', 'ocladmin', 'Organization', 'org1', 'Concept', ['f1.json'], True, False, False, None, None,
            False)

    @patch('core.common.tasks.chord')
    def test_bulk_import_queue(self, chord_mock):
        from core.tasks.models import Task  # pylint: disable=import-outside-toplevel
        Task.objects.create(id='import-task-id', name=Task.IMPORT_IN_SUBTASKS_TASK_NAME, state='STARTED')
        finisher = import_finisher.si('import-task-id').set(task_id='final-task-id')

        bulk_import_queue([['task1'], ['task2'], finisher])

        chord_mock.assert_called_once_with(['task1'], ANY)
        chord_mock.return_value.apply_async.assert_called_once_with(queue='concurrent')
        next_queue = chord_mock.call_args[0][1]
        self.assertEqual(next_queue.args, ([['task2'], finisher], ))
        self.assertEqual(next_queue.options['link_error'], [finisher])  # it ends an import whose group failed

    @patch('core.common.tasks.chord')
    def test_bulk_import_queue_ends_with_the_finisher(self, chord_mock):
        finisher = import_finisher.si('import-task-id').set(task_id='final-task-id')

        with patch.object(import_finisher, 'apply_async') as apply_async_mock:
            bulk_import_queue([dict(finisher)])

        chord_mock.assert_not_called()
        self.assertEqual(apply_async_mock.call_args[0][0], ('import-task-id', ))
        self.assertEqual(apply_async_mock.call_args[1]['task_id'], 'final-task-id')

    def test_bulk_import_subtask_empty(self):
        self.assertEqual(bulk_import_subtask_empty(), [])

    def test_process_hierarchy_for_new_parent_concept_version(self):
        parent_concept = ConceptFactory()
        parent_v2 = ConceptFactory(
            parent=parent_concept.parent, mnemonic=parent_concept.mnemonic, version='v2',
            versioned_object=parent_concept
        )
        child_concept = ConceptFactory()
        child_concept.parent_concepts.add(parent_concept)

        process_hierarchy_for_new_parent_concept_version(parent_concept.id, parent_v2.id)

        self.assertIn(parent_v2.id, list(child_concept.parent_concepts.values_list('id', flat=True)))

    def test_batch_index_resources_with_string_filters_and_update_indexed(self):
        concept = ConceptFactory()

        result = batch_index_resources('concepts', json.dumps({'id': concept.id}), update_indexed=True)

        self.assertEqual(result, 1)
        concept.refresh_from_db()

    @patch('core.mappings.models.Mapping.batch_index')
    @patch('core.concepts.models.Concept.batch_index')
    def test_batch_index_resources_loads_relations_per_batch(self, concept_batch_index_mock, mapping_batch_index_mock):
        batch_index_resources('concept', {'id__in': [1]}, False, False)
        batch_index_resources('mapping', {'id__in': [1]})

        concept_batch_index_mock.assert_called_once_with(
            ANY, ConceptDocument, refresh=False, prefetch=['names'],
            select_related=['parent', 'parent__organization', 'parent__user', 'created_by', 'updated_by'])
        mapping_batch_index_mock.assert_called_once_with(
            ANY, MappingDocument, refresh=None,
            select_related=['parent', 'parent__organization', 'parent__user', 'created_by', 'updated_by',
                            'from_concept__parent', 'to_concept__parent', 'from_source', 'to_source'])

    @patch('core.concepts.models.Concept.index_mapped_codes')
    def test_index_concepts_mapped_codes(self, index_mapped_codes_mock):
        concept = ConceptFactory()

        index_concepts_mapped_codes([concept.id])

        self.assertEqual(list(index_mapped_codes_mock.call_args[0][0]), [concept])

    @patch('core.concepts.models.Concept.batch_index')
    def test_batch_index_resources_failure_still_ends_indexing_deferral(self, batch_index_mock):
        concept = ConceptFactory()
        Concept.objects.filter(id=concept.id).update(_index=False)
        batch_index_mock.side_effect = BatchIndexingError('ConceptDocument indexing failed')

        with self.assertRaises(BatchIndexingError):
            batch_index_resources('concepts', {'id': concept.id}, update_indexed=True)

        concept.refresh_from_db()
        self.assertTrue(concept._index)  # pylint: disable=protected-access

    def test_index_expansion_concepts_without_concept_ids(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)

        index_expansion_concepts(expansion.id)

    def test_index_expansion_mappings_without_mapping_ids(self):
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)

        index_expansion_mappings(expansion.id)

    @patch('django.db.connections')
    def test_vacuum_and_analyze_db(self, connections_mock):
        # A real VACUUM switches the test connection to autocommit and breaks the transaction for the next test
        conn = connections_mock.__getitem__.return_value.connection
        conn.isolation_level = 1

        vacuum_and_analyze_db()

        connections_mock.__getitem__.assert_called_once_with('default')
        conn.set_isolation_level.assert_has_calls([call(0), call(1)])
        conn.cursor.return_value.execute.assert_called_once_with('VACUUM ANALYZE')

    def test_resolve_url_registry_entries(self):
        source = OrganizationSourceFactory()
        resolve_url_registry_entries(source.id, 'sources')

    def test_resolve_url_registry_entries_unknown_repo_type(self):
        resolve_url_registry_entries(999999999, 'unknown-type')

    def test_expire_old_celery_tasks(self):
        from core.tasks.models import Task
        old_task = Task.objects.create(id=str(uuid.uuid4()), name='old-task')
        Task.objects.filter(id=old_task.id).update(
            updated_at=timezone.now() - datetime.timedelta(days=10))

        expire_old_celery_tasks()

        self.assertFalse(Task.objects.filter(id=old_task.id).exists())

    def test_expire_old_celery_tasks_keeps_unfinished_readd_tasks(self):
        from core.tasks.models import Task
        name = 'core.common.tasks.readd_references_to_expansion_on_references_removal'
        failed = Task.objects.create(id=str(uuid.uuid4()), name=name, state='FAILURE')
        succeeded = Task.objects.create(id=str(uuid.uuid4()), name=name, state='SUCCESS')
        other_failed = Task.objects.create(id=str(uuid.uuid4()), name='other-task', state='FAILURE')
        Task.objects.filter(id__in=[failed.id, succeeded.id, other_failed.id]).update(
            updated_at=timezone.now() - datetime.timedelta(days=10))

        expire_old_celery_tasks()

        self.assertTrue(Task.objects.filter(id=failed.id).exists())
        self.assertFalse(Task.objects.filter(id=succeeded.id).exists())
        self.assertFalse(Task.objects.filter(id=other_failed.id).exists())

    def test_generate_cache_key(self):
        self.assertEqual(
            VersionCompareMixin._generate_cache_key(  # pylint: disable=protected-access
                'a', 'b', x=1, y=2), "'a'|'b'|x=1|y=2")

    def test_source_version_compare_persists_comparison(self):
        from core.repos.models import VersionChangelog
        source1 = OrganizationSourceFactory()  # HEAD
        source2 = OrganizationSourceFactory(
            organization=source1.organization, mnemonic=source1.mnemonic, version='v1')

        result = source_version_compare(  # pylint: disable=no-value-for-parameter
            source1.uri, source2.uri, False, 0
        )

        self.assertIsNotNone(result)
        # HEAD (source1) must always be treated as version2, regardless of call order.
        changelog = VersionChangelog.objects.get(version1_url=source2.url, version2_url=source1.url)
        self.assertEqual(changelog.comparison, result)
        self.assertEqual(changelog.changelog, {})

    def test_source_version_compare_uses_saved_result_without_recompute(self):
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory(
            organization=source1.organization, mnemonic=source1.mnemonic, version='v1')

        source_version_compare(source1.uri, source2.uri, False, 0)  # pylint: disable=no-value-for-parameter

        with patch.object(VersionCompareMixin, 'compare') as compare_mock:
            result = source_version_compare(source1.uri, source2.uri, False, 0)  # pylint: disable=no-value-for-parameter

        self.assertIsNotNone(result)
        compare_mock.assert_not_called()

    def test_collection_version_compare_persists_comparison(self):
        from core.repos.models import VersionChangelog
        collection1 = OrganizationCollectionFactory()  # HEAD
        collection2 = OrganizationCollectionFactory(
            organization=collection1.organization, mnemonic=collection1.mnemonic, version='v1')
        expansion1 = ExpansionFactory(collection_version=collection1)
        expansion2 = ExpansionFactory(collection_version=collection2)
        collection1.expansion_uri = expansion1.uri
        collection1.save()
        collection2.expansion_uri = expansion2.uri
        collection2.save()

        result = collection_version_compare(  # pylint: disable=no-value-for-parameter
            collection1.uri, collection2.uri, False, 0
        )

        self.assertIsNotNone(result)
        changelog = VersionChangelog.objects.get(version1_url=collection2.url, version2_url=collection1.url)
        self.assertEqual(changelog.comparison, result)

    @patch('core.common.models.ConceptContainerModel.clear_cache', Mock())
    @patch('core.common.models.delete_s3_objects', Mock())
    def test_save_changelog_and_comparison_skips_deleted_version(self):
        from core.repos.models import VersionChangelog
        source1 = OrganizationSourceFactory(version='v1')
        source2 = OrganizationSourceFactory(
            organization=source1.organization, mnemonic=source1.mnemonic, version='v2')
        source2_uri = source2.uri
        source2.delete(force=True)

        with patch.object(VersionCompareMixin, 'get_checksum_map') as checksum_map_mock:
            self.assertIsNone(Source.save_changelog_and_comparison(source1.uri, source2_uri))
            self.assertIsNone(Source.save_changelog_and_comparison(source2_uri, source1.uri))

        checksum_map_mock.assert_not_called()
        self.assertFalse(VersionChangelog.objects.filter(version2_url=source2_uri).exists())
        with self.assertRaisesMessage(ValueError, f'Version not found: {source2_uri}'):
            Source.run_diff(source1.uri, source2_uri, True, 0)

    def test_save_changelog_and_comparison_skips_version_deleted_while_comparing(self):
        from core.repos.models import VersionChangelog, VersionChecksumMap
        source1 = OrganizationSourceFactory(version='v1')
        source2 = OrganizationSourceFactory(
            organization=source1.organization, mnemonic=source1.mnemonic, version='v2')
        source2_url = source2.url

        def delete_source2(*_):
            Source.objects.filter(id=source2.id).delete()
            return {}

        with patch.object(VersionCompareMixin, 'get_compare_result', side_effect=delete_source2):
            self.assertIsNone(Source.save_changelog_and_comparison(source1.uri, source2.uri))

        self.assertFalse(VersionChangelog.objects.filter(version2_url=source2_url).exists())
        self.assertFalse(VersionChecksumMap.objects.filter(version_url=source2_url).exists())
        self.assertTrue(VersionChecksumMap.objects.filter(version_url=source1.url).exists())

    def test_run_diff_skips_save_for_version_deleted_while_comparing(self):
        from core.repos.models import VersionChangelog, VersionChecksumMap
        source1 = OrganizationSourceFactory(version='v1')
        source2 = OrganizationSourceFactory(
            organization=source1.organization, mnemonic=source1.mnemonic, version='v2')
        source2_url = source2.url

        def delete_source2(*_):
            Source.objects.filter(id=source2.id).delete()
            return {'meta': {}}

        with patch.object(VersionCompareMixin, 'get_changelog_result', side_effect=delete_source2):
            self.assertEqual(Source.run_diff(source1.uri, source2.uri, True, 0), {'meta': {}})

        self.assertFalse(VersionChangelog.objects.filter(version2_url=source2_url).exists())
        self.assertFalse(VersionChecksumMap.objects.filter(version_url=source2_url).exists())
        self.assertTrue(VersionChecksumMap.objects.filter(version_url=source1.url).exists())

    @patch('core.common.models.ConceptContainerModel.clear_cache', Mock())
    @patch('core.common.models.delete_s3_objects', Mock())
    def test_source_version_compare_save_both_skips_deleted_version(self):
        source1 = OrganizationSourceFactory(version='v1')
        source2 = OrganizationSourceFactory(
            organization=source1.organization, mnemonic=source1.mnemonic, version='v2')
        source1_uri = source1.uri
        source1.delete(force=True)

        with patch.object(VersionCompareMixin, 'get_checksum_map') as checksum_map_mock:
            result = source_version_compare(  # pylint: disable=no-value-for-parameter
                source1_uri, source2.uri, True, 4, 'json', True)

        self.assertEqual(result, 0)
        checksum_map_mock.assert_not_called()

    @patch('core.common.models.ConceptContainerModel.clear_cache', Mock())
    @patch('core.common.models.delete_s3_objects', Mock())
    def test_collection_version_compare_save_both_skips_deleted_version(self):
        collection1 = OrganizationCollectionFactory(version='v1')
        collection2 = OrganizationCollectionFactory(
            organization=collection1.organization, mnemonic=collection1.mnemonic, version='v2')
        collection1_uri = collection1.uri
        collection2_uri = collection2.uri
        collection2.delete(force=True)

        with patch.object(VersionCompareMixin, 'get_checksum_map') as checksum_map_mock:
            self.assertEqual(collection_version_compare(  # pylint: disable=no-value-for-parameter
                collection1_uri, collection2_uri, True, 4, 'json', True), 0)
            collection1.delete(force=True)
            self.assertEqual(collection_version_compare(  # pylint: disable=no-value-for-parameter
                collection1_uri, collection2_uri, True, 4, 'json', True), 0)

        checksum_map_mock.assert_not_called()

    def test_version_compare_save_both_returns_1_when_saved(self):
        source1 = OrganizationSourceFactory(version='v1')
        source2 = OrganizationSourceFactory(
            organization=source1.organization, mnemonic=source1.mnemonic, version='v2')

        result = source_version_compare(  # pylint: disable=no-value-for-parameter
            source1.uri, source2.uri, True, 4, 'json', True)

        self.assertEqual(result, 1)

    def test_expansion_compare_does_not_persist(self):
        from core.repos.models import VersionChangelog
        collection = OrganizationCollectionFactory()
        expansion1 = ExpansionFactory(collection_version=collection)
        expansion2 = ExpansionFactory(collection_version=collection)

        result = expansion_compare(  # pylint: disable=no-value-for-parameter
            expansion1.uri, expansion2.uri, False, 0
        )

        self.assertIsNotNone(result)
        self.assertFalse(
            VersionChangelog.objects.filter(version1_url=expansion1.url, version2_url=expansion2.url).exists())
        self.assertFalse(
            VersionChangelog.objects.filter(version1_url=expansion2.url, version2_url=expansion1.url).exists())

    def test_source_version_compare_recomputes_when_head_is_stale(self):
        from core.repos.models import VersionChangelog
        source1 = OrganizationSourceFactory()  # HEAD
        source2 = OrganizationSourceFactory(
            organization=source1.organization, mnemonic=source1.mnemonic, version='v1')

        source_version_compare(source1.uri, source2.uri, False, 0)  # pylint: disable=no-value-for-parameter
        changelog = VersionChangelog.objects.get(version1_url=source2.url, version2_url=source1.url)
        VersionChangelog.objects.filter(id=changelog.id).update(
            updated_at=source1.updated_at - datetime.timedelta(days=1))
        source1.save()  # bumps source1.updated_at past the saved changelog's updated_at

        with patch.object(VersionCompareMixin, 'compare', return_value={'fresh': True}) as compare_mock:
            result = source_version_compare(source1.uri, source2.uri, False, 0)  # pylint: disable=no-value-for-parameter

        compare_mock.assert_called_once()
        self.assertEqual(result, {'fresh': True})

    def test_get_checksum_map_populates_and_reuses_cache(self):
        from core.repos.models import VersionChecksumMap
        source = OrganizationSourceFactory()
        source_v1 = OrganizationSourceFactory(organization=source.organization, mnemonic=source.mnemonic, version='v1')
        concept = ConceptFactory(parent=source, mnemonic='c1')
        source_v1.concepts.add(concept)
        concept.set_checksums()

        self.assertFalse(VersionChecksumMap.objects.filter(version_url=source_v1.url).exists())
        checksum_map = Source.get_checksum_map(source_v1, 'concepts')
        cached = VersionChecksumMap.objects.get(version_url=source_v1.url)
        self.assertEqual(checksum_map, cached.concepts_map)
        self.assertEqual(set(checksum_map['active'].keys()), {'c1'})

        with patch.object(ChecksumDiff, 'build_map') as build_map_mock:
            reused = Source.get_checksum_map(source_v1, 'concepts')

        build_map_mock.assert_not_called()
        self.assertEqual(reused, checksum_map)

    def test_get_checksum_map_head_becomes_stale_after_content_change(self):
        from core.repos.models import VersionChecksumMap
        head = OrganizationSourceFactory()
        concept1 = ConceptFactory(parent=head, mnemonic='c1')
        concept1.set_checksums()

        initial_map = Source.get_checksum_map(head, 'concepts')
        self.assertEqual(set(initial_map['active'].keys()), {'c1'})

        cached = VersionChecksumMap.objects.get(version_url=head.url)
        VersionChecksumMap.objects.filter(id=cached.id).update(
            updated_at=timezone.now() - datetime.timedelta(days=1))

        concept2 = ConceptFactory(parent=head, mnemonic='c2')
        concept2.set_checksums()

        refreshed_map = Source.get_checksum_map(head, 'concepts')
        self.assertEqual(set(refreshed_map['active'].keys()), {'c1', 'c2'})

    def test_get_checksum_map_non_head_never_considered_stale(self):
        from core.repos.models import VersionChecksumMap
        source = OrganizationSourceFactory()
        source_v1 = OrganizationSourceFactory(organization=source.organization, mnemonic=source.mnemonic, version='v1')
        concept = ConceptFactory(parent=source, mnemonic='c1')
        source_v1.concepts.add(concept)
        concept.set_checksums()

        Source.get_checksum_map(source_v1, 'concepts')
        cached = VersionChecksumMap.objects.get(version_url=source_v1.url)
        VersionChecksumMap.objects.filter(id=cached.id).update(
            updated_at=timezone.now() - datetime.timedelta(days=365))

        with patch.object(ChecksumDiff, 'build_map') as build_map_mock:
            Source.get_checksum_map(source_v1, 'concepts')

        build_map_mock.assert_not_called()

    def test_get_checksum_map_expansion_never_persists(self):
        from core.repos.models import VersionChecksumMap
        collection = OrganizationCollectionFactory()
        expansion = ExpansionFactory(collection_version=collection)

        Expansion.get_checksum_map(expansion, 'concepts')

        self.assertFalse(VersionChecksumMap.objects.filter(version_url=expansion.url).exists())

    def test_save_changelog_and_comparison_populates_checksum_maps_for_both_sides(self):
        from core.repos.models import VersionChecksumMap
        source1 = OrganizationSourceFactory()
        source2 = OrganizationSourceFactory(organization=source1.organization, mnemonic=source1.mnemonic, version='v1')

        Source.save_changelog_and_comparison(source2.uri, source1.uri)

        self.assertTrue(VersionChecksumMap.objects.filter(version_url=source1.url).exists())
        self.assertTrue(VersionChecksumMap.objects.filter(version_url=source2.url).exists())

    def test_save_changelog_and_comparison_handles_mnemonic_with_dot(self):
        """
        Regression test: a mnemonic containing a literal '.' (e.g. an ICD-10 code like
        'R63.6') used to raise `KeyError: Unable to resolve DB id for new:R63.6` because
        db-id lookups used pydash's dotted-path get() (f'{identity}.id'), which misparses
        any identity that itself contains a dot as a nested path instead of a literal key.
        """
        source1 = OrganizationSourceFactory()  # HEAD
        source2 = OrganizationSourceFactory(
            organization=source1.organization, mnemonic=source1.mnemonic, version='v1')
        concept = ConceptFactory(parent=source1, mnemonic='R63.6')  # only on HEAD -- the newer side
        concept.set_checksums()

        changelog = Source.save_changelog_and_comparison(source1.uri, source2.uri)

        self.assertIn('R63.6', changelog.changelog['concepts']['new'])


class AddedTranslationCompareTest(OCLTestCase):
    """A concept that only gained names in locales it had no name in is a minor change; other smart changes are major"""
    EN = ('en', 'Hemoglobin', 'FULLY_SPECIFIED')
    EN_RENAMED = ('en', 'Haemoglobin', 'FULLY_SPECIFIED')
    RU = ('ru', 'Гемоглобин', 'FULLY_SPECIFIED')
    RU_SHORT = ('ru', 'Hb', 'SHORT')
    CASES = (  # id, its names in version 1, its names and other changes in version 2
        ('translated', [EN], [EN, RU], {}),
        ('translated-and-extras', [EN], [EN, RU], {'extras': {'reviewed': True}}),  # each change alone is minor
        ('renamed', [EN], [EN_RENAMED], {}),
        ('named-in-a-locale-it-had', [EN, RU_SHORT], [EN, RU_SHORT, RU], {}),
        ('renamed-and-translated', [EN], [EN_RENAMED, RU], {}),
        ('reclassed-and-translated', [EN], [EN, RU], {'concept_class': 'Finding'}),
        ('datatype', [EN], [EN], {'datatype': 'Numeric'}),
    )
    MINOR = ['translated', 'translated-and-extras']
    MAJOR = ['datatype', 'named-in-a-locale-it-had', 'reclassed-and-translated', 'renamed', 'renamed-and-translated']

    def setUp(self):
        super().setUp()
        source = OrganizationSourceFactory()
        self.version1, self.version2 = [
            OrganizationSourceFactory(organization=source.organization, mnemonic=source.mnemonic, version=version)
            for version in ('v1', 'v2')]
        collection = OrganizationCollectionFactory()
        self.expansion1, self.expansion2 = [ExpansionFactory(collection_version=collection) for _ in range(2)]
        for mnemonic, names1, names2, changes in self.CASES:
            concept1 = ConceptFactory(parent=source, mnemonic=mnemonic)
            self.add(concept1, names1, self.version1, self.expansion1)
            self.add(
                ConceptFactory(
                    parent=source, mnemonic=mnemonic, version='v2', versioned_object=concept1,
                    is_latest_version=False, **changes),
                names2, self.version2, self.expansion2)

    @staticmethod
    def add(concept, names, *containers):
        for locale, name, name_type in names:
            ConceptNameFactory(concept=concept, locale=locale, name=name, type=name_type)
        concept.set_checksums()
        for container in containers:
            container.concepts.add(concept)

    def assert_classified(self, compare, changelog):
        self.assertEqual(sorted(compare['concepts']['changed_minor']['mnemonic']), self.MINOR)
        self.assertEqual(sorted(compare['concepts']['changed_major']['mnemonic']), self.MAJOR)
        self.assertEqual(sorted(changelog['concepts']['changed_minor']), self.MINOR)
        self.assertEqual(sorted(changelog['concepts']['changed_major']), self.MAJOR)

    def test_expansions(self):
        self.assert_classified(
            Expansion.compare(self.expansion1, self.expansion2, 2),
            Expansion.changelog(self.expansion1, self.expansion2, 2))

    def test_a_comparison_saved_by_older_rules_is_made_again(self):
        from core.repos.models import VersionChangelog
        saved = Source.save_changelog_and_comparison(self.version1.uri, self.version2.uri)
        self.assertEqual(saved.extras['rules'], COMPARE_RULES)
        VersionChangelog.objects.filter(id=saved.id).update(
            changelog={'stale': True}, comparison={'stale': True}, extras={'kept': 1})

        self.assert_classified(
            Source.run_diff(self.version1.uri, self.version2.uri, False, 2),
            Source.run_diff(self.version1.uri, self.version2.uri, True, 2))
        saved.refresh_from_db()
        self.assertEqual(saved.extras, {'kept': 1, 'rules': COMPARE_RULES})


class SummarizeChangelogTest(OCLTestCase):
    @staticmethod
    def rows(count, **extra):
        return {f'c{i}': {'id': f'c{i}', **extra} for i in range(count)}

    def test_keeps_the_first_rows_of_each_section_and_counts_them_all(self):
        log = {
            'meta': {'version1': {'uri': '/v1/'}},
            'concepts': {'new': dict(reversed(self.rows(5).items())), 'changed_major': self.rows(2)},
            'mappings': {'new': self.rows(4), 'removed': {}},
        }

        result = summarize_changelog(log, 3)

        self.assertEqual(list(result['concepts']['new']), ['c0', 'c1', 'c2'])  # c10 would come after c9
        self.assertEqual(list(result['concepts']['changed_major']), ['c0', 'c1'])
        self.assertEqual(list(result['mappings']['new']), ['c0', 'c1', 'c2'])
        self.assertEqual(result['mappings']['removed'], {})
        self.assertEqual(result['meta'], {'version1': {'uri': '/v1/'}, 'summary': {
            'limit': 3,
            'concepts': {'new': 5, 'changed_major': 2},
            'mappings': {'new': 4, 'removed': 0},
        }})
        self.assertEqual(len(log['concepts']['new']), 5)  # what it was given, which may be saved, is left whole

    def test_orders_shorter_ids_first(self):
        new = {label: {'id': label} for label in ('10', '9', '100', '2')}
        log = {'meta': {}, 'concepts': {'new': new}, 'mappings': {}}

        self.assertEqual(list(summarize_changelog(log, 3)['concepts']['new']), ['2', '9', '10'])

    def test_cuts_a_concept_s_own_mapping_changes_and_says_how_many_it_had(self):
        mappings = {'new': [{'id': f'm{i}'} for i in range(5)], 'removed': [{'id': 'm9'}]}
        log = {'meta': {}, 'concepts': {'changed_major': {'c0': {'id': 'c0', 'mappings': mappings}}}, 'mappings': {}}

        row = summarize_changelog(log, 2)['concepts']['changed_major']['c0']

        self.assertEqual(row['mappings'], {'new': [{'id': 'm0'}, {'id': 'm1'}], 'removed': [{'id': 'm9'}]})
        self.assertEqual(row['mapping_counts'], {'new': 5, 'removed': 1})
        self.assertEqual(len(mappings['new']), 5)

    def test_leaves_a_concept_whose_mapping_changes_fit_as_they_are(self):
        row = {'id': 'c0', 'mappings': {'new': [{'id': 'm0'}]}}
        log = {'meta': {}, 'concepts': {'new': {'c0': row}}, 'mappings': {}}

        self.assertEqual(summarize_changelog(log, 2)['concepts']['new']['c0'], row)


class RetiredMemberCompareTest(OCLTestCase):
    """A member is matched with its other side, active or retired there, and lands in exactly one category"""
    CASES = (  # id, what it is in version 1 and in version 2 (None: not a member), whether its definition changed
        ('kept', 'active', 'active', False),
        ('added', None, 'active', False),
        ('dropped', 'active', None, False),
        ('retired', 'active', 'retired', False),
        ('unretired', 'retired', 'active', False),
        ('enters-retired', None, 'retired', False),
        ('retired-then-dropped', 'retired', None, False),
        ('stays-retired', 'retired', 'retired', False),
        ('changed-while-retired', 'retired', 'retired', True),
    )
    CHANGES = {'concepts': {'concept_class': 'Finding'}, 'mappings': {'map_type': 'NARROWER-THAN'}}
    CATEGORIES = {
        'new': ['added', 'enters-retired'],
        'removed': ['dropped', 'retired-then-dropped'],
        'changed_retired': ['retired'],
        'changed_unretired': ['unretired'],
        'changed_major': ['changed-while-retired'],
        'changed_minor': [],
    }
    SAME = ['kept', 'stays-retired']
    MARKED_RETIRED = {  # a changelog row says retired when the revision it shows is retired
        'new': ['enters-retired'],
        'removed': ['retired-then-dropped'],
        'changed_retired': ['retired'],
        'changed_unretired': [],
        'changed_major': ['changed-while-retired'],
        'changed_minor': [],
    }

    def setUp(self):
        super().setUp()
        source = OrganizationSourceFactory()
        self.version1, self.version2 = [
            OrganizationSourceFactory(organization=source.organization, mnemonic=source.mnemonic, version=version)
            for version in ('v1', 'v2')]
        collection = OrganizationCollectionFactory()
        self.expansion1, self.expansion2 = [ExpansionFactory(collection_version=collection) for _ in range(2)]
        for resource, make in (('concepts', ConceptFactory), ('mappings', MappingFactory)):
            for mnemonic, state1, state2, changed in self.CASES:
                revision1 = state1 and make(parent=source, mnemonic=mnemonic, retired=state1 == 'retired')
                revision2 = revision1 if state2 == state1 and not changed else state2 and make(
                    parent=source, mnemonic=mnemonic, retired=state2 == 'retired',
                    **(self.CHANGES[resource] if changed else {}), **self.next_revision_of(revision1))
                for revision, containers in (
                        (revision1, (self.version1, self.expansion1)), (revision2, (self.version2, self.expansion2))):
                    if revision:
                        revision.set_checksums()
                        for container in containers:
                            getattr(container, resource).add(revision)

    @staticmethod
    def next_revision_of(revision):
        if not revision:
            return {}
        kwargs = {'version': 'v2', 'versioned_object': revision, 'is_latest_version': False}
        if isinstance(revision, Mapping):
            kwargs.update(from_concept=revision.from_concept, to_concept=revision.to_concept)
        return kwargs

    @staticmethod
    def ids(value):
        return sorted(value['mnemonic']) if isinstance(value, dict) else []

    def assert_classified(self, compare, changelog):
        for resource in ('concepts', 'mappings'):
            with self.subTest(resource=resource):
                result = compare[resource]
                self.assertEqual({key: self.ids(result.get(key)) for key in self.CATEGORIES}, self.CATEGORIES)
                self.assertEqual(sorted(self.ids(result['same_major']) + self.ids(result['same_minor'])), self.SAME)
                self.assertEqual((result['changed_total'], result['same_total']), (3, 2))

                rows = changelog[resource]
                self.assertEqual({key: sorted(rows.get(key, {})) for key in self.CATEGORIES}, self.CATEGORIES)
                self.assertEqual(
                    {key: sorted(_id for _id, row in rows.get(key, {}).items() if row.get('retired'))
                     for key in self.CATEGORIES},
                    self.MARKED_RETIRED)
                self.assertEqual(
                    changelog['meta']['diff'][resource],
                    {**{key: len(ids) for key, ids in self.CATEGORIES.items()}, 'changed_total': 3})

    def test_repo_versions(self):
        self.assert_classified(
            Source.compare(self.version1, self.version2, 3), Source.changelog(self.version1, self.version2, 2))

    def test_expansions(self):
        self.assert_classified(
            Expansion.compare(self.expansion1, self.expansion2, 3),
            Expansion.changelog(self.expansion1, self.expansion2, 2))

    def test_an_unretired_row_has_its_older_revisions_details(self):
        changelog = Source.changelog(self.version1, self.version2, 4)
        self.assertIn('prev_names', changelog['concepts']['changed_unretired']['unretired'])
        self.assertEqual(changelog['mappings']['changed_unretired']['unretired']['prev_map_type'], 'SAME-AS')

    def test_a_retired_concept_whose_mappings_alone_changed_is_marked_retired(self):
        concept = self.version1.concepts.get(mnemonic='stays-retired')
        mapping = MappingFactory(parent=concept.parent, from_concept=concept, mnemonic='from-retired')
        changed = MappingFactory(
            parent=concept.parent, from_concept=concept, to_concept=mapping.to_concept, mnemonic='from-retired',
            map_type='NARROWER-THAN', version='v2', versioned_object=mapping, is_latest_version=False)
        for revision, version in ((mapping, self.version1), (changed, self.version2)):
            revision.set_checksums()
            version.mappings.add(revision)

        row = Source.changelog(self.version1, self.version2, 2)['concepts']['changed_mappings_only']['stays-retired']

        self.assertTrue(row['retired'])
        self.assertEqual([m['id'] for m in row['mappings']['changed_major']], ['from-retired'])

    def test_a_removed_mapping_deleted_since_its_versions_map_was_saved_is_listed_by_id(self):
        Source.changelog(self.version1, self.version2, 2)  # saves both versions' checksum maps
        Mapping.objects.filter(mnemonic='retired-then-dropped').delete()

        changelog = Source.changelog(self.version1, self.version2, 2)

        self.assertEqual(
            changelog['mappings']['removed']['retired-then-dropped'], {'id': 'retired-then-dropped', 'retired': True})

    def test_a_removed_concept_deleted_since_its_versions_map_was_saved_still_says_retired(self):
        Source.changelog(self.version1, self.version2, 2)  # saves both versions' checksum maps
        Concept.objects.filter(mnemonic='retired-then-dropped').delete()

        row = Source.changelog(self.version1, self.version2, 2)['concepts']['removed']['retired-then-dropped']

        self.assertTrue(row['retired'])

    def test_versions_of_two_sources_take_members_of_the_version_a_row_is_from(self):
        mirror = OrganizationSourceFactory()
        mirror_version = OrganizationSourceFactory(
            organization=mirror.organization, mnemonic=mirror.mnemonic, version='v2')
        diff = Source.get_diff(self.version1, mirror_version, 'concepts', 2)
        source_id = self.version1.head.id

        self.assertEqual(
            [diff.get_label(_id, 'kept', key) for _id in (source_id, mirror.id) for key in ('removed', 'new')],
            ['kept', None, None, 'kept'])

    def test_across_two_sources_a_mapping_goes_under_a_concept_of_the_version_it_is_from(self):
        mirror = OrganizationSourceFactory()
        mirror_version = OrganizationSourceFactory(
            organization=mirror.organization, mnemonic=mirror.mnemonic, version='v2')
        concept = self.version1.concepts.get(mnemonic='kept')
        twin = ConceptFactory(parent=mirror, mnemonic='kept')  # the same concept in the mirror
        for _concept in (concept, twin):
            ConceptNameFactory(concept=_concept, locale='en', name='Kept', type='FULLY_SPECIFIED')
            _concept.set_checksums()
        mirror_version.concepts.add(twin)
        removed = MappingFactory(parent=concept.parent, from_concept=concept, mnemonic='from-kept')
        added = MappingFactory(parent=mirror, from_concept=concept, mnemonic='from-the-other-kept')
        for mapping, version in ((removed, self.version1), (added, mirror_version)):
            mapping.set_checksums()
            version.mappings.add(mapping)

        changelog = Source.changelog(self.version1, mirror_version, 2)

        row = changelog['concepts']['changed_mappings_only']['kept']
        self.assertEqual((row['display_name'], list(row['mappings'])), ('Kept', ['removed']))
        self.assertEqual([m['id'] for m in row['mappings']['removed']], ['from-kept'])
        self.assertEqual(list(changelog['mappings']['new']), ['from-the-other-kept'])

    def test_a_mapping_from_another_sources_concept_with_a_members_id_is_not_put_under_that_member(self):
        concept = self.version1.concepts.get(mnemonic='stays-retired')
        other = ConceptFactory(mnemonic='stays-retired')  # in another source
        mapping = MappingFactory(parent=concept.parent, from_concept=other, mnemonic='from-other')
        changed = MappingFactory(
            parent=concept.parent, from_concept=other, to_concept=mapping.to_concept, mnemonic='from-other',
            map_type='NARROWER-THAN', version='v2', versioned_object=mapping, is_latest_version=False)
        for revision, version in ((mapping, self.version1), (changed, self.version2)):
            revision.set_checksums()
            version.mappings.add(revision)

        changelog = Source.changelog(self.version1, self.version2, 2)

        self.assertNotIn('changed_mappings_only', changelog['concepts'])
        self.assertIn('from-other', changelog['mappings']['changed_major'])


class URIValidatorTest(OCLTestCase):
    validator = URIValidator()

    def test_invalid_value(self):
        with self.assertRaises(django.core.exceptions.ValidationError):
            self.validator([])

    def test_valid_http_uri(self):
        self.validator('https://openconceptlab.org/orgs/OCL/sources')

    def test_valid_custom_scheme_uri(self):
        self.validator('mailto:admin@openconceptlab.org')

    def test_invalid_uri_with_unsafe_char(self):
        with self.assertRaises(django.core.exceptions.ValidationError):
            self.validator("mailto::\nadmin")

    def test_invalid_uri_domain_too_long(self):
        with self.assertRaises(django.core.exceptions.ValidationError):
            hostname = "abc"*100
            self.validator("https://" + hostname)

    def test_invalid_uri_domain_wrong_char(self):
        with self.assertRaises(django.core.exceptions.ValidationError):
            self.validator("https://open[test/?test")

    def test_invalid_uri_ipv6(self):
        with self.assertRaises(django.core.exceptions.ValidationError):
            self.validator("https://[56FE::2159:5BBC::6594]")


class OCLOIDCAuthenticationBackendTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.backend = OCLOIDCAuthenticationBackend()
        self.claim = {
            'preferred_username': 'batman',
            'email': 'batman@gotham.com',
            'given_name': 'Bruce',
            'family_name': 'Wayne',
            'email_verified': True,
            'foo': 'bar'
        }

    @patch('core.users.models.UserProfile.objects')
    def test_create_user(self, user_manager_mock):
        self.backend.create_user(self.claim)
        user_manager_mock.create_user.assert_called_once_with(
            'batman',
            sso_id=self.claim.get('sub'),
            email='batman@gotham.com',
            first_name='Bruce',
            last_name='Wayne',
            verified=True,
            company=None,
            location=None
        )

    def test_update_user(self):
        user = Mock()
        user.is_dirty.return_value = True

        self.backend.update_user(user, self.claim)

        self.assertEqual(user.first_name, 'Bruce')
        self.assertEqual(user.last_name, 'Wayne')
        self.assertEqual(user.email, 'batman@gotham.com')

        user.save.assert_called_once()
        user.set_groups.assert_called_once_with([], _save=False)
        user.set_checksums.assert_called_once()

    def test_update_user_skips_save_when_not_dirty(self):
        user = Mock()
        user.first_name = 'Bruce'
        user.last_name = 'Wayne'
        user.email = 'batman@gotham.com'
        user.company = None
        user.location = None
        user.is_dirty.return_value = False

        self.backend.update_user(user, self.claim)

        user.save.assert_not_called()
        user.set_groups.assert_called_once_with([], _save=False)
        user.set_checksums.assert_not_called()

    def test_filter_users_by_claims(self):
        batman = UserProfileFactory(username='batman', email='batman@gotham.com')
        UserProfileFactory(username='superman@not-gotham.com')

        users = self.backend.filter_users_by_claims(self.claim)

        self.assertEqual(users.count(), 1)
        self.assertEqual(users.first(), batman)

        self.assertEqual(self.backend.filter_users_by_claims({**self.claim, 'preferred_username': None}).count(), 0)

    def test_filter_users_by_claims_matches_the_account_linked_to_sub_even_after_a_username_change(self):
        batman = UserProfileFactory(username='old-batman', sso_id='sub-1')
        UserProfileFactory(username='batman')

        users = self.backend.filter_users_by_claims({**self.claim, 'sub': 'sub-1'})

        self.assertEqual(list(users), [batman])

    def test_filter_users_by_claims_refuses_account_linked_to_a_different_sub(self):
        batman = UserProfileFactory(username='batman', sso_id='sub-1')

        with self.assertRaises(SSOIdentityMismatchRefused):
            self.backend.filter_users_by_claims({**self.claim, 'sub': 'sub-2'})

        batman.refresh_from_db()
        self.assertEqual(batman.sso_id, 'sub-1')

    def test_filter_users_by_claims_links_unlinked_account_on_username_with_its_verified_email(self):
        batman = UserProfileFactory(username='batman', email=' Batman@Gotham.com')

        users = self.backend.filter_users_by_claims({**self.claim, 'sub': 'sub-1'})
        self.backend.update_user(users[0], {**self.claim, 'sub': 'sub-1'})

        batman.refresh_from_db()
        self.assertEqual(batman.sso_id, 'sub-1')

    def test_filter_users_by_claims_refuses_unlinked_account_on_username_without_its_verified_email(self):
        batman = UserProfileFactory(username='batman', email='batman@gotham.com', first_name='Bat')
        without_email_verified = {key: value for key, value in self.claim.items() if key != 'email_verified'}

        for claims in [
                {**self.claim, 'email_verified': False},
                {**self.claim, 'email_verified': 'true'},
                without_email_verified,
                {**self.claim, 'email': 'joker@gotham.com'},
                {**self.claim, 'email': None},
                {**self.claim, 'email': ''},
        ]:
            for sub_claims in [claims, {**claims, 'sub': 'sub-1'}]:
                with self.subTest(claims=sub_claims):
                    with patch('core.users.models.UserProfile.save') as save_mock:
                        with self.assertRaises(SSOUnlinkedAccountRefused):
                            self.backend.filter_users_by_claims(sub_claims)
                    save_mock.assert_not_called()

        batman.refresh_from_db()
        self.assertEqual(batman.email, 'batman@gotham.com')
        self.assertEqual(batman.first_name, 'Bat')
        self.assertIsNone(batman.sso_id)

    def test_filter_users_by_claims_matches_linked_account_on_username_without_sub(self):
        batman = UserProfileFactory(username='batman', email='batman@gotham.com', sso_id='sub-1')

        users = self.backend.filter_users_by_claims({**self.claim, 'email': 'joker@gotham.com'})

        self.assertEqual(list(users), [batman])

    def test_update_user_keeps_a_stored_sso_id(self):
        user = Mock(sso_id='sub-1')
        user.is_dirty.return_value = False
        self.backend.update_user(user, {**self.claim, 'sub': 'sub-2'})
        self.assertEqual(user.sso_id, 'sub-1')

    def test_filter_users_by_claims_prefers_the_exact_username(self):
        UserProfileFactory(username='Batman', email='batman@gotham.com')
        batman = UserProfileFactory(username='batman', email='batman@gotham.com')

        with self.assertNumQueries(1):
            users = self.backend.filter_users_by_claims(self.claim)
            self.assertEqual(list(users), [batman])

    def test_filter_users_by_claims_matches_username_ignoring_case_with_its_verified_email(self):
        batman = UserProfileFactory(username='Batman', email=' Batman@Gotham.com')

        users = self.backend.filter_users_by_claims({**self.claim, 'sub': 'sub-1'})
        self.assertEqual(list(users), [batman])
        self.backend.update_user(users[0], {**self.claim, 'sub': 'sub-1'})

        batman.refresh_from_db()
        self.assertEqual(batman.username, 'Batman')
        self.assertEqual(batman.sso_id, 'sub-1')
        self.assertEqual(UserProfile.objects.filter(username__iexact='batman').count(), 1)

    def test_filter_users_by_claims_refuses_username_ignoring_case_without_its_verified_email(self):
        batman = UserProfileFactory(username='Batman', email='batman@gotham.com', first_name='Bat')
        without_email_verified = {key: value for key, value in self.claim.items() if key != 'email_verified'}

        for claims in [
                {**self.claim, 'email_verified': False},
                {**self.claim, 'email_verified': 'true'},
                without_email_verified,
                {**self.claim, 'email': 'joker@gotham.com'},
                {**self.claim, 'email': None},
                {**self.claim, 'email': ''},
        ]:
            with self.subTest(claims=claims):
                with patch('core.users.models.UserProfile.save') as save_mock:
                    with self.assertRaises(SSOUsernameCaseMismatchRefused):
                        self.backend.filter_users_by_claims(claims)
                save_mock.assert_not_called()

        batman.refresh_from_db()
        self.assertEqual(batman.first_name, 'Bat')
        self.assertIsNone(batman.sso_id)

    def test_filter_users_by_claims_refuses_several_accounts_matching_username_ignoring_case(self):
        UserProfileFactory(username='Batman', email='batman@gotham.com')
        UserProfileFactory(username='BatMan', email='joker@gotham.com')

        with self.assertRaises(SSOUsernameCaseMismatchRefused):
            self.backend.filter_users_by_claims(self.claim)

    def test_filter_users_by_claims_refuses_username_ignoring_case_linked_to_a_different_sub(self):
        UserProfileFactory(username='Batman', email='batman@gotham.com', sso_id='sub-1')

        with self.assertRaises(SSOIdentityMismatchRefused):
            self.backend.filter_users_by_claims({**self.claim, 'sub': 'sub-2'})

    def test_filter_users_by_claims_reactivates_deactivated_user_ignoring_case_with_its_verified_email(self):
        robin = UserProfileFactory(username='Robin', email='robin@gotham.com')
        robin.deactivate()

        users = self.backend.filter_users_by_claims(
            {**self.claim, 'preferred_username': 'robin', 'email': 'robin@gotham.com'})

        self.assertEqual(list(users), [robin])
        robin.refresh_from_db()
        self.assertTrue(robin.is_active)

    def test_filter_users_by_claims_reactivates_deactivated_user_with_its_verified_email(self):
        batman = UserProfileFactory(username='batman', email='Batman@Gotham.com ')
        source = UserSourceFactory(user=batman)
        collection = UserCollectionFactory(user=batman)
        batman.deactivate()
        source.refresh_from_db()
        collection.refresh_from_db()
        self.assertFalse(source.is_active)
        self.assertFalse(collection.is_active)

        users = self.backend.filter_users_by_claims(self.claim)

        self.assertEqual(list(users), [batman])
        self.assertTrue(users[0].is_active)
        batman.refresh_from_db()
        self.assertTrue(batman.is_active)
        self.assertTrue(batman.verified)
        self.assertIsNone(batman.deactivated_at)
        self.assertEqual(batman.status, 'verified')
        source.refresh_from_db()
        collection.refresh_from_db()
        self.assertTrue(source.is_active)
        self.assertTrue(collection.is_active)

    def test_filter_users_by_claims_refuses_deactivated_user_without_its_verified_email(self):
        batman = UserProfileFactory(username='batman', email='batman@gotham.com', first_name='Bat')
        source = UserSourceFactory(user=batman)
        collection = UserCollectionFactory(user=batman)
        batman.deactivate()
        batman.refresh_from_db()
        deactivated_at = batman.deactivated_at
        updated_at = batman.updated_at
        without_email_verified = {key: value for key, value in self.claim.items() if key != 'email_verified'}

        for claims in [
                {**self.claim, 'email_verified': False},
                {**self.claim, 'email_verified': 'true'},
                without_email_verified,
                {**self.claim, 'email': 'joker@gotham.com'},
                {**self.claim, 'email': None},
                {**self.claim, 'email': 42},
                {**self.claim, 'email': ['batman@gotham.com']},
        ]:
            with self.subTest(claims=claims):
                with patch('core.users.models.UserProfile.save') as save_mock:
                    with self.assertRaises(DeactivatedAccountLoginRefused):
                        self.backend.filter_users_by_claims(claims)
                save_mock.assert_not_called()

                batman.refresh_from_db()
                self.assertFalse(batman.is_active)
                self.assertFalse(batman.verified)
                self.assertEqual(batman.email, 'batman@gotham.com')
                self.assertEqual(batman.first_name, 'Bat')
                self.assertEqual(batman.deactivated_at, deactivated_at)
                self.assertEqual(batman.updated_at, updated_at)
                source.refresh_from_db()
                collection.refresh_from_db()
                self.assertFalse(source.is_active)
                self.assertFalse(collection.is_active)

    def test_filter_users_by_claims_looks_up_the_user_once(self):
        UserProfileFactory(username='batman', email='batman@gotham.com')

        with self.assertNumQueries(1):
            users = self.backend.filter_users_by_claims(self.claim)
            self.assertEqual(len(users), 1)
            self.assertEqual(users[0].username, 'batman')

    def test_filter_users_by_claims_refuses_deactivated_user_without_email(self):
        batman = UserProfileFactory(username='batman', email='')
        batman.deactivate()

        with self.assertRaises(DeactivatedAccountLoginRefused):
            self.backend.filter_users_by_claims({**self.claim, 'email': ''})

        batman.refresh_from_db()
        self.assertFalse(batman.is_active)

    @patch('core.common.backends.OCLOIDCAuthenticationBackend.get_userinfo')
    def test_get_or_create_user_for_active_user(self, get_userinfo_mock):
        get_userinfo_mock.return_value = {**self.claim, 'sub': 'sub-1'}
        batman = UserProfileFactory(username='batman', email='old@gotham.com', first_name='Bat', sso_id='sub-1')

        user = self.backend.get_or_create_user('access-token', None, None)

        self.assertEqual(user, batman)
        batman.refresh_from_db()
        self.assertTrue(batman.is_active)
        self.assertEqual(batman.email, 'batman@gotham.com')
        self.assertEqual(batman.first_name, 'Bruce')

    @patch('core.common.backends.OCLOIDCAuthenticationBackend.get_userinfo')
    def test_get_or_create_user_for_deactivated_user(self, get_userinfo_mock):
        batman = UserProfileFactory(username='batman', email='batman@gotham.com', first_name='Bat')
        batman.deactivate()

        get_userinfo_mock.return_value = {**self.claim, 'email': 'joker@gotham.com'}
        with patch.object(self.backend, 'update_user') as update_user_mock, \
                patch.object(self.backend, 'create_user') as create_user_mock:
            with self.assertRaises(DeactivatedAccountLoginRefused):
                self.backend.get_or_create_user('access-token', None, None)
        update_user_mock.assert_not_called()
        create_user_mock.assert_not_called()
        self.assertEqual(UserProfile.objects.filter(username__iexact='batman').count(), 1)
        batman.refresh_from_db()
        self.assertFalse(batman.is_active)
        self.assertEqual(batman.email, 'batman@gotham.com')
        self.assertEqual(batman.first_name, 'Bat')

        get_userinfo_mock.return_value = self.claim
        user = self.backend.get_or_create_user('access-token', None, None)

        self.assertEqual(user, batman)
        batman.refresh_from_db()
        self.assertTrue(batman.is_active)
        self.assertEqual(batman.first_name, 'Bruce')

    @patch('core.common.backends.OCLOIDCAuthenticationBackend.get_userinfo')
    def test_get_or_create_user_for_unlinked_user(self, get_userinfo_mock):
        batman = UserProfileFactory(username='batman', email='batman@gotham.com', first_name='Bat')

        get_userinfo_mock.return_value = {**self.claim, 'sub': 'sub-1', 'email': 'joker@gotham.com'}
        with patch.object(self.backend, 'update_user') as update_user_mock, \
                patch.object(self.backend, 'create_user') as create_user_mock:
            with self.assertRaises(SSOUnlinkedAccountRefused):
                self.backend.get_or_create_user('access-token', None, None)
        update_user_mock.assert_not_called()
        create_user_mock.assert_not_called()
        batman.refresh_from_db()
        self.assertIsNone(batman.sso_id)
        self.assertEqual(batman.email, 'batman@gotham.com')

        get_userinfo_mock.return_value = {**self.claim, 'sub': 'sub-1'}
        user = self.backend.get_or_create_user('access-token', None, None)

        self.assertEqual(user, batman)
        batman.refresh_from_db()
        self.assertEqual(batman.sso_id, 'sub-1')
        self.assertEqual(batman.first_name, 'Bruce')

    @patch('core.common.backends.OCLOIDCAuthenticationBackend.get_userinfo')
    def test_get_or_create_user_for_mixed_case_user(self, get_userinfo_mock):
        old_batman = UserProfileFactory(username='Batman', email='batman@gotham.com', first_name='Bat')

        get_userinfo_mock.return_value = {**self.claim, 'email': 'joker@gotham.com'}
        with patch.object(self.backend, 'create_user') as create_user_mock:
            with self.assertRaises(SSOUsernameCaseMismatchRefused):
                self.backend.get_or_create_user('access-token', None, None)
        create_user_mock.assert_not_called()
        self.assertEqual(UserProfile.objects.filter(username__iexact='batman').count(), 1)

        get_userinfo_mock.return_value = self.claim
        user = self.backend.get_or_create_user('access-token', None, None)

        self.assertEqual(user, old_batman)
        self.assertEqual(UserProfile.objects.filter(username__iexact='batman').count(), 1)
        old_batman.refresh_from_db()
        self.assertEqual(old_batman.username, 'Batman')
        self.assertEqual(old_batman.first_name, 'Bruce')

    @patch('mozilla_django_oidc.auth.OIDCAuthenticationBackend.authenticate')
    def test_authenticate_fails_and_drops_stored_tokens_when_sign_in_is_refused(self, authenticate_mock):
        def store_tokens_then_refuse(request, **kwargs):  # pylint: disable=unused-argument
            request.session['oidc_access_token'] = 'access-token'
            request.session['oidc_id_token'] = 'id-token'
            raise DeactivatedAccountLoginRefused()
        authenticate_mock.side_effect = store_tokens_then_refuse
        request = Mock(session={'other': 'kept'})

        self.assertIsNone(self.backend.authenticate(request, nonce='nonce'))

        authenticate_mock.assert_called_once()
        self.assertEqual(request.session, {'other': 'kept'})

    @override_settings(TEST_MODE=False, ES_SYNC=False, OIDC_SERVER_URL='https://sso.example.org')
    @patch('core.common.backends.OCLOIDCAuthenticationBackend.get_userinfo')
    def test_bearer_request_for_deactivated_user(self, get_userinfo_mock):
        """Through the real middleware, DRF OIDC authentication and backend"""
        batman = UserProfileFactory(username='batman', email='batman@gotham.com', first_name='Bat')
        batman.deactivate()
        middleware = RequireAuthenticationMiddleware(lambda request: HttpResponse('ok'))

        def get(claims):
            get_userinfo_mock.return_value = claims
            request = RequestFactory().get('/user/', HTTP_AUTHORIZATION='Bearer sso-token')
            request.user = AnonymousUser()
            return request, middleware(request)

        _, response = get({**self.claim, 'email': 'joker@gotham.com'})

        self.assertEqual(response.status_code, 401)
        self.assertIn('deactivated OCL account', json.loads(response.content)['detail'])
        batman.refresh_from_db()
        self.assertFalse(batman.is_active)
        self.assertEqual(batman.email, 'batman@gotham.com')
        self.assertEqual(batman.first_name, 'Bat')

        request, response = get(self.claim)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(request.user, batman)
        batman.refresh_from_db()
        self.assertTrue(batman.is_active)
        self.assertEqual(batman.first_name, 'Bruce')


class ChecksumTest(OCLTestCase):
    def test_generate(self):
        self.assertIsNotNone(Checksum.generate('foo'))
        self.assertEqual(len(Checksum.generate('foo')), 32)
        self.assertIsInstance(Checksum.generate('foo'), str)

        # keys order
        self.assertEqual(
            Checksum.generate({'foo': 'bar', 'bar': 'foo'}), Checksum.generate({'bar': 'foo', 'foo': 'bar'})
        )
        self.assertEqual(
            Checksum.generate({'a': 1, 'z': 100}), Checksum.generate({'z': 100, 'a': 1})
        )

        # datatype
        self.assertEqual(Checksum.generate({'a': 1}), Checksum.generate({'a': 1.0}))
        self.assertEqual(Checksum.generate({'a': 1.1}), Checksum.generate({'a': 1.10}))

        # value order
        self.assertEqual(Checksum.generate([1, 2, 3]), Checksum.generate([2, 1, 3]))
        self.assertEqual(Checksum.generate({'a': [1, 2, 3]}), Checksum.generate({'a': [2, 1, 3]}))
        self.assertEqual(
            Checksum.generate({'a': {'b': [1, 2, 3], 'c': 'd'}}), Checksum.generate({'a': {'c': 'd', 'b': [3, 1, 2]}}))
        self.assertEqual(
            Checksum.generate(
                [
                    {'foo': 'bar', 'bar': 'foo'},
                    {'1': '2',}
                ]
            ),
            Checksum.generate(
                [
                    {'1': '2',},
                    {'foo': 'bar', 'bar': 'foo'}
                ]
            )
        )
        self.assertIsNotNone(Checksum.generate(uuid.uuid4()))
        self.assertNotEqual(
            Checksum.generate({'a': {'b': [1, 2, 3], 'c': 'd'}}), Checksum.generate({'a': {'c': [1, 2, 3], 'b': 'd'}}))

        concept1 = ConceptFactory(mnemonic=encode_string('Foo/bar', safe=' '))

        from ocldev.checksum import Checksum as ChecksumBase
        self.assertEqual(
            ChecksumBase('concept', ConceptDetailSerializer(concept1).data, 'standard').generate(),
            concept1.checksums['standard']
        )
        concept2 = ConceptFactory(mnemonic=encode_string('bar/bar', safe=' '))
        mapping1 = MappingFactory(
            from_concept=concept1, to_concept=concept2,
            from_concept_code=concept1.mnemonic, to_concept_code=concept2.mnemonic
        )

        mapping_data = MappingDetailSerializer(mapping1).data
        self.assertEqual(
            ChecksumBase('mapping', mapping_data, 'standard').generate(),
            mapping1.checksums['standard']
        )
        self.assertEqual(
            ChecksumBase('mapping', mapping_data, 'smart').generate(),
            mapping1.checksums['smart']
        )

    def test_repo_checksums_ignore_bookkeeping_extras(self):
        source = OrganizationSourceFactory(extras={})
        collection = OrganizationCollectionFactory(extras={'foo': 'bar'})
        source_checksums = source.get_all_checksums()
        collection_checksums = collection.get_all_checksums()

        source.extras = {'__export_time': '693.04'}
        collection.extras = {'foo': 'bar', '__export_time': '693.04'}

        self.assertEqual(source.get_all_checksums(), source_checksums)
        self.assertEqual(collection.get_all_checksums(), collection_checksums)

        source.extras = {'foo': 'bar'}
        self.assertNotEqual(source.get_all_checksums()['standard'], source_checksums['standard'])

    def test_diff_with_precomputed_maps_matches_queryset_driven(self):
        concept1 = ConceptFactory(mnemonic='c1')
        concept2 = ConceptFactory(mnemonic='c2')
        concept3 = ConceptFactory(mnemonic='c3', retired=True)
        for concept in (concept1, concept2, concept3):
            concept.set_checksums()

        queryset = Concept.objects.filter(id__in=[concept1.id, concept2.id, concept3.id])
        via_queryset = ChecksumDiff(resources1=queryset, resources2=queryset, verbosity=3)
        via_queryset.process()

        precomputed_map = ChecksumDiff.build_map(queryset)
        via_map = ChecksumDiff(resources1_map=precomputed_map, resources2_map=precomputed_map, verbosity=3)
        via_map.process()

        self.assertEqual(via_queryset.result, via_map.result)
        self.assertIsNone(via_map.resources1)
        self.assertIsNone(via_map.resources2)


class ChecksumViewTest(OCLAPITestCase):
    def setUp(self):
        self.token = UserProfile.objects.get(username='ocladmin').get_token()

    @patch('core.common.checksums.Checksum.generate')
    def test_post_400(self, checksum_generate_mock):
        response = self.client.post(
            '/$checksum/standard/',
            {},
            HTTP_AUTHORIZATION=f"Token {self.token}",
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        checksum_generate_mock.assert_not_called()

        response = self.client.post(
            '/$checksum/smart/',
            {"foo": "bar"},
            HTTP_AUTHORIZATION=f"Token {self.token}",
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        checksum_generate_mock.assert_not_called()

        response = self.client.post(
            '/$checksum/smart/?resource=foobar',
            {"foo": "bar"},
            HTTP_AUTHORIZATION=f"Token {self.token}",
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'error': 'Invalid resource: foobar'})
        checksum_generate_mock.assert_not_called()

    @patch('core.common.checksums.ChecksumBase.generate')
    def test_post_200_concept(self, checksum_generate_mock):
        checksum_generate_mock.return_value = 'checksum'

        response = self.client.post(
            '/$checksum/standard/?resource=concept',
            data={'foo': 'bar', 'concept_class': 'foobar', 'extras': {}},
            HTTP_AUTHORIZATION=f"Token {self.token}",
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, 'checksum')


class FeedbackViewTest(OCLAPITestCase):
    def assert_sent_only_to_community(self):
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].recipients(), [settings.COMMUNITY_EMAIL])

    def test_post_400_without_description_and_url(self):
        response = self.client.post('/feedback/', {'email': 'guest@example.com'}, format='json')

        self.assertEqual(response.status_code, 400)
        # the request logger emails a 4xx to the admins
        recipients = [recipient for message in mail.outbox for recipient in message.recipients()]
        self.assertNotIn(settings.COMMUNITY_EMAIL, recipients)
        self.assertNotIn('guest@example.com', recipients)

    def test_post_signed_out(self):
        response = self.client.post(
            '/feedback/',
            {'description': 'Nice', 'url': '/orgs/OCL/', 'name': 'Guest Name', 'email': 'guest@example.com'},
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assert_sent_only_to_community()
        self.assertEqual(
            mail.outbox[0].body,
            'Nice\n\nURL: /orgs/OCL/\n\nReported By: Guest Name\n\nReply To: guest@example.com'
        )

    def test_post_signed_out_without_name_and_email(self):
        response = self.client.post('/feedback/', {'description': 'Nice'}, format='json')

        self.assertEqual(response.status_code, 200)
        self.assert_sent_only_to_community()
        self.assertEqual(mail.outbox[0].body, 'Nice\n\nReported By: Guest')

    def test_post_signed_in(self):
        user = UserProfileFactory(username='reporter', email='reporter@example.com')

        response = self.client.post(
            '/feedback/',
            {'description': 'Nice', 'name': 'Other', 'email': 'other@example.com'},
            HTTP_AUTHORIZATION=f'Token {user.get_token()}',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assert_sent_only_to_community()
        self.assertEqual(mail.outbox[0].body, 'Nice\n\nReported By: reporter\n\nReply To: reporter@example.com')


@patch.dict('rest_framework.throttling.UserRateThrottle.THROTTLE_RATES', {
    'guest_minute': '400/minute',
    'guest_day': '10000/day',
    'standard_minute': '500/minute',
    'standard_day': '20000/day',
    'core_minute': '1000/minute',
    'core_day': '40000/day',
    'match_standard_minute': '300/minute',
    'match_standard_day': '5000/day',
    'match_core_minute': '1000/minute',
    'match_core_day': '20000/day',
}, clear=True)
@override_settings(ENABLE_THROTTLING=True)
class ThrottleUtilTest(OCLTestCase):
    """Verify throttle selection for guest, standard, core, and superuser auth groups."""

    def test_get_throttles_for_guest_user(self):
        throttles = ThrottleUtil.get_throttles_by_user_plan(AnonymousUser())

        self.assertIsInstance(throttles[0], GuestMinuteThrottle)
        self.assertIsInstance(throttles[1], GuestDayThrottle)

    def test_get_throttles_for_standard_user(self):
        user = UserProfileFactory()

        throttles = ThrottleUtil.get_throttles_by_user_plan(user)

        self.assertIsInstance(throttles[0], StandardMinuteThrottle)
        self.assertIsInstance(throttles[1], StandardDayThrottle)

    def test_get_throttles_for_core_user(self):
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=CORE_USER_GROUP))

        throttles = ThrottleUtil.get_throttles_by_user_plan(user)

        self.assertTrue(user.is_core_group)
        self.assertIsInstance(throttles[0], CoreMinuteThrottle)
        self.assertIsInstance(throttles[1], CoreDayThrottle)

    def test_get_throttles_for_superuser(self):
        """Superusers must bypass view throttling entirely."""
        user = UserProfileFactory(is_superuser=True, is_staff=True)

        throttles = ThrottleUtil.get_throttles_by_user_plan(user)

        self.assertEqual(throttles, [])

    def test_get_match_throttles_for_guest_user(self):
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=GUEST_GROUP))

        throttles = ThrottleUtil.get_match_throttles_by_user_plan(user)

        self.assertIsInstance(throttles[0], GuestMinuteThrottle)
        self.assertIsInstance(throttles[1], GuestDayThrottle)

    def test_get_match_throttles_for_standard_user(self):
        user = UserProfileFactory()

        throttles = ThrottleUtil.get_match_throttles_by_user_plan(user)

        self.assertIsInstance(throttles[0], MatchStandardMinuteThrottle)
        self.assertIsInstance(throttles[1], MatchStandardDayThrottle)

    def test_get_match_throttles_for_core_user(self):
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=CORE_USER_GROUP))

        throttles = ThrottleUtil.get_match_throttles_by_user_plan(user)

        self.assertIsInstance(throttles[0], MatchCoreMinuteThrottle)
        self.assertIsInstance(throttles[1], MatchCoreDayThrottle)

    def test_get_match_throttles_for_superuser(self):
        """Superusers must bypass match throttling entirely."""
        user = UserProfileFactory(is_superuser=True, is_staff=True)

        throttles = ThrottleUtil.get_match_throttles_by_user_plan(user)

        self.assertEqual(throttles, [])

    def test_core_user_gets_core_throttle_not_standard(self):
        """Core group membership must take precedence over the standard fallthrough."""
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=CORE_USER_GROUP))

        throttles = ThrottleUtil.get_throttles_by_user_plan(user)
        match_throttles = ThrottleUtil.get_match_throttles_by_user_plan(user)

        # Must NOT fall through to standard
        self.assertNotIsInstance(throttles[0], StandardMinuteThrottle)
        self.assertNotIsInstance(throttles[1], StandardDayThrottle)
        self.assertNotIsInstance(match_throttles[0], MatchStandardMinuteThrottle)
        self.assertNotIsInstance(match_throttles[1], MatchStandardDayThrottle)

        # Must get core
        self.assertIsInstance(throttles[0], CoreMinuteThrottle)
        self.assertIsInstance(throttles[1], CoreDayThrottle)
        self.assertIsInstance(match_throttles[0], MatchCoreMinuteThrottle)
        self.assertIsInstance(match_throttles[1], MatchCoreDayThrottle)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class LexicalVariantsTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        # locmem has no delete_pattern; add a shim so invalidate_cache() works in tests
        if not hasattr(cache, 'delete_pattern'):
            cache.delete_pattern = lambda pattern: cache.clear()
        cache.clear()

    def test_tokenize_lowercases_and_splits(self):
        from core.common.lexical_variants import LexicalVariantDictionary
        self.assertEqual(LexicalVariantDictionary.tokenize("Leukaemia"), ["leukaemia"])
        self.assertEqual(LexicalVariantDictionary.tokenize("Anti-HCV IgG"), ["anti", "hcv", "igg"])
        self.assertEqual(LexicalVariantDictionary.tokenize("  spaced   out  "), ["spaced", "out"])
        self.assertEqual(LexicalVariantDictionary.tokenize(""), [])
        self.assertEqual(LexicalVariantDictionary.tokenize(None), [])

    @patch('core.common.lexical_variants.LexicalVariantDictionary._resolve_source')
    @patch('core.common.lexical_variants.LexicalVariantDictionary._load_dictionary')
    def test_returns_variants_for_known_token(self, mock_load, mock_resolve):
        from core.common.lexical_variants import LexicalVariant, LexicalVariantDictionary
        mock_resolve.return_value = MagicMock(uri='/orgs/OCL/sources/lexical-variants-en/', version='HEAD')
        mock_load.return_value = {
            'leukaemia': [LexicalVariant(
                term='leukemia', name_type='Fully Specified', locale='en-US',
                source_concept_uri='/orgs/OCL/sources/lexical-variants-en/concepts/leukemia/',
            )],
            'leukemia': [LexicalVariant(
                term='leukaemia', name_type='Fully Specified', locale='en-GB',
                source_concept_uri='/orgs/OCL/sources/lexical-variants-en/concepts/leukemia/',
            )],
        }

        variants = LexicalVariantDictionary.get_lexical_variants('leukaemia')
        self.assertEqual(len(variants), 1)
        self.assertEqual(variants[0].term, 'leukemia')
        self.assertEqual(variants[0].locale, 'en-US')

        terms = LexicalVariantDictionary.get_variant_terms('leukemia')
        self.assertEqual(terms, ['leukaemia'])

    @patch('core.common.lexical_variants.LexicalVariantDictionary._resolve_source')
    @patch('core.common.lexical_variants.LexicalVariantDictionary._load_dictionary')
    def test_returns_empty_for_unknown_token(self, mock_load, mock_resolve):
        """Regression: words containing 'hem'/'haem' as a substring must NOT match."""
        from core.common.lexical_variants import LexicalVariant, LexicalVariantDictionary
        mock_resolve.return_value = MagicMock(uri='/orgs/OCL/sources/lexical-variants-en/', version='HEAD')
        mock_load.return_value = {
            'hemorrhage': [LexicalVariant(
                term='haemorrhage', name_type='Fully Specified', locale='en-GB',
                source_concept_uri='/orgs/OCL/sources/lexical-variants-en/concepts/hemorrhage/',
            )],
        }

        for false_positive in ['themselves', 'anthem', 'hemisphere', 'hemp', 'hemlock', 'remember']:
            with self.subTest(token=false_positive):
                self.assertEqual(LexicalVariantDictionary.get_lexical_variants(false_positive), [])

    @patch('core.common.lexical_variants.LexicalVariantDictionary._resolve_source')
    def test_returns_empty_when_source_missing(self, mock_resolve):
        from core.common.lexical_variants import LexicalVariantDictionary
        mock_resolve.return_value = None
        self.assertEqual(LexicalVariantDictionary.get_lexical_variants('leukaemia'), [])

    def test_returns_empty_for_empty_input(self):
        from core.common.lexical_variants import LexicalVariantDictionary
        self.assertEqual(LexicalVariantDictionary.get_lexical_variants(''), [])
        self.assertEqual(LexicalVariantDictionary.get_lexical_variants(None), [])

    @patch('core.common.lexical_variants.LexicalVariantDictionary._resolve_source')
    @patch('core.common.lexical_variants.LexicalVariantDictionary._load_dictionary')
    def test_caches_dictionary_per_source_version(self, mock_load, mock_resolve):
        from core.common.lexical_variants import LexicalVariantDictionary
        mock_resolve.return_value = MagicMock(uri='/orgs/OCL/sources/lexical-variants-en/', version='v1.0')
        mock_load.return_value = {}

        LexicalVariantDictionary.get_lexical_variants('leukaemia')
        LexicalVariantDictionary.get_lexical_variants('color')
        LexicalVariantDictionary.get_lexical_variants('anything')
        self.assertEqual(mock_load.call_count, 1)

        LexicalVariantDictionary.invalidate_cache()
        LexicalVariantDictionary.get_lexical_variants('leukaemia')
        self.assertEqual(mock_load.call_count, 2)

    @patch('core.common.lexical_variants.LexicalVariantDictionary._resolve_source')
    @patch('core.common.lexical_variants.LexicalVariantDictionary._load_dictionary')
    def test_multi_token_input_expands_each_known_token(self, mock_load, mock_resolve):
        from core.common.lexical_variants import LexicalVariant, LexicalVariantDictionary
        mock_resolve.return_value = MagicMock(uri='/orgs/OCL/sources/lexical-variants-en/', version='HEAD')
        mock_load.return_value = {
            'leukaemia': [LexicalVariant(
                term='leukemia', name_type='Fully Specified', locale='en-US',
                source_concept_uri='/orgs/OCL/sources/lexical-variants-en/concepts/leukemia/',
            )],
            'colour': [LexicalVariant(
                term='color', name_type='Fully Specified', locale='en-US',
                source_concept_uri='/orgs/OCL/sources/lexical-variants-en/concepts/color/',
            )],
        }

        terms = LexicalVariantDictionary.get_variant_terms('childhood leukaemia colour')
        self.assertEqual(set(terms), {'leukemia', 'color'})


class ESSplitIndexCommandTest(OCLTestCase):
    @staticmethod
    def get_client(**overrides):
        client = MagicMock()
        client.options.return_value = client
        client.indices.exists_alias.return_value = False
        client.indices.exists.return_value = True
        client.indices.get_settings.return_value = {
            'concepts': {'settings': {'index': {'number_of_shards': '1', 'number_of_replicas': '0'}}}}
        client.cluster.health.return_value = {'status': 'green', 'timed_out': False}
        client.cat.shards.return_value = [{'prirep': 'p', 'node': 'es2', 'store': str(10 * 1024 ** 3)}]
        client.cat.allocation.return_value = [
            {'node': 'es', 'disk.used': '0', 'disk.total': str(10 * 1024 ** 3)},
            {'node': 'es2', 'disk.used': str(45 * 1024 ** 3), 'disk.total': str(100 * 1024 ** 3)},
        ]
        client.count.return_value = {'count': 42}
        for attr, value in overrides.items():
            obj = client
            *path, last = attr.split('.')
            for part in path:
                obj = getattr(obj, part)
            setattr(obj, last, value)
        return client

    def run_command(self, client, *args):
        stderr = Mock()
        with patch('core.common.management.commands.es_split_index.connections.get_connection', return_value=client):
            call_command('es_split_index', 'concepts', *args, stdout=Mock(), stderr=stderr)
        return stderr

    def test_splits_then_swaps_alias_atomically(self):
        client = self.get_client()

        self.run_command(client, '--shards', '6', '--yes')

        client.indices.add_block.assert_called_once_with(index='concepts', block='write')
        client.indices.put_settings.assert_not_called()
        client.indices.flush.assert_called_once_with(index='concepts')
        split_kwargs = client.indices.split.call_args[1]
        target = split_kwargs['target']
        self.assertRegex(target, r'^concepts-\d{20}$')
        self.assertEqual(split_kwargs['settings'], {
            'index.number_of_shards': 6, 'index.number_of_replicas': 0, 'index.blocks.write': None,
            'index.routing.allocation.require._name': 'es2'})
        client.cluster.health.assert_called_with(index=target, wait_for_status='green', timeout='3600s')
        client.options.assert_any_call(max_retries=0)
        client.indices.update_aliases.assert_called_once_with(actions=[
            {'add': {'index': target, 'alias': 'concepts'}},
            {'remove_index': {'index': 'concepts'}},
        ])
        client.indices.delete.assert_not_called()

    def test_dry_run_changes_nothing(self):
        client = self.get_client()

        self.run_command(client, '--shards', '6', '--dry-run')

        client.indices.add_block.assert_not_called()
        client.indices.split.assert_not_called()
        client.indices.update_aliases.assert_not_called()

    @patch('builtins.input', return_value='n')
    def test_asks_before_blocking_writes(self, input_mock):
        client = self.get_client()

        with self.assertRaisesMessage(CommandError, 'nothing changed'):
            self.run_command(client, '--shards', '6')

        input_mock.assert_called_once()
        client.indices.add_block.assert_not_called()
        client.indices.split.assert_not_called()

    def test_preflight_rejects_unsafe_sources(self):
        cases = [
            ({'indices.exists_alias.return_value': True}, 'already an alias'),
            ({'indices.exists.return_value': False}, "doesn't exist"),
            ({'indices.get_settings.return_value': {
                'concepts': {'settings': {'index': {'number_of_shards': '3'}}}}}, 'only 1 is supported'),
            ({'indices.get_settings.return_value': {'concepts': {'settings': {'index': {
                'number_of_shards': '1', 'blocks': {'read_only_allow_delete': 'true'}}}}}}, 'blocks set'),
            ({'cluster.health.return_value': {'status': 'red'}}, 'not green'),
            ({'cat.allocation.return_value': [  # 76 + 10 GB of 100: past 85% while the shards merge apart
                {'node': 'es2', 'disk.used': str(76 * 1024 ** 3), 'disk.total': str(100 * 1024 ** 3)}]},
             'could reach 86% disk'),
        ]
        for overrides, message in cases:
            client = self.get_client(**overrides)
            with self.assertRaisesMessage(CommandError, message):
                self.run_command(client, '--shards', '6', '--yes')
            client.indices.add_block.assert_not_called()

        with self.assertRaisesMessage(CommandError, 'at least 2'):
            self.run_command(self.get_client(), '--shards', '1')

    def test_rolls_back_when_counts_differ(self):
        client = self.get_client()
        client.count.side_effect = [{'count': 42}, {'count': 41}]

        with self.assertRaisesMessage(CommandError, 'Doc counts differ'):
            self.run_command(client, '--shards', '6', '--yes')

        self.assert_rolled_back(client)

    def test_rolls_back_when_split_fails(self):
        client = self.get_client()
        client.indices.split.side_effect = Exception('boom')

        with self.assertRaisesMessage(CommandError, 'rolled back: boom'):
            self.run_command(client, '--shards', '6', '--yes')

        self.assert_rolled_back(client)

    def test_rolls_back_when_target_never_turns_green(self):
        client = self.get_client()
        client.cluster.health.side_effect = [
            {'status': 'green', 'timed_out': False}, {'status': 'yellow', 'timed_out': True}]

        with self.assertRaisesMessage(CommandError, "isn't green"):
            self.run_command(client, '--shards', '6', '--yes')

        self.assert_rolled_back(client)

    def test_clears_a_block_that_applied_but_timed_out(self):
        client = self.get_client()
        client.indices.add_block.side_effect = Exception('ConnectionTimeout')

        with self.assertRaisesMessage(CommandError, 'rolled back: ConnectionTimeout'):
            self.run_command(client, '--shards', '6', '--yes')

        client.indices.split.assert_not_called()
        client.indices.put_settings.assert_called_once_with(index='concepts', settings={'index.blocks.write': None})

    def test_does_not_roll_back_a_swap_that_went_through(self):
        client = self.get_client()
        client.indices.update_aliases.side_effect = Exception('ConnectionTimeout')  # applied, response lost
        client.indices.exists_alias.side_effect = [False, True]  # preflight, then the reconcile check

        stderr = self.run_command(client, '--shards', '6', '--yes')

        target = client.indices.split.call_args[1]['target']
        client.indices.exists_alias.assert_called_with(name='concepts', index=target)
        client.indices.delete.assert_not_called()
        client.indices.put_settings.assert_not_called()
        self.assertIn('swap went through', stderr.write.call_args[0][0])

    def test_keeps_the_target_when_the_swap_state_is_unknown(self):
        client = self.get_client()
        client.indices.update_aliases.side_effect = Exception('ConnectionTimeout')
        client.indices.exists_alias.side_effect = [False, Exception('ES unreachable')]

        with self.assertRaisesMessage(CommandError, 'Rollback incomplete'):
            self.run_command(client, '--shards', '6', '--yes')

        client.indices.delete.assert_not_called()
        client.indices.put_settings.assert_called_once_with(index='concepts', settings={'index.blocks.write': None})

    def test_clears_the_block_even_when_deleting_the_target_fails(self):
        client = self.get_client()
        client.indices.split.side_effect = Exception('boom')
        client.indices.delete.side_effect = Exception('delete timed out')

        with self.assertRaisesMessage(CommandError, 'Rollback incomplete'):
            self.run_command(client, '--shards', '6', '--yes')

        client.indices.put_settings.assert_called_once_with(index='concepts', settings={'index.blocks.write': None})

    @staticmethod
    def assert_rolled_back(client):
        client.indices.update_aliases.assert_not_called()
        target = client.indices.split.call_args[1]['target']
        client.indices.delete.assert_called_once_with(index=target, ignore_unavailable=True)
        client.indices.put_settings.assert_called_once_with(index='concepts', settings={'index.blocks.write': None})


class ExtraURLConfsTest(OCLTestCase):
    def tearDown(self):
        from core import urls
        importlib.reload(urls)
        clear_url_caches()
        super().tearDown()

    def test_extra_urlconfs_are_included_after_the_core_routes(self):
        from core import urls
        from core.capabilities.views import CapabilityConsumeView
        with patch('core.settings.OCL_EXTRA_URLCONFS', ['core.capabilities.urls']):
            importlib.reload(urls)
        clear_url_caches()

        self.assertEqual(resolve('/consume/').func.view_class, CapabilityConsumeView)
        self.assertEqual(resolve('/capabilities/consume/').func.view_class, CapabilityConsumeView)
        self.assertEqual(urls.urlpatterns[-1].urlconf_name.__name__, 'core.capabilities.urls')


class ViewableCollectionFacetURLsTest(OCLTestCase):
    def test_a_version_with_no_owner_is_skipped(self):
        from django.db.models import Q
        from core.collections.models import Collection
        from core.common.views import BaseAPIView
        head = OrganizationCollectionFactory()
        v1 = OrganizationCollectionFactory(mnemonic=head.mnemonic, organization=head.organization, version='v1')
        expansion = ExpansionFactory(collection_version=v1, mnemonic='e1')
        ownerless = OrganizationCollectionFactory(mnemonic=head.mnemonic, version='v2')
        ExpansionFactory(collection_version=ownerless, mnemonic='e1')
        Collection.objects.filter(id=ownerless.id).update(
            organization=None, user=None, uri=f'/collections/{head.mnemonic}/')

        urls = BaseAPIView.get_viewable_collection_facet_urls(
            {'collection': {head.mnemonic}, 'collection_version': {HEAD, 'v1', 'v2'}, 'expansion': {'e1'}},
            [head.mnemonic], Q())

        self.assertEqual(urls, {
            ('collection', head.mnemonic): {head.uri, v1.uri},
            ('collection_version', HEAD): {head.uri},
            ('collection_version', 'v1'): {v1.uri},
            ('expansion', 'e1'): {expansion.uri},
        })
