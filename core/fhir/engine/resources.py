"""
Reading the terminology resources a request carries: each tx-resource, and an inline valueSet or codeSystem.

- What's carried is read as R5: the cross-version extensions an R4 client uses for R5 elements (FHIR's
  extension-[Path] rule; the IG's r4.md) become those elements: versionAlgorithm[x], ValueSet.compose.property, a
  filter op R4 doesn't have, and a designation's additionalUse.
- Each resource is checked before it's used. Malformed input is a ResourceError: its message names the resource and
  where it was carried (tx-resource[2], valueSet), its expression the element (CodeSystem.concept[3].code), and
  core.fhir.engine.operations answers it as a 400. Elements the engine doesn't read are carried as they are.
- The fixed limits (FHIR_TX_RESOURCE_LIMIT resources; FHIR_TX_CONCEPT_LIMIT concepts in all: those code systems define,
  those value sets list, and concept maps' mappings; contained resources included) protect the server, the same for
  every caller: past them is TooManyResources, a 422 too-costly. They're counted on what's given, before any of it is
  copied or checked, and what reads it all (RequestResources.from_parameters) checks the request's time as it goes.
- RequestResources finds a carried resource by canonical and version (a wildcard picks the newest it names);
  contained resources are found only by their container (TxResource.contained('#id')).
"""
import re

from core.fhir.engine import versions

X = 'http://hl7.org/fhir/5.0/StructureDefinition/extension-'
EXT_VERSION_ALGORITHM = X + 'CanonicalResource.versionAlgorithm'  # as the IG's test runner writes it in R4
VERSION_ALGORITHM_EXTENSIONS = frozenset(
    f'{X}{owner}.versionAlgorithm{suffix}' for owner in ('CodeSystem', 'ValueSet', 'ConceptMap', 'CanonicalResource')
    for suffix in ('', '[x]'))
EXT_COMPOSE_PROPERTY = X + 'ValueSet.compose.property'
EXT_FILTER_OP = X + 'ValueSet.compose.include.filter.op'
ADDITIONAL_USE_EXTENSIONS = frozenset((X + 'ValueSet.compose.include.concept.designation.additionalUse',
                                       X + 'CodeSystem.concept.designation.additionalUse'))
RESOURCE_INPUTS = ('tx-resource', 'valueSet', 'codeSystem')
INLINE_TYPES = {'valueSet': 'ValueSet', 'codeSystem': 'CodeSystem'}  # what each inline input holds
CHECK_EVERY = 1000  # values read between checks of the request's time
MAX_DEPTH = 99  # concept lists nested deeper than this are refused (a protection, not a FHIR rule)
ABSOLUTE_URL = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*:\S')


class ResourceError(ValueError):
    """A carried resource that can't be read, with the element at fault."""

    def __init__(self, message, expression=None):
        super().__init__(message)
        self.expression = expression


class TooManyResources(ValueError):
    """More carried than the server's limits take."""


class NulCharacter(ValueError):
    """A text with a NUL character (U+0000): FHIR's strings have none, and the database takes none."""


def is_absolute_url(url):
    """Whether a canonical is absolute (has a scheme), rather than local (Location1, an OCL path, #id)."""
    return isinstance(url, str) and bool(ABSOLUTE_URL.match(url))


def carried(parameters):
    """What a request carries at the top, as given: each tx-resource and inline valueSet or codeSystem, in order."""
    return [value for name, value in parameters.items if name in RESOURCE_INPUTS]


# --- R4 read as R5 ---
def take_extensions(element, urls):
    """The element's extensions with these urls, removed from it (and its extension list, when emptied)."""
    extensions = element.get('extension')
    if not isinstance(extensions, list):
        return []
    taken, kept = [], []
    for item in extensions:
        named = isinstance(item, dict) and isinstance(item.get('url'), str) and item['url'] in urls
        (taken if named else kept).append(item)
    if taken:
        if kept:
            element['extension'] = kept
        else:
            element.pop('extension')
    return taken


def value_of(extension):
    return next((value for key, value in extension.items() if key.startswith('value')), None)


def designations_r5(concepts):
    for concept in concepts if isinstance(concepts, list) else []:
        if not isinstance(concept, dict):
            continue
        designations = concept.get('designation')
        for designation in designations if isinstance(designations, list) else []:
            if isinstance(designation, dict) and 'additionalUse' not in designation:
                uses = take_extensions(designation, ADDITIONAL_USE_EXTENSIONS)
                if uses:
                    designation['additionalUse'] = [value_of(item) for item in uses]
        designations_r5(concept.get('concept'))


