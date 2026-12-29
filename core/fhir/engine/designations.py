"""
A concept's designations: its display, its designations in every language, and the value set's own display and
designations for it (ValueSet.compose.include.concept), and what the operations ask of them.

- display_for(languages): the display for the languages asked: the best language match (a requested language takes
  longer tags, de taking de-CH), else one in no stated language (which fits any), else, when any language will do, the
  default display (the value set's own, else the code system's); None when nothing fits.
- check_display(text, languages): whether a display given to $validate-code is valid, as the HL7 Terminology
  Ecosystem IG's language2 cases have it. With languages asked (and no wildcard), the valid displays are those in
  those languages or in none stated; if the concept has none there, a display in another language is noted
  (lang-none-ok), and any other is refused (lang-none-wrong). Case is ignored; a display that differs from a valid one
  only in its spaces is told apart (whitespace), and so is one an inactive designation has (inactive). The result
  names the valid displays and the languages asked, or with none asked the languages the valid displays are in.
- token_matches(token, designation): the $expand designation parameter's test: system|code or a bare code, matching
  a designation's language (urn:ietf:bcp:47) or its use, exactly.
"""
import re
from collections import namedtuple

from core.fhir.engine import api

BCP47 = 'urn:ietf:bcp:47'
STANDARDS_STATUS = 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status'
# a designation in one of these is no longer a correct display (the IG: withdrawn and deprecated designations are
# inactive)
INACTIVE = frozenset(('inactive', 'retired', 'withdrawn', 'deprecated'))


class DesignationUse:  # pylint: disable=too-few-public-methods
    DISPLAY = api.DISPLAY_USE
    PREFERRED_FOR_LANGUAGE = {'system': 'http://terminology.hl7.org/CodeSystem/hl7TermMaintInfra',
                              'code': 'preferredForLanguage'}


DISPLAY_USES = ({key: DesignationUse.DISPLAY[key] for key in ('system', 'code')},
                DesignationUse.PREFERRED_FOR_LANGUAGE)

# kind: ok, whitespace, inactive, lang-none-ok, lang-none-wrong or wrong; valid: the valid displays; languages: the
# languages they're named in; status and designation: the inactive designation matched
DisplayCheck = namedtuple('DisplayCheck', 'kind valid languages status designation', defaults=(None, None))


def token_matches(token, designation):
    """Whether a designation token (system|code, or a bare code) names a designation's language or use."""
    system, _, code = token.rpartition('|')
    use = designation.use if isinstance(designation.use, dict) else {}
    if system == BCP47:
        return designation.language == code
    if system:
        return use.get('system') == system and use.get('code') == code
    return designation.language == code or use.get('code') == code


def squashed(text):
    return re.sub(r'\s+', ' ', text).strip().casefold()


def unique(values):
    found = []
    for value in values:
        if value and value not in found:
            found.append(value)
    return found


def is_display_use(designation):
    if designation.is_display or designation.use is None:
        return True
    use = {key: designation.use.get(key) for key in ('system', 'code')} if isinstance(designation.use, dict) else {}
    return use in DISPLAY_USES


def designation_status(extensions):
    """A value set's designation's status, from its extensions: its standards-status code, else active"""
    status = next((extension.get('valueCode') for extension in extensions
                   if isinstance(extension, dict) and extension.get('url') == STANDARDS_STATUS), None)
    return status if isinstance(status, str) and status else 'active'


class Designations:
    """A concept's designations, the value set's own for it after the code system's."""

    def __init__(self, provider, concept, value_set_concept=None, value_set_language=None):
        self.provider, self.concept = provider, concept
        self.all = list(provider.designations(concept))
        self.value_set_language = value_set_language
        own = value_set_concept or {}
        self.value_set_display = own.get('display') or None
        if self.value_set_display:
            self.all.append(api.Designation(False, 'active', value_set_language, None, self.value_set_display, [],
                                            False))
        for item in own.get('designation') or []:
            extensions = item.get('extension') or []
            self.all.append(api.Designation(False, designation_status(extensions),
                                            item.get('language') or value_set_language, item.get('use'),
                                            item.get('value'), extensions, False))

    def active(self):
        return [item for item in self.all if item.value and item.status not in INACTIVE]

    def default_display(self):
        return self.value_set_display or self.provider.display(self.concept)

    def display_for(self, languages):
        """The display for the languages asked (core.fhir.engine.languages.Languages), or None when none fits."""
        if languages is None:
            return self.default_display()
        usable = [item for item in self.active() if is_display_use(item)]
        tag = languages.best([item.language for item in usable])
        found = [item for item in usable if item.language == tag] if tag else \
            [item for item in usable if not item.language]
        if found:
            return next((item.value for item in found if item.is_display), found[0].value)
        if not languages.wildcard:
            return None
        default = next((item for item in self.all if item.is_display), None)
        language = self.value_set_language if self.value_set_display else getattr(default, 'language', None)
        return self.default_display() if not language or languages.takes(language) else None

    def check_display(self, text, languages):
        """Whether `text` is a valid display for the languages asked (a DisplayCheck)."""
        active = self.active()
        asked = languages if languages and not languages.wildcard else None
        if asked:
            pool = [item for item in active
                    if not item.language or any(language.matches(item.language) for language in asked.languages)]
            if not pool:
                same = any(text.casefold() == item.value.casefold() for item in active)
                return DisplayCheck('lang-none-ok' if same else 'lang-none-wrong',
                                    unique(item.value for item in active), asked.codes())
            named = asked.codes()
        else:  # every language counts, but one ruled out (q=0)
            pool = [item for item in active if languages is None or not item.language or languages.takes(item.language)]
            named = None
        valid = unique(item.value for item in pool)
        named = named if named is not None else unique(item.language for item in pool)
        if any(text.casefold() == item.value.casefold() for item in pool):
            return DisplayCheck('ok', valid, named)
        retired = next((item for item in self.all if item.value and item.status in INACTIVE and
                        text.casefold() == item.value.casefold()), None)
        if retired:
            return DisplayCheck('inactive', valid, named, retired.status, retired)
        if any(squashed(text) == squashed(item.value) for item in pool):
            return DisplayCheck('whitespace', valid, named)
        return DisplayCheck('wrong', valid, named)
