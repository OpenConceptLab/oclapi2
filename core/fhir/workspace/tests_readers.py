from core.common.tests import OCLTestCase
from core.fhir.engine.codesystem import InMemoryCodeSystem
from core.fhir.engine import ig_fixtures
from core.fhir.stored import StoredCodeSystemProvider
from core.fhir.workspace.readers import Readers, readers_of
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.fhir.workspace.tests import TEST, WorkspaceTestMixin, code_system, release, set_toggle, value_set
from core.url_registry.constants import URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE


class MemberEntriesTest(WorkspaceTestMixin, OCLTestCase):
    """Workspace.member_entries: each member in each version it's a member in, with its source version and concept"""

    def test_carried_members_name_their_version_and_rows(self):
        setup = [ig_fixtures.simple(), ig_fixtures.simple_all()]
        with self.workspace(*setup).open() as workspace:
            expansion = workspace.expand(self.target(workspace, setup[1]['url']))
            rows = workspace.member_entries(expansion)
            self.assertEqual({(row.system, row.version, row.code) for row in rows}, set(workspace.members(expansion)))
            self.assertTrue(all(row.carried for row in rows))
            self.assertEqual({row.concept_id for row in rows}, set(expansion.concepts.values_list('id', flat=True)))
            self.assertEqual(len({row.source_version_id for row in rows}), 1)

    def test_two_versions_of_a_code_system_are_each_a_member(self):
        setup = [ig_fixtures.overload_1(), ig_fixtures.overload_2(), ig_fixtures.overload_all()]
        with self.workspace(*setup).open() as workspace:
            expansion = workspace.expand(self.target(workspace, setup[2]['url']))
            rows = [row for row in workspace.member_entries(expansion) if row.code == 'code1']
            self.assertEqual(sorted(row.version for row in rows), ['1.0.0', '2.0.0'])
            self.assertEqual(len({row.source_version_id for row in rows}), 2)

    def test_a_stored_row_two_releases_hold_is_listed_in_the_one_used(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)
        url = f'{TEST}/CodeSystem/stored'
        head = release(url, ['s1'], version='1.0')
        newer = OrganizationSourceFactory(
            mnemonic=head.mnemonic, organization=head.organization, version='2.0', canonical_url=url, released=True,
            public_access=head.public_access)
        newer.concepts.add(*head.versions.get(version='1.0').concepts.all())
        listed = value_set(f'{TEST}/ValueSet/v', {'system': url, 'version': '1.0', 'concept': [{'code': 's1'}]})
        with self.workspace(listed).open() as workspace:
            expansion = workspace.expand(self.target(workspace, listed['url']))
            self.assertEqual([(row.version, row.carried) for row in workspace.member_entries(expansion)],
                             [('1.0', False)])


class VersionLoadedTest(WorkspaceTestMixin, OCLTestCase):
    def test_a_contained_value_set_read_again_is_found_loaded(self):
        """Each #id reference reads the contained value set anew: any reading of the same resource finds its version"""
        url = f'{TEST}/CodeSystem/c'
        outer = value_set(f'{TEST}/ValueSet/outer', {'valueSet': ['#inner']}, contained=[
            value_set(None, {'system': url, 'concept': [{'code': 'a'}]}, id='inner')])
        outer['contained'][0].pop('url')
        with self.workspace(code_system(url, ['a'], version='1'), outer).open() as workspace:
            target = self.target(workspace, outer['url'])
            workspace.expand(target)
            first, again = target.contained('#inner'), target.contained('#inner')
            self.assertIsNot(first, again)
            self.assertIsNotNone(workspace.version_loaded(first))
            self.assertEqual(workspace.version_loaded(again).id, workspace.version_loaded(first).id)


class ReadersTest(WorkspaceTestMixin, OCLTestCase):
    """Readers: a carried member read from its resource, a stored one from its row"""

    def test_a_carried_member_is_read_from_its_resource(self):
        resource = code_system(f'{TEST}/CodeSystem/c', [
            {'code': 'a', 'display': 'Alpha', 'designation': [{'language': 'de', 'value': 'Alfa'}]}], version='1')
        listed = value_set(f'{TEST}/ValueSet/v', {'system': resource['url']})
        with self.workspace(resource, listed).open() as workspace:
            expansion = workspace.expand(self.target(workspace, listed['url']))
            members = Readers(workspace).members(workspace.member_entries(expansion))
            self.assertEqual(len(members), 1)
            member = members[0]
            self.assertIsInstance(member.provider, InMemoryCodeSystem)
            self.assertEqual((member.system, member.version, member.code), (resource['url'], '1', 'a'))
            self.assertEqual(member.provider.display(member.concept), 'Alpha')
            self.assertEqual([item.value for item in member.provider.designations(member.concept)], ['Alpha', 'Alfa'])

    def test_a_stored_member_is_read_from_its_row(self):
        set_toggle(URL_REGISTRY_IN_RESOLVE_REFERENCE_TOGGLE, False)
        url = f'{TEST}/CodeSystem/stored'
        release(url, ['s1', 's2'])
        listed = value_set(f'{TEST}/ValueSet/v', {'system': url, 'concept': [{'code': 's2'}]})
        with self.workspace(listed).open() as workspace:
            expansion = workspace.expand(self.target(workspace, listed['url']))
            readers = Readers(workspace)
            members = readers.members(workspace.member_entries(expansion))
            self.assertEqual(len(members), 1)
            member = members[0]
            self.assertIsInstance(member.provider, StoredCodeSystemProvider)
            self.assertEqual((member.system, member.version, member.code), (url, '1.0', 's2'))
            self.assertEqual(member.provider.code(member.concept), 's2')
            self.assertEqual(member.provider.version(), '1.0')
            self.assertIs(readers.provider(member.row.source_version_id), member.provider)

    def test_a_code_is_found_as_the_carried_code_system_matches_it(self):
        url = f'{TEST}/CodeSystem/folding'
        for case_sensitive, found in ((False, 'Straße'), (True, None)):
            resource = code_system(url, ['Straße'], version='1', caseSensitive=case_sensitive)
            with self.subTest(case_sensitive=case_sensitive), self.workspace(resource).open() as workspace:
                version = workspace.resolve(Source, url)
                provider = Readers(workspace).provider(version.id, url)
                self.assertEqual(getattr(Readers.locate_carried(version, provider, 'STRASSE'), 'mnemonic', None), found)
                self.assertEqual(Readers.locate_carried(version, provider, 'Straße').mnemonic, 'Straße')
                self.assertIsNone(Readers.locate_carried(version, provider, 'none'))
                self.assertIsNone(Readers.locate_carried(version, provider, None))

    def test_a_request_s_readers_are_made_once(self):
        with self.workspace().open() as workspace:
            self.assertIs(readers_of(workspace, 5), readers_of(workspace))
            self.assertEqual(readers_of(workspace).deadline, 5)
