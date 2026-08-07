# payments/management/commands/release_pending_payouts.py
from django.core.management.base import BaseCommand

from ...services.payment_service import release_all_due_payments


class Command(BaseCommand):
    """
    Intended to run every minute, same cadence as
    listings/management/commands/close_expired_listings.py. A Payment
    that's sat paid_held past its auto_release_at with no open Dispute
    gets its Route transfer triggered -- see
    payments.services.payment_service.release_if_due for the actual
    logic (including why some payments stay held: no
    RazorpayLinkedAccount yet, a known gap until the seller payout-KYC
    flow exists); this command is just a thin wrapper calling the bulk
    version.
    """
    help = "Release Payments past their auto-release window to the seller, unless a Dispute is open."

    def handle(self, *args, **options):
        count = release_all_due_payments()
        self.stdout.write(self.style.SUCCESS(f"Released {count} payment(s) to their sellers."))
