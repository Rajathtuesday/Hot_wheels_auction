# listings/management/commands/close_expired_listings.py
import logging

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from ...models import Listing

logger = logging.getLogger("hotwheels_auction.listings")


class Command(BaseCommand):
    """
    Intended to run every minute (see render.yaml once deployed) -- much
    tighter than a daily cron, since an auction closing needs to feel
    prompt, not next-day.

    Uses the SAME select_for_update() lock as bidding.services.bid_service.
    Without it, this command could read a listing as closable while a
    concurrent bid is mid-flight extending closing_time (anti-snipe); if
    this command won that race, a bid would land on an already-"closed"
    listing. Locking here and re-checking closing_time after acquiring the
    lock closes that gap.
    """
    help = "Close listings past their closing_time and determine the winner."

    def handle(self, *args, **options):
        now = timezone.now()
        due_ids = list(
            Listing.objects.filter(status="live", closing_time__lte=now).values_list("id", flat=True)
        )

        closed_sold = 0
        closed_unsold = 0

        for listing_id in due_ids:
            with transaction.atomic():
                listing = Listing.objects.select_for_update().get(id=listing_id)

                if listing.status != "live" or listing.closing_time > timezone.now():
                    # A concurrent bid extended it (anti-snipe) since the
                    # query above, or something else already closed it.
                    # Leave it alone, it'll be picked up on a later run.
                    continue

                # select_related("bidder") -- `listing.winner = winning_bid.bidder`
                # below reads that FK; without this it's one more query per
                # due listing on top of the lock/bids queries this loop
                # already can't avoid (each listing needs its own lock+recheck).
                winning_bid = listing.bids.select_related("bidder").order_by("-amount").first()
                if winning_bid is None:
                    listing.status = "closed_unsold"
                    listing.save(update_fields=["status"])
                    closed_unsold += 1
                    continue

                listing.status = "closed_sold"
                listing.winner = winning_bid.bidder
                listing.winning_bid_amount = winning_bid.amount
                listing.contact_released_at = timezone.now()
                listing.save(update_fields=["status", "winner", "winning_bid_amount", "contact_released_at"])
                closed_sold += 1

        self.stdout.write(self.style.SUCCESS(
            f"Closed {closed_sold} listing(s) with a winner, {closed_unsold} with no valid bids."
        ))
