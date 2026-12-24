import json
from unittest.mock import Mock, patch

from django.db import connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from core.capabilities.constants import WRITE_ACTION_EDIT, WRITE_ACTION_MAKE_PRIVATE, WRITE_ACTION_PUBLISH
from core.capabilities.exceptions import WriteRefused
from core.capabilities.policy import GroupLimitPolicy
from core.capabilities.writes import makes_private
from core.code_systems.serializers import CodeSystemDetailSerializer
from core.collections.models import Collection
from core.collections.serializers import CollectionCreateOrUpdateSerializer
from core.collections.tests.factories import OrganizationCollectionFactory
from core.common.models import CelerySignalProcessor
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW, ROLE_ADMIN_ID
from core.common.tests import OCLAPITestCase, OCLAPITransactionTestCase
from core.concepts.tests.factories import ConceptFactory
from core.importers.importer import ImportRequest, ResourceImporter
from core.importers.models import BulkImportInline, UPDATED
from core.mappings.tests.factories import MappingFactory
from core.orgs.models import Organization
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.serializers import SourceCreateOrUpdateSerializer
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory

PRIVATE_GATE_POLICY = 'core.capabilities.tests.test_make_private.PrivateGatePolicy'
INDEX_PATCHES = [
    patch(f'core.sources.models.{task}', Mock(__name__=task))
    for task in ('index_source_concepts', 'index_source_mappings')
]


class PrivateGatePolicy(GroupLimitPolicy):
    """
    Refuses every write of `refused_action` (making a repository private) to a repository, with `body`, while `refuse`
    is set. Records questions.
    """
    calls = []
    refuse = True
    refused_action = WRITE_ACTION_MAKE_PRIVATE
    body = {'error_code': 'private_refused', 'detail': 'Not here.', 'code': 3}

    def get_write_refusal(self, user, content, action):
        self.calls.append((user, content, action))
        return dict(self.body) if self.refuse and action == self.refused_action else None


class MakePrivateTestMixin:
    def setUp(self):
        super().setUp()
        PrivateGatePolicy.calls = []
        PrivateGatePolicy.refuse = True
        PrivateGatePolicy.refused_action = WRITE_ACTION_MAKE_PRIVATE
        self.user = UserProfileFactory()
        self.org = OrganizationFactory()
        self.org.members.add(self.user)
        self.source = OrganizationSourceFactory(organization=self.org)
        self.collection = OrganizationCollectionFactory(organization=self.org)
        for patcher in INDEX_PATCHES:
            patcher.start()
            self.addCleanup(patcher.stop)

    def request(self, method, url, data=None):
        return getattr(self.client, method)(
            url, data, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')

    def anonymous_list_ids(self, kind):
        """The ids of the org's `kind` (sources, collections) an anonymous list returns: read from the database."""
        response = self.client.get(f'{self.org.uri}{kind}/')
        self.assertEqual(response.status_code, 200, response.content)
        return [item['id'] for item in response.json()]

    @staticmethod
    def take_calls():
        """The questions asked since the last call, as (user, content, action), and forgets them."""
        calls, PrivateGatePolicy.calls = PrivateGatePolicy.calls, []
        return calls

    def assert_asked_to_make_private(self, calls, row_id=None, owner=None, mnemonic=None):
        """The last question is `make_private`, about the row `row_id`, or a new row of `owner` named `mnemonic`."""
        user, content, action = calls[-1]
        self.assertEqual((user, action), (self.user, WRITE_ACTION_MAKE_PRIVATE))
        self.assertFalse(content.public_can_view)
        if row_id is not None:
            self.assertEqual(content.id, row_id)
        else:
            self.assertEqual((content.mnemonic, content.parent), (mnemonic, owner))
        self.assertNotIn(WRITE_ACTION_MAKE_PRIVATE, [call[2] for call in calls[:-1]])


class DefaultPolicyAllowsPrivateRepositoriesTest(MakePrivateTestMixin, OCLAPITestCase):
    def test_the_default_policy_allows_making_a_repository_private(self):
        self.assertIsNone(GroupLimitPolicy().get_write_refusal(self.user, self.source, WRITE_ACTION_MAKE_PRIVATE))
        response = self.request('post', self.org.uri + 'sources/', {'id': 'priv', 'name': 'p', 'public_access': 'None'})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.request('put', self.collection.uri, {'public_access': 'None'}).status_code, 200)

        self.assertFalse(Source.objects.get(mnemonic='priv').public_can_view)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.public_access, ACCESS_TYPE_NONE)


class MakesPrivateTest(OCLAPITestCase):
    def test_a_row_is_made_private_when_others_could_view_it_by_its_own_access_before(self):
        user, other_user, org = UserProfileFactory(), UserProfileFactory(), OrganizationFactory()

        def row(public_access, **owner):
            return Source(mnemonic='repo', public_access=public_access, **(owner or {'organization': org}))

        for new, stored, expected in (
                (row(ACCESS_TYPE_NONE), None, True),
                (row(''), None, True),
                (row(ACCESS_TYPE_VIEW), None, False),
                (row('Edit'), None, False),
                (row(ACCESS_TYPE_NONE), row(ACCESS_TYPE_VIEW), True),
                (row(ACCESS_TYPE_NONE), row('Edit'), True),
                (row(ACCESS_TYPE_NONE), row(ACCESS_TYPE_NONE), False),
                (row(ACCESS_TYPE_VIEW), row(ACCESS_TYPE_NONE), False),
                (row(ACCESS_TYPE_NONE, user=user), row(ACCESS_TYPE_NONE, user=user), False),
                (row(ACCESS_TYPE_NONE, user=other_user), row(ACCESS_TYPE_NONE, user=user), True),
                (row(ACCESS_TYPE_NONE, user=user), row(ACCESS_TYPE_NONE), True),
        ):
            with self.subTest(new=(new.public_access, new.parent), stored=stored and stored.public_access):
                self.assertEqual(makes_private(new, stored), expected)


