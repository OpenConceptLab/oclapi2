"""
Carried terminology resources loaded as OCL objects, inside a workspace's transaction, which is always rolled back
(core.fhir.workspace). Everything is written with bulk_create, so no model save() runs: no checksums, counts, events,
search index writes or tasks.

- A CodeSystem canonical becomes a Source: a HEAD, and one released source version per carried version, created in
  the version order of its versionAlgorithm (core.common.versions.order_key), so that OCL's own default, the latest
  release by creation, is the newest carried version, as the version rules have it. A carried CodeSystem with no
  version is a source version with a workspace label, not released: a version named, or a wildcard, never matches it,
  and it's the default only when no named version is carried (Workspace.version_of).
- Its reserved code spaces (codesystem-reservedCodeSpace: a pattern, and a default display) on each version
  (Source.reserved_code_spaces).
- Its concepts: each code a concept (its HEAD row, then one row in each version that has it, linked to that version
  only), its display a preferred name and its designations other names (use as the name type, an inactive one
  retired), its definition a description; its properties in extras, read as the HL7 Terminology Ecosystem IG reads
  them (CodeSystemReading); inactive codes retired; nesting, and the parent and child properties, as parent links
  between the version's own rows (several parents allowed).
- A CodeSystem supplement becomes a supplement Source the same way, found only by what it supplements, never as a code
  system (core.sources.supplements): its concepts hold what they say and no more (no concept class, datatype or status
  worked out), a concept may have no name, and a name with no language, in a supplement that gives none, has none
  (ANY_LANGUAGE): valid in any language.
- A ValueSet canonical becomes a Collection: a HEAD, and one version per carried version, created in version order.
  Its compose becomes references through OCL's own parser, without a transform: an include that names no version stays
  unversioned, so the expansion's version rules apply; excludes are references with include false. A contained value
  set an include or exclude names by #id is loaded as its own collection under a workspace-only canonical, so it's
  found only from its container (siblings included). The supplements it declares (valueset-supplement) are its
  declared_supplements, and its compose.inactive its include_retired: its own rule on inactive codes wherever it's
  evaluated, imports included, which leaves the request's activeOnly as given.
- The carried resource stays beside each loaded version (Workspace.carried_resource): what OCL's model doesn't hold
  (a listed code's display and designations, a designation's use system, extensions) is read from it.
- Everything is owned by an organization of the workspace's own and is private, created by the super admin: only the
  workspace's own lookups reach it, never the stored content the request's resolver serves, while the evaluation,
  whose references the super admin creates, reads it.
"""
import uuid
from collections import Counter
import itertools
from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.db import connection
from django.utils import timezone

from core.code_systems.constants import SUPPLEMENT_TYPE_EXTENSION, SUPPLEMENT_GLOBAL_EXTENSION
from core.collections.models import Collection, CollectionReference
from core.common.utils import version_order_key
from core.collections.parsers import CollectionReferenceParser
from core.common.constants import ACCESS_TYPE_NONE, HEAD
from core.concepts.constants import ANY_LANGUAGE
from core.concepts.models import Concept, ConceptName, ConceptDescription, HierarchicalConcepts
from core.fhir.resolve import as_stored
from core.orgs.models import Organization
from core.sources.constants import CONTENT_TYPE_SUPPLEMENT
from core.sources.models import Source
from core.value_sets.constants import VALUESET_SUPPLEMENT_EXTENSION

STANDARD = 'http://hl7.org/fhir/concept-properties#'
STANDARDS_STATUS = 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status'
RESERVED_CODE_SPACE = 'http://hl7.org/fhir/StructureDefinition/codesystem-reservedCodeSpace'
INACTIVE = frozenset(('inactive', 'retired', 'withdrawn'))
DERIVED = ('inactive', 'status')  # standard properties every concept has a value of, worked out (CodeSystemReading)
CONTAINED_PREFIX = 'urn:ocl:workspace:contained:'
# a carried version with no version, or one named HEAD (OCL's own label), is stored under a workspace label
VERSIONLESS = '~none'
MAX_STORED = 255  # the most characters of a code or version OCL stores
MAX_SUPPLEMENT_TYPE = 50  # the most characters of a supplement's type OCL stores
MAX_HIERARCHY_MEANING = 50  # the most characters of a hierarchyMeaning OCL stores
MAX_CANONICAL = 200  # the most characters of a canonical URL OCL stores
MAX_SUPPLEMENTS = 300  # the most characters of the canonical (and |version) a supplement source names
CHECK_EVERY = 200  # concepts read between deadline checks


