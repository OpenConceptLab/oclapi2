"""
A reference's filter entries matched in the database, as an expansion that follows FHIR's rules applies them
(ExpansionEvaluation.fhir_rules; CollectionReference._apply_filters). A text search (`q`) and the search index's other
fields stay on the index.

- Properties: a concept's code (`concept` or `code`), its `display` (Concept.display_name), OCL's keyword fields
  (DATABASE_FIELDS, matched as the search index matches them: case ignored on the lowercased ones, exact on the
  others), `extras.<key>`, and a property its source declares (Source.properties), read as Concept.properties reads
  it: its extras value, else, for a class or datatype property, the concept's own. Exact: a value's text, a boolean
  as true or false, a number as JSON writes it, each item of a list, a Coding (an object with a code) by its code, and
  an object with a value by its value.
- Ops: = and in (any of the values), not-in (none of them: a concept without the property is kept), exists (true or
  false), regex (the whole value, on RE2, which runs in linear time; a pattern RE2 can't compile is refused). On a
  concept, also its hierarchy (HIERARCHY_OPS), walked with $cascade: hierarchy only, through retired concepts,
  complete or too costly: at request time, a walk past REFERENCE_HIERARCHY_FILTER_LIMIT concepts raises
  EvaluationTooCostly.
- Codes are matched ignoring case when the source says it isn't case-sensitive. Every op on codes compares a code as
  FHIR spells it: OCL stores one with reserved characters percent-encoded (ICD-11's ND53.Y&XK70 as ND53.Y%26XK70).
"""
import json
import re
from urllib.parse import quote

import re2
from django.conf import settings
from django.db.models import Q, Exists, OuterRef, Subquery, Case, When, Value, IntegerField, F, Func, BooleanField, \
    CharField, JSONField
from django.db.models.functions import Lower, Coalesce
from django.db.models.lookups import In, Exact

from core.collections.evaluation import EvaluationTooCostly
from core.common.constants import ALL
from core.common.utils import fhir_spelling
from core.concepts.models import Concept, ConceptName, ConceptDescription

OP_EQUAL = '='
OP_IN = 'in'
OP_NOT_IN = 'not-in'
OP_EXISTS = 'exists'
OP_REGEX = 'regex'
HIERARCHY_OPS = ('is-a', 'descendent-of', 'child-of', 'is-not-a', 'generalizes', 'descendent-leaf')
CODE_PROPERTIES = ('concept', 'code')
CODE_OPS = (OP_EQUAL, OP_IN, OP_NOT_IN, OP_REGEX, *HIERARCHY_OPS)
PROPERTY_OPS = (OP_EQUAL, OP_IN, OP_NOT_IN, OP_EXISTS, OP_REGEX)
DISPLAY = 'display'
EXTRAS_PREFIX = 'extras.'
BOOLEAN_TEXTS = ('true', 'false')

# OCL's keyword fields matched in the database: (where the value is, whether case is ignored), as the search index
# has them (concept_class and datatype are lowercased there; retired is a boolean, true or false)
DATABASE_FIELDS = {
    'concept_class': ('concept_class', True),
    'datatype': ('datatype', True),
    'id_lowercase': ('mnemonic', True),
    'retired': ('retired', False),
    'is_latest_version': ('is_latest_version', False),
    'updated_by': ('updated_by__username', False),
    'locale': ((ConceptName, 'locale'), False),  # its names that aren't retired
    'name_types': ((ConceptName, 'type'), False),
    'description_types': ((ConceptDescription, 'type'), False),
}
BOOLEAN_FIELDS = ('retired', 'is_latest_version')  # true or false, as the index has a boolean
# a declared property with no extras value of its own reads the concept's, as Concept.properties does
DECLARED_FALLBACK_FIELDS = {
    'concept_class': 'concept_class', 'class': 'concept_class', 'conceptclass': 'concept_class', 'datatype': 'datatype'}
PERCENT_ESCAPE = re.compile(r'%[0-9A-F]{2}')
JSON_NUMBER = re.compile(r'-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?')
PAGE_SIZE = 5000


class FilterRegexError(ValueError):
    """A pattern RE2 can't compile"""


def compile_regex(pattern):
    """A pattern compiled by RE2 (match a whole value with .fullmatch)"""
    try:
        return re2.compile(pattern)
    except re2.error as error:
        detail = error.args[0] if error.args else error
        raise FilterRegexError(detail.decode() if isinstance(detail, bytes) else str(detail)) from error


