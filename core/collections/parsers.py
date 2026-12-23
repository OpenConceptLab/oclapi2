from urllib import parse

from django.urls import resolve
from pydash import get, compact, flatten

from core.collections.constants import CONCEPT_REFERENCE_TYPE, MAPPING_REFERENCE_TYPE, SOURCE_TO_CONCEPTS, \
    SOURCE_MAPPINGS
from core.common.constants import ALL
from core.collections.utils import is_concept, is_mapping
from core.common.utils import to_parent_uri, drop_version


class CollectionReferenceAbstractParser:
    def __init__(  # pylint: disable=too-many-arguments
            self, expression, transform=None, cascade=None, user=None, collection=None, evaluation=None):
        from core.collections.evaluation import ExpansionEvaluation
        self.expression = expression
        self.transform = transform
        self.cascade = cascade
        self.user = user
        self.collection = collection
        # the ExpansionEvaluation whose rules its filters are read under (fhir_rules), and the one its references are
        # evaluated under if they have none: the caller's, else one default for all it parses, so OCL's toggle is
        # read once for all of them
        self.evaluation = evaluation or ExpansionEvaluation()
        self.references = []
        self.parsers = []
        self.instances = []

    def parse(self):
        pass

    @staticmethod
    def get_include_value(expression):
        include = True
        if 'exclude' in expression:
            include = not expression['exclude']
        if 'include' in expression:
            include = expression['include']
        return include

    @staticmethod
    def get_formatted_valueset(valueset):
        if valueset:
            if isinstance(valueset, str):
                return [valueset]
            return valueset
        return None

    def to_reference_structure(self):
        self.references = []
        for parser in self.parsers:
            self.references += parser.to_reference_structure()
        self.references = compact(flatten(self.references))
        return self.references

    def to_objects(self):
        from core.collections.models import CollectionReference
        for reference in self.references:
            reference['valueset'] = self.get_formatted_valueset(reference.get('valueset'))
            self.instances.append(CollectionReference(**reference).default_to(self.evaluation))
        return self.instances


class CollectionReferenceParser(CollectionReferenceAbstractParser):
    def is_old_style_expression(self):
        return isinstance(self.expression, str) or (
                isinstance(self.expression, dict) and (
                    'system' not in self.expression and 'valueset' not in self.expression
                ) and (
                    'uri' in self.expression or
                    'concepts' in self.expression or
                    'mappings' in self.expression or
                    'expressions' in self.expression)
            )

    def parse(self):
        if self.is_old_style_expression():
            self.parsers.append(
                CollectionReferenceOldStyleToExpandedStructureParser(
                    self.expression, self.transform, self.cascade, self.user, evaluation=self.evaluation))
        else:
            self.parsers.append(
                CollectionReferenceExpandedStructureParser(
                    self.expression, self.transform, self.cascade, self.user, evaluation=self.evaluation))
        for parser in self.parsers:
            parser.parse()

    def to_objects(self):
        from core.collections.models import CollectionReference
        cascade_to_concepts = self.cascade == SOURCE_TO_CONCEPTS
        cascade_mappings = self.cascade == SOURCE_MAPPINGS
        should_cascade_now = (cascade_mappings or cascade_to_concepts) and self.transform
        for reference in self.references:
            reference['valueset'] = self.get_formatted_valueset(reference.get('valueset'))
            collection_reference = CollectionReference(**reference).default_to(self.evaluation)
            if self.collection:
                # so a cascade run while parsing resolves in the collection's namespace
                collection_reference.collection = self.collection
            if should_cascade_now and collection_reference.code and \
                    collection_reference.get_locked_transform_version(not collection_reference.version):
                # under a lock, generated as a dict cascade is (generate_references), so both resolve within it
                collection_reference.cascade = self.cascade
            elif should_cascade_now and collection_reference.code:
                # in a collection, one that will be generated (generate_references) names what it reaches itself, as the
                # release holds them: the addresses read here would only add a second, HEAD's, for a renamed resource
                will_generate = bool(self.collection) and collection_reference.should_generate_multiple_references()
                uris = [] if will_generate else collection_reference.get_related_uris()
                for uri in uris:
                    existing_uris = [collection_reference.expression, drop_version(collection_reference.expression)]
                    if uri not in existing_uris and drop_version(uri) not in existing_uris:
                        parser = CollectionReferenceExpressionStringParser(
                            uri, self.transform, evaluation=self.evaluation)
                        parser.include = collection_reference.include
                        parser.parse()
                        _reference = parser.to_reference_structure()[0]
                        _reference['valueset'] = self.get_formatted_valueset(_reference.get('valueset'))
                        _reference['namespace'] = _reference.get('namespace') or collection_reference.namespace
                        self.instances.append(CollectionReference(**_reference).default_to(self.evaluation))
            self.instances.append(collection_reference)
        return self.instances


