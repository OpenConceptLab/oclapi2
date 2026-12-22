import base64
import logging
import mimetypes
import re
import time
from datetime import timedelta

from azure.storage.blob import BlobServiceClient, ContentSettings, BlobPrefix, BlobSasPermissions, generate_blob_sas
from django.conf import settings
from django.core.files.base import ContentFile
from django.utils import timezone
from django.utils.http import content_disposition_header
from pydash import get

from core.services.storages.cloud.core import CloudStorageServiceInterface

logger = logging.getLogger('oclapi')


class BlobStorage(CloudStorageServiceInterface):
    COPY_TIMEOUT_SECONDS = 300
    COPY_POLL_SECONDS = 1
    SAS_EXPIRY = timedelta(days=7)  # same lifetime as the presigned URLs of S3 and MinIO
    def __init__(self):
        super().__init__()
        self.account_name = settings.AZURE_STORAGE_ACCOUNT_NAME
        self.container_name = settings.AZURE_STORAGE_CONTAINER_NAME
        self.connection_string = settings.AZURE_STORAGE_CONNECTION_STRING
        self.client = self.__get_container_client()

    def public_url_for(self, file_path):
        return f"https://{self.account_name}.blob.core.windows.net/{self.container_name}/{file_path}"

    def url_for(self, file_path, filename=None):
        """
        Read-only SAS URL, so a private container (the Azure default) can still be fetched over plain HTTP,
        as the importer does with cached inputs. A connection without an account key cannot sign:
        it keeps the unsigned URL, which needs a container that allows anonymous reads.
        """
        credential = get(self.client, 'credential')
        account_key = get(credential, 'account_key')
        if not account_key:
            return self.public_url_for(file_path)

        sas_token = generate_blob_sas(
            account_name=credential.account_name, container_name=self.container_name, blob_name=file_path,
            account_key=account_key, permission=BlobSasPermissions(read=True),
            expiry=timezone.now() + self.SAS_EXPIRY,
            content_disposition=content_disposition_header(True, filename) if filename else None
        )
        return f"{self.__get_blob_client(file_path).url}?{sas_token}"

    def exists(self, key):
        try:
            self.__get_blob_client(key).get_blob_properties()
            return True
        except:  # pylint: disable=bare-except
            return False

    def last_modified(self, key):
        try:
            return self.__get_blob_client(key).get_blob_properties().last_modified
        except:  # pylint: disable=bare-except
            return None

    def has_path(self, prefix='/', delimiter='/', key_pattern=None):
        try:
            blobs = self._fetch_blobs(prefix, delimiter)
            return any(
                blob.name.startswith(prefix) and self._matches(blob.name, key_pattern)
                for blob in blobs if not isinstance(blob, BlobPrefix))
        except:  # pylint: disable=bare-except
            return False

    def get_last_key_from_path(self, prefix='/', delimiter='', key_pattern=None):
        try:
            if delimiter and not prefix.endswith(delimiter):
                prefix = prefix + delimiter
            blobs = self._fetch_blobs(prefix, delimiter)
            blob_names = [
                [blob.name, blob.last_modified] for blob in blobs
                if not isinstance(blob, BlobPrefix) and self._matches(blob.name, key_pattern)]
            return sorted(
                blob_names, key=lambda x: x[1], reverse=True)[0][0] if len(blob_names) > 1 else blob_names[0][0]
        except:  # pylint: disable=bare-except
            return None

    def delete_objects(self, path, key_pattern=None):
        count_deleted = 0
        try:
            for blob in self._fetch_blobs(path, ''):
                if not isinstance(blob, BlobPrefix) and self._matches(blob.name, key_pattern):
                    self._remove(blob.name)
                    count_deleted += 1
            return count_deleted
        except:  # pylint: disable=bare-except
            return count_deleted

    def get_keys(self, prefix, key_pattern=None):
        return [
            blob.name for blob in self._fetch_blobs(prefix, '')
            if not isinstance(blob, BlobPrefix) and self._matches(blob.name, key_pattern)]

    def copy(self, source_key, target_key):
        target = self.__get_blob_client(target_key)
        target.start_copy_from_url(self.__get_blob_client(source_key).url)
        deadline = time.monotonic() + self.COPY_TIMEOUT_SECONDS
        status = target.get_blob_properties().copy.status
        while status == 'pending' and time.monotonic() < deadline:
            time.sleep(self.COPY_POLL_SECONDS)
            status = target.get_blob_properties().copy.status
        if status != 'success':
            raise Exception(f'Could not copy {source_key} to {target_key}: {status}')  # pylint: disable=broad-exception-raised

    def remove(self, key):
        try:
            return self._remove(key)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning('Could not delete %s', key, exc_info=True)

        return None

    def upload(self, key, file_content, headers=None, metadata=None):
        """
        Uploads a file object to key, streaming it instead of loading it in memory.
        Same contract as S3 and MinIO: returns 204 on success and raises on failure.
        headers/metadata are only used for the content type, which is the only blob setting callers share.
        """
        content_settings = ContentSettings(content_type=self.__content_type(key, headers, metadata))
        self.__upload_content(self.__get_blob_client(key), content_settings, file_content)
        return 204  # Success, no content

    def upload_file(self, key, file_path=None, headers=None, binary=False, metadata=None):  # pylint: disable=too-many-arguments
        return self._upload(
            blob_name=key,
            file_path=file_path or key,
            read_directive='rb' if binary else 'r',
            metadata=headers or metadata
        )

    def upload_base64(  # pylint: disable=too-many-arguments,inconsistent-return-statements
            self, doc_base64, file_name, append_extension=True, public_read=False, headers=None
    ):
        _format = None
        _doc_string = None
        try:
            _format, _doc_string = doc_base64.split(';base64,')
        except:  # pylint: disable=bare-except # pragma: no cover
            pass

        if not _format or not _doc_string:  # pragma: no cover
            return

        if append_extension:
            file_name_with_ext = file_name + "." + _format.split('/')[-1]
        else:
            if file_name and file_name.split('.')[-1].lower() not in [
                    'pdf', 'jpg', 'jpeg', 'bmp', 'gif', 'png'
            ]:
                file_name += '.jpg'
            file_name_with_ext = file_name

        self._upload(
            blob_name=file_name_with_ext,
            file_content=ContentFile(base64.b64decode(_doc_string)),
            metadata=headers
        )

        return file_name_with_ext

    def get_object(self, key):
        return self.__get_blob_client(key)

    @staticmethod
    def file_iterator(blob_client):
        stream = blob_client.download_blob()
        data = stream.readall()
        yield data

    # private
    def _upload(self, blob_name, file_content=None, file_path=None, read_directive=None, metadata=None):  # pylint: disable=too-many-arguments
        if not file_path and not file_content:
            return None
        content_settings = ContentSettings(content_type='application/octet-stream')
        content_type = get(metadata, 'content-type') or get(metadata, 'ContentType')
        if content_type and 'application/' in content_type:
            content_settings.content_encoding = content_type.split('application/')[1]

        blob_client = self.__get_blob_client(blob_name)
        if file_content:
            self.__upload_content(blob_client, content_settings, file_content)
        else:
            with open(file_path, read_directive or 'r') as data:
                self.__upload_content(blob_client, content_settings, data)

        return blob_client.url

    def _fetch_blobs(self, prefix, delimiter):
        if delimiter and prefix.endswith(delimiter):
            prefix = prefix[:-1]
        return self.client.walk_blobs(name_starts_with=prefix, delimiter=delimiter)

    @staticmethod
    def _matches(name, key_pattern):
        return not key_pattern or bool(re.fullmatch(key_pattern, name))

    def _remove(self, blob_name):
        return self.__get_blob_client(blob_name).delete_blob()

    @staticmethod
    def __content_type(key, headers, metadata):
        """
        Resolves the content type from the headers, then from the S3 style metadata
        ({'ContentType': ...}) that callers share with S3, then from the key extension.
        """
        header_type = next((v for k, v in (headers or {}).items() if k.lower() == 'content-type'), None)
        return header_type or get(metadata or {}, 'ContentType') or mimetypes.guess_type(key)[0] \
            or 'application/octet-stream'

    @staticmethod
    def __upload_content(blob_client, content_settings, file_content):
        blob_client.upload_blob(data=file_content, content_settings=content_settings, overwrite=True)

    def __get_blob_client(self, blob_name):
        return self.client.get_blob_client(blob=blob_name)

    def __get_container_client(self):
        try:
            return BlobServiceClient.from_connection_string(
                conn_str=self.connection_string
            ).get_container_client(self.container_name)
        except:  # pylint: disable=bare-except
            return None
