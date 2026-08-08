# listings/views.py
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from django_ratelimit.decorators import ratelimit

from bidding.models import Bid
from core.utils import get_client_ip
from .forms import ListingForm
from .models import Listing
from .services.listing_service import (
    LAZY_CLOSE_BATCH_LIMIT,
    ListingRevocationError,
    ListingSubmissionError,
    ListingWithdrawalError,
    approve_listing,
    close_all_due_listings,
    close_listing_if_due,
    reject_listing,
    revoke_listing,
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


def home_view(request):
    """The real homepage ("/") -- a landing page for a first-time visitor
    who isn't ready to bid yet, distinct from the live-auctions list itself
    (listings:list, now at /live/). Kept deliberately light: a few live
    listings as a teaser (soonest-closing first, same ordering logic as
    listing_list_view's default), and two counts for basic trust signal
    ("this is a real, active platform," not just marketing copy). No
    close_all_due_listings() call here -- that's listing_list_view's job,
    the one place a visitor is actually about to bid; a homepage visit
    shouldn't cost the extra query for listings this page barely shows.
    """
    live_preview = Listing.objects.filter(status="live").order_by("closing_time").prefetch_related("photos")[:4]
    return render(request, "listings/home.html", {
        "live_preview": live_preview,
        "live_count": Listing.objects.filter(status="live").count(),
        "sold_count": Listing.objects.filter(status="closed_sold").count(),
    })


def listing_list_view(request):
    # Self-heals any listing whose closing_time has passed but is still
    # marked "live" -- that only used to get fixed by a cron job
    # (close_expired_listings) actually running on schedule; a listing
    # would sit showing "Live" indefinitely if it wasn't. Cheap when
    # there's nothing due: one indexed query, no atomic block opened.
    # limit=LAZY_CLOSE_BATCH_LIMIT -- this runs on every request, unlike
    # the cron (which processes the whole backlog); capped so a cron
    # outage doesn't make one visitor's page load close everything at once.
    close_all_due_listings(limit=LAZY_CLOSE_BATCH_LIMIT)
    # prefetch_related("photos") -- the template shows each listing's first
    # photo as a thumbnail (listing.photos.all.0). ListingPhoto.Meta already
    # orders by (sort_order, id), so .all() in the template reuses this
    # single prefetched query per listing instead of one query per row.
    #
    # ?sort=closing_soon (default) -- soonest closing_time first, so
    # whatever's about to end is what a visitor sees first, the same
    # ordering this page has always used. ?sort=long_term flips it --
    # newest/most time-remaining first, for someone who'd rather browse
    # what's freshly listed than what's about to disappear. Anything else
    # in ?sort= just falls back to the default rather than erroring.
    sort = request.GET.get("sort", "closing_soon")
    order = "-closing_time" if sort == "long_term" else "closing_time"
    listings = Listing.objects.filter(status="live").order_by(order).prefetch_related("photos")
    return render(request, "listings/listing_list.html", {"listings": listings, "sort": sort})


def past_auctions_view(request):
    """Public results page -- anyone can browse/search closed auctions and
    see what sold and for how much. The full bid history behind a specific
    auction lives on that listing's own detail page (listings:detail,
    reached by clicking the card) -- deliberately NOT shown inline here
    anymore: with potentially many closed auctions on one page, a full bid
    table per card was a lot of weight to render (and to scroll past) for
    something most visitors browsing the list never actually need to see.

    Two deliberate differences from closed_listings_view (the staff-only
    equivalent this is otherwise a close cousin of):

    - ?q= searches title ONLY, never seller/winner name or phone, and
      there is no numeric reference-number search or display here at all.
      That number is the plain sequential Listing.id -- every OTHER public
      URL in this project deliberately hides that behind a UUID
      (public_id) specifically so listings can't be enumerated by walking
      small integers; a public numeric-ref search would quietly reopen
      that hole.
    - Bidders/sellers/winners are shown as display_name only, never a
      phone number (see accounts.models.User.display_name) -- the
      phone-number exception on closed_listings_view is staff-only for a
      reason (dispute resolution needs it; public browsing doesn't).

    Includes each listing's first photo, same as listing_list_view --
    title search alone can't tell two listings with the same popular
    model name apart (a real, common case here, not hypothetical: many
    people list e.g. "Twin Mill" or "Redline Camaro"), the photo is what
    actually lets someone tell them apart at a glance.
    """
    listings = (
        Listing.objects.filter(status__in=["closed_sold", "closed_unsold"])
        .select_related("seller", "winner")
        .prefetch_related("photos")
        .order_by("-closing_time")
    )

    query = request.GET.get("q", "").strip()
    if query:
        listings = listings.filter(title__icontains=query)

    return render(request, "listings/past_auctions.html", {"listings": listings, "query": query})


def _close_if_due_then_refetch(listing):
    """Shared by every view below that renders a single listing: if it's
    still "live" but its closing_time has already passed, close it now
    (see close_listing_if_due's docstring for why this can't just wait for
    the cron) and return a fresh copy reflecting the new state. Checks the
    already-fetched listing's own fields first so the common case (not yet
    due) costs zero extra queries -- close_listing_if_due's own
    select_for_update() lookup only runs when it looks like it's actually
    needed."""
    if listing.status == "live" and listing.closing_time <= timezone.now():
        if close_listing_if_due(listing_id=listing.id):
            return Listing.objects.select_related("seller").get(id=listing.id)
    return listing


def _current_payment_for(listing, user):
    """The Payment a buyer/seller would actually want to look at for this listing --
    the most recent one, since an expired-then-cascaded win produces a new Payment row
    per listing (see payment_service.expire_if_due). Only queried for a closed_sold
    listing, and only when the viewer is actually a party to it -- one extra query in
    that specific case, zero otherwise."""
    if listing.status != "closed_sold" or not user.is_authenticated or user.id not in (listing.seller_id, listing.winner_id):
        return None
    return listing.payments.order_by("-created_at").first()


def listing_detail_view(request, public_id):
    # select_related("seller") folds the listing.seller.phone lookup the
    # template does into the same query as the listing itself, instead of
    # a second round trip the moment the template touches it.
    listing = get_object_or_404(Listing.objects.select_related("seller"), public_id=public_id)
    listing = _close_if_due_then_refetch(listing)
    bids = listing.bids.select_related("bidder").order_by("-amount", "created_at")[:20]
    can_view_contact = bool(
        listing.contact_released_at
        and request.user.is_authenticated
        and request.user.id in (listing.seller_id, listing.winner_id)
    )
    payment = _current_payment_for(listing, request.user)
    # Counts as a "view" the same as every subsequent htmx poll does (see
    # listing_current_bid_partial) -- without this, the count would be
    # missing/stale on first load until the first poll fires 7s later.
    active_viewers = record_and_count_viewers(listing_id=listing.id, viewer_key=_viewer_key(request))
    return render(request, "listings/listing_detail.html", {
        "listing": listing, "bids": bids, "can_view_contact": can_view_contact,
        "active_viewers": active_viewers, "payment": payment,
    })


def listing_current_bid_partial(request, public_id):
    """Polled by htmx every few seconds from the listing detail page --
    this is the whole "hybrid" live-update mechanism, no WebSockets. Also
    doubles as the presence heartbeat (see presence_service) -- every poll
    from a viewer still on the page is what keeps them counted as active,
    and the self-heal check below is what lets a listing that closes WHILE
    someone's watching the page update within one poll cycle instead of
    needing a manual reload."""
    listing = get_object_or_404(Listing, public_id=public_id)
    listing = _close_if_due_then_refetch(listing)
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
    listing = _close_if_due_then_refetch(listing)
    bids = listing.bids.select_related("bidder").order_by("-amount", "created_at")[:20]
    return render(request, "listings/_bid_history.html", {"listing": listing, "bids": bids})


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
    # for closed_sold rows. prefetch_related("photos") -- same thumbnail
    # treatment as listing_list_view (listing.photos.all.0). All three
    # would otherwise be an extra query per row.
    listings = (
        Listing.objects.filter(seller=request.user)
        .select_related("approved_by", "winner")
        .prefetch_related("photos")
        .order_by("-created_at")
    )
    return render(request, "listings/my_listings.html", {"listings": listings, "payment_mode": settings.PAYMENT_MODE})


@login_required
def my_wins_view(request):
    """Everything this member has actually won -- the gap flagged when the
    payment-status page shipped ("a dedicated my-wins list page... is a
    nice-to-have, not a gap" -- it stopped being just a nice-to-have once
    asked for directly). Same shape as my_listings_view above, filtered by
    winner instead of seller.

    prefetch_related("payments", ...) -- listing.payments.all.0 in the
    template is the SAME "most recent payment for this listing" idiom
    _current_payment_for() already uses elsewhere in this file, just
    prefetched here instead of queried per-row, since this page renders a
    whole list rather than one listing. Only matters in PAYMENT_MODE=
    "escrow" -- direct_upi mode never creates a Payment at all, the
    template branches on payment_mode before ever touching this.
    """
    from payments.models import Payment
    listings = (
        Listing.objects.filter(winner=request.user, status="closed_sold")
        .select_related("seller")
        .prefetch_related("photos", Prefetch("payments", queryset=Payment.objects.order_by("-created_at")))
        .order_by("-closing_time")
    )
    return render(request, "listings/my_wins.html", {"listings": listings, "payment_mode": settings.PAYMENT_MODE})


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
def closed_listings_view(request):
    """Staff-only results page: every closed listing (sold or unsold),
    who won and for how much, and the complete bid history behind each
    one -- everything an admin needs to answer "what actually happened
    with this auction" without digging through raw Django admin tables.

    Showing seller.phone/winner.phone here (unlike every member-facing
    page, which shows display_name instead -- see accounts.models.User.display_name)
    is the deliberate exception: this page is staff-only, and an admin
    resolving a dispute genuinely needs the real contact info, the same
    reasoning pending_listings_view already relies on for the same field.

    ?q= searches title, seller/winner phone and name, and -- if the query
    is all digits -- the listing's own id, shown on the page as "Ref #"
    (this system has no separate per-bid reference; the closed AUCTION,
    identified by its listing id, is what a caller actually references --
    "my bid on auction #47" means the whole listing, not one bid row).

    ?status=closed_sold or ?status=closed_unsold narrows to just one
    outcome (blank/anything else = both, same "no filter selected" default
    Django admin's own list_filter uses).

    Both filters are applied to the SAME select_related/prefetch_related
    queryset built below, not a separate lookup -- .filter() after
    .select_related()/.prefetch_related() doesn't add queries, so a search
    that returns 1 result costs exactly the same 2 queries (one for
    listings+seller+winner via JOIN, one for the prefetched bids, scoped
    automatically to whichever listings matched) as a search that returns
    50. See ClosedListingsSearchTests.test_query_count_does_not_grow_with_result_size
    for the test that actually proves this, not just asserts it.
    """
    status_filter = request.GET.get("status", "")
    listings = (
        Listing.objects.filter(status__in=[status_filter] if status_filter in ("closed_sold", "closed_unsold") else ["closed_sold", "closed_unsold"])
        .select_related("seller", "winner")
        .prefetch_related(
            Prefetch("bids", queryset=Bid.objects.select_related("bidder").order_by("-amount", "created_at"))
        )
        .order_by("-closing_time")
    )

    query = request.GET.get("q", "").strip()
    if query:
        # A purely-numeric query means "look up Ref #N", full stop -- an exact id
        # match only, never combined with the phone/name OR below. Every real
        # phone number in this project is stored (and typed) in E.164 form with
        # a leading "+" (see accounts.User.phone's help_text), so it never
        # satisfies isdigit() -- a bare numeric query genuinely can't be a
        # phone-number search. Without this split, searching "47" for Ref #47
        # used to ALSO icontains-match any seller/winner phone number that
        # happened to contain "47" anywhere in its 12 digits -- practically
        # guaranteed noise, not a real match, on almost any short numeric query.
        if query.isdigit():
            search_filter = Q(id=int(query)) | Q(title__icontains=query)
        else:
            search_filter = (
                Q(title__icontains=query)
                | Q(seller__phone__icontains=query)
                | Q(seller__first_name__icontains=query)
                | Q(seller__last_name__icontains=query)
                | Q(winner__phone__icontains=query)
                | Q(winner__first_name__icontains=query)
                | Q(winner__last_name__icontains=query)
            )
        listings = listings.filter(search_filter)

    return render(request, "listings/closed_listings.html", {
        "listings": listings, "query": query, "status_filter": status_filter,
    })


@staff_member_required
@require_POST
def approve_listing_view(request, pk):
    """require_POST matters here, not just as a convention: Django's CSRF
    middleware never inspects GET requests at all (GET is defined as a
    "safe" method), so without this, a bare <img src="/listings/review/5/approve/">
    embedded anywhere would silently approve a listing the instant a
    logged-in staff member's browser loaded it -- no CSRF token, no click,
    no confirmation. The template already only ever POSTs here; this is
    what makes that the ONLY way in, not just the intended one."""
    listing = get_object_or_404(Listing, pk=pk, status="pending_approval")
    approve_listing(listing=listing, admin_user=request.user)
    logger.info("Listing '%s' (id=%s) approved by %s", listing.title, listing.id, request.user.phone)
    return redirect("listings:pending_review")


@staff_member_required
@require_POST
def reject_listing_view(request, pk):
    """See approve_listing_view's docstring -- require_POST here for the
    identical reason, not a stylistic match."""
    listing = get_object_or_404(Listing, pk=pk, status="pending_approval")
    reason = request.POST.get("reason", "")
    reject_listing(listing=listing, admin_user=request.user, reason=reason)
    logger.info("Listing '%s' (id=%s) rejected by %s: %s", listing.title, listing.id, request.user.phone, reason)
    return redirect("listings:pending_review")


@login_required
@require_POST
def withdraw_listing_view(request, public_id):
    """A "Withdraw" button on my_listings.html -- see Listing.can_be_withdrawn
    for the rule (within an hour of posting, only before anyone's bid).
    Uses django.contrib.messages for feedback rather than form.add_error()
    -- there's no form here, just a bare POST button, so messages is the
    right tool (already wired into templates/base.html, this is its first
    actual use in the project). require_POST for the same reason as
    approve_listing_view -- a GET-based CSRF hole is exploitable regardless
    of what the action actually does."""
    listing = get_object_or_404(Listing, public_id=public_id)
    try:
        withdraw_listing(listing=listing, seller=request.user)
        logger.info("Listing '%s' (id=%s) withdrawn by seller %s", listing.title, listing.id, request.user.phone)
        messages.success(request, f'"{listing.title}" has been withdrawn.')
    except ListingWithdrawalError as e:
        logger.warning("Withdraw attempt on listing %s by %s rejected: %s", listing.id, request.user.phone, e)
        messages.error(request, str(e))
    return redirect("listings:my_listings")


@staff_member_required
@require_POST
def revoke_listing_view(request, public_id):
    """A staff-only "Revoke" button on the listing detail page itself
    (not the review queue -- there's nothing to review, it's already
    live) -- see listing_service.revoke_listing for why this needs to
    exist separately from reject_listing_view. require_POST for the same
    CSRF-via-GET reason as every other state-changing view in this file."""
    listing = get_object_or_404(Listing, public_id=public_id)
    reason = request.POST.get("reason", "")
    try:
        revoke_listing(listing=listing, admin_user=request.user, reason=reason)
        logger.info("Listing '%s' (id=%s) revoked by %s: %s", listing.title, listing.id, request.user.phone, reason)
        messages.success(request, f'"{listing.title}" has been revoked and taken down.')
    except ListingRevocationError as e:
        logger.warning("Revoke attempt on listing %s by %s rejected: %s", listing.id, request.user.phone, e)
        messages.error(request, str(e))
    return redirect("listings:detail", public_id=public_id)


@login_required
def contact_reveal_view(request, public_id):
    """Only shown to the winner or seller, and only once the listing has
    actually closed and released contact -- keeps bidding on-platform,
    never before close, matching the plan's explicit trust requirement."""
    listing = get_object_or_404(Listing, public_id=public_id, contact_released_at__isnull=False)
    if request.user.id not in (listing.seller_id, listing.winner_id):
        return render(request, "listings/contact_forbidden.html", status=403)
    counterpart = listing.seller if request.user.id == listing.winner_id else listing.winner
    payment = _current_payment_for(listing, request.user)
    return render(request, "listings/contact_reveal.html", {
        "listing": listing, "counterpart": counterpart, "payment": payment,
        "is_buyer": request.user.id == listing.winner_id, "payment_mode": settings.PAYMENT_MODE,
    })