def compose_r5(compose):
    properties = take_extensions(compose, {EXT_COMPOSE_PROPERTY})
    if properties and 'property' not in compose:
        compose['property'] = [value_of(item) for item in properties]
    for role in ('include', 'exclude'):
        for concept_set in compose.get(role) or [] if isinstance(compose.get(role), list) else []:
            if not isinstance(concept_set, dict):
                continue
            for item in concept_set.get('filter') or [] if isinstance(concept_set.get('filter'), list) else []:
                if isinstance(item, dict) and isinstance(item.get('_op'), dict):
                    ops = take_extensions(item['_op'], {EXT_FILTER_OP})
                    if ops and 'op' not in item:
                        item['op'] = value_of(ops[0])
                    if not item['_op']:
                        item.pop('_op')
            designations_r5(concept_set.get('concept'))


def shape_r5(resource):
    """Rewrite one resource (and those it contains) as R5, in place."""
    algorithms = take_extensions(resource, VERSION_ALGORITHM_EXTENSIONS)
    if algorithms and not any(key.startswith('versionAlgorithm') for key in resource):
        for key, value in algorithms[0].items():
            if key in ('valueString', 'valueCoding'):
                resource['versionAlgorithm' + key[5:]] = value
    if isinstance(resource.get('compose'), dict):
        compose_r5(resource['compose'])
    if resource.get('resourceType') == 'CodeSystem':
        designations_r5(resource.get('concept'))
    for contained in resource.get('contained') or [] if isinstance(resource.get('contained'), list) else []:
        if isinstance(contained, dict):
            shape_r5(contained)


def no_check():
    """A check of the request's time for a caller that has none."""


def every(check_time):
    """What to call for each value read, wherever it is: it checks the request's time every CHECK_EVERY of them."""
    read = 0

    def tick():
        nonlocal read
        read += 1
        if read % CHECK_EVERY == 0:
            check_time()
    return tick


def copied(value, tick=no_check):
    """A copy of a JSON value (`tick`: called for each value in it); NulCharacter when any text of it has one."""
    tick()
    if isinstance(value, str) and '\x00' in value:
        raise NulCharacter()
    if isinstance(value, dict):
        return {copied(key): copied(item, tick) for key, item in value.items()}
    if isinstance(value, list):
        return [copied(item, tick) for item in value]
    return value


def r5_shaped(resource, tick=no_check):
    """A copy of a resource with R4's cross-version extensions read as the R5 elements they stand for."""
    if not isinstance(resource, dict):
        return resource
    shaped = copied(resource, tick)
    shape_r5(shaped)
    return shaped


# --- checking ---
STRING, BOOLEAN, OBJECT, CODE = 'a string', 'true or false', 'an object', 'a non-empty string'


def fields(spec, required=()):
    return {'fields': spec, 'required': required}


def items(spec):
    return {'items': spec}


EXTENSION = fields({'url': CODE, 'valueCode': STRING, 'valueString': STRING, 'valueBoolean': BOOLEAN},
                   required=('url',))
EXTENSIONS = items(EXTENSION)
EXTENSION['fields']['extension'] = EXTENSIONS  # an extension's own, however deep
DESIGNATION = fields({'language': STRING, 'use': OBJECT, 'value': STRING, 'additionalUse': items(OBJECT),
                      'extension': EXTENSIONS}, required=('value',))
CONTAINS = fields({'property': items(OBJECT), 'extension': EXTENSIONS,
                   'designation': items(fields({'additionalUse': items(OBJECT), 'extension': EXTENSIONS}))})
CONTAINS['fields']['contains'] = items(CONTAINS)  # an expansion's entries, however deep
PROPERTY_VALUE = 'a property value'  # a code and exactly one value[x]
CONCEPT = fields({'code': CODE, 'display': STRING, 'definition': STRING, 'designation': items(DESIGNATION),
                  'property': items(PROPERTY_VALUE), 'extension': EXTENSIONS, 'concept': 'concepts'},
                 required=('code',))
