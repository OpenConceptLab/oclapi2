from rest_framework import status
from rest_framework.exceptions import APIException

from core.capabilities.constants import ORG_BANNER_FILE_SIZE_CAPABILITY_ID

KB = 1024


class BannerLimitError(APIException):
    status_code = status.HTTP_403_FORBIDDEN

    def __init__(self, detail):  # pylint: disable=super-init-not-called
        self.detail = detail


def check_banner_size(user, size_bytes, owner=None):
    limit = user.get_capability_limit(ORG_BANNER_FILE_SIZE_CAPABILITY_ID, owner=owner)
    requested = -(-int(size_bytes or 0) // KB)
    if limit is None or limit < 0:
        raise BannerLimitError({
            'detail': 'You do not have access to upload an org banner.',
            'error_code': 'orgs_banner_file_size_not_entitled', 'limit': None, 'requested': requested,
        })
    if limit and requested > limit:
        raise BannerLimitError({
            'detail': f'This banner image is {requested:,} KB. The limit is {limit:,} KB.',
            'error_code': 'orgs_banner_file_size_limit_reached', 'limit': limit, 'requested': requested,
        })
