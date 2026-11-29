"""
A stored code system version's hierarchy, read by the API's $cascade hierarchy step, so $lookup's parent and child
properties and $subsumes answer as $cascade does, and with the API's version views and TBv3.

- The hierarchy is the concepts' parent and child links (OCL's parent_concepts), not mappings: a concept set's
  members, or a Q-AND-A answer, are mapped to it, and FHIR doesn't read those as subsumption. hierarchyMeaning says
  what the links mean; they're read whatever it is.
- One step is $cascade's (Concept.get_hierarchy_queryset, the step $cascade takes from each concept), retired
  concepts included: in a release, the release's rows of the linked concepts, whichever of their rows a link names;
  at HEAD, the linked concepts' HEAD rows, as the API's HEAD hierarchy reads them.
- A concept's parents or children ($lookup): one step, each once (a release can hold two rows of a code), by code,
  with their names and repository, read in two queries after a probe of at most FHIR_LOOKUP_RELATED_LIMIT + 1
  concepts; more than the limit is too costly.
- A concept's ancestors ($subsumes): the step up, a level at a time in one query a level, at most
  FHIR_SUBSUMES_HIERARCHY_LIMIT concepts with the concept itself, reading at most one more. A walk cut at the limit is
  reported, so a question it can't settle is too costly rather than answered wrongly.
"""
from django.conf import settings
from django.db.models import Subquery

from core.concepts.models import Concept
from core.fhir import outcomes


def step(concept, version, relation):
    """$cascade's hierarchy step from the concept in the version, up ('parent_concepts') or down ('child_concepts')."""
    return concept.get_hierarchy_queryset(relation, version, {'sources': version})


def concepts_once(queryset):
    """One row of each concept, its lowest: a release can hold two rows of a code."""
    return queryset.order_by('versioned_object_id', 'id').distinct('versioned_object_id')


def related(concept, version, relation):
    """One step from the concept, by code; more than FHIR_LOOKUP_RELATED_LIMIT is too costly, never a list cut short."""
    limit = settings.FHIR_LOOKUP_RELATED_LIMIT
    ids = list(concepts_once(step(concept, version, relation)).values_list('id', flat=True)[:limit + 1])
    if len(ids) > limit:
        kind = 'parents' if relation == 'parent_concepts' else 'children'
        raise outcomes.TooCostlyError(
            f"The concept has more {kind} than this server lists ({limit:,}): ask for the properties without them.")
    return list(Concept.objects.filter(id__in=ids).select_related('parent').prefetch_related('names').order_by(
        'mnemonic', 'id'))


def ancestors(concept, version):
    """
    (the versioned object ids of the concept and its ancestors in the version, whether the walk was cut at the limit),
    by the step up, a level at a time: one query a level, the step from each of its concepts in one union. The walk
    reads at most one more concept than the limit, the first by concept across a level; the extra one only shows it's
    cut, and the concepts found within the limit are kept.
    """
    limit = settings.FHIR_SUBSUMES_HIERARCHY_LIMIT
    found, level = {concept.versioned_object_id}, [concept]
    while level:
        steps = [step(row, version, 'parent_concepts').values('id') for row in level]
        rows = steps[0].union(*steps[1:], all=True) if len(steps) > 1 else steps[0]
        above = concepts_once(Concept.objects.filter(id__in=rows).exclude(versioned_object_id__in=found)).only(
            'id', 'versioned_object_id', 'is_latest_version')  # what the next step reads
        if version.is_head:  # each HEAD row's latest version, read with the level, for the next step
            above = above.annotate(
                hierarchy_latest_version_id=Subquery(Concept.newest_latest_version_id('versioned_object_id')))
        above = list(above[:limit + 1 - len(found)])
        if len(found) + len(above) > limit:
            return found | {parent.versioned_object_id for parent in above[:limit - len(found)]}, True
        found |= {parent.versioned_object_id for parent in above}
        level = above
    return found, False
