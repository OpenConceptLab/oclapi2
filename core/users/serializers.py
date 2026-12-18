import uuid

from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from pydash import get
from rest_framework import serializers
from rest_framework.fields import IntegerField
from rest_framework.serializers import ModelSerializer
from rest_framework.validators import UniqueValidator

from core.common.constants import NAMESPACE_REGEX, INCLUDE_SUBSCRIBED_ORGS, INCLUDE_AUTH_GROUPS, \
    INCLUDE_PINS, INCLUDE_FOLLOWERS, INCLUDE_FOLLOWING, INCLUDE_CAPABILITIES
from .models import UserProfile, Follow
from ..common.serializers import AbstractResourceSerializer
from ..common.utils import get_truthy_values

TRUTHY = get_truthy_values()
PRIVATE_USER_FIELDS = (
    'email', 'last_login', 'is_staff', 'is_superuser', 'auth_groups', 'permissions', 'capabilities', 'pins',
    'bookmarks')


def can_view_private_user_fields(request, user):
    requesting_user = get(request, 'user')
    return bool(
        requesting_user and requesting_user.is_authenticated and
        (requesting_user.is_staff or requesting_user.id == user.id)
    )


class PrivateUserFieldsMixin:
    """Email, account flags, plan fields, pins and bookmarks are only for the user themselves and staff.
    Extras need sign-in, as on /users/<user>/extras/."""
    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = get(self, 'context.request')
        if not can_view_private_user_fields(request, instance):
            for field in PRIVATE_USER_FIELDS:
                data.pop(field, None)
        if not get(request, 'user.is_authenticated'):
            data.pop('extras', None)
        return data


class ViewableCountsMixin:
    """A user's org and repo counts: all of them for the user and staff, else those the requester can view."""
    def shows_all_counts(self, obj):
        return can_view_private_user_fields(get(self, 'context.request'), obj)

    def get_viewable_orgs(self, obj):
        orgs = obj.organizations.all()
        if self.shows_all_counts(obj):
            return orgs
        from core.orgs.models import Organization
        return Organization.get_visible_to(get(self, 'context.request.user'), orgs)

    def get_orgs(self, obj):
        return self.get_viewable_orgs(obj).count()

    def get_owned_orgs(self, obj):
        return self.get_viewable_orgs(obj).filter(created_by=obj).count()

    def get_sources(self, obj):
        return obj.all_sources_count if self.shows_all_counts(obj) else obj.public_sources

    def get_collections(self, obj):
        return obj.all_collections_count if self.shows_all_counts(obj) else obj.public_collections


class OrganizationRoleMixin:
    """On an org's member list, each member's role in that org."""
    def to_representation(self, instance):
        data = super().to_representation(instance)
        member_roles = get(self, 'context.member_roles')
        if member_roles is not None:
            data['role'] = member_roles.get(instance.id)
        return data


class UserListSerializer(OrganizationRoleMixin, AbstractResourceSerializer):
    type = serializers.CharField(source='resource_type', read_only=True)

    class Meta:
        model = UserProfile
        fields = AbstractResourceSerializer.Meta.fields + (
            'username', 'name', 'url', 'logo_url', 'type', 'company'
        )


class UserSummarySerializer(
        OrganizationRoleMixin, PrivateUserFieldsMixin, ViewableCountsMixin, serializers.ModelSerializer):
    sources = serializers.SerializerMethodField()
    collections = serializers.SerializerMethodField()
    organizations = serializers.SerializerMethodField()
    bookmarks = IntegerField(source='bookmarks_count')

    class Meta:
        model = UserProfile
        fields = (
            'username', 'name', 'url', 'logo_url', 'sources', 'collections', 'organizations',
            'is_superuser', 'is_staff', 'first_name', 'last_name', 'status', 'bookmarks'
        )

    def get_organizations(self, obj):
        return self.get_orgs(obj)


