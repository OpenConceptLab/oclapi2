"""
What the FHIR metadata says, version-neutral, built from the code: core.fhir.adapters.r4 writes it as R4's
CapabilityStatement, TerminologyCapabilities and $versions Parameters.

- The routes: what a base offers is what the URL configuration routes under it (/fhir/, /orgs/{org}/ or
  /users/{user}/). A resource type's search route (a FhirSearchMixin view) is its search-type interaction, its
  instance route (a FhirReadMixin view) its read, and each $operation route to a FhirOperationView, at the type or
  instance level, one of its operations; a $operation route directly under the base is a system operation. Routing a
  view lists it; nothing else does, but for $batch-validate-code (UNLISTED_OPERATIONS).
- The search parameters are the search's own (core.fhir.search's PARAMETERS and STRING_FIELDS).
- The FHIR versions are those the fhirVersion MIME parameter negotiates (core.fhir.negotiation): R4, 4.0.
- The software is the OCL API and its version, and in the CapabilityStatement its release date: when its image was
  built (set_build_version.sh stamps it), or in a checkout, which has none, when its version file (core/__init__.py)
  was last written, the same for every process. The base URL is the request's. Each statement's url is where the base
  serves it, and its version the software's.
- Security: an OCL API token (Authorization: Token), and an OpenID Connect access token where single sign-on is set up
  (core.common.authentication); cors when django-cors-headers allows any origin, or names some, on every route the
  statement lists (its CORS_URLS_REGEX).
- The terminology ecosystem IG's features: CodeSystemAsParameter, whether the operations use CodeSystems passed in
  tx-resource (they do: core.fhir.engine), and the newest release of the IG's test cases this build passes, left out
  until one passes in full (TEST_CASES_VERSION).
- TerminologyCapabilities lists each repository a CodeSystem search at the base shows the caller, under the identifier
  the resolver serves it at there: its canonical URL (its HEAD's) when the resolver picks it for that URL (with the URL
  registry when the toggle is on), else its OCL path as a CodeSystem; as resolve() serves them were the repositories
  the caller isn't shown missing (core.fhir.resolve's served_repositories), so a hidden repository changes nothing in
  it. Each with its released versions as stored, newest first, and the default, the one served without a version.
  Under a canonical URL, after the repository's own, the releases of the other repositories with it the base shows
  that the operations serve by name there (a version named resolves to its holder). A fixed number of queries,
  bounded as a search's are (FHIR_SEARCH_TIMEOUT_MS; past it the list is too costly, a 422).
- The routed operations' contracts fill TerminologyCapabilities' blocks: $translate finds the map from the code's
  system (core.fhir.ops.translate), so it needs none; $expand pages, with offset and count, and takes the inputs its
  contract reads or satisfies (core.fhir.ops.expand's listed_parameters): the engine's only while
  FHIR_WORKSPACE_TOGGLE is on, read for each request.
"""
import os
import re
from datetime import datetime, timezone as utc
from functools import lru_cache

from corsheaders.conf import conf as cors
from django.urls import URLResolver, get_resolver
from django.utils import timezone

import core
from core import API_BUILD_DATE, __version__
from core.fhir.constants import CODE_SYSTEMS_TOO_COSTLY, RESOURCE_TYPES
from core.fhir.mixins import FhirOperationView, FhirReadMixin, FhirSearchMixin, FhirViewMixin
from core.fhir.negotiation import FhirVersioning
from core.fhir.ops.expand import listed_parameters
from core.fhir.resolve import FhirResolver
from core.fhir.search import PARAMETERS, STRING_FIELDS, within_search_timeout
from core.fhir.utils import fhir_base_url, namespace_of
from core.services.auth.core import AuthService

