import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import connection
from django.test import tag, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core.collections.documents import CollectionDocument
from core.collections.models import Collection, CollectionReference, Expansion
from core.collections.serializers import CollectionVersionExportSerializer
from core.collections.tests.factories import OrganizationCollectionFactory, UserCollectionFactory, ExpansionFactory
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW, HEAD
from core.common.tests import OCLAPITestCase
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.integration_tests.tests_access_control import AccessTestMixin
from core.integration_tests.tests_repo_verification import VALID
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.pins.models import Pin
from core.sources.documents import SourceDocument
from core.sources.models import Source
from core.sources.serializers import SourceVersionExportSerializer
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory


class ViewableVersionsMixin(AccessTestMixin):
    """
    A public source and a public collection of the org, each with, oldest first: HEAD, a public release 1, a private
    release 2 and a public version 3 that isn't released. Others see HEAD, 1 and 3; members and staff see them all.
    """
    def setUp(self):
        super().setUp()
        self.source = self.create_repo(OrganizationSourceFactory, 'src', organization=self.org)
        self.collection = self.create_repo(OrganizationCollectionFactory, 'coll', organization=self.org)
        self.repos = [self.source, self.collection]

    @staticmethod
    def create_repo(factory, mnemonic, head_access=ACCESS_TYPE_VIEW, versions=None, **owner):
        """versions: (version, access, released), oldest first"""
        versions = versions or [
            ('1', ACCESS_TYPE_VIEW, True), ('2', ACCESS_TYPE_NONE, True), ('3', ACCESS_TYPE_VIEW, False)]
        head = factory(mnemonic=mnemonic, public_access=head_access, **owner)
        created_at = timezone.now() - timedelta(days=10)
        model = head.__class__
        model.objects.filter(id=head.id).update(created_at=created_at, is_latest_version=False)
        for days, (version, access, released) in enumerate(versions, 1):
            row = factory(
                mnemonic=mnemonic, version=version, public_access=access, released=released,
                description=f'Notes of {version}', **owner)
            model.objects.filter(id=row.id).update(
                created_at=created_at + timedelta(days=days), is_latest_version=days == len(versions))
        return head

    def others_and_insiders(self):
        """(user, whether they can view the org's private versions)"""
        return [(None, False), (self.outsider, False), (self.member, True), (self.admin, True), (self.staff, True)]

    def get(self, url, user, status_code=200):
        response = self.request('get', url, user)
        self.assertEqual(response.status_code, status_code, (url, user))
        return response


