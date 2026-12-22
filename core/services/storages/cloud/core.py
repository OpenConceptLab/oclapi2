class CloudStorageServiceInterface:
    """
    Interface for storage services
    """

    def __init__(self):
        pass

    def upload(self, key, file_content, headers=None, metadata=None):
        """
        Uploads file handle to key given key
        """

    def upload_file(self, key, file_path=None, headers=None, binary=False, metadata=None):  # pylint: disable=too-many-arguments
        """
        Uploads binary file object to key given file_path
        """

    def upload_base64(self, doc_base64, file_name, append_extension=True, public_read=False, headers=None):  # pylint: disable=too-many-arguments
        """
        Uploads base64 file content to file_name
        """

    def url_for(self, file_path, filename=None):
        """
        Returns signed url for file_path; filename, if given, is the download name the response carries
        """

    def public_url_for(self, file_path):
        """
        Returns public (or unsigned) url for file_path
        """

    def exists(self, key):
        """
        Checks if key (object) exists
        """

    def last_modified(self, key):
        """
        When the object at key was last written, or None if it can't be read
        """

    def has_path(self, prefix='/', delimiter='/', key_pattern=None):
        """
        Checks if path exists
        """

    def get_last_key_from_path(self, prefix='/', delimiter='/', key_pattern=None):
        """
        Returns last key from path
        """

    def delete_objects(self, path, key_pattern=None):
        """
        Deletes all objects in path
        """

    def get_keys(self, prefix, key_pattern=None):
        """
        Returns the keys under prefix that match key_pattern
        """
        raise NotImplementedError

    def copy(self, source_key, target_key):
        """
        Copies an object to another key
        """
        raise NotImplementedError

    def remove(self, key):
        """
        Removes object
        """