@override_settings(CAPABILITY_POLICY=PRIVATE_GATE_POLICY)
class CreatePrivateRepositoryTest(MakePrivateTestMixin, OCLAPITestCase):
    def test_creating_a_private_repository_is_refused_with_the_body(self):
        for owner in (self.org, self.user):
            for kind, model in (('sources', Source), ('collections', Collection)):
                with self.subTest(owner=owner, kind=kind):
                    mnemonic = f'{kind}-{owner.mnemonic}'
                    response = self.request(
                        'post', f'{owner.uri}{kind}/', {'id': mnemonic, 'name': 'Private', 'public_access': 'None'})

                    self.assertEqual(response.status_code, 403, response.data)
                    self.assertEqual(response.json(), PrivateGatePolicy.body)  # as the policy sent it
                    self.assertFalse(model.objects.filter(mnemonic=mnemonic).exists())
                    self.assert_asked_to_make_private(self.take_calls(), owner=owner, mnemonic=mnemonic)

    def test_a_private_repository_the_policy_allows_is_created(self):
        PrivateGatePolicy.refuse = False

        response = self.request('post', self.org.uri + 'collections/', {
            'id': 'allowed', 'name': 'Allowed', 'public_access': 'None'})

        self.assertEqual(response.status_code, 201, response.data)
        created = Collection.objects.get(mnemonic='allowed')
        self.assertEqual(created.public_access, ACCESS_TYPE_NONE)
        self.assert_asked_to_make_private(self.take_calls(), row_id=created.id)

    def test_creating_a_repository_others_can_view_is_not_asked(self):
        for data in ({'public_access': 'View'}, {'public_access': 'Edit'}, {}):
            with self.subTest(data=data):
                mnemonic = f'public-{len(data) and data["public_access"]}'
                response = self.request('post', self.org.uri + 'sources/', {'id': mnemonic, 'name': 'Public', **data})

                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual(self.take_calls(), [])


