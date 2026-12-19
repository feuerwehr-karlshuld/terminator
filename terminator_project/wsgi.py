"""WSGI config for terminator."""
import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "terminator_project.settings")

application = get_wsgi_application()
