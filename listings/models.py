# listings/models.py
from django.conf import settings
from django.db import models


class Listing(models.Model):
    """
    One car up for auction. `status` is local vocabulary -- no external
    provider owns this state, unlike Phase 2's Payment model which partly
    mirrors Razorpay's own status values.
    """
    STATUS_CHOICES = (
        ("draft", "Draft"),
        ("pending_approval", "Pending Approval"),
        ("live", "Live"),
        ("closed_sold", "Closed - Sold"),
        ("closed_unsold", "Closed - No Valid Bids"),
        ("cancelled", "Cancelled"),
    )
    CONDITION_CHOICES = (
        ("moc", "Mint On Card"),
        ("loose_mint", "Loose - Mint"),
        ("loose_good", "Loose - Good"),
        ("loose_played", "Loose - Played With"),
    )

    seller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="listings")
    title = models.CharField(max_length=200)
    description = models.TextField()
    condition = models.CharField(max_length=20, choices=CONDITION_CHOICES)

    # Decimal rupees, not paise -- MVP never touches the Razorpay API at
    # all, the *_paise integer convention only applies once a field
    # actually crosses that boundary (see payments app, Phase 2).
    starting_price = models.DecimalField(max_digits=10, decimal_places=2)
    min_increment = models.DecimalField(max_digits=10, decimal_places=2)

    closing_time = models.DateTimeField(help_text="Mutable -- anti-snipe extends this in place when a bid lands in the final 2 minutes.")

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="draft")
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
        help_text="Admin who approved a member-submitted listing. Null for admin-authored listings, which skip approval entirely.",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    # Denormalized read cache only. Always re-derived from Bid inside the
    # same locked transaction that writes it (bidding.services.bid_service)
    # -- never the sole source of truth for winner determination, the close
    # job re-queries Bid directly.
    current_high_bid_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    current_high_bidder = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    bid_count = models.PositiveIntegerField(default=0)

    winner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    winning_bid_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    contact_released_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Set by the close_expired_listings job once a winner is determined. Gates whether the "
                   "winner/seller contact-reveal view shows phone numbers -- released only after close, "
                   "never before, so bidding stays on-platform instead of people cutting side deals mid-auction.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "closing_time"]),  # close_expired_listings' main query
        ]

    def __str__(self):
        return f"{self.title} ({self.get_status_display()})"


class ListingPhoto(models.Model):
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="photos")
    image = models.ImageField(upload_to="listing_photos/%Y/%m/")
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return f"Photo for {self.listing.title}"
