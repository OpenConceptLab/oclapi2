from django.db import connection
from django.test.utils import CaptureQueriesContext
from mock import patch

from core.collections.constants import SOURCE_MAPPINGS, SOURCE_TO_CONCEPTS, TRANSFORM_TO_RESOURCE_VERSIONS
from core.collections.evaluation import ExpansionEvaluation
from core.collections.models import CollectionReference
from core.common.constants import ALL, HEAD
from core.common.tests import OCLTestCase
from core.common.utils import drop_version
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.mappings.models import Mapping
from core.mappings.tests.factories import MappingFactory
from core.sources.tests.factories import OrganizationSourceFactory


def ids(queryset):
    return set(queryset.values_list('id', flat=True))


class ReferenceCascadeTest(OCLTestCase):
    """A reference's cascade from many concepts finds what a walk from each finds"""

    def setUp(self):
        super().setUp()
        self.source, self.release, self.rows = self.source_with_a_release()

    @staticmethod
    def source_with_a_release():
        """A source and its release v1, each holding a -> b -> c (hierarchy) and a -> d (mapping)"""
        source = OrganizationSourceFactory()
        release = OrganizationSourceFactory(
            version='v1', mnemonic=source.mnemonic, organization=source.organization)
        heads = {code: ConceptFactory(parent=source, mnemonic=code) for code in 'abcd'}
        for child, parent in (('b', 'a'), ('c', 'b')):
            for row in (heads[child], heads[child].get_latest_version()):
                row.parent_concepts.add(heads[parent])
        MappingFactory(
            parent=source, from_concept=heads['a'], to_concept=heads['d'], map_type='Q-AND-A', sources=[release])
        rows = {code: head.get_latest_version() for code, head in heads.items()}
        for row in rows.values():
            row.sources.add(release)
        return source, release, rows

    def reference(self, cascade, is_uncapped=True, **kwargs):
        reference = CollectionReference(
            system=self.source.uri, created_by=self.source.created_by, cascade=cascade, **kwargs)
        reference._async = is_uncapped  # pylint: disable=protected-access
        return reference

    @staticmethod
    def cascade(reference, concepts, system_version):
        found = reference._apply_cascade(  # pylint: disable=protected-access
            concepts, Mapping.objects.none(), system_version, [])
        return ids(found[0]), ids(found[1])

    @staticmethod
    def cascade_one_by_one(reference, concepts, system_version):
        """The cascade as it was: a walk from the first row of each concept, each in its own version"""
        params = reference.get_concept_cascade_params(system_version)
        versions = reference.get_cascade_walk_versions(concepts, params['repo_version'])
        concept_ids, mapping_ids, traversed, viewable = ids(concepts), set(), set(), {}
        for concept in concepts:
            if drop_version(concept.uri) in traversed:
                continue
            traversed.add(drop_version(concept.uri))
            version = reference._get_viewable_cascade_version(  # pylint: disable=protected-access
                versions.get(concept.id), viewable)
            result = concept.cascade(**{**params, 'repo_version': version})
            concept_ids |= ids(result['concepts'])
            mapping_ids |= ids(result['mappings'])
        return concept_ids, mapping_ids

    def test_finds_what_a_walk_from_each_concept_finds(self):
        cascades = [SOURCE_MAPPINGS, SOURCE_TO_CONCEPTS] + [
            {'method': method, **options}
            for method in (SOURCE_MAPPINGS, SOURCE_TO_CONCEPTS)
            for options in (
                {}, {'cascade_levels': 0}, {'cascade_levels': 1}, {'cascade_levels': 2}, {'reverse': True},
                {'cascade_hierarchy': False}, {'cascade_mappings': False}, {'map_types': 'SAME-AS'},
                {'max_results': 2}, {'max_results': 2, 'cascade_levels': 1}, {'return_map_types': False})]
        for version in (self.source, self.release):
            concepts = version.concepts.filter(mnemonic__in=['a', 'b', 'd']).order_by('id')
            for cascade in cascades:
                for is_uncapped in (True, False):
                    with self.subTest(version=version.version, cascade=cascade, is_uncapped=is_uncapped):
                        reference = self.reference(cascade, is_uncapped)
                        self.assertEqual(
                            self.cascade(reference, concepts, version),
                            self.cascade_one_by_one(reference, concepts, version))

    def test_which_cascades_are_one_walk(self):
        concepts = self.source.concepts.filter(mnemonic__in=['a', 'b'])
        for cascade, is_uncapped, is_one_walk in (
                (SOURCE_TO_CONCEPTS, False, True), ({'method': SOURCE_TO_CONCEPTS}, True, True),
                ({'method': SOURCE_TO_CONCEPTS}, False, False)):
            with patch.object(Concept, 'cascade', autospec=True, side_effect=Concept.cascade) as cascade_mock:
                self.cascade(self.reference(cascade, is_uncapped), concepts, self.source)
            self.assertEqual(cascade_mock.call_count, 0 if is_one_walk else 2, (cascade, is_uncapped))

    def test_each_concept_walks_its_own_version(self):
        """A label names a version of each concept's source; one with none to walk adds only itself"""
        other_source, other_release, other_rows = self.source_with_a_release()
        unreleased = ConceptFactory(parent=other_source)
        ConceptFactory(parent=other_source).parent_concepts.add(unreleased)
        concepts = Concept.objects.filter(id__in=[self.rows['a'].id, other_rows['b'].id, unreleased.id])
        cascade = {'method': SOURCE_TO_CONCEPTS, 'source_version': 'v1', 'cascade_levels': ALL}
        without_other_walk = {self.rows[code].id for code in 'abcd'} | {unreleased.id, other_rows['b'].id}

        with patch.object(Concept, 'walk_cascade', wraps=Concept.walk_cascade) as walk_mock:
            found, _ = self.cascade(self.reference(cascade), concepts, self.source)
        self.assertEqual(found, without_other_walk | {other_rows['c'].id})
        self.assertEqual(walk_mock.call_count, 2)
        self.assertEqual((found, _), self.cascade_one_by_one(self.reference(cascade), concepts, self.source))

        with patch.object(
                ExpansionEvaluation, 'can_view', side_effect=lambda version, *_: version.id != other_release.id):
            found, _ = self.cascade(self.reference(cascade), concepts, self.source)
        self.assertEqual(found, without_other_walk)

    def test_latest_versions_selected_at_head(self):
        """A static reference starts from latest versions, and its walks reach HEAD rows"""
        reference = self.reference(
            {'method': SOURCE_TO_CONCEPTS}, version=HEAD, transform=TRANSFORM_TO_RESOURCE_VERSIONS)
        concepts = reference.select_concepts(self.source)
        self.assertEqual(ids(concepts), {row.id for row in self.rows.values()})

        found = self.cascade(reference, concepts, self.source)

        self.assertEqual(found, self.cascade_one_by_one(reference, concepts, self.source))
        self.assertIn(self.rows['b'].versioned_object_id, found[0])

    def test_queries_do_not_grow_with_the_concepts_selected(self):
        for index in range(10):
            ConceptFactory(parent=self.source, mnemonic=f'child{index}').parent_concepts.add(
                ConceptFactory(parent=self.source, mnemonic=f'parent{index}'))
        heads = Concept.objects.filter(parent=self.source, version=HEAD)
        for cascade in (SOURCE_TO_CONCEPTS, {'method': SOURCE_TO_CONCEPTS}):
            self.cascade(self.reference(cascade), heads.filter(mnemonic='parent0'), self.source)  # what's read once
            queries = []
            for codes in (['parent0', 'parent1'], [f'parent{index}' for index in range(10)]):
                with CaptureQueriesContext(connection) as context:
                    found, _ = self.cascade(self.reference(cascade), heads.filter(mnemonic__in=codes), self.source)
                self.assertEqual(len(found), len(codes) * 2)
                queries.append(len(context))
            self.assertEqual(queries[0], queries[1], cascade)
