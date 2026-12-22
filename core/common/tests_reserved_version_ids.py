"""
Tests for the version ids a repository version can't take: the literal routes after a repository's URL. A version
named so would be read as that route (search indexes a collection version named concepts as its HEAD). A version's id
is fixed once made, so an edit can't change it to one either.
"""
from mock import patch, Mock

from core.collections.models import Collection
from core.collections.tests.factories import OrganizationCollectionFactory, UserCollectionFactory
from core.collections.urls import urlpatterns as collection_routes
from core.common.constants import RESERVED_VERSION_IDS, HEAD, VERSION_ID_IS_RESERVED, VERSION_ID_CANNOT_CHANGE
from core.common.tests import OCLAPITestCase
from core.common.utils import to_parent_kwargs_from_uri
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.sources.urls import urlpatterns as source_routes
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory


@patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
@patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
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

    def edit(self, url, body, method='put'):
        return getattr(self.client, method)(url, body, format='json', HTTP_AUTHORIZATION=f'Token {self.token}')

    def test_an_edit_cannot_change_a_version_id(self):
        for factory, repo in ((OrganizationCollectionFactory, self.collection),
                              (OrganizationSourceFactory, self.source)):
            version = factory(
                mnemonic=repo.mnemonic, organization=repo.organization, version='v1', created_by=self.admin,
                updated_by=self.admin)
            for method in ('put', 'patch'):
                for body in ({'id': 'v2'}, {'version': 'v3'}, {'id': 'concepts'}):
                    with self.subTest(f'{repo.resource_type} {method} {body}'):
                        response = self.edit(version.uri, body, method)
                        version.refresh_from_db()
                        self.assertEqual((response.status_code, version.version), (400, 'v1'), response.data)
                        self.assertEqual(response.data, {'version': [VERSION_ID_CANNOT_CHANGE]})

            response = self.edit(version.uri, {'id': 'v1', 'description': 'same id'})  # the id it has is fine
            self.assertEqual(response.status_code, 200, response.data)
            version.refresh_from_db()
            self.assertEqual((version.version, version.description), ('v1', 'same id'))

    def test_an_edit_cannot_make_head_a_version(self):
        for repo in (self.collection, self.source):
            for version in ('v1', 'concepts'):
                with self.subTest(f'{repo.resource_type} {version}'):
                    response = self.edit(repo.uri, {'version': version})
                    self.assertEqual(response.status_code, 400, response.data)
                    self.assertEqual(response.data, {'version': [VERSION_ID_CANNOT_CHANGE]})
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


@patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
@patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
class FhirReservedVersionIdsTest(OCLAPITestCase):
    """A FHIR create or update whose version takes a reserved id is refused before it writes HEAD or its content"""
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.token = self.user.get_token()
        self.source = UserSourceFactory(user=self.user, canonical_url='http://s.com', description='as stored')
        Source.persist_new_version(UserSourceFactory.build(
            version='v1', mnemonic=self.source.mnemonic, user=self.user, released=True), self.user)
        self.collection = UserCollectionFactory(
            user=self.user, mnemonic='c1', canonical_url='http://c1.com', description='as stored')
        UserCollectionFactory(
            user=self.user, mnemonic='c1', canonical_url='http://c1.com', version='v1', released=True)

    def write(self, method, resource_type, mnemonic, extra=None):
        url = f'/users/{self.user.mnemonic}/{resource_type}/' + (f'{mnemonic}/' if method == 'put' else '')
        response = getattr(self.client, method)(url, {
            'resourceType': resource_type, 'id': mnemonic, 'version': 'concepts', 'url': f'http://{mnemonic}.com',
            'name': mnemonic, 'status': 'draft', 'description': 'changed', **(extra or {})
        }, format='json', HTTP_AUTHORIZATION=f'Token {self.token}')
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("'concepts' can't be a version id", response.content.decode())
        return response

    def test_a_create_is_refused_before_it_writes_head(self):
        for resource_type, model, extra in (
                ('CodeSystem', Source, {'content': 'fragment'}), ('ValueSet', Collection, {}),
                ('ConceptMap', Source, {})):
            with self.subTest(resource_type):
                self.write('post', resource_type, f'new-{resource_type.lower()}', extra)
                self.assertFalse(model.objects.filter(mnemonic=f'new-{resource_type.lower()}').exists())

    def test_an_update_is_refused_before_it_writes_head(self):
        for resource_type, repo, extra in (('CodeSystem', self.source, {'content': 'fragment'}),
                                           ('ValueSet', self.collection, {}), ('ConceptMap', self.source, {})):
            with self.subTest(resource_type):
                self.write('put', resource_type, repo.mnemonic, extra)
                versions = repo.__class__.objects.filter(mnemonic=repo.mnemonic, user=self.user)
                self.assertEqual(sorted(versions.values_list('version', flat=True)), [HEAD, 'v1'])
                self.assertEqual(versions.get(version=HEAD).description, 'as stored')