class WorkspaceUnsupported(Exception):
    """What a carried resource asks can't be evaluated in a workspace: a filter on carried content that only the
    search index would match (a text search, or an index field the code system doesn't declare), as the index never
    holds what a workspace loads; or a code or version longer than OCL stores."""


FILTER_KEYS = ('property', 'op', 'value')  # what an include's filter is, as OCL's references hold it


def fits(text, what, most=MAX_STORED):
    """`text`, which OCL stores in at most `most` characters; longer is WorkspaceUnsupported"""
    if text is not None and len(text) > most:
        raise WorkspaceUnsupported(f'The {what} {text[:40]}... is longer than {most} characters.')
    return text


def value_of(item):
    """A property's value[x], as given."""
    return next((value for key, value in item.items() if key.startswith('value')), None)


def value_text(value):
    """A property value as the IG compares it: a Coding by its code, a boolean as true or false, else as text."""
    if isinstance(value, dict):
        return value.get('code')
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return None if value is None else str(value)


def stored_canonical(entry):
    """A canonical|version as a reference holds it: its version in the form that decodes to what's given"""
    if not isinstance(entry, str):
        return entry
    url, separator, version = entry.partition('|')
    return f'{url}|{fits(as_stored(version), "version")}' if separator and version else entry


def reserved_code_spaces(data):
    """A CodeSystem's reserved code spaces as a source keeps them (core.sources.reserved_codes): one {pattern, display}
    each codesystem-reservedCodeSpace extension with a reservedCodeSpace string, its default-display string or ''."""
    spaces = []
    for extension in data.get('extension') or []:
        if not isinstance(extension, dict) or extension.get('url') != RESERVED_CODE_SPACE:
            continue
        nested = extension.get('extension') if isinstance(extension.get('extension'), list) else []
        parts = {part['url']: part.get('valueString') for part in nested
                 if isinstance(part, dict) and isinstance(part.get('url'), str)}
        pattern, display = parts.get('reservedCodeSpace'), parts.get('default-display')
        if isinstance(pattern, str) and pattern:
            spaces.append({'pattern': pattern, 'display': display if isinstance(display, str) else ''})
    return spaces


def extension_value(resource, url, key):
    """The first value (its `key`, valueCode say) of a resource's extension `url`, as given; None without one"""
    extensions = resource.get('extension') if isinstance(resource.get('extension'), list) else []
    return next((item.get(key) for item in extensions if isinstance(item, dict) and item.get('url') == url), None)


def declared_supplements(resource):
    """The supplements a carried ValueSet declares (valueset-supplement), as given"""
    extensions = resource.get('extension') if isinstance(resource.get('extension'), list) else []
    return [item['valueCanonical'] for item in extensions if isinstance(item, dict) and item.get(
        'url') == VALUESET_SUPPLEMENT_EXTENSION and isinstance(item.get('valueCanonical'), str)]


def include_retired(resource):
    """A carried ValueSet's own rule on inactive codes (compose.inactive) as OCL keeps it (Collection.include_retired):
    false leaves them out wherever it's evaluated, whatever the request's activeOnly; None when it gives none"""
    compose = resource.get('compose') if isinstance(resource.get('compose'), dict) else {}
    return compose.get('inactive') if isinstance(compose.get('inactive'), bool) else None


def storage_label(version):
    """The source or collection version label a carried version is stored under."""
    return version if version and version != HEAD and not version.startswith('~') else VERSIONLESS + (
        f':{version}' if version else '')


