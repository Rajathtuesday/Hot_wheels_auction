# payments/models.py
"""
Phase 2: real money. Every model here either crosses the Razorpay API
boundary (hence *_paise integers, not the Decimal rupees listings/bidding
use -- see the money-field-split note in DJANGO_APPS_AND_MODELS_PLAN.md)
or exists to hold the platform-invented escrow lifecycle Razorpay itself
has no concept of at all.
"""
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class PlatformFeeConfig(models.Model):
    """Admin-edited singleton -- the two fee percentages shown to a buyer
    as separate, honestly-itemized line items, never blended into one
    number (an explicit product decision from earlier planning: fees are
    presented transparently, not obscured)."""

    commission_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("10.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
    )
    processing_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("5.00"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Platform fee configuration"
        verbose_name_plural = "Platform fee configuration"

    def __str__(self):
        return f"{self.commission_percent}% commission + {self.processing_percent}% processing"

    @classmethod
    def current(cls):
        """Returns the single config row, creating it with the field
        defaults above on first access -- avoids needing a fixture or a
        data migration just to guarantee some config row exists before an
        admin ever visits this page."""
        config, _ = cls.objects.get_or_create(pk=1)
        return config


class RazorpayLinkedAccount(models.Model):
    """A seller's payout destination on Razorpay Route. Created lazily --
    see payments.services.payment_service -- the first time one of a
    seller's listings actually wins, not at registration or listing time.
    Most members who list something never sell it; asking everyone for
    PAN and bank details up front is friction only an actual seller needs
    to go through."""

    STATUS_CHOICES = (
        ("created", "Created"),
        ("activated", "Activated"),
        ("under_review", "Under Review"),
        ("needs_clarification", "Needs Clarification"),
        ("rejected", "Rejected"),
    )

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="razorpay_linked_account",
    )
    razorpay_account_id = models.CharField(max_length=64, unique=True)
    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default="created",
        help_text="Mirrors Razorpay's own account status verbatim -- unlike Payment.status below, "
                   "this one legitimately should track Razorpay's vocabulary, since account "
                   "activation has no platform-invented lifecycle of its own.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Linked account for {self.user} ({self.get_status_display()})"


