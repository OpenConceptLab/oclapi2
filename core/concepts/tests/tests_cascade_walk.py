import inspect
import sys
from itertools import product

from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
from mock import patch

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
                set(Concept.get_reached_ids(result)),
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

    @staticmethod
    def children_of(level, repo_version, **kwargs):
        return set(Concept.get_level_hierarchy_queryset(
            level, 'child_concepts', repo_version,
            {'expansion_set': repo_version.expansion} if repo_version.is_collection else {'sources': repo_version},
            **kwargs).values_list('id', flat=True))

    def test_the_children_of_a_large_level_are_those_of_a_small_one(self):  # pylint: disable=too-many-locals
        """Past CHILDREN_IN_ONE_QUERY_LIMIT, children_by_id reads the links by id, in batches, not by a join"""
        _, release, rows = release_with_a_link_to_an_older_row()
        source = OrganizationSourceFactory()
        tops = [ConceptFactory(parent=source) for _ in range(3)]
        children = [ConceptFactory(parent=source) for _ in range(5)]
        older = ConceptFactory(
            parent=source, mnemonic=children[2].mnemonic, version='older', versioned_object=children[2],
            is_latest_version=False)
        for child, parent in (
                (children[0], tops[0]), (children[1].get_latest_version(), tops[0].get_latest_version()),
                (older, tops[1]), (children[3].get_latest_version(), tops[2]), (children[4], children[0])):
            child.parent_concepts.add(parent)
        every_row = [*tops, *children, older, *(child.get_latest_version() for child in children)]

        for level, repo_version in (
                (list(rows.values()), release), (tops, collection_holding(every_row)),
                (tops, collection_holding(every_row, 'v1')), (tops, collection_holding([*tops, *children])),
                ([*tops, children[0]], collection_holding([*tops, *(each.get_latest_version() for each in children)]))):
            expected = self.children_of(level, repo_version)
            self.assertTrue(expected)
            for batch_size in (2, 5000):
                with patch.object(Concept, 'CHILDREN_IN_ONE_QUERY_LIMIT', len(level) - 1), \
                        patch.object(Concept, 'CASCADE_BATCH_SIZE', batch_size), \
                        CaptureQueriesContext(connection) as context:
                    self.assertEqual(self.children_of(level, repo_version, children_by_id=True), expected)
                reads_by_id = sum('"parent_id" IN (' in query['sql'] for query in context.captured_queries)
                self.assertGreaterEqual(reads_by_id, 2 if batch_size == 2 else 1)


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

    def test_a_strict_walk_of_a_large_level_reads_no_more_than_fits(self):
        source = OrganizationSourceFactory()
        root = ConceptFactory(parent=source)
        children = [ConceptFactory(parent=source) for _ in range(3)]
        for child in children:
            child.parent_concepts.add(root)
        grandchildren = [ConceptFactory(parent=source) for _ in range(6)]
        for index, grandchild in enumerate(grandchildren):
            grandchild.parent_concepts.add(children[index % 3])
        collection = collection_holding([root, *children, *grandchildren])

        with patch.object(Concept, 'CHILDREN_IN_ONE_QUERY_LIMIT', 1), CaptureQueriesContext(connection) as context:
            result = root.cascade(repo_version=collection, max_results=5, max_results_strict=True)  # room for one more

        self.assertTrue(result['truncated'])
        self.assertEqual(ids(result['concepts']), sorted(each.id for each in (root, *children, grandchildren[0])))
        reads_of_links = [
            query['sql'] for query in context.captured_queries if 'concepts_hierarchicalconcepts' in query['sql']]
        self.assertEqual(len(reads_of_links), 2)  # one per level
        for sql in reads_of_links:
            self.assertRegex(sql, r'LIMIT \d+$')  # its own, not the one an EXISTS in it has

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
                concept_ids.update(Concept.get_reached_ids(step))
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


