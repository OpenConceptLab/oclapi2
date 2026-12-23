import ast
import logging
from collections import OrderedDict
from collections.abc import Mapping

from pydash import get
from rest_framework import serializers
from rest_framework.utils import html
from rest_framework.fields import CharField, BooleanField, SerializerMethodField, ChoiceField, \
    DateTimeField

from core import settings
from core.code_systems.constants import RESOURCE_TYPE, SUPPLEMENT_TYPE_EXTENSION, SUPPLEMENT_GLOBAL_EXTENSION
from core.common.constants import HEAD
from core.common.fhir_helpers import delete_empty_fields
from core.common.serializers import ReadSerializerMixin, StatusField, IdentifierSerializer, LanguageTagField
from core.concepts.constants import ANY_LANGUAGE, ALLOWS_ANY_LANGUAGE
from core.concepts.models import Concept, ConceptName, in_order
from core.concepts.serializers import ConceptDetailSerializer
from core.fhir import search as fhir_search
from core.fhir.properties import (
    R4_FILTER_OPERATORS, code_system_filters, declarations, definition_of, property_values, standard_meaning)
from core.fhir.serializers import CanonicalUrlField, FhirDateTimeField, FhirRepositorySerializerMixin, TitleField
from core.sources.constants import CONTENT_TYPE_SUPPLEMENT
from core.sources.models import Source
from core.sources.serializers import SourceCreateOrUpdateSerializer

logger = logging.getLogger('oclapi')


class CodeSystemConceptDesignationUseSerializer(serializers.Field):
    def to_internal_value(self, data):
        if 'code' in data:
            return {'type': data['code']}
        return {}

    def to_representation(self, value):
        if value.type:
            return {'code': value.type}
        return None


class CodeSystemConceptDesignationsSerializer(ReadSerializerMixin, serializers.ListSerializer):
    def to_representation(self, data):
        return super().to_representation(in_order(data))


class CodeSystemConceptDesignationSerializer(serializers.ModelSerializer):
    language = LanguageTagField(source='locale')
    value = CharField(source='name')
    use = CodeSystemConceptDesignationUseSerializer(source='*', required=False)

    class Meta:
        model = ConceptName
        list_serializer_class = CodeSystemConceptDesignationsSerializer
        fields = ('language', 'value', 'use')


class CodeSystemSupplementDesignationSerializer(CodeSystemConceptDesignationSerializer):
    """A supplement's designation may give no language: it's then in the supplement's
    (CodeSystemSupplementConceptSerializer.add_names), which may be none (ANY_LANGUAGE), read back with no language"""
    language = LanguageTagField(source='locale', required=False)

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        if ret.get('language') == ANY_LANGUAGE:
            del ret['language']
        return ret


def written_value(item):
    """A concept property's value as text: a string or code, or a Coding's code."""
    return item.get('valueString') or item.get('valueCode') or get(item, 'valueCoding.code')


def own_properties(written, inactive):
    """A supplement concept's property values as its extras, {code: value (a list for several)}, as given: all but
    inactive (under any of the `inactive` codes) and the concept class and datatype, which are the code system's"""
    extras = {}
    for item in written if isinstance(written, list) else []:
        code = item.get('code') if isinstance(item, dict) else None
        if not isinstance(code, str) or code in inactive or code in ('conceptclass', 'datatype'):
            continue
        value = next((value for key, value in item.items() if key.startswith('value')), None)
        if value is not None:
            extras.setdefault(code, []).append(value)
    return {code: values[0] if len(values) == 1 else values for code, values in extras.items()}


def kept_extras(stored, written, managed):
    """A supplement concept's extras after a FHIR update: those written, and of those stored, all but the properties
    the supplement declares or declared (`managed`), which the update writes whole; an OCL extra FHIR doesn't show
    stays"""
    return {**{code: value for code, value in (stored or {}).items() if code not in managed}, **written}


def declared_properties(written):
    """A written supplement's property declarations as a source holds them (Source.properties), so a read gives back
    the values its concepts have of them"""
    return [{key: item[key] for key in ('code', 'uri', 'description', 'type') if item.get(key) is not None}
            for item in (written if isinstance(written, list) else [])
            if isinstance(item, dict) and isinstance(item.get('code'), str) and item['code']]


