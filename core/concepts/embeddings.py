"""
Concept vectors (OpenConceptLab/ocl_online#247).

A concept doc carries vectors when any repo version the row belongs to is semantic, HEAD included: exactly the docs a
semantic $match can return, since it always searches one repo version's members. Each vector
records the exact text it encoded, and each doc the model, so a rebuild can reuse a vector rather than re-encode it:
only when the doc itself, or its versioned object's doc, already holds a vector for the same text from the same model.
The other texts are encoded together, in one batched call per chunk of docs. Docs written before #247 record neither,
so their vectors are re-encoded the next time they're rebuilt.
"""
from django.conf import settings
from django.db.models import Exists, OuterRef
from elasticsearch_dsl.connections import connections
from pydash import get, compact, flatten

from core.common.constants import INDEX_BATCH_SIZE
from core.common.exceptions import BatchIndexingError
from core.common.utils import encode_texts


def needs_vectors(parent, versions_match_algorithms):
    """
    Whether a concept row's doc carries vectors: any repo version it belongs to (HEAD included) is semantic, given
    each one's match_algorithms. A row in no version yet counts as its HEAD's (`parent`): a new concept is saved, and
    indexed, before it's added to HEAD, so this keeps those writes in step with the one after, whichever lands last.
    get_concept_ids_needing_vectors is the same rule in SQL.
    """
    if not versions_match_algorithms:
        return bool(parent.has_semantic_match_algorithm)
    return parent.SEMANTIC_MATCH_ALGORITHM in compact(flatten(versions_match_algorithms))


def get_concept_ids_needing_vectors(ids):
    """The ids, among these concept rows, whose docs carry vectors (needs_vectors, in SQL)."""
    from core.concepts.models import Concept
    from core.sources.models import Source
    semantic = [Source.SEMANTIC_MATCH_ALGORITHM]
    through = Concept.sources.through.objects
    in_semantic_version = through.filter(
        concept_id__in=ids, source__match_algorithms__contains=semantic).values_list('concept_id', flat=True)
    in_no_version_of_semantic_head = Concept.objects.filter(
        id__in=ids, parent__match_algorithms__contains=semantic
    ).exclude(Exists(through.filter(concept_id=OuterRef('id')))).values_list('id', flat=True)
    return set(in_semantic_version) | set(in_no_version_of_semantic_head)


def get_ids_with_vectors(index_name, ids, synonyms_too=False):
    """
    The ids, among these concept docs, that carry a display-name vector -- or with synonyms_too, any vector at all.
    Searches, so a doc written in the last refresh interval may not count yet.
    """
    paths = ['_embeddings', '_synonyms_embeddings'] if synonyms_too else ['_embeddings']
    response = connections.get_connection().search(
        index=index_name, size=len(ids), source=False, query={'bool': {
            'filter': [{'ids': {'values': [str(_id) for _id in ids]}}],
            'should': [
                {'nested': {'path': path, 'query': {'exists': {'field': f'{path}.vector'}}}} for path in paths
            ],
            'minimum_should_match': 1,
        }})
    return {int(hit['_id']) for hit in response['hits']['hits']}


class ConceptVectors:
    """
    The vectors for one chunk of concept docs being prepared. add() takes each doc's vector entries ({'text', ...},
    still without a 'vector'), and resolve() fills in every one: reused from the stored docs where it can, the rest
    encoded in one batched call.
    """
    STORED_FIELDS = ['_embeddings', '_synonyms_embeddings', '_embeddings_model']

    def __init__(self):
        self.model = settings.LM_MODEL_NAME
        self.pending = []
        self.reused = 0
        self.encoded = 0

    def add(self, concept, entries):
        """Queues a concept row's entries. Its own doc and its versioned object's are where vectors are reused from."""
        doc_ids = [str(_id) for _id in (concept.versioned_object_id, concept.id) if _id]
        self.pending.append((doc_ids, entries))

    def resolve(self):
        if not self.pending:
            return
        stored = self.get_stored_vectors({doc_id for doc_ids, _ in self.pending for doc_id in doc_ids})
        missing = {}
        for doc_ids, entries in self.pending:
            reusable = {}
            for doc_id in doc_ids:  # the row's own doc last, so it wins
                reusable.update(stored.get(doc_id, {}))
            for entry in entries:
                vector = reusable.get(entry['text'])
                if vector is None:
                    missing.setdefault(entry['text'], []).append(entry)
                else:
                    entry['vector'] = vector
                    self.reused += 1
        if missing:
            texts = list(missing)
            for text, vector in zip(texts, encode_texts(texts)):
                for entry in missing[text]:
                    entry['vector'] = vector
            self.encoded += len(texts)
        self.pending = []

    def get_stored_vectors(self, doc_ids):
        """
        {doc id: {text: vector}} from the stored docs that recorded the text of each vector and this model. A doc that
        isn't there, or an index that isn't (ES answers each id with an error), gives nothing.
        """
        response = connections.get_connection().mget(
            index=self.index_name, ids=sorted(doc_ids), source_includes=self.STORED_FIELDS)
        stored = {}
        for doc in response['docs']:
            source = doc.get('_source') or {}
            if not doc.get('found') or source.get('_embeddings_model') != self.model:
                continue
            entries = [*self.as_list(source.get('_embeddings')), *self.as_list(source.get('_synonyms_embeddings'))]
            stored[doc['_id']] = {
                entry['text']: entry['vector'] for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get('text'), str) and entry.get('vector')
            }
        return stored

    @property
    def index_name(self):
        """The concepts alias, which the stored docs are read from (not _index._name, which a rebuild renames)."""
        from core.concepts.documents import ConceptDocument
        return ConceptDocument.Index.name

    @staticmethod
    def as_list(value):
        if isinstance(value, list):
            return value
        return [value] if value else []


