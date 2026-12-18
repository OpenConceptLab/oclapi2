import csv
import io
import os
import shutil
import uuid

from datetime import datetime
from celery_once import AlreadyQueued
from django.db.models import Q
from django.http import Http404
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from ocldev.oclcsvtojsonconverter import OclStandardCsvToJsonConverter
from pydash import get
from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.common.constants import DEPRECATED_API_HEADER
from core.common.throttling import ThrottleUtil
from core.common.views import BaseAPIView
from core.common.tasks import bulk_import_new
from core.common.swagger_parameters import update_if_exists_param, task_param, result_param, username_param, \
    file_upload_param, file_url_param, parallel_threads_param, verbose_param, index_param, seed_from_import_param
from core.common.utils import queue_bulk_import, is_csv_file, get_truthy_values, get_queue_task_names, \
    get_export_service
from core.importers.constants import ALREADY_QUEUED, INVALID_UPDATE_IF_EXISTS, NO_CONTENT_TO_IMPORT, INVALID_INDEX, \
    INVALID_SEED_FROM_IMPORT, SEED_FROM_IMPORT_IMPORT_TYPE, SEED_FROM_IMPORT_ENDPOINT, IMPORT_TYPE_OCL_LINES
from core.sources.constants import SEED_FROM_IMPORT_NEEDS_UPDATE
from core.importers.importer import Importer, ResourceImporter
from core.importers.input_parsers import ImportContentParser
from core.importers.limits import (
    check_advanced_import, check_import_owners, check_import_payload, check_request_body_size,
    download_import_file, enforce_import_request_limits, get_max_import_bytes, sanitize_import_queue,
    sanitize_import_threads,
)
from core.tasks.models import Task
from core.tasks.serializers import TaskDetailSerializer, TaskListSerializer
from core.users.models import UserProfile

TRUTHY = get_truthy_values()


def csv_file_data_to_input_list(file_content):
    return [row for row in csv.DictReader(io.StringIO(file_content))]  # pylint: disable=unnecessary-comprehension


def get_index_param(request):
    """
    The `index` query param: (True or False, None), or (None, None) when it's absent and the import's size decides
    (see should_index_import), or (None, a 400 response) when it's neither 'true' nor 'false'.
    """
    index = request.GET.get('index')
    if index is None:
        return None, None
    if index not in ['true', 'false']:
        return None, Response({'exception': INVALID_INDEX}, status=status.HTTP_400_BAD_REQUEST)
    return index == 'true', None


def get_update_if_exists_param(request):
    """(update_if_exists, None), true when the request leaves it out, or (None, a 400 response) when it's invalid."""
    update_if_exists = request.GET.get('update_if_exists', 'true')
    if update_if_exists not in ['true', 'false']:
        return None, Response({'exception': INVALID_UPDATE_IF_EXISTS}, status=status.HTTP_400_BAD_REQUEST)
    return update_if_exists == 'true', None


def get_seed_from_import_param(request, supported=True):
    seed_from_import = request.GET.get('seed_from_import', 'false')
    if seed_from_import not in ['true', 'false']:
        return None, Response({'exception': INVALID_SEED_FROM_IMPORT}, status=status.HTTP_400_BAD_REQUEST)
    if seed_from_import == 'true' and not supported:
        return None, Response({'exception': SEED_FROM_IMPORT_ENDPOINT}, status=status.HTTP_400_BAD_REQUEST)
    if seed_from_import == 'true' and request.GET.get('update_if_exists', 'true') == 'false':
        return None, Response({'exception': SEED_FROM_IMPORT_NEEDS_UPDATE}, status=status.HTTP_400_BAD_REQUEST)
    return seed_from_import == 'true', None


