"""
Launch guardrails for bulk import (OpenConceptLab/ocl_online#230).

Limits come from the capability policy, by default from the caller's groups, like every other capability:
- `imports.file_size_kb` caps one import (0 = unlimited, -1 = blocked; a user with no row gets the
  `preview` value, see UserProfile.get_capability_limit). A policy may decide by whose content an import writes, and
  its lines name that. So an import whose lines are read here may have the highest limit the user could get until then
  (`any_owner` below), and then the policy is asked about the owners they name (check_import_owners). Packages and the
  older importer find owners in more places, so they go by the user's own limit.
- `users.bulk_import_advanced`: zip files, FHIR/NPM packages, OCL repository exports, imports from a URL.
- `users.bulk_import_priority`: the `concurrent` queue and more than 5 threads.
Staff and superusers are never limited.
"""
import json

import requests
from pydash import get
from rest_framework import status
from rest_framework.exceptions import APIException

from core.capabilities.constants import IMPORTS_FILE_SIZE_CAPABILITY_ID
from core.capabilities.policy import get_capability_policy
from core.common.exceptions import Http400
from core.common.utils import is_zip_file
from core.users.constants import BULK_IMPORT_ADVANCED_PERMISSION, BULK_IMPORT_PRIORITY_PERMISSION

KB = 1024
ENVELOPE_SLACK_MIN_BYTES = 64 * KB  # multipart boundaries, JSON escaping; the data itself is checked exactly
DEFAULT_IMPORT_THREADS = 5
PRIORITY_QUEUES = ('concurrent', )
DOWNLOAD_CHUNK_BYTES = 64 * KB


class ImportLimitError(APIException):
    """
    403 whose body is `detail`. `detail` is set directly (as MapProjectCapacityExceeded does) so that
    `limit`/`requested` stay numbers in the JSON instead of becoming strings.
    """
    status_code = status.HTTP_403_FORBIDDEN

    def __init__(self, detail):  # pylint: disable=super-init-not-called
        self.detail = detail


def is_unrestricted(user):
    return bool(user and (user.is_staff or user.is_superuser))


def get_import_limit(user, any_owner=False):
    """KB one import may have: the user's own limit, or with `any_owner` the most they could get under any owner."""
    if any_owner:
        return user.get_highest_capability_limit(IMPORTS_FILE_SIZE_CAPABILITY_ID)
    return user.get_capability_limit(IMPORTS_FILE_SIZE_CAPABILITY_ID)


def get_max_import_bytes(user, any_owner=False):
    """Bytes one import may have; None = unlimited."""
    if not user or is_unrestricted(user):
        return None
    limit = get_import_limit(user, any_owner)
    return limit * KB if limit and limit > 0 else None


