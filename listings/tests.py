# listings/tests.py
import io
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import MemberStanding, User
from bidding.models import Bid
from .forms import ListingForm
from .models import WITHDRAWAL_WINDOW, Listing, ListingPhoto
from .services.listing_service import (
    AUTO_APPROVE_MIN_CLEAN_LISTINGS,
    ListingRevocationError,
    ListingSubmissionError,
    ListingWithdrawalError,
    _seller_is_trusted,
    approve_listing,
    close_all_due_listings,
    close_listing_if_due,
    reject_listing,
    revoke_listing,
    submit_listing,
    withdraw_listing,
)
from .services.photo_service import InvalidPhotoError, process_uploaded_photo
from .services.presence_service import PRESENCE_WINDOW_SECONDS, record_and_count_viewers


def _complete_profile(user):
    """Fills in the six fields accounts.models.User.has_complete_profile
    checks -- see bidding/tests.py's identical helper for why every seller
    fixture needs this now that submit_listing() gates on it unconditionally."""
    user.first_name, user.last_name = "Test", "User"
    user.email = f"{user.phone.lstrip('+')}@example.com"
    user.city, user.address_line, user.pincode = "Bengaluru", "123 MG Road", "560001"
    user.save()
    return user


def _fake_photo(name="car.jpg", size=(20, 20), color="red"):
    """A genuine, tiny, valid JPEG -- has to be real enough to survive
    listings.services.photo_service.process_uploaded_photo's actual Pillow
    decode now that submit_listing() validates every photo for real (not
    just a byte-for-byte "is this GIF-shaped" fake, which process_uploaded_photo
    would now reject outright since GIF isn't in ALLOWED_FORMATS)."""
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")


class ListingServiceTests(TestCase):
    """Tests for submit_listing() directly -- the service layer, separate
    from the HTTP-level checks in ListingViewsTests below."""

    def setUp(self):
        """A single member who will attempt to submit a listing."""
        self.seller = _complete_profile(User.objects.create(phone="+919000000005"))
        MemberStanding.objects.create(user=self.seller)

    def _valid_form(self):
        """The closing_time widget is a naive "datetime-local" input --
        Django reparses that string as local time (TIME_ZONE="Asia/Kolkata"),
        so it has to be converted to local time BEFORE formatting, or the
        round-trip through the form silently shifts it by the UTC offset.
        4 hours out, not 1 -- submit_listing() now enforces MIN_LISTING_DURATION
        (3 hours), so this needs comfortable headroom above that floor."""
        future_local = timezone.localtime(timezone.now() + timedelta(hours=4))
        return ListingForm(data={
            "title": "Test Redline", "description": "desc", "condition": "moc",
            "starting_price": "500", "min_increment": "50",
            "closing_time": future_local.strftime("%Y-%m-%dT%H:%M"),
        })

    def test_valid_submission_creates_a_pending_listing(self):
        """A normal submission saves as pending_approval, never live --
        only admin.py's approve_listings action can make it live."""
        form = self._valid_form()
        self.assertTrue(form.is_valid(), form.errors)

        listing = submit_listing(seller=self.seller, form=form, photos=[_fake_photo()])

        self.assertEqual(listing.status, "pending_approval")
        self.assertEqual(listing.seller_id, self.seller.id)
        self.assertEqual(listing.photos.count(), 1)

    def test_multiple_photos_are_all_saved_in_order(self):
        """Multi-select upload -- request.FILES.getlist("photos") already
        supports selecting several files at once in the browser's native
        file picker (see the `multiple` attribute on submit_listing.html's
        input); this proves every one of them actually gets its own
        ListingPhoto row, in the order given."""
        form = self._valid_form()
        self.assertTrue(form.is_valid(), form.errors)
        photos = [_fake_photo(f"car{i}.jpg", color=color) for i, color in enumerate(["red", "green", "blue"])]

        listing = submit_listing(seller=self.seller, form=form, photos=photos)

        self.assertEqual(listing.photos.count(), 3)
        self.assertEqual(list(listing.photos.values_list("sort_order", flat=True)), [0, 1, 2])

    def test_closing_time_below_the_minimum_duration_is_rejected(self):
        """Nobody can meaningfully run an auction shorter than
        MIN_LISTING_DURATION (3 hours) -- this used to only check
        "closing_time in the future at all", which let someone post a
        5-minute auction."""
        soon = timezone.localtime(timezone.now() + timedelta(hours=1))
        form = ListingForm(data={
            "title": "Too Soon", "description": "desc", "condition": "moc",
            "starting_price": "500", "min_increment": "50",
            "closing_time": soon.strftime("%Y-%m-%dT%H:%M"),
        })
        self.assertTrue(form.is_valid(), form.errors)

        with self.assertRaises(ListingSubmissionError):
            submit_listing(seller=self.seller, form=form, photos=[_fake_photo()])
        self.assertEqual(Listing.objects.count(), 0)

    def test_suspended_member_cannot_submit_a_listing(self):
        """An admin suspension must actually stop new listings, not just
        sit there as an unenforced flag (same reasoning as bidding's
        BidderSuspended check)."""
        self.seller.standing.suspend(reason="testing")
        form = self._valid_form()
        self.assertTrue(form.is_valid(), form.errors)

        with self.assertRaises(ListingSubmissionError):
            submit_listing(seller=self.seller, form=form, photos=[_fake_photo()])
        self.assertEqual(Listing.objects.count(), 0)

    def test_seller_with_incomplete_profile_cannot_submit_a_listing(self):
        """Defense-in-depth counterpart to core.middleware.ProfileCompletionMiddleware
        -- a direct service call can't bypass the requirement just because
        it skipped the gated pages."""
        incomplete_seller = User.objects.create(phone="+919000000006")
        MemberStanding.objects.create(user=incomplete_seller)
        form = self._valid_form()
        self.assertTrue(form.is_valid(), form.errors)

        with self.assertRaises(ListingSubmissionError):
            submit_listing(seller=incomplete_seller, form=form, photos=[_fake_photo()])
        self.assertEqual(Listing.objects.count(), 0)

    def test_submission_without_any_photo_is_rejected(self):
        """A listing for a physical collectible with no photo of the actual
        item isn't useful to bidders -- rejected the same way an empty
        closing_time or a suspended seller is."""
        form = self._valid_form()
        self.assertTrue(form.is_valid(), form.errors)

        with self.assertRaises(ListingSubmissionError):
            submit_listing(seller=self.seller, form=form, photos=[])
        self.assertEqual(Listing.objects.count(), 0)


class LiveListingsSortFilterTests(TestCase):
    """listings:list (the live-auctions list, now at /live/ -- listings:home
    is the actual homepage) 's ?sort= filter -- "Closing soon" (default)
    vs. "Long term". See listing_list_view's own comment for the reasoning."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000230"))
        MemberStanding.objects.create(user=self.seller)
        self.soon = Listing.objects.create(
            seller=self.seller, title="Closing Soon Car", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(hours=1), status="live",
        )
        self.later = Listing.objects.create(
            seller=self.seller, title="Long Term Car", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(days=10), status="live",
        )

    def test_default_sort_shows_the_soonest_closing_listing_first(self):
        res = self.client.get(reverse("listings:list"))
        content = res.content.decode()
        self.assertLess(content.index("Closing Soon Car"), content.index("Long Term Car"))

    def test_long_term_sort_shows_the_furthest_closing_listing_first(self):
        res = self.client.get(reverse("listings:list"), {"sort": "long_term"})
        content = res.content.decode()
        self.assertLess(content.index("Long Term Car"), content.index("Closing Soon Car"))

    def test_an_unrecognized_sort_value_falls_back_to_the_default(self):
        res = self.client.get(reverse("listings:list"), {"sort": "nonsense"})
        content = res.content.decode()
        self.assertLess(content.index("Closing Soon Car"), content.index("Long Term Car"))


class HomeViewTests(TestCase):
    """listings:home ("/") -- the actual landing page, distinct from
    listings:list (the live-auctions list, now at /live/)."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000250"))
        MemberStanding.objects.create(user=self.seller)

    def test_anonymous_visitor_can_reach_it(self):
        res = self.client.get(reverse("listings:home"))
        self.assertEqual(res.status_code, 200)

    def test_shows_a_live_listing_in_the_teaser(self):
        Listing.objects.create(
            seller=self.seller, title="Teaser Car", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(hours=1), status="live",
        )
        res = self.client.get(reverse("listings:home"))
        self.assertContains(res, "Teaser Car")

    def test_shows_a_fallback_message_when_nothing_is_live(self):
        res = self.client.get(reverse("listings:home"))
        self.assertContains(res, "Nothing live right now")

    def test_a_closed_listing_never_appears_in_the_teaser(self):
        Listing.objects.create(
            seller=self.seller, title="Already Closed Car", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(hours=1), status="closed_unsold",
        )
        res = self.client.get(reverse("listings:home"))
        self.assertNotContains(res, "Already Closed Car")

    def test_shows_correct_live_and_sold_counts(self):
        Listing.objects.create(
            seller=self.seller, title="Live One", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(hours=1), status="live",
        )
        Listing.objects.create(
            seller=self.seller, title="Sold One", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(hours=1), status="closed_sold",
            winning_bid_amount=Decimal("150"),
        )
        res = self.client.get(reverse("listings:home"))
        self.assertEqual(res.context["live_count"], 1)
        self.assertEqual(res.context["sold_count"], 1)

    def test_nav_has_a_live_auctions_link_pointing_at_the_list_page(self):
        res = self.client.get(reverse("listings:home"))
        self.assertContains(res, reverse("listings:list"))


