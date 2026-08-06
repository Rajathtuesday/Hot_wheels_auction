# listings/services/listing_service.py
"""
Orchestration for creating a listing -- the same views.py/services.py split
used everywhere else in this project (accounts.services.otp_service,
bidding.services.bid_service, moderation.services.report_service): views
handle HTTP concerns only (parsing the request, rendering a response),
services touch models and hold the actual business rules.
"""
from django.utils import timezone

from ..models import Listing, ListingPhoto


class ListingSubmissionError(Exception):
    """Raised when a listing fails a business rule the form itself can't
    check: closing time must be in the future, and the seller must not be
    suspended (see accounts.models.MemberStanding.suspend -- an admin
    suspension needs to actually stop new listings, or it's meaningless)."""


def submit_listing(*, seller, form, photos) -> Listing:
    """Create a new listing from a member's submission.

    `form` must already be validated (form.is_valid() already called and
    returned True) -- this function adds the checks a plain ModelForm can't
    express declaratively: closing_time has to be in the future, and the
    seller's account must not be suspended. Always saves as
    "pending_approval", never "live" -- a member-submitted listing only
    reaches admin.py's separate approve_listings action, this function is
    not the path that makes anything visible to bidders.

    `photos` is an iterable of uploaded file objects (e.g.
    request.FILES.getlist("photos")); each becomes its own ListingPhoto row,
    in the order given.
    """
    if getattr(seller, "standing", None) and seller.standing.is_suspended:
        raise ListingSubmissionError("Your account is suspended and cannot list items.")

    if form.cleaned_data["closing_time"] <= timezone.now():
        raise ListingSubmissionError("Closing time must be in the future.")

    listing = form.save(commit=False)
    listing.seller = seller
    listing.status = "pending_approval"
    listing.save()

    for i, image in enumerate(photos):
        ListingPhoto.objects.create(listing=listing, image=image, sort_order=i)

    return listing
