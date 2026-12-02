import os

from django.core.wsgi import get_wsgi_application
from django.urls import get_resolver

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
application = get_wsgi_application()
# Import URL handlers (including the search stack) before accepting traffic.
# Django otherwise imports them lazily on the first visitor's request.
tuple(get_resolver().url_patterns)
