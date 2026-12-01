"""
Reserved code spaces and extension-codes supplements in the request's workspace (core.fhir.workspace): what OCL's
model holds of the IG's extension-codes setup, and what its evaluation selects from it.
"""
from core.common.tests import OCLTestCase
from core.fhir.engine import ig_fixtures
from core.fhir.engine.ig_fixtures import EC_BASE, RESERVED_CODE_SPACE
from core.fhir.resolve import FhirResolver
from core.fhir.workspace.tests import WorkspaceTestMixin, carried, release, set_toggle, value_set
from core.fhir.workspace.workspace import Workspace, stored_forms
from core.sources.models import Source
from core.sources.supplements import DEFAULT, NAMED
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE

STORED = 'http://example.org/fhir/CodeSystem/stored'

EC_SPACES = [{'pattern': 'X.+', 'display': ''}, {'pattern': 'Z.+', 'display': 'Local Code'}]


class LoadedReservedCodeSpacesTest(WorkspaceTestMixin, OCLTestCase):
    def test_a_carried_code_system_reserves_the_code_spaces_its_extensions_give(self):
        with self.workspace(ig_fixtures.ec_base()).open() as workspace:
            version = workspace.resolve(Source, EC_BASE, '1.0.0')

            self.assertEqual(version.reserved_code_spaces, EC_SPACES)
            self.assertEqual(Source.objects.get(id=version.id).reserved_code_spaces, EC_SPACES)
            self.assertEqual(Source.objects.get(canonical_url=EC_BASE, version='HEAD').reserved_code_spaces, EC_SPACES)

    def test_an_extension_without_a_pattern_reserves_nothing(self):
        base = ig_fixtures.ec_base()
        base['extension'] = [
            {'url': RESERVED_CODE_SPACE, 'extension': [{'url': 'default-display', 'valueString': 'No pattern'}]},
            {'url': RESERVED_CODE_SPACE, 'extension': [{'url': 'reservedCodeSpace', 'valueString': ''}]},
            {'url': RESERVED_CODE_SPACE, 'extension': [{'url': 'reservedCodeSpace', 'valueInteger': 1}]},
            {'url': RESERVED_CODE_SPACE, 'valueString': 'Q.+'},  # not the IG's form: one with sub-extensions
            {'url': 'http://example.org/other', 'extension': [{'url': 'reservedCodeSpace', 'valueString': 'Y.+'}]},
            {'url': RESERVED_CODE_SPACE, 'extension': 1},
            {'url': RESERVED_CODE_SPACE, 'extension': ['reservedCodeSpace', {'url': 1, 'valueString': 'V.+'}]},
        ]
        with self.workspace(base).open() as workspace:
            self.assertEqual(workspace.resolve(Source, EC_BASE, '1.0.0').reserved_code_spaces, [])

    def test_a_code_system_without_the_extension_reserves_nothing(self):
        with self.workspace(ig_fixtures.simple()).open() as workspace:
            version = workspace.resolve(Source, f'{ig_fixtures.TEST}/CodeSystem/simple', '0.1.0')

            self.assertEqual(version.reserved_code_spaces, [])


def ec_setup():
    """The extension-codes suite's setup: ec-base, both supplements and the value sets"""
    return [ig_fixtures.ec_base(), ig_fixtures.ec_supplement('global'), ig_fixtures.ec_supplement('local'),
            *(ig_fixtures.ec_value_set(name, include) for name, include in ig_fixtures.EC_VALUE_SETS.items())]


def ec_url(name):
    return f'{ig_fixtures.TEST}/ValueSet/ec-{name}'


