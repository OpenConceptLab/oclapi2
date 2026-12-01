"""
The concept reader's interface: what the FHIR layer asks of a code system's concepts, whatever holds them, to write
them (core.fhir.workspace.readers). InMemoryCodeSystem (core.fhir.engine.codesystem) reads a CodeSystem resource the
request carries; StoredCodeSystemProvider (core.fhir.stored) a version OCL stores. What's a member of a value set is
OCL's evaluation's to say (core.fhir.workspace), never a provider's.

A concept is an opaque handle the provider hands out (from locate or iteration) and takes back; the FHIR layer only
ever reads it through the provider.
"""
from abc import ABC, abstractmethod
from collections import namedtuple

# One designation of a concept, as the engine reads them (core.fhir.engine.designations.Designations takes these):
# is_display (the concept's display itself), status ('active', or a standards-status such as 'deprecated'),
# language (a BCP-47 tag, '' or None when it has none), use (a FHIR Coding dict, or None), value (the text), and the
# designation's own extensions (a list of FHIR extension dicts); inherited, whether the language is the code
# system's because the designation states none ($expand doesn't repeat it); and source, the canonical (url|version) of
# the supplement it comes from, None for the code system's own
Designation = namedtuple('Designation', 'is_display status language use value extensions inherited source',
                         defaults=(False, None))

DISPLAY_USE = {'system': 'http://terminology.hl7.org/CodeSystem/designation-usage', 'code': 'display'}
CONCEPT_PROPERTIES = 'http://hl7.org/fhir/concept-properties'


class CodeSystemProvider(ABC):  # pylint: disable=too-many-public-methods
    """One version of one code system, as the engine reads it."""

    # --- the code system ---
    @abstractmethod
    def system(self):
        """Its canonical url."""

    @abstractmethod
    def version(self):
        """Its version, or None."""

    def name(self):
        return self.system()

    def title(self):
        return None

    def status(self):
        """{'status', 'standards_status', 'experimental'} of the code system resource ({} when it has no status)."""
        return {}

    def content_mode(self):
        """complete, fragment, example, not-present or supplement."""
        return 'complete'

    def default_language(self):
        """The language its displays are in (CodeSystem.language), or None."""
        return None

    def is_case_sensitive(self):
        return True

    def version_algorithm(self):
        """Its versionAlgorithm code (semver, alpha, date, integer, natural...), or None."""
        return None

    def version_needed(self):
        """CodeSystem.versionNeeded: whether a coding must say which version it is from."""
        return False

    def value_set(self):
        """CodeSystem.valueSet: the canonical of the value set of all its codes, or None."""
        return None

    def has_parents(self):
        """Whether any concept has a parent."""
        return False

    def total_count(self):
        """How many concepts it defines, or None when it can't say cheaply."""
        return None

    def property_definitions(self):
        """CodeSystem.property: [{'code', 'uri', 'type', 'description'}], in order."""
        return []

    def supplements(self):
        """The canonicals (url|version) of the supplements applied to it, in the order they apply."""
        return []

    # --- its concepts ---
    @abstractmethod
    def locate(self, code):
        """The concept with this code (ignoring case when the code system is case-insensitive), or None."""

    @abstractmethod
    def code(self, concept):
        """The concept's code, as the code system spells it."""

    @abstractmethod
    def display(self, concept, languages=None):
        """Its display; with languages (core.fhir.engine.languages.Languages), the best one for them. None if it has
        none."""

    def definition(self, concept):  # pylint: disable=unused-argument
        return None

    def is_abstract(self, concept):  # pylint: disable=unused-argument
        """notSelectable."""
        return False

    def is_inactive(self, concept):  # pylint: disable=unused-argument
        return False

    def is_deprecated(self, concept):  # pylint: disable=unused-argument
        return False

    def get_status(self, concept):  # pylint: disable=unused-argument
        """Its status (active, retired, inactive, deprecated, withdrawn, a standards-status...), or None."""
        return None

    @abstractmethod
    def designations(self, concept):
        """[Designation]: the display first (is_display True), then its designations, in every language."""

    def properties(self, concept):  # pylint: disable=unused-argument
        """Its property values, as FHIR's concept.property: [{'code', 'value<Type>': ...}], in order."""
        return []

    def extensions(self, concept):  # pylint: disable=unused-argument
        """Its FHIR extensions (concept.extension), as dicts."""
        return []

    def item_weight(self, concept):  # pylint: disable=unused-argument
        return None

    def reserved(self, code):  # pylint: disable=unused-argument
        """A code in one of its reserved code spaces that no concept defines, as a concept handle, when the caller found
        no concept with the code; None for any other (core.fhir.engine.supplemented)."""
        return None

    def display_rule(self, concept):  # pylint: disable=unused-argument
        """How strictly a display given for the concept is checked: None, as a display the code system gives;
        'warning' when another display is only a warning; 'any' when any display is valid (core.fhir.engine
        .supplemented)."""
        return None

    # --- the hierarchy: each a sequence (len(), indexing and reversed() work; it may read lazily) ---
    @abstractmethod
    def roots(self):
        """The concepts with no parent, in order."""

    @abstractmethod
    def children(self, concept):
        """The concept's children, in order."""

    def parents(self, concept):  # pylint: disable=unused-argument
        """The concept's parents, in order."""
        return []

    @abstractmethod
    def subsumes(self, ancestor, concept):
        """Whether `ancestor` subsumes `concept` (is it, or is an ancestor of it): two concept handles."""

    def iterate_all(self):
        """Every concept, depth first in definition order."""
        def walk(concepts):
            for concept in concepts:
                yield concept
                yield from walk(self.children(concept))
        return walk(self.roots())
