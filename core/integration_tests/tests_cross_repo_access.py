import itertools
import uuid

import factory
from django.db.models import F
from django.test import tag
from mock import patch

from core.bundles.models import Bundle
from core.collections.models import CollectionReference
from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory, UserCollectionFactory
from core.common.constants import ACCESS_TYPE_NONE, ACCESS_TYPE_VIEW, INCLUDE_SEARCH_STATS
from core.common.tests import OCLAPITestCase
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.serializers import ConceptVersionExportSerializer
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory, UserSourceFactory
from core.url_registry.factories import GlobalURLRegistryFactory
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory


class CrossRepoAccessBaseTest(OCLAPITestCase):
    """A private org source, an outsider with their own source, and a member of the org."""

    def setUp(self):
        super().setUp()
        self.private_org = OrganizationFactory(mnemonic='PrivOrg', public_access=ACCESS_TYPE_NONE)
        self.member = UserProfileFactory(username='privmember')
        self.private_org.members.add(self.member)
        self.private_source = OrganizationSourceFactory(
            organization=self.private_org, mnemonic='PrivSource', public_access=ACCESS_TYPE_NONE)
        self.private_concept = ConceptFactory(
            parent=self.private_source, mnemonic='secret', public_access=ACCESS_TYPE_NONE,
            names=[ConceptNameFactory.build(name='Secret name', locale='en', locale_preferred=True)])

        self.outsider = UserProfileFactory(username='outsider')
        self.outsider_token = self.outsider.get_token()
        self.outsider_source = UserSourceFactory(user=self.outsider, mnemonic='OutsiderSource')

        self.public_source = OrganizationSourceFactory(mnemonic='PublicSource')
        self.public_concept = ConceptFactory(parent=self.public_source, mnemonic='public')
        self.admin = UserProfile.objects.get(username='ocladmin')

    @staticmethod
    def concept_payload(mnemonic, **kwargs):
        return {
            'id': mnemonic,
            'concept_class': 'Diagnosis',
            'datatype': 'None',
            'names': [{'locale': 'en', 'locale_preferred': True, 'name': mnemonic, 'name_type': 'Fully Specified'}],
            **kwargs
        }


class ConceptCloneAccessTest(CrossRepoAccessBaseTest):
    def clone(self, user, target_source):
        return self.client.post(
            target_source.uri + 'concepts/$clone/',
            {'expressions': [self.private_concept.uri]},
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )

    @patch('core.bundles.models.Bundle.clone')
    def test_outsider_cannot_clone_from_private_source(self, bundle_clone_mock):
        response = self.clone(self.outsider, self.outsider_source)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data[self.private_concept.uri]['status'], 404)
        bundle_clone_mock.assert_not_called()

    @patch('core.bundles.models.Bundle.clone')
    def test_member_and_staff_can_clone_from_private_source(self, bundle_clone_mock):
        bundle_clone_mock.return_value = Bundle(
            root=self.private_concept, repo_version=self.private_source, params={}, verbose=False)
        member_source = UserSourceFactory(user=self.member, mnemonic='MemberSource')

        for user, target_source in [(self.member, member_source), (self.admin, self.outsider_source)]:
            response = self.clone(user, target_source)

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data[self.private_concept.uri]['status'], 200)
            self.assertEqual(bundle_clone_mock.call_args[0][1], self.private_source)


