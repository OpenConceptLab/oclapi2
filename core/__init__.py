# This will make sure the app is always imported when
# Django starts so that shared_task will use this app.
from .celery import app as celery_app

__all__ = ('celery_app',)

API_VERSION = '2.3.279'
API_BUILD = 'dev'
# When this build was made: set_build_version.sh stamps it as the image is built (None in a checkout)
API_BUILD_DATE = None
VERSION = API_VERSION + '-' + API_BUILD
__version__ = VERSION
