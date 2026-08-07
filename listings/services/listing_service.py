# listings/services/listing_service.py
"""
Orchestration for creating a listing -- the same views.py/services.py split
used everywhere else in this project (accounts.services.otp_service,
bidding.services.bid_service, moderation.services.report_service): views
handle HTTP concerns only (parsing the request, rendering a response),
services touch models and hold the actual business rules.
"""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from ..models import Listing, ListingPhoto
from .photo_service import InvalidPhotoError, process_uploaded_photo


class ListingSubmissionError(Exception):
    """Raised when a listing fails a business rule the form itself can't
    check: closing time must be at least MIN_LISTING_DURATION in the
    future, the seller must not be suspended (see
    accounts.models.MemberStanding.suspend -- an admin suspension needs to
    actually stop new listings, or it's meaningless), the seller must have
    finished registration, at least one photo must be attached (a listing
    without a photo of the actual car isn't useful to bidders), and every
    photo must pass photo_service.process_uploaded_photo (a genuine,
    decodable image within the size/dimension caps)."""


class ListingWithdrawalError(Exception):
    """Raised when a seller can't withdraw a listing themselves -- see
    Listing.can_be_withdrawn for the exact rule (within an hour of
    posting, and only before anyone has bid on it)."""


# A seller auto-approves once they clear this many prior listings that
# already made it past review -- tune freely, an admin can still manually
# approve/reject any single listing regardless of this. 3 is a low enough
# bar that a genuine repeat seller stops waiting on a human quickly, but
# high enough that a brand-new or one-off account always gets a first look.
AUTO_APPROVE_MIN_CLEAN_LISTINGS = 3

# Nobody can meaningfully run an auction shorter than this -- gives bidders
# a real window to notice and react, and matches the anti-snipe extension
# (2 minutes) actually mattering relative to the auction's own length.
MIN_LISTING_DURATION = timedelta(hours=3)


def _seller_is_trusted(seller) -> bool:
    """True once a seller has a clean track record worth skipping manual
    review for: not suspended, zero warnings, and at least
    AUTO_APPROVE_MIN_CLEAN_LISTINGS prior listings that already reached
    "live" (or a status only reachable by first going live -- closed_sold/
    closed_unsold). An open, unresolved moderation.Report does NOT count
    against this by itself -- only a resolved warn/suspend action does,
    since that's the only thing that actually mutates MemberStanding.
    Computed live on every call, not cached, for the same reason
    accounts.models.User.has_complete_profile is a property and not a
    stored flag: it can never quietly drift out of sync with reality."""
    standing = getattr(seller, "standing", None)
    if standing is None or standing.is_suspended or standing.warning_count > 0:
        return False
    approved_count = Listing.objects.filter(
        seller=seller, status__in=["live", "closed_sold", "closed_unsold"]
    ).count()
    return approved_count >= AUTO_APPROVE_MIN_CLEAN_LISTINGS


