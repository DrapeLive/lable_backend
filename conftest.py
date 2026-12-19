import os
import sys

os.environ['DJANGO_SETTINGS_MODULE'] = 'config.test_settings_sqlite'

import django
from django.conf import settings

# Remove daphne and channels before setup
settings.INSTALLED_APPS = [a for a in settings.INSTALLED_APPS if a not in ('daphne', 'channels')]

django.setup()