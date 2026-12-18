import base64
import io
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch, mock_open, ANY, MagicMock, PropertyMock
from urllib.parse import parse_qs

import boto3
from azure.storage.blob import BlobPrefix
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError
from django.core.files.base import ContentFile
from django.test import TestCase
from django.utils import timezone
from minio.deleteobjects import DeleteError
from minio.error import S3Error
from mock.mock import call
from moto import mock_aws

from core.services.storages.cloud.aws import S3
from core.services.storages.cloud.azure import BlobStorage
from core.services.storages.cloud.minio import MinIO


class UploadFailure(Exception):
    """Raised by a mocked storage SDK, so a test can tell a propagated upload failure from any other error"""


class S3Test(TestCase):
    @mock_aws
    def test_key_pattern_applies_across_pages(self):
        _conn = boto3.resource('s3', region_name='us-east-1')
        _conn.create_bucket(Bucket='oclapi2-dev')
        s3 = S3()
        bucket = _conn.Bucket('oclapi2-dev')
        for n in range(1001):
            bucket.put_object(Key=f'orgs/PIH/PIH_PIH_v1.8.1{n:04d}', Body=b'content')
        target = 'orgs/PIH/PIH_PIH_v1.8.2026-10-01_090000.zip'
        s3.upload(target, io.BytesIO(b'content'))
        prefix = 'orgs/PIH/PIH_PIH_v1.8.'
        key_pattern = r'orgs/PIH/PIH_PIH_v1\.8\.(\d{4})-?(\d{2})-?(\d{2})_?(\d{6})\.zip'

        self.assertTrue(s3.has_path(prefix, key_pattern=key_pattern))
        self.assertEqual(s3.get_last_key_from_path(prefix, key_pattern=key_pattern), target)

        s3.delete_objects(prefix, key_pattern=key_pattern)

        self.assertFalse(s3.exists(target))
        self.assertTrue(s3.exists('orgs/PIH/PIH_PIH_v1.8.10000'))

    @mock_aws
    def test_upload(self):
        _conn = boto3.resource('s3', region_name='us-east-1')
        _conn.create_bucket(Bucket='oclapi2-dev')

        S3().upload('some/path', io.BytesIO('content'.encode()))  # pylint: disable=protected-access

        self.assertEqual(
            _conn.Object(
                'oclapi2-dev',
                'some/path'
            ).get()['Body'].read().decode("utf-8"),
            'content'
        )

    @mock_aws
    def test_exists(self):
        _conn = boto3.resource('s3', region_name='us-east-1')
        _conn.create_bucket(Bucket='oclapi2-dev')
        s3 = S3()
        self.assertFalse(s3.exists('some/path'))

        s3.upload('some/path', io.BytesIO('content'.encode()))  # pylint: disable=protected-access

        self.assertTrue(s3.exists('some/path'))

    @mock_aws
    def test_last_modified(self):
        _conn = boto3.resource('s3', region_name='us-east-1')
        _conn.create_bucket(Bucket='oclapi2-dev')
        s3 = S3()
        self.assertIsNone(s3.last_modified('some/path'))

        s3.upload('some/path', io.BytesIO('content'.encode()))

        self.assertEqual(s3.last_modified('some/path'), _conn.Object('oclapi2-dev', 'some/path').last_modified)
        self.assertIsNotNone(s3.last_modified('some/path').tzinfo)

    def test_last_modified_is_none_when_storage_cant_be_reached(self):
        for error in (EndpointConnectionError(endpoint_url='https://s3.example'),
                      ConnectTimeoutError(endpoint_url='https://s3.example'),
                      ReadTimeoutError(endpoint_url='https://s3.example')):
            with self.subTest(error=type(error).__name__):
                s3_object = Mock()
                type(s3_object).last_modified = PropertyMock(side_effect=error)
                s3 = S3()
                s3._S3__resource = Mock(return_value=Mock(Object=Mock(return_value=s3_object)))  # pylint: disable=protected-access

                self.assertIsNone(s3.last_modified('some/path'))

    def test_upload_public(self):
        conn_mock = Mock(upload_fileobj=Mock(return_value='success'))

        s3 = S3()
        s3._S3__get_connection = Mock(return_value=conn_mock)  # pylint: disable=protected-access
        content = io.BytesIO('content'.encode())
        self.assertEqual(s3._upload_public('some/path', content), 'success')  # pylint: disable=protected-access

        conn_mock.upload_fileobj.assert_called_once_with(
            content,
            'oclapi2-dev',
            'some/path',
            ExtraArgs={'ACL': 'public-read'},
        )

    def test_upload_file(self):
        s3 = S3()
        with patch("core.services.storages.cloud.aws.open", mock_open(read_data="file-content")) as mock_file:
            s3.upload = Mock(return_value=200)  # pylint: disable=protected-access
            file_path = "path/to/file.ext"
            res = s3.upload_file(key=file_path, headers={'header1': 'val1'})
            self.assertEqual(res, 200)
            s3.upload.assert_called_once_with(file_path, ANY, {'header1': 'val1'}, None)  # pylint:
            # disable=protected-access
            mock_file.assert_called_once_with(file_path, 'r')

    def test_upload_base64(self):
        file_content = base64.b64encode(b'file-content')
        s3 = S3()
        s3_upload_mock = Mock()
        s3.upload = s3_upload_mock  # pylint: disable=protected-access
        uploaded_file_name_with_ext = s3.upload_base64(
            doc_base64='extension/ext;base64,' + file_content.decode(),
            file_name='some-file-name',
        )

        self.assertEqual(
            uploaded_file_name_with_ext,
            'some-file-name.ext'
        )
        mock_calls = s3_upload_mock.mock_calls
        self.assertEqual(len(mock_calls), 1)
        self.assertEqual(
            mock_calls[0][1][0],
            'some-file-name.ext'
        )
        self.assertTrue(
            isinstance(mock_calls[0][1][1], ContentFile)
        )

    def test_upload_base64_public(self):
        file_content = base64.b64encode(b'file-content')
        s3 = S3()
        s3_upload_mock = Mock()
        s3._upload_public = s3_upload_mock  # pylint: disable=protected-access
        uploaded_file_name_with_ext = s3.upload_base64(
            doc_base64='extension/ext;base64,' + file_content.decode(),
            file_name='some-file-name',
            public_read=True,
        )

        self.assertEqual(
            uploaded_file_name_with_ext,
            'some-file-name.ext'
        )
        mock_calls = s3_upload_mock.mock_calls
        self.assertEqual(len(mock_calls), 1)
        self.assertEqual(
            mock_calls[0][1][0],
            'some-file-name.ext'
        )
        self.assertTrue(
            isinstance(mock_calls[0][1][1], ContentFile)
        )

    def test_upload_base64_no_ext(self):
        s3_upload_mock = Mock()
        s3 = S3()
        s3.upload = s3_upload_mock  # pylint: disable=protected-access
        file_content = base64.b64encode(b'file-content')
        uploaded_file_name_with_ext = s3.upload_base64(
            doc_base64='extension/ext;base64,' + file_content.decode(),
            file_name='some-file-name',
            append_extension=False,
        )

        self.assertEqual(
            uploaded_file_name_with_ext,
            'some-file-name.jpg'
        )
        mock_calls = s3_upload_mock.mock_calls
        self.assertEqual(len(mock_calls), 1)
        self.assertEqual(
            mock_calls[0][1][0],
            'some-file-name.jpg'
        )
        self.assertTrue(
            isinstance(mock_calls[0][1][1], ContentFile)
        )

    @mock_aws
    def test_remove(self):
        conn = boto3.resource('s3', region_name='us-east-1')
        conn.create_bucket(Bucket='oclapi2-dev')

        s3 = S3()
        s3.upload('some/path', io.BytesIO('content'.encode()))  # pylint: disable=protected-access

        self.assertEqual(
            conn.Object(
                'oclapi2-dev',
                'some/path'
            ).get()['Body'].read().decode("utf-8"),
            'content'
        )

        s3.remove(key='some/path')

        with self.assertRaises(ClientError):
            conn.Object('oclapi2-dev', 'some/path').get()

    @mock_aws
    def test_url_for(self):
        _conn = boto3.resource('s3', region_name='us-east-1')
        _conn.create_bucket(Bucket='oclapi2-dev')

        s3 = S3()
        s3.upload('some/path', io.BytesIO('content'.encode()))  # pylint: disable=protected-access
        _url = s3.url_for('some/path')

        self.assertTrue(
            'https://oclapi2-dev.s3.amazonaws.com/some/path' in _url
        )
        self.assertTrue(
            '&X-Amz-Credential=' in _url
        )
        self.assertTrue(
            '&X-Amz-Signature=' in _url
        )
        self.assertTrue(
            'X-Amz-Expires=' in _url
        )

    @mock_aws
    def test_url_for_with_filename(self):
        _url = S3().url_for('some/path', filename='orgs_PIH_sources_PIH_1.8.24_2026-09-30_123456.zip')

        self.assertIn(
            'response-content-disposition=attachment%3B%20filename%3D%22'
            'orgs_PIH_sources_PIH_1.8.24_2026-09-30_123456.zip%22',
            _url
        )
        self.assertIn('&X-Amz-Signature=', _url)

    def test_public_url_for(self):
        self.assertEqual(
            S3().public_url_for('some/path').replace('https://', 'http://'),
            'http://oclapi2-dev.s3.amazonaws.com/some/path'
        )


