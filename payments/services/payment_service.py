# payments/services/payment_service.py
"""
Orchestration for the escrow lifecycle -- same views.py/services.py split
as every other app in this project: views (payments/views.py's webhook
handler) parse the request and call one function here, this module holds
the actual business rules and talks to razorpay_client.

Known gap, not silently glossed over: release_if_due() needs a seller's
RazorpayLinkedAccount to actually pay them out, and that account needs
real PAN + bank details Razorpay can verify. Nothing in this project
collects that from a seller yet -- there's no form for it. Until that
exists, release_if_due() finds a seller with no linked account, logs a
clear warning, and leaves the Payment sitting in paid_held rather than
guessing at bank details or crashing. That's this pass's explicit
boundary, not an oversight -- building that collection form is real,
separate scope.
"""
import logging
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from listings.models import Listing
from .razorpay_client import configure_route_settlement, create_linked_account, create_payment_link, create_transfer
from ..models import Dispute, Payment, PlatformFeeConfig, RazorpayLinkedAccount

logger = logging.getLogger("hotwheels_auction.payments")

# 48h to pay before the win cascades to the next-highest bidder -- matches
# the payment_window_expires_at field's own docstring on Payment.
PAYMENT_WINDOW = timedelta(hours=48)

# 5-7 days of buyer silence after marking (or not marking) receipt before
# funds auto-release to the seller anyway -- picked the middle of that
# range. Nulled entirely the moment a Dispute opens (see raise_dispute).
AUTO_RELEASE_WINDOW = timedelta(days=6)

# Lazy-close batch cap for expire_if_due/release_if_due when triggered
# from a page view rather than the management command -- identical
# reasoning to listings.services.listing_service.LAZY_CLOSE_BATCH_LIMIT:
# a dead cron shouldn't make one visitor's page load process an entire
# backlog serially.
LAZY_BATCH_LIMIT = 20

# release_if_due() only proceeds against a RazorpayLinkedAccount Razorpay has actually
# finished reviewing -- "created" or "under_review" mean the account exists but isn't
# necessarily ready to receive a transfer yet.
READY_LINKED_ACCOUNT_STATUSES = {"activated"}

# account.* webhook events -> RazorpayLinkedAccount.status. Unmapped account.* events
# (there may be others Razorpay sends) are just logged, not silently dropped -- see
# razorpay_webhook_view.
ACCOUNT_EVENT_TO_STATUS = {
    "account.activated": "activated",
    "account.instantly_activated": "activated",
    "account.activated_kyc_pending": "under_review",
    "account.under_review": "under_review",
    "account.needs_clarification": "needs_clarification",
    "account.rejected": "rejected",
}


class PayoutSetupError(Exception):
    """Raised by create_seller_payout_account() -- a user-safe message a view can show
    directly in a form error, never the raw Razorpay/requests exception (which could
    leak details irrelevant to the seller, or in the worst case an API response
    containing account internals)."""