def check_import_size(user, size_bytes, any_owner=False):
    if not user or is_unrestricted(user):
        return
    limit = get_import_limit(user, any_owner)
    requested = -(-int(size_bytes or 0) // KB)  # KB, rounded up
    if limit is None or limit < 0:
        raise ImportLimitError({
            'detail': 'You do not have access to bulk import.',
            'error_code': 'imports_file_size_not_entitled', 'limit': None, 'requested': requested,
        })
    if limit and requested > limit:
        raise ImportLimitError({
            'detail': f'This import is {requested:,} KB. Your limit is {limit:,} KB per import.',
            'error_code': 'imports_file_size_limit_reached', 'limit': limit, 'requested': requested,
        })


def check_import_entitled(user, any_owner=False):
    """Raises unless the user may bulk import at all (no limit configured, or -1 = blocked)."""
    check_import_size(user, 0, any_owner)


def check_advanced_import(user, feature):
    if is_unrestricted(user) or user.has_perm(BULK_IMPORT_ADVANCED_PERMISSION):
        return
    raise ImportLimitError({
        'detail': 'Your plan can bulk import JSON, JSON lines or CSV files. Zip files, FHIR/NPM packages, '
                  'OCL repository exports and imports from a URL need more access.',
        'error_code': 'imports_advanced_not_entitled', 'feature': feature,
    })


def check_request_body_size(request, any_owner=False):
    """
    Before the body is parsed: refuse a body far over the limit. Multipart boundaries and JSON escaping make the
    body bigger than the data it carries, so this allows slack; check_import_payload checks the data exactly.
    """
    user = request.user
    check_import_entitled(user, any_owner)
    max_bytes = get_max_import_bytes(user, any_owner)
    content_length = str(request.META.get('CONTENT_LENGTH') or '')
    if not max_bytes or not content_length.isdigit():
        return
    if int(content_length) > max_bytes + max(ENVELOPE_SLACK_MIN_BYTES, max_bytes // 4):
        check_import_size(user, int(content_length), any_owner)


def check_import_payload(request, any_owner=False):
    """
    After parsing: the exact upload / inline data size, and features that need `bulk_import_advanced`. Returns that
    size, which check_import_owners needs once the lines are read; 0 for a file still to download.
    """
    user = request.user
    data = request.data
    size_bytes = 0
    if not isinstance(data, dict):
        return size_bytes
    if 'import_type' in data:
        check_advanced_import(user, 'import_type')
    if data.get('file_url'):
        check_advanced_import(user, 'file_url')
    upload = data.get('file')
    if upload is not None and not isinstance(upload, str):
        if is_zip_file(name=get(upload, 'name')):
            check_advanced_import(user, 'zip')
        size_bytes = get(upload, 'size') or 0
        check_import_size(user, size_bytes, any_owner)
    text = data.get('data')
    if text is not None:
        if not isinstance(text, str):
            text = json.dumps(text, separators=(',', ':'), ensure_ascii=False)
        size_bytes = max(size_bytes, len(text.encode('utf-8')))
        check_import_size(user, size_bytes, any_owner)
    return size_bytes


def enforce_import_request_limits(request, any_owner=False):
    check_request_body_size(request, any_owner)
    return check_import_payload(request, any_owner)


def get_import_lines(content):
    """
    The lines an importer reads `content` as. One that isn't JSON is left out: it fails the import. One nested too
    deeply to read here is refused: the import might still read it, and nothing would have said whose content it writes.
    """
    if isinstance(content, str):
        content = content.splitlines()
    for line in content if isinstance(content, list) else []:
        if isinstance(line, str):
            try:
                line = json.loads(line)
            except ValueError:
                continue
            except RecursionError as ex:
                raise Http400('A line is nested too deeply.') from ex
        if isinstance(line, dict):
            yield line


def get_import_line_org(line):
    """
    The mnemonic of the organization whose repository `line` writes to, as its importer finds that repository
    (BaseResourceImporter.get_owner_type_filter, ReferenceImporter.get_queryset). None for a user's.
    """
    if str(line.get('type')).lower() == 'reference' and not line.get('collection'):
        path = str(line.get('collection_url')).split('/')
        return path[2] if path[:2] == ['', 'orgs'] and len(path) > 2 else None
    owner = line.get('owner')
    return None if owner is None or str(line.get('owner_type')).lower() == 'user' else str(owner)


def get_import_owners(user, content):
    """
    Whose content an import writes: each of `user`'s organizations its lines name, and `user` for any other line, be it
    their own content, a line they may not import or the content of an organization the import itself creates. An
    Organization line writes no content: it creates an organization, or deletes one, which no file size changes.
    """
    organizations = {organization.mnemonic: organization for organization in user.organizations.all()}
    if not organizations:
        return [user]
    owners = {}
    for line in get_import_lines(content):
        if str(line.get('type')).lower() != 'organization':
            owners[organizations.get(get_import_line_org(line), user)] = True
    return list(owners) or [user]


def check_import_owners(user, size_bytes, content):
    """Once an import's content is read: whether the policy refuses it for the owners whose content its lines write."""
    if not user or is_unrestricted(user):
        return
    refusal = get_capability_policy().get_import_refusal(
        user, size_bytes, lambda: get_import_owners(user, content))
    if refusal:
        raise ImportLimitError(refusal)


def has_import_priority(user):
    return is_unrestricted(user) or user.has_perm(BULK_IMPORT_PRIORITY_PERMISSION)


def sanitize_import_queue(user, import_queue):
    if import_queue in PRIORITY_QUEUES and not has_import_priority(user):
        return None
    return import_queue


def sanitize_import_threads(user, threads):
    try:
        threads = int(threads or DEFAULT_IMPORT_THREADS)
    except (TypeError, ValueError):
        threads = DEFAULT_IMPORT_THREADS
    if has_import_priority(user):
        return threads
    return max(1, min(threads, DEFAULT_IMPORT_THREADS))


def download_import_file(url, user=None, timeout=30, any_owner=False):
    """
    Streams `url`, refusing as soon as it passes the user's import size limit (get_import_limit).
    Returns (response, content bytes); content is None when the response isn't OK.
    """
    if user is not None:
        check_import_entitled(user, any_owner)
    headers = {'User-Agent': 'OCL'}  # user-agent required by mod_security on some servers
    response = requests.get(url, headers=headers, stream=True, timeout=timeout)
    if not response.ok:
        return response, None
    max_bytes = get_max_import_bytes(user, any_owner)
    declared = str(response.headers.get('Content-Length') or '')
    if max_bytes and declared.isdigit() and int(declared) > max_bytes:
        response.close()
        check_import_size(user, int(declared), any_owner)
    chunks, total = [], 0
    for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
        total += len(chunk)
        if max_bytes and total > max_bytes:
            response.close()
            check_import_size(user, total, any_owner)
        chunks.append(chunk)
    return response, b''.join(chunks)
