import csv
import io
import zipfile
from ast import literal_eval
from unittest.mock import Mock, patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

from core.collections.health import RULES_VERSION
from core.collections.models import Collection, Expansion
from core.collections.tests.factories import ExpansionFactory, OrganizationCollectionFactory
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW
from core.common.tests import OCLAPITestCase
from core.integration_tests.tests_access_control import AccessTestMixin
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.users.tests.factories import UserProfileFactory


@patch('core.common.models.delete_s3_objects', Mock())  # deleting a version queues its exports' removal
class ExpansionHealthNamesTest(AccessTestMixin, OCLAPITestCase):
    """An expansion's health names the repositories and versions its reader can view. Its state and counts stay."""
    def setUp(self):
        super().setUp()
        self.other_org = OrganizationFactory()
        self.other_member = UserProfileFactory(organizations=[self.other_org])
        self.collection = OrganizationCollectionFactory(organization=self.org, public_access=ACCESS_TYPE_VIEW)
        self.expansion = ExpansionFactory(collection_version=self.collection)
        Collection.objects.filter(id=self.collection.id).update(expansion_uri=self.expansion.uri)

    def create_source(self, mnemonic, head_access, version_access=None):
        source = OrganizationSourceFactory(organization=self.other_org, mnemonic=mnemonic, public_access=head_access)
        if version_access:
            OrganizationSourceFactory(
                organization=self.other_org, mnemonic=mnemonic, version='v1', released=True,
                public_access=version_access)
        return source

    def readers(self):
        """(user, whether they can view the other org's private content)"""
        return [(None, False), (self.outsider, False), (self.member, False), (self.other_member, True),
                (self.staff, True)]

    def get(self, url, user):
        response = self.request('get', url, user)
        self.assertEqual(response.status_code, 200, (url, user))
        return response.data

    def get_csv(self, url, user):
        with patch('core.common.utils.get_export_service') as export_service:
            def upload_file(file_path, **_):
                with zipfile.ZipFile(file_path) as file:
                    export_service.csv = file.read(file.namelist()[0]).decode('utf-8-sig')
            export_service.return_value.upload_file = upload_file
            export_service.return_value.url_for.return_value = 'https://csv'
            self.get(f'{url}?csv=true', user)
        return list(csv.DictReader(io.StringIO(export_service.csv)))

    def check_health(self, user, expected):
        expansions = f'{self.collection.uri}expansions/'
        self.assertEqual(self.get(self.expansion.uri, user)['health'], expected)
        for url in (expansions, f'{self.collection.uri}HEAD/expansions/?verbose=true'):
            self.assertEqual(self.get(url, user)[0]['health'], expected)
        self.assertEqual(literal_eval(self.get_csv(expansions, user)[0]['health']), expected)

    def test_repositories(self):
        public, private = [
            self.create_source(mnemonic, access).uri
            for mnemonic, access in [('public', ACCESS_TYPE_VIEW), ('private', ACCESS_TYPE_NONE)]]
        public_collection, private_collection = [OrganizationCollectionFactory(
            organization=self.other_org, mnemonic=mnemonic, public_access=access
        ).uri for mnemonic, access in [('sources', ACCESS_TYPE_VIEW), ('hidden', ACCESS_TYPE_NONE)]]
        urls = [public, public_collection, private, private_collection]
        health = {
            'state': 'unhealthy', 'head_resolved_repositories': urls, 'multiple_named_versions': urls,
            'reasons': [{'code': 'inconsistent_resolution', 'count': 4, 'repositories': urls},
                        {'code': 'resource_versioned_references', 'count': 2}]}
        Expansion.objects.filter(id=self.expansion.id).update(health=health, health_is_current=True)
        for user, sees_all in self.readers():
            named = urls if sees_all else urls[:2]
            with self.subTest(user=user):
                self.check_health(user, {
                    **health, 'head_resolved_repositories': named, 'multiple_named_versions': named,
                    'reasons': [{**health['reasons'][0], 'repositories': named}, health['reasons'][1]]})

    def test_deleted_versions(self):
        """
        Such a version can't be asked who views it. One that was public shows to those who can view its repository, and
        any to the people of its repository.
        """
        sources = {
            'shown': self.create_source('shown', ACCESS_TYPE_VIEW, ACCESS_TYPE_VIEW),
            'private version': self.create_source('version', ACCESS_TYPE_VIEW, ACCESS_TYPE_NONE),
            'private source': self.create_source('source', ACCESS_TYPE_NONE, ACCESS_TYPE_NONE),
            'private since': self.create_source('since', ACCESS_TYPE_VIEW, ACCESS_TYPE_VIEW),
            'gone since': self.create_source('gone', ACCESS_TYPE_VIEW, ACCESS_TYPE_VIEW)}
        versions = [Source.objects.get(
            organization=self.other_org, mnemonic=source.mnemonic, version='v1') for source in sources.values()]
        self.expansion.evaluated_source_versions.set(versions)
        for version in versions:
            version.delete()
        Source.objects.filter(id=sources['private since'].id).update(public_access=ACCESS_TYPE_NONE)
        sources['gone since'].delete()
        self.expansion.refresh_from_db()
        self.expansion.update_health()
        for user, sees_all in self.readers():
            with self.subTest(user=user):
                health = self.get(self.expansion.uri, user)['health']
                reason = next(reason for reason in health['reasons'] if reason['code'] == 'locked_version_deleted')
                self.assertEqual(reason, {
                    'code': 'locked_version_deleted', 'count': 5,
                    'versions': sorted(f'{source.uri}v1/' for source in (
                        sources.values() if sees_all else [sources['shown']]))})
                self.check_health(user, health)
                # the CSV's column of the records health is made from names the same versions
                for url in (f'{self.collection.uri}expansions/', f'{self.collection.uri}HEAD/expansions/'):
                    records = literal_eval(self.get_csv(url, user)[0]['deleted locked repo versions'])
                    self.assertEqual(sorted(record['url'] for record in records), reason['versions'], url)

    def test_deleted_versions_stored_under_earlier_rules(self):
        """They were one list, whatever access each had."""
        self.create_source('shown', ACCESS_TYPE_VIEW)
        url = f'{self.other_org.uri}sources/shown/v1/'
        health = {'state': 'unhealthy', 'head_resolved_repositories': [], 'multiple_named_versions': [],
                  'reasons': [{'code': 'locked_version_deleted', 'count': 1, 'versions': [url]}], 'rules_version': 3}
        Expansion.objects.filter(id=self.expansion.id).update(health=health, health_is_current=True)
        for user, sees_all in self.readers():
            with self.subTest(user=user):
                self.check_health(user, {
                    **health, 'reasons': [{**health['reasons'][0], 'versions': [url] if sees_all else []}]})

    def test_a_page_reads_the_access_of_what_its_healths_name_at_once(self):
        def count_queries():
            with CaptureQueriesContext(connection) as queries:
                self.get(f'{self.collection.uri}expansions/', self.outsider)
            return len(queries)

        def create_expansion(index):
            source, source_of_deleted = [
                self.create_source(f'{name}{index}', ACCESS_TYPE_VIEW if index % 2 else ACCESS_TYPE_NONE)
                for name in ('named', 'deleted')]
            ExpansionFactory(collection_version=self.collection, mnemonic=f'e{index}', health={
                'state': 'unhealthy', 'head_resolved_repositories': [source.uri], 'multiple_named_versions': [],
                'reasons': [{
                    'code': 'locked_version_deleted', 'count': 1, 'versions': [f'{source_of_deleted.uri}v1/']}],
                'rules_version': RULES_VERSION})
        create_expansion(0)
        count_queries()
        before = count_queries()
        for index in range(1, 4):
            create_expansion(index)
        self.assertEqual(count_queries(), before)
