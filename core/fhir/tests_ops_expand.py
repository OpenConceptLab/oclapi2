"""
ValueSet/$expand (SVCM ITI-97, FHIR R4 $expand) at the global base /fhir/ and at owner bases, GET and POST, at the type
and instance levels, with the URL registry toggle off and on: the value set version resolved as core.fhir.resolve does;
a page of its default stored expansion, never computed or saved; contains with each member's system, version, code,
display and inactive flag; total, offset, the inputs echoed and used-codesystem; count, offset, activeOnly, filter,
displayLanguage and includeDesignations; errors as OperationOutcomes with the IG's tx-issue-type codes; members of
code systems the caller isn't shown leave no trace; a fixed number of queries. OpenConceptLab/ocl_online#451.
"""
import json
import random
import re
from itertools import compress, product
from threading import Thread
from types import SimpleNamespace
from urllib.parse import quote

from django.db import connection, transaction
from django.db.models import F
from django.test.utils import CaptureQueriesContext, override_settings
from django.utils import timezone
from lxml import etree
from mock.mock import patch
from rest_framework.test import APIClient

from core.collections.models import Collection, CollectionReference, ConceptMembership, Expansion
from core.collections.tests.factories import ExpansionFactory
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase, OCLAPITransactionTestCase
from core.concepts.models import Concept
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.engine.operations import timed_answer
from core.fhir.ops.expand import Expander, Row
from core.fhir.outcomes import MESSAGE_ID_EXTENSION, TX_ISSUE_TYPE_SYSTEM
from core.fhir.resolve import FhirResolver
from core.fhir.search import within_search_timeout
from core.fhir.tests_ops_lookup import CIEL, FEVERS, HIV, NEWEST_PRIVATE, OpsCorpusMixin, REST, name
from core.fhir.tests_search import collection, source
from core.fhir.xml import from_xml
from core.orgs.tests.factories import OrganizationFactory
from core.sources.models import Source
from core.url_registry.factories import GlobalURLRegistryFactory
from core.url_registry.tests_resolution import set_registry_toggle

UNKNOWN_VALUE_SET = 'http://example.org/ocl-fhir-conformance/unknown-valueset'
PINNED = 'https://example.org/fhir/ValueSet/pinned'
DRAFTS = 'https://example.org/fhir/ValueSet/drafts'
MOVED = 'https://example.org/fhir/ValueSet/moved'
GONE = 'https://example.org/fhir/ValueSet/gone'
DRAFT_ONLY = 'http://example.org/fhir/CodeSystem/head-only'
INFECTIOUS = {'system': CIEL, 'version': 'v2', 'code': '117053', 'display': 'Infectious enteritis'}
RETIRED = {'system': CIEL, 'version': 'v2', 'code': '103', 'display': 'HIV antibody', 'inactive': True}
BATCH = {'system': REST, 'version': '4.0.1', 'code': 'batch'}
PRIVATE = {'system': HIV, 'version': 'v1', 'code': 'P1', 'display': 'Private code'}
USED = [f'{REST}|4.0.1', f'{CIEL}|v2']
OLD_URL = 'http://example.org/fhir/CodeSystem/renamed-old'
NEW_URL = 'http://example.org/fhir/CodeSystem/renamed'


def used(*systems):
    return [{'name': 'used-codesystem', 'valueUri': system} for system in systems]


def issues_of(response):
    """An OperationOutcome's issues as severity|code|tx-issue-type|expression|message id."""
    return [
        '|'.join([item['severity'], item['code'], item['details']['coding'][0]['code'],
                  ','.join(item.get('expression', [])),
                  ','.join(e['valueString'] for e in item.get('extension', []) if e['url'] == MESSAGE_ID_EXTENSION)])
        for item in response.data['issue']]


def name_matches(queries):
    """The statements that match a filter against concept names."""
    return [query['sql'] for query in queries if re.search(r'\."name"(::text)? ~\*', query['sql'])]


