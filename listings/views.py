# listings/views.py
import logging

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django_ratelimit.decorators import ratelimit

from core.utils import get_client_ip
from .forms import ListingForm
from .models import Listing
from .services.listing_service import (
    ListingSubmissionError,
    ListingWithdrawalError,
    approve_listing,
    reject_listing,
    submit_listing,
    withdraw_listing,
)
from .services.presence_service import record_and_count_viewers

# See accounts/views.py's identical logger for why: a rejection that only
# shows up as a re-rendered form field is invisible to anyone reading server
# logs -- this makes "why was my listing rejected" visible in the console.
logger = logging.getLogger("hotwheels_auction.listings")


def _viewer_key(request):
    """Identifies "this browser" for presence_service.record_and_count_viewers
    -- the logged-in user's id when there is one (distinguishes two members
    on the same wifi), otherwise the raw IP. See presence_service's module
    docstring for why this is an approximation, not an exact count."""
    if request.user.is_authenticated:
        return f"user:{request.user.id}"
    return f"ip:{get_client_ip(request)}"


def listing_list_view(request):
    # listing_list.html only reads scalar fields on `listing` itself (title,
    # current_high_bid_amount, closing_time, bid_count) -- no related-object
    # access to N+1 on, so no select_related/prefetch_related needed here.
    # Contrast with pending_listings_view/my_listings_view below, which do
    # touch related objects (seller, photos) and need it.
    listings = Listing.objects.filter(status="live").order_by("closing_time")
    return render(request, "listings/listing_list.html", {"listings": listings})


def listing_detail_view(request, public_id):
    # select_related("seller") folds the listing.seller.phone lookup the
    # template does into the same query as the listing itself, instead of
    # a second round trip the moment the template touches it.
    listing = get_object_or_404(Listing.objects.select_related("seller"), public_id=public_id)
    bids = listing.bids.select_related("bidder").order_by("-amount")[:20]
    can_view_contact = bool(
        listing.contact_released_at
        and request.user.is_authenticated
        and request.user.id in (listing.seller_id, listing.winner_id)
    )
    # Counts as a "view" the same as every subsequent htmx poll does (see
    # listing_current_bid_partial) -- without this, the count would be
    # missing/stale on first load until the first poll fires 7s later.
    active_viewers = record_and_count_viewers(listing_id=listing.id, viewer_key=_viewer_key(request))
    return render(request, "listings/listing_detail.html", {
        "listing": listing, "bids": bids, "can_view_contact": can_view_contact, "active_viewers": active_viewers,
    })


def listing_current_bid_partial(request, public_id):
    """Polled by htmx every few seconds from the listing detail page --
    this is the whole "hybrid" live-update mechanism, no WebSockets. Also
    doubles as the presence heartbeat (see presence_service) -- every poll
    from a viewer still on the page is what keeps them counted as active."""
    listing = get_object_or_404(Listing, public_id=public_id)
    active_viewers = record_and_count_viewers(listing_id=listing.id, viewer_key=_viewer_key(request))
    return render(request, "listings/_current_bid.html", {"listing": listing, "active_viewers": active_viewers})


def listing_bid_history_partial(request, public_id):
    """Polled by htmx every few seconds alongside listing_current_bid_partial
    above -- split into its own endpoint/div rather than folded into the
    current-bid one so each can be swapped independently. Without this, the
    "current bid" figure updated live but the bid history table below it
    was rendered once at page load and never refreshed -- a bidder's own
    successful bid updated the number above but never appeared in the list
    below until a full page reload."""
    listing = get_object_or_404(Listing, public_id=public_id)
    bids = listing.bids.select_related("bidder").order_by("-amount")[:20]
    return render(request, "listings/_bid_history.html", {"bids": bids})