class MyWinsViewTests(TestCase):
    """listings:my_wins -- everything a member has actually won, with a
    per-win "next step" link that depends on settings.PAYMENT_MODE."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000240"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000241"))
        MemberStanding.objects.create(user=self.winner)
        self.won = Listing.objects.create(
            seller=self.seller, title="Won Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(days=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("250"),
            contact_released_at=timezone.now() - timedelta(days=1),
        )
        self.client.force_login(self.winner)

    def test_login_required(self):
        self.client.logout()
        res = self.client.get(reverse("listings:my_wins"))
        self.assertNotEqual(res.status_code, 200)

    def test_shows_a_won_listing(self):
        res = self.client.get(reverse("listings:my_wins"))
        self.assertContains(res, "Won Redline")
        self.assertContains(res, "250")

    def test_a_listing_someone_else_won_does_not_appear(self):
        bystander = _complete_profile(User.objects.create(phone="+919000000242"))
        MemberStanding.objects.create(user=bystander)
        self.client.force_login(bystander)

        res = self.client.get(reverse("listings:my_wins"))
        self.assertNotContains(res, "Won Redline")

    def test_a_listing_the_user_only_bid_on_but_did_not_win_does_not_appear(self):
        Listing.objects.create(
            seller=self.seller, title="Lost This One", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(days=1), status="closed_unsold",
        )
        res = self.client.get(reverse("listings:my_wins"))
        self.assertNotContains(res, "Lost This One")

    def test_direct_upi_mode_shows_a_pay_the_seller_link(self):
        res = self.client.get(reverse("listings:my_wins"))
        self.assertContains(res, "Pay the seller")
        self.assertContains(res, reverse("listings:contact_reveal", args=[self.won.public_id]))

    @override_settings(PAYMENT_MODE="escrow")
    def test_escrow_mode_shows_pay_now_when_payment_is_pending(self):
        from payments.models import Payment
        payment = Payment.objects.create(
            listing=self.won, winner=self.winner, seller=self.seller,
            amount_paise=25000, commission_paise=2500, processing_fee_paise=1250, payout_amount_paise=21250,
            status="payment_pending", payment_window_expires_at=timezone.now() + timedelta(hours=48),
        )
        res = self.client.get(reverse("listings:my_wins"))
        self.assertContains(res, "Pay now")
        self.assertContains(res, reverse("payments:status", args=[payment.public_id]))

    @override_settings(PAYMENT_MODE="escrow")
    def test_escrow_mode_shows_complete_when_payment_is_released(self):
        from payments.models import Payment
        Payment.objects.create(
            listing=self.won, winner=self.winner, seller=self.seller,
            amount_paise=25000, commission_paise=2500, processing_fee_paise=1250, payout_amount_paise=21250,
            status="released", payment_window_expires_at=timezone.now() + timedelta(hours=48),
        )
        res = self.client.get(reverse("listings:my_wins"))
        self.assertContains(res, "Complete")


class ListingViewsTests(TestCase):
    """HTTP-level checks -- unit tests prove the service logic is correct,
    these prove the actual pages render and route correctly, the gap a
    pure service-layer test suite can't cover on its own.

    Every URL here is built with reverse(), not a hand-typed string. This
    project mounts `listings` at the site root (see hotwheels_auction/urls.py
    and listings/urls.py -- "" -> listings:home is the real landing page,
    "live/" -> listings:list is the live-auctions list), not under a
    /listings/ prefix -- reverse() gets that right automatically and keeps
    these tests correct even if the URL prefix ever changes."""

    def setUp(self):
        """A live listing with a real seller, reused by most tests below.
        The seller gets a complete profile because several tests below
        force_login() as them on pages core.middleware.ProfileCompletionMiddleware
        gates -- an incomplete profile would redirect those requests away
        before they ever reached the view under test."""
        self.seller = _complete_profile(User.objects.create(phone="+919000000001"))
        MemberStanding.objects.create(user=self.seller)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Test Redline", description="desc", condition="moc",
            starting_price=Decimal("500"), min_increment=Decimal("50"),
            closing_time=timezone.now() + timedelta(hours=1), status="live",
        )

    def test_live_list_shows_live_listings(self):
        """listings:list (the live-auctions list) shows live listings by title."""
        res = self.client.get(reverse("listings:list"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Test Redline")

    def test_live_list_shows_a_placeholder_thumb_when_a_listing_has_no_photo(self):
        """self.listing has no ListingPhoto attached -- must render the
        placeholder box, not a broken <img> tag with an empty src."""
        res = self.client.get(reverse("listings:list"))
        self.assertContains(res, "card-thumb-placeholder")

    def test_live_list_shows_the_first_photo_as_a_thumbnail(self):
        ListingPhoto.objects.create(listing=self.listing, image=_fake_photo(), sort_order=0)
        res = self.client.get(reverse("listings:list"))
        self.assertContains(res, "card-thumb\"")
        self.assertNotContains(res, "card-thumb-placeholder")

    def test_live_list_shows_a_status_badge(self):
        res = self.client.get(reverse("listings:list"))
        self.assertContains(res, "status-badge")
        self.assertContains(res, "Live")

    def test_my_listings_shows_a_thumbnail_too(self):
        ListingPhoto.objects.create(listing=self.listing, image=_fake_photo(), sort_order=0)
        self.client.force_login(self.seller)
        res = self.client.get(reverse("listings:my_listings"))
        self.assertContains(res, "card-thumb\"")

    def test_listing_detail_renders(self):
        """A single listing's detail page loads and shows its title."""
        res = self.client.get(reverse("listings:detail", args=[self.listing.public_id]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Test Redline")

    def test_listing_detail_shows_the_sellers_display_name_not_their_phone(self):
        """Phone numbers are only ever meant to be shown to another member
        via listings:contact_reveal, and only after close -- the detail
        page (visible to anyone, anonymous included, at any time) must
        show the seller's display_name instead."""
        res = self.client.get(reverse("listings:detail", args=[self.listing.public_id]))
        self.assertContains(res, self.seller.display_name)
        self.assertNotContains(res, self.seller.phone)

    def test_current_bid_partial_renders(self):
        """The small htmx-polled fragment used for live bid updates renders
        on its own, independent of the full detail page."""
        res = self.client.get(reverse("listings:current_bid_partial", args=[self.listing.public_id]))
        self.assertEqual(res.status_code, 200)

    def test_bid_history_partial_renders_and_shows_a_bid(self):
        """The other htmx-polled fragment -- kept in sync with the current-
        bid one so a new bid shows up in the history table live too, not
        just in the top-line amount."""
        Bid.objects.create(listing=self.listing, bidder=self.seller, amount=Decimal("550"))
        res = self.client.get(reverse("listings:bid_history_partial", args=[self.listing.public_id]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "550")

    def test_bid_history_shows_the_bidders_display_name_not_their_phone(self):
        Bid.objects.create(listing=self.listing, bidder=self.seller, amount=Decimal("550"))
        res = self.client.get(reverse("listings:bid_history_partial", args=[self.listing.public_id]))
        self.assertContains(res, self.seller.display_name)
        self.assertNotContains(res, self.seller.phone)

    def test_submit_listing_requires_login(self):
        """An anonymous visitor hitting the submit-a-listing page gets
        redirected to log in, never sees the form."""
        res = self.client.get(reverse("listings:submit"))
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("accounts:request_otp"), res.url)

    def test_request_otp_page_renders(self):
        """Sanity check that the accounts app's own page is reachable from
        here too -- catches a broken cross-app URL include early."""
        res = self.client.get(reverse("accounts:request_otp"))
        self.assertEqual(res.status_code, 200)

    def test_admin_login_page_renders(self):
        """Confirms the admin site itself is mounted and its own templates
        render cleanly (this is what originally caught the staticfiles
        manifest bug -- admin's base template references {% static %} too)."""
        res = self.client.get("/admin/login/")
        self.assertEqual(res.status_code, 200)

    def test_contact_reveal_is_forbidden_before_close(self):
        """The listing is still live -- contact_released_at is null, so
        this must 404, never leak contact info before an auction closes."""
        self.client.force_login(self.seller)
        res = self.client.get(reverse("listings:contact_reveal", args=[self.listing.public_id]))
        self.assertEqual(res.status_code, 404)

    def test_contact_reveal_forbidden_for_an_uninvolved_user(self):
        """Even after close, someone who is neither the winner nor the
        seller must be refused (403), not just quietly shown nothing."""
        bystander = _complete_profile(User.objects.create(phone="+919000000099"))
        MemberStanding.objects.create(user=bystander)
        winner = _complete_profile(User.objects.create(phone="+919000000002"))
        MemberStanding.objects.create(user=winner)
        self.listing.status = "closed_sold"
        self.listing.winner = winner
        self.listing.winning_bid_amount = Decimal("600")
        self.listing.contact_released_at = timezone.now()
        self.listing.save()

        self.client.force_login(bystander)
        res = self.client.get(reverse("listings:contact_reveal", args=[self.listing.public_id]))
        self.assertEqual(res.status_code, 403)

    def test_contact_reveal_shown_to_winner_after_close(self):
        """The actual happy path: the winner, after close, sees the
        seller's phone number."""
        winner = _complete_profile(User.objects.create(phone="+919000000002"))
        MemberStanding.objects.create(user=winner)
        self.listing.status = "closed_sold"
        self.listing.winner = winner
        self.listing.winning_bid_amount = Decimal("600")
        self.listing.contact_released_at = timezone.now()
        self.listing.save()

        self.client.force_login(winner)
        res = self.client.get(reverse("listings:contact_reveal", args=[self.listing.public_id]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, self.seller.phone)

    def test_contact_reveal_shows_the_sellers_upi_id_to_the_winner_in_direct_upi_mode(self):
        """settings.PAYMENT_MODE defaults to "direct_upi" -- the buyer
        needs the seller's UPI ID to actually pay them, shown right here
        alongside the phone/WhatsApp contact info."""
        self.seller.upi_id = "seller@okhdfcbank"
        self.seller.save(update_fields=["upi_id"])
        winner = _complete_profile(User.objects.create(phone="+919000000003"))
        MemberStanding.objects.create(user=winner)
        self.listing.status = "closed_sold"
        self.listing.winner = winner
        self.listing.winning_bid_amount = Decimal("600")
        self.listing.contact_released_at = timezone.now()
        self.listing.save()

        self.client.force_login(winner)
        res = self.client.get(reverse("listings:contact_reveal", args=[self.listing.public_id]))
        self.assertContains(res, "seller@okhdfcbank")
        self.assertContains(res, 'class="upi-qr"')
        self.assertContains(res, "data:image/png;base64,")

    def test_contact_reveal_shows_a_fallback_note_when_the_seller_has_no_upi_id_yet(self):
        winner = _complete_profile(User.objects.create(phone="+919000000004"))
        MemberStanding.objects.create(user=winner)
        self.listing.status = "closed_sold"
        self.listing.winner = winner
        self.listing.winning_bid_amount = Decimal("600")
        self.listing.contact_released_at = timezone.now()
        self.listing.save()

        self.client.force_login(winner)
        res = self.client.get(reverse("listings:contact_reveal", args=[self.listing.public_id]))
        self.assertContains(res, "hasn't added a UPI ID yet")

    def test_contact_reveal_does_not_show_upi_section_to_the_seller(self):
        """Only the buyer needs to see a UPI ID to pay -- the seller
        doesn't need their own UPI ID displayed back at them."""
        winner = _complete_profile(User.objects.create(phone="+919000000005"))
        MemberStanding.objects.create(user=winner)
        self.seller.upi_id = "seller@okhdfcbank"
        self.seller.save(update_fields=["upi_id"])
        self.listing.status = "closed_sold"
        self.listing.winner = winner
        self.listing.winning_bid_amount = Decimal("600")
        self.listing.contact_released_at = timezone.now()
        self.listing.save()

        self.client.force_login(self.seller)
        res = self.client.get(reverse("listings:contact_reveal", args=[self.listing.public_id]))
        self.assertNotContains(res, "Pay the seller")


class CloseExpiredListingsTests(TestCase):
    """Tests for the close_expired_listings management command -- the
    scheduled job (run every minute in production) that determines a
    listing's winner once its closing_time has passed."""

    def setUp(self):
        """A seller and a bidder, reused by every test below."""
        self.seller = User.objects.create(phone="+911111111111")
        MemberStanding.objects.create(user=self.seller)
        self.bidder = User.objects.create(phone="+912222222222")
        MemberStanding.objects.create(user=self.bidder)

    def _listing(self, closing_time, status="live"):
        """Small helper: build a Listing with sensible defaults, only the
        two fields each test actually cares about (closing_time, status)
        need to be passed in explicitly."""
        return Listing.objects.create(
            seller=self.seller, title="test car", description="test",
            condition="moc", starting_price=Decimal("500"), min_increment=Decimal("50"),
            closing_time=closing_time, status=status,
        )

    def test_closes_a_due_listing_with_a_winner(self):
        """A live listing whose time is up, with a real bid on it, closes
        as sold, records the winner and amount, and -- under the default
        settings.PAYMENT_MODE ("direct_upi", see that setting's own
        comment) -- releases contact immediately, no Payment/Razorpay
        involved at all. See test_closes_a_due_listing_with_a_winner_in_escrow_mode
        below for the same test under PAYMENT_MODE="escrow"."""
        listing = self._listing(closing_time=timezone.now() - timedelta(minutes=1))
        Bid.objects.create(listing=listing, bidder=self.bidder, amount=Decimal("550"))

        call_command("close_expired_listings")

        listing.refresh_from_db()
        self.assertEqual(listing.status, "closed_sold")
        self.assertEqual(listing.winner_id, self.bidder.id)
        self.assertEqual(listing.winning_bid_amount, Decimal("550"))
        self.assertIsNotNone(listing.contact_released_at)

        from payments.models import Payment
        self.assertFalse(Payment.objects.filter(listing=listing).exists())

    def test_notifies_both_the_winner_and_the_seller(self):
        """Independent of PAYMENT_MODE -- "you won"/"it sold" is true
        regardless of how payment ends up happening."""
        from unittest.mock import patch
        listing = self._listing(closing_time=timezone.now() - timedelta(minutes=1))
        Bid.objects.create(listing=listing, bidder=self.bidder, amount=Decimal("550"))

        with patch("core.services.whatsapp_client.send_win_notification") as mock_win, \
             patch("core.services.whatsapp_client.send_sale_notification") as mock_sale:
            call_command("close_expired_listings")

        mock_win.assert_called_once_with(self.bidder.phone, listing_title=listing.title, amount="550.00")
        mock_sale.assert_called_once_with(self.seller.phone, listing_title=listing.title, amount="550.00")

    @override_settings(PAYMENT_MODE="escrow")
    def test_closes_a_due_listing_with_a_winner_in_escrow_mode(self):
        """Same close, under PAYMENT_MODE="escrow" -- contact is NOT
        released at close (Phase 2 behavior: contact only unlocks once
        payment is actually confirmed held, see
        payments.services.payment_service.confirm_payment), and a Payment
        starts instead."""
        from unittest.mock import patch
        listing = self._listing(closing_time=timezone.now() - timedelta(minutes=1))
        Bid.objects.create(listing=listing, bidder=self.bidder, amount=Decimal("550"))

        with patch("payments.services.payment_service.create_payment_link", return_value={"id": "plink_test", "short_url": "https://rzp.io/test"}):
            call_command("close_expired_listings")

        listing.refresh_from_db()
        self.assertEqual(listing.status, "closed_sold")
        self.assertIsNone(listing.contact_released_at)

        from payments.models import Payment
        self.assertTrue(Payment.objects.filter(listing=listing, status="payment_pending").exists())

    def test_closes_a_due_listing_with_no_bids_as_unsold(self):
        """No bids at all by closing time -> closed_unsold, no winner,
        nothing to release."""
        listing = self._listing(closing_time=timezone.now() - timedelta(minutes=1))

        call_command("close_expired_listings")

        listing.refresh_from_db()
        self.assertEqual(listing.status, "closed_unsold")
        self.assertIsNone(listing.winner_id)

    def test_leaves_a_not_yet_due_listing_alone(self):
        """A listing whose closing_time is still in the future must not be
        touched by this run."""
        listing = self._listing(closing_time=timezone.now() + timedelta(hours=1))

        call_command("close_expired_listings")

        listing.refresh_from_db()
        self.assertEqual(listing.status, "live")

    def test_leaves_an_already_closed_listing_alone(self):
        """Running the command again against an already-closed listing must
        not crash or try to re-process it (the command only ever looks at
        status="live" rows)."""
        listing = self._listing(closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold")

        call_command("close_expired_listings")

        listing.refresh_from_db()
        self.assertEqual(listing.status, "closed_sold")

    def test_contact_is_not_released_for_unsold_listings(self):
        """contact_released_at must stay null when there was no winner --
        there's nobody on the other end to reveal contact info to."""
        listing = self._listing(closing_time=timezone.now() - timedelta(minutes=1))

        call_command("close_expired_listings")

        listing.refresh_from_db()
        self.assertIsNone(listing.contact_released_at)


class AutoApprovalTests(TestCase):
    """_seller_is_trusted() and its effect inside submit_listing() --
    trusted sellers skip the pending_approval queue entirely."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000020"))
        MemberStanding.objects.create(user=self.seller)

    def _clean_prior_listing(self, status="live"):
        """A previous listing that already reached a status only reachable
        by passing review once -- counts toward this seller's trust."""
        return Listing.objects.create(
            seller=self.seller, title=f"prior listing {Listing.objects.count()}", description="d",
            condition="moc", starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(days=1), status=status,
        )

    def test_new_seller_with_no_history_is_not_trusted(self):
        self.assertFalse(_seller_is_trusted(self.seller))

    def test_seller_is_trusted_once_past_the_threshold(self):
        for _ in range(AUTO_APPROVE_MIN_CLEAN_LISTINGS):
            self._clean_prior_listing()
        self.assertTrue(_seller_is_trusted(self.seller))

    def test_one_short_of_the_threshold_is_not_trusted(self):
        for _ in range(AUTO_APPROVE_MIN_CLEAN_LISTINGS - 1):
            self._clean_prior_listing()
        self.assertFalse(_seller_is_trusted(self.seller))

    def test_a_warning_blocks_trust_even_past_the_threshold(self):
        for _ in range(AUTO_APPROVE_MIN_CLEAN_LISTINGS):
            self._clean_prior_listing()
        self.seller.standing.apply_warning()
        self.assertFalse(_seller_is_trusted(self.seller))

    def test_suspension_blocks_trust_even_past_the_threshold(self):
        for _ in range(AUTO_APPROVE_MIN_CLEAN_LISTINGS):
            self._clean_prior_listing()
        self.seller.standing.suspend(reason="testing")
        self.assertFalse(_seller_is_trusted(self.seller))

    def test_an_open_unresolved_report_alone_does_not_block_trust(self):
        """Only a resolved warn/suspend action (which mutates MemberStanding)
        counts -- an unactioned report by itself is unverified."""
        from moderation.models import Report
        for _ in range(AUTO_APPROVE_MIN_CLEAN_LISTINGS):
            self._clean_prior_listing()
        reporter = _complete_profile(User.objects.create(phone="+919000000021"))
        MemberStanding.objects.create(user=reporter)
        Report.objects.create(reporter=reporter, reported_user=self.seller, reason="other", details="unverified")
        self.assertTrue(_seller_is_trusted(self.seller))

    def test_submit_listing_auto_approves_a_trusted_seller(self):
        for _ in range(AUTO_APPROVE_MIN_CLEAN_LISTINGS):
            self._clean_prior_listing()
        form = ListingForm(data={
            "title": "New Redline", "description": "desc", "condition": "moc",
            "starting_price": "500", "min_increment": "50",
            "closing_time": timezone.localtime(timezone.now() + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M"),
        })
        self.assertTrue(form.is_valid(), form.errors)

        listing = submit_listing(seller=self.seller, form=form, photos=[_fake_photo()])

        self.assertEqual(listing.status, "live")
        self.assertIsNotNone(listing.approved_at)
        self.assertIsNone(listing.approved_by)


class ApproveRejectListingServiceTests(TestCase):
    """approve_listing()/reject_listing() -- the actions the staff review
    page (listings/views.py::pending_listings_view) calls."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000022"))
        MemberStanding.objects.create(user=self.seller)
        self.admin = User.objects.create(phone="+919000000023", is_staff=True)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Pending Car", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(days=1), status="pending_approval",
        )

    def test_approve_listing_makes_it_live_and_records_the_admin(self):
        approve_listing(listing=self.listing, admin_user=self.admin)

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "live")
        self.assertEqual(self.listing.approved_by_id, self.admin.id)
        self.assertIsNotNone(self.listing.approved_at)

    def test_reject_listing_cancels_it_and_records_the_reason(self):
        reject_listing(listing=self.listing, admin_user=self.admin, reason="Photos too blurry to verify condition.")

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "cancelled")
        self.assertEqual(self.listing.rejection_reason, "Photos too blurry to verify condition.")
        self.assertEqual(self.listing.approved_by_id, self.admin.id)


class PendingListingsViewTests(TestCase):
    """The staff-only review queue page and its approve/reject actions --
    gated with Django's own staff_member_required."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000024"))
        MemberStanding.objects.create(user=self.seller)
        self.member = _complete_profile(User.objects.create(phone="+919000000025"))
        MemberStanding.objects.create(user=self.member)
        self.admin = User.objects.create(phone="+919000000026", is_staff=True)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Needs Review", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(days=1), status="pending_approval",
        )

    def test_non_staff_member_cannot_reach_the_review_queue(self):
        self.client.force_login(self.member)
        res = self.client.get(reverse("listings:pending_review"))
        self.assertNotEqual(res.status_code, 200)

    def test_staff_can_view_the_review_queue(self):
        self.client.force_login(self.admin)
        res = self.client.get(reverse("listings:pending_review"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Needs Review")

    def test_staff_approving_from_the_queue_makes_it_live(self):
        self.client.force_login(self.admin)
        res = self.client.post(reverse("listings:approve_listing", args=[self.listing.pk]))
        self.assertEqual(res.status_code, 302)

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "live")

    def test_staff_rejecting_from_the_queue_records_the_reason(self):
        self.client.force_login(self.admin)
        res = self.client.post(reverse("listings:reject_listing", args=[self.listing.pk]), {"reason": "Duplicate listing."})
        self.assertEqual(res.status_code, 302)

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "cancelled")
        self.assertEqual(self.listing.rejection_reason, "Duplicate listing.")

    def test_non_staff_member_cannot_approve(self):
        """A denied request and a successful approve both redirect (302) --
        the real assertion is where it redirects to (admin login, not the
        review queue) and that the listing was never actually touched."""
        self.client.force_login(self.member)
        res = self.client.post(reverse("listings:approve_listing", args=[self.listing.pk]))
        self.assertIn("/admin/login/", res.url)

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "pending_approval")

    def test_approving_via_get_is_rejected_not_silently_executed(self):
        """Without @require_POST, a bare <img src="/listings/review/N/approve/">
        embedded anywhere would approve a listing the instant a logged-in
        staff member's browser loaded it -- Django's CSRF middleware never
        inspects GET requests at all, so a CSRF token wouldn't have helped.
        This is the regression test for that hole."""
        self.client.force_login(self.admin)
        res = self.client.get(reverse("listings:approve_listing", args=[self.listing.pk]))

        self.assertEqual(res.status_code, 405)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "pending_approval")

    def test_rejecting_via_get_is_rejected_not_silently_executed(self):
        self.client.force_login(self.admin)
        res = self.client.get(reverse("listings:reject_listing", args=[self.listing.pk]))

        self.assertEqual(res.status_code, 405)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "pending_approval")


class PhotoServiceTests(TestCase):
    """listings.services.photo_service.process_uploaded_photo -- every
    uploaded "photo" is treated as untrusted input, not a trusted image,
    regardless of what its filename or Content-Type claims."""

    def test_a_genuine_jpeg_is_accepted_and_reencoded(self):
        photo = _fake_photo(size=(40, 30), color="blue")

        result = process_uploaded_photo(photo)

        reopened = Image.open(io.BytesIO(result.read()))
        self.assertEqual(reopened.format, "JPEG")
        self.assertEqual(reopened.size, (40, 30))

    def test_oversized_upload_is_rejected_before_pillow_ever_opens_it(self):
        from .services.photo_service import MAX_UPLOAD_BYTES
        too_big = SimpleUploadedFile("big.jpg", b"x" * (MAX_UPLOAD_BYTES + 1), content_type="image/jpeg")

        with self.assertRaises(InvalidPhotoError):
            process_uploaded_photo(too_big)

    def test_a_file_that_is_not_really_an_image_is_rejected(self):
        """Proves the filename and the browser-supplied Content-Type are
        never trusted -- this claims to be a JPEG on both counts, but the
        bytes are plain text (standing in for e.g. an HTML/JS payload),
        and Pillow can't decode it as an image."""
        fake = SimpleUploadedFile("car.jpg", b"<script>alert(document.cookie)</script>", content_type="image/jpeg")

        with self.assertRaises(InvalidPhotoError):
            process_uploaded_photo(fake)

    def test_svg_is_rejected_outright(self):
        """SVG is the classic image-based XSS vector -- a browser that
        opens an SVG directly (not via <img>) executes a <script> inside
        it. Pillow can't decode SVG at all, so this is rejected by the
        same "must be a genuine raster image" check as any other
        non-image file, no special-casing needed."""
        evil_svg = SimpleUploadedFile(
            "car.svg",
            b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(1)</script></svg>',
            content_type="image/svg+xml",
        )

        with self.assertRaises(InvalidPhotoError):
            process_uploaded_photo(evil_svg)

    def test_exif_metadata_is_stripped(self):
        """EXIF can carry GPS location or free-text fields some older
        systems have been XSS'd through -- the output must carry none of
        the input's metadata, since it's re-encoded from decoded pixel
        data only, never copied from the original bytes."""
        image = Image.new("RGB", (20, 20), "green")
        exif = Image.Exif()
        exif[0x9286] = "a user-controlled comment field"  # UserComment tag
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", exif=exif.tobytes())
        photo_with_exif = SimpleUploadedFile("car.jpg", buffer.getvalue(), content_type="image/jpeg")

        result = process_uploaded_photo(photo_with_exif)

        reopened = Image.open(io.BytesIO(result.read()))
        self.assertFalse(reopened.getexif())

    def test_oversized_dimensions_are_downscaled_not_just_rejected(self):
        """The actual "compression" half of the ask -- a photo larger than
        MAX_OUTPUT_DIMENSION gets scaled down, not rejected outright."""
        from .services.photo_service import MAX_OUTPUT_DIMENSION
        large_photo = _fake_photo(size=(MAX_OUTPUT_DIMENSION + 400, MAX_OUTPUT_DIMENSION + 400))

        result = process_uploaded_photo(large_photo)

        reopened = Image.open(io.BytesIO(result.read()))
        self.assertLessEqual(max(reopened.size), MAX_OUTPUT_DIMENSION)

    def test_input_dimensions_beyond_the_cap_are_rejected(self):
        """MAX_INPUT_DIMENSION is checked from the header, before Pillow is
        ever asked to fully decode pixel data -- the guard against a
        decompression-bomb-style file (tiny on disk, enormous once
        decoded). Patches the constant down rather than constructing a
        genuinely huge image, which this test doesn't need to actually
        exercise the comparison itself."""
        from unittest.mock import patch
        photo = _fake_photo(size=(50, 50))

        with patch("listings.services.photo_service.MAX_INPUT_DIMENSION", 10):
            with self.assertRaises(InvalidPhotoError):
                process_uploaded_photo(photo)


class CompressForArchiveTests(TestCase):
    """listings.services.photo_service.compress_for_archive -- storage-cost
    housekeeping for OLD, ALREADY-STORED photos, distinct from
    process_uploaded_photo (which sanitizes untrusted input at upload
    time). This function trusts its input -- it's our own previously
    re-encoded JPEG, not a fresh upload."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000260"))
        MemberStanding.objects.create(user=self.seller)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Archive Test Car", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(days=40), status="closed_unsold",
        )

    def test_shrinks_a_large_photo_and_marks_it_compressed(self):
        from .services.photo_service import ARCHIVE_MAX_DIMENSION, compress_for_archive
        photo = ListingPhoto.objects.create(
            listing=self.listing, image=_fake_photo(size=(ARCHIVE_MAX_DIMENSION + 400, ARCHIVE_MAX_DIMENSION + 400)),
        )

        result = compress_for_archive(photo)

        self.assertTrue(result)
        photo.refresh_from_db()
        self.assertIsNotNone(photo.compressed_at)
        reopened = Image.open(photo.image)
        self.assertLessEqual(max(reopened.size), ARCHIVE_MAX_DIMENSION)

    def test_a_photo_already_small_enough_is_left_alone_but_still_marked(self):
        from .services.photo_service import compress_for_archive
        photo = ListingPhoto.objects.create(listing=self.listing, image=_fake_photo(size=(100, 100)))
        original_name = photo.image.name

        result = compress_for_archive(photo)

        self.assertFalse(result)
        photo.refresh_from_db()
        self.assertIsNotNone(photo.compressed_at)
        self.assertEqual(photo.image.name, original_name)


class CompressOldMediaCommandTests(TestCase):
    """The compress_old_media management command -- which photos it
    actually picks up, and which it deliberately leaves alone."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000261"))
        MemberStanding.objects.create(user=self.seller)

    def _listing(self, status, closing_time):
        return Listing.objects.create(
            seller=self.seller, title=f"Media Test {status}", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=closing_time, status=status,
        )

    def test_compresses_a_photo_on_an_old_closed_listing(self):
        from .services.photo_service import ARCHIVE_MAX_DIMENSION
        listing = self._listing("closed_unsold", timezone.now() - timedelta(days=40))
        photo = ListingPhoto.objects.create(
            listing=listing, image=_fake_photo(size=(ARCHIVE_MAX_DIMENSION + 400, ARCHIVE_MAX_DIMENSION + 400)),
        )

        call_command("compress_old_media")

        photo.refresh_from_db()
        self.assertIsNotNone(photo.compressed_at)

    def test_leaves_a_recently_closed_listings_photo_alone(self):
        listing = self._listing("closed_unsold", timezone.now() - timedelta(days=5))
        photo = ListingPhoto.objects.create(listing=listing, image=_fake_photo())

        call_command("compress_old_media")

        photo.refresh_from_db()
        self.assertIsNone(photo.compressed_at)

    def test_leaves_a_live_listings_photo_alone_regardless_of_age(self):
        listing = Listing.objects.create(
            seller=self.seller, title="Old But Live", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(days=1), status="live",
        )
        photo = ListingPhoto.objects.create(listing=listing, image=_fake_photo())

        call_command("compress_old_media")

        photo.refresh_from_db()
        self.assertIsNone(photo.compressed_at)

    def test_leaves_a_cancelled_listings_photo_alone(self):
        """cancelled listings are excluded entirely -- closing_time isn't a
        reliable age signal there (see the command's own docstring)."""
        listing = self._listing("cancelled", timezone.now() + timedelta(days=5))
        photo = ListingPhoto.objects.create(listing=listing, image=_fake_photo())

        call_command("compress_old_media")

        photo.refresh_from_db()
        self.assertIsNone(photo.compressed_at)

    def test_does_not_recompress_an_already_compressed_photo(self):
        listing = self._listing("closed_unsold", timezone.now() - timedelta(days=40))
        photo = ListingPhoto.objects.create(listing=listing, image=_fake_photo())
        photo.compressed_at = timezone.now() - timedelta(days=1)
        photo.save(update_fields=["compressed_at"])
        original_marker = photo.compressed_at

        call_command("compress_old_media")

        photo.refresh_from_db()
        self.assertEqual(photo.compressed_at, original_marker)


