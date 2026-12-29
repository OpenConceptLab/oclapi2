from core.common.constants import REINDEX_CHUNK_SIZE

SOURCE_TYPE = 'Source'
SOURCE_VERSION_TYPE = 'Source Version'

DELETE_FAILURE = 'Could not delete Source.'
DELETE_SUCCESS = 'Successfully deleted Source.'
VERSION_ALREADY_EXISTS = "Source version '{}' already exist."
HIERARCHY_ROOT_MUST_BELONG_TO_SAME_SOURCE = 'Hierarchy Root must belong to the same Source.'
SEED_STAGE = 'seed_stage'
SEED_MEMBERS_WRITTEN = 'members_written'
SEED_HEAD_COPIED = 'head_copied'  # before its stage: HEAD is copied, and isn't copied again
SEED_RELEASE_INDEXED = 'release_indexed'
CONTENT_TYPE_SUPPLEMENT = 'supplement'
# a supplement that defines codes in its code system's reserved code spaces (core.sources.reserved_codes)
SUPPLEMENT_TYPE_EXTENSION_CODES = 'extension-codes'
SUPPLEMENTS_REQUIRED = 'A supplement must name the code system it supplements.'
SUPPLEMENTS_FORMAT = 'Enter the canonical URL of the code system, optionally followed by |version.'
SEEDED_FROM_REPO_VERSION = 'repo_version'
SEEDED_FROM_IMPORT = 'import'
ISOLATED_VERSION_NEEDS_ONE_SOURCE_VERSION = \
    'A seed_from_import import needs exactly one Source Version line, after its concepts and mappings.'
ISOLATED_VERSION_CONTENT_FAILED = 'Not created: some of the version content failed to import.'
ISOLATED_VERSION_LINE_INVALID = 'The Source Version line needs an id.'
ISOLATED_VERSION_EXISTS = 'This Source Version already exists.'
ISOLATED_VERSION_NO_EDIT_ACCESS = 'You need edit access to the source to import a version into it.'
HIERARCHY_ROOT_CANNOT_BE_DROPPED = 'Hierarchy Root must be present in a version seeded from an import.'
ISOLATED_VERSION_LARGE_DROP = \
    'Not created: this import would drop {concepts} concepts and {mappings} mappings from HEAD. Set ' \
    '"allow_large_drop": true on the Source Version line if that is intended.'
ISOLATED_VERSION_TARGET_MISMATCH = \
    'Every concept and mapping in a seed_from_import import must be in the source of its Source Version line.'
ALLOW_LARGE_DROP = 'allow_large_drop'
ISOLATED_VERSION_META_INVALID = 'meta must be an object, and meta.display.concept_filter_order a list of codes.'
ISOLATED_VERSION_LIST_FIELD_INVALID = '{field} must be a list.'
SEED_FROM_IMPORT_NEEDS_UPDATE = 'A seed_from_import import updates what it resends, so update_if_exists must be true.'
ISOLATED_VERSION_DELETE_LINE = \
    'A seed_from_import import cannot delete codes. Leave a code out of the file to drop it from HEAD.'
ISOLATED_METADATA_FIELDS = (
    'description', 'full_name', 'website', 'external_id', 'canonical_url', 'identifier', 'contact', 'jurisdiction',
    'publisher', 'purpose', 'copyright', 'revision_date', 'text', 'experimental', 'source_type', 'content_type',
    'supplements', 'supplement_type', 'supplement_global',
    'collection_reference', 'hierarchy_meaning', 'case_sensitive', 'compositional', 'version_needed',
    'meta', 'properties', 'filters', 'match_algorithms',
)
ISOLATED_REQUIRED_METADATA_FIELDS = ('name', 'default_locale', 'supported_locales')
HIERARCHY_MEANINGS = (
    ('grouped-by', 'grouped-by'),
    ('is-a', 'is-a'),
    ('part-of', 'part-of'),
    ('classified-with', 'classified-with'),
)
AUTO_ID_SEQUENTIAL = 'sequential'
AUTO_ID_UUID = 'uuid'
AUTO_ID_CHOICES = (
    (AUTO_ID_SEQUENTIAL, 'Sequential'),
    (AUTO_ID_UUID, 'UUID')
)
LOCALE_EXTERNAL_AUTO_ID_CHOICES = (
    (AUTO_ID_UUID, 'UUID'),
)

DROPPED_CHILDREN_CHUNK_SIZE = REINDEX_CHUNK_SIZE
