from unittest.mock import patch, Mock

from core.common.tests import OCLTestCase
from core.toggles.models import Toggle


class ToggleTest(OCLTestCase):
    def setUp(self):
        super().setUp()
        Toggle(name='qa-active-default-true',  qa=True, is_active=True, dev=False).save()
        Toggle(name='qa-default-active-false', qa=False, dev=False).save()
        Toggle(name='qa-inactive-default-true', qa=True, is_active=False, dev=False).save()
        Toggle(name='qa-inactive-false', qa=True, is_active=False, dev=False).save()
        Toggle(name='dev').save()

    @patch('core.toggles.models.settings', Mock(ENV='qa'))
    def test_all(self):
        qa_toggles = Toggle.all()

        self.assertTrue(qa_toggles.count() >= 3)
        toggle_names = list(qa_toggles.values_list('name', flat=True).order_by('-id'))
        for toggle in ['qa-default-active-false', 'qa-active-default-true', 'dev']:
            self.assertTrue(toggle in toggle_names)

    @patch('core.toggles.models.settings', Mock(ENV='qa'))
    def test_get(self):
        self.assertTrue(Toggle.get('qa-active-default-true'))
        self.assertFalse(Toggle.get('qa-active-active-false'))
        self.assertIsNone(Toggle.get('qa-inactive-default-true'))
        self.assertIsNone(Toggle.get('qa-inactive-false'))

    @patch('core.toggles.models.settings', Mock(ENV='qa'))
    def test_to_dict(self):
        toggle_dict = Toggle.to_dict()

        self.assertTrue(toggle_dict['qa-active-default-true'])
        self.assertFalse(toggle_dict['qa-default-active-false'])

    def test_expansion_marks_toggle_is_on_in_production(self):
        # the web app reads it: the API's own health work has EXPANSION_HEALTH_TOGGLE
        toggle = Toggle.objects.get(name='EXPANSION_MARKS_TOGGLE')  # as core/fixtures/toggles.json has it
        envs = ('dev', 'qa', 'demo', 'staging', 'who_staging', 'production')
        self.assertEqual([env for env in envs if getattr(toggle, env)], ['dev', 'qa', 'staging', 'production'])

    def test_fhir_workspace_toggle_is_on_in_production(self):
        toggle = Toggle.objects.get(name='FHIR_WORKSPACE_TOGGLE')  # as core/fixtures/toggles.json has it
        envs = ('dev', 'qa', 'demo', 'staging', 'who_staging', 'production')
        self.assertEqual([env for env in envs if getattr(toggle, env)], ['dev', 'qa', 'staging', 'production'])