CANONICAL = {'url': STRING, 'version': STRING, 'name': STRING, 'title': STRING, 'status': STRING, 'language': STRING,
             'experimental': BOOLEAN, 'versionAlgorithmString': STRING,
             'versionAlgorithmCoding': fields({'system': STRING, 'version': STRING, 'code': STRING, 'display': STRING}),
             'extension': EXTENSIONS}
SCHEMAS = {
    'CodeSystem': fields({
        **CANONICAL, 'content': STRING, 'caseSensitive': BOOLEAN, 'supplements': STRING, 'valueSet': STRING,
        'hierarchyMeaning': STRING, 'versionNeeded': BOOLEAN, 'compositional': BOOLEAN,
        'property': items(fields({'code': CODE, 'uri': STRING, 'type': STRING, 'description': STRING},
                                 required=('code',))),
        'concept': 'concepts'}),
    'ValueSet': fields({
        **CANONICAL, 'immutable': BOOLEAN,
        'expansion': fields({'property': items(OBJECT), 'extension': EXTENSIONS, 'contains': items(CONTAINS)}),
        'compose': fields({'inactive': BOOLEAN, 'lockedDate': STRING, 'property': items(STRING),
                           'extension': EXTENSIONS, **{
            role: items(fields({
                'system': STRING, 'version': STRING, 'valueSet': items(STRING), 'modifierExtension': EXTENSIONS,
                'concept': items(fields({'code': CODE, 'display': STRING, 'designation': items(DESIGNATION),
                                         'extension': EXTENSIONS}, required=('code',))),
                'filter': items(fields({'property': CODE, 'op': STRING, 'value': STRING,
                                        '_op': fields({'extension': EXTENSIONS}),
                                        'modifierExtension': EXTENSIONS}, required=('property',))),
            })) for role in ('include', 'exclude')}})}),
    'ConceptMap': fields({
        **CANONICAL, **{f'{side}{scope}': STRING for side in ('source', 'target')
                        for scope in ('ScopeUri', 'ScopeCanonical', 'Uri', 'Canonical')},
        'group': items(fields({
            'source': STRING, 'target': STRING, 'unmapped': fields({
                **{name: STRING for name in ('mode', 'code', 'display', 'relationship', 'equivalence', 'otherMap',
                                             'url')}, 'extension': EXTENSIONS}),
            'element': items(fields({
                'code': STRING, 'display': STRING, 'noMap': BOOLEAN, 'extension': EXTENSIONS,
                'target': items(fields({'code': STRING, 'display': STRING, 'relationship': STRING,
                                        'equivalence': STRING, 'comment': STRING}))}))}))}),
}
KINDS = {STRING: str, BOOLEAN: bool, OBJECT: dict}


class Checker:
    """Checks one carried resource against SCHEMAS, naming the first element at fault."""

    def __init__(self, label, tick=no_check):
        self.label, self.tick = label, tick

    def fail(self, path, expected):
        raise ResourceError(f'The {self.label} is not valid: {path} must be {expected}.', expression=path)

    def resource(self, resource, path):
        schema = SCHEMAS.get(resource.get('resourceType'))
        if schema:
            self.value(resource, schema, path)
        contained = resource.get('contained')
        if contained is not None:
            if not isinstance(contained, list):
                self.fail(f'{path}.contained', 'a list of resources')
            for index, item in enumerate(contained):
                where = f'{path}.contained[{index}]'
                if not isinstance(item, dict) or not isinstance(item.get('resourceType'), str):
                    self.fail(where, 'a resource')
                self.resource(item, where)

    def value(self, value, spec, path, depth=1):  # pylint: disable=too-many-branches
        if spec == 'concepts':
            if depth > MAX_DEPTH:
                self.fail(path, f'nested at most {MAX_DEPTH} levels deep')
            self.value(value, items(CONCEPT), path, depth + 1)
        elif spec == CODE:
            if not isinstance(value, str) or not value:
                self.fail(path, CODE)
        elif spec == PROPERTY_VALUE:
            if not isinstance(value, dict) or not isinstance(value.get('code'), str) or \
                    sum(1 for key in value if key.startswith('value')) != 1:
                self.fail(path, 'a code and one value')
        elif isinstance(spec, str):
            if not isinstance(value, KINDS[spec]):
                self.fail(path, spec)
        elif 'items' in spec:
            if not isinstance(value, list):
                self.fail(path, 'a list')
            for index, item in enumerate(value):
                self.tick()
                self.value(item, spec['items'], f'{path}[{index}]', depth)
        else:
            if not isinstance(value, dict):
                self.fail(path, OBJECT)
            for name in spec['required']:
                if value.get(name) in (None, ''):
                    self.fail(f'{path}.{name}', spec['fields'][name])
            for name, inner in spec['fields'].items():
                if value.get(name) is not None:
                    self.value(value[name], inner, f'{path}.{name}', depth)


