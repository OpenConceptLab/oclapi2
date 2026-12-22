import logging
import re
import time
from contextlib import suppress

from django.conf import settings
from django.http.response import JsonResponse
from django.utils.deprecation import MiddlewareMixin
from django.core.exceptions import DisallowedHost, SuspiciousOperation
from django.urls import Resolver404, resolve
from pydash import get
from request_logging.middleware import LoggingMiddleware
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request
from rest_framework.views import APIView

from core.capacity.logs import emit
from core.common.authentication import OCLAuthentication
from core.common.constants import VERSION_HEADER, REQUEST_USER_HEADER, RESPONSE_TIME_HEADER, REQUEST_URL_HEADER, \
    REQUEST_METHOD_HEADER
from core.common.exceptions import SSOSignInRefused
from core.common.throttling import FhirMinuteThrottle, ThrottleUtil
from core.common.utils import set_current_user, set_request_url
from core.fhir.constants import FHIR_JSON
from core.fhir.negotiation import is_outcome_response, outcome_response, response_json
from core.fhir.outcomes import issue, operation_outcome, outcome_for_status, report_server_error
from core.fhir.swagger import on_fhir_host
from core.fhir.utils import is_fhir_path
from core.services.analytics_event_emitter import AnalyticsEventEmitter
from core.services.auth.core import AuthService

request_logger = logging.getLogger('request_logger')
fhir_logger = logging.getLogger(__name__)
MAX_BODY_LENGTH = 50000


class BaseMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response


class CustomLoggerMiddleware(LoggingMiddleware):
    """
    django-request-logging: logs each request's method and path, and its status. Request and response bodies are
    logged only with settings.LOG_REQUEST_BODIES; the library would log them at DEBUG, or at ERROR for a 4xx or 5xx
    response. Credential headers (those analytics events redact) are masked.
    """
    def __init__(self, get_response=None):
        super().__init__(get_response)
        # A new list, not += on the library's shared default. The library matches request.headers names exactly, and
        # Django title-cases them ('X-Api-Key').
        self.sensitive_headers = self.sensitive_headers + [
            name.title() for name in AnalyticsEventEmitter.SENSITIVE_HEADERS]
        self.masked_header_names = {name.lower() for name in self.sensitive_headers}

    def __call__(self, request):
        if request.META.get('HTTP_USER_AGENT', '').startswith('ELB-HealthChecker'):
            return self.get_response(request)
        return super().__call__(request)

    def _log_request_body(self, request, logging_context, log_level, cached_request_body):
        if settings.LOG_REQUEST_BODIES:
            super()._log_request_body(request, logging_context, log_level, cached_request_body)

    def _log_resp(self, level, response, logging_context):
        """The library's: a JSON response's headers, now masked, then its body, now only with LOG_REQUEST_BODIES."""
        if not re.match('^application/json', response.get('Content-Type', ''), re.I):
            return
        headers = {
            name: '*****' if name.lower() in self.masked_header_names else value
            for name, value in response.items()
        }
        self.logger.log(level, headers, logging_context)
        if settings.LOG_REQUEST_BODIES:
            body = '(data_stream)' if response.streaming else self._chunked_to_max(response.content)
            self.logger.log(level, body, logging_context)


class FixMalformedLimitParamMiddleware(BaseMiddleware):
    """
    Why this was necessary: https://github.com/OpenConceptLab/ocl_issues/issues/151
    """

    def __call__(self, request):
        to_remove = '?limit=100'
        if request.get_full_path()[-10:] == to_remove and request.method == 'GET':
            query_dict_copy = request.GET.copy()
            for key, value in query_dict_copy.copy().items():
                query_dict_copy[key] = value.replace(to_remove, '')
            if 'limit' not in query_dict_copy:
                query_dict_copy['limit'] = 100
                request.GET = query_dict_copy

        return self.get_response(request)


MAX_CLIENT_LENGTH = 64  # the header is the caller's to set: a long one isn't written whole to every slow line


