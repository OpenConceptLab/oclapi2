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
  with what its display is chosen from (its names that aren't retired, its repository's locales), read in two queries
  after a probe of at most FHIR_LOOKUP_RELATED_LIMIT + 1 concepts; more than the limit is too costly.
- A concept's ancestors ($subsumes): the step up, a level at a time in one query a level, at most
  FHIR_SUBSUMES_HIERARCHY_LIMIT concepts with the concept itself, reading at most one more. A walk cut at the limit is
  reported, so a question it can't settle is too costly rather than answered wrongly.
"""
from django.conf import settings
from django.db.models import Prefetch, Subquery

from core.concepts.models import Concept, ConceptName
from core.fhir import outcomes


def step(concept, version, relation):
    """$cascade's hierarchy step from the concept in the version, up ('parent_concepts') or down ('child_concepts')."""
    return concept.get_hierarchy_queryset(relation, version, {'sources': version})


def concepts_once(queryset):
    """One row of each concept, its lowest: a release can hold two rows of a code."""
    return queryset.order_by('versioned_object_id', 'id').distinct('versioned_object_id')


def related(concept, version, relation):
    """One step from the concept, by code; more than FHIR_LOOKUP_RELATED_LIMIT is too costly, never a list cut short.
    Each is read only as far as its code and display_name need: a LOINC part has 1,000 children with 29,000 names."""
    limit = settings.FHIR_LOOKUP_RELATED_LIMIT
    ids = list(concepts_once(step(concept, version, relation)).values_list('id', flat=True)[:limit + 1])
    if len(ids) > limit:
        kind = 'parents' if relation == 'parent_concepts' else 'children'
        raise outcomes.TooCostlyError(
            f"The concept has more {kind} than this server lists ({limit:,}): ask for the properties without them.")
    names = ConceptName.objects.filter(retired=False).only(
        'concept_id', 'name', 'locale', 'locale_preferred', 'retired', 'created_at')
    return list(Concept.objects.filter(id__in=ids).select_related('parent').prefetch_related(
        Prefetch('names', queryset=names)).only(
            'mnemonic', 'parent__default_locale', 'parent__supported_locales').order_by('mnemonic', 'id'))


def ancestors(concept, version):
    """
    (the versioned object ids of the concept and its ancestors in the version, whether the walk was cut at the limit),
    by the step up, from a whole level of concepts at once, as $cascade walks: one query a level, the same whatever the
    number of its concepts. The walk reads at most one more concept than the limit, the first by concept across a level;
    the extra one only shows it's cut, and the concepts found within the limit are kept.
    """
    limit = settings.FHIR_SUBSUMES_HIERARCHY_LIMIT
    found, level = {concept.versioned_object_id}, [concept]
    while level:
        above = concepts_once(Concept.get_level_hierarchy_queryset(
            level, 'parent_concepts', version, {'sources': version}).exclude(versioned_object_id__in=found)).only(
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