def get_vector_sync_ids(version, before_id=None, limit=None):
    """The ids of a repo version's concept rows, newest first: only those below before_id, and at most limit."""
    from core.concepts.models import Concept
    queryset = Concept.sources.through.objects.filter(source_id=version.id)
    if before_id is not None:
        queryset = queryset.filter(concept_id__lt=before_id)
    queryset = queryset.order_by('-concept_id').values_list('concept_id', flat=True)
    return list(queryset[:limit] if limit else queryset)


def sync_concept_vectors(version, parallel=True, ids=None):
    """
    Gives a repo version's concept docs the vectors they need, and leaves every other doc alone:
    - a doc that needs vectors and has none is rebuilt, which embeds it (reusing what it can);
    - a doc that has vectors, though no version it belongs to is semantic any more, is rebuilt without them;
    - the rest aren't touched. So opting a version in embeds only what's missing, and opting it out never strips the
      vectors another semantic version (HEAD included) still uses.
    Checks INDEX_BATCH_SIZE rows at a time, from the flags as they are at that moment, after refreshing the index so
    that what an earlier sync wrote counts. Every batch is attempted, and a failed one fails the run (BatchIndexRun).
    Returns the run's summary, plus the docs filled and stripped, and the vectors reused and texts encoded; a failed
    run raises BatchIndexingError with that summary. `ids` limits it to those concept rows (VectorSyncRun's chunks).

    A doc written from flags read just before a change can land after that change's own sync has checked it, so
    every sync that a change queues runs once more a few minutes later (sync_source_concept_vectors).
    """
    if get(settings, 'TEST_MODE', False):
        return None

    from core.common.models import BatchIndexRun
    from core.concepts.documents import ConceptDocument
    from core.concepts.models import Concept

    doc = ConceptDocument()
    index_name = doc._index._name  # pylint: disable=protected-access
    run = BatchIndexRun(ConceptDocument)
    counts = {'filled': 0, 'stripped': 0}
    ids = get_vector_sync_ids(version) if ids is None else ids

    def sync_batch(batch):
        batch_ids = set(batch)
        needing = get_concept_ids_needing_vectors(batch_ids)
        fill = (batch_ids & needing) - get_ids_with_vectors(index_name, batch_ids)
        not_needing = batch_ids - needing
        strip = get_ids_with_vectors(index_name, not_needing, synonyms_too=True) if not_needing else set()
        if fill or strip:
            concepts = list(Concept.objects.filter(id__in=fill | strip).select_related(
                'parent', 'parent__organization', 'parent__user', 'created_by', 'updated_by'
            ).prefetch_related('names'))
            run.retry_rejected(lambda: BatchIndexRun.bulk(
                doc, doc._get_actions(concepts, 'index'), parallel, refresh=False))  # pylint: disable=protected-access
        counts['filled'] += len(fill)
        counts['stripped'] += len(strip)

    connections.get_connection().indices.refresh(index=index_name)
    for start in range(0, len(ids), INDEX_BATCH_SIZE):
        run.attempt(start, ids[start:start + INDEX_BATCH_SIZE], sync_batch)

    summary = {**run.summary, **counts, 'vectors_reused': doc.vectors_reused, 'texts_encoded': doc.texts_encoded}
    try:
        run.finish()
    except BatchIndexingError as ex:
        ex.summary = summary
        raise
    return summary


