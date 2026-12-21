import uuid
from datetime import datetime

from dirtyfields import DirtyFieldsMixin
from django.contrib.auth.models import AbstractUser, Group
from django.contrib.auth.password_validation import validate_password
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models, transaction
from rest_framework.authtoken.models import Token

from core.capabilities.policy import get_capability_policy
from core.common.mixins import SourceContainerMixin
from core.common.models import BaseModel, CommonLogoModel
from core.common.tasks import send_user_verification_email, send_user_reset_password_email
from core.common.utils import web_url
from core.users.constants import STAFF_GROUP, SUPERADMIN_GROUP, GUEST_GROUP, CORE_USER_GROUP
from .constants import USER_OBJECT_TYPE
from ..common.checksums import ChecksumModel


class Follow(models.Model):
    class Meta:
        db_table = 'follows'
        unique_together = ('follower', 'following_id', 'following_type')

    follower = models.ForeignKey('users.UserProfile', on_delete=models.CASCADE, related_name='following')
    follow_date = models.DateTimeField(auto_now_add=True)
    following_id = models.PositiveIntegerField()
    following_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    following = GenericForeignKey('following_type', 'following_id')

    @property
    def type(self):
        return 'Follow'

    def clean(self):
        if self.follower == self.following:
            raise ValidationError("User cannot follow themselves.")

    @property
    def uri(self):
        return f"/users/{self.follower.username}/following/{self.id}/"


