"""
A code system the request carries (a CodeSystem resource, or one of FHIR's built-ins), as the FHIR layer reads its
concepts (core.fhir.engine.api.CodeSystemProvider): beside OCL's rows of it in the request's workspace, which decide
what's a member (core.fhir.workspace.readers), the resource says what OCL's model doesn't hold.

- Concepts are found by code, ignoring case when the code system says it isn't case-sensitive.
- Standard concept properties (http://hl7.org/fhir/concept-properties) are recognised as the HL7 Terminology
  Ecosystem IG has it: declared with the standard uri, whatever their code; undeclared, by their standard code; never
  when declared with another uri.
- Status: the status property; else inactive when the inactive property is true; else the standards-status extension.
  inactive, retired and withdrawn are inactive; deprecated isn't. A concept is abstract (not selectable) only when its
  notSelectable property says true: a code system that says nothing is never assumed either way.
- The hierarchy is the concepts' nesting together with properties meaning parent (as subsumedBy does) and child:
  several parents are allowed, and a cycle is walked once. Walks are depth first, each concept once, in the order the
  code system defines them.
- It has no filters: OCL's evaluation applies them (core.collections.filters).
"""
from core.fhir.engine import api
from core.fhir.engine.designations import Designations

STANDARD = api.CONCEPT_PROPERTIES + '#'
STANDARDS_STATUS = 'http://hl7.org/fhir/StructureDefinition/structuredefinition-standards-status'
ITEM_WEIGHT = 'http://hl7.org/fhir/StructureDefinition/itemWeight'
INACTIVE = frozenset(('inactive', 'retired', 'withdrawn'))


def value_text(item):
    """A property value as text: a Coding by its code, a boolean as true or false, else as text."""
    value = next((value for key, value in item.items() if key.startswith('value')), None)
    if isinstance(value, dict):
        return value.get('code')
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return None if value is None else str(value)


class Node:  # pylint: disable=too-few-public-methods
    """One concept of an in-memory code system: the handle the provider hands out."""
    __slots__ = ('owner', 'code', 'data', 'parents', 'children')

    def __init__(self, owner, data):
        self.owner, self.code, self.data, self.parents, self.children = owner, data['code'], data, [], []

    def __repr__(self):
        return f'Node({self.code})'


def link(parent, child):
    if parent is not child and parent not in child.parents:  # the short list: a parent can have thousands of children
        parent.children.append(child)
        child.parents.append(parent)