class WithdrawListingServiceTests(TestCase):
    """withdraw_listing() and Listing.can_be_withdrawn -- a seller pulling
    their own listing, and only when it's safe to (see the docstrings on
    both for the exact rule: within WITHDRAWAL_WINDOW of posting, zero
    bids so far)."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000040"))
        MemberStanding.objects.create(user=self.seller)
        self.bidder = _complete_profile(User.objects.create(phone="+919000000041"))
        MemberStanding.objects.create(user=self.bidder)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Have Second Thoughts", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(days=1), status="live",
        )

    def test_seller_can_withdraw_within_the_window_with_no_bids(self):
        withdraw_listing(listing=self.listing, seller=self.seller)

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "cancelled")
        self.assertIsNotNone(self.listing.withdrawn_at)

    def test_cannot_withdraw_once_a_bid_exists(self):
        """The trust rule, not a technical one -- pulling a listing that
        already has a real bid on it would burn whoever bid in good faith."""
        Bid.objects.create(listing=self.listing, bidder=self.bidder, amount=Decimal("150"))
        self.listing.bid_count = 1
        self.listing.save(update_fields=["bid_count"])

        with self.assertRaises(ListingWithdrawalError):
            withdraw_listing(listing=self.listing, seller=self.seller)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "live")

    def test_cannot_withdraw_after_the_window_has_passed(self):
        self.listing.created_at = timezone.now() - WITHDRAWAL_WINDOW - timedelta(minutes=1)
        self.listing.save(update_fields=["created_at"])

        with self.assertRaises(ListingWithdrawalError):
            withdraw_listing(listing=self.listing, seller=self.seller)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "live")

    def test_cannot_withdraw_someone_elses_listing(self):
        with self.assertRaises(ListingWithdrawalError):
            withdraw_listing(listing=self.listing, seller=self.bidder)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "live")

    def test_cannot_withdraw_an_already_closed_listing(self):
        self.listing.status = "closed_unsold"
        self.listing.save(update_fields=["status"])

        with self.assertRaises(ListingWithdrawalError):
            withdraw_listing(listing=self.listing, seller=self.seller)


class WithdrawListingViewTests(TestCase):
    """The "Withdraw" button on my_listings.html end-to-end."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000042"))
        MemberStanding.objects.create(user=self.seller)
        self.other_member = _complete_profile(User.objects.create(phone="+919000000043"))
        MemberStanding.objects.create(user=self.other_member)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Have Second Thoughts", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(days=1), status="live",
        )

    def test_seller_withdrawing_redirects_to_my_listings_and_updates_status(self):
        self.client.force_login(self.seller)
        res = self.client.post(reverse("listings:withdraw_listing", args=[self.listing.public_id]))

        self.assertRedirects(res, reverse("listings:my_listings"))
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "cancelled")

    def test_withdrawing_via_get_is_rejected_not_silently_executed(self):
        """Same CSRF-via-GET hole as approve/reject -- a plain <img> tag
        pointed at this URL would otherwise withdraw the listing the
        instant the seller's own browser loaded it, no click needed."""
        self.client.force_login(self.seller)
        res = self.client.get(reverse("listings:withdraw_listing", args=[self.listing.public_id]))

        self.assertEqual(res.status_code, 405)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "live")

    def test_another_member_cannot_withdraw_someone_elses_listing(self):
        self.client.force_login(self.other_member)
        res = self.client.post(reverse("listings:withdraw_listing", args=[self.listing.public_id]))

        self.assertRedirects(res, reverse("listings:my_listings"))
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "live")

    def test_withdraw_requires_login(self):
        res = self.client.post(reverse("listings:withdraw_listing", args=[self.listing.public_id]))
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("accounts:request_otp"), res.url)


