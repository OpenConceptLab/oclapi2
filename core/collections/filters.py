"""
A reference's filter entries matched in the database, as an expansion that follows FHIR's rules applies them
(ExpansionEvaluation.fhir_rules; CollectionReference._apply_filters). A text search (`q`) and the search index's other
fields stay on the index.

- Properties: a concept's code (`concept` or `code`), its `display` (Concept.display_name), OCL's keyword fields
  (DATABASE_FIELDS, matched as the search index matches them: case ignored on the lowercased ones, exact on the
  others) and `extras.<key>`, exact: a value's text, a boolean as true or false, a number as written, each item of a
  list, a Coding (an object with a code) by its code.
- Ops: = and in (any of the values), not-in (none of them: a concept without the property is kept), exists (true or
  false), regex (the whole value, on RE2, which runs in linear time; a pattern RE2 can't compile is refused). On a
  concept, also its hierarchy (HIERARCHY_OPS), walked with $cascade: hierarchy only, through retired concepts,
  complete or too costly.
- Codes are matched ignoring case when the source says it isn't case-sensitive.
"""
import json
import re

import re2
from django.conf import settings
from django.db.models import Q, Exists, OuterRef, Subquery, Case, When, Value, IntegerField, F, Func, BooleanField
from django.db.models.functions import Lower
from django.db.models.lookups import In

from core.collections.evaluation import EvaluationTooCostly
from core.common.constants import ALL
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
    'retired': ('retired', False),
    'locale': ((ConceptName, 'locale'), False),  # its names that aren't retired
    'name_types': ((ConceptName, 'type'), False),
    'description_types': ((ConceptDescription, 'type'), False),
}
JSON_NUMBER = re.compile(r'-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?')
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


def regex_error(pattern):
    """Why RE2 can't compile the pattern, or None"""
    try:
        compile_regex(pattern)
    except FilterRegexError as error:
        return str(error) or 'invalid pattern'
    return None


def listed(value):
    return [item.strip() for item in str(value).split(',') if item.strip()]


def value_texts(value):
    """A value's texts as a filter compares them: a string as it is, a boolean as true or false, a number as written,
    each item of a list, a Coding (an object with a code) by its code"""
    if isinstance(value, list):
        return [text for item in value for text in value_texts(item)]
    if isinstance(value, dict):
        return value_texts(value['code']) if isinstance(value.get('code'), str) else []
    if isinstance(value, bool):
        return ['true' if value else 'false']
    if value is None:
        return []
    if isinstance(value, float) and value.is_integer():
        return [str(int(value))]
    return [str(value)]


def json_candidates(text):
    """The JSON values whose text (value_texts) is `text`, a list's items aside"""
    candidates = [text, {'code': text}]
    if text in BOOLEAN_TEXTS:
        candidates.append(text == 'true')
    if JSON_NUMBER.fullmatch(text):
        candidates.append(json.loads(text))
    return candidates


def codes_ignore_case(version):
    """A repo version's codes are matched ignoring case: its source says it isn't case-sensitive (a version that says
    nothing, as its HEAD says)"""
    case_sensitive = getattr(version, 'case_sensitive', None)
    if case_sensitive is None and version is not None and not version.is_head:
        case_sensitive = getattr(getattr(version, 'head', None), 'case_sensitive', None)
    return case_sensitive is False


class EqualsAny(Func):  # pylint: disable=abstract-method
    """value = ANY(array)"""
    output_field = BooleanField()

    def as_sql(self, compiler, connection, **extra_context):  # pylint: disable=arguments-differ
        value_sql, value_params = compiler.compile(self.source_expressions[0])
        array_sql, array_params = compiler.compile(self.source_expressions[1])
        return f'({value_sql} = ANY({array_sql}))', [*value_params, *array_params]


