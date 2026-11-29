from django.utils.functional import cached_property

from core.collections.constants import EXPANSION_FHIR_RULES_TOGGLE
from core.common.utils import is_canonical_uri
from core.toggles.models import Toggle


class ExpansionEvaluation:
    """
    How one expansion is evaluated. A caller that passes none gets this default, which evaluates as OCL always has.

    fhir_rules: whether it follows the expansion rules FHIR's terminology operations need. None: OCL's toggle decides,
    read when first asked, so on one deployment a FHIR evaluation, which passes True, and an API request each get
    their own.

    resolution: the ReferenceResolution stored repositories resolve under; None for the default rules.
    """

    def __init__(self, fhir_rules=None, resolution=None):
        self._fhir_rules = fhir_rules
        self.resolution = resolution

    @cached_property
    def fhir_rules(self):
        if self._fhir_rules is None:
            return bool(Toggle.get(EXPANSION_FHIR_RULES_TOGGLE))
        return self._fhir_rules

    def resolve(self, klass, url, namespace=None, version=None):
        """
        (repo version, registry entry) for what a reference, a value set or a system-version entry names, with the
        version apart from the URL (split_version). A subclass with content of its own answers for it here, before
        the shared resolver, which with the URL registry on answers a canonical with no registry entry as unresolved
        without asking its resolution.
        """
        return klass.resolve_reference_expression(url, namespace, version, resolution=self.resolution)

    @staticmethod
    def split_version(url, version=None):
        """
        A canonical url|version as (url, version), a version given apart winning, as the resolver reads them. An OCL
        path stays as written, as its version may be in the path, and so does what the resolver refuses (two |).
        """
        head, separator, tail = (url or '').partition('|')
        if not separator or '|' in tail or not is_canonical_uri(head):
            return url, version
        return head, version or tail or None
