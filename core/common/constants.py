import re

HEAD = 'HEAD'
TEMP = '--TEMP--'
TEMP_PREFIX = f"{TEMP}-"


NAMESPACE_CHARS = r'a-zA-Z0-9\-\.\_\@'
NAMESPACE_PATTERN = r'[' + NAMESPACE_CHARS + r']+'
NAMESPACE_REGEX = re.compile(r'^' + NAMESPACE_PATTERN + '$')
# matches a single character that is not allowed in a mnemonic
NAMESPACE_INVALID_CHAR_REGEX = re.compile(r'[^' + NAMESPACE_CHARS + r']')
CONSECUTIVE_HYPHENS_REGEX = re.compile(r'-{2,}')

ACCESS_TYPE_VIEW = 'View'
# Retired: no longer stored, incoming 'Edit' is saved as 'View'.
RETIRED_ACCESS_TYPE_EDIT = 'Edit'
ACCESS_TYPE_NONE = 'None'
DEFAULT_ACCESS_TYPE = ACCESS_TYPE_VIEW
ACCESS_TYPE_CHOICES = ((ACCESS_TYPE_VIEW, 'View'),
                       (ACCESS_TYPE_NONE, 'None'))
ROLE_ADMIN = 'admin'
ROLE_MEMBER = 'member'
ROLE_CHOICES = ((ROLE_ADMIN, 'Admin'),
                (ROLE_MEMBER, 'Member'))
ROLE_ADMIN_ID = 1
ROLE_MEMBER_ID = 2
ROLE_ID_BY_NAME = {
    ROLE_ADMIN: ROLE_ADMIN_ID,
    ROLE_MEMBER: ROLE_MEMBER_ID,
}
ROLES = tuple(ROLE_ID_BY_NAME)
SUPER_ADMIN_USER_ID = 1
OCL_ORG_ID = 1
VERBOSE_PARAM = 'verbose'
RAW_PARAM = 'raw'
BRIEF_PARAM = 'brief'
CHECKSUMS_PARAM = 'checksums'
UPDATED_SINCE_PARAM = 'updatedSince'
UPDATED_BY_USERNAME_PARAM = 'updatedBy'
LAST_LOGIN_SINCE_PARAM = 'lastLoginSince'
LAST_LOGIN_BEFORE_PARAM = 'lastLoginBefore'
DATE_JOINED_SINCE_PARAM = 'dateJoinedSince'
DATE_JOINED_BEFORE_PARAM = 'dateJoinedBefore'
RELEASED_PARAM = 'released'
OWNER_URL_PARAM = 'ownerUrl'
ANY_CONCEPT_VERSION_PARAM = 'anyConceptVersion'
PROCESSING_PARAM = 'processing'
ISO_639_1 = 'ISO 639-1'
NA = 'n/a'
YES = 'yes'
NO = 'no'
DEFAULT_VALIDATION_SCHEMA = 'None'
OPENMRS_VALIDATION_SCHEMA = 'OpenMRS'
VALIDATION_SCHEMAS = ((DEFAULT_VALIDATION_SCHEMA, DEFAULT_VALIDATION_SCHEMA),
                      (OPENMRS_VALIDATION_SCHEMA, OPENMRS_VALIDATION_SCHEMA))