@override_settings(CAPABILITY_POLICY=PRIVATE_GATE_POLICY)
class UpdateToPrivateTest(MakePrivateTestMixin, OCLAPITestCase):
    def assert_refused(self, response, row):
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.json(), PrivateGatePolicy.body)
        self.assert_asked_to_make_private(self.take_calls(), row_id=row.id)
        row.refresh_from_db()
        self.assertEqual(row.public_access, ACCESS_TYPE_VIEW)

    def test_making_a_head_private_is_refused_on_every_route(self):
        for repo in (self.source, self.collection, UserSourceFactory(user=self.user)):
            for url in (repo.uri, repo.uri + 'HEAD/'):
                with self.subTest(url=url):
                    self.assert_refused(self.request('put', url, {'public_access': 'None'}), repo)
                    self.assert_refused(self.request('patch', url, {'public_access': 'None', 'name': 'x'}), repo)

    def test_making_a_version_private_is_refused_by_its_own_access(self):
        repos = ((self.source, OrganizationSourceFactory), (self.collection, OrganizationCollectionFactory))
        for repo, factory in repos:
            version = factory(organization=self.org, mnemonic=repo.mnemonic, version='v1', released=True)
            with self.subTest(repo=repo):
                self.assert_refused(self.request('put', version.uri, {'public_access': 'None'}), version)
                self.assert_refused(self.request('put', repo.uri + 'latest/', {'public_access': 'None'}), version)

                # under a private HEAD too: the version keeps its own access, which others view once the HEAD is public
                type(repo).objects.filter(id=repo.id).update(public_access=ACCESS_TYPE_NONE)
                self.assert_refused(self.request('put', version.uri, {'public_access': 'None'}), version)

    def test_private_rows_edited_or_made_public_are_not_asked(self):
        PrivateGatePolicy.refuse = True
        for repo in (self.source, self.collection):
            type(repo).objects.filter(id=repo.id).update(public_access=ACCESS_TYPE_NONE)
            with self.subTest(repo=repo):
                for data, action in (
                        ({'name': 'Renamed', 'public_access': 'None'}, WRITE_ACTION_EDIT),
                        ({'name': 'Renamed'}, WRITE_ACTION_EDIT),
                        ({'public_access': 'View'}, WRITE_ACTION_PUBLISH)):
                    self.assertEqual(self.request('put', repo.uri, data).status_code, 200)
                    self.assertEqual([call[2] for call in self.take_calls()], [action])

    def test_a_new_version_takes_its_head_s_access_and_is_not_asked(self):
        """A blank HEAD's, stored before blanks were stored as None, is stored as None, which the lists read too."""
        for repo in (self.source, self.collection):
            for head_access, version in ((ACCESS_TYPE_NONE, 'v2'), ('', 'v3')):
                type(repo).objects.filter(id=repo.id).update(public_access=head_access)
                with self.subTest(repo=repo, head_access=head_access):
                    response = self.request('post', repo.uri + 'versions/', {'id': version, 'public_access': 'View'})
                    actions = [call[2] for call in self.take_calls()]

                    self.assertEqual(response.status_code, 201, response.data)
                    self.assertEqual(repo.versions.get(version=version).public_access, ACCESS_TYPE_NONE)
                    self.assertEqual(actions, [WRITE_ACTION_EDIT])

    def fhir_update(self, repo, factory, resource_type, release_access, **extra):
        """PUTs a FHIR update of `repo` that resolves to a new release with `release_access`. The new version's id."""
        version = f'r-{release_access}'
        factory(
            organization=self.org, mnemonic=repo.mnemonic, version=version, released=True,
            public_access=release_access)
        resource = {
            'resourceType': resource_type, 'id': repo.mnemonic, 'status': 'draft', 'version': f'{version}-2',
            'name': 'Renamed', 'title': 'Renamed', **extra
        }
        return self.request('put', f'{self.org.uri}{resource_type}/{repo.mnemonic}/', resource), resource

    def fhir_repositories(self):
        return (
            (self.source, OrganizationSourceFactory, 'CodeSystem', {'content': 'fragment'}),
            (OrganizationSourceFactory(organization=self.org), OrganizationSourceFactory, 'ConceptMap', {}),
            (self.collection, OrganizationCollectionFactory, 'ValueSet', {}),
        )

    def test_a_fhir_update_never_makes_a_private_head_viewable(self):
        """A FHIR resource carries no access: a public release's isn't copied onto a private HEAD."""
        for repo, factory, resource_type, extra in self.fhir_repositories():
            with self.subTest(resource_type=resource_type):
                type(repo).objects.filter(id=repo.id).update(public_access=ACCESS_TYPE_NONE)

                response, resource = self.fhir_update(repo, factory, resource_type, ACCESS_TYPE_VIEW, **extra)

                self.assertEqual(response.status_code, 200, response.content)
                repo.refresh_from_db()
                self.assertEqual(repo.public_access, ACCESS_TYPE_NONE)
                self.assertEqual(repo.versions.get(version=resource['version']).public_access, ACCESS_TYPE_NONE)
                self.assertEqual([call[2] for call in self.take_calls()], [WRITE_ACTION_EDIT])

    def test_a_fhir_update_keeps_a_viewable_head_s_access_whatever_the_release_s(self):
        """
        The update saves onto HEAD from HEAD, not from the release the URL resolves, so a private release's access isn't
        copied onto a viewable HEAD, nothing is asked about making HEAD private, and the new version, made from HEAD,
        is viewable as HEAD is. A blank access is private (public_can_view) too.
        """
        for release_access in (ACCESS_TYPE_NONE, ''):
            for repo, factory, resource_type, extra in self.fhir_repositories():
                kind = f'{type(repo).__name__.lower()}s'
                with self.subTest(resource_type=resource_type, release_access=release_access):
                    response, resource = self.fhir_update(repo, factory, resource_type, release_access, **extra)

                    self.assertEqual(response.status_code, 200, response.content)
                    self.assertEqual([call[2] for call in self.take_calls()], [WRITE_ACTION_EDIT])
                    repo.refresh_from_db()
                    self.assertEqual(repo.public_access, ACCESS_TYPE_VIEW)
                    self.assertTrue(repo.versions.get(version=resource['version']).public_can_view)
                    self.assertIn(repo.mnemonic, self.anonymous_list_ids(kind))

        for release, version in (('r-None', 'v3'), ('r-', 'v4')):
            with self.subTest(imported_onto=release):
                result = ResourceImporter.save_fhir_resource(
                    CodeSystemDetailSerializer, self.source.versions.get(version=release), self.org,
                    {**resource, 'resourceType': 'CodeSystem', 'id': self.source.mnemonic, 'content': 'fragment',
                     'version': version},
                    ImportRequest('orgs', self.org.mnemonic, self.user.username, 'CodeSystem'))

                self.assertEqual(result, UPDATED)
                self.assertEqual([call[2] for call in self.take_calls()], [WRITE_ACTION_EDIT])
                self.source.refresh_from_db()
                self.assertEqual(self.source.public_access, ACCESS_TYPE_VIEW)

    @staticmethod
    def made_private_first(model, method, access=ACCESS_TYPE_NONE):
        """
        `model`'s `method`, run after a concurrent write that makes its row (the first argument) private commits, or
        gives it `access`, with its concepts' and mappings' (as the save signal does).
        """
        original = getattr(model, method)

        def call(row, *args, **kwargs):
            model.objects.filter(id=row.id).update(public_access=access)
            if model is Source:
                row.concepts_set.update(public_access=access)
                row.mappings_set.update(public_access=access)
            return original(row, *args, **kwargs)
        return call

    def test_a_fhir_update_keeps_a_head_made_private_after_the_update_read_it(self):
        """The update decides HEAD's access from the row it saves over, not from an earlier read."""
        for repo, factory, resource_type, extra in self.fhir_repositories():
            model = type(repo)
            with self.subTest(resource_type=resource_type):
                with patch.object(model, 'persist_changes', self.made_private_first(model, 'persist_changes')):
                    response, resource = self.fhir_update(repo, factory, resource_type, ACCESS_TYPE_VIEW, **extra)

                self.assertEqual(response.status_code, 200, response.content)
                repo.refresh_from_db()
                self.assertEqual(repo.public_access, ACCESS_TYPE_NONE)
                self.assertFalse(repo.versions.get(version=resource['version']).public_can_view)

    def test_a_fhir_update_keeps_a_head_published_after_the_update_read_it(self):
        """The update keeps the access HEAD has when it's saved, so a publish since it read HEAD isn't undone"""
        for repo, factory, resource_type, extra in self.fhir_repositories():
            model = type(repo)
            model.objects.filter(id=repo.id).update(public_access=ACCESS_TYPE_NONE)
            with self.subTest(resource_type=resource_type):
                with patch.object(
                        model, 'persist_changes', self.made_private_first(model, 'persist_changes', ACCESS_TYPE_VIEW)):
                    response, resource = self.fhir_update(repo, factory, resource_type, ACCESS_TYPE_NONE, **extra)

                self.assertEqual(response.status_code, 200, response.content)
                self.assertNotIn(WRITE_ACTION_MAKE_PRIVATE, [call[2] for call in self.take_calls()])
                repo.refresh_from_db()
                self.assertEqual(repo.public_access, ACCESS_TYPE_VIEW)
                self.assertTrue(repo.versions.get(version=resource['version']).public_can_view)

    def test_a_value_set_update_s_references_keep_a_head_made_private_after_head_was_saved(self):
        """Adding the resource's references saves HEAD again, after the lock: only who changed it, not its access."""
        source = OrganizationSourceFactory(organization=self.org, canonical_url='http://example.org/cs')
        concept = ConceptFactory(parent=source)
        compose = {'include': [{'system': source.canonical_url, 'concept': [{'code': concept.mnemonic}]}]}

        with patch.object(Collection, 'add_references', self.made_private_first(Collection, 'add_references')):
            response, resource = self.fhir_update(
                self.collection, OrganizationCollectionFactory, 'ValueSet', ACCESS_TYPE_VIEW, compose=compose)

        self.assertEqual(response.status_code, 200, response.content)
        self.collection.refresh_from_db()
        self.assertEqual(self.collection.public_access, ACCESS_TYPE_NONE)
        self.assertTrue(self.collection.references.exists())
        self.assertFalse(self.collection.versions.get(version=resource['version']).public_can_view)

    def test_a_fhir_update_reads_head_for_update_in_the_transaction_that_saves_it(self):
        """
        A concurrent write that makes HEAD private waits for the save, so it isn't overwritten. No key update, so a
        concurrent child write's foreign-key check on HEAD doesn't wait, and can't deadlock with the update's own.
        """
        for repo, factory, resource_type, extra in self.fhir_repositories():
            table = type(repo)._meta.db_table  # pylint: disable=protected-access
            row = f'"{table}"."id" = {repo.id}'
            with self.subTest(resource_type=resource_type):
                with CaptureQueriesContext(connection) as queries:
                    response, _ = self.fhir_update(repo, factory, resource_type, ACCESS_TYPE_VIEW, **extra)

                self.assertEqual(response.status_code, 200, response.content)
                sqls = [query['sql'] for query in queries.captured_queries]
                save = next(index for index, sql in enumerate(sqls) if sql.startswith(f'UPDATE "{table}" SET') and
                            '"public_access" = ' in sql and sql.endswith(row))
                lock = next((index for index, sql in enumerate(sqls[:save]) if sql.startswith('SELECT') and
                             f'WHERE {row}' in sql and sql.endswith('FOR NO KEY UPDATE')), None)
                self.assertIsNotNone(lock, 'HEAD is not read FOR UPDATE before it is saved')
                savepoint = sqls[lock - 1]
                self.assertTrue(savepoint.startswith('SAVEPOINT '), savepoint)
                self.assertGreater(sqls.index(f'RELEASE {savepoint}'), save)

    @staticmethod
    def counted(prepare_object, queries, calls):
        """`prepare_object`, recording in `calls` how many queries `queries` had captured at each call"""
        def prepare(serializer, data, instance=None):
            calls.append(len(queries.captured_queries))
            return prepare_object(serializer, data, instance)
        return prepare

    def test_a_fhir_update_applies_the_resource_to_head_as_read_for_update(self):
        """So what it keeps of HEAD is HEAD as it is once locked, an edit committed before that included"""
        for repo, factory, resource_type, extra in self.fhir_repositories():
            row = f'"{type(repo)._meta.db_table}"."id" = {repo.id}'  # pylint: disable=protected-access
            klass = SourceCreateOrUpdateSerializer
            if isinstance(repo, Collection):
                klass = CollectionCreateOrUpdateSerializer
            prepared_at = []
            with self.subTest(resource_type=resource_type):
                with CaptureQueriesContext(connection) as queries, patch.object(
                        klass, 'prepare_object', self.counted(klass.prepare_object, queries, prepared_at)):
                    response, _ = self.fhir_update(repo, factory, resource_type, ACCESS_TYPE_VIEW, **extra)

                self.assertEqual(response.status_code, 200, response.content)
                locks = [index for index, query in enumerate(queries.captured_queries) if
                         query['sql'].startswith('SELECT') and f'WHERE {row}' in query['sql'] and
                         query['sql'].endswith('FOR NO KEY UPDATE')]
                self.assertTrue(locks and prepared_at and locks[0] < prepared_at[-1], (locks, prepared_at))

    def test_a_rest_edit_that_sends_no_access_keeps_the_access_a_concurrent_write_gave_the_row(self):
        """
        The edit saves the access its row has when it's saved, not the one the request read before: a row made private
        meanwhile stays private, with its concepts and mappings, and a row made public stays public without the edit
        being asked make_private.
        """
        repos = ((self.source, OrganizationSourceFactory), (self.collection, OrganizationCollectionFactory))
        children = (ConceptFactory(parent=self.source), MappingFactory(parent=self.source))
        changes = ((ACCESS_TYPE_VIEW, ACCESS_TYPE_NONE), (ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW))  # (read, concurrent)
        for repo, factory in repos:
            model = type(repo)
            version = factory(organization=self.org, mnemonic=repo.mnemonic, version='v1', released=True)
            for row in (repo, version):
                for method in ('put', 'patch'):
                    for read, concurrent in changes:
                        model.objects.filter(id=row.id).update(public_access=read)
                        with self.subTest(uri=row.uri, method=method, concurrent=concurrent):
                            with patch.object(model, 'persist_changes',
                                              self.made_private_first(model, 'persist_changes', concurrent)):
                                response = self.request(method, row.uri, {'name': 'Renamed'})

                            self.assertEqual(response.status_code, 200, response.data)
                            row.refresh_from_db()
                            self.assertEqual((row.public_access, row.name), (concurrent, 'Renamed'))
                            self.assertEqual([call[2] for call in self.take_calls()], [WRITE_ACTION_EDIT])
                            if row is self.source:
                                for child in children:
                                    child.refresh_from_db()
                                    self.assertEqual(child.public_access, concurrent)

    def test_a_rest_edit_that_sends_no_access_doesn_t_write_the_access_column(self):
        """
        So a concurrent write's access stays whenever it commits, with no row lock. An edit that sends the access it
        loaded doesn't write it either; one that changes it does, and a source's locks its row first, so an overlapping
        access edit waits for it.
        """
        PrivateGatePolicy.refuse = False
        for repo in (self.source, self.collection):
            table = type(repo)._meta.db_table  # pylint: disable=protected-access
            row = f'"{table}"."id" = {repo.id}'
            for data, writes in (({'name': 'Renamed'}, False), ({'name': 'Renamed', 'public_access': 'View'}, False),
                                 ({'name': 'Renamed', 'public_access': 'None'}, True)):
                type(repo).objects.filter(id=repo.id).update(public_access=ACCESS_TYPE_VIEW)
                with self.subTest(uri=repo.uri, data=data):
                    with CaptureQueriesContext(connection) as queries:
                        response = self.request('patch', repo.uri, data)

                    self.assertEqual(response.status_code, 200, response.data)
                    sqls = [query['sql'] for query in queries.captured_queries]
                    saves = [sql for sql in sqls if sql.startswith(f'UPDATE "{table}" SET') and
                             '"name" = ' in sql and sql.endswith(row)]
                    self.assertEqual(len(saves), 1, saves)
                    self.assertEqual('"public_access" = ' in saves[0], writes)
                    locks = [sql for sql in sqls if sql.endswith('FOR NO KEY UPDATE')]
                    self.assertEqual(len(locks), int(writes and repo is self.source), locks)

    def test_a_rest_edit_that_sends_no_access_keeps_an_access_changed_between_its_read_and_its_save(self):
        """Its save leaves the column out, and it answers with the access the row has after it."""
        for repo in (self.source, self.collection):
            model = type(repo)
            model.objects.filter(id=repo.id).update(public_access=ACCESS_TYPE_VIEW)
            change = Mock(side_effect=lambda *args, model=model, repo=repo: model.objects.filter(id=repo.id).update(
                public_access=ACCESS_TYPE_NONE))
            with self.subTest(uri=repo.uri), patch('core.common.models.check_make_private', change):
                response = self.request('patch', repo.uri, {'name': 'Renamed'})

                self.assertEqual(response.status_code, 200, response.data)
                change.assert_called_once()
                self.assertEqual(response.data['public_access'], ACCESS_TYPE_NONE)
                repo.refresh_from_db()
                self.assertEqual((repo.public_access, repo.name), (ACCESS_TYPE_NONE, 'Renamed'))

    def test_an_edit_that_sends_no_access_keeps_a_blank_row_private(self):
        """
        A blank access is private (public_can_view): an edit that sends none stores it as None, not View, reading the
        row for update first, so a concurrent access change isn't undone, nor passed on wrongly to a source's concepts.
        """
        repos = ((self.source, OrganizationSourceFactory), (self.collection, OrganizationCollectionFactory))
        for repo, factory in repos:
            version = factory(organization=self.org, mnemonic=repo.mnemonic, version='v1', released=True)
            for row in (repo, version):
                type(row).objects.filter(id=row.id).update(public_access='')
                for method in ('put', 'patch'):
                    with self.subTest(uri=row.uri, method=method):
                        with CaptureQueriesContext(connection) as queries:
                            response = self.request(method, row.uri, {'name': 'Renamed'})

                        self.assertEqual(response.status_code, 200, response.data)
                        self.assertTrue([query for query in queries.captured_queries
                                         if query['sql'].endswith('FOR NO KEY UPDATE')])
                        row.refresh_from_db()
                        self.assertEqual(row.public_access, ACCESS_TYPE_NONE)
                        self.assertEqual([call[2] for call in self.take_calls()], [WRITE_ACTION_EDIT])
                        type(row).objects.filter(id=row.id).update(public_access='')


