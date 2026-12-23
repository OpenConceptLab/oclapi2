RESOURCE_TYPE = 'ConceptMap'

# OCL's extension carrying a mapping's map type exactly as OCL stores it (valueString), beside the equivalence that
# reads it: on a ConceptMap's group.element.target and on a $translate match (OpenConceptLab/ocl_issues#2960). A
# ConceptMap written with it stores that map type, so one read and written back keeps every map type, custom ones too.
MAP_TYPE_EXTENSION = 'https://openconceptlab.org/fhir/StructureDefinition/map-type'

# ConceptMap relationships as FHIR R5 names them (http://hl7.org/fhir/concept-map-relationship): the version-neutral
# form, which an adapter writes as its version's codes (core.fhir.adapters.r4: R4's equivalence)
EQUIVALENT = 'equivalent'
RELATED_TO = 'related-to'
SOURCE_IS_NARROWER = 'source-is-narrower-than-target'
SOURCE_IS_BROADER = 'source-is-broader-than-target'
NOT_RELATED_TO = 'not-related-to'
RELATIONSHIPS = (EQUIVALENT, RELATED_TO, SOURCE_IS_NARROWER, SOURCE_IS_BROADER, NOT_RELATED_TO)
# The code system of those codes, by its canonical URL
RELATIONSHIP_SYSTEM = 'http://hl7.org/fhir/concept-map-relationship'

# The relationship of each OCL map type, as data: a SAME-AS mapping from its concept in OCL/MapTypes (HEAD) to its code
# in RELATIONSHIP_SYSTEM (core.mappings.models.Mapping.map_type_relationships). A map type with none has its
# relationship in MAP_TYPE_RELATIONSHIPS, else RELATED_TO.
MAP_TYPES_URI = '/orgs/OCL/sources/MapTypes/'
# How long a process keeps the relationships it read from OCL/MapTypes before it reads them again, in seconds
MAP_TYPE_RELATIONSHIPS_TIMEOUT = 300

# The relationship of each OCL map type that OCL/MapTypes gives none, the map type spelt as core.common.utils.
# map_type_key spells it (upper case, hyphens for spaces, trimmed), so SAME-AS, SAME AS and Same As are one (design
# D27). Any other map type is RELATED_TO. A mapping says its from concept is NARROWER-THAN (or BROADER-THAN) its to
# concept.
MAP_TYPE_RELATIONSHIPS = {
    'SAME-AS': EQUIVALENT,
    'NARROWER-THAN': SOURCE_IS_NARROWER,
    'BROADER-THAN': SOURCE_IS_BROADER,
    'NOT-SAME-AS': NOT_RELATED_TO,
    # Before WP6 a FHIR ConceptMap write stored an R4 equivalence other than equivalent as the map type, verbatim:
    # each is the relationship HL7's R4/R5 conversion gives it (unmatched, R5's noMap, is not-related-to; relatedto
    # and inexact are the default). R5's relationship codes are themselves, related-to the default.
    'EQUIVALENT': EQUIVALENT,
    'EQUAL': EQUIVALENT,
    'WIDER': SOURCE_IS_NARROWER,
    'SUBSUMES': SOURCE_IS_NARROWER,
    'NARROWER': SOURCE_IS_BROADER,
    'SPECIALIZES': SOURCE_IS_BROADER,
    'DISJOINT': NOT_RELATED_TO,
    'UNMATCHED': NOT_RELATED_TO,
    'SOURCE-IS-NARROWER-THAN-TARGET': SOURCE_IS_NARROWER,
    'SOURCE-IS-BROADER-THAN-TARGET': SOURCE_IS_BROADER,
    'NOT-RELATED-TO': NOT_RELATED_TO,
}
# A relationship read the other way, from target to source
REVERSED_RELATIONSHIPS = {SOURCE_IS_NARROWER: SOURCE_IS_BROADER, SOURCE_IS_BROADER: SOURCE_IS_NARROWER}
# The OCL map type a relationship is stored as, when a ConceptMap is written; related-to has none (the equivalence
# written is kept)
RELATIONSHIP_MAP_TYPES = {
    EQUIVALENT: 'SAME-AS',
    SOURCE_IS_NARROWER: 'NARROWER-THAN',
    SOURCE_IS_BROADER: 'BROADER-THAN',
    NOT_RELATED_TO: 'NOT-SAME-AS',
}