class VersionListTest(ViewableVersionsMixin, OCLAPITestCase):
    def test_lists_the_versions_the_requester_can_view(self):
        for repo in self.repos:
            for user, is_insider in self.others_and_insiders():
                for params, listed in [
                        ('', ['3', '2', '1', HEAD]), ('?verbose=true', ['3', '2', '1', HEAD]),
                        ('?brief=true', ['3', '2', '1', HEAD]), ('?released=true', ['2', '1']),
                        ('?includeSummary=true&verbose=true', ['3', '2', '1', HEAD]), ('?version=2', ['2'])]:
                    with self.subTest(repo=repo, user=user, params=params):
                        url = repo.uri + 'versions/' + params
                        response = self.get(url, user)
                        expected = [version for version in listed if is_insider or version != '2']
                        self.assertEqual([version['id'] for version in response.data], expected)
                        self.assertEqual(response['num_found'], str(len(expected)))
                        if 'released' not in params:  # which HEAD doesn't read
                            self.assertEqual(self.request('head', url, user)['num_found'], str(len(expected)))
                        if 'verbose' in params or 'brief' in params:  # the forms that describe each version
                            self.assertEqual('Notes of 2' in str(response.data), is_insider)

    def test_a_private_repository_s_versions_are_refused_whatever_their_own_access(self):
        for factory in (OrganizationSourceFactory, OrganizationCollectionFactory):
            repo = self.create_repo(factory, 'private', head_access=ACCESS_TYPE_NONE, organization=self.org)
            url = repo.uri + 'versions/'
            self.get(url, None, 401)
            self.get(url, self.outsider, 403)
            for user in (self.member, self.admin, self.staff):
                self.assertEqual([version['id'] for version in self.get(url, user).data], ['3', '2', '1', HEAD])

    def test_a_user_s_own_private_versions_are_listed_to_them(self):
        for factory in (UserSourceFactory, UserCollectionFactory):
            repo = self.create_repo(factory, 'own', user=self.owner)
            for user, versions in [(self.owner, ['3', '2', '1', HEAD]), (self.staff, ['3', '2', '1', HEAD]),
                                   (None, ['3', '1', HEAD]), (self.member, ['3', '1', HEAD])]:
                with self.subTest(repo=repo, user=user):
                    self.assertEqual(
                        [version['id'] for version in self.get(repo.uri + 'versions/', user).data], versions)

    def test_the_previous_version_is_the_newest_older_one_the_requester_can_view(self):
        for repo in self.repos:
            for user, is_insider in self.others_and_insiders():
                for url in (repo.uri + 'versions/', repo.uri + 'versions/?verbose=true'):
                    with self.subTest(url=url, user=user):
                        previous = {
                            version['id']: version['previous_version_url'] for version in self.get(url, user).data}
                        self.assertEqual(previous['3'], repo.uri + ('2/' if is_insider else '1/'))
                        self.assertEqual(previous['1'], repo.uri)
                        self.assertIsNone(previous[HEAD])
                with self.subTest(repo=repo, user=user):
                    self.assertEqual(
                        self.get(repo.uri + '3/', user).data['previous_version_url'],
                        repo.uri + ('2/' if is_insider else '1/'))

    def test_the_previous_versions_of_a_page_are_read_in_one_query(self):
        for repo, table in [(self.source, 'sources'), (self.collection, 'collections')]:
            for user in (None, self.member):
                with self.subTest(repo=repo, user=user):
                    self.get(repo.uri + 'versions/', user)  # saves checksums
                    with CaptureQueriesContext(connection) as queries:
                        self.assertEqual(len(self.get(repo.uri + 'versions/', user).data), 4 if user else 3)
                    self.assertEqual(len([
                        query for query in queries.captured_queries
                        if query['sql'].startswith(f'SELECT "{table}"."organization_id" AS')]), 1)


class VersionCountTest(ViewableVersionsMixin, OCLAPITestCase):
    def test_a_summary_counts_the_versions_the_requester_can_view(self):
        for repo in self.repos:
            kind = 'sources' if repo == self.source else 'collections'
            for user, is_insider in self.others_and_insiders():
                with self.subTest(repo=repo, user=user):
                    count = 4 if is_insider else 3
                    self.assertEqual(self.get(repo.uri + 'summary/', user).data['versions'], count)
                    self.assertEqual(
                        self.get(repo.uri + '?includeSummary=true', user).data['summary']['versions'], count)
                    self.assertEqual(
                        [item['summary']['versions'] for item in self.get(
                            f'{self.org.uri}{kind}/?includeSummary=true', user).data], [count])

    def test_a_summary_s_released_count_too(self):
        for repo in self.repos:
            for user, is_insider in self.others_and_insiders():
                with self.subTest(repo=repo, user=user):
                    self.assertEqual(
                        repo.get_viewable_version_counts(user),
                        {'total': 4, 'released': 2} if is_insider else {'total': 3, 'released': 1})


