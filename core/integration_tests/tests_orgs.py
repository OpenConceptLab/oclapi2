import base64
import threading
import time

from django.db import DEFAULT_DB_ALIAS, OperationalError, connection, connections
from django.test import override_settings, tag
from mock import patch
from mock.mock import Mock, ANY
from psycopg2.errorcodes import LOCK_NOT_AVAILABLE
from rest_framework.exceptions import ErrorDetail
from rest_framework.test import APIClient

from core.capabilities.exceptions import UsageRefused
from core.capabilities.policy import GroupLimitPolicy
from core.collections.documents import CollectionDocument
from core.collections.tests.factories import OrganizationCollectionFactory, UserCollectionFactory
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW, RETIRED_ACCESS_TYPE_EDIT, ROLE_ADMIN, \
    ROLE_MEMBER
from core.common.tests import OCLAPITestCase, OCLAPITransactionTestCase
from core.common.utils import get_export_service
from core.events.models import Event
from core.collections.models import Collection
from core.map_projects.models import MapProject
from core.orgs.constants import BANNER_INVALID, BANNER_TOO_LARGE
from core.orgs.models import Organization
from core.orgs.tests.factories import OrganizationFactory
from core.sources.documents import SourceDocument
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory


class OrganizationListViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.superuser = UserProfile.objects.get(is_superuser=True)
        self.user = UserProfileFactory(username='user')
        self.org_private = OrganizationFactory(mnemonic='private-org', public_access=ACCESS_TYPE_NONE)
        self.org_public_view = OrganizationFactory(mnemonic='public-view-org', public_access=ACCESS_TYPE_VIEW)
        self.org_public_edit = OrganizationFactory(mnemonic='public-edit-org', public_access=RETIRED_ACCESS_TYPE_EDIT)
        self.user_org_public = OrganizationFactory(mnemonic='user-public-view-org', public_access=ACCESS_TYPE_VIEW)
        self.user_org_private = OrganizationFactory(mnemonic='user-private-org', public_access=ACCESS_TYPE_NONE)
        self.user.organizations.set([self.user_org_private, self.user_org_public])
        self.token = self.user.get_token()

    def test_get_200_anonymous_user(self):
        response = self.client.get('/orgs/', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 4)
        self.assertEqual(
            [org['id'] for org in response.data],
            ['user-public-view-org', 'public-edit-org', 'public-view-org', 'OCL']
        )

    def test_get_200_auth_user(self):
        response = self.client.get(
            '/orgs/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 5)
        self.assertEqual(
            [org['id'] for org in response.data],
            ['user-private-org', 'user-public-view-org', 'public-edit-org', 'public-view-org', 'OCL']
        )

        random_user = UserProfileFactory()
        response = self.client.get(
            '/orgs/?verbose=true',
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 4)
        self.assertEqual(
            [org['id'] for org in response.data],
            ['user-public-view-org', 'public-edit-org', 'public-view-org', 'OCL']
        )

        response = self.client.get(
            '/user/orgs/?verbose=true',
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

    def test_get_200_superuser(self):
        response = self.client.get(
            '/orgs/',
            HTTP_AUTHORIZATION='Token ' + self.superuser.get_token(),
            format='json'
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 6)
        self.assertEqual(
            sorted([org['id'] for org in response.data]),
            sorted([
                'user-private-org', 'user-public-view-org', 'public-edit-org', 'public-view-org', 'private-org', 'OCL'
            ])
        )

    def test_get_200_staff_user(self):
        staff_user = UserProfileFactory(is_staff=True)

        response = self.client.get(
            '/orgs/',
            HTTP_AUTHORIZATION='Token ' + staff_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 6)
        self.assertEqual(
            [org['id'] for org in response.data],
            ['user-private-org', 'user-public-view-org', 'public-edit-org', 'public-view-org', 'private-org', 'OCL']
        )

    def test_get_200_with_no_members(self):
        org1 = OrganizationFactory(mnemonic='org-1')
        org2 = OrganizationFactory(mnemonic='org-2')
        org1.members.set([])
        org2.members.set([])
        org3 = OrganizationFactory(mnemonic='org-3')
        self.user.organizations.add(org3)

        response = self.client.get(
            '/orgs/?noMembers=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        found_mnemonics = [org['id'] for org in response.data]
        for mnemonic in ['org-1', 'org-2']:
            self.assertTrue(mnemonic in found_mnemonics)
        for mnemonic in ['org-3']:
            self.assertFalse(mnemonic in found_mnemonics)

    def test_post_201(self):
        response = self.client.post(
            '/orgs/',
            {'id': 'test-org-1', 'name': 'Test Org 1'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['id'], 'test-org-1')
        self.assertEqual(response.data['name'], 'Test Org 1')
        self.assertIsNotNone(response.data['uuid'])
        self.assertTrue(self.user.organizations.filter(mnemonic='test-org-1').exists())

    def test_post_400(self):
        response = self.client.post(
            '/orgs/',
            {'id': 'test-org-1'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'name': [ErrorDetail(string='This field is required.', code='required')]})
        self.assertFalse(self.user.organizations.filter(mnemonic='test-org-1').exists())

        response = self.client.post(
            '/orgs/',
            {
                'id': 'OCL',
                'name': 'another ocl'
            },
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'mnemonic': 'Organization with mnemonic OCL already exists.'})


class OrganizationDetailViewTest(OCLAPITestCase):
    def setUp(self):
        self.org = OrganizationFactory(name='Stark Enterprises')
        self.user = UserProfileFactory()
        self.org.set_member_role(self.user, ROLE_ADMIN)
        self.superuser = UserProfile.objects.get(is_superuser=True)
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get(
            f'/orgs/{self.org.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.org.id))
        self.assertEqual(response.data['id'], self.org.mnemonic)
        self.assertEqual(response.data['name'], 'Stark Enterprises')
        self.assertFalse('overview' in response.data)
        self.assertFalse('client_configs' in response.data)

    def test_get_200_with_overview(self):
        response = self.client.get(
            f'/orgs/{self.org.mnemonic}/?includeOverview=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.org.id))
        self.assertEqual(response.data['id'], self.org.mnemonic)
        self.assertTrue('overview' in response.data)

    def test_get_200_with_configs(self):
        response = self.client.get(
            f'/orgs/{self.org.mnemonic}/?includeClientConfigs=true',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.org.id))
        self.assertEqual(response.data['id'], self.org.mnemonic)
        self.assertTrue('client_configs' in response.data)

    def test_get_404(self):
        response = self.client.get(
            '/orgs/foobar/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_put_200(self):
        response = self.client.put(
            f'/orgs/{self.org.mnemonic}/',
            {'name': 'Wayne Corporation'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['uuid'], str(self.org.id))
        self.assertEqual(response.data['id'], self.org.mnemonic)
        self.assertEqual(response.data['name'], 'Wayne Corporation')

    def test_put_200_by_staff_does_not_add_member(self):
        staff = UserProfileFactory(is_staff=True)
        response = self.client.put(
            f'/orgs/{self.org.mnemonic}/',
            {'name': 'Wayne Corporation'},
            HTTP_AUTHORIZATION='Token ' + staff.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.org.refresh_from_db()
        self.assertEqual(self.org.updated_by, staff)
        self.assertFalse(self.org.is_member(staff))

    def test_put_200_keeps_omitted_text_and_location(self):
        self.org.text = '<p>About Stark</p>'
        self.org.location = 'New York'
        self.org.website = 'https://stark.com'
        self.org.save()

        response = self.client.put(
            f'/orgs/{self.org.mnemonic}/',
            {'name': 'Wayne Corporation'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.org.refresh_from_db()
        self.assertEqual(self.org.name, 'Wayne Corporation')
        self.assertEqual(self.org.text, '<p>About Stark</p>')
        self.assertEqual(self.org.location, 'New York')
        self.assertEqual(self.org.website, 'https://stark.com')

    def test_put_200_clears_text_and_location_when_sent_empty(self):
        self.org.text = '<p>About Stark</p>'
        self.org.location = 'New York'
        self.org.save()

        response = self.client.put(
            f'/orgs/{self.org.mnemonic}/',
            {'text': '', 'location': ''},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.org.refresh_from_db()
        self.assertEqual(self.org.text, '')
        self.assertEqual(self.org.location, '')

    def test_patch_200_keeps_omitted_text_and_location(self):
        self.org.text = '<p>About Stark</p>'
        self.org.location = 'New York'
        self.org.website = 'https://stark.com'
        self.org.save()

        response = self.client.patch(
            f'/orgs/{self.org.mnemonic}/',
            {'name': 'Wayne Corporation'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['name'], 'Wayne Corporation')
        self.org.refresh_from_db()
        self.assertEqual(self.org.name, 'Wayne Corporation')
        self.assertEqual(self.org.text, '<p>About Stark</p>')
        self.assertEqual(self.org.location, 'New York')
        self.assertEqual(self.org.website, 'https://stark.com')

    def test_patch_200_clears_text_and_location_when_sent_empty(self):
        self.org.text = '<p>About Stark</p>'
        self.org.location = 'New York'
        self.org.save()

        response = self.client.patch(
            f'/orgs/{self.org.mnemonic}/',
            {'text': '', 'location': ''},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.org.refresh_from_db()
        self.assertEqual(self.org.text, '')
        self.assertEqual(self.org.location, '')

    def test_patch_403(self):
        stranger = UserProfileFactory()
        response = self.client.patch(
            f'/orgs/{self.org.mnemonic}/',
            {'name': 'Wayne Corporation'},
            HTTP_AUTHORIZATION='Token ' + stranger.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 403)
        self.org.refresh_from_db()
        self.assertEqual(self.org.name, 'Stark Enterprises')

    def test_delete_403(self):
        stranger = UserProfileFactory()
        response = self.client.delete(
            f'/orgs/{self.org.mnemonic}/',
            HTTP_AUTHORIZATION='Token ' + stranger.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 403)

    @patch('core.orgs.views.delete_organization')
    def test_delete_202_by_superuser(self, delete_organization_mock):
        delete_organization_mock.__name__ = 'delete_organization'
        delete_organization_mock.apply_async = Mock(return_value=Mock(task_id='task-id', state='PENDING'))

        response = self.client.delete(
            f'/orgs/{self.org.mnemonic}/?async=true',
            HTTP_AUTHORIZATION='Token ' + self.superuser.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        delete_organization_mock.apply_async.assert_called_once_with((self.org.id, ), task_id=ANY, queue='default')

    @patch('core.orgs.views.delete_organization')
    def test_delete_202_by_owner(self, delete_organization_mock):
        delete_organization_mock.__name__ = 'delete_organization'
        delete_organization_mock.apply_async = Mock(return_value=Mock(task_id='task-id', state='PENDING'))

        response = self.client.delete(
            f'/orgs/{self.org.mnemonic}/?async=true',
            HTTP_AUTHORIZATION='Token ' + self.user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 202)
        delete_organization_mock.apply_async.assert_called_once_with((self.org.id, ), task_id=ANY, queue='default')

    def test_delete_204_inline(self):
        response = self.client.delete(
            f'/orgs/{self.org.mnemonic}/?inline=true',
            HTTP_AUTHORIZATION='Token ' + self.user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(Organization.objects.filter(mnemonic=self.org.mnemonic).exists())

    @patch('core.common.tasks.ERRBIT_LOGGER')
    def test_delete_400_inline_when_the_delete_fails(self, errbit_mock):
        with patch.object(Organization, 'delete', side_effect=OperationalError('boom')):
            response = self.client.delete(
                f'/orgs/{self.org.mnemonic}/?inline=true',
                HTTP_AUTHORIZATION='Token ' + self.user.get_token(),
                format='json'
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'detail': 'Could not delete Organization.'})
        self.assertTrue(Organization.objects.filter(mnemonic=self.org.mnemonic).exists())
        errbit_mock.log.assert_called_once()


class OrganizationUserListViewTest(OCLAPITestCase):
    def test_get_200(self):
        response = self.client.get(
            '/orgs/OCL/members/',
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['username'], 'ocladmin')

    def test_get_verbose_hides_private_fields_from_others(self):
        response = self.client.get('/orgs/OCL/members/?verbose=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[0]['username'], 'ocladmin')
        self.assertNotIn('email', response.data[0])
        self.assertNotIn('is_superuser', response.data[0])

    @patch('core.common.mixins.ListWithHeadersMixin.get_csv')
    def test_get_csv_is_not_exported(self, get_csv_mock):
        response = self.client.get('/orgs/OCL/members/?csv=true', format='json')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[0]['username'], 'ocladmin')
        get_csv_mock.assert_not_called()

    def test_get_404(self):
        response = self.client.get(
            '/orgs/OCL1/members/',
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_get_403(self):
        private_org = OrganizationFactory(public_access=ACCESS_TYPE_NONE)

        response = self.client.get(
            f'/orgs/{private_org.mnemonic}/members/',
            format='json'
        )

        self.assertEqual(response.status_code, 403)


class OrganizationMemberViewTest(OCLAPITestCase):
    def setUp(self):
        self.org = OrganizationFactory(name='Stark Enterprises')
        self.user = UserProfileFactory(organizations=[self.org])
        self.superuser = UserProfile.objects.get(is_superuser=True)
        self.token = self.user.get_token()

    def test_get_204(self):
        response = self.client.get(
            f'/orgs/{self.org.mnemonic}/members/{self.user.username}/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)

    def test_get_403(self):
        random_user = UserProfileFactory()
        response = self.client.get(
            f'/orgs/{self.org.mnemonic}/members/{random_user.username}/',
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 403)

    def test_get_404(self):
        response = self.client.get(
            f'/orgs/foobar/members/{self.user.username}/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_put_200(self):
        self.assertEqual(self.user.organizations.count(), 1)

        new_org = OrganizationFactory()
        response = self.client.put(
            f'/orgs/{new_org.mnemonic}/members/{self.user.username}/',
            HTTP_AUTHORIZATION='Token ' + self.superuser.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.user.organizations.count(), 2)

    def test_put_403(self):
        self.assertEqual(self.user.organizations.count(), 1)

        new_org = OrganizationFactory()
        response = self.client.put(
            f'/orgs/{new_org.mnemonic}/members/{self.user.username}/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.user.organizations.count(), 1)

    def test_put_404(self):
        new_org = OrganizationFactory()
        response = self.client.put(
            f'/orgs/{new_org.mnemonic}/members/foobar/',
            HTTP_AUTHORIZATION='Token ' + self.superuser.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_delete_403(self):
        self.assertEqual(self.user.organizations.count(), 1)
        random_user = UserProfileFactory()
        response = self.client.delete(
            f'/orgs/{self.org.mnemonic}/members/{random_user.username}/',
            HTTP_AUTHORIZATION='Token ' + random_user.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.user.organizations.count(), 1)

    def test_delete_204(self):
        self.assertEqual(self.user.organizations.count(), 1)

        response = self.client.delete(
            f'/orgs/{self.org.mnemonic}/members/{self.user.username}/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.user.organizations.count(), 0)

    def test_delete_204_creator(self):
        creator = UserProfileFactory()
        org = OrganizationFactory(created_by=creator, updated_by=creator)
        other_admin = UserProfileFactory()
        org.set_member_role(other_admin, ROLE_ADMIN)

        response = self.client.delete(
            f'/orgs/{org.mnemonic}/members/{creator.username}/',
            HTTP_AUTHORIZATION='Token ' + other_admin.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(org.is_member(creator))

    def test_delete_204_last_editor(self):
        self.org.updated_by = self.user
        self.org.save()
        admin = UserProfileFactory()
        self.org.set_member_role(admin, ROLE_ADMIN)

        response = self.client.delete(
            f'/orgs/{self.org.mnemonic}/members/{self.user.username}/',
            HTTP_AUTHORIZATION='Token ' + admin.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.assertFalse(self.org.is_member(self.user))

    def test_delete_409_only_member(self):
        creator = UserProfileFactory()
        org = OrganizationFactory(created_by=creator, updated_by=creator)

        response = self.client.delete(
            f'/orgs/{org.mnemonic}/members/{creator.username}/',
            HTTP_AUTHORIZATION='Token ' + creator.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {'detail': 'Cannot remove the only member of an organization.'})
        self.assertTrue(org.is_member(creator))

    def test_delete_409_only_member_by_staff(self):
        creator = UserProfileFactory()
        org = OrganizationFactory(created_by=creator, updated_by=creator)
        staff = UserProfileFactory(is_staff=True)

        response = self.client.delete(
            f'/orgs/{org.mnemonic}/members/{creator.username}/',
            HTTP_AUTHORIZATION='Token ' + staff.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 409)
        self.assertTrue(org.is_member(creator))

    def test_delete_404(self):
        response = self.client.delete(
            f'/orgs/{self.org.mnemonic}/members/foobar/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)



class OrganizationMemberRemovalConcurrencyTest(OCLAPITransactionTestCase):
    """Runs two removals at once, on separate connections, to check that every org keeps a member."""

    def test_two_members_leaving_at_once_leave_one_member(self):
        alice = UserProfileFactory(username='alice')
        bob = UserProfileFactory(username='bob')
        org = OrganizationFactory(mnemonic='race-org', created_by=alice, updated_by=alice)
        org.set_member_role(bob, ROLE_ADMIN)
        tokens = {'alice': alice.get_token(), 'bob': bob.get_token()}
        is_only_member = Organization.is_only_member

        def slow_is_only_member(organization, user_profile):
            result = is_only_member(organization, user_profile)
            time.sleep(0.5)  # widens the gap between the check and the removal
            return result

        barrier = threading.Barrier(2)
        statuses = {}

        def leave(actor):
            try:
                client = APIClient()
                barrier.wait()
                response = client.delete(
                    f'/orgs/race-org/members/{actor}/', HTTP_AUTHORIZATION='Token ' + tokens[actor])
                statuses[actor] = response.status_code
            finally:
                connection.close()

        with patch.object(Organization, 'is_only_member', slow_is_only_member):
            threads = [
                threading.Thread(target=leave, args=('alice', )),
                threading.Thread(target=leave, args=('bob', )),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(sorted(statuses.values()), [204, 409])
        self.assertEqual(org.members.count(), 1)


class OrganizationMemberRepositoryAccessTest(OCLAPITestCase):
    """A plain member keeps everything they have on the org's repositories, private ones included."""
    def setUp(self):
        super().setUp()
        self.org = OrganizationFactory(mnemonic='stark', public_access=ACCESS_TYPE_NONE)
        self.member = UserProfileFactory(organizations=[self.org])
        self.source = OrganizationSourceFactory(
            organization=self.org, mnemonic='private-source', public_access=ACCESS_TYPE_NONE)
        self.auth = {'HTTP_AUTHORIZATION': 'Token ' + self.member.get_token()}

    def test_views_the_private_org_and_its_private_repository(self):
        self.assertEqual(self.client.get('/orgs/stark/', **self.auth).status_code, 200)
        self.assertEqual(self.client.get('/orgs/stark/sources/private-source/', **self.auth).status_code, 200)

    def test_creates_a_repository(self):
        response = self.client.post(
            '/orgs/stark/sources/',
            {'id': 'new-source', 'name': 'New', 'short_code': 'new', 'public_access': ACCESS_TYPE_NONE},
            format='json', **self.auth
        )

        self.assertEqual(response.status_code, 201)

    def test_edits_a_private_repository(self):
        collection = OrganizationCollectionFactory(
            organization=self.org, mnemonic='private-collection', public_access=ACCESS_TYPE_NONE)

        for method, url, repo in (
                ('put', '/orgs/stark/sources/private-source/', self.source),
                ('patch', '/orgs/stark/sources/private-source/', self.source),
                ('put', '/orgs/stark/collections/private-collection/', collection),
                ('patch', '/orgs/stark/collections/private-collection/', collection),
        ):
            with self.subTest(method=method, url=url):
                name = f'Renamed by {method}'

                response = getattr(self.client, method)(url, {'name': name}, format='json', **self.auth)

                self.assertEqual(response.status_code, 200)
                repo.refresh_from_db()
                self.assertEqual(repo.name, name)

    def test_manages_exports_of_a_repository(self):
        self.assertTrue(self.member.is_admin_for(self.source))
        self.assertFalse(UserProfileFactory().is_admin_for(self.source))

    def test_is_refused_outside_the_org(self):
        stranger = {'HTTP_AUTHORIZATION': 'Token ' + UserProfileFactory().get_token()}

        self.assertEqual(self.client.get('/orgs/stark/sources/private-source/', **stranger).status_code, 403)


class OrganizationMemberRoleTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.admin = UserProfileFactory()
        self.org = OrganizationFactory(mnemonic='stark', created_by=self.admin, updated_by=self.admin)
        self.member = UserProfileFactory(organizations=[self.org])

    def put(self, target, data=None, actor=None):
        return self.client.put(
            f'/orgs/stark/members/{target.username}/', data, format='json',
            HTTP_AUTHORIZATION='Token ' + (actor or self.admin).get_token())

    def delete(self, target, actor=None):
        return self.client.delete(
            f'/orgs/stark/members/{target.username}/', HTTP_AUTHORIZATION='Token ' + (actor or self.admin).get_token())

    def get_role(self, user):
        return self.org.get_member_role(user)

    def test_put_adds_a_new_member_as_member_by_default(self):
        user = UserProfileFactory()

        response = self.put(user)

        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.get_role(user), ROLE_MEMBER)
        self.assertEqual(Event.objects.filter(event_type=Event.JOINED, object_url=user.uri).count(), 1)

    def test_put_adds_a_new_member_as_admin(self):
        user = UserProfileFactory()

        self.assertEqual(self.put(user, {'role': ROLE_ADMIN}).status_code, 204)
        self.assertEqual(self.get_role(user), ROLE_ADMIN)

    def test_put_without_a_role_keeps_an_existing_admin_as_admin(self):
        self.org.set_member_role(self.member, ROLE_ADMIN)

        self.assertEqual(self.put(self.member).status_code, 204)
        self.assertEqual(self.get_role(self.member), ROLE_ADMIN)

    def test_put_on_an_existing_member_records_no_second_joined_event(self):
        self.assertEqual(self.put(self.member, {'role': ROLE_ADMIN}).status_code, 204)
        self.assertEqual(self.put(self.member).status_code, 204)

        self.assertFalse(Event.objects.filter(event_type=Event.JOINED, object_url=self.member.uri).exists())

    def test_put_promotes_and_demotes(self):
        self.assertEqual(self.put(self.member, {'role': ROLE_ADMIN}).status_code, 204)
        self.assertEqual(self.get_role(self.member), ROLE_ADMIN)

        self.assertEqual(self.put(self.member, {'role': ROLE_MEMBER}).status_code, 204)
        self.assertEqual(self.get_role(self.member), ROLE_MEMBER)

    def test_put_400_for_a_role_that_does_not_exist(self):
        user = UserProfileFactory()
        for role in ('owner', '', 1, ['admin'], {'name': 'admin'}):
            with self.subTest(role=role):
                response = self.put(user, {'role': role})

                self.assertEqual(response.status_code, 400)
                self.assertEqual(list(response.data), ['role'])
                self.assertFalse(self.org.is_member(user))

    def test_put_403_for_a_member(self):
        user = UserProfileFactory()

        self.assertEqual(self.put(user, actor=self.member).status_code, 403)
        self.assertFalse(self.org.is_member(user))

    def test_put_403_for_a_member_promoting_themselves(self):
        self.assertEqual(self.put(self.member, {'role': ROLE_ADMIN}, actor=self.member).status_code, 403)
        self.assertEqual(self.get_role(self.member), ROLE_MEMBER)

    def test_put_by_staff_who_is_not_a_member(self):
        staff = UserProfileFactory(is_staff=True)

        self.assertEqual(self.put(self.member, {'role': ROLE_ADMIN}, actor=staff).status_code, 204)
        self.assertEqual(self.get_role(self.member), ROLE_ADMIN)
        self.assertFalse(self.org.is_member(staff))

    def test_put_409_demoting_the_last_admin(self):
        for actor in (self.admin, UserProfileFactory(is_staff=True)):
            with self.subTest(actor=actor.username):
                response = self.put(self.admin, {'role': ROLE_MEMBER}, actor=actor)

                self.assertEqual(response.status_code, 409)
                self.assertEqual(
                    response.data, {'detail': 'Cannot remove or demote the last admin of an organization.'})
                self.assertEqual(self.get_role(self.admin), ROLE_ADMIN)

    def test_put_409_demoting_the_last_active_admin(self):
        deactivated = UserProfileFactory(organizations=[self.org], is_active=False)
        self.org.set_member_role(deactivated, ROLE_ADMIN)

        self.assertEqual(self.put(self.admin, {'role': ROLE_MEMBER}).status_code, 409)

    def test_delete_403_for_a_member_removing_someone_else(self):
        other = UserProfileFactory(organizations=[self.org])

        self.assertEqual(self.delete(other, actor=self.member).status_code, 403)
        self.assertEqual(self.delete(self.admin, actor=self.member).status_code, 403)
        self.assertTrue(self.org.is_member(other))
        self.assertTrue(self.org.is_member(self.admin))

    def test_delete_409_for_the_last_admin(self):
        for actor in (self.admin, UserProfileFactory(is_staff=True)):
            with self.subTest(actor=actor.username):
                response = self.delete(self.admin, actor=actor)

                self.assertEqual(response.status_code, 409)
                self.assertEqual(
                    response.data, {'detail': 'Cannot remove or demote the last admin of an organization.'})
                self.assertTrue(self.org.is_member(self.admin))

    def test_delete_removes_a_deactivated_admin(self):
        deactivated = UserProfileFactory(organizations=[self.org], is_active=False)
        self.org.set_member_role(deactivated, ROLE_ADMIN)

        self.assertEqual(self.delete(deactivated).status_code, 204)
        self.assertFalse(self.org.is_member(deactivated))

class OrganizationMemberRoleReadTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.admin = UserProfileFactory(username='the-admin')
        self.org = OrganizationFactory(mnemonic='stark', created_by=self.admin, updated_by=self.admin)
        self.member = UserProfileFactory(username='the-member', organizations=[self.org])

    def test_members_list_has_each_role_in_every_shape(self):
        for params in ('', '?verbose=true', '?summary=true'):
            with self.subTest(params=params):
                response = self.client.get(f'/orgs/stark/members/{params}')

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    {row['username']: row['role'] for row in response.data},
                    {'the-admin': 'admin', 'the-member': 'member'}
                )

    def test_role_is_from_this_org_not_another(self):
        other = OrganizationFactory(mnemonic='other', created_by=self.member, updated_by=self.member)
        other.members.add(self.admin)

        response = self.client.get('/orgs/other/members/')

        self.assertEqual({row['username']: row['role'] for row in response.data},
                         {'the-admin': 'member', 'the-member': 'admin'})

    def test_user_lists_outside_an_org_have_no_role(self):
        response = self.client.get(
            '/users/', HTTP_AUTHORIZATION='Token ' + self.admin.get_token())

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data)
        self.assertFalse(any('role' in row for row in response.data))

    def test_org_detail_has_the_role_of_the_requester(self):
        for user, expected in (
                (self.admin, 'admin'),
                (self.member, 'member'),
                (UserProfileFactory(), None),
                (UserProfileFactory(is_staff=True), None),
        ):
            with self.subTest(user=user.username):
                response = self.client.get('/orgs/stark/', HTTP_AUTHORIZATION='Token ' + user.get_token())

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data['user_role'], expected)

    def test_org_detail_has_no_role_for_anonymous(self):
        response = self.client.get('/orgs/stark/')

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('user_role', response.data)

    def test_creating_an_org_makes_the_creator_its_admin(self):
        user = UserProfileFactory()

        response = self.client.post(
            '/orgs/', {'id': 'new-org', 'name': 'New'}, format='json',
            HTTP_AUTHORIZATION='Token ' + user.get_token())

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['user_role'], 'admin')
        self.assertTrue(Organization.objects.get(mnemonic='new-org').is_admin(user))


class OrganizationDemotedAdminConcurrencyTest(OCLAPITransactionTestCase):
    """A request that was waiting for the org's lock uses the rights its sender has once it gets the lock."""

    def test_an_admin_being_demoted_cannot_promote_themselves_back(self):
        alice = UserProfileFactory(username='alice')
        bob = UserProfileFactory(username='bob')
        org = OrganizationFactory(mnemonic='race-org', created_by=alice, updated_by=alice)
        org.set_member_role(bob, ROLE_ADMIN)
        tokens = {'alice': alice.get_token(), 'bob': bob.get_token()}
        is_last_admin = Organization.is_last_admin
        alice_holds_the_lock = threading.Event()

        def slow_is_last_admin(organization, user_profile):
            result = is_last_admin(organization, user_profile)
            alice_holds_the_lock.set()
            time.sleep(1)  # bob's request starts and waits for the lock
            return result

        statuses = {}

        def send(actor, role):
            try:
                response = APIClient().put(
                    '/orgs/race-org/members/bob/', {'role': role}, format='json',
                    HTTP_AUTHORIZATION='Token ' + tokens[actor])
                statuses[actor] = response.status_code
            finally:
                connection.close()

        def promote_once_alice_holds_the_lock():
            alice_holds_the_lock.wait(timeout=5)
            send('bob', ROLE_ADMIN)

        with patch.object(Organization, 'is_last_admin', slow_is_last_admin):
            threads = [
                threading.Thread(target=send, args=('alice', ROLE_MEMBER)),
                threading.Thread(target=promote_once_alice_holds_the_lock),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(statuses, {'alice': 204, 'bob': 403})
        self.assertEqual(org.get_member_role(bob), ROLE_MEMBER)


class OrganizationExtrasViewTest(OCLAPITestCase):
    def test_get_200(self):
        org = OrganizationFactory(extras={})
        user = UserProfileFactory(organizations=[org])
        token = user.get_token()

        response = self.client.get(
            org.uri + 'extras/',
            HTTP_AUTHORIZATION='Token ' + token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {})

        org = OrganizationFactory(extras={'foo': 'bar'})

        response = self.client.get(
            org.uri + 'extras/',
            HTTP_AUTHORIZATION='Token ' + token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'bar'})


class OrganizationExtraRetrieveUpdateDestroyViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.extras = {'foo': 'bar', 'tao': 'ching'}
        self.organization = OrganizationFactory(extras=self.extras)
        self.user = UserProfileFactory()
        self.organization.set_member_role(self.user, ROLE_ADMIN)
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get(
            self.organization.uri + 'extras/foo/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'bar'})

    def test_get_404(self):
        response = self.client.get(
            self.organization.uri + 'extras/bar/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

        response = self.client.get(
            '/orgs/org-foo/extras/bar/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)

    def test_put_200(self):
        response = self.client.put(
            self.organization.uri + 'extras/foo/',
            {'foo': 'foobar'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {'foo': 'foobar'})
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.extras, {'foo': 'foobar', 'tao': 'ching'})

    def test_put_400(self):
        response = self.client.put(
            self.organization.uri + 'extras/foo/',
            {'tao': 'te-ching'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, ['Must specify foo param in body.'])

    def test_delete(self):
        response = self.client.delete(
            self.organization.uri + 'extras/foo/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.extras, {'tao': 'ching'})

        response = self.client.delete(
            self.organization.uri + 'extras/foo/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 404)
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.extras, {'tao': 'ching'})


class OrganizationLogoViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.organization = OrganizationFactory(mnemonic='org-1')
        self.user = UserProfileFactory()
        self.organization.set_member_role(self.user, ROLE_ADMIN)
        self.token = self.user.get_token()

    @patch('core.services.storages.cloud.aws.S3.upload_base64')
    def test_post_200(self, upload_base64_mock):
        upload_base64_mock.return_value = 'orgs/org-1/logo.png'
        self.assertIsNone(self.organization.logo_url)
        self.assertIsNone(self.organization.logo_path)

        response = self.client.post(
            self.organization.uri + 'logo/',
            {'base64': 'base64-data'},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        expected_logo_url = 'http://oclapi2-dev.s3.amazonaws.com/orgs/org-1/logo.png'
        self.assertEqual(response.data['logo_url'].replace('https://', 'http://'), expected_logo_url)
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.logo_url.replace('https://', 'http://'), expected_logo_url)
        self.assertEqual(self.organization.logo_path, 'orgs/org-1/logo.png')
        self.assertEqual(self.organization.updated_by, self.user)
        upload_base64_mock.assert_called_once_with('base64-data', 'orgs/org-1/logo.png', False, True)

    def delete(self):
        return self.client.delete(self.organization.uri + 'logo/', HTTP_AUTHORIZATION='Token ' + self.token)

    def set_logo_path(self, logo_path):
        self.organization.logo_path = logo_path
        self.organization.save()

    @patch('core.services.storages.cloud.aws.S3.remove')
    def test_delete_204_removes_file(self, remove_mock):
        self.set_logo_path('orgs/org-1/logo.png')

        self.assertEqual(self.delete().status_code, 204)

        self.organization.refresh_from_db()
        self.assertIsNone(self.organization.logo_path)
        self.assertEqual(self.organization.updated_by, self.user)
        remove_mock.assert_called_once_with('orgs/org-1/logo.png')

    @patch('core.services.storages.cloud.aws.S3.remove')
    def test_delete_204_keeps_file_not_at_logo_key(self, remove_mock):
        for logo_path in [
                'orgs/org-10/logo.png', 'users/someone/logo.png', 'orgs/org-1/banner/0123abcd.png',
                'orgs/org-1/sources/source1/logo.png', 'orgs/org-1/other.png',
        ]:
            self.set_logo_path(logo_path)

            self.assertEqual(self.delete().status_code, 204)

            self.organization.refresh_from_db()
            self.assertIsNone(self.organization.logo_path)
        remove_mock.assert_not_called()

    @patch('core.services.storages.cloud.aws.S3.remove')
    def test_delete_204_without_logo(self, remove_mock):
        self.assertEqual(self.delete().status_code, 204)

        self.organization.refresh_from_db()
        self.assertIsNone(self.organization.logo_path)
        remove_mock.assert_not_called()

    @patch('core.services.storages.cloud.aws.S3.remove', side_effect=Exception('storage is down'))
    def test_delete_204_when_file_cannot_be_deleted(self, remove_mock):
        self.set_logo_path('orgs/org-1/logo.png')

        self.assertEqual(self.delete().status_code, 204)

        self.organization.refresh_from_db()
        self.assertIsNone(self.organization.logo_path)
        remove_mock.assert_called_once_with('orgs/org-1/logo.png')



class OrganizationLogoConcurrencyTest(OCLAPITransactionTestCase):
    """A logo upload that overlaps a logo delete waits for it, so the delete can't remove the new file."""

    def test_upload_during_delete_keeps_the_new_logo(self):
        admin = UserProfileFactory(username='admin')
        org = OrganizationFactory(mnemonic='logo-org', created_by=admin, updated_by=admin)
        org.set_member_role(admin, ROLE_ADMIN)
        org.logo_path = 'orgs/logo-org/logo.png'
        org.save()
        token = admin.get_token()
        delete_is_removing = threading.Event()
        calls = []

        def remove(key):
            calls.append(('remove', key))
            delete_is_removing.set()
            time.sleep(1)  # the upload starts and waits for the lock
            calls.append(('removed', key))

        def upload_base64(data, name, *args):  # pylint: disable=unused-argument
            calls.append(('upload', name))
            return name

        statuses = {}

        def send(method, data=None):
            try:
                statuses[method] = getattr(APIClient(), method)(
                    '/orgs/logo-org/logo/', data, format='json', HTTP_AUTHORIZATION='Token ' + token).status_code
            finally:
                connection.close()

        def upload_once_delete_is_removing():
            delete_is_removing.wait(timeout=5)
            send('post', {'base64': 'base64-data'})

        with patch('core.services.storages.cloud.aws.S3.remove', side_effect=remove), \
                patch('core.services.storages.cloud.aws.S3.upload_base64', side_effect=upload_base64):
            threads = [threading.Thread(target=send, args=('delete', )),
                       threading.Thread(target=upload_once_delete_is_removing)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(statuses, {'delete': 204, 'post': 200})
        self.assertEqual(calls, [
            ('remove', 'orgs/logo-org/logo.png'),
            ('removed', 'orgs/logo-org/logo.png'),
            ('upload', 'orgs/logo-org/logo.png'),
        ])
        org.refresh_from_db()
        self.assertEqual(org.logo_path, 'orgs/logo-org/logo.png')

def to_data_url(content, data_type='image/png'):
    return f'data:{data_type};base64,{base64.b64encode(content).decode()}'


class OrganizationBannerViewTest(OCLAPITestCase):
    PNG = b'\x89PNG\r\n\x1a\n'
    IMAGE = to_data_url(PNG)
    FILE = 'a' * 32 + '.png'

    def setUp(self):
        super().setUp()
        self.organization = OrganizationFactory(
            mnemonic='org-1', overview={'background': {'color': '#fff'}, 'foo': 'bar'}, text='About')
        self.user = UserProfileFactory()
        self.organization.set_member_role(self.user, ROLE_ADMIN)
        self.token = self.user.get_token()

    def post(self, payload, token=None):
        headers = {'HTTP_AUTHORIZATION': 'Token ' + (token or self.token)} if token != '' else {}
        return self.client.post(self.organization.uri + 'banner/', payload, format='json', **headers)

    @patch('core.services.storages.cloud.aws.S3.upload_base64', side_effect=lambda data, name, *_: name)
    def test_post_200(self, upload_base64_mock):
        response = self.post({'base64': self.IMAGE})

        self.assertEqual(response.status_code, 200)
        upload_base64_mock.assert_called_once_with(self.IMAGE, ANY, False, True)
        key = upload_base64_mock.call_args[0][1]
        self.assertRegex(key, r'^orgs/org-1/banner/[0-9a-f]{32}\.png$')
        self.organization.refresh_from_db()
        self.assertEqual(response.data['overview'], self.organization.overview)
        self.assertEqual(self.organization.overview, {
            'background': {'color': '#fff', 'image': get_export_service().public_url_for(key)}, 'foo': 'bar'})
        self.assertEqual(self.organization.text, 'About')
        self.assertEqual(self.organization.updated_by, self.user)

    @patch('core.services.storages.cloud.aws.S3.remove')
    @patch('core.services.storages.cloud.aws.S3.upload_base64', side_effect=lambda data, name, *_: name)
    def test_post_200_gives_each_upload_a_new_name_and_deletes_the_replaced_file(self, upload_mock, remove_mock):
        self.assertEqual(self.post({'base64': self.IMAGE, 'name': 'banner.png'}).status_code, 200)
        remove_mock.assert_not_called()
        self.assertEqual(self.post({'base64': self.IMAGE, 'name': 'banner.png'}).status_code, 200)

        first, second = [call[0][1] for call in upload_mock.call_args_list]
        self.assertNotEqual(first, second)
        remove_mock.assert_called_once_with(first)
        self.organization.refresh_from_db()
        self.assertTrue(self.organization.overview['background']['image'].endswith(second))

    @patch('core.services.storages.cloud.aws.S3.remove')
    @patch('core.services.storages.cloud.aws.S3.upload_base64', side_effect=lambda data, name, *_: name)
    def test_post_200_deletes_no_file_the_organization_did_not_upload(self, _, remove_mock):
        service = get_export_service()
        for previous in (
                f'https://example.com/orgs/org-1/banner/{self.FILE}', ['not-an-address'],
                service.public_url_for(f'orgs/org-2/banner/{self.FILE}'),
                service.public_url_for(f'orgs/org-1/banner/../../org-2/banner/{self.FILE}'),
                service.public_url_for('orgs/org-1/banner/../logo.png'),
                service.public_url_for(f'orgs/org-1/banner/{self.FILE}\n')):
            with self.subTest(previous=previous):
                self.organization.set_banner_image(previous)
                self.assertEqual(self.post({'base64': self.IMAGE}).status_code, 200)

        remove_mock.assert_not_called()

    @patch('core.services.storages.cloud.aws.S3.upload_base64', side_effect=lambda data, name, *_: name)
    def test_post_200_each_image_type(self, upload_base64_mock):
        for data_type, content, extension in (
                ('image/png', self.PNG, 'png'), ('image/jpeg', b'\xff\xd8\xff\xe0', 'jpg'),
                ('image/gif', b'GIF87a', 'gif'), ('image/gif', b'GIF89a', 'gif')):
            with self.subTest(content=content), patch('core.services.storages.cloud.aws.S3.remove'):
                self.assertEqual(self.post({'base64': to_data_url(content, data_type)}).status_code, 200)
                self.assertTrue(upload_base64_mock.call_args[0][1].endswith(f'.{extension}'))

    @patch('core.services.storages.cloud.aws.S3.upload_base64')
    def test_post_400(self, upload_base64_mock):
        for data in (
                None, '', 1, ['a'], {'a': 'b'}, 'not-a-data-url', 'data:image/png;base64,', 'data:image/png;base64,a',
                'data:image/png;base64,é', self.IMAGE + ';base64,aGVsbG8=', to_data_url(b'<html></html>'),
                to_data_url(self.PNG, 'image/jpeg'), to_data_url(b'<svg></svg>', 'image/svg+xml')):
            with self.subTest(data=data):
                response = self.post({'base64': data})

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {'base64': [BANNER_INVALID]})
        for body in ({}, [], [self.IMAGE], self.IMAGE, 1):
            with self.subTest(body=body):
                self.assertEqual(self.post(body).status_code, 400)

        upload_base64_mock.assert_not_called()

    @patch('core.services.storages.cloud.aws.S3.upload_base64', side_effect=lambda data, name, *_: name)
    def test_post_400_too_large(self, upload_base64_mock):
        largest = self.PNG.ljust(2 * 1024 * 1024, b'.')

        response = self.post({'base64': to_data_url(largest + b'.')})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data, {'base64': ['The image is too large. The limit is 2 MB.']})
        upload_base64_mock.assert_not_called()
        self.assertEqual(self.post({'base64': to_data_url(largest)}).status_code, 200)

    def test_the_size_is_decided_before_decoding(self):
        limit = 2 * 1024 * 1024
        for size in (limit - 2, limit - 1, limit):
            self.assertIsNone(Organization.validate_banner_data(to_data_url(self.PNG.ljust(size, b'.'))))
        too_large = [to_data_url(self.PNG.ljust(size, b'.')) for size in (limit + 1, limit + 2, limit + 3)]
        with patch('core.orgs.models.base64.b64decode') as decode_mock:
            for data in too_large:
                self.assertEqual(Organization.validate_banner_data(data), BANNER_TOO_LARGE)
        decode_mock.assert_not_called()

    def test_post_403(self):
        response = self.post({'base64': self.IMAGE}, UserProfileFactory().get_token())

        self.assertEqual(response.status_code, 403)

    def test_post_403_member(self):
        member = UserProfileFactory()
        self.organization.set_member_role(member, ROLE_MEMBER)

        response = self.post({'base64': self.IMAGE}, member.get_token())

        self.assertEqual(response.status_code, 403)

    def test_post_401(self):
        response = self.post({'base64': self.IMAGE}, '')

        self.assertEqual(response.status_code, 401)

    @patch('core.services.storages.cloud.aws.S3.upload_base64', side_effect=lambda data, name, *_: name)
    def test_post_200_staff(self, _):
        superuser = UserProfile.objects.get(is_superuser=True)

        response = self.post({'base64': self.IMAGE}, superuser.get_token())

        self.assertEqual(response.status_code, 200)

    @patch('core.services.storages.cloud.aws.S3.upload_base64', side_effect=lambda data, name, *_: name)
    def test_post_200_whatever_the_overview_holds(self, _):
        for overview in ({}, [], 'text', {'background': None}, {'background': 'blue'}):
            with self.subTest(overview=overview):
                self.organization.overview = overview
                self.organization.save()

                response = self.post({'base64': self.IMAGE})

                self.assertEqual(response.status_code, 200)
                self.assertEqual(list(response.data['overview']), ['background'])
                self.assertEqual(list(response.data['overview']['background']), ['image'])

    @patch('core.services.storages.cloud.aws.S3.remove')
    def test_delete_204(self, remove_mock):
        self.organization.set_banner_image(get_export_service().public_url_for(f'orgs/org-1/banner/{self.FILE}'))

        response = self.client.delete(
            self.organization.uri + 'banner/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.overview, {'background': {'color': '#fff'}, 'foo': 'bar'})
        remove_mock.assert_called_once_with(f'orgs/org-1/banner/{self.FILE}')

    @patch('core.services.storages.cloud.aws.S3.remove', side_effect=Exception('storage is down'))
    @patch('core.services.storages.cloud.aws.S3.upload_base64', side_effect=lambda data, name, *_: name)
    def test_a_file_that_cannot_be_deleted_does_not_fail_the_request(self, _, remove_mock):
        self.post({'base64': self.IMAGE})

        with self.assertLogs('oclapi', level='WARNING'):
            self.assertEqual(self.post({'base64': self.IMAGE}).status_code, 200)
            response = self.client.delete(
                self.organization.uri + 'banner/', HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 204)
        self.assertEqual(remove_mock.call_count, 2)
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.overview, {'background': {'color': '#fff'}, 'foo': 'bar'})

    @patch('core.orgs.models.get_export_service', side_effect=Exception('storage is down'))
    def test_a_banner_can_be_removed_while_storage_is_down(self, _):
        self.organization.set_banner_image(f'http://foo/{self.FILE}')

        with self.assertLogs('oclapi', level='WARNING'):
            response = self.client.delete(
                self.organization.uri + 'banner/', HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 204)
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.overview, {'background': {'color': '#fff'}, 'foo': 'bar'})

    def test_delete_204_without_a_banner_changes_nothing(self):
        for overview in (
                {}, [], {'background': None}, {'background': 'blue', 'foo': 'bar'}, {'background': {'image': ''}}):
            with self.subTest(overview=overview):
                self.organization.overview = overview
                self.organization.save()

                response = self.client.delete(
                    self.organization.uri + 'banner/', HTTP_AUTHORIZATION='Token ' + self.token, format='json')

                self.assertEqual(response.status_code, 204)
                self.organization.refresh_from_db()
                self.assertEqual(self.organization.overview, overview)

    def test_delete_204_only_image(self):
        self.organization.overview = {}
        self.organization.save()
        self.organization.set_banner_image('http://foo/bar.png')

        response = self.client.delete(
            self.organization.uri + 'banner/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 204)
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.overview, {})

    def test_delete_403(self):
        response = self.client.delete(
            self.organization.uri + 'banner/',
            HTTP_AUTHORIZATION='Token ' + UserProfileFactory().get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 403)


class OrganizationOverviewViewTest(OCLAPITestCase):
    def setUp(self):
        self.org = OrganizationFactory(name='Stark Enterprises')
        self.user = UserProfileFactory()
        self.org.set_member_role(self.user, ROLE_ADMIN)
        self.superuser = UserProfile.objects.get(is_superuser=True)
        self.token = self.user.get_token()

    def test_get_200(self):
        response = self.client.get(
            f'/orgs/{self.org.mnemonic}/overview/',
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], self.org.mnemonic)
        self.assertEqual(response.data['name'], 'Stark Enterprises')
        self.assertEqual(response.data['overview'], {})

    def test_put_200(self):
        response = self.client.put(
            f'/orgs/{self.org.mnemonic}/overview/',
            {'overview': {'foo': 'bar'}},
            HTTP_AUTHORIZATION='Token ' + self.token,
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['id'], self.org.mnemonic)
        self.assertEqual(response.data['name'], 'Stark Enterprises')
        self.assertEqual(response.data['overview'], {'foo': 'bar'})
        self.org.refresh_from_db()
        self.assertEqual(self.org.overview, {'foo': 'bar'})

    def test_put_200_by_staff_does_not_add_member(self):
        staff = UserProfileFactory(is_staff=True)
        response = self.client.put(
            f'/orgs/{self.org.mnemonic}/overview/',
            {'overview': {'foo': 'bar'}},
            HTTP_AUTHORIZATION='Token ' + staff.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 200)
        self.org.refresh_from_db()
        self.assertEqual(self.org.updated_by, staff)
        self.assertFalse(self.org.is_member(staff))


@tag('es')
class OrganizationSourceListViewTest(OCLAPITestCase):
    def test_get(self):
        user = UserProfileFactory(username='batman')
        token = user.get_token()
        org1 = OrganizationFactory(mnemonic='gotham')
        org2 = OrganizationFactory(mnemonic='wayne-enterprise')
        org1.members.add(user)
        org2.members.add(user)
        source1 = OrganizationSourceFactory(mnemonic='city', organization=org1)
        source2 = OrganizationSourceFactory(mnemonic='corporate', organization=org2)
        source3 = UserSourceFactory(mnemonic='bat-cave', user=user)

        SourceDocument().update([source1, source2, source3])

        response = self.client.get('/users/batman/orgs/sources/')

        self.assertEqual(response.status_code, 401)

        response = self.client.get(
            '/user/orgs/sources/',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            [data['short_code'] for data in response.data],
            ['corporate', 'city']
        )

    def test_get_with_search(self):
        user = UserProfileFactory(username='batman')
        token = user.get_token()
        org1 = OrganizationFactory(mnemonic='gotham')
        org2 = OrganizationFactory(mnemonic='wayne-enterprise')
        org1.members.add(user)
        org2.members.add(user)
        source1 = OrganizationSourceFactory(mnemonic='city', organization=org1)
        source2 = OrganizationSourceFactory(mnemonic='corporate', organization=org2)
        source3 = UserSourceFactory(mnemonic='bat-cave', user=user)

        SourceDocument().update([source1, source2, source3])

        response = self.client.get(
            '/user/orgs/sources/?q=city',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            [data['short_code'] for data in response.data],
            ['city']
        )

        response = self.client.get(
            '/user/orgs/sources/?q=batman',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)


class OrganizationRepoListsRetiredTest(OCLAPITestCase):
    def test_get_leaves_out_retired_unless_include_retired(self):
        user = UserProfileFactory(username='batman')
        token = f'Token {user.get_token()}'
        org = OrganizationFactory(mnemonic='gotham')
        org.members.add(user)
        OrganizationSourceFactory(organization=org, mnemonic='active-repo')
        OrganizationSourceFactory(organization=org, mnemonic='retired-repo', retired=True)
        OrganizationCollectionFactory(organization=org, mnemonic='active-repo')
        OrganizationCollectionFactory(organization=org, mnemonic='retired-repo', retired=True)

        for url in [
                '/user/orgs/sources/', '/users/batman/orgs/sources/',
                '/user/orgs/collections/', '/users/batman/orgs/collections/'
        ]:
            response = self.client.get(url, HTTP_AUTHORIZATION=token)
            self.assertEqual(response.status_code, 200, url)
            self.assertEqual([repo['short_code'] for repo in response.data], ['active-repo'], url)

            response = self.client.get(url + '?includeRetired=true', HTTP_AUTHORIZATION=token)
            self.assertEqual(response.status_code, 200, url)
            self.assertEqual(
                sorted(repo['short_code'] for repo in response.data), ['active-repo', 'retired-repo'], url)


class OrganizationResourceListRoutesTest(OCLAPITestCase):
    def test_the_org_list_routes_under_a_user_create_nothing(self):
        user = UserProfileFactory(username='batman')
        token = f'Token {user.get_token()}'
        OrganizationFactory(mnemonic='gotham').members.add(user)
        counts = (Source.objects.count(), Collection.objects.count(), MapProject.objects.count())
        urls = [
            '/users/batman/orgs/sources/', '/user/orgs/sources/',
            '/users/batman/orgs/collections/', '/user/orgs/collections/',
            '/users/batman/orgs/map-projects/',
        ]

        for url in urls:
            response = self.client.post(
                url, {'id': 'side-door', 'name': 'side door'}, HTTP_AUTHORIZATION=token, format='json')
            self.assertEqual(response.status_code, 405, url)
            self.assertEqual(response['Allow'], 'GET, HEAD, OPTIONS', url)
            self.assertEqual(self.client.get(url, HTTP_AUTHORIZATION=token).status_code, 200, url)
        signed_out_urls = (
            '/users/batman/orgs/sources/', '/users/batman/orgs/collections/', '/users/batman/orgs/map-projects/')
        for url in signed_out_urls:
            # the method is refused before sign-in is checked
            self.assertEqual(
                self.client.post(url, {'id': 'side-door', 'name': 'side door'}, format='json').status_code, 405, url)
        # rendered as negotiated, not by DRF's fallback to its first renderer
        response = self.client.post(
            '/user/orgs/sources/', {'id': 'side-door'}, HTTP_AUTHORIZATION=token,
            HTTP_ACCEPT='application/fhir+json', format='json')
        self.assertEqual((response.status_code, response['Content-Type']), (405, 'application/fhir+json'))

        self.assertEqual((Source.objects.count(), Collection.objects.count(), MapProject.objects.count()), counts)


@tag('es')
class OrganizationCollectionListViewTest(OCLAPITestCase):
    def test_get(self):
        user = UserProfileFactory(username='batman')
        token = user.get_token()
        org1 = OrganizationFactory(mnemonic='gotham')
        org2 = OrganizationFactory(mnemonic='wayne-enterprise')
        org1.members.add(user)
        org2.members.add(user)
        coll1 = OrganizationCollectionFactory(mnemonic='city', organization=org1)
        coll2 = OrganizationCollectionFactory(mnemonic='corporate', organization=org2)
        coll3 = UserCollectionFactory(mnemonic='bat-cave', user=user)

        CollectionDocument().update([coll1, coll2, coll3])

        response = self.client.get('/users/batman/orgs/collections/')

        self.assertEqual(response.status_code, 401)

        response = self.client.get(
            '/user/orgs/collections/',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(
            [data['short_code'] for data in response.data],
            ['corporate', 'city']
        )

    def test_get_with_search(self):
        user = UserProfileFactory(username='batman')
        token = user.get_token()
        org1 = OrganizationFactory(mnemonic='gotham')
        org2 = OrganizationFactory(mnemonic='wayne-enterprise')
        org1.members.add(user)
        org2.members.add(user)
        coll1 = OrganizationCollectionFactory(mnemonic='city', organization=org1)
        coll2 = OrganizationCollectionFactory(mnemonic='corporate', organization=org2)
        coll3 = UserCollectionFactory(mnemonic='bat-cave', user=user)

        CollectionDocument().update([coll1, coll2, coll3])

        response = self.client.get(
            '/user/orgs/collections/?q=city',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            [data['short_code'] for data in response.data],
            ['city']
        )

        response = self.client.get(
            '/user/orgs/collections/?q=batman',
            HTTP_AUTHORIZATION=f'Token {token}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)


class CompressHeaderLimitTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        OrganizationFactory()
        OrganizationFactory()

    def test_small_list_allowed_for_anyone(self):
        response = self.client.get(
            '/orgs/', HTTP_COMPRESS='true', HTTP_AUTHORIZATION='Token ' + UserProfileFactory().get_token())
        self.assertEqual(response.status_code, 200)

    @patch('core.common.mixins.MAX_UNPAGINATED_RESULTS', 1)
    def test_list_over_limit_needs_permission(self):
        response = self.client.get(
            '/orgs/', HTTP_COMPRESS='true', HTTP_AUTHORIZATION='Token ' + UserProfileFactory().get_token())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'list_unpaginated_limit_reached')
        self.assertEqual(response.data['limit'], 1)

    @patch('core.common.mixins.MAX_UNPAGINATED_RESULTS', 1)
    def test_list_over_limit_allowed_for_superuser(self):
        admin = UserProfile.objects.get(username='ocladmin')
        response = self.client.get('/orgs/', HTTP_COMPRESS='true', HTTP_AUTHORIZATION='Token ' + admin.get_token())
        self.assertEqual(response.status_code, 200)

    def test_without_header_unaffected(self):
        response = self.client.get('/orgs/', HTTP_AUTHORIZATION='Token ' + UserProfileFactory().get_token())
        self.assertEqual(response.status_code, 200)

    @override_settings(LIST_MAX_LIMIT=1)
    def test_uncapped_list_ignores_max_page_size(self):
        token = 'Token ' + UserProfileFactory().get_token()
        response = self.client.get('/orgs/', HTTP_COMPRESS='true', HTTP_AUTHORIZATION=token)
        self.assertEqual(response.status_code, 200)

        response = self.client.get('/orgs/?limit=1000', HTTP_AUTHORIZATION=token)
        self.assertEqual(response.status_code, 200)
        self.assertGreater(len(response.data), 1)


class PaginationParamsValidationTest(OCLAPITestCase):
    def setUp(self):
        self.headers = {'HTTP_AUTHORIZATION': 'Token ' + UserProfileFactory().get_token()}

    def test_invalid_limit_or_page_returns_400(self):
        for name in ('limit', 'page'):
            for value in ('-1', '0', 'abc', '1.5', '', '99999999999999999999'):
                response = self.client.get(f'/orgs/?{name}={value}', **self.headers)
                self.assertEqual(response.status_code, 400, f'{name}={value}')
                self.assertIn(f"'{name}'", response.data['error'])

    def test_valid_limit_and_page_return_200(self):
        self.assertEqual(self.client.get('/orgs/?limit=5&page=1', **self.headers).status_code, 200)


class RecordingMemberPolicy(GroupLimitPolicy):
    """Records each check before a member is added, and refuses when `refusal` is set."""
    calls = []
    refusal = None

    def check_new_member(self, user, organization, member):
        self.calls.append((user, organization, member))
        if self.refusal:
            raise UsageRefused(self.refusal)


@override_settings(CAPABILITY_POLICY='core.integration_tests.tests_orgs.RecordingMemberPolicy')
class OrganizationNewMemberCheckTest(OCLAPITestCase):
    """The policy's check runs before someone joins an org, and its refusal is sent as it built it."""

    def setUp(self):
        super().setUp()
        self.admin = UserProfileFactory()
        self.org = OrganizationFactory(mnemonic='stark', created_by=self.admin, updated_by=self.admin)
        self.member = UserProfileFactory(organizations=[self.org])
        RecordingMemberPolicy.calls = []
        RecordingMemberPolicy.refusal = None

    def put(self, target, data=None, actor=None):
        return self.client.put(
            f'/orgs/stark/members/{target.username}/', data, format='json',
            HTTP_AUTHORIZATION='Token ' + (actor or self.admin).get_token())

    def test_a_new_member_is_checked_with_who_adds_them(self):
        user = UserProfileFactory()

        self.assertEqual(self.put(user).status_code, 204)

        self.assertEqual(RecordingMemberPolicy.calls, [(self.admin, self.org, user)])
        self.assertTrue(self.org.is_member(user))

    def test_a_refusal_is_sent_as_built_and_adds_no_one(self):
        RecordingMemberPolicy.refusal = {'detail': 'Not now.', 'error_code': 'example_refusal', 'limit': 2, 'used': 2}
        user = UserProfileFactory()

        for role in (None, ROLE_ADMIN):
            with self.subTest(role=role):
                response = self.put(user, {'role': role} if role else None)

                self.assertEqual(response.status_code, 403)
                self.assertEqual(
                    response.json(), {'detail': 'Not now.', 'error_code': 'example_refusal', 'limit': 2, 'used': 2})
                self.assertFalse(self.org.is_member(user))
                self.assertFalse(Event.objects.filter(event_type=Event.JOINED, object_url=user.uri).exists())

    def test_a_refusal_applies_to_staff_too(self):
        RecordingMemberPolicy.refusal = {'detail': 'Not now.'}
        staff = UserProfileFactory(is_staff=True)
        user = UserProfileFactory()

        self.assertEqual(self.put(user, actor=staff).status_code, 403)
        self.assertEqual(RecordingMemberPolicy.calls, [(staff, self.org, user)])
        self.assertFalse(self.org.is_member(user))

    def test_an_existing_member_s_role_change_is_not_checked(self):
        RecordingMemberPolicy.refusal = {'detail': 'Not now.'}

        self.assertEqual(self.put(self.member, {'role': ROLE_ADMIN}).status_code, 204)
        self.assertEqual(self.put(self.member).status_code, 204)

        self.assertEqual(RecordingMemberPolicy.calls, [])
        self.assertEqual(self.org.get_member_role(self.member), ROLE_ADMIN)

    def test_a_request_refused_first_is_not_checked(self):
        user = UserProfileFactory()

        self.assertEqual(self.put(user, actor=self.member).status_code, 403)
        self.assertEqual(self.put(user, {'role': 'owner'}).status_code, 400)

        self.assertEqual(RecordingMemberPolicy.calls, [])


class TwoMembersAtMostPolicy(GroupLimitPolicy):
    """
    Refuses a third member, after a pause between counting and adding. Records, for each check, whether another
    connection found the organization locked and whether the member had joined yet.
    """
    seen = []

    def check_new_member(self, user, organization, member):
        self.seen.append((self.is_locked(organization), organization.is_member(member)))
        members = organization.members.count()
        time.sleep(0.5)  # widens the gap between the count and the add
        if members >= 2:
            raise UsageRefused({'detail': 'Not now.'})

    @staticmethod
    def is_locked(organization):
        other = connections.create_connection(DEFAULT_DB_ALIAS)
        try:
            with other.cursor() as cursor:
                cursor.execute('SELECT id FROM organizations WHERE id = %s FOR UPDATE NOWAIT', [organization.id])
            return False
        except OperationalError as error:
            if getattr(error.__cause__, 'pgcode', None) == LOCK_NOT_AVAILABLE:
                return True
            raise
        finally:
            other.close()


@override_settings(CAPABILITY_POLICY='core.integration_tests.tests_orgs.TwoMembersAtMostPolicy')
class OrganizationNewMemberConcurrencyTest(OCLAPITransactionTestCase):
    """Runs two adds at once, on separate connections, to check that the policy counts them one after the other."""

    def test_two_members_added_at_once_are_checked_in_turn(self):
        TwoMembersAtMostPolicy.seen = []
        admin = UserProfileFactory(username='admin')
        org = OrganizationFactory(mnemonic='race-org', created_by=admin, updated_by=admin)
        newcomers = [UserProfileFactory(username='carol'), UserProfileFactory(username='dave')]
        token = admin.get_token()
        barrier = threading.Barrier(2)
        statuses = {}

        def add(newcomer):
            try:
                client = APIClient()
                barrier.wait()
                response = client.put(
                    f'/orgs/race-org/members/{newcomer}/', HTTP_AUTHORIZATION='Token ' + token)
                statuses[newcomer] = response.status_code
            finally:
                connection.close()

        threads = [threading.Thread(target=add, args=(newcomer.username, )) for newcomer in newcomers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sorted(statuses.values()), [204, 403])
        self.assertEqual(org.members.count(), 2)
        # each check ran under the organization's lock, before its member joined
        self.assertEqual(TwoMembersAtMostPolicy.seen, [(True, False), (True, False)])


@override_settings(CAPABILITY_POLICY='core.capabilities.policy.GroupLimitPolicy')
class OrganizationNewMemberDefaultTest(OCLAPITestCase):
    def test_the_default_policy_never_refuses_a_new_member(self):
        admin = UserProfileFactory()
        org = OrganizationFactory(mnemonic='big-org', created_by=admin, updated_by=admin)
        for _ in range(20):
            org.set_member_role(UserProfileFactory())

        for actor in (admin, UserProfileFactory(is_staff=True)):
            with self.subTest(actor=actor.username):
                user = UserProfileFactory()

                response = self.client.put(
                    f'/orgs/big-org/members/{user.username}/', format='json',
                    HTTP_AUTHORIZATION='Token ' + actor.get_token())

                self.assertEqual(response.status_code, 204)
                self.assertTrue(org.is_member(user))
