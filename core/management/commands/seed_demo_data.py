# core/management/commands/seed_demo_data.py
"""
Populates the local database with realistic demo data -- four members,
five listings spanning every status (live with bids, live and about to
close, pending admin approval, closed and sold, closed unsold), and one
open moderation report. Meant for manually clicking through the running
site, not for automated tests (those build their own minimal fixtures).

Safe to re-run: every row is created with get_or_create keyed on something
stable (phone number, or (seller, title) for listings), so running this
command again after the site's real data has grown just fills in whatever
is still missing rather than duplicating everything.
"""
import io
from datetime import timedelta
from decimal import Decimal

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.utils import timezone
from PIL import Image, ImageDraw

from accounts.models import MemberStanding, User
from bidding.models import Bid
from bidding.services.bid_service import place_bid
from listings.models import Listing, ListingPhoto
from moderation.models import Report

MEMBERS = [
    dict(phone="+919000000101", first_name="Arjun", last_name="Rao",
         email="arjun.rao@example.com", city="Bengaluru", address_line="12 Indiranagar Main Rd", pincode="560038"),
    dict(phone="+919000000102", first_name="Priya", last_name="Nair",
         email="priya.nair@example.com", city="Mumbai", address_line="45 Bandra West", pincode="400050"),
    dict(phone="+919000000103", first_name="Karthik", last_name="Iyer",
         email="karthik.iyer@example.com", city="Chennai", address_line="7 T Nagar", pincode="600017"),
    dict(phone="+919000000104", first_name="Sneha", last_name="Reddy",
         email="sneha.reddy@example.com", city="Hyderabad", address_line="21 Banjara Hills", pincode="500034"),
]


def _placeholder_photo(label, color):
    """A small solid-colour JPEG generated in memory and labeled with text
    -- so demo listings render a real photo in the gallery/thumbnail grid
    instead of a broken-image icon, without needing real car photos on disk."""
    image = Image.new("RGB", (640, 420), color)
    draw = ImageDraw.Draw(image)
    draw.text((24, 190), label, fill="white")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    filename = label.lower().replace(" ", "_").replace("'", "") + ".jpg"
    return ContentFile(buffer.getvalue(), name=filename)