@override_settings(CAPABILITY_POLICY=PRIVATE_GATE_POLICY)
class ConcurrentMakePrivateTest(MakePrivateTestMixin, OCLAPITestCase):
    """
    Writes that load a row at request start, while a concurrent write makes it private before they save: the row
    stays private. ConcurrentPublishCheckTest covers an edit that sends an access others can view.
    """
    def setUp(self):
        super().setUp()
        PrivateGatePolicy.refuse = False
        self.org.members.remove(self.user)
        self.org.members.add(self.user, through_defaults={'role_id': ROLE_ADMIN_ID})  # org writes need an admin

    @staticmethod
    def made_private_after(view_class, row, loads='get_object', **changes):
        """`view_class`'s method `loads`, after which a concurrent write makes `row` private, with other `changes`."""
        original = getattr(view_class, loads)

        def load(view, *args, **kwargs):
            obj = original(view, *args, **kwargs)
            type(row).objects.filter(id=row.id).update(public_access=ACCESS_TYPE_NONE, **changes)
            return obj
        return patch.object(view_class, loads, load)

    def assert_kept_private(self, row, response, status=200):
        self.assertEqual(response.status_code, status, getattr(response, 'data', response))
        row.refresh_from_db()
        self.assertEqual(row.public_access, ACCESS_TYPE_NONE)

    def test_an_extras_write_keeps_a_row_made_private_after_it_was_read(self):
        from core.collections.views import CollectionExtraRetrieveUpdateDestroyView
        from core.orgs.views import OrganizationExtraRetrieveUpdateDestroyView
        from core.sources.views import SourceExtraRetrieveUpdateDestroyView
        for row, view_class in (
                (self.source, SourceExtraRetrieveUpdateDestroyView),
                (self.collection, CollectionExtraRetrieveUpdateDestroyView),
                (self.org, OrganizationExtraRetrieveUpdateDestroyView)):
            for method, data, status in (('put', {'k': 'v'}, 200), ('delete', None, 204)):
                type(row).objects.filter(id=row.id).update(public_access=ACCESS_TYPE_VIEW)
                with self.subTest(uri=row.uri, method=method), self.made_private_after(view_class, row):
                    self.assert_kept_private(row, self.request(method, row.uri + 'extras/k/', data), status)
                    self.assertEqual(row.extras.get('k'), 'v' if method == 'put' else None)

    def test_a_logo_upload_keeps_a_row_made_private_while_it_uploads(self):
        user_source = UserSourceFactory(user=self.user)
        for row in (self.source, self.collection, user_source, self.org):
            def upload(*args, _row=row, **kwargs):  # pylint: disable=unused-argument
                type(_row).objects.filter(id=_row.id).update(public_access=ACCESS_TYPE_NONE, text='New text')
                return 'logo/path.png'
            type(row).objects.filter(id=row.id).update(public_access=ACCESS_TYPE_VIEW)
            service = Mock(upload_base64=Mock(side_effect=upload), public_url_for=Mock(return_value='https://logo'))
            with self.subTest(uri=row.uri), patch('core.common.models.get_export_service', return_value=service):
                response = self.request('post', row.uri + 'logo/', {'base64': 'abc'})
                self.assert_kept_private(row, response)
                self.assertEqual((row.logo_path, row.text), ('logo/path.png', 'New text'))
                self.assertEqual(row.updated_by, self.user)

    def test_an_org_write_saves_only_what_it_changes(self):
        from core.orgs.views import (
            OrganizationDetailView, OrganizationExtraRetrieveUpdateDestroyView, OrganizationLogoView,
            OrganizationMemberView, OrganizationOverviewView)
        member = UserProfileFactory()
        others = {'name': 'New name', 'text': 'New text', 'overview': {'b': 2}, 'logo_path': 'new.png',
                  'extras': {'n': 'new'}}
        for method, path, data, view_class, changed in (
                ('put', 'overview/', {'overview': {'c': 3}}, OrganizationOverviewView, {'overview': {'c': 3}}),
                ('patch', 'overview/', {}, OrganizationOverviewView, {}),
                ('delete', 'overview/', None, OrganizationOverviewView, {'overview': {}}),
                ('delete', 'logo/', None, OrganizationLogoView, {'logo_path': None}),
                ('put', '', {'name': 'Renamed'}, OrganizationDetailView, {'name': 'Renamed'}),
                ('put', 'extras/k/', {'k': 'w'}, OrganizationExtraRetrieveUpdateDestroyView, {'extras': {'k': 'w'}}),
                ('delete', 'extras/k/', None, OrganizationExtraRetrieveUpdateDestroyView, {'extras': {}}),
                ('put', f'members/{member.username}/', None, OrganizationMemberView, {}),
                ('delete', f'members/{member.username}/', None, OrganizationMemberView, {})):
            Organization.objects.filter(id=self.org.id).update(
                public_access=ACCESS_TYPE_VIEW, name='Name', text='Text', overview={'a': 1}, logo_path='logo.png',
                extras={'k': 'v'}, updated_by=member)
            loads = 'initial' if view_class is OrganizationMemberView else 'get_object'
            with self.subTest(method=method, path=path), self.made_private_after(
                    view_class, self.org, loads, **others):
                response = self.request(method, self.org.uri + path, data)
                self.assertIn(response.status_code, (200, 204))
                self.assert_kept_private(self.org, response, response.status_code)
                self.assertEqual({field: getattr(self.org, field) for field in others}, {**others, **changed})
                if changed:
                    self.assertEqual(self.org.updated_by, self.user)

    def test_joining_or_leaving_an_org_keeps_what_was_saved_for_the_person_meanwhile(self):
        from core.orgs.views import OrganizationMemberView
        member = UserProfileFactory()
        for method in ('put', 'delete'):
            UserProfile.objects.filter(id=member.id).update(
                public_access=ACCESS_TYPE_VIEW, company='Company', is_active=True)
            with self.subTest(method=method), self.made_private_after(
                    OrganizationMemberView, member, 'initial', company='New company', is_active=False):
                response = self.request(method, f'{self.org.uri}members/{member.username}/')
                self.assert_kept_private(member, response, 204)
                self.assertEqual((member.company, member.is_active), ('New company', False))
                self.assertEqual(self.org.is_member(member), method == 'put')

    def test_an_org_update_that_sends_no_access_keeps_an_org_made_private_after_it_was_read(self):
        from core.orgs.views import OrganizationDetailView
        for data in ({'name': 'Renamed'}, {'name': 'Renamed', 'public_access': 'View'}):  # none, or the one it loaded
            Organization.objects.filter(id=self.org.id).update(public_access=ACCESS_TYPE_VIEW)
            with self.subTest(data=data), self.made_private_after(OrganizationDetailView, self.org):
                self.assert_kept_private(self.org, self.request('put', self.org.uri, data))
                self.assertEqual(self.org.name, 'Renamed')

        # one that sends an access writes it
        self.assertEqual(self.request('put', self.org.uri, {'public_access': 'View'}).status_code, 200)
        self.org.refresh_from_db()
        self.assertEqual(self.org.public_access, ACCESS_TYPE_VIEW)


