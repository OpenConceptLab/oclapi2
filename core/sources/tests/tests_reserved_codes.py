import json

from core.collections.evaluation import ExpansionEvaluation
from core.collections.tests.factories import ExpansionFactory, UserCollectionFactory
from core.common.tests import OCLTestCase, OCLAPITestCase
from core.concepts.tests.factories import ConceptNameFactory
from core.sources.constants import SUPPLEMENT_TYPE_EXTENSION_CODES
from core.sources.models import Source
from core.sources.reserved_codes import DEFAULT_DISPLAY, locate, space_of
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.sources.tests.tests_supplements import BASE, SupplementsTestMixin
from core.users.tests.factories import UserProfileFactory

SPACES = [{'pattern': 'X.+', 'display': ''}, {'pattern': 'Z.+', 'display': 'Local Code'}]


class ReservedCodeSpacesTest(OCLTestCase):
    def test_a_code_in_a_reserved_code_space_is_located_with_the_space_and_its_default_display(self):
        source = OrganizationSourceFactory(reserved_code_spaces=SPACES)

        user_assigned = locate(source, 'X99')
        self.assertEqual(user_assigned.code, 'X99')
        self.assertEqual(user_assigned.version, source)
        self.assertEqual(user_assigned.space, SPACES[0])
        self.assertEqual(user_assigned.default_display, DEFAULT_DISPLAY)
        self.assertEqual(DEFAULT_DISPLAY, 'User-assigned')
        self.assertEqual(locate(source, 'Z1').default_display, 'Local Code')

    def test_a_pattern_matches_the_whole_code(self):
        source = OrganizationSourceFactory(reserved_code_spaces=SPACES)

        self.assertIsNone(locate(source, 'Y1'))
        self.assertIsNone(locate(source, 'X'))  # X.+ needs a character after the X
        self.assertIsNone(locate(source, 'AX1'))
        self.assertIsNone(locate(source, ''))

    def test_a_source_reserves_no_code_space_by_default(self):
        source = OrganizationSourceFactory()

        self.assertEqual(source.reserved_code_spaces, [])
        self.assertIsNone(locate(source, 'X99'))

    def test_a_pattern_that_cant_run_reserves_nothing(self):
        source = OrganizationSourceFactory(reserved_code_spaces=[{'pattern': '('}, {'display': 'No pattern'}, 'X.+'])

        self.assertIsNone(space_of(source, '('))
        self.assertIsNone(space_of(source, 'X1'))

    def test_a_new_version_reserves_what_its_head_reserves(self):
        head = OrganizationSourceFactory(reserved_code_spaces=SPACES)
        version = Source(mnemonic=head.mnemonic, version='v1')

        version.update_version_data(head)

        self.assertEqual(version.reserved_code_spaces, SPACES)
        self.assertIsNot(version.reserved_code_spaces, head.reserved_code_spaces)


LOCAL = 'http://example.org/cs/base-local'
OTHER = 'http://example.org/cs/base-other'


def name(text):
    return ConceptNameFactory.build(name=text, locale='en', locale_preferred=True)