def inactive_codes(declared):
    """The codes a written concept's inactive value comes under: inactive, and any the written CodeSystem's property
    declarations give the standard inactive meaning (a read gives the value under the code system's own code)."""
    return {'inactive'} | {item['code'] for item in (declared if isinstance(declared, list) else [])
                           if isinstance(item, dict) and isinstance(item.get('code'), str)
                           and isinstance(item.get('uri') or '', str) and standard_meaning(item) == 'inactive'}


class CodeSystemConceptPropertySerializer(serializers.Field):
    def to_internal_value(self, data):
        """inactive (under any code the written CodeSystem declares for it: the context's inactive_codes), and the
        concept class and datatype as a read gives them: as a string, or a code or Coding when the code system
        declares them so (core.fhir.properties)."""
        ret = {}
        inactive = self.context.get('inactive_codes') or {'inactive'}
        for item in data:
            if item.get('code') in inactive:
                ret['retired'] = item.get('valueBoolean', False)
            elif item.get('code') == 'conceptclass':
                ret['concept_class'] = written_value(item) or 'Misc'
            elif item.get('code') == 'datatype':
                ret['datatype'] = written_value(item) or 'N/A'

        return ret

    def to_representation(self, value):
        """The concept's values of the properties its code system version declares (core.fhir.properties)."""
        return property_values(value, self.context['version'])


class CodeSystemConceptDisplaySerializer(serializers.Field):
    def to_internal_value(self, data):
        # Handled by parent
        return {}

    def to_representation(self, value):
        return value.display_name


class CodeSystemConceptDefinitionSerializer(serializers.Field):
    def to_internal_value(self, data):
        return {'descriptions': [{'description': data, 'locale': settings.DEFAULT_LOCALE, 'locale_preferred': True}]}

    def to_representation(self, value):
        """The first description in the default locale, from the descriptions a read prefetches."""
        return definition_of(value)


class CodeSystemConceptSerializer(ReadSerializerMixin, serializers.Serializer):
    code = CharField(source='mnemonic')
    display = CodeSystemConceptDisplaySerializer(source='*', required=False)
    definition = CodeSystemConceptDefinitionSerializer(source='*', required=False)
    designation = CodeSystemConceptDesignationSerializer(source='names', many=True, required=False)
    property = CodeSystemConceptPropertySerializer(source='*', required=False)

    class Meta:
        model = Concept
        fields = ('code', 'display', 'definition', 'designation', 'property')

    def to_internal_value(self, data):
        ret = super().to_internal_value(data)

        if 'retired' not in ret:
            ret['retired'] = False
        if 'concept_class' not in ret:
            ret['concept_class'] = 'Misc'
        if 'datatype' not in ret:
            ret['datatype'] = 'N/A'

        ret.update({'id': ret['mnemonic'], 'name': ret['mnemonic']})
        if 'names' not in ret:
            ret.update({'names': []})

        self.add_names(ret, data.get('display'))
        return ret

    def add_names(self, ret, display):
        """The display as the preferred name in DEFAULT_LOCALE; a concept needs a name, so the code when it has none."""
        if display or not ret['names']:
            add_preferred_name(ret['names'], display or ret['mnemonic'], settings.DEFAULT_LOCALE)


def add_preferred_name(names, name, locale):
    """`name` as the preferred name in `locale`: the designation with that value there, else a new name."""
    if not name:
        return
    for concept_name in names:
        if concept_name['name'] == name and concept_name['locale'] == locale:
            concept_name['locale_preferred'] = True
            return
    names.append({'name': name, 'locale': locale, 'locale_preferred': True})


