ORG_OBJECT_TYPE = 'Organization'

DELETE_SUCCESS = 'Successfully deleted Organization.'
DELETE_FAILURE = 'Could not delete Organization.'
DELETE_ACCEPTED = 'Successfully accepted deleted Organization.'
NO_MEMBERS = 'noMembers'
CANNOT_REMOVE_ONLY_MEMBER = 'Cannot remove the only member of an organization.'
CANNOT_REMOVE_LAST_ADMIN = 'Cannot remove or demote the last admin of an organization.'

INVALID_ROLE = 'Must be admin or member.'

# the image types a banner can be: each one's file extension, and how its content starts
BANNER_TYPES = {
    'data:image/png': ('png', b'\x89PNG\r\n\x1a\n'),
    'data:image/jpeg': ('jpg', b'\xff\xd8\xff'),
    'data:image/gif': ('gif', b'GIF8'),
}
BANNER_FILE_NAME_REGEX = r'[0-9a-f]{32}\.(png|jpg|gif)'
BANNER_MAX_SIZE_MB = 2
BANNER_INVALID = 'A valid PNG, JPEG or GIF image as base64 data is required.'
BANNER_TOO_LARGE = f'The image is too large. The limit is {BANNER_MAX_SIZE_MB} MB.'
