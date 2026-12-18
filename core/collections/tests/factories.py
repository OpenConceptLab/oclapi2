import factory
from factory import Sequence, SubFactory

from core.collections.constants import VERSION_EXPANSION_LOCK
from core.collections.evaluation import ExpansionEvaluation
from core.collections.models import Collection, CollectionReference, Expansion, ExpansionParameters
from core.common.constants import ACCESS_TYPE_VIEW, HEAD
from core.common.utils import decode_string, is_unreadable_canonical, version_matches
from core.orgs.tests.factories import OrganizationFactory
from core.users.tests.factories import UserProfileFactory


class OrganizationCollectionFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Collection

    mnemonic = Sequence("collection{}".format)  # pylint: disable=consider-using-f-string
    name = Sequence("collection{}".format)  # pylint: disable=consider-using-f-string
    collection_type = "Dictionary"
    public_access = ACCESS_TYPE_VIEW
    default_locale = "en"
    supported_locales = ["en"]
    website = 'www.collection.com'
    description = 'This is a test collection'
    organization = SubFactory(OrganizationFactory)
    version = HEAD


class UserCollectionFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Collection

    mnemonic = Sequence("collection{}".format)  # pylint: disable=consider-using-f-string
    name = Sequence("collection{}".format)  # pylint: disable=consider-using-f-string
    collection_type = "Dictionary"
    public_access = ACCESS_TYPE_VIEW
    default_locale = "en"
    supported_locales = ["en"]
    website = 'www.collection.com'
    description = 'This is a test collection'
    user = SubFactory(UserProfileFactory)
    version = HEAD


class CollectionReferenceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = CollectionReference


class ExpansionFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Expansion

    mnemonic = Sequence('expansion{}'.format)  # pylint: disable=consider-using-f-string


def parameters_from_head(version):
    """What version create gives its seed for an expansion sent with parameters_from HEAD"""
    return {'parameters': version.resolve_expansion_parameters(None, HEAD)}


def build_with_lock(version):
    """A version's expansion as version create once built one with lock (the lock seed before parameters_from): HEAD's
    parameters, its system-version plus each source HEAD locked that it doesn't name (as written: a bare or wildcard
    entry stays so), wildcards pinned under FHIR's rules only, no default-valueset-version, and HEAD's value set locks,
    deleted locks and unresolved entries. Built as such an expansion is rebuilt. Expansions made so still exist"""
    version.seed_references()
    head_expansion = version.head.expansion
    parameters = dict(head_expansion.parameters or {})
    system_version = locked_system_version(head_expansion)
    if system_version:
        parameters[ExpansionParameters.INCLUDE_SYSTEM] = system_version
    expansion = ExpansionFactory(
        collection_version=version, mnemonic=f'autoexpand-{version.version}', built_with=VERSION_EXPANSION_LOCK,
        is_automatic=True, parameters=head_expansion.pin_wildcard_parameters(parameters),
        deleted_locked_repo_versions=list(head_expansion.deleted_locked_repo_versions or []),
        unresolved_repo_versions=unresolved_by_system_version(head_expansion))
    expansion.evaluated_collection_versions.set(head_expansion.evaluated_collection_versions.filter(is_active=True))
    Collection.objects.filter(id=version.id).update(expansion_uri=expansion.uri)
    expansion = Expansion.objects.get(id=expansion.id)
    expansion.seed_children(index=False, force_reevaluate=True)
    version.refresh_from_db()
    return expansion


def locked_system_version(head_expansion):
    """The lock seed's system-version: HEAD's entries as written, then one for each source it locked they don't name"""
    from core.sources.models import Source
    evaluation = ExpansionEvaluation()
    namespace = Expansion.get_system_version_namespace(head_expansion.collection_version.parent_url)
    value = str(ExpansionParameters.get_system_version(head_expansion.parameters) or '')
    entries = ExpansionParameters.entries_of(value)
    named = {evaluation.repository_of(Source, entry, namespace)
             for entry in entries if not is_unreadable_canonical(entry)} - {None}
    for repo_version in head_expansion.evaluated_source_versions.order_by('-id'):
        if repo_version.repository_key not in named:
            named.add(repo_version.repository_key)
            entries.append(Expansion.get_version_entry(repo_version, namespace, evaluation))
    locked = ','.join([*entries, *head_expansion.get_deleted_lock_entries(Source, named, namespace, evaluation)])
    if set(Expansion.get_system_version_conflicts(locked, namespace)) - set(
            Expansion.get_system_version_conflicts(value, namespace)):
        return value
    return locked


def unresolved_by_system_version(head_expansion):
    """What HEAD's parameters left unresolved, without what an entry naming a deleted lock did: that falls back"""
    unresolved = head_expansion.unresolved_by_parameters
    if not unresolved or not head_expansion.deleted_locked_repo_versions:
        return unresolved
    fallen_back = {entry for entry, repo_url, repo_version in Expansion.get_system_version_entry_repos(
        ExpansionParameters.get_system_version(head_expansion.parameters),
        Expansion.get_system_version_namespace(head_expansion.collection_version.parent_url)
    ) if any(lock['repo_url'] == repo_url and version_matches(decode_string(repo_version or ''), lock['version'])
             for lock in head_expansion.deleted_locked_repo_versions)}
    return [entry for entry in unresolved if entry['parameter'] not in fallen_back]
