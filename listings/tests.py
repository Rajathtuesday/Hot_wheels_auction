# listings/tests.py
import io
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import MemberStanding, User
from bidding.models import Bid
from .forms import ListingForm
from .models import WITHDRAWAL_WINDOW, Listing
from .services.listing_service import (
    AUTO_APPROVE_MIN_CLEAN_LISTINGS,
    ListingSubmissionError,
    ListingWithdrawalError,
    _seller_is_trusted,
    approve_listing,
    reject_listing,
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


class ListingViewsTests(TestCase):
    """HTTP-level checks -- unit tests prove the service logic is correct,
    these prove the actual pages render and route correctly, the gap a
    pure service-layer test suite can't cover on its own.

    Every URL here is built with reverse(), not a hand-typed string. This
    project mounts `listings` at the site root (see hotwheels_auction/urls.py,
    "" -> listings:list is the homepage), not under a /listings/ prefix --
    reverse() gets that right automatically and keeps these tests correct
    even if the URL prefix ever changes."""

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

    def test_homepage_lists_live_listings(self):
        """The homepage (listings:list) shows live listings by title."""
        res = self.client.get(reverse("listings:list"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Test Redline")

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
        as sold, records the winner and amount, and releases contact info."""
        listing = self._listing(closing_time=timezone.now() - timedelta(minutes=1))
        Bid.objects.create(listing=listing, bidder=self.bidder, amount=Decimal("550"))

        call_command("close_expired_listings")

        listing.refresh_from_db()
        self.assertEqual(listing.status, "closed_sold")
        self.assertEqual(listing.winner_id, self.bidder.id)
        self.assertEqual(listing.winning_bid_amount, Decimal("550"))
        self.assertIsNotNone(listing.contact_released_at)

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