class Command(BaseCommand):
    help = "Seeds the local database with demo members, listings, bids, and a report for manual testing."

    def handle(self, *args, **options):
        """Entry point Django calls for `manage.py seed_demo_data`. Creates
        members first (everything else FKs to them), then listings in each
        status, then bids on the ones that should already have activity."""
        members = self._create_members()
        self._create_live_listing_with_bids(members)
        self._create_live_listing_closing_soon(members)
        self._create_pending_approval_listing(members)
        self._create_closed_sold_listing(members)
        self._create_closed_unsold_listing(members)
        self._create_report(members)
        self.stdout.write(self.style.SUCCESS("Demo data ready."))

    def _create_members(self):
        """Upserts the four demo members (with MemberStanding, since that's
        normally created by accounts.services.otp_service.verify_otp on
        first real login -- seeded users skip OTP, so it has to be created
        here instead). Returns {first_name: User} for the other _create_*
        methods to reference by name."""
        members = {}
        for data in MEMBERS:
            user, _ = User.objects.get_or_create(phone=data["phone"], defaults=data)
            MemberStanding.objects.get_or_create(user=user)
            members[data["first_name"]] = user
        self.stdout.write(f"  {len(members)} demo members ready (phones {MEMBERS[0]['phone']}..{MEMBERS[-1]['phone']}, log in with any of them via OTP).")
        return members

    def _create_live_listing_with_bids(self, members):
        """A live listing with real bid history, placed through the actual
        place_bid() service (not raw ORM) so the denormalized
        current_high_bid_amount/bidder/bid_count cache ends up exactly as
        it would from real usage. Only bids if this listing has no bids
        yet, so re-running the command doesn't push the price up further
        each time."""
        listing, created = Listing.objects.get_or_create(
            seller=members["Arjun"], title="1968 Custom Camaro (Redline)",
            defaults=dict(
                description="Original Redline-era Custom Camaro, hot pink, tampo intact. A genuine grail piece.",
                condition="loose_mint", starting_price=Decimal("800"), min_increment=Decimal("50"),
                closing_time=timezone.now() + timedelta(days=2), status="live",
            ),
        )
        if created:
            ListingPhoto.objects.create(listing=listing, image=_placeholder_photo("Custom Camaro", "#8a2be2"), sort_order=0)
        if not listing.bids.exists():
            place_bid(listing_id=listing.id, bidder=members["Priya"], amount=Decimal("850"))
            place_bid(listing_id=listing.id, bidder=members["Karthik"], amount=Decimal("925"))
        self.stdout.write(f"  Live listing with bids: '{listing.title}' (id={listing.id})")

    def _create_live_listing_closing_soon(self, members):
        """Closes in 90 seconds -- lets you actually watch the JS countdown
        tick down to zero and the anti-snipe window kick in if you bid
        inside the final two minutes."""
        listing, created = Listing.objects.get_or_create(
            seller=members["Priya"], title="Sweet 16 Custom",
            defaults=dict(
                description="Sweet 16 in Spectraflame blue, unpunched blister pack.",
                condition="moc", starting_price=Decimal("300"), min_increment=Decimal("25"),
                closing_time=timezone.now() + timedelta(seconds=90), status="live",
            ),
        )
        if created:
            ListingPhoto.objects.create(listing=listing, image=_placeholder_photo("Sweet 16", "#1e90ff"), sort_order=0)
        else:
            # Re-running the command minutes later shouldn't leave this
            # permanently closed -- keep pushing it back out so it's always
            # "closing soon" for whoever runs the seed command next.
            listing.closing_time = timezone.now() + timedelta(seconds=90)
            listing.status = "live"
            listing.save(update_fields=["closing_time", "status"])
        self.stdout.write(f"  Live listing closing soon: '{listing.title}' (id={listing.id})")

    def _create_pending_approval_listing(self, members):
        """Demonstrates the admin approval queue -- visit /admin/listings/listing/
        and use the "approve_listings" action to make this live."""
        listing, created = Listing.objects.get_or_create(
            seller=members["Karthik"], title="Rodger Dodger (Spectraflame Green)",
            defaults=dict(
                description="Rodger Dodger, Spectraflame green, light play wear on the roof.",
                condition="loose_good", starting_price=Decimal("200"), min_increment=Decimal("20"),
                closing_time=timezone.now() + timedelta(days=3), status="pending_approval",
            ),
        )
        if created:
            ListingPhoto.objects.create(listing=listing, image=_placeholder_photo("Rodger Dodger", "#2e8b57"), sort_order=0)
        self.stdout.write(f"  Pending-approval listing: '{listing.title}' (id={listing.id})")

    def _create_closed_sold_listing(self, members):
        """A finished auction with a winner and released contact info --
        demonstrates listings:contact_reveal for both the seller and
        winner's perspective."""
        listing, created = Listing.objects.get_or_create(
            seller=members["Sneha"], title="Twin Mill III",
            defaults=dict(
                description="Twin Mill III, first edition, mint on card.",
                condition="moc", starting_price=Decimal("400"), min_increment=Decimal("25"),
                closing_time=timezone.now() - timedelta(days=1), status="closed_sold",
                winner=members["Arjun"], winning_bid_amount=Decimal("475"),
                contact_released_at=timezone.now() - timedelta(days=1),
            ),
        )
        if created:
            ListingPhoto.objects.create(listing=listing, image=_placeholder_photo("Twin Mill III", "#ff8c00"), sort_order=0)
            Bid.objects.create(listing=listing, bidder=members["Arjun"], amount=Decimal("475"))
        self.stdout.write(f"  Closed & sold listing: '{listing.title}' (id={listing.id})")

    def _create_closed_unsold_listing(self, members):
        """A finished auction with no bids -- the other half of what
        close_expired_listings produces, worth having for contrast against
        the closed-sold one above."""
        listing, created = Listing.objects.get_or_create(
            seller=members["Arjun"], title="Beach Bomb (Rough Shape)",
            defaults=dict(
                description="Beach Bomb, played-with condition, missing surfboards.",
                condition="loose_played", starting_price=Decimal("150"), min_increment=Decimal("15"),
                closing_time=timezone.now() - timedelta(days=1), status="closed_unsold",
            ),
        )
        if created:
            ListingPhoto.objects.create(listing=listing, image=_placeholder_photo("Beach Bomb", "#b22222"), sort_order=0)
        self.stdout.write(f"  Closed & unsold listing: '{listing.title}' (id={listing.id})")

    def _create_report(self, members):
        """One open report -- visit /admin/moderation/report/ to see the
        warn/suspend/dismiss actions in action."""
        report, _ = Report.objects.get_or_create(
            reporter=members["Priya"], reported_user=members["Karthik"],
            defaults=dict(reason="unresponsive", details="Won an auction, agreed a price, then went silent for a week."),
        )
        self.stdout.write(f"  Open report: {members['Priya'].phone} -> {members['Karthik'].phone} (id={report.id})")
