"""The middleware's answers on FHIR paths are OperationOutcomes (OpenConceptLab/ocl_online#451)."""
import gzip
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.models import AnonymousUser
from django.core.handlers.wsgi import WSGIRequest
from django.http import HttpResponse, JsonResponse, HttpResponseNotFound
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from fhir.resources.R4B.operationoutcome import OperationOutcome
from lxml import etree
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIClient

from core.common.constants import REQUEST_USER_HEADER
from core.common.exceptions import DeactivatedAccountLoginRefused
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.fhir.outcomes import TX_ISSUE_TYPE_SYSTEM
from core.fhir.tests_search import source
from core.middlewares.middlewares import FhirErrorMiddleware, FhirMiddleware, RequireAuthenticationMiddleware
from core.orgs.tests.factories import OrganizationFactory
from core.url_registry.tests_resolution import set_registry_toggle
from core.users.tests.factories import UserProfileFactory
from core.wsgi import application

REQUIRE_AUTHENTICATION = 'core.middlewares.middlewares.RequireAuthenticationMiddleware'
AUTHENTICATION = 'django.contrib.auth.middleware.AuthenticationMiddleware'
# anonymous access off, with the middleware where settings.py puts it when REQUIRE_AUTHENTICATION is on
ANONYMOUS_ACCESS_OFF = {
    'REQUIRE_AUTHENTICATION': True, 'APPROVED_ANONYMOUS_CLIENTS': [], 'APPROVED_ANONYMOUS_API_KEYS': [],
    'APPROVED_ANONYMOUS_IPS': [], 'MIDDLEWARE': [
        *settings.MIDDLEWARE[:settings.MIDDLEWARE.index(AUTHENTICATION) + 1], REQUIRE_AUTHENTICATION,
        *[name for name in settings.MIDDLEWARE[settings.MIDDLEWARE.index(AUTHENTICATION) + 1:]
          if name != REQUIRE_AUTHENTICATION]]}


def outcome_issue(response):
    """The first issue of an OperationOutcome response, as severity|code|tx-issue-type."""
    outcome = json.loads(response.content)
    issue = outcome['issue'][0]
    tx_issue_type = next(c['code'] for c in issue['details']['coding'] if c['system'] == TX_ISSUE_TYPE_SYSTEM)
    return f"{issue['severity']}|{issue['code']}|{tx_issue_type}"


class FhirMiddlewareTest(SimpleTestCase):
    factory = RequestFactory()

    def answer(self, path, response=None, host='api.example.org', **headers):
        middleware = FhirMiddleware(lambda request: response or HttpResponse('ok'))
        return middleware(self.factory.get(path, HTTP_HOST=host, **headers))

    @override_settings(FHIR_SUBDOMAIN='fhir')
    def test_fhir_paths_off_the_fhir_host_are_a_404_outcome(self):
        for path in ('/fhir/CodeSystem/', '/orgs/CIEL/CodeSystem/$lookup', '/users/jo/ValueSet/x/$expand/'):
            response = self.answer(path)

            self.assertEqual(response.status_code, 404, path)
            self.assertEqual(response['Content-Type'], 'application/fhir+json', path)
            self.assertEqual(outcome_issue(response), 'error|not-found|not-found', path)

        for path in ('/orgs/CIEL/sources/', '/user/sources/CodeSystem/'):
            self.assertEqual(self.answer(path).content, b'ok', path)

    @override_settings(FHIR_SUBDOMAIN='fhir')
    def test_other_paths_on_the_fhir_host_are_a_404_outcome(self):
        response = self.answer('/orgs/CIEL/sources/?q=x', host='fhir.example.org', HTTP_ACCEPT='application/fhir+xml')

        self.assertEqual(response.status_code, 404)
        self.assertEqual(etree.fromstring(response.content).tag, '{http://hl7.org/fhir}OperationOutcome')

        for path in ('/fhir/CodeSystem/?url=http://x', '/orgs/CIEL/CodeSystem?url=http://x', '/version/'):
            self.assertEqual(self.answer(path, host='fhir.example.org').content, b'ok', path)



