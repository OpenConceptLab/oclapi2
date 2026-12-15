import time

from django.core.management import BaseCommand, CommandError
from elasticsearch import ApiError
from elasticsearch.helpers import parallel_bulk, scan
from elasticsearch_dsl.connections import connections
from pydash import get

from core.common.constants import HEAD
from core.mappings.documents import MappingDocument
from core.sources.models import Source

CODE_FIELDS = {'from_concept': 'from_concept_code', 'to_concept': 'to_concept_code'}
SCANNED_FIELDS = [*CODE_FIELDS, 'owner_type', 'owner', 'source']
PROGRESS_EVERY = 100000  # docs


class Command(BaseCommand):
    help = (
        f'Adds {", ".join(CODE_FIELDS.values())} (the codes the from_concept / to_concept filters match) to an '
        'existing mappings index, then checks it. Additive: nothing is reindexed. Run it before deploying the code '
        'that writes the fields: once a doc carries them, ES has mapped them dynamically, without the lowercase '
        'normalizer, and this can no longer apply. With --fill, it then fills the fields of the docs that lack one, '
        'for every mapping or, with --source, for that source\'s: it reads each doc\'s stored codes from ES (no '
        'database reads) and writes them as the document would, a batch at a time, skipping a doc changed meanwhile. '
        'Re-running is safe.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--check', action='store_true', help='Only check the mapping, changing nothing.')
        parser.add_argument('--index', help='The index (default: the mappings index).')
        parser.add_argument('--fill', action='store_true', help='Fill the fields of the docs lacking one.')
        parser.add_argument(
            '--source', action='append', default=[],
            help='With --fill: only the mappings of this source, by its URL, for example /orgs/CIEL/sources/CIEL/. '
                 'Repeatable.')
        parser.add_argument(
            '--batch-size', type=int, default=1000, help='Docs read and written a request with --fill (default: 1000).')
        parser.add_argument(
            '--threads', type=int, default=4, help='Concurrent write requests with --fill (default: 4).')

    def handle(self, *args, **options):
        if options['check'] and options['fill']:
            raise CommandError('--check changes nothing: leave out --fill')
        if options['source'] and not options['fill']:
            raise CommandError('--source narrows --fill: add --fill')
        if options['batch_size'] < 1 or options['threads'] < 1:
            raise CommandError('--batch-size and --threads take 1 or more')
        index = options['index'] or MappingDocument._index._name  # pylint: disable=protected-access
        sources = [self.get_source(url) for url in options['source']]
        es = connections.get_connection()
        expected = self.get_expected_mappings()
        if not options['check']:
            try:
                es.indices.put_mapping(index=index, properties=expected)
            except ApiError as ex:
                raise CommandError(f'{index}: the mapping was not changed: {ex}') from ex

        properties = next(iter(es.indices.get_mapping(index=index).values()))['mappings'].get('properties', {})
        for field, mapping in expected.items():
            if properties.get(field) != mapping:
                raise CommandError(f'{index}: {field} is {properties.get(field) or "missing"}, expected {mapping}')
            self.stdout.write(f'{index}: {field} ok')

        if options['fill']:
            self.fill(es, index, sources, options)

    @staticmethod
    def get_expected_mappings():
        properties = MappingDocument._doc_type.mapping.to_dict()['properties']  # pylint: disable=protected-access
        return {field: properties[field] for field in CODE_FIELDS.values()}

    @staticmethod
    def get_source(url):
        source = Source.objects.filter(uri=url, version=HEAD).first()
        if not source:
            raise CommandError(f'{url}: no such source')
        return source

    @staticmethod
    def get_source_key(source):
        """How a doc of `source` reads: owner type, owner and source as stored (case kept)."""
        return f'{source.parent_resource_type}/{source.parent.mnemonic}/{source.mnemonic}'

    @staticmethod
    def get_fill_query(sources):
        query = {
            'bool': {
                'should': [{'bool': {'must_not': [{'exists': {'field': field}}]}} for field in CODE_FIELDS.values()],
                'minimum_should_match': 1
            }
        }
        if sources:
            query['bool']['filter'] = [{
                'bool': {
                    'should': [{
                        'bool': {
                            'filter': [
                                {'term': {'owner_type': source.parent_resource_type}},
                                {'term': {'owner': source.parent.mnemonic.lower()}},
                                {'term': {'source': source.mnemonic.lower()}},
                            ]
                        }
                    } for source in sources],
                    'minimum_should_match': 1
                }
            }]
        return query

    @staticmethod
    def get_codes(doc):
        """The code fields of a doc, from its stored [code, name] lists, as the document writes them."""
        codes = {}
        for field, code_field in CODE_FIELDS.items():
            value = doc.get(field)
            code = (value[0] if value else None) if isinstance(value, list) else value
            codes[code_field] = MappingDocument.get_code_filter_value(code)
        return codes

    def get_fill_actions(self, es, index, query, keys, counts, batch_size):  # pylint: disable=too-many-arguments
        """Runs on a bulk pool thread: no database reads here."""
        for hit in scan(es, index=index, query={'query': query}, size=batch_size,
                        _source=SCANNED_FIELDS, seq_no_primary_term=True):
            doc = hit['_source']
            if keys and f"{doc.get('owner_type')}/{doc.get('owner')}/{doc.get('source')}" not in keys:
                counts['other'] += 1
                continue
            yield {
                '_op_type': 'update', '_index': hit['_index'], '_id': hit['_id'], 'doc': self.get_codes(doc),
                'if_seq_no': hit['_seq_no'], 'if_primary_term': hit['_primary_term'],  # not over a newer doc
            }

    def fill(self, es, index, sources, options):
        counts = {'filled': 0, 'changed': 0, 'failed': 0, 'other': 0}
        started = time.monotonic()
        # the query's source terms are lowercase: a doc of a source whose names differ only in case is left as is
        keys = {self.get_source_key(source) for source in sources}
        results = parallel_bulk(
            es, self.get_fill_actions(es, index, self.get_fill_query(sources), keys, counts, options['batch_size']),
            thread_count=options['threads'], chunk_size=options['batch_size'],
            raise_on_error=False, raise_on_exception=False)
        for number, (ok, item) in enumerate(results, 1):
            if ok:
                counts['filled'] += 1
            elif get(item, 'update.status') == 409:  # indexed again meanwhile, with the fields
                counts['changed'] += 1
            else:
                counts['failed'] += 1
                self.stderr.write(f'{index}: {item}')
            if not number % PROGRESS_EVERY:
                self.stdout.write(f'{index}: {number} docs so far, {time.monotonic() - started:.0f}s')
        es.indices.refresh(index=index)
        self.stdout.write(
            f"{index}: {counts['filled']} docs filled in {time.monotonic() - started:.1f}s, "
            f"{counts['changed']} changed meanwhile, {counts['failed']} failures, "
            f"{counts['other']} of other sources left as is")
        if counts['failed']:
            raise CommandError(f"{index}: {counts['failed']} docs were not filled; re-run to retry them")