class ReservedMembersInWorkspaceTest(WorkspaceTestMixin, OCLTestCase):
    def expanded(self, name, *extra):
        """(members, whether it has members it can't list, the reserved MemberRows) of a carried ec value set"""
        with self.workspace(*ec_setup(), *extra).open() as workspace:
            expansion = workspace.expand(self.target(workspace, ec_url(name)))
            rows = workspace.member_entries(expansion)
            return set(workspace.members(expansion)), expansion.has_unlisted_members, [
                row for row in rows if row.reserved is not None]

    def test_a_listed_reserved_code_is_a_member(self):
        members, unlisted, reserved = self.expanded('listed')

        self.assertEqual(members, {(EC_BASE, '1.0.0', 'A1'), (EC_BASE, '1.0.0', 'X99')})
        self.assertFalse(unlisted)
        self.assertEqual(len(reserved), 1)
        row = reserved[0]
        self.assertEqual((row.code, row.concept_id, row.carried), ('X99', None, True))
        self.assertEqual(row.reserved.default_display, 'User-assigned')

    def test_codes_listed_from_the_reserved_code_spaces_are_members_whoever_defines_them(self):
        enumerated = ig_fixtures.ec_value_set('enumerated', {'concept': [
            {'code': 'A1'}, {'code': 'XG1'}, {'code': 'XL1'}, {'code': 'X99'}, {'code': 'Z1'}, {'code': 'Y1'}]})

        members, _, reserved = self.expanded('enumerated', enumerated)

        self.assertEqual({code for _, _, code in members}, {'A1', 'XG1', 'XL1', 'X99', 'Z1'})
        self.assertEqual({row.code: row.reserved.default_display for row in reserved}, {
            'XG1': 'User-assigned', 'XL1': 'User-assigned', 'X99': 'User-assigned', 'Z1': 'Local Code'})

    def test_all_of_the_code_system_lists_its_own_codes_and_has_more_it_cant_list(self):
        members, unlisted, reserved = self.expanded('all')

        self.assertEqual(members, {(EC_BASE, '1.0.0', 'A1'), (EC_BASE, '1.0.0', 'A2')})
        self.assertTrue(unlisted)
        self.assertEqual(reserved, [])

    def test_a_filter_never_selects_a_reserved_code(self):
        expected = {'concept-in': {'A1'}, 'concept-not-in': {'A2'}, 'code-not-in': {'A2'}, 'is-not-a': {'A2'},
                    'regex': set()}
        for name, codes in expected.items():
            with self.subTest(name):
                members, unlisted, reserved = self.expanded(name)

                self.assertEqual({code for _, _, code in members}, codes)
                self.assertFalse(unlisted)
                self.assertEqual(reserved, [])

    def test_a_reserved_code_excluded_from_all_of_the_code_system_isnt_held(self):
        excluding = ig_fixtures.ec_value_set('excluding', {})
        excluding['compose']['exclude'] = [{'system': EC_BASE, 'concept': [{'code': 'X99'}]}]
        with self.workspace(*ec_setup(), excluding).open() as workspace:
            version = workspace.version_loaded(self.target(workspace, ec_url('excluding')))
            whole = workspace.build(version)
            narrowed = workspace.evaluate(version, list(version.references.filter(include=True)), {'X99', 'X98'})

            self.assertTrue(whole.has_unlisted_members)
            for expansion in (whole, narrowed):
                self.assertFalse(workspace.holds(expansion, EC_BASE, 'X99'))
                self.assertTrue(workspace.holds(expansion, EC_BASE, 'X98'))

    def test_a_code_a_stored_source_holds_percent_encoded_is_its_concept_not_a_reserved_code(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)
        release(STORED, ['X1%26Y'])
        # a space only the code as FHIR spells it is in, not the form OCL stores it in
        Source.objects.filter(canonical_url=STORED).update(reserved_code_spaces=[{'pattern': 'X[0-9]+&Y'}])
        listing = value_set(f'{ig_fixtures.TEST}/ValueSet/stored-listing', {
            'system': STORED, 'concept': [{'code': 'X1&Y'}]})
        all_of_it = value_set(f'{ig_fixtures.TEST}/ValueSet/stored-all', {'system': STORED})
        with self.workspace(listing, all_of_it).open() as workspace:
            listed = workspace.expand(self.target(workspace, listing['url']))
            version = workspace.version_loaded(self.target(workspace, all_of_it['url']))
            narrowed = workspace.evaluate(version, list(version.references.all()), set(stored_forms('X1&Y')))

            self.assertEqual(workspace.members(listed), [(STORED, '1.0', 'X1&Y')])
            self.assertEqual([row for row in workspace.member_entries(listed) if row.reserved], [])
            self.assertEqual(narrowed.reserved_codes, [])
            self.assertEqual(workspace.held_row(narrowed, STORED, 'X1&Y').reserved, None)

    def test_a_carried_codes_percent_is_its_own(self):
        base = ig_fixtures.ec_base()
        base['extension'] = [{'url': RESERVED_CODE_SPACE, 'extension': [
            {'url': 'reservedCodeSpace', 'valueString': 'X%[0-9]{2}'}]}]
        base['concept'] = [{'code': 'X&', 'display': 'X and'}]
        listing = ig_fixtures.ec_value_set('both', {'concept': [{'code': 'X&'}, {'code': 'X%26'}]})
        with self.workspace(base, listing).open() as workspace:
            expansion = workspace.expand(self.target(workspace, ec_url('both')))
            rows = workspace.member_entries(expansion)

            self.assertEqual(sorted((row.code, row.reserved is not None) for row in rows), [
                ('X%26', True), ('X&', False)])

    def test_a_reserved_code_is_held_by_all_of_the_code_system_and_by_a_listing_of_it(self):
        with self.workspace(*ec_setup()).open() as workspace:
            for name, held in (('all', True), ('listed', True), ('concept-in', False), ('regex', False)):
                with self.subTest(name):
                    version = workspace.version_loaded(self.target(workspace, ec_url(name)))
                    references = list(version.references.order_by('id'))
                    narrowed = workspace.evaluate(version, references, {'X99'})
                    whole = workspace.build(version)

                    row = workspace.held_row(narrowed, EC_BASE, 'X99', '1.0.0')
                    self.assertEqual(row is not None, held)
                    self.assertEqual(workspace.holds(whole, EC_BASE, 'X99'), held)
                    if held:
                        self.assertEqual((row.code, row.concept_id), ('X99', None))
                        self.assertEqual(row.reserved.code, 'X99')
                    self.assertFalse(workspace.holds(whole, EC_BASE, 'Y1'))
                    self.assertFalse(workspace.holds(narrowed, EC_BASE, 'Y1'))


