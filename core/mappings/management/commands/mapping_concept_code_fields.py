from django.core.management import BaseCommand, CommandError
from elasticsearch import ApiError
from elasticsearch_dsl.connections import connections

from core.common.constants import HEAD
from core.mappings.documents import MappingDocument
from core.sources.models import Source

CODE_FIELDS = {'from_concept': 'from_concept_code', 'to_concept': 'to_concept_code'}
# the code is the first item of the stored [code, name] list; '' for no code, as the document writes it.
# The query's source terms are lowercase, so a doc of another source whose names differ only in case is left as is.
FILL_SCRIPT = (
    "if (params.sources != null && !params.sources.contains("
    "ctx._source.owner_type + '/' + ctx._source.owner + '/' + ctx._source.source)) { ctx.op = 'noop'; } "
    "else { for (entry in params.fields.entrySet()) { def value = ctx._source[entry.getKey()]; "
    "def code = value instanceof List ? (value.isEmpty() ? null : value[0]) : value; "
    "ctx._source[entry.getValue()] = code == null ? '' : code; } }"
)


class Command(BaseCommand):
    help = (
        f'Adds {", ".join(CODE_FIELDS.values())} (the codes the from_concept / to_concept filters match) to an '
        'existing mappings index, then checks it. Additive: nothing is reindexed. Run it before deploying the code '
        'that writes the fields: once a doc carries them, ES has mapped them dynamically, without the lowercase '
        'normalizer, and this can no longer apply. With --fill, it then copies each code into its field inside ES '
        '(an update by query of the docs that lack a field: no database reads), for every mapping or, with --source, '
        "for that source's. It starts an ES task and prints its id, unless --wait. Re-running is safe."
    )

    def add_arguments(self, parser):
        parser.add_argument('--check', action='store_true', help='Only check the mapping, changing nothing.')
        parser.add_argument('--index', help='The index (default: the mappings index).')
        parser.add_argument('--fill', action='store_true', help='Copy the codes into the fields of docs lacking them.')
        parser.add_argument(
            '--source', action='append', default=[],
            help='With --fill: only the mappings of this source, by its URL, for example /orgs/CIEL/sources/CIEL/. '
                 'Repeatable.')
        parser.add_argument('--slices', default='auto', help='ES slices for --fill (default: auto).')
        parser.add_argument(
            '--requests-per-second', type=float, help='Throttle --fill to this many docs a second (default: none).')
        parser.add_argument(
            '--wait', action='store_true', help='Wait for --fill to finish and print its counts (small runs only).')

    def handle(self, *args, **options):
        if options['check'] and options['fill']:
            raise CommandError('--check changes nothing: leave out --fill')
        if options['source'] and not options['fill']:
            raise CommandError('--source narrows --fill: add --fill')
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
        """How a doc of `source` reads in the fill script: owner type, owner and source as stored (case kept)."""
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

    def fill(self, es, index, sources, options):
        slices = options['slices']
        result = es.update_by_query(
            index=index, query=self.get_fill_query(sources),
            script={'source': FILL_SCRIPT, 'lang': 'painless', 'params': {
                'fields': CODE_FIELDS, 'sources': [self.get_source_key(source) for source in sources] or None}},
            conflicts='proceed', slices=int(slices) if str(slices).isdigit() else 'auto',
            requests_per_second=options['requests_per_second'],
            wait_for_completion=options['wait'], refresh=options['wait']
        )
        if options['wait']:
            self.stdout.write(
                f"{index}: {result.get('updated', 0)} of {result.get('total', 0)} docs filled, "
                f"{len(result.get('failures') or [])} failures, {result.get('noops', 0)} of other sources left as is")
        else:
            task = result['task']
            self.stdout.write(
                f'{index}: fill started as task {task}. Follow it with GET _tasks/{task}; '
                f'stop it with POST _tasks/{task}/_cancel')