class FhirErrorMiddlewareTest(SimpleTestCase):
    """The outermost middleware: an error anywhere in the stack on a FHIR path goes out as an OperationOutcome."""
    factory = RequestFactory()

    def answer(self, path, response, **headers):
        return FhirErrorMiddleware(lambda request: response)(self.factory.get(path, **headers))

    def test_is_the_outermost_middleware(self):
        self.assertEqual(settings.MIDDLEWARE[0], 'core.middlewares.middlewares.FhirErrorMiddleware')

    def test_an_error_no_fhir_view_answered_becomes_an_outcome(self):
        response = self.answer('/fhir/Patient/', HttpResponseNotFound(b'<h1>Not Found</h1>'))

        self.assertEqual(response.status_code, 404)
        self.assertEqual(outcome_issue(response), 'error|not-found|not-found')
        self.assertEqual(
            json.loads(response.content)['issue'][0]['details']['text'], 'Unknown FHIR path: GET /fhir/Patient/')

        server_error = JsonResponse({'error': 'Server Error (500)'}, status=500)
        server_error['Access-Control-Allow-Origin'] = '*'
        with patch('core.fhir.outcomes.ERRBIT_LOGGER') as errbit, self.assertLogs('oclapi', level='ERROR'):
            response = self.answer('/fhir/CodeSystem/', server_error, HTTP_ACCEPT='application/fhir+xml')
        errbit.raise_errbit.assert_called_once_with('FHIR answered a 500 server error as a 422')

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response['Access-Control-Allow-Origin'], '*')  # the stack's headers are kept
        issue = etree.fromstring(response.content).find('{http://hl7.org/fhir}issue/{http://hl7.org/fhir}code')
        self.assertEqual(issue.get('value'), 'exception')

    def test_a_server_error_django_already_logged_is_not_reported_again(self):
        logged = JsonResponse({'error': 'Server Error (500)'}, status=500)
        logged._has_been_logged = True  # pylint: disable=protected-access

        with patch('core.middlewares.middlewares.report_server_error') as report:
            response = self.answer('/fhir/CodeSystem/', logged)
            self.assertEqual(response.status_code, 422)
            report.assert_not_called()

            self.answer('/fhir/CodeSystem/', JsonResponse({'error': 'Server Error (500)'}, status=500))
            report.assert_called_once_with(500)

    def test_a_json_error_keeps_its_message(self):
        response = self.answer('/orgs/CIEL/CodeSystem/', JsonResponse({'detail': 'Slow down.'}, status=429))

        self.assertEqual(response.status_code, 429)
        self.assertEqual(json.loads(response.content)['issue'][0]['details']['text'], 'Slow down.')

    def test_answers_left_alone(self):
        outcome = JsonResponse({'resourceType': 'OperationOutcome', 'issue': []}, status=404)
        self.assertIs(self.answer('/fhir/CodeSystem/x', outcome), outcome)

        compressed = HttpResponse(gzip.compress(json.dumps({'resourceType': 'OperationOutcome', 'issue': []}).encode()),
                                  status=404, content_type='application/json')
        compressed['Content-Encoding'] = 'gzip'
        self.assertIs(self.answer('/fhir/CodeSystem/x', compressed), compressed)

        not_found = HttpResponseNotFound(b'<h1>Not Found</h1>')
        self.assertIs(self.answer('/orgs/CIEL/sources/x/', not_found), not_found)
        ok = HttpResponse('ok')
        self.assertIs(self.answer('/fhir/CodeSystem/', ok), ok)

    def test_an_exception_off_a_fhir_path_is_raised_as_before(self):
        def crash(request):
            raise ConnectionError('sign-in provider unreachable')

        for path in ('/orgs/CIEL/sources/', '/user/sources/CodeSystem/', '/version/'):
            with self.assertRaises(ConnectionError, msg=path):
                FhirErrorMiddleware(crash)(self.factory.get(path))


@override_settings(DATA_UPLOAD_MAX_NUMBER_FIELDS=1000, FHIR_SUBDOMAIN=None, REQUIRE_AUTHENTICATION=False,
                   DEBUG=False, DEBUG_PROPAGATE_EXCEPTIONS=False)