class UserCreateSerializer(serializers.ModelSerializer):
    type = serializers.CharField(source='resource_type', read_only=True)
    uuid = serializers.CharField(source='id', read_only=True)
    username = serializers.CharField(required=True, validators=[
        RegexValidator(regex=NAMESPACE_REGEX),
        UniqueValidator(queryset=UserProfile.objects.all(), message='A user with this username already exists')
    ])
    name = serializers.CharField(required=False)
    first_name = serializers.CharField(required=False, write_only=True, allow_blank=True)
    last_name = serializers.CharField(required=False, write_only=True, allow_blank=True)
    email = serializers.CharField(required=True, validators=[
        UniqueValidator(queryset=UserProfile.objects.all(), message='A user with this email already exists')
    ])
    password = serializers.CharField(required=False, write_only=True)
    company = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    location = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    bio = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    preferred_locale = serializers.CharField(required=False)
    orgs = serializers.IntegerField(read_only=True, source='orgs_count')
    created_on = serializers.DateTimeField(source='created_at', read_only=True)
    updated_on = serializers.DateTimeField(source='updated_at', read_only=True)
    created_by = serializers.CharField(read_only=True)
    updated_by = serializers.CharField(read_only=True)
    extras = serializers.JSONField(required=False, allow_null=True)
    token = serializers.CharField(required=False, read_only=True)
    verified = serializers.BooleanField(required=False, default=True)
    website = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = UserProfile
        fields = (
            'type', 'uuid', 'username', 'name', 'email', 'company', 'location', 'bio', 'preferred_locale', 'orgs',
            'public_collections', 'public_sources', 'created_on', 'updated_on', 'created_by', 'updated_by',
            'url', 'extras', 'password', 'token', 'verified', 'first_name', 'last_name', 'website'
        )

    def create(self, validated_data):
        requesting_user = self.context['request'].user
        if requesting_user and requesting_user.is_anonymous:
            requesting_user = None
        username = validated_data.get('username')
        existing_profile = UserProfile.objects.filter(username=username)
        if existing_profile.exists():
            self._errors['username'] = f'User with username {username} already exists.'
            user = existing_profile.first()
            user.token = user.get_token()
            return user

        user = UserProfile(
            username=username,
            email=validated_data.get('email'),
            company=validated_data.get('company', None),
            location=validated_data.get('location', None),
            bio=validated_data.get('bio', None),
            extras=validated_data.get('extras', None),
            preferred_locale=validated_data.get('preferred_locale', None),
            first_name=validated_data.get('name', None) or validated_data.get('first_name'),
            last_name=validated_data.get('last_name', '')
        )
        password = validated_data.get('password', None)

        try:
            validate_password(password)
        except ValidationError as ex:
            self._errors['password'] = ex.messages
            return user

        user.set_password(password)

        if requesting_user:
            user.created_by = user.updated_by = requesting_user
        if 'verified' in validated_data:
            user.verified = validated_data['verified']
            if not user.verified:
                user.verification_token = uuid.uuid4()

        user.save()
        user.set_checksums()
        user.token = user.get_token()
        user.send_verification_email()
        from core.events.models import Event
        user.record_event(Event.JOINED)

        return user


class AbstractFollowerSerializer(ModelSerializer):
    url = serializers.CharField(source='uri', read_only=True)
    object = serializers.SerializerMethodField()

    class Meta:
        model = Follow
        fields = (
            'id', 'follow_date', 'object', 'url', 'type'
        )


class FollowerSerializer(AbstractFollowerSerializer):
    @staticmethod
    def get_object(obj):
        follower = obj.follower
        return follower.get_brief_serializer()(follower).data


class FollowingSerializer(AbstractFollowerSerializer):
    def get_object(self, obj):
        """The followed object, or None when the requester can't view it now (the follower's own list keeps it)."""
        following = obj.following
        if not following or not UserProfile.can_user_view(get(self, 'context.request.user'), following):
            return None
        return following.get_brief_serializer()(following).data


