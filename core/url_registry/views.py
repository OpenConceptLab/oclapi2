from django.http import Http404
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from elasticsearch_dsl import Q
from rest_framework import status
from rest_framework.generics import CreateAPIView, RetrieveUpdateDestroyAPIView, get_object_or_404
from rest_framework.permissions import IsAuthenticatedOrReadOnly, IsAuthenticated
from rest_framework.response import Response

from core.common.exceptions import Http400
from core.common.mixins import ListWithHeadersMixin
from core.common.swagger_parameters import q_param, limit_param, sort_desc_param, sort_asc_param, page_param
from core.common.views import BaseAPIView
from core.repos.serializers import RepoListSerializer
from core.url_registry.documents import URLRegistryDocument
from core.url_registry.models import URLRegistry
from core.url_registry.permissions import CanEditURLRegistryEntry
from core.url_registry.search import URLRegistryFacetedSearch
from core.url_registry.serializers import URLRegistryDetailSerializer


class URLRegistryBaseView(BaseAPIView):
    permission_classes = (IsAuthenticatedOrReadOnly, CanEditURLRegistryEntry)
    serializer_class = URLRegistryDetailSerializer
    queryset = URLRegistry.objects.filter(is_active=True)
    parent_resource = None
    parent_resource_type = None
    owner_org = None
    default_filters = {'is_active': True}
    facet_class = URLRegistryFacetedSearch

    def initial(self, request, *args, **kwargs):
        """An org's entries answer as the org itself does: 404 if there's no active org of that exact name, and if it's
        private, 401 signed out and 403 to all but its members and staff. Checked here, as a search or a count reads no
        queryset."""
        super().initial(request, *args, **kwargs)
        from core.orgs.models import Organization
        from core.users.models import UserProfile
        if 'org' in kwargs:
            self.owner_org = Organization.objects.filter(mnemonic=kwargs['org'], is_active=True).first()
            if not self.owner_org:
                raise Http404()
            if not UserProfile.can_user_view(request.user, self.owner_org):
                self.permission_denied(request)

    def set_parent_resource(self):
        from core.orgs.models import Organization
        from core.users.models import UserProfile
        org = self.kwargs.get('org', None)
        user = self.kwargs.get('user', None)
        if not user and self.user_is_self:
            user = self.request.user.username
        if org:
            self.parent_resource = Organization.objects.filter(mnemonic=org).first()
            self.parent_resource_type = 'organization'
        elif user:
            self.parent_resource = UserProfile.objects.filter(username=user).first()
            self.parent_resource_type = 'user'

        if (org or user) and not self.parent_resource:
            raise Http404()

        self.kwargs['parent_resource'] = self.parent_resource
        self.kwargs['parent_resource_type'] = self.parent_resource_type

    def get_queryset(self):
        self.set_parent_resource()

        queryset = self.queryset
        if self.parent_resource_type:
            queryset = queryset.filter(
                **{f"{self.parent_resource_type}__{self.parent_resource.mnemonic_attr}": self.parent_resource.mnemonic}
            )
        else:
            queryset = queryset.filter(organization__isnull=True, user__isnull=True)

        return queryset


class URLRegistriesView(URLRegistryBaseView, ListWithHeadersMixin, CreateAPIView):
    document_model = URLRegistryDocument
    es_fields = URLRegistry.es_fields
    is_searchable = True

    @swagger_auto_schema(
        manual_parameters=[
            q_param, limit_param, sort_desc_param, sort_asc_param, page_param,
        ]
    )
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    def get_search_visibility_criteria(self):
        # the index's owner is lowercased, so an org whose name differs only in case would match it too: owner_url
        # keeps the case
        if self.owner_org:
            return Q('term', owner_url=self.owner_org.uri)
        return super().get_search_visibility_criteria()

    def get_viewable_hits(self, hits):
        return hits.filter(organization=self.owner_org)

    def create(self, request, *args, **kwargs):
        self.set_parent_resource()
        if not CanEditURLRegistryEntry.can_edit_entries_of(request, self, self.parent_resource):
            self.permission_denied(request)
        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer):
        serializer.save()
        serializer.is_valid(raise_exception=True)


class OrganizationURLRegistryListView(URLRegistriesView):
    """The entries of the user's orgs that the requester can view, for those signed in."""
    permission_classes = (IsAuthenticated, CanEditURLRegistryEntry)

    def get_viewable_orgs(self):
        from core.orgs.models import Organization
        self.set_parent_resource()
        return Organization.get_viewable(self.parent_resource.organizations.filter(is_active=True), self.request.user)

    def get_queryset(self):
        return self.queryset.filter(organization__in=self.get_viewable_orgs())

    def get_search_visibility_criteria(self):
        # owner_url keeps the name's case, so an org whose name differs only in case is another org
        return Q('terms', owner_url=list(self.get_viewable_orgs().values_list('uri', flat=True)))

    def get_viewable_hits(self, hits):
        return hits.filter(organization__in=self.get_viewable_orgs())


class URLRegistryView(URLRegistryBaseView, RetrieveUpdateDestroyAPIView):
    def get_object(self, queryset=None):
        queryset = self.get_queryset()
        instance = get_object_or_404(queryset.filter(id=self.kwargs['id']))
        self.check_object_permissions(self.request, instance)
        return instance


class URLRegistryLookupView(URLRegistryBaseView):
    serializer_class = RepoListSerializer

    @swagger_auto_schema(
        request_body=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            properties={
                'url': openapi.Schema(type=openapi.TYPE_STRING, description='Canonical URL to lookup', default='')
            }
        )
    )
    def post(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        self.set_parent_resource()
        url = request.data.get('url')

        if not url:
            raise Http400('url is required in query params')

        repo, entry = URLRegistry.lookup(url, self.parent_resource)

        if repo and repo.id and repo.has_view_access(request.user):
            return Response(RepoListSerializer(repo, context={'request': request, 'url_registry_entry': entry}).data)

        if entry:
            return Response({'url_registry_entry': entry.relative_uri})

        return Response(status=status.HTTP_204_NO_CONTENT)
