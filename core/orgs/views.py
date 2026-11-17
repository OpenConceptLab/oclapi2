from django.db import transaction
from django.db.models import Count
from django.http import Http404
from drf_yasg.utils import swagger_auto_schema
from pydash import get
from rest_framework import mixins, status, generics
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.generics import RetrieveAPIView, DestroyAPIView, RetrieveUpdateDestroyAPIView, UpdateAPIView
from rest_framework.permissions import IsAuthenticatedOrReadOnly, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.capabilities.policy import get_capability_policy
from core.client_configs.views import ResourceClientConfigsView
from core.collections.views import CollectionListView
from core.common.constants import NOT_FOUND, MUST_SPECIFY_EXTRA_PARAM_IN_BODY, HEAD, UPDATED_BY_USERNAME_PARAM, \
    ROLES, ROLE_MEMBER
from core.common.mixins import ListWithHeadersMixin
from core.common.permissions import CanAdministerOrganization, CanViewConceptDictionary, HasPrivateAccess
from core.common.swagger_parameters import org_no_members_param
from core.common.tasks import delete_organization
from core.common.throttling import ThrottleUtil
from core.common.utils import parse_updated_since_param, get_truthy_values
from core.common.views import BaseAPIView, BaseLogoView
from core.map_projects.views import MapProjectListView
from core.orgs.banner_limits import check_banner_size
from core.orgs.constants import NO_MEMBERS, CANNOT_REMOVE_ONLY_MEMBER, CANNOT_REMOVE_LAST_ADMIN, INVALID_ROLE, \
    BANNER_INVALID
from core.orgs.documents import OrganizationDocument
from core.orgs.models import Organization
from core.orgs.serializers import OrganizationDetailSerializer, OrganizationListSerializer, \
    OrganizationCreateSerializer, OrganizationOverviewSerializer
from core.sources.views import SourceListView
from core.tasks.mixins import TaskMixin
from core.users.models import UserProfile
from core.users.serializers import UserDetailSerializer

TRUTHY = get_truthy_values()


class OrganizationListView(BaseAPIView,
                           ListWithHeadersMixin,
                           mixins.CreateModelMixin):
    model = Organization
    queryset = Organization.objects.filter(is_active=True)
    es_fields = Organization.es_fields
    document_model = OrganizationDocument
    is_searchable = True
    permission_classes = (IsAuthenticatedOrReadOnly, )

    def get_queryset(self):
        username = self.kwargs.get('user')
        no_members = self.request.query_params.get(NO_MEMBERS, False) in TRUTHY

        if not username and self.user_is_self:
            username = get(self.request.user, 'username')

        if username:
            self.queryset = Organization.get_visible_to(self.request.user, Organization.get_by_username(username))
        elif self.request.user.is_anonymous:
            self.queryset = Organization.get_public()
        elif self.request.user.is_superuser or self.request.user.is_staff:
            self.queryset = Organization.objects.filter(is_active=True)
        else:
            self.queryset = Organization.get_by_username(self.request.user.username) | Organization.get_public()

        updated_since = parse_updated_since_param(self.request.query_params)
        updated_by = self.request.query_params.get(UPDATED_BY_USERNAME_PARAM, None)
        if updated_since:
            self.queryset = self.queryset.filter(updated_at__gte=updated_since)
        if updated_by:
            self.queryset = self.queryset.filter(updated_by__username=updated_by)
        if no_members:
            self.queryset = self.queryset.annotate(mem_count=Count('members')).filter(mem_count=0)

        return self.queryset.distinct()

    def get_serializer_class(self):
        if self.request.method == 'GET' and self.is_verbose():
            return OrganizationDetailSerializer
        if self.request.method == 'POST':
            return OrganizationCreateSerializer

        return OrganizationListSerializer

    @swagger_auto_schema(manual_parameters=[org_no_members_param])
    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if 'user' in self.kwargs:
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)

        return self.create(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)

        if serializer.is_valid():
            instance = serializer.save(force_insert=True)
            if serializer.is_valid():
                request.user.organizations.add(instance)
                headers = self.get_success_headers(serializer.data)
                serializer = OrganizationDetailSerializer(instance, context={'request': request})
                return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class OrganizationBaseView(BaseAPIView, RetrieveAPIView, DestroyAPIView):
    lookup_field = 'org'

    model = Organization
    queryset = Organization.objects.filter(is_active=True)

    def get_permissions(self):
        """
        Reads follow the org's public access. Writes need staff or an admin of the org. Editing one of the org's
        repositories looks the org up here with the same request, and needs only a member.
        """
        if self.request.method in ['GET', 'HEAD']:
            return [CanViewConceptDictionary(), ]
        if self.is_parent_lookup:
            return [HasPrivateAccess(), ]

        return [CanAdministerOrganization(), ]


