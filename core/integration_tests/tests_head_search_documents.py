from unittest.mock import patch

from django.test import tag

from core.common.tasks import handle_save
from core.common.tests import OCLAPITestCase
from core.concepts.documents import ConceptDocument
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory
from core.mappings.documents import MappingDocument
from core.mappings.models import Mapping
from core.orgs.models import Organization
from core.sources.tests.factories import OrganizationSourceFactory
from core.users.models import UserProfile


def index_now(row):
    """Tests skip what index() queues: index the row here instead, as the indexing worker would"""
    handle_save(row.app_name, row.model_name, row.id)


@tag('es')
class HeadSearchDocumentTest(OCLAPITestCase):
    """
    HEAD's own concept and mapping rows (the versioned objects) keep their search documents in step with the
    database through each API create, edit, retire and reactivate.
    """
    def setUp(self):
        super().setUp()
        for model in (Concept, Mapping):
            patcher = patch.object(model, 'index', autospec=True, side_effect=index_now)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.token = UserProfile.objects.filter(is_superuser=True).first().get_token()
        self.source = OrganizationSourceFactory(organization=Organization.objects.first())

    def request(self, method, url, data=None):
        with self.captureOnCommitCallbacks(execute=True):
            response = getattr(self.client, method)(
                url, data, HTTP_AUTHORIZATION='Token ' + self.token, format='json')
        self.assertIn(response.status_code, (200, 201, 204), response.data)
        return response

    def assert_concept_document_matches(self, concept_id, name, retired):
        head = Concept.objects.get(id=concept_id)
        document = ConceptDocument.get(id=head.id)
        self.assertEqual(head.preferred_locale.name, name)
        self.assertEqual(document.name, name)
        self.assertIs(head.retired, retired)
        self.assertIs(document.retired, retired)
        self.assertEqual(document.last_update, head.updated_at)

    def assert_mapping_document_matches(self, mapping_id, map_type, retired):
        head = Mapping.objects.get(id=mapping_id)
        document = MappingDocument.get(id=head.id)
        self.assertEqual(head.map_type, map_type)
        self.assertEqual(document.map_type, map_type)
        self.assertIs(head.retired, retired)
        self.assertIs(document.retired, retired)
        self.assertEqual(document.last_update, head.updated_at)

    def test_concept_document(self):
        payload = {
            'id': 'c1', 'concept_class': 'Procedure', 'datatype': 'None',
            'names': [{'locale': 'en', 'locale_preferred': True, 'name': 'first name', 'name_type': 'Fully Specified'}]
        }
        concept_id = self.request('post', self.source.concepts_url, payload).data['uuid']
        concept_id = Concept.objects.get(id=concept_id).versioned_object_id
        self.assert_concept_document_matches(concept_id, 'first name', False)
        url = Concept.objects.get(id=concept_id).uri

        payload['names'][0]['name'] = 'second name'
        self.request('put', url, {**payload, 'update_comment': 'renamed'})
        self.assert_concept_document_matches(concept_id, 'second name', False)

        self.request('delete', url, {'update_comment': 'retired'})
        self.assert_concept_document_matches(concept_id, 'second name', True)

        self.request('put', url + 'reactivate/', {'update_comment': 'reactivated'})
        self.assert_concept_document_matches(concept_id, 'second name', False)

    def test_mapping_document(self):
        from_concept = ConceptFactory(parent=self.source)
        to_concept = ConceptFactory(parent=self.source)
        mapping_id = self.request('post', self.source.mappings_url, {
            'map_type': 'same as', 'from_concept_url': from_concept.uri, 'to_concept_url': to_concept.uri
        }).data['uuid']
        mapping_id = Mapping.objects.get(id=mapping_id).versioned_object_id
        self.assert_mapping_document_matches(mapping_id, 'same as', False)
        url = Mapping.objects.get(id=mapping_id).uri

        self.request('put', url, {'map_type': 'narrower than'})
        self.assert_mapping_document_matches(mapping_id, 'narrower than', False)

        self.request('delete', url)
        self.assert_mapping_document_matches(mapping_id, 'narrower than', True)

        self.request('put', url + 'reactivate/', {'update_comment': 'reactivated'})
        self.assert_mapping_document_matches(mapping_id, 'narrower than', False)
