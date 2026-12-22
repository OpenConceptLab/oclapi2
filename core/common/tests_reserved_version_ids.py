"""
Tests for the version ids a repository version can't take: the literal routes after a repository's URL. A version
named so would be read as that route (search indexes a collection version named concepts as its HEAD).
"""
from core.collections.models import Collection
from core.collections.tests.factories import OrganizationCollectionFactory
from core.collections.urls import urlpatterns as collection_routes
from core.common.constants import RESERVED_VERSION_IDS, HEAD, VERSION_ID_IS_RESERVED
from core.common.tests import OCLAPITestCase
from core.common.utils import to_parent_kwargs_from_uri
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.sources.urls import urlpatterns as source_routes
from core.users.models import UserProfile


class ReservedVersionIdsTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.admin = UserProfile.objects.get(username='ocladmin')
        self.token = self.admin.get_token()
        self.collection = OrganizationCollectionFactory(created_by=self.admin, updated_by=self.admin)
        self.source = OrganizationSourceFactory(created_by=self.admin, updated_by=self.admin)

    def create_version(self, repo, version):
        return self.client.post(
            f'{repo.uri}versions/', {'id': version, 'released': False}, format='json',
            HTTP_AUTHORIZATION=f'Token {self.token}')

    def assert_refused(self, repo, version):
        response = self.create_version(repo, version)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data, {'version': [VERSION_ID_IS_RESERVED.format(version)]})
        self.assertFalse(repo.__class__.objects.filter(mnemonic=repo.mnemonic, version=version).exists())

    def test_a_collection_version_named_concepts_is_refused(self):
        # what the refusal prevents: its URL reads as HEAD's
        self.assertEqual(to_parent_kwargs_from_uri(f'{self.collection.uri}concepts/')['version'], HEAD)
        self.assert_refused(self.collection, 'concepts')

    def test_a_source_version_named_concepts_is_refused(self):
        self.assert_refused(self.source, 'concepts')

    def test_every_reserved_id_is_refused_for_both_repositories(self):
        for repo in (self.collection, self.source):
            for version in sorted(RESERVED_VERSION_IDS):
                with self.subTest(f'{repo.resource_type} {version}'):
                    self.assert_refused(repo, version)

    def test_other_ids_are_unaffected(self):
        # routes match case-sensitively, so only the exact route is read as one
        for repo in (self.collection, self.source):
            for version in ('v1', 'concepts-v1', 'Concepts', 'LATEST'):
                with self.subTest(f'{repo.resource_type} {version}'):
                    response = self.create_version(repo, version)
                    self.assertEqual(response.status_code, 201, response.data)
                    self.assertEqual(response.data['version'], version)
        self.assertEqual(Collection.objects.filter(mnemonic=self.collection.mnemonic).count(), 5)
        self.assertEqual(Source.objects.filter(mnemonic=self.source.mnemonic).count(), 5)

    def edit(self, url, body):
        return self.client.put(url, body, format='json', HTTP_AUTHORIZATION=f'Token {self.token}')

    def test_an_edit_cannot_rename_a_version_to_a_reserved_id(self):
        for factory, repo in ((OrganizationCollectionFactory, self.collection),
                              (OrganizationSourceFactory, self.source)):
            version = factory(
                mnemonic=repo.mnemonic, organization=repo.organization, version='v1', created_by=self.admin,
                updated_by=self.admin)
            for body in ({'id': 'concepts'}, {'version': 'mappings'}):
                with self.subTest(f'{repo.resource_type} {body}'):
                    response = self.edit(version.uri, body)
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertEqual(
                        response.data, {'version': [VERSION_ID_IS_RESERVED.format(list(body.values())[0])]})
                    version.refresh_from_db()
                    self.assertEqual(version.version, 'v1')

            response = self.edit(version.uri, {'id': 'v2'})  # another id is still taken
            self.assertEqual(response.status_code, 200, response.data)
            version.refresh_from_db()
            self.assertEqual(version.version, 'v2')

    def test_an_edit_cannot_change_a_version_id(self):
        for factory, repo in ((OrganizationCollectionFactory, self.collection),
                              (OrganizationSourceFactory, self.source)):
            version = factory(
                mnemonic=repo.mnemonic, organization=repo.organization, version='v1', created_by=self.admin,
                updated_by=self.admin)
            for method in ('put', 'patch'):
                for body in ({'id': 'v2'}, {'version': 'v3'}):
                    with self.subTest(f'{repo.resource_type} {method} {body}'):
                        response = getattr(self.client, method)(
                            version.uri, body, format='json', HTTP_AUTHORIZATION=f'Token {self.token}')
                        version.refresh_from_db()
                        self.assertEqual((response.status_code, version.version), (400, 'v1'), response.data)

    def test_an_edit_cannot_make_head_a_version_with_a_reserved_id(self):
        for repo in (self.collection, self.source):
            with self.subTest(repo.resource_type):
                response = self.edit(repo.uri, {'version': 'concepts'})
                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data, {'version': [VERSION_ID_IS_RESERVED.format('concepts')]})
                repo.refresh_from_db()
                self.assertEqual(repo.version, HEAD)

    def test_an_edit_keeps_working_on_a_version_already_named_so(self):
        # stored before the refusal; its URL reads as the route, so it's edited here directly
        version = OrganizationCollectionFactory(
            mnemonic=self.collection.mnemonic, organization=self.collection.organization, version='concepts',
            created_by=self.admin, updated_by=self.admin)
        version.description = 'still editable'
        self.assertEqual(Collection.persist_changes(version, self.admin, version.custom_validation_schema), {})
        version.refresh_from_db()
        self.assertEqual(version.description, 'still editable')

    def test_every_literal_route_after_a_repository_is_reserved(self):
        for routes, repo_param in ((source_routes, '<str:source>/'), (collection_routes, '<str:collection>/')):
            for route in routes:
                pattern = str(route.pattern)
                if pattern.startswith(repo_param):
                    segment = pattern[len(repo_param):].split('/')[0]
                    if segment and not segment.startswith('<'):
                        with self.subTest(pattern):
                            self.assertIn(segment, RESERVED_VERSION_IDS)