class QueryParsingFailureTest(TestCase):
    """Malformed query strings remain FHIR errors through the complete middleware stack."""

    def test_too_many_query_fields_return_a_400_json_outcome(self):
        """Both routed and unknown paths use safe JSON when the query cannot be parsed."""
        query = '&'.join(['_format=xml'] + ['x='] * 1001)
        client = APIClient(raise_request_exception=False)
        for path in ('/fhir/missing', '/fhir/metadata'):
            with self.subTest(path=path):
                response = client.get(f'{path}?{query}', HTTP_ACCEPT='application/fhir+xml')

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response['Content-Type'], 'application/fhir+json')
                OperationOutcome.model_validate_json(response.content)
                self.assertEqual(outcome_issue(response), 'error|invalid|invalid-data')


@override_settings(FHIR_SUBDOMAIN=None, REQUIRE_AUTHENTICATION=False,
                   DEBUG=False, DEBUG_PROPAGATE_EXCEPTIONS=False)
class MediaTypeParsingFailureTest(TestCase):
    """Malformed MIME parameters remain client errors through the complete middleware stack."""

    def assert_bad_request_outcome(self, response):
        """Malformed media types always use safe FHIR JSON, including when XML was requested."""
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response['Content-Type'], 'application/fhir+json')
        OperationOutcome.model_validate_json(response.content)
        self.assertEqual(outcome_issue(response), 'error|invalid|invalid-data')

    def test_unknown_accept_encoding_on_unknown_path_is_a_400_json_outcome(self):
        """An unrouted path must not fail again while negotiating its error response."""
        response = APIClient(raise_request_exception=False).get(
            '/fhir/missing', HTTP_ACCEPT="application/fhir+xml; foo*=bad''%41")

        self.assert_bad_request_outcome(response)

    def test_unknown_accept_encoding_on_routed_path_is_a_400_json_outcome(self):
        """Initial view negotiation rejects the same malformed Accept as middleware negotiation."""
        client = APIClient(raise_request_exception=False)
        for path in ('/fhir/metadata', '/fhir/metadata?_format=xml'):
            for accept in ("application/fhir+xml; foo*=bad''%41", "text/html; foo*=bad''%41, application/xml"):
                with self.subTest(path=path, accept=accept):
                    response = client.get(path, HTTP_ACCEPT=accept)

                    self.assert_bad_request_outcome(response)

    def test_unknown_content_type_encoding_on_post_is_a_400_json_outcome(self):
        """Use the production request class so Content-Type parsing reaches the middleware stack."""
        client = APIClient(raise_request_exception=False)
        with patch('django.test.client.WSGIRequest', application.request_class):
            for path in ('/fhir/missing', '/fhir/CodeSystem/$lookup'):
                with self.subTest(path=path):
                    response = client.post(
                        path, b'{"resourceType":"Parameters"}',
                        content_type="application/fhir+json; foo*=bad''%41", HTTP_ACCEPT='application/fhir+xml')

                    self.assert_bad_request_outcome(response)

    @override_settings(DATA_UPLOAD_MAX_NUMBER_FIELDS=1000)
    def test_too_many_query_fields_with_charset_are_a_400_json_outcome(self):
        """Query parsing in the production request's encoding setter remains a client error."""
        query = '&'.join(['x='] * 1001)
        client = APIClient(raise_request_exception=False)
        with patch('django.test.client.WSGIRequest', application.request_class):
            response = client.get(
                f'/fhir/metadata?{query}', content_type='application/fhir+json; charset=utf-8',
                HTTP_ACCEPT='application/fhir+xml')

        self.assert_bad_request_outcome(response)

    def test_unknown_charset_name_is_ignored_as_django_does(self):
        """An unknown charset name was never an error: Django ignores it and decodes with the default."""
        client = APIClient(raise_request_exception=False)
        with patch('django.test.client.WSGIRequest', application.request_class):
            response = client.get('/fhir/metadata', content_type='application/fhir+json; charset=not-a-charset')

        self.assertEqual(response.status_code, 200)


    def test_non_text_charset_with_query_is_a_400_json_outcome(self):
        """A failed charset is cleared and cannot break error rendering on an unknown path."""
        client = APIClient(raise_request_exception=False)
        with patch('django.test.client.WSGIRequest', application.request_class):
            response = client.get(
                '/fhir/missing?x=1', content_type='application/fhir+json; charset=base64',
                HTTP_ACCEPT='application/fhir+xml')

        self.assert_bad_request_outcome(response)
        self.assertIsNone(response.wsgi_request.encoding)


