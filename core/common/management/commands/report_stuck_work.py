from django.core.management import BaseCommand

from core.tasks.utils import get_stuck_work_lines


class Command(BaseCommand):
    help = 'Lists the expansions processing and export tasks STARTED for over STUCK_WORK_SECONDS (default 1 hour)'

    def handle(self, *args, **options):
        lines = get_stuck_work_lines()
        for line in lines:
            self.stdout.write(line)
        if not lines:
            self.stdout.write('Nothing stuck.')