def stored_forms(code, ignore_case=False):
    """The forms OCL stores a code in that FHIR spells as `code` (fhir_spelling): percent-encoded as OCL encodes
    reserved characters (as core.fhir.ops.concepts.stored_codes), its escapes in upper or lower case (an import keeps
    a code it's given encoded as it is), and as it is, unless it reads as percent-encoded (stored ND53.Y%26XK70 is
    FHIR's ND53.Y&XK70, not ND53.Y%26XK70). `ignore_case`: of the code in lower and upper case too, as a character
    outside ASCII has another escape in each"""
    forms = []
    for spelling in dict.fromkeys([code, code.lower(), code.upper()] if ignore_case else [code]):
        for encoded in (quote(spelling, safe=''), quote(spelling)):
            forms += [encoded, PERCENT_ESCAPE.sub(lambda escape: escape.group().lower(), encoded)]
        if fhir_spelling(spelling) == spelling:
            forms.insert(0, spelling)
    return list(dict.fromkeys(forms))


def listed(value):
    return [item.strip() for item in str(value).split(',') if item.strip()]


def declared_properties(version):
    """The codes of the properties a repo version's source declares (its own, else its HEAD's)"""
    if version is None:
        return set()
    properties = getattr(version, 'properties', None)
    if not properties and not version.is_head:
        properties = getattr(getattr(version, 'head', None), 'properties', None)
    return {prop['code'] for prop in properties or [] if isinstance(prop, dict) and prop.get('code')}


def value_texts(value, wrapped=False):
    """
    An extras value's texts, the one definition every filter op compares: an object with a value, by that value (as
    Concept.properties reads a property), whose texts are those of a list of items or an item; an item is a string as
    it is, a boolean as true or false, a number as JSON writes it, or a Coding (an object with a code but no value) by
    its code. Anything else has none: null, a nested list, a value wrapped twice.
    """
    if isinstance(value, dict) and 'value' in value and not wrapped:
        return value_texts(value['value'], wrapped=True)
    items = value if isinstance(value, list) else [value]
    return [text for item in items if (text := item_text(item)) is not None]


def item_text(item):
    if isinstance(item, dict):
        code = item.get('code')
        return code if isinstance(code, str) and 'value' not in item else None
    if item is None or isinstance(item, list):
        return None
    if isinstance(item, bool):
        return 'true' if item else 'false'
    return str(int(item)) if isinstance(item, float) and item.is_integer() else str(item)


def is_property(prop):
    """A property of OCL's own filters compare values of: the display, a keyword field, or extras.<key>"""
    return prop == DISPLAY or prop in DATABASE_FIELDS or (
        prop.startswith(EXTRAS_PREFIX) and len(prop) > len(EXTRAS_PREFIX))


def json_candidates(text):
    """
    (exact, coded): JSON an extras value contains whenever one of its texts (value_texts) is `text`, so a containment
    search on them finds every such value. One that contains an exact form has the text. One that contains only a
    coded form (a Coding with the text as its code) has it unless that Coding also has a value, which value_texts reads
    instead.
    """
    items = [text]
    if text in BOOLEAN_TEXTS:
        items.append(text == 'true')
    if JSON_NUMBER.fullmatch(text):
        try:
            number = json.loads(text)
        except ValueError:  # past Python's digit limit for an int
            number = None
        if number is not None and value_texts(number) == [text]:  # as JSON writes it: 2, not 2e0, 2.0 or 1e309
            items.append(number)

    def forms(item):  # as it is, in a list, wrapped in an object with a value
        return [item, [item], {'value': item}, {'value': [item]}]
    return [form for item in items for form in forms(item)], forms({'code': text})


def codes_ignore_case(version):
    """A repo version's codes are matched ignoring case: its source says it isn't case-sensitive (a version that says
    nothing, as its HEAD says)"""
    case_sensitive = getattr(version, 'case_sensitive', None)
    if case_sensitive is None and version is not None and not version.is_head:
        case_sensitive = getattr(getattr(version, 'head', None), 'case_sensitive', None)
    return case_sensitive is False