class NestedVersionsTest(ViewableVersionsMixin, OCLAPITestCase):
    """What's said of a repository's versions where it's embedded in another answer, or written to a file."""
    def test_a_pinned_repository_counts_the_versions_the_requester_can_view(self):
        for repo in self.repos:
            for owner in ({'user': self.member}, {'organization': self.org}):
                Pin.objects.create(resource=repo, created_by=self.member, **owner)
        for user, count in [(self.member, 4), (self.staff, 4), (self.outsider, 3)]:
            for url in ('/user/pins/', self.org.uri + 'pins/', f'{self.member.uri}?includePins=true'):
                if url.startswith('/user') and user == self.outsider:
                    continue  # a user's pins are theirs
                if url == '/user/pins/' and user != self.member:
                    continue
                with self.subTest(url=url, user=user):
                    data = self.get(url, user).data
                    pins = data if isinstance(data, list) else data['pins']
                    self.assertEqual([pin['resource']['summary']['versions'] for pin in pins], [count, count])

    def test_a_pinned_repository_names_the_latest_release_the_requester_can_view_and_whether_it_s_verified(self):
        for repo in self.repos:  # only the private release 2 has a verification record
            repo.__class__.objects.filter(mnemonic=repo.mnemonic, version='2').update(verification=VALID)
            Pin.objects.create(resource=repo, created_by=self.member, organization=self.org)
        for user, release in [(self.member, ('2', True)), (self.staff, ('2', True)), (self.outsider, ('1', False))]:
            with self.subTest(user=user):
                self.assertEqual(
                    [(pin['resource']['latest_released_version'], pin['resource']['verified'])
                     for pin in self.get(self.org.uri + 'pins/', user).data],
                    [release, release])

    def test_an_expansion_s_value_set_versions(self):
        expansion = ExpansionFactory(collection_version=self.collection)
        expansion.evaluated_collection_versions.add(self.collection.versions.get(version='3'))
        for user, is_insider in self.others_and_insiders():
            with self.subTest(user=user):
                versions = self.get(expansion.uri, user).data['evaluated_collection_versions']
                self.assertEqual([version['previous_version_url'] for version in versions], [
                    self.collection.uri + ('2/' if is_insider else '1/')])

    def test_an_export_names_the_previous_version_everyone_can_view(self):
        """A private version's too: its file stays when the version is made public."""
        for repo, serializer in [
                (self.source, SourceVersionExportSerializer), (self.collection, CollectionVersionExportSerializer)]:
            for version, previous in [('3', '1/'), ('2', '1/'), ('1', '')]:
                for public_access in (ACCESS_TYPE_VIEW, ACCESS_TYPE_NONE):
                    with self.subTest(repo=repo, version=version, public_access=public_access):
                        exported = repo.versions.get(version=version)
                        exported.public_access = public_access
                        self.assertEqual(serializer(exported).data['previous_version_url'], repo.uri + previous)


class VersionFilterListTest(ViewableVersionsMixin, OCLAPITestCase):
    """The lists of every owner's, an org's or a member's sources and collections, for the version they name."""
    def setUp(self):
        super().setUp()
        # private since after its first release, which kept its own access
        for factory in (OrganizationSourceFactory, OrganizationCollectionFactory):
            self.create_repo(
                factory, 'closed', head_access=ACCESS_TYPE_NONE, versions=[('1', ACCESS_TYPE_VIEW, True)],
                organization=self.org)

    def list_ids(self, url, user):
        response = self.get(url, user)
        ids = [item['short_code'] for item in response.data]
        self.assertEqual(response['num_found'], str(len(ids)))
        return sorted(ids)

    def test_a_version_is_listed_only_with_its_head(self):
        for kind, mnemonic in [('sources', 'src'), ('collections', 'coll')]:
            for user, is_insider in self.others_and_insiders():
                for owner in ('/', self.org.uri):
                    for version, listed in [('1', ['closed', mnemonic] if is_insider else [mnemonic]),
                                            ('2', [mnemonic] if is_insider else []), ('3', [mnemonic]),
                                            (HEAD, ['closed', mnemonic] if is_insider else [mnemonic])]:
                        with self.subTest(kind=kind, owner=owner, user=user, version=version):
                            self.assertEqual(self.list_ids(f'{owner}{kind}/?version={version}', user), listed)

    def test_a_member_s_orgs_lists(self):
        for kind, mnemonic in [('sources', 'src'), ('collections', 'coll')]:
            for user, is_insider in self.others_and_insiders()[1:]:
                with self.subTest(kind=kind, user=user):
                    self.assertEqual(
                        self.list_ids(f'/users/{self.member.username}/orgs/{kind}/', user),
                        ['closed', mnemonic] if is_insider else [mnemonic])

    def test_the_latest_released_version_is_the_newest_the_requester_can_view(self):
        for user, is_insider in self.others_and_insiders():
            release = '2' if is_insider else '1'
            for owner in ('/', self.org.uri):
                for kind in ('sources', 'collections', 'repos'):
                    with self.subTest(owner=owner, kind=kind, user=user):
                        data = self.get(f'{owner}{kind}/?includeLatestReleasedVersion=true', user).data
                        self.assertEqual(
                            {item['latest_released_version'] for item in data if item['short_code'] != 'closed'},
                            {release})

    def test_verified_is_of_the_latest_released_version_the_requester_can_view(self):
        for repo in self.repos:  # only the private release 2 has a verification record
            repo.__class__.objects.filter(mnemonic=repo.mnemonic, version='2').update(verification=VALID)
        for user, is_insider in self.others_and_insiders():
            for owner in ('/', self.org.uri):
                for kind in ('sources', 'collections', 'repos'):
                    with self.subTest(owner=owner, kind=kind, user=user):
                        data = self.get(f'{owner}{kind}/?includeLatestReleasedVersion=true', user).data
                        self.assertEqual(
                            {(item['latest_released_version'], item['verified'])
                             for item in data if item['short_code'] != 'closed'},
                            {('2', True) if is_insider else ('1', False)})


