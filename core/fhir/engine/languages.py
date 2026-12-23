"""
Display languages: the languages a request asks displays in, as the HL7 Terminology Ecosystem IG reads them
(languages.md).

- A displayLanguage parameter, the valueset-expansion-parameter extension and the Accept-Language header take the
  same form (RFC 9110 Accept-Language): language ranges, each with an optional weight (q=0 to 1), * for any language.
  A language with q=0 is ruled out, even where the wildcard would take any other.
  core.fhir.engine.params picks which one applies.
- The wildcard says whether a display in some other language will do when none is in a language asked for. With no
  * given its default is the caller's: on for $expand, off for validation (languages.md); `*;q=0` turns it off.
- A language takes its own tag and the longer tags it is a prefix of (RFC 4647 basic filtering, ignoring case): de
  takes de-CH, de-CH doesn't take de.
- A tag must be well formed (BCP 47's grammar); anything else is a LanguageError, which the operations report as an
  invalid displayLanguage.
"""
import re
from collections import namedtuple

ALPHANUM = r'[A-Za-z0-9]'
LANGTAG = re.compile(
    r'^(?:'
    r'(?:[A-Za-z]{2,3}(?:-[A-Za-z]{3}){0,3}|[A-Za-z]{4}|[A-Za-z]{5,8})'  # language (and extended language)
    r'(?:-[A-Za-z]{4})?'  # script
    r'(?:-(?:[A-Za-z]{2}|[0-9]{3}))?'  # region
    rf'(?:-(?:{ALPHANUM}{{5,8}}|[0-9]{ALPHANUM}{{3}}))*'  # variants
    rf'(?:-[0-9A-WY-Za-wy-z](?:-{ALPHANUM}{{2,8}})+)*'  # extensions
    rf'(?:-x(?:-{ALPHANUM}{{1,8}})+)?'  # private use
    rf'|x(?:-{ALPHANUM}{{1,8}})+'  # private use alone
    r'|i-[A-Za-z]{3,8}'  # irregular grandfathered tags
    r')$')
WEIGHT = re.compile(r'^q=(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)$')


def is_valid_tag(tag):
    """Whether a language tag is well formed."""
    return isinstance(tag, str) and bool(LANGTAG.match(tag))


class LanguageError(ValueError):
    """A language value that isn't well formed."""

    def __init__(self, value):
        super().__init__(f"Invalid language: '{value}'")
        self.value = value


class Language(namedtuple('Language', 'code q')):
    """One language asked for, with its weight."""

    @property
    def is_wildcard(self):
        return self.code == '*'

    def matches(self, tag):
        """Whether this language takes the tag: the same, or a longer tag it begins (ignoring case)."""
        if not isinstance(tag, str) or not tag:
            return False
        if self.is_wildcard:
            return True
        code, tag = self.code.lower(), tag.lower()
        return tag == code or tag.startswith(code + '-')


class Languages:
    """The languages a request asks displays in, by weight, and whether any other will do."""

    def __init__(self, languages, wildcard, text=None, rejected=()):
        self.languages, self.wildcard, self.text, self.rejected = list(languages), wildcard, text, list(rejected)

    @classmethod
    def parse(cls, text, wildcard=False):
        """A displayLanguage or Accept-Language value; `wildcard` is the default when it gives no *."""
        ranges = []
        for item in text.split(','):
            code, *parameters = [part.strip() for part in item.split(';')]
            weights = [WEIGHT.match(parameter.replace(' ', '')) for parameter in parameters]
            if not (code == '*' or is_valid_tag(code)) or not all(weights) or len(weights) > 1:
                raise LanguageError(text)
            ranges.append(Language(code, float(weights[0].group(1)) if weights else 1.0))
        stars = [item for item in ranges if item.is_wildcard]
        if stars:
            wildcard = stars[0].q > 0
        ordered = sorted((item for item in ranges if not item.is_wildcard and item.q > 0), key=lambda item: -item.q)
        rejected = [item for item in ranges if not item.is_wildcard and item.q == 0]
        return cls(ordered, wildcard, text, rejected)

    def __bool__(self):
        return bool(self.languages)

    def codes(self):
        return [language.code for language in self.languages]

    def best(self, tags):
        """The tag the most wanted language takes, or None (the wildcard never chooses one)."""
        tags = [tag for tag in tags if tag]
        for language in self.languages:
            found = next((tag for tag in tags if language.matches(tag)), None)
            if found:
                return found
        return None

    def takes(self, tag):
        """Whether a display in this tag is acceptable: a language asked for takes it, or the wildcard is on and no
        language ruled out (q=0) does."""
        if any(language.matches(tag) for language in self.languages):
            return True
        return self.wildcard and not any(language.matches(tag) for language in self.rejected)
