from django.core.exceptions import ValidationError
from django.db import IntegrityError
from rest_framework import serializers
from rest_framework.fields import SerializerMethodField

from core.common.constants import INCLUDE_SUMMARY
from core.common.serializers import get_requester_context
from core.pins.models import Pin


def with_latest_release(repo, data, user):
    """
    A pinned repository's latest released version `user` can view and whether it's verified: a pin's card names the
    version Verified applies to (ocl_issues#3028)
    """
    latest = repo.get_latest_viewable_release(user) if repo.is_head else None
    return {**data, 'latest_released_version': latest.version if latest else None,
            'verified': bool(latest and latest.verification)}


def build_resource_data(obj, context):
    resource = obj.resource
    if not resource:
        return None
    resource_type = resource.resource_type.lower()
    repo_context = {'request': {'query_params': {INCLUDE_SUMMARY: True}}, **get_requester_context(context)}
    if resource_type == 'source':
        from core.sources.serializers import SourceDetailSerializer
        return with_latest_release(
            resource, SourceDetailSerializer(resource, context=repo_context).data, repo_context['user'])
    if resource_type == 'collection':
        from core.collections.serializers import CollectionDetailSerializer
        return with_latest_release(
            resource, CollectionDetailSerializer(resource, context=repo_context).data, repo_context['user'])
    if resource_type == 'organization':
        from core.orgs.serializers import OrganizationDetailSerializer
        return OrganizationDetailSerializer(resource).data
    return None


class PinUpdateSerializer(serializers.ModelSerializer):
    order = serializers.IntegerField(required=False)
    resource = SerializerMethodField()

    class Meta:
        model = Pin
        fields = (
            'id', 'created_at', 'resource_uri', 'user_id', 'organization_id',
            'resource', 'uri', 'order'
        )

    def update(self, instance, validated_data):
        instance.to(validated_data.get('order', instance.order))
        return instance

    def get_resource(self, obj):
        return build_resource_data(obj, self.context)


class PinSerializer(serializers.ModelSerializer):
    resource_type = serializers.CharField(required=True, write_only=True)
    resource_id = serializers.IntegerField(required=True, write_only=True)
    user_id = serializers.IntegerField(required=False, allow_null=True)
    organization_id = serializers.IntegerField(required=False, allow_null=True)
    resource = SerializerMethodField()
    created_by_id = serializers.IntegerField(required=True)

    class Meta:
        model = Pin
        fields = (
            'id', 'created_at', 'resource_uri', 'user_id', 'organization_id', 'resource_type', 'resource_id',
            'resource', 'uri', 'order', 'created_by_id'
        )

    def create(self, validated_data):
        resource_type = validated_data.get('resource_type', '')
        resource_id = validated_data.get('resource_id', '')
        resource = Pin.get_resource(resource_type, resource_id)
        item = Pin(
            user_id=validated_data.get('user_id', None),
            organization_id=validated_data.get('organization_id', None),
            resource=resource,
            created_by_id=validated_data.get('created_by_id'),
        )

        if not resource:
            self._errors['resource'] = f'Resource type {resource_type} with id {resource_id} does not exists.'
            return item

        try:
            item.full_clean()
            item.save()
        except (ValidationError, IntegrityError):
            self._errors.update({'__all__': 'This pin already exists.'})

        return item

    def get_resource(self, obj):
        return build_resource_data(obj, self.context)