LOOKUP_CONCEPT_CLASSES = ['Concept Class', 'Datatype', 'NameType', 'DescriptionType', 'MapType', 'Locale']
REFERENCE_VALUE_SOURCE_MNEMONICS = ['Classes', 'Datatypes', 'NameTypes', 'DescriptionTypes', 'Locales']
FIVE_MINS = 5 * 60
INCLUDE_RETIRED_PARAM = 'includeRetired'
INCLUDE_MAPPINGS_PARAM = 'includeMappings'
INCLUDE_SEARCH_META_PARAM = 'includeSearchMeta'
INCLUDE_FOLLOWERS = 'includeFollowers'
INCLUDE_FOLLOWING = 'includeFollowing'
INCLUDE_CONCEPTS_PARAM = 'includeConcepts'
INCLUDE_EXTRAS_PARAM = 'includeExtras'
INCLUDE_PARENT_CONCEPTS = 'includeParentConcepts'
INCLUDE_CHILD_CONCEPTS = 'includeChildConcepts'
INCLUDE_HIERARCHY_PATH = 'includeHierarchyPath'
INCLUDE_PARENT_CONCEPT_URLS = 'includeParentConceptURLs'
INCLUDE_CHILD_CONCEPT_URLS = 'includeChildConceptURLs'
INCLUDE_INVERSE_MAPPINGS_PARAM = 'includeInverseMappings'
INCLUDE_SUBSCRIBED_ORGS = 'includeSubscribedOrgs'
INCLUDE_PINS = 'includePins'
INCLUDE_CLIENT_CONFIGS = 'includeClientConfigs'
INCLUDE_OVERVIEW = 'includeOverview'
INCLUDE_CREATOR_PINS = 'includeCreatorPins'
INCLUDE_HIERARCHY_ROOT = 'includeHierarchyRoot'
INCLUDE_SUMMARY = 'includeSummary'
INCLUDE_EXTERNAL_EXPORTS = 'includeExternalExports'
INCLUDE_LOGS = 'includeLogs'
INCLUDE_STATES = 'includeStates'
INCLUDE_HEALTH = 'includeHealth'
INCLUDE_TASKS = 'includeTasks'
INCLUDE_VERBOSE_REFERENCES = 'includeReferences'
INCLUDE_AUTH_GROUPS = 'includeAuthGroups'
INCLUDE_CAPABILITIES = 'includeCapabilities'
INCLUDE_INACTIVE = 'includeInactive'
INCLUDE_SOURCE_VERSIONS = 'includeSourceVersions'
INCLUDE_COLLECTION_VERSIONS = 'includeCollectionVersions'
INCLUDE_RESOLVED_REPO_VERSIONS = 'includeResolvedRepoVersions'
INCLUDE_LATEST_RELEASED_VERSION = 'includeLatestReleasedVersion'

# Written onto a repo version's extras when its export finishes. It describes that one
# export, so it must not travel to a new version created from HEAD.
EXPORT_TIME_EXTRA = '__export_time'
VERSION_UNCOPYABLE_EXTRAS = [EXPORT_TIME_EXTRA]
MAPPING_LOOKUP_CONCEPTS = 'lookupConcepts'
MAPPING_LOOKUP_FROM_CONCEPT = 'lookupFromConcept'
MAPPING_LOOKUP_TO_CONCEPT = 'lookupToConcept'
MAPPING_LOOKUP_SOURCES = 'lookupSources'
MAPPING_LOOKUP_FROM_SOURCE = 'lookupFromSource'
MAPPING_LOOKUP_TO_SOURCE = 'lookupToSource'
LIMIT_PARAM = 'limit'
OFFSET_PARAM = 'offset'
FHIR_LIMIT_PARAM = '_count'
LIST_DEFAULT_LIMIT = 25
CSV_DEFAULT_LIMIT = 1000
SEARCH_PARAM = 'q'
INCLUDE_FACETS = 'HTTP_INCLUDEFACETS'
SEARCH_LATEST_REPO_VERSION = 'HTTP_INCLUDESEARCHLATEST'
INCLUDE_SEARCH_STATS = 'HTTP_INCLUDESEARCHSTATS'
FACETS_ONLY = 'facetsOnly'
SEARCH_STATS_ONLY = 'searchStatsOnly'
HTTP_COMPRESS_HEADER = 'HTTP_COMPRESS'
NOT_FOUND = 'Not found.'
OK_MESSAGE = 'ok!'
PERSIST_NEW_ERROR_MESSAGE = "An error occurred while trying to persist new {}."
MUST_SPECIFY_EXTRA_PARAM_IN_BODY = 'Must specify {} param in body.'
SOURCE_PARENT_CANNOT_BE_NONE = 'Source parent cannot be None.'
INVALID_EXPANSION_URL = "Expansion URL doesn't exists"
PARENT_RESOURCE_CANNOT_BE_NONE = 'Parent resource cannot be None.'
CREATOR_CANNOT_BE_NONE = 'Creator cannot be None.'
CANNOT_DELETE_ONLY_VERSION = 'Cannot delete only version.'
BULK_IMPORT_QUEUES_COUNT = 4
MAX_PINS_ALLOWED = 4
CONFIRM_EMAIL_ADDRESS_MAIL_SUBJECT = "Confirm E-mail Address"
PASSWORD_RESET_MAIL_SUBJECT = "Password Reset E-mail"
LATEST = 'latest'
# the literal routes after a repository's URL, which a version id would be read as
RESERVED_VERSION_IDS = frozenset((
    'atom', 'client-configs', 'concepts', 'expansions', 'extras', 'filters', 'hierarchy', LATEST, 'logo',
    'mapped-sources', 'mappings', 'properties', 'references', 'summary', 'versions'))