SOFTWARE = {'name': 'OCL API', 'version': __version__}
# The terminology ecosystem IG's features, by the definition its test cases (1.11.0's capstmt.json) look for
CODE_SYSTEM_AS_PARAMETER_FEATURE = 'http://hl7.org/fhir/uv/tx-ecosystem/FeatureDefinition/CodeSystemAsParameter'
TEST_CASES_VERSION_FEATURE = 'http://hl7.org/fhir/uv/tx-tests/FeatureDefinition/test-version'
CODE_SYSTEM_AS_PARAMETER = True  # whether the operations use CodeSystems passed in tx-resource (core.fhir.engine)
TEST_CASES_VERSION = None  # the newest release of the IG's test cases this build passes in full: none yet
FORMATS = [renderer.media_type for renderer in FhirViewMixin.renderer_classes if 'fhir' in renderer.media_type]
OWNER_BASES = {'orgs': 'org', 'users': 'user'}  # the owner bases' first segment, and the route kwarg naming the owner
INTERACTIONS = {'read': FhirReadMixin, 'search-type': FhirSearchMixin}  # in R4's order, by the view serving each
# Routed operations the statement leaves out: $batch-validate-code has no R4 OperationDefinition, and the IG's test
# cases (capstmt.json) expect each resource type to list exactly the operations FHIR defines
UNLISTED_OPERATIONS = ('batch-validate-code',)
CONVERTER = re.compile(r'<(?:\w+:)?(\w+)>')  # a route's <converter:name> segment
# What TerminologyCapabilities says of an operation the base routes, by its block: its contract, as the request finds it
OPERATION_BLOCKS = {
    ('ConceptMap', 'translate'): lambda: ('translation', {'needsMap': False}),
    ('ValueSet', 'expand'): lambda: ('expansion', {
        'paging': True, 'parameter': [{'name': name} for name in listed_parameters()]}),
}


def routes(resolver, prefix=''):
    """(route, view class) for every route of a URL configuration, its includes followed."""
    for pattern in resolver.url_patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from routes(pattern, route)
        else:
            yield route, getattr(pattern.callback, 'view_class', None)


def base_of(route):
    """(the base, the route's segments under it) of a route under a FHIR base: None for /fhir/, else the owner kwarg
    ('org' or 'user'). (False, None) for any other route."""
    segments = route.strip('/').split('/')
    if segments[0] == 'fhir':
        return None, segments[1:]
    converter = CONVERTER.fullmatch(segments[1]) if len(segments) > 1 else None
    if segments[0] in OWNER_BASES and converter and converter[1] == OWNER_BASES[segments[0]]:
        return converter[1], segments[2:]
    return False, None


def is_view(view, kind):
    return isinstance(view, type) and issubclass(view, kind)


def offering(segments, view):
    """
    What a route under a base offers, from its segments under the base and its view: ('$', name) for a system
    operation, (resource type, 'interaction', code) or (resource type, 'operation', name), else None.
    """
    resource_type, *rest = segments
    if not rest and resource_type.startswith('$') and is_view(view, FhirOperationView):
        return '$', resource_type[1:]
    if resource_type not in RESOURCE_TYPES:
        return None
    instance = bool(rest) and bool(CONVERTER.fullmatch(rest[0]))
    rest = rest[1:] if instance else rest
    interaction = 'read' if instance else 'search-type'
    if not rest and is_view(view, INTERACTIONS[interaction]):
        return resource_type, 'interaction', interaction
    if len(rest) == 1 and rest[0].startswith('$') and is_view(view, FhirOperationView) and \
            rest[0][1:] not in UNLISTED_OPERATIONS:
        return resource_type, 'operation', rest[0][1:]
    return None


@lru_cache(maxsize=None)
def started():
    """When this process first described the service: what the statements describe was deployed then."""
    return timezone.now().replace(microsecond=0).isoformat()


@lru_cache(maxsize=None)
def routed(resolver):
    """
    {base: (resources, system operations)} for a URL configuration: each base's resource types in route order, each
    with its interactions (in R4's order) and its operations (in route order), and the base's own operations.
    """
    found = {}
    for route, view in routes(resolver):
        fhir_base, segments = base_of(route)
        offer = offering(segments, view) if fhir_base is not False and segments and segments[0] else None
        if offer:
            resources, system = found.setdefault(fhir_base, ({}, []))
            if offer[0] == '$':
                system.append(offer[1])
            else:
                resources.setdefault(offer[0], {'interaction': [], 'operation': []})[offer[1]].append(offer[2])
    return {fhir_base: (
        [{'type': resource_type, 'interactions': [code for code in INTERACTIONS if code in resource['interaction']],
          'operations': unique(resource['operation'])} for resource_type, resource in resources.items()],
        unique(system)) for fhir_base, (resources, system) in found.items()}


def unique(items):
    return list(dict.fromkeys(items))


def offered(kwargs):
    """(resources, system operations) the base `kwargs` names routes."""
    kind = next((kind for kind in OWNER_BASES.values() if (kwargs or {}).get(kind)), None)
    return routed(get_resolver()).get(kind, ([], []))


