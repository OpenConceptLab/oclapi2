"""
A FHIR create (POST) of a CodeSystem, ValueSet or ConceptMap saves HEAD, never released, and adds a version with the
resource's status (FhirRepositorySerializerMixin.as_unreleased_head). A FHIR update (PUT) saves onto HEAD and adds a
version. HEAD is the stored HEAD with what the resource says, whichever version the URL resolves, and the new version
is made from that HEAD (FhirRepositorySerializerMixin.update_head and as_new_version).
"""
from unittest.mock import Mock, patch

from django.utils import timezone

from core.collections.models import Collection
from core.collections.tests.factories import OrganizationCollectionFactory
from core.common.constants import HEAD, OPENMRS_VALIDATION_SCHEMA
from core.common.tests import OCLAPITestCase
from core.fhir.serializers import FhirRepositorySerializerMixin
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.sources.tests.factories import OrganizationSourceFactory
from core.users.tests.factories import UserProfileFactory

# what a version takes from its HEAD; website and extras aren't FHIR elements, so a FHIR resource never carries them
METADATA = ('name', 'full_name', 'description', 'website', 'publisher', 'purpose', 'canonical_url', 'extras')
RELEASED = {
    'description': 'As released', 'website': 'https://released.example', 'publisher': 'Released',
    'purpose': 'As released', 'extras': {'state': 'released'}
}
EDITED = {
    'description': 'Edited through the API', 'website': 'https://edited.example', 'publisher': 'Edited',
    'purpose': 'Edited through the API', 'extras': {'state': 'edited'}
}


class FhirUpdateOntoHeadTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.org = OrganizationFactory()
        self.org.members.add(self.user)
        for task in ('index_source_concepts', 'index_source_mappings'):
            patcher = patch(f'core.sources.models.{task}', Mock(__name__=task))
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def resource_types():
        """Each resource type, its repositories' factory and kind in the API, and what its resource must say"""
        return (
            ('CodeSystem', OrganizationSourceFactory, 'sources', {'content': 'fragment'}),
            ('ValueSet', OrganizationCollectionFactory, 'collections', {}),
            ('ConceptMap', OrganizationSourceFactory, 'sources', {}),
        )

    def request(self, method, url, data):
        return getattr(self.client, method)(
            url, data, HTTP_AUTHORIZATION='Token ' + self.user.get_token(), format='json')

    def released_then_edited(self, factory, kind):
        """
        A repository released as version 1, then its HEAD edited through the API (description, website, publisher,
        purpose, extras). Its HEAD, as stored.
        """
        head = factory(organization=self.org, canonical_url='http://example.org/fhir/edited', **RELEASED)
        factory(
            organization=self.org, mnemonic=head.mnemonic, canonical_url=head.canonical_url, name=head.name,
            full_name=head.full_name, version='1', released=True, **RELEASED)
        response = self.request('put', f'{self.org.uri}{kind}/{head.mnemonic}/', EDITED)
        self.assertEqual(response.status_code, 200, response.content)
        head.refresh_from_db()
        self.assertEqual({field: getattr(head, field) for field in EDITED}, EDITED)
        return head

    def fhir_update(self, head, resource_type, extra, **resource):
        """PUTs a version 2 that says its name, a title and a publisher, and nothing else HEAD has"""
        body = {
            'resourceType': resource_type, 'id': head.mnemonic, 'version': '2', 'status': 'active',
            'name': head.name, 'title': 'Retitled', 'publisher': 'Written through FHIR', **extra, **resource
        }
        return self.request('put', f'{self.org.uri}{resource_type}/{head.mnemonic}/', body)

    def created_head(self, kind, mnemonic):
        return {'sources': Source, 'collections': Collection}[kind].objects.get(
            organization=self.org, mnemonic=mnemonic, version=HEAD)

    def test_a_create_saves_head_unreleased_and_its_version_with_the_status_asked_for(self):
        """
        A create (POST) saves HEAD, which is never released, then a version with the resource's status. A released
        version is dated when the resource gives no date, as saving a released repository dates it; HEAD has that date.
        """
        for resource_type, _, kind, extra in self.resource_types():
            date = 'revisionDate' if resource_type == 'CodeSystem' else 'date'
            for status, released in (('active', True), ('draft', False)):
                with self.subTest(resource_type, status=status):
                    mnemonic = f'{resource_type}-{status}'.lower()
                    response = self.request('post', f'{self.org.uri}{resource_type}/', {
                        'resourceType': resource_type, 'id': mnemonic, 'version': '1', 'status': status,
                        'name': mnemonic, 'url': f'http://example.org/fhir/{mnemonic}', **extra})

                    self.assertEqual(response.status_code, 201, response.content)
                    self.assertEqual([response.data['status'], date in response.data], [status, released])
                    head = self.created_head(kind, mnemonic)
                    version = head.versions.get(version='1')
                    self.assertEqual([head.released, version.released], [False, released])
                    self.assertEqual(
                        [bool(version.revision_date), version.revision_date], [released, head.revision_date])

    def test_a_create_keeps_the_date_the_resource_gives(self):
        for resource_type, _, kind, extra in self.resource_types():
            with self.subTest(resource_type):
                mnemonic = f'{resource_type}-dated'.lower()
                response = self.request('post', f'{self.org.uri}{resource_type}/', {
                    'resourceType': resource_type, 'id': mnemonic, 'version': '1', 'status': 'active',
                    'name': mnemonic, 'url': f'http://example.org/fhir/{mnemonic}',
                    'revisionDate' if resource_type == 'CodeSystem' else 'date': '2020-01-02T03:04:05Z', **extra})

                self.assertEqual(response.status_code, 201, response.content)
                head = self.created_head(kind, mnemonic)
                self.assertEqual(
                    [head.revision_date.isoformat(), head.versions.get(version='1').revision_date.isoformat()],
                    ['2020-01-02T03:04:05+00:00'] * 2)

    def test_an_update_that_releases_a_version_with_no_date_dates_it(self):
        """
        HEAD undated, as an API create leaves it, and version 1 released and dated. An update to a released version 2
        that gives no date dates HEAD, so version 2 has that date, as a create does. A draft stays undated, and a date
        the resource gives is kept.
        """
        for resource_type, factory, _, extra in self.resource_types():
            date = 'revisionDate' if resource_type == 'CodeSystem' else 'date'
            for status, given, dated in (
                    ('active', None, True), ('draft', None, False), ('active', '2020-01-02T03:04:05Z', True)):
                with self.subTest(resource_type, status=status, given=given):
                    head = factory(organization=self.org, canonical_url='http://example.org/fhir/undated',
                                   revision_date=None)
                    factory(organization=self.org, mnemonic=head.mnemonic, canonical_url=head.canonical_url,
                            name=head.name, version='1', released=True, revision_date=timezone.now())
                    self.assertIsNone(head.revision_date)

                    response = self.fhir_update(head, resource_type, extra, status=status, **(
                        {date: given} if given else {}))

                    self.assertEqual(response.status_code, 200, response.content)
                    head.refresh_from_db()
                    version = head.versions.get(version='2')
                    self.assertEqual(version.released, status == 'active')
                    self.assertEqual(version.revision_date is not None, dated)
                    self.assertEqual(version.revision_date, head.revision_date)
                    if given:
                        self.assertEqual(version.revision_date.isoformat(), '2020-01-02T03:04:05+00:00')

    def test_an_update_refused_after_head_is_written_leaves_head_undated(self):
        """HEAD is dated only as the released version is made: an active ConceptMap whose mapping is refused, after
        HEAD is saved, makes no version and leaves HEAD's date as it was"""
        head = OrganizationSourceFactory(organization=self.org, canonical_url='http://example.org/fhir/refused',
                                         revision_date=None)
        OrganizationSourceFactory(organization=self.org, mnemonic=head.mnemonic, canonical_url=head.canonical_url,
                                  name=head.name, version='1', released=True, revision_date=timezone.now())
        target = OrganizationSourceFactory(organization=self.org, canonical_url='http://example.org/fhir/target')
        response = self.fhir_update(head, 'ConceptMap', {'group': [{
            'source': target.canonical_url, 'target': target.canonical_url,
            'element': [{'code': 'a', 'target': [{'code': 'b'}]}]}]})  # a target with no equivalence

        self.assertNotEqual(response.status_code, 200, response.content)
        self.assertNotIn(b'org_source_unique', response.content)
        head.refresh_from_db()
        self.assertEqual(head.full_name, 'Retitled')  # HEAD was written
        self.assertIsNone(head.revision_date)
        self.assertFalse(head.versions.filter(version='2').exists())

    def test_an_api_edit_to_head_survives_an_update_that_does_not_mention_it(self):
        for resource_type, factory, kind, extra in self.resource_types():
            with self.subTest(resource_type):
                head = self.released_then_edited(factory, kind)

                response = self.fhir_update(head, resource_type, extra)

                self.assertEqual(response.status_code, 200, response.content)
                head.refresh_from_db()
                self.assertEqual(
                    [head.description, head.website, head.purpose, head.extras],
                    [EDITED['description'], EDITED['website'], EDITED['purpose'], EDITED['extras']])
                release = head.versions.get(version='1')
                self.assertEqual([release.description, release.publisher], ['As released', 'Released'])

    def test_what_the_update_says_wins(self):
        for resource_type, factory, kind, extra in self.resource_types():
            with self.subTest(resource_type):
                head = self.released_then_edited(factory, kind)

                response = self.fhir_update(head, resource_type, extra, description='Described through FHIR')

                self.assertEqual(response.status_code, 200, response.content)
                head.refresh_from_db()
                self.assertEqual(
                    [head.full_name, head.publisher, head.description, head.version, head.released],
                    ['Retitled', 'Written through FHIR', 'Described through FHIR', HEAD, False])

    def test_the_new_version_is_made_from_head(self):
        for resource_type, factory, kind, extra in self.resource_types():
            with self.subTest(resource_type):
                head = self.released_then_edited(factory, kind)

                response = self.fhir_update(head, resource_type, extra)

                self.assertEqual(response.status_code, 200, response.content)
                head.refresh_from_db()
                version = head.versions.get(version='2')
                self.assertEqual(
                    {field: getattr(version, field) for field in METADATA},
                    {field: getattr(head, field) for field in METADATA})
                self.assertEqual([version.released, version.public_access], [True, head.public_access])
                self.assertEqual([version.website, version.extras], [EDITED['website'], EDITED['extras']])

    def test_the_new_version_is_the_latest_and_takes_none_of_head_s_tasks(self):
        """
        HEAD's row state isn't the version's: HEAD is never the latest version (each new version clears the flag on all
        its siblings, HEAD included), and HEAD's tasks and member counts are its own.
        """
        for resource_type, factory, kind, extra in self.resource_types():
            with self.subTest(resource_type):
                head = self.released_then_edited(factory, kind)
                type(head).objects.filter(id=head.id).update(
                    is_latest_version=False, _background_process_ids=['a-task-on-head'], active_concepts=20,
                    active_mappings=7)
                if kind == 'collections':  # a version that isn't expanded isn't counted when it's made
                    type(head).objects.filter(id=head.id).update(autoexpand=False)

                response = self.fhir_update(head, resource_type, extra)

                self.assertEqual(response.status_code, 200, response.content)
                version = head.versions.get(version='2')
                self.assertTrue(version.is_latest_version)
                self.assertNotIn('a-task-on-head', version._background_process_ids or [])  # pylint: disable=protected-access
                self.assertFalse(head.versions.get(version='1').is_latest_version)
                self.assertNotEqual(version.active_concepts, 20)
                self.assertNotEqual(version.active_mappings, 7)

    def test_a_supplement_s_concepts_are_written_in_head_s_language_when_it_says_none(self):
        """A supplement's display is its name in the code system's language (CodeSystemSupplementConceptSerializer)"""
        supplement = {'content_type': 'supplement', 'supplements': 'http://hl7.org/fhir/sid/icd-10'}
        head = self.released_then_edited(
            lambda **fields: OrganizationSourceFactory(**fields, **supplement, default_locale='en'), 'sources')
        type(head).objects.filter(id=head.id).update(default_locale='fr', supported_locales=['fr'])

        response = self.fhir_update(
            head, 'CodeSystem', {'content': 'supplement', 'supplements': supplement['supplements']},
            concept=[{'code': 'A00', 'display': 'Choléra'}])

        self.assertEqual(response.status_code, 200, response.content)
        concept = head.get_concepts_queryset().get(mnemonic='A00')
        self.assertEqual([(name.locale, name.name) for name in concept.names.all()], [('fr', 'Choléra')])

    def test_head_s_validation_schema_is_kept_when_the_release_has_another(self):
        """HEAD's schema, set since the release, with concepts: the update saves it as an API edit sending none does"""
        update_validation_schema = Mock(__name__='update_validation_schema')
        patcher = patch('core.common.models.update_validation_schema', update_validation_schema)
        patcher.start()
        self.addCleanup(patcher.stop)
        for resource_type, _, kind, extra in self.resource_types():
            if kind != 'sources':
                continue
            with self.subTest(resource_type):
                update_validation_schema.reset_mock()
                head = self.released_then_edited(OrganizationSourceFactory, kind)
                type(head).objects.filter(id=head.id).update(
                    custom_validation_schema=OPENMRS_VALIDATION_SCHEMA, active_concepts=1)

                response = self.fhir_update(head, resource_type, extra)

                self.assertEqual(response.status_code, 200, response.content)
                head.refresh_from_db()
                self.assertEqual(head.custom_validation_schema, OPENMRS_VALIDATION_SCHEMA)
                self.assertEqual(head.versions.get(version='2').custom_validation_schema, OPENMRS_VALIDATION_SCHEMA)
                update_validation_schema.apply_async.assert_not_called()  # a FHIR update can't change the schema

    @staticmethod
    def edited_first(model):
        """as_new_version, run after an edit to HEAD commits"""
        as_new_version = FhirRepositorySerializerMixin.as_new_version

        def edited(head, instance, validated_data):
            model.objects.filter(id=head.id).update(description='Edited meanwhile', purpose='Meanwhile', retired=True)
            return as_new_version(head, instance, validated_data)
        return edited

    def test_the_new_version_is_made_from_head_as_stored_once_the_update_wrote_it(self):
        """An edit to HEAD after the update saved it and before the version is made: the version is HEAD as it is then,
        not a mix of the update's values and HEAD's"""
        for resource_type, factory, kind, extra in self.resource_types():
            with self.subTest(resource_type):
                head = self.released_then_edited(factory, kind)
                with patch.object(
                        FhirRepositorySerializerMixin, 'as_new_version', staticmethod(self.edited_first(type(head)))):
                    response = self.fhir_update(head, resource_type, extra, description='Described through FHIR')

                self.assertEqual(response.status_code, 200, response.content)
                version = head.versions.get(version='2')
                self.assertEqual([version.description, version.purpose], ['Edited meanwhile', 'Meanwhile'])
                self.assertEqual([version.released, version.retired], [True, False])  # the update's status, active