class CascadeFromEachTest(OCLTestCase):
    """What a cascade from each of several concepts reaches, together, is what their own walks reach."""

    def setUp(self):
        super().setUp()
        self.source = OrganizationSourceFactory()
        self.release = OrganizationSourceFactory(
            version='v1', mnemonic=self.source.mnemonic, organization=self.source.organization)
        self.heads = [ConceptFactory(parent=self.source, mnemonic=f'c{index}') for index in range(8)]
        self.latest = [concept.get_latest_version() for concept in self.heads]
        for row in self.latest:
            row.sources.add(self.release)
        for child, parents in ((1, [0]), (2, [0]), (3, [1, 2]), (4, [3]), (0, [4]), (5, [2])):  # a cycle, two parents
            for row in (self.heads[child], self.latest[child]):
                row.parent_concepts.add(*(self.heads[parent] for parent in parents))
        Concept.objects.filter(versioned_object_id=self.heads[5].id).update(retired=True)
        self.mappings = [
            MappingFactory(
                parent=self.source, from_concept=self.heads[start], to_concept=end, map_type=map_type,
                sources=[self.release])
            for start, end, map_type in (
                (1, self.heads[6], 'Q-AND-A'), (6, self.heads[7], 'CONCEPT-SET'), (5, self.heads[7], 'Q-AND-A'),
                (2, ConceptFactory(), 'SAME-AS'))]
        self.collection = collection_holding(self.heads)
        self.collection.expansion.mappings.add(*self.mappings)
        self.walks = ((self.source, self.heads), (self.release, self.latest), (self.collection, self.heads))

    def assert_reaches_what_each_does(self, starts, repo_version, is_one_walk=True, **options):
        concept_ids, mapping_ids = set(), set()
        for start in starts:
            result = start.cascade(repo_version=repo_version, **options)
            concept_ids.update(ids(result['concepts']))
            mapping_ids.update(ids(result['mappings']))

        with patch.object(Concept, 'cascade', autospec=True, side_effect=Concept.cascade) as cascade_mock:
            reached = Concept.cascade_from_each([start.id for start in starts], repo_version, **options)

        message = (repo_version, options)
        self.assertEqual(reached, (concept_ids, mapping_ids), message)
        self.assertEqual(cascade_mock.call_count, 0 if is_one_walk else len(starts), message)
        return reached

    def test_from_several_concepts(self):
        reached = self.assert_reaches_what_each_does(
            [self.heads[0], self.heads[6]], self.source, cascade_levels=1, max_results=None)
        self.assertEqual(
            reached, ({self.heads[index].id for index in (0, 1, 2, 6, 7)}, {self.mappings[1].id}))

        for (repo_version, rows), reverse, include_retired, levels in product(
                self.walks, (False, True), (False, True), (0, 1, 2, ALL)):
            self.assert_reaches_what_each_does(
                [rows[index] for index in (1, 2, 6)], repo_version, max_results=None, cascade_levels=levels,
                reverse=reverse, include_retired=include_retired)

    def test_only_a_walk_from_several_concepts_reads_a_large_level_by_id(self):
        def reads_by_id(starts):
            with CaptureQueriesContext(connection) as context:
                Concept.cascade_from_each([start.id for start in starts], repo_version, max_results=None)
            return sum('"parent_id" IN (' in query['sql'] for query in context.captured_queries)

        for repo_version, rows in self.walks[1:]:  # a source's HEAD always reads them by id
            with patch.object(Concept, 'CHILDREN_IN_ONE_QUERY_LIMIT', 1):
                self.assert_reaches_what_each_does([rows[0], rows[1], rows[6]], repo_version, max_results=None)
                self.assertGreater(reads_by_id([rows[0], rows[1], rows[6]]), 0)
                self.assertEqual(reads_by_id([rows[0]]), 0)

    def test_with_each_option(self):
        for (repo_version, rows), levels, options in product(self.walks, (1, ALL), (
                {'source_to_concepts': False}, {'source_mappings': False}, {'cascade_mappings': False},
                {'cascade_hierarchy': False}, {'map_types': 'Q-AND-A'}, {'exclude_map_types': 'Q-AND-A,SAME-AS'},
                {'map_types': 'Q-AND-A', 'return_map_types': None}, {'return_map_types': 'SAME-AS'},
                {'return_map_types': False})):
            self.assert_reaches_what_each_does(
                [rows[index] for index in (0, 1, 6)], repo_version, max_results=None, cascade_levels=levels, **options)

    def test_max_results_caps_each_walk(self):
        starts = [self.heads[0], self.heads[6]]

        concept_ids, _ = self.assert_reaches_what_each_does(starts, self.source, is_one_walk=False, max_results=3)
        self.assertEqual(concept_ids, {self.heads[index].id for index in (0, 1, 2, 6, 7)})  # cut after one level

        self.assert_reaches_what_each_does(starts, self.source, is_one_walk=False)  # the default cap
        self.assert_reaches_what_each_does(starts, self.source, max_results=1, cascade_levels=1)

    def test_what_the_omit_repo_holds(self):
        omit = collection_holding([self.heads[1], self.heads[5]])
        omit.expansion.mappings.add(self.mappings[1])
        for (repo_version, rows), levels in product(self.walks, (1, ALL)):
            options = {'max_results': None, 'cascade_levels': levels, 'omit_if_exists_in': omit.uri}
            concept_ids, mapping_ids = self.assert_reaches_what_each_does(
                [rows[index] for index in (0, 1, 6)], repo_version, **options)
            # c1 adds only itself: neither its mapping nor, from elsewhere, c1 again
            self.assertEqual(
                concept_ids, {rows[index].id for index in ((0, 1, 2, 6, 7) if levels == 1 else (0, 1, 2, 3, 4, 6, 7))})
            self.assertEqual(mapping_ids, set() if levels == 1 else {self.mappings[3].id})

            self.assertEqual(
                self.assert_reaches_what_each_does([rows[1], rows[5]], repo_version, **options),
                ({rows[1].id, rows[5].id}, set()))

    def test_a_level_read_in_batches(self):
        with patch.object(Concept, 'CASCADE_BATCH_SIZE', 2):
            for (repo_version, rows), reverse, levels in product(self.walks, (False, True), (1, 2, ALL)):
                self.assert_reaches_what_each_does(
                    rows, repo_version, max_results=None, cascade_levels=levels, reverse=reverse)
                self.assert_reaches_what_each_does(
                    [rows[0], rows[1], rows[5]], repo_version, max_results=None, cascade_levels=levels,
                    reverse=reverse, omit_if_exists_in=collection_holding([self.heads[1]]).uri)

    def test_latest_versions_at_a_source_s_head(self):
        """The walks reach the HEAD rows of concepts others start from at their latest version"""
        for reverse, levels in product((False, True), (1, 2, ALL)):
            concept_ids, _ = self.assert_reaches_what_each_does(
                [self.latest[index] for index in (0, 1, 3)], self.source, max_results=None, cascade_levels=levels,
                reverse=reverse)
            self.assertIn(self.heads[1].id, concept_ids)

    def test_an_older_row_of_a_concept_another_walk_reaches(self):
        older = ConceptFactory(
            parent=self.source, mnemonic='c1', version='older', versioned_object=self.heads[1],
            is_latest_version=False)
        starts = [self.heads[0], older]

        self.assert_reaches_what_each_does(starts, self.source, is_one_walk=False, max_results=None)
        self.assert_reaches_what_each_does(starts, self.source, max_results=None, cascade_levels=1)

    def test_a_latest_version_a_newer_one_has_replaced(self):
        """The HEAD row's links are then the newer one's, which the row it started from doesn't read"""
        newer = ConceptFactory(
            parent=self.source, mnemonic='c1', version='newer', versioned_object=self.heads[1], is_latest_version=True)
        only_newers_child = ConceptFactory(parent=self.source)
        only_newers_child.parent_concepts.add(newer)

        concept_ids, _ = self.assert_reaches_what_each_does(
            [self.heads[0], self.latest[1]], self.source, is_one_walk=False, max_results=None)
        self.assertIn(only_newers_child.id, concept_ids)

    def test_another_row_of_a_concept_it_starts_from(self):
        """A collection holds two rows of c1, and only one has a mapping: the walk from c0 reaches it"""
        collection = collection_holding([self.heads[0], self.heads[1], self.latest[1], self.heads[7]])
        collection.expansion.mappings.add(MappingFactory(
            parent=self.source, from_concept=self.latest[1], to_concept=self.heads[7], map_type='Q-AND-A'))

        concept_ids, _ = self.assert_reaches_what_each_does(
            [self.heads[0], self.heads[1]], collection, is_one_walk=False, max_results=None)
        self.assertIn(self.heads[7].id, concept_ids)

    def test_two_rows_of_a_concept_reached_from_different_ones(self):
        """The second row, further away, has the mapping: a walk that expanded only the first would miss it"""
        near, far, between, reached, target = (
            ConceptFactory(parent=self.source, mnemonic=code) for code in ('near', 'far', 'between', 'reached', 'to'))
        first, second = (
            ConceptFactory(
                parent=self.source, mnemonic='reached', version=version, versioned_object=reached,
                is_latest_version=False)
            for version in ('first', 'second'))
        first.parent_concepts.add(near)
        between.parent_concepts.add(far)
        second.parent_concepts.add(between)
        collection = collection_holding([near, far, between, first, second, target])
        collection.expansion.mappings.add(MappingFactory(
            parent=self.source, from_concept=second, to_concept=target, map_type='Q-AND-A'))

        concept_ids, _ = self.assert_reaches_what_each_does(
            [near, far], collection, is_one_walk=False, max_results=None)
        self.assertEqual(
            concept_ids, {concept.id for concept in (near, far, between, first, second, target)})

    def test_queries_do_not_grow_with_the_concepts_it_starts_from(self):
        source = OrganizationSourceFactory()
        starts = [ConceptFactory(parent=source) for _ in range(12)]
        for start in starts:
            child = ConceptFactory(parent=source)
            child.parent_concepts.add(start)
            MappingFactory(
                parent=source, from_concept=start, to_concept=ConceptFactory(parent=source), map_type='Q-AND-A')

        for levels in (1, ALL):
            queries = []
            for count in (2, 12):
                with CaptureQueriesContext(connection) as context:
                    concept_ids, mapping_ids = Concept.cascade_from_each(
                        [start.id for start in starts[:count]], source, cascade_levels=levels, max_results=None)
                self.assertEqual((len(concept_ids), len(mapping_ids)), (count * 3, count))
                queries.append(len(context))
            self.assertEqual(queries[0], queries[1], levels)
