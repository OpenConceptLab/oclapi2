import uuid

from django_elasticsearch_dsl.management.commands import search_index

from core.concepts.models import Concept
from core.mappings.models import Mapping
from core.repos.models import RepoCache


class Command(search_index.Command):
    """Drops the saved summaries of releases when the documents they were worked out from are rewritten or removed"""
    SUMMARY_MODELS = {Concept, Mapping}

    def handle(self, *args, **options):
        if not self.changes_summaries(options):
            return super().handle(*args, **options)
        refill = uuid.uuid4().hex
        RepoCache.start_index_refill(refill)
        try:
            return super().handle(*args, **options)
        finally:
            RepoCache.end_index_refill(refill)

    def changes_summaries(self, options):
        return options['action'] in ('populate', 'rebuild', 'delete') and not self.SUMMARY_MODELS.isdisjoint(
            self._get_models(options['models']))
