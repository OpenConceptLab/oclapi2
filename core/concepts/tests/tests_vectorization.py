"""
Release-level vectorization (OpenConceptLab/ocl_online#247): which concept docs carry vectors, reusing a doc's vectors
instead of re-encoding them, opting a version in or out, new versions inheriting vectorization, and the reindex paths
that must not strip vectors a semantic version still uses.

These run against the test Elasticsearch, with a deterministic stand-in for the language model.
"""
import hashlib
import threading
import time
import uuid
from io import StringIO
from unittest.mock import patch, Mock

import numpy
from celery.exceptions import Retry
from celery.states import PENDING, STARTED, SUCCESS, FAILURE, REVOKED
from django.core.management import call_command, CommandError
from django.db import connection, transaction
from django.test import override_settings, tag
from elasticsearch.helpers import streaming_bulk
from elasticsearch_dsl.connections import connections
from pydash import get

from core.common.constants import BULK_INDEXING_PRIORITY
from core.common.models import BatchIndexRun
from core.common.exceptions import BatchIndexingError
from core.common.tasks import index_source_concepts, batch_index_resources, index_concepts_mapped_codes, \
    handle_save, sync_source_concept_vectors, seed_children_to_new_version, index_concepts_locale_change, \
    get_concepts_to_index, index_in_parts, sync_source_concept_vectors_chunk
from core.common.tests import OCLTestCase, OCLAPITestCase, OCLAPITransactionTestCase
from core.concepts.documents import ConceptDocument
from core.concepts.embeddings import sync_concept_vectors, ConceptVectors, get_concept_ids_needing_vectors, \
    VectorSyncRun
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.importers.models import BulkImportInline
from core.orgs.models import Organization
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.tasks.models import Task, HandOffTask, HandOffRequest
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory

DIMS = 384
MODEL = 'all-MiniLM-L6-v2'
LLM = ['es', 'llm']


def fake_vector(text):
    seed = int(hashlib.sha256(str(text).encode()).hexdigest()[:8], 16)
    return numpy.random.default_rng(seed).random(DIMS, dtype=numpy.float32)


class FakeEncoder:
    """Stands in for the language model: a deterministic vector per text, and a record of what it was asked."""
    def __init__(self):
        self.calls = []

    def __call__(self, texts):
        texts = list(texts)
        self.calls.append(texts)
        return [fake_vector(text) for text in texts]

    @property
    def texts(self):
        return sorted(text for call in self.calls for text in call)

    def reset(self):
        self.calls = []


class VectorTestMixin:
    """
    Concepts in a source whose docs are written for real, and helpers to read them back from Elasticsearch. Tests
    index explicitly: an earlier test's pause_indexing() can leave save signals off for the rest of the run.
    """
    def setUp(self):
        super().setUp()
        self.encoder = FakeEncoder()
        patcher = patch('core.concepts.embeddings.encode_texts', self.encoder)
        patcher.start()
        self.addCleanup(patcher.stop)
        # parallel_bulk builds the documents on pool threads, whose DB connections can't see this test's rows
        patcher = patch('core.common.models.parallel_bulk', streaming_bulk)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.org = OrganizationFactory(mnemonic=f'Vec{uuid.uuid4().hex[:8]}')
        self.source = OrganizationSourceFactory(organization=self.org, default_locale='en', supported_locales=['en'])

    @staticmethod
    def es():
        return connections.get_connection()

    @staticmethod
    def index_name():
        return ConceptDocument._index._name  # pylint: disable=protected-access

    def get_doc(self, concept):
        return self.es().get(index=self.index_name(), id=str(concept.id))

    def get_source(self, concept):
        return self.get_doc(concept)['_source']

    def seq_no(self, concept):
        return self.get_doc(concept)['_seq_no']

    def refresh(self):
        self.es().indices.refresh(index=self.index_name())

    def create_concept(self, *names, source=None):
        """A concept with these English names (the first preferred); returns its latest version row."""
        concept = ConceptFactory(
            parent=source or self.source,
            names=[
                ConceptNameFactory.build(name=name, locale='en', locale_preferred=index == 0)
                for index, name in enumerate(names)
            ]
        )
        return concept.get_latest_version()

    def create_version(self, version, match_algorithms=None, concepts=(), released=True):
        repo_version = OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.org, version=version, released=released,
            default_locale='en', supported_locales=['en'], match_algorithms=match_algorithms or ['es']
        )
        repo_version.concepts.add(*concepts)
        return repo_version

    def index(self, *concepts):
        ConceptDocument().update(list(concepts), refresh=True, parallel=False)

    def assert_vectors(self, concept, names):
        """The doc carries a vector for each name, recorded with the text and the model it came from."""
        source = self.get_source(concept)
        display = source['_embeddings']
        self.assertEqual(display['text'], names[0])
        self.assertEqual(source['_embeddings_model'], MODEL)
        numpy.testing.assert_allclose(display['vector'], fake_vector(names[0]), rtol=1e-6)
        synonyms = source['_synonyms_embeddings']
        self.assertEqual(sorted(entry['text'] for entry in synonyms), sorted(names[1:]))
        for entry in synonyms:
            numpy.testing.assert_allclose(entry['vector'], fake_vector(entry['text']), rtol=1e-6)

    def assert_no_vectors(self, concept):
        source = self.get_source(concept)
        self.assertFalse(source.get('_embeddings'))
        self.assertFalse(source.get('_synonyms_embeddings'))
        self.assertFalse(source.get('_embeddings_model'))

    def strip_provenance(self, concept):
        """Makes the doc look like one written before #247: vectors with no record of their text or model."""
        self.es().update(index=self.index_name(), id=str(concept.id), refresh=True, script={'source': (
            "ctx._source._embeddings.remove('text'); ctx._source.remove('_embeddings_model');"
            "for (entry in ctx._source._synonyms_embeddings) { entry.remove('text'); }"
        )})


@tag('es')
@override_settings(LM_MODEL_NAME=MODEL)
class ConceptDocumentVectorsTest(VectorTestMixin, OCLTestCase):
    def test_vectors_when_head_is_semantic(self):
        self.source.match_algorithms = LLM
        self.source.save()
        concept = self.create_concept('Malaria', 'Paludism')

        self.index(concept)

        self.assert_vectors(concept, ['Malaria', 'Paludism'])

    def test_vectors_when_a_version_it_belongs_to_is_semantic(self):
        concept = self.create_concept('Malaria', 'Paludism')
        self.create_version('v1', LLM, [concept])

        self.index(concept)

        self.assert_vectors(concept, ['Malaria', 'Paludism'])

    def test_no_vectors_when_no_version_it_belongs_to_is_semantic(self):
        concept = self.create_concept('Malaria', 'Paludism')
        self.create_version('v1', ['es'], [concept])
        other = self.create_concept('Fever')
        self.create_version('v2', LLM, [other])

        self.index(concept)

        self.assert_no_vectors(concept)

    def test_superseded_row_under_a_semantic_head_has_vectors_only_if_a_semantic_version_holds_it(self):
        self.source.match_algorithms = LLM
        self.source.save()
        superseded = self.create_concept('Malaria', 'Paludism')
        superseded.sources.remove(self.source)  # as unmark_latest_version does once a newer version replaces it
        self.create_version('v0', ['es'], [superseded])
        kept = self.create_concept('Fever')
        kept.sources.remove(self.source)
        self.create_version('v1', LLM, [kept])

        self.index(superseded, kept)

        self.assert_no_vectors(superseded)  # only in a lexical release: no semantic $match can return it
        self.assert_vectors(kept, ['Fever'])

    def test_a_row_in_no_version_yet_counts_as_its_heads(self):
        concept = self.create_concept('Malaria', 'Paludism')
        concept.sources.clear()  # as while it's being created, before it joins HEAD
        self.create_version('v1', LLM, [])

        self.index(concept)
        self.assert_no_vectors(concept)  # HEAD isn't semantic

        self.source.match_algorithms = LLM
        self.source.save()
        self.index(Concept.objects.get(id=concept.id))
        self.assert_vectors(concept, ['Malaria', 'Paludism'])  # so a write that races its HEAD membership agrees
        self.assertEqual(get_concept_ids_needing_vectors([concept.id]), {concept.id})

    def test_reuses_vectors_from_the_concepts_index(self):
        self.assertEqual(ConceptVectors().index_name, self.index_name())

    def test_no_stored_vectors_to_reuse_without_an_index(self):
        with patch.object(ConceptVectors, 'index_name', f'concepts-missing-{uuid.uuid4().hex[:8]}'):
            self.assertEqual(ConceptVectors().get_stored_vectors({'1'}), {})

    def test_prepare_outside_a_batch_resolves_vectors_for_that_doc(self):
        concept = self.create_concept('Malaria', 'Paludism')
        self.create_version('v1', LLM, [concept])

        data = ConceptDocument().prepare(concept)

        self.assertEqual(data['_embeddings']['text'], 'Malaria')
        numpy.testing.assert_allclose(data['_embeddings']['vector'], fake_vector('Malaria'))
        self.assertEqual([entry['text'] for entry in data['_synonyms_embeddings']], ['Paludism'])
        self.assertEqual(data['_embeddings_model'], MODEL)
        self.assertIn('v1', data['source_version'])