class RevokeListingServiceTests(TestCase):
    """revoke_listing() -- the admin safety valve for a listing that's
    already live, including one that auto-approved and was never
    manually reviewed at all."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000110"))
        MemberStanding.objects.create(user=self.seller)
        self.bidder = _complete_profile(User.objects.create(phone="+919000000111"))
        MemberStanding.objects.create(user=self.bidder)
        self.admin = User.objects.create(phone="+919000000112", is_staff=True)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Suspicious Listing", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(days=1), status="live",
        )

    def test_revoking_cancels_it_and_records_who_and_why(self):
        revoke_listing(listing=self.listing, admin_user=self.admin, reason="Suspected counterfeit.")

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "cancelled")
        self.assertEqual(self.listing.rejection_reason, "Suspected counterfeit.")
        self.assertEqual(self.listing.approved_by_id, self.admin.id)
        self.assertIsNotNone(self.listing.revoked_at)

    def test_cannot_revoke_a_pending_listing(self):
        """reject_listing is the tool for that -- this one exists
        specifically for listings that already went live."""
        self.listing.status = "pending_approval"
        self.listing.save(update_fields=["status"])

        with self.assertRaises(ListingRevocationError):
            revoke_listing(listing=self.listing, admin_user=self.admin)

    def test_cannot_revoke_an_already_closed_listing(self):
        self.listing.status = "closed_unsold"
        self.listing.save(update_fields=["status"])

        with self.assertRaises(ListingRevocationError):
            revoke_listing(listing=self.listing, admin_user=self.admin)

    def test_existing_bids_are_preserved_not_deleted(self):
        Bid.objects.create(listing=self.listing, bidder=self.bidder, amount=Decimal("150"))

        revoke_listing(listing=self.listing, admin_user=self.admin, reason="Test")

        self.assertEqual(Bid.objects.filter(listing=self.listing).count(), 1)


class RevokeListingViewTests(TestCase):
    """The staff-only "Revoke" button on the listing detail page."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000113"))
        MemberStanding.objects.create(user=self.seller)
        self.member = _complete_profile(User.objects.create(phone="+919000000114"))
        MemberStanding.objects.create(user=self.member)
        self.admin = User.objects.create(phone="+919000000115", is_staff=True)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Suspicious Listing", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(days=1), status="live",
        )

    def test_staff_can_revoke_a_live_listing(self):
        self.client.force_login(self.admin)
        res = self.client.post(reverse("listings:revoke_listing", args=[self.listing.public_id]), {"reason": "Test reason"})

        self.assertRedirects(res, reverse("listings:detail", args=[self.listing.public_id]))
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "cancelled")
        self.assertIsNotNone(self.listing.revoked_at)

    def test_non_staff_cannot_revoke(self):
        self.client.force_login(self.member)
        res = self.client.post(reverse("listings:revoke_listing", args=[self.listing.public_id]))

        self.assertIn("/admin/login/", res.url)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "live")

    def test_revoking_via_get_is_rejected_not_silently_executed(self):
        self.client.force_login(self.admin)
        res = self.client.get(reverse("listings:revoke_listing", args=[self.listing.public_id]))

        self.assertEqual(res.status_code, 405)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "live")

    def test_my_listings_shows_the_revoke_reason_and_distinguishes_it_from_withdrawal(self):
        revoke_listing(listing=self.listing, admin_user=self.admin, reason="Suspected counterfeit.")

        self.client.force_login(self.seller)
        res = self.client.get(reverse("listings:my_listings"))

        self.assertContains(res, "Revoked by an admin")
        self.assertContains(res, "Suspected counterfeit.")
        self.assertNotContains(res, "You withdrew this listing")


