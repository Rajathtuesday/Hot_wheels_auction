# payments/management/commands/expire_unpaid_wins.py
from django.core.management.base import BaseCommand

from ...services.payment_service import expire_all_due_payments


class Command(BaseCommand):
    """
    Intended to run every minute, same cadence as
    listings/management/commands/close_expired_listings.py. A winner who
    hasn't paid within the 48h window (Payment.payment_window_expires_at)
    has the win cascaded to the next-highest bidder, or the listing closes
    unsold if nobody's left -- see
    payments.services.payment_service.expire_if_due for the actual logic;
    this command is just a thin wrapper calling the bulk version.
    """
    help = "Expire unpaid Payments past their payment window and cascade the win, or close unsold."

    def handle(self, *args, **options):
        count = expire_all_due_payments()
        self.stdout.write(self.style.SUCCESS(f"Expired {count} unpaid payment(s)."))
