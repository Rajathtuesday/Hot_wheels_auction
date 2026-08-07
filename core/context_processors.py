# core/context_processors.py
from django.conf import settings


def turnstile(request):
    """Makes the PUBLIC Turnstile site key available in every template
    without each view needing to pass it explicitly. Only the site key --
    the secret key never leaves settings.py/the server side."""
    return {"TURNSTILE_SITE_KEY": settings.TURNSTILE_SITE_KEY}


def pending_review_count(request):
    """Feeds the "Review listings (N)" nav badge in templates/base.html.
    Returns 0 immediately for anonymous/non-staff visitors, without
    touching the database -- this runs on EVERY page load for EVERY
    visitor, so the one extra query it does cost must never fall on a
    regular member, only on staff who'll actually see the badge."""
    if not getattr(request.user, "is_staff", False):
        return {"pending_review_count": 0}
    from listings.models import Listing
    return {"pending_review_count": Listing.objects.filter(status="pending_approval").count()}
