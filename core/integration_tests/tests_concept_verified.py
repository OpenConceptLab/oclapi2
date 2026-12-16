from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings, tag
from elasticsearch_dsl.connections import connections

from core.collections.tests.factories import OrganizationCollectionFactory
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tasks import index_source_concepts
from core.common.tests import OCLAPITestCase, OCLTestCase
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.integration_tests.tests_repo_verification import VALID
from core.sources.tests.factories import OrganizationSourceFactory
from core.users.tests.factories import UserProfileFactory


class ConceptIsVerifiedTest(OCLTestCase):
    """A concept is verified while it's in its source's latest release, and that release has a record (#3027)"""

    def setUp(self):
        super().setUp()
        self.head = OrganizationSourceFactory()
        self.concept = ConceptFactory(parent=self.head)
        self.concept.sources.add(self.head)

    def release(self, version, verification=None, concepts=()):
        release = OrganizationSourceFactory(
            mnemonic=self.head.mnemonic, organization=self.head.organization, version=version, released=True,
            verification=verification)
        for concept in concepts:
            concept.sources.add(release)
        return release

    def fresh(self):
        return type(self.concept).objects.get(id=self.concept.id)

    def test_in_a_verified_latest_release(self):
        self.release('v1', VALID, [self.concept])
        self.assertTrue(self.fresh().is_verified)

    def test_in_a_latest_release_with_no_record(self):
        self.release('v1', None, [self.concept])
        self.assertFalse(self.fresh().is_verified)

    def test_not_in_the_verified_release(self):
        self.release('v1', VALID)
        self.assertFalse(self.fresh().is_verified)

    def test_a_newer_release_without_a_record(self):
        self.release('v1', VALID, [self.concept])
        self.release('v2', None, [self.concept])
        self.assertFalse(self.fresh().is_verified)

    def on_a_list_page(self, user=None):
        concept, user = self.fresh(), user or self.head.created_by
        with self.assertNumQueries(1):
            type(concept).load_verified([concept], user)
        return concept

    def test_on_a_list_page_a_release_with_no_record_needs_no_query_of_its_own(self):
        self.release('v1', None, [self.concept])
        concept = self.on_a_list_page()
        with self.assertNumQueries(0):
            self.assertFalse(concept.is_verified_in_list)

    def test_on_a_list_page_a_newer_unreleased_version_with_no_record_keeps_the_latest_release_s_flag(self):
        self.release('v1', VALID, [self.concept])
        unreleased = OrganizationSourceFactory(
            mnemonic=self.head.mnemonic, organization=self.head.organization, version='v2', released=False)
        self.concept.sources.add(unreleased)
        self.assertTrue(self.on_a_list_page().is_verified_in_list)

    def test_on_a_list_page_a_newer_release_without_the_concept_clears_the_flag(self):
        self.release('v1', VALID, [self.concept])
        self.release('v2', VALID)
        self.assertFalse(self.on_a_list_page().is_verified_in_list)

    def test_being_in_the_latest_release_is_read_once(self):
        self.release('v1', VALID, [self.concept])
        concept = self.fresh()
        self.assertTrue(concept.is_in_latest_source_version)  # what indexing a concept reads first
        with self.assertNumQueries(0):
            self.assertTrue(concept.is_verified)

    def test_on_a_list_page_the_verified_release_is_named_to_those_who_can_view_it(self):
        release = self.release('v1', VALID, [self.concept])
        outsider = UserProfileFactory()
        for access, name in [(release.public_access, 'v1'), (ACCESS_TYPE_NONE, None)]:
            type(release).objects.filter(id=release.id).update(public_access=access)
            for user, expected in [(outsider, name), (self.head.created_by, 'v1')]:
                for concept in (self.on_a_list_page(user), self.fresh()):  # as a page loads it, and row by row
                    with self.subTest(access=access, user=user, loaded=hasattr(concept, '_verified_release_name')):
                        self.assertEqual(concept.get_verified_source_version(user), expected)

    def test_no_verified_release_is_named_of_a_release_with_no_record(self):
        self.release('v1', None, [self.concept])
        self.assertIsNone(self.on_a_list_page().get_verified_source_version(self.head.created_by))


