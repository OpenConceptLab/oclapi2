"""
CodeSystem/$lookup (SVCM ITI-98, FHIR R4 $lookup) at the global base /fhir/ and at owner bases, GET and POST, at the
type and instance levels: the code system resolved as core.fhir.resolve does (released versions only, the newest the
caller is shown unless one is named, public only at /fhir/), with the URL registry toggle off and on; name, version
(the one resolved), display, code, system, abstract, designations and the inactive property; retired codes found and
flagged; displayLanguage; errors as OperationOutcomes with the IG's tx-issue-type codes; a code system the caller
isn't shown answers as a missing one; a fixed number of queries. OpenConceptLab/ocl_online#451.
"""
import json

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from core.collections.tests.factories import ExpansionFactory
from core.common.constants import ACCESS_TYPE_NONE
from core.common.tests import OCLTestCase
from core.concepts.tests.factories import ConceptFactory, ConceptNameFactory
from core.fhir.outcomes import TX_ISSUE_TYPE_SYSTEM
from core.fhir.tests_search import source, collection
from core.orgs.tests.factories import OrganizationFactory
from core.url_registry.factories import GlobalURLRegistryFactory
from core.url_registry.tests_resolution import set_registry_toggle
from core.users.models import UserProfile
from core.users.tests.factories import UserProfileFactory

CIEL = 'https://CIELterminology.org'
ICD10 = 'http://hl7.org/fhir/sid/icd-10'
HIV = 'http://moh.example/fhir/CodeSystem/hiv'
REST = 'http://hl7.org/fhir/restful-interaction'
SHARED = 'http://example.org/fhir/CodeSystem/shared'
NEWEST_PRIVATE = 'http://example.org/fhir/CodeSystem/newest-private'
UNKNOWN = 'http://example.org/ocl-fhir-conformance/unknown-system'
FEVERS = 'https://example.org/fhir/ValueSet/fevers'
INACTIVE = {'name': 'property', 'part': [
    {'name': 'code', 'valueCode': 'inactive'}, {'name': 'value', 'valueBoolean': False}]}


def name(text, locale='en', preferred=False, name_type='Fully-Specified'):
    return ConceptNameFactory.build(name=text, locale=locale, locale_preferred=preferred, type=name_type)