class PresenceServiceTests(TestCase):
    """listings.services.presence_service.record_and_count_viewers -- the
    approximate "N people viewing this listing" counter."""

    def setUp(self):
        """The cache isn't part of TestCase's per-test transaction rollback
        -- Django's LocMemCache persists across the whole test run in the
        same process, so without this, state from one test method could
        leak into the next."""
        cache.clear()

    def test_a_single_viewer_counts_as_one(self):
        count = record_and_count_viewers(listing_id=101, viewer_key="user:1")
        self.assertEqual(count, 1)

    def test_distinct_viewers_are_each_counted(self):
        record_and_count_viewers(listing_id=102, viewer_key="user:1")
        count = record_and_count_viewers(listing_id=102, viewer_key="user:2")
        self.assertEqual(count, 2)

    def test_the_same_viewer_polling_again_does_not_double_count(self):
        record_and_count_viewers(listing_id=103, viewer_key="user:1")
        count = record_and_count_viewers(listing_id=103, viewer_key="user:1")
        self.assertEqual(count, 1)

    def test_a_viewer_not_seen_within_the_window_is_pruned(self):
        """Nobody sends an explicit "I left the page" signal -- presence
        expires purely by not polling again within PRESENCE_WINDOW_SECONDS."""
        from unittest.mock import patch
        with patch(
            "listings.services.presence_service.time",
            side_effect=[1000.0, 1000.0 + PRESENCE_WINDOW_SECONDS + 5],
        ):
            record_and_count_viewers(listing_id=104, viewer_key="user:1")
            count = record_and_count_viewers(listing_id=104, viewer_key="user:2")
        self.assertEqual(count, 1)

    def test_different_listings_are_tracked_independently(self):
        record_and_count_viewers(listing_id=105, viewer_key="user:1")
        count_on_other_listing = record_and_count_viewers(listing_id=106, viewer_key="user:1")
        self.assertEqual(count_on_other_listing, 1)