class ParentConceptAccessTest(CrossRepoAccessBaseTest):
    def test_outsider_cannot_link_or_version_private_parent(self):
        private_versions = Concept.objects.filter(versioned_object_id=self.private_concept.id).count()

        response = self.client.post(
            self.outsider_source.concepts_url,
            self.concept_payload(
                'child', parent_concept_urls=[self.private_concept.uri, self.public_concept.uri]),
            HTTP_AUTHORIZATION='Token ' + self.outsider_token,
            format='json'
        )

        self.assertEqual(response.status_code, 201, response.data)
        child = Concept.objects.get(mnemonic='child', id=F('versioned_object_id'))
        self.assertEqual(child.parent_concept_urls, [self.public_concept.uri])
        self.assertEqual(
            Concept.objects.filter(versioned_object_id=self.private_concept.id).count(), private_versions)

    def test_outsider_cannot_add_private_parent_on_update(self):
        child = ConceptFactory(parent=self.outsider_source, mnemonic='child2')

        response = self.client.put(
            child.uri,
            self.concept_payload('child2', concept_class='Drug', parent_concept_urls=[self.private_concept.uri]),
            HTTP_AUTHORIZATION='Token ' + self.outsider_token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)
        child.refresh_from_db()
        self.assertEqual(child.parent_concept_urls, [])

    def test_member_can_link_private_parent(self):
        member_child_source = OrganizationSourceFactory(
            organization=self.private_org, mnemonic='PrivChildSource', public_access=ACCESS_TYPE_NONE)

        response = self.client.post(
            member_child_source.concepts_url,
            self.concept_payload('memberchild', parent_concept_urls=[self.private_concept.uri]),
            HTTP_AUTHORIZATION='Token ' + self.member.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 201, response.data)
        child = Concept.objects.get(mnemonic='memberchild', id=F('versioned_object_id'))
        self.assertEqual(child.parent_concept_urls, [self.private_concept.uri])

    def persist_child(self, mnemonic, parent_concept_urls):
        child = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': mnemonic, 'parent': self.public_source,
            'names': [ConceptNameFactory.build(locale='en', locale_preferred=True)],
            'parent_concept_urls': parent_concept_urls
        }, self.member)
        self.assertEqual(child.errors, {})
        self.assertEqual(sorted(child.parent_concept_urls), sorted(parent_concept_urls))
        return child

    def test_existing_private_parent_is_kept_on_update(self):
        child = self.persist_child('keptchild', [self.private_concept.uri])
        # can edit the child's source, but can't view the private parent
        self.public_source.organization.members.add(self.outsider)

        response = self.client.put(
            child.uri,
            self.concept_payload(
                'keptchild', concept_class='Drug',
                parent_concept_urls=[self.private_concept.uri, self.public_concept.uri]),
            HTTP_AUTHORIZATION='Token ' + self.outsider_token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)
        child.refresh_from_db()
        self.assertEqual(sorted(child.parent_concept_urls), sorted([self.private_concept.uri, self.public_concept.uri]))

    def test_include_parent_concepts_hides_private_parents(self):
        child = self.persist_child('shownchild', [self.private_concept.uri, self.public_concept.uri])

        response = self.client.get(
            child.uri + '?includeParentConcepts=true', HTTP_AUTHORIZATION='Token ' + self.outsider_token)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([concept['id'] for concept in response.data['parent_concepts']], ['public'])

        for user in [self.member, self.admin]:
            response = self.client.get(
                child.uri + '?includeParentConcepts=true', HTTP_AUTHORIZATION='Token ' + user.get_token())

            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                sorted(concept['id'] for concept in response.data['parent_concepts']), ['public', 'secret'])

    def test_viewable_parent_uris_reads_linked_parents_only_when_a_parent_is_not_viewable(self):
        def not_needed():
            raise AssertionError('linked parents were read')

        with self.assertNumQueries(0):
            self.assertEqual(Concept.get_viewable_parent_uris([], self.outsider, not_needed), [])
        self.assertEqual(
            Concept.get_viewable_parent_uris([self.public_concept.uri], self.outsider, not_needed),
            [self.public_concept.uri])
        for linked, expected in [
                ([self.private_concept.uri], [self.private_concept.uri, self.public_concept.uri]),
                ([], [self.public_concept.uri])]:
            self.assertEqual(
                Concept.get_viewable_parent_uris(
                    [self.private_concept.uri, self.public_concept.uri], self.outsider, lambda linked=linked: linked),
                expected)

    def test_parents_and_children_lists_hide_private_concepts(self):
        child = self.persist_child('listedchild', [self.private_concept.uri, self.public_concept.uri])
        private_child = Concept.persist_new({
            **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': 'privchild',
            'parent': self.private_source, 'public_access': ACCESS_TYPE_NONE,
            'names': [ConceptNameFactory.build(locale='en', locale_preferred=True)],
            'parent_concept_urls': [self.public_concept.uri]
        }, self.member)
        self.assertEqual(private_child.errors, {})

        for user, parents, children in [
                (None, ['public'], ['listedchild']),
                (self.outsider, ['public'], ['listedchild']),
                (self.member, ['public', 'secret'], ['listedchild', 'privchild']),
                (self.admin, ['public', 'secret'], ['listedchild', 'privchild'])]:
            headers = {'HTTP_AUTHORIZATION': 'Token ' + user.get_token()} if user else {}

            response = self.client.get(child.uri + 'parents/', **headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(sorted(concept['id'] for concept in response.data), parents, user)

            response = self.client.get(self.public_concept.uri + 'children/', **headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(sorted(concept['id'] for concept in response.data), children, user)

            # these lists aren't searchable: a search would list the repo's concepts instead
            for url, expected in [(child.uri + 'parents/?q=secret', parents),
                                  (self.public_concept.uri + 'children/?q=privchild', children)]:
                response = self.client.get(url, **headers)
                self.assertEqual(sorted(concept['id'] for concept in response.data), expected, (user, url))


    def test_hierarchy_urls_paths_and_counts_hide_private_concepts(self):
        child = self.persist_child('urlchild', [self.private_concept.uri, self.public_concept.uri])
        for mnemonic, parent_uri in [('privchild', self.public_concept.uri), ('privgrandchild', child.uri)]:
            concept = Concept.persist_new({
                **factory.build(dict, FACTORY_CLASS=ConceptFactory), 'mnemonic': mnemonic,
                'parent': self.private_source, 'public_access': ACCESS_TYPE_NONE,
                'names': [ConceptNameFactory.build(locale='en', locale_preferred=True)],
                'parent_concept_urls': [parent_uri]
            }, self.member)
            self.assertEqual(concept.errors, {})
        private_child_uri = self.private_source.uri + 'concepts/privchild/'
        private_grandchild_uri = self.private_source.uri + 'concepts/privgrandchild/'

        def get(url, headers):
            response = self.client.get(url, **headers)
            self.assertEqual(response.status_code, 200, url)
            return response.data

        for user, viewable in [(None, False), (self.outsider, False), (self.member, True), (self.admin, True)]:
            headers = {'HTTP_AUTHORIZATION': 'Token ' + user.get_token()} if user else {}
            children = sorted([child.uri, *([private_child_uri] if viewable else [])])
            parents = sorted([self.public_concept.uri, *([self.private_concept.uri] if viewable else [])])

            data = get(self.public_concept.uri + '?includeChildConceptURLs=true&includeSummary=true', headers)
            self.assertEqual(sorted(data['child_concept_urls']), children, user)
            self.assertEqual(data['summary']['children'], len(children), user)
            self.assertEqual(get(self.public_concept.uri + 'summary/', headers)['children'], len(children), user)
            data = get(child.uri + '?includeParentConceptURLs=true&includeHierarchyPath=true&includeSummary=true',
                       headers)
            self.assertEqual(sorted(data['parent_concept_urls']), parents, user)
            self.assertEqual(data['summary']['parents'], len(parents), user)
            # the path goes up through a parent the requester can view
            self.assertIn(data['hierarchy_path'], [[uri] for uri in parents], user)
            data = get(self.public_concept.uri + 'children/?includeChildConcepts=true', headers)
            self.assertEqual(
                next(concept for concept in data if concept['id'] == 'urlchild')['children'],
                [private_grandchild_uri] if viewable else [], user)
            data = get(self.public_source.uri + 'hierarchy/', headers)
            self.assertEqual(
                sorted(next(concept for concept in data['children'] if concept['id'] == 'public')['children']),
                children, user)


    def test_exports_link_only_concepts_every_viewer_of_the_export_can_view(self):
        sibling = ConceptFactory(parent=self.public_source, mnemonic='sibling', public_access=ACCESS_TYPE_NONE)
        child = self.persist_child('exportchild', [self.private_concept.uri, self.public_concept.uri])
        child.parent_concepts.add(sibling)  # a concept of the same source, as private as its source may be

        def linked(concept, field):  # the concepts named, as the export names the linked rows (HEAD or versions)
            urls = ConceptVersionExportSerializer(concept).data[field]
            return {Concept.objects.get(uri=uri).mnemonic for uri in urls}

        for concept in [child, child.get_latest_version()]:
            self.assertEqual(linked(concept, 'parent_concept_urls'), {'public', 'sibling'})
        self.assertEqual(linked(self.public_concept.get_latest_version(), 'child_concept_urls'), {'exportchild'})


class MappingTargetAccessTest(CrossRepoAccessBaseTest):
    def test_outsider_mapping_to_private_concept_is_external(self):
        from_concept = ConceptFactory(parent=self.outsider_source, mnemonic='from')

        response = self.client.post(
            self.outsider_source.mappings_url,
            {'map_type': 'SAME-AS', 'from_concept_url': from_concept.uri, 'to_concept_url': self.private_concept.uri},
            HTTP_AUTHORIZATION='Token ' + self.outsider_token,
            format='json'
        )

        self.assertEqual(response.status_code, 201, response.data)
        mapping = self.outsider_source.mappings.first()
        self.assertIsNone(mapping.to_concept_id)
        self.assertIsNone(mapping.to_source_id)
        self.assertEqual(mapping.to_concept_code, 'secret')
        self.assertEqual(mapping.to_source_url, self.private_source.uri)

        response = self.client.get(
            mapping.uri + '?lookupToConcept=true&lookupToSource=true',
            HTTP_AUTHORIZATION='Token ' + self.outsider_token
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('Secret name', str(response.data))

    def test_outsider_mapping_to_public_concept_is_linked(self):
        from_concept = ConceptFactory(parent=self.outsider_source, mnemonic='from')

        response = self.client.post(
            self.outsider_source.mappings_url,
            {'map_type': 'SAME-AS', 'from_concept_url': from_concept.uri, 'to_concept_url': self.public_concept.uri},
            HTTP_AUTHORIZATION='Token ' + self.outsider_token,
            format='json'
        )

        self.assertEqual(response.status_code, 201, response.data)
        mapping = self.outsider_source.mappings.first()
        self.assertEqual(mapping.to_concept.versioned_object_id, self.public_concept.id)
        self.assertEqual(mapping.to_source_id, self.public_source.id)

    def test_member_mapping_to_private_concept_is_linked(self):
        member_source = OrganizationSourceFactory(
            organization=self.private_org, mnemonic='MemberMapSource', public_access=ACCESS_TYPE_NONE)
        from_concept = ConceptFactory(parent=member_source, mnemonic='from')

        response = self.client.post(
            member_source.mappings_url,
            {'map_type': 'SAME-AS', 'from_concept_url': from_concept.uri, 'to_concept_url': self.private_concept.uri},
            HTTP_AUTHORIZATION='Token ' + self.member.get_token(),
            format='json'
        )

        self.assertEqual(response.status_code, 201, response.data)
        mapping = member_source.mappings.first()
        self.assertEqual(mapping.to_concept.versioned_object_id, self.private_concept.id)
        self.assertEqual(mapping.to_source_id, self.private_source.id)

    def map_to(self, user, source, to_concept_url):
        from_concept = ConceptFactory(parent=source)
        response = self.client.post(
            source.mappings_url,
            {'map_type': 'SAME-AS', 'from_concept_url': from_concept.uri, 'to_concept_url': to_concept_url},
            HTTP_AUTHORIZATION='Token ' + user.get_token(),
            format='json'
        )
        self.assertEqual(response.status_code, 201, response.data)
        return source.mappings.get(from_concept__versioned_object_id=from_concept.id, id=F('versioned_object_id'))

    def test_concept_created_later_is_linked_only_to_mappings_whose_saver_can_view_it(self):
        member_source = OrganizationSourceFactory(
            organization=self.private_org, mnemonic='MemberMapSource', public_access=ACCESS_TYPE_NONE)
        outsider_mapping = self.map_to(self.outsider, self.outsider_source, self.private_source.uri + 'concepts/later/')
        member_mapping = self.map_to(self.member, member_source, self.private_source.uri + 'concepts/later/')
        public_mapping = self.map_to(self.outsider, self.outsider_source, self.public_source.uri + 'concepts/later/')

        for source in [self.private_source, self.public_source]:
            response = self.client.post(
                source.concepts_url, self.concept_payload('later'),
                HTTP_AUTHORIZATION='Token ' + self.admin.get_token(), format='json')
            self.assertEqual(response.status_code, 201, response.data)

        outsider_mapping.refresh_from_db()
        self.assertIsNone(outsider_mapping.to_concept_id)
        self.assertEqual(outsider_mapping.to_concept_code, 'later')
        for mapping, source in [(member_mapping, self.private_source), (public_mapping, self.public_source)]:
            mapping.refresh_from_db()
            self.assertEqual(mapping.to_concept.parent_id, source.id)

    def test_source_created_later_is_linked_only_to_mappings_whose_saver_can_view_it(self):
        member_source = OrganizationSourceFactory(
            organization=self.private_org, mnemonic='MemberMapSource', public_access=ACCESS_TYPE_NONE)
        outsider_mapping = self.map_to(self.outsider, self.outsider_source, '/orgs/PrivOrg/sources/NewPriv/concepts/x/')
        member_mapping = self.map_to(self.member, member_source, '/orgs/PrivOrg/sources/NewPriv/concepts/x/')

        errors = Source.persist_new(
            OrganizationSourceFactory.build(
                organization=self.private_org, mnemonic='NewPriv', public_access=ACCESS_TYPE_NONE),
            self.member, parent_resource=self.private_org)
        self.assertEqual(errors, {})
        new_source = Source.objects.get(mnemonic='NewPriv', version='HEAD')

        outsider_mapping.refresh_from_db()
        self.assertIsNone(outsider_mapping.to_source_id)
        member_mapping.refresh_from_db()
        self.assertEqual(member_mapping.to_source_id, new_source.id)

    def test_new_source_does_not_take_over_mappings_to_a_canonical_url_another_source_answers_for(self):
        canonical_url = 'http://example.org/CodeSystem/claimed'
        self.public_source.canonical_url = canonical_url
        self.public_source.save()
        GlobalURLRegistryFactory(url=canonical_url, namespace=self.public_source.organization.uri)
        mapping = MappingFactory(
            parent=self.outsider_source, from_concept=ConceptFactory(parent=self.outsider_source), to_concept=None,
            to_source_url=canonical_url, to_concept_code='claimed', updated_by=self.outsider)
        self.assertIsNone(mapping.to_source_id)

        errors = Source.persist_new(
            UserSourceFactory.build(user=self.outsider, mnemonic='Claimer', canonical_url=canonical_url),
            self.outsider, parent_resource=self.outsider)
        self.assertEqual(errors, {})
        claimer = Source.objects.get(mnemonic='Claimer', version='HEAD')
        ConceptFactory(parent=claimer, mnemonic='claimed').update_mappings()

        mapping.refresh_from_db()
        self.assertIsNone(mapping.to_source_id)
        self.assertIsNone(mapping.to_concept_id)

        self.public_source.update_mappings()
        concept = ConceptFactory(parent=self.public_source, mnemonic='claimed')
        concept.update_mappings()
        mapping.refresh_from_db()
        self.assertEqual(mapping.to_source_id, self.public_source.id)
        self.assertEqual(mapping.to_concept_id, concept.id)

    def test_edit_by_user_who_cannot_view_target_keeps_link(self):
        from_concept = ConceptFactory(parent=self.outsider_source, mnemonic='from')
        response = self.client.post(
            self.outsider_source.mappings_url,
            {'map_type': 'SAME-AS', 'from_concept_url': from_concept.uri, 'to_concept_url': self.private_concept.uri},
            HTTP_AUTHORIZATION='Token ' + self.admin.get_token(),
            format='json'
        )
        self.assertEqual(response.status_code, 201, response.data)
        mapping = self.outsider_source.mappings.filter(id=F('versioned_object_id')).first()
        linked_concept_id, linked_source_id = mapping.to_concept_id, mapping.to_source_id
        self.assertIsNotNone(linked_concept_id)

        # the edit forms re-send the target URLs with every edit
        response = self.client.put(
            mapping.uri,
            {'map_type': 'NARROWER-THAN', 'from_concept_url': from_concept.uri,
             'to_concept_url': self.private_concept.uri, 'comment': 'edit'},
            HTTP_AUTHORIZATION='Token ' + self.outsider_token,
            format='json'
        )

        self.assertEqual(response.status_code, 200, response.data)
        mapping.refresh_from_db()
        self.assertEqual(mapping.to_concept_id, linked_concept_id)
        self.assertEqual(mapping.to_source_id, linked_source_id)


class OmitIfExistsInAccessTest(CrossRepoAccessBaseTest):
    def setUp(self):
        super().setUp()
        self.omitted = ConceptFactory(parent=self.public_source, mnemonic='omitted')
        self.mapping = MappingFactory(
            parent=self.public_source, from_concept=self.public_concept, to_concept=self.omitted)
        self.private_collection = OrganizationCollectionFactory(
            organization=self.private_org, mnemonic='PrivColl', public_access=ACCESS_TYPE_NONE)
        expansion = ExpansionFactory(collection_version=self.private_collection)
        self.private_collection.expansion_uri = expansion.uri
        self.private_collection.save()
        expansion.concepts.add(self.omitted.get_latest_version())

    def cascade(self, user, omit_if_exists_in):
        headers = {'HTTP_AUTHORIZATION': 'Token ' + user.get_token()} if user else {}
        response = self.client.get(
            self.public_concept.uri + '$cascade/?omitIfExistsIn=' + omit_if_exists_in, **headers)
        self.assertEqual(response.status_code, 200)
        return sorted(entry['url'] for entry in response.data['entry'])

    def test_cascade_ignores_omit_repo_the_requester_cannot_view(self):
        everything = sorted([self.public_concept.uri, self.mapping.uri, self.omitted.uri])
        self.assertEqual(self.cascade(None, '/orgs/PrivOrg/collections/NoSuchColl/'), everything)

        for user in [None, self.outsider]:
            self.assertEqual(self.cascade(user, self.private_collection.uri), everything, user)

        for user in [self.member, self.admin]:
            self.assertEqual(
                self.cascade(user, self.private_collection.uri), sorted([self.public_concept.uri, self.mapping.uri]),
                user)

    def test_reference_in_no_collection_yet_ignores_omit_repo_its_creator_cannot_view(self):
        for user, kept in [(self.outsider, False), (self.member, True), (self.admin, True), (None, False)]:
            reference = CollectionReference(
                expression=self.public_source.uri,
                cascade={'method': 'sourcetoconcepts', 'omit_if_exists_in': self.private_collection.uri},
                created_by=user)

            self.assertEqual('omit_if_exists_in' in reference.get_concept_cascade_params(), kept, user)

    def test_collection_s_reference_ignores_omit_repo_its_owner_cannot_view(self):
        """Its collection's owner decides, an organization or a user, whoever created it"""
        for collection, kept in [
                (OrganizationCollectionFactory(organization=self.private_org), True),
                (UserCollectionFactory(user=self.member), True),
                (OrganizationCollectionFactory(), False),
                (UserCollectionFactory(user=self.outsider), False)]:
            for creator in (None, self.member, self.outsider):
                reference = CollectionReference(
                    collection=collection, expression=self.public_source.uri,
                    cascade={'method': 'sourcetoconcepts', 'omit_if_exists_in': self.private_collection.uri},
                    created_by=creator)

                self.assertEqual(
                    'omit_if_exists_in' in reference.get_concept_cascade_params(), kept, (collection.uri, creator))


class CascadeRepoAccessTest(CrossRepoAccessBaseTest):
    def test_cascade_and_clone_over_a_repo_the_requester_cannot_view_are_refused(self):
        MappingFactory(parent=self.private_source, from_concept=self.private_concept, to_concept=self.public_concept)
        # the root concept comes from the query params, the repo to cascade over from the URL
        url = (f'{self.private_concept.uri}$cascade/?org={self.public_source.organization.mnemonic}'
               f'&source={self.public_source.mnemonic}&concept={self.public_concept.mnemonic}&reverse=true')

        # a read under the repo answers as the repo's own lists do
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, HTTP_AUTHORIZATION='Token ' + self.outsider_token).status_code, 403)
        response = self.client.get(url, HTTP_AUTHORIZATION='Token ' + self.member.get_token())
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.private_concept.uri, str(response.data))

        response = self.client.post(
            url.replace('$cascade/', '$clone/'),
            {'source_uri': self.outsider_source.uri, 'parameters': {'reverse': True}},
            HTTP_AUTHORIZATION='Token ' + self.outsider_token, format='json')
        self.assertEqual(response.status_code, 404)