class CollectionReferenceExpandedStructureParser(CollectionReferenceAbstractParser):
    """ New style parser """

    def to_reference_structure(self):
        self.references = []
        if isinstance(self.expression, dict):
            self._to_reference_structure()
        elif isinstance(self.expression, list):
            for expression in self.expression:
                self._to_reference_structure(expression)
        return self.references

    def _to_reference_structure(self, expression=None):  # pylint: disable=arguments-differ
        expression = expression or self.expression
        if isinstance(get(expression, 'url'), list):
            return self.references
        concept = expression.get('concept', None)
        mapping = expression.get('mapping', None)
        system = get(expression, 'system') or get(expression, 'url')
        system_version = get(expression, 'version')
        valueset = get(expression, 'valueset') or get(expression, 'valueSet')
        if concept:
            if not isinstance(concept, list):
                concept = [concept]
            for _concept in concept:
                code = _concept if isinstance(_concept, str) else _concept.get('code', None)
                display = None if isinstance(_concept, str) else _concept.get('display', None)
                resource_version = None if isinstance(_concept, str) else _concept.get('resource_version', None)
                self.references.append(
                    {
                        'expression': None,
                        'namespace': get(expression, 'namespace'),
                        'system': system,
                        'version': system_version,
                        'reference_type': 'concepts',
                        'valueset': valueset,
                        'cascade': get(expression, 'cascade') or self.cascade,
                        'filter': get(expression, 'filter'),
                        'code': code,
                        'resource_version': resource_version,
                        'transform': get(expression, 'transform'),
                        'created_by': self.user,
                        'display': display,
                        'include': self.get_include_value(expression)
                    }
                )
        if mapping:
            if not isinstance(mapping, list):
                mapping = [mapping]
            for _mapping in mapping:
                code = _mapping if isinstance(_mapping, str) else _mapping.get('code', None)
                resource_version = None if isinstance(_mapping, str) else _mapping.get('resource_version', None)
                self.references.append(
                    {
                        'expression': None,
                        'namespace': get(expression, 'namespace'),
                        'system': system,
                        'version': system_version,
                        'reference_type': 'mappings',
                        'valueset': valueset,
                        'cascade': get(expression, 'cascade') or self.cascade,
                        'filter': get(expression, 'filter'),
                        'code': code,
                        'resource_version': resource_version,
                        'transform': get(expression, 'transform'),
                        'created_by': self.user,
                        'display': None,
                        'include': self.get_include_value(expression)
                    }
                )
        code = get(expression, 'code')
        if not concept and not mapping:
            if not code and not system and not system_version and not valueset and 'expression' in expression:
                parser = CollectionReferenceExpressionStringParser(
                    expression['expression'], self.transform, self.cascade, self.user, evaluation=self.evaluation)
                parser.include = self.get_include_value(expression)
                parser.parse()
                parser.to_reference_structure()
                self.references += parser.references
            else:
                self.references.append({
                                           'expression': get(expression, 'expression', None),
                                           'namespace': get(expression, 'namespace'),
                                           'system': system,
                                           'version': system_version,
                                           'reference_type': get(expression, 'reference_type', 'concepts'),
                                           'valueset': valueset,
                                           'cascade': get(expression, 'cascade') or self.cascade,
                                           'filter': get(expression, 'filter'),
                                           'code': code,
                                           'resource_version': get(expression, 'resource_version'),
                                           'transform': get(expression, 'transform'),
                                           'created_by': self.user,
                                           'display': get(expression, 'display'),
                                           'include': self.get_include_value(expression)
                                       })
        return self.references


