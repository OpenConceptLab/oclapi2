import datetime
import io
import re
from unittest.mock import patch

import boto3
from moto import mock_aws

from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import override_settings, tag
from django.utils import timezone

from core.collections.documents import CollectionDocument
from core.collections.models import Collection
from core.collections.tests.factories import OrganizationCollectionFactory, UserCollectionFactory, ExpansionFactory
from core.common.constants import HEAD
from core.common.tests import OCLAPITestCase, OCLTestCase
from core.orgs.tests.factories import OrganizationFactory
from core.common.tasks import delete_s3_objects
from core.common.utils import get_export_key_pattern
from core.concepts.documents import ConceptDocument
from core.concepts.tests.factories import ConceptFactory
from core.events.models import Event
from core.services.storages.cloud.aws import S3
from core.repos.documents import RepoDocument, REPO_INDEXES
from core.repos.models import RepoExternalExport, Repository, VersionChangelog, VersionChecksumMap
from core.repos.search import RepoFacetedSearch
from core.sources.documents import SourceDocument
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.users.tests.factories import UserProfileFactory


@tag('es')
class ReposListViewTest(OCLAPITestCase):
    def test_get_200(self):
        CollectionDocument._index.delete()  # pylint: disable=protected-access
        SourceDocument._index.delete()  # pylint: disable=protected-access
        CollectionDocument.init()
        SourceDocument.init()

        org1 = OrganizationFactory(mnemonic='org1')
        OrganizationSourceFactory(organization=org1, mnemonic='repo-source1', source_type='Dictionary')
        OrganizationCollectionFactory(organization=org1, mnemonic='repo-coll1', collection_type='Dictionary')

        org2 = OrganizationFactory(mnemonic='org2')
        OrganizationSourceFactory(organization=org2, mnemonic='repo-source2', source_type='Dictionary')
        OrganizationCollectionFactory(organization=org2, mnemonic='repo-coll2', collection_type='Dictionary')

        SourceDocument().update(Source.objects.all())
        CollectionDocument().update(Collection.objects.all())

        response = self.client.get('/repos/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 4)

        response = self.client.get('/repos/?q=repo')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 4)

        response = self.client.get('/repos/?q=coll')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)

        response = self.client.get('/repos/?source_type=Dictionary')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)

        response = self.client.get(org1.uri + 'repos/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)

        response = self.client.get(org1.uri + 'repos/?q=repo')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)

        response = self.client.get(org1.uri + 'repos/?q=coll')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

        response = self.client.get(org1.uri + 'repos/?collection_type=Dictionary')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)


@tag('es')
class ReposExactMatchSearchTest(OCLAPITestCase):
    """A search ranks an exact id, then an exact name, then an owner of that name too, above partial matches."""
    def setUp(self):
        super().setUp()
        CollectionDocument._index.delete()  # pylint: disable=protected-access
        SourceDocument._index.delete()  # pylint: disable=protected-access
        CollectionDocument.init()
        SourceDocument.init()

        ciel = OrganizationFactory(mnemonic='CIEL')
        self.user = user = UserProfileFactory(username='ciel-fan')
        OrganizationSourceFactory(
            organization=ciel, mnemonic='CIEL', name='CIEL', canonical_url='https://CIELterminology.org')
        OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='medx'), mnemonic='CIEL', name='CIEL',
            canonical_url='https://medx.org/CIEL')
        OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='sehatapp'), mnemonic='CIEL', name='CIEL Dictionary')
        UserSourceFactory(user=user, mnemonic='ciel-dict', name='CIEL')
        UserCollectionFactory(
            user=user, mnemonic='CIEL-Test', name='CIEL Test', canonical_url='https://ciel.org/CIEL-Test/CIEL')
        UserSourceFactory(user=user, mnemonic='ciel-copy', name='CIEL copy')
        OrganizationCollectionFactory(organization=ciel, mnemonic='starter-set', name='CIEL Starter Set')

        SourceDocument().update(Source.objects.all())
        CollectionDocument().update(Collection.objects.all())

    def get_ranked(self, url, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200)
        return [f"{repo['owner']}/{repo['short_code']}" for repo in response.data]

    def test_repos_search_ranks_exact_matches_first(self):
        for query in ['CIEL', 'ciel']:
            ranked = self.get_ranked('/repos/', q=query)

            self.assertEqual(ranked[:4], ['CIEL/CIEL', 'medx/CIEL', 'sehatapp/CIEL', 'ciel-fan/ciel-dict'])
            self.assertCountEqual(ranked[4:], ['ciel-fan/CIEL-Test', 'ciel-fan/ciel-copy', 'CIEL/starter-set'])

        self.assertEqual(self.get_ranked('/repos/', q='CIEL Dictionary')[0], 'sehatapp/CIEL')
        self.assertEqual(
            self.get_ranked('/repos/', q='CIEL', sortDesc='_score,name')[:4],
            ['CIEL/CIEL', 'medx/CIEL', 'sehatapp/CIEL', 'ciel-fan/ciel-dict'])

    def test_a_name_with_an_apostrophe(self):
        SourceDocument().update([
            UserSourceFactory(user=self.user, mnemonic='womens-health', name="Women's Health"),
            UserSourceFactory(user=self.user, mnemonic='whr', name='Womens Health Registry'),
        ])

        self.assertEqual(self.get_ranked('/repos/', q="Women's Health")[0], 'ciel-fan/womens-health')

    def test_sources_and_collections_search_rank_exact_matches_first(self):
        ranked = self.get_ranked('/sources/', q='CIEL')
        self.assertEqual(ranked, ['CIEL/CIEL', 'sehatapp/CIEL', 'ciel-fan/ciel-dict', 'ciel-fan/ciel-copy'])

        ranked = self.get_ranked('/collections/', q='CIEL')
        self.assertEqual(ranked[0], 'medx/CIEL')
        self.assertCountEqual(ranked[1:], ['ciel-fan/CIEL-Test', 'CIEL/starter-set'])

    def test_another_sort_still_applies(self):
        ranked = self.get_ranked('/repos/', q='CIEL', sortAsc='id')

        self.assertCountEqual(ranked[:3], ['CIEL/CIEL', 'medx/CIEL', 'sehatapp/CIEL'])
        self.assertEqual(
            ranked[3:], ['ciel-fan/ciel-copy', 'ciel-fan/ciel-dict', 'ciel-fan/CIEL-Test', 'CIEL/starter-set'])