@tag('es')
@override_settings(LM_MODEL_NAME=MODEL)
class VectorReuseTest(VectorTestMixin, OCLTestCase):
    def setUp(self):
        super().setUp()
        self.source.match_algorithms = LLM
        self.source.save()

    def test_reindex_reuses_vectors_when_text_and_model_are_unchanged(self):
        concept = self.create_concept('Malaria', 'Paludism', 'Marsh fever')
        self.index(concept)
        self.encoder.reset()

        self.index(Concept.objects.get(id=concept.id))

        self.assertEqual(self.encoder.texts, [])
        self.assert_vectors(concept, ['Malaria', 'Paludism', 'Marsh fever'])

    def test_reindex_encodes_only_the_changed_text(self):
        concept = self.create_concept('Malaria', 'Paludism')
        self.index(concept)
        self.encoder.reset()
        name = concept.names.get(name='Paludism')
        name.name = 'Marsh fever'
        name.save()

        self.index(Concept.objects.get(id=concept.id))

        self.assertEqual(self.encoder.texts, ['Marsh fever'])
        self.assert_vectors(concept, ['Malaria', 'Marsh fever'])

    def test_reindex_does_not_reuse_vectors_from_another_model(self):
        concept = self.create_concept('Malaria', 'Paludism')
        with override_settings(LM_MODEL_NAME='some-older-model'):
            self.index(concept.versioned_object)
            self.index(concept)
        self.encoder.reset()

        self.index(Concept.objects.get(id=concept.id))

        self.assertEqual(self.encoder.texts, ['Malaria', 'Paludism'])
        self.assert_vectors(concept, ['Malaria', 'Paludism'])

    def test_reindex_does_not_reuse_vectors_that_record_no_text(self):
        concept = self.create_concept('Malaria', 'Paludism')
        self.index(concept.versioned_object, concept)
        self.strip_provenance(concept.versioned_object)
        self.strip_provenance(concept)
        self.encoder.reset()

        self.index(Concept.objects.get(id=concept.id))

        self.assertEqual(self.encoder.texts, ['Malaria', 'Paludism'])
        self.assert_vectors(concept, ['Malaria', 'Paludism'])

    def test_new_version_row_reuses_its_versioned_objects_vectors(self):
        concept = self.create_concept('Malaria', 'Paludism')
        versioned_object = concept.versioned_object
        self.index(versioned_object)
        new_row = versioned_object.clone()
        new_row.save()
        new_row.version = new_row.id
        new_row.save()
        new_row.set_locales(versioned_object.names.all(), type(versioned_object.names.first()))
        new_row.sources.add(self.source)  # an edit's new version joins HEAD
        self.encoder.reset()

        self.index(Concept.objects.get(id=new_row.id))

        self.assertEqual(self.encoder.texts, [])
        self.assert_vectors(new_row, ['Malaria', 'Paludism'])

    def test_encodes_a_chunk_of_docs_in_one_batched_call(self):
        self.source.match_algorithms = ['es']
        self.source.save()  # so that creating them writes no vectors
        concepts = [self.create_concept(f'Name {index}', f'Synonym {index}', 'Shared') for index in range(5)]
        self.source.match_algorithms = LLM
        self.source.save()
        concepts = list(Concept.objects.filter(id__in=[concept.id for concept in concepts]).order_by('id'))
        self.encoder.reset()

        self.index(*concepts)

        self.assertEqual(len(self.encoder.calls), 1)
        self.assertEqual(
            sorted(self.encoder.calls[0]),
            sorted(['Shared', *[f'Name {index}' for index in range(5)], *[f'Synonym {index}' for index in range(5)]])
        )
        for index, concept in enumerate(concepts):
            self.assert_vectors(concept, [f'Name {index}', f'Synonym {index}', 'Shared'])