class InMemoryCodeSystem(api.CodeSystemProvider):  # pylint: disable=too-many-public-methods
    """A CodeSystem resource (a TxResource) as the engine reads a code system."""

    def __init__(self, resource):
        self.resource, self.data = resource, resource.data
        self.declared = {item['code']: item for item in self.data.get('property') or []}
        self.nodes, self.by_code, self.standing_for = [], {}, {}
        self.read(self.data.get('concept') or [], None)
        self.by_folded = {code.casefold(): node for code, node in reversed(self.by_code.items())}
        self.link_by_properties()
        self._order = None

    # --- reading ---
    def read(self, concepts, parent):
        for data in concepts:
            node = self.by_code.get(data['code'])
            if node is None:
                node = Node(self, data)
                self.nodes.append(node)
                self.by_code[node.code] = node
            if parent:
                link(parent, node)
            self.read(data.get('concept') or [], node)

    def meaning(self, code):
        """The standard concept property a property code stands for, or None when it's the code system's own."""
        declared = self.declared.get(code)
        if declared is None or not declared.get('uri'):
            return code
        uri = declared['uri']
        return uri[len(STANDARD):] if uri.startswith(STANDARD) else None

    def codes_meaning(self, standard):
        """The property codes standing for a standard property: its own code (unless declared as something else),
        and every code declared with its uri. Found once: each concept asks."""
        if standard not in self.standing_for:
            found = [code for code in self.declared if self.meaning(code) == standard]
            self.standing_for[standard] = found if standard in self.declared else [*found, standard]
        return self.standing_for[standard]

    def values(self, node, standard):
        codes = self.codes_meaning(standard)
        return [item for item in node.data.get('property') or [] if item.get('code') in codes]

    def link_by_properties(self):
        for node in self.nodes:
            for item in self.values(node, 'parent'):
                parent = self.by_code.get(value_text(item))
                if parent:
                    link(parent, node)
            for item in self.values(node, 'child'):
                child = self.by_code.get(value_text(item))
                if child:
                    link(node, child)

    # --- the code system ---
    def text(self, key):
        value = self.data.get(key)
        return value if isinstance(value, str) and value else None

    def system(self):
        return self.text('url')

    def version(self):
        return self.text('version')

    def name(self):
        return self.text('name') or self.system()

    def title(self):
        return self.text('title')

    def status(self):
        own = next((item.get('valueCode') for item in self.data.get('extension') or []
                    if item.get('url') == STANDARDS_STATUS), None)
        return {'status': self.text('status'), 'standards_status': own,
                'experimental': bool(self.data.get('experimental'))}

    def content_mode(self):
        return self.text('content') or 'complete'

    def default_language(self):
        return self.text('language')

    def is_case_sensitive(self):
        return self.data.get('caseSensitive') is not False

    def version_algorithm(self):
        return self.resource.version_algorithm

    def version_needed(self):
        return bool(self.data.get('versionNeeded'))

    def value_set(self):
        return self.text('valueSet')

    def has_parents(self):
        return any(node.parents for node in self.nodes)

    def total_count(self):
        return len(self.nodes)

    def property_definitions(self):
        return [{key: item.get(key) for key in ('code', 'uri', 'type', 'description')}
                for item in self.data.get('property') or []]

    # --- its concepts ---
    def locate(self, code):
        if not isinstance(code, str) or not code:
            return None
        found = self.by_code.get(code)
        if found is None and not self.is_case_sensitive():
            found = self.by_folded.get(code.casefold())
        return found

    def code(self, concept):
        return concept.code

    def display(self, concept, languages=None):
        """Its display, or with languages the best designation for them (None when none fits and any other language
        won't do)."""
        if languages is None:
            return concept.data.get('display')
        return Designations(self, concept).display_for(languages)

    def definition(self, concept):
        return concept.data.get('definition')

    def get_status(self, concept):
        status = next((value_text(item) for item in self.values(concept, 'status')), None)
        if status:
            return status
        if any(value_text(item) == 'true' for item in self.values(concept, 'inactive')):
            return 'inactive'
        return next((item.get('valueCode') for item in concept.data.get('extension') or []
                     if item.get('url') == STANDARDS_STATUS), None)

    def is_inactive(self, concept):
        return self.get_status(concept) in INACTIVE

    def is_deprecated(self, concept):
        return self.get_status(concept) == 'deprecated'

    def is_abstract(self, concept):
        return any(value_text(item) == 'true' for item in self.values(concept, 'notSelectable'))

    def designations(self, concept):
        language = self.default_language()
        found = []
        display = concept.data.get('display')
        if display:
            found.append(api.Designation(True, 'active', language, None, display, [], language is not None))
        for item in concept.data.get('designation') or []:
            extensions = item.get('extension') or []
            status = next((extension.get('valueCode') for extension in extensions
                           if extension.get('url') == STANDARDS_STATUS), None) or 'active'
            own = item.get('language')
            found.append(api.Designation(False, status, own or language, item.get('use'), item.get('value'),
                                         extensions, not own and language is not None))
        return found

    def properties(self, concept):
        return list(concept.data.get('property') or [])

    def extensions(self, concept):
        return list(concept.data.get('extension') or [])

    def item_weight(self, concept):
        weight = next((item.get('valueDecimal') for item in concept.data.get('extension') or []
                       if item.get('url') == ITEM_WEIGHT), None)
        if weight is None:
            weight = next((item.get('valueDecimal', item.get('valueInteger'))
                           for item in self.values(concept, 'itemWeight')), None)
        return weight

    # --- the hierarchy ---
    def roots(self):
        return [node for node in self.nodes if not node.parents]

    def children(self, concept):
        return list(concept.children)

    def parents(self, concept):
        return list(concept.parents)

    def ancestors(self, concept):
        seen, pending = set(), list(concept.parents)
        while pending:
            node = pending.pop()
            if id(node) not in seen:
                seen.add(id(node))
                yield node
                pending.extend(node.parents)

    def descendants(self, concept):
        seen, pending = set(), list(reversed(concept.children))
        while pending:
            node = pending.pop()
            if id(node) not in seen:
                seen.add(id(node))
                yield node
                pending.extend(reversed(node.children))

    def subsumes(self, ancestor, concept):
        return ancestor is concept or any(node is ancestor for node in self.ancestors(concept))

    def iterate_all(self):
        """Every concept once, depth first from the roots, then any only a cycle reaches, in definition order."""
        if self._order is None:
            order, seen = [], set()
            for root in [*self.roots(), *self.nodes]:
                if id(root) not in seen:
                    seen.add(id(root))
                    order.append(root)
                    for node in self.descendants(root):
                        if id(node) not in seen:
                            seen.add(id(node))
                            order.append(node)
            self._order = order
        return iter(self._order)