class LatestReleaseMixin(ViewableVersionsMixin):
    """Releases 1 and 2 of the source and the collection each hold a concept and a mapping of their own."""
    def setUp(self):
        super().setUp()
        for version in ('1', '2'):
            release = Source.objects.get(mnemonic='src', version=version)
            concept = ConceptFactory(parent=self.source, mnemonic=f'concept{version}')
            mapping = MappingFactory(
                parent=self.source, mnemonic=f'mapping{version}', from_concept=concept, to_concept=concept)
            for resource in (concept, mapping):
                resource.get_latest_version().sources.add(release)
            collection_version = Collection.objects.get(mnemonic='coll', version=version)
            expansion = ExpansionFactory(collection_version=collection_version)
            Collection.objects.filter(id=collection_version.id).update(expansion_uri=expansion.uri)
            expansion.concepts.add(concept.get_latest_version())
            expansion.mappings.add(mapping.get_latest_version())


class LatestReleaseTest(LatestReleaseMixin, OCLAPITestCase):
    """`latest` is the newest released version the requester can view, for the version and all that's read under it."""
    def test_the_version_and_its_summary(self):
        for repo in self.repos:
            for user, is_insider in self.others_and_insiders():
                for path in ('latest/', 'latest/summary/'):
                    with self.subTest(repo=repo, path=path, user=user):
                        self.assertEqual(self.get(repo.uri + path, user).data['id'], '2' if is_insider else '1')

    def test_its_concepts_and_mappings(self):
        for repo in self.repos:
            for user, is_insider in self.others_and_insiders():
                release, other = ('2', '1') if is_insider else ('1', '2')
                for kind in ('concept', 'mapping'):
                    for path in ('', '?verbose=true', '?brief=true'):
                        with self.subTest(repo=repo, user=user, kind=kind, path=path):
                            data = self.get(f'{repo.uri}latest/{kind}s/{path}', user).data
                            self.assertEqual([item['id'] for item in data], [kind + release])
                    with self.subTest(repo=repo, user=user, kind=kind):
                        head = self.request('head', f'{repo.uri}latest/{kind}s/', user)
                        self.assertEqual((head.status_code, head['num_found']), (200, '1'))
                        url = f'{repo.uri}latest/{kind}s/{kind}'
                        self.assertEqual(self.get(f'{url}{release}/', user).data['id'], kind + release)
                        self.get(f'{url}{other}/', user, 404)

    def test_a_concept_s_own_lists(self):
        for repo in self.repos:
            for user, is_insider in self.others_and_insiders():
                release, other = ('2', '1') if is_insider else ('1', '2')
                with self.subTest(repo=repo, user=user):
                    url = f'{repo.uri}latest/concepts/concept'
                    self.assertEqual(
                        [item['id'] for item in self.get(f'{url}{release}/mappings/', user).data],
                        [f'mapping{release}'])
                    self.get(f'{url}{release}/$cascade/', user)
                    self.get(f'{url}{other}/$cascade/', user, 404)

    def test_a_collection_s_cascade_starts_from_a_concept_of_the_version_the_url_names(self):
        """HEAD's when it names none; any expansion of the version can hold the concept."""
        concept1, concept2 = [
            Concept.objects.get(mnemonic=mnemonic, is_latest_version=True) for mnemonic in ('concept1', 'concept2')]
        head_expansion = ExpansionFactory(collection_version=self.collection)
        Collection.objects.filter(id=self.collection.id).update(expansion_uri=head_expansion.uri)
        head_expansion.concepts.add(concept1)
        for user, is_insider in self.others_and_insiders():
            for path, status_code in [
                    ('concepts/concept1/$cascade/', 200), ('concepts/concept2/$cascade/', 404),
                    ('1/concepts/concept1/$cascade/', 200), ('1/concepts/concept2/$cascade/', 404),
                    ('2/concepts/concept2/$cascade/', 200 if is_insider else 404),
                    ('concepts/concept2/$cascade/?version=2', 200 if is_insider else 404)]:
                with self.subTest(user=user, path=path):
                    self.get(self.collection.uri + path, user, status_code)

        other = ExpansionFactory(collection_version=self.collection, mnemonic='other')
        other.concepts.add(concept1, concept2)
        self.get(f'{self.collection.uri}concepts/concept1/$cascade/', self.outsider)  # held twice, one concept
        self.get(f'{self.collection.uri}concepts/concept2/$cascade/', self.outsider)
        for expansion, status_code in [(head_expansion, 404), (other, 200)]:
            self.get(f'{expansion.uri}concepts/concept2/$cascade/', self.outsider, status_code)

    def test_a_collection_s_cascade_of_a_code_two_of_its_sources_have(self):
        version = self.collection.versions.get(version='1')
        concept = ConceptFactory(mnemonic='concept1', parent=OrganizationSourceFactory(organization=self.org))
        version.expansion.concepts.add(concept)
        url = f'{version.uri}concepts/concept1/$cascade/'
        self.get(url, self.outsider, 409)
        self.assertEqual(
            self.get(f'{url}?source={concept.parent.mnemonic}', self.outsider).data['entry'][0]['url'], concept.uri)
        Concept.objects.filter(id=concept.id).update(is_active=False)
        self.get(url, self.outsider)

    def test_a_version_named_in_the_query_string(self):
        for version in ('1', '2'):  # an item is read by its HEAD row there
            release = Source.objects.get(mnemonic='src', version=version)
            Concept.objects.get(uri=f'{self.source.uri}concepts/concept{version}/').sources.add(release)
            Mapping.objects.get(uri=f'{self.source.uri}mappings/mapping{version}/').sources.add(release)
        for user, is_insider in self.others_and_insiders():
            release, other = ('2', '1') if is_insider else ('1', '2')
            for kind in ('concept', 'mapping'):
                with self.subTest(user=user, kind=kind):
                    url = f'{self.source.uri}{kind}s/{kind}'
                    self.assertEqual(
                        self.get(f'{url}{release}/?version=latest', user).data['id'], kind + release)
                    self.get(f'{url}{other}/?version=latest', user, 404)

    def test_a_repository_whose_releases_are_all_private_answers_others_as_one_without_releases(self):
        versions = [('1', ACCESS_TYPE_NONE, True)]
        for factory in (OrganizationSourceFactory, OrganizationCollectionFactory):
            repo = self.create_repo(factory, 'allprivate', versions=versions, organization=self.org)
            unreleased = self.create_repo(
                factory, 'unreleased', versions=[('1', ACCESS_TYPE_VIEW, False)], organization=self.org)
            for path in ('latest/', 'latest/summary/', 'latest/concepts/', 'latest/mappings/', 'latest/concepts/x/'):
                for user in (None, self.outsider):
                    with self.subTest(repo=repo, path=path, user=user):
                        answers = [self.request('get', found.uri + path, user) for found in (repo, unreleased)]
                        self.assertEqual(*[(answer.status_code, str(answer.data).replace(
                            'allprivate', 'unreleased')) for answer in answers])
                self.assertEqual(self.request('get', repo.uri + 'latest/', self.member).data['id'], '1')

    @patch('core.common.models.ConceptContainerModel.has_export', return_value=True)
    @patch('core.common.models.ConceptContainerModel.get_export_path', lambda version: version.uri)
    @patch('core.common.mixins.get_export_service')
    def test_the_latest_export_is_the_latest_version_s_they_can_view(self, export_service, _):
        export_service.return_value.url_for = lambda path, **_: f'https://files.org{path}'
        for repo in self.repos:
            for latest, others in [('3', '3'), ('2', '1')]:
                repo.versions.filter(version__gt=latest).exclude(version=HEAD).delete()
                repo.versions.filter(version=latest).update(is_latest_version=True)
                for user, is_insider in self.others_and_insiders()[1:]:
                    with self.subTest(repo=repo, latest=latest, user=user):
                        response = self.request('get', repo.uri + 'latest/export/', user)
                        self.assertEqual(response.status_code, 302)
                        self.assertEqual(
                            response.url, f'https://files.org{repo.uri}{latest if is_insider else others}/')

    @patch('core.common.models.ConceptContainerModel.has_export', return_value=True)
    @patch('core.common.models.ConceptContainerModel.delete_export_keys', autospec=True)
    def test_the_latest_export_deleted_is_the_latest_version_s(self, delete_export_keys, _):
        for repo in self.repos:
            for params, status_code, deleted in [('', 204, ['3']), ('?version=3', 204, ['3']), ('?version=1', 404, [])]:
                with self.subTest(repo=repo, params=params):
                    delete_export_keys.reset_mock()
                    response = self.request('delete', f'{repo.uri}latest/export/{params}', self.admin)
                    self.assertEqual(response.status_code, status_code)
                    self.assertEqual([call.args[0].version for call in delete_export_keys.call_args_list], deleted)

    @patch('core.common.models.ConceptContainerModel.queue_export')
    def test_an_export_of_the_latest_version_is_made_only_by_those_who_can_view_it(self, queue_export):
        for repo in self.repos:
            repo.versions.filter(version='3').delete()
            repo.versions.filter(version='2').update(is_latest_version=True)
            for method in ('post', 'delete'):
                self.assertEqual(self.request(method, repo.uri + 'latest/export/', self.outsider).status_code, 403)
        queue_export.assert_not_called()

    def test_a_private_repository_s_latest_release_is_refused(self):
        all_private = [('1', ACCESS_TYPE_NONE, True)]
        for factory in (OrganizationSourceFactory, OrganizationCollectionFactory):
            for mnemonic, versions in [('private', None), ('allprivate', all_private)]:
                repo = self.create_repo(
                    factory, mnemonic, head_access=ACCESS_TYPE_NONE, versions=versions, organization=self.org)
                for path in ('latest/', 'latest/concepts/', 'latest/summary/', 'latest/export/', 'latest/export/x/'):
                    with self.subTest(repo=repo, path=path):
                        self.get(repo.uri + path, None, 401)
                        self.get(repo.uri + path, self.outsider, 403)
                        if 'export' not in path:
                            self.get(repo.uri + path, self.member)

    def test_the_user_s_own_collection(self):
        collection = self.create_repo(UserCollectionFactory, 'own', user=self.owner)
        for version, mnemonic in [(HEAD, 'inhead'), ('2', 'in2')]:
            row = collection.versions.get(version=version)
            expansion = ExpansionFactory(collection_version=row)
            Collection.objects.filter(id=row.id).update(expansion_uri=expansion.uri)
            expansion.concepts.add(ConceptFactory(parent=self.source, mnemonic=mnemonic))
        for url in ('/user/collections/own/latest/concepts/', collection.uri + 'latest/concepts/'):
            self.assertEqual([item['id'] for item in self.get(url, self.owner).data], ['in2'])

    def test_a_write_under_latest_of_a_collection_with_no_release_is_refused(self):
        collection = self.create_repo(
            OrganizationCollectionFactory, 'unreleased', versions=[('1', ACCESS_TYPE_VIEW, False)],
            organization=self.org)
        reference = CollectionReference.objects.create(
            collection=collection, expression=f'{self.source.uri}concepts/concept1/', reference_type='concepts')
        for method, path in [
                ('delete', '?version=latest'), ('put', '?version=latest'), ('post', 'latest/expansions/'),
                ('delete', f'latest/references/{reference.id}/'), ('put', 'latest/references/')]:
            with self.subTest(method=method, path=path):
                response = self.request(method, collection.uri + path, self.member, {
                    'description': 'Changed', 'mnemonic': 'new', 'parameters': {}})
                self.assertIn(response.status_code, (404, 405))
        self.assertEqual(
            sorted(collection.versions.values_list('version', 'description')),
            [('1', 'Notes of 1'), (HEAD, collection.description)])
        self.assertEqual(list(collection.references.all()), [reference])
        self.assertEqual(Expansion.objects.filter(collection_version__in=collection.versions).count(), 0)

    def test_only_those_who_can_edit_it_update_it(self):
        for repo in self.repos:
            for user, status_code in [(None, 401), (self.outsider, 403)]:
                with self.subTest(repo=repo, user=user):
                    response = self.request('put', repo.uri + 'latest/', user, {'description': 'Changed'})
                    self.assertEqual(response.status_code, status_code)
            self.assertEqual(
                self.request('put', repo.uri + 'latest/', self.member, {'description': 'Changed'}).status_code, 200)
            self.assertEqual(
                list(repo.versions.filter(description='Changed').values_list('version', flat=True)), ['2'])


