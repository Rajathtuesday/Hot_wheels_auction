# listings/services/listing_service.py
"""
Orchestration for creating a listing -- the same views.py/services.py split
used everywhere else in this project (accounts.services.otp_service,
bidding.services.bid_service, moderation.services.report_service): views
handle HTTP concerns only (parsing the request, rendering a response),
services touch models and hold the actual business rules.
"""
from datetime import timedelta

from django.conf import settings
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


class ListingRevocationError(Exception):
    """Raised when revoke_listing() is asked to revoke a listing that
    isn't actually "live" -- e.g. it's still pending_approval (use
    reject_listing for that), already closed, or already cancelled."""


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


def revoke_listing(*, listing, admin_user, reason="") -> Listing:
    """Pull down a listing that's already LIVE -- the safety valve
    reject_listing() can't provide, since that only ever acts on a still-
    pending listing. This exists specifically because trusted-seller
    auto-approval (_seller_is_trusted) means some listings go live having
    never been looked at by a human at all; this is what an admin uses
    once one of those turns out to be a problem, or once any live listing
    (auto-approved or not) needs to come down for any other reason.

    Called from listings/views.py::revoke_listing_view, a staff-only
    button on the listing detail page itself (not the review queue --
    there's nothing left to review, it's already live).

    Any existing bids are left exactly as they are, not deleted -- they
    stay part of the historical record like every other cancelled listing.
    Deliberately does NOT notify bidders (no notification system exists
    in this project yet) -- worth building before this matters at scale,
    since someone who bid in good faith has no way to learn the listing
    they bid on is gone except by checking back.
    """
    if listing.status != "live":
        raise ListingRevocationError(
            f"Only a live listing can be revoked (this one is {listing.get_status_display()})."
        )
    listing.status = "cancelled"
    listing.rejection_reason = reason
    listing.revoked_at = timezone.now()
    listing.approved_by = admin_user
    listing.save(update_fields=["status", "rejection_reason", "revoked_at", "approved_by"])
    return listing