@login_required
@ratelimit(key="user", rate="20/h", block=True)
def submit_listing_view(request):
    if request.method == "POST":
        form = ListingForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                listing = submit_listing(seller=request.user, form=form, photos=request.FILES.getlist("photos"))
                if listing.status == "live":
                    logger.info("Listing '%s' (id=%s) submitted by %s, auto-approved (trusted seller)", listing.title, listing.id, request.user.phone)
                else:
                    logger.info("Listing '%s' (id=%s) submitted by %s, pending approval", listing.title, listing.id, request.user.phone)
                return redirect("listings:my_listings")
            except ListingSubmissionError as e:
                logger.warning("Listing submission by %s rejected: %s", request.user.phone, e)
                form.add_error(None, str(e))
        else:
            logger.warning("Listing submission form by %s failed validation: %s", request.user.phone, form.errors.as_text())
    else:
        form = ListingForm()
    return render(request, "listings/submit_listing.html", {"form": form})


@login_required
def my_listings_view(request):
    # select_related("approved_by") -- the template checks `listing.approved_by`
    # per row (to tell "auto-approved" apart from "approved by an admin").
    # select_related("winner") -- the template reads `listing.winner.display_name`
    # for closed_sold rows. Both would otherwise be an extra query per row.
    listings = (
        Listing.objects.filter(seller=request.user)
        .select_related("approved_by", "winner")
        .order_by("-created_at")
    )
    return render(request, "listings/my_listings.html", {"listings": listings})


@staff_member_required
def pending_listings_view(request):
    """The staff-only review queue -- everything still waiting on a human
    decision (trusted-seller submissions skip this entirely, see
    listing_service._seller_is_trusted). staff_member_required is Django's
    own decorator (is_active and is_staff), reused rather than building a
    separate permission system for a single admin-facing page."""
    listings = Listing.objects.filter(status="pending_approval").select_related("seller").prefetch_related("photos").order_by("created_at")
    return render(request, "listings/pending_listings.html", {"listings": listings})


@staff_member_required
def approve_listing_view(request, pk):
    listing = get_object_or_404(Listing, pk=pk, status="pending_approval")
    approve_listing(listing=listing, admin_user=request.user)
    logger.info("Listing '%s' (id=%s) approved by %s", listing.title, listing.id, request.user.phone)
    return redirect("listings:pending_review")


@staff_member_required
def reject_listing_view(request, pk):
    listing = get_object_or_404(Listing, pk=pk, status="pending_approval")
    reason = request.POST.get("reason", "")
    reject_listing(listing=listing, admin_user=request.user, reason=reason)
    logger.info("Listing '%s' (id=%s) rejected by %s: %s", listing.title, listing.id, request.user.phone, reason)
    return redirect("listings:pending_review")


@login_required
def withdraw_listing_view(request, public_id):
    """A "Withdraw" button on my_listings.html -- see Listing.can_be_withdrawn
    for the rule (within an hour of posting, only before anyone's bid).
    Uses django.contrib.messages for feedback rather than form.add_error()
    -- there's no form here, just a bare POST button, so messages is the
    right tool (already wired into templates/base.html, this is its first
    actual use in the project)."""
    listing = get_object_or_404(Listing, public_id=public_id)
    try:
        withdraw_listing(listing=listing, seller=request.user)
        logger.info("Listing '%s' (id=%s) withdrawn by seller %s", listing.title, listing.id, request.user.phone)
        messages.success(request, f'"{listing.title}" has been withdrawn.')
    except ListingWithdrawalError as e:
        logger.warning("Withdraw attempt on listing %s by %s rejected: %s", listing.id, request.user.phone, e)
        messages.error(request, str(e))
    return redirect("listings:my_listings")


@login_required
def contact_reveal_view(request, public_id):
    """Only shown to the winner or seller, and only once the listing has
    actually closed and released contact -- keeps bidding on-platform,
    never before close, matching the plan's explicit trust requirement."""
    listing = get_object_or_404(Listing, public_id=public_id, contact_released_at__isnull=False)
    if request.user.id not in (listing.seller_id, listing.winner_id):
        return render(request, "listings/contact_forbidden.html", status=403)
    counterpart = listing.seller if request.user.id == listing.winner_id else listing.winner
    return render(request, "listings/contact_reveal.html", {"listing": listing, "counterpart": counterpart})
