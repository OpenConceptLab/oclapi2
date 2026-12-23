COLLECTION_TYPE = 'Collection'
COLLECTION_REFERENCE_TYPE = 'CollectionReference'
COLLECTION_VERSION_TYPE = 'Collection Version'
EXPRESSION_NUMBER_OF_PARTS_WITH_VERSION = 9
INCLUDE_REFERENCES_PARAM = 'includeReferences'

VERSION_TOO_LONG = 'The version a reference names is over {} characters (once escaped) and can\'t be saved.'
REFERENCE_ALREADY_EXISTS = 'Concept or Mapping reference name must be unique in a collection.'
CONCEPT_FULLY_SPECIFIED_NAME_UNIQUE_PER_COLLECTION_AND_LOCALE = "Concept fully specified name must be unique for " \
                                                                "same collection and locale."
CONCEPT_PREFERRED_NAME_UNIQUE_PER_COLLECTION_AND_LOCALE = "Concept preferred name must be unique for same collection " \
                                                          "and locale."
CONCEPT_VERSION_ADDED_TO_COLLECTION = 'Added the concept version to the collection. ' \
                                      'Future updates will not be added automatically.'
MAPPING_VERSION_ADDED_TO_COLLECTION = 'Added the mapping version to the collection. ' \
                                      'Future updates will not be added automatically.'
CONCEPT_ADDED_TO_COLLECTION_FMT = 'The concept {} is successfully added to collection {}'
MAPPING_ADDED_TO_COLLECTION_FMT = 'The mapping {} is successfully added to collection {}'
UNKNOWN_REFERENCE_ADDED_TO_COLLECTION_FMT = 'The reference is successfully added to collection {}'
REFERENCE_RESOLVED_TO_NOTHING_FMT = 'The reference is saved in collection {}, but it resolved to no concepts ' \
                                    'or mappings in {}'
REFERENCE_VERSION_NOT_HELD_FMT = 'The reference is saved in collection {}, but no version of {} has ' \
                                 'resource version {}'
REFERENCE_NAMED_VERSION_NOT_HELD_FMT = 'The reference is saved in collection {}, but {} does not have ' \
                                       'resource version {}'
REFERENCE_EXCLUDED_BY_PARAMETERS_FMT = "The reference is saved in collection {}, but the expansion's parameters " \
                                       "exclude everything it resolved to in {}"
REFERENCE_ADDED_AFTER_RELEASE_FMT = 'The reference is saved in collection {}, but its {} is not in {}, the release ' \
                                    'the collection uses, because it was added after that release. ' \
                                    'To include it, create a new release of {} and rebuild the expansion, or refer ' \
                                    'to a version of {} that has it'
REFERENCE_FOUND_NOTHING = 'found_nothing'
REFERENCE_EXCLUDED_BY_PARAMETERS = 'excluded_by_parameters'
REFERENCE_VERSION_NOT_HELD = 'resource_version_not_held'
# a value set the reference names can't narrow it: not found (or not viewable by its creator), or never expanded
REFERENCE_VALUESET_NOT_FOUND = 'valueset_not_found'
REFERENCE_VALUESET_NOT_EXPANDED = 'valueset_not_expanded'
# under FHIR's rules: evaluating the value set leads back to one being evaluated, or to itself
# (ValueSetImports)
REFERENCE_VALUESET_LOOP = 'valueset_loop'
# its filter names a property or op OCL can't apply, so OCL couldn't evaluate it: not one that matched nothing
REFERENCE_FILTER_NOT_APPLIED = 'filter_not_applied'
# stable codes the add-references response gives each unresolved reference, its message being a fallback
UNRESOLVED_NOT_IN_RELEASE = 'not_in_release'
UNRESOLVED_NOT_FOUND = 'not_found'
# OCL couldn't evaluate it: a source, collection or value set not found, or one its requester can't view
UNRESOLVED_REPOSITORY_NOT_FOUND = 'repository_not_found'
UNRESOLVED_REASON_CODES = {
    REFERENCE_EXCLUDED_BY_PARAMETERS: 'filtered_by_parameters',
    REFERENCE_VERSION_NOT_HELD: 'concept_version_not_found',
    REFERENCE_FILTER_NOT_APPLIED: 'filter_not_applied',
    REFERENCE_VALUESET_NOT_FOUND: UNRESOLVED_REPOSITORY_NOT_FOUND,
    REFERENCE_VALUESET_NOT_EXPANDED: 'valueset_not_expanded',
    REFERENCE_VALUESET_LOOP: 'valueset_loop',
}
UNRESOLVED_FILTER_TYPE = 'reference.filter'
REFERENCE_FILTER_NOT_APPLIED_FMT = 'The reference is saved in collection {}, but it adds nothing: its filter could ' \
                                   'not be applied ({})'