def close_listing_if_due(*, listing_id: int) -> str | None:
    """Close one listing if it's still "live" and its closing_time has
    passed -- determines the winner (or lack of one) exactly like
    listings/management/commands/close_expired_listings.py's bulk version
    (see close_all_due_listings below, which this now backs).

    The reason this exists as its own single-listing function, callable
    from listings/views.py on every page that shows a listing: status only
    used to flip from "live" to closed when that management command ran,
    which depends on a cron actually being configured and running. A
    listing sitting past its closing_time with nothing having run that
    job yet would show as "Live" indefinitely -- exactly the bug this
    closes. Called lazily wherever a listing is actually being looked at,
    so the page is correct regardless of whether the scheduled job has
    caught up yet.

    Uses the SAME select_for_update() lock as bidding.services.bid_service
    and the bulk command -- a concurrent bid could be mid-flight extending
    closing_time (anti-snipe) between an unlocked read and this call, and
    only the lock+recheck here closes that race.

    Returns "closed_sold", "closed_unsold", or None if nothing changed
    (already closed, still genuinely live, or a concurrent bid extended
    it since the caller's own unlocked read).
    """
    with transaction.atomic():
        listing = Listing.objects.select_for_update().get(id=listing_id)

        if listing.status != "live" or listing.closing_time > timezone.now():
            return None

        # The winner is simply the highest bid. Ties on amount can't
        # actually happen in normal operation -- bid_service.place_bid()
        # requires every new bid to clear the previous high by at least
        # min_increment (itself now enforced positive, see
        # Listing.min_increment's validator), so two bids can never
        # legitimately land on the exact same amount. The "created_at"
        # secondary sort exists anyway as a defensive, explicit tiebreaker
        # (earliest bid wins) rather than leaving a tie's order undefined
        # / database-dependent if that invariant were ever weakened.
        #
        # select_related("bidder") -- listing.winner = winning_bid.bidder
        # below reads that FK; without this it's one more query on top of
        # the lock this function already can't avoid.
        winning_bid = listing.bids.select_related("bidder").order_by("-amount", "created_at").first()
        if winning_bid is None:
            listing.status = "closed_unsold"
            listing.save(update_fields=["status"])
            return "closed_unsold"

        listing.status = "closed_sold"
        listing.winner = winning_bid.bidder
        listing.winning_bid_amount = winning_bid.amount
        # Whether contact releases right here or waits depends entirely on
        # settings.PAYMENT_MODE, decided below, outside the lock -- see
        # that branch's own comment for why.
        listing.save(update_fields=["status", "winner", "winning_bid_amount"])

    # Outside the transaction/lock above -- both branches here either make
    # an external Razorpay API call or just write one more field, but
    # neither should run while holding the Listing row lock, same
    # reasoning as every other network call in this codebase (Turnstile,
    # bid_service's anomaly flagging).
    if settings.PAYMENT_MODE == "escrow":
        # contact_released_at stays unset here -- revealing contact the
        # instant a listing closes would let buyer and seller settle
        # directly and skip payment entirely. It's set once
        # payments.services.payment_service.confirm_payment() sees the
        # money actually land in escrow.
        from payments.services.payment_service import start_payment_for_listing
        start_payment_for_listing(listing)
    else:
        # direct_upi (the default): no escrow, no Razorpay involved at
        # all -- the buyer pays the seller's UPI ID directly, off-platform,
        # so there's no "money landed" event to wait for. Contact releases
        # immediately, same as this project's original MVP behavior before
        # Phase 2 existed. See settings.PAYMENT_MODE's own comment for why
        # this is the default: escrow is built and tested, but blocked on
        # Razorpay Route approval, an external dependency with no ETA --
        # this is what lets real testing continue without waiting on it.
        listing.contact_released_at = timezone.now()
        listing.save(update_fields=["contact_released_at"])

    # Announce the win to both sides -- independent of PAYMENT_MODE, since
    # "you won" is true regardless of how payment ends up happening. Also
    # outside the lock, same reasoning as the branch above: a WhatsApp API
    # call must never run while holding the Listing row lock. A failed
    # send (no WhatsApp credentials configured yet, network error, ...)
    # only logs -- it must never stop the close itself from completing,
    # the win is already recorded regardless of whether anyone got told.
    from core.services.whatsapp_client import send_sale_notification, send_win_notification
    amount = str(listing.winning_bid_amount)
    send_win_notification(winning_bid.bidder.phone, listing_title=listing.title, amount=amount)
    send_sale_notification(listing.seller.phone, listing_title=listing.title, amount=amount)
    return "closed_sold"


# Cap for the lazy, per-request call from listing_list_view specifically
# (see close_all_due_listings' `limit` parameter) -- the management
# command still processes an unbounded backlog (it SHOULD catch up fully,
# it's not serving a request). Without a cap here, an hour of the cron
# being down during a busy period would mean the next unlucky homepage
# visitor serially closes every backlogged listing (one transaction.atomic()
# each) before their own page renders. 20 is generous for MVP traffic --
# tune down if that visitor's page load is ever noticeably slow.
LAZY_CLOSE_BATCH_LIMIT = 20


def close_all_due_listings(*, limit: int | None = None) -> tuple[int, int]:
    """Bulk version of close_listing_if_due() -- closes every "live"
    listing whose closing_time has passed, oldest closing_time first.
    Called from listings/management/commands/close_expired_listings.py
    (meant to run every minute via cron once deployed, `limit=None` --
    process the whole backlog, it's a scheduled job, not a request) AND
    from listings/views.py::listing_list_view (`limit=LAZY_CLOSE_BATCH_LIMIT`
    -- so the homepage self-heals even when that cron isn't actually
    running, e.g. a fresh local dev setup, without a large backlog making
    one visitor's page load pay for closing all of it at once). Cheap when
    there's nothing to close: one indexed query, no atomic block ever opened.

    Returns (closed_sold_count, closed_unsold_count).
    """
    due_ids = Listing.objects.filter(
        status="live", closing_time__lte=timezone.now()
    ).order_by("closing_time").values_list("id", flat=True)
    if limit is not None:
        due_ids = due_ids[:limit]

    closed_sold = closed_unsold = 0
    for listing_id in list(due_ids):
        outcome = close_listing_if_due(listing_id=listing_id)
        if outcome == "closed_sold":
            closed_sold += 1
        elif outcome == "closed_unsold":
            closed_unsold += 1
    return closed_sold, closed_unsold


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