def submit_listing(*, seller, form, photos) -> Listing:
    """Create a new listing from a member's submission.

    `form` must already be validated (form.is_valid() already called and
    returned True) -- this function adds the checks a plain ModelForm can't
    express declaratively: closing_time has to be in the future, the
    seller's account must not be suspended, the seller must have completed
    their profile (accounts.models.User.has_complete_profile -- same
    defense-in-depth reasoning as bidding.services.bid_service.ProfileIncomplete,
    covering a direct call that skipped core.middleware.ProfileCompletionMiddleware),
    and at least one photo must be provided.

    Saves as "live" immediately, with approved_at set and approved_by left
    null, if _seller_is_trusted() -- otherwise "pending_approval", waiting
    on approve_listing()/reject_listing() (called from the staff-only
    review page, listings/views.py::pending_listings_view) or admin.py's
    bulk approve_listings action.

    `photos` is an iterable of uploaded file objects (e.g.
    request.FILES.getlist("photos")); each becomes its own ListingPhoto row,
    in the order given.
    """
    if getattr(seller, "standing", None) and seller.standing.is_suspended:
        raise ListingSubmissionError("Your account is suspended and cannot list items.")

    if not seller.has_complete_profile:
        raise ListingSubmissionError("Please finish setting up your profile before listing an item.")

    if form.cleaned_data["closing_time"] < timezone.now() + MIN_LISTING_DURATION:
        # total_seconds(), not .seconds -- .seconds silently drops whole
        # days if MIN_LISTING_DURATION is ever tuned past 24h.
        hours = int(MIN_LISTING_DURATION.total_seconds() // 3600)
        raise ListingSubmissionError(f"Closing time must be at least {hours} hours from now.")

    if not photos:
        raise ListingSubmissionError("Add at least one photo of the item.")

    # Every photo is validated, sanitized, and compressed BEFORE any
    # database write happens below -- a listing (or an earlier photo in
    # the same batch) must never end up committed while a later photo in
    # that same submission turns out to be invalid, which would leave a
    # half-saved, unrecoverable listing behind for the seller.
    try:
        processed_photos = [process_uploaded_photo(photo) for photo in photos]
    except InvalidPhotoError as e:
        raise ListingSubmissionError(str(e))

    with transaction.atomic():
        listing = form.save(commit=False)
        listing.seller = seller
        if _seller_is_trusted(seller):
            listing.status = "live"
            listing.approved_at = timezone.now()
        else:
            listing.status = "pending_approval"
        listing.save()

        for i, image in enumerate(processed_photos):
            ListingPhoto.objects.create(listing=listing, image=image, sort_order=i)

    return listing


def approve_listing(*, listing, admin_user) -> Listing:
    """Manually approve one pending listing from the staff review page
    (listings/views.py::approve_listing_view). For bulk approval from
    Django admin instead, see admin.py's approve_listings action -- that
    path stays a plain queryset .update() for speed on a multi-select,
    this one exists for the single-listing UI that also needs a matching
    reject path (see reject_listing below), which a bulk action doesn't."""
    listing.status = "live"
    listing.approved_by = admin_user
    listing.approved_at = timezone.now()
    listing.save(update_fields=["status", "approved_by", "approved_at"])
    return listing


def reject_listing(*, listing, admin_user, reason="") -> Listing:
    """Decline one pending listing. Moves it to "cancelled" (an existing
    status that nothing previously ever set) and records why, so the
    seller sees a reason on my_listings.html instead of their listing
    just silently never appearing."""
    listing.status = "cancelled"
    listing.rejection_reason = reason
    listing.approved_by = admin_user
    listing.approved_at = timezone.now()
    listing.save(update_fields=["status", "rejection_reason", "approved_by", "approved_at"])
    return listing


def withdraw_listing(*, listing, seller) -> Listing:
    """Let a seller pull their own listing, called from
    listings/views.py::withdraw_listing_view (a button on my_listings.html).

    Two checks, both required: `seller` must actually own `listing` (an
    authorization check, kept here too as defense-in-depth even though the
    view already scopes its lookup to the logged-in user's own listings --
    same reasoning as every other cross-cutting rule in this file), and
    Listing.can_be_withdrawn must be True (within WITHDRAWAL_WINDOW of
    posting, zero bids so far). Reuses the "cancelled" status reject_listing()
    also uses -- withdrawn_at (not rejection_reason) is what the template
    checks to tell "you withdrew this" apart from "an admin rejected this".
    """
    if listing.seller_id != seller.id:
        raise ListingWithdrawalError("You can only withdraw your own listings.")

    if not listing.can_be_withdrawn:
        raise ListingWithdrawalError(
            "This listing can no longer be withdrawn -- it either already has a bid, "
            "it's been more than an hour since you posted it, or it isn't live/pending anymore."
        )

    listing.status = "cancelled"
    listing.withdrawn_at = timezone.now()
    listing.save(update_fields=["status", "withdrawn_at"])
    return listing