@tag('es')
@override_settings(LM_MODEL_NAME=MODEL)
class VersionVectorSyncTest(VectorTestMixin, OCLTestCase):
    """HEAD isn't semantic: only a version's own flag decides whether its docs carry vectors."""
    def setUp(self):
        super().setUp()
        self.shared = [self.create_concept('Malaria', 'Paludism'), self.create_concept('Fever', 'Pyrexia')]
        self.own = self.create_concept('Cholera', 'Asiatic cholera')

    def sync(self, version):
        self.refresh()
        self.encoder.reset()
        with override_settings(TEST_MODE=False):
            summary = sync_concept_vectors(version, parallel=False)
        self.refresh()
        self.assertEqual(summary['failed_docs'], 0)
        self.assertEqual(summary['texts_encoded'], len(set(self.encoder.texts)))
        return {key: summary[key] for key in ('docs', 'filled', 'stripped')}

    def test_opting_a_version_in_embeds_only_its_docs_without_vectors(self):
        self.create_version('v1', LLM, self.shared)
        v2 = self.create_version('v2', ['es'], [*self.shared, self.own])
        self.index(*self.shared, self.own)
        self.assert_no_vectors(self.own)
        seq_nos = [self.seq_no(concept) for concept in self.shared]
        v2.match_algorithms = LLM
        v2.save()

        summary = self.sync(v2)

        self.assertEqual(summary, {'docs': 3, 'filled': 1, 'stripped': 0})
        self.assertEqual(self.encoder.texts, ['Asiatic cholera', 'Cholera'])
        self.assert_vectors(self.own, ['Cholera', 'Asiatic cholera'])
        self.assertEqual([self.seq_no(concept) for concept in self.shared], seq_nos)  # not rewritten

    def test_opting_a_version_out_keeps_the_vectors_another_semantic_version_uses(self):
        self.create_version('v1', LLM, self.shared)
        v2 = self.create_version('v2', LLM, [*self.shared, self.own])
        self.index(*self.shared, self.own)
        self.assert_vectors(self.own, ['Cholera', 'Asiatic cholera'])
        seq_nos = [self.seq_no(concept) for concept in self.shared]
        v2.match_algorithms = ['es']
        v2.save()

        summary = self.sync(v2)

        self.assertEqual(summary, {'docs': 3, 'filled': 0, 'stripped': 1})
        self.assertEqual(self.encoder.texts, [])
        self.assert_vectors(self.shared[0], ['Malaria', 'Paludism'])
        self.assert_vectors(self.shared[1], ['Fever', 'Pyrexia'])
        self.assertEqual([self.seq_no(concept) for concept in self.shared], seq_nos)  # not rewritten
        self.assert_no_vectors(self.own)

    def test_opting_a_version_out_keeps_vectors_when_head_is_semantic(self):
        v2 = self.create_version('v2', LLM, [*self.shared, self.own])
        self.index(*self.shared, self.own)
        self.source.match_algorithms = LLM
        self.source.save()
        v2.match_algorithms = ['es']
        v2.save()

        summary = self.sync(v2)

        self.assertEqual(summary, {'docs': 3, 'filled': 0, 'stripped': 0})
        self.assert_vectors(self.own, ['Cholera', 'Asiatic cholera'])

    def test_opting_head_in_fills_its_members_only(self):
        superseded = self.create_concept('Ague')
        superseded.sources.remove(self.source)
        self.create_version('v0', ['es'], [superseded])  # superseded: only in an old lexical release
        self.index(*self.shared, self.own, superseded)
        self.source.match_algorithms = LLM
        self.source.save()

        summary = self.sync(self.source)

        self.assertEqual(summary['filled'], summary['docs'])  # every HEAD member: latest rows and versioned objects
        self.assert_vectors(self.own, ['Cholera', 'Asiatic cholera'])
        self.assert_no_vectors(superseded)  # in no version, so no semantic $match can return it

    def test_sync_is_a_no_op_when_docs_already_match(self):
        v1 = self.create_version('v1', LLM, self.shared)
        self.index(*self.shared, self.own)

        summary = self.sync(v1)

        self.assertEqual(summary, {'docs': 2, 'filled': 0, 'stripped': 0})
        self.assertEqual(self.encoder.calls, [])

    def during_the_next_write(self, change):
        """Patches the sync's write: after its docs are prepared, and before they're sent, runs change()."""
        real_bulk = BatchIndexRun.bulk
        pending = [change]

        def bulk(doc, actions, *args, **kwargs):
            actions = list(actions)  # prepared from the flags as they were
            if pending:
                pending.pop()()
            return real_bulk(doc, iter(actions), *args, **kwargs)
        return patch('core.common.models.BatchIndexRun.bulk', side_effect=bulk)

    def opt_in_and_sync(self, version):
        """A version opts in, and the sync that queues runs at once: it finds the doc's vectors still there."""
        def change():
            Source.objects.filter(id=version.id).update(match_algorithms=LLM)
            with override_settings(TEST_MODE=False):
                self.assertEqual(sync_concept_vectors(version, parallel=False)['filled'], 0)
        return change

    def test_an_opt_in_during_another_versions_opt_out_is_repaired_by_its_recheck(self):
        v1 = self.create_version('v1', LLM, [*self.shared, self.own])
        v2 = self.create_version('v2', ['es'], [self.own])
        self.index(*self.shared, self.own)
        v1.match_algorithms = ['es']
        v1.save()

        # v1's sync prepares own's doc without vectors; v2 opts in and v2's sync runs before that write lands
        with self.during_the_next_write(self.opt_in_and_sync(v2)):
            self.sync(v1)
        self.assert_no_vectors(self.own)  # the race: v2 is semantic and own has no vectors

        self.assertEqual(self.sync(v2), {'docs': 1, 'filled': 1, 'stripped': 0})  # v2's recheck, minutes later
        self.assert_vectors(self.own, ['Cholera', 'Asiatic cholera'])
        self.assert_no_vectors(self.shared[0])

    def test_an_opt_out_and_back_in_during_a_sync_is_repaired_by_the_recheck(self):
        v1 = self.create_version('v1', LLM, [self.own])
        self.index(self.own)
        Source.objects.filter(id=v1.id).update(match_algorithms=['es'])  # v1 opts out

        # its sync prepares the strip; v1 opts back in and that sync runs before the strip lands
        with self.during_the_next_write(self.opt_in_and_sync(v1)):
            self.sync(v1)
        self.assert_no_vectors(self.own)

        self.assertEqual(self.sync(v1)['filled'], 1)  # the opt-in's recheck
        self.assert_vectors(self.own, ['Cholera', 'Asiatic cholera'])

    def test_sync_sees_vectors_written_since_the_last_refresh(self):
        v1 = self.create_version('v1', LLM, self.shared)
        self.es().indices.put_settings(index=self.index_name(), settings={'index': {'refresh_interval': '-1'}})
        self.addCleanup(
            self.es().indices.put_settings, index=self.index_name(), settings={'index': {'refresh_interval': None}})
        ConceptDocument().update(self.shared, refresh=False, parallel=False)  # vectors written, not yet searchable
        seq_nos = [self.seq_no(concept) for concept in self.shared]
        self.encoder.reset()

        with override_settings(TEST_MODE=False):
            summary = sync_concept_vectors(v1, parallel=False)

        self.assertEqual((summary['filled'], summary['stripped']), (0, 0))
        self.assertEqual([self.seq_no(concept) for concept in self.shared], seq_nos)
        self.assertEqual(self.encoder.calls, [])

    def test_sync_does_nothing_in_test_mode(self):
        v1 = self.create_version('v1', LLM, self.shared)

        self.assertIsNone(sync_concept_vectors(v1))

    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.Source.sync_concept_vectors_async')
    def test_seeding_a_semantic_version_queues_its_sync(self, sync_async_mock):
        v1 = self.create_version('v1', ['es'], [])
        v2 = self.create_version('v2', ['es'], [])  # v1 is no longer the latest release: nothing indexes it
        Source.objects.filter(id=v1.id).update(match_algorithms=LLM)

        seed_children_to_new_version('source', v1.id, False)

        sync_async_mock.assert_called_once_with(v1.created_by)
        self.assertEqual(
            set(v1.concepts.values_list('id', flat=True)), {self.shared[0].id, self.shared[1].id, self.own.id})
        sync_async_mock.reset_mock()
        seed_children_to_new_version('source', v2.id, False)
        sync_async_mock.assert_not_called()  # lexical

    @patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings'))
    @patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts'))
    @patch('core.sources.models.Source.sync_concept_vectors_async')
    def test_seeding_reads_the_flag_after_seeding(self, sync_async_mock):
        v1 = self.create_version('v1', ['es'], [])

        def opt_in_meanwhile(*_):  # the opt-in's own sync, and its recheck, find no members yet
            Source.objects.filter(id=v1.id).update(match_algorithms=LLM)
        with patch('core.sources.models.Source.update_children_counts', side_effect=opt_in_meanwhile):
            seed_children_to_new_version('source', v1.id, False)

        sync_async_mock.assert_called_once_with(v1.created_by)

    def test_a_seeded_semantic_release_gets_its_vectors_from_the_sync(self):
        v1 = self.create_version('v1', ['es'], [*self.shared, self.own])
        self.index(*self.shared, self.own)  # HEAD's docs as they were: no vectors
        Source.objects.filter(id=v1.id).update(match_algorithms=LLM)  # v1 was created vectorized

        self.assertEqual(self.sync(v1), {'docs': 3, 'filled': 3, 'stripped': 0})  # the sync its seeding queued

        self.assert_vectors(self.shared[0], ['Malaria', 'Paludism'])
        self.assert_vectors(self.own, ['Cholera', 'Asiatic cholera'])


