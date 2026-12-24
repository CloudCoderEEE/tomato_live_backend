import os

from django.core.management.base import BaseCommand

from accounts.models import User, UserRole


class Command(BaseCommand):
    help = "Create the first admin from ADMIN_EMAIL / ADMIN_PASSWORD. Safe to run on every boot."

    def handle(self, *args, **options) -> None:
        email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
        password = os.environ.get("ADMIN_PASSWORD", "")
        if not email or not password:
            self.stdout.write("ensure_admin: ADMIN_EMAIL / ADMIN_PASSWORD not set, skipping")
            return
        existing = User.objects.filter(email=email).first()
        if existing is None:
            User.objects.create_superuser(email=email, password=password)
            self.stdout.write("ensure_admin: admin created")
        elif existing.role != UserRole.ADMIN:
            # Never promote: anyone could have signed up with this address first
            self.stderr.write("ensure_admin: ADMIN_EMAIL belongs to a non-admin account, skipping")
