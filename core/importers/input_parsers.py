import csv
import io
import re
from urllib.parse import unquote
from zipfile import ZipFile

from ocldev.oclexporttoimportconverter import OCLExportToImportConverter
from ocldev.oclcsvtojsonconverter import OclStandardCsvToJsonConverter
from pydash import get, compact
from rest_framework.exceptions import APIException

from core.common.utils import is_zip_file, is_csv_file
from core.importers.limits import download_import_file


def csv_file_data_to_input_list(file_content):
    return [row for row in csv.DictReader(io.StringIO(file_content))]  # pylint: disable=unnecessary-comprehension


class ImportContentParser:
    """
    1. Processes json data from 'content' arg
    2. Processes json/csv/zip file url from 'file_url' arg
    3. Processes json/csv/zip file from 'file' arg
    """
    def __init__(self, content=None, file_url=None, file=None, user=None, **kwargs):  # pylint: disable=too-many-arguments
        self.content = content
        self.file_url = file_url
        self.file = file
        self.user = user
        self.kwargs = kwargs
        self.file_name = get(self, 'file.name') if self.file else None
        self.errors = []
        self.downloaded_bytes = 0  # the size of the file at file_url, as downloaded
        self.extracted_file = None
        self.is_zip_file = False
        self.is_csv_file = False
        self.is_json_file = False
        self.is_source_version_export = False

    @staticmethod
    def get_file_name(data, is_package=False):
        """
        The name of the file that a request imports: the one at its URL, else the uploaded one, if it's not pasted
        text. A URL's is the last part of its path, or a package's name and version. Never more of it, which can hold
        a password or a token.
        """
        if not data.get('file_url'):
            return None if data.get('data') else get(data.get('file'), 'name')
        path = re.match(r'\s*[\w+.-]+://[^/?#]*/([^?#]*)', str(data['file_url']))
        parts = unquote(path.group(1)).strip('/ ').split('/') if path else ['']
        is_version = is_package and re.fullmatch(r'\d+\.\d+\.\d+(-[\w-]+(\.\d+)*)?', parts[-1])
        name = '/'.join(parts[-2:] if is_version else parts[-1:])
        return ''.join(char for char in name if char.isprintable()) or None

    def parse(self):
        self.validate_args()
        self.set_content_type()
        self.set_content_from_file()
        if not self.errors and not self.content:
            self.errors.append('Invalid input.')

    def validate_args(self):
        if len(compact([self.content, self.file_url, self.file])) != 1:
            self.errors.append('Invalid input.')

    def set_content_type(self):
        self.is_json_file = bool(self.content)
        self.is_zip_file = is_zip_file(name=self.file_name or self.file_url)
        self.is_csv_file = is_csv_file(name=self.file_name or self.file_url)

    def set_content_from_file(self):
        if self.file:
            self.file_name = get(self, 'file.name')
        elif self.file_url:
            self.set_file_from_response(*self.fetch_file_from_url())
        self.set_content()

    def fetch_file_from_url(self):
        try:
            return download_import_file(self.file_url, self.user, any_owner=True)
        except APIException:
            raise
        except Exception as e:
            self.errors.append(f'Failed to download file from {self.file_url}, Exception: {e}.')
        return None, None

    def set_file_from_response(self, response, content):
        if get(response, 'ok'):
            self.downloaded_bytes = len(content)
            self.file = io.BytesIO(content) if self.is_zip_file else io.StringIO(content.decode('utf-8'))
        elif response:
            self.errors.append(f'Failed to download file from {self.file_url}, Status: {response.status_code}.')

    def set_content(self):
        if self.file:
            if self.is_zip_file:
                self.set_zipped_content()
            else:
                self.content = self.file.read()
                if isinstance(self.content, bytes):
                    self.content = self.content.decode('utf-8')
                if self.is_csv_file:
                    self.set_csv_content()
            if self.is_ocl_source_version_export():
                self.is_source_version_export = True
                converter = OCLExportToImportConverter(
                    content=self.content,
                    return_output=True,
                    version=self.kwargs.get('version', None),
                    owner=self.kwargs.get('owner', None),
                    owner_type=self.kwargs.get('owner_type', None)
                )
                converter.process()
                self.content = converter.result

    def is_ocl_source_version_export(self):
        return isinstance(self.content, str) and (
            self.content.startswith('{"type": "Source Version"') or
            self.content.startswith('{"type":"Source Version"')
        ) and '"concepts":' in self.content and '"mappings":' in self.content

    def set_csv_content(self):
        try:
            self.content = OclStandardCsvToJsonConverter(
                input_list=csv_file_data_to_input_list(self.content),
                allow_special_characters=True
            ).process()
        except Exception as e:
            self.errors.append(f'Failed to process CSV file: {e}.')

    def set_zipped_content(self):
        with ZipFile(self.file, 'r') as zip_file:
            filename_list = zip_file.namelist()
            if len(filename_list) != 1:
                self.errors.append('Zip file must contain exactly one file.')
            else:
                with zip_file.open(filename_list[0]) as file:
                    self.extracted_file = file
                    self.content = file.read().decode('utf-8')
                    if is_csv_file(name=filename_list[0]):
                        self.set_csv_content()
