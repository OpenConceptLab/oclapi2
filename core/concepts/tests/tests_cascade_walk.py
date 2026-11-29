import inspect
import sys
from itertools import product

from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext

from core.collections.tests.factories import OrganizationCollectionFactory, ExpansionFactory
from core.common.constants import HEAD, ALL
from core.common.tests import OCLTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory, release_with_a_link_to_an_older_row
from core.mappings.tests.factories import MappingFactory
from core.sources.tests.factories import OrganizationSourceFactory


def ids(queryset):
    return sorted(queryset.values_list('id', flat=True))


def collection_holding(rows, version=HEAD):
    collection = OrganizationCollectionFactory(version=version)
    expansion = ExpansionFactory(collection_version=collection)
    collection.expansion_uri = expansion.uri
    collection.save()
    expansion.concepts.add(*rows)
    return collection


class CascadeLevelStepTest(OCLTestCase):
    """$cascade's step for a whole level answers with what each concept's own step answers, together."""

    def assert_level_step_is_each_concepts_step(self, concepts, repo_version, **kwargs):
        def entries(result):
            return (
                set(result['concepts'].union(result['hierarchy_concepts']).values_list('id', flat=True)),
                set(result['mappings'].values_list('id', flat=True)))

        level = entries(Concept.get_level_cascaded_resources(concepts, repo_version=repo_version, **kwargs))
        own = [entries(concept.get_cascaded_resources(repo_version=repo_version, **kwargs)) for concept in concepts]
        self.assertEqual(level, (set().union(*(each[0] for each in own)), set().union(*(each[1] for each in own))))
        return level

    def test_in_a_release_with_a_link_to_an_older_row(self):
        source, release, rows = release_with_a_link_to_an_older_row()
        other_source = OrganizationSourceFactory()
        sibling = ConceptFactory(parent=source, mnemonic='sibling')
        sibling_row = ConceptFactory(
            parent=source, mnemonic='sibling', version='v2', versioned_object=sibling, is_latest_version=False,
            sources=[release], retired=True)
        sibling_row.parent_concepts.add(rows['top'])
        mapped = MappingFactory(
            parent=source, from_concept=rows['parent'], to_concept=sibling_row, map_type='Q-AND-A', sources=[release])
        elsewhere = MappingFactory(
            parent=source, from_concept=rows['top'], to_concept=ConceptFactory(parent=other_source),
            map_type='Q-AND-A', sources=[release])

        for include_retired in (False, True):
            concepts, mappings = self.assert_level_step_is_each_concepts_step(
                [rows['top'], rows['parent']], release, is_collection=False, include_retired=include_retired)
            expected = {rows['top'].id, rows['parent'].id, rows['child'].id}
            self.assertEqual(concepts, expected | ({sibling_row.id} if include_retired else set()))
            self.assertEqual(mappings, {mapped.id, elsewhere.id})  # a concept in another source isn't reached

            concepts, _ = self.assert_level_step_is_each_concepts_step(
                [rows['child'], sibling_row], release, is_collection=False, reverse=True,
                include_retired=include_retired)
            self.assertEqual(concepts, {rows['child'].id, sibling_row.id, rows['parent'].id, rows['top'].id})

    def test_at_a_source_s_head_with_head_rows_and_a_latest_version(self):
        source = OrganizationSourceFactory()
        top, left, right, child = (ConceptFactory(parent=source, mnemonic=code) for code in (
            'top', 'left', 'right', 'child'))
        left.get_latest_version().parent_concepts.add(top)
        right.parent_concepts.add(top)
        child.parent_concepts.add(left, right)
        dropped = ConceptFactory(parent=source, mnemonic='dropped')
        dropped.parent_concepts.add(top)
        Concept.objects.filter(id=dropped.id).update(is_active=False)

        concepts, _ = self.assert_level_step_is_each_concepts_step([top, left.get_latest_version()], source)
        self.assertEqual(concepts, {top.id, left.get_latest_version().id, left.id, right.id, child.id})
        concepts, _ = self.assert_level_step_is_each_concepts_step([left, right], source, reverse=True)
        self.assertEqual(concepts, {left.id, right.id, top.id})

    def test_in_a_collection_holding_head_rows(self):
        source = OrganizationSourceFactory()
        heads = {code: ConceptFactory(parent=source, mnemonic=code) for code in ('top', 'parent', 'child', 'other')}
        heads['parent'].get_latest_version().parent_concepts.add(heads['top'].get_latest_version())
        heads['child'].get_latest_version().parent_concepts.add(heads['parent'].get_latest_version())
        heads['other'].parent_concepts.add(heads['top'])
        mapping = MappingFactory(
            parent=source, from_concept=heads['top'], to_concept=heads['child'], map_type='Q-AND-A')
        for version in (HEAD, 'v1'):
            collection = collection_holding(heads.values(), version)
            collection.expansion.mappings.add(mapping)
            concepts, mappings = self.assert_level_step_is_each_concepts_step(
                [heads['top'], heads['parent']], collection, is_collection=True)
            self.assertEqual(concepts, {concept.id for concept in heads.values()})
            self.assertEqual(len(mappings), 1)
            concepts, _ = self.assert_level_step_is_each_concepts_step(
                [heads['child'], heads['other']], collection, is_collection=True, reverse=True)
            self.assertEqual(concepts, {heads['child'].id, heads['other'].id, heads['parent'].id, heads['top'].id})