class UserDetailSerializer(
        OrganizationRoleMixin, PrivateUserFieldsMixin, ViewableCountsMixin, AbstractResourceSerializer):
    type = serializers.CharField(source='resource_type', read_only=True)
    uuid = serializers.CharField(source='id', read_only=True)
    username = serializers.CharField(required=False, validators=[
        RegexValidator(regex=NAMESPACE_REGEX),
        UniqueValidator(queryset=UserProfile.objects.all(), message='A user with this username already exists')
    ])
    first_name = serializers.CharField(required=False, allow_blank=True)
    last_name = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(required=False)
    email = serializers.CharField(required=False)
    company = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    website = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    location = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    bio = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    preferred_locale = serializers.CharField(required=False)
    orgs = serializers.SerializerMethodField()
    owned_orgs = serializers.SerializerMethodField()
    sources = serializers.SerializerMethodField()
    bookmarks = serializers.IntegerField(read_only=True, source='bookmarks_count')
    collections = serializers.SerializerMethodField()
    created_on = serializers.DateTimeField(source='created_at', read_only=True)
    updated_on = serializers.DateTimeField(source='updated_at', read_only=True)
    created_by = serializers.CharField(read_only=True)
    updated_by = serializers.CharField(read_only=True)
    extras = serializers.JSONField(required=False, allow_null=True)
    subscribed_orgs = serializers.SerializerMethodField()
    auth_groups = serializers.ListField(required=False, allow_null=True, allow_empty=True)
    permissions = serializers.SerializerMethodField()
    capabilities = serializers.SerializerMethodField()
    deactivated_at = serializers.DateTimeField(read_only=True)
    pins = serializers.SerializerMethodField()
    followers = FollowerSerializer(many=True, read_only=True)
    following = serializers.SerializerMethodField()

    class Meta:
        model = UserProfile
        fields = AbstractResourceSerializer.Meta.fields + (
            'type', 'uuid', 'username', 'name', 'email', 'company', 'location', 'preferred_locale', 'orgs',
            'public_collections', 'public_sources', 'created_on', 'updated_on', 'created_by', 'updated_by',
            'url', 'organizations_url', 'extras', 'sources_url', 'collections_url', 'website', 'last_login',
            'logo_url', 'subscribed_orgs', 'is_superuser', 'is_staff', 'first_name', 'last_name', 'verified',
            'date_joined', 'auth_groups', 'permissions', 'capabilities', 'status',
            'deactivated_at',
            'sources', 'collections', 'owned_orgs', 'bookmarks', 'pins', 'bio', 'followers', 'following'
        )

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')
        self.query_params = params.dict() if params else {}
        self.include_subscribed_orgs = self.query_params.get(INCLUDE_SUBSCRIBED_ORGS) in TRUTHY
        self.include_auth_groups = self.query_params.get(INCLUDE_AUTH_GROUPS) in TRUTHY
        self.include_capabilities = self.query_params.get(INCLUDE_CAPABILITIES) in TRUTHY
        self.include_pins = self.query_params.get(INCLUDE_PINS) in TRUTHY
        self.include_followers = self.query_params.get(INCLUDE_FOLLOWERS) in TRUTHY
        self.include_following = self.query_params.get(INCLUDE_FOLLOWING) in TRUTHY

        if not self.include_subscribed_orgs:
            self.fields.pop('subscribed_orgs')
        if not self.include_auth_groups:
            self.fields.pop('auth_groups')
        if not self.include_capabilities:
            self.fields.pop('permissions')
            self.fields.pop('capabilities')
        if not self.include_pins:
            self.fields.pop('pins')
        if not self.include_followers:
            self.fields.pop('followers')
        if not self.include_following:
            self.fields.pop('following')

        super().__init__(*args, **kwargs)

    def get_subscribed_orgs(self, obj):
        """The user's orgs that the requester can view."""
        if self.include_subscribed_orgs:
            from core.orgs.models import Organization
            from core.orgs.serializers import OrganizationListSerializer
            orgs = Organization.get_visible_to(get(self, 'context.request.user'), obj.organizations.all())
            return OrganizationListSerializer(orgs, many=True).data

        return None

    def should_include_plan(self, obj):
        """Plan data is looked up only when asked for and visible to the requester; the mixin drops it otherwise."""
        return self.include_capabilities and can_view_private_user_fields(get(self, 'context.request'), obj)

    def get_permissions(self, obj):
        if self.should_include_plan(obj):
            return sorted(obj.get_all_permissions())
        return None

    def get_capabilities(self, obj):
        if not self.should_include_plan(obj):
            return None
        from core.capabilities.policy import get_capability_policy
        from core.capabilities.serializers import CapabilitySerializer
        # one policy chooses the list and describes each one
        policy = get_capability_policy()
        return CapabilitySerializer(
            policy.listed_capabilities(obj), many=True, context={'user': obj, 'policy': policy}).data

    def get_pins(self, obj):
        request = get(self, 'context.request')
        if self.include_pins and can_view_private_user_fields(request, obj):
            from core.pins.models import Pin
            from core.pins.serializers import PinSerializer
            return PinSerializer(
                Pin.get_visible_to(obj.pins.prefetch_related('resource').all(), request), many=True,
                context=self.context).data

        return None

    def get_following(self, obj):
        """Follows of objects the requester can view; all of them for the user and staff."""
        return FollowingSerializer(
            obj.get_following_visible_to(get(self, 'context.request.user')), many=True, context=self.context).data

    def validate_username(self, value):
        from core.services.auth.core import AuthService
        # Under SSO, Keycloak owns usernames and OIDC sign-in matches accounts on them, so no caller can change one.
        if AuthService.is_sso_enabled() and self.instance and value != self.instance.username:
            raise serializers.ValidationError(
                'Single Sign On is enabled in this environment. Cannot change username via API.')
        return value

    def update(self, instance, validated_data):
        request_user = self.context['request'].user
        instance.email = validated_data.get('email', instance.email)
        instance.username = validated_data.get('username', instance.username)
        instance.first_name = validated_data.get('first_name', instance.first_name)
        instance.last_name = validated_data.get('last_name', instance.last_name)
        instance.company = validated_data.get('company', instance.company)
        instance.website = validated_data.get('website', instance.website)
        instance.location = validated_data.get('location', instance.location)
        instance.bio = validated_data.get('bio', instance.bio)
        instance.preferred_locale = validated_data.get('preferred_locale', instance.preferred_locale)
        instance.extras = validated_data.get('extras', instance.extras)
        instance.updated_by = request_user

        from core.services.auth.core import AuthService
        # Standalone only (under SSO, Keycloak owns membership via set_groups), and admin-only: a group carries
        # permissions and capability limits, so letting users pick their own groups lets them pick their own limits.
        if not AuthService.is_sso_enabled() and request_user.is_staff:
            auth_groups = validated_data.get('auth_groups', None)
            if isinstance(auth_groups, list):
                instance.groups.set(Group.objects.filter(name__in=auth_groups))

        instance.save()
        if instance.id:
            instance.set_checksums()
        return instance


class UserContentSummarySerializer(serializers.Serializer):  # pylint: disable=abstract-method
    username = serializers.CharField(read_only=True)
    concepts_created = IntegerField(read_only=True)
    concepts_updated = IntegerField(read_only=True)
    mappings_created = IntegerField(read_only=True)
    mappings_updated = IntegerField(read_only=True)
    sources_owned = IntegerField(read_only=True)
    collections_owned = IntegerField(read_only=True)
    references_added = IntegerField(read_only=True)
    versions_created = IntegerField(read_only=True)
    expansions_created = IntegerField(read_only=True)