class ViewerCountDisplayTests(TestCase):
    """The "N people viewing now" text on the listing detail page -- only
    shows once there's genuinely more than one distinct viewer, since
    "1 person viewing" is just you and isn't useful to show."""

    def setUp(self):
        cache.clear()  # see PresenceServiceTests.setUp for why
        self.seller = _complete_profile(User.objects.create(phone="+919000000050"))
        MemberStanding.objects.create(user=self.seller)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Popular Listing", description="d", condition="moc",
            starting_price=Decimal("500"), min_increment=Decimal("50"),
            closing_time=timezone.now() + timedelta(hours=1), status="live",
        )

    def test_not_shown_for_a_single_viewer(self):
        res = self.client.get(reverse("listings:detail", args=[self.listing.public_id]), REMOTE_ADDR="10.0.0.1")
        self.assertNotContains(res, "people viewing now")

    def test_shown_once_a_second_distinct_viewer_polls(self):
        self.client.get(reverse("listings:detail", args=[self.listing.public_id]), REMOTE_ADDR="10.0.0.1")

        second_viewer = self.client_class()
        res = second_viewer.get(reverse("listings:detail", args=[self.listing.public_id]), REMOTE_ADDR="10.0.0.2")

        self.assertContains(res, "2 people viewing now")


class CloseListingIfDueServiceTests(TestCase):
    """close_listing_if_due() -- CloseExpiredListingsTests already
    exercises this indirectly (it now backs the bulk management command),
    these check its own direct return-value contract."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000060"))
        MemberStanding.objects.create(user=self.seller)
        self.bidder = _complete_profile(User.objects.create(phone="+919000000061"))
        MemberStanding.objects.create(user=self.bidder)

    def _listing(self, closing_time, status="live"):
        return Listing.objects.create(
            seller=self.seller, title="test car", description="test",
            condition="moc", starting_price=Decimal("500"), min_increment=Decimal("50"),
            closing_time=closing_time, status=status,
        )

    def test_returns_closed_sold_and_sets_the_winner(self):
        """Under the default PAYMENT_MODE ("direct_upi"), closing never
        touches Razorpay at all, so no mock is needed here -- see
        listings.tests.CloseExpiredListingsTests for the mode-specific
        contact/Payment assertions this test doesn't duplicate."""
        listing = self._listing(timezone.now() - timedelta(minutes=1))
        Bid.objects.create(listing=listing, bidder=self.bidder, amount=Decimal("550"))

        outcome = close_listing_if_due(listing_id=listing.id)

        self.assertEqual(outcome, "closed_sold")
        listing.refresh_from_db()
        self.assertEqual(listing.status, "closed_sold")
        self.assertEqual(listing.winner_id, self.bidder.id)

    def test_returns_closed_unsold_with_no_bids(self):
        listing = self._listing(timezone.now() - timedelta(minutes=1))

        outcome = close_listing_if_due(listing_id=listing.id)

        self.assertEqual(outcome, "closed_unsold")
        listing.refresh_from_db()
        self.assertEqual(listing.status, "closed_unsold")

    def test_returns_none_for_a_listing_not_yet_due(self):
        listing = self._listing(timezone.now() + timedelta(hours=1))

        self.assertIsNone(close_listing_if_due(listing_id=listing.id))
        listing.refresh_from_db()
        self.assertEqual(listing.status, "live")

    def test_returns_none_for_an_already_closed_listing(self):
        listing = self._listing(timezone.now() - timedelta(minutes=1), status="closed_sold")
        self.assertIsNone(close_listing_if_due(listing_id=listing.id))