VERSION_ID_IS_RESERVED = "'{}' can't be a version id: it is a route under the repository's URL."
VERSION_ID_CANNOT_CHANGE = "A version's id can't be changed."
VERSION_HEADER = 'X-OCL-API-VERSION'
REQUEST_USER_HEADER = 'X-OCL-REQUEST-USER'
RESPONSE_TIME_HEADER = 'X-OCL-RESPONSE-TIME'
REQUEST_URL_HEADER = 'X-OCL-REQUEST-URL'
REQUEST_METHOD_HEADER = 'X-OCL-REQUEST-METHOD'
DEPRECATED_API_HEADER = 'X-OCL-API-DEPRECATED'
CHECKSUM_STANDARD_HEADER = 'X-OCL-API-STANDARD-CHECKSUM'
CHECKSUM_SMART_HEADER = 'X-OCL-API-SMART-CHECKSUM'
CREATE_PARENT_VERSION_QUERY_PARAM = 'createParentVersion'
CURRENT_USER = 'CURRENT_USER'
REQUEST_URL = 'REQUEST_URL'
ES_REQUEST_TIMEOUT = 60  # seconds, default is 10
ES_REQUEST_TIMEOUT_ASYNC = 60 * 5  # seconds, default is 10
# ES refused the write but may take it later (overloaded, or index read-only on disk flood-stage): retry, don't fail
ES_RETRYABLE_ERROR_TYPES = ('es_rejected_execution_exception', 'circuit_breaking_exception', 'cluster_block_exception')
ES_TRANSIENT_STATUSES = (408, 429, 500, 502, 503, 504)  # ES busy, down or timed out: worth sending again later
CASCADE_METHOD_PARAM = 'method'
CASCADE_HIERARCHY_PARAM = 'cascadeHierarchy'
CASCADE_MAPPINGS_PARAM = 'cascadeMappings'
EXCLUDE_MAP_TYPES_PARAM = 'excludeMapTypes'
EXCLUDE_FUZZY_SEARCH_PARAM = 'excludeFuzzy'
EXCLUDE_WILDCARD_SEARCH_PARAM = 'excludeWildcard'
SEARCH_MAP_CODES_PARAM = 'searchMapCodes'
MAP_TYPES_PARAM = 'mapTypes'
CASCADE_LEVELS_PARAM = 'cascadeLevels'
RETURN_MAP_TYPES = 'returnMapTypes'
EQUIVALENCY_MAP_TYPES = 'equivalencyMapType'
CASCADE_DIRECTION_PARAM = 'reverse'
OMIT_IF_EXISTS_IN = 'omitIfExistsIn'
INCLUDE_SELF = 'includeSelf'
FACET_SIZE = 100
REINDEX_CHUNK_SIZE = 5000  # ids a reindex Task takes (queue_children_reindex)
ALL = '*'
CANONICAL_URL_REQUEST_PARAM = 'canonicalUrl'
SAME_STANDARD_CHECKSUM_ERROR = 'No changes detected. Standard checksum is same as last version.'
# Docs per bulk request when (re)indexing or syncing a repo's resources (batch_index_full, sync_concept_vectors)
INDEX_BATCH_SIZE = 500
# Redis priority of an import's bulk indexing on the indexing queue: its workers take every message without one first
BULK_INDEXING_PRIORITY = 9

VERIFICATION_FIELDS = {'verified_at', 'process', 'hash'}
VERIFICATION_VERIFIED_AT_REGEX = r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?' \
                                 r'(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])'
VERIFICATION_PROCESS_REGEX = r'[A-Za-z0-9.-]{1,64}'
VERIFICATION_HASH_REGEX = r'sha256:[0-9a-f]{64}'
VERIFICATION_INVALID = 'Must have exactly verified_at (ISO 8601 date-time with seconds and Z or an offset), ' \
                       'process (1 to 64 letters, digits, . and -) and hash (sha256: and 64 lowercase hex characters).'
VERIFICATION_ONLY_ON_VERSION = 'Can only be set on an existing repository version, not on HEAD.'
VERSION_EXPORT_EXCLUDED_FIELDS = {'verification', 'expansion_health'}

# version strings (core.common.utils: is_version_wildcard, version_order_key): the segments that make a version a
# wildcard, and the forms the version algorithms read
WILDCARDS = frozenset(('x', 'X', '*'))
SEMVER = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)'
                    r'(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$')
DATE = re.compile(r'^\d{4}(-\d{2}(-\d{2})?)?$')
INTEGER = re.compile(r'^-?\d+$')

# above this many, SourceChildMixin.ids_of compares versioned objects in Python, not in one IN
MAX_ROOTS_IN_QUERY = 1000