class SlowRequestLogMiddleware(BaseMiddleware):
    """
    Next to the outermost middleware, so it times the whole request, authentication included. A request taking
    SLOW_REQUEST_LOG_MS or more (0 turns this off) writes one JSON line to the API log, where CloudWatch metric filters
    count slow requests by view. The line has the URL pattern, not the path: a path can carry a user's name or a token.
    It names the client app from X-OCL-CLIENT (oclmap/<version>, oclweb3/<version>), so a filter can count one app's.
    """
    def __call__(self, request):
        start = time.monotonic()
        response = self.get_response(request)
        ms = int((time.monotonic() - start) * 1000)
        if settings.SLOW_REQUEST_LOG_MS and ms >= settings.SLOW_REQUEST_LOG_MS:
            with suppress(Exception):  # a log line never fails the request it describes
                self.log(request, response, ms)
        return response

    @staticmethod
    def log(request, response, ms):
        match = getattr(request, 'resolver_match', None)
        # answered before URL resolution, e.g. by a failure in authentication; the FHIR host serves only FHIR paths
        if match is None:
            with suppress(Resolver404, DisallowedHost):
                if is_fhir_path(request.path) or not on_fhir_host(request):
                    match = resolve(request.path_info, getattr(request, 'urlconf', None))
        view = getattr(match, 'func', None)
        view = getattr(view, 'view_class', view)
        emit({
            'event': 'slow_request',
            'view': getattr(view, '__name__', type(view).__name__) if view else None,
            'route': getattr(match, 'route', None),
            'method': request.method,
            'status': response.status_code,
            'ms': ms,
            'client': request.META.get('HTTP_X_OCL_CLIENT', '').strip()[:MAX_CLIENT_LENGTH] or None,
        })


class ResponseHeadersMiddleware(BaseMiddleware):
    def __call__(self, request):
        start_time = time.time()
        response = self.get_response(request)
        response[VERSION_HEADER] = settings.VERSION
        try:
            response[REQUEST_USER_HEADER] = str(getattr(request, 'user', None))
        except Exception:  # noqa: BLE001 - skip user header when session unavailable (e.g., async context)
            response[REQUEST_USER_HEADER] = ''
        response[RESPONSE_TIME_HEADER] = time.time() - start_time
        response[REQUEST_URL_HEADER] = request.get_full_path() or request.path
        response[REQUEST_METHOD_HEADER] = request.method
        return response


class CurrentUserMiddleware(BaseMiddleware):
    def __call__(self, request):
        set_current_user(lambda self: getattr(request, 'user', None))
        set_request_url(lambda self: request.build_absolute_uri())
        response = self.get_response(request)
        return response


class TokenAuthMiddleWare(BaseMiddleware):
    def __call__(self, request):
        if not AuthService.is_valid_django_token(request):
            authorization_header = request.META.get('HTTP_AUTHORIZATION')
            token = request.session.get("oidc_access_token")
            token_type = AuthService.get().token_type  # Bearer or Token
            if authorization_header:
                if token_type not in authorization_header:
                    request.META['HTTP_AUTHORIZATION'] = authorization_header.replace(
                        'Token', token_type).replace('Bearer', token_type)
            elif token:
                request.META['HTTP_AUTHORIZATION'] = f'{token_type} {token}'

        response = self.get_response(request)
        return response