class CodeSystemSupplementConceptSerializer(CodeSystemConceptSerializer):
    """
    A supplement's concept has only what the supplement adds to the code: its names, and inactive when retired (no
    concept class or datatype, which are the supplemented code system's). Its preferred name in the code system's
    language (context language) is its display, FHIR's primary designation, and is repeated as a designation only
    when it has a use of its own. A designation with no language is in the code system's language, which for a
    supplement that gives none is none (ANY_LANGUAGE): valid in any language. Nothing is made up: a concept written with
    no name has none.
    """
    designation = CodeSystemSupplementDesignationSerializer(source='names', many=True, required=False)

    def to_internal_value(self, data):
        """Its properties but inactive are its extras (own_properties), written whole each time (none when it gives
        none); a read gives back those the supplement declares (declared_properties)"""
        ret = super().to_internal_value(data)
        ret['extras'] = own_properties(data.get('property'), self.context.get('inactive_codes') or {'inactive'})
        return ret

    def add_names(self, ret, display):
        for name in ret['names']:
            if 'locale' not in name:
                name['locale'] = self.context['language']
        add_preferred_name(ret['names'], display, self.context['language'])

    def to_representation(self, instance):
        display, designation = instance.preferred_name_in(self.context['language']), self.fields['designation'].child
        return OrderedDict([
            ('code', instance.mnemonic),
            ('display', get(display, 'name')),
            ('definition', self.fields['definition'].to_representation(instance)),
            ('designation', [designation.to_representation(name) for name in in_order(instance.names)
                             if name != display or name.type]),
            ('property', property_values(instance, self.context['version'])),
        ])


class CodeSystemPropertySerializer(ReadSerializerMixin, serializers.Serializer):
    """Represent CodeSystem property definitions from source metadata."""
    code = CharField()
    uri = CharField(required=False)
    description = CharField(required=False)
    type = CharField()


def listed_concepts(context, source):
    """A CodeSystem version's (count, concepts) as its read lists them (code_system_concepts), read once."""
    listed = context.setdefault('listed_concepts', {})
    if source.id not in listed:
        listed[source.id] = fhir_search.code_system_concepts(source)
    return listed[source.id]


class CodeSystemConceptField(serializers.Field):
    """A CodeSystem's concepts, as a supplement's (CodeSystemSupplementConceptSerializer) or any other code system's."""
    @staticmethod
    def concepts_serializer(supplement, language, version=None, inactive=None, **kwargs):
        serializer = CodeSystemSupplementConceptSerializer if supplement else CodeSystemConceptSerializer
        return serializer(many=True, context={'language': language, 'version': version, 'inactive_codes': inactive},
                          **kwargs)

    def to_internal_value(self, data):
        """As the code system written says: CodeSystemDetailSerializer.to_internal_value puts that in the context."""
        concepts = self.concepts_serializer(self.context['supplement'], self.context['language'], data=data,
                                            inactive=self.context.get('inactive_codes'))
        concepts.is_valid(raise_exception=True)
        return {'concepts': concepts.validated_data}

    def to_representation(self, value):
        """
        Every concept, retired ones included, up to the limit; none above it: content not-present, or for a supplement,
        which stays one, SUBSETTED.
        """
        concepts = listed_concepts(self.context, value)[1]
        self.subsetted = concepts is None and value.is_supplement
        if not concepts:
            return []
        return self.concepts_serializer(value.is_supplement, value.default_locale, value, instance=concepts).data


def kept_filters(stored, written):
    """
    The filters a write of `written` (R4's) leaves: each written one with the operators R4 can't show that its stored
    filter of that code has, then the stored filters R4 can't show at all.
    """
    stored = [item for item in stored or [] if isinstance(item, dict)]
    by_code = {item.get('code'): item for item in stored}
    kept = []
    for item in written:
        if not isinstance(item, dict):
            kept.append(item)
            continue
        operators = list(item.get('operator') or [])
        unshown = [operator for operator in get(by_code.get(item.get('code')), 'operator') or []
                   if operator not in R4_FILTER_OPERATORS and operator not in operators]
        kept.append({**item, 'operator': operators + unshown} if unshown else item)
    written_codes = {get(item, 'code') for item in written}
    return kept + [item for item in stored if item.get('code') not in written_codes and not code_system_filters([item])]


