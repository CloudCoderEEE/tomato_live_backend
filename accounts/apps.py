from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "accounts"

    def ready(self) -> None:
        import logging
        import os

        if not os.environ.get("JWT_SECRET") and not os.environ.get("DJANGO_SECRET_KEY"):
            logging.getLogger(__name__).warning(
                "JWT_SECRET is not set: tokens are signed with a random per-process key and "
                "stop working on every restart. Set JWT_SECRET in production."
            )