def label_of(resource, where):
    url = resource.get('url')
    return f"{resource['resourceType']} {url if isinstance(url, str) else ''} carried in {where}".replace('  ', ' ')


def check_shape(resource, where):
    """That a carried value is a resource, and its concepts aren't nested past MAX_DEPTH (checked without recursion,
    before anything reads it recursively): a ResourceError naming the first place that's wrong."""
    if not isinstance(resource, dict) or not isinstance(resource.get('resourceType'), str):
        raise ResourceError(f'{where} must be a FHIR resource.', expression=re.sub(r'\[\d+\]$', '', where))
    pending = [(resource.get('concept'), f"{resource['resourceType']}.concept", 1)]
    while pending:
        concepts, path, depth = pending.pop()
        if depth > MAX_DEPTH:
            raise ResourceError(f'The {label_of(resource, where)} is not valid: {path} must be nested at most '
                                f'{MAX_DEPTH} levels deep.', expression=path)
        for index, concept in enumerate(concepts if isinstance(concepts, list) else []):
            if isinstance(concept, dict) and concept.get('concept') is not None:
                pending.append((concept['concept'], f'{path}[{index}].concept', depth + 1))


def check_resource(resource, where, tick=no_check):
    """A carried resource, checked: a ResourceError names what's wrong (`where` says where it was carried)."""
    check_shape(resource, where)
    Checker(label_of(resource, where), tick).resource(resource, resource['resourceType'])


# --- limits ---
def list_of(value, key):
    """The list a value holds under `key`; nothing when it isn't there or isn't a list (Checker reports that)."""
    found = value.get(key) if isinstance(value, dict) else None
    return found if isinstance(found, list) else []


def nested_counts(value, key):
    """How many entries each list under `key` has, however deep they nest."""
    pending = [list_of(value, key)]
    while pending:
        entries = pending.pop()
        yield len(entries)
        pending.extend(nested for nested in (list_of(entry, key) for entry in entries) if nested)


def concept_counts(resource):
    """How many entries count towards the concept limit in each list of a resource as given, each list only as it's
    reached: a code system's concepts, however deep; the concepts a value set's includes and excludes list, and
    its expansion's entries; a concept map's elements, and the targets past the first of each (so a one-to-one map
    counts its mappings)."""
    resource_type = resource.get('resourceType')
    if resource_type == 'CodeSystem':
        yield from nested_counts(resource, 'concept')
    elif resource_type == 'ValueSet':
        for role in ('include', 'exclude'):
            for item in list_of(resource.get('compose'), role):
                yield len(list_of(item, 'concept'))
        yield from nested_counts(resource.get('expansion'), 'contains')
    elif resource_type == 'ConceptMap':
        for group in list_of(resource, 'group'):
            elements = list_of(group, 'element')
            yield len(elements)
            for element in elements:
                yield max(0, len(list_of(element, 'target')) - 1)


def with_contained(resources):
    """The resources as given, and those they contain, however deep, each only as it's reached."""
    pending = [iter(resources)]
    while pending:
        for resource in pending[-1]:
            yield resource
            pending.append(iter(list_of(resource, 'contained')))
            break
        else:
            pending.pop()


def check_limits(resources, resource_limit, concept_limit, tick=no_check):
    """The resources (as given, well formed or not), and those they contain, within the limits: TooManyResources when
    they aren't. Counting stops at the limit; `tick` is called for each list counted, as empty ones have none."""
    total = 0
    for number, resource in enumerate(with_contained(resources), start=1):
        if number > resource_limit:
            raise TooManyResources(f'The request carries more than {resource_limit} terminology resources, contained '
                                   'ones included, too many to process.')
        for count in concept_counts(resource) if isinstance(resource, dict) else ():
            tick()
            total += count
            if total > concept_limit:
                raise TooManyResources(f'The request carries more than {concept_limit:,} concepts and mappings, too '
                                       'many to process.')