def import_response(  # pylint: disable=too-many-arguments
        request, import_queue, data, threads=None, inline=False, deprecated=False, file_name=None
):
    if not data:
        return Response({'exception': NO_CONTENT_TO_IMPORT}, status=status.HTTP_400_BAD_REQUEST)

    import_queue = sanitize_import_queue(request.user, import_queue)
    user = request.user
    username = user.username
    update_if_exists, error_response = get_update_if_exists_param(request)
    if error_response:
        return error_response
    index, error_response = get_index_param(request)
    if error_response:
        return error_response
    seed_from_import, error_response = get_seed_from_import_param(request, supported=inline)
    if error_response:
        return error_response

    data = data.decode('utf-8') if isinstance(data, bytes) else data
    task = None
    try:
        task = queue_bulk_import(
            data, import_queue, username, update_if_exists, threads, inline, index=index,
            isolated_version=seed_from_import, file_name=file_name)
        task.refresh_from_db()
    except AlreadyQueued:
        if task:
            task.delete()
        return Response({'exception': ALREADY_QUEUED}, status=status.HTTP_409_CONFLICT)
    response = Response(TaskListSerializer(task).data, status=status.HTTP_202_ACCEPTED)

    if deprecated:
        response[DEPRECATED_API_HEADER] = True
    return response


class ImportRetrieveDestroyMixin(BaseAPIView):
    def get_throttles(self):
        return ThrottleUtil.get_throttles_by_user_plan(self.request.user)

    def get_serializer_class(self):
        if self.request.GET.get('task'):
            return TaskDetailSerializer
        return TaskListSerializer

    @swagger_auto_schema(
        manual_parameters=[task_param, username_param, verbose_param],
    )
    def get(
            self, request, import_queue=None
    ):  # pylint: disable=too-many-return-statements,too-many-locals,too-many-branches
        task_id = request.GET.get('task')
        username = request.GET.get('username')
        requesting_user = self.request.user
        user = UserProfile.objects.filter(username=username).first() if username else requesting_user
        if not user:
            raise Http404('User not found')

        if not requesting_user.is_staff and requesting_user.username != user.username:
            return Response(status=status.HTTP_403_FORBIDDEN)

        tasks = user.async_tasks.filter(Q(name__icontains='bulk_import_parallel_inline') |
                                        Q(name__icontains='bulk_import_new')).order_by('-created_at')

        if task_id:
            task = tasks.filter(id=task_id).first()
            if not task:
                return Response(status=status.HTTP_404_NOT_FOUND)
            return Response(self.get_serializer(task).data)

        if import_queue:
            tasks = tasks.filter(Task.queue_criteria(import_queue))
            tasks = Task.objects.filter(id__in=tasks.values_list('id', flat=True))

        return Response(self.get_serializer(tasks, many=True).data)

    @staticmethod
    @swagger_auto_schema(request_body=openapi.Schema(
        type=openapi.TYPE_OBJECT,
        properties={
            'task_id': openapi.Schema(
                type=openapi.TYPE_STRING, description='Task Id to be terminated (mandatory)',
            ),
        }
    ))
    def delete(request, import_queue=None):  # pylint: disable=unused-argument
        task_id = request.data.get('task_id', None)
        if not task_id:
            return Response(status=status.HTTP_400_BAD_REQUEST)

        task = Task.objects.filter(id=task_id).first()

        if not task:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if not task.has_access(request.user):
            return Response(status=status.HTTP_403_FORBIDDEN)
        if task.is_finished and task.is_readd_references_task:
            return Response({'errors': ['Task is already finished.']}, status=status.HTTP_400_BAD_REQUEST)

        try:
            task.revoke()
        except Exception as ex:
            return Response({'errors': ex.args}, status=status.HTTP_400_BAD_REQUEST)

        return Response(status=status.HTTP_204_NO_CONTENT)


