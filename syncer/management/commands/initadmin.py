"""Management command to provision the superuser automatically from environment variables."""
import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandParser


class Command(BaseCommand):
    help = "Create or update superuser from ADMIN_USERNAME and ADMIN_PASSWORD environment variables."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--create-only",
            action="store_true",
            help="Only create the superuser if no superuser exists yet; do not overwrite existing passwords.",
        )

    def handle(self, *args, **options) -> None:
        User = get_user_model()
        if options.get("create_only") and User.objects.filter(is_superuser=True).exists():
            self.stdout.write("Superuser already exists. Skipping initadmin (--create-only).")
            return

        username = os.environ.get("ADMIN_USERNAME", "").strip()
        password = os.environ.get("ADMIN_PASSWORD", "")

        if not username or not password:
            self.stdout.write("ADMIN_USERNAME or ADMIN_PASSWORD not set. Skipping automatic admin provisioning.")
            return

        user, created = User.objects.get_or_create(username=username)
        user.set_password(password)
        user.is_staff = True
        user.is_superuser = True
        user.save()

        if created:
            self.stdout.write(self.style.SUCCESS(f"Created superuser '{username}'."))
        else:
            self.stdout.write(self.style.SUCCESS(f"Updated password for existing superuser '{username}'."))