@tag('es')
@override_settings(LM_MODEL_NAME=MODEL)
class ReindexKeepsSharedVectorsTest(VectorTestMixin, OCLTestCase):
    """HEAD isn't semantic, and a release that shares HEAD's rows is: rebuilding those rows keeps their vectors."""
    def setUp(self):
        super().setUp()
        self.concept = self.create_concept('Malaria', 'Paludism')
        self.plain = self.create_concept('Fever')
        self.release = self.create_version('v1', LLM, [self.concept])
        self.index(self.concept, self.plain)
        self.assert_vectors(self.concept, ['Malaria', 'Paludism'])
        self.encoder.reset()

    def test_manual_reindex_keeps_the_vectors_of_rows_in_a_semantic_release(self):
        with override_settings(TEST_MODE=False):
            index_source_concepts(self.source.id)

        self.assert_vectors(self.concept, ['Malaria', 'Paludism'])
        self.assert_no_vectors(self.plain)
        self.assertEqual(self.encoder.texts, [])  # reused

    def test_import_reindex_keeps_the_vectors_of_rows_in_a_semantic_release(self):
        self.import_update_and_check(index=True)

    def test_small_import_reindex_keeps_the_vectors_of_rows_in_a_semantic_release(self):
        self.import_update_and_check()  # no `index`: imports of up to IMPORT_INDEX_MAX_LINES lines index anyway

    def test_edit_keeps_the_vectors_of_the_row_it_supersedes(self):
        errors = Concept.create_new_version_for(
            instance=self.concept.clone(),
            data={'names': [{'locale': 'en', 'name': 'Malaria', 'locale_preferred': True},
                            {'locale': 'en', 'name': 'Paludism'}, {'locale': 'en', 'name': 'Swamp fever'}]},
            user=self.concept.created_by
        )
        self.assertEqual(errors, {})
        previous_row = Concept.objects.get(id=self.concept.id)
        self.assertFalse(previous_row.is_latest_version)

        handle_save('concepts', 'Concept', previous_row.id)  # what the edit queues for it (Concept.index)

        self.assert_vectors(previous_row, ['Malaria', 'Paludism'])  # still in v1: not stripped
        self.assertEqual(self.encoder.texts, [])

    def import_update_and_check(self, **importer_kwargs):
        with patch('core.importers.models.batch_index_resources') as batch_index_mock, \
                patch('core.importers.models.index_concepts_mapped_codes') as mapped_codes_mock:
            importer = BulkImportInline(
                content=None, username='ocladmin', update_if_exists=True, input_list=[{
                    'type': 'Concept', 'id': self.concept.mnemonic, 'concept_class': 'Misc', 'datatype': 'None',
                    'owner_type': 'Organization', 'owner': self.org.mnemonic, 'source': self.source.mnemonic,
                    'names': [
                        {'name': 'Malaria', 'locale': 'en', 'locale_preferred': True, 'name_type': 'Fully Specified'},
                        {'name': 'Paludism', 'locale': 'en', 'name_type': 'Synonym'},
                        {'name': 'Swamp fever', 'locale': 'en', 'name_type': 'Synonym'},
                    ]
                }], **importer_kwargs)
            importer.run()
            self.assertEqual(len(importer.updated), 1)
            with override_settings(TEST_MODE=False):
                for task_mock, task in [(batch_index_mock, batch_index_resources),
                                        (mapped_codes_mock, index_concepts_mapped_codes)]:
                    for call_args in task_mock.apply_async.call_args_list:
                        task(*call_args[0][0])

        previous_row = Concept.objects.get(id=self.concept.id)
        self.assertFalse(previous_row.is_latest_version)
        self.assert_vectors(previous_row, ['Malaria', 'Paludism'])  # still in v1: not stripped
        new_row = previous_row.versioned_object.get_latest_version()
        self.assert_no_vectors(new_row)  # in no semantic version
        self.assertEqual(self.encoder.texts, [])  # the previous row's vectors were reused

    def change_locale(self):
        """The repo's default locale becomes French, in which the concept has a preferred name."""
        ConceptNameFactory(concept=self.concept, name='Paludisme', locale='fr', locale_preferred=True)
        self.index(Concept.objects.get(id=self.concept.id))
        self.encoder.reset()
        self.source.default_locale = 'fr'
        self.source.supported_locales = ['fr', 'en']
        self.source.save()

    def test_locale_change_rebuilds_rows_with_vectors_so_their_display_vector_follows(self):
        self.change_locale()

        with override_settings(TEST_MODE=False):
            index_source_concepts(self.source.id, None, locales=['en', 'fr'])

        source = self.get_source(self.concept)
        self.assertEqual(source['_embeddings']['text'], 'Paludisme')
        self.assertEqual(source['name'], 'Paludisme')
        self.assertEqual(self.encoder.texts, [])  # every name already had a vector
        self.assert_no_vectors(self.plain)

    def test_locale_change_summary_counts_the_rows_with_vectors_and_the_rest(self):
        self.change_locale()
        queryset = get_concepts_to_index(self.source, ['en', 'fr'])

        with override_settings(TEST_MODE=False):
            summary = index_concepts_locale_change(self.source, queryset, False, False)

        self.assertEqual(summary['docs'], queryset.count())
        self.assertEqual((summary['batches'], summary['failed_docs']), (2, 0))  # one batch of each

    @patch('core.common.tasks.update_concepts_locale_fields', side_effect=BatchIndexingError(
        'failed', {'batches': 1, 'failed_batches': 1, 'docs': 3, 'failed_docs': 3}))
    def test_locale_change_rebuilds_rows_with_vectors_even_when_the_rest_fail(self, _):
        self.change_locale()

        with override_settings(TEST_MODE=False), self.assertRaises(BatchIndexingError) as raised:
            index_source_concepts(self.source.id, None, locales=['en', 'fr'])

        self.assertEqual(self.get_source(self.concept)['_embeddings']['text'], 'Paludisme')
        self.assertEqual(raised.exception.summary, {'batches': 2, 'failed_batches': 1, 'docs': 4, 'failed_docs': 3})


class IndexInPartsTest(OCLTestCase):
    """Batch indexing calls run one after another, each attempted whatever happened to the others."""
    def test_sums_the_parts_summaries(self):
        self.assertEqual(
            index_in_parts(lambda: {'docs': 2, 'batches': 1}, lambda: None, lambda: {'docs': 1, 'batches': 1}),
            {'docs': 3, 'batches': 2})
        self.assertIsNone(index_in_parts(lambda: None))  # TEST_MODE

    def test_attempts_every_part_then_raises_their_failures_with_the_summary_of_all(self):
        last = Mock(return_value={'docs': 5, 'failed_docs': 0})

        with self.assertRaises(BatchIndexingError) as raised:
            index_in_parts(
                Mock(side_effect=BatchIndexingError('first failed', {'docs': 2, 'failed_docs': 1})),
                Mock(side_effect=BatchIndexingError('second failed', {'docs': 3, 'failed_docs': 3}, rejected=True)),
                last)

        last.assert_called_once()
        self.assertEqual(raised.exception.summary, {'docs': 10, 'failed_docs': 4})
        self.assertTrue(raised.exception.rejected)
        self.assertIn('first failed', str(raised.exception))
        self.assertIn('second failed', str(raised.exception))

    def test_attempts_every_part_before_raising_any_other_error(self):
        last = Mock(return_value={'docs': 5})

        with self.assertRaisesRegex(ValueError, 'broken'):
            index_in_parts(Mock(side_effect=ValueError('broken')), last)

        last.assert_called_once()


class VectorSyncQueuingTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory(default_locale='en', supported_locales=['en'])
        self.version = OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.source.organization, version='v1',
            match_algorithms=['es'], released=False)

    @patch('core.sources.models.Source.sync_concept_vectors_async')
    @patch('core.sources.models.Source.index_concepts_async')
    def test_flag_flip_queues_a_vector_sync_not_a_reindex(self, index_concepts_async_mock, sync_async_mock):
        self.version.match_algorithms = LLM
        errors = Source.persist_changes(self.version, self.version.created_by, None)

        self.assertEqual(errors, {})
        sync_async_mock.assert_called_once_with(self.version.updated_by)
        index_concepts_async_mock.assert_not_called()

    @patch('core.sources.models.Source.sync_concept_vectors_async')
    @patch('core.sources.models.Source.index_concepts_async')
    def test_flag_flip_with_a_full_locale_reindex_queues_both(self, index_concepts_async_mock, sync_async_mock):
        self.version.match_algorithms = LLM
        self.version.supported_locales = None
        self.version.default_locale = 'es'
        errors = Source.persist_changes(self.version, self.version.created_by, None)

        self.assertEqual(errors, {})
        index_concepts_async_mock.assert_called_once_with(self.version.updated_by)  # every doc
        sync_async_mock.assert_called_once_with(self.version.updated_by)

    @patch('core.sources.models.Source.sync_concept_vectors_async')
    @patch('core.sources.models.Source.index_resources_for_self_as_latest_released')
    def test_releasing_and_vectorizing_in_one_change_does_both(self, index_released_mock, sync_async_mock):
        self.version.match_algorithms = LLM
        self.version.released = True
        errors = Source.persist_changes(self.version, self.version.created_by, None)

        self.assertEqual(errors, {})
        index_released_mock.assert_called_once_with(only_update=True)
        sync_async_mock.assert_called_once_with(self.version.updated_by)

    @patch('core.common.tasks.sync_concept_vectors')
    @patch('core.sources.models.Source.sync_concept_vectors_async')
    def test_sync_task_syncs_then_queues_one_delayed_recheck(self, sync_async_mock, sync_mock):
        sync_source_concept_vectors(self.version.id)  # pylint: disable=no-value-for-parameter

        self.assertEqual(sync_mock.call_args[0][0].id, self.version.id)
        sync_async_mock.assert_called_once_with(recheck=False, countdown=600)

    @patch('core.common.tasks.sync_concept_vectors')
    @patch('core.sources.models.Source.sync_concept_vectors_async')
    def test_the_recheck_queues_nothing_more(self, sync_async_mock, sync_mock):
        sync_source_concept_vectors(self.version.id, False)

        sync_mock.assert_called_once()
        sync_async_mock.assert_not_called()

    @patch('core.common.tasks.sync_concept_vectors', side_effect=BatchIndexingError('failed'))
    @patch('core.sources.models.Source.sync_concept_vectors_async')
    def test_a_failed_sync_still_queues_its_recheck(self, sync_async_mock, _):
        with self.assertRaises(BatchIndexingError):
            sync_source_concept_vectors(self.version.id)  # pylint: disable=no-value-for-parameter

        sync_async_mock.assert_called_once_with(recheck=False, countdown=600)

    @patch('celery.app.task.Task.apply_async')
    def test_a_queued_sync_keeps_its_arguments_for_recovery(self, celery_apply_async_mock):
        with override_settings(TEST_MODE=False):
            self.version.sync_concept_vectors_async(self.version.created_by, recheck=False, countdown=600)

        args, kwargs = celery_apply_async_mock.call_args
        self.assertEqual(args[0], (self.version.id, False))
        self.assertEqual(kwargs['countdown'], 600)
        self.assertEqual(kwargs['queue'], 'indexing')
        task = Task.objects.get(id=args[2])
        self.assertEqual(task.name, 'core.common.tasks.sync_source_concept_vectors')
        self.assertEqual(list(task.args), [self.version.id, False])  # a rerun is still a sync

    @patch('core.sources.models.sync_source_concept_vectors', Mock(__name__='sync_source_concept_vectors'))
    def test_in_test_mode_the_sync_runs_inline(self):
        from core.sources import models as source_models
        sync_task_mock = source_models.sync_source_concept_vectors
        tasks = Task.objects.count()

        self.assertIsNone(self.version.sync_concept_vectors_async())

        sync_task_mock.assert_called_once_with(self.version.id, True)
        self.assertEqual(Task.objects.count(), tasks)  # nothing queued, so no Task