class OpsCorpusMixin:
    """
    CIEL with two releases: 117053 in both (names in three languages), retired 103 in the newer, 999 in the older only.
    WHO's ICD-10, whose release has no canonical of its own; HL7's restful-interaction, whose 'batch' has no names.
    MOH's private code system (members see it at MOH's base). A canonical held privately (lower id) and publicly; a
    code system whose newest release is private. Acme's public value set 'fevers', whose release's default expansion
    holds CIEL 117053 and 103, MOH's P1 and HL7's batch. `registry` is the URL registry toggle: off as in production,
    or on with the curated registry's global entries (none for private repositories).
    """
    registry = False

    @classmethod
    def setUpTestData(cls):  # pylint: disable=too-many-statements
        super().setUpTestData()
        set_registry_toggle(cls.registry)
        cls.admin = UserProfile.objects.get(username='ocladmin')
        cls.ciel_org = OrganizationFactory(mnemonic='CIEL')
        cls.who = OrganizationFactory(mnemonic='WHO')
        cls.hl7 = OrganizationFactory(mnemonic='HL7')
        cls.moh = OrganizationFactory(mnemonic='MOH')
        cls.acme = OrganizationFactory(mnemonic='Acme')
        cls.moh_member = UserProfileFactory(username='moh-member')
        cls.moh.members.add(cls.moh_member)
        cls.outsider = UserProfileFactory(username='outsider')
        cls.jdoe = UserProfileFactory(username='jdoe')

        cls.ciel = source(cls.ciel_org, 'CIEL', canonical_url=CIEL, default_locale='en', supported_locales=['en'])
        cls.ciel_v1 = source(cls.ciel_org, 'CIEL', 'v1', released=True, canonical_url=CIEL)
        cls.ciel_v2 = source(cls.ciel_org, 'CIEL', 'v2', released=True, canonical_url=CIEL)
        cls.infectious = ConceptFactory(
            parent=cls.ciel, mnemonic='117053', sources=[cls.ciel_v1, cls.ciel_v2], names=[
                name('Infectious enteritis', preferred=True), name('Entérite infectieuse', 'fr', True),
                name('enteritis infecciosa', 'es'), name('Enteritis of infectious origin', name_type='Synonym')])
        cls.retired = ConceptFactory(parent=cls.ciel, mnemonic='103', retired=True, sources=[cls.ciel_v2],
                                     names=[name('HIV antibody', preferred=True)])
        cls.older = ConceptFactory(parent=cls.ciel, mnemonic='999', sources=[cls.ciel_v1],
                                   names=[name('Older code', preferred=True)])

        cls.icd = source(cls.who, 'ICD-10-WHO', canonical_url=ICD10)
        cls.icd_2019 = source(cls.who, 'ICD-10-WHO', 'ICD102019', released=True, canonical_url=None)
        ConceptFactory(parent=cls.icd, mnemonic='S20.4', sources=[cls.icd_2019],
                       names=[name('Other superficial injuries of back wall of thorax', preferred=True)])
        cls.rest = source(cls.hl7, 'restful-interaction', canonical_url=REST)
        cls.rest_v1 = source(cls.hl7, 'restful-interaction', '4.0.1', released=True, canonical_url=REST)
        cls.batch = ConceptFactory(parent=cls.rest, mnemonic='batch', sources=[cls.rest_v1])

        cls.hiv = source(cls.moh, 'hiv', canonical_url=HIV, public_access=ACCESS_TYPE_NONE)
        cls.hiv_v1 = source(cls.moh, 'hiv', 'v1', released=True, canonical_url=HIV, public_access=ACCESS_TYPE_NONE)
        cls.private_code = ConceptFactory(parent=cls.hiv, mnemonic='P1', sources=[cls.hiv_v1],
                                          names=[name('Private code', preferred=True)])

        private_shared = source(cls.jdoe, 'shared', canonical_url=SHARED, public_access=ACCESS_TYPE_NONE)
        private_shared_v1 = source(cls.jdoe, 'shared', 'v1', released=True, canonical_url=SHARED,
                                   public_access=ACCESS_TYPE_NONE)
        ConceptFactory(parent=private_shared, mnemonic='S1', sources=[private_shared_v1],
                       names=[name('Private copy', preferred=True)])
        cls.public_shared = source(cls.hl7, 'shared', canonical_url=SHARED)
        cls.public_shared_v1 = source(cls.hl7, 'shared', 'v1', released=True, canonical_url=SHARED)
        ConceptFactory(parent=cls.public_shared, mnemonic='S1', sources=[cls.public_shared_v1],
                       names=[name('Public copy', preferred=True)])

        cls.newest_private = source(cls.hl7, 'newest', canonical_url=NEWEST_PRIVATE)
        cls.newest_public_v1 = source(cls.hl7, 'newest', 'v1', released=True, canonical_url=NEWEST_PRIVATE)
        cls.newest_private_v2 = source(cls.hl7, 'newest', 'v2', released=True, canonical_url=NEWEST_PRIVATE,
                                       public_access=ACCESS_TYPE_NONE)
        ConceptFactory(parent=cls.newest_private, mnemonic='N1',
                       sources=[cls.newest_public_v1, cls.newest_private_v2], names=[name('N one', preferred=True)])

        cls.fevers = collection(cls.acme, 'fevers', canonical_url=FEVERS)
        cls.fevers_v1 = collection(cls.acme, 'fevers', 'v1', released=True, canonical_url=FEVERS)
        expansion = ExpansionFactory(mnemonic='autoexpand-v1', collection_version=cls.fevers_v1)
        expansion.concepts.add(cls.infectious, cls.retired, cls.private_code, cls.batch)
        expansion.evaluated_source_versions.add(cls.ciel_v2)
        cls.fevers_v1.expansion_uri = expansion.uri
        cls.fevers_v1.save()

        if cls.registry:
            for url, owner in ((CIEL, cls.ciel_org), (ICD10, cls.who), (REST, cls.hl7), (SHARED, cls.hl7),
                               (NEWEST_PRIVATE, cls.hl7), (FEVERS, cls.acme)):
                GlobalURLRegistryFactory(url=url, namespace=owner.uri)

    @staticmethod
    def client_for(user=None):
        client = APIClient()
        if user:
            client.force_authenticate(user)
        return client

    def get(self, operation, base='/fhir', user=None, resource='CodeSystem', **params):
        return self.client_for(user).get(f'{base}/{resource}/{operation}', params)

    def post(  # pylint: disable=too-many-arguments
            self, operation, parameters, base='/fhir', user=None, resource='CodeSystem'):
        return self.client_for(user).post(
            f'{base}/{resource}/{operation}', json.dumps({'resourceType': 'Parameters', 'parameter': parameters}),
            content_type='application/fhir+json')

    @staticmethod
    def by_name(response):
        """A Parameters response's parameters: {name: parameter}, each designation in `designations`."""
        parameters = {}
        for parameter in response.data['parameter']:
            if parameter['name'] == 'designation':
                parameters.setdefault('designations', []).append(parameter)
            else:
                parameters[parameter['name']] = parameter
        return parameters

    def assert_outcome(self, response, status_code, issue, tx_issue_type):
        self.assertEqual(response.status_code, status_code, response.data)
        self.assertEqual(response.data['resourceType'], 'OperationOutcome')
        self.assertEqual(response.data['issue'][0]['code'], issue)
        self.assertEqual(response.data['issue'][0]['details']['coding'],
                         [{'system': TX_ISSUE_TYPE_SYSTEM, 'code': tx_issue_type}])


