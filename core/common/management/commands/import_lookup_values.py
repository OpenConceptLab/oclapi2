import json
import logging
import os

from django.core.management import BaseCommand
from django.db.models import Q

from core.common.constants import HEAD
from core.common.utils import map_type_key
from core.concepts.models import Concept
from core.mappings.models import Mapping
from core.orgs.models import Organization
from core.sources.models import Source
from core.users.models import UserProfile

logger = logging.getLogger('oclapi')


class Command(BaseCommand):
    help = 'import lookup values'

    def handle(self, *args, **options):
        ocladmin = UserProfile.objects.filter(username='ocladmin').get()
        org_OCL = Organization.objects.get(mnemonic='OCL')
        org_ISO = Organization.objects.filter(mnemonic='ISO').first()
        if not org_ISO:
            org_ISO = Organization(name='International Organization for Standardization (ISO)', mnemonic='ISO')
            org_ISO.save()
            org_ISO.members.add(ocladmin)

        sources = self.get_or_create(org_OCL, ocladmin)
        iso_source = self.get_or_create_iso_source(org_ISO, ocladmin)

        current_path = os.path.dirname(__file__)
        importer_confs = [
            {
                'source': sources['Classes'],
                'file': os.path.join(current_path, "../../../lookup_fixtures/concept_classes.json")
            },
            {
                'source': sources['Locales'],
                'file': os.path.join(current_path, "../../../lookup_fixtures/locales.json")
            },
            {
                'source': sources['Datatypes'],
                'file': os.path.join(current_path, "../../../lookup_fixtures/datatypes_fixed.json")
            },
            {
                'source': sources['NameTypes'],
                'file': os.path.join(current_path, "../../../lookup_fixtures/nametypes_fixed.json")
            },
            {
                'source': sources['DescriptionTypes'],
                'file': os.path.join(current_path, "../../../lookup_fixtures/description_types.json")
            },
            {
                'source': sources['MapTypes'],
                'file': os.path.join(current_path, "../../../lookup_fixtures/maptypes_fixed.json")
            },
        ]

        for conf in importer_confs:
            source = conf['source']
            self.create_concepts(source, conf['file'], ocladmin)
        self.create_mappings(
            sources['MapTypes'], os.path.join(current_path, "../../../lookup_fixtures/maptype_relationships.json"),
            ocladmin)

        self.create_concepts(
            iso_source, os.path.join(current_path, "../../../lookup_fixtures/iso_639_1_locales.json"), ocladmin
        )

    @staticmethod
    def get_or_create(org, user):
        sources = {}

        kwargs = {
            'parent_resource': org
        }

        for source_name in ['Locales', 'Classes', 'Datatypes', 'DescriptionTypes', 'NameTypes', 'MapTypes']:
            if Source.objects.filter(organization=org, mnemonic=source_name, version=HEAD).exists():
                source = Source.objects.get(organization=org, mnemonic=source_name, version=HEAD)
            else:
                source = Source(
                    name=source_name, mnemonic=source_name, full_name=source_name, organization=org, created_by=user,
                    default_locale='en', supported_locales=['en'], updated_by=user, version=HEAD
                )
                Source.persist_new(source, user, **kwargs)

            sources[source_name] = source

        return sources

    @staticmethod
    def get_or_create_iso_source(org, user):
        ISO_SOURCE_ID = 'iso639-1'

        kwargs = {
            'parent_resource': org
        }

        source = Source.objects.filter(organization=org, mnemonic='iso639-1').first()
        if not source:
            source = Source(
                name='Iso6391',
                mnemonic=ISO_SOURCE_ID,
                full_name='ISO 639-1: Codes for the representation of names of languages -- Part 1: Alpha-2 code',
                description='Codes for the Representation of Names of Languages Part 1: Alpha-2 Code.'
                            ' Used as part of the IETF 3066 specification for languages '
                            'throughout the HL7 specification.',
                canonical_url='http://terminology.hl7.org/CodeSystem/iso639-1',
                organization=org,
                default_locale='en',
                version=HEAD,
                created_by=user,
                updated_by=user,
                active_mappings=0,
            )
            Source.persist_new(source, user, **kwargs)

        return source

    @staticmethod
    def create_mappings(source, file, user):
        """
        The file's mappings from the source's concepts, each one a line, made in the source's HEAD unless it has had one
        from that concept to that code of that system, in any state (retired, dropped from HEAD), so one removed on
        purpose stays removed. One that can't be made is logged, and the rest go on, as startup does.
        """
        created = []
        with open(file, 'r') as lines:
            for line in lines:
                data = json.loads(line)
                from_code = data['from_concept_code']
                had = Mapping.objects.filter(
                    Q(to_source_url=data['to_source_url']) | Q(to_source__canonical_url=data['to_source_url']),
                    parent=source, from_source_url=source.uri, from_concept_code=from_code,
                    to_concept_code=data['to_concept_code']).values_list('map_type', flat=True)
                if any(map_type_key(map_type) == map_type_key(data['map_type']) for map_type in had):
                    continue
                mapping = Mapping.persist_new(
                    {**data, 'parent': source, 'from_concept_url': f'{source.uri}concepts/{from_code}/'}, user)
                if mapping.errors:
                    logger.warning('Lookup mapping %s %s not made: %s', source.uri, from_code, mapping.errors)
                    continue
                created.append(mapping)
        return created

    @staticmethod
    def create_concepts(source, file, user):
        file = open(file, 'r')
        lines = file.readlines()
        created = False
        for line in lines:
            data = json.loads(line)
            mnemonic = data.pop('id', None)
            if not Concept.objects.filter(parent=source, mnemonic=mnemonic, is_latest_version=True).exists():
                data['mnemonic'] = mnemonic
                data['parent'] = source
                Concept.persist_new(data, user)
                if not created:
                    created = True
        if created:
            source.active_concepts = source.concepts_set.filter(is_latest_version=True).count()
            source.save()
        return created