class ProductionRequestOffFhirPathsTest(SimpleTestCase):
    """Off a FHIR path, the production request class reads Content-Type exactly as Django's own does."""

    @staticmethod
    def environ(path, content_type):
        return {'REQUEST_METHOD': 'POST', 'PATH_INFO': path, 'CONTENT_TYPE': content_type, 'CONTENT_LENGTH': '2',
                'wsgi.input': BytesIO(b'{}'), 'SERVER_NAME': 'testserver', 'SERVER_PORT': '80',
                'wsgi.url_scheme': 'http'}

    def test_a_malformed_content_type_off_a_fhir_path_fails_as_in_django(self):
        for path in ('/orgs/CIEL/sources/', '/user/sources/CodeSystem/'):
            for request_class in (WSGIRequest, application.request_class):
                with self.assertRaisesMessage(LookupError, 'unknown encoding: bad'):
                    request_class(self.environ(path, "application/json; foo*=bad''%41"))

    def test_a_non_text_charset_off_a_fhir_path_is_kept_as_in_django(self):
        request = application.request_class(self.environ('/orgs/CIEL/sources/', 'application/json; charset=base64'))

        self.assertEqual(request.encoding, 'base64')
        self.assertFalse(hasattr(request, 'fhir_content_type_error'))


@override_settings(**ANONYMOUS_ACCESS_OFF)
class OuterMiddlewareFailureTest(TestCase):
    """An outer middleware failing on a FHIR path (the sign-in provider down) is not a 5xx."""

    @patch('core.middlewares.middlewares.OCLAuthentication.authenticate',
           side_effect=requests.exceptions.ConnectionError('sign-in provider unreachable'))
    def test_an_outer_middleware_error_on_a_fhir_path_is_a_4xx_outcome(self, _authenticate):
        client = APIClient(raise_request_exception=False)
        with self.assertLogs('django.request', level='ERROR'):
            response = client.get('/orgs/CIEL/CodeSystem/$lookup?system=http://x&code=1', HTTP_AUTHORIZATION='Bearer x')

        self.assertEqual(response.status_code, 422)
        self.assertEqual(outcome_issue(response), 'error|exception|invalid-data')

        with self.assertLogs('django.request', level='ERROR'):
            response = client.get('/orgs/CIEL/sources/', HTTP_AUTHORIZATION='Bearer x')

        self.assertEqual(response.status_code, 500)  # other paths keep Django's answer
        self.assertEqual(json.loads(response.content), {'error': 'Server Error (500)'})


@override_settings(REQUIRE_AUTHENTICATION=True, APPROVED_ANONYMOUS_CLIENTS=[], APPROVED_ANONYMOUS_API_KEYS=[],
                   APPROVED_ANONYMOUS_IPS=[])