class ExtensionCodesTest(SupplementsTestMixin, OCLTestCase):
    """An extension-codes supplement in use defines codes in its code system's reserved code spaces"""

    def setUp(self):
        super().setUp()
        for version in (self.base, self.v1, self.v2):
            version.reserved_code_spaces = SPACES
            version.save()
        self.local = self.extension_codes(LOCAL, {
            'XL1': ([name('Local Code One')], {}), 'c2': ([name('Code c2 from the supplement')], {}),
            'Q1': ([name('Outside')], {})})

    def extension_codes(self, url, concepts, supplement_type=SUPPLEMENT_TYPE_EXTENSION_CODES):
        release = self.supplement(url, supplements=f'{BASE}|1.0.0', concepts=concepts)
        Source.objects.filter(canonical_url=url).update(supplement_type=supplement_type)
        release.refresh_from_db()
        return release

    @staticmethod
    def uses(base, *named):
        return ExpansionEvaluation(fhir_rules=True, supplements=named).supplements_for(base)

    def test_one_in_use_defines_a_code_in_a_reserved_code_space(self):
        found = locate(self.v1, 'XL1', self.uses(self.v1, LOCAL))

        self.assertEqual(found.definition.mnemonic, 'XL1')
        self.assertEqual([item.name for item in found.definition.names.all()], ['Local Code One'])
        self.assertEqual(found.use.version, self.local)
        self.assertEqual(found.default_display, DEFAULT_DISPLAY)

    def test_one_not_in_use_defines_nothing(self):
        found = locate(self.v1, 'XL1', self.uses(self.v1))

        self.assertIsNone(found.definition)
        self.assertIsNone(found.use)

    def test_it_defines_no_code_outside_the_reserved_code_spaces(self):
        self.assertIsNone(locate(self.v1, 'Q1', self.uses(self.v1, LOCAL)))

    def test_only_an_extension_codes_supplement_defines_codes(self):
        self.extension_codes(OTHER, {'XO1': ([name('Other One')], {})}, supplement_type='lang-pack')

        found = locate(self.v1, 'XO1', self.uses(self.v1, OTHER))

        self.assertIsNone(found.definition)

    def test_the_first_in_use_that_defines_the_code_defines_it(self):
        other = self.extension_codes(OTHER, {'XL1': ([name('Other Local One')], {})})

        found = locate(self.v1, 'XL1', self.uses(self.v1, OTHER, LOCAL))

        self.assertEqual(found.use.version, other)
        self.assertEqual([item.name for item in found.definition.names.all()], ['Other Local One'])

    def test_a_code_system_that_isnt_case_sensitive_matches_its_code_ignoring_case(self):
        for version in (self.base, self.v1):
            version.case_sensitive = False
            version.save()

        found = locate(self.v1, 'Xl1', self.uses(self.v1, LOCAL))  # in X.+, whose pattern is matched as it is

        self.assertEqual(found.definition.mnemonic, 'XL1')

    def test_a_display_for_a_code_the_code_system_defines_adds_to_its_names(self):
        concept = self.v1.concepts.get(mnemonic='c2')

        merged = ExpansionEvaluation(fhir_rules=True, supplements=[LOCAL]).merged(self.v1, [concept])[concept.id]

        self.assertEqual([(item.item.name, item.use.version if item.use else None) for item in merged.names], [
            ('Code c2', None), ('Code c2 from the supplement', self.local)])

    def test_a_definition_matches_a_code_as_the_merge_does_whatever_form_it_is_stored_in(self):
        self.extension_codes(OTHER, {'X1%26Y': ([name('Stored encoded')], {})})

        found = locate(self.v1, 'X1&Y', self.uses(self.v1, OTHER))

        self.assertEqual(found.definition.mnemonic, 'X1%26Y')


class ReservedCodeSpacesAPITest(OCLAPITestCase):
    """The API neither shows nor takes a source's reserved code spaces, nor an expansion's reserved codes"""

    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.source = UserSourceFactory(user=self.user, reserved_code_spaces=SPACES)
        self.token = 'Token ' + self.user.get_token()

    def test_a_source_and_its_versions_dont_show_them(self):
        OrganizationSourceFactory(version='v1', mnemonic=self.source.mnemonic, user=self.user, organization=None,
                                  reserved_code_spaces=SPACES)
        for url in (self.source.uri, self.source.uri + 'v1/', self.source.uri + 'versions/'):
            with self.subTest(url):
                response = self.client.get(url + '?verbose=true', HTTP_AUTHORIZATION=self.token)

                self.assertEqual(response.status_code, 200)
                self.assertNotIn('reserved_code_spaces', json.dumps(response.data, default=str))

    def test_a_write_doesnt_set_them(self):
        response = self.client.put(
            self.source.uri, {'name': 'renamed', 'reserved_code_spaces': [{'pattern': 'Q.+', 'display': ''}]},
            HTTP_AUTHORIZATION=self.token, format='json')

        self.assertEqual(response.status_code, 200, response.data)
        self.source.refresh_from_db()
        self.assertEqual(self.source.name, 'renamed')
        self.assertEqual(self.source.reserved_code_spaces, SPACES)

    def test_an_expansion_doesnt_show_its_reserved_codes(self):
        collection = UserCollectionFactory(user=self.user)
        expansion = ExpansionFactory(collection_version=collection, reserved_codes=[{'id': 1, 'all': True}])

        response = self.client.get(expansion.uri + '?verbose=true', HTTP_AUTHORIZATION=self.token)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('reserved_codes', json.dumps(response.data, default=str))