@override_settings(CAPABILITY_POLICY=PRIVATE_GATE_POLICY)
class ConcurrentPublishCheckTest(MakePrivateTestMixin, OCLAPITestCase):
    """A REST edit that sends an access others can view, while a concurrent write changes the row's access."""
    def setUp(self):
        super().setUp()
        PrivateGatePolicy.refused_action = WRITE_ACTION_PUBLISH

    def repos(self):
        """Each HEAD and its released version v1."""
        repos = ((self.source, OrganizationSourceFactory), (self.collection, OrganizationCollectionFactory))
        for repo, factory in repos:
            yield repo, factory(organization=self.org, mnemonic=repo.mnemonic, version='v1', released=True)

    def test_an_edit_resending_the_access_it_loaded_keeps_a_concurrent_make_private(self):
        """As a form does: the request read the row as public and sends View back, so it doesn't change the access."""
        for repo, version in self.repos():
            model = type(repo)
            for row in (repo, version):
                model.objects.filter(id__in=(repo.id, version.id)).update(public_access=ACCESS_TYPE_VIEW)
                self.take_calls()
                with self.subTest(uri=row.uri), patch.object(
                        model, 'persist_changes', UpdateToPrivateTest.made_private_first(model, 'persist_changes')):
                    response = self.request('patch', row.uri, {'name': 'Renamed', 'public_access': 'View'})

                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertEqual([call[2] for call in self.take_calls()], [WRITE_ACTION_EDIT])
                    row.refresh_from_db()
                    self.assertEqual((row.public_access, row.name), (ACCESS_TYPE_NONE, 'Renamed'))

    def test_publishing_a_version_its_head_was_published_under_meanwhile_is_asked(self):
        """
        Under a private HEAD, making a version View publishes nothing, so the request's check asks about an edit. Its
        save is asked about publishing once the HEAD it reads, under the lock, is public.
        """
        for repo, version in self.repos():
            model = type(repo)
            model.objects.filter(id__in=(repo.id, version.id)).update(public_access=ACCESS_TYPE_NONE)
            self.take_calls()
            original = model.persist_changes

            def head_published_first(obj, *args, _model=model, _original=original, _repo=repo, **kwargs):
                _model.objects.filter(id=_repo.id).update(public_access=ACCESS_TYPE_VIEW)
                return _original(obj, *args, **kwargs)
            with self.subTest(uri=version.uri), patch.object(model, 'persist_changes', head_published_first):
                response = self.request('patch', version.uri, {'name': 'Renamed', 'public_access': 'View'})

                self.assertEqual(response.status_code, 403, response.data)
                self.assertEqual(response.json(), PrivateGatePolicy.body)
                self.assertEqual([(call[2], call[1].id) for call in self.take_calls()],
                                 [(WRITE_ACTION_EDIT, version.id), (WRITE_ACTION_PUBLISH, version.id)])
                version.refresh_from_db()
                self.assertEqual(version.public_access, ACCESS_TYPE_NONE)
                self.assertNotEqual(version.name, 'Renamed')

    def test_publishing_is_asked_once(self):
        """A private HEAD, or a version under a public HEAD: the request's own check asks, so its save doesn't."""
        PrivateGatePolicy.refuse = False
        for repo, version in self.repos():
            model = type(repo)
            for row in (repo, version):
                model.objects.filter(id__in=(repo.id, version.id)).update(public_access=ACCESS_TYPE_VIEW)
                model.objects.filter(id=row.id).update(public_access=ACCESS_TYPE_NONE)
                self.take_calls()
                with self.subTest(uri=row.uri):
                    response = self.request('patch', row.uri, {'name': 'Renamed', 'public_access': 'View'})

                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertEqual([call[2] for call in self.take_calls()], [WRITE_ACTION_PUBLISH])
                    row.refresh_from_db()
                    self.assertEqual(row.public_access, ACCESS_TYPE_VIEW)

    def test_an_edit_sending_view_to_a_row_still_public_is_not_asked_to_publish(self):
        for repo in (self.source, self.collection):
            with self.subTest(uri=repo.uri):
                response = self.request('patch', repo.uri, {'name': 'Renamed', 'public_access': 'View'})

                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual([call[2] for call in self.take_calls()], [WRITE_ACTION_EDIT])