class CollectionReferenceOldStyleToExpandedStructureParser(CollectionReferenceAbstractParser):
    def parse(self):
        if isinstance(self.expression, dict):
            if self.expression.get('uri'):
                self.parsers.append(
                    CollectionReferenceSourceAllExpressionParser(self.expression, evaluation=self.evaluation))

            include = self.get_include_value(self.expression)
            for attr in ['concepts', 'mappings', 'expressions']:
                if self.expression.get(attr) and isinstance(self.expression.get(attr), list):
                    for expression in self.expression[attr]:
                        parser = CollectionReferenceExpressionStringParser(
                            expression, self.transform, self.cascade, self.user, evaluation=self.evaluation)
                        parser.include = include
                        self.parsers.append(parser)
        elif isinstance(self.expression, list):
            for expression in self.expression:
                if isinstance(expression, str):
                    self.parsers.append(CollectionReferenceExpressionStringParser(
                        expression, self.transform, self.cascade, self.user, evaluation=self.evaluation))
        elif isinstance(self.expression, str):
            self.parsers.append(CollectionReferenceExpressionStringParser(
                self.expression, self.transform, self.cascade, self.user, evaluation=self.evaluation))
        for parser in self.parsers:
            parser.parse()


class CollectionReferenceSourceAllExpressionParser(CollectionReferenceAbstractParser):
    """
    1. This parser is specifically to convert old style source concepts/mappings all expression to expanded syntax
    2. This only works for OCL relative urls
    3. Accepts expression in the form of:
        {
            "uri": "/orgs/MyOrg/sources/MySource/<?version>/",
            "concepts": "*",
            "mappings": "*"
        }
    """

    def __init__(self, expression, transform=None, cascade=None, user=None, evaluation=None):  # pylint: disable=too-many-arguments
        super().__init__(expression, transform, cascade, user, evaluation=evaluation)
        self.expression_str = None

    def set_expression_string(self):
        self.expression_str = self.expression.get('uri', '')

    def parse(self):
        self.set_expression_string()
        include = self.get_include_value(self.expression)
        for attr in ['concepts', 'mappings']:
            if self.expression.get(attr) == ALL:
                parser = CollectionReferenceExpressionStringParser(
                    self.expression_str + attr + '/', self.transform, self.cascade, self.user,
                    evaluation=self.evaluation)
                parser.include = include
                self.parsers.append(parser)
        for parser in self.parsers:
            parser.parse()