class BlobStorageTest(TestCase):
    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_client(self, blob_service_client):
        container_mock = Mock(get_container_client=Mock(return_value='container-client'))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)
        blob_storage = BlobStorage()
        self.assertEqual(blob_storage.client, 'container-client')
        blob_service_client.from_connection_string.assert_called_once_with(conn_str='conn-str')
        container_mock.get_container_client.assert_called_once_with('ocl-test-exports')

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_upload_file(self, blob_service_client):
        client_mock = Mock(upload_blob=Mock(return_value='success'), url='https://some-url')
        container_client_mock = Mock(get_blob_client=Mock(return_value=client_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)
        blob_storage = BlobStorage()

        file_path = os.path.join(os.path.dirname(__file__), '../../../', 'samples/sample_ocldev.json')

        result = blob_storage.upload_file(
            'foo/bar/foo.json', file_path, {'content-type': 'application/zip'}, True
        )

        self.assertEqual(result, 'https://some-url')
        container_client_mock.get_blob_client.assert_called_once_with(blob='foo/bar/foo.json')
        client_mock.upload_blob.assert_called_once_with(
            data=ANY, content_settings=ANY, overwrite=True)
        self.assertTrue(isinstance(client_mock.upload_blob.call_args[1]['data'], io.BufferedReader))
        self.assertEqual(
            dict(client_mock.upload_blob.call_args[1]['content_settings']),
            {
                'content_type': 'application/octet-stream',
                'content_encoding': 'zip',
                'content_language': None,
                'content_md5': None,
                'content_disposition': None,
                'cache_control': None
            }
        )

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_upload_base64(self, blob_service_client):
        client_mock = Mock(upload_blob=Mock(return_value='success'), url='https://some-url')
        container_client_mock = Mock(get_blob_client=Mock(return_value=client_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)
        blob_storage = BlobStorage()

        file_content = base64.b64encode(b'file-content')

        uploaded_file_name_with_ext = blob_storage.upload_base64(
            doc_base64='extension/ext;base64,' + file_content.decode(),
            file_name='some-file-name',
        )

        self.assertEqual(uploaded_file_name_with_ext, 'some-file-name.ext')
        container_client_mock.get_blob_client.assert_called_once_with(blob='some-file-name.ext')
        client_mock.upload_blob.assert_called_once_with(data=ANY, content_settings=ANY, overwrite=True)
        self.assertEqual(
            dict(client_mock.upload_blob.call_args[1]['content_settings']),
            {
                'content_type': 'application/octet-stream',
                'content_encoding': None,
                'content_language': None,
                'content_md5': None,
                'content_disposition': None,
                'cache_control': None
            }
        )

    @staticmethod
    def __storage_with_blob_client(blob_service_client):
        """Builds a BlobStorage whose container client hands out one mocked blob client"""
        blob_client = Mock(upload_blob=Mock(return_value='success'), url='https://some-url')
        container_client = Mock(get_blob_client=Mock(return_value=blob_client))
        blob_service_client.from_connection_string = Mock(
            return_value=Mock(get_container_client=Mock(return_value=container_client)))
        return BlobStorage(), blob_client

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_upload(self, blob_service_client):
        """upload() streams the file object as is and returns 204, like S3 and MinIO"""
        blob_storage, blob_client = self.__storage_with_blob_client(blob_service_client)
        file = io.BytesIO(b'a,b\n1,2\n')

        result = blob_storage.upload('map_projects/1/input.csv', file)

        self.assertEqual(result, 204)
        blob_client.upload_blob.assert_called_once_with(data=file, content_settings=ANY, overwrite=True)
        content_settings = blob_client.upload_blob.call_args[1]['content_settings']
        self.assertEqual(content_settings.content_type, 'text/csv')
        self.assertIsNone(content_settings.content_encoding)  # a content type is not a content encoding

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_upload_content_type_precedence(self, blob_service_client):
        """The content type comes from headers, then S3 style metadata, then the key extension"""
        blob_storage, blob_client = self.__storage_with_blob_client(blob_service_client)

        def uploaded_content_type(key='key.csv', **kwargs):
            blob_storage.upload(key, io.BytesIO(b'x'), **kwargs)
            return blob_client.upload_blob.call_args[1]['content_settings'].content_type

        self.assertEqual(
            uploaded_content_type(
                headers={'Content-Type': 'application/x-header'}, metadata={'ContentType': 'application/x-metadata'}),
            'application/x-header')
        self.assertEqual(uploaded_content_type(metadata={'ContentType': 'application/x-metadata'}),
                         'application/x-metadata')
        self.assertEqual(uploaded_content_type(), 'text/csv')
        self.assertEqual(uploaded_content_type(key='key'), 'application/octet-stream')

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_upload_non_seekable_stream(self, blob_service_client):
        """A stream with no known length (a raw HTTP response) is handed to the SDK untouched"""
        blob_storage, blob_client = self.__storage_with_blob_client(blob_service_client)
        stream = Mock(spec=['read'])

        result = blob_storage.upload(
            'key.bin', stream, headers={'content-type': 'application/octet-stream'},
            metadata={'ContentType': 'application/octet-stream'})

        self.assertEqual(result, 204)
        blob_client.upload_blob.assert_called_once_with(data=stream, content_settings=ANY, overwrite=True)

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_upload_failure_raises(self, blob_service_client):
        """A failed upload is raised, never swallowed into a falsy result"""
        blob_storage, blob_client = self.__storage_with_blob_client(blob_service_client)
        blob_client.upload_blob.side_effect = UploadFailure('boom')
        file_path = os.path.join(os.path.dirname(__file__), '../../../', 'samples/sample_ocldev.json')
        doc_base64 = 'extension/ext;base64,' + base64.b64encode(b'file-content').decode()

        with self.assertRaises(UploadFailure):
            blob_storage.upload('key.csv', io.BytesIO(b'x'))
        with self.assertRaises(UploadFailure):
            blob_storage.upload_file('key.json', file_path, binary=True)
        with self.assertRaises(UploadFailure):
            blob_storage.upload_base64(doc_base64, 'some-file-name')

    @patch('core.services.storages.cloud.azure.BlobServiceClient', Mock())
    def test_public_url_for(self):
        blob_storage = BlobStorage()

        self.assertEqual(
            blob_storage.public_url_for('some/path/file.json'),
            'https://ocltestaccount.blob.core.windows.net/ocl-test-exports/some/path/file.json'
        )

        self.assertEqual(
            blob_storage.public_url_for('file.zip'),
            'https://ocltestaccount.blob.core.windows.net/ocl-test-exports/file.zip'
        )

    @staticmethod
    def __storage_with_credential(blob_service_client, account_key):
        """Builds a BlobStorage whose container client carries a shared key credential (or none)"""
        blob_client = Mock(url='https://acct.blob.core.windows.net/ocl-test-exports/some/path/file.json')
        container_client = Mock(
            get_blob_client=Mock(return_value=blob_client),
            credential=SimpleNamespace(account_name='acct', account_key=account_key))
        blob_service_client.from_connection_string = Mock(
            return_value=Mock(get_container_client=Mock(return_value=container_client)))
        return BlobStorage()

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_url_for_is_a_read_only_signed_url(self, blob_service_client):
        """The importer fetches cached inputs over plain HTTP, so a private container needs a signed read URL"""
        blob_storage = self.__storage_with_credential(blob_service_client, base64.b64encode(b'secret').decode())

        url = blob_storage.url_for('some/path/file.json')

        base_url, query = url.split('?')
        self.assertEqual(base_url, 'https://acct.blob.core.windows.net/ocl-test-exports/some/path/file.json')
        params = parse_qs(query)
        self.assertEqual(params['sp'], ['r'])  # read only
        self.assertEqual(params['sr'], ['b'])  # one blob, not the container
        self.assertIn('sig', params)
        expiry = datetime.fromisoformat(params['se'][0].replace('Z', '+00:00'))
        self.assertAlmostEqual(
            (expiry - timezone.now()).total_seconds(), BlobStorage.SAS_EXPIRY.total_seconds(), delta=60)
        self.assertNotIn('rscd', params)

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_url_for_with_filename_carries_the_download_name(self, blob_service_client):
        blob_storage = self.__storage_with_credential(blob_service_client, base64.b64encode(b'secret').decode())

        params = parse_qs(blob_storage.url_for('some/path/file.json', filename='my export.zip').split('?')[1])

        self.assertEqual(params['rscd'], ['attachment; filename="my export.zip"'])

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_url_for_without_an_account_key_is_unsigned(self, blob_service_client):
        """A connection that cannot sign (SAS token, no key) keeps the plain URL, as before"""
        blob_storage = self.__storage_with_credential(blob_service_client, None)

        self.assertEqual(
            blob_storage.url_for('some/path/file.json'),
            'https://ocltestaccount.blob.core.windows.net/ocl-test-exports/some/path/file.json'
        )

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_last_modified(self, blob_service_client):
        last_modified = timezone.now()
        client_mock = Mock()
        client_mock.get_blob_properties.side_effect = [Mock(last_modified=last_modified), Exception()]
        container_client_mock = Mock(get_blob_client=Mock(return_value=client_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)

        blob_storage = BlobStorage()

        self.assertEqual(blob_storage.last_modified('some/path/file.zip'), last_modified)
        self.assertIsNone(blob_storage.last_modified('foo.json'))
        self.assertEqual(
            container_client_mock.get_blob_client.mock_calls, [call(blob='some/path/file.zip'), call(blob='foo.json')])

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_exists(self, blob_service_client):
        client_mock = Mock()
        client_mock.get_blob_properties.side_effect = [{'name': 'blah', 'last_modified': 'blah'}, Exception()]
        container_client_mock = Mock(get_blob_client=Mock(return_value=client_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)

        blob_storage = BlobStorage()

        self.assertTrue(blob_storage.exists('some/path/file.zip'))
        self.assertFalse(blob_storage.exists('foo.json'))
        self.assertEqual(container_client_mock.get_blob_client.call_count, 2)
        self.assertEqual(
            container_client_mock.get_blob_client.mock_calls[0],
            call(blob='some/path/file.zip')
        )
        self.assertEqual(
            container_client_mock.get_blob_client.mock_calls[1],
            call(blob='foo.json')
        )
        self.assertEqual(client_mock.get_blob_properties.call_count, 2)

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_has_path(self, blob_service_client):
        blob1 = Mock()
        blob1.name = 'foo/bar/foobar.json'
        blob2 = Mock()
        blob2.name = 'foobar.json'
        blobs_mock = [blob1, blob2, BlobPrefix(name='bar/foobar.json')]
        container_client_mock = Mock(walk_blobs=Mock(return_value=blobs_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)

        blob_storage = BlobStorage()

        self.assertTrue(blob_storage.has_path('foo/bar/'))
        self.assertTrue(blob_storage.has_path('foo/bar'))
        self.assertFalse(blob_storage.has_path('bar/'))

        self.assertEqual(container_client_mock.walk_blobs.call_count, 3)
        self.assertEqual(
            container_client_mock.walk_blobs.mock_calls[0], call(name_starts_with='foo/bar', delimiter='/'))
        self.assertEqual(
            container_client_mock.walk_blobs.mock_calls[1], call(name_starts_with='foo/bar', delimiter='/'))
        self.assertEqual(
            container_client_mock.walk_blobs.mock_calls[2], call(name_starts_with='bar', delimiter='/'))

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_get_last_key_from_path(self, blob_service_client):
        now = timezone.now()
        blob1 = Mock(last_modified=now)
        blob1.name = 'foo/bar/foobar.json'
        blob2 = Mock(last_modified=now - timedelta(days=1))
        blob2.name = 'foo/bar/foobar1.json'
        blobs_mock = [blob1, blob2, BlobPrefix(name='foo/bar/foobar.json')]
        container_client_mock = Mock(walk_blobs=Mock(return_value=blobs_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)

        self.assertEqual(BlobStorage().get_last_key_from_path('foo/bar/'), 'foo/bar/foobar.json')
        container_client_mock.walk_blobs.assert_called_once_with(name_starts_with='foo/bar/', delimiter='')

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_key_pattern(self, blob_service_client):
        now = timezone.now()
        own = Mock(last_modified=now - timedelta(days=1))
        own.name = 'foo/v1.8.2026-10-01_090000.zip'
        sibling = Mock(last_modified=now)
        sibling.name = 'foo/v1.8.24.1.2026-10-02_090000.zip'
        client_mock = Mock(delete_blob=Mock())
        container_client_mock = Mock(
            walk_blobs=Mock(side_effect=lambda **kwargs: [own, sibling]),
            get_blob_client=Mock(return_value=client_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)
        key_pattern = r'foo/v1\.8\.(\d{4})-(\d{2})-(\d{2})_(\d{6})\.zip'
        storage = BlobStorage()

        self.assertTrue(storage.has_path('foo/v1.8.', key_pattern=key_pattern))
        self.assertEqual(storage.get_last_key_from_path('foo/v1.8.', key_pattern=key_pattern), own.name)
        self.assertEqual(storage.delete_objects('foo/v1.8.', key_pattern=key_pattern), 1)
        container_client_mock.get_blob_client.assert_called_once_with(blob=own.name)

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_delete_objects(self, blob_service_client):
        blob1 = Mock()
        blob1.name = 'foo/bar/foobar.json'
        blob2 = Mock()
        blob2.name = 'foo/bar/foobar1.json'
        blobs_mock = [blob1, blob2, BlobPrefix(name='foo/bar/foobar2.json')]
        client_mock = Mock(delete_blob=Mock())
        container_client_mock = Mock(
            walk_blobs=Mock(return_value=blobs_mock), get_blob_client=Mock(return_value=client_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)

        self.assertEqual(BlobStorage().delete_objects('foo/bar/'), 2)
        container_client_mock.walk_blobs.assert_called_once_with(name_starts_with='foo/bar/', delimiter='')
        self.assertEqual(container_client_mock.get_blob_client.call_count, 2)
        self.assertEqual(container_client_mock.get_blob_client.mock_calls[0], call(blob='foo/bar/foobar.json'))
        self.assertEqual(container_client_mock.get_blob_client.mock_calls[1], call(blob='foo/bar/foobar1.json'))
        self.assertEqual(client_mock.delete_blob.call_count, 2)

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_get_keys_and_copy(self, blob_service_client):
        own = Mock()
        own.name = 'foo/v1.8.2026-10-01_090000.zip'
        other = Mock()
        other.name = 'foo/v1.8.24.2026-10-01_090000.zip'
        target = Mock(get_blob_properties=Mock(return_value=Mock(copy=Mock(status='success'))))
        source = Mock(url='https://source-url')
        container_client_mock = Mock(
            walk_blobs=Mock(return_value=[own, other, BlobPrefix(name='foo/v1.8./')]),
            get_blob_client=Mock(side_effect=[target, source]))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)
        storage = BlobStorage()

        keys = storage.get_keys('foo/v1.8.', key_pattern=r'foo/v1\.8\.(\d{4})-(\d{2})-(\d{2})_(\d{6})\.zip')
        storage.copy('foo/old', 'foo/new')

        self.assertEqual(keys, [own.name])
        target.start_copy_from_url.assert_called_once_with('https://source-url')

    @patch('core.services.storages.cloud.azure.time.sleep')
    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_copy_waits_for_pending_copy(self, blob_service_client, sleep_mock):
        properties = [Mock(copy=Mock(status=status)) for status in ('pending', 'pending', 'success')]
        target = Mock(get_blob_properties=Mock(side_effect=properties))
        container_client_mock = Mock(get_blob_client=Mock(side_effect=[target, Mock(url='https://source-url')]))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)

        BlobStorage().copy('foo/old', 'foo/new')

        self.assertEqual(sleep_mock.call_count, 2)

    @patch('core.services.storages.cloud.azure.time.sleep')
    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_copy_raises_when_copy_fails_or_times_out(self, blob_service_client, sleep_mock):  # pylint: disable=unused-argument
        for status in ('failed', 'pending'):
            target = Mock(get_blob_properties=Mock(return_value=Mock(copy=Mock(status=status))))
            container_client_mock = Mock(get_blob_client=Mock(side_effect=[target, Mock(url='https://source-url')]))
            container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
            blob_service_client.from_connection_string = Mock(return_value=container_mock)
            storage = BlobStorage()
            storage.COPY_TIMEOUT_SECONDS = 0

            with self.assertRaises(Exception):
                storage.copy('foo/old', 'foo/new')

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_remove(self, blob_service_client):
        blob1 = Mock()
        blob1.name = 'foo/bar/foobar.json'
        blob2 = Mock()
        blob2.name = 'foo/bar/foobar1.json'
        client_mock = Mock(delete_blob=Mock())
        container_client_mock = Mock(
            get_blob_client=Mock(return_value=client_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)

        BlobStorage().remove('foo/bar/foobar.json')

        container_client_mock.get_blob_client.assert_called_once_with(blob='foo/bar/foobar.json')
        client_mock.delete_blob.assert_called_once()

    @patch('core.services.storages.cloud.azure.BlobServiceClient')
    def test_remove_failure_is_logged(self, blob_service_client):
        client_mock = Mock(delete_blob=Mock(side_effect=Exception('forbidden')))
        container_client_mock = Mock(get_blob_client=Mock(return_value=client_mock))
        container_mock = Mock(get_container_client=Mock(return_value=container_client_mock))
        blob_service_client.from_connection_string = Mock(return_value=container_mock)

        with self.assertLogs('oclapi', level='WARNING') as logs:
            self.assertIsNone(BlobStorage().remove('foo/bar/foobar.json'))

        self.assertIn('Could not delete foo/bar/foobar.json', logs.output[0])


@patch("core.services.storages.cloud.minio.settings.MINIO_ENDPOINT", "localhost")
@patch("core.services.storages.cloud.minio.settings.MINIO_ACCESS_KEY", "access_key")
@patch("core.services.storages.cloud.minio.settings.MINIO_SECRET_KEY", "secret_key")
@patch("core.services.storages.cloud.minio.settings.MINIO_BUCKET_NAME", "bucket")
class MinIOTest(TestCase):

    @patch("core.services.storages.cloud.minio.Minio")
    def test_minio_client_instantiated_with_env_vars(self, mock_minio_client):
        """
        Test if MinIO correctly picks up and instantiates
        the MinIO client using environment variables.
        """
        # Initialize MinIO without passing in credentials directly,
        # assuming that the class reads them from environment variables.
        client = MinIO()

        # Assert that the MinIO client was instantiated with the values from os.environ
        mock_minio_client.assert_called_once_with(
            endpoint="localhost",
            access_key="access_key",
            secret_key="secret_key",
            secure=False  # Assuming your class uses secure connections; adjust if needed
        )

        # Verify that the bucket name was set correctly from the environment variables
        self.assertEqual(client.bucket_name, "bucket")

    @patch("core.services.storages.cloud.minio.Minio")
    def test_upload_base64(self, mock_minio_client):
        # Mock put_object method
        mock_client = mock_minio_client.return_value
        mock_client.put_object = MagicMock()
        client = MinIO()

        # Call the upload_base64 method
        base64_data = base64.b64encode(b'test content')  # "test content" in base64
        client.upload_base64(file_name='test-file', doc_base64='extension/ext;base64,' + base64_data.decode())

        # Assert that the put_object method was called with correct parameters
        mock_client.put_object.assert_called_once()

    @patch("core.services.storages.cloud.minio.Minio")
    def test_upload(self, mock_minio_client):
        mock_client = mock_minio_client.return_value
        client = MinIO()
        file = io.BytesIO(b'a,b\n1,2\n')

        result = client.upload('map_projects/1/input.csv', file)

        self.assertEqual(result, 204)
        mock_client.put_object.assert_called_once_with(
            bucket_name="bucket", object_name='map_projects/1/input.csv', data=file, length=8, part_size=0,
            content_type='text/csv'
        )

    @patch("core.services.storages.cloud.minio.Minio")
    def test_upload_only_sends_the_remaining_bytes(self, mock_minio_client):
        mock_client = mock_minio_client.return_value
        file = io.BytesIO(b'0123456789')
        file.seek(4)

        MinIO().upload('key.bin', file)

        self.assertEqual(mock_client.put_object.call_args.kwargs['length'], 6)
        self.assertEqual(file.tell(), 4)  # position is restored for put_object to read

    @patch("core.services.storages.cloud.minio.Minio")
    def test_upload_content_type_precedence(self, mock_minio_client):
        mock_client = mock_minio_client.return_value
        client = MinIO()

        client.upload('key.csv', io.BytesIO(b'x'), headers={'Content-Type': 'application/x-header'},
                      metadata={'ContentType': 'application/x-metadata'})
        self.assertEqual(mock_client.put_object.call_args.kwargs['content_type'], 'application/x-header')

        client.upload('key.csv', io.BytesIO(b'x'), metadata={'ContentType': 'application/x-metadata'})
        self.assertEqual(mock_client.put_object.call_args.kwargs['content_type'], 'application/x-metadata')

        client.upload('key', io.BytesIO(b'x'))
        self.assertEqual(mock_client.put_object.call_args.kwargs['content_type'], 'application/octet-stream')

    @patch("core.services.storages.cloud.minio.Minio")
    def test_upload_non_seekable_stream(self, mock_minio_client):
        mock_client = mock_minio_client.return_value
        stream = Mock(spec=['read', 'seekable'])
        stream.seekable.return_value = False

        result = MinIO().upload('key.bin', stream, headers={'content-type': 'application/octet-stream'})

        self.assertEqual(result, 204)
        mock_client.put_object.assert_called_once_with(
            bucket_name="bucket", object_name='key.bin', data=stream, length=-1,
            part_size=MinIO.UNKNOWN_LENGTH_PART_SIZE, content_type='application/octet-stream'
        )

    @patch("core.services.storages.cloud.minio.Minio")
    def test_upload_failure(self, mock_minio_client):
        mock_client = mock_minio_client.return_value
        mock_client.put_object.side_effect = S3Error(
            'AccessDenied', 'Access Denied', 'key.csv', 'req', 'host', Mock())

        with self.assertRaises(Exception) as ctx:
            MinIO().upload('key.csv', io.BytesIO(b'x'))

        self.assertIn('Could not upload key.csv to MinIO', str(ctx.exception))

    @patch("core.services.storages.cloud.minio.Minio")
    def test_last_modified(self, mock_minio_client):
        last_modified = timezone.now()
        mock_client = mock_minio_client.return_value
        mock_client.stat_object.side_effect = [
            Mock(last_modified=last_modified), S3Error('NoSuchKey', 'Not found', 'foo.zip', 'req', 'host', Mock())]
        client = MinIO()

        self.assertEqual(client.last_modified('test-file.zip'), last_modified)
        self.assertIsNone(client.last_modified('foo.zip'))
        mock_client.stat_object.assert_any_call(bucket_name='bucket', object_name='test-file.zip')

    @patch("core.services.storages.cloud.minio.Minio")
    def test_url_for(self, mock_minio_client):
        mock_client = mock_minio_client.return_value
        mock_client.get_presigned_url = MagicMock(return_value="http://mock_url")

        client = MinIO()
        file_key = "test-file.txt"

        # Call the url_for method
        url = client.url_for(file_key)

        # Assert that the URL is generated correctly
        self.assertEqual(url, "http://mock_url")
        mock_client.get_presigned_url.assert_called_once_with(method='GET', bucket_name="bucket",
                                                              object_name=file_key, response_headers=None)

    @patch("core.services.storages.cloud.minio.Minio")
    def test_url_for_with_filename(self, mock_minio_client):
        mock_client = mock_minio_client.return_value
        mock_client.get_presigned_url = MagicMock(return_value="http://mock_url")

        url = MinIO().url_for('test-file.zip', filename='orgs_PIH_sources_PIH_1.8.24_2026-09-30_123456.zip')

        self.assertEqual(url, "http://mock_url")
        mock_client.get_presigned_url.assert_called_once_with(
            method='GET', bucket_name="bucket", object_name='test-file.zip',
            response_headers={
                'response-content-disposition':
                    'attachment; filename="orgs_PIH_sources_PIH_1.8.24_2026-09-30_123456.zip"'
            }
        )

    @patch("core.services.storages.cloud.minio.Minio", Mock())
    def test_public_url_for(self):
        # Call the public_url_for method (this method does not need to mock Minio itself)
        client = MinIO()
        url = client.public_url_for('test-file.txt')

        # Assert that the URL is generated in the correct format
        self.assertEqual(
            url.replace('https://', 'http://'), "http://localhost/bucket/test-file.txt")

    @patch("core.services.storages.cloud.minio.settings.MINIO_EXTERNAL_ENDPOINT", "files.example.org:9000")
    @patch("core.services.storages.cloud.minio.Minio", Mock())
    def test_public_url_for_uses_the_external_endpoint(self):
        self.assertEqual(
            MinIO().public_url_for('test-file.txt').replace('https://', 'http://'),
            'http://files.example.org:9000/bucket/test-file.txt')

    @patch("core.services.storages.cloud.minio.Minio")
    def test_fetch_keys(self, mock_minio_client):
        # Mock list_objects method
        mock_client = mock_minio_client.return_value
        mock_client.list_objects = MagicMock(return_value=[
            MagicMock(object_name="test-file1.txt", last_modified="t1"),
            MagicMock(object_name="test-file2.txt", last_modified="t2")
        ])

        client = MinIO()
        # Call the __fetch_keys method
        keys = client._MinIO__fetch_keys(prefix="test/", delimiter='/')  # pylint: disable=protected-access

        # Assert that the correct keys were fetched
        self.assertEqual(keys, [
            {'Key': "test-file1.txt", 'LastModified': "t1"}, {'Key': "test-file2.txt", 'LastModified': "t2"}])
        mock_client.list_objects.assert_called_once_with(bucket_name="bucket", prefix="test", recursive=True)

        # Call the __fetch_keys method
        keys = client._MinIO__fetch_keys(prefix="test/", delimiter='')  # pylint: disable=protected-access

        # Assert that the correct keys were fetched
        self.assertEqual(keys, [
            {'Key': "test-file1.txt", 'LastModified': "t1"}, {'Key': "test-file2.txt", 'LastModified': "t2"}])
        mock_client.list_objects.assert_called_with(bucket_name="bucket", prefix="test/", recursive=True)

    @patch("core.services.storages.cloud.minio.Minio")
    def test_key_pattern(self, mock_minio_client):
        now = timezone.now()
        older = Mock(object_name='foo/v1.8.2026-09-30_090000.zip', last_modified=now - timedelta(days=2))
        own = Mock(object_name='foo/v1.8.2026-10-01_090000.zip', last_modified=now - timedelta(days=1))
        sibling = Mock(object_name='foo/v1.8.24.1.2026-10-02_090000.zip', last_modified=now)
        mock_client = mock_minio_client.return_value
        mock_client.list_objects = MagicMock(side_effect=lambda **kwargs: iter([older, own, sibling]))
        mock_client.remove_objects = MagicMock(return_value=[])
        key_pattern = r'foo/v1\.8\.(\d{4})-(\d{2})-(\d{2})_(\d{6})\.zip'
        client = MinIO()

        self.assertTrue(client.has_path('foo/v1.8.', key_pattern=key_pattern))
        self.assertEqual(client.get_last_key_from_path('foo/v1.8.', key_pattern=key_pattern), own.object_name)

        client.delete_objects('foo/v1.8.', key_pattern=key_pattern)

        deleted = list(mock_client.remove_objects.call_args.kwargs['delete_object_list'])
        self.assertEqual([d._name for d in deleted], [older.object_name, own.object_name])  # pylint: disable=protected-access

    @patch("core.services.storages.cloud.minio.Minio")
    def test_delete_objects(self, mock_minio_client):
        # Mock remove_objects method
        mock_client = mock_minio_client.return_value
        mock_client.remove_objects = MagicMock(return_value=[])

        client = MinIO()
        # Call the delete_objects method
        client.delete_objects(['test-file1.txt'])

        # Assert that remove_objects was called with the correct file keys
        mock_client.remove_objects.assert_called_once()

    @patch("core.services.storages.cloud.minio.Minio", Mock())
    def test_file_iterator(self):
        # Mock file object with read method
        mock_file_obj = MagicMock()
        mock_file_obj.read = MagicMock(side_effect=[b"chunk1", b"chunk2", b""])

        # Call the file_iterator method
        iterator = MinIO.file_iterator(mock_file_obj)
        content = b"".join(list(iterator))

        # Assert that the file_iterator yields the correct content
        self.assertEqual(content, b"chunk1chunk2")
        mock_file_obj.read.assert_called()

    @patch("core.services.storages.cloud.minio.Minio")
    def test_get_keys_and_copy(self, mock_minio_client):
        mock_client = mock_minio_client.return_value
        own = Mock()
        own.object_name = 'foo/v1.8.2026-10-01_090000.zip'
        other = Mock()
        other.object_name = 'foo/v1.8.24.2026-10-01_090000.zip'
        mock_client.list_objects = Mock(return_value=[own, other])
        client = MinIO()

        keys = client.get_keys('foo/v1.8.', key_pattern=r'foo/v1\.8\.(\d{4})-(\d{2})-(\d{2})_(\d{6})\.zip')
        client.copy('foo/old', 'foo/new')

        self.assertEqual(keys, [own.object_name])
        mock_client.copy_object.assert_called_once()
        self.assertEqual(mock_client.copy_object.call_args[0][:2], ('bucket', 'foo/new'))

    @patch("core.services.storages.cloud.minio.Minio")
    def test_delete_objects_with_errors(self, mock_minio_client):
        # Mock remove_objects method to raise DeleteError
        mock_client = mock_minio_client.return_value
        error = DeleteError("test-file.txt", Exception("Deletion failed"), '', '')
        mock_client.remove_objects = MagicMock(return_value=[error])

        client = MinIO()
        # Assert that delete_objects raises an exception when there are errors
        with self.assertRaises(Exception) as context:
            client.delete_objects(['test-file.txt'])

        self.assertIn("Could not delete object test-file.txt", str(context.exception))


class StorageUploadContractTest(TestCase):
    """The upload contract every cloud backend honours, whichever SDK sits behind it"""

    SAMPLE_PATH = os.path.join(os.path.dirname(__file__), '../../../', 'samples/sample_ocldev.json')
    DOC_BASE64 = 'extension/ext;base64,' + base64.b64encode(b'file-content').decode()

    def _s3(self):
        """Returns an S3 service and the SDK calls that perform its uploads"""
        connection = Mock()
        service = S3()
        service._S3__get_connection = Mock(return_value=connection)  # pylint: disable=protected-access
        return service, [connection.upload_fileobj]

    def _minio(self):
        """Returns a MinIO service and the SDK calls that perform its uploads"""
        patcher = patch('core.services.storages.cloud.minio.Minio')
        client = patcher.start().return_value
        self.addCleanup(patcher.stop)
        return MinIO(), [client.put_object, client.fput_object]

    def _azure(self):
        """Returns an Azure service and the SDK calls that perform its uploads"""
        patcher = patch('core.services.storages.cloud.azure.BlobServiceClient')
        blob_service_client = patcher.start()
        self.addCleanup(patcher.stop)
        blob_client = Mock(url='https://some-url')
        container_client = Mock(get_blob_client=Mock(return_value=blob_client))
        blob_service_client.from_connection_string.return_value.get_container_client.return_value = container_client
        return BlobStorage(), [blob_client.upload_blob]

    def _backends(self):
        """Yields (name, service, sdk upload calls); each call builds fresh mocks"""
        for name, factory in (('S3', self._s3), ('MinIO', self._minio), ('Azure', self._azure)):
            service, sdk_calls = factory()
            yield name, service, sdk_calls

    def test_upload_returns_204(self):
        for name, service, sdk_calls in self._backends():
            with self.subTest(backend=name):
                self.assertEqual(service.upload('some/key.csv', io.BytesIO(b'a,b\n1,2\n')), 204)
                self.assertEqual(sum(call_.call_count for call_ in sdk_calls), 1)

    def test_upload_base64_returns_file_name(self):
        for name, service, _ in self._backends():
            with self.subTest(backend=name):
                self.assertEqual(service.upload_base64(self.DOC_BASE64, 'some-file-name'), 'some-file-name.ext')

    def test_failed_upload_raises(self):
        for name, service, sdk_calls in self._backends():
            for call_ in sdk_calls:
                call_.side_effect = UploadFailure('boom')
            with self.subTest(backend=name, source='file object'):
                with self.assertRaises(UploadFailure):
                    service.upload('some/key.csv', io.BytesIO(b'x'))
            with self.subTest(backend=name, source='path'):
                with self.assertRaises(UploadFailure):
                    service.upload_file('some/key.json', self.SAMPLE_PATH, binary=True)
            with self.subTest(backend=name, source='base64'):
                with self.assertRaises(UploadFailure):
                    service.upload_base64(self.DOC_BASE64, 'some-file-name')
