# bidding/services/bid_service.py
"""
The concurrency-safe bid placement service. Directly mirrors the locking
pattern in Rasova's crm/views.py::create_reservation: the naive approach of
select_for_update() on the *conflict-check* query doesn't close the race,
because if zero rows currently conflict there's nothing to lock, two
concurrent requests could both pass an .exists()/comparison check before
either commits. The fix is locking a row guaranteed to already exist (here,
the Listing itself, same as Table there) inside transaction.atomic(), THEN
re-checking state, THEN writing.

Turnstile verification must happen BEFORE this function is ever called, not
inside it -- holding a hot Listing row's lock across an external HTTP round
trip to Cloudflare would serialize every bidder on a popular listing behind
Cloudflare's latency. Call order in the view: rate limit -> honeypot ->
Turnstile -> this function.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from listings.models import Listing
from ..models import Bid, BidAnomalyFlag

ANTI_SNIPE_WINDOW = timedelta(minutes=2)
ANTI_SNIPE_EXTENSION = timedelta(minutes=2)
RAPID_FIRE_THRESHOLD = timedelta(seconds=3)


class BidRejected(Exception):
    """Base class for every reason a bid can be refused. Views catch this
    (or a specific subclass) and turn it into a clean user-facing message,
    never a 500."""


class ShillBidRejected(BidRejected):
    """A seller cannot bid on their own listing -- a real, common auction
    fraud pattern (inflating your own price), blocked outright rather than
    policed after the fact."""


class ListingNotLive(BidRejected):
    pass


class ListingAlreadyClosed(BidRejected):
    pass


class BidTooLow(BidRejected):
    def __init__(self, minimum_required: Decimal):
        self.minimum_required = minimum_required
        super().__init__(f"Bid must be at least {minimum_required}.")


@transaction.atomic
def place_bid(*, listing_id: int, bidder, amount: Decimal, ip_address: str = "") -> Bid:
    # Lock the Listing row itself -- guaranteed to already exist once
    # fetched, the same reason Rasova locks Table and not Reservation.
    try:
        listing = Listing.objects.select_for_update().get(id=listing_id)
    except Listing.DoesNotExist:
        raise ListingNotLive("Listing not found.")

    if listing.status != "live":
        raise ListingNotLive(f"Listing is not live (status: {listing.status}).")

    if listing.seller_id == bidder.id:
        raise ShillBidRejected("Sellers cannot bid on their own listings.")

    now = timezone.now()
    if now >= listing.closing_time:
        raise ListingAlreadyClosed("This listing's auction has already closed.")

    # Re-read the authoritative max from Bid itself, not the denormalized
    # cache on Listing -- defense in depth against any drift between the
    # two, same spirit as re-deriving the reservation conflict from a fresh
    # query rather than trusting a cached flag.
    current_high = listing.bids.order_by("-amount").first()
    floor = current_high.amount if current_high else listing.starting_price
    minimum_required = floor + listing.min_increment
    if amount < minimum_required:
        raise BidTooLow(minimum_required)

    bid = Bid.objects.create(listing=listing, bidder=bidder, amount=amount, ip_address=ip_address)

    listing.current_high_bid_amount = amount
    listing.current_high_bidder = bidder
    listing.bid_count = F("bid_count") + 1

    # Anti-snipe: covered "for free" by the same lock -- no separate race
    # window exists between checking the remaining time and extending it.
    if listing.closing_time - now <= ANTI_SNIPE_WINDOW:
        listing.closing_time = now + ANTI_SNIPE_EXTENSION

    listing.save(update_fields=["current_high_bid_amount", "current_high_bidder", "bid_count", "closing_time"])

    return bid


def flag_if_anomalous(bid: Bid) -> None:
    """
    Called AFTER place_bid()'s transaction has committed, never from inside
    it -- anomaly-detection queries must not run while holding the Listing
    lock. Cheap heuristic only: has this bidder placed another bid
    (anywhere, not just this listing) unusually recently. Right-sized for
    v1 -- flags for admin review, does not auto-block anything.
    """
    previous = (
        Bid.objects.filter(bidder_id=bid.bidder_id)
        .exclude(id=bid.id)
        .order_by("-created_at")
        .first()
    )
    if previous and (bid.created_at - previous.created_at) < RAPID_FIRE_THRESHOLD:
        BidAnomalyFlag.objects.get_or_create(bid=bid, defaults={"reason": "rapid_fire"})