class ReleaseFlagWriteTest(OCLTestCase):
    """A queued write of the release flag takes the verified flag from the release as it is when the write runs."""
    def setUp(self):
        super().setUp()
        self.head = OrganizationSourceFactory()
        self.release = OrganizationSourceFactory(
            mnemonic=self.head.mnemonic, organization=self.head.organization, version='v1', released=True,
            verification=VALID)

    def written(self, partial_doc):
        with patch('core.sources.models.Source.batch_index') as batch_index_mock:
            index_source_concepts(self.release.id, partial_doc)
        return batch_index_mock.call_args.kwargs['partial_doc']

    def test_a_write_queued_before_the_record_was_cleared_writes_unverified(self):
        queued = {'is_in_latest_source_version': True}  # what setting the record queued
        self.assertEqual(self.written(queued), {**queued, 'verified': True})

        type(self.release).objects.filter(id=self.release.id).update(verification=None)

        self.assertEqual(self.written(queued), {**queued, 'verified': False})

    def test_a_release_that_is_no_longer_the_latest_is_written_unverified(self):
        self.assertEqual(
            self.release.with_verified({'is_in_latest_source_version': False}),
            {'is_in_latest_source_version': False, 'verified': False})

    def test_a_write_of_other_fields_is_left_as_it_is(self):
        self.assertEqual(self.written({'retired': True}), {'retired': True})


class DeletedReleaseTest(OCLTestCase):
    """Deleting a release indexes its repository again: its verified flag follows its latest release."""
    def test_the_repository_is_indexed_again_once_the_delete_commits(self):
        for factory in (OrganizationSourceFactory, OrganizationCollectionFactory):
            head = factory()
            for released, indexed in [(True, [head.id]), (False, [])]:
                version = factory(
                    mnemonic=head.mnemonic, organization=head.organization, version=f'v{released}', released=released,
                    verification=VALID)
                with self.subTest(model=factory, released=released), \
                        patch('core.common.models.delete_s3_objects'), \
                        patch.object(type(head), 'index', autospec=True) as index_mock:
                    with self.captureOnCommitCallbacks(execute=True):
                        version.delete(force=True)
                    self.assertEqual([call.args[0].id for call in index_mock.call_args_list], indexed)


@tag('es')
@override_settings(ES_SYNC=True, ELASTICSEARCH_DSL_AUTOSYNC=True, ELASTICSEARCH_DSL_AUTO_REFRESH=True)
class UnflaggedConceptSearchTest(OCLAPITestCase):
    """A concept document written before the verified field has no value: it's unverified, as its list row says."""
    def test_a_document_without_the_flag_is_unverified_in_the_filter_and_the_facet(self):
        self.patch_concept_es_mapping_for_ci()
        word = f'zz{uuid4().hex[:12]}'  # the index outlives a test, so each run searches its own word
        head = OrganizationSourceFactory()
        concept = ConceptFactory(parent=head, mnemonic=word)
        rows = Concept.objects.filter(mnemonic=word, parent=head)
        ConceptDocument().update(rows, refresh=True)
        for row in rows:
            connections.get_connection().update(
                index='concepts', id=row.id, script={'source': "ctx._source.remove('verified')"}, refresh=True)

        url = f'{head.concepts_url}?q={word}'
        self.assertEqual([item['id'] for item in self.client.get(url + '&verified=false').json()], [concept.mnemonic])
        self.assertEqual(self.client.get(url + '&verified=true').json(), [])
        facets = self.client.get(url + '&facetsOnly=true').json()['facets']['fields']
        self.assertEqual([(name, count) for name, count, _ in facets['verified']], [('false', 1)])
