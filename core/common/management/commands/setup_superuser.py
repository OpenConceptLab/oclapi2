from django.conf import settings
from django.contrib.auth.models import Group
from django.core.management import BaseCommand, CommandError

from core.users.constants import SUPERADMIN_GROUP, STAFF_GROUP
from core.users.models import UserProfile


class Command(BaseCommand):
    help = "Set ocladmin's groups, password and token; with --check, only validate the settings"

    def add_arguments(self, parser):
        parser.add_argument(
            '--check', action='store_true', help='Validate the settings without writing to the database')

    def handle(self, *args, **options):
        missing = [name for name in ['API_SUPERUSER_PASSWORD', 'API_SUPERUSER_TOKEN'] if not getattr(settings, name)]
        if missing:
            raise CommandError(
                f'{" and ".join(missing)} must be set to unique values unless ENVIRONMENT is development, dev or ci.')
        if options['check']:
            return

        user = UserProfile.objects.get(username='ocladmin', is_superuser=True)
        user.groups.add(*Group.objects.filter(name__in=[SUPERADMIN_GROUP, STAFF_GROUP]))
        user.set_password(settings.API_SUPERUSER_PASSWORD)
        user.save()
        user.set_token(settings.API_SUPERUSER_TOKEN)
        user.save()