class VectorSyncChunksMixin:
    """A version with 5 concepts, synced in chunks of 2 with Celery mocked."""
    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory()
        self.version = OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.source.organization, version='v1', match_algorithms=LLM)
        self.concept_ids = []
        for _ in range(5):
            concept = ConceptFactory(parent=self.source)
            concept.sources.add(self.version)
            self.concept_ids.append(concept.id)
        self.concept_ids.sort(reverse=True)
        self.synced = []
        self.recheck = Task.new(
            queue='indexing', user=self.version.created_by, name='core.common.tasks.sync_source_concept_vectors')
        patches = [
            patch('core.concepts.embeddings.sync_concept_vectors', side_effect=self.fake_sync),
            patch('core.sources.models.Source.sync_concept_vectors_async', return_value=self.recheck),
            patch.object(sync_source_concept_vectors_chunk, 'apply_async', return_value=Mock()),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.recheck_mock = Source.sync_concept_vectors_async
        self.queue_mock = sync_source_concept_vectors_chunk.apply_async

    def fake_sync(self, version, ids):
        self.assertEqual(version.id, self.version.id)
        self.synced.append(list(ids))
        return {'batches': 1, 'failed_batches': 0, 'docs': len(ids), 'failed_docs': 0, 'filled': len(ids)}

    def new_run(self, version=None, recheck=True):
        version = version or self.version
        return Task.new(
            queue='indexing', user=version.created_by, name='core.common.tasks.sync_source_concept_vectors',
            args=[version.id, recheck], state=STARTED)

    def start(self, task):
        """Runs the sync's own task under its Task row, as a worker would."""
        sync_source_concept_vectors.push_request(id=task.id)
        try:
            return sync_source_concept_vectors.run(*task.args)
        finally:
            sync_source_concept_vectors.pop_request()

    def run_last_queued_chunk(self):
        """
        Runs the chunk sent last under its own Task row, as a worker would. Returns its arguments. Nothing here commits,
        so this also shows each chunk is sent with the record of the one before it, not after a commit.
        """
        args, kwargs = self.queue_mock.call_args
        self.run_chunk(kwargs['task_id'], args[0])
        return args[0]

    @staticmethod
    def run_chunk(chunk_id, args, retries=0):
        sync_source_concept_vectors_chunk.push_request(id=chunk_id, retries=retries)
        try:
            sync_source_concept_vectors_chunk.run(*args)
        finally:
            sync_source_concept_vectors_chunk.pop_request()

    def run_to_the_end(self, task):
        self.start(task)
        for _ in range(10):
            if Task.objects.get(id=task.id).state != STARTED:
                return
            self.run_last_queued_chunk()
        self.fail('the run never ended')



@override_settings(VECTOR_SYNC_CHUNK_SIZE=2)
class VectorSyncChunksTest(VectorSyncChunksMixin, OCLTestCase):
    """
    A queued vector sync runs as a chain of short chunk tasks (VectorSyncRun), Celery mocked: each chunk queues the
    next one at bulk priority, and the sync's own Task row follows the whole run.
    """
    def test_chunks_are_queued_one_after_another_at_bulk_priority(self):
        task = self.new_run()

        self.assertEqual(self.start(task), HandOffTask.HANDED_OFF)
        self.assertEqual(self.queue_mock.call_count, 1)  # only the first chunk; it queues the next itself
        for queued in range(1, 4):
            args, kwargs = self.queue_mock.call_args
            self.assertEqual(args[0][:2], (task.id, queued - 1))
            self.assertEqual(kwargs['queue'], 'indexing')
            self.assertEqual(kwargs['priority'], BULK_INDEXING_PRIORITY)
            self.assertTrue(kwargs['persist_args'])
            self.assertEqual(self.queue_mock.call_count, queued)
            self.run_last_queued_chunk()

        self.assertEqual(self.queue_mock.call_count, 3)
        self.assertEqual(self.synced, [self.concept_ids[:2], self.concept_ids[2:4], self.concept_ids[4:]])
        chunk_ids = [call[1]['task_id'] for call in self.queue_mock.call_args_list]
        self.assertEqual(Task.objects.get(id=task.id).children, [*chunk_ids, self.recheck.id])

    def test_the_recheck_is_queued_once_after_the_last_chunk(self):
        task = self.new_run()
        self.start(task)
        self.run_last_queued_chunk()
        self.run_last_queued_chunk()

        self.recheck_mock.assert_not_called()

        self.run_last_queued_chunk()

        self.recheck_mock.assert_called_once_with(recheck=False, countdown=600)
        task.refresh_from_db()
        self.assertEqual(task.children[-1], self.recheck.id)
        self.assertIn(self.recheck, task.child_tasks)  # so revoking or rerunning the sync revokes it too

    def test_the_recheck_queues_no_recheck(self):
        self.run_to_the_end(self.new_run(recheck=False))

        self.recheck_mock.assert_not_called()

    def test_the_task_reports_running_then_the_final_summary(self):
        task = self.new_run()
        self.start(task)
        for done in range(2):
            self.run_last_queued_chunk()
            task.refresh_from_db()
            self.assertEqual(task.state, STARTED)
            self.assertIsNone(task.finished_at)
            self.assertEqual(get(task.summary, 'chunks'), done + 1)

        self.run_last_queued_chunk()

        task.refresh_from_db()
        self.assertEqual(task.state, SUCCESS)
        self.assertIsNotNone(task.finished_at)
        self.assertIsNone(task.error_message)
        self.assertEqual(
            task.summary, {'batches': 3, 'failed_batches': 0, 'docs': 5, 'failed_docs': 0, 'filled': 5, 'chunks': 3})

    def test_handing_off_leaves_the_task_started(self):
        task = self.new_run()

        sync_source_concept_vectors.on_success(HandOffTask.HANDED_OFF, task.id, task.args, {})
        sync_source_concept_vectors.after_return(SUCCESS, HandOffTask.HANDED_OFF, task.id, task.args, {}, None)

        task.refresh_from_db()
        self.assertEqual(task.state, STARTED)
        self.assertIsNone(task.finished_at)

    def test_a_chunk_that_raises_ends_the_run_as_failed_and_queues_the_recheck(self):
        task = self.new_run()
        self.start(task)
        self.run_last_queued_chunk()
        Source.sync_concept_vectors_async.reset_mock()
        with patch('core.concepts.embeddings.sync_concept_vectors', side_effect=RuntimeError('ES is down')):
            self.run_last_queued_chunk()

        task.refresh_from_db()
        self.assertEqual(task.state, FAILURE)
        self.assertIsNotNone(task.finished_at)
        self.assertEqual(task.error_message, 'Vector sync stopped at chunk 2: RuntimeError: ES is down')
        self.assertEqual(get(task.summary, 'chunks'), 2)
        self.assertEqual(get(task.summary, 'docs'), 2)  # what the chunks before it did
        self.assertEqual(self.queue_mock.call_count, 2)  # no chunk after it
        self.recheck_mock.assert_called_once_with(recheck=False, countdown=600)

    def test_failed_batches_let_the_next_chunks_run_then_fail_the_run(self):
        failed = {'batches': 1, 'failed_batches': 1, 'docs': 2, 'failed_docs': 2}
        task = self.new_run()
        self.start(task)
        with patch('core.concepts.embeddings.sync_concept_vectors', side_effect=BatchIndexingError('failed', failed)):
            self.run_last_queued_chunk()
        self.assertEqual(self.queue_mock.call_count, 2)
        self.run_last_queued_chunk()
        self.run_last_queued_chunk()

        task.refresh_from_db()
        self.assertEqual(task.state, FAILURE)
        self.assertEqual(
            task.error_message, 'Vector sync failed: 1 of 3 batch(es) and 2 of 5 document(s) failed to index')
        self.recheck_mock.assert_called_once()

    def test_es_refusing_writes_ends_the_run_at_that_chunk(self):
        failed = {'batches': 1, 'failed_batches': 1, 'docs': 2, 'failed_docs': 2}
        task = self.new_run()
        self.start(task)
        with patch('core.concepts.embeddings.sync_concept_vectors',
                   side_effect=BatchIndexingError('read-only', failed, rejected=True)):
            self.run_last_queued_chunk()

        task.refresh_from_db()
        self.assertEqual(task.state, FAILURE)
        self.assertEqual(self.queue_mock.call_count, 1)
        self.assertEqual(get(task.summary, 'failed_docs'), 2)

    def test_a_lost_workers_chunk_runs_again_and_resumes_the_run(self):
        self.assertTrue(sync_source_concept_vectors_chunk.acks_late)
        self.assertTrue(sync_source_concept_vectors_chunk.reject_on_worker_lost)
        task = self.new_run()
        self.start(task)
        self.run_last_queued_chunk()
        chunk_id = self.queue_mock.call_args[1]['task_id']
        Task.objects.filter(id=chunk_id).update(retry=1)  # its first run was lost before it recorded anything

        self.run_last_queued_chunk()

        self.assertEqual(self.synced[-1], self.concept_ids[2:4])
        task.refresh_from_db()
        self.assertEqual(task.state, STARTED)
        self.assertEqual(get(task.summary, 'chunks'), 2)

    def test_a_chunk_lost_too_often_ends_the_run_as_failed(self):
        task = self.new_run()
        self.start(task)
        Task.objects.filter(id=self.queue_mock.call_args[1]['task_id']).update(retry=3)

        self.run_last_queued_chunk()

        task.refresh_from_db()
        self.assertEqual(task.state, FAILURE)
        self.assertEqual(
            task.error_message, 'Vector sync stopped at chunk 1: RuntimeError: its worker was lost 3 times')
        self.assertEqual(self.synced, [])

    def test_a_chunk_run_twice_counts_once(self):
        task = self.new_run()
        self.start(task)
        self.run_last_queued_chunk()
        args, kwargs = self.queue_mock.call_args_list[0]

        self.run_chunk(kwargs['task_id'], args[0])  # redelivered after it recorded

        task.refresh_from_db()
        self.assertEqual(get(task.summary, 'chunks'), 1)
        self.assertEqual(get(task.summary, 'docs'), 2)
        self.assertEqual(self.queue_mock.call_count, 2)
        self.assertEqual(len(self.synced), 1)

    def test_a_revoked_run_queues_no_more_chunks(self):
        task = self.new_run()
        self.start(task)
        Task.objects.filter(id=task.id).update(state=REVOKED)

        self.run_last_queued_chunk()

        self.assertEqual(self.synced, [])
        self.assertEqual(self.queue_mock.call_count, 1)
        self.recheck_mock.assert_not_called()

    def test_a_second_sync_of_the_version_waits_for_the_first(self):
        first, second = self.new_run(), self.new_run()
        self.start(first)

        with patch.object(sync_source_concept_vectors, 'retry', side_effect=Retry()) as retry_mock:
            with self.assertRaises(Retry):
                self.start(second)
        retry_mock.assert_called_once_with(countdown=60, persist_args=True)
        self.assertEqual(self.queue_mock.call_count, 1)  # only the first run's chunk
        self.assertNotIn('chunks', Task.objects.get(id=second.id).summary or {})

        self.run_last_queued_chunk()
        self.run_last_queued_chunk()
        self.run_last_queued_chunk()  # the first run ends
        self.assertEqual(self.start(second), HandOffTask.HANDED_OFF)
        self.assertEqual(self.queue_mock.call_args[0][0], (second.id, 0, None))

    @patch('celery.app.task.Task.apply_async')
    def test_a_waiting_sync_keeps_its_arguments_through_many_retries_then_syncs_its_version(self, send_mock):
        first, second = self.new_run(), self.new_run()
        self.start(first)

        args = [self.version.id, True]
        for retries in range(6):  # past Celery's default limit of 3
            sync_source_concept_vectors.push_request(
                id=second.id, args=args, kwargs={}, retries=retries, called_directly=False, delivery_info={})
            try:
                with self.assertRaises(Retry):
                    sync_source_concept_vectors.run(*args)
            finally:
                sync_source_concept_vectors.pop_request()
            self.assertEqual(list(Task.objects.get(id=second.id).args), [self.version.id, True])

        self.assertEqual(send_mock.call_count, 6)
        self.assertEqual(list(send_mock.call_args[0][0]), [self.version.id, True])
        self.assertEqual(send_mock.call_args[0][2], second.id)
        self.assertEqual(send_mock.call_args[1]['countdown'], 60)
        for _ in range(3):
            self.run_last_queued_chunk()  # the first run ends
        self.synced = []
        self.run_to_the_end(Task.objects.get(id=second.id))
        self.assertEqual(self.synced, [self.concept_ids[:2], self.concept_ids[2:4], self.concept_ids[4:]])
        self.assertEqual(Task.objects.get(id=second.id).state, SUCCESS)

    def test_a_chunk_from_before_a_rerun_does_nothing(self):
        task = self.new_run()
        self.start(task)
        old_chunk_id, old_args = self.queue_mock.call_args[1]['task_id'], self.queue_mock.call_args[0][0]
        Task.objects.filter(id=task.id).update(state=STARTED, summary=None, children=[])  # as Task.rerun leaves it
        self.start(Task.objects.get(id=task.id))
        new_chunk_id = self.queue_mock.call_args[1]['task_id']
        self.assertEqual(old_args[1], 0)  # the same index as the new run's first chunk

        self.run_chunk(old_chunk_id, old_args)

        self.assertEqual(self.synced, [])
        task.refresh_from_db()
        self.assertEqual(task.state, STARTED)
        self.assertEqual(task.summary, {'chunks': 0})
        self.assertEqual(task.children, [new_chunk_id])
        self.assertFalse(VectorSyncRun(task).record(0, old_chunk_id, {'docs': 2}, None))
        self.assertEqual(Task.objects.get(id=task.id).state, STARTED)

    def test_a_chunk_that_cannot_be_sent_ends_the_run_and_leaves_no_child_behind(self):
        task = self.new_run()
        self.start(task)
        self.queue_mock.side_effect = [RuntimeError('broker down')]

        self.run_last_queued_chunk()

        task.refresh_from_db()
        self.assertEqual(task.state, FAILURE)
        self.assertEqual(task.error_message, 'Vector sync stopped at chunk 2: RuntimeError: broker down')
        self.assertEqual(len(task.children), 2)  # the first chunk and the recheck, no unsent chunk
        self.assertEqual(task.children[-1], self.recheck.id)
        self.assertFalse(Task.objects.filter(
            name__endswith='sync_source_concept_vectors_chunk', state=PENDING).exclude(id__in=task.children).exists())

    def test_a_chunk_whose_row_was_rolled_back_does_nothing(self):
        task = self.new_run()
        self.start(task)

        self.run_chunk('never-committed', (task.id, 0, None))

        self.assertEqual(self.synced, [])
        self.assertEqual(Task.objects.get(id=task.id).summary, {'chunks': 0})

    def test_a_workers_sync_without_a_row_does_nothing(self):
        sync_source_concept_vectors.push_request(id='rolled-back', called_directly=False)
        try:
            self.assertIsNone(sync_source_concept_vectors.run(self.version.id))
        finally:
            sync_source_concept_vectors.pop_request()

        self.assertEqual(self.synced, [])
        self.recheck_mock.assert_not_called()

    def test_the_start_hook_marks_a_run_started_until_it_hands_off(self):
        task = Task.new(
            queue='indexing', user=self.version.created_by, name='core.common.tasks.sync_source_concept_vectors',
            args=[self.version.id, True])

        sync_source_concept_vectors.before_start(task.id, [self.version.id, True], {})

        self.assertEqual(Task.objects.get(id=task.id).state, STARTED)

    def test_a_start_delivered_again_writes_nothing_to_a_run_that_handed_off(self):
        task = self.new_run()
        self.start(task)
        self.run_last_queued_chunk()
        before = Task.objects.filter(id=task.id).values().first()

        with patch('core.tasks.models.Task.before_start') as startup_write_mock:
            sync_source_concept_vectors.before_start(task.id, [self.version.id, True], {})
        self.assertEqual(self.start(Task.objects.get(id=task.id)), HandOffTask.HANDED_OFF)
        sync_source_concept_vectors.on_success(HandOffTask.HANDED_OFF, task.id, [self.version.id, True], {})
        sync_source_concept_vectors.after_return(
            SUCCESS, HandOffTask.HANDED_OFF, task.id, [self.version.id, True], {}, None)

        startup_write_mock.assert_not_called()
        self.assertEqual(Task.objects.filter(id=task.id).values().first(), before)

    @patch('celery.worker.request.Request.on_failure')
    def test_a_starter_lost_or_failing_after_its_handoff_leaves_the_run_alone(self, celery_on_failure_mock):
        task = self.new_run()
        self.start(task)
        before = Task.objects.filter(id=task.id).values().first()
        exc_info = Mock(exception=RuntimeError('lost'))

        HandOffRequest.on_failure(Mock(task=sync_source_concept_vectors, task_id=task.id), exc_info)
        sync_source_concept_vectors.on_failure(RuntimeError('lost'), task.id, [self.version.id, True], {}, None)
        sync_source_concept_vectors.after_return(
            FAILURE, RuntimeError('lost'), task.id, [self.version.id, True], {}, None)

        celery_on_failure_mock.assert_called_once()  # the message is still settled
        self.assertEqual(Task.objects.filter(id=task.id).values().first(), before)

    @patch('core.tasks.models.WorkerRequest.on_failure')
    def test_a_starter_lost_before_its_handoff_fails_its_run_as_before(self, worker_on_failure_mock):
        task = self.new_run()
        request = Mock(task=sync_source_concept_vectors, task_id=task.id)

        HandOffRequest.on_failure(request, Mock(exception=RuntimeError('lost')))

        worker_on_failure_mock.assert_called_once()  # which fails the Task row

    def test_a_start_delivered_again_leaves_the_run_to_its_chunks(self):
        task = self.new_run()
        self.start(task)
        self.run_last_queued_chunk()

        self.assertEqual(self.start(Task.objects.get(id=task.id)), HandOffTask.HANDED_OFF)

        task.refresh_from_db()
        self.assertEqual(self.queue_mock.call_count, 2)
        self.assertEqual(get(task.summary, 'chunks'), 1)
        self.assertEqual(get(task.summary, 'docs'), 2)
        self.run_last_queued_chunk()
        self.run_last_queued_chunk()
        self.assertEqual(Task.objects.get(id=task.id).state, SUCCESS)

    def test_a_start_delivered_again_after_the_run_ended_keeps_how_it_ended(self):
        task = self.new_run()
        self.run_to_the_end(task)
        Task.objects.filter(id=task.id).update(state=STARTED)  # as its start, delivered again, marks it

        self.start(Task.objects.get(id=task.id))

        task.refresh_from_db()
        self.assertEqual(task.state, SUCCESS)
        self.assertEqual(self.queue_mock.call_count, 3)
        self.recheck_mock.assert_called_once()

    def test_a_sync_of_another_version_does_not_wait(self):
        other = OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.source.organization, version='v2', match_algorithms=LLM)
        self.start(self.new_run())

        self.assertEqual(self.start(self.new_run(other)), HandOffTask.HANDED_OFF)
        self.assertEqual(self.queue_mock.call_count, 2)