def check_inline_types(given):
    """An inline valueSet or codeSystem is of that type, which decides how it's counted and checked."""
    for name, value in given:
        holds = INLINE_TYPES.get(name)
        if holds and isinstance(value, dict) and value.get('resourceType') not in (None, holds):
            raise ResourceError(f'{name} must be a {holds} resource.', expression=name)


# --- the resources ---
class TxResource:
    """A carried terminology resource, read as R5 (or a FHIR built-in, or one OCL presents to the engine)."""

    def __init__(self, data, container=None):
        self.data, self.container = data, container

    def get(self, key, default=None):
        return self.data.get(key, default)

    def text(self, key):
        value = self.data.get(key)
        return value if isinstance(value, str) and value else None

    @property
    def resource_type(self):
        return self.text('resourceType')

    @property
    def url(self):
        return self.text('url')

    @property
    def version(self):
        return self.text('version')

    @property
    def id(self):  # pylint: disable=invalid-name
        return self.text('id')

    @property
    def canonical(self):
        return f'{self.url}|{self.version}' if self.version else self.url

    @property
    def version_algorithm(self):
        return versions.algorithm_of(self.data)

    @property
    def is_supplement(self):
        return self.resource_type == 'CodeSystem' and self.data.get('content') == 'supplement'

    @property
    def supplements(self):
        return self.text('supplements')

    def contained(self, reference):
        """The value set a #id reference names (nothing else is referred to so): one this resource contains, else
        one its container does. One of another type was neither counted nor checked as a value set."""
        if not isinstance(reference, str) or not reference.startswith('#'):
            return None
        for item in self.data.get('contained') or []:
            if isinstance(item, dict) and item.get('resourceType') == 'ValueSet' and item.get('id') == reference[1:]:
                return TxResource(item, container=self)
        return self.container.contained(reference) if self.container else None

    def __repr__(self):
        return f'TxResource({self.resource_type} {self.canonical})'


class RequestResources:
    """The terminology resources a request carries, found by canonical and version."""

    def __init__(self, resources=(), inline_value_set=None, inline_code_system=None):
        self.resources = list(resources)
        self.inline_value_set, self.inline_code_system = inline_value_set, inline_code_system

    @classmethod
    def from_parameters(cls, parameters, resource_limit, concept_limit, check_time=no_check):
        """What a request carries, read as R5 and checked, within the limits, which are checked before any of it is
        read; `check_time` raises once the request is out of time."""
        given = [(name, value) for name, value in parameters.items if name in RESOURCE_INPUTS]
        check_inline_types(given)
        tick = every(check_time)
        check_limits([value for _, value in given], resource_limit, concept_limit, tick)
        found, inline, index = [], {}, 0
        for name, value in given:
            where = f'{name}[{index}]' if name == 'tx-resource' else name
            index += name == 'tx-resource'
            check_time()
            check_shape(value, where)
            try:
                value = r5_shaped(value, tick)
                check_resource(value, where, tick)
            except NulCharacter as error:
                raise ResourceError(f'{where} has a text with a NUL character (U+0000), which FHIR does not allow.',
                                    expression=where.split('[')[0]) from error
            except RecursionError as error:  # nested deeper than anything can read, past the concepts checked above
                raise ResourceError(f'{where} is nested too deeply to read.', expression=where.split('[')[0]) from error
            resource = TxResource(value)
            found.append(resource)
            if name != 'tx-resource':
                inline.setdefault(name, resource)
        return cls(found, inline.get('valueSet'), inline.get('codeSystem'))

    def __iter__(self):
        return iter(self.resources)

    def __len__(self):
        return len(self.resources)

    def all(self, resource_type=None):
        return [resource for resource in self.resources if resource_type in (None, resource.resource_type)]

    def find(self, resource_type, url, version=None):
        """The resource of this type and canonical (url, or url|version) in the version named, or the newest a
        wildcard or no version names; None when none is carried."""
        if isinstance(url, str) and '|' in url and version is None:
            url, _, version = url.partition('|')
        found = [resource for resource in self.all(resource_type)
                 if resource.url == url and versions.matches(version, resource.version)]
        if not found:
            return None
        chosen = versions.newest([resource.version for resource in found], found[0].version_algorithm)
        return next((resource for resource in found if resource.version == chosen), found[0])

    def versions(self, resource_type, url):
        """The versions carried of a canonical, each once, in order."""
        listed = []
        for resource in self.all(resource_type):
            if resource.url == url and resource.version and resource.version not in listed:
                listed.append(resource.version)
        return listed