class CodeSystemReading:
    """
    A carried CodeSystem as OCL stores a code system: its concepts by code (the first definition of a code counts),
    their parents, and the values the IG gives them.

    - A standard concept property (http://hl7.org/fhir/concept-properties) is the one declared with its standard uri,
      whatever its code; an undeclared code is taken as the standard property of that code; one declared with another
      uri is the code system's own.
    - A concept's status: the status property; else inactive when the inactive property is true; else its
      standards-status extension. Inactive, retired and withdrawn are inactive (retired in OCL); deprecated isn't.
    - Its extras: each property's values under its code (a list for several), also under the standard code when it's
      declared under another; inactive (true or false) and status (when it has one) as worked out above, under every
      code that stands for them. Each such code is declared on the source (declared()), so a filter reads it.
    """

    def __init__(self, data, check_deadline=lambda: None, derive=True):
        self.data, self.check_deadline = data, check_deadline
        # whether its concepts' extras hold the status worked out; a supplement's hold only their own
        self.derive = derive
        properties = data.get('property') or []
        self.declared = {item['code']: item for item in properties if isinstance(item.get('code'), str)}
        self.concepts, self.parents, self.standard_codes, self.extras_of = {}, {}, {}, {}
        self.read(data.get('concept') or [], None)
        self.link_by_properties()

    def every(self, items):
        """The items, the deadline checked every CHECK_EVERY of them"""
        for index, item in enumerate(items):
            if index % CHECK_EVERY == 0:
                self.check_deadline()
            yield item

    def read(self, concepts, parent):
        for item in self.every(concepts):
            code = item.get('code')
            if not isinstance(code, str) or not code:
                continue
            self.concepts.setdefault(code, item)
            if parent:
                self.link(parent, code)
            self.read(item.get('concept') or [], code)

    def link(self, parent, child):
        if parent != child and parent not in self.parents.setdefault(child, []):
            self.parents[child].append(parent)

    def link_by_properties(self):
        for code, item in self.every(list(self.concepts.items())):
            for value in self.values(item, 'parent'):
                if value_text(value) in self.concepts:
                    self.link(value_text(value), code)
            for value in self.values(item, 'child'):
                if value_text(value) in self.concepts:
                    self.link(code, value_text(value))

    def meaning(self, code):
        """The standard property a property code stands for; None when it's the code system's own."""
        declared = self.declared.get(code)
        if declared is None or not declared.get('uri'):
            return code
        uri = declared['uri']
        return uri[len(STANDARD):] if uri.startswith(STANDARD) else None

    def codes_for(self, standard):
        """The codes standing for a standard property: those declared with its uri, and its own code unless that's
        declared as something else."""
        if standard not in self.standard_codes:
            found = [code for code in self.declared if self.meaning(code) == standard]
            self.standard_codes[standard] = found if standard in self.declared else [*found, standard]
        return self.standard_codes[standard]

    def values(self, item, standard):
        codes = self.codes_for(standard)
        return [value_of(prop) for prop in item.get('property') or [] if prop.get('code') in codes]

    def status(self, item):
        status = next((value_text(value) for value in self.values(item, 'status') if value_text(value)), None)
        if status:
            return status
        if any(value_text(value) == 'true' for value in self.values(item, 'inactive')):
            return 'inactive'
        return next((extension.get('valueCode') for extension in item.get('extension') or []
                     if extension.get('url') == STANDARDS_STATUS), None)

    def is_inactive(self, item):
        return self.status(item) in INACTIVE

    def extras(self, item):
        if id(item) not in self.extras_of:
            self.extras_of[id(item)] = self.read_extras(item)
        return self.extras_of[id(item)]

    def read_extras(self, item):
        extras = {}

        def add(code, value):
            extras.setdefault(code, []).append(value)
        for prop in item.get('property') or []:
            code, value = prop.get('code'), value_of(prop)
            if not isinstance(code, str) or value is None:
                continue
            add(code, value)
            standard = self.meaning(code)
            if standard and standard != code and standard not in self.declared:
                add(standard, value)
        extras = {code: values[0] if len(values) == 1 else values for code, values in extras.items()}
        if not self.derive:
            return extras
        status = self.status(item)
        for standard in DERIVED:
            value = status in INACTIVE if standard == 'inactive' else status
            for code in self.codes_for(standard):
                if value is None:
                    extras.pop(code, None)
                else:
                    extras[code] = value
        return extras

    def declared_properties(self):
        """The source's properties: those the code system declares, then every other code its concepts' extras hold,
        so a filter reads each as a property the source declares."""
        extras_keys = set().union(*(self.extras(item) for item in self.every(self.concepts.values())))
        declared = [dict(item) for item in self.data.get('property') or [] if isinstance(item.get('code'), str)]
        known = {item['code'] for item in declared}
        return declared + [{'code': code} for code in sorted(extras_keys - known)]

    def own_column(self, item, code):
        """A concept's concept class or datatype, as a FHIR CodeSystem write stores it; '' when it gives none, and
        always in a supplement, whose concepts have the code system's own."""
        if not self.derive:
            return ''
        return next((value_text(value_of(prop)) for prop in item.get('property') or []
                     if prop.get('code') == code and value_text(value_of(prop))), '')