def described(request, kwargs, statement):
    """
    What both statements say of the service: the base URL, where the base serves the statement (`statement`, under
    the base), its version, when it was deployed, and the software.
    """
    url = fhir_base_url(request, kwargs)
    return {'url': url, 'statement': f'{url}/{statement}', 'version': __version__, 'date': started(),
            'software': SOFTWARE}


@lru_cache(maxsize=None)
def release_date():
    """When this build was released: its image's build time as set_build_version.sh stamps it, else (a checkout) when
    its version file was last written."""
    return API_BUILD_DATE or datetime.fromtimestamp(
        int(os.path.getmtime(core.__file__)), utc.utc).isoformat()


def security(kwargs, resources, system):
    """How a caller authenticates (core.common.authentication), and whether django-cors-headers answers cross-origin
    calls, from any origin or from named ones, on every route the statement lists at the base (its CORS_URLS_REGEX):
    the metadata, each resource type's search and read, its operations at the type and instance level, and the system
    operations, each with and without a trailing slash."""
    base = namespace_of(kwargs) or '/fhir/'
    paths = [f'{base}metadata', *(f'{base}${name}' for name in system)]
    for resource in resources:
        paths += [f"{base}{resource['type']}{rest}" for rest in (
            '', '/id', *(f'{instance}/${name}' for name in resource['operations'] for instance in ('', '/id')))]
    return {'cors': all(re.match(cors.CORS_URLS_REGEX, path + slash) for path in paths for slash in ('', '/')) and bool(
                cors.CORS_ALLOW_ALL_ORIGINS or cors.CORS_ALLOWED_ORIGINS or cors.CORS_ALLOWED_ORIGIN_REGEXES),
            'services': [*(['OAuth'] if AuthService.is_sso_enabled() else []), 'token']}


def features():
    """[(definition, value)]: the terminology ecosystem IG's features the CapabilityStatement declares."""
    return [*([(TEST_CASES_VERSION_FEATURE, TEST_CASES_VERSION)] if TEST_CASES_VERSION else []),
            (CODE_SYSTEM_AS_PARAMETER_FEATURE, CODE_SYSTEM_AS_PARAMETER)]


def capability_statement(request, kwargs):
    """The CapabilityStatement of the base `kwargs` names, as the routes under it make it."""
    resources, system = offered(kwargs)
    return {
        **described(request, kwargs, 'metadata'),
        # a TerminologyCapabilities' software has no release date
        'software': {**SOFTWARE, 'releaseDate': release_date()},
        'features': features(),
        'security': security(kwargs, resources, system),
        'formats': FORMATS,
        'resources': [{
            **resource,
            'search_parameters': [*PARAMETERS[resource['type']], *STRING_FIELDS]
            if 'search-type' in resource['interactions'] else []} for resource in resources],
        'operations': system,
    }


def versions(parameters, resolver, instance=None):  # pylint: disable=unused-argument
    """
    $versions: the FHIR versions the fhirVersion MIME parameter accepts, as major.minor (4.0 and 4.0.1 are R4, 4.0),
    and the one served when a request names none.
    """
    return {'versions': unique('.'.join(version.split('.')[:2]) for version in FhirVersioning.allowed_versions),
            'default': FhirVersioning.default_version}


def code_systems(resolver):
    """
    [{url, versions, default}] for each repository a CodeSystem search at the base shows the caller, under the
    identifier the resolver serves it at (core.fhir.resolve's served_repositories): its released versions, newest
    first, as they are stored (each a business version, as R4 lists them), and the one served without a version, the
    newest live one.
    """
    listed = []
    for identifier, rows in sorted(resolver.served_repositories(), key=lambda item: item[0]):
        default = next((version for version, retired in rows if not retired), None)
        if default is not None:
            listed.append({'url': identifier, 'versions': [version for version, _ in rows], 'default': default})
    return listed


def terminology_capabilities(request, kwargs):
    """The TerminologyCapabilities of the base `kwargs` names, for the request's user."""
    resolver = FhirResolver(kwargs, request.user)
    resources, _ = offered(kwargs)
    operations = {(resource['type'], name) for resource in resources for name in resource['operations']}
    return {
        **described(request, kwargs, 'metadata?mode=terminology'),
        'code_systems': within_search_timeout(lambda: code_systems(resolver), CODE_SYSTEMS_TOO_COSTLY),
        **dict(block() for operation, block in OPERATION_BLOCKS.items() if operation in operations),
    }