class RepoExternalExportTest(OCLTestCase):
    def test_uri(self):
        source_v1 = UserSourceFactory(version='v1', mnemonic='source1')
        instance = RepoExternalExport(resource=source_v1, key='openmrs23-sql', file_path='foo/bar.zip',)

        self.assertEqual(instance.uri, source_v1.uri + 'export/openmrs23-sql/')

    def test_get_external_export_path(self):
        source_v1 = UserSourceFactory(version='v1', mnemonic='source1')
        owner_mnemonic = source_v1.parent.mnemonic

        path = source_v1.get_external_export_path('openmrs23-sql', 'openmrs23.sql.zip')

        self.assertEqual(
            path, f"users/{owner_mnemonic}/sources/source1/v1/external/openmrs23-sql_openmrs23.sql.zip"
        )

    def test_get_external_export_path_sanitizes_filename(self):
        source_v1 = UserSourceFactory(version='v1', mnemonic='source1')
        owner_mnemonic = source_v1.parent.mnemonic

        path = source_v1.get_external_export_path('openmrs23-sql', '../etc/passwd')

        self.assertEqual(
            path, f"users/{owner_mnemonic}/sources/source1/v1/external/openmrs23-sql_..etcpasswd"
        )

    def test_get_external_export_path_normalizes_invalid_filename_characters(self):
        source_v1 = UserSourceFactory(version='v1', mnemonic='source1')
        owner_mnemonic = source_v1.parent.mnemonic

        path = source_v1.get_external_export_path('openmrs23-sql', 'foo bar:baz*.zip')

        self.assertEqual(
            path, f"users/{owner_mnemonic}/sources/source1/v1/external/openmrs23-sql_foo_barbaz.zip"
        )