REFERENCE_VALUESET_NOT_FOUND_FMT = 'The reference is saved in collection {}, but it adds nothing: value set {} ' \
                                   'could not be found'
REFERENCE_REPOSITORY_NOT_FOUND_FMT = 'The reference is saved in collection {}, but it adds nothing: {} could not be ' \
                                     'found'
REFERENCE_NOT_SAVED_VALUESET_NOT_FOUND_FMT = 'The reference is not saved in collection {}: it would add nothing, ' \
                                            'as value set {} could not be found'
REFERENCE_NOT_SAVED_VALUESET_NOT_EXPANDED_FMT = 'The reference is not saved in collection {}: it would add ' \
                                               'nothing, as value set {} has no default expansion'
REFERENCE_VALUESET_NOT_EXPANDED_FMT = 'The reference is saved in collection {}, but it adds nothing: value set {} ' \
                                      'has no default expansion'
REFERENCE_VALUESET_LOOP_FMT = 'The reference is saved in collection {}, but it adds nothing: value set {} leads back ' \
                              'to a value set it is evaluated within, or to itself, directly or through others'
REFERENCE_NOT_SAVED_VALUESET_LOOP_FMT = 'The reference is not saved in collection {}: value set {} leads back to ' \
                                        'this collection version, directly or through others'

DELETE_FAILURE = 'Could not delete Collection.'
DELETE_SUCCESS = 'Successfully deleted Collection.'
NO_MATCH = 'No Collection matches the given query.'
VERSION_ALREADY_EXISTS = "Collection version '{}' already exist."
RELEASE_WAITS_FOR_EXPANSION = "This version's expansion is still being built. Release it once the build has " \
    'finished.'
RELEASE_WAITS_FOR_REBUILD = "This version's expansion failed to build. Rebuild it, then release the version."
EXPANSION_WAIT_TIMED_OUT = "Its default expansion {} was still being built after {} seconds, so it was not exported."
EXPANSION_MNEMONIC_TAKEN = "This collection version already has an expansion with mnemonic '{}'."
EXPANSION_MNEMONIC_RESERVED = "'{}' is the mnemonic of this collection version's automatic expansion. Use another one."
EXPANSION_PARAMETERS_FROM_HEAD_WITHOUT_DEFAULT = "HEAD has no default expansion to take parameters from."
EXPANSION_PARAMETERS_FROM_VERSION_WITHOUT_DEFAULT = "{} has no default expansion to take parameters from."
EXPANSION_PARAMETERS_FROM_NOT_FOUND = "Use HEAD, or the URL of a version or an expansion of this collection."
EXPANSION_PARAMETERS_FROM_PROCESSING = "{} is being built. Take its parameters once it's built."
EXPANSION_PARAMETERS_FROM_FAILED = "{}'s last build failed. Re-evaluate it before taking its parameters."
VERSION_EXPANSION_NOT_AN_OBJECT = 'Must be an object, as an expansion create takes: mnemonic, parameters, ' \
    'parameters_from, canonical_url (or, deprecated, one of lock, latest, none).'
VERSION_SEED_PENDING = "This version's references are still being copied from HEAD. Create its expansion once " \
    "they are."
SOURCE_MAPPINGS = 'sourcemappings'
SOURCE_TO_CONCEPTS = 'sourcetoconcepts'
TRANSFORM_TO_RESOURCE_VERSIONS = 'resourceversions'  # intentional
TRANSFORM_TO_EXTENSIONAL = 'extensional'

CONCEPT_REFERENCE_TYPE = 'concepts'
MAPPING_REFERENCE_TYPE = 'mappings'
REFERENCE_TYPE_CHOICES = (
    (CONCEPT_REFERENCE_TYPE, 'Concepts'),
    (MAPPING_REFERENCE_TYPE, 'Mappings')
)

RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE = 'RESOURCE_VERSION_REPO_RESOLUTION_TOGGLE'
UNRESOLVED_RESOURCE_VERSION_TYPE = 'reference.resource_version'
# a version a reference used that its expansion's check-system-version doesn't name
VERSION_CHECK_FAILED_TYPE = 'reference.version_check'
# set on a resource-version entry whose own reference found no version of its source: it's a repository not found
UNRESOLVED_REPOSITORY_NOT_FOUND_MARK = 'repository_not_found'
# what an unresolved entry records for OCL's own checks and not given to its readers: the version a failed check used,
# the value set versions an entry came through, and the mark above
UNRESOLVED_ENTRY_IDS = ('version_id', 'via_versions', UNRESOLVED_REPOSITORY_NOT_FOUND_MARK)
INTENSIONAL_REFERENCE_RESOURCE_VERSIONS_TOGGLE = 'INTENSIONAL_REFERENCE_RESOURCE_VERSIONS_TOGGLE'
EXPANSION_LOCKED_REPO_VERSION_TOGGLE = 'EXPANSION_LOCKED_REPO_VERSION_TOGGLE'
EXPANSION_HEALTH_TOGGLE = 'EXPANSION_HEALTH_TOGGLE'
# on once every indexing worker waits for the commit before reading a new expansion's build
EXPANSION_BUILD_QUEUED_IN_TRANSACTION_TOGGLE = 'EXPANSION_BUILD_QUEUED_IN_TRANSACTION_TOGGLE'
# expansions an API request builds follow the rules FHIR's terminology operations need; FHIR's own always do
EXPANSION_FHIR_RULES_TOGGLE = 'EXPANSION_FHIR_RULES_TOGGLE'
# a reference's search options (excludeWildcard and the like, in either spelling) apply to its `q` and never match as
# fields, and options alone select what no filter selects; off, they're matched as fields, as before
REFERENCE_SEARCH_OPTIONS_TOGGLE = 'REFERENCE_SEARCH_OPTIONS_TOGGLE'
EXPANSION_HEALTH_DEBOUNCE_SECONDS = 60
# a repo version's fields that expansion health reads
HEALTH_RELEVANT_VERSION_FIELDS = {'released', 'retired', 'is_active', 'public_access', 'expansion_uri'}
EXPANSION_HEALTH_RECHECK_LIMIT = 5000
# the nightly recheck spreads its runs over this long, so they don't all reach the workers at once
EXPANSION_HEALTH_RECHECK_WINDOW_SECONDS = 4 * 60 * 60
# how a version's expansion is built (Expansion.built_with): lock, from HEAD's with its locks (as version create once
# made it); latest, as a release under the lock toggle (Expansion.set_built_as_release)
VERSION_EXPANSION_LOCK = 'lock'
VERSION_EXPANSION_LATEST = 'latest'
# deprecated: the choices version create once took for expansion, still read until clients send an object
VERSION_EXPANSION_NONE = 'none'
VERSION_EXPANSION_CHOICES = (VERSION_EXPANSION_LOCK, VERSION_EXPANSION_LATEST, VERSION_EXPANSION_NONE)

# the version parameters FHIR's rules apply (VersionRules)
SYSTEM_VERSION = 'system-version'
FORCE_SYSTEM_VERSION = 'force-system-version'
CHECK_SYSTEM_VERSION = 'check-system-version'
DEFAULT_VALUESET_VERSION = 'default-valueset-version'
PARAMETERS = (SYSTEM_VERSION, FORCE_SYSTEM_VERSION, CHECK_SYSTEM_VERSION, DEFAULT_VALUESET_VERSION)
# OCL's: the version each wildcard reference to a code system keeps (url|version), whatever newer one it names, and
# leaving the code system's other references as they are
WILDCARD_SYSTEM_VERSION = 'wildcard-system-version'

# an expansion that keeps two versions of one source apart (MemberVersions)
VERSIONS_MATCH = 'versionsMatch'
MEMBERSHIP_BATCH_SIZE = 5000

# what an import evaluated again records that the importer's version parameters can cause, and so recorded on the
# importer too
PROPAGATED_TYPES = ('reference.system', 'reference.valueset', VERSION_CHECK_FAILED_TYPE)
# times a removal's re-add works an expansion's reserved codes out again while its references keep changing
READD_RESERVED_ATTEMPTS = 5

# why an expansion's rebuild isn't queued (Expansion.queue_rebuild), as the re-evaluate route answers
EXPANSION_IS_PROCESSING = 'Expansion is already being processed'
VERSION_IS_EXPORTING = 'Collection version is being exported'