class ExpandCases(OpsCorpusMixin):
    def expand(self, base='/fhir', user=None, **params):
        return self.get('$expand', base=base, user=user, resource='ValueSet', **params)

    def post_expand(self, parameters, base='/fhir', user=None):
        return self.post('$expand', parameters, base=base, user=user, resource='ValueSet')

    def expansion(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['resourceType'], 'ValueSet')
        return response.data['expansion']

    def register(self, url, owner):
        if self.registry:
            GlobalURLRegistryFactory(url=url, namespace=owner.uri)

    # the route, the envelope and the members

    def test_a_value_set_version_named_with_a_path_takes_its_repository_canonical(self):
        draft = collection(self.acme, 'fevers', 'v2')
        expansion = ExpansionFactory(mnemonic='autoexpand-v2', collection_version=draft)
        draft.expansion_uri = expansion.uri
        draft.save()

        for params in ({'url': '/orgs/Acme/ValueSet/fevers/', 'valueSetVersion': 'v2'},
                       {'url': '/orgs/Acme/ValueSet/fevers/v2/'}):
            response = self.expand(**params)

            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual((response.data['url'], response.data['version']), (FEVERS, 'v2'))

    def test_a_type_level_get_answers_the_value_set_with_its_stored_expansion(self):
        response = self.expand(url=FEVERS)

        expansion = self.expansion(response)
        self.assertEqual((response.data['url'], response.data['version'], response.data['id']),
                         (FEVERS, 'v1', str(self.fevers_v1.id)))
        self.assertEqual(response.data['status'], 'active')
        self.assertNotIn('compose', response.data)
        self.assertEqual(expansion['identifier'], self.fevers_v1.expansion_uri)
        self.assertIn('timestamp', expansion)
        self.assertEqual((expansion['total'], expansion['offset']), (3, 0))
        self.assertEqual(expansion['parameter'], used(*USED))
        self.assertEqual(expansion['contains'], [INFECTIOUS, RETIRED, BATCH])
        self.assertEqual(self.expand(url=FEVERS, valueSetVersion='v1').content, response.content)
        self.assertEqual(self.expand(url=f'{FEVERS}|v1').content, response.content)
        self.assertEqual(self.client_for().get('/fhir/ValueSet/$expand/', {'url': FEVERS}).content, response.content)

    def test_a_post_answers_as_a_get_does(self):
        response = self.expand(url=FEVERS, count='2', activeOnly='true')
        for parameters in (
                [{'name': 'url', 'valueUri': FEVERS}, {'name': 'count', 'valueInteger': 2},
                 {'name': 'activeOnly', 'valueBoolean': True}],
                [{'name': 'url', 'valueString': FEVERS}, {'name': 'count', 'valueString': '2'},
                 {'name': 'activeOnly', 'valueString': 'true'}]):
            posted = self.post_expand(parameters)
            self.assertEqual((posted.status_code, posted.content), (response.status_code, response.content))

    def test_an_owner_base_shows_the_callers_private_members(self):
        expansion = self.expansion(self.expand(base='/orgs/Acme', user=self.moh_member, url=FEVERS))
        self.assertEqual(expansion['total'], 4)
        self.assertEqual(expansion['contains'], [INFECTIOUS, RETIRED, BATCH, PRIVATE])
        self.assertEqual(expansion['parameter'], used(f'{REST}|4.0.1', f'{HIV}|v1', f'{CIEL}|v2'))
        for base, user in (('/fhir', self.moh_member), ('/orgs/Acme', None), ('/orgs/Acme', self.outsider)):
            self.assertEqual(self.expansion(self.expand(base=base, user=user, url=FEVERS))['total'], 3, (base, user))

    # paging, activeOnly, filter and the echo

    def test_count_and_offset_page_the_members(self):
        first = self.expansion(self.expand(url=FEVERS, count='2', offset='0'))
        second = self.expansion(self.expand(url=FEVERS, count='2', offset='2'))
        self.assertEqual((first['total'], first['offset'], first['contains']), (3, 0, [INFECTIOUS, RETIRED]))
        self.assertEqual((second['total'], second['offset'], second['contains']), (3, 2, [BATCH]))
        self.assertEqual(first['parameter'], [
            {'name': 'offset', 'valueInteger': 0}, {'name': 'count', 'valueInteger': 2}, *used(*USED)])
        past = self.expansion(self.expand(url=FEVERS, offset='10'))
        self.assertEqual((past['total'], past['offset'], 'contains' in past), (3, 10, False))

    def test_count_0_answers_the_total_alone(self):
        expansion = self.expansion(self.expand(url=FEVERS, count='0'))
        self.assertEqual(expansion['total'], 3)
        self.assertNotIn('contains', expansion)
        self.assertEqual(expansion['parameter'], [{'name': 'count', 'valueInteger': 0}, *used(*USED)])

    def test_count_is_at_most_1000(self):
        expansion = self.expansion(self.expand(url=FEVERS, count='5000'))
        self.assertEqual(expansion['parameter'][0], {'name': 'count', 'valueInteger': 1000})
        self.assertEqual(len(expansion['contains']), 3)
        for params in ({'count': '5000'}, {}, {'activeOnly': 'true'}):  # at most the cap, always
            with override_settings(FHIR_EXPAND_MAX_COUNT=2), patch.object(
                    Expander, 'page', autospec=True, side_effect=Expander.page) as page:
                expansion = self.expansion(self.expand(url=FEVERS, **params))
            self.assertEqual((len(page.call_args.args[1]), len(expansion['contains'])), (2, 2), params)

    def test_the_total_and_page_are_of_the_rows_used_reads(self):
        """The expansion is walked once (Expander.rows): no statement counts its rows or chooses the page,
        with activeOnly or a filter either"""
        def answered(**params):
            with CaptureQueriesContext(connection) as context:
                expansion = self.expansion(self.expand(url=FEVERS, **params))
            counted = [query['sql'] for query in context.captured_queries
                       if query['sql'].startswith('SELECT COUNT(*)') and 'FROM "concepts"' in query['sql']]
            paged = [query['sql'] for query in context.captured_queries if re.search(r'\bOFFSET\b', query['sql'])]
            return expansion, counted, paged
        codes = [row.mnemonic for row in sorted((self.infectious, self.retired, self.batch), key=lambda row: row.id)]
        for offset, count in product(range(5), range(4)):
            with self.subTest(offset=offset, count=count):
                expansion, counted, paged = answered(offset=str(offset), count=str(count))
                self.assertEqual(expansion['total'], 3)
                self.assertEqual([member['code'] for member in expansion.get('contains', [])],
                                 codes[offset:offset + count])
                self.assertEqual((counted, paged), ([], []))
        expansion, counted, paged = answered(activeOnly='true', offset='1', count='1')
        self.assertEqual((expansion['total'], counted, paged), (2, [], []))
        self.assertEqual(expansion['contains'], [BATCH])
        expansion, counted, paged = answered(filter='infect')
        self.assertEqual((expansion['total'], expansion['contains'], counted), (1, [INFECTIOUS], []))

    def test_active_only_leaves_retired_members_out(self):
        expansion = self.expansion(self.expand(url=FEVERS, activeOnly='true'))
        self.assertEqual((expansion['total'], expansion['contains']), (2, [INFECTIOUS, BATCH]))
        self.assertEqual(expansion['parameter'][0], {'name': 'activeOnly', 'valueBoolean': True})
        self.assertEqual(expansion['parameter'][1:], used(*USED))  # used-codesystem: the whole value set's
        self.assertEqual(self.expansion(self.expand(url=FEVERS, activeOnly='false'))['total'], 3)

    def test_a_filter_keeps_members_with_a_word_starting_with_each_of_its_words(self):
        for text, members in (('infect', [INFECTIOUS]), ('INFECT', [INFECTIOUS]), ('entérite', [INFECTIOUS]),
                              ('origin enteritis', [INFECTIOUS]), ('bat', [BATCH]), ('10', [RETIRED]),
                              ('hiv', [RETIRED]), ('fect', []), ('antibody enteritis', []), ('', [INFECTIOUS, RETIRED,
                                                                                                   BATCH])):
            expansion = self.expansion(self.expand(url=FEVERS, filter=text))
            self.assertEqual((expansion['total'], expansion.get('contains', [])), (len(members), members), text)
        expansion = self.expansion(self.expand(url=FEVERS, filter='infect', activeOnly='true', count='1'))
        self.assertEqual(expansion['parameter'], [
            {'name': 'filter', 'valueString': 'infect'}, {'name': 'activeOnly', 'valueBoolean': True},
            {'name': 'count', 'valueInteger': 1}, *used(*USED)])

    def test_a_filter_matches_a_word_in_a_name_longer_than_a_btree_entry(self):
        """A name too long for a btree entry, even compressed, is saved, and a filter still matches its words."""
        text = random.Random(564).randbytes(3000).hex()  # 3,000 bytes of entropy: no compression fits 2,704
        self.fevers_v1.expansion.concepts.add(ConceptFactory(
            parent=self.ciel, mnemonic='long', sources=[self.ciel_v1, self.ciel_v2],
            names=[name(f'{text} Zebrafish', preferred=True)]))
        expansion = self.expansion(self.expand(url=FEVERS, filter='zebrafish'))
        self.assertEqual((expansion['total'], [member['code'] for member in expansion['contains']]), (1, ['long']))

    def test_display_language_and_designations(self):
        expansion = self.expansion(self.expand(url=FEVERS, displayLanguage='fr', includeDesignations='true', count='1'))
        member = expansion['contains'][0]
        self.assertEqual(member['display'], 'Entérite infectieuse')
        self.assertEqual(sorted((item['language'], item['value']) for item in member['designation']), [
            ('en', 'Enteritis of infectious origin'), ('en', 'Infectious enteritis'), ('es', 'enteritis infecciosa'),
            ('fr', 'Entérite infectieuse')])
        self.assertEqual(expansion['parameter'][:2], [
            {'name': 'displayLanguage', 'valueCode': 'fr'}, {'name': 'includeDesignations', 'valueBoolean': True}])
        self.assertNotIn('designation', self.expansion(self.expand(url=FEVERS))['contains'][0])

    def test_languages_are_bcp_47_tags_and_display_language_takes_either_spelling(self):
        """OCL's pt_BR is pt-BR in FHIR; displayLanguage finds it by either spelling, in any case (ocl_issues#3031)."""
        ConceptNameFactory(concept=self.infectious, name='Enterite infecciosa', locale='pt_BR', locale_preferred=True)

        for language in ('pt-BR', 'pt_br'):
            expansion = self.expansion(
                self.expand(url=FEVERS, displayLanguage=language, includeDesignations='true', count='1'))
            self.assertEqual(expansion['contains'][0]['display'], 'Enterite infecciosa', language)
        self.assertEqual(
            sorted({item['language'] for item in expansion['contains'][0]['designation']}), ['en', 'es', 'fr', 'pt-BR'])

    # versions: only releases the caller is shown

    def test_a_members_version_is_the_release_the_expansion_pins_then_evaluated_then_newest(self):
        pinned = collection(self.acme, 'pinned', 'v1', released=True, canonical_url=PINNED)
        collection(self.acme, 'pinned', canonical_url=PINNED)
        expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=pinned)
        expansion.concepts.add(self.infectious, self.older)  # 117053 in CIEL v1 and v2, 999 in v1 only
        expansion.explicit_source_versions.add(self.ciel_v1)
        expansion.evaluated_source_versions.add(self.ciel_v2)
        pinned.expansion_uri = expansion.uri
        pinned.save()
        self.register(PINNED, self.acme)

        answer = self.expansion(self.expand(url=PINNED))
        self.assertEqual([(member['code'], member['version']) for member in answer['contains']],
                         [('117053', 'v1'), ('999', 'v1')])
        self.assertEqual(answer['parameter'], used(f'{CIEL}|v1'))
        expansion.explicit_source_versions.clear()
        answer = self.expansion(self.expand(url=PINNED))
        self.assertEqual([(member['code'], member['version']) for member in answer['contains']],
                         [('117053', 'v2'), ('999', 'v1')])
        self.assertEqual(answer['parameter'], used(f'{CIEL}|v1', f'{CIEL}|v2'))
        expansion.evaluated_source_versions.clear()
        self.assertEqual([member['version'] for member in self.expansion(self.expand(url=PINNED))['contains']],
                         ['v2', 'v1'])  # the newest release holding it

    def test_an_expansion_s_releases_read_at_once_are_those_each_member_is_shown_with(self):
        """Expander.rows, all of an expansion's rows in one statement, picks for each what release() does:
        the explicit pin, then one evaluated, then the newest, of the live releases the caller is shown"""
        expansion = self.fevers_v1.expansion
        newest = Concept.objects.filter(parent=self.newest_private, mnemonic='N1').first()  # public v1, private v2
        expansion.concepts.add(self.older, newest)
        found = set()
        for explicit, evaluated in (((), ()), ((self.ciel_v1,), ()), ((), (self.ciel_v1,)),
                                    ((self.ciel_v1,), (self.ciel_v2,)), ((self.ciel_v2,), (self.ciel_v1,)),
                                    ((self.ciel_v1, self.ciel_v2), ()), ((), (self.ciel_v1, self.ciel_v2)),
                                    ((self.newest_private_v2, self.ciel_v1), (self.ciel_v1, self.hiv_v1))):
            expansion.explicit_source_versions.set(explicit)
            expansion.evaluated_source_versions.set(evaluated)
            for base, user in (({}, None), ({}, self.outsider), ({'org': 'MOH'}, self.moh_member),
                               ({'org': 'Acme'}, self.admin)):
                expander = Expander.__new__(Expander)
                expander.expansion, expander.resolver = expansion, FhirResolver(base, user)
                each = dict(expander.shown_rows().annotate(release=expander.release()).values_list('id', 'release'))
                at_once = {row.id: row.release for row in expander.rows if row.release}
                self.assertEqual(at_once, {member: release for member, release in each.items() if release}, (
                    explicit, evaluated, base, user))
                found |= {(member, release['version']) for member, release in at_once.items()}
        self.assertTrue({(self.infectious.id, 'v1'), (self.infectious.id, 'v2'), (newest.id, 'v1'),
                         (newest.id, 'v2'), (self.private_code.id, 'v1')} <= found, found)  # each pick was met

    def test_a_version_is_only_a_release_the_caller_is_shown_never_head(self):
        drafts = OrganizationFactory(mnemonic='Drafts')
        head_only = source(drafts, 'head-only', canonical_url=DRAFT_ONLY)
        value_set = collection(self.acme, 'drafts', 'v1', released=True, canonical_url=DRAFTS)
        collection(self.acme, 'drafts', canonical_url=DRAFTS)
        expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=value_set)
        newest = Concept.objects.filter(parent=self.newest_private, mnemonic='N1').first()  # in public v1, private v2
        expansion.concepts.add(
            ConceptFactory(parent=head_only, mnemonic='D1', names=[name('D one', preferred=True)]), newest)
        expansion.explicit_source_versions.add(head_only, self.newest_private_v2)
        value_set.expansion_uri = expansion.uri
        value_set.save()
        self.register(DRAFTS, self.acme)

        answer = self.expansion(self.expand(url=DRAFTS))
        self.assertEqual(answer['contains'], [  # N1 is the older concept
            {'system': NEWEST_PRIVATE, 'version': 'v1', 'code': 'N1', 'display': 'N one'},
            {'system': DRAFT_ONLY, 'code': 'D1', 'display': 'D one'}])
        self.assertEqual(answer['parameter'], used(DRAFT_ONLY, f'{NEWEST_PRIVATE}|v1'))
        staff = self.expansion(self.expand(base='/orgs/Acme', user=self.admin, url=DRAFTS))
        self.assertIn(f'{NEWEST_PRIVATE}|v2', [item['valueUri'] for item in staff['parameter']])

    def test_head_is_expanded_only_when_named(self):
        """HEAD's own stored expansion answers when valueSetVersion names HEAD; the default stays the release."""
        head_expansion = ExpansionFactory(mnemonic='autoexpand-HEAD', collection_version=self.fevers)
        head_expansion.concepts.add(self.infectious)
        self.fevers.expansion_uri = head_expansion.uri
        self.fevers.save()
        response = self.expand(url=FEVERS, valueSetVersion='HEAD')
        self.assertEqual((response.data['version'], self.expansion(response)['contains']), ('HEAD', [INFECTIOUS]))
        self.assertEqual(self.expansion(self.expand(url=FEVERS))['total'], 3)

    def test_a_member_of_a_code_system_without_a_canonical_url_is_named_by_its_path(self):
        local = source(self.acme, 'local', canonical_url=None)
        local_v1 = source(self.acme, 'local', 'v1', released=True, canonical_url=None)
        self.fevers_v1.expansion.concepts.add(ConceptFactory(
            parent=local, mnemonic='L1', sources=[local_v1], names=[name('Local one', preferred=True)]))
        answer = self.expansion(self.expand(url=FEVERS, filter='local'))
        self.assertEqual(answer['contains'], [
            {'system': '/orgs/Acme/CodeSystem/local/', 'version': 'v1', 'code': 'L1', 'display': 'Local one'}])
        self.assertIn('/orgs/Acme/CodeSystem/local/|v1', [item.get('valueUri') for item in answer['parameter']])

    def test_deleted_concepts_and_releases_are_gone(self):
        deleted = ConceptFactory(parent=self.ciel, mnemonic='555', sources=[self.ciel_v2], is_active=False,
                                 names=[name('Deleted', preferred=True)])
        self.fevers_v1.expansion.concepts.add(deleted)
        self.assertEqual(self.expansion(self.expand(url=FEVERS))['total'], 3)
        self.rest_v1.is_active = False
        self.rest_v1.save()
        answer = self.expansion(self.expand(url=FEVERS))
        self.assertEqual(answer['contains'][2], {'system': REST, 'code': 'batch'})
        self.assertEqual(answer['parameter'], used(REST, f'{CIEL}|v2'))

    def test_a_filter_matches_the_words_of_a_code_as_fhir_spells_it(self):
        """filter matches a stored code by its decoded words, ignoring case, non-ASCII letters too: never by the
        characters of an escape, and a word starts after an encoded character only when that character, decoded, isn't
        a word character (Codex F1.2, F2.1)."""
        codes = {'ND53.Y%26XK70': 'Encoded', quote('café'): 'Coffee shop', quote('caféine'): 'Stimulant',
                 quote('été'): 'Summer', quote('QX–ZZ9'): 'Range', '50%off': 'Discount', '%FFyy': 'Replacement',
                 quote('cm.²'): 'Area'}
        for code, display in codes.items():
            self.fevers_v1.expansion.concepts.add(ConceptFactory(
                parent=self.ciel, mnemonic=code, sources=[self.ciel_v2], names=[name(display, preferred=True)]))
        for text, decoded in (
                ('26', []), ('c3', []), ('A9', []), ('80', []),  # the characters of an escape
                ('CAFÉ', ['café', 'caféine']), ('Café', ['café', 'caféine']), ('ÉTÉ', ['été']),  # case, non-ASCII too
                ('CAFÉINE', ['caféine']), ('ine', []), ('té', []),  # é is a word character: no word starts after it
                ('zz9', ['QX–ZZ9']), ('XK70', ['ND53.Y&XK70']),  # – and & are not
                ('ND53.Y&XK70', ['ND53.Y&XK70']), ('xk', ['ND53.Y&XK70']), ('Y&XK', ['ND53.Y&XK70']),  # decoded, whole
                ('encoded', ['ND53.Y&XK70']), ('K70', []),  # by a name; a word's middle
                ('CAF', ['café', 'caféine']),
                ('off', ['50%off']), ('yy', ['\ufffdyy']),  # a % that is no escape; a byte that is no character
                ('²', []), ('cm', ['cm.²'])):  # \m, as for names: ² is no word character to Postgres
            with self.subTest(text):
                expansion = self.expansion(self.expand(url=FEVERS, filter=text))
                self.assertEqual([member['code'] for member in expansion.get('contains', [])], decoded)
                self.assertEqual(expansion['total'], len(decoded))

    def test_a_members_system_is_its_releases_own_canonical_url(self):
        """A release with a canonical URL of its own names its members' system, else its repository's does, in contains
        and in used-codesystem (Codex F1.3; search and read follow the same rule)."""
        renamed = source(self.acme, 'renamed', canonical_url=NEW_URL)
        old = source(self.acme, 'renamed', 'v1', released=True, canonical_url=OLD_URL)
        plain = source(self.acme, 'renamed', 'v2', released=True, canonical_url=None)
        for code, sources in (('R1', [old]), ('R2', [plain]), ('R3', [])):
            self.fevers_v1.expansion.concepts.add(ConceptFactory(
                parent=renamed, mnemonic=code, sources=sources, names=[name(f'Renamed {code}', preferred=True)]))
        answer = self.expansion(self.expand(url=FEVERS, filter='renamed'))
        self.assertEqual([(member['system'], member.get('version'), member['code']) for member in answer['contains']], [
            (OLD_URL, 'v1', 'R1'), (NEW_URL, 'v2', 'R2'), (NEW_URL, None, 'R3')])
        self.assertEqual([item['valueUri'] for item in answer['parameter'] if item['name'] == 'used-codesystem'],
                         sorted([*USED, f'{OLD_URL}|v1', f'{NEW_URL}|v2', NEW_URL]))

    # what the caller isn't shown leaves no trace

    def sent(self, requests):
        """{(method, path, params, caller): (status, bytes, statements run, ids and numbers normalised)}, for each of
        requests' (method, path, params, callers). A list of version ids is normalised whatever its length, as its ids
        are only of versions the caller is shown (version_ids)."""
        answers = {}
        for method, path, params, callers in requests:
            for who, user in callers:
                with CaptureQueriesContext(connection) as context:
                    if method == 'GET':
                        response = self.client_for(user).get(path, params)
                    else:
                        response = self.client_for(user).post(
                            path, json.dumps({'resourceType': 'Parameters', 'parameter': params}),
                            content_type='application/fhir+json')
                answers[(method, path, json.dumps(params), who)] = (
                    response.status_code, response.content,
                    [re.sub(r'(source_id|parent_id)" IN \([-N, ]+\)', r'\1" IN (N)',
                            re.sub(r'\b\d+\b', 'N', query['sql'])) for query in context.captured_queries])
        return answers

    def version_ids(self, user=None, **params):
        """The ids of code system versions that $expand's statements list for the caller"""
        with CaptureQueriesContext(connection) as context:
            self.expand(url=FEVERS, user=user, **params)
        return {int(number) for query in context.captured_queries
                for _, listed in re.findall(r'(source_id|parent_id)" IN \(([-\d, ]+)\)', query['sql'])
                for number in listed.split(',')} - {-1}

    def assert_same_when_missing(self, hidden, missing, bytes_only=lambda key: False):
        """The two worlds' answers are alike in status and bytes, and in the statements run, except for the requests
        bytes_only(key) names (statements that resolve() itself runs differently, outside this operation)."""
        self.assertEqual(hidden.keys(), missing.keys())
        for key, (status, content, statements) in hidden.items():
            self.assertEqual((status, content), missing[key][:2], key)
            if not bytes_only(key):
                self.assertEqual(statements, missing[key][2], key)

    def test_a_member_the_caller_is_not_shown_leaves_no_trace(self):
        """An expansion with a hidden member answers byte for byte, and with the same statements, as one without it:
        in contains, total, used-codesystem and the versions reported, for any input that shapes the answer."""
        late = ConceptFactory(parent=self.ciel, mnemonic='Z9', sources=[self.ciel_v2], names=[
            name('Zed nine code', preferred=True), name('Zède', 'fr', True)])
        expansion = self.fevers_v1.expansion
        expansion.concepts.add(late)  # after the hidden member in id order: a page can run across it
        expansion.explicit_source_versions.add(self.hiv_v1)  # its release, pinned
        expansion.evaluated_source_versions.add(self.hiv_v1)
        callers = [('anonymous', None), ('outsider', self.outsider), ('moh-member', self.moh_member),
                   ('staff', self.admin)]
        inputs = ({}, {'count': '1', 'offset': '1'}, {'count': '1', 'offset': '2'}, {'count': '2', 'offset': '2'},
                  {'offset': '4'}, {'offset': '10'}, {'activeOnly': 'true'}, {'filter': 'private'}, {'filter': 'p1'},
                  {'filter': 'private', 'count': '0'}, {'count': '0'},
                  {'displayLanguage': 'fr', 'includeDesignations': 'true'}, {'includeDesignations': 'true'})
        requests = [('GET', '/fhir/ValueSet/$expand', {'url': FEVERS, **params}, callers) for params in inputs] + [
            ('GET', '/orgs/Acme/ValueSet/$expand', {'url': FEVERS, **params}, callers[:2]) for params in inputs] + [
            ('POST', '/fhir/ValueSet/$expand', [{'name': 'url', 'valueUri': FEVERS}, {'name': 'count',
                                                                                    'valueInteger': 1}], callers),
            ('GET', f'/fhir/ValueSet/{self.fevers_v1.id}/$expand', {'offset': '2'}, callers),
            ('GET', '/orgs/Acme/ValueSet/fevers/$expand', {'filter': 'p'}, callers[:2])]
        hidden = self.sent(requests)
        self.assertEqual(hidden[('GET', '/fhir/ValueSet/$expand', json.dumps({'url': FEVERS}), 'moh-member')][0], 200)
        expansion.concepts.remove(self.private_code)
        expansion.explicit_source_versions.remove(self.hiv_v1)
        expansion.evaluated_source_versions.remove(self.hiv_v1)
        self.assert_same_when_missing(hidden, self.sent(requests))

    def test_a_row_only_a_release_the_caller_is_not_shown_holds_leaves_no_trace(self):
        """A public code system's release the caller isn't shown holds a row of one of its concepts that no other
        version holds, with content of its own: an expansion with it answers byte for byte, and with the same
        statements, as one without it, wherever the base doesn't show that release; an owner base shows it to those who
        may view it"""
        hidden = source(self.ciel_org, 'CIEL', 'v3', released=True, canonical_url=CIEL, public_access=ACCESS_TYPE_NONE)
        row = ConceptFactory(parent=self.ciel, mnemonic='117053', version='r3', versioned_object=self.infectious,
                             names=[name('Release-only display', preferred=True)])
        deleted = source(self.ciel_org, 'CIEL', 'v4', released=True, canonical_url=CIEL, is_active=False)
        row.sources.set([hidden, deleted])  # a deleted public release holding it too shows nothing
        expansion = self.fevers_v1.expansion
        expansion.concepts.add(row)
        callers = [('anonymous', None), ('outsider', self.outsider), ('moh-member', self.moh_member),
                   ('staff', self.admin)]
        inputs = ({}, {'count': '1', 'offset': '1'}, {'filter': 'release-only'}, {'count': '0'},
                  {'includeDesignations': 'true'})
        requests = [('GET', '/fhir/ValueSet/$expand', {'url': FEVERS, **params}, callers) for params in inputs] + [
            ('GET', '/orgs/Acme/ValueSet/$expand', {'url': FEVERS, **params}, callers[:2]) for params in inputs]
        shown = self.expansion(self.expand('/orgs/Acme', self.admin, url=FEVERS))
        self.assertIn('Release-only display', str(shown['contains']))
        answers = self.sent(requests)
        self.assertNotIn(b'Release-only', b''.join(answer[1] for answer in answers.values()))
        expansion.concepts.remove(row)
        self.assert_same_when_missing(answers, self.sent(requests))

    def test_a_member_kept_apart_at_head_and_in_a_hidden_release_is_head_s(self):
        """In an expansion that keeps versions apart, a row selected at HEAD and in a release the caller isn't shown is
        listed once, as one HEAD alone selected; one only that release selected leaves no trace"""
        hidden = source(self.ciel_org, 'CIEL', 'v3', released=True, canonical_url=CIEL, public_access=ACCESS_TYPE_NONE)
        row = ConceptFactory(parent=self.ciel, mnemonic='117057', sources=[self.ciel_v2, hidden],
                             names=[name('Kept apart', preferred=True)])
        expansion = self.fevers_v1.expansion
        Expansion.objects.filter(id=expansion.id).update(versions_apart=True)
        expansion.concepts.add(row)
        ConceptMembership.objects.create(expansion=expansion, concept=row, source_version=hidden)

        def codes():
            return [item['code'] for item in self.expansion(self.expand(url=FEVERS))['contains']].count('117057')

        self.assertEqual(codes(), 0)
        ConceptMembership.objects.create(expansion=expansion, concept=row, source_version=self.ciel)
        self.assertEqual(codes(), 1)
        deleted = source(self.ciel_org, 'CIEL', 'v4', released=True, canonical_url=CIEL, is_active=False)
        row.sources.add(deleted)
        ConceptMembership.objects.create(expansion=expansion, concept=row, source_version=deleted)
        self.assertEqual(codes(), 1)  # a deleted public release that selected it too changes nothing

    def test_members_kept_apart_are_listed_by_what_selected_them(self):  # pylint: disable=too-many-locals
        """An expansion that keeps versions apart lists each member once for each live release the caller is shown that
        selected it; once, in no release, where HEAD selected it and no other version they're shown did, or where no
        version did; and not at all where only versions other than HEAD selected it, none of them live and shown. For
        each way HEAD, a release, a private one, a deleted one, a draft and a retired one can have selected it"""
        ciel, public = self.ciel_org, {'canonical_url': CIEL, 'released': True}
        private, deleted, draft, retired = (
            source(ciel, 'CIEL', 'private', public_access=ACCESS_TYPE_NONE, **public),
            source(ciel, 'CIEL', 'deleted', is_active=False, **public),
            source(ciel, 'CIEL', 'draft', canonical_url=CIEL), source(ciel, 'CIEL', 'retired', retired=True, **public))
        versions = (self.ciel, self.ciel_v2, private, deleted, draft, retired)
        expansion, selected = self.fevers_v1.expansion, {}
        Expansion.objects.filter(id=expansion.id).update(versions_apart=True)
        for picked in product((True, False), repeat=len(versions)):
            row = ConceptFactory(parent=self.ciel, mnemonic=f's{len(selected):02}')
            selected[row] = set(compress(versions, picked))
        expansion.concepts.set(selected)
        ConceptMembership.objects.bulk_create([
            ConceptMembership(expansion=expansion, concept=row, source_version=version)
            for row, picked in selected.items() for version in picked])

        for base, user, live, shown in (
                ('/fhir', None, {self.ciel_v2}, {self.ciel_v2, draft, retired}),
                ('/orgs/Acme', self.outsider, {self.ciel_v2}, {self.ciel_v2, draft, retired}),
                ('/orgs/Acme', self.admin, {self.ciel_v2, private}, {self.ciel_v2, private, draft, retired})):
            listed = []
            for row, picked in selected.items():
                releases = sorted(picked & live, key=lambda version: version.id)
                at_head = not picked & shown and (self.ciel in picked or not picked)
                listed += [(row.mnemonic, version.version) for version in releases] or [(row.mnemonic, None)] * at_head
            with self.subTest(base=base, user=user):
                whole = self.expansion(self.expand(base, user, url=FEVERS))
                page = self.expansion(self.expand(base, user, url=FEVERS, count='7', offset='10'))
                found, paged = ([(member['code'], member.get('version')) for member in expansion['contains']]
                                for expansion in (whole, page))
                self.assertEqual(found, listed)
                self.assertEqual((whole['total'], page['total'], paged), (len(listed), len(listed), listed[10:17]))
                systems = [f'{CIEL}|{version}' for version in sorted({version for _, version in listed if version})]
                self.assertEqual(whole['parameter'], used(CIEL, *systems))

    def test_what_a_private_release_selected_changes_no_answer_and_no_statement(self):
        """In an expansion that keeps versions apart: of a listed row, of one no other release holds, and of the only
        one the caller might have been shown"""
        hidden = source(
            self.ciel_org, 'CIEL', 'v3', released=True, canonical_url=CIEL, public_access=ACCESS_TYPE_NONE)
        expansion = self.fevers_v1.expansion
        Expansion.objects.filter(id=expansion.id).update(versions_apart=True)
        own = ConceptFactory(parent=self.ciel, mnemonic='own', sources=[self.ciel, hidden])
        requests = [('GET', '/fhir/ValueSet/$expand', {'url': FEVERS, **params}, [
            ('anonymous', None), ('outsider', self.outsider)]) for params in (
                {}, {'count': '0'}, {'activeOnly': 'true'}, {'filter': 'infect'}, {'count': '1', 'offset': '1'})]

        def select(selected):
            ConceptMembership.objects.filter(expansion_id=expansion.id).delete()
            ConceptMembership.objects.bulk_create([
                ConceptMembership(expansion=expansion, concept=row, source_version=version)
                for row, version in selected])
            expansion.concepts.set({self.private_code, *(row for row, _ in selected)})
            return self.sent(requests)
        listed = [(self.infectious, self.ciel_v1), (self.infectious, self.ciel_v2), (self.retired, self.ciel_v2)]
        for label, selected in (('a listed row', [(self.infectious, hidden)]), ('its own row', [(own, hidden)])):
            with self.subTest(selected=label):
                self.assert_same_when_missing(select(listed + selected), select(listed))
        with self.subTest(selected='the only row'):
            self.assert_same_when_missing(select([(own, hidden)]), select([]))

    def test_no_statement_names_a_version_the_caller_is_not_shown(self):
        """Nor of a code system the expansion has nothing of. An owner's base shows members what's private to them"""
        hidden = source(
            self.ciel_org, 'CIEL', 'v3', released=True, canonical_url=CIEL, public_access=ACCESS_TYPE_NONE)
        self.infectious.sources.add(hidden)
        self.fevers_v1.expansion.concepts.set([self.infectious, self.private_code])
        self.fevers_v1.expansion.explicit_source_versions.set([hidden, self.hiv_v1])
        public = {self.ciel.id, self.ciel_v1.id, self.ciel_v2.id}
        moh = {self.hiv.id, self.hiv_v1.id}
        for user, own in (
                (None, set()), (self.outsider, set()), (self.moh_member, moh), (self.admin, moh | {hidden.id})):
            for params in ({}, {'activeOnly': 'true', 'filter': 'infect'}):
                self.assertEqual(self.version_ids(user, **params), public, (user, params))
                self.assertEqual(self.version_ids(user, base='/orgs/Acme', **params), public | own, (user, params))

    def test_a_deleted_row_a_live_release_holds_changes_no_answer_and_no_statement(self):
        """Its links are read with the expansion's (Expander.rows), and passed over: the expansion answers
        as it does when no live release holds it"""
        expansion = self.fevers_v1.expansion
        deleted = ConceptFactory(parent=self.ciel, mnemonic='gone', sources=[self.ciel], is_active=False)
        requests = [('GET', '/fhir/ValueSet/$expand', {'url': FEVERS, **params}, [
            ('anonymous', None), ('outsider', self.outsider)]) for params in ({}, {'count': '0'})]
        expansion.concepts.set([deleted])  # the only row: no row shown has a release

        def held_by(*versions):
            deleted.sources.set(versions)
            return self.sent(requests)
        self.assert_same_when_missing(held_by(self.ciel, self.ciel_v2), held_by(self.ciel))

    def test_a_release_retired_while_a_request_is_answered_is_still_reported(self):
        """In an expansion that keeps versions apart, the total, the page and used-codesystem are of one reading"""
        expansion, used_by = self.fevers_v1.expansion, Expander.used
        Expansion.objects.filter(id=expansion.id).update(versions_apart=True)
        ConceptMembership.objects.create(expansion=expansion, concept=self.infectious, source_version=self.ciel_v2)
        before = self.expand(url=FEVERS)

        def retired_first(expander):
            Source.objects.filter(id=self.ciel_v2.id).update(retired=True)
            return used_by(expander)
        with patch.object(Expander, 'used', autospec=True, side_effect=retired_first):
            found = self.expansion(self.expand(url=FEVERS, count='0'))
        self.assertEqual(found['total'], before.data['expansion']['total'])
        self.assertIn(f'{CIEL}|v2', str(found['parameter']))

    def test_a_concept_deleted_while_a_request_is_answered_is_left_out_of_the_page(self):
        """In an expansion that keeps versions apart, as in any other"""
        Expansion.objects.filter(id=self.fevers_v1.expansion.id).update(versions_apart=True)
        used_by = Expander.used

        def deleted_first(expander):
            found = used_by(expander)
            Concept.objects.filter(id=self.infectious.id).delete()
            return found
        with patch.object(Expander, 'used', autospec=True, side_effect=deleted_first):
            found = self.expansion(self.expand(url=FEVERS))
        self.assertEqual([item['code'] for item in found['contains']], ['103', 'batch'])

    def test_rows_of_no_versioned_object_are_each_listed(self):
        """In an expansion that keeps versions apart, a row that names none is a concept of its own"""
        rows = [ConceptFactory(parent=self.ciel, mnemonic=code) for code in ('n1', 'n2')]
        Concept.objects.filter(id__in=[row.id for row in rows]).update(versioned_object=None)
        expansion = self.fevers_v1.expansion
        Expansion.objects.filter(id=expansion.id).update(versions_apart=True)
        expansion.concepts.set(rows)
        self.assertEqual([item['code'] for item in self.expansion(self.expand(url=FEVERS))['contains']], ['n1', 'n2'])
        expansion.concepts.add(self.infectious)
        ConceptMembership.objects.create(expansion=expansion, concept=rows[0], source_version=self.ciel_v2)
        ConceptMembership.objects.create(expansion=expansion, concept=self.infectious, source_version=self.ciel)
        self.assertEqual(sorted(item['code'] for item in self.expansion(self.expand(url=FEVERS))['contains']),
                         ['117053', 'n1', 'n2'])  # one selected in a release leaves the others as they were

    def record_statistics(self, cursor):
        """What the planner knows of a test's rows: as autovacuum can leave it, that there are none"""
        cursor.execute(
            "UPDATE pg_class SET reltuples = 0, relpages = 500 WHERE relnamespace = 'public'::regnamespace "
            "AND relkind = 'r' AND relname ~ '^(concepts|sources|collection)'")

    def test_an_expansion_of_many_members_kept_apart_is_answered_in_time(self):
        """1,000 members, each selected at HEAD, or at HEAD and a few in a release as well, or in two releases: the
        total, a page deep in, and activeOnly, each in a moment. Compared with each other in SQL, they took minutes"""
        size, expansion = 1000, self.fevers_v1.expansion
        rows = Concept.objects.bulk_create([
            Concept(parent=self.ciel, mnemonic=f'{n:05}', version=f'{n:05}', uri=f'{self.ciel.uri}concepts/{n:05}/',
                    concept_class='Diagnosis', datatype='N/A', retired=n % 10 == 0, created_by=self.admin,
                    updated_by=self.admin) for n in range(size)])
        Concept.objects.filter(id__in=[row.id for row in rows]).update(versioned_object_id=F('id'))
        held, members = Source.concepts.through, Expansion.concepts.through
        held.objects.bulk_create([held(source_id=version.id, concept_id=row.id)
                                  for version in (self.ciel, self.ciel_v1, self.ciel_v2) for row in rows])
        expansion.concepts.clear()
        members.objects.bulk_create([members(expansion_id=expansion.id, concept_id=row.id) for row in rows])
        Expansion.objects.filter(id=expansion.id).update(versions_apart=True)
        for label, selected, total, active, page in (
                ('at HEAD', {self.ciel: size}, size, 900, ['v2', 'v2', 'v2']),
                ('at HEAD, 13 in a release too', {self.ciel: size, self.ciel_v1: 13}, size, 900, ['v2', 'v2', 'v2']),
                ('in two releases', {self.ciel_v1: size, self.ciel_v2: size}, 2 * size, 1800, ['v1', 'v2', 'v1'])):
            ConceptMembership.objects.all().delete()
            ConceptMembership.objects.bulk_create([
                ConceptMembership(expansion_id=expansion.id, concept_id=row.id, source_version_id=version.id)
                for version, count in selected.items() for row in rows[:count]])
            with self.subTest(selected=label), transaction.atomic(), connection.cursor() as cursor:
                self.record_statistics(cursor)
                cursor.execute("SET LOCAL statement_timeout = '3s'")
                found = [self.expansion(self.expand(url=FEVERS, **params)) for params in (
                    {'count': '0'}, {'count': '3', 'offset': '900'}, {'count': '0', 'activeOnly': 'true'})]
                self.assertEqual([expansion['total'] for expansion in found], [total, total, active])
                self.assertEqual([member['version'] for member in found[1]['contains']], page)

    def test_a_row_no_version_holds_stays_with_its_code_system(self):
        """An older row of a concept that no version holds any more, or only a deleted one (OCL keeps it for the value
        sets that took it), is a member wherever its code system is shown, as before"""
        row = ConceptFactory(parent=self.ciel, mnemonic='117053', version='older', versioned_object=self.infectious,
                             names=[name('Older display', preferred=True)])
        self.fevers_v1.expansion.concepts.add(row)
        deleted = source(self.ciel_org, 'CIEL', 'v4', released=True, canonical_url=CIEL, is_active=False)
        for holders in ([], [deleted]):
            with self.subTest(holders=holders):
                row.sources.set(holders)
                self.assertIn('Older display', str(self.expansion(self.expand(url=FEVERS))['contains']))

    def test_an_expansion_s_shown_rows_are_those_shown_one_by_one(self):
        """FhirResolver.shown_members, over a whole expansion, keeps the rows shown_concepts keeps, whether given every
        version or only those of its concepts' code systems (Expander.shown_versions), for each caller at each base,
        whichever versions hold a row: HEAD, a release they're shown, one they aren't, a deleted one, any of them
        together, or none; and whether or not the row itself is deleted"""
        hidden = source(self.ciel_org, 'CIEL', 'v3', released=True, canonical_url=CIEL, public_access=ACCESS_TYPE_NONE)
        deleted = source(self.ciel_org, 'CIEL', 'v4', released=True, canonical_url=CIEL, is_active=False)
        expansion, rows = self.fevers_v1.expansion, {}
        for is_active, *held in product((True, False), repeat=5):
            row = ConceptFactory(parent=self.ciel, mnemonic='117053', version=f'r{len(rows)}',
                                 versioned_object=self.infectious, is_active=is_active)
            rows[row.id] = list(compress((self.ciel, self.ciel_v2, hidden, deleted), held))
            row.sources.set(rows[row.id])
        expansion.concepts.add(*rows)

        def kept(resolver, versions=None):
            condition = resolver.shown_members(list(versions)) if versions is not None else resolver.shown_concepts()
            return set(Concept.objects.filter(condition, expansion_set=expansion.id).values_list('id', flat=True))
        for kwargs, user in product(({}, {'org': 'Acme'}), (None, self.outsider, self.moh_member, self.admin)):
            with self.subTest(base=kwargs, user=user):
                resolver = FhirResolver(kwargs, user)
                expander = Expander.__new__(Expander)
                expander.expansion, expander.resolver = expansion, resolver
                for versions in (resolver.viewable_rows(Source).filter(is_active=True).values_list('id', flat=True),
                                 expander.shown_versions):
                    self.assertEqual(kept(resolver, versions), kept(resolver))
                self.assertEqual(
                    set(expander.members().values_list('id', flat=True)), {row.id for row in expander.rows})
        left_out = set(rows) - kept(FhirResolver())
        self.assertCountEqual([rows[row] for row in left_out], 2 * [[hidden], [hidden, deleted]])

    def test_a_private_release_changes_no_answer_and_no_statement(self):
        """A private release of a public code system changes nothing in an expansion, whether it has rows of its own or
        the expansion's"""
        def answered():
            return self.sent([('GET', '/fhir/ValueSet/$expand', {'url': FEVERS}, [('anonymous', None)])])
        before = answered()
        hidden = source(self.ciel_org, 'CIEL', 'v3', released=True, canonical_url=CIEL, public_access=ACCESS_TYPE_NONE)
        ConceptFactory(parent=self.ciel, mnemonic='own', sources=[hidden])
        self.infectious.sources.add(hidden)
        self.assertEqual(answered(), before)

    def test_no_statement_over_the_members_can_read_every_link_to_a_version(self):
        """However many versions Postgres takes a concept to have, and however slow an index is said to be, the links
        of an expansion's rows are looked up one row at a time (OpenConceptLab/ocl_issues#3184)"""
        with CaptureQueriesContext(connection) as context:
            self.expansion(self.expand(url=FEVERS, count='0', filter='infect', activeOnly='true'))
        rows, = (query['sql'] for query in context.captured_queries if ' FROM "concepts" ' in query['sql'] and
                 'concepts_sources' in query['sql'] and 'collection_expansions_concepts' in query['sql'])
        with connection.cursor() as cursor:
            cursor.execute('SET LOCAL enable_indexscan = off; SET LOCAL enable_indexonlyscan = off; '
                           'SET LOCAL enable_bitmapscan = off; SET LOCAL enable_nestloop = off')
            cursor.execute(f'EXPLAIN {rows}')
            plan = [line for line, in cursor.fetchall()]
        reads = [number for number, line in enumerate(plan) if ' on concepts_sources' in line]
        self.assertEqual(len(reads), 5)  # three picks of a release, and whether a version shown, or any, holds the row
        self.assertNotIn('hashed SubPlan', '\n'.join(plan))
        for number in reads:
            self.assertIn('concept_id = concepts.id', ' '.join(plan[number + 1:number + 3]))

    def test_a_release_made_private_while_its_links_are_found_leaves_no_trace(self):
        """The request-scoped engine reads a stored value set outside one snapshot (core.fhir.stored)"""
        root = ConceptFactory(parent=self.ciel, mnemonic='late', sources=[self.ciel])
        ConceptFactory(parent=self.ciel, mnemonic='late', version='late-2', versioned_object=root,
                       sources=[self.ciel_v2])
        expander, changed = Expander.__new__(Expander), []
        expander.expansion, expander.resolver = self.fevers_v1.expansion, FhirResolver()
        member = Row(root.id, root.id, self.ciel.id)
        self.assertEqual(expander.releases([member])[root.id]['version'], 'v2')

        def made_private_first(execute, sql, *args):
            if 'FROM "concepts_sources"' in sql and not changed:
                changed.append(sql)
                Source.objects.filter(id=self.ciel_v2.id).update(public_access=ACCESS_TYPE_NONE)
            return execute(sql, *args)
        with connection.execute_wrapper(made_private_first):
            self.assertEqual(expander.releases([member]), {root.id: None})
        self.assertTrue(changed)

    def test_all_members_are_read_when_their_tables_are_recorded_as_empty(self):
        """A test's rows are in an open transaction, so autovacuum can record its tables as empty while it runs. All
        members are still read in time"""
        for number in range(100):
            self.fevers_v1.expansion.concepts.add(ConceptFactory(
                parent=self.ciel, mnemonic=f'x{number}', sources=[self.ciel, self.ciel_v2]))
        with connection.cursor() as cursor:
            self.record_statistics(cursor)
            cursor.execute("SET LOCAL statement_timeout = '3s'")
        for params in ({}, {'activeOnly': 'true'}, {'filter': 'infect'}):
            with self.subTest(params=params):
                self.expansion(self.expand(url=FEVERS, count='0', **params))

    def test_a_value_set_the_caller_is_not_shown_answers_as_a_missing_one(self):
        url = 'https://example.org/hidden'
        private = collection(self.moh, 'hidden', 'v1', released=True, canonical_url=url, public_access=ACCESS_TYPE_NONE)
        collection(self.moh, 'hidden', canonical_url=url, public_access=ACCESS_TYPE_NONE)
        private.expansion_uri = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=private).uri
        private.save()
        self.register(url, self.moh)
        self.assertEqual(self.expand(base='/orgs/MOH', user=self.moh_member, url=url).status_code, 200)
        everyone = [('anonymous', None), ('outsider', self.outsider), ('moh-member', self.moh_member),
                    ('staff', self.admin)]
        outside = everyone[:2]
        by_path = {'url': '/orgs/MOH/ValueSet/hidden/'}
        path_v1 = {'url': '/orgs/MOH/ValueSet/hidden/v1/'}  # resolve() reads the version's HEAD first, hidden or not
        requests = [(method, f'{base}/ValueSet/$expand', params, callers) for base, callers in (
            ('/fhir', everyone), ('/orgs/MOH', outside)) for method, params in (
            ('GET', {'url': url}), ('GET', {'url': f'{url}|v1'}), ('GET', {'url': url, 'valueSetVersion': 'v1'}),
            ('GET', {'url': url, 'valueSetVersion': 'HEAD'}), ('GET', {'url': url, 'valueSetVersion': 'v9'}),
            ('GET', by_path), ('GET', path_v1), ('GET', {'url': url, 'filter': 'inf', 'count': '0'}),
            ('POST', [{'name': 'url', 'valueUri': url}]),
            ('POST', [{'name': 'url', 'valueString': url}, {'name': 'valueSetVersion', 'valueString': 'v1'}]))]
        requests += [('GET', f'/fhir/ValueSet/{private.id}/$expand', params, everyone) for params in (
            {}, {'valueSetVersion': 'HEAD'})] + [
            ('POST', f'/fhir/ValueSet/{private.id}/$expand', [], everyone),
            ('GET', '/orgs/MOH/ValueSet/hidden/$expand', {}, outside),
            ('GET', '/orgs/MOH/ValueSet/hidden/$expand', {'valueSetVersion': 'HEAD'}, outside)]
        hidden = self.sent(requests)
        Collection.objects.filter(mnemonic='hidden').delete()
        missing = self.sent(requests)
        self.assertEqual(issues_of(self.expand(url=url)), ['error|not-found|not-found||Unable_to_resolve_value_Set_'])
        for key, (status, _, _) in hidden.items():
            self.assertIn(status, (404, 422), key)
        # the same statements everywhere but where resolve() itself differs: for a caller who is signed in, at an owner
        # base (a membership check, only when a private row is found), with the registry on at an owner base (its
        # lookup is skipped for a private canonical), and for an OCL path naming a version (its HEAD is read first)
        self.assert_same_when_missing(
            hidden, missing, lambda key: key[1].startswith('/orgs/MOH') or key[2] == json.dumps(path_v1))

    def test_a_private_version_of_a_value_set_answers_as_a_missing_one(self):
        """The newest release is private: named, or by its id, it answers as a version that doesn't exist."""
        v2 = collection(self.acme, 'fevers', 'v2', released=True, canonical_url=FEVERS, public_access=ACCESS_TYPE_NONE)
        v2.expansion_uri = ExpansionFactory(mnemonic='autoexpand-v2', collection_version=v2).uri
        v2.save()
        everyone = [('anonymous', None), ('outsider', self.outsider), ('moh-member', self.moh_member),
                    ('staff', self.admin)]
        requests = [('GET', '/fhir/ValueSet/$expand', params, everyone) for params in (
            {'url': FEVERS, 'valueSetVersion': 'v2'}, {'url': f'{FEVERS}|v2'},
            {'url': '/orgs/Acme/ValueSet/fevers/v2/'})] + [
            ('POST', '/fhir/ValueSet/$expand', [{'name': 'url', 'valueUri': FEVERS},
                                                {'name': 'valueSetVersion', 'valueString': 'v2'}], everyone),
            ('GET', f'/fhir/ValueSet/{v2.id}/$expand', {}, everyone),
            ('GET', '/orgs/Acme/ValueSet/$expand', {'url': FEVERS, 'valueSetVersion': 'v2'}, everyone[:3])]
        hidden = self.sent(requests)
        Collection.objects.filter(id=v2.id).delete()
        # an OCL path naming a version reads its HEAD first, and an owner base checks a signed-in caller's membership
        # once a private row is found: statements resolve() itself runs differently, not this operation
        self.assert_same_when_missing(hidden, self.sent(requests), lambda key: key[1].startswith('/orgs/Acme') or
                                      '/fevers/v2/' in key[2])

    # errors

    def test_errors(self):
        response = self.expand(url=UNKNOWN_VALUE_SET)
        self.assert_outcome(response, 422, 'not-found', 'not-found')
        self.assertEqual(self.expand(url=FEVERS, valueSetVersion='ocl-fhir-conformance-no-such-version').status_code,
                         422)
        for params, expression in (({}, 'url'), ({'count': '-1'}, 'count'), ({'count': 'all'}, 'count'),
                                   ({'offset': '1.5'}, 'offset'), ({'activeOnly': 'maybe'}, 'activeOnly'),
                                   ({'includeDesignations': '1'}, 'includeDesignations'),
                                   # no padding, as no FHIR integer or boolean has any
                                   ({'count': ' 5'}, 'count'), ({'activeOnly': 'true '}, 'activeOnly')):
            response = self.expand(**({'url': FEVERS} if expression != 'url' else {}), **params)
            self.assert_outcome(response, 400, 'invalid', 'invalid-data')
            self.assertEqual(response.data['issue'][0]['expression'], [expression], params)
        for parameter in ({'name': 'context', 'valueUri': 'http://example.org/context'},):
            response = self.post_expand([{'name': 'url', 'valueUri': FEVERS}, parameter])
            self.assert_outcome(response, 400, 'not-supported', 'not-supported')
            self.assertEqual(response.data['issue'][0]['expression'], [parameter['name']])
        response = self.post_expand([{'name': 'url', 'valueUri': FEVERS}, {'name': 'count', 'valueBoolean': True}])
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')

    def test_inputs_it_does_not_honour_are_refused(self):
        """Every R4 $expand input either shapes the answer, is one a stored expansion always satisfies, or is a 400
        not-supported naming it, GET and POST: none is ignored (Codex F1.1). Names that aren't $expand inputs are."""
        refused = {
            'date': ('valueDateTime', '2020-01-01'), 'exclude-system': ('valueCanonical', CIEL),
            'system-version': ('valueCanonical', f'{CIEL}|v1'),
            'check-system-version': ('valueCanonical', f'{CIEL}|v1'),
            'force-system-version': ('valueCanonical', f'{CIEL}|v1'), 'designation': ('valueString', 'fr'),
            'contextDirection': ('valueCode', 'incoming'), 'includeDefinition': ('valueBoolean', True),
            'excludePostCoordinated': ('valueBoolean', True)}  # Codex F2.2: nothing leaves such codes out
        for name_, (value_type, value) in refused.items():
            responses = (self.expand(url=FEVERS, **{name_: 'true' if value is True else value}),
                         self.post_expand([{'name': 'url', 'valueUri': FEVERS}, {'name': name_, value_type: value}]))
            for response in responses:
                self.assert_outcome(response, 400, 'not-supported', 'not-supported')
                self.assertEqual(response.data['issue'][0]['expression'], [name_], name_)
        expected = self.expand(url=FEVERS).content
        for params in ({'excludeNested': 'true'}, {'excludeNested': 'false'}, {'excludeNotForUI': 'true'},
                       {'excludePostCoordinated': 'false'}, {'includeDefinition': 'false'}, {'q': 'anything'}):
            self.assertEqual(self.expand(url=FEVERS, **params).content, expected, params)
        for name_ in ('excludePostCoordinated', 'includeDefinition'):
            posted = self.post_expand([{'name': 'url', 'valueUri': FEVERS}, {'name': name_, 'valueBoolean': False}])
            self.assertEqual((posted.status_code, posted.content), (200, expected), name_)
        self.assert_outcome(self.expand(url=FEVERS, excludeNested='perhaps'), 400, 'invalid', 'invalid-data')

    def test_an_expansion_that_cannot_be_served_is_a_422(self):
        expansion = self.fevers_v1.expansion
        expansion.unresolved_repo_versions = [
            {'url': 'http://snomed.info/sct', 'type': 'reference.system', 'version': '', 'namespace': None}]
        expansion.save()
        response = self.expand(url=FEVERS)
        self.assertEqual(issues_of(response), ['error|not-found|not-found||UNKNOWN_CODESYSTEM_EXP'])
        self.assertEqual(response.status_code, 422)
        self.assertIn("CodeSystem 'http://snomed.info/sct' could not be found", response.data['issue'][0]['details'][
            'text'])
        expansion.unresolved_repo_versions = [{'url': 'http://example.org/vs', 'type': 'reference.valueset',
                                               'version': '2'}]
        expansion.save()
        self.assertEqual(issues_of(self.expand(url=FEVERS)),
                         ['error|not-found|not-found||VS_EXP_IMPORT_UNK_PINNED'])
        # one that exists but has no default expansion is named as one that couldn't be applied, not one not found
        unexpanded = collection(OrganizationFactory(), 'unexpanded')
        expansion.evaluated_collection_versions.add(unexpanded)  # as the build records the version it resolved
        expansion.unresolved_repo_versions = [
            {'url': unexpanded.uri, 'type': 'reference.valueset', 'reason': 'valueset_not_expanded'}]
        expansion.save()
        response = self.expand(url=FEVERS)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(issues_of(response), ['error|processing|vs-invalid||OCL_VS_EXP_IMPORT_NOT_EXPANDED'])
        self.assertEqual(
            response.data['issue'][0]['details']['text'],
            f"The included value set '{unexpanded.uri}' has no default expansion, so it could not be applied "
            "and the value set cannot be expanded")
        # a filter OCL couldn't apply says so, naming what it couldn't apply
        expansion.unresolved_repo_versions = [{
            'url': '/orgs/Acme/sources/CS/concepts/?concept=fever', 'type': 'reference.filter',
            'reason': 'filter_not_applied', 'filter': [{'property': 'concept', 'op': 'is-a'}]}]
        expansion.save()
        response = self.expand(url=FEVERS)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(issues_of(response), ['error|processing|vs-invalid||OCL_VS_EXP_FILTER_NOT_APPLIED'])
        self.assertEqual(
            response.data['issue'][0]['details']['text'],
            "The filter of the reference '/orgs/Acme/sources/CS/concepts/?concept=fever' could not be applied "
            "(property 'concept' op 'is-a'), so the value set cannot be expanded")
        # to a caller who can't view it, it answers as one not found
        expansion.unresolved_repo_versions = [{
            'url': collection(OrganizationFactory(), 'unexpanded-private', public_access=ACCESS_TYPE_NONE).uri,
            'type': 'reference.valueset', 'reason': 'valueset_not_expanded'}]
        expansion.save()
        self.assertEqual(issues_of(self.expand(url=FEVERS)), ['error|not-found|not-found||VS_EXP_IMPORT_UNK'])

    def test_a_pinned_concept_or_mapping_that_could_not_be_resolved_is_a_422_naming_it(self):
        # a pinned concept or mapping is named as one, not as a code system; a code system keeps its message
        expansion = self.fevers_v1.expansion
        cannot = 'could not be found, so the value set cannot be expanded'
        concept, mapping = '/orgs/Acme/sources/CS/concepts/fever/', '/orgs/Acme/sources/CS/mappings/1/'
        sct = 'http://snomed.info/sct'

        def pinned(expression, version=None):  # as an expansion records a pinned reference it couldn't resolve
            return CollectionReference(expression=expression, resource_version=version).to_unresolved_resource_version()

        source(self.acme, 'CS')  # the code system the version's pinned references name, public
        # the version's own reference decides, as it did for the expansion: a mapping whose expression doesn't say so
        typed = CollectionReference.objects.create(
            collection=self.fevers_v1, expression='https://example.org/map/1/10', reference_type='mappings',
            system='/orgs/Acme/sources/CS/', code='1', resource_version='10')
        # when the version's references that pinned it disagree, the expression decides
        for reference_type, include in (('mappings', True), ('concepts', False)):
            CollectionReference.objects.create(
                collection=self.fevers_v1, expression='https://example.org/both/2/20', reference_type=reference_type,
                system='/orgs/Acme/sources/CS/', code='2', resource_version='20', include=include)
        for reference, message_id, text in (
                (typed.to_unresolved_resource_version(), 'OCL_UNKNOWN_MAPPING_VERSION_EXP',
                 f"The mapping 'https://example.org/map/1/10' version '10' {cannot}"),
                (pinned('https://example.org/both/2/20', '20'), 'OCL_UNKNOWN_CONCEPT_VERSION_EXP',
                 f"The concept 'https://example.org/both/2/20' version '20' {cannot}"),
                (pinned(f'{concept}38/', '38'), 'OCL_UNKNOWN_CONCEPT_VERSION_EXP',
                 f"The concept '{concept}38/' version '38' {cannot}"),
                (pinned(f'{mapping}10/', '10'), 'OCL_UNKNOWN_MAPPING_VERSION_EXP',
                 f"The mapping '{mapping}10/' version '10' {cannot}"),
                (pinned(concept), 'OCL_UNKNOWN_CONCEPT_EXP', f"The concept '{concept}' {cannot}"),
                (pinned(mapping), 'OCL_UNKNOWN_MAPPING_EXP', f"The mapping '{mapping}' {cannot}"),
                ({'url': sct, 'type': 'reference.system', 'version': '2024'}, 'UNKNOWN_CODESYSTEM_VERSION_EXP',
                 f"A definition for CodeSystem '{sct}' version '2024' {cannot}"),
                ({'url': sct, 'type': 'expansion.parameters.system-version'}, 'UNKNOWN_CODESYSTEM_EXP',
                 f"A definition for CodeSystem '{sct}' {cannot}"),
        ):
            expansion.unresolved_repo_versions = [reference]
            expansion.save()
            response = self.expand(url=FEVERS)
            self.assertEqual(response.status_code, 422, message_id)
            self.assertEqual(issues_of(response), [f'error|not-found|not-found||{message_id}'])
            self.assertEqual(response.data['issue'][0]['details']['text'], text)

    def test_an_expansion_being_computed_failed_or_missing_is_a_422(self):
        expansion = self.fevers_v1.expansion
        expansion.is_processing = True
        expansion.save()
        self.assert_outcome(self.expand(url=FEVERS), 422, 'processing', 'invalid-data')
        # a failed build may have left it partial
        Expansion.objects.filter(id=expansion.id).update(is_processing=False, build_failed_at=timezone.now())
        response = self.expand(url=FEVERS)
        self.assert_outcome(response, 422, 'processing', 'invalid-data')
        self.assertIn('failed to build', response.data['issue'][0]['details']['text'])
        self.fevers_v1.expansion_uri = None
        self.fevers_v1.save()
        self.assert_outcome(self.expand(url=FEVERS), 422, 'invalid', 'vs-invalid')

    def test_a_value_set_that_could_not_be_applied_is_named_as_one_only_where_the_base_shows_it(self):
        """
        An expansion that couldn't apply a value set with no default expansion says so only to a caller the request's
        base shows each version of it the expansion recorded (core.fhir.resolve's viewable_rows): at /fhir/ a public
        one, to anyone; at an owner base also a private one, to those who may view it by their own rights. To anyone
        else the 422 is the one for a value set that doesn't exist, byte for byte, whatever their access to it
        elsewhere (an owner's member, staff).
        """
        expansion = self.fevers_v1.expansion
        hidden = collection(self.moh, 'unexpanded', public_access=ACCESS_TYPE_NONE)
        public = collection(self.moh, 'unexpanded-public')
        not_expanded = ['error|processing|vs-invalid||OCL_VS_EXP_IMPORT_NOT_EXPANDED']
        not_found = ['error|not-found|not-found||VS_EXP_IMPORT_UNK']
        everyone = [('anonymous', None), ('outsider', self.outsider), ('moh-member', self.moh_member),
                    ('staff', self.admin)]

        def records(url, *versions):  # as the build records it: the entry, and the version it resolved
            expansion.evaluated_collection_versions.add(*versions)
            expansion.unresolved_repo_versions = [
                {'url': url, 'namespace': None, 'type': 'reference.valueset', 'reason': 'valueset_not_expanded'}]
            expansion.save()

        def answers(*cases):
            for base, callers, expected in cases:
                for who, user in callers:
                    self.assertEqual(issues_of(self.expand(base=base, user=user, url=FEVERS)), expected, (base, who))

        records(public.uri, public)
        answers(('/fhir', everyone, not_expanded), ('/orgs/Acme', everyone, not_expanded))
        records(hidden.uri, hidden)
        answers(('/orgs/Acme', everyone[2:], not_expanded))
        requests = [('GET', '/fhir/ValueSet/$expand', {'url': FEVERS}, everyone),
                    ('GET', f'/fhir/ValueSet/{self.fevers_v1.id}/$expand', {}, everyone),
                    ('GET', '/orgs/Acme/ValueSet/$expand', {'url': FEVERS}, everyone[:2])]
        shown_hidden = self.sent(requests)
        self.assertEqual(
            json.loads(shown_hidden[('GET', '/fhir/ValueSet/$expand', json.dumps({'url': FEVERS}), 'moh-member')][1])[
                'issue'][0]['details']['text'], f"Unable to find included value set '{hidden.uri}'")
        Collection.objects.filter(id=hidden.id).delete()
        self.assert_same_when_missing(shown_hidden, self.sent(requests), bytes_only=lambda key: True)
        # a public value set whose release the expansion recorded is private: that release decides
        expansion.evaluated_collection_versions.clear()
        release = collection(self.moh, 'unexpanded-public', 'v1', released=True, public_access=ACCESS_TYPE_NONE)
        records(public.uri, release)
        answers(('/fhir', everyone, not_found), ('/orgs/Acme', everyone[:2], not_found),
                ('/orgs/Acme', everyone[2:], not_expanded))
        # a URL that now names a value set the expansion recorded no version of (as when a canonical URL comes to name
        # another repository) names nothing the build found: not found
        expansion.evaluated_collection_versions.clear()
        records(collection(self.acme, 'elsewhere').uri)
        answers(('/fhir', everyone, not_found), ('/orgs/Acme', everyone, not_found))
        # a URL naming a public version is answered by that version alone, beside a private one recorded for another
        # reference
        named = collection(self.moh, 'unexpanded-public', 'v0', released=True)
        records(named.uri, named, release)
        answers(('/fhir', everyone[2:], not_expanded), ('/orgs/Acme', everyone[2:], not_expanded))
        # a canonical URL that has come to name a public value set, recorded for another reference, still answers for
        # the private one the expansion recorded with that canonical URL, though only its value set's HEAD carries it
        expansion.evaluated_collection_versions.clear()
        now_named = collection(self.acme, 'moved', canonical_url=MOVED)
        collection(self.moh, 'moved', canonical_url=MOVED, public_access=ACCESS_TYPE_NONE)
        self.register(MOVED, self.acme)
        moved = collection(self.moh, 'moved', 'v1', released=True, public_access=ACCESS_TYPE_NONE)
        Collection.objects.filter(id=moved.id).update(canonical_url=None)
        records(MOVED, now_named, moved)
        answers(('/fhir', everyone, not_found), ('/orgs/Acme', everyone[:2], not_found),
                ('/orgs/Acme', everyone[2:], not_expanded))
        if self.registry:
            # a canonical URL registered to an owner none of whose value sets carries it now can't tell what failed,
            # though a public value set recorded for another reference still carries it: not found
            expansion.evaluated_collection_versions.clear()
            self.register(GONE, self.moh)
            records(GONE, collection(self.acme, 'carrier', canonical_url=GONE))
            answers(('/fhir', everyone, not_found), ('/orgs/Acme', everyone, not_found))

    def test_a_reference_to_a_code_system_the_base_does_not_show_answers_as_one_to_a_missing_code_system(self):
        """
        A pinned concept or mapping, or a filter, that the expansion couldn't resolve, of a reference to a code system
        the base doesn't show the caller (MOH's private one, at /fhir/ to anyone), is the 422 for that code system not
        found, byte for byte as when it doesn't exist: the build records the code system first then. To those the base
        shows it (at an owner base, MOH's members and staff), the entry is named as it is.
        """
        expansion = self.fevers_v1.expansion
        system = self.hiv.uri
        everyone = [('anonymous', None), ('outsider', self.outsider), ('moh-member', self.moh_member),
                    ('staff', self.admin)]
        pinned = CollectionReference.objects.create(
            collection=self.fevers_v1, expression=f'{system}concepts/P1/99/', system=system, code='P1',
            resource_version='99')
        filtered = CollectionReference.objects.create(
            collection=self.fevers_v1, expression=f'{system}concepts/?concept=P1', system=system,
            filter=[{'property': 'concept', 'op': 'is-a', 'value': 'P1'}])
        # two of the version's references with one expression: the one whose code system is hidden decides
        shared = 'https://example.org/pinned/P1/7'
        for include in (True, False):  # the include's code system public, the exclude's hidden
            CollectionReference.objects.create(
                collection=self.fevers_v1, expression=shared, system=self.ciel.uri if include else system, code='P1',
                resource_version='7', include=include)
        requests = [('GET', '/fhir/ValueSet/$expand', {'url': FEVERS}, everyone),
                    ('GET', '/orgs/Acme/ValueSet/$expand', {'url': FEVERS}, everyone[:2])]
        missing_system = {'url': system, 'namespace': None, 'version': None, 'type': 'reference.system'}
        for entry, named in ((pinned.to_unresolved_resource_version(), 'OCL_UNKNOWN_CONCEPT_VERSION_EXP'),
                             (filtered.to_unresolved_filter(), 'OCL_VS_EXP_FILTER_NOT_APPLIED'),
                             ({'url': shared, 'namespace': None, 'version': '7',
                               'type': 'reference.resource_version'}, 'OCL_UNKNOWN_CONCEPT_VERSION_EXP')):
            with self.subTest(entry['type']):
                expansion.unresolved_repo_versions = [entry]
                expansion.save()
                hidden = self.sent(requests)
                self.assertIn(f"CodeSystem '{system}' could not be found", json.loads(hidden[(
                    'GET', '/fhir/ValueSet/$expand', json.dumps({'url': FEVERS}), 'staff')][1])['issue'][0]['details'][
                        'text'])
                for who, user in everyone[2:]:
                    self.assertTrue(issues_of(self.expand(base='/orgs/Acme', user=user, url=FEVERS))[0].endswith(
                        named), who)
                expansion.unresolved_repo_versions = [missing_system, entry]
                expansion.save()
                self.assert_same_when_missing(hidden, self.sent(requests), bytes_only=lambda key: True)

    def test_a_post_never_persists(self):
        expansions = list(Expansion.objects.values_list('id', 'parameters'))
        members = self.fevers_v1.expansion.concepts.count()
        for parameters in ([{'name': 'url', 'valueUri': FEVERS}, {'name': 'filter', 'valueString': 'infect'}],
                           [{'name': 'url', 'valueUri': FEVERS}, {'name': 'activeOnly', 'valueBoolean': True}]):
            self.assertLess(self.expansion(self.post_expand(parameters))['total'], 3)
        self.assertEqual(list(Expansion.objects.values_list('id', 'parameters')), expansions)
        self.assertEqual(self.fevers_v1.expansion.concepts.count(), members)

    # the instance level, XML

    def test_the_instance_level(self):
        expected = self.expansion(self.expand(url=FEVERS))
        for path in (f'/fhir/ValueSet/{self.fevers_v1.id}/$expand', '/orgs/Acme/ValueSet/fevers/$expand',
                     '/orgs/Acme/ValueSet/fevers/$expand/'):
            response = self.client_for().get(path)
            self.assertEqual(self.expansion(response), expected, path)
        response = self.client_for().get('/orgs/Acme/ValueSet/fevers/$expand', {'valueSetVersion': 'v1'})
        self.assertEqual(self.expansion(response), expected)
        for params, expression in (({'url': CIEL}, 'url'), ({'valueSetVersion': 'v9'}, 'valueSetVersion')):
            response = self.client_for().get('/orgs/Acme/ValueSet/fevers/$expand', params)
            self.assertEqual(response.status_code, 400 if expression == 'url' else 404, params)
        self.assertEqual(self.client_for().get(f'/fhir/ValueSet/{self.fevers_v1.id}/$expand', {'url': CIEL})
                         .status_code, 400)
        self.assertEqual(self.client_for().get('/orgs/Acme/ValueSet/nothing/$expand').status_code, 404)

    def test_xml(self):
        response = self.client_for().get('/fhir/ValueSet/$expand', {'url': FEVERS, '_format': 'xml'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/fhir+xml; charset=utf-8')
        root = etree.fromstring(response.content)
        self.assertEqual(root.tag, '{http://hl7.org/fhir}ValueSet')
        value_set = from_xml(response.content)
        self.assertEqual(value_set['expansion']['total'], 3)
        self.assertEqual([member['code'] for member in value_set['expansion']['contains']], ['117053', '103', 'batch'])
        self.assertTrue(value_set['expansion']['contains'][1]['inactive'])

    # cost

    def test_a_filtered_page_matches_names_once(self):
        """A page larger than the matching members reads the name match once, for both total and contains."""
        with CaptureQueriesContext(connection) as context:
            expansion = self.expansion(self.expand(url=FEVERS, filter='infect', count='1000'))
        self.assertEqual((expansion['total'], expansion['offset'], expansion['contains']), (1, 0, [INFECTIOUS]))
        self.assertEqual(len(name_matches(context.captured_queries)), 1)

    def test_a_filtered_page_with_an_offset_matches_names_once(self):
        """The total counts every match, and the offset selects a page in id order without matching names again."""
        for number in range(30):
            self.fevers_v1.expansion.concepts.add(ConceptFactory(
                parent=self.ciel, mnemonic=f'x{number}', sources=[self.ciel_v1, self.ciel_v2],
                names=[name(f'Extra {number}', preferred=True)]))
        with CaptureQueriesContext(connection) as context:
            expansion = self.expansion(self.expand(url=FEVERS, filter='extra', count='2', offset='1'))
        self.assertEqual((expansion['total'], expansion['offset']), (30, 1))
        self.assertEqual(expansion['contains'], [
            {'system': CIEL, 'version': 'v2', 'code': 'x1', 'display': 'Extra 1'},
            {'system': CIEL, 'version': 'v2', 'code': 'x2', 'display': 'Extra 2'}])
        self.assertEqual(len(name_matches(context.captured_queries)), 1)

    def test_an_empty_filtered_page_reads_no_page_or_names(self):
        """A zero count, an offset past the matches and no matches read no page or names."""
        resolution = 6 if self.registry else 4  # with the versions the caller is shown
        for text, count, offset, total in (('infect', '0', '0', 1), ('infect', '2', '1', 1),
                                            ('missing', '1000', '0', 0)):
            with self.assertNumQueries(resolution + 4):
                expansion = self.expansion(self.expand(url=FEVERS, filter=text, count=count, offset=offset))
            self.assertEqual((expansion['total'], expansion['offset']), (total, int(offset)))
            self.assertNotIn('contains', expansion)

    def test_a_fixed_number_of_queries(self):
        """Resolution, the stored expansion, the versions the caller is shown, the pins of the rows' releases and the
        rows (Expander.rows), what a filter keeps, one page and its names: whatever the size of the expansion, and with
        count=0 no page.
        """
        # the toggle, the repository, its release (+ the registry's two), and the versions shown
        resolution = 6 if self.registry else 4
        with self.assertNumQueries(resolution + 5):
            self.expand(url=FEVERS)
        for number in range(30):
            self.fevers_v1.expansion.concepts.add(ConceptFactory(
                parent=self.ciel, mnemonic=f'x{number}', sources=[self.ciel_v1, self.ciel_v2],
                names=[name(f'Extra {number}', preferred=True)]))
        self.fevers_v1.expansion.concepts.add(ConceptFactory(  # a word after an encoded character: same statements
            parent=self.ciel, mnemonic=quote('QX–ZZ9'), sources=[self.ciel_v2], names=[name('Range', preferred=True)]))
        for params, named in (({}, 0), ({'count': '10', 'offset': '20', 'filter': 'extra', 'activeOnly': 'true'}, 1),
                              ({'displayLanguage': 'fr', 'includeDesignations': 'true'}, 0),
                              ({'filter': 'zz9 range'}, 1), ({'activeOnly': 'true'}, 0)):
            with self.assertNumQueries(resolution + 5 + named):
                self.assertEqual(self.expand(url=FEVERS, **params).status_code, 200)
        with self.assertNumQueries(resolution + 3):
            self.expand(url=FEVERS, count='0')
        for params in ({}, {'activeOnly': 'true'}):
            with self.assertNumQueries(resolution + 3):  # an empty page: no page or names to read
                self.expand(url=FEVERS, offset='100', **params)


class ExpandWithoutRegistryTest(ExpandCases, OCLTestCase):
    registry = False


class ExpandWithRegistryTest(ExpandCases, OCLTestCase):
    registry = True


class ExpandSnapshotTest(OCLAPITransactionTestCase):
    def test_a_selection_removed_while_a_request_is_answered_changes_none_of_the_answer(self):
        """In an expansion that keeps versions apart, whose rows and what selected them are read in two statements: a
        row only a private release selected would be listed as HEAD's if that were removed between them"""
        set_registry_toggle(False)
        org = OrganizationFactory(mnemonic='Acme')
        head = source(org, 'CIEL', canonical_url=CIEL)
        release, private = (source(org, 'CIEL', version, released=True, canonical_url=CIEL, public_access=access)
                            for version, access in (('v1', 'View'), ('v2', ACCESS_TYPE_NONE)))
        first, second = (ConceptFactory(parent=head, mnemonic=code, sources=[head, version])
                         for code, version in (('first', release), ('second', private)))
        value_set = collection(org, 'fevers', 'v1', released=True, canonical_url=FEVERS)
        collection(org, 'fevers', canonical_url=FEVERS)
        expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=value_set, versions_apart=True)
        Collection.objects.filter(id=value_set.id).update(expansion_uri=expansion.uri)

        def select(row, version):
            ConceptMembership.objects.create(expansion=expansion, concept=row, source_version=version)
            expansion.concepts.add(row)
            connection.close()
        select(first, release)
        select(second, private)
        memberships, reads = Expander.memberships, []

        def remove():
            ConceptMembership.objects.filter(expansion=expansion, concept=second).delete()
            connection.close()

        def another_request_first(expander):
            if not reads:  # after the rows
                self.assertEqual({row.id for row in expander.rows}, {first.id, second.id})
                other = Thread(target=remove)
                other.start()
                other.join()
            reads.append(expander)
            return memberships(expander)
        with patch.object(Expander, 'memberships', autospec=True, side_effect=another_request_first):
            response = APIClient().get('/fhir/ValueSet/$expand', {'url': FEVERS})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(ConceptMembership.objects.filter(concept=second).exists())
        self.assertEqual([item['code'] for item in response.data['expansion']['contains']], ['first'])


def add_empty_value_set():
    """FEVERS, whose default expansion holds nothing"""
    set_registry_toggle(False)
    org = OrganizationFactory(mnemonic='Acme')
    value_set = collection(org, 'fevers', 'v1', released=True, canonical_url=FEVERS)
    collection(org, 'fevers', canonical_url=FEVERS)
    value_set.expansion_uri = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=value_set).uri
    value_set.save()


