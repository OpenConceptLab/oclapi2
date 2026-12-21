from django.conf import settings
from django_elasticsearch_dsl import Document, fields
from django_elasticsearch_dsl.registries import registry
from pydash import get

from core.common.utils import jsonify_safe, flatten_extras, decode_string
from core.mappings.models import Mapping


@registry.register_document
class MappingDocument(Document):
    class Index:
        name = 'mappings'
        settings = {
            'number_of_shards': settings.ES_MAPPINGS_SHARDS,
            'number_of_replicas': settings.ES_MAPPINGS_REPLICAS
        }

    class Django:
        model = Mapping
        fields = [
            'external_id'
        ]

    last_update = fields.DateField(attr='updated_at')
    updated_by = fields.KeywordField(attr='updated_by.username')
    owner = fields.KeywordField(attr='owner_name', normalizer="lowercase")
    owner_type = fields.KeywordField(attr='owner_type')
    source = fields.KeywordField(attr='source', normalizer="lowercase")
    retired = fields.KeywordField(attr='retired')
    is_latest_version = fields.KeywordField(attr='is_latest_version')
    is_in_latest_source_version = fields.KeywordField(attr='is_in_latest_source_version')
    map_type = fields.KeywordField(attr='map_type', normalizer="lowercase")
    from_concept = fields.ListField(fields.TextField())
    to_concept = fields.ListField(fields.TextField())
    from_concept_code = fields.KeywordField(normalizer='lowercase')
    to_concept_code = fields.KeywordField(normalizer='lowercase')
    from_concept_owner = fields.KeywordField(attr='from_source_owner')
    to_concept_owner = fields.KeywordField(attr='to_source_owner')
    from_concept_owner_type = fields.KeywordField(attr='from_source_owner_type')
    to_concept_owner_type = fields.KeywordField(attr='to_source_owner_type')
    from_concept_source = fields.KeywordField(attr='from_source_name')
    to_concept_source = fields.KeywordField(attr='to_source_name')
    source_version = fields.ListField(fields.KeywordField())
    collection_version = fields.ListField(fields.KeywordField())
    expansion = fields.ListField(fields.KeywordField())
    expansion_url = fields.ListField(fields.KeywordField())
    collection = fields.ListField(fields.KeywordField())
    collection_url = fields.ListField(fields.KeywordField())
    collection_owner_url = fields.ListField(fields.KeywordField())
    public_can_view = fields.BooleanField(attr='public_can_view')
    id_lowercase = fields.KeywordField(attr='mnemonic', normalizer="lowercase")
    id = fields.TextField(attr='mnemonic')
    extras = fields.ObjectField(dynamic=True)
    created_by = fields.KeywordField(attr='created_by.username')

    @staticmethod
    def get_match_phrase_attrs():
        return ['from_concept', 'to_concept']

    @staticmethod
    def get_exact_match_attrs():
        return {
            'id': {
                'boost': 4
            },
            'to_concept': {
                'boost': 3.5,
            },
            'from_concept': {
                'boost': 3,
            },
            'external_id': {
                'boost': 2.5
            }
        }

    @staticmethod
    def get_wildcard_search_attrs():
        return {
            'id': {
                'boost': 1
            },
            'from_concept': {
                'boost': 0.8,
                'lower': False
            },
            'to_concept': {
                'boost': 0.6,
                'lower': False
            }
        }

    @staticmethod
    def get_fuzzy_search_attrs():
        return {
            'from_concept': {
                'boost': 0.8,
            },
            'to_concept': {
                'boost': 0.6,
            }
        }

    @staticmethod
    def prepare_from_concept(instance):
        from_concept_name = get(instance, 'from_concept_name') or get(instance, 'from_concept.display_name')
        return [instance.from_concept_code, from_concept_name]

    @staticmethod
    def prepare_to_concept(instance):
        return [instance.get_to_concept_code(), instance.get_to_concept_name()]

    @staticmethod
    def get_code_filter_value(code):
        """
        A code as the code filters match it: as the API returns it (decoded; the normalizer lowercases it), and ''
        for no code, so that the field exists once a doc is indexed or filled.
        """
        return decode_string(code) if code else ''

    @classmethod
    def prepare_from_concept_code(cls, instance):
        return cls.get_code_filter_value(instance.from_concept_code)

    @classmethod
    def prepare_to_concept_code(cls, instance):
        return cls.get_code_filter_value(instance.get_to_concept_code())

    @staticmethod
    def prepare_source_version(instance):
        return list(instance.sources.values_list('version', flat=True))

    def prepare(self, instance):
        data = super().prepare(instance)
        expansions = list(instance.expansion_set.filter(is_active=True).only('mnemonic', 'uri'))
        data['expansion'] = [e.mnemonic for e in expansions]
        data['expansion_url'] = [e.uri for e in expansions]
        data['collection_version'] = list({e.collection_version_name for e in expansions})
        data['collection'] = list({e.collection_version_mnemonic for e in expansions})
        data['collection_url'] = list({e.collection_version_url for e in expansions})
        data['collection_owner_url'] = list({e.owner_url for e in expansions})
        return data

    @staticmethod
    def prepare_extras(instance):
        value = {}

        if instance.extras:
            value = jsonify_safe(instance.extras)
            if isinstance(value, dict):
                value = flatten_extras(value)

        return value or {}
