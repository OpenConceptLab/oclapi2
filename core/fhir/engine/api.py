"""
The code-system provider interface: what the engine asks of a code system, whatever holds it. InMemoryCodeSystem
(core.fhir.engine.codesystem) serves a CodeSystem resource given in the request; a provider over OCL's stored sources
implements the same methods.

A concept is an opaque handle the provider hands out (from locate, iteration or a filter) and takes back; the engine
only ever reads it through the provider. Membership ($validate-code) asks only locate() and ConceptSet.__contains__,
so a provider over a large code system never has to walk it to answer for one code; $expand walks.
"""
from abc import ABC, abstractmethod
from collections import namedtuple

# One designation of a concept, as the engine reads them (core.fhir.engine.designations.Designations takes these):
# is_display (the concept's display itself), status ('active', or a standards-status such as 'deprecated'),
# language (a BCP-47 tag, '' or None when it has none), use (a FHIR Coding dict, or None), value (the text), and the
# designation's own extensions (a list of FHIR extension dicts); and inherited, whether the language is the code
# system's because the designation states none ($expand doesn't repeat it)
Designation = namedtuple('Designation', 'is_display status language use value extensions inherited',
                         defaults=(False,))

DISPLAY_USE = {'system': 'http://terminology.hl7.org/CodeSystem/designation-usage', 'code': 'display'}
CONCEPT_PROPERTIES = 'http://hl7.org/fhir/concept-properties'


class FilterNotSupported(Exception):
    """A filter (property, op, value) the code system can't apply."""

    def __init__(self, prop, op, value):
        super().__init__(f"The filter {prop} {op} {value} is not supported")
        self.prop, self.op, self.value = prop, op, value


class FilterError(ValueError):
    """A filter the code system takes, with a value it can't apply (a regex RE2 can't run): the engine refuses it."""


class ConceptSet(ABC):
    """The concepts a filter selects: tested one at a time (membership), or walked (expansion)."""

    closed = True  # False when the set is knowingly incomplete (an unbounded grammar): an expansion is then unclosed

    @abstractmethod
    def __contains__(self, concept):
        """Whether the concept (a handle from the same provider) is selected."""

    @abstractmethod
    def __iter__(self):
        """The concepts selected, in the code system's order."""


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
        """The supplements applied to it: always none this round."""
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

    # --- filters ---
    def does_filter(self, prop, op, value):
        """Whether filter() can apply this filter. One it takes with a value it can't apply (FilterError) counts: the
        engine refuses that value when it applies the filter."""
        try:
            self.filter(prop, op, value)
        except FilterNotSupported:
            return False
        except FilterError:
            return True
        return True

    @abstractmethod
    def filter(self, prop, op, value):
        """The ConceptSet one ValueSet.compose.include.filter selects. Raises FilterNotSupported for a filter it can't
        apply, FilterError for a value it can't apply (a regex RE2 can't run)."""


class ValueSetProvider(ABC):
    """
    A value set the engine reads without its definition: one OCL stores (a collection version), whose stored expansion
    says what's in it. A carried value set that imports it asks it one code at a time, or walks it.
    """

    @abstractmethod
    def url(self):
        """Its canonical url."""

    @abstractmethod
    def version(self):
        """Its version, or None."""

    def status(self):
        """{'status', 'standards_status', 'experimental'}, as CodeSystemProvider.status gives them."""
        return {}

    @abstractmethod
    def members(self, system, code, version=None):
        """[(CodeSystemProvider, concept, version)]: the members with this code in this code system (and version, if
        named), each with the code system version it is reported in (None when none is)."""

    @abstractmethod
    def systems_for_code(self, code):
        """The code systems of its members with this code (to infer a coding's system)."""

    @abstractmethod
    def expansion(self, params, limit):
        """Its members as an R5-shaped ValueSet's expansion.contains, with the request's inputs (params) applied as
        stored $expand applies them, at most `limit` (more is too costly)."""