@tag('es')
class LatestReleaseSearchTest(LatestReleaseMixin, OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.patch_concept_es_mapping_for_ci()
        ConceptDocument().update(Concept.objects.filter(parent=self.source), refresh=True)

    def test_a_search_of_the_latest_release(self):
        for user, is_insider in self.others_and_insiders():
            with self.subTest(user=user):
                response = self.get(f'{self.source.uri}latest/concepts/?q=concept', user)
                self.assertEqual(
                    {item['id'] for item in response.data}, {'concept2' if is_insider else 'concept1'})


@tag('es')
class VerifiedSearchTest(ViewableVersionsMixin, OCLAPITestCase):
    """Verified, in a search of repositories, is of the latest release the requester can view, as the rows say it."""
    def make_repos(self, verified_release):
        """A source and a collection named by a token of their own, with a public release 1 and a private 2."""
        token = 'vrf' + uuid.uuid4().hex[:8]
        for factory, document in ((OrganizationSourceFactory, SourceDocument),
                                  (OrganizationCollectionFactory, CollectionDocument)):
            repo = self.create_repo(
                factory, token, versions=[('1', ACCESS_TYPE_VIEW, True), ('2', ACCESS_TYPE_NONE, True)],
                organization=self.org)
            repo.versions.filter(version=verified_release).update(verification=VALID)
            document().update(repo.versions, refresh=True)
        return token

    def assert_verified(self, url, user, count, is_verified):
        self.assertEqual({row['verified'] for row in self.get(url, user).data}, {is_verified})
        for value, shown in [('true', is_verified), ('false', not is_verified)]:
            response = self.get(f'{url}&verified={value}', user)
            expected = count if shown else 0
            self.assertEqual((len(response.data), response['num_found']), (expected, str(expected)))
        facets = self.get(url + '&facetsOnly=true', user).data['facets']['fields']
        self.assertEqual(
            {name: found for name, found, _ in facets['verified']}, {'true' if is_verified else 'false': count})

    def test_the_filter_the_facet_and_the_rows_agree(self):
        for verified_release in ('2', '1'):  # the private newest release, which the index follows, or the public one
            token = self.make_repos(verified_release)
            for user, is_insider in self.others_and_insiders():
                for kind, count in [('sources', 1), ('collections', 1), ('repos', 2)]:
                    with self.subTest(verified_release=verified_release, kind=kind, user=user):
                        self.assert_verified(
                            f'{self.org.uri}{kind}/?q={token}&includeLatestReleasedVersion=true', user, count,
                            (verified_release == '2') == is_insider)

    def test_a_repository_verified_to_the_requester_ranks_first(self):
        token = 'vrf' + uuid.uuid4().hex[:8]
        plain = OrganizationSourceFactory(organization=self.org, mnemonic='plain', name=f'{token} copy')
        verified = self.create_repo(
            OrganizationSourceFactory, 'official', organization=self.org,
            versions=[('1', ACCESS_TYPE_VIEW, True), ('2', ACCESS_TYPE_NONE, True)])
        Source.objects.filter(id=verified.id).update(name=f'A long and distant {token}')
        verified.versions.filter(version='1').update(verification=VALID)
        SourceDocument().update(Source.objects.filter(id__in=[plain.id, verified.id]), refresh=True)
        for user, first in [(self.outsider, 'official'), (self.member, 'plain')]:  # the member's is release 2
            with self.subTest(user=user):
                self.assertEqual(self.get(f'{self.org.uri}sources/?q={token}', user).data[0]['id'], first)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class AnonymousVerifiedOverridesCacheTest(ViewableVersionsMixin, OCLAPITestCase):
    """The overrides every anonymous search shares are read once, and again after a version is saved or deleted."""
    def test_kept_until_a_version_is_saved_or_deleted(self):
        cache.clear()
        anonymous = AnonymousUser()
        release = self.source.versions.get(version='1')  # public, older than the private 2 the index follows
        Source.objects.filter(id=release.id).update(verification=VALID)
        self.assertEqual(Source.get_verified_overrides_for(anonymous), ([self.source.id], []))
        with self.assertNumQueries(0):
            self.assertEqual(Source.get_verified_overrides_for(anonymous), ([self.source.id], []))
        with CaptureQueriesContext(connection) as queries:  # someone signed in isn't served the anonymous answer
            Source.get_verified_overrides_for(self.outsider)
        self.assertTrue(queries.captured_queries)

        release.refresh_from_db()
        release.verification = None
        with self.captureOnCommitCallbacks(execute=True):
            release.save()
        self.assertEqual(Source.get_verified_overrides_for(anonymous), ([], []))

        Source.objects.filter(id=release.id).update(verification=VALID)  # no save: the kept answer stays
        self.assertEqual(Source.get_verified_overrides_for(anonymous), ([], []))
        with self.captureOnCommitCallbacks(execute=True), patch('core.common.models.delete_s3_objects'):
            self.source.versions.get(version='3').delete(force=True)
        self.assertEqual(Source.get_verified_overrides_for(anonymous), ([self.source.id], []))


@tag('es')
class EveryVersionSearchTest(ViewableVersionsMixin, OCLAPITestCase):
    """A search of every version of repositories: a version shows, and counts, only with its HEAD."""
    def test_versions_whose_head_is_private(self):
        token = 'closed' + uuid.uuid4().hex[:8]
        repos = [self.create_repo(
            factory, token, head_access=ACCESS_TYPE_NONE, versions=[('1', ACCESS_TYPE_VIEW, True)],
            organization=self.org) for factory in (OrganizationSourceFactory, OrganizationCollectionFactory)]
        for repo, document in zip(repos, (SourceDocument, CollectionDocument)):
            document().update(repo.versions, refresh=True)
        for user, is_insider in self.others_and_insiders():
            for kind, count in [('sources', 2), ('collections', 2), ('repos', 4)]:
                # outside the org, the search of both kinds at once finds only public ones, staff's aside
                for owner in ('/', self.org.uri) if kind != 'repos' or not is_insider else (self.org.uri, ):
                    with self.subTest(owner=owner, kind=kind, user=user):
                        url = f'{owner}{kind}/?allVersions=true&q={token}'
                        response = self.get(url, user)
                        expected = count if is_insider else 0
                        self.assertEqual((len(response.data), response['num_found']), (expected, str(expected)))
                        self.assertEqual(self.request('head', url, user)['num_found'], str(expected))
                        facets = self.get(url + '&facetsOnly=true', user).data['facets']['fields']
                        self.assertEqual(sum(bucket[1] for bucket in facets['locale']), expected)