class SelfHealingClosedListingTests(TestCase):
    """The actual bug this was written to fix: a listing whose
    closing_time has passed must never keep showing as "Live" just
    because the close_expired_listings cron hasn't run yet -- every page
    that shows a listing has to self-heal it on read instead."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000070"))
        MemberStanding.objects.create(user=self.seller)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Overdue Listing", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=5), status="live",
        )

    def test_live_list_does_not_list_an_overdue_listing_as_live(self):
        res = self.client.get(reverse("listings:list"))

        self.assertNotContains(res, "Overdue Listing")
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "closed_unsold")

    def test_detail_page_self_heals_and_shows_the_closed_status(self):
        res = self.client.get(reverse("listings:detail", args=[self.listing.public_id]))

        self.assertContains(res, "status-closed_unsold")
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "closed_unsold")

    def test_current_bid_partial_self_heals_the_listing_too(self):
        self.client.get(reverse("listings:current_bid_partial", args=[self.listing.public_id]))
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "closed_unsold")

    def test_bid_history_partial_self_heals_the_listing_too(self):
        self.client.get(reverse("listings:bid_history_partial", args=[self.listing.public_id]))
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "closed_unsold")


class CloseAllDueListingsLimitTests(TestCase):
    """close_all_due_listings(limit=...) -- caps how many listings the
    LAZY (per-request, from listing_list_view) call closes in one go, so a
    large backlog (e.g. the cron having been down for a while) can't make
    one visitor's homepage load close everything serially. The management
    command still calls this with no limit -- it's a scheduled job, not
    a request, it's supposed to fully catch up."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000075"))
        MemberStanding.objects.create(user=self.seller)
        for i in range(5):
            Listing.objects.create(
                seller=self.seller, title=f"Overdue {i}", description="d", condition="moc",
                starting_price=Decimal("100"), min_increment=Decimal("10"),
                closing_time=timezone.now() - timedelta(minutes=5), status="live",
            )

    def test_limit_caps_how_many_get_closed_in_one_call(self):
        closed_sold, closed_unsold = close_all_due_listings(limit=2)

        self.assertEqual(closed_sold + closed_unsold, 2)
        self.assertEqual(Listing.objects.filter(status="live").count(), 3)

    def test_no_limit_closes_the_whole_backlog(self):
        closed_sold, closed_unsold = close_all_due_listings()

        self.assertEqual(closed_sold + closed_unsold, 5)
        self.assertEqual(Listing.objects.filter(status="live").count(), 0)


class TimeWithMsFilterTests(TestCase):
    """listings.templatetags.listing_extras.time_with_ms -- millisecond
    precision for the bid history table, where second (or even minute)
    resolution can leave "who bid first" genuinely ambiguous."""

    def test_formats_with_exactly_three_millisecond_digits(self):
        from datetime import datetime

        from .templatetags.listing_extras import time_with_ms
        moment = timezone.make_aware(datetime(2026, 8, 7, 10, 5, 23, 456000))

        formatted = time_with_ms(moment)

        self.assertIn("23.456", formatted)

    def test_pads_microseconds_under_100_to_three_digits(self):
        """.005 not .5 -- a naive microsecond//1000 without zero-padding
        would render 5 milliseconds as ".5", silently losing precision
        in how it reads even though the underlying value is correct."""
        from datetime import datetime

        from .templatetags.listing_extras import time_with_ms
        moment = timezone.make_aware(datetime(2026, 8, 7, 10, 5, 23, 5000))

        formatted = time_with_ms(moment)

        self.assertIn("23.005", formatted)

    def test_none_returns_an_empty_string_not_an_error(self):
        from .templatetags.listing_extras import time_with_ms
        self.assertEqual(time_with_ms(None), "")


