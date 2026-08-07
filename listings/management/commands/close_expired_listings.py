# listings/management/commands/close_expired_listings.py
from django.core.management.base import BaseCommand

from ...services.listing_service import close_all_due_listings


class Command(BaseCommand):
    """
    Intended to run every minute (see render.yaml once deployed) -- much
    tighter than a daily cron, since an auction closing needs to feel
    prompt, not next-day.

    The actual closing logic lives in
    listings.services.listing_service.close_all_due_listings() /
    close_listing_if_due() (the same functions listings/views.py calls on
    every page view, so a listing self-heals even between cron runs, or
    if the cron isn't configured at all yet) -- this command is now just a
    thin wrapper that calls the bulk version and reports the result.
    """
    help = "Close listings past their closing_time and determine the winner."

    def handle(self, *args, **options):
        closed_sold, closed_unsold = close_all_due_listings()
        self.stdout.write(self.style.SUCCESS(
            f"Closed {closed_sold} listing(s) with a winner, {closed_unsold} with no valid bids."
        ))
