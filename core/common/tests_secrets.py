import os
import subprocess
import sys
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command, CommandError
from django.db import IntegrityError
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

    def test_an_unset_or_blank_environment_counts_as_development(self):
        for env in [{}, {'ENVIRONMENT': ''}]:
            with self.subTest(env=env):
                result = self.import_settings(**env)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip().splitlines()[-1], settings.DEV_SECRET_KEY)

    def test_ci_falls_back_to_the_development_secret_key(self):
        result = self.import_settings(ENVIRONMENT='ci')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], settings.DEV_SECRET_KEY)


class SettingsEsSyncTest(SimpleTestCase):
    @staticmethod
    def get_es_sync(**env):
        base = {key: value for key, value in os.environ.items() if key not in ['SECRET_KEY', 'ENVIRONMENT', 'ES_SYNC']}
        result = subprocess.run(
            [sys.executable, '-c', 'import core.settings as s; print(s.ES_SYNC)'],
            cwd=BASE_DIR, env={**base, **env}, capture_output=True, text=True, timeout=120, check=True)
        return result.stdout.strip().splitlines()[-1]

    def test_follows_the_environment_when_unset(self):
        self.assertEqual(self.get_es_sync(ENVIRONMENT='production', SECRET_KEY='a-unique-key'), 'True')
        self.assertEqual(self.get_es_sync(ENVIRONMENT='production', SECRET_KEY='a-unique-key', ES_SYNC=''), 'True')
        self.assertEqual(self.get_es_sync(ENVIRONMENT='ci'), 'False')

    def test_overrides_the_environment_when_set(self):
        production = {'ENVIRONMENT': 'production', 'SECRET_KEY': 'a-unique-key'}
        self.assertEqual(self.get_es_sync(**production, ES_SYNC='false'), 'False')
        self.assertEqual(self.get_es_sync(ENVIRONMENT='ci', ES_SYNC='true'), 'True')
        self.assertEqual(self.get_es_sync(ENVIRONMENT='ci', ES_SYNC='TRUE'), 'True')


class StartScriptsTest(SimpleTestCase):
    SCRIPTS = ['startup.sh', 'start_celery_worker.sh', 'start_celery_beat.sh', 'start_flower.sh']

    @staticmethod
    def run_script(script, **env):
        base = {key: value for key, value in os.environ.items() if key != 'ENVIRONMENT'}
        return subprocess.run(
            ['bash', script], cwd=BASE_DIR, env={**base, **env}, capture_output=True, text=True, timeout=60,
            check=False)

    def test_refuse_an_unset_or_blank_environment(self):
        for script in self.SCRIPTS:
            for env in [{}, {'ENVIRONMENT': ''}, {'ENVIRONMENT': ' '}]:
                with self.subTest(script=script, env=env):
                    result = self.run_script(script, **env)

                    self.assertEqual(result.returncode, 1)
                    self.assertIn('ENVIRONMENT must be set', result.stderr)

    def test_the_shared_check_accepts_a_set_environment(self):
        result = self.run_script('require_environment.sh', ENVIRONMENT='production')

        self.assertEqual(result.returncode, 0, result.stderr)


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

    def test_refuses_a_token_shorter_than_22_or_longer_than_40_characters(self):
        password = UserProfile.objects.get(username='ocladmin').password

        for length in [21, 41]:
            for args in [[], ['--check']]:
                with self.subTest(length=length, args=args), override_settings(
                        API_SUPERUSER_PASSWORD='a-unique-password', API_SUPERUSER_TOKEN='a' * length
                ), self.assertRaisesMessage(CommandError, 'API_SUPERUSER_TOKEN must be 22 to 40 characters long.'):
                    call_command('setup_superuser', *args)

        self.assertEqual(UserProfile.objects.get(username='ocladmin').password, password)

    def test_accepts_a_token_of_22_to_40_characters(self):
        for length in [22, 40]:
            with self.subTest(length=length), override_settings(
                    API_SUPERUSER_PASSWORD='a-unique-password', API_SUPERUSER_TOKEN='c' * length):
                call_command('setup_superuser', '--check')
                call_command('setup_superuser')

                self.assertEqual(UserProfile.objects.get(username='ocladmin').get_token(), 'c' * length)

    @override_settings(API_SUPERUSER_PASSWORD='a-unique-password', API_SUPERUSER_TOKEN='a' * 40)
    def test_keeps_the_old_password_and_token_when_the_token_update_fails(self):
        call_command('setup_superuser')
        password = UserProfile.objects.get(username='ocladmin').password

        with override_settings(API_SUPERUSER_PASSWORD='another-password', API_SUPERUSER_TOKEN='b' * 40), patch(
                'core.users.models.Token.objects.create', side_effect=IntegrityError('boom')):
            with self.assertRaises(IntegrityError):
                call_command('setup_superuser')

        ocladmin = UserProfile.objects.get(username='ocladmin')
        self.assertEqual(ocladmin.password, password)
        self.assertEqual(ocladmin.get_token(), 'a' * 40)
