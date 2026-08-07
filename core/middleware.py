# core/middleware.py
from django.conf import settings
from django.shortcuts import redirect
from django.urls import reverse


# Any path under these prefixes is never gated by ProfileCompletionMiddleware.
# /admin/ has its own staff-only auth and its own forms -- gating it here
# would risk locking an admin out over fields they have no reason to fill.
# /accounts/ has to stay open or the redirect target itself (and login/logout)
# would loop. /api/ is the DRF bid endpoint -- it must return JSON, never an
# HTML redirect, so it's enforced instead inside bid_service.place_bid()
# (see BidRejected/ProfileIncomplete there). Static/media are just files.
EXEMPT_PREFIXES = ("/admin/", "/accounts/", "/api/", settings.STATIC_URL, settings.MEDIA_URL)


class ProfileCompletionMiddleware:
    """Forces any logged-in member who hasn't finished accounts:complete_profile
    to go do that before using the rest of the site. Registered in
    settings.MIDDLEWARE after AuthenticationMiddleware (needs request.user)
    -- this is the single, central gate for the human-browsing UX; the two
    write-path services (bid_service.place_bid, listing_service.submit_listing)
    enforce the identical rule independently, the same defense-in-depth
    pattern already used there for MemberStanding.is_suspended, so a direct
    API call or a stale session can't bypass this by skipping these pages.

    Staff users (is_staff) are exempt regardless of path, not just under
    /admin/ -- an operator using the front-end review queue
    (listings:pending_review) is doing their job, not participating as a
    buyer/seller, and shouldn't be forced to supply a shipping address to
    do it. This is what caught it: PendingListingsViewTests logged in a
    staff user with no profile filled in and got redirected away from the
    review page entirely."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if (
            user is not None
            and user.is_authenticated
            and not user.is_staff
            and not user.has_complete_profile
            and not request.path.startswith(EXEMPT_PREFIXES)
        ):
            return redirect(f"{reverse('accounts:complete_profile')}?next={request.get_full_path()}")
        return self.get_response(request)
