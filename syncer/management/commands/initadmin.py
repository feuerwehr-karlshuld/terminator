"""Management command to provision the superuser automatically from environment variables."""
import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Create or update superuser from ADMIN_USERNAME and ADMIN_PASSWORD environment variables."

    def handle(self, *args, **options) -> None:
        username = os.environ.get("ADMIN_USERNAME", "").strip()
        password = os.environ.get("ADMIN_PASSWORD", "")
        
        if not username or not password:
            self.stdout.write("ADMIN_USERNAME or ADMIN_PASSWORD not set. Skipping automatic admin provisioning.")
            return

        User = get_user_model()
        user, created = User.objects.get_or_create(username=username)
        user.set_password(password)
        user.is_staff = True
        user.is_superuser = True
        user.save()

        if created:
            self.stdout.write(self.style.SUCCESS(f"Created superuser '{username}'."))
        else:
            self.stdout.write(self.style.SUCCESS(f"Updated password for existing superuser '{username}'."))
