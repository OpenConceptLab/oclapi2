import logging

from core.code_systems.serializers import CodeSystemDetailSerializer
from core.common.constants import HEAD
from core.fhir.adapters import r4
from core.fhir.mixins import FhirOperationView, FhirReadMixin, FhirSearchMixin, FhirViewMixin
from core.fhir.ops.batch_validate import code_system_batch
from core.fhir.ops.lookup import lookup
from core.fhir.ops.subsumes import subsumes
from core.fhir.ops.validate_code import validate_code_system
from core.sources.views import SourceListView, SourceRetrieveUpdateDestroyView

logger = logging.getLogger('oclapi')


class CodeSystemListView(FhirViewMixin, FhirSearchMixin, SourceListView):
    resource_type = 'CodeSystem'
    serializer_class = CodeSystemDetailSerializer

    def get_serializer_class(self):
        return self.serializer_class

    def get_detail_serializer(self, obj):
        return self.serializer_class(obj)


class CodeSystemLookupView(FhirOperationView):
    """CodeSystem/$lookup and CodeSystem/{id}/$lookup: core.fhir.ops.lookup."""
    instance = 'source'
    operation = staticmethod(lookup)
    adapter = staticmethod(r4.lookup_parameters)


class CodeSystemSubsumesView(FhirOperationView):
    """CodeSystem/$subsumes and CodeSystem/{id}/$subsumes: core.fhir.ops.subsumes."""
    instance = 'source'
    operation = staticmethod(subsumes)
    adapter = staticmethod(r4.subsumes_parameters)


class CodeSystemValidateCodeView(FhirOperationView):
    """CodeSystem/$validate-code and CodeSystem/{id}/$validate-code: core.fhir.ops.validate_code."""
    instance = 'source'
    operation = staticmethod(validate_code_system)
    adapter = staticmethod(r4.validate_code_parameters)


class CodeSystemBatchValidateCodeView(FhirOperationView):
    """CodeSystem/$batch-validate-code: core.fhir.ops.batch_validate. Its validations are resources, so POST only."""
    http_method_names = ['post', 'options']
    operation = staticmethod(code_system_batch)
    adapter = staticmethod(r4.batch_validate_parameters)


class CodeSystemRetrieveUpdateView(FhirViewMixin, FhirReadMixin, SourceRetrieveUpdateDestroyView):
    resource_type = 'CodeSystem'
    serializer_class = CodeSystemDetailSerializer
    applies_public_access = False  # a CodeSystem has no public_access, so an update never publishes
    updates_head = True  # an update saves onto HEAD and adds a version, whichever version the URL resolves

    def get_filter_params(self, default_version_to_head=True):
        return super().get_filter_params(False)

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.request.method == 'DELETE':
            return queryset  # Delete HEAD with all versions
        return queryset.exclude(version=HEAD)

    def get_detail_serializer(self, obj):
        return CodeSystemDetailSerializer(obj)