# DEPRECATED
class BulkImportParallelInlineView(APIView):
    permission_classes = (IsAuthenticated, )
    deprecated = True

    def get_throttles(self):
        return ThrottleUtil.get_throttles_by_user_plan(self.request.user)

    def get_parsers(self):
        if 'application/json' in [self.request.META.get('CONTENT_TYPE')]:
            return [JSONParser()]
        if self.request.method == 'POST':
            return [MultiPartParser(), FormParser()]
        return super().get_parsers()

    @swagger_auto_schema(
        manual_parameters=[
            update_if_exists_param, index_param, seed_from_import_param, file_url_param, file_upload_param,
            parallel_threads_param
        ],
        deprecated=True
    )
    def post(self, request, import_queue=None):
        check_request_body_size(request, any_owner=True)
        if isinstance(request.data, list):
            return Response({'exception': "Invalid input."}, status=status.HTTP_400_BAD_REQUEST)
        size_bytes = check_import_payload(request, any_owner=True)
        parallel_threads = sanitize_import_threads(request.user, request.data.get('parallel'))
        is_upload = 'file' in request.data
        is_file_url = 'file_url' in request.data
        is_data = 'data' in request.data
        parser = ImportContentParser(
            file=get(request.data, 'file') if is_upload else None,
            file_url=get(request.data, 'file_url') if is_file_url else None,
            content=get(request.data, 'data') if is_data else None,
            owner=get(request.data, 'owner') or None,
            owner_type=get(request.data, 'owner_type') or None,
            version=get(request.data, 'version') or None,
            user=request.user,
        )
        try:
            parser.parse()
        except APIException:
            raise
        except Exception as ex:  # pylint: disable=broad-except
            return Response({'exception': f'Failed to parse input. ({str(ex)})'}, status=status.HTTP_400_BAD_REQUEST)
        if parser.errors:
            return Response({'exception': ' '.join(parser.errors)}, status=status.HTTP_400_BAD_REQUEST)
        if parser.is_source_version_export:
            check_advanced_import(request.user, 'source_version_export')

        check_import_owners(request.user, max(size_bytes, parser.downloaded_bytes), parser.content)

        return import_response(
            self.request, import_queue, parser.content, parallel_threads, True, self.deprecated,
            file_name=ImportContentParser.get_file_name(request.data))


class ImportView(BulkImportParallelInlineView, ImportRetrieveDestroyMixin):
    deprecated = False

    @staticmethod
    def download_capped(request, file_url):
        """Downloads `file_url` within the user's import size limit. Returns (file, None) or (None, error_response)."""
        try:
            response, content = download_import_file(file_url, request.user)
        except APIException:
            raise
        except Exception as ex:  # pylint: disable=broad-except
            return None, Response(
                {'exception': f'Failed to download file from {file_url}, Exception: {ex}.'},
                status=status.HTTP_400_BAD_REQUEST)
        if content is None:
            return None, Response(
                {'exception': f'Failed to download file from {file_url}, Status: {get(response, "status_code")}.'},
                status=status.HTTP_400_BAD_REQUEST)
        return io.BytesIO(content), None

    @staticmethod
    def store_upload(file):
        """Stores an import file for the import task (media dir in DEBUG, else the import cache). Returns its path."""
        timestamp = datetime.now()
        key = f'import_upload_{timestamp.strftime("%Y%m%d_%H%M%S")}_{str(uuid.uuid4())[:8]}'
        from core import settings
        if settings.DEBUG:
            dir_url = os.path.join(settings.MEDIA_ROOT, 'import_uploads')
            os.makedirs(dir_url, exist_ok=True)
            file_url = os.path.join(dir_url, key)
            with open(file_url, 'wb') as f:
                shutil.copyfileobj(file, f)
            return file_url
        if not key.startswith(Importer.IMPORT_CACHE):
            key = Importer.IMPORT_CACHE + key
        upload_service = get_export_service()
        upload_service.upload(key, file,
                              metadata={'ContentType': 'application/octet-stream'},
                              headers={'content-type': 'application/octet-stream'})
        return key

    @swagger_auto_schema(
        manual_parameters=[
            update_if_exists_param, index_param, seed_from_import_param, file_url_param, file_upload_param,
            parallel_threads_param
        ],
    )
    def post(self, request, import_queue=None):  # pylint: disable=too-many-locals,too-many-return-statements,too-many-branches
        check_request_body_size(request, any_owner=True)
        if 'import_type' in request.data:
            index, error_response = get_index_param(request)
            if error_response:
                return error_response
            update_if_exists, error_response = get_update_if_exists_param(request)
            if error_response:
                return error_response
            seed_from_import, error_response = get_seed_from_import_param(request)
            if error_response:
                return error_response
            if seed_from_import and request.data.get('import_type', 'npm') == 'npm':
                return Response({'exception': SEED_FROM_IMPORT_IMPORT_TYPE}, status=status.HTTP_400_BAD_REQUEST)
            # a package's resources can name owners of their own, so it goes by the user's own limit, whoever `owner` is
            enforce_import_request_limits(request)
            owner_type = request.data.get('owner_type', 'user')
            owner = request.data.get('owner', self.request.user.username)
            owner_object = ResourceImporter.get_owner(owner_type, owner)
            if not owner_object:
                return Response({'exception': f'Cannot find owner of type {owner_type} and id {owner}'},
                                status=status.HTTP_404_NOT_FOUND)
            if not ResourceImporter.can_edit_owner(owner_object, self.request.user):
                return Response(status=status.HTTP_403_FORBIDDEN)

            file_url = get(request.data, 'file_url')  # importing as url to a file
            file = None
            if file_url and get_max_import_bytes(request.user):
                # a limited user's package is downloaded here, capped, and handed over like an upload (ocl_online#230)
                file, error_response = self.download_capped(request, file_url)
                if error_response:
                    return error_response
                file_url = None
            if not file_url:
                if file is None:
                    data = get(request.data, 'data')  # importing by posting as text
                    if data:
                        file = io.StringIO(data)
                    else:
                        file = get(request.data, 'file')  # importing by uploading a file with multipart/form-data
                if file:
                    if not seed_from_import and Importer.starts_with_ocl_line(file):  # the importer checks every line
                        return Response({'exception': IMPORT_TYPE_OCL_LINES}, status=status.HTTP_400_BAD_REQUEST)
                    file_url = self.store_upload(file)

            task = get_queue_task_names(
                sanitize_import_queue(request.user, import_queue), self.request.user.username,
                file_name=ImportContentParser.get_file_name(request.data, is_package=True))
            new_task = bulk_import_new.apply_async(
                (file_url, self.request.user.username, owner_type, owner,
                 request.data.get('import_type', 'npm'), index, *([True] if seed_from_import else [])),
                # sent only when false, so a worker of an older release isn't sent an argument it doesn't know
                **({} if update_if_exists else {'kwargs': {'update_if_exists': False}}),
                task_id=task.id, queue=task.queue)
            return Response({
                'task': new_task.id,
                'state': new_task.state
            }, status=status.HTTP_202_ACCEPTED)

        return super().post(request, import_queue)