class CascadeWalkTest(OCLTestCase):
    def test_a_strict_walk_keeps_the_nearest_entries(self):
        """Deeper concepts with lower ids than nearer ones: a cut walk keeps every level before the cut, then the cut
        level's entries by id."""
        source = OrganizationSourceFactory()
        grandchildren = [ConceptFactory(parent=source) for _ in range(3)]
        children = [ConceptFactory(parent=source) for _ in range(3)]
        root = ConceptFactory(parent=source)
        for child in children:
            child.parent_concepts.add(root)
        for grandchild in grandchildren:
            grandchild.parent_concepts.add(children[0])

        result = root.cascade(repo_version=source, max_results=5, max_results_strict=True)

        self.assertTrue(result['truncated'])
        self.assertEqual(
            ids(result['concepts']), sorted([root.id, *(child.id for child in children), grandchildren[0].id]))

        whole = root.cascade(repo_version=source, max_results=8, max_results_strict=True)
        self.assertFalse(whole['truncated'])
        self.assertEqual(ids(whole['concepts']), sorted(concept.id for concept in [root, *children, *grandchildren]))
        self.assertTrue(root.cascade(repo_version=source, max_results=7, max_results_strict=True)['truncated'])

    def test_a_strict_walk_reads_no_more_of_a_wide_level_than_fits(self):
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source)
        for _ in range(12):
            ConceptFactory(parent=source).parent_concepts.add(root)

        with CaptureQueriesContext(connection) as context:
            result = root.cascade(repo_version=source, max_results=5, max_results_strict=True)

        def reads_of_children(queries):
            return [query['sql'] for query in queries if 'concepts_hierarchicalconcepts' in query['sql']]

        self.assertEqual(result['concepts'].count(), 5)
        self.assertTrue(reads_of_children(context.captured_queries))
        for sql in reads_of_children(context.captured_queries):  # never every child first
            self.assertIn('LIMIT 4', sql)

        root = Concept.objects.get(id=root.id)
        with CaptureQueriesContext(connection) as context:
            root.cascade_as_hierarchy(repo_version=source, max_results=5, max_results_strict=True)
            entries = list(root.cascaded_entries['concepts'])
        self.assertEqual(len(entries), 4)
        self.assertTrue(reads_of_children(context.captured_queries))
        for sql in reads_of_children(context.captured_queries):
            self.assertIn('LIMIT 5', sql)

    def test_a_deep_chain_is_walked_without_a_frame_per_level(self):
        source = OrganizationSourceFactory()
        chain = [ConceptFactory(parent=source)]
        for _ in range(150):
            concept = ConceptFactory(parent=source)
            concept.parent_concepts.add(chain[-1])
            chain.append(concept)

        limit = sys.getrecursionlimit()
        sys.setrecursionlimit(len(inspect.stack()) + 120)  # far fewer frames than levels
        try:
            flat = chain[0].cascade(repo_version=source, max_results=None)
            as_hierarchy = Concept.objects.get(id=chain[0].id).cascade_as_hierarchy(repo_version=source)
        finally:
            sys.setrecursionlimit(limit)

        self.assertEqual(flat['concepts'].count(), 151)
        depth, concept = 0, as_hierarchy
        while concept.cascaded_entries['concepts']:
            concept = list(concept.cascaded_entries['concepts'])[0]
            depth += 1
        self.assertEqual(depth, 150)

    @staticmethod
    def walk_concept_by_concept(root, repo_version, levels, **kwargs):
        """The walk as it was: level by level, each concept's own step, each concept walked once"""
        concept_ids, mapping_ids, cascaded = {root.id}, set(), set()
        while levels is None or levels > 0:
            frontier = list(Concept.objects.filter(id__in=concept_ids).exclude(versioned_object_id__in=cascaded))
            if not frontier:
                break
            for concept in frontier:
                step = concept.get_cascaded_resources(repo_version=repo_version, **kwargs)
                concept_ids.update(step['concepts'].union(step['hierarchy_concepts']).values_list('id', flat=True))
                mapping_ids.update(step['mappings'].values_list('id', flat=True))
            cascaded.update(concept.versioned_object_id for concept in frontier)
            levels = None if levels is None else levels - 1
        return concept_ids, mapping_ids

    def test_an_untruncated_walk_reaches_what_a_walk_concept_by_concept_reaches(self):
        source = OrganizationSourceFactory()
        concepts = [ConceptFactory(parent=source, mnemonic=f'c{index}') for index in range(8)]
        for child, parents in ((1, [0]), (2, [0]), (3, [1, 2]), (4, [3]), (0, [4]), (5, [2])):  # a cycle, two parents
            concepts[child].parent_concepts.add(*(concepts[parent] for parent in parents))
        Concept.objects.filter(id=concepts[5].id).update(retired=True)
        for indexes in ((1, 6), (6, 7), (5, 7)):
            MappingFactory(
                parent=source, from_concept=concepts[indexes[0]], to_concept=concepts[indexes[1]], map_type='Q-AND-A')
        collection = collection_holding([*concepts, *(concept.get_latest_version() for concept in concepts)])
        collection.expansion.mappings.add(*source.mappings_set.filter(id=F('versioned_object_id')))

        for (repo_version, is_collection), reverse, include_retired, levels in product(
                ((source, False), (collection, True)), (False, True), (False, True), (None, 1, 2)):
            options = {'reverse': reverse, 'include_retired': include_retired}
            result = concepts[4 if reverse else 0].cascade(
                repo_version=repo_version, max_results=None, cascade_levels=levels or ALL, **options)
            self.assertEqual(
                (set(result['concepts'].values_list('id', flat=True)),
                 set(result['mappings'].values_list('id', flat=True))),
                self.walk_concept_by_concept(
                    concepts[4 if reverse else 0], repo_version, levels, is_collection=is_collection, **options),
                (repo_version, options, levels))