def display_expression():
    """A concept's display, as Concept.display_name picks it: of its names that aren't retired, one in its source's
    default locale, else in a supported locale, else in OCL's default locale, else any; preferred first, then newest"""
    default_locale = OuterRef('parent__default_locale')
    supported = Func(  # locale = ANY(supported_locales)
        F('locale'), OuterRef('parent__supported_locales'), arg_joiner=' = ANY(', template='(%(expressions)s))',
        output_field=BooleanField())
    rank = Case(
        When(locale=default_locale, locale_preferred=True, then=Value(1)),
        When(locale=default_locale, then=Value(2)),
        When(supported, locale_preferred=True, then=Value(3)),
        When(supported, then=Value(4)),
        When(locale=settings.DEFAULT_LOCALE, locale_preferred=True, then=Value(5)),
        When(locale=settings.DEFAULT_LOCALE, then=Value(6)),
        When(locale_preferred=True, then=Value(7)),
        default=Value(8), output_field=IntegerField())
    names = ConceptName.objects.filter(concept_id=OuterRef('id'), retired=False)
    return Subquery(names.annotate(rank=rank).order_by('rank', '-created_at').values('name')[:1])


class DatabaseFilter:
    """
    One filter entry on concepts. apply(queryset) narrows the queryset to the concepts it selects. `version` is the
    repo version the reference is evaluated in: hierarchy filters walk it, and its source says whether codes are
    case-sensitive. `declared`: the property is one the source declares, read as Concept.properties reads it, even
    when OCL has a field of that name. `also`: a Q for concepts that =, in, exists true or regex on an extras value
    selects as well, tested with the entry on each row: as an alternative to a subquery, PostgreSQL would read every
    concept for it. Only an entry on an extras value takes one.
    """

    # pylint: disable-next=too-many-arguments
    def __init__(self, prop, op, value, reference, version, declared=False, also=None):
        self.prop, self.op, self.value = prop, op, value
        self.also = Q(pk__in=[]) if also is None else also
        self.reference, self.version = reference, version
        # extras.<key>, or a property the source declares: the extras key it's read from, and a field to fall back on
        self.extras_key = self.fallback_field = None
        if prop.startswith(EXTRAS_PREFIX):
            self.extras_key = prop[len(EXTRAS_PREFIX):]
        elif declared:
            self.extras_key, self.fallback_field = prop, DECLARED_FALLBACK_FIELDS.get(prop.lower())
        assert also is None or self.extras_key is not None, f'{prop} is not an extras value: `also` would be ignored'

    @property
    def values(self):
        return listed(self.value) if self.op in (OP_IN, OP_NOT_IN) else [self.value]

    @property
    def ignores_case(self):
        return codes_ignore_case(self.version)

    def apply(self, queryset):
        if self.op in HIERARCHY_OPS:
            return self.apply_hierarchy(queryset)
        if self.op == OP_REGEX:
            matches = compile_regex(self.value).fullmatch
            return queryset.filter(Q(id__in=[
                concept_id for concept_id, texts in self.read_texts(queryset) if any(map(matches, texts))]) | self.also)
        if self.prop == DISPLAY and self.extras_key is None:
            return self.apply_display(queryset)
        return self.apply_match(queryset)

    def apply_display(self, queryset):
        """=, in, not-in or exists on the display. A concept has a display when it has a name that isn't retired, and
        its display is one of the values only if one of those names is: only those concepts' displays are worked out"""
        names = ConceptName.objects.filter(concept_id=OuterRef('id'), retired=False)
        if self.op == OP_EXISTS:
            return queryset.filter(Exists(names)) if self.value == 'true' else queryset.exclude(Exists(names))
        selected = Q(Exists(names.filter(name__in=self.values))) & Q(In(display_expression(), self.values))
        return queryset.exclude(selected) if self.op == OP_NOT_IN else queryset.filter(selected)

    def apply_match(self, queryset):
        """=, in, not-in or exists on any other property"""
        if self.extras_key is not None:
            return self.apply_extras(queryset)
        if self.op == OP_EXISTS:
            criterion = self.exists_criterion()
            return queryset.filter(criterion) if self.value == 'true' else queryset.exclude(criterion)
        criterion = self.match_criterion()
        return queryset.exclude(criterion) if self.op == OP_NOT_IN else queryset.filter(criterion)

    def apply_extras(self, queryset):
        """
        An op on an extras value, by value_texts: the concepts with a value under the key whose texts meet it, in the
        database. For = and in, a containment search (which the database can index) finds them (json_candidates); for
        exists, a value's JSON type does: a string that isn't empty, a number or a boolean. Only the values that
        search can't settle are read and checked by value_texts (an object or a list for exists, a Coding for = and
        in), and only those that fail are listed, to leave out. A concept with none under the key has no value: not-in
        and exists false keep it. A declared class or datatype property with no extras value has the concept's own,
        compared as the index compares it (ignoring case).
        """
        key = self.extras_key
        selected, unsettled, meets = self.extras_criteria()
        failed = [concept_id for concept_id, extras in self.paged(queryset.filter(unsettled), 'extras') if not meets(
            value_texts(extras[key]))]
        if failed:
            selected &= ~Q(id__in=failed)
        no_key = Q(extras__isnull=True) | ~self.key_criterion()
        if self.fallback_field and self.op == OP_EXISTS:
            own = ~Q(**{self.fallback_field: ''})
        elif self.fallback_field:
            own = Q(In(Lower(self.fallback_field), [text.lower() for text in self.values]))
        else:
            own = Q(pk__in=[])  # no value of its own
        if self.op == OP_NOT_IN or (self.op == OP_EXISTS and self.value == 'false'):
            return queryset.filter((~no_key & ~selected) | (no_key & ~own))
        return queryset.filter(selected | (no_key & own) | self.also)

    def key_criterion(self):
        """A Q for the concepts whose extras, an object, have the key (in Postgres a list's strings have it too)"""
        return Q(extras__has_key=self.extras_key) & Q(Exact(
            Func(F('extras'), function='jsonb_typeof', output_field=CharField()), 'object'))

    def extras_criteria(self):
        """(a Q for the concepts the database finds with a value under the key that meets the op, a Q for those of them
        it can't settle, what their texts must meet) for apply_extras. Plain conditions, not subqueries of the
        queryset, so each filter adds its own and nothing more"""
        key = self.extras_key
        has_key = self.key_criterion()
        if self.op == OP_EXISTS:  # a text that isn't empty
            # the key as text whatever it looks like: a key transform reads a numeric one as a list index; 'null' when
            # there's none to read, so no condition on it is unknown
            value_type = Coalesce(Func(Func(
                F('extras'), Value(key, output_field=CharField()), function='jsonb_extract_path',
                output_field=JSONField()), function='jsonb_typeof', output_field=CharField()), Value('null'))
            text = Func(F('extras'), Value(key, output_field=CharField()), function='jsonb_extract_path_text',
                        output_field=CharField())
            found = has_key & ~Q(Exact(value_type, 'null')) & ~(Q(Exact(value_type, 'string')) & Q(Exact(text, '')))
            return found, has_key & Q(In(value_type, ['array', 'object'])), any
        exact, coded = Q(pk__in=[]), Q(pk__in=[])
        for text in self.values:
            exact_forms, coded_forms = json_candidates(text)
            for form in exact_forms:
                exact |= Q(extras__contains={key: form})
            for form in coded_forms:
                coded |= Q(extras__contains={key: form})
        return has_key & (exact | coded), has_key & coded & ~exact, set(self.values).intersection

    def match_criterion(self):
        """A Q for the concepts with any of the values"""
        values = self.values
        if self.prop in CODE_PROPERTIES:  # as FHIR spells it, as a regex reads it
            forms = [form for code in values for form in stored_forms(code, self.ignores_case)]
            return Q(In(Lower('mnemonic'), [form.lower() for form in forms])) if self.ignores_case else Q(
                mnemonic__in=forms)
        field, ignore_case = DATABASE_FIELDS[self.prop]
        if self.prop in BOOLEAN_FIELDS:
            wanted = {text == 'true' for text in values if text in BOOLEAN_TEXTS}
            return Q(**{f'{field}__in': wanted}) if wanted else Q(pk__in=[])
        if isinstance(field, tuple):
            model, column = field
            return Q(Exists(model.objects.filter(
                concept_id=OuterRef('id'), retired=False, **{f'{column}__in': values})))
        return Q(In(Lower(field), [text.lower() for text in values])) if ignore_case else Q(**{f'{field}__in': values})

    def exists_criterion(self):
        field, _ = DATABASE_FIELDS[self.prop]
        if self.prop in BOOLEAN_FIELDS:
            return Q(**{f'{field}__isnull': False})
        if isinstance(field, tuple):
            model, column = field
            return Q(Exists(model.objects.filter(concept_id=OuterRef('id'), retired=False).exclude(
                **{f'{column}__isnull': True}).exclude(**{column: ''})))
        return ~Q(**{field: ''})

    # --- regex ---
    def read_texts(self, queryset):
        """(concept id, its texts for the property), for the queryset's concepts, a page at a time"""
        if self.extras_key is not None:
            return self.extras_texts(queryset)
        if self.prop in CODE_PROPERTIES:
            return ((concept_id, [fhir_spelling(code)]) for concept_id, code in self.paged(queryset, 'mnemonic'))
        if self.prop == DISPLAY:
            rows = self.paged(queryset.annotate(display=display_expression()), 'display')
            return ((concept_id, [display]) for concept_id, display in rows if display is not None)
        field, _ = DATABASE_FIELDS[self.prop]
        if isinstance(field, tuple):
            return self.related_texts(queryset, *field)
        return ((concept_id, value_texts(value)) for concept_id, value in self.paged(queryset, field))

    def extras_texts(self, queryset):
        key, fallback = self.extras_key, self.fallback_field
        if not fallback:
            rows = self.paged(queryset.filter(extras__has_key=key), 'extras')
            return ((concept_id, value_texts(extras.get(key))) for concept_id, extras in rows)
        return (
            (concept_id, value_texts(extras[key]) if key in (extras or {}) else value_texts(own))
            for concept_id, extras, own in self.paged(queryset, 'extras', fallback))

    def related_texts(self, queryset, model, column):
        for rows in self.pages(queryset.values_list('id', 'id')):
            texts = {}
            for concept_id, text in model.objects.filter(
                    concept_id__in=[concept_id for concept_id, _ in rows], retired=False, **{
                        f'{column}__isnull': False}).values_list('concept_id', column):
                texts.setdefault(concept_id, []).append(text)
            yield from texts.items()

    def paged(self, queryset, *fields):
        for rows in self.pages(queryset.values_list('id', *fields)):
            yield from rows

    def pages(self, rows):
        """(id, value) rows in id order, a page at a time, each read within the evaluation's deadline"""
        last = None
        while True:
            self.reference.evaluation.check_deadline()
            page = list((rows if last is None else rows.filter(id__gt=last)).order_by('id')[:PAGE_SIZE])
            if not page:
                return
            yield page
            last = page[-1][0]

    # --- hierarchy ---
    def apply_hierarchy(self, queryset):
        """is-a: the concept and its descendants; descendent-of: its descendants; child-of: its children;
        descendent-leaf: its descendants with no children; generalizes: the concept and its ancestors; is-not-a: all
        but the concept and its descendants. A code the version doesn't hold selects nothing (is-not-a: everything)."""
        root = self.find_root()
        if root is None:
            return queryset if self.op == 'is-not-a' else queryset.none()
        walked = self.walk(root)
        if self.op == 'descendent-leaf':  # a descendant's children are walked too, or are the root, in a cycle
            walked = walked.exclude(id__in=Concept.get_level_hierarchy_queryset(
                list(walked), 'parent_concepts', self.version,
                {'expansion_set': self.version.expansion} if self.version.is_collection else {'sources': self.version}
            ).values('id'))
        if self.op in ('descendent-of', 'child-of', 'descendent-leaf'):
            walked = walked.exclude(id=root.id)
        # matched by concept: the reference's own rows of them (a transform reads HEAD's latest versions)
        concepts = walked.filter(versioned_object_id__isnull=False).values('versioned_object_id')
        if self.op == 'is-not-a':
            return queryset.exclude(versioned_object_id__in=concepts)
        return queryset.filter(versioned_object_id__in=concepts)

    def find_root(self):
        """The version's concept with the filter's code, as FHIR spells it: the newest row, one with the code's own case
        first"""
        if self.version.is_collection:
            expansion = self.version.expansion
            if not expansion:
                return None
            concepts = expansion.concepts.filter(is_active=True)
        else:
            concepts = self.version.concepts.filter(is_active=True)
            if self.version.is_head:
                concepts = concepts.filter(id=F('versioned_object_id'))
        root = concepts.filter(mnemonic__in=stored_forms(self.value)).order_by('-id').first()  # as a regex reads it
        if root or not self.ignores_case:
            return root
        return concepts.filter(In(Lower('mnemonic'), [
            form.lower() for form in stored_forms(self.value, ignore_case=True)])).order_by('-id').first()

    def walk(self, root):
        """The concepts the walk from the root reaches, the root's own included, as $cascade answers them. At request
        time, one past REFERENCE_HIERARCHY_FILTER_LIMIT concepts is too costly; otherwise (a build or an add) a walk is
        whole"""
        limit = settings.REFERENCE_HIERARCHY_FILTER_LIMIT if self.reference.evaluation.is_request_time else None
        result = root.cascade(
            repo_version=self.version, source_mappings=False, source_to_concepts=True, cascade_mappings=False,
            cascade_hierarchy=True, include_retired=True, reverse=self.op == 'generalizes',
            cascade_levels=1 if self.op == 'child-of' else ALL,
            max_results=None if limit is None else limit + 1, max_results_strict=limit is not None)
        if result['truncated']:
            raise EvaluationTooCostly(
                f"The filter '{self.prop} {self.op} {self.value}' selects more than {limit} concepts.")
        return result['concepts']