class CollectionConceptMappingsTest(CrossRepoAccessBaseTest):
    def test_concept_mappings_in_a_collection_through_the_current_user_route(self):
        mapping = MappingFactory(
            parent=self.public_source, from_concept=self.public_concept, to_concept=self.public_concept)
        collection = UserCollectionFactory(user=self.outsider, mnemonic='MyColl')
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(self.public_concept.get_latest_version())
        expansion.mappings.add(mapping.get_latest_version())

        for url in [f'/users/{self.outsider.username}/collections/MyColl/', '/user/collections/MyColl/']:
            for param in ['includeMappings', 'includeInverseMappings']:
                response = self.client.get(
                    f'{url}concepts/public/?{param}=true', HTTP_AUTHORIZATION='Token ' + self.outsider_token)

                self.assertEqual(response.status_code, 200, (url, param))
                self.assertEqual({data['url'] for data in response.data['mappings']}, {mapping.url}, (url, param))


class PrivateReleaseOfPublicHeadMixin:
    """A public HEAD in the private org with a private release v1, whose released revisions HEAD has moved past."""

    def build_release(self):
        self.head = OrganizationSourceFactory(
            organization=self.private_org, mnemonic='PubHead', public_access=ACCESS_TYPE_VIEW)
        self.release = OrganizationSourceFactory(
            organization=self.private_org, mnemonic='PubHead', version='v1', released=True,
            public_access=ACCESS_TYPE_NONE)

    def add_to_release(self, resource):
        resource.get_latest_version().sources.add(self.release)  # as a release is seeded: latest revisions only

    def move_head_on(self, resource, **changes):
        """A new latest revision in HEAD; the released one is left only in the release."""
        released = resource.get_latest_version()
        revision = resource.clone()
        for attr, value in changes.items():
            setattr(revision, attr, value)
        revision.save()
        revision.version = str(revision.id)
        revision.is_latest_version = True
        revision.save()
        revision.sources.add(self.head)
        released.is_latest_version = False
        released.save()
        released.sources.remove(self.head)
        return released, revision