class SearchIndexOnCommitTest(OCLAPITestCase):
    @patch('core.common.models.handle_save')
    def test_a_save_queues_its_search_index_once_its_transaction_commits(self, handle_save_task):
        """A save inside a transaction, such as a FHIR update's locked one, is indexed as committed, not as it was."""
        source = OrganizationSourceFactory()
        with override_settings(TEST_MODE=False, ES_SYNC=True), self.captureOnCommitCallbacks(execute=True):
            CelerySignalProcessor.handle_save(None, Source, source)
            handle_save_task.apply_async.assert_not_called()

        handle_save_task.apply_async.assert_called_once_with(
            (source.app_name, source.model_name, source.id), queue='indexing', permanent=False)

    @patch('core.common.models.handle_save')
    def test_a_failed_index_enqueue_doesn_t_stop_the_transaction_s_other_callbacks(self, handle_save_task):
        """Such as the seed task of a version created in the same transaction."""
        handle_save_task.apply_async.side_effect = ConnectionError('broker down')
        source = OrganizationSourceFactory()
        after = Mock()
        with override_settings(TEST_MODE=False, ES_SYNC=True), self.assertLogs('django.test', 'ERROR'):
            with self.captureOnCommitCallbacks(execute=True):
                CelerySignalProcessor.handle_save(None, Source, source)
                transaction.on_commit(after)

        handle_save_task.apply_async.assert_called_once()
        after.assert_called_once_with()


