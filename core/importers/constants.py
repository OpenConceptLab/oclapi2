ALREADY_QUEUED = 'The same import has been already queued'
IMPORT_TARGET_BUSY = 'Another import into {} is still running (task {}). Import again once it has finished. ' \
    'An import that has stopped responding can be cancelled by the user who started it or by an administrator.'
IMPORT_TARGET_BUSY_UNNAMED = 'Another import into {} is still running. Import again once it has finished. ' \
    'An import that has stopped responding can be cancelled by the user who started it or by an administrator.'
IMPORT_TASK_GONE = 'This import can no longer run, as its task was removed. Import again.'
INVALID_UPDATE_IF_EXISTS = "update_if_exists must be either 'true' or 'false'"
INVALID_INDEX = "index must be either 'true' or 'false'"
NO_CONTENT_TO_IMPORT = 'No content to import'
INVALID_SEED_FROM_IMPORT = "'seed_from_import' must be 'true' or 'false'."
SEED_FROM_IMPORT_IMPORT_TYPE = 'seed_from_import is not supported for npm imports.'
SEED_FROM_IMPORT_ENDPOINT = 'seed_from_import is not supported by this endpoint.'
IMPORT_TYPE_OCL_LINES = \
    'With import_type, OCL lines can only seed a version (seed_from_import=true). Leave import_type out to import them.'
IMPORT_TYPE_DELETE_LINE = 'An import with import_type cannot delete. Leave import_type out to import this line.'
IMPORT_TYPE_LINE_TYPE = \
    "With import_type, write each line's type as the API names it, such as Concept or Source Version."
CONCEPT_IMPORT_ID_MATCHES_MANY = \
    'More than one active concept in this source has the id "{}", so the line can\'t tell which to write. ' \
    'Retire or remove the duplicate.'
IMPORT_STOPPED_WHILE_PREPARED = 'The import stopped while it was being prepared, due to: {}'
# The off-peak indexing of what large imports deferred (OpenConceptLab/ocl_online#268, DeferredImportIndex.run)
DEFERRED_INDEX_LOCK_KEY = 'deferred_import_indexing'
DEFERRED_INDEX_LOCK_SECONDS = 60 * 60  # renewed before each batch, so a runner that dies frees the lock within this
DEFERRED_INDEX_MAX_ATTEMPTS = 5  # a row that failed this many times is skipped until its attempts are reset
DEFERRED_INDEX_RETRY_SECONDS = 6 * 60 * 60  # a failed row waits this long, so mostly until the next night's window
DEFERRED_INDEX_REJECTED_RETRY_SECONDS = 20 * 60  # a row whose writes Elasticsearch refused for now waits this long
DEFERRED_INDEX_FLAGS_SECONDS = 10 * 60  # how often a run in the window updates the latest flags between rows
DEFERRED_INDEX_RUN_SECONDS = 5 * 60  # how long a run indexes before it queues the next, so other indexing gets in
DEFERRED_INDEX_BEAT_SECONDS = 10 * 60  # between runs from beat, as core/celery.py schedules them
DEFERRED_INDEX_QUEUED_SECONDS = 6 * 60 * 60  # longest a queued run keeps beat's next ones out, if it's lost
