"""
A stored code system version's hierarchy, as OCL's own version views read it, so $lookup's parent and child properties
and $subsumes agree with each other, with TBv3 and with a version's export.

- The hierarchy is the concepts' parent and child links (OCL's parent_concepts), not mappings: a concept set's
  members, or a Q-AND-A answer, are mapped to it, and FHIR doesn't read those as subsumption. hierarchyMeaning says
  what the links mean; they're read whatever it is.
- One step is the version views' (Concept.get_version_hierarchy_queryset, behind a version's children and parents and
  its export since OpenConceptLab/oclapi2#1021 and OpenConceptLab/oclapi2#1037): a link names a concept, and the step
  finds that concept's row in the version, whichever of its rows the link names. $cascade's step
  (Concept.get_hierarchy_queryset) keeps only the linked row itself, so a child that still links to an older row of a
  parent the release changed loses that parent (LOINC 2.81 on production: LP388946-8 links to LP15427-5's row 1363759,
  while 2.81 holds its row 9401074). That's why this isn't $cascade's walk.
- At HEAD the links are those of each concept's own row and its latest version's row, as the API's HEAD hierarchy
  reads them (Concept.get_hierarchy_ids), and a step answers with the concepts' own rows.
- A concept's parents or children ($lookup): one step, retired concepts included, each once (a release can hold two
  rows of a code: its children are the rows that link, its parents the first row of each). By code, with their names
  and repository read in two queries after a probe of at most FHIR_LOOKUP_RELATED_LIMIT + 1 ids; more than the limit
  is too costly. A deleted row's links don't count.
- A concept's ancestors ($subsumes): the step up, a level at a time (one query a level, however wide), retired
  concepts included, at most FHIR_SUBSUMES_HIERARCHY_LIMIT concepts. A walk cut at the limit is reported, so a question
  it can't settle is too costly rather than answered wrongly.
"""
from django.conf import settings
from django.db.models import F, Q

from core.concepts.models import Concept, HierarchicalConcepts
from core.fhir import outcomes


def rows(version, concept_ids=None):
    """
    The version's rows whose links are its hierarchy, of the concepts `concept_ids` (versioned object ids) or all: a
    release's own; at HEAD, each concept's own row and its latest version's, as the API's HEAD hierarchy reads them
    (Concept.get_hierarchy_ids).
    """
    if version.is_head:
        found = Concept.objects.filter(parent_id=version.id).filter(Q(id=F('versioned_object_id')) |
                                                                    Q(is_latest_version=True))
    else:
        found = version.concepts.all()
    found = found.filter(is_active=True)  # a deleted row's links aren't the hierarchy's
    return found if concept_ids is None else found.filter(versioned_object_id__in=concept_ids)


def held(version):
    """The rows a step answers with: a release's own concepts; at HEAD, the concepts' own rows. Not deleted ones."""
    found = Concept.objects.filter(parent_id=version.id, id=F('versioned_object_id')) if version.is_head else \
        version.concepts.all()
    return found.filter(is_active=True)


def related_queryset(concept, version, relation):
    """
    The version's concepts one step up (relation 'parent_concepts') or down ('child_concepts') from the concept: those
    its rows link to, or whose rows link to it, by whichever row of the other concept the link names (the version
    views' step, Concept.get_version_hierarchy_queryset).
    """
    if relation == 'parent_concepts':
        linked = HierarchicalConcepts.objects.filter(
            child__in=rows(version, [concept.versioned_object_id])).values('parent__versioned_object_id')
        return held(version).filter(versioned_object_id__in=linked)
    links = HierarchicalConcepts.objects.filter(
        child__in=rows(version), parent__versioned_object_id=concept.versioned_object_id)
    if version.is_head:  # answered with the children's own rows
        return held(version).filter(versioned_object_id__in=links.values('child__versioned_object_id'))
    return held(version).filter(id__in=links.values('child_id'))  # the release's rows that link


def related(concept, version, relation):
    """One step from the concept, by code; more than FHIR_LOOKUP_RELATED_LIMIT is too costly, never a list cut short."""
    limit = settings.FHIR_LOOKUP_RELATED_LIMIT
    ids = list(related_queryset(concept, version, relation).values_list('id', flat=True)[:limit + 1])  # unordered
    if len(ids) > limit:
        kind = 'parents' if relation == 'parent_concepts' else 'children'
        raise outcomes.TooCostlyError(
            f"The concept has more {kind} than this server lists ({limit:,}): ask for the properties without them.")
    concepts = Concept.objects.filter(id__in=ids).select_related('parent').prefetch_related('names').order_by(
        'mnemonic', 'id')
    seen = set()
    return [concept for concept in concepts if not (
        concept.versioned_object_id in seen or seen.add(concept.versioned_object_id))]


def parents_of(version, concept_ids, limit):
    """
    The versioned object ids of the version's concepts one step up from the concepts `concept_ids` (versioned object
    ids), at most `limit` of them.
    """
    linked = HierarchicalConcepts.objects.filter(child__in=rows(version, concept_ids)).values(
        'parent__versioned_object_id')
    return set(held(version).filter(versioned_object_id__in=linked).values_list(
        'versioned_object_id', flat=True).distinct()[:limit])


def ancestors(concept, version):
    """
    (the versioned object ids of the concept and its ancestors in the version, whether the walk was cut at the limit),
    by the step up, a level at a time.
    """
    limit = settings.FHIR_SUBSUMES_HIERARCHY_LIMIT
    found, level = {concept.versioned_object_id}, {concept.versioned_object_id}
    while level:
        level = parents_of(version, level, limit + 1) - found
        if len(found) + len(level) > limit:
            return found | set(sorted(level)[:max(limit - len(found), 0)]), True
        found |= level
    return found, False