class IndexEnqueueUnderAutocommitTest(OCLAPITransactionTestCase):
    @patch('core.common.models.handle_save')
    def test_a_failed_index_enqueue_under_autocommit_reaches_the_write(self, handle_save_task):
        """With no transaction the enqueue runs at once, and isn't robust: the write gets the broker's error."""
        handle_save_task.apply_async.side_effect = ConnectionError('broker down')
        source = OrganizationSourceFactory()
        self.assertFalse(transaction.get_connection().in_atomic_block)

        with override_settings(TEST_MODE=False, ES_SYNC=True), self.assertRaises(ConnectionError):
            CelerySignalProcessor.handle_save(None, Source, source)

        handle_save_task.apply_async.assert_called_once()


class RestEditIndexEnqueueTest(MakePrivateTestMixin, OCLAPITransactionTestCase):
    @patch('core.common.models.handle_save')
    def test_a_failed_index_enqueue_reaches_a_rest_edit_that_sends_no_access(self, handle_save_task):
        """The broker's error reaches the edit rather than being only logged."""
        handle_save_task.apply_async.side_effect = ConnectionError('broker down')

        for repo in (self.source, self.collection):
            with self.subTest(uri=repo.uri), override_settings(TEST_MODE=False, ES_SYNC=True):
                with self.assertRaises(ConnectionError):
                    self.request('patch', repo.uri, {'name': 'Renamed'})


