from rest_framework.exceptions import ErrorDetail

from django.test import tag
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLAPITestCase
from core.orgs.tests.factories import OrganizationFactory
from core.url_registry.factories import GlobalURLRegistryFactory, OrganizationURLRegistryFactory, UserURLRegistryFactory
from core.url_registry.documents import URLRegistryDocument
from core.url_registry.models import URLRegistry
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory


@tag('es')
class URLRegistriesViewTest(OCLAPITestCase):
    def test_post_global_registry(self):
        user = UserProfile.objects.get(username='ocladmin')
        response = self.client.post(
            '/url-registry/',
            {
                'name': 'GlobalRegistry',
                'url': 'https://foo.bar.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['id'])
        self.assertTrue(
            URLRegistry.objects.filter(
                is_active=True, organization__isnull=True, user__isnull=True, url='https://foo.bar.com',
            ).exists()
        )
        self.assertEqual(URLRegistry.objects.count(), 1)

        # duplicate entry
        response = self.client.post(
            '/url-registry/',
            {
                'name': 'GlobalRegistry',
                'url': 'https://foo.bar.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {'non_fields_error': [ErrorDetail(string='This entry already exists.', code='invalid')]}
        )
        self.assertEqual(URLRegistry.objects.count(), 1)

        # entry with same namespace and url but different name is duplicate
        response = self.client.post(
            '/url-registry/',
            {
                'name': 'GlobalRegistry2',
                'namespace': '/registry-1/',
                'url': 'https://foo.bar.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {'non_fields_error': [ErrorDetail(string='This entry already exists.', code='invalid')]}
        )
        self.assertEqual(URLRegistry.objects.count(), 1)

        # entry with same name and namespace but different url is not duplicate
        response = self.client.post(
            '/url-registry/',
            {
                'name': 'GlobalRegistry1',
                'namespace': '/registry-1/',
                'url': 'https://foo.bar.1.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['id'])
        self.assertTrue(
            URLRegistry.objects.filter(
                is_active=True, organization__isnull=True, user__isnull=True, url='https://foo.bar.1.com',
            ).exists()
        )
        self.assertEqual(URLRegistry.objects.count(), 2)

        response = self.client.post(
            '/url-registry/',
            {
                'name': 'GlobalRegistry',
                'namespace': user.uri,
                'url': 'https://foo.bar.2.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['id'])
        self.assertEqual(response.data['namespace'], user.uri)
        self.assertFalse(
            URLRegistry.objects.filter(
                is_active=True, user=user, url='https://foo.bar.2.com'
            ).exists()
        )
        self.assertTrue(
            URLRegistry.objects.filter(
                is_active=True, user__isnull=True, url='https://foo.bar.2.com', namespace=user.uri
            ).exists()
        )
        self.assertEqual(URLRegistry.objects.count(), 3)

    def test_post_org_registry(self):
        org = OrganizationFactory()
        user = org.created_by
        response = self.client.post(
            org.uri + 'url-registry/',
            {
                'name': 'GlobalRegistry',
                'namespace': 'Foobar',
                'url': 'https://foo.bar.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['id'])
        self.assertEqual(response.data['namespace'], 'Foobar')
        self.assertTrue(
            URLRegistry.objects.filter(
                is_active=True, organization=org, url='https://foo.bar.com'
            ).exists()
        )
        self.assertEqual(URLRegistry.objects.count(), 1)

        # duplicate entry
        response = self.client.post(
            org.uri + 'url-registry/',
            {
                'name': 'GlobalRegistry',
                'url': 'https://foo.bar.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {'non_fields_error': [ErrorDetail(string='This entry already exists.', code='invalid')]}
        )
        self.assertEqual(URLRegistry.objects.count(), 1)

        response = self.client.post(
            org.uri + 'url-registry/',
            {
                'name': 'GlobalRegistry',
                'url': 'https://foo.bar.1.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['id'])
        self.assertEqual(response.data['namespace'], None)
        self.assertTrue(
            URLRegistry.objects.filter(
                is_active=True, organization=org, url='https://foo.bar.1.com'
            ).exists()
        )
        self.assertEqual(URLRegistry.objects.count(), 2)

    def test_post_user_registry(self):
        user = UserProfileFactory()
        response = self.client.post(
            user.uri + 'url-registry/',
            {
                'name': 'GlobalRegistry',
                'namespace': 'Foobar',
                'url': 'https://foo.bar.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['id'])
        self.assertEqual(response.data['namespace'], 'Foobar')
        self.assertTrue(
            URLRegistry.objects.filter(
                is_active=True, user=user, url='https://foo.bar.com'
            ).exists()
        )
        self.assertEqual(URLRegistry.objects.count(), 1)

        # duplicate entry
        response = self.client.post(
            user.uri + 'url-registry/',
            {
                'name': 'GlobalRegistry',
                'url': 'https://foo.bar.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data,
            {'non_fields_error': [ErrorDetail(string='This entry already exists.', code='invalid')]}
        )
        self.assertEqual(URLRegistry.objects.count(), 1)

        response = self.client.post(
            user.uri + 'url-registry/',
            {
                'name': 'GlobalRegistry',
                'url': 'https://foo.bar.1.com',
            },
            HTTP_AUTHORIZATION=f"Token {user.get_token()}",
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertIsNotNone(response.data['id'])
        self.assertEqual(response.data['namespace'], None)
        self.assertTrue(
            URLRegistry.objects.filter(
                is_active=True, user=user, url='https://foo.bar.1.com'
            ).exists()
        )
        self.assertEqual(URLRegistry.objects.count(), 2)

    def test_get(self):
        global_registry = GlobalURLRegistryFactory(name='global')
        org_registry = OrganizationURLRegistryFactory(name='org')
        user_registry = UserURLRegistryFactory(name='user')

        response = self.client.get('/url-registry/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['name'], 'global')
        self.assertEqual(response.data[0]['id'], global_registry.id)

        response = self.client.get(org_registry.owner.uri + 'url-registry/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['name'], 'org')
        self.assertEqual(response.data[0]['id'], org_registry.id)

        response = self.client.get(user_registry.owner.uri + 'url-registry/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['name'], 'user')
        self.assertEqual(response.data[0]['id'], user_registry.id)

        response = self.client.get(user_registry.owner.uri + 'orgs/url-registry/')
        self.assertEqual(response.status_code, 401)

        headers = {'HTTP_AUTHORIZATION': f"Token {user_registry.user.get_token()}"}
        response = self.client.get(user_registry.owner.uri + 'orgs/url-registry/', **headers)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 0)

        org_registry.organization.members.add(user_registry.user)

        response = self.client.get(user_registry.owner.uri + 'orgs/url-registry/', **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['name'], 'org')
        self.assertEqual(response.data[0]['id'], org_registry.id)

        response = self.client.get(
            '/user/orgs/url-registry/',
            HTTP_AUTHORIZATION=f"Token {user_registry.user.get_token()}",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['name'], 'org')
        self.assertEqual(response.data[0]['id'], org_registry.id)

        response = self.client.get(
            '/users/foobar/orgs/url-registry/',
            HTTP_AUTHORIZATION=f"Token {user_registry.user.get_token()}",
        )
        self.assertEqual(response.status_code, 404)


    def test_other_user_orgs_url_registry_search(self):
        URLRegistryDocument._index.delete(ignore=404)  # pylint: disable=protected-access
        URLRegistryDocument.init()
        viewer = UserProfileFactory(username='ur-viewer')
        owner = UserProfileFactory(username='ur-owner')
        owner_org = OrganizationFactory(mnemonic='ur-owner-org')
        # private, and named as the public one but for case, which the index's owner doesn't tell apart
        private_twin = OrganizationFactory(mnemonic='UR-Owner-Org', public_access=ACCESS_TYPE_NONE)
        viewer_org = OrganizationFactory(mnemonic='ur-viewer-org')
        owner_org.members.add(owner)
        private_twin.members.add(owner)
        viewer_org.members.add(viewer)
        OrganizationURLRegistryFactory(name='owner-reg', organization=owner_org)
        OrganizationURLRegistryFactory(name='private-reg', organization=private_twin)
        OrganizationURLRegistryFactory(name='viewer-reg', organization=viewer_org)
        URLRegistryDocument().update(list(URLRegistry.objects.filter(organization__isnull=False)), refresh=True)
        headers = {'HTTP_AUTHORIZATION': f'Token {viewer.get_token()}'}

        owner_headers = {'HTTP_AUTHORIZATION': f'Token {owner.get_token()}'}

        for suffix in ['', '?sortAsc=last_update', '?q=reg']:
            response = self.client.get(f'/users/ur-owner/orgs/url-registry/{suffix}', **headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([item['name'] for item in response.data], ['owner-reg'], suffix)
            response = self.client.head(f'/users/ur-owner/orgs/url-registry/{suffix}', **headers)
            self.assertEqual(response.headers['num_found'], '1', suffix)

            response = self.client.get(f'/user/orgs/url-registry/{suffix}', **headers)
            self.assertEqual([item['name'] for item in response.data], ['viewer-reg'])

            response = self.client.get(f'/users/ur-owner/orgs/url-registry/{suffix}', **owner_headers)
            self.assertEqual(sorted(item['name'] for item in response.data), ['owner-reg', 'private-reg'], suffix)

        response = self.client.get('/users/ur-owner/orgs/url-registry/?q=reg&facetsOnly=true', **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([count for _, count, _ in response.data['facets']['fields']['is_active']], [1])

    def test_private_org_search(self):
        URLRegistryDocument._index.delete(ignore=404)  # pylint: disable=protected-access
        URLRegistryDocument.init()
        org = OrganizationFactory(mnemonic='ur-private-org', public_access=ACCESS_TYPE_NONE)
        member = UserProfileFactory(username='ur-private-member', organizations=[org])
        outsider = UserProfileFactory(username='ur-private-outsider')
        OrganizationURLRegistryFactory(name='private-reg', organization=org)
        URLRegistryDocument().update(list(URLRegistry.objects.filter(organization=org)), refresh=True)
        url = '/orgs/ur-private-org/url-registry/?q=private'

        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, HTTP_AUTHORIZATION=f'Token {outsider.get_token()}').status_code, 403)
        for user in (member, UserProfileFactory(username='ur-private-staff', is_staff=True)):
            response = self.client.get(url, HTTP_AUTHORIZATION=f'Token {user.get_token()}')
            self.assertEqual(response.status_code, 200, user)
            self.assertEqual([item['name'] for item in response.data], ['private-reg'], user)

    def test_a_public_orgs_search_leaves_out_its_private_case_twin(self):
        URLRegistryDocument._index.delete(ignore=404)  # pylint: disable=protected-access
        URLRegistryDocument.init()
        public = OrganizationFactory(mnemonic='ur-twin')
        private = OrganizationFactory(mnemonic='UR-Twin', public_access=ACCESS_TYPE_NONE)
        OrganizationURLRegistryFactory(name='public-reg', organization=public)
        OrganizationURLRegistryFactory(name='private-reg', organization=private)
        URLRegistryDocument().update(list(URLRegistry.objects.filter(organization__isnull=False)), refresh=True)

        for suffix in ['?q=reg', '?sortAsc=last_update']:
            response = self.client.get('/orgs/ur-twin/url-registry/' + suffix)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([item['name'] for item in response.data], ['public-reg'], suffix)
            response = self.client.head('/orgs/ur-twin/url-registry/' + suffix)
            self.assertEqual(response.headers['num_found'], '1', suffix)
        self.assertEqual(self.client.get('/orgs/UR-TWIN/url-registry/?q=reg').status_code, 404)
        response = self.client.get('/orgs/ur-twin/url-registry/?q=reg&facetsOnly=true')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([count for _, count, _ in response.data['facets']['fields']['is_active']], [1])


class URLRegistryViewTest(OCLAPITestCase):
    def test_get(self):
        global_registry = GlobalURLRegistryFactory(name='global')
        org_registry = OrganizationURLRegistryFactory(name='org')
        user_registry = UserURLRegistryFactory(name='user')

        response = self.client.get(f'/url-registry/{global_registry.id}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['name'], 'global')
        self.assertEqual(response.data['url'], global_registry.url)

        response = self.client.get(f'/url-registry/{org_registry.id}/')

        self.assertEqual(response.status_code, 404)

        response = self.client.get(f'{org_registry.organization.uri}url-registry/{org_registry.id}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['name'], 'org')
        self.assertEqual(response.data['url'], org_registry.url)

        response = self.client.get(f'{user_registry.user.uri}url-registry/{user_registry.id}/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['name'], 'user')
        self.assertEqual(response.data['url'], user_registry.url)
