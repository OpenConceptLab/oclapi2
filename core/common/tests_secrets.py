import os
import subprocess
import sys
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, override_settings

from core.common.tests import OCLTestCase
from core.settings import get_secret_from_env, BASE_DIR
from core.users.models import UserProfile


class GetSecretFromEnvTest(SimpleTestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_development_falls_back_to_the_default(self):
        self.assertEqual(get_secret_from_env('SOME_SECRET', 'dev-default', True), 'dev-default')

    @patch.dict(os.environ, {'SOME_SECRET': ' unique '}, clear=True)
    def test_development_reads_the_environment(self):
        self.assertEqual(get_secret_from_env('SOME_SECRET', 'dev-default', True), 'unique')

    @patch.dict(os.environ, {'SOME_SECRET': 'unique'}, clear=True)
    def test_other_environments_read_the_environment(self):
        self.assertEqual(get_secret_from_env('SOME_SECRET', 'dev-default', False), 'unique')

    def test_other_environments_refuse_an_unset_blank_or_default_value(self):
        for env in [{}, {'SOME_SECRET': ''}, {'SOME_SECRET': '  '}, {'SOME_SECRET': 'dev-default'}]:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertIsNone(get_secret_from_env('SOME_SECRET', 'dev-default', False))


class SettingsSecretKeyTest(SimpleTestCase):
    @staticmethod
    def import_settings(**env):
        base = {key: value for key, value in os.environ.items() if key not in ['SECRET_KEY', 'ENVIRONMENT']}
        return subprocess.run(
            [sys.executable, '-c', 'import core.settings as s; print(s.SECRET_KEY)'],
            cwd=BASE_DIR, env={**base, **env}, capture_output=True, text=True, timeout=120, check=False)

    def test_production_without_a_secret_key_fails_to_start(self):
        result = self.import_settings(ENVIRONMENT='production')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SECRET_KEY must be set', result.stderr)

    def test_production_with_the_development_secret_key_fails_to_start(self):
        result = self.import_settings(ENVIRONMENT='production', SECRET_KEY=settings.DEV_SECRET_KEY)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SECRET_KEY must be set', result.stderr)

    def test_production_reads_the_secret_key_from_the_environment(self):
        result = self.import_settings(ENVIRONMENT='production', SECRET_KEY='a-unique-key')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], 'a-unique-key')

    def test_an_unset_or_blank_environment_needs_a_secret_key(self):
        for env in [{}, {'ENVIRONMENT': ''}]:
            with self.subTest(env=env):
                result = self.import_settings(**env)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn('SECRET_KEY must be set', result.stderr)

    def test_ci_falls_back_to_the_development_secret_key(self):
        result = self.import_settings(ENVIRONMENT='ci')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], settings.DEV_SECRET_KEY)


class SetupSuperuserCommandTest(OCLTestCase):
    @override_settings(API_SUPERUSER_PASSWORD='a-unique-password', API_SUPERUSER_TOKEN='a' * 40)
    def test_sets_ocladmin_password_and_token(self):
        call_command('setup_superuser')

        ocladmin = UserProfile.objects.get(username='ocladmin')
        self.assertTrue(ocladmin.check_password('a-unique-password'))
        self.assertEqual(ocladmin.get_token(), 'a' * 40)

    @override_settings(API_SUPERUSER_PASSWORD=None, API_SUPERUSER_TOKEN=None)
    def test_refuses_to_run_without_a_password_and_token(self):
        password = UserProfile.objects.get(username='ocladmin').password

        for args in [[], ['--check']]:
            with self.subTest(args=args), self.assertRaisesMessage(
                    CommandError,
                    'API_SUPERUSER_PASSWORD and API_SUPERUSER_TOKEN must be set to unique values unless ENVIRONMENT is '
                    'development, dev or ci.'
            ):
                call_command('setup_superuser', *args)

        self.assertEqual(UserProfile.objects.get(username='ocladmin').password, password)

    @override_settings(API_SUPERUSER_PASSWORD='a-unique-password', API_SUPERUSER_TOKEN=None)
    def test_refuses_to_run_without_a_token(self):
        with self.assertRaisesMessage(CommandError, 'API_SUPERUSER_TOKEN must be set'):
            call_command('setup_superuser', '--check')

    @override_settings(API_SUPERUSER_PASSWORD='a-unique-password', API_SUPERUSER_TOKEN='a' * 40)
    def test_check_writes_nothing(self):
        password = UserProfile.objects.get(username='ocladmin').password

        with patch('core.common.management.commands.setup_superuser.UserProfile.objects') as profiles:
            call_command('setup_superuser', '--check')

        profiles.get.assert_not_called()
        self.assertEqual(UserProfile.objects.get(username='ocladmin').password, password)