class ExtensionCodesInWorkspaceTest(WorkspaceTestMixin, OCLTestCase):
    """The codes a carried extension-codes supplement in use defines: a global one always, another when named"""
    ENUMERATED = ig_fixtures.ec_value_set('enumerated', {'concept': [
        {'code': 'A1'}, {'code': 'XG1'}, {'code': 'XL1'}, {'code': 'X99'}]})

    def definitions(self, supplements=()):
        """{code: (the display its definition gives, the supplement's url, how it applies)} of the enumerated value
        set's reserved members"""
        workspace = Workspace(carried(*ec_setup(), self.ENUMERATED), FhirResolver({}, None), seconds=30,
                              supplements=list(supplements))
        with workspace.open():
            expansion = workspace.expand(self.target(workspace, ec_url('enumerated')))
            return {row.code: (
                [name.name for name in row.reserved.definition.names.all()] if row.reserved.definition else None,
                row.reserved.use.url if row.reserved.use else None, row.reserved.use.how if row.reserved.use else None)
                for row in workspace.member_entries(expansion) if row.reserved is not None}

    def test_a_global_supplement_defines_its_codes_unnamed(self):
        self.assertEqual(self.definitions(), {
            'XG1': (['Global Code One'], f'{ig_fixtures.TEST}/CodeSystem/ec-global', DEFAULT),
            'XL1': (None, None, None), 'X99': (None, None, None)})

    def test_one_that_isnt_global_defines_its_codes_when_named(self):
        self.assertEqual(self.definitions([f'{ig_fixtures.TEST}/CodeSystem/ec-local']), {
            'XG1': (['Global Code One'], f'{ig_fixtures.TEST}/CodeSystem/ec-global', DEFAULT),
            'XL1': (['Local Code One'], f'{ig_fixtures.TEST}/CodeSystem/ec-local', NAMED), 'X99': (None, None, None)})


class SupplementPropertyFiltersInWorkspaceTest(WorkspaceTestMixin, OCLTestCase):
    """A carried value set's filter on a property only the supplement it declares defines (the extensions suite)"""

    @staticmethod
    def setup():
        return [ig_fixtures.extensions_cs(), ig_fixtures.extensions_supplement(),
                ig_fixtures.supplement_prop_value_set(), ig_fixtures.supplement_prop_value_set(with_base_filter=True)]

    def test_the_filter_selects_the_code_the_supplement_gives_the_value(self):
        for with_base_filter in (False, True):
            with self.subTest(with_base_filter=with_base_filter):
                filtering = ig_fixtures.supplement_prop_value_set(with_base_filter)

                members = self.members(*self.setup(), url=filtering['url'])

                self.assertEqual(members, {(f'{ig_fixtures.TEST}/CodeSystem/extensions', None, 'code5')})

    def test_a_code_it_doesnt_give_the_value_isnt_held(self):
        url = ig_fixtures.supplement_prop_value_set(with_base_filter=True)['url']
        with self.workspace(*self.setup()).open() as workspace:
            version = workspace.version_loaded(self.target(workspace, url))
            references = list(version.references.order_by('id'))
            for code, held in (('code4', False), ('code5', True)):
                with self.subTest(code):
                    narrowed = workspace.evaluate(version, references, {code})

                    self.assertEqual(
                        workspace.held_row(narrowed, f'{ig_fixtures.TEST}/CodeSystem/extensions', code) is not None,
                        held)


    def test_a_property_only_the_supplement_declares_is_filtered_though_the_search_index_has_one_of_that_name(self):
        supplement = ig_fixtures.extensions_supplement()
        supplement['property'] = [{'code': 'synonyms', 'type': 'string'}]
        supplement['concept'][4]['property'] = [{'code': 'synonyms', 'valueString': 'fifth'}]
        filtering = ig_fixtures.supplement_prop_value_set()
        filtering['compose']['include'][0]['filter'] = [{'property': 'synonyms', 'op': '=', 'value': 'fifth'}]

        members = self.members(ig_fixtures.extensions_cs(), supplement, filtering)

        self.assertEqual(members, {(f'{ig_fixtures.TEST}/CodeSystem/extensions', None, 'code5')})
