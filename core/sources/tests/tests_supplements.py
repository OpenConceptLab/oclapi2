from core.collections.models import Collection, Expansion
from core.collections.tests.factories import OrganizationCollectionFactory
from core.common.tests import OCLTestCase

DE = 'http://example.org/cs/base-de'


class DeclaredSupplementsTest(OCLTestCase):
    def test_a_new_collection_version_declares_what_its_head_declares(self):
        head = OrganizationCollectionFactory(declared_supplements=[f'{DE}|1.0.0'])
        version = Collection(mnemonic=head.mnemonic, version='v1')
        version.update_version_data(head)
        self.assertEqual(version.declared_supplements, [f'{DE}|1.0.0'])

    def test_a_collection_declares_none_and_an_expansion_used_none_by_default(self):
        collection = OrganizationCollectionFactory()
        self.assertEqual(collection.declared_supplements, [])
        self.assertEqual(Expansion(collection_version=collection).supplements_used, [])
