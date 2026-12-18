"""
Reserved code spaces: codes a code system leaves for its users to define (FHIR's codesystem-reservedCodeSpace
extension), stored on a source version as Source.reserved_code_spaces, a list of {pattern, display}:

- pattern: a regular expression the whole code matches, run on RE2 (linear time), as reference filters run theirs; one
  RE2 can't compile reserves nothing;
- display: the display a code in the space has when nothing in use defines it; empty, DEFAULT_DISPLAY.

A code in a reserved code space is a code of the code system though no concept of it defines it. Each version holds
its own list, copied from HEAD when it's created, so a version is read alone.

An extension-codes supplement in use (core.sources.supplements) may define codes in those spaces, with their names:
the one exception to a supplement adding no codes. One may define no other code the code system lacks.
"""
from collections import namedtuple
from functools import lru_cache

import re2
from django.db.models.functions import Lower

from core.sources.constants import SUPPLEMENT_TYPE_EXTENSION_CODES

DEFAULT_DISPLAY = 'User-assigned'


class ReservedCode(namedtuple('ReservedCode', 'code version space definition use', defaults=(None, None))):
    """A code in one of a source version's reserved code spaces: the code, the version, and the space ({pattern,
    display}) it's in, the first that matches; and, when an extension-codes supplement in use defines it, its concept
    there (`definition`, with its names and descriptions read) and the SupplementUse it came from (`use`)"""
    __slots__ = ()

    @property
    def default_display(self):
        """The display it has when nothing in use defines it: its space's, else DEFAULT_DISPLAY"""
        display = self.space.get('display')
        return display if isinstance(display, str) and display else DEFAULT_DISPLAY


@lru_cache(maxsize=256)
def compiled(pattern):
    """A pattern compiled by RE2, or None when RE2 can't compile it (which it doesn't log: a code system's own data)"""
    options = re2.Options()
    options.log_errors = False
    try:
        return re2.compile(pattern, options)
    except re2.error:
        return None


def code_spaces(version):
    """A source version's reserved code spaces, those with a pattern RE2 can run"""
    return [space for space in getattr(version, 'reserved_code_spaces', None) or []
            if isinstance(space, dict) and isinstance(space.get('pattern'), str) and space['pattern'] and
            compiled(space['pattern']) is not None]


def space_of(version, code):
    """The first of a source version's reserved code spaces whose pattern matches the whole code, or None"""
    if not isinstance(code, str) or not code:
        return None
    return next((space for space in code_spaces(version) if compiled(space['pattern']).fullmatch(code)), None)


def locate(version, code, uses=()):
    """
    A code in one of a source version's reserved code spaces (a ReservedCode), or None, with its definition by the
    first extension-codes supplement of `uses` (the SupplementUses that apply, in order: ExpansionEvaluation
    .supplements_for) that has a concept of the code, matched as the code system compares codes. Whether the version
    also has a concept with the code is the caller's to know: a concept defines its own code.
    """
    space = space_of(version, code)
    if space is None:
        return None
    for use in uses:
        definition = defined_by(use.version, code, version.case_sensitive is not False)
        if definition is not None:
            return ReservedCode(code, version, space, definition, use)
    return ReservedCode(code, version, space)


def defined_by(supplement, code, case_sensitive=True):
    """An extension-codes supplement version's concept of a code, with its names and descriptions, or None; none from
    a supplement of another type. Matched as the merge matches a code (core.sources.supplements.merge): the newest row
    with the code as written, else the newest with it as FHIR spells it, whatever form OCL stores each in"""
    from core.sources.supplements import concepts_of, fhir_spelling, spellings
    if supplement.supplement_type != SUPPLEMENT_TYPE_EXTENSION_CODES:
        return None

    def fold(text):
        return text if case_sensitive else text.lower()
    forms = spellings(code)
    rows = concepts_of(supplement)
    rows = rows.filter(mnemonic__in=forms) if case_sensitive else rows.annotate(folded=Lower('mnemonic')).filter(
        folded__in={form.lower() for form in forms})
    rows = list(rows.prefetch_related('names', 'descriptions').order_by('-id'))
    return next((row for row in rows if fold(row.mnemonic) == fold(code)), None) or next(
        (row for row in rows if fold(fhir_spelling(row.mnemonic)) == fold(fhir_spelling(code))), None)