@override_settings(VECTOR_SYNC_CHUNK_SIZE=2)
class VectorSyncChunksRaceTest(VectorSyncChunksMixin, OCLAPITransactionTestCase):
    """
    Chunks and a redelivered start racing a chunk's record, each on its own database connection, Celery mocked. The
    record holds the run's row lock while its transaction stays open, as a worker's does until it commits.
    """
    HOLD_SECONDS = 1

    def setUp(self):
        call_command(  # each test here starts from emptied tables
            'loaddata', 'core/fixtures/base_entities.yaml', 'core/fixtures/ocl_org.yaml', 'core/fixtures/roles.yaml',
            verbosity=0)
        super().setUp()

    def record_and_hold(self, task, chunk_id, index, sent, rollback=False):  # pylint: disable=too-many-arguments
        """Records chunk `index` on its own connection, then holds its transaction open before ending it."""
        try:
            with transaction.atomic():
                VectorSyncRun.of(task.id).record(
                    index, chunk_id, {'batches': 1, 'docs': 2}, self.concept_ids[2 * index + 1] if index < 2 else None)
                sent.set()
                time.sleep(self.HOLD_SECONDS)
                if rollback:
                    raise RuntimeError('the worker died')
        except RuntimeError:
            pass
        finally:
            connection.close()

    def in_thread(self, target, results, *args):
        def run():
            try:
                results.append(target(*args))
            finally:
                connection.close()
        return threading.Thread(target=run)

    def race(self, task, index, chunk_id, other, rollback=False):  # pylint: disable=too-many-arguments
        """Runs `other` once chunk `index`'s record has sent what's next, while it's still open. Returns its time."""
        sent, results = threading.Event(), []

        def timed():
            sent.wait(5)
            started = time.monotonic()
            other()
            return time.monotonic() - started

        threads = [
            threading.Thread(target=self.record_and_hold, args=(task, chunk_id, index, sent, rollback)),
            self.in_thread(timed, results),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        return results[0]

    def test_a_chunk_sent_before_its_record_commits_waits_for_the_commit_and_runs(self):
        task = self.new_run()
        self.start(task)
        chunk_id = self.queue_mock.call_args[1]['task_id']
        calls = self.queue_mock.call_count

        waited = self.race(task, 0, chunk_id, lambda: self.run_chunk(
            self.queue_mock.call_args[1]['task_id'], self.queue_mock.call_args[0][0]))

        self.assertGreaterEqual(waited, self.HOLD_SECONDS * 0.8)  # it waited for the commit, then ran
        self.assertEqual(self.queue_mock.call_count, calls + 2)
        self.assertEqual(self.synced, [self.concept_ids[2:4]])
        self.assertEqual(get(Task.objects.get(id=task.id).summary, 'chunks'), 2)

    def test_a_chunk_whose_record_rolls_back_after_sending_it_does_nothing(self):
        task = self.new_run()
        self.start(task)
        chunk_id = self.queue_mock.call_args[1]['task_id']

        self.race(task, 0, chunk_id, lambda: self.run_chunk(
            self.queue_mock.call_args[1]['task_id'], self.queue_mock.call_args[0][0]), rollback=True)

        self.assertEqual(self.synced, [])
        task.refresh_from_db()
        self.assertEqual(task.summary, {'chunks': 0})
        self.assertEqual(task.children, [chunk_id])  # the first chunk is still the one to run again

    def test_a_start_delivered_again_while_the_last_chunk_records_leaves_the_run_ended(self):
        task = self.new_run()
        self.start(task)
        self.run_last_queued_chunk()
        self.run_last_queued_chunk()
        last_chunk_id = self.queue_mock.call_args[1]['task_id']

        def redelivered_start():
            sync_source_concept_vectors.before_start(task.id, [self.version.id, True], {})
            self.start(Task.objects.get(id=task.id))

        self.race(task, 2, last_chunk_id, redelivered_start)

        task.refresh_from_db()
        self.assertEqual(task.state, SUCCESS)
        self.assertIsNotNone(task.finished_at)
        self.assertEqual(get(task.summary, 'chunks'), 3)

    def test_a_start_delivered_again_mid_run_keeps_the_new_chunk(self):
        task = self.new_run()
        self.start(task)
        chunk_id = self.queue_mock.call_args[1]['task_id']

        def redelivered_start():
            sync_source_concept_vectors.before_start(task.id, [self.version.id, True], {})
            self.start(Task.objects.get(id=task.id))

        self.race(task, 0, chunk_id, redelivered_start)

        task.refresh_from_db()
        self.assertEqual(task.state, STARTED)
        self.assertEqual(task.children, [chunk_id, self.queue_mock.call_args[1]['task_id']])
        self.assertEqual(get(task.summary, 'chunks'), 1)


class SourceConceptsIndexViewSyncVectorsTest(OCLAPITestCase):
    """Staff can re-run a version's vector sync without changing its flag, e.g. after a sync task was lost."""
    def setUp(self):
        super().setUp()
        self.token = UserProfile.objects.filter(is_superuser=True).first().get_token()
        self.source = OrganizationSourceFactory()
        self.version = OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.source.organization, version='v1', match_algorithms=LLM)

    def post(self, data, task_name):
        with patch(f'core.sources.views.{task_name}') as task_mock:
            task_mock.__name__ = task_name
            response = self.client.post(
                self.version.uri + 'concepts/indexes/', data, HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        return task_mock.apply_async.call_args[0][0]

    @patch('celery.app.task.Task.apply_async')
    def test_sync_vectors_persists_its_arguments(self, celery_apply_async_mock):
        with override_settings(TEST_MODE=False):
            response = self.client.post(
                self.version.uri + 'concepts/indexes/', {'sync_vectors': True},
                HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 202, response.data)
        task = Task.objects.get(id=response.data['id'])
        self.assertEqual(task.name, 'core.common.tasks.sync_source_concept_vectors')
        self.assertEqual(list(task.args), [self.version.id, True])  # a rerun is still a sync
        self.assertEqual(celery_apply_async_mock.call_args[0][0], (self.version.id, True))

    @patch('core.sources.models.sync_source_concept_vectors', Mock(__name__='sync_source_concept_vectors'))
    def test_sync_vectors_runs_inline_in_test_mode(self):
        from core.sources import models as source_models

        response = self.client.post(
            self.version.uri + 'concepts/indexes/', {'sync_vectors': True},
            HTTP_AUTHORIZATION='Token ' + self.token, format='json')

        self.assertEqual(response.status_code, 202, response.data)
        self.assertFalse(response.data)  # no Task to describe
        source_models.sync_source_concept_vectors.assert_called_once_with(self.version.id, True)

    def test_without_sync_vectors_queues_the_full_reindex_as_before(self):
        self.assertEqual(
            self.post({}, 'index_source_concepts'), (self.version.id, None, False, True, True, True))


class VersionCreateInheritsVectorizationTest(OCLAPITestCase):
    """Decision V1: a new version inherits HEAD's match algorithms, and only HEAD's, unless the request sets them."""
    def setUp(self):
        super().setUp()
        self.organization = Organization.objects.first()
        self.token = UserProfile.objects.filter(is_superuser=True).first().get_token()
        self.source = OrganizationSourceFactory(organization=self.organization)

    def create(self, token=None, **data):
        with patch('core.sources.models.index_source_concepts', Mock(__name__='index_source_concepts')), \
                patch('core.sources.models.index_source_mappings', Mock(__name__='index_source_mappings')):
            response = self.client.post(
                f'/orgs/{self.organization.mnemonic}/sources/{self.source.mnemonic}/versions/',
                {'id': 'v-new', 'description': 'new', 'released': True, **data},
                HTTP_AUTHORIZATION='Token ' + (token or self.token), format='json'
            )
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['match_algorithms'], self.source.versions.get(version='v-new').match_algorithms

    def test_inherits_llm_from_semantic_head(self):
        self.source.match_algorithms = LLM
        self.source.save()

        api_value, stored = self.create()

        self.assertEqual(sorted(api_value), LLM)
        self.assertEqual(sorted(stored), LLM)

    def test_a_semantic_latest_release_does_not_make_the_new_version_semantic(self):
        OrganizationSourceFactory(
            mnemonic=self.source.mnemonic, organization=self.organization, version='v1', released=True,
            match_algorithms=LLM)

        api_value, stored = self.create()

        self.assertEqual(api_value, ['es'])
        self.assertEqual(stored, ['es'])

    def test_not_vectorized_when_head_is_not(self):
        _, stored = self.create()

        self.assertEqual(stored, ['es'])
        self.assertEqual(Source(match_algorithms=None).get_match_algorithms_for_new_version(), ['es'])

    def test_owner_can_opt_a_new_release_in_when_head_is_lexical(self):
        _, stored = self.create(match_algorithms=LLM)

        self.assertEqual(sorted(stored), LLM)

    def test_owner_can_opt_a_new_release_out(self):
        self.source.match_algorithms = LLM
        self.source.save()

        _, stored = self.create(match_algorithms=['es'])

        self.assertEqual(stored, ['es'])

    def test_a_member_who_is_not_staff_inherits_it_too(self):
        self.source.match_algorithms = LLM
        self.source.save()
        member = UserProfileFactory()
        self.organization.members.add(member)

        _, stored = self.create(token=member.get_token())

        self.assertEqual(sorted(stored), LLM)


@tag('es')
class ConceptVectorMappingCommandTest(OCLTestCase):
    """The deploy step that adds the vector provenance fields to an existing concepts index (mapped as before #247)."""
    def setUp(self):
        super().setUp()
        self.es = connections.get_connection()
        self.index = f'concepts-mapping-test-{uuid.uuid4().hex[:8]}'
        vector_doc = {'type': 'nested', 'properties': {'vector': {'type': 'dense_vector'}, 'type': {'type': 'text'}}}
        self.es.indices.create(index=self.index, mappings={'properties': {
            '_embeddings': vector_doc, '_synonyms_embeddings': vector_doc, 'name': {'type': 'text'}}})
        self.addCleanup(self.es.indices.delete, index=self.index)

    def mapping(self):
        return self.es.indices.get_mapping(index=self.index)[self.index]['mappings']['properties']

    def call(self, *args):
        out = StringIO()
        call_command('concept_vector_mapping', '--index', self.index, *args, stdout=out)
        return out.getvalue()

    def test_check_fails_while_the_fields_are_missing(self):
        with self.assertRaisesRegex(CommandError, '_embeddings.text'):
            self.call('--check')
        self.assertNotIn('text', self.mapping()['_embeddings']['properties'])  # --check changed nothing

    def test_adds_the_fields_and_leaves_the_rest(self):
        output = self.call()

        mapping = self.mapping()
        for field in ('_embeddings', '_synonyms_embeddings'):
            self.assertEqual(
                mapping[field]['properties']['text'], {'type': 'keyword', 'index': False, 'doc_values': False})
            self.assertEqual(mapping[field]['properties']['type'], {'type': 'text'})
        self.assertEqual(mapping['_embeddings_model'], {'type': 'keyword'})
        self.assertIn('ok', output)
        self.assertIn('ok', self.call('--check'))
        self.call()  # again: nothing to change

    def test_refuses_a_field_already_mapped_differently(self):
        self.es.indices.put_mapping(index=self.index, properties={'_embeddings_model': {'type': 'text'}})

        with self.assertRaisesRegex(CommandError, '_embeddings_model'):
            self.call()