class OrganizationLogoView(OrganizationBaseView, BaseLogoView):
    serializer_class = OrganizationDetailSerializer

    def delete(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        """Removes the logo only; the org itself stays."""
        org = self.get_object()
        org.logo_path = None
        org.updated_by = request.user
        org.save()
        return Response(status=status.HTTP_204_NO_CONTENT)


class OrganizationBannerView(OrganizationBaseView):
    serializer_class = OrganizationOverviewSerializer

    def post(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        org = self.get_object()
        data = request.data.get('base64')
        error = Organization.validate_banner_data(data)
        if error:
            return Response({'base64': [error]}, status=status.HTTP_400_BAD_REQUEST)
        check_banner_size(request.user, Organization.banner_data_size(data), owner=org)
        if not org.upload_base64_banner(data, request.data.get('name'), request.user):
            return Response({'base64': [BANNER_INVALID]}, status=status.HTTP_400_BAD_REQUEST)

        return Response(self.get_serializer_class()(org).data, status=status.HTTP_200_OK)

    def delete(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        org = self.get_object()
        org.remove_banner(request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


class OrganizationOverviewView(OrganizationBaseView, RetrieveAPIView, UpdateAPIView):
    serializer_class = OrganizationOverviewSerializer

    def get_queryset(self):
        return super().get_queryset().filter(mnemonic=self.kwargs['org'])

    def delete(self, request, *args, **kwargs):  # pylint: disable=unused-argument
        """Removes the overview only; the org itself stays."""
        org = self.get_object()
        org.overview = {}
        org.updated_by = request.user
        org.save()
        return Response(status=status.HTTP_204_NO_CONTENT)


class OrganizationDetailView(OrganizationBaseView, mixins.UpdateModelMixin, mixins.CreateModelMixin, TaskMixin):
    def get_permissions(self):
        # POST creates a new org from the request body, as POST /orgs/ does.
        if self.request.method == 'POST':
            return [IsAuthenticated(), ]

        return super().get_permissions()

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return OrganizationCreateSerializer  # pragma: no cover

        return OrganizationDetailSerializer

    def put(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    def patch(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    # TODO: should not be needed
    def post(self, request, *args, **kwargs):  # pylint: disable=unused-argument  # pragma: no cover
        serializer = self.get_serializer(data=request.data)

        if serializer.is_valid():
            instance = serializer.save(force_insert=True)
            if serializer.is_valid():
                request.user.organizations.add(instance)
                headers = self.get_success_headers(serializer.data)
                return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def destroy(self, request, *args, **kwargs):
        obj = self.get_object()
        obj.updated_by = request.user
        obj.save(update_fields=['updated_by'])

        result = self.perform_task(delete_organization, (obj.id, ))

        if isinstance(result, Response):
            return result

        return Response(status=status.HTTP_204_NO_CONTENT)


class OrganizationClientConfigsView(ResourceClientConfigsView):
    lookup_field = 'org'
    model = Organization
    queryset = Organization.objects.filter(is_active=True)
    edit_permission_class = CanAdministerOrganization


class OrganizationMemberView(generics.GenericAPIView):
    userprofile = None
    user_in_org = False
    serializer_class = UserDetailSerializer

    def get_throttles(self):
        return ThrottleUtil.get_throttles_by_user_plan(self.request.user)

    def initial(self, request, *args, **kwargs):
        org_id = kwargs.pop('org')
        self.organization = Organization.objects.filter(mnemonic=org_id).first()
        if not self.organization:
            return
        username = kwargs.pop('user')
        try:
            self.userprofile = UserProfile.objects.get(username=username)
        except UserProfile.DoesNotExist:
            pass
        try:
            self.user_in_org = request.user.is_staff or (
                request.user.is_authenticated and self.organization.is_member(request.user)
            )
        except UserProfile.DoesNotExist:  # pragma: no cover
            pass
        super().initial(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        self.initial(request, *args, **kwargs)
        if not self.organization:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if not self.user_in_org and not request.user.is_staff:
            return Response(status=status.HTTP_403_FORBIDDEN)
        if self.user_in_org:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(status=status.HTTP_404_NOT_FOUND)  # pragma: no cover

    def put(self, request, **kwargs):  # pylint: disable=unused-argument
        """Adds the user to the org or changes their role. With no role, an existing member keeps theirs."""
        if not self.userprofile:
            return Response(status=status.HTTP_404_NOT_FOUND)

        role = get(request.data, 'role')
        with transaction.atomic():
            # Locks the org so that concurrent changes can't each see another admin and leave it with none, or act on
            # rights their sender has just lost.
            Organization.objects.select_for_update().get(id=self.organization.id)
            if not self.organization.has_admin_access(request.user):
                return Response(status=status.HTTP_403_FORBIDDEN)
            if role is not None and role not in ROLES:
                return Response({'role': [INVALID_ROLE]}, status=status.HTTP_400_BAD_REQUEST)
            if role == ROLE_MEMBER and self.organization.is_last_admin(self.userprofile):
                return Response({'detail': CANNOT_REMOVE_LAST_ADMIN}, status=status.HTTP_409_CONFLICT)
            if not self.organization.is_member(self.userprofile):
                # a refusal raises UsageRefused, sent as the policy built it
                get_capability_policy().check_new_member(request.user, self.organization, self.userprofile)
            joined = self.organization.set_member_role(self.userprofile, role)

        if joined:
            # ES Index
            self.organization.save()
            self.userprofile.save()
            from core.events.models import Event
            Event.record(self.organization, Event.JOINED, self.userprofile, request.user)

        return Response(status=status.HTTP_204_NO_CONTENT)

    def delete(self, request, **kwargs):  # pylint: disable=unused-argument
        """
        Removes the user from the org. An admin can remove anyone and a member can leave, unless that would leave
        the org with no member or no admin.
        """
        if not request.user.is_staff and not self.user_in_org:
            return Response(status=status.HTTP_403_FORBIDDEN)
        if not self.organization or not self.userprofile:
            return Response(status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            # Locks the org so that concurrent changes can't each see another member or admin and leave it with none,
            # or act on rights their sender has just lost.
            Organization.objects.select_for_update().get(id=self.organization.id)
            if request.user != self.userprofile and not self.organization.has_admin_access(request.user):
                return Response(status=status.HTTP_403_FORBIDDEN)
            if self.organization.is_only_member(self.userprofile):
                return Response({'detail': CANNOT_REMOVE_ONLY_MEMBER}, status=status.HTTP_409_CONFLICT)
            if self.organization.is_last_admin(self.userprofile):
                return Response({'detail': CANNOT_REMOVE_LAST_ADMIN}, status=status.HTTP_409_CONFLICT)
            self.userprofile.organizations.remove(self.organization)

        # ES Index
        self.organization.save()
        self.userprofile.save()

        return Response(status=status.HTTP_204_NO_CONTENT)


class OrganizationResourceAbstractListView:
    """
    Resources owned by the orgs of the user in the URL, limited to those the requester can view. List only: a
    source, collection or map project is created under its owner's own route, not here
    """
    version = None
    permission_classes = (IsAuthenticated,)
    http_method_names = ['get', 'head', 'options']

    def initial(self, request, *args, **kwargs):
        # 405 before the permission checks, so a refused POST answers the same whatever the requester may do
        if request.method.lower() not in self.http_method_names:
            self.format_kwarg = self.get_format_suffix(**kwargs)  # so the 405 is rendered as negotiated
            raise MethodNotAllowed(request.method)
        super().initial(request, *args, **kwargs)

    def get_queryset(self):
        username = self.kwargs.get('user', None)
        if not username and self.user_is_self:
            username = get(self.request.user, 'username')

        user = UserProfile.objects.filter(username=username).first()
        if not user:
            raise Http404()
        queryset = self.queryset.filter(organization__in=user.organizations.all())
        if self.version:
            queryset = queryset.filter(version=self.version)
        if hasattr(super(), 'apply_filters'):  # the repo lists' retired rule; map projects have none
            queryset = super().apply_filters(queryset)
        return self.filter_queryset_by_public_access(queryset)


class OrganizationSourceListView(OrganizationResourceAbstractListView, SourceListView):
    version = HEAD


class OrganizationCollectionListView(OrganizationResourceAbstractListView, CollectionListView):
    version = HEAD


class OrganizationMapProjectListView(OrganizationResourceAbstractListView, MapProjectListView):
    pass


class OrganizationExtrasBaseView(APIView):
    def get_throttles(self):
        return ThrottleUtil.get_throttles_by_user_plan(self.request.user)

    def get_permissions(self):
        """Reads follow the org's public access. Writes need staff or an admin of the org."""
        if self.request.method in ['GET', 'HEAD']:
            return [IsAuthenticated(), CanViewConceptDictionary()]

        return [IsAuthenticated(), CanAdministerOrganization()]

    def get_object(self):
        instance = Organization.objects.filter(is_active=True, mnemonic=self.kwargs['org']).first()

        if not instance:
            raise Http404()
        self.check_object_permissions(self.request, instance)
        return instance


class OrganizationExtrasView(OrganizationExtrasBaseView):
    serializer_class = OrganizationDetailSerializer

    def get(self, request, org):  # pylint: disable=unused-argument
        return Response(get(self.get_object(), 'extras', {}))


class OrganizationExtraRetrieveUpdateDestroyView(OrganizationExtrasBaseView, RetrieveUpdateDestroyAPIView):
    serializer_class = OrganizationDetailSerializer

    def retrieve(self, request, *args, **kwargs):
        key = kwargs.get('extra')
        instance = self.get_object()
        extras = get(instance, 'extras', {})
        if key in extras:
            return Response({key: extras[key]})

        return Response({'detail': NOT_FOUND}, status=status.HTTP_404_NOT_FOUND)

    def update(self, request, **kwargs):  # pylint: disable=arguments-differ
        key = kwargs.get('extra')
        value = request.data.get(key)
        if not value:
            return Response([MUST_SPECIFY_EXTRA_PARAM_IN_BODY.format(key)], status=status.HTTP_400_BAD_REQUEST)

        instance = self.get_object()
        instance.extras = get(instance, 'extras', {})
        instance.extras[key] = value
        instance.save_keeping_access()
        instance.set_checksums()
        return Response({key: value})

    def delete(self, request, *args, **kwargs):
        key = kwargs.get('extra')
        instance = self.get_object()
        instance.extras = get(instance, 'extras', {})
        if key in instance.extras:
            del instance.extras[key]
            instance.save_keeping_access()
            instance.set_checksums()
            return Response(status=status.HTTP_204_NO_CONTENT)

        return Response({'detail': NOT_FOUND}, status=status.HTTP_404_NOT_FOUND)
