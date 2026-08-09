# accounts/models.py
from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    """
    Phone + OTP is the primary identity, not username/password -- matches
    how this audience already expects to sign into marketplace apps, and
    the verified number is reused later for winner/seller contact exchange.
    `username` is inherited from AbstractUser but made optional/nullable
    here rather than removed, since Django admin's tooling assumes it exists.
    """
    username = models.CharField(max_length=150, unique=True, blank=True, null=True)

    phone = models.CharField(max_length=15, unique=True, help_text="E.164 format, e.g. +919876543210.")
    phone_verified_at = models.DateTimeField(null=True, blank=True)

    # Google OAuth is an optional secondary login, never replaces phone as
    # the account's real identity.
    google_sub = models.CharField(max_length=255, unique=True, null=True, blank=True)
    google_email = models.EmailField(blank=True)

    # Released to the counterparty only after a listing closes (see
    # listings.Listing.contact_released_at) -- kept on User since it's
    # identity data, not auction data.
    whatsapp_number = models.CharField(max_length=15, blank=True)

    # Collected lazily -- only asked for the first time one of a seller's
    # listings actually sells (see accounts.views.add_upi_id_view), same
    # timing reasoning as payments.RazorpayLinkedAccount. Used only in
    # settings.PAYMENT_MODE == "direct_upi": the buyer pays this UPI ID
    # directly, off-platform, no escrow involved. Reused for every future
    # sale once set, never asked twice.
    upi_id = models.CharField(max_length=100, blank=True, help_text="e.g. yourname@okhdfcbank")

    # Collected via accounts.views.complete_profile_view, not at OTP time --
    # blank=True here on purpose, a user can legitimately exist mid-flow
    # (phone verified, profile not yet completed). See has_complete_profile
    # below for the actual gate, enforced by core.middleware.ProfileCompletionMiddleware
    # plus the same defense-in-depth checks bidding/listings already use for is_suspended.
    city = models.CharField(max_length=100, blank=True)
    address_line = models.CharField(max_length=255, blank=True)
    pincode = models.CharField(max_length=6, blank=True)

    USERNAME_FIELD = "phone"
    REQUIRED_FIELDS = []

    @property
    def has_complete_profile(self):
        """True once every field the registration flow requires beyond
        phone+OTP has been filled in. Computed live (not a cached flag) so
        it can never drift out of sync if a field is later edited directly
        in admin -- the trade-off is one extra truthiness check per gated
        request, cheap compared to that correctness guarantee."""
        return bool(
            self.first_name and self.last_name and self.email
            and self.city and self.address_line and self.pincode
        )

    @property
    def display_name(self):
        """First name + last-initial (e.g. "Arjun R.") -- what shows up
        anywhere this user's identity needs to be visible to OTHER members
        (bid history, the "Seller: ..." line on a listing) without leaking
        their phone number. The only place a raw phone number is meant to
        be shown to another member at all is listings.contact_reveal_view,
        and only after a listing closes -- everywhere else, including
        here, must never fall back to self.phone.

        Falls back to "Member" for an account that bypassed profile
        completion entirely (e.g. an admin-created account with no name
        set) -- every account that reaches here through the normal
        bid/list flow already has first_name/last_name, since
        has_complete_profile is enforced before either is possible."""
        if self.first_name:
            last_initial = f" {self.last_name[0]}." if self.last_name else ""
            return f"{self.first_name}{last_initial}"
        return "Member"

    def __str__(self):
        return self.phone


class PhoneOTP(models.Model):
    """
    A one-time code sent to a phone number to verify it / log in. Never
    stores the code in plaintext. SMS sending costs real money per message,
    so the request endpoint for this is the single highest-value abuse
    target in the app -- rate limit it hard (see services/otp_service.py).
    """
    PURPOSE_CHOICES = (
        ("login", "Login / Registration"),
        ("link", "Link Phone to Existing Account"),
    )

    phone = models.CharField(max_length=15, db_index=True)
    code_hash = models.CharField(max_length=255, help_text="django.contrib.auth.hashers.make_password() output, never plaintext.")
    purpose = models.CharField(max_length=10, choices=PURPOSE_CHOICES, default="login")

    attempts = models.PositiveSmallIntegerField(default=0, help_text="Caps verify attempts against this code, blocks brute-forcing a short numeric OTP.")
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True, help_text="Set once used. A consumed code can never be replayed.")
    requested_ip = models.GenericIPAddressField(null=True, blank=True)
    email = models.EmailField(blank=True, help_text="Only set when settings.OTP_DELIVERY_CHANNEL == 'email' -- the temporary Resend-based delivery channel used before WhatsApp is registered.")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["phone", "consumed_at"])]

    def __str__(self):
        return f"OTP for {self.phone} ({self.purpose})"


class MemberStanding(models.Model):
    """
    Cached current trust state for a member. This is the state; moderation.Report
    is the transactional log that produces it (moderation.services.report_service
    mutates this model, the same cross-app shape as Silvora's billing app
    calling users.UserQuota.set_tier() -- the log lives in one app, the
    state it drives lives next to the User model in another).
    """
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="standing")

    warning_count = models.PositiveIntegerField(default=0)
    is_suspended = models.BooleanField(default=False)
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspended_reason = models.TextField(blank=True)
    suspended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    # Phase 2 -- visible in admin only, no automation around it yet. A member
    # disputed multiple times is worth a human glance before their next
    # listing, not a full automated fraud system.
    dispute_count = models.PositiveIntegerField(default=0)

    def apply_warning(self):
        """Increment this member's warning count by one. Called from
        moderation.services.report_service.resolve_report() when an admin
        resolves a Report with action="warn". Does not suspend the account
        by itself -- warnings are just a count, an admin decides separately
        if/when enough of them justifies a suspend()."""
        self.warning_count = models.F("warning_count") + 1
        self.save(update_fields=["warning_count"])
        # F() leaves warning_count as an unresolved CombinedExpression on
        # THIS Python object until it's read back from the DB -- any code
        # that compares it right after calling apply_warning() (e.g.
        # listings.services.listing_service._seller_is_trusted) would
        # otherwise crash with "'>' not supported between instances of
        # 'CombinedExpression' and 'int'".
        self.refresh_from_db(fields=["warning_count"])

    def suspend(self, reason, by_user=None):
        """Suspend this member's account, recording why and who did it.
        Called either from moderation.services.report_service.resolve_report()
        (when an admin resolves a Report with action="suspend") or
        directly from accounts.admin.MemberStandingAdmin's "Suspend
        selected members" action, for the case where an admin wants to
        ban someone without going through the report-resolution flow
        first. is_suspended is actually enforced, not just recorded --
        see bidding.services.bid_service.place_bid's BidderSuspended
        check and listings.services.listing_service.submit_listing's
        identical one."""
        from django.utils import timezone
        self.is_suspended = True
        self.suspended_at = timezone.now()
        self.suspended_reason = reason
        self.suspended_by = by_user
        self.save(update_fields=["is_suspended", "suspended_at", "suspended_reason", "suspended_by"])

    def unsuspend(self):
        """Lift a suspension -- e.g. it was applied by mistake, or a
        dispute resolved in the member's favor. Deliberately does NOT
        clear suspended_reason/suspended_at/suspended_by -- that history
        stays on the record even after the suspension itself is lifted,
        the same way revoked_at stays set on a listing after it's been
        cancelled rather than being erased."""
        self.is_suspended = False
        self.save(update_fields=["is_suspended"])

    def __str__(self):
        return f"Standing for {self.user}"
