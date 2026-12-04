from django.core.validators import RegexValidator
from pydash import get
from rest_framework import serializers
from rest_framework.fields import SerializerMethodField

from core.capabilities.constants import WRITE_ACTION_SET_BANNER
from core.capabilities.writes import check_write
from core.client_configs.serializers import ClientConfigSerializer
from core.common.constants import NAMESPACE_REGEX, DEFAULT_ACCESS_TYPE, INCLUDE_CLIENT_CONFIGS, \
    INCLUDE_OVERVIEW
from .models import Organization
from ..common.serializers import AbstractResourceSerializer, PublicAccessField
from ..common.utils import get_truthy_values

TRUTHY = get_truthy_values()


class OrganizationListSerializer(AbstractResourceSerializer):
    type = serializers.CharField(source='resource_type', read_only=True)
    id = serializers.CharField(source='mnemonic')

    class Meta:
        model = Organization
        fields = AbstractResourceSerializer.Meta.fields + ('id', 'name', 'url', 'type', 'logo_url', 'description')


class OrganizationCreateSerializer(serializers.ModelSerializer):
    type = serializers.CharField(source='resource_type', read_only=True)
    uuid = serializers.CharField(source='id', read_only=True)
    id = serializers.CharField(required=True, validators=[RegexValidator(regex=NAMESPACE_REGEX)], source='mnemonic')
    public_access = PublicAccessField(required=False, default=DEFAULT_ACCESS_TYPE)
    name = serializers.CharField(required=True)
    company = serializers.CharField(required=False, allow_blank=True)
    website = serializers.CharField(required=False, allow_blank=True)
    location = serializers.CharField(required=False, allow_blank=True)
    members = serializers.IntegerField(source='num_members', read_only=True)
    created_on = serializers.DateTimeField(source='created_at', read_only=True)
    updated_on = serializers.DateTimeField(source='updated_at', read_only=True)
    url = serializers.CharField(read_only=True)
    extras = serializers.JSONField(required=False, allow_null=True)
    public_sources = serializers.IntegerField(read_only=True)

    class Meta:
        model = Organization
        fields = (
            'type', 'uuid', 'id', 'public_access', 'name', 'company', 'website', 'location', 'members',
            'created_on', 'updated_on', 'url', 'extras', 'public_sources', 'description', 'text'
        )

    def prepare_object(self, validated_data):
        user = self.context['request'].user
        mnemonic = validated_data.get('mnemonic', None)
        if Organization.objects.filter(mnemonic__iexact=mnemonic).exists():  # unique regardless of case
            self._errors['mnemonic'] = f'Organization with mnemonic {mnemonic} already exists.'
            return Organization()
        organization = Organization(name=validated_data.get('name'), mnemonic=mnemonic)
        organization.created_by = user
        organization.updated_by = user
        organization.public_access = validated_data.get('public_access', DEFAULT_ACCESS_TYPE)
        organization.company = validated_data.get('company', None)
        organization.website = validated_data.get('website', None)
        organization.location = validated_data.get('location', None)
        organization.extras = validated_data.get('extras', None)
        organization.description = validated_data.get('description', None)
        organization.text = validated_data.get('text', None)
        return organization

    def create(self, validated_data):
        organization = self.prepare_object(validated_data)
        if not self._errors:
            organization.save()
            if organization.id:
                organization.set_checksums()
        return organization


class OrganizationDetailSerializer(AbstractResourceSerializer):
    type = serializers.CharField(source='resource_type', read_only=True)
    uuid = serializers.CharField(source='id', read_only=True)
    id = serializers.CharField(source='mnemonic', read_only=True)
    public_access = PublicAccessField(required=False, default=DEFAULT_ACCESS_TYPE)
    name = serializers.CharField(required=False)
    company = serializers.CharField(required=False, allow_blank=True)
    website = serializers.CharField(required=False, allow_blank=True)
    location = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    description = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    members = serializers.IntegerField(source='num_members', read_only=True)
    created_on = serializers.DateTimeField(source='created_at', read_only=True)
    updated_on = serializers.DateTimeField(source='updated_at', read_only=True)
    created_by = serializers.CharField(read_only=True)
    updated_by = serializers.CharField(read_only=True)
    url = serializers.URLField(read_only=True)
    members_url = serializers.URLField(read_only=True)
    extras = serializers.JSONField(required=False, allow_null=True)
    client_configs = SerializerMethodField()
    user_role = SerializerMethodField()

    class Meta:
        model = Organization
        fields = AbstractResourceSerializer.Meta.fields + (
            'type', 'uuid', 'id', 'public_access', 'name', 'company', 'website', 'location', 'members',
            'created_on', 'updated_on', 'url', 'extras', 'members_url', 'created_by', 'updated_by', 'location',
            'sources_url', 'public_sources', 'collections_url', 'public_collections', 'logo_url', 'description',
            'client_configs', 'text', 'overview', 'user_role'
        )

    def __init__(self, *args, **kwargs):
        params = get(kwargs, 'context.request.query_params')
        self.query_params = params.dict() if params else {}
        self.include_client_configs = self.query_params.get(INCLUDE_CLIENT_CONFIGS) in TRUTHY
        self.include_overview = self.query_params.get(INCLUDE_OVERVIEW) in TRUTHY

        if not self.include_client_configs:
            self.fields.pop('client_configs')

        if not self.include_overview:
            self.fields.pop('overview')

        if not get(kwargs, 'context.request.user.is_authenticated'):
            self.fields.pop('user_role')

        super().__init__(*args, **kwargs)

    def get_client_configs(self, obj):
        return ClientConfigSerializer(obj.client_configs.filter(
            is_active=True), many=True).data if self.include_client_configs else None

    def get_user_role(self, obj):
        """The requester's role in the org, for clients to decide which controls to show."""
        return obj.get_member_role(get(self, 'context.request.user'))

    def update(self, instance, validated_data):
        request_user = self.context['request'].user
        sets_access = 'public_access' in validated_data and not instance.is_same_access(validated_data['public_access'])
        instance.description = validated_data.get('description', instance.description)
        instance.public_access = validated_data.get('public_access', instance.public_access)
        instance.name = validated_data.get('name', instance.name)
        instance.company = validated_data.get('company', instance.company)
        instance.website = validated_data.get('website', instance.website)
        instance.location = validated_data.get('location', instance.location)
        instance.extras = validated_data.get('extras', instance.extras)
        instance.text = validated_data.get('text', instance.text)
        instance.updated_by = request_user
        if sets_access:
            instance.save()
        else:  # sends no access, or the one it loaded: a concurrent write's access stays
            instance.save_keeping_access()
        if instance.id:
            instance.set_checksums()
        return instance


class OrganizationOverviewSerializer(serializers.ModelSerializer):
    id = serializers.CharField(source='mnemonic', read_only=True)
    name = serializers.CharField(read_only=True)
    overview = serializers.JSONField()

    class Meta:
        model = Organization
        fields = ('id', 'name', 'url', 'overview', 'text', 'logo_url', 'description')

    def update(self, instance, validated_data):
        request_user = self.context['request'].user
        overview = validated_data.get('overview', instance.overview)
        if instance.gets_banner(overview):
            check_write(request_user, instance, WRITE_ACTION_SET_BANNER)
        instance.overview = overview
        instance.updated_by = request_user
        instance.save()
        return instance
