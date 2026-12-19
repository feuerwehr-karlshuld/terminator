from io import StringIO

from django.core.management import call_command
from django.test import TestCase


class MigrationConsistencyTests(TestCase):
    def test_no_missing_migrations(self):
        """Ensure all model changes have corresponding committed migration files."""
        out = StringIO()
        call_command("makemigrations", check=True, dry_run=True, stdout=out)
