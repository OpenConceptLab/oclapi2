from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory
from core.integration_tests.tests_repo_verification import VALID
from core.sources.tests.factories import OrganizationSourceFactory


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

    def on_a_list_page(self):
        concept = self.fresh()
        with self.assertNumQueries(1):
            type(concept).load_verified([concept])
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
