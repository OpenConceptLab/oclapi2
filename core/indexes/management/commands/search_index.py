import uuid

from django_elasticsearch_dsl.management.commands import search_index

from core.repos.models import RepoCache


class Command(search_index.Command):
    """Drops the saved summaries of releases when the documents they were worked out from are rewritten or removed"""
    def handle(self, *args, **options):
        if options['action'] not in ('populate', 'rebuild', 'delete'):
            return super().handle(*args, **options)
        refill = uuid.uuid4().hex
        RepoCache.start_index_refill(refill)
        try:
            return super().handle(*args, **options)
        finally:
            RepoCache.end_index_refill(refill)