def display_expression():
    """A concept's display, as Concept.display_name picks it: of its names that aren't retired, one in its source's
    default locale, else in a supported locale, else in OCL's default locale, else any; preferred first, then newest"""
    default_locale, supported = OuterRef('parent__default_locale'), EqualsAny(
        F('locale'), OuterRef('parent__supported_locales'))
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
    case-sensitive.
    """

    def __init__(self, prop, op, value, reference, version):  # pylint: disable=too-many-arguments
        self.prop, self.op, self.value = prop, op, value
        self.reference, self.version = reference, version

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
            return queryset.filter(id__in=[
                concept_id for concept_id, texts in self.read_texts(queryset) if any(map(matches, texts))])
        if self.prop == DISPLAY:
            return self.apply_display(queryset)
        return self.apply_match(queryset)

    def apply_display(self, queryset):
        """=, in, not-in or exists on the display. A concept has a display when it has a name that isn't retired, and
        its display is one of the values only if one of those names is: only those concepts' displays are worked out"""
        names = ConceptName.objects.filter(concept_id=OuterRef('id'), retired=False)
        if self.op == OP_EXISTS:
            return queryset.filter(Exists(names)) if self.value == 'true' else queryset.exclude(Exists(names))
        selected = queryset.filter(Exists(names.filter(name__in=self.values))).annotate(
            display=display_expression()).filter(display__in=self.values).values('id')
        return queryset.exclude(id__in=selected) if self.op == OP_NOT_IN else queryset.filter(id__in=selected)

    def apply_match(self, queryset):
        """=, in, not-in or exists on any other property"""
        if self.op == OP_EXISTS:
            criterion = self.exists_criterion()
            return queryset.filter(criterion) if self.value == 'true' else queryset.exclude(criterion)
        criterion = self.match_criterion()
        if self.op != OP_NOT_IN:
            return queryset.filter(criterion)
        if self.prop.startswith(EXTRAS_PREFIX):  # a concept with no extras at all has none of the values
            return queryset.filter(Q(extras__isnull=True) | ~criterion)
        return queryset.exclude(criterion)

    def match_criterion(self):
        """A Q for the concepts with any of the values"""
        values = self.values
        if self.prop in CODE_PROPERTIES:
            return Q(In(Lower('mnemonic'), [code.lower() for code in values])) if self.ignores_case else Q(
                mnemonic__in=values)
        if self.prop.startswith(EXTRAS_PREFIX):
            key = self.prop[len(EXTRAS_PREFIX):]
            criterion = Q(pk__in=[])
            for text in values:
                for candidate in json_candidates(text):
                    criterion |= Q(extras__contains={key: candidate}) | Q(extras__contains={key: [candidate]})
            return criterion
        field, ignore_case = DATABASE_FIELDS[self.prop]
        if self.prop == 'retired':
            wanted = {text == 'true' for text in values if text in BOOLEAN_TEXTS}
            return Q(retired__in=wanted) if wanted else Q(pk__in=[])
        if isinstance(field, tuple):
            model, column = field
            return Q(Exists(model.objects.filter(
                concept_id=OuterRef('id'), retired=False, **{f'{column}__in': values})))
        return Q(In(Lower(field), [text.lower() for text in values])) if ignore_case else Q(**{f'{field}__in': values})

    def exists_criterion(self):
        if self.prop.startswith(EXTRAS_PREFIX):
            key = self.prop[len(EXTRAS_PREFIX):]
            return Q(extras__has_key=key) & ~Q(extras__contains={key: None}) & ~Q(extras__contains={key: ''})
        field, _ = DATABASE_FIELDS[self.prop]
        if self.prop == 'retired':
            return Q(retired__isnull=False)
        if isinstance(field, tuple):
            model, column = field
            return Q(Exists(model.objects.filter(concept_id=OuterRef('id'), retired=False).exclude(
                **{f'{column}__isnull': True}).exclude(**{column: ''})))
        return ~Q(**{field: ''})

    # --- regex ---
    def read_texts(self, queryset):
        """(concept id, its texts for the property), for the queryset's concepts, a page at a time"""
        if self.prop in CODE_PROPERTIES:
            return ((concept_id, [code]) for concept_id, code in self.paged(queryset, 'mnemonic'))
        if self.prop == DISPLAY:
            rows = self.paged(queryset.annotate(display=display_expression()), 'display')
            return ((concept_id, [display]) for concept_id, display in rows if display is not None)
        if self.prop.startswith(EXTRAS_PREFIX):
            key = self.prop[len(EXTRAS_PREFIX):]
            rows = self.paged(queryset.filter(extras__has_key=key), 'extras')
            return ((concept_id, value_texts(extras.get(key))) for concept_id, extras in rows)
        field, _ = DATABASE_FIELDS[self.prop]
        if isinstance(field, tuple):
            return self.related_texts(queryset, *field)
        return ((concept_id, value_texts(value)) for concept_id, value in self.paged(queryset, field))

    def related_texts(self, queryset, model, column):
        for rows in self.pages(queryset.values_list('id', 'id')):
            texts = {}
            for concept_id, text in model.objects.filter(
                    concept_id__in=[concept_id for concept_id, _ in rows], retired=False, **{
                        f'{column}__isnull': False}).values_list('concept_id', column):
                texts.setdefault(concept_id, []).append(text)
            yield from texts.items()

    def paged(self, queryset, field):
        for rows in self.pages(queryset.values_list('id', field)):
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
        if self.op in ('descendent-of', 'child-of', 'descendent-leaf'):
            walked.discard(root.id)
        if self.op == 'descendent-leaf' and walked:  # every child of a descendant is a descendant too
            walked -= set(Concept.get_level_hierarchy_queryset(
                list(Concept.objects.filter(id__in=walked)), 'parent_concepts', self.version,
                {'expansion_set': self.version.expansion} if self.version.is_collection else {'sources': self.version}
            ).values_list('id', flat=True))
        # matched by concept: the reference's own rows of them (a transform reads HEAD's latest versions)
        concepts = set(Concept.objects.filter(id__in=walked).values_list('versioned_object_id', flat=True))
        if self.op == 'is-not-a':
            return queryset.exclude(versioned_object_id__in=concepts)
        return queryset.filter(versioned_object_id__in=concepts)

    def find_root(self):
        """The version's concept with the filter's code: the newest row, one with the code's own case first"""
        if self.version.is_collection:
            expansion = self.version.expansion
            if not expansion:
                return None
            concepts = expansion.concepts.filter(is_active=True)
        else:
            concepts = self.version.concepts.filter(is_active=True)
            if self.version.is_head:
                concepts = concepts.filter(id=F('versioned_object_id'))
        root = concepts.filter(mnemonic=self.value).order_by('-id').first()
        if root or not self.ignores_case:
            return root
        return concepts.filter(mnemonic__iexact=self.value).order_by('-id').first()

    def walk(self, root):
        """The ids of the concepts the walk from the root reaches, the root's own included. Evaluated in the
        background, a walk has no limit; otherwise one past REFERENCE_HIERARCHY_FILTER_LIMIT concepts is too costly"""
        limit = None if getattr(self.reference, '_async', False) else settings.REFERENCE_HIERARCHY_FILTER_LIMIT
        result = root.cascade(
            repo_version=self.version, source_mappings=False, source_to_concepts=True, cascade_mappings=False,
            cascade_hierarchy=True, include_retired=True, reverse=self.op == 'generalizes',
            cascade_levels=1 if self.op == 'child-of' else ALL,
            max_results=None if limit is None else limit + 1, max_results_strict=limit is not None)
        if result['truncated']:
            raise EvaluationTooCostly(
                f"The filter '{self.prop} {self.op} {self.value}' selects more than {limit} concepts.")
        return set(result['concepts'].values_list('id', flat=True))