class RepoExportDownloadNameTest(OCLTestCase):
    EXPORTED_AT = datetime.datetime(2026, 12, 7, 15, 4, 5, tzinfo=datetime.timezone.utc)

    def setUp(self):
        super().setUp()
        patcher = patch('core.services.storages.cloud.aws.S3.last_modified', return_value=self.EXPORTED_AT)
        self.last_modified_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def test_org_source_version(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24')
        export_path = source_v1.get_version_export_path(suffix='2026-09-30_123456.zip')

        self.assertEqual(export_path, 'orgs/PIH/sources/PIH/1.8.24.2026-09-30_123456.zip')
        self.assertEqual(
            source_v1.get_export_download_name(export_path), 'orgs_PIH_sources_PIH_1.8.24_2026-12-07_150405.zip')
        self.last_modified_mock.assert_called_once_with(export_path)

    def test_export_time_in_utc(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24')
        export_path = source_v1.get_version_export_path(suffix='2026-09-30_123456.zip')
        self.last_modified_mock.return_value = datetime.datetime(
            2026, 12, 7, 20, 34, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)))

        self.assertEqual(
            source_v1.get_export_download_name(export_path), 'orgs_PIH_sources_PIH_1.8.24_2026-12-07_150405.zip')

    def test_no_export_time_leaves_the_date_out(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24')
        self.last_modified_mock.return_value = None

        self.assertEqual(
            source_v1.get_export_download_name('orgs/PIH/sources/PIH/1.8.24.2026-09-30_123456.zip'),
            'orgs_PIH_sources_PIH_1.8.24.zip'
        )

    RELEASED_AT = datetime.datetime(2026, 9, 8, 0, 14, 36, tzinfo=datetime.timezone.utc)

    @staticmethod
    def record_event(version, event_type, at, **kwargs):
        event = Event.objects.create(
            object_url=version.created_by.uri, referenced_object_url=version.uri, event_type=event_type,
            actor=version.created_by, **kwargs)
        Event.objects.filter(id=event.id).update(created_at=at)

    def backdate(self, version):
        type(version).objects.filter(id=version.id).update(created_at=self.RELEASED_AT - datetime.timedelta(days=7))
        version.refresh_from_db()

    def test_released_version_is_named_with_its_release_time_not_the_write_time(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24', released=True)
        self.backdate(source_v1)
        self.record_event(source_v1, Event.RELEASED, self.RELEASED_AT - datetime.timedelta(days=1))
        self.record_event(source_v1, Event.RELEASED, self.RELEASED_AT)
        export_path = source_v1.get_version_export_path(suffix='2026-01-01_000000.zip')

        # the write time (EXPORTED_AT) is a key migration's copy time, after the release
        self.assertEqual(
            source_v1.get_export_download_name(export_path), 'orgs_PIH_sources_PIH_1.8.24_2026-09-08_001436.zip')
        self.last_modified_mock.assert_not_called()

    def test_unreleased_version_is_named_with_the_write_time(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24', released=False)
        self.record_event(source_v1, Event.RELEASED, self.RELEASED_AT)  # released, then unreleased

        self.assertEqual(
            source_v1.get_export_download_name('orgs/PIH/sources/PIH/1.8.24.2026-01-01_000000.zip'),
            'orgs_PIH_sources_PIH_1.8.24_2026-12-07_150405.zip'
        )

    def test_head_flagged_released_is_named_with_the_write_time(self):
        source = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', released=True)
        self.record_event(source, Event.RELEASED, self.RELEASED_AT)

        self.assertEqual(
            source.get_export_download_name(source.version_export_path),
            'orgs_PIH_sources_PIH_HEAD_2026-12-07_150405.zip'
        )

    def test_source_version_created_released_is_named_with_its_created_event_time(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24', released=True)
        self.backdate(source_v1)
        created = Event.objects.filter(referenced_object_url=source_v1.uri, event_type=Event.CREATED)
        self.assertTrue(created.get()._referenced_object['released'])  # pylint: disable=protected-access
        created.update(created_at=self.RELEASED_AT)

        self.assertEqual(
            source_v1.get_export_download_name('orgs/PIH/sources/PIH/1.8.24.2026-01-01_000000.zip'),
            'orgs_PIH_sources_PIH_1.8.24_2026-09-08_001436.zip'
        )

    def test_source_version_created_released_counts_the_created_event_recorded_at_creation(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24', released=True)
        created_at = Event.objects.get(referenced_object_url=source_v1.uri, event_type=Event.CREATED).created_at

        self.assertGreater(created_at, source_v1.created_at)
        self.assertEqual(source_v1.get_released_at(), created_at)

    def test_created_event_backfilled_by_seed_events_is_not_a_release(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24', released=True)
        collection_v1 = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='MSF'), mnemonic='Concepts', version='1.0', released=True)
        for version in (source_v1, collection_v1):
            Event.objects.filter(referenced_object_url=version.uri).delete()

        call_command('seed_events')

        for version, export_path, name in (
                (source_v1, 'orgs/PIH/sources/PIH/1.8.24.2026-01-01_000000.zip', 'orgs_PIH_sources_PIH_1.8.24.zip'),
                (collection_v1, 'orgs/MSF/collections/Concepts/1.0.2026-01-01_000000.zip',
                 'orgs_MSF_collections_Concepts_1.0.zip'),
        ):
            with self.subTest(version.uri):
                backfilled = Event.objects.get(referenced_object_url=version.uri, event_type=Event.CREATED)
                self.assertEqual(backfilled.created_at, version.created_at)
                self.assertTrue(backfilled._referenced_object['released'])  # pylint: disable=protected-access
                self.assertIsNone(version.get_released_at())
                self.assertEqual(version.get_export_download_name(export_path), name)
        self.last_modified_mock.assert_not_called()

    def test_released_version_without_a_release_record_is_named_without_a_date(self):
        collection_v1 = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='Concepts', version='1.0', released=True)
        self.backdate(collection_v1)
        self.record_event(  # created unreleased
            collection_v1, Event.CREATED, self.RELEASED_AT, _referenced_object={'released': False})
        self.assertIsNone(collection_v1.get_released_at())

        self.assertEqual(
            collection_v1.get_export_download_name('orgs/PIH/collections/Concepts/1.0.2026-01-01_000000.zip'),
            'orgs_PIH_collections_Concepts_1.0.zip'
        )
        self.last_modified_mock.assert_not_called()

    def test_release_of_an_earlier_version_with_the_same_url_is_not_this_ones(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24', released=True)
        Event.objects.filter(referenced_object_url=source_v1.uri).delete()
        self.record_event(source_v1, Event.RELEASED, source_v1.created_at - datetime.timedelta(days=1))

        self.assertIsNone(source_v1.get_released_at())

    def test_user_collection_version_with_expansion(self):
        collection_v1 = UserCollectionFactory(
            user=UserProfileFactory(username='jdoe'), mnemonic='Concepts', version='1.0')
        expansion = ExpansionFactory(collection_version=collection_v1, mnemonic='autoexpand-1.0')
        collection_v1.expansion_uri = expansion.uri
        collection_v1.save()
        export_path = collection_v1.get_version_export_path(suffix='2026-09-30_123456.zip')

        self.assertEqual(
            collection_v1.get_export_download_name(export_path),
            'users_jdoe_collections_Concepts_1.0_autoexpand-1.0_2026-12-07_150405.zip'
        )

    def test_source_head(self):
        source = OrganizationSourceFactory(organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH')

        self.assertEqual(
            source.get_export_download_name(source.version_export_path),
            'orgs_PIH_sources_PIH_HEAD_2026-12-07_150405.zip'
        )

    def test_collection_head_with_expansion(self):
        collection = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIHEMR_Concepts')
        expansion = ExpansionFactory(collection_version=collection, mnemonic='autoexpand-HEAD')
        collection.expansion_uri = expansion.uri
        collection.save()

        self.assertEqual(
            collection.get_export_download_name(collection.version_export_path),
            'orgs_PIH_collections_PIHEMR_Concepts_HEAD_autoexpand-HEAD_2026-12-07_150405.zip'
        )

    def test_legacy_key(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='CIEL'), mnemonic='CIEL', version='v2016-08-22')

        self.assertEqual(
            source_v1.get_export_download_name('orgs/CIEL/CIEL_CIEL_v2016-08-22.20150516122820.zip'),
            'orgs_CIEL_sources_CIEL_v2016-08-22_2026-12-07_150405.zip'
        )

    def test_key_without_timestamp_gets_no_name(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24')

        self.assertIsNone(source_v1.get_export_download_name('orgs/PIH/sources/PIH/1.8.24.zip'))
        self.last_modified_mock.assert_not_called()

    def test_date_like_version(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.20260930123456')

        self.assertEqual(
            source_v1.get_export_download_name('orgs/PIH/sources/PIH/1.20260930123456.2026-10-01_090000.zip'),
            'orgs_PIH_sources_PIH_1.20260930123456_2026-12-07_150405.zip'
        )
        self.assertIsNone(source_v1.get_export_download_name('orgs/PIH/sources/PIH/1.20260930123456.zip'))
        self.assertIsNone(source_v1.get_export_download_name('orgs/PIH/sources/PIH/1.20260930123456.1.zip'))

    def test_key_of_another_version_gets_no_name(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.8.24')

        # get_export_path() lists keys by prefix, so 1.8.24's lookup can return 1.8.24.1's export
        self.assertIsNone(source_v1.get_export_download_name('orgs/PIH/sources/PIH/1.8.24.1.2026-10-01_090000.zip'))

    def test_mnemonics_named_expansions(self):
        collection_v1 = OrganizationCollectionFactory(
            organization=OrganizationFactory(mnemonic='expansions'), mnemonic='expansions', version='1.0')
        expansion = ExpansionFactory(collection_version=collection_v1, mnemonic='expansions')
        collection_v1.expansion_uri = expansion.uri
        collection_v1.save()
        export_path = collection_v1.get_version_export_path(suffix='2026-09-30_123456.zip')

        self.assertEqual(
            collection_v1.get_export_download_name(export_path),
            'orgs_expansions_collections_expansions_1.0_expansions_2026-12-07_150405.zip'
        )

    def test_unsafe_version_characters_become_hyphens(self):
        source_v1 = OrganizationSourceFactory(
            organization=OrganizationFactory(mnemonic='PIH'), mnemonic='PIH', version='1.0 beta: [draft] "x";100%')
        export_path = source_v1.get_version_export_path(suffix='2026-09-30_123456.zip')

        self.assertEqual(
            source_v1.get_export_download_name(export_path),
            'orgs_PIH_sources_PIH_1.0-beta-draft-x-100-_2026-12-07_150405.zip'
        )


@mock_aws
class RepoExportSiblingVersionsTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        boto3.resource('s3', region_name='us-east-1').create_bucket(Bucket='oclapi2-dev')
        org = OrganizationFactory(mnemonic='PIH')
        self.v1_8 = OrganizationSourceFactory(organization=org, mnemonic='PIH', version='1.8')
        self.v1_8_24 = OrganizationSourceFactory(organization=org, mnemonic='PIH', version='1.8.24')
        self.v1_8_24_1 = OrganizationSourceFactory(organization=org, mnemonic='PIH', version='1.8.24.1')
        self.s3 = S3()

    def upload(self, version, timestamp):
        key = version.get_version_export_path(suffix=f'{timestamp}.zip')
        self.s3.upload(key, io.BytesIO(b'content'))
        return key

    @staticmethod
    def remaining_keys():
        return sorted(
            obj.key for obj in boto3.resource('s3', region_name='us-east-1').Bucket('oclapi2-dev').objects.all())

    def test_get_export_path_ignores_sibling_versions(self):
        own_key = self.upload(self.v1_8_24, '2026-10-01_090000')
        self.upload(self.v1_8_24_1, '2026-10-02_090000')

        self.assertEqual(self.v1_8_24.get_export_path(), own_key)

    def test_has_export_ignores_sibling_versions(self):
        self.upload(self.v1_8_24, '2026-10-01_090000')
        self.upload(self.v1_8_24_1, '2026-10-02_090000')

        self.assertFalse(self.v1_8.has_export())
        self.assertTrue(self.v1_8_24.has_export())
        self.assertTrue(self.v1_8_24_1.has_export())

    def test_has_export_with_legacy_key(self):
        self.s3.upload(self.v1_8.get_version_export_path(suffix='20260930123456.zip'), io.BytesIO(b'content'))

        self.assertTrue(self.v1_8.has_export())

    def test_export_keys_differ_for_versions_1_8_and_v1_8(self):
        org = self.v1_8.organization
        v_1_8 = OrganizationSourceFactory(organization=org, mnemonic='PIH', version='v1.8')

        self.assertNotEqual(self.v1_8.get_version_export_path(), v_1_8.get_version_export_path())
        self.upload(v_1_8, '2026-10-01_090000')

        self.assertFalse(self.v1_8.has_export())
        self.assertTrue(v_1_8.has_export())

    def test_export_keys_differ_for_source_and_collection(self):
        org = self.v1_8.organization
        collection = OrganizationCollectionFactory(organization=org, mnemonic='PIH', version='1.8')

        self.assertNotEqual(self.v1_8.get_version_export_path(), collection.get_version_export_path())
        key = self.upload(collection, '2026-10-01_090000')

        self.assertFalse(self.v1_8.has_export())
        self.assertEqual(collection.get_export_path(), key)

        self.v1_8.delete_export_paths(self.v1_8.get_export_paths_to_delete(), sync=True)
        self.assertEqual(self.remaining_keys(), [key])

    def test_legacy_key_served_when_prefix_is_unshared(self):
        legacy = self.v1_8.get_legacy_version_export_path(suffix='2026-10-01_090000.zip')
        self.s3.upload(legacy, io.BytesIO(b'content'))

        self.assertTrue(self.v1_8.has_export())
        self.assertEqual(self.v1_8.get_export_path(), legacy)

        self.v1_8.delete_export_paths(self.v1_8.get_export_paths_to_delete(), sync=True)
        self.assertEqual(self.remaining_keys(), [])

    def test_legacy_key_not_served_when_prefix_is_shared(self):
        org = self.v1_8.organization
        v_1_8 = OrganizationSourceFactory(organization=org, mnemonic='PIH', version='v1.8')
        legacy = self.v1_8.get_legacy_version_export_path(suffix='2026-10-01_090000.zip')
        self.s3.upload(legacy, io.BytesIO(b'content'))

        self.assertFalse(self.v1_8.has_export())
        self.assertFalse(v_1_8.has_export())

        self.v1_8.delete_export_paths(self.v1_8.get_export_paths_to_delete(), sync=True)
        self.assertEqual(self.remaining_keys(), [legacy])

    def test_migrate_export_keys_moves_unshared_and_skips_shared_legacy_keys(self):
        out = io.StringIO()
        legacy = self.v1_8.get_legacy_version_export_path(suffix='2026-10-01_090000.zip')
        self.s3.upload(legacy, io.BytesIO(b'content'))
        shared_owner = OrganizationSourceFactory(organization=self.v1_8.organization, mnemonic='X', version='1.0')
        OrganizationSourceFactory(organization=self.v1_8.organization, mnemonic='X', version='v1.0')
        shared = shared_owner.get_legacy_version_export_path(suffix='2026-10-01_090000.zip')
        self.s3.upload(shared, io.BytesIO(b'content'))

        call_command('migrate_export_keys', stdout=out)

        self.assertEqual(
            self.remaining_keys(),
            sorted([self.v1_8.get_version_export_path(suffix='2026-10-01_090000.zip'), shared]))
        self.assertIn('Shared, skipped', out.getvalue())

        call_command('migrate_export_keys', f'--assign={shared_owner.get_legacy_version_export_path(suffix=None)}='
                     f'{shared_owner.uri}', stdout=out)

        self.assertIn(shared_owner.get_version_export_path(suffix='2026-10-01_090000.zip'), self.remaining_keys())
        self.assertNotIn(shared, self.remaining_keys())

    def test_delete_s3_objects_without_key_pattern_removes_every_key_under_path(self):
        self.s3.upload('map_projects/1/terms.', io.BytesIO(b'content'))
        self.s3.upload('map_projects/1/terms.csv', io.BytesIO(b'content'))

        delete_s3_objects('map_projects/1/terms.')

        self.assertEqual(self.remaining_keys(), [])

    def test_get_export_key_pattern(self):
        pattern = get_export_key_pattern('orgs/PIH/PIH_PIH_v1.8.')

        for key in ['orgs/PIH/PIH_PIH_v1.8.2026-10-01_090000.zip', 'orgs/PIH/PIH_PIH_v1.8.20261001090000.zip']:
            self.assertTrue(re.fullmatch(pattern, key))
        for key in [
            'orgs/PIH/sources/PIH/1.8.24.2026-10-01_090000.zip', 'orgs/PIH/sources/PIH/1.8.24.1.2026-10-01_090000.zip',
            'orgs/PIH/PIH_PIH_v1x8.2026-10-01_090000.zip', 'orgs/PIH/PIH_PIH_v1.8.2026-10-01_090000.zip.bak',
        ]:
            self.assertIsNone(re.fullmatch(pattern, key))

    def test_delete_export_paths_leaves_sibling_exports(self):
        self.upload(self.v1_8, '2026-10-01_090000')
        self.upload(self.v1_8, '2026-10-03_090000')
        key_1_8_24 = self.upload(self.v1_8_24, '2026-10-01_090000')
        key_1_8_24_1 = self.upload(self.v1_8_24_1, '2026-10-02_090000')

        self.v1_8.delete_export_paths(self.v1_8.get_export_paths_to_delete(), sync=True)

        self.assertEqual(self.remaining_keys(), sorted([key_1_8_24, key_1_8_24_1]))


@tag('es')
class UserOrganizationRepoListViewTest(OCLAPITestCase):
    def test_get(self):
        CollectionDocument._index.delete()  # pylint: disable=protected-access
        SourceDocument._index.delete()  # pylint: disable=protected-access
        CollectionDocument.init()
        SourceDocument.init()

        user = UserProfileFactory(username='batman')
        token = user.get_token()
        org1 = OrganizationFactory(mnemonic='gotham')
        org2 = OrganizationFactory(mnemonic='wayne-enterprise')
        org1.members.add(user)
        org2.members.add(user)
        coll1 = OrganizationCollectionFactory(mnemonic='city', organization=org1)
        coll2 = OrganizationCollectionFactory(mnemonic='corporate', organization=org2)
        coll3 = UserCollectionFactory(mnemonic='bat-cave', user=user)
        source1 = OrganizationSourceFactory(mnemonic='city', organization=org1)
        source2 = OrganizationSourceFactory(mnemonic='corporate', organization=org2)
        source3 = UserSourceFactory(mnemonic='bat-cave', user=user)

        CollectionDocument().update([coll1, coll2, coll3])
        SourceDocument().update([source1, source2, source3])

        response = self.client.get(
            '/users/batman/orgs/repos/',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 4)
        self.assertEqual(
            sorted([data['url'] for data in response.data]),
            sorted(['/orgs/wayne-enterprise/collections/corporate/', '/orgs/gotham/collections/city/',
                    '/orgs/wayne-enterprise/sources/corporate/', '/orgs/gotham/sources/city/'])
        )

        response = self.client.get(
            '/users/batman/orgs/repos/?q=city',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data]),
            sorted(['/orgs/gotham/collections/city/', '/orgs/gotham/sources/city/'])
        )

        response = self.client.get(
            '/user/orgs/repos/?q=city',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            sorted([data['url'] for data in response.data]),
            sorted(['/orgs/gotham/collections/city/', '/orgs/gotham/sources/city/'])
        )

        response = self.client.get(
            '/user/orgs/repos/?q=batman',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)


class RepositoryModelTest(OCLTestCase):
    def test_get_base_querysets_excludes_retired_by_default(self):
        org = OrganizationFactory(mnemonic='ret-org')
        active_source = OrganizationSourceFactory(organization=org, mnemonic='active', retired=False)
        OrganizationSourceFactory(organization=org, mnemonic='retired-src', retired=True)

        sources, collections = Repository.get_base_querysets({'org': 'ret-org', 'version': HEAD})

        self.assertEqual(list(sources), [active_source])
        self.assertEqual(list(collections), [])

    def test_get_base_querysets_includes_retired_when_requested(self):
        org = OrganizationFactory(mnemonic='ret-org2')
        active_source = OrganizationSourceFactory(organization=org, mnemonic='active2', retired=False)
        retired_source = OrganizationSourceFactory(organization=org, mnemonic='retired2', retired=True)

        sources, _collections = Repository.get_base_querysets(
            {'org': 'ret-org2', 'version': HEAD}, exclude_retired=False)

        self.assertEqual(set(sources), {active_source, retired_source})

    def test_merge_querysets_windows_each_side_by_page_and_limit(self):
        org = OrganizationFactory(mnemonic='window-org')
        old_source = OrganizationSourceFactory(organization=org, mnemonic='old-source')
        new_source = OrganizationSourceFactory(organization=org, mnemonic='new-source')
        only_collection = OrganizationCollectionFactory(organization=org, mnemonic='only-collection')

        now = timezone.now()
        Source.objects.filter(id=old_source.id).update(updated_at=now - datetime.timedelta(days=1))
        Source.objects.filter(id=new_source.id).update(updated_at=now)
        Collection.objects.filter(id=only_collection.id).update(updated_at=now - datetime.timedelta(hours=1))

        sources, collections = Repository.get_base_querysets({'org': 'window-org', 'version': HEAD})
        merged, total_count = Repository.merge_querysets(sources, collections, limit=1, page=1)

        self.assertEqual(total_count, 3)
        self.assertEqual([repo.mnemonic for repo in merged], ['new-source', 'only-collection'])

    def test_merge_querysets_returns_countable_list(self):
        sources, collections = Repository.get_base_querysets({'org': 'no-such-org', 'version': HEAD})

        merged, total_count = Repository.merge_querysets(sources, collections, limit=25, page=1)

        self.assertEqual(total_count, 0)
        self.assertEqual(merged.count(), 0)
        self.assertEqual(list(merged), [])


@tag('es')
class ReposListViewDbFirstTest(OCLAPITestCase):
    def test_org_scoped_repo_appears_without_es_indexing(self):
        org = OrganizationFactory(mnemonic='db-first-org')
        with override_settings(ES_SYNC=False):
            OrganizationSourceFactory(organization=org, mnemonic='unindexed-source')
            OrganizationCollectionFactory(organization=org, mnemonic='unindexed-collection')

        response = self.client.get(org.uri + 'repos/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(item['id'] for item in response.data),
            sorted(['unindexed-source', 'unindexed-collection'])
        )

        q_response = self.client.get(org.uri + 'repos/?q=unindexed')
        self.assertEqual(q_response.status_code, 200)
        self.assertEqual(len(q_response.data), 0)

    def test_user_scoped_repo_appears_without_es_indexing(self):
        user = UserProfileFactory(username='db-first-user')
        with override_settings(ES_SYNC=False):
            UserSourceFactory(user=user, mnemonic='unindexed-user-source')

        response = self.client.get('/users/db-first-user/repos/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.data], ['unindexed-user-source'])

    def test_self_scoped_repo_appears_without_es_indexing(self):
        user = UserProfileFactory(username='db-first-self-user')
        token = user.get_token()
        with override_settings(ES_SYNC=False):
            UserSourceFactory(user=user, mnemonic='unindexed-self-source')

        response = self.client.get('/user/repos/', HTTP_AUTHORIZATION=f'Token {token}')

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.data], ['unindexed-self-source'])

    def test_global_repo_appears_without_es_indexing(self):
        org = OrganizationFactory(mnemonic='db-first-global-org')
        with override_settings(ES_SYNC=False):
            OrganizationSourceFactory(organization=org, mnemonic='unindexed-global-source')

        response = self.client.get('/repos/')

        self.assertEqual(response.status_code, 200)
        self.assertIn('unindexed-global-source', [item['id'] for item in response.data])

    def test_head_request_returns_correct_num_found(self):
        org = OrganizationFactory(mnemonic='db-first-head-org')
        OrganizationSourceFactory(organization=org, mnemonic='head-source')
        OrganizationCollectionFactory(organization=org, mnemonic='head-collection')

        response = self.client.head(org.uri + 'repos/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['num_found'], '2')  # pylint: disable=unsubscriptable-object

    def test_head_request_on_empty_listing_returns_zero(self):
        org = OrganizationFactory(mnemonic='db-first-empty-head-org')

        response = self.client.head(org.uri + 'repos/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['num_found'], '0')  # pylint: disable=unsubscriptable-object


class ReposListViewLatestReleasedVersionTest(OCLAPITestCase):
    def test_org_repos_include_latest_released_version(self):
        org = OrganizationFactory(mnemonic='lrv-org')
        source = OrganizationSourceFactory(organization=org, mnemonic='lrv-source')
        OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=org, version='v1', released=True)
        OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=org, version='v2', released=False)
        collection = OrganizationCollectionFactory(organization=org, mnemonic='lrv-collection')
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=org, version='v1', released=True)
        OrganizationCollectionFactory(
            mnemonic=collection.mnemonic, organization=org, version='v2', released=True)

        response = self.client.get(org.uri + 'repos/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        for data in response.data:
            self.assertFalse('latest_released_version' in data)

        response = self.client.get(org.uri + 'repos/?includeLatestReleasedVersion=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {data['id']: data['latest_released_version'] for data in response.data},
            {'lrv-source': 'v1', 'lrv-collection': 'v2'}
        )

    def test_org_repos_latest_released_version_none_when_never_released(self):
        org = OrganizationFactory(mnemonic='lrv-unreleased-org')
        source = OrganizationSourceFactory(organization=org, mnemonic='lrv-unreleased-source')
        OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=org, version='v1', released=False)

        response = self.client.get(org.uri + 'repos/?includeLatestReleasedVersion=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertIsNone(response.data[0]['latest_released_version'])

    def test_org_repos_verified_follows_the_latest_released_version(self):
        org = OrganizationFactory(mnemonic='vrf-org')
        source = OrganizationSourceFactory(organization=org, mnemonic='vrf-source')
        OrganizationSourceFactory(
            mnemonic=source.mnemonic, organization=org, version='v1', released=True,
            verification={'verified_at': '2026-11-20T00:00:00Z', 'process': 'ocl-verification-v1', 'hash': 'sha256:0f'})
        collection = OrganizationCollectionFactory(organization=org, mnemonic='vrf-collection')
        OrganizationCollectionFactory(mnemonic=collection.mnemonic, organization=org, version='v1', released=True)

        response = self.client.get(org.uri + 'repos/')

        self.assertEqual(response.status_code, 200)
        for data in response.data:
            self.assertFalse('verified' in data)

        response = self.client.get(org.uri + 'repos/?includeLatestReleasedVersion=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {data['id']: data['verified'] for data in response.data},
            {'vrf-source': True, 'vrf-collection': False}
        )

    def test_user_repos_include_latest_released_version(self):
        user = UserProfileFactory(username='lrv-user')
        source = UserSourceFactory(user=user, mnemonic='lrv-user-source')
        UserSourceFactory(mnemonic=source.mnemonic, user=user, version='v1', released=True)
        collection = UserCollectionFactory(user=user, mnemonic='lrv-user-collection')
        UserCollectionFactory(mnemonic=collection.mnemonic, user=user, version='v1', released=False)

        response = self.client.get('/users/lrv-user/repos/?includeLatestReleasedVersion=true')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {data['id']: data['latest_released_version'] for data in response.data},
            {'lrv-user-source': 'v1', 'lrv-user-collection': None}
        )


class RepoListsPublicAccessTest(OCLAPITestCase):  # OpenConceptLab/ocl_online#886
    def assert_lists(self, owner_uri, expected, **headers):
        def get(url):
            response = self.client.get(url, **headers)
            self.assertEqual(response.status_code, 200)
            return response.data

        for path in ['sources', 'collections', 'repos']:
            of_path = {url: access for url, access in expected.items() if path in ('repos', url.split('/')[3])}
            for url in [f'{owner_uri}{path}/', f'/{path}/', f'{owner_uri}{path}/?brief=true', f'/{path}/?brief=true']:
                listed = {repo['url']: repo['public_access'] for repo in get(url)}
                self.assertEqual(listed, of_path, url)
        for url, access in expected.items():
            self.assertEqual(get(url)['public_access'], access)

    def assert_owner_sees_access(self, owner_uri, source_factory, collection_factory, token, **owner):
        public = [factory(public_access='View', **owner).uri for factory in (source_factory, collection_factory)]
        private = [factory(public_access='None', **owner).uri for factory in (source_factory, collection_factory)]

        self.assert_lists(
            owner_uri, {**dict.fromkeys(public, 'View'), **dict.fromkeys(private, 'None')},
            HTTP_AUTHORIZATION='Token ' + token)
        self.assert_lists(owner_uri, dict.fromkeys(public, 'View'))

    def test_user_repos(self):
        user = UserProfileFactory()
        self.assert_owner_sees_access(user.uri, UserSourceFactory, UserCollectionFactory, user.get_token(), user=user)

    def test_org_repos(self):
        org = OrganizationFactory()
        member = UserProfileFactory()
        org.members.add(member)
        self.assert_owner_sees_access(
            org.uri, OrganizationSourceFactory, OrganizationCollectionFactory, member.get_token(), organization=org)


class OrganizationRepoListViewDbFirstTest(OCLAPITestCase):
    def test_member_org_repo_appears_without_es_indexing(self):
        user = UserProfileFactory(username='db-first-member')
        token = user.get_token()
        org = OrganizationFactory(mnemonic='db-first-member-org')
        org.members.add(user)

        with override_settings(ES_SYNC=False):
            OrganizationSourceFactory(organization=org, mnemonic='unindexed-member-source')

        response = self.client.get(
            '/users/db-first-member/orgs/repos/',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.data], ['unindexed-member-source'])

    def test_non_member_org_repo_not_returned(self):
        user = UserProfileFactory(username='db-first-non-member')
        token = user.get_token()
        org = OrganizationFactory(mnemonic='db-first-other-org')

        OrganizationSourceFactory(organization=org, mnemonic='other-org-source')

        response = self.client.get(
            '/users/db-first-non-member/orgs/repos/',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_unauthenticated_request_returns_empty(self):
        response = self.client.get('/users/anyone/orgs/repos/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])


@tag('es')
class ReposListRetiredFacetCountsTest(OCLAPITestCase):
    def test_facets_follow_the_retired_rule(self):  # OpenConceptLab/ocl_issues#3057
        org = OrganizationFactory(mnemonic='retired-facets-org')
        OrganizationSourceFactory(organization=org, mnemonic='active-source')
        OrganizationSourceFactory(organization=org, mnemonic='retired-source', retired=True)
        OrganizationCollectionFactory(organization=org, mnemonic='active-collection')
        SourceDocument().update(Source.objects.filter(organization=org))
        CollectionDocument().update(Collection.objects.filter(organization=org))

        def get_facet_counts(params):
            response = self.client.get(org.uri + 'repos/?facetsOnly=true' + params)
            self.assertEqual(response.status_code, 200)
            facets = response.data['facets']['fields']
            return (
                {value: count for value, count, _ in facets['repoType']},
                {value: count for value, count, _ in facets['retired']}
            )

        both = {'false': 2, 'true': 1}
        self.assertEqual(len(self.client.get(org.uri + 'repos/').data), 2)
        self.assertEqual(get_facet_counts(''), ({'Source': 1, 'Collection': 1}, both))
        self.assertEqual(get_facet_counts('&includeRetired=true'), ({'Source': 2, 'Collection': 1}, both))
        self.assertEqual(get_facet_counts('&retired=false'), ({'Source': 1, 'Collection': 1}, both))

    def test_facets_search_only_repositories(self):
        org = OrganizationFactory(mnemonic='repo-facets-only-org')
        source = OrganizationSourceFactory(organization=org, mnemonic='repo-facets-only-source')
        ConceptFactory(parent=source, retired=True)
        SourceDocument().update(Source.objects.filter(organization=org))
        ConceptDocument().update(source.concepts_set.all())

        search = RepoFacetedSearch(
            query='', _search=RepoDocument.search(index=REPO_INDEXES).filter('term', owner=org.mnemonic))

        self.assertEqual(search.execute().facets.retired, [('false', 1, False)])


@tag('es')
class OtherUserOrganizationListsTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        SourceDocument._index.delete()  # pylint: disable=protected-access
        CollectionDocument._index.delete()  # pylint: disable=protected-access
        SourceDocument.init()
        CollectionDocument.init()
        self.viewer = UserProfileFactory(username='other-viewer')
        owner = UserProfileFactory(username='other-owner')
        shared = OrganizationFactory(mnemonic='other-shared')
        owner_only = OrganizationFactory(mnemonic='other-owner-org')
        viewer_only = OrganizationFactory(mnemonic='other-viewer-org')
        shared.members.add(self.viewer, owner)
        owner_only.members.add(owner)
        viewer_only.members.add(self.viewer)
        for org, name in [(shared, 'shared'), (owner_only, 'owneronly'), (viewer_only, 'vieweronly')]:
            OrganizationSourceFactory(organization=org, mnemonic=f'{name}-pub', public_access='View')
            OrganizationCollectionFactory(organization=org, mnemonic=f'{name}-pub', public_access='View')
            OrganizationSourceFactory(organization=org, mnemonic=f'{name}-priv', public_access='None')
            OrganizationCollectionFactory(organization=org, mnemonic=f'{name}-priv', public_access='None')
        SourceDocument().update(list(Source.objects.filter(version=HEAD)))
        CollectionDocument().update(list(Collection.objects.filter(version=HEAD)))

    def get_ids(self, url):
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Token {self.viewer.get_token()}')
        self.assertEqual(response.status_code, 200)
        return sorted(item['id'] for item in response.data)

    def test_lists_url_user_orgs_visible_to_requester(self):
        expected = ['owneronly-pub', 'shared-priv', 'shared-pub']
        for resource in ['sources', 'collections']:
            for suffix in ['', '?sortAsc=last_update']:
                self.assertEqual(self.get_ids(f'/users/other-owner/orgs/{resource}/{suffix}'), expected)
        for suffix in ['', '?sortAsc=last_update']:
            self.assertEqual(
                self.get_ids(f'/users/other-owner/orgs/repos/{suffix}'),
                sorted(expected * 2))

    def test_staff_requester_sees_all_of_other_user_orgs(self):
        staff = UserProfileFactory(is_staff=True)
        expected = ['owneronly-priv', 'owneronly-pub', 'shared-priv', 'shared-pub']
        for resource in ['sources', 'collections']:
            for suffix in ['', '?sortAsc=last_update']:
                response = self.client.get(
                    f'/users/other-owner/orgs/{resource}/{suffix}', HTTP_AUTHORIZATION=f'Token {staff.get_token()}')
                self.assertEqual(sorted(item['id'] for item in response.data), expected)

    def test_own_orgs_unchanged(self):
        expected = ['shared-priv', 'shared-pub', 'vieweronly-priv', 'vieweronly-pub']
        for url in ['/users/other-viewer/orgs/sources/?sortAsc=last_update', '/user/orgs/sources/?sortAsc=last_update',
                    '/users/other-viewer/orgs/sources/']:
            self.assertEqual(self.get_ids(url), expected)

    def test_unknown_user_404(self):
        response = self.client.get(
            '/users/no-such-user/orgs/sources/?q=a', HTTP_AUTHORIZATION=f'Token {self.viewer.get_token()}')
        self.assertEqual(response.status_code, 404)


class VersionChangelogTest(OCLTestCase):
    def test_version1_url_cannot_equal_version2_url(self):
        source = OrganizationSourceFactory()

        with self.assertRaises(ValueError):
            VersionChangelog.find_or_build(source, source)

        with self.assertRaises(IntegrityError), transaction.atomic():
            VersionChangelog.objects.create(version1_url=source.url, version2_url=source.url)

    @patch('core.common.models.delete_s3_objects')
    def test_deleting_a_version_hard_deletes_its_changelogs(self, _delete_s3_objects_mock):
        source_v1 = OrganizationSourceFactory(version='v1')
        source_v2 = OrganizationSourceFactory(
            organization=source_v1.organization, mnemonic=source_v1.mnemonic, version='v2')
        source_v3 = OrganizationSourceFactory(
            organization=source_v1.organization, mnemonic=source_v1.mnemonic, version='v3')

        changelog_1_2 = VersionChangelog.objects.create(version1_url=source_v1.url, version2_url=source_v2.url)
        changelog_2_3 = VersionChangelog.objects.create(version1_url=source_v2.url, version2_url=source_v3.url)
        unrelated = VersionChangelog.objects.create(
            version1_url=source_v1.url, version2_url='/some/other/unrelated/version/')

        source_v2.delete()

        self.assertFalse(VersionChangelog.objects.filter(id=changelog_1_2.id).exists())
        self.assertFalse(VersionChangelog.objects.filter(id=changelog_2_3.id).exists())
        self.assertTrue(VersionChangelog.objects.filter(id=unrelated.id).exists())

    @patch('core.common.models.delete_s3_objects')
    def test_deleting_head_hard_deletes_all_changelogs_for_the_source(self, _delete_s3_objects_mock):
        head = OrganizationSourceFactory(version=HEAD)
        source_v1 = OrganizationSourceFactory(
            organization=head.organization, mnemonic=head.mnemonic, version='v1')

        changelog = VersionChangelog.objects.create(version1_url=source_v1.url, version2_url=head.url)

        head.delete()

        self.assertFalse(VersionChangelog.objects.filter(id=changelog.id).exists())


class VersionChecksumMapTest(OCLTestCase):
    @patch('core.common.models.delete_s3_objects')
    def test_deleting_a_version_hard_deletes_its_checksum_map(self, _delete_s3_objects_mock):
        source_v1 = OrganizationSourceFactory(version='v1')
        source_v2 = OrganizationSourceFactory(
            organization=source_v1.organization, mnemonic=source_v1.mnemonic, version='v2')
        # A 3rd version keeps v2 from being "the only version", which delete() forbids removing.
        OrganizationSourceFactory(organization=source_v1.organization, mnemonic=source_v1.mnemonic, version='v3')

        checksum_map = VersionChecksumMap.objects.create(version_url=source_v2.url)
        unrelated = VersionChecksumMap.objects.create(version_url=source_v1.url)

        source_v2.delete()

        self.assertFalse(VersionChecksumMap.objects.filter(id=checksum_map.id).exists())
        self.assertTrue(VersionChecksumMap.objects.filter(id=unrelated.id).exists())

    @patch('core.common.models.delete_s3_objects')
    def test_deleting_head_hard_deletes_checksum_maps_for_all_its_versions(self, _delete_s3_objects_mock):
        head = OrganizationSourceFactory(version=HEAD)
        source_v1 = OrganizationSourceFactory(
            organization=head.organization, mnemonic=head.mnemonic, version='v1')

        head_map = VersionChecksumMap.objects.create(version_url=head.url)
        v1_map = VersionChecksumMap.objects.create(version_url=source_v1.url)

        head.delete()

        self.assertFalse(VersionChecksumMap.objects.filter(id=head_map.id).exists())
        self.assertFalse(VersionChecksumMap.objects.filter(id=v1_map.id).exists())
