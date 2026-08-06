# listings/tests.py
from datetime import timedelta
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import MemberStanding, User
from bidding.models import Bid
from .forms import ListingForm
from .models import Listing
from .services.listing_service import ListingSubmissionError, submit_listing


class ListingServiceTests(TestCase):
    """Tests for submit_listing() directly -- the service layer, separate
    from the HTTP-level checks in ListingViewsTests below."""

    def setUp(self):
        """A single member who will attempt to submit a listing."""
        self.seller = User.objects.create(phone="+919000000005")
        MemberStanding.objects.create(user=self.seller)

    def _valid_form(self):
        """The closing_time widget is a naive "datetime-local" input --
        Django reparses that string as local time (TIME_ZONE="Asia/Kolkata"),
        so it has to be converted to local time BEFORE formatting, or the
        round-trip through the form silently shifts it by the UTC offset."""
        future_local = timezone.localtime(timezone.now() + timedelta(hours=1))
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

        listing = submit_listing(seller=self.seller, form=form, photos=[])

        self.assertEqual(listing.status, "pending_approval")
        self.assertEqual(listing.seller_id, self.seller.id)

    def test_suspended_member_cannot_submit_a_listing(self):
        """An admin suspension must actually stop new listings, not just
        sit there as an unenforced flag (same reasoning as bidding's
        BidderSuspended check)."""
        self.seller.standing.suspend(reason="testing")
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
        """A live listing with a real seller, reused by most tests below."""
        self.seller = User.objects.create(phone="+919000000001")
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
        res = self.client.get(reverse("listings:detail", args=[self.listing.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Test Redline")

    def test_current_bid_partial_renders(self):
        """The small htmx-polled fragment used for live bid updates renders
        on its own, independent of the full detail page."""
        res = self.client.get(reverse("listings:current_bid_partial", args=[self.listing.pk]))
        self.assertEqual(res.status_code, 200)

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
        res = self.client.get(reverse("listings:contact_reveal", args=[self.listing.pk]))
        self.assertEqual(res.status_code, 404)

    def test_contact_reveal_forbidden_for_an_uninvolved_user(self):
        """Even after close, someone who is neither the winner nor the
        seller must be refused (403), not just quietly shown nothing."""
        bystander = User.objects.create(phone="+919000000099")
        MemberStanding.objects.create(user=bystander)
        winner = User.objects.create(phone="+919000000002")
        MemberStanding.objects.create(user=winner)
        self.listing.status = "closed_sold"
        self.listing.winner = winner
        self.listing.winning_bid_amount = Decimal("600")
        self.listing.contact_released_at = timezone.now()
        self.listing.save()

        self.client.force_login(bystander)
        res = self.client.get(reverse("listings:contact_reveal", args=[self.listing.pk]))
        self.assertEqual(res.status_code, 403)

    def test_contact_reveal_shown_to_winner_after_close(self):
        """The actual happy path: the winner, after close, sees the
        seller's phone number."""
        winner = User.objects.create(phone="+919000000002")
        MemberStanding.objects.create(user=winner)
        self.listing.status = "closed_sold"
        self.listing.winner = winner
        self.listing.winning_bid_amount = Decimal("600")
        self.listing.contact_released_at = timezone.now()
        self.listing.save()

        self.client.force_login(winner)
        res = self.client.get(reverse("listings:contact_reveal", args=[self.listing.pk]))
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
