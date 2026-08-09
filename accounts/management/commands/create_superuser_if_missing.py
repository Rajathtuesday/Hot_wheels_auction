# accounts/management/commands/create_superuser_if_missing.py
import os

from django.core.management.base import BaseCommand
from django.utils import timezone

from ...models import User


class Command(BaseCommand):
    """Bootstraps one admin account from env vars, for hosts (Render's free
    tier included) that give no shell/SSH/one-off-job access to run the
    normal interactive `createsuperuser` command.

    Deliberately doesn't use User.objects.create_superuser() -- Django's
    default UserManager._create_user() hardcodes the literal `username`
    field regardless of USERNAME_FIELD, but this app's USERNAME_FIELD is
    `phone` (see accounts.models.User), so that helper would silently create
    an account that can't actually log in. Building the user directly here
    sidesteps that mismatch.

    Safe to wire into the build command permanently and run on every
    deploy: a no-op once an account for DJANGO_SUPERUSER_PHONE already
    exists. Skips entirely (not an error) if the env vars aren't set at
    all, so leaving them unset locally/in CI does nothing.
    """
    help = "Creates one superuser from DJANGO_SUPERUSER_PHONE/DJANGO_SUPERUSER_PASSWORD env vars, if it doesn't already exist."

    def handle(self, *args, **options):
        phone = os.environ.get("DJANGO_SUPERUSER_PHONE")
        password = os.environ.get("DJANGO_SUPERUSER_PASSWORD")
        username = os.environ.get("DJANGO_SUPERUSER_USERNAME") or None

        if not (phone and password):
            self.stdout.write("DJANGO_SUPERUSER_PHONE/DJANGO_SUPERUSER_PASSWORD not set, skipping.")
            return

        if User.objects.filter(phone=phone).exists():
            self.stdout.write(f"A user for {phone} already exists, skipping.")
            return

        user = User(
            phone=phone,
            username=username,
            is_staff=True,
            is_superuser=True,
            is_active=True,
            phone_verified_at=timezone.now(),
        )
        user.set_password(password)
        user.save()
        self.stdout.write(self.style.SUCCESS(f"Created superuser for {phone}."))