class CollectionReferenceExpressionStringParser(CollectionReferenceAbstractParser):
    """
    1. This parser is specifically to convert old style reference syntax to new expanded reference syntax.
    2. This only works for OCL relative uris
    3. Accepts only string expressions
    """
    MEMBER_TYPES = {CONCEPT_REFERENCE_TYPE: 'concept', MAPPING_REFERENCE_TYPE: 'mapping'}

    def __init__(self, expression, transform=None, cascade=None, user=None, evaluation=None):  # pylint: disable=too-many-arguments
        super().__init__(expression, transform, cascade, user, evaluation=evaluation)
        self.is_unknown = False
        self.reference_type = None
        self.system = None
        self.version = None
        self.filter = None
        self.code = None
        self.resource_version = None
        self.valueset = None
        self.display = None
        self.include = True
        self.kwargs = None

    def is_source_expression(self):
        return '/sources/' in self.expression

    def is_collection_expression(self):
        return '/collections/' in self.expression

    def is_concept_expression(self):
        return is_concept(self.expression)

    def is_mapping_expression(self):
        return is_mapping(self.expression)

    def set_reference_type(self):
        if self.is_concept_expression():
            self.reference_type = CONCEPT_REFERENCE_TYPE
        elif self.is_mapping_expression():
            self.reference_type = MAPPING_REFERENCE_TYPE

    def set_system(self):
        if self.is_source_expression():
            self.set_version()
            self.system = to_parent_uri(self.expression)
            if self.version:
                self.system = drop_version(self.system)

    def set_valueset(self):
        if self.is_collection_expression():
            valueset = to_parent_uri(self.expression)
            version = get(self.kwargs, 'version')
            if version:
                valueset = drop_version(valueset)
                valueset += f"|{version}"
            self.valueset = [valueset]

    def set_filter(self):
        if '?' in self.expression:
            from core.collections.models import CollectionReference
            self.filter = []
            querystring = self.expression.split('?')[1]
            if self.evaluation.fhir_rules:
                self.filter += self.read_filter_with_ops(querystring)
                return
            params = parse.parse_qs(querystring)
            for key, value in params.items():
                is_single = len(value) <= 1 if isinstance(value, list) else True
                self.filter.append({
                    'op': CollectionReference.OPERATOR_EQUAL if is_single else CollectionReference.OPERATOR_IN,
                    'property': key,
                    'value': ','.join(value)
                })

    @staticmethod
    def read_filter_with_ops(querystring):
        """Under FHIR's rules: property:op=value is one clause with that op (eq for =; CollectionReference
        .filter_to_querystring), each time it appears; property=value as before, a property's values together, = for
        one and in for more"""
        from core.collections.models import CollectionReference
        tokens = CollectionReference.EXPRESSION_FILTER_TOKENS
        filters, values = [], {}
        for key, value in parse.parse_qsl(querystring):
            prop, _, token = key.rpartition(':')
            if prop and token in tokens:
                filters.append({'op': tokens[token], 'property': prop, 'value': value})
            elif key in values:
                values[key]['op'] = CollectionReference.OPERATOR_IN
                values[key]['value'] += ',' + value
            else:
                values[key] = {'op': CollectionReference.OPERATOR_EQUAL, 'property': key, 'value': value}
                filters.append(values[key])
        return filters

    def set_version(self):
        self.version = get(self.kwargs, 'version')

    def set_code(self):
        self.code = get(self.kwargs, 'concept') or get(self.kwargs, 'mapping')

    def set_resource_version(self):
        self.resource_version = get(self.kwargs, 'concept_version') or get(self.kwargs, 'mapping_version')

    def check_unknown_expression(self):
        self.is_unknown = not self.kwargs

    @staticmethod
    def resolve_path(path):
        try:
            return resolve(path)
        except:  # pylint: disable=bare-except
            return None

    def resolve_expression(self):
        path = self.expression.split('?')[0]
        match = self.resolve_path(path)
        self.kwargs = match.kwargs if match else False
        if self.kwargs:
            self.read_member_named_as_a_route(path)

    def read_member_named_as_a_route(self, path):
        """An id that is also a route's last part (indexes, cache, lookup...) resolves to that route, with no id:
        in an address under a repo's concepts or mappings, the last part is the id"""
        parts = path.rstrip('/').rsplit('/', 2)
        member = self.MEMBER_TYPES.get(parts[1]) if len(parts) == 3 else None
        if not member or member in self.kwargs:
            return
        list_match = self.resolve_path(f'{parts[0]}/{parts[1]}/')
        if list_match and list_match.url_name == f'{member}-list':
            self.kwargs = {**list_match.kwargs, member: parts[2]}

    def parse(self):
        self.resolve_expression()
        self.check_unknown_expression()
        self.set_reference_type()
        self.set_filter()
        if self.is_mapping_expression():
            self.cascade = None
        if not self.is_unknown:
            self.set_system()
            self.set_valueset()
            self.set_code()
            self.set_resource_version()

    def to_reference_structure(self):
        self.references.append({
                                   'expression': self.expression,
                                   'reference_type': self.reference_type,
                                   'cascade': self.cascade,
                                   'system': self.system,
                                   'version': self.version,
                                   'code': self.code,
                                   'resource_version': self.resource_version,
                                   'valueset': self.valueset,
                                   'filter': self.filter,
                                   'transform': self.transform,
                                   'created_by': self.user,
                                   'display': self.display,
                                   'include': self.include
                               })
        return self.references