class RequireAuthenticationOnFhirPathsTest(SimpleTestCase):
    factory = RequestFactory()

    def answer(self, path, **headers):
        request = self.factory.get(path, **headers)
        request.user = AnonymousUser()
        return RequireAuthenticationMiddleware(lambda request: HttpResponse('ok'))(request)

    def test_anonymous_access_to_an_owner_base_is_a_403_outcome(self):
        response = self.answer('/orgs/CIEL/CodeSystem/$lookup?system=x&code=1')

        self.assertEqual(response.status_code, 403)
        self.assertEqual(outcome_issue(response), 'error|login|invalid-data')
        issue = json.loads(response.content)['issue'][0]
        self.assertEqual(issue['details']['text'], RequireAuthenticationMiddleware.forbidden_response['detail'])
        self.assertNotIn('diagnostics', issue)

    def test_other_paths_keep_their_json_403(self):
        response = self.answer('/orgs/CIEL/sources/')

        self.assertEqual(response.status_code, 403)
        self.assertEqual(json.loads(response.content), RequireAuthenticationMiddleware.forbidden_response)

    def test_anonymous_access_to_the_global_base_is_a_403_outcome(self):
        for path in ('/fhir/CodeSystem/$lookup?system=x&code=1', '/fhir/CodeSystem/', '/fhir/CodeSystem/6885',
                     '/fhir/ValueSet/$expand?url=x', '/fhir/ConceptMap/$translate', '/fhir/$versions',
                     '/fhir/metadata/../CodeSystem/', '/fhir/metadata/CodeSystem/', '/fhir/metadataX',
                     '/fhir/metadata//', '/fhir//'):
            with self.subTest(path=path):
                response = self.answer(path)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(outcome_issue(response), 'error|login|invalid-data')

    def test_the_global_base_capability_statement_stays_open(self):
        """A FHIR client reads it before it signs in."""
        for path in ('/fhir/metadata', '/fhir/metadata/', '/fhir/metadata?mode=terminology', '/fhir/', '/fhir'):
            with self.subTest(path=path):
                self.assertEqual(self.answer(path).content, b'ok')

    def test_an_owner_base_capability_statement_still_needs_a_token(self):
        self.assertEqual(self.answer('/orgs/CIEL/metadata').status_code, 403)

    def test_no_generic_exemption_opens_an_owner_base(self):
        for path in ('/users/login/metadata', '/users/login/CodeSystem/', '/users/signup/ValueSet/x/$expand',
                     '/users/api-token/ConceptMap/'):
            with self.subTest(path=path):
                response = self.answer(path)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(outcome_issue(response), 'error|login|invalid-data')

    def test_a_refused_sign_in_on_a_fhir_path_is_an_outcome(self):
        middleware = RequireAuthenticationMiddleware(lambda request: HttpResponse('ok'))
        middleware.is_request_allowed = lambda request: (_ for _ in ()).throw(DeactivatedAccountLoginRefused())

        request = self.factory.get('/orgs/CIEL/CodeSystem/', HTTP_AUTHORIZATION='Bearer x')
        response = middleware(request)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response['WWW-Authenticate'], 'Bearer realm="api"')
        self.assertEqual(outcome_issue(response), 'error|login|invalid-data')

        response = middleware(self.factory.get('/orgs/CIEL/sources/', HTTP_AUTHORIZATION='Bearer x'))
        self.assertEqual(response.status_code, 401)
        self.assertIn('detail', json.loads(response.content))