class VectorSyncRun:
    """
    A repo version's vector sync, run as a chain of chunks of VECTOR_SYNC_CHUNK_SIZE concept rows, newest first, so
    that no task holds an indexing worker for long (sync_source_concept_vectors_chunk). Each chunk is the run's
    child, and queues the next one at bulk priority, so other indexing runs between them. The run's Task row, the one
    sync_concept_vectors_async returns, stays STARTED until the last chunk ends: its summary sums every chunk's counts,
    and 'chunks' says how many are done. Then it ends SUCCESS, or FAILURE if any batch failed, and queues the recheck.

    - One run per version at a time: a sync queued while another runs waits for it (start).
    - A chunk is sent in the same transaction that records the one before it, under the run's row lock, so a recorded
      chunk always has its successor sent. The successor waits on that lock, then runs only if its row committed.
    - Once the run hands off, its start delivered again writes nothing to it (HandOffTask), and the chunks write it
      field by field under its row lock.
    - Only the run's current child, its last, at the index the run is at, syncs and records: a chunk redelivered after
      it recorded, or left from before a rerun, does nothing.
    - A chunk that raises ends the run as failed; one whose worker was lost runs again, at most MAX_CHUNK_ATTEMPTS
      times, and resumes where the run stopped.
    """
    MAX_CHUNK_ATTEMPTS = 3

    def __init__(self, task):
        self.task = task

    @classmethod
    def of(cls, task_id):
        """The run whose Task row this is, or None without one (a sync called inline)."""
        from core.tasks.models import Task
        task = Task.objects.filter(id=task_id).first() if task_id else None
        return cls(task) if task else None

    @property
    def source_id(self):
        return get(self.task.args, '0')

    @property
    def recheck(self):
        return get(self.task.args, '1', True) is not False

    @property
    def has_handed_off(self):
        return 'chunks' in (self.task.summary or {})

    def lock(self):
        from core.tasks.models import Task
        self.task = Task.objects.select_for_update().filter(id=self.task.id).first()
        return self.task

    def is_another_running(self):
        """Whether another sync of this version has started its chunks and not ended."""
        from celery.states import STARTED
        from core.tasks.models import Task
        return Task.objects.filter(
            name__endswith=self.task.name.rsplit('.', 1)[-1], args__0=self.source_id, state=STARTED,
            summary__has_key='chunks'
        ).exclude(id=self.task.id).exists()

    def start(self):
        """
        Queues the run's first chunk, unless another sync of this version is running: returns whether the run is on.
        Each version's syncs start one at a time, so only one of two can see the other's start and pass it. A start
        delivered again once the run handed off leaves the run to its chunks (resume_handoff).
        """
        from django.db import transaction
        from core.sources.models import Source
        with transaction.atomic():
            Source.objects.select_for_update().filter(id=self.source_id).first()
            if not self.lock():
                return False
            if self.has_handed_off:
                self.resume_handoff()
                return True
            if self.is_another_running():
                return False
            self.task.summary = {'chunks': 0}
            self.task.save(update_fields=['summary'])
            self.queue_chunk(0)
        return True

    def resume_handoff(self):
        """Its start ran again, which marked it STARTED: a run that had ended gets back the state it ended in."""
        from celery.states import FAILURE, SUCCESS
        if self.task.finished_at:
            self.task.state = FAILURE if self.task.error_message else SUCCESS
            self.task.save(update_fields=['state'])

    def queue_chunk(self, index, before_id=None):
        """
        Sends the run's next chunk at bulk priority, as its child, inside the caller's transaction: the chunk's row
        and the run's record of it commit together, or neither does. Raises when it can't be sent.
        """
        from core.common.constants import BULK_INDEXING_PRIORITY
        from core.common.tasks import sync_source_concept_vectors_chunk
        from core.tasks.models import Task
        chunk = Task.new(
            queue='indexing', user=self.task.created_by, name=sync_source_concept_vectors_chunk.__name__)
        if not sync_source_concept_vectors_chunk.apply_async(
                (self.task.id, index, before_id), task_id=chunk.id, queue='indexing', persist_args=True,
                priority=BULK_INDEXING_PRIORITY):
            raise RuntimeError('it could not be queued')
        self.task.children = [*(self.task.children or []), chunk.id]
        self.task.save(update_fields=['children'])

    @staticmethod
    def is_committed(run_id, chunk_id):
        """
        Whether a chunk's row committed. Whatever sent it holds the run's row lock until its transaction ends, so
        taking that lock waits for the commit or the rollback, and the row is read after it.
        """
        from django.db import transaction
        from core.tasks.models import Task
        with transaction.atomic():
            Task.objects.select_for_update().filter(id=run_id).first()
            return Task.objects.filter(id=chunk_id).exists()

    @classmethod
    def run_chunk(cls, run_id, index, before_id, chunk_id):
        """Syncs chunk `index`, the run's next rows below before_id, and records it (record)."""
        run = cls.of(run_id)
        if not run or not run.is_current(index, chunk_id):
            return
        attempts = cls.count_attempt(chunk_id)
        if attempts > cls.MAX_CHUNK_ATTEMPTS:
            run.record(index, chunk_id, None, None, RuntimeError(f'its worker was lost {attempts - 1} times'))
            return
        run.record(index, chunk_id, *run.sync_rows(before_id))

    @staticmethod
    def count_attempt(chunk_id):
        """Counts one more start of this chunk's task on its Task row, and returns how many there have been."""
        from django.db.models import F
        from core.tasks.models import Task
        Task.objects.filter(id=chunk_id).update(retry=F('retry') + 1)
        return Task.objects.filter(id=chunk_id).values_list('retry', flat=True).first() or 1

    def sync_rows(self, before_id):
        """
        Syncs the next VECTOR_SYNC_CHUNK_SIZE rows below before_id, recording their counts in the chunk's own Task too.
        Returns those counts, where the next chunk starts (None after the last one), and the error that ends the run.
        """
        from core.common.tasks import batch_index_with_summary
        from core.sources.models import Source
        size = settings.VECTOR_SYNC_CHUNK_SIZE
        source = Source.objects.filter(id=self.source_id).first()
        if not source:
            return None, None, RuntimeError(f'its repo version {self.source_id} was not found')
        ids = get_vector_sync_ids(source, before_id, size + 1)
        summary, error = None, None
        try:
            summary = batch_index_with_summary(sync_concept_vectors, source, ids=ids[:size]) if ids else None
        except BatchIndexingError as ex:
            summary = ex.summary
            error = ex if ex.rejected else None  # ES refusing writes: the next chunks would only fail the same way
        except Exception as ex:  # pylint: disable=broad-except
            error = ex
        return summary, ids[size - 1] if len(ids) > size else None, error

    def is_current(self, index, chunk_id):
        """Whether this chunk is the running run's last child, at the index the run is at."""
        from celery.states import STARTED
        return (
            self.task.state == STARTED and get(self.task.summary, 'chunks') == index and
            (self.task.children or [None])[-1] == chunk_id
        )

    def record(self, index, chunk_id, summary, next_before_id, error=None):  # pylint: disable=too-many-arguments
        """
        Adds chunk `index`'s counts to the run, then sends the next chunk, or, after the last one or an error, ends
        the run and queues its recheck. Only the run's current chunk records (is_current); returns whether it did.
        """
        from django.db import transaction
        with transaction.atomic():
            if not self.lock() or not self.is_current(index, chunk_id):
                return False
            counts = {key: value for key, value in (self.task.summary or {}).items() if key != 'chunks'}
            for key, value in (summary or {}).items():
                if isinstance(value, (int, float)):
                    counts[key] = counts.get(key, 0) + value
            self.task.summary = {**counts, 'chunks': index + 1}
            self.task.save(update_fields=['summary'])
            if error is None and next_before_id is not None:
                try:
                    with transaction.atomic():
                        self.queue_chunk(index + 1, next_before_id)
                except Exception as ex:  # pylint: disable=broad-except
                    self.end(index + 1, ex)
            else:
                self.end(index, error)
        return True

    def end(self, index, error=None):
        from celery.states import FAILURE, SUCCESS
        from django.utils import timezone
        summary = self.task.summary
        message = None
        if error is not None:
            message = f'Vector sync stopped at chunk {index + 1}: {error.__class__.__name__}: {str(error)[:1000]}'
        elif summary.get('failed_batches'):
            message = (f'Vector sync failed: {summary["failed_batches"]} of {summary["batches"]} batch(es) and '
                       f'{summary["failed_docs"]} of {summary["docs"]} document(s) failed to index')
        self.task.state = FAILURE if message else SUCCESS
        self.task.error_message = message
        self.task.finished_at = timezone.now()
        self.task.save(update_fields=['state', 'error_message', 'finished_at'])
        if self.recheck:
            self.queue_recheck()

    def queue_recheck(self):
        from core.sources.models import Source
        source = Source.objects.filter(id=self.source_id).first()
        recheck = source.sync_concept_vectors_async(
            recheck=False, countdown=settings.VECTOR_SYNC_RECHECK_SECONDS) if source else None
        if recheck:
            self.task.children = [*(self.task.children or []), recheck.id]
            self.task.save(update_fields=['children'])