class LookupCases(OpsCorpusMixin):
    def lookup(self, **params):
        return self.get('$lookup', **params)

    def test_answers_name_version_display_code_system_abstract_designations_and_inactive(self):
        response = self.lookup(system=CIEL, code='117053')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['parameter'][:6], [
            {'name': 'name', 'valueString': 'CIEL'},
            {'name': 'version', 'valueString': 'v2'},
            {'name': 'display', 'valueString': 'Infectious enteritis'},
            {'name': 'code', 'valueCode': '117053'},
            {'name': 'system', 'valueUri': CIEL},
            {'name': 'abstract', 'valueBoolean': False},
        ])
        self.assertEqual(response.data['parameter'][-1], INACTIVE)
        designations = sorted(
            [{part['name']: next(value for key, value in part.items() if key.startswith('value'))
              for part in designation['part']} for designation in self.by_name(response)['designations']],
            key=lambda designation: designation['value'])
        self.assertEqual(designations, [
            {'language': 'en', 'use': {'code': 'Synonym'}, 'value': 'Enteritis of infectious origin'},
            {'language': 'fr', 'use': {'code': 'Fully-Specified'}, 'value': 'Entérite infectieuse'},
            {'language': 'en', 'use': {'code': 'Fully-Specified'}, 'value': 'Infectious enteritis'},
            {'language': 'es', 'use': {'code': 'Fully-Specified'}, 'value': 'enteritis infecciosa'},
        ])

    def test_designations_are_in_the_order_written(self):
        """In $lookup and $expand, whichever of the concept's names was saved last: its row moves in its table."""
        def listed():
            looked_up = [part['valueString'] for designation in self.by_name(
                self.lookup(system=CIEL, code='117053'))['designations'] for part in designation['part']
                         if part['name'] == 'value']
            member = self.get('$expand', resource='ValueSet', url=FEVERS, includeDesignations='true', count='1').data[
                'expansion']['contains'][0]
            return looked_up, [designation['value'] for designation in member['designation']]
        written = ['Infectious enteritis', 'Entérite infectieuse', 'enteritis infecciosa',
                   'Enteritis of infectious origin']
        self.assertEqual(listed(), (written, written))
        self.infectious.names.filter(name='enteritis infecciosa').update(created_at=timezone.now())
        self.assertEqual(listed(), (written, written))

    def test_answers_the_version_it_resolved(self):
        """The version named, else the newest release; never the repository's latest when another was named."""
        self.assertEqual(self.by_name(self.lookup(system=CIEL, code='117053', version='v1'))['version']['valueString'],
                         'v1')
        older = self.lookup(system=CIEL, code='999', version='v1')
        self.assertEqual(older.status_code, 200, older.data)
        self.assertEqual((self.by_name(older)['version']['valueString'], self.by_name(older)['display']['valueString']),
                         ('v1', 'Older code'))
        self.assert_outcome(self.lookup(system=CIEL, code='999'), 404, 'not-found', 'invalid-code')
        self.assertEqual(self.by_name(self.lookup(system=f'{CIEL}|v1', code='999'))['version']['valueString'], 'v1')

    def test_a_release_without_a_canonical_of_its_own_resolves_by_its_repository(self):
        response = self.lookup(system=ICD10, code='S20.4', version='ICD102019')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['version']['valueString'], 'ICD102019')
        self.assertEqual(self.by_name(response)['system']['valueUri'], ICD10)

    def test_a_retired_code_is_found_and_flagged_inactive(self):
        response = self.lookup(system=CIEL, code='103')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['property']['part'][1], {'name': 'value', 'valueBoolean': True})
        self.assertEqual(self.by_name(response)['display']['valueString'], 'HIV antibody')

    def test_display_language(self):
        response = self.lookup(system=CIEL, code='117053', displayLanguage='fr')
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Entérite infectieuse')
        # a language the concept has no name in: its own display
        response = self.lookup(system=CIEL, code='117053', displayLanguage='ru')
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Infectious enteritis')

    def test_languages_are_bcp_47_tags_and_display_language_takes_either_spelling(self):
        """OCL's pt_BR is pt-BR in FHIR; displayLanguage finds it by either spelling, in any case (ocl_issues#3031)."""
        ConceptNameFactory(concept=self.infectious, name='Enterite infecciosa', locale='pt_BR', locale_preferred=True)

        for language in ('pt-BR', 'pt_BR', 'PT-br'):
            response = self.lookup(system=CIEL, code='117053', displayLanguage=language)
            self.assertEqual(self.by_name(response)['display']['valueString'], 'Enterite infecciosa', language)
        languages = {part['valueCode'] for designation in self.by_name(response)['designations']
                     for part in designation['part'] if part['name'] == 'language'}
        self.assertEqual(languages, {'en', 'es', 'fr', 'pt-BR'})
        self.assertEqual(self.infectious.names.get(name='Enterite infecciosa').locale, 'pt_BR')  # stored as it was

    def test_a_concept_without_names_is_displayed_by_its_code(self):
        response = self.lookup(system=REST, code='batch')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['display'], {'name': 'display', 'valueString': 'batch'})
        self.assertNotIn('designations', self.by_name(response))

    def test_errors(self):
        self.assert_outcome(self.lookup(system=CIEL, code='nope'), 404, 'not-found', 'invalid-code')
        for name_, value in (('code', '117053\x00'), ('version', 'v1\x00'), ('version', 'v1%00')):
            response = self.lookup(**{'system': CIEL, 'code': '117053', name_: value})
            self.assertEqual((response.status_code, response.data['issue'][0]['expression']), (400, [name_]))
        self.assertNotIn('expression', self.lookup(system=CIEL, code='nope').data['issue'][0])
        for params in ({'system': UNKNOWN, 'code': '1'}, {'system': CIEL, 'code': '117053', 'version': 'nope'}):
            response = self.lookup(**params)
            self.assert_outcome(response, 422, 'not-found', 'not-found')
            self.assertNotIn('expression', response.data['issue'][0])
        for params, missing in (({'system': CIEL}, 'code'), ({'code': '117053'}, 'system'), ({}, 'code')):
            response = self.lookup(**params)
            self.assert_outcome(response, 400, 'invalid', 'invalid-data')
            self.assertEqual(response.data['issue'][0]['expression'], [missing])

    def test_post(self):
        for value_types in (('valueUri', 'valueCode', 'valueString'), ('valueString', 'valueString', 'valueString')):
            response = self.post('$lookup', [
                {'name': 'system', value_types[0]: CIEL}, {'name': 'code', value_types[1]: '117053'},
                {'name': 'version', value_types[2]: 'v1'}])

            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(self.by_name(response)['version']['valueString'], 'v1')
            self.assertEqual(self.by_name(response)['code']['valueCode'], '117053')
        response = self.client_for().post(
            '/fhir/CodeSystem/$lookup',
            '<Parameters xmlns="http://hl7.org/fhir"><parameter><name value="system"/><valueUri value="'
            f'{CIEL}"/></parameter><parameter><name value="code"/><valueCode value="103"/></parameter></Parameters>',
            content_type='application/fhir+xml', HTTP_ACCEPT='application/fhir+xml')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'<valueString value="HIV antibody"/>', response.content)

    def test_a_coding(self):
        response = self.post('$lookup', [
            {'name': 'coding', 'valueCoding': {'system': CIEL, 'code': '999', 'version': 'v1'}}])
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Older code')
        response = self.post('$lookup', [{'name': 'coding', 'valueCoding': {'system': CIEL}}])
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')
        self.assertEqual(response.data['issue'][0]['expression'], ['coding'])

    def test_the_instance_level(self):
        response = self.get(f'{self.ciel_v1.id}/$lookup', code='999')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['version']['valueString'], 'v1')
        response = self.get(f'{self.icd_2019.id}/$lookup', code='S20.4')  # a release with no canonical of its own
        self.assertEqual(self.by_name(response)['system']['valueUri'], ICD10)

        response = self.get('CIEL/$lookup', base='/orgs/CIEL', code='117053')
        self.assertEqual(self.by_name(response)['version']['valueString'], 'v2')
        response = self.get('CIEL/$lookup', base='/orgs/CIEL', code='999', version='v1')
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Older code')
        response = self.post('CIEL/$lookup/', [{'name': 'code', 'valueCode': '103'}], base='/orgs/CIEL')
        self.assertEqual(self.by_name(response)['display']['valueString'], 'HIV antibody')

        self.assert_outcome(self.get('CIEL/$lookup', code='117053'), 404, 'not-found', 'not-found')
        self.assert_outcome(self.get(f'{self.hiv_v1.id}/$lookup', code='P1', user=self.moh_member),
                            404, 'not-found', 'not-found')
        response = self.get('hiv/$lookup', base='/orgs/MOH', code='P1', user=self.moh_member)
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Private code')

    def test_a_code_system_the_caller_is_not_shown_answers_as_a_missing_one(self):
        member = self.get('$lookup', base='/orgs/MOH', user=self.moh_member, system=HIV, code='P1')
        self.assertEqual(member.status_code, 200, member.data)
        self.assertEqual(self.by_name(member)['display']['valueString'], 'Private code')

        hidden = [self.get('$lookup', base=base, user=user, system=HIV, code=code)
                  for base, user in (('/fhir', None), ('/fhir', self.outsider), ('/fhir', self.moh_member),
                                     ('/orgs/MOH', None), ('/orgs/MOH', self.outsider))
                  for code in ('P1', 'nope')]
        self.hiv.is_active = False  # now it doesn't exist
        self.hiv.save()
        missing = self.get('$lookup', system=HIV, code='P1')
        self.assertEqual(missing.status_code, 422)
        for response in hidden:
            self.assertEqual((response.status_code, response.content), (missing.status_code, missing.content))

    def test_a_private_copy_of_a_canonical_does_not_hide_the_public_one(self):
        response = self.lookup(system=SHARED, code='S1')
        self.assertEqual(self.by_name(response)['display']['valueString'], 'Public copy')

    def test_the_default_version_is_the_newest_release_the_caller_is_shown(self):
        response = self.lookup(system=NEWEST_PRIVATE, code='N1')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['version']['valueString'], 'v1')
        response = self.get('$lookup', base='/orgs/HL7', user=self.admin, system=NEWEST_PRIVATE, code='N1')
        self.assertEqual(self.by_name(response)['version']['valueString'], 'v2')

    def test_a_hidden_version_in_a_path_answers_as_a_missing_one(self):
        """A private version named in an OCL path is not found, exactly as one that doesn't exist (Codex F1.1)."""
        path = '/orgs/HL7/CodeSystem/newest/v2/'
        hidden = self.lookup(system=path, code='N1')
        self.assertEqual(hidden.status_code, 422, hidden.data)
        self.assertEqual(self.by_name(self.lookup(system='/orgs/HL7/CodeSystem/newest/v1/', code='N1'))['version'],
                         {'name': 'version', 'valueString': 'v1'})
        self.newest_private_v2.is_active = False
        self.newest_private_v2.save()
        self.assertEqual(self.lookup(system=path, code='N1').content, hidden.content)

    def test_a_path_naming_a_version_and_another_version_named(self):
        """
        An OCL path naming one version with another named (version, url|version, HEAD, a coding's) names no version
        OCL holds: a private version in the path answers byte for byte as a missing one, at /fhir/ and at an owner base
        for a non-member (adversarial A.1).
        """
        path = '/orgs/HL7/CodeSystem/newest/v2/'
        requests = [
            ('get', {'system': path, 'version': 'v1', 'code': 'N1'}), ('get', {'system': f'{path}|v1', 'code': 'N1'}),
            ('get', {'system': path, 'version': 'HEAD', 'code': 'N1'}),
            ('post', [{'name': 'coding', 'valueCoding': {'system': path, 'version': 'v1', 'code': 'N1'}}])]
        def ask(base, user, method, inputs):
            if method == 'get':
                return self.get('$lookup', base=base, user=user, **inputs)
            return self.post('$lookup', inputs, base=base, user=user)
        bases = [('/fhir', None), ('/orgs/HL7', None), ('/orgs/HL7', self.outsider)]
        hidden = [(base, user, method, inputs, ask(base, user, method, inputs))
                  for base, user in bases for method, inputs in requests]
        self.newest_private_v2.is_active = False
        self.newest_private_v2.save()
        for base, user, method, inputs, response in hidden:
            missing = ask(base, user, method, inputs)
            self.assertEqual((response.status_code, response.content), (missing.status_code, missing.content),
                             (base, method, inputs))
            self.assertEqual(response.status_code, 422, (base, method, inputs))

    def test_an_owner_base_costs_the_same_for_a_hidden_and_an_unknown_code_system(self):
        """Anonymous, at an owner base: a private code system costs the queries an unknown one does (adversarial A.3).
        For a signed-in non-member the membership check remains, and with the registry an owner-base match stops the
        fall-through to the global entry: both are decision A.3's."""
        if self.registry:
            self.skipTest('with the registry, an owner-base match stops the fall-through (decision A.3)')
        counts = {}
        for name_, operation, params, status_code in (
                ('hidden', '$lookup', {'system': HIV}, 422),
                ('unknown', '$lookup', {'system': 'http://moh.example/fhir/CodeSystem/nope'}, 422),
                ('hidden instance', 'hiv/$lookup', {}, 404), ('unknown instance', 'nope/$lookup', {}, 404)):
            with CaptureQueriesContext(connection) as context:
                response = self.get(operation, base='/orgs/MOH', code='P1', **params)
            self.assertEqual(response.status_code, status_code, name_)
            counts[name_] = len(context.captured_queries)
        self.assertEqual(counts['hidden'], counts['unknown'])
        self.assertEqual(counts['hidden instance'], counts['unknown instance'])

    def test_an_instance_and_a_coding_of_another_system(self):
        """At the instance level, a coding names the code system it is from: another one's code isn't looked up."""
        response = self.post('CIEL/$lookup', [{'name': 'coding', 'valueCoding': {'system': ICD10, 'code': '117053'}}],
                             base='/orgs/CIEL')
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')
        self.assertEqual(response.data['issue'][0]['expression'], ['Coding.system'])
        response = self.post('CIEL/$lookup', [{'name': 'coding', 'valueCoding': {'system': CIEL, 'code': '117053'}}],
                             base='/orgs/CIEL')
        self.assertEqual(response.status_code, 200, response.data)

    def test_an_instance_and_another_version_or_system_named(self):
        """
        At the instance level, the id names the code system version: a version (the version parameter, or a coding's)
        or a system parameter naming another one is a 400, never answered from the instance (Codex F2.1, F2.2).
        """
        global_ciel_v1 = f'{self.ciel_v1.id}/$lookup'
        for base, operation, params, expression in (
                ('/fhir', global_ciel_v1, {'code': '999', 'version': 'v2'}, 'version'),
                ('/fhir', global_ciel_v1, {'code': '999', 'system': ICD10}, 'system'),
                ('/orgs/CIEL', 'CIEL/$lookup', {'code': '117053', 'system': ICD10}, 'system')):
            response = self.get(operation, base=base, **params)
            self.assert_outcome(response, 400, 'invalid', 'invalid-data')
            self.assertEqual(response.data['issue'][0]['expression'], [expression], (base, params))
        for base, operation, extra, expression in (
                ('/fhir', global_ciel_v1, [], 'Coding.version'),
                ('/orgs/CIEL', 'CIEL/$lookup', [{'name': 'version', 'valueString': 'v1'}], 'Coding.version'),
                ('/orgs/CIEL', 'CIEL/$lookup', [{'name': 'system', 'valueUri': ICD10}], 'system')):
            coding = {'system': CIEL, 'code': '999', 'version': 'v2' if expression.endswith('version') else 'v1'}
            response = self.post(operation, [{'name': 'coding', 'valueCoding': coding}, *extra], base=base)
            self.assert_outcome(response, 400, 'invalid', 'invalid-data')
            self.assertEqual(response.data['issue'][0]['expression'], [expression], (base, extra))
        # the instance's own version, named any of these ways, is answered
        response = self.get(global_ciel_v1, code='999', version='v1', system=f'{CIEL}|v1')
        self.assertEqual(self.by_name(response)['version']['valueString'], 'v1')
        response = self.post('CIEL/$lookup', [{'name': 'coding', 'valueCoding': {
            'system': CIEL, 'code': '999', 'version': 'v1'}}], base='/orgs/CIEL')
        self.assertEqual(self.by_name(response)['version']['valueString'], 'v1')

    def test_an_owner_instance_serves_head_when_named(self):
        """
        At an owner base, CodeSystem/{id}/$lookup serves HEAD when version=HEAD names it, as the type level does
        (design D6), with HEAD's visibility rule; a global id names a release, so HEAD there is a conflict (Codex F3.1).
        """
        ConceptFactory(parent=self.ciel, mnemonic='H1', names=[name('In HEAD only', preferred=True)])
        response = self.get('CIEL/$lookup', base='/orgs/CIEL', code='H1', version='HEAD')
        self.assertEqual(response.status_code, 200, response.data)
        answer = self.by_name(response)
        self.assertEqual((answer['version']['valueString'], answer['display']['valueString']), ('HEAD', 'In HEAD only'))
        self.assert_outcome(self.get('CIEL/$lookup', base='/orgs/CIEL', code='H1'), 404, 'not-found', 'invalid-code')
        response = self.get('hiv/$lookup', base='/orgs/MOH', user=self.moh_member, code='P1', version='HEAD')
        self.assertEqual(self.by_name(response)['version']['valueString'], 'HEAD')
        hidden = self.get('hiv/$lookup', base='/orgs/MOH', user=self.outsider, code='P1', version='HEAD')
        self.assertEqual(hidden.status_code, 404)
        self.hiv.is_active = False
        self.hiv.save()
        self.assertEqual(self.get('hiv/$lookup', base='/orgs/MOH', code='P1', version='HEAD').content, hidden.content)
        response = self.get(f'{self.ciel_v1.id}/$lookup', code='999', version='HEAD')
        self.assert_outcome(response, 400, 'invalid', 'invalid-data')
        self.assertEqual(response.data['issue'][0]['expression'], ['version'])

    def test_a_deleted_concept_version_is_not_found(self):
        """A concept version deleted (is_active false) is gone, a retired one stays (Codex F1.4)."""
        ConceptFactory(parent=self.ciel, mnemonic='555', sources=[self.ciel_v2], is_active=False,
                       names=[name('Deleted', preferred=True)])
        self.assert_outcome(self.lookup(system=CIEL, code='555'), 404, 'not-found', 'invalid-code')

    def test_an_owner_instance_serves_a_named_unreleased_version(self):
        draft = source(self.ciel_org, 'CIEL', 'v3', canonical_url=CIEL)
        ConceptFactory(parent=self.ciel, mnemonic='D1', sources=[draft],
                       names=[name('In v3 only', preferred=True)])

        response = self.get('CIEL/$lookup', base='/orgs/CIEL', code='D1', version='v3')

        self.assertEqual(response.status_code, 200, response.data)
        answer = self.by_name(response)
        self.assertEqual((answer['version']['valueString'], answer['display']['valueString']), ('v3', 'In v3 only'))
        self.assert_outcome(self.get('CIEL/$lookup', base='/orgs/CIEL', code='D1'),
                            404, 'not-found', 'invalid-code')
        self.assert_outcome(self.get(f'{draft.id}/$lookup', code='D1', version='v3'),
                            404, 'not-found', 'not-found')
        response = self.client_for().get('/orgs/CIEL/CodeSystem/CIEL/', {'version': 'v3'})
        self.assert_outcome(response, 404, 'not-found', 'not-found')

    def test_a_private_unreleased_instance_version_is_visible_to_its_owner(self):
        draft = source(self.ciel_org, 'CIEL', 'v3', canonical_url=CIEL, public_access=ACCESS_TYPE_NONE)
        ConceptFactory(parent=self.ciel, mnemonic='D1', sources=[draft],
                       names=[name('In v3 only', preferred=True)])
        self.ciel_org.members.add(self.moh_member)
        for user in (None, self.outsider):
            hidden = self.get('CIEL/$lookup', base='/orgs/CIEL', user=user, code='D1', version='v3')
            missing = self.get('CIEL/$lookup', base='/orgs/CIEL', user=user, code='D1', version='missing')
            self.assert_outcome(hidden, 404, 'not-found', 'not-found')
            self.assert_outcome(missing, 404, 'not-found', 'not-found')
            self.assertEqual(hidden.content, missing.content)

        response = self.get('CIEL/$lookup', base='/orgs/CIEL', user=self.moh_member, code='D1', version='v3')
        self.assertEqual(response.status_code, 200, response.data)
        answer = self.by_name(response)
        self.assertEqual((answer['version']['valueString'], answer['display']['valueString']), ('v3', 'In v3 only'))
        self.assert_outcome(self.get('CIEL/$lookup', base='/orgs/CIEL', user=self.moh_member,
                                    code='D1', version='missing'), 404, 'not-found', 'not-found')

    def test_a_named_unreleased_instance_version_without_a_canonical_takes_its_repository_canonical(self):
        draft = source(self.ciel_org, 'CIEL', 'v3')
        ConceptFactory(parent=self.ciel, mnemonic='D1', sources=[draft],
                       names=[name('In v3 only', preferred=True)])

        response = self.get('CIEL/$lookup', base='/orgs/CIEL', system=CIEL, code='D1', version='v3')

        self.assertEqual(response.status_code, 200, response.data)
        answer = self.by_name(response)
        self.assertEqual(
            (answer['system']['valueUri'], answer['version']['valueString'], answer['display']['valueString']),
            (CIEL, 'v3', 'In v3 only'))

    def test_a_named_unreleased_instance_version_with_its_own_canonical_takes_its_repository_canonical_too(self):
        draft = source(self.ciel_org, 'CIEL', 'v3', canonical_url='https://example.org/old-ciel')
        ConceptFactory(parent=self.ciel, mnemonic='D1', sources=[draft],
                       names=[name('In v3 only', preferred=True)])

        for system in (CIEL, 'https://example.org/old-ciel'):
            response = self.get('CIEL/$lookup', base='/orgs/CIEL', system=system, code='D1', version='v3')

            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(self.by_name(response)['display']['valueString'], 'In v3 only')

    def test_a_version_named_with_a_path_takes_its_repository_canonical(self):
        draft = source(self.ciel_org, 'CIEL', 'v3')
        ConceptFactory(parent=self.ciel, mnemonic='D1', sources=[draft],
                       names=[name('In v3 only', preferred=True)])

        for params in ({'system': '/orgs/CIEL/CodeSystem/CIEL/', 'version': 'v3'},
                       {'system': '/orgs/CIEL/CodeSystem/CIEL/v3/'}):
            response = self.lookup(code='D1', **params)

            self.assertEqual(response.status_code, 200, response.data)
            answer = self.by_name(response)
            self.assertEqual((answer['system']['valueUri'], answer['version']['valueString']), (CIEL, 'v3'))

    def test_a_released_owner_instance_version_uses_three_queries(self):
        with self.assertNumQueries(3):
            response = self.get('CIEL/$lookup', base='/orgs/CIEL', code='999', version='v1')

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.by_name(response)['version']['valueString'], 'v1')

    def test_a_fixed_number_of_queries(self):
        """Resolution (the toggle, the repository, its release; the registry adds its entry and namespace owner), the
        concept and its names, however many concepts the code system holds."""
        count = 7 if self.registry else 5
        with self.assertNumQueries(count):
            self.lookup(system=CIEL, code='117053')
        for number in range(30):
            ConceptFactory(parent=self.ciel, mnemonic=f'x{number}', sources=[self.ciel_v2], names=[name(f'x {number}')])
        with self.assertNumQueries(count):
            self.lookup(system=CIEL, code='117053')
        with self.assertNumQueries(count - 1):  # no names to read
            self.lookup(system=CIEL, code='nope')


class LookupWithoutRegistryTest(LookupCases, OCLTestCase):
    registry = False


class LookupWithRegistryTest(LookupCases, OCLTestCase):
    registry = True
