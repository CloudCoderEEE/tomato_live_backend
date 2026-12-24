import os

from django.core.management.base import BaseCommand
from django.db import transaction

from accounts.models import RestaurantProfile, RiderProfile, User, UserRole

# Published in the README on purpose: these are throwaway logins for reviewers
DEMO_PASSWORD = "tomato-demo-2026"
DEMO_DOMAIN = "tomato-live.example"
DEMO_LAT, DEMO_LNG = 12.9716, 77.5946


class Command(BaseCommand):
    help = (
        "Create one demo login per role while ENABLE_EVAL_HOOKS=true, and disable them "
        "otherwise. Safe to run on every boot."
    )

    def handle(self, *args, **options) -> None:
        demo = User.objects.filter(email__endswith=f"@{DEMO_DOMAIN}")
        if os.environ.get("ENABLE_EVAL_HOOKS") != "true":
            count = demo.filter(is_active=True).update(is_active=False)
            self.stdout.write(f"ensure_demo_accounts: eval hooks are off, disabled {count}")
            return

        for role in UserRole.values:
            email = f"{role}@{DEMO_DOMAIN}"
            existing = User.objects.filter(email=email).first()
            if existing is not None:
                # Never change the role: anyone could have signed up with this address
                if existing.role == role and not existing.is_active:
                    User.objects.filter(id=existing.id).update(is_active=True)
                continue
            with transaction.atomic():
                user = User.objects.create_user(
                    email=email, password=DEMO_PASSWORD, name=f"Demo {role.title()}", role=role
                )
                if role == UserRole.RESTAURANT:
                    RestaurantProfile.objects.create(
                        user=user, name="Demo Kitchen", lat=DEMO_LAT, lng=DEMO_LNG
                    )
                elif role == UserRole.RIDER:
                    RiderProfile.objects.create(user=user, name=user.name, capacity=2)
            self.stdout.write(f"ensure_demo_accounts: created {email}")