# DEPRECATED
class BulkImportFileUploadView(APIView):  # pragma: no cover
    permission_classes = (IsAuthenticated, )
    parser_classes = (MultiPartParser, )
    deprecated = True

    def get_throttles(self):
        return ThrottleUtil.get_throttles_by_user_plan(self.request.user)

    @swagger_auto_schema(
        manual_parameters=[update_if_exists_param, file_upload_param],
        deprecated=True
    )
    def post(self, request, import_queue=None):
        enforce_import_request_limits(request)
        file = request.data.get('file', None)

        if not file:
            return Response({'exception': NO_CONTENT_TO_IMPORT}, status=status.HTTP_400_BAD_REQUEST)

        if is_csv_file(name=file.name):
            try:
                data = OclStandardCsvToJsonConverter(
                    input_list=csv_file_data_to_input_list(file.read().decode('utf-8')),
                    allow_special_characters=True
                ).process()
            except Exception as ex:  # pylint: disable=broad-except
                return Response({'exception': f'Bad CSV ({str(ex)})'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            data = file.read()

        return import_response(request=self.request, import_queue=import_queue, data=data, deprecated=self.deprecated)


# DEPRECATED
class BulkImportFileURLView(APIView):  # pragma: no cover
    permission_classes = (IsAuthenticated, )
    parser_classes = (MultiPartParser, )
    deprecated = True

    def get_throttles(self):
        return ThrottleUtil.get_throttles_by_user_plan(self.request.user)

    @swagger_auto_schema(
        manual_parameters=[update_if_exists_param, file_url_param],
        deprecated=True
    )
    def post(self, request, import_queue=None):
        enforce_import_request_limits(request)
        file, content = None, None
        file_url = request.data.get('file_url')

        try:
            file, content = download_import_file(file_url, request.user)
        except APIException:
            raise
        except:  # pylint: disable=bare-except
            pass

        if not file or content is None:
            return Response({'exception': NO_CONTENT_TO_IMPORT}, status=status.HTTP_400_BAD_REQUEST)

        try:
            text = content.decode(get(file, 'encoding') or 'utf-8')
        except (UnicodeDecodeError, LookupError):
            return Response({'exception': 'Could not read the file as text.'}, status=status.HTTP_400_BAD_REQUEST)
        if is_csv_file(name=file_url):
            try:
                data = OclStandardCsvToJsonConverter(
                    input_list=csv_file_data_to_input_list(text), allow_special_characters=True).process()
            except Exception as ex:  # pylint: disable=broad-except
                return Response({'exception': f'Bad CSV ({str(ex)})'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            data = text

        return import_response(request=self.request, import_queue=import_queue, data=data, deprecated=self.deprecated)


# DEPRECATED
class BulkImportView(ImportRetrieveDestroyMixin):  # pragma: no cover
    deprecated = True

    @swagger_auto_schema(
        manual_parameters=[update_if_exists_param],
        request_body=openapi.Schema(type=openapi.TYPE_OBJECT),
        deprecated=True
    )
    def post(self, request, import_queue=None):
        return import_response(request=self.request, import_queue=import_queue, data=request.body, deprecated=True)

    @swagger_auto_schema(
        manual_parameters=[task_param, result_param, username_param, verbose_param],
        deprecated=True
    )
    def get(
            self, request, import_queue=None
    ):
        response = super().get(request, import_queue)
        response[DEPRECATED_API_HEADER] = self.deprecated
        return response

    @staticmethod
    @swagger_auto_schema(
        request_body=openapi.Schema(
            type=openapi.TYPE_OBJECT,
            properties={
                'task_id': openapi.Schema(
                    type=openapi.TYPE_STRING, description='Task Id to be terminated (mandatory)',
                ),
                'signal': openapi.Schema(
                    type=openapi.TYPE_STRING, description='Kill Signal', default='SIGKILL',
                ),
            }
        ),
        deprecated=True
    )
    def delete(request, _=None):  # pylint: disable=unused-argument
        response = super().delete(request)
        response[DEPRECATED_API_HEADER] = True
        return response


# DEPRECATED
class BulkImportInlineView(APIView):  # pragma: no cover
    permission_classes = (IsAuthenticated, )
    parser_classes = (MultiPartParser, FormParser)
    deprecated = True

    def get_throttles(self):
        return ThrottleUtil.get_throttles_by_user_plan(self.request.user)

    @swagger_auto_schema(
        manual_parameters=[update_if_exists_param, file_url_param, file_upload_param],
        deprecated=True
    )
    def post(self, request, import_queue=None):
        size_bytes = enforce_import_request_limits(request, any_owner=True)
        file = None
        file_name = None
        is_upload = 'file' in request.data
        is_file_url = 'file_url' in request.data
        is_data = 'data' in request.data
        file_content = None
        try:
            if is_upload:
                file = request.data['file']
                file_name = file.name
                file_content = file.read().decode('utf-8')
            elif is_file_url:
                file_name = request.data['file_url']
                file, downloaded = download_import_file(file_name, request.user, any_owner=True)
                size_bytes = max(size_bytes, len(downloaded or b''))
                file_content = downloaded.decode('utf-8') if downloaded is not None else None
        except APIException:
            raise
        except:  # pylint: disable=bare-except
            pass

        if not file_content and not is_data:
            return Response({'exception': NO_CONTENT_TO_IMPORT}, status=status.HTTP_400_BAD_REQUEST)

        if file_name and is_csv_file(name=file_name):
            try:
                data = OclStandardCsvToJsonConverter(
                    input_list=csv_file_data_to_input_list(file_content),
                    allow_special_characters=True
                ).process()
            except Exception as ex:  # pylint: disable=broad-except
                return Response({'exception': f'Bad CSV ({str(ex)})'}, status=status.HTTP_400_BAD_REQUEST)
        elif file:
            data = file_content
        else:
            data = request.data.get('data')
        check_import_owners(request.user, size_bytes, data)

        return import_response(self.request, import_queue, data, None, True, self.deprecated)