class CodeSystemFilterField(serializers.Field):
    """
    CodeSystem.filter: the source's filters, which OCL stores in FHIR's shape (core.fhir.properties), in R4. A
    CodeSystem written with filter keeps what R4 can't show of the filters it updates: the operators R4 has no code for
    (child-of, descendent-leaf), and the filters with only those.
    """
    def to_internal_value(self, data):
        if not isinstance(data, list):
            raise serializers.ValidationError('filter must be a list.')
        instance = get(self.parent, 'instance')  # an update writes HEAD, whichever version the URL names
        return kept_filters(get(instance, 'filters' if not instance or instance.is_head else 'head.filters'), data)

    def to_representation(self, value):
        return code_system_filters(value)


class CodeSystemExtensionField(serializers.Field):
    """The extensions OCL keeps: a supplement's codesystem-supplement-type and codesystem-supplement-global."""
    def to_internal_value(self, data):
        if not isinstance(data, list):
            raise serializers.ValidationError('extension must be a list.')
        extensions = {item.get('url'): item for item in data if isinstance(item, dict)}
        return {
            'supplement_type': extensions.get(SUPPLEMENT_TYPE_EXTENSION, {}).get('valueCode'),
            'supplement_global': extensions.get(SUPPLEMENT_GLOBAL_EXTENSION, {}).get('valueBoolean'),
        }

    def to_representation(self, value):
        extensions = []
        if value.supplement_type:
            extensions.append({'url': SUPPLEMENT_TYPE_EXTENSION, 'valueCode': value.supplement_type})
        if value.supplement_global is not None:
            extensions.append({'url': SUPPLEMENT_GLOBAL_EXTENSION, 'valueBoolean': value.supplement_global})
        return extensions


class TextField(ReadSerializerMixin, serializers.Serializer):
    status = ChoiceField(choices=['generated', 'extensions', 'additional', 'empty'], required=True)
    div = CharField(required=True)

    def to_internal_value(self, data):
        validated_data = super().to_internal_value(data)
        return dict(validated_data)

    def to_representation(self, instance):
        try:
            obj = ast.literal_eval(instance)
        except:  # pylint: disable=bare-except
            obj = instance

        if isinstance(obj, str) or not isinstance(obj, dict):
            obj = {'status': 'generated', 'div': obj}

        return super().to_representation(obj)


