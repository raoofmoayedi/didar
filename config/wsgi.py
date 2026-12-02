import os

from django.core.wsgi import get_wsgi_application
from django.urls import get_resolver

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
application = get_wsgi_application()
# Import URL handlers (including the search stack) before accepting traffic.
# Django otherwise imports them lazily on the first visitor's request.
tuple(get_resolver().url_patterns)
# Prepare the anonymous HTML independently of the first real browser.
from web.browse_cache import start_public_home_prewarm  # noqa: E402

start_public_home_prewarm()