def to_paise(rupees: Decimal) -> int:
    """Converts a Decimal rupee amount to an integer paise amount --
    the one conversion utility every *_paise field on Payment goes
    through. ROUND_HALF_UP, not Python's default banker's rounding
    (ROUND_HALF_EVEN) -- money should round the way a human expects
    (0.5 paise always rounds up), not silently alternate direction based
    on which digit happens to be even.
    """
    return int((rupees * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def create_seller_payout_account(
    *, user, legal_business_name: str, pan: str, bank_account_number: str, bank_ifsc: str, beneficiary_name: str,
) -> RazorpayLinkedAccount:
    """Submit a seller's payout details to Razorpay Route and create the local
    RazorpayLinkedAccount pointer -- called from seller_payout_setup_view once a
    SellerPayoutForm validates.

    PAN/bank_account_number/bank_ifsc/beneficiary_name are never written to any model
    field here or anywhere else -- they exist in this function's arguments for one
    request, get forwarded straight to Razorpay, and only Razorpay's own opaque account
    id comes back to persist. Same pass-through-only rule this project already applies
    everywhere real financial identity documents are involved.

    One submission per seller: raises PayoutSetupError up front if a RazorpayLinkedAccount
    already exists for this user (the OneToOneField would reject a second row anyway --
    checking first gives a clean error instead of an IntegrityError). If either Razorpay
    call fails, no local row is created at all -- a half-onboarded account with no local
    record to retry from would be worse than just asking the seller to submit again.
    """
    if hasattr(user, "razorpay_linked_account"):
        raise PayoutSetupError("Payout details have already been submitted for this account.")

    try:
        account = create_linked_account(
            legal_business_name=legal_business_name,
            contact_name=user.get_full_name() or user.display_name,
            email=user.email,
            phone=user.phone,
            pan=pan,
        )
        configure_route_settlement(
            account_id=account["id"],
            account_number=bank_account_number,
            ifsc=bank_ifsc,
            beneficiary_name=beneficiary_name,
        )
    except Exception as e:
        # Never log the PAN/bank values themselves -- only that this seller's
        # submission failed, and why Razorpay's API said so.
        logger.error("Razorpay linked account setup failed for %s: %s", user.phone, e)
        raise PayoutSetupError(
            "We couldn't submit your payout details to Razorpay right now. Please try again in a few minutes."
        ) from e

    linked_account = RazorpayLinkedAccount.objects.create(user=user, razorpay_account_id=account["id"], status="created")
    logger.info("Razorpay linked account %s created for seller %s", account["id"], user.phone)
    return linked_account


def update_linked_account_status(*, razorpay_account_id: str, status: str) -> None:
    """Called from the webhook handler on any account.* event mapped in
    ACCOUNT_EVENT_TO_STATUS. Silently no-ops (logs a warning) if the account id doesn't
    match any RazorpayLinkedAccount -- the same "unknown/replayed webhook" tolerance
    confirm_payment() and mark_payment_failed() already use."""
    updated = RazorpayLinkedAccount.objects.filter(razorpay_account_id=razorpay_account_id).update(status=status)
    if not updated:
        logger.warning("account status webhook for %s matched no RazorpayLinkedAccount.", razorpay_account_id)


def start_payment_for_listing(listing) -> Payment:
    """Create the Payment row and buyer-facing payment link the moment a
    listing closes sold. Called from
    listings.services.listing_service.close_listing_if_due() -- this is
    what replaced that function's old `listing.contact_released_at = now()`
    line; contact only unlocks once confirm_payment() below actually
    sees the money land, not at close anymore (see this project's Phase 2
    plan for why: revealing contact at close let buyer and seller settle
    directly and skip payment entirely).

    Computes the fee split from PlatformFeeConfig.current() at the moment
    of sale, not read again later -- if an admin changes the percentages
    tomorrow, that must never retroactively change what a buyer already
    agreed to pay today.
    """
    fee_config = PlatformFeeConfig.current()
    amount_paise = to_paise(listing.winning_bid_amount)
    commission_paise = to_paise(listing.winning_bid_amount * fee_config.commission_percent / 100)
    processing_fee_paise = to_paise(listing.winning_bid_amount * fee_config.processing_percent / 100)
    payout_amount_paise = amount_paise - commission_paise - processing_fee_paise

    payment = Payment.objects.create(
        listing=listing,
        winner=listing.winner,
        seller=listing.seller,
        amount_paise=amount_paise,
        commission_paise=commission_paise,
        processing_fee_paise=processing_fee_paise,
        payout_amount_paise=payout_amount_paise,
        payment_window_expires_at=timezone.now() + PAYMENT_WINDOW,
    )

    try:
        link = create_payment_link(
            amount_paise=amount_paise,
            description=f"Payment for {listing.title}",
            reference_id=str(payment.public_id),
            customer_phone=listing.winner.phone,
        )
        # Razorpay Payment Links generate their underlying Order at
        # payment time in the standard flow, not necessarily at link
        # creation -- store whatever id the link response actually gives
        # us now (its own id, useful for lookups), and let confirm_payment()
        # below fill in razorpay_order_id/payment_id for real once the
        # webhook reports them.
        payment.razorpay_order_id = link.get("id")
        payment.payment_link_url = link.get("short_url", "")
        payment.save(update_fields=["razorpay_order_id", "payment_link_url"])
        logger.info("Payment link created for listing %s: %s", listing.id, link.get("short_url"))
    except Exception as e:
        # A failed API call must never crash the close job that's calling
        # this -- the Payment row already exists and can be retried/
        # inspected by an admin; the listing itself still closed correctly.
        logger.error("Failed to create Razorpay payment link for listing %s: %s", listing.id, e)

    return payment


def confirm_payment(*, razorpay_order_id: str, razorpay_payment_id: str) -> Payment | None:
    """Called from the webhook handler on a payment.captured event -- the
    money is confirmed held. Marks the Payment paid_held, starts the
    auto-release clock, and -- this is the important part, see this
    module's docstring -- is now the ONLY place contact_released_at gets
    set for a real sale. Returns None (logs a warning, does nothing else)
    if no matching pending Payment is found, e.g. a duplicate/replayed
    webhook for a payment already confirmed.
    """
    try:
        payment = Payment.objects.select_related("listing").get(
            razorpay_order_id=razorpay_order_id, status="payment_pending",
        )
    except Payment.DoesNotExist:
        logger.warning("payment.captured webhook for order %s matched no pending Payment (already confirmed, or unknown order).", razorpay_order_id)
        return None

    now = timezone.now()
    payment.status = "paid_held"
    payment.razorpay_payment_id = razorpay_payment_id
    payment.paid_at = now
    payment.auto_release_at = now + AUTO_RELEASE_WINDOW
    payment.save(update_fields=["status", "razorpay_payment_id", "paid_at", "auto_release_at"])

    payment.listing.contact_released_at = now
    payment.listing.save(update_fields=["contact_released_at"])

    logger.info("Payment %s confirmed paid and held for listing %s", payment.id, payment.listing_id)
    return payment


def mark_payment_failed(*, razorpay_order_id: str, razorpay_status: str) -> None:
    """Called from the webhook handler on a payment.failed event --
    records the failure for the audit trail but leaves status as
    payment_pending. The payment window keeps counting down regardless;
    a failed attempt doesn't grant the buyer more time, they can just try
    paying again before it expires."""
    updated = Payment.objects.filter(
        razorpay_order_id=razorpay_order_id, status="payment_pending",
    ).update(razorpay_status=razorpay_status)
    if not updated:
        logger.warning("payment.failed webhook for order %s matched no pending Payment.", razorpay_order_id)


def expire_if_due(*, payment_id: int) -> bool:
    """Expire one payment_pending Payment whose window has passed, and
    cascade the win to the next-highest bidder on the same listing (a new
    Payment row) -- or, if nobody's left to offer it to, close the
    listing unsold. Mirrors listings.services.listing_service.close_listing_if_due's
    shape closely on purpose: same "lazy self-heal, don't depend solely
    on a cron" reasoning applies here.

    Returns True if this payment was actually expired, False if it
    wasn't due (already handled, or genuinely not due yet).
    """
    with transaction.atomic():
        try:
            payment = Payment.objects.select_for_update().select_related("listing").get(id=payment_id)
        except Payment.DoesNotExist:
            return False

        if payment.status != "payment_pending" or payment.payment_window_expires_at > timezone.now():
            return False

        payment.status = "expired"
        payment.save(update_fields=["status"])

        listing = payment.listing
        next_bid = (
            listing.bids.exclude(bidder_id=payment.winner_id)
            .select_related("bidder")
            .order_by("-amount", "created_at")
            .first()
        )
        if next_bid is None:
            listing.status = "closed_unsold"
            listing.winner = None
            listing.winning_bid_amount = None
            listing.save(update_fields=["status", "winner", "winning_bid_amount"])
            logger.info("Payment %s expired unpaid, no other bidder -- listing %s closed unsold.", payment.id, listing.id)
            return True

        listing.winner = next_bid.bidder
        listing.winning_bid_amount = next_bid.amount
        listing.save(update_fields=["winner", "winning_bid_amount"])
        logger.info("Payment %s expired unpaid -- listing %s win cascaded to %s.", payment.id, listing.id, next_bid.bidder.phone)

    # Deliberately outside the transaction/lock above, same reasoning as
    # bid_service's anomaly flagging: an external API call (creating the
    # next Payment's link) must never run while holding a row lock.
    start_payment_for_listing(listing)
    return True


def release_if_due(*, payment_id: int) -> bool:
    """Release one paid_held Payment past its auto_release_at, with no
    open Dispute -- triggers the actual Route transfer to the seller.

    See this module's docstring: if the seller has no RazorpayLinkedAccount
    yet, this logs a warning and leaves the Payment exactly as it is
    (still paid_held, money stays safely in the platform's own Razorpay
    balance) rather than guessing at payout details that don't exist.
    That's a real, known gap (no seller payout-KYC form exists yet), not
    a bug in this function.
    """
    with transaction.atomic():
        try:
            payment = Payment.objects.select_for_update().select_related("seller").get(id=payment_id)
        except Payment.DoesNotExist:
            return False

        if payment.status != "paid_held" or payment.auto_release_at is None or payment.auto_release_at > timezone.now():
            return False

        if Dispute.objects.filter(payment=payment, status__in=["open", "awaiting_seller_response", "admin_review"]).exists():
            return False

        try:
            linked_account = RazorpayLinkedAccount.objects.get(user=payment.seller)
        except RazorpayLinkedAccount.DoesNotExist:
            logger.warning(
                "Payment %s is due for release but seller %s has no RazorpayLinkedAccount yet -- "
                "leaving it held. Needs a seller payout-KYC flow before this can proceed.",
                payment.id, payment.seller.phone,
            )
            return False

        if linked_account.status not in READY_LINKED_ACCOUNT_STATUSES:
            logger.warning(
                "Payment %s is due for release but seller %s's linked account is still '%s' -- "
                "leaving it held until Razorpay finishes reviewing it.",
                payment.id, payment.seller.phone, linked_account.status,
            )
            return False

    # Same reasoning as start_payment_for_listing/expire_if_due -- the
    # Route transfer is a network call, must not run inside the lock above.
    try:
        transfer = create_transfer(
            payment_id=payment.razorpay_payment_id,
            linked_account_id=linked_account.razorpay_account_id,
            amount_paise=payment.payout_amount_paise,
        )
    except Exception as e:
        logger.error("Route transfer failed for payment %s: %s", payment.id, e)
        return False

    payment.status = "released"
    payment.razorpay_transfer_id = transfer.get("id")
    payment.released_at = timezone.now()
    payment.save(update_fields=["status", "razorpay_transfer_id", "released_at"])
    logger.info("Payment %s released to seller %s.", payment.id, payment.seller.phone)
    return True


def expire_all_due_payments(*, limit: int | None = None) -> int:
    """Bulk version of expire_if_due() -- see
    listings.services.listing_service.close_all_due_listings for the
    identical limit= reasoning (None for the management command's full
    backlog, LAZY_BATCH_LIMIT for a lazy per-request call)."""
    due_ids = Payment.objects.filter(
        status="payment_pending", payment_window_expires_at__lte=timezone.now(),
    ).order_by("payment_window_expires_at").values_list("id", flat=True)
    if limit is not None:
        due_ids = due_ids[:limit]
    return sum(1 for payment_id in list(due_ids) if expire_if_due(payment_id=payment_id))


def release_all_due_payments(*, limit: int | None = None) -> int:
    """Bulk version of release_if_due()."""
    due_ids = Payment.objects.filter(
        status="paid_held", auto_release_at__lte=timezone.now(),
    ).order_by("auto_release_at").values_list("id", flat=True)
    if limit is not None:
        due_ids = due_ids[:limit]
    return sum(1 for payment_id in list(due_ids) if release_if_due(payment_id=payment_id))


def raise_dispute(*, payment, raised_by, reason, details, evidence_photo=None) -> Dispute:
    """Open a Dispute against a Payment -- pauses the auto-release clock
    immediately (auto_release_at set to None) so release_if_due() can
    never fire while this is unresolved, regardless of timing."""
    payment.auto_release_at = None
    payment.save(update_fields=["auto_release_at"])
    return Dispute.objects.create(
        payment=payment, raised_by=raised_by, reason=reason, details=details,
        evidence_photo=evidence_photo, sla_response_due_at=timezone.now() + timedelta(hours=72),
    )