class PriceValidatorTests(TestCase):
    """Listing.starting_price/min_increment now require a positive value
    -- see close_listing_if_due's comment on why a zero/negative
    min_increment would break the "ties can't happen" invariant the
    winner-determination logic relies on."""

    def _form_data(self, **overrides):
        data = {
            "title": "Test", "description": "desc", "condition": "moc",
            "starting_price": "500", "min_increment": "50",
            "closing_time": timezone.localtime(timezone.now() + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M"),
        }
        data.update(overrides)
        return data

    def test_zero_min_increment_is_rejected(self):
        form = ListingForm(data=self._form_data(min_increment="0"))
        self.assertFalse(form.is_valid())
        self.assertIn("min_increment", form.errors)

    def test_negative_starting_price_is_rejected(self):
        form = ListingForm(data=self._form_data(starting_price="-10"))
        self.assertFalse(form.is_valid())
        self.assertIn("starting_price", form.errors)

    def test_a_normal_positive_price_is_accepted(self):
        form = ListingForm(data=self._form_data())
        self.assertTrue(form.is_valid(), form.errors)


class WinnerTiebreakTests(TestCase):
    """close_listing_if_due()'s winner query orders by (-amount, created_at)
    -- earliest bid wins a tie. Ties can't happen through the normal
    place_bid() path (see the comment in listing_service.py), so this
    constructs one directly via the ORM to prove the tiebreak comparator
    itself is correct, independent of whether a tie can occur in practice."""

    def test_the_earlier_of_two_tied_bids_wins(self):
        seller = _complete_profile(User.objects.create(phone="+919000000080"))
        MemberStanding.objects.create(user=seller)
        earlier_bidder = _complete_profile(User.objects.create(phone="+919000000081"))
        MemberStanding.objects.create(user=earlier_bidder)
        later_bidder = _complete_profile(User.objects.create(phone="+919000000082"))
        MemberStanding.objects.create(user=later_bidder)

        listing = Listing.objects.create(
            seller=seller, title="Tied Bids", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="live",
        )
        later_bid = Bid.objects.create(listing=listing, bidder=later_bidder, amount=Decimal("200"))
        earlier_bid = Bid.objects.create(listing=listing, bidder=earlier_bidder, amount=Decimal("200"))
        # Both created "now" via auto_now_add -- force an explicit order so
        # the test doesn't depend on how fast these two lines executed.
        Bid.objects.filter(pk=earlier_bid.pk).update(created_at=timezone.now() - timedelta(seconds=5))
        Bid.objects.filter(pk=later_bid.pk).update(created_at=timezone.now())

        close_listing_if_due(listing_id=listing.id)

        listing.refresh_from_db()
        self.assertEqual(listing.winner_id, earlier_bidder.id)


class ClosedListingsViewTests(TestCase):
    """The staff-only auction results page -- closed listings, winners,
    and the full bid history behind each one."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000090"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000091"))
        MemberStanding.objects.create(user=self.winner)
        self.member = _complete_profile(User.objects.create(phone="+919000000092"))
        MemberStanding.objects.create(user=self.member)
        self.admin = User.objects.create(phone="+919000000093", is_staff=True)

        self.sold_listing = Listing.objects.create(
            seller=self.seller, title="Sold Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(days=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("150"),
            contact_released_at=timezone.now() - timedelta(days=1),
        )
        Bid.objects.create(listing=self.sold_listing, bidder=self.winner, amount=Decimal("150"))

    def test_non_staff_cannot_reach_the_results_page(self):
        self.client.force_login(self.member)
        res = self.client.get(reverse("listings:closed_results"))
        self.assertNotEqual(res.status_code, 200)

    def test_staff_sees_the_winner_and_amount(self):
        self.client.force_login(self.admin)
        res = self.client.get(reverse("listings:closed_results"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Sold Redline")
        self.assertContains(res, self.winner.display_name)
        self.assertContains(res, "150")

    def test_staff_sees_the_full_bid_history_with_phone_numbers(self):
        """Unlike every member-facing page, this staff-only page is the
        deliberate exception that shows real phone numbers -- an admin
        resolving a dispute needs real contact info."""
        self.client.force_login(self.admin)
        res = self.client.get(reverse("listings:closed_results"))
        self.assertContains(res, self.winner.phone)

    def test_a_live_listing_does_not_appear_on_the_results_page(self):
        Listing.objects.create(
            seller=self.seller, title="Still Live", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(hours=1), status="live",
        )
        self.client.force_login(self.admin)
        res = self.client.get(reverse("listings:closed_results"))
        self.assertNotContains(res, "Still Live")


class ClosedListingsSearchTests(TestCase):
    """?q= search and ?status= filter on the staff results page --
    listings_view.closed_listings_view's docstring for exactly what's
    searched and why the query count can't grow with result size."""

    def setUp(self):
        self.admin = User.objects.create(phone="+919000000094", is_staff=True)
        self.seller = _complete_profile(User.objects.create(phone="+919000000095"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000096"))
        MemberStanding.objects.create(user=self.winner)
        # _complete_profile() gives every user the identical "Test User"
        # name -- a distinct first name here is what makes
        # test_search_by_winner_name actually distinguish "search by
        # winner" from "search by seller" instead of matching both.
        self.winner.first_name = "Priya"
        self.winner.save(update_fields=["first_name"])

        self.sold = Listing.objects.create(
            seller=self.seller, title="Twin Mill Custom", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(days=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("150"),
            contact_released_at=timezone.now() - timedelta(days=1),
        )
        Bid.objects.create(listing=self.sold, bidder=self.winner, amount=Decimal("150"))

        self.unsold = Listing.objects.create(
            seller=self.seller, title="Beach Bomb Rough", description="d", condition="loose_played",
            starting_price=Decimal("50"), min_increment=Decimal("5"),
            closing_time=timezone.now() - timedelta(days=1), status="closed_unsold",
        )

        self.client.force_login(self.admin)

    def _get(self, **params):
        return self.client.get(reverse("listings:closed_results"), params)

    def test_search_by_title_fragment_is_case_insensitive(self):
        res = self._get(q="twin mill")
        self.assertContains(res, "Twin Mill Custom")
        self.assertNotContains(res, "Beach Bomb Rough")

    def test_search_by_seller_phone(self):
        res = self._get(q=self.seller.phone)
        self.assertContains(res, "Twin Mill Custom")
        self.assertContains(res, "Beach Bomb Rough")

    def test_search_by_winner_name(self):
        res = self._get(q=self.winner.first_name)
        self.assertContains(res, "Twin Mill Custom")
        self.assertNotContains(res, "Beach Bomb Rough")

    def test_search_by_reference_number(self):
        """The listing's own id, shown on the page as "Ref #" -- this
        system has no separate per-bid number, the closed listing IS what
        a caller referencing "my bid" actually means."""
        res = self._get(q=str(self.sold.id))
        self.assertContains(res, "Twin Mill Custom")
        self.assertNotContains(res, "Beach Bomb Rough")

    def test_reference_number_search_does_not_also_match_a_phone_substring(self):
        """Regression test: a purely-numeric query used to ALSO feed
        seller/winner phone icontains, so searching a Ref # could
        false-positive match any unrelated listing whose phone number
        happened to contain those same digits anywhere -- essentially
        guaranteed noise given real phone numbers are 12 digits long. A
        digit-only query must mean "look up this exact Ref #", nothing
        else."""
        noise_digits = self.seller.phone.lstrip("+")[:6]
        res = self._get(q=noise_digits)
        self.assertNotContains(res, "Twin Mill Custom")
        self.assertNotContains(res, "Beach Bomb Rough")

    def test_search_with_no_matches_shows_the_empty_state(self):
        res = self._get(q="no such listing exists")
        self.assertContains(res, "No closed auctions match that search.")

    def test_status_filter_sold_only(self):
        res = self._get(status="closed_sold")
        self.assertContains(res, "Twin Mill Custom")
        self.assertNotContains(res, "Beach Bomb Rough")

    def test_status_filter_unsold_only(self):
        res = self._get(status="closed_unsold")
        self.assertNotContains(res, "Twin Mill Custom")
        self.assertContains(res, "Beach Bomb Rough")

    def test_search_and_status_filter_combine(self):
        res = self._get(q=self.seller.phone, status="closed_unsold")
        self.assertNotContains(res, "Twin Mill Custom")
        self.assertContains(res, "Beach Bomb Rough")

    def test_query_count_does_not_grow_with_result_size(self):
        """The actual N+1 proof: query count with one small result set must
        equal query count with a much larger one. If select_related/
        prefetch_related were ever accidentally dropped (e.g. someone
        "simplifies" the queryset later), this is what would catch it --
        not a code read, an assertion that fails."""
        with CaptureQueriesContext(connection) as small:
            self.client.get(reverse("listings:closed_results"))
        small_count = len(small.captured_queries)

        # Blow the result set up: 10 more closed, sold listings, each with
        # 3 bids of their own -- if bidder/seller/winner access or the bid
        # history were ever N+1, query count would scale with this.
        for i in range(10):
            extra_seller = _complete_profile(User.objects.create(phone=f"+9190000001{i:02d}"))
            MemberStanding.objects.create(user=extra_seller)
            extra_winner = _complete_profile(User.objects.create(phone=f"+9190000002{i:02d}"))
            MemberStanding.objects.create(user=extra_winner)
            extra_listing = Listing.objects.create(
                seller=extra_seller, title=f"Extra Listing {i}", description="d", condition="moc",
                starting_price=Decimal("100"), min_increment=Decimal("10"),
                closing_time=timezone.now() - timedelta(days=1), status="closed_sold",
                winner=extra_winner, winning_bid_amount=Decimal("200"),
                contact_released_at=timezone.now() - timedelta(days=1),
            )
            for j in range(3):
                bidder = _complete_profile(User.objects.create(phone=f"+9190000003{i:02d}{j}"))
                MemberStanding.objects.create(user=bidder)
                Bid.objects.create(listing=extra_listing, bidder=bidder, amount=Decimal(100 + j))

        with CaptureQueriesContext(connection) as large:
            self.client.get(reverse("listings:closed_results"))
        large_count = len(large.captured_queries)

        self.assertEqual(
            small_count, large_count,
            f"Query count grew from {small_count} (2 listings) to {large_count} (12 listings) -- "
            f"this is an N+1, the page is issuing one extra query per row somewhere.",
        )


class PastAuctionsViewTests(TestCase):
    """The PUBLIC results page (listings:past_auctions) -- everything
    ClosedListingsSearchTests checks for the staff-only version, minus the
    two things that page deliberately doesn't expose: phone numbers and
    the numeric reference number (see past_auctions_view's docstring)."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000097"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000098"))
        MemberStanding.objects.create(user=self.winner)

        self.sold = Listing.objects.create(
            seller=self.seller, title="Twin Mill Custom", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(days=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("150"),
            contact_released_at=timezone.now() - timedelta(days=1),
        )
        Bid.objects.create(listing=self.sold, bidder=self.winner, amount=Decimal("150"))

        self.unsold = Listing.objects.create(
            seller=self.seller, title="Beach Bomb Rough", description="d", condition="loose_played",
            starting_price=Decimal("50"), min_increment=Decimal("5"),
            closing_time=timezone.now() - timedelta(days=1), status="closed_unsold",
        )

    def _get(self, **params):
        return self.client.get(reverse("listings:past_auctions"), params)

    def test_anonymous_visitor_can_reach_the_page(self):
        res = self._get()
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Twin Mill Custom")
        self.assertContains(res, "Beach Bomb Rough")

    def test_never_shows_a_phone_number(self):
        res = self._get()
        self.assertNotContains(res, self.seller.phone)
        self.assertNotContains(res, self.winner.phone)

    def test_never_shows_the_sequential_reference_number(self):
        """The staff-only page shows "Ref #{{ listing.id }}" -- the public
        page must never leak that plain sequential id, only the
        non-enumerable confirmation_code (a UUID prefix)."""
        res = self._get()
        self.assertNotContains(res, f"Ref #{self.sold.id}")
        self.assertContains(res, self.sold.confirmation_code)

    def test_does_not_show_bid_history_inline_but_links_to_the_detail_page(self):
        """Bid history moved off this list page onto the listing's own
        detail page (clicking the card) -- too much weight per card to
        render inline for every closed auction on one page."""
        res = self._get()
        self.assertNotContains(res, "Placed at")
        self.assertContains(res, "View full bid history")
        self.assertContains(res, reverse("listings:detail", args=[self.sold.public_id]))

    def test_the_detail_page_still_shows_the_full_bid_history_for_a_closed_listing(self):
        res = self.client.get(reverse("listings:detail", args=[self.sold.public_id]))
        self.assertContains(res, "150")
        self.assertContains(res, self.winner.display_name)

    def test_a_live_listing_does_not_appear(self):
        Listing.objects.create(
            seller=self.seller, title="Still Live", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() + timedelta(hours=1), status="live",
        )
        res = self._get()
        self.assertNotContains(res, "Still Live")

    def test_search_by_title_is_case_insensitive(self):
        res = self._get(q="twin mill")
        self.assertContains(res, "Twin Mill Custom")
        self.assertNotContains(res, "Beach Bomb Rough")

    def test_search_does_not_match_on_phone_number(self):
        """Proves the "title only" restriction actually holds -- unlike
        the staff page, searching a phone number here must find nothing,
        not quietly fall back to matching seller/winner."""
        res = self._get(q=self.seller.phone)
        self.assertContains(res, "No past auctions match that search.")

    def test_shows_a_placeholder_thumb_when_a_listing_has_no_photo(self):
        res = self._get()
        self.assertContains(res, "card-thumb-placeholder")

    def test_shows_the_first_photo_as_a_thumbnail(self):
        ListingPhoto.objects.create(listing=self.sold, image=_fake_photo(), sort_order=0)
        res = self._get()
        self.assertContains(res, "card-thumb\"")

    def test_nav_link_is_visible_to_an_anonymous_visitor(self):
        res = self.client.get(reverse("listings:list"))
        self.assertContains(res, reverse("listings:past_auctions"))

    def test_query_count_does_not_grow_with_result_size(self):
        with CaptureQueriesContext(connection) as small:
            self._get()
        small_count = len(small.captured_queries)

        for i in range(10):
            extra_seller = _complete_profile(User.objects.create(phone=f"+9190000004{i:02d}"))
            MemberStanding.objects.create(user=extra_seller)
            extra_winner = _complete_profile(User.objects.create(phone=f"+9190000005{i:02d}"))
            MemberStanding.objects.create(user=extra_winner)
            extra_listing = Listing.objects.create(
                seller=extra_seller, title=f"Extra Listing {i}", description="d", condition="moc",
                starting_price=Decimal("100"), min_increment=Decimal("10"),
                closing_time=timezone.now() - timedelta(days=1), status="closed_sold",
                winner=extra_winner, winning_bid_amount=Decimal("200"),
                contact_released_at=timezone.now() - timedelta(days=1),
            )
            ListingPhoto.objects.create(listing=extra_listing, image=_fake_photo(), sort_order=0)
            for j in range(3):
                bidder = _complete_profile(User.objects.create(phone=f"+9190000006{i:02d}{j}"))
                MemberStanding.objects.create(user=bidder)
                Bid.objects.create(listing=extra_listing, bidder=bidder, amount=Decimal(100 + j))

        with CaptureQueriesContext(connection) as large:
            self._get()
        large_count = len(large.captured_queries)

        self.assertEqual(
            small_count, large_count,
            f"Query count grew from {small_count} (2 listings) to {large_count} (12 listings) -- "
            f"this is an N+1 on the public page.",
        )