class Loader:
    """Writes carried resources as OCL objects for one workspace: its owner, and what it loads, counted by table."""

    def __init__(self, user, check_deadline=lambda: None):
        self.user = user
        self.check_deadline = check_deadline
        self.counts = Counter()  # rows written, by table
        self.owner = None
        self.numbers = itertools.count(1)  # the repositories' mnemonics

    def create(self, model, rows):
        rows = model.objects.bulk_create(rows) if rows else []
        self.counts[model._meta.db_table] += len(rows)  # pylint: disable=protected-access
        self.check_deadline()
        return rows

    def stamped(self, **fields):
        return {'created_by': self.user, 'updated_by': self.user, **fields}

    def create_owner(self):
        """The workspace's owner: an organization with a name of its own, so no other request's rows ever meet its
        rows on a unique index."""
        mnemonic = f'fhir-workspace-{uuid.uuid4().hex[:16]}'
        self.owner, = self.create(Organization, [Organization(**self.stamped(
            mnemonic=mnemonic, name=mnemonic, public_access=ACCESS_TYPE_NONE, uri=f'/orgs/{mnemonic}/'))])
        return self.owner

    def allocate_ids(self, model, count):
        """`count` ids from the model's own sequence, so rows can name each other in one bulk insert."""
        if not count:
            return []
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT nextval(pg_get_serial_sequence(%s, %s)) FROM generate_series(1, %s)',
                [model._meta.db_table, 'id', count])  # pylint: disable=protected-access
            return [row[0] for row in cursor.fetchall()]

    @staticmethod
    def in_version_order(resources):
        """The carried versions, oldest first by their version algorithm (the first one declared counts); a resource
        with no version first of all, as OCL creates nothing after it that it should outrank."""
        algorithm = next((resource.version_algorithm for resource in resources if resource.version_algorithm), None)
        named = [resource for resource in resources if resource.version]
        key = version_order_key([resource.version for resource in named], algorithm)
        return [resource for resource in resources if not resource.version] + sorted(
            named, key=lambda resource: key(resource.version)), algorithm

    def repository_rows(self, model, url, resources, prefix, fields_of):  # pylint: disable=too-many-arguments,too-many-locals
        """
        A HEAD and one version a carried resource, created in version order (versioned_rows): (HEAD, {id(resource):
        version}). `fields_of(resource)` gives a version's own fields; HEAD has the newest version's.
        """
        for resource in resources:  # before they're put in order: a number of over 4,300 digits can't be
            fits(storage_label(resource.version), 'version')
        ordered, algorithm = self.in_version_order(resources)
        if self.owner is None:
            self.create_owner()
        mnemonic = f'{prefix}{next(self.numbers)}'
        base = f'{self.owner.uri}{"sources" if model is Source else "collections"}/{mnemonic}/'
        common = self.stamped(  # a canonical longer than OCL stores is the workspace's to know (Workspace.heads)
            mnemonic=mnemonic, name=mnemonic, organization=self.owner, public_access=ACCESS_TYPE_NONE,
            canonical_url=url if len(url) <= MAX_CANONICAL else None, is_active=True, retired=False)
        if model is Source:
            common['version_algorithm'] = algorithm
        head = model(**common, **fields_of(ordered[-1]), version=HEAD, released=False, uri=base)
        labels, versions = {}, []
        for resource in ordered:
            label = storage_label(resource.version)
            if label not in labels.values():  # the same version carried twice: the first counts
                versions.append(model(  # one under a workspace label is never ranked or matched as a version
                    **common, **fields_of(resource), version=label, released=label == resource.version,
                    uri=f'{base}{quote(label, safe="")}/'))
            labels[id(resource)] = label
        head, by_label = self.versioned_rows(model, head, versions)
        return head, {key: by_label[label] for key, label in labels.items()}

    def versioned_rows(self, model, head, versions):
        """
        HEAD and its versions written, oldest first, each version's created_at a millisecond after the one before, so
        OCL's latest release by creation is the newest; the newest release its latest version: (HEAD, {label: version}).
        """
        newest = next((row for row in reversed(versions) if row.released), None)
        for row in versions:
            row.is_latest_version = row is newest
        head, *versions = self.create(model, [head, *versions])
        start = timezone.now()
        for index, row in enumerate(versions):
            row.created_at = start + timedelta(milliseconds=index + 1)
        model.objects.bulk_update(versions, ['created_at'])
        return head, {row.version: row for row in versions}

    @staticmethod
    def source_fields(data, reading, supplement=False):
        """A version's own fields. A supplement's names what it supplements, its type and whether it's global; its
        language is none (ANY_LANGUAGE) when it gives none, so its names with no language are valid in any language"""
        language = data.get('language') if isinstance(data.get('language'), str) else None
        fields = {}
        if supplement:
            supplements = data.get('supplements') if isinstance(data.get('supplements'), str) else None
            if supplements and len(supplements) > MAX_SUPPLEMENTS:
                raise WorkspaceUnsupported(f'The supplement names {supplements[:40]}..., longer than OCL stores.')
            fields = {
                'content_type': CONTENT_TYPE_SUPPLEMENT, 'supplements': supplements,
                'supplement_type': fits(extension_value(data, SUPPLEMENT_TYPE_EXTENSION, 'valueCode'),
                                        'supplement type', MAX_SUPPLEMENT_TYPE),
                'supplement_global': extension_value(data, SUPPLEMENT_GLOBAL_EXTENSION, 'valueBoolean'),
                'default_locale': language or ANY_LANGUAGE}
        return {
            'default_locale': language or settings.DEFAULT_LOCALE, 'case_sensitive': data.get('caseSensitive'),
            'content_type': data.get('content'), 'version_needed': data.get('versionNeeded'),
            'hierarchy_meaning': fits(data.get('hierarchyMeaning'), 'hierarchyMeaning', MAX_HIERARCHY_MEANING),
            'compositional': data.get('compositional'),
            'filters': list(data.get('filter') or []), 'full_name': data.get('title') or data.get('name'),
            'properties': reading.declared_properties(), 'reserved_code_spaces': reserved_code_spaces(data), **fields,
        }

    # --- code systems ---
    def load_code_system(self, url, resources, supplement=False):
        """A Source for a CodeSystem canonical and its carried versions: (HEAD, {id(resource): source version}). A
        supplement's is a supplement source: its concepts hold only what they say (no concept class, datatype or
        status worked out), and may have no name."""
        readings = {id(resource): CodeSystemReading(resource.data, self.check_deadline, derive=not supplement)
                    for resource in resources}
        for reading in readings.values():  # before anything is written
            for code in reading.concepts:
                fits(code, 'code')
        head, versions = self.repository_rows(
            Source, url, resources, 'sp' if supplement else 'cs',
            lambda resource: self.source_fields(resource.data, readings[id(resource)], supplement))
        loaded = {}  # source version id: its reading, each version once
        for resource in self.in_version_order(resources)[0]:
            version = versions[id(resource)]
            loaded.setdefault(version.id, (version, readings[id(resource)]))
        heads = self.head_rows(head, [reading for _, reading in loaded.values()])
        for version, reading in loaded.values():
            self.load_concepts(head, version, reading, heads)
        return head, versions

    def head_rows(self, head, readings):
        """{code: the id of its HEAD row}, one row a code of any version: a HEAD row carries the code (and whether the
        newest version that has it has it inactive); what a version holds is in that version's rows."""
        newest = {}
        for reading in readings:  # oldest first: the newest has the last word
            newest.update((code, reading) for code in reading.concepts)
        codes = list(newest)
        ids = dict(zip(codes, self.allocate_ids(Concept, len(codes))))
        self.create(Concept, [Concept(**self.stamped(
            id=ids[code], versioned_object_id=ids[code], version=str(ids[code]), mnemonic=code, parent_id=head.id,
            is_latest_version=False, released=False, retired=newest[code].is_inactive(newest[code].concepts[code]),
            extras={}, public_access=ACCESS_TYPE_NONE, is_active=True, concept_class='', datatype='',
            uri=f'{head.uri}concepts/{quote(code, safe="")}/')) for code in codes])
        return ids

    def load_concepts(self, head, version, reading, heads):  # pylint: disable=too-many-locals
        """A source version's concepts: their rows, names, descriptions, links to the version, and parent links among
        the version's own rows."""
        codes = list(reading.concepts)
        ids = self.allocate_ids(Concept, len(codes))
        rows, names, descriptions = [], [], []
        # a supplement's may be none (ANY_LANGUAGE); a code system's is OCL's default when it gives none
        locale = version.default_locale if version.is_supplement else version.default_locale or settings.DEFAULT_LOCALE
        for index, (concept_id, code) in enumerate(zip(ids, codes)):
            if index % CHECK_EVERY == 0:
                self.check_deadline()
            item = reading.concepts[code]
            rows.append(Concept(**self.stamped(
                id=concept_id, versioned_object_id=heads[code], version=str(concept_id), mnemonic=code,
                parent_id=head.id, is_latest_version=version.is_latest_version, released=False,
                retired=reading.is_inactive(item), extras=reading.extras(item), public_access=ACCESS_TYPE_NONE,
                is_active=True, concept_class=reading.own_column(item, 'conceptclass'),
                datatype=reading.own_column(item, 'datatype'),
                uri=f'{head.uri}concepts/{quote(code, safe="")}/{concept_id}/')))
            names += self.names_of(concept_id, item, locale)
            if isinstance(item.get('definition'), str) and item['definition']:
                descriptions.append(ConceptDescription(
                    concept_id=concept_id, name=item['definition'], locale=locale, locale_preferred=True))
        self.create(Concept, rows)
        self.create(ConceptName, names)
        self.create(ConceptDescription, descriptions)
        by_code = dict(zip(codes, ids))
        self.create(Concept.sources.through, [
            Concept.sources.through(concept_id=concept_id, source_id=version.id) for concept_id in ids])
        self.create(HierarchicalConcepts, [
            HierarchicalConcepts(child_id=by_code[child], parent_id=by_code[parent])
            for child, parents in reading.parents.items() for parent in parents])

    @staticmethod
    def names_of(concept_id, item, locale):
        """The display as the preferred name; each designation a name in its language (else the code system's), its
        use code as the name type, retired when its standards-status is inactive."""
        names = []
        if isinstance(item.get('display'), str) and item['display']:
            names.append(ConceptName(concept_id=concept_id, name=item['display'], locale=locale, locale_preferred=True))
        for designation in item.get('designation') or []:
            value = designation.get('value')
            if not isinstance(value, str) or not value:
                continue
            use = designation.get('use') if isinstance(designation.get('use'), dict) else {}
            status = next((extension.get('valueCode') for extension in designation.get('extension') or []
                           if extension.get('url') == STANDARDS_STATUS), None)
            names.append(ConceptName(
                concept_id=concept_id, name=value, locale=designation.get('language') or locale,
                locale_preferred=False, type=use.get('code'), retired=status in INACTIVE))
        return names

    # --- value sets ---
    def load_value_set(self, url, resources, compose_of):
        """
        A Collection for a ValueSet canonical and its carried versions, with each version's compose as references:
        (HEAD, {id(resource): collection version}). `compose_of(resource)` gives the compose to load (contained value
        sets it names already given workspace canonicals).
        """
        head, versions = self.repository_rows(Collection, url, resources, 'vs', lambda resource: {
            'collection_type': 'ValueSet', 'autoexpand': False, 'autoexpand_head': False,
            'full_name': resource.text('title') or resource.text('name'),
            'declared_supplements': declared_supplements(resource), 'include_retired': include_retired(resource)})
        references, loaded = [], set()
        for resource in self.in_version_order(resources)[0]:
            version = versions[id(resource)]
            if version.id not in loaded:  # the same version carried twice: the first counts
                loaded.add(version.id)
                references += self.references_of(version, compose_of(resource))
        self.create(CollectionReference, references)
        return head, versions

    def references_of(self, version, compose):
        """A compose's includes, then its excludes, as OCL references without a transform."""
        references = []
        for role in ('include', 'exclude'):
            for item in compose.get(role) or []:
                expression = {key: value for key, value in item.items() if key in (
                    'system', 'version', 'concept', 'filter', 'valueSet')}
                # a filter as OCL's references hold one: its property, op and value (an R4 request's leftover
                # cross-version extensions, _op among them, make no part of it)
                if isinstance(expression.get('filter'), list):
                    expression['filter'] = [
                        {key: entry[key] for key in FILTER_KEYS if key in entry} if isinstance(entry, dict) else entry
                        for entry in expression['filter']]
                # references decode their version, a value set's |version and their code (decode_string): each
                # is given in the form that decodes to what the resource says
                if isinstance(expression.get('version'), str):
                    expression['version'] = fits(as_stored(expression['version']), 'version')
                if isinstance(expression.get('valueSet'), list):
                    expression['valueSet'] = [stored_canonical(entry) for entry in expression['valueSet']]
                if role == 'exclude':
                    expression['include'] = False
                parser = CollectionReferenceParser(expression=expression, user=self.user)
                parser.parse()
                parser.to_reference_structure()
                for reference in parser.to_objects():
                    if reference.code:
                        reference.code = fits(as_stored(reference.code), 'code')
                    reference.collection = version
                    reference.created_by = self.user
                    reference.expression = reference.build_expression()
                    references.append(reference)
        return references
