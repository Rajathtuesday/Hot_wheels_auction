# core/context_processors.py
from django.conf import settings


def turnstile(request):
    """Makes the PUBLIC Turnstile site key available in every template
    without each view needing to pass it explicitly. Only the site key --
    the secret key never leaves settings.py/the server side."""
    return {"TURNSTILE_SITE_KEY": settings.TURNSTILE_SITE_KEY}