@tag('es')
class FuzzySearchScopeTest(PrivateReleaseOfPublicHeadMixin, CrossRepoAccessBaseTest):
    def setUp(self):
        super().setUp()
        self.build_release()
        concept = ConceptFactory(
            parent=self.head, mnemonic='bird', names=[ConceptNameFactory.build(name='zebrafinch')])
        self.add_to_release(concept)
        self.released_revision, self.head_revision = self.move_head_on(concept, concept_class='Misc')
        ConceptNameFactory(concept=self.head_revision, name='zebrastripe')
        OrganizationSourceFactory(
            organization=self.public_source.organization, mnemonic=self.public_source.mnemonic, version='p1',
            released=True, public_access=ACCESS_TYPE_VIEW)
        ConceptDocument().update(Concept.objects.all(), refresh=True)

    def search(self, url, user=None, query='zebrafinch'):
        headers = {'HTTP_AUTHORIZATION': 'Token ' + user.get_token()} if user else {}
        response = self.client.get(url + 'concepts/?fuzzy=true&q=' + query, **headers)
        return response.status_code, sorted(row['version'] for row in response.data) if (
            response.status_code == 200) else None

    def test_fuzzy_search_stays_within_the_urls_repository_version(self):
        public_release_url = self.public_source.uri + 'p1/'
        for user in [None, self.outsider, self.member]:
            self.assertEqual(self.search(public_release_url, user), (200, []), user)
            self.assertEqual(self.search(self.public_source.uri + 'latest/', user), (200, []), user)
            self.assertEqual(self.search(self.head.uri, user), (200, []), user)
            self.assertEqual(
                self.search(self.head.uri, user, 'zebrastripe'), (200, [self.head_revision.version]), user)
            self.assertEqual(self.search(public_release_url, user, 'zebrastripe'), (200, []), user)

        no_release = OrganizationSourceFactory(public_access=ACCESS_TYPE_VIEW)
        self.assertEqual(self.search(no_release.uri + 'latest/'), (200, []))
        response = self.client.get(no_release.uri + 'latest/concepts/?q=zebrafinch')
        self.assertEqual((response.status_code, response.data), (200, []))

        for fuzzy in ['true', 'false']:
            response = self.client.get(
                f'{public_release_url}concepts/?fuzzy={fuzzy}&q=zebrafinch&searchStatsOnly=true')
            self.assertEqual((response.status_code, response.data), (200, []), fuzzy)

        self.assertEqual(self.search(self.head.uri + 'v1/')[0], 401)
        self.assertEqual(self.search(self.head.uri + 'v1/', self.outsider)[0], 403)
        self.assertEqual(
            self.search(self.head.uri + 'v1/', self.member), (200, [self.released_revision.version]))

    def test_search_on_the_user_shortcut_scopes_to_the_requesters_repositories(self):
        source = UserSourceFactory(user=self.outsider, mnemonic='Mine', public_access=ACCESS_TYPE_NONE)
        release = UserSourceFactory(
            user=self.outsider, mnemonic='Mine', version='r1', released=True, public_access=ACCESS_TYPE_NONE)
        concept = ConceptFactory(parent=source, mnemonic='mine', names=[ConceptNameFactory.build(name='kestrel')])
        revision = concept.get_latest_version()
        revision.sources.add(release)
        collection = UserCollectionFactory(user=self.outsider, mnemonic='MyColl')
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        shared = ConceptFactory(
            parent=self.public_source, mnemonic='shared', names=[ConceptNameFactory.build(name='kestrel')])
        expansion.concepts.add(shared.get_latest_version())
        ConceptDocument().update(Concept.objects.all(), refresh=True)

        self.assertEqual(self.search('/user/sources/Mine/latest/', self.outsider, 'kestrel'), (200, [revision.version]))
        response = self.client.get('/user/sources/Mine/latest/concepts/?q=kestrel',
                                   HTTP_AUTHORIZATION='Token ' + self.outsider_token)
        self.assertEqual([row['version'] for row in response.data], [revision.version])
        for url in [f'/user/collections/{collection.mnemonic}/', collection.uri]:
            response = self.client.get(url + 'concepts/?q=kestrel', HTTP_AUTHORIZATION='Token ' + self.outsider_token)
            self.assertEqual(
                (response.status_code, [row['version'] for row in response.data]),
                (200, [shared.get_latest_version().version]), url)