class Payment(models.Model):
    """The escrow lifecycle for one won listing -- created the moment a
    listing closes sold (see listings.services.listing_service.close_listing_if_due
    calling payments.services.payment_service.start_payment_for_listing),
    resolved when the buyer pays and the hold period ends (or a Dispute
    changes that path).

    `status` is LOCAL vocabulary, deliberately not mirroring Razorpay's
    own payment status the way RazorpayLinkedAccount.status does -- the
    hold-then-release-or-refund lifecycle here (buyer pays into escrow,
    seller doesn't get paid immediately, buyer confirms receipt or a
    dispute pauses the clock) is entirely platform-invented; Razorpay's
    API has no concept of it at all.
    """

    STATUS_CHOICES = (
        ("payment_pending", "Payment Pending"),
        ("paid_held", "Paid - Held In Escrow"),
        ("released", "Released To Seller"),
        ("refunded", "Refunded To Buyer"),
        ("expired", "Expired - Unpaid"),
    )

    # What any buyer-facing payment status URL is keyed on -- never the
    # integer pk. Same reasoning, same pattern, as listings.Listing.public_id.
    public_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True, db_index=True)

    # PROTECT, not CASCADE, on all three -- a Payment is a financial
    # record. Deleting the listing/winner/seller it's about must never
    # silently delete the record of money that moved (or is waiting to).
    listing = models.ForeignKey("listings.Listing", on_delete=models.PROTECT, related_name="payments")
    winner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="payments_as_buyer")
    seller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="payments_as_seller")

    # *_paise, not Decimal rupees -- these fields cross the Razorpay API
    # boundary, which is what the *_paise convention exists for (see
    # payment_service.to_paise()). listings/bidding stay Decimal rupees
    # since MVP never touches Razorpay at all.
    amount_paise = models.PositiveIntegerField(help_text="What the buyer pays -- the winning bid amount, in paise.")
    commission_paise = models.PositiveIntegerField()
    processing_fee_paise = models.PositiveIntegerField()
    payout_amount_paise = models.PositiveIntegerField(help_text="amount_paise minus both fees -- what the seller actually receives.")

    payment_link_url = models.URLField(
        blank=True,
        help_text="Razorpay's hosted payment page (short_url from create_payment_link) -- "
                   "what a buyer clicks to actually pay. Buyers also get this via SMS "
                   "directly from Razorpay; this is the same link, just persisted so the "
                   "buyer's own payment-status page can render it too.",
    )
    razorpay_order_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    razorpay_payment_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    razorpay_transfer_id = models.CharField(max_length=64, unique=True, null=True, blank=True)
    razorpay_status = models.CharField(
        max_length=30, blank=True,
        help_text="Raw audit mirror of whatever Razorpay's own status says on this payment -- "
                   "NOT authoritative, `status` above is what the rest of this app trusts.",
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="payment_pending")

    payment_window_expires_at = models.DateTimeField(
        help_text="48h from listing close -- past this with status still payment_pending, "
                   "payment_service.expire_if_due() cascades the win to the next-highest bidder.",
    )
    paid_at = models.DateTimeField(null=True, blank=True)
    buyer_marked_received_at = models.DateTimeField(null=True, blank=True)
    auto_release_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Nulled the moment a Dispute opens against this payment, so "
                   "payment_service.release_if_due() never releases funds mid-dispute.",
    )
    released_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # Only one LIVE payment/offer per listing at a time -- same
            # partial-UniqueConstraint idiom crm.Reservation already uses
            # in the Rasova reference codebase this pattern was copied
            # from. A cascade to the next-highest bidder after an expired
            # payment window is just a new Payment row for the same
            # listing, once the expired one's status has moved off these two.
            models.UniqueConstraint(
                fields=["listing"],
                condition=models.Q(status__in=["payment_pending", "paid_held"]),
                name="one_live_payment_per_listing",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "payment_window_expires_at"]),  # expire_if_due()'s query
            models.Index(fields=["status", "auto_release_at"]),  # release_if_due()'s query
        ]

    def __str__(self):
        return f"Payment for {self.listing} ({self.get_status_display()})"


class Dispute(models.Model):
    """Raised by the buyer (or, less commonly, the seller) against one
    Payment -- pauses that Payment's auto_release_at the moment it's
    created (see payments.services.payment_service.raise_dispute), so an
    admin gets a chance to look before money moves."""

    REASON_CHOICES = (
        ("item_not_as_described", "Item Not As Described"),
        ("item_not_received", "Item Not Received"),
        ("damaged_in_transit", "Damaged In Transit"),
        ("other", "Other"),
    )
    STATUS_CHOICES = (
        ("open", "Open"),
        ("awaiting_seller_response", "Awaiting Seller Response"),
        ("admin_review", "Admin Review"),
        ("resolved", "Resolved"),
    )
    OUTCOME_CHOICES = (
        ("release_to_seller", "Release To Seller"),
        ("refund_to_buyer", "Refund To Buyer"),
        ("manual_split", "Manual Split"),
    )

    payment = models.OneToOneField(Payment, on_delete=models.PROTECT, related_name="dispute")
    raised_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    reason = models.CharField(max_length=30, choices=REASON_CHOICES)
    details = models.TextField()
    evidence_photo = models.ImageField(upload_to="dispute_evidence/%Y/%m/", null=True, blank=True)

    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="open")
    seller_response = models.TextField(blank=True)
    sla_response_due_at = models.DateTimeField(
        help_text="48-72h for the seller to respond before this escalates straight to admin_review.",
    )

    admin_outcome = models.CharField(max_length=20, choices=OUTCOME_CHOICES, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Dispute on {self.payment} ({self.get_status_display()})"