class RequireAuthenticationMiddleware(BaseMiddleware):
    """Block anonymous API access unless the request matches an approved bypass."""

    exempt_path_prefixes = (
        '/healthcheck/',
        '/users/api-token/',
        '/users/login/',
        '/users/logout/',
        '/users/signup/',
        '/users/password/reset/',
        '/users/oidc/',
        '/oidc/',
        '/swagger',
        '/redoc/',
        '/admin/',
    )
    exempt_exact_paths = {
        '/',
        '/version',
        '/changelog',
        '/feedback',
        '/toggles',
        '/locales',
        '/events',
    }
    # the global FHIR base's CapabilityStatement, which a FHIR client reads before it signs in, matched as routed (and
    # /fhir, which Django redirects to /fhir/); the rest of the FHIR API needs a token like any other path
    # (OpenConceptLab/ocl_online#795)
    fhir_capability_paths = {'/fhir', '/fhir/', '/fhir/metadata', '/fhir/metadata/'}
    # a user's email verification (also without its slash, for Django's redirect) and following list
    exempt_user_paths = re.compile(r'/users/[^/]+/(?:verify/[^/]+/?|following/)')
    forbidden_response = {
        'detail': 'Authentication required. Anonymous API access is disabled.',
        'upgrade_url': 'https://openconceptlab.org/pricing',
    }

    def __call__(self, request):
        """Allow exempt and approved anonymous traffic, otherwise return 403."""
        try:
            is_allowed = self.is_request_allowed(request)
        except SSOSignInRefused as ex:
            # a refused sign-in says why, rather than reading as anonymous access (ocl_online#339)
            headers = {'WWW-Authenticate': 'Bearer realm="api"'}
            if is_fhir_path(request.path):
                return outcome_response(
                    request, operation_outcome(issue('login', str(ex.detail))), ex.status_code, headers)
            response = JsonResponse({'detail': str(ex.detail)}, status=ex.status_code)
            response['WWW-Authenticate'] = headers['WWW-Authenticate']
            return response

        if is_allowed:
            return self.get_response(request)

        if is_fhir_path(request.path):
            return outcome_response(request, operation_outcome(issue(
                'login', self.forbidden_response['detail'])), 403)
        return JsonResponse(self.forbidden_response, status=403)

    def is_request_allowed(self, request):
        """Return whether the current request can bypass authentication enforcement."""
        if request.method == 'OPTIONS':
            return True

        # the web apps' client header opens no FHIR path: FHIR callers sign in, or use an approved key or IP
        # (OpenConceptLab/ocl_online#795)
        client_header = not is_fhir_path(request.path) and self.has_approved_client_header(request)
        return self.is_exempt_path(request.path) or client_header or \
            self.has_approved_api_key(request) or self.has_approved_ip(request) or get(
                self.get_authenticated_user(request), 'is_authenticated', False
            )

        # user = self.get_authenticated_user(request)
        # return getattr(user, 'is_authenticated', False)

    @staticmethod
    def get_authenticated_user(request):
        """
        Resolve the authenticated user from either the Django session or the DRF auth stack.

        Django's AuthenticationMiddleware only populates session-backed users. API token and
        OIDC bearer authentication happen later in DRF views, so this middleware must run that
        authentication early when header credentials are present.
        """
        user = getattr(request, 'user', None)
        if getattr(user, 'is_authenticated', False):
            return user

        try:
            auth_result = OCLAuthentication().authenticate(Request(request))
        except SSOSignInRefused:
            raise
        except AuthenticationFailed:
            return user

        if not auth_result:
            return user

        authenticated_user, auth = auth_result
        request.user = authenticated_user
        request.auth = auth
        return authenticated_user

    @classmethod
    def is_exempt_path(cls, path):
        """Return whether a request path must remain accessible to anonymous users."""
        if is_fhir_path(path):  # no generic exemption (e.g. /users/login/) opens a FHIR path
            return path in cls.fhir_capability_paths

        normalized_path = path.rstrip('/') or '/'
        if normalized_path in cls.exempt_exact_paths:
            return True

        if any(path.startswith(prefix) for prefix in cls.exempt_path_prefixes):
            return True

        return bool(cls.exempt_user_paths.fullmatch(path))

    @staticmethod
    def has_approved_client_header(request):
        """Match the configured anonymous allowlist against the X-OCL-CLIENT header."""
        client_name = request.META.get('HTTP_X_OCL_CLIENT', '').strip()
        if not client_name:
            return False

        approved_clients = settings.APPROVED_ANONYMOUS_CLIENTS or set()
        for approved_client in approved_clients:
            if approved_client.endswith('/*'):
                if client_name.startswith(approved_client[:-1]):
                    return True
                continue

            if client_name == approved_client:
                return True

        return False

    @staticmethod
    def has_approved_api_key(request):
        """Match allowlisted anonymous API keys from common request locations."""
        approved_keys = settings.APPROVED_ANONYMOUS_API_KEYS
        if not approved_keys:
            return False

        authorization = request.META.get('HTTP_AUTHORIZATION', '').strip()
        x_api_key = request.META.get('HTTP_X_API_KEY', '').strip()
        tokens = [authorization, x_api_key]
        bearer_token = authorization.split(None, 1)[1].strip() if ' ' in authorization else ''
        if bearer_token:
            tokens.append(bearer_token)

        return any(token and token in approved_keys for token in tokens)

    @staticmethod
    def has_approved_ip(request):
        """Match source IPs using the socket address only."""
        approved_ips = settings.APPROVED_ANONYMOUS_IPS
        if not approved_ips:
            return False

        remote_addr = request.META.get('REMOTE_ADDR', '').strip()
        if not remote_addr:
            return False

        return remote_addr in approved_ips


