import factory
from factory import Sequence, SubFactory

from core.collections.constants import VERSION_EXPANSION_LOCK
from core.collections.models import Collection, CollectionReference, Expansion
from core.common.constants import ACCESS_TYPE_VIEW, HEAD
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
    """A version's expansion as version create once built one with lock: HEAD's parameters and value set locks, built
    as such an expansion is rebuilt. Expansions made so still exist"""
    version.seed_references()
    head_expansion = version.head.expansion
    expansion = ExpansionFactory(
        collection_version=version, mnemonic=f'autoexpand-{version.version}', built_with=VERSION_EXPANSION_LOCK,
        is_automatic=True, parameters=head_expansion.get_parameters_to_recreate())
    expansion.evaluated_collection_versions.set(head_expansion.evaluated_collection_versions.filter(is_active=True))
    Collection.objects.filter(id=version.id).update(expansion_uri=expansion.uri)
    expansion = Expansion.objects.get(id=expansion.id)
    expansion.seed_children(index=False, force_reevaluate=True)
    version.refresh_from_db()
    return expansion