@override_settings(FHIR_SUBDOMAIN='fhir', **ANONYMOUS_ACCESS_OFF)
class TokensAtTheGlobalBaseTest(OCLTestCase):
    """
    On the FHIR host with anonymous access off, the whole middleware stack lets an OCL API token or a sign-in bearer
    token through to the global base, GET and POST, and answers no token or a bad one with a 403 outcome
    (OpenConceptLab/ocl_online#795).
    """
    system = 'https://CIELterminology.org'
    host = 'fhir.example.org'

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        set_registry_toggle(False)  # as in production
        cls.user = UserProfileFactory(username='fhir-caller')
        org = OrganizationFactory(mnemonic='CIEL')
        head = source(org, 'CIEL', canonical_url=cls.system)
        release = source(org, 'CIEL', 'v1', released=True, canonical_url=cls.system)
        ConceptFactory(parent=head, mnemonic='117053', sources=[release])

    def setUp(self):
        super().setUp()
        self.client = APIClient(HTTP_HOST=self.host)

    def lookup(self, **headers):
        return self.client.get('/fhir/CodeSystem/$lookup', {'system': self.system, 'code': '117053'}, **headers)

    def post_lookup(self, **headers):
        return self.client.post(
            '/fhir/CodeSystem/$lookup', json.dumps({'resourceType': 'Parameters', 'parameter': [
                {'name': 'system', 'valueUri': self.system}, {'name': 'code', 'valueCode': '117053'}]}),
            content_type='application/fhir+json', **headers)

    def assert_answered_for_the_user(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(json.loads(response.content)['resourceType'], 'Parameters')
        self.assertEqual(response[REQUEST_USER_HEADER], 'fhir-caller')

    def assert_refused(self, response):
        self.assertEqual(response.status_code, 403)
        self.assertEqual(outcome_issue(response), 'error|login|invalid-data')

    def test_an_api_token_is_answered(self):
        """With and without sign-in (SSO) on: an OCL API token is checked as one either way."""
        token = f'Token {self.user.get_token()}'

        for sso in ({}, {'TEST_MODE': False, 'OIDC_SERVER_URL': 'https://sso.example.org'}):
            with self.subTest(sso=bool(sso)), self.settings(**sso):
                self.assert_answered_for_the_user(self.lookup(HTTP_AUTHORIZATION=token))
                self.assert_answered_for_the_user(self.post_lookup(HTTP_AUTHORIZATION=token))

    def test_a_sign_in_bearer_token_is_answered(self):
        """A Keycloak access token, checked by the sign-in service's authentication class."""
        user = self.user

        class SignInAuthentication(BaseAuthentication):
            def authenticate(self, request):
                if get_authorization_header(request) == b'Bearer valid-sign-in-token':
                    return user, None
                raise AuthenticationFailed('Invalid token')

        sign_in = SimpleNamespace(
            authentication_class=SignInAuthentication, token_type='Bearer', authentication_backend_class=ModelBackend)
        with self.settings(TEST_MODE=False), patch('core.services.auth.core.AuthService.get', return_value=sign_in):
            self.assert_answered_for_the_user(self.lookup(HTTP_AUTHORIZATION='Bearer valid-sign-in-token'))
            self.assert_answered_for_the_user(self.post_lookup(HTTP_AUTHORIZATION='Bearer valid-sign-in-token'))
            self.assert_refused(self.lookup(HTTP_AUTHORIZATION='Bearer expired-sign-in-token'))

    def test_a_token_with_a_signed_in_session_is_answered(self):
        """A token still works for a caller that also sends a signed-in session cookie."""
        self.client.force_login(self.user)

        with self.settings(TEST_MODE=False):
            self.assert_answered_for_the_user(self.lookup(HTTP_AUTHORIZATION=f'Token {self.user.get_token()}'))

    def test_no_token_or_a_bad_one_is_a_403_outcome(self):
        for headers in ({}, {'HTTP_AUTHORIZATION': 'Token not-a-token'}):
            with self.subTest(headers=headers):
                self.assert_refused(self.lookup(**headers))
                self.assert_refused(self.post_lookup(**headers))

    def test_the_capability_statement_needs_no_token(self):
        response = self.client.get('/fhir/metadata')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['resourceType'], 'CapabilityStatement')


@patch.dict('rest_framework.throttling.UserRateThrottle.THROTTLE_RATES', {
    'fhir_minute': '5/minute', 'standard_minute': '50/minute', 'standard_day': '500/day'})
@override_settings(ENABLE_THROTTLING=True)
class FhirThrottleHeadersTest(SimpleTestCase):
    """On a FHIR path the remaining-requests header counts the FHIR API's own throttle, and there's no daily one."""
    factory = RequestFactory()

    def test_a_fhir_path_reports_the_fhir_counter(self):
        from core.common.throttling import FhirMinuteThrottle, StandardMinuteThrottle
        from core.middlewares.middlewares import ThrottleHeadersMiddleware
        user = Mock(is_authenticated=True, is_superuser=False, is_guest_group=False, is_core_group=False, pk=7)
        middleware = ThrottleHeadersMiddleware(lambda request: HttpResponse('ok'))

        def respond(path):
            request = self.factory.get(path)
            request.user = user
            return middleware.process_response(request, HttpResponse('ok'))

        with patch.object(FhirMinuteThrottle, 'cache') as fhir_cache, \
                patch.object(StandardMinuteThrottle, 'cache') as standard_cache:
            fhir_cache.get.return_value = [FhirMinuteThrottle().timer()] * 2
            standard_cache.get.return_value = [StandardMinuteThrottle().timer()] * 10
            response = respond('/fhir/CodeSystem/')
            self.assertEqual(response['X-LimitRemaining-Minute'], '3')
            self.assertNotIn('X-LimitRemaining-Day', response)

            fhir_cache.get.return_value = None  # nothing counted yet
            self.assertNotIn('X-LimitRemaining-Minute', respond('/orgs/CIEL/ValueSet/'))