class FhirErrorMiddleware(BaseMiddleware):
    """
    The outermost middleware (first in MIDDLEWARE). On a FHIR path, an error response that isn't FHIR, from anywhere
    in the stack (an unrouted path, a crash in a view or in another middleware, such as a sign-in provider that
    can't be reached), goes out as an OperationOutcome, and a 5xx as a 422. The stack's headers are kept. Other
    paths are left as they are.
    """
    replaced_headers = ('content-type', 'content-length', 'content-encoding')

    def __call__(self, request):
        if getattr(request, 'fhir_content_type_error', False):
            # Request construction failed: render safe JSON without parsing GET/POST or negotiating again.
            return JsonResponse(outcome_for_status(400), status=400, content_type=FHIR_JSON)
        try:
            response = self.get_response(request)
        except Exception as ex:  # pylint: disable=broad-exception-caught
            # An error that escapes every inner converter (e.g. a logging handler re-reading an over-long query
            # while reporting it): on a FHIR path it still goes out as an OperationOutcome, never a 5xx.
            if not is_fhir_path(request.path):
                raise
            if isinstance(ex, SuspiciousOperation):
                fhir_logger.exception('Unexpected %s answering a FHIR request', type(ex).__name__)
                return outcome_response(request, outcome_for_status(400, None), 400)
            report_server_error(500, ex)
            return outcome_response(request, outcome_for_status(500, None), 500)
        if response.status_code < 400 or not is_fhir_path(request.path) or is_outcome_response(response):
            return response
        if response.status_code == 404:  # nothing is routed there
            outcome = operation_outcome(issue('not-found', f'Unknown FHIR path: {request.method} {request.path}'))
        else:  # a server error's own message isn't passed on
            outcome = outcome_for_status(
                response.status_code, response_json(response) if response.status_code < 500 else None)
            if response.status_code >= 500 and not getattr(response, '_has_been_logged', False):
                report_server_error(response.status_code)  # one Django logged has reached Errbit already
        headers = {key: value for key, value in response.items() if key.lower() not in self.replaced_headers}
        return outcome_response(request, outcome, response.status_code, headers)


class FhirMiddleware(BaseMiddleware):
    """
    Keeps FHIR on the FHIR host when FHIR_SUBDOMAIN is set: FHIR resource paths 404 elsewhere, and other paths 404 on
    the FHIR host, each with an OperationOutcome.
    """
    documentation_paths = ('/swagger/', '/swagger.json', '/swagger.yaml')  # the FHIR host's own Swagger

    def __call__(self, request):
        fhir_path = is_fhir_path(request.path)
        if settings.FHIR_SUBDOMAIN:
            fhir_host = on_fhir_host(request)
            if fhir_host and not fhir_path and request.path.strip('/').split('/')[0] != 'version' and \
                    request.path not in self.documentation_paths:
                return self.not_found(request, 'This path is not part of the FHIR API.')
            if not fhir_host and fhir_path:
                return self.not_found(request, 'The FHIR API is served on its own host.')

        return self.get_response(request)

    @staticmethod
    def not_found(request, message):
        return outcome_response(request, operation_outcome(issue('not-found', message)), 404)


class ThrottleHeadersMiddleware(MiddlewareMixin):
    match_throttled_paths = ['$match', '/concepts/$match/']

    def is_match_throttled_path(self, path):
        for match_path in self.match_throttled_paths:
            if match_path in path:
                return True
        return False

    def process_response(self, request, response):
        if is_fhir_path(request.path):  # the FHIR API's own counter, the same for every caller
            remaining = ThrottleUtil.get_limit_remaining(FhirMinuteThrottle(), request, APIView())
            if remaining is not None:
                response['X-LimitRemaining-Minute'] = remaining
            return response
        if request.path.rstrip("/") not in ['', '/swagger', '/redoc', '/version']:
            view = APIView()
            throttles = ThrottleUtil.get_match_throttles_by_user_plan(request.user) if self.is_match_throttled_path(
                request.path
            ) else ThrottleUtil.get_throttles_by_user_plan(request.user)
            if not throttles:
                return response

            if minute_limit := ThrottleUtil.get_limit_remaining(throttles[0], request, view):
                response['X-LimitRemaining-Minute'] = minute_limit
                response['X-LimitRemaining-Day'] = ThrottleUtil.get_limit_remaining(throttles[1], request, view)

        return response


class AnalyticsMiddleware(BaseMiddleware):
    def __call__(self, request):
        start = time.monotonic()
        response = self.get_response(request)
        path = request.path

        # /users/signup/ and /users/logout/ are tracked — they're real
        # user-intent events (top-of-funnel + session-end signal). Login
        # tracking was added previously via ocl_online#55.
        ignore_any_under_paths = []
        ignore_paths = [
            '', '/swagger', '/redoc', '/version', '/toggles', '/users/oidc/code-exchange', '/favicon.ico',
            '/users/api-token', '/users/password/reset', '/user',
        ]
        if path.rstrip("/") not in ignore_paths and not any(path.startswith(p) for p in ignore_any_under_paths):
            duration_ms = int((time.monotonic() - start) * 1000)
            AnalyticsEventEmitter(request, response, duration_ms).emit()
        return response