@tag('es')
class FuzzySearchListsTest(CrossRepoAccessBaseTest):
    """
    A fuzzy search answers on the mapping lists and on a collection's concept list, as on a source's concept list,
    and keeps to the list's own repository.
    """
    def setUp(self):
        super().setUp()
        self.name = f'kestrel{uuid.uuid4().hex}'  # what searches look for: only this test's concepts have it
        member, other = [
            ConceptFactory(
                parent=self.public_source, mnemonic=mnemonic, names=[ConceptNameFactory.build(name=self.name)])
            for mnemonic in ['member', 'other']
        ]
        self.mapping = MappingFactory(parent=self.public_source, from_concept=member, to_concept=other)
        self.collection = OrganizationCollectionFactory(public_access=ACCESS_TYPE_VIEW)
        expansion = ExpansionFactory(collection_version=self.collection)
        self.collection.expansion_uri = expansion.uri
        self.collection.save()
        expansion.concepts.add(member.get_latest_version())
        expansion.mappings.add(self.mapping.get_latest_version())
        ConceptDocument().update(Concept.objects.all(), refresh=True)
        MappingDocument().update(Mapping.objects.all(), refresh=True)

    def search(self, url, **headers):
        response = self.client.get(f'{url}?fuzzy=true&q={self.name}', **headers)
        self.assertEqual(response.status_code, 200, url)
        return response.data

    def test_fuzzy_search_on_a_collections_concepts_keeps_to_the_collection(self):
        for url in [self.collection.uri + 'concepts/', self.collection.uri + 'HEAD/concepts/']:
            self.assertEqual([row['id'] for row in self.search(url)], ['member'], url)
            data = self.search(url, **{INCLUDE_SEARCH_STATS: 'true'})
            self.assertEqual([row['id'] for row in data['results']], ['member'], url)
            self.assertIn('search_stats', data, url)

    def test_fuzzy_search_on_mapping_lists_answers(self):
        for url in ['/mappings/', self.public_source.uri + 'mappings/', self.collection.uri + 'mappings/']:
            self.assertEqual([row['id'] for row in self.search(url)], [str(self.mapping.mnemonic)], url)
            self.assertEqual(self.client.get(url + '?fuzzy=true').status_code, 200, url)

    def test_fuzzy_search_with_a_min_score_that_isnt_a_number_answers_400(self):
        for url in ['/mappings/', self.collection.uri + 'concepts/']:
            for min_score in ['high', 'nan', 'inf']:
                response = self.client.get(f'{url}?fuzzy=true&q={self.name}&min_score={min_score}')
                self.assertEqual(response.status_code, 400, (url, min_score))
            response = self.client.get(f'{url}?fuzzy=true&q={self.name}&min_score=0.01')
            self.assertEqual((response.status_code, len(response.data)), (200, 1), url)

    def test_stats_only_search_for_nothing_answers_as_the_list(self):
        for url in ['/mappings/', self.collection.uri + 'concepts/', self.public_source.uri + 'concepts/']:
            for fuzzy, query in itertools.product(['true', 'false'], ['%22%22', '%20', "''"]):
                params = f'?fuzzy={fuzzy}&q={query}'
                response = self.client.get(url + params + '&searchStatsOnly=true')
                self.assertEqual(response.status_code, 200, (url, params))
                self.assertEqual(list(response.data), list(self.client.get(url + params).data), (url, params))

    def test_stats_only_search_by_filter_with_a_blank_query_answers_stats(self):
        response = self.client.get(
            self.public_source.uri + 'concepts/?q=%20&extras.exact.foo=bar&searchStatsOnly=true&raw=true')

        self.assertEqual(response.status_code, 200)
        self.assertIn('score', response.data)