class ExpandTimeoutTest(OCLAPITransactionTestCase):
    """$expand's statements are bounded as a search's are: one the database cancels is too costly (422)."""

    def test_a_cancelled_statement_is_too_costly(self):
        add_empty_value_set()

        def slow(*_):
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_sleep(1)')

        with override_settings(FHIR_SEARCH_TIMEOUT_MS=50), patch('core.fhir.ops.expand.Expander.used', slow):
            response = APIClient().get('/fhir/ValueSet/$expand', {'url': FEVERS})
        self.assertEqual(response.status_code, 422, response.data)
        issue = response.data['issue'][0]
        self.assertEqual(issue['code'], 'too-costly')
        self.assertIn({'system': TX_ISSUE_TYPE_SYSTEM, 'code': 'too-costly'}, issue['details']['coding'])
        self.assertIn('expansion', issue['details']['text'])
        self.assertEqual(json.loads(APIClient().get('/fhir/ValueSet/$expand', {'url': FEVERS}).content)['expansion'][
            'total'], 0)


class ExpandSharedMemoryTest(OCLAPITransactionTestCase):
    """PostgreSQL keeps the hash tables a query's parallel workers share in shared memory, which can run out."""

    def test_its_queries_share_no_hash_tables_and_the_setting_ends_with_it(self):
        add_empty_value_set()
        seen, used_by = [], Expander.used

        def setting():
            with connection.cursor() as cursor:
                cursor.execute('SHOW enable_parallel_hash')
                return cursor.fetchone()[0]

        def look_first(expander):
            seen.append(setting())
            return used_by(expander)
        with patch.object(Expander, 'used', autospec=True, side_effect=look_first):
            response = APIClient().get('/fhir/ValueSet/$expand', {'url': FEVERS})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((seen, setting()), (['off'], 'on'))
        self.assertEqual(within_search_timeout(setting), 'on')  # a search's, or another operation's
        # a request that carries content reads stored expansions as $expand does
        self.assertEqual(timed_answer(lambda *_: setting(), None, SimpleNamespace(deadline=None)), 'off')
