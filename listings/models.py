# listings/models.py
import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

# How long a seller has to change their mind and pull a listing themselves
# before it needs an admin's help (moderation.services or a "contact us").
# Only available with zero bids on it -- see Listing.can_be_withdrawn.
WITHDRAWAL_WINDOW = timedelta(hours=1)


class Listing(models.Model):
    """
    One car up for auction. `status` is local vocabulary -- no external
    provider owns this state, unlike Phase 2's Payment model which partly
    mirrors Razorpay's own status values.

    `public_id` is what every listings/bidding URL is keyed on, `pk`/`id`
    never leaves the server. This project's original design plan called
    for plain auto-increment PKs everywhere (see DJANGO_APPS_AND_MODELS_PLAN.md
    -- deliberately not copying Silvora's UUID convention, since this is an
    operational marketplace, not a security-sensitive vault). That's still
    true internally: every FK, join, and index in this project stays on the
    integer pk, which is smaller and faster. `public_id` only exists at the
    URL/API boundary, so a sequential integer id is never exposed to a
    browser or scraper (which would otherwise make every listing trivially
    enumerable by walking /listings/1/, /listings/2/, ...).
    """
    public_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True, db_index=True)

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
    # MinValueValidator(0.01) on both -- bidding.services.bid_service.place_bid()
    # requires every new bid to clear the previous high by at least
    # min_increment, which is what makes two bids landing on the exact
    # same amount (a tie) structurally impossible. A zero or negative
    # min_increment would silently break that guarantee (a bid could tie,
    # or even undercut, the current high and still be "accepted").
    starting_price = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    min_increment = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])

    closing_time = models.DateTimeField(help_text="Mutable -- anti-snipe extends this in place when a bid lands in the final 2 minutes.")

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="draft")
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
        help_text="The admin who approved, rejected, or revoked this listing (see revoked_at below for "
                   "revoke vs. reject). Null either for admin-authored listings (which skip review entirely) "
                   "or for a trusted-seller auto-approval (see listings.services.listing_service._seller_is_trusted) "
                   "-- approved_at being set with approved_by null is exactly how the review UI tells those "
                   "two apart from a human decision.",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(
        blank=True, help_text="Set by reject_listing() OR revoke_listing() when an admin declines/takes down "
                               "a submission -- shown to the seller on their my_listings page so this isn't a "
                               "silent dead end. revoked_at (not this field alone) is what distinguishes which "
                               "of the two happened.",
    )
    withdrawn_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Set by withdraw_listing() when the SELLER pulls their own listing (status becomes "
                   "'cancelled', same as an admin rejection) -- distinguishes 'you withdrew this' from "
                   "'an admin rejected this' on my_listings.html, since both share the cancelled status.",
    )
    revoked_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Set by revoke_listing() when an admin pulls down a listing that was already LIVE -- "
                   "including one that auto-approved and so was never manually reviewed at all (see "
                   "_seller_is_trusted). Distinguishes 'an admin took this down after it went live and was "
                   "publicly visible/biddable' from 'an admin rejected this before it ever went live' "
                   "(rejection_reason set, this null) -- both share status='cancelled' and rejection_reason, "
                   "so this field is what tells my_listings.html which actually happened.",
    )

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

    @property
    def can_be_withdrawn(self):
        """True if the seller can still pull this listing themselves,
        right now: within WITHDRAWAL_WINDOW of posting it, only while it's
        still live or pending_approval, and only if nobody has bid on it
        yet. That last part isn't a technical restriction, it's a trust
        one -- letting a seller yank a listing that already has a real bid
        on it would burn whoever bid on it in good faith. Computed live,
        not cached, same reasoning as has_complete_profile."""
        if self.status not in ("live", "pending_approval"):
            return False
        if self.bid_count > 0:
            return False
        return timezone.now() <= self.created_at + WITHDRAWAL_WINDOW

    @property
    def confirmation_code(self):
        """An 8-character prefix of public_id (e.g. "A4F9E2B1") -- a
        short, human-shareable identifier for the public past-auctions
        page (listings/views.py::past_auctions_view), for the case where
        two listings of the same popular model have similar titles AND
        similar-looking photos (a real scenario here: many people list
        e.g. "Twin Mill" or "Redline Camaro") and someone genuinely needs
        to say "the one ending in ...E2B1" to reference a specific one.

        Deliberately NOT the sequential integer id (that's what "Ref #"
        on the STAFF-only results page uses, see closed_listings_view) --
        8 hex characters is still ~4 billion combinations, nowhere near
        practically enumerable by walking small integers, so this doesn't
        reopen the exact hole public_id itself exists to close."""
        return str(self.public_id)[:8].upper()

    def __str__(self):
        return f"{self.title} ({self.get_status_display()})"


class ListingPhoto(models.Model):
    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="photos")
    image = models.ImageField(upload_to="listing_photos/%Y/%m/")
    sort_order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    # Set once photo_service.compress_for_archive() has re-compressed this
    # photo at smaller archival settings -- see that function's docstring.
    # Null means "still at original listing-quality settings," not "never
    # checked" -- the compress_old_media command only ever touches photos
    # on an old, closed listing, so a live listing's photos staying null
    # forever is the normal, expected state, not a gap.
    compressed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["sort_order", "id"]

    def __str__(self):
        return f"Photo for {self.listing.title}"