class UserProfile(DirtyFieldsMixin, AbstractUser, BaseModel, CommonLogoModel, SourceContainerMixin, ChecksumModel):
    class Meta:
        db_table = 'user_profiles'
        swappable = 'AUTH_USER_MODEL'
        indexes = [
                      models.Index(fields=['uri']),
                      models.Index(fields=['public_access']),
                  ] + BaseModel.Meta.indexes

    OBJECT_TYPE = USER_OBJECT_TYPE
    first_name = models.CharField(max_length=100, blank=True)
    last_name = models.CharField(max_length=100, blank=True)
    organizations = models.ManyToManyField(
        'orgs.Organization', related_name='members', through='orgs.OrganizationMember')
    company = models.TextField(null=True, blank=True)
    sso_id = models.CharField(max_length=64, null=True, blank=True, unique=True)
    location = models.TextField(null=True, blank=True)
    preferred_locale = models.TextField(null=True, blank=True)
    website = models.TextField(null=True, blank=True)
    verified = models.BooleanField(default=True)
    verification_token = models.TextField(null=True, blank=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)
    followers = GenericRelation(Follow, object_id_field='following_id', content_type_field='following_type')
    bio = models.TextField(null=True, blank=True)

    mnemonic_attr = 'username'

    es_fields = {
        'username': {'sortable': False, 'filterable': True, 'exact': True},
        '_username': {'sortable': True, 'filterable': False, 'exact': False},
        'name': {'sortable': False, 'filterable': True, 'exact': True},
        '_name': {'sortable': True, 'filterable': False, 'exact': False},
        'date_joined': {'sortable': True, 'default': 'asc', 'filterable': False},
        'updated_by': {'sortable': False, 'filterable': False, 'facet': True},
        'company': {'sortable': True, 'filterable': True, 'exact': True},
        'location': {'sortable': True, 'filterable': True, 'exact': True},
        'is_superuser': {'sortable': False, 'filterable': True, 'exact': False, 'facet': True},
        'is_staff': {'sortable': False, 'filterable': False, 'exact': False, 'facet': True},
        'is_admin': {'sortable': False, 'filterable': False, 'exact': False, 'facet': True}
    }

    @property
    def events(self):
        from core.events.models import Event
        return Event.objects.filter(object_url=self.uri)

    def calculate_uri(self):
        return f"/users/{self.username}/"

    @staticmethod
    def get_search_document():
        from core.users.documents import UserProfileDocument
        return UserProfileDocument

    @staticmethod
    def get_brief_serializer():
        from core.users.serializers import UserListSerializer
        return UserListSerializer

    @property
    def status(self):
        if not self.is_active:
            return 'deactivated'
        if not self.verified:
            return 'verification_pending' if self.verification_token else 'unverified'

        return 'verified'

    @property
    def user(self):
        return self.username

    @property
    def name(self):
        name = self.first_name.strip()
        if self.last_name:
            name += f" {self.last_name.strip()}"
        return name

    @property
    def full_name(self):
        return self.name

    @property
    def mnemonic(self):
        return self.username

    @staticmethod
    def get_url_kwarg():
        return 'user'

    @property
    def organizations_url(self):
        return f"/users/{self.mnemonic}/orgs/"

    def update_password(self, password=None, hashed_password=None):
        if not password and not hashed_password:
            return None

        if password:
            try:
                validate_password(password)
                self.set_password(password)
            except ValidationError as ex:
                return {'errors': ex.messages}
        elif hashed_password:
            self.password = hashed_password

        if self.verification_token:
            self.verification_token = None
        self.save()
        self.refresh_token()
        return None

    def refresh_token(self):
        self.__delete_token()
        self.__create_token()

    def get_token(self):
        token = Token.objects.filter(user_id=self.id).first() or self.__create_token()
        return token.key

    def set_token(self, token):
        self.__delete_token()
        Token.objects.create(user=self, key=token)

    def is_admin_for(self, concept_container):  # pragma: no cover
        """Whether the user owns a repository or is any member of the org that does. Not an org's admin role."""
        user_id = concept_container.user_id
        if user_id and user_id == self.id:
            return True
        organization_id = concept_container.organization_id
        return self.organizations.filter(id=organization_id).exists()

    def __create_token(self):
        token, _ = Token.objects.get_or_create(user=self)
        return token

    def __delete_token(self):
        return Token.objects.filter(user=self).delete()

    @property
    def orgs_count(self):
        return self.organizations.count()

    @property
    def orgs_needing_this_admin(self):
        """The orgs that would be left with no active admin without this user."""
        return [org for org in self.organizations.all() if org.is_last_admin(self)]

    @property
    def owned_orgs_count(self):
        return self.organizations.filter(created_by=self).count()

    def send_verification_email(self):
        return send_user_verification_email.apply_async((self.id,), queue='default', permanent=False)

    def send_reset_password_email(self):
        return send_user_reset_password_email.apply_async((self.id,), queue='default', permanent=False)

    @property
    def email_verification_url(self):
        return f"{web_url()}/#/accounts/{self.username}/verify/{self.verification_token}/"

    @property
    def reset_password_url(self):
        return f"{web_url()}/#/accounts/{self.username}/password/reset/{self.verification_token}/"

    def mark_verified(self, token, force=False):
        if self.verified:
            return True

        if token == self.verification_token or force:
            self.verified = True
            self.verification_token = None
            self.deactivated_at = None
            self.save()
            return True

        return False

    @property
    def auth_groups(self):
        return self.groups.values_list('name', flat=True)

    def has_auth_group(self, group_name):
        return self.groups.filter(name=group_name).exists()

    def has_edit_access(self, user):
        """Whether `user` may edit this user's repositories, and so view the private ones: staff and the user."""
        if not (user and user.is_authenticated):
            return False
        return user.is_staff or self.id == user.id

    @property
    def is_guest_group(self):
        return self.has_auth_group(GUEST_GROUP)

    @property
    def is_core_group(self):
        return self.has_auth_group(CORE_USER_GROUP)

    def has_own_permission(self, permission):
        """
        is_staff is exempted the same way get_capability_limit() exempts it from every numeric cap ("the deliberate
        exception") - otherwise a staff account gets unlimited quota at the meter but a 403 at a permission's gate,
        unable to reach the endpoint it has budget for.
        """
        return self.is_staff or self.has_perm(permission)

    # Limits and usage are decided by settings.CAPABILITY_POLICY (core.capabilities.policy)
    def get_capability_limit(self, capability_id, owner=None):
        return get_capability_policy().get_limit(self, capability_id, owner=owner)

    def get_highest_capability_limit(self, capability_id):
        return get_capability_policy().get_highest_limit(self, capability_id)

    def get_capability_usage(self, capability_id, owner=None):
        return get_capability_policy().get_usage(self, capability_id, owner=owner)['used']

    def check_and_consume_capability(  # pylint: disable=too-many-arguments
            self, capability_id, units=1, action='', algorithm=None, map_project=None, run=None,
            idempotency_key=None, owner=None
    ):
        return get_capability_policy().consume(
            self, capability_id, units=units, idempotency_key=idempotency_key, owner=owner, action=action,
            algorithm=algorithm, map_project=map_project, run=run
        )

    def log_capability_event(  # pylint: disable=too-many-arguments
            self, capability_id, units=1, action='', algorithm=None, map_project=None, run=None
    ):
        """
        Attribution-only logging for a capability whose "used" is entirely derived from
        live domain state (mapper.projects -> map_projects_used) - see
        get_capability_usage(). Writes only a UsageEvent audit row; UsageCounter is never
        touched, so there's nothing to keep in sync (no refund-on-delete needed) and
        nothing to drift.
        """
        self.usage_events.create(
            capability_id=capability_id, units=units, action=action, algorithm=algorithm,
            map_project=map_project, run=run
        )

    @property
    def map_projects_used(self):
        # By created_by, not the owner - counting by owner would let a preview user dodge the mapper.projects cap by
        # creating a new organization per project (orgs are self-serve).
        from core.map_projects.models import MapProject
        return MapProject.objects.filter(created_by=self, is_active=True).count()

    @property
    def auth_headers(self):
        return {'Authorization': f'Token {self.get_token()}'}

    def deactivate(self):
        self.is_active = False
        self.verified = False
        self.verification_token = None
        self.deactivated_at = datetime.now()
        self.__delete_token()
        self.save()
        self.set_checksums()

    def verify(self):
        self.is_active = True
        self.verified = False
        self.verification_token = uuid.uuid4()

        self.save()
        self.token = self.get_token()
        self.send_verification_email()

    def soft_delete(self):
        self.deactivate()

    def delete(self, *args, **kwargs):  # pylint: disable=arguments-differ
        """
        The cascade takes its collections' expansions, whose concepts and mappings, others' too, keep their names and
        URLs in their search documents until they're indexed again, as Collection.delete's. Once the delete commits,
        they are, in Tasks of the super admin's, since this user is gone.
        Its own row, its collections' and their expansions' are locked before the members are read, as in
        Expansion.delete: a new collection, expansion or member commits its foreign key check under one, so it's read or
        fails to commit.
        """
        from core.collections.models import Expansion, Collection
        expansions = {'expansion__collection_version__user_id': self.id}
        with transaction.atomic():
            owners = ((UserProfile, 'id'), (Collection, 'user_id'), (Expansion, 'collection_version__user_id'))
            for model, owner in owners:
                rows = model.objects.select_for_update(of=('self',)).filter(**{owner: self.id}).order_by('id')
                list(rows.values_list('id', flat=True))
            concept_ids = set(
                Expansion.concepts.through.objects.filter(**expansions).values_list('concept_id', flat=True))
            mapping_ids = set(
                Expansion.mappings.through.objects.filter(**expansions).values_list('mapping_id', flat=True))
            try:
                return super().delete(*args, **kwargs)
            finally:  # a rollback drops this
                transaction.on_commit(lambda: Collection.queue_resources_reindex(
                    concept_ids, mapping_ids, UserProfile.get_super_admin()), robust=True)

    @staticmethod
    def get_super_admin():
        """Who owns system work whose own user may be gone, such as a deleted repository's reindex"""
        from core.common.constants import SUPER_ADMIN_USER_ID
        return UserProfile.objects.filter(id=SUPER_ADMIN_USER_ID).first()

    def undelete(self):
        self.verified = True
        self.verification_token = None
        self.deactivated_at = None
        self.is_active = True
        self.save()
        self.set_checksums()

    def is_member_of_org(self, org_mnemonic):
        return self.organizations.filter(mnemonic=org_mnemonic).exists()

    def can_view(self, obj):
        """Whether this user can view a user, an org, a repo or content inside a repo."""
        return self.can_user_view(self, obj)

    @staticmethod
    def can_user_view(user, obj):
        """Whether `user` (anonymous or None for the public) can view a user, an org, a repo or content in a repo."""
        from core.orgs.models import Organization
        if getattr(user, 'is_staff', False) or isinstance(obj, UserProfile):
            return True
        if isinstance(obj, Organization):
            return obj.public_can_view or bool(user and user.is_authenticated and obj.is_member(user))
        repo = obj if hasattr(obj, 'has_view_access') else (
            getattr(obj, 'collection_version', None) or getattr(obj, 'collection', None) or
            getattr(obj, 'parent', None))
        return bool(repo and hasattr(repo, 'has_view_access') and repo.has_view_access(user))

    def get_following_visible_to(self, viewer):
        """This user's follows, without those of objects `viewer` can't view. The user and staff get them all, so the
        user can unfollow what they lost access to (FollowingSerializer then shows no object)."""
        follows = self.following.prefetch_related('following')
        if getattr(viewer, 'is_staff', False) or getattr(viewer, 'id', None) == self.id:
            return follows
        hidden_ids = [follow.id for follow in follows if not self.can_user_view(viewer, follow.following)]
        return follows.exclude(id__in=hidden_ids) if hidden_ids else follows

    def follow(self, following):
        self.following.create(following_id=following.id, following_type=ContentType.objects.get_for_model(following))

        from core.events.models import Event
        self.events.create(
            actor=self,
            event_type=Event.FOLLOWED,
            object_url=self.url,
            referenced_object_url=following.url,
            public=self.can_user_view(None, following),  # private for objects the public can't view
        )

    def unfollow(self, following):
        self.following.filter(
            following_id=following.id, following_type=ContentType.objects.get_for_model(following)).delete()

        from core.events.models import Event
        self.events.create(
            actor=self,
            event_type=Event.UNFOLLOWED,
            object_url=self.url,
            referenced_object_url=following.url,
            public=self.can_user_view(None, following),
        )

    def push_profile_to_keycloak(self):
        from core.services.auth.core import AuthService
        dirty = self.get_dirty_fields()
        if getattr(self, '_from_sso', False) or not any(
                field in dirty for field in ('first_name', 'last_name', 'company', 'location')):
            return
        if AuthService.is_sso_enabled():
            from core.common.tasks import push_user_profile_to_keycloak
            transaction.on_commit(lambda: push_user_profile_to_keycloak.delay(self.id))

    def set_groups(self, groups, verify=True, _save=True):
        if not verify or sorted(self.groups.values_list('name', flat=True)) != sorted(groups):
            self.groups.set(Group.objects.filter(name__in=groups))
            self.is_superuser = self.has_auth_group(SUPERADMIN_GROUP)
            self.is_staff = self.is_superuser or self.has_auth_group(STAFF_GROUP)  # a superuser is always staff
            if _save:
                self.save()