class RestEditOfBlankAccessIndexEnqueueTest(MakePrivateTestMixin, OCLAPITransactionTestCase):
    @patch('core.common.models.handle_save')
    def test_a_failed_index_enqueue_reaches_a_rest_edit_of_a_row_stored_blank(self, handle_save_task):
        """That edit saves the row under a lock, in a transaction: the broker's error still reaches it."""
        handle_save_task.apply_async.side_effect = ConnectionError('broker down')

        for repo in (self.source, self.collection):
            type(repo).objects.filter(id=repo.id).update(public_access='')
            with self.subTest(uri=repo.uri), override_settings(TEST_MODE=False, ES_SYNC=True):
                with self.assertRaises(ConnectionError):
                    self.request('patch', repo.uri, {'name': 'Renamed'})
            repo.refresh_from_db()
            self.assertEqual(repo.public_access, ACCESS_TYPE_NONE)


@override_settings(CAPABILITY_POLICY=PRIVATE_GATE_POLICY)
class ImportPrivateRepositoryTest(MakePrivateTestMixin, OCLAPITestCase):
    def setUp(self):
        super().setUp()
        for task in ('index_concepts_mapped_codes', 'batch_index_resources'):
            patcher = patch(f'core.importers.models.{task}', Mock(__name__=task))
            patcher.start()
            self.addCleanup(patcher.stop)

    def line(self, resource_type, mnemonic, **kwargs):
        return {
            'type': resource_type, 'id': mnemonic, 'name': mnemonic, 'owner': self.org.mnemonic,
            'owner_type': 'Organization', **kwargs
        }

    def test_a_private_repository_line_is_denied_with_the_body_and_the_rest_imports(self):
        importer = BulkImportInline(
            '\n'.join(json.dumps(line) for line in [
                self.line('Source', 'private-source', public_access='None'),
                self.line('Collection', 'private-collection', public_access='None'),
                self.line('Source', 'public-source'),
            ]),
            self.user.username, True)
        importer.run()

        self.assertEqual([item['id'] for item in importer.created], ['public-source'])
        self.assertEqual([item['errors'] for item in importer.permission_denied], [PrivateGatePolicy.body] * 2)
        self.assertEqual(importer.failed, [])
        self.assertFalse(Source.objects.filter(mnemonic='private-source').exists())
        self.assertFalse(Collection.objects.filter(mnemonic='private-collection').exists())
        self.assertEqual(
            [(call[1].mnemonic, call[2]) for call in self.take_calls()],
            [('private-source', WRITE_ACTION_MAKE_PRIVATE), ('private-collection', WRITE_ACTION_MAKE_PRIVATE)])

    def test_a_blank_access_line_is_stored_as_private(self):
        """An import passes public_access to the model, which allows a blank: it's stored as None, and asked."""
        PrivateGatePolicy.refuse = False
        self.assertNotIn('blank-source', self.anonymous_list_ids('sources'))
        importer = BulkImportInline(
            json.dumps(self.line('Source', 'blank-source', public_access='')), self.user.username, True)
        importer.run()

        self.assertEqual([item['id'] for item in importer.created], ['blank-source'])
        self.assertEqual(Source.objects.get(mnemonic='blank-source', version='HEAD').public_access, ACCESS_TYPE_NONE)
        self.assertEqual([call[2] for call in self.take_calls()], [WRITE_ACTION_MAKE_PRIVATE])
        self.assertNotIn('blank-source', self.anonymous_list_ids('sources'))

    def test_a_private_repository_in_a_package_is_refused_with_the_body(self):
        result = ResourceImporter().import_resource(
            self.line('Source', 'packaged', public_access='None'), self.user.username, 'Organization',
            self.org.mnemonic)

        self.assertIsInstance(result, WriteRefused)
        self.assertEqual(result.detail, PrivateGatePolicy.body)
        self.assertFalse(Source.objects.filter(mnemonic='packaged').exists())
