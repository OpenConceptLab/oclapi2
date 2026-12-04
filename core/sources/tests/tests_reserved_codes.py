from core.collections.models import Expansion
from core.collections.tests.factories import OrganizationCollectionFactory
from core.common.tests import OCLTestCase
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory

SPACES = [{'pattern': 'X.+', 'display': ''}, {'pattern': 'Z.+', 'display': 'Local Code'}]


class ReservedCodeSpacesTest(OCLTestCase):
    def test_a_source_reserves_no_code_space_by_default(self):
        self.assertEqual(OrganizationSourceFactory().reserved_code_spaces, [])

    def test_a_new_version_reserves_what_its_head_reserves(self):
        head = OrganizationSourceFactory(reserved_code_spaces=SPACES)
        version = Source(mnemonic=head.mnemonic, version='v1')

        version.update_version_data(head)

        self.assertEqual(version.reserved_code_spaces, SPACES)
        self.assertIsNot(version.reserved_code_spaces, head.reserved_code_spaces)

    def test_an_expansion_holds_no_reserved_code_by_default(self):
        self.assertEqual(Expansion(collection_version=OrganizationCollectionFactory()).reserved_codes, [])