class CascadeSourceVersionAccessTest(PrivateReleaseOfPublicHeadMixin, CrossRepoAccessBaseTest):
    def setUp(self):
        super().setUp()
        self.build_release()
        self.root = ConceptFactory(parent=self.head, mnemonic='root')
        target = ConceptFactory(parent=self.head, mnemonic='target')
        mapping = MappingFactory(
            parent=self.head, from_concept=self.root, to_concept=target, mnemonic='link', map_type='SAME-AS')
        for resource in [self.root, target, mapping]:
            self.add_to_release(resource)
        self.released_target, _ = self.move_head_on(target, concept_class='Misc')
        self.released_mapping, _ = self.move_head_on(mapping, map_type='NARROWER-THAN')

    @staticmethod
    def new_collection(user, concepts=()):
        collection = UserCollectionFactory(user=user)
        expansion = ExpansionFactory(collection_version=collection)
        collection.expansion_uri = expansion.uri
        collection.save()
        expansion.concepts.add(*concepts)
        return collection, expansion

    def reference(self, method, **expression):
        root = self.root.get_latest_version()
        return {'system': self.head.uri, 'version': 'HEAD',
                'cascade': {'method': method, 'cascade_levels': '*', 'source_version': 'v1'}, **expression,
                'concept': [{'code': 'root', 'resource_version': root.version}]}

    def add_reference(self, user, method, **expression):
        collection, expansion = self.new_collection(user)
        response = self.client.put(
            collection.uri + 'references/', {'data': [self.reference(method, **expression)]},
            HTTP_AUTHORIZATION='Token ' + user.get_token(), format='json')
        self.assertEqual(response.status_code, 200, response.data)
        expansion.refresh_from_db()
        return (sorted(expansion.concepts.values_list('id', flat=True)),
                sorted(expansion.mappings.values_list('id', flat=True)))

    def test_cascade_over_a_release_its_creator_cannot_view_adds_only_the_concept(self):
        root = self.root.get_latest_version()
        collection, expansion = self.new_collection(self.outsider)
        response = self.client.put(
            collection.uri + 'references/', {'data': [self.reference('sourcetoconcepts')]}, format='json')
        self.assertEqual(response.status_code, 401)
        self.assertFalse(expansion.concepts.exists() or expansion.mappings.exists())

        for method in ['sourcetoconcepts', 'sourcemappings']:
            self.assertEqual(self.add_reference(self.outsider, method), ([root.id], []), method)

        self.assertEqual(
            self.add_reference(self.member, 'sourcetoconcepts'),
            (sorted([root.id, self.released_target.id]), [self.released_mapping.id]))
        self.assertEqual(
            self.add_reference(self.admin, 'sourcemappings'), ([root.id], [self.released_mapping.id]))

    def test_cascade_checks_the_release_it_walks_after_the_source_is_renamed(self):
        Source.objects.filter(id=self.head.id).update(mnemonic='Renamed')  # its releases and URIs keep the old name
        root = self.root.get_latest_version()

        self.assertEqual(self.add_reference(self.outsider, 'sourcetoconcepts'), ([root.id], []))
        self.assertEqual(
            self.add_reference(self.member, 'sourcetoconcepts'),
            (sorted([root.id, self.released_target.id]), [self.released_mapping.id]))

    def test_a_system_version_its_owner_cannot_view_selects_nothing_from_its_value_set(self):
        """Neither the value set's concepts alone nor a cascade from them"""
        root = self.root.get_latest_version()
        value_set, _ = self.new_collection(self.admin, [root])
        expression = {'version': 'v1', 'valueset': [value_set.uri], 'cascade': 'sourcetoconcepts'}

        self.assertEqual(self.add_reference(self.outsider, None, **expression), ([], []))
        self.assertEqual(
            self.add_reference(self.member, None, **expression),
            (sorted([root.id, self.released_target.id]), [self.released_mapping.id]))