class CodeSystemDetailSerializer(FhirRepositorySerializerMixin, serializers.ModelSerializer):
    content_field = 'concept'
    resourceType = SerializerMethodField(method_name='get_resource_type')
    id = CharField(source='mnemonic')
    url = CanonicalUrlField(source='canonical_url', required=False)
    title = TitleField(source='full_name', required=False)
    status = StatusField(source='*')
    language = LanguageTagField(source='default_locale', required=False)
    count = SerializerMethodField(method_name='get_total_count')
    content = ChoiceField(
        source='content_type',
        choices=['not-present', 'example', 'fragment', 'complete', 'supplement'],
        required=True
    )
    supplements = CharField(required=False)
    extension = CodeSystemExtensionField(source='*', required=False)
    property = SerializerMethodField()
    filter = CodeSystemFilterField(source='filters', required=False)
    meta = SerializerMethodField()
    concept = CodeSystemConceptField(source='*', required=False)
    identifier = IdentifierSerializer(many=True, required=False)

    caseSensitive = BooleanField(source='case_sensitive', required=False)
    versionNeeded = BooleanField(source='version_needed', required=False)
    collectionReference = CharField(source='collection_reference', required=False)
    hierarchyMeaning = CharField(source='hierarchy_meaning', required=False)
    date = FhirDateTimeField(source='revision_date', required=False)
    text = TextField(required=False)

    class Meta:
        model = Source
        fields = ('resourceType', 'extension', 'url', 'title', 'status', 'id', 'language', 'count', 'content',
                  'supplements', 'property', 'meta',
                  'version', 'identifier', 'contact', 'jurisdiction', 'name', 'description', 'publisher', 'purpose',
                  'copyright', 'date', 'experimental', 'caseSensitive', 'compositional', 'versionNeeded',
                  'collectionReference', 'hierarchyMeaning', 'filter', 'concept', 'text')

    @staticmethod
    def get_resource_type(_):
        return RESOURCE_TYPE

    def to_internal_value(self, data):
        """
        Its concepts are written as the code system says (CodeSystemConceptField): whether it's a supplement, its
        language, and the codes it declares the standard inactive property under. An update that doesn't say keeps
        HEAD's, which it saves onto (update_head): its property declarations included, so a concept's value under an
        inactive code HEAD declares is read as inactive. Its date is FHIR's `date`;
        `revisionDate`, the name OCL used before, is still read when `date` isn't given.
        """
        head = get(self.instance, 'head')
        supplement = get(data, 'content', get(head, 'content_type')) == CONTENT_TYPE_SUPPLEMENT
        # a supplement that says no language has none (ANY_LANGUAGE), and its names with no language neither
        unsaid = ANY_LANGUAGE if supplement else settings.DEFAULT_LOCALE
        declared = get(data, 'property') if isinstance(get(data, 'property'), list) else get(head, 'properties')
        self.context.update(
            supplement=supplement, language=get(data, 'language') or get(head, 'default_locale') or unsaid,
            inactive_codes=inactive_codes(declared), **{ALLOWS_ANY_LANGUAGE: supplement})
        errors, ret = {}, {}
        try:
            ret = super().to_internal_value(data)
        except serializers.ValidationError as error:
            if not isinstance(data, Mapping):  # not an object: DRF's own error, alone
                raise
            errors = dict(error.detail)
        legacy = data.get('revisionDate')
        if 'revisionDate' in data and 'date' not in data and not (legacy == '' and html.is_html_input(data)):
            try:  # a blank form field is left out, as DRF leaves out a blank optional form field
                ret['revision_date'] = self.fields['date'].run_validation(legacy)
            except serializers.ValidationError as error:
                errors['revisionDate'] = error.detail  # with the other fields' errors, not after them
        if errors:
            raise serializers.ValidationError(errors)
        if supplement and isinstance(get(data, 'property'), list):
            # a FHIR write keeps a supplement's declarations, and their values on its concepts; one that says nothing
            # of them keeps those stored
            ret['properties'] = declared_properties(data['property'])
        stored = get(head, 'default_locale', ANY_LANGUAGE)
        if supplement and not get(data, 'language') and stored == ANY_LANGUAGE:
            ret['default_locale'] = ANY_LANGUAGE
        return ret

    @staticmethod
    def keep_no_language(source):
        """A supplement with no language (ANY_LANGUAGE) supports no locale of its own: none is made up for it"""
        if source.is_supplement and source.default_locale == ANY_LANGUAGE:
            source.supported_locales = []
        return source

    def get_total_count(self, obj):
        """A read's concept count; a search's summary has none (it only checks the limit)."""
        return None if self.context.get('has_many') else listed_concepts(self.context, obj)[0]

    def get_content(self, obj):
        """
        complete (or the content mode the CodeSystem was saved with) up to the concept limit, else not-present: a
        search annotates concepts_over_limit, a read counts them. A supplement is one at any size. The content-mode
        search parameter (fhir_search.Search.by_content_mode) is this rule as a filter, so a change to one is a change
        to both.
        """
        if obj.is_supplement:
            return CONTENT_TYPE_SUPPLEMENT
        over_limit = getattr(obj, 'concepts_over_limit', None)
        if over_limit is None:
            over_limit = listed_concepts(self.context, obj)[1] is None
        if over_limit:
            return 'not-present'
        return obj.content_type if obj.content_type in fhir_search.STATED_CONTENT else 'complete'

    @staticmethod
    def get_property(obj):
        """The source version's own property declarations, then OCL's (core.fhir.properties)."""
        return CodeSystemPropertySerializer(declarations(obj), many=True).data

    @staticmethod
    def get_meta(obj):
        return {'lastUpdated': DateTimeField().to_representation(obj.updated_at)}

    def to_representation(self, instance):
        try:
            rep = super().to_representation(instance)
            rep['content'] = self.get_content(instance)
            if instance.is_supplement and rep.get('language') == ANY_LANGUAGE:
                del rep['language']  # a supplement with no language
            delete_empty_fields(rep)
            IdentifierSerializer.include_ocl_identifier(instance.uri, RESOURCE_TYPE, rep)
            self.with_fhir_view(instance, rep)
        except (Exception, ):
            msg = f'Failed to represent "{instance.uri}" as {RESOURCE_TYPE}'
            logger.exception(msg)
            return {
                'resourceType': 'OperationOutcome',
                'issue': [{
                    'severity': 'error',
                    'details': msg
                }]
            }
        # Remove fields with 'None' value
        return OrderedDict([(key, rep[key]) for key in rep if rep[key] is not None])

    def create(self, validated_data):
        concepts = validated_data.pop('concepts', [])
        uri = '/'.join([self.context['request'].path.rstrip('/'), validated_data['mnemonic']])
        ident = IdentifierSerializer.include_ocl_identifier(uri, RESOURCE_TYPE, validated_data)
        source = self.keep_no_language(SourceCreateOrUpdateSerializer().prepare_object(validated_data))

        source.set_parent(IdentifierSerializer.get_checked_owner(self.context, ident))
        source.source_type = 'CodeSystem'

        user = self.context['request'].user
        version = source.version  # remember version if set
        if self.refuses_version_id('0.1' if version == HEAD else version):
            return source
        source.version = HEAD
        released = self.as_unreleased_head(source)
        errors = Source.persist_new(source, user)
        if errors:
            self._errors.update(errors)
            return source

        for concept_item in concepts:
            concept_item.update({'parent_id': source.id})
            concept_serializer = ConceptDetailSerializer(
                data=concept_item, context={ALLOWS_ANY_LANGUAGE: source.is_supplement})
            concept_serializer.is_valid(raise_exception=True)
            Concept.persist_new(data=concept_serializer.validated_data, sync_checksum=False)

        # Create new version
        source.version = '0.1' if version == HEAD else version
        source.released = released

        source.id = None  # pylint: disable=invalid-name
        # Make it synchronous for now so that the list of concepts is included in the response
        errors = Source.persist_new_version(source, user, sync=True)
        self._errors.update(errors)
        return source

    def update_concepts(self, source, concepts, declared_before):
        """The concepts an update writes, each over the HEAD concept with its code, else new. A supplement's keep their
        extras but the properties it declares or declared (`declared_before`), which the update writes whole"""
        managed = {item.get('code') for item in source.properties or []} | declared_before \
            if source.is_supplement else set()
        for concept_item in concepts:
            concept_item.update({'parent_id': source.id})
            existing_concept = source.get_concepts_queryset().filter(mnemonic=concept_item['mnemonic']).first()
            if source.is_supplement and existing_concept and 'extras' in concept_item:
                concept_item['extras'] = kept_extras(existing_concept.extras, concept_item['extras'], managed)
            concept_serializer = ConceptDetailSerializer(
                context=self.context, instance=existing_concept, data=concept_item)
            concept_serializer.is_valid(raise_exception=True)

            if existing_concept:
                concept_serializer.save()
            else:
                Concept.persist_new(concept_serializer.validated_data)

    def update(self, instance, validated_data):
        if self.refuses_another_id(instance, validated_data):
            return instance
        concepts = validated_data.pop('concepts', [])
        declared_before = set()  # the properties a supplement's HEAD declared before this update (prepare)
        new_version = validated_data.get('version')

        if instance.active_versions.filter(version=new_version):
            self._errors.update({'version': f'Version {new_version} already exists for CodeSystem'
                                            f' {instance.mnemonic}.'})
            return instance

        def prepare(data, head):
            """HEAD, read for update, with what the resource says. A supplement's values of the properties HEAD
            declared before (declared_before) are written whole too: those of HEAD, onto which the update saves, not
            those of the release the URL resolved, which may since have been dropped and the name used for an extra"""
            if head.is_supplement:
                declared_before.update(item.get('code') for item in head.properties or [])
            return self.keep_no_language(SourceCreateOrUpdateSerializer().prepare_object(data, head))

        if self.refuses_version_id(validated_data.get('version', instance.version)):
            return instance
        source, errors = self.update_head(instance, validated_data, prepare)
        if errors:
            self._errors.update(errors)
            return source

        self.update_concepts(source, concepts, declared_before)

        # Make it synchronous for now so that the list of concepts is included in the response
        errors = Source.persist_new_version(
            self.as_new_version(source, instance, validated_data), self.context['request'].user, sync=True)
        self._errors.update(errors)
        return source
