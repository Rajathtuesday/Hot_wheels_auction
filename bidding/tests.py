# bidding/tests.py
"""
Turns the manual shell smoke-test run earlier during scaffolding into a
real, repeatable test file -- so "did I just break bidding" is answerable
by running `manage.py test`, not by remembering to retype a shell script.
"""
import threading
from datetime import timedelta
from decimal import Decimal

from django.db import connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from accounts.models import MemberStanding, User
from listings.models import Listing
from .models import Bid
from .services.bid_service import (
    BidderSuspended,
    BidTooLow,
    ListingAlreadyClosed,
    ProfileIncomplete,
    ShillBidRejected,
    place_bid,
)


def _complete_profile(user):
    """Fills in the six fields accounts.models.User.has_complete_profile
    checks, so a fixture user can pass place_bid()'s ProfileIncomplete gate.
    Every bidder/seller fixture in this file needs this now that the gate
    is unconditional -- only test_bidder_with_incomplete_profile_cannot_bid
    deliberately skips it."""
    user.first_name, user.last_name = "Test", "User"
    user.email = f"{user.phone.lstrip('+')}@example.com"
    user.city, user.address_line, user.pincode = "Bengaluru", "123 MG Road", "560001"
    user.save()
    return user


class BidServiceTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+911111111111"))
        MemberStanding.objects.create(user=self.seller)
        self.bidder1 = _complete_profile(User.objects.create(phone="+912222222222"))
        MemberStanding.objects.create(user=self.bidder1)
        self.bidder2 = _complete_profile(User.objects.create(phone="+913333333333"))
        MemberStanding.objects.create(user=self.bidder2)

        self.listing = Listing.objects.create(
            seller=self.seller, title="Redline Custom Camaro", description="test",
            condition="moc", starting_price=Decimal("500"), min_increment=Decimal("50"),
            closing_time=timezone.now() + timedelta(hours=1), status="live",
        )

    def test_valid_bid_is_accepted_and_updates_the_cache(self):
        bid = place_bid(listing_id=self.listing.id, bidder=self.bidder1, amount=Decimal("550"))
        self.assertEqual(bid.amount, Decimal("550"))

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.current_high_bid_amount, Decimal("550"))
        self.assertEqual(self.listing.current_high_bidder_id, self.bidder1.id)
        self.assertEqual(self.listing.bid_count, 1)

    def test_seller_cannot_bid_on_own_listing(self):
        with self.assertRaises(ShillBidRejected):
            place_bid(listing_id=self.listing.id, bidder=self.seller, amount=Decimal("600"))
        self.assertEqual(Bid.objects.count(), 0)

    def test_suspended_member_cannot_bid(self):
        """An admin suspension (MemberStanding.is_suspended) must actually
        stop new bids, not just sit there as an unenforced flag."""
        self.bidder1.standing.suspend(reason="testing")
        with self.assertRaises(BidderSuspended):
            place_bid(listing_id=self.listing.id, bidder=self.bidder1, amount=Decimal("550"))
        self.assertEqual(Bid.objects.count(), 0)

    def test_bidder_with_incomplete_profile_cannot_bid(self):
        """A bidder who verified via OTP but never finished
        accounts:complete_profile must be blocked here too -- this is the
        defense-in-depth counterpart to core.middleware.ProfileCompletionMiddleware,
        which only covers the page-browsing UX, not a direct call."""
        incomplete_bidder = User.objects.create(phone="+914444444444")
        MemberStanding.objects.create(user=incomplete_bidder)
        with self.assertRaises(ProfileIncomplete):
            place_bid(listing_id=self.listing.id, bidder=incomplete_bidder, amount=Decimal("550"))
        self.assertEqual(Bid.objects.count(), 0)

    def test_bid_below_minimum_increment_is_rejected(self):
        place_bid(listing_id=self.listing.id, bidder=self.bidder1, amount=Decimal("550"))
        with self.assertRaises(BidTooLow) as ctx:
            place_bid(listing_id=self.listing.id, bidder=self.bidder2, amount=Decimal("560"))
        self.assertEqual(ctx.exception.minimum_required, Decimal("600"))

    def test_first_bid_must_meet_starting_price_plus_increment(self):
        with self.assertRaises(BidTooLow) as ctx:
            place_bid(listing_id=self.listing.id, bidder=self.bidder1, amount=Decimal("520"))
        self.assertEqual(ctx.exception.minimum_required, Decimal("550"))

    def test_bidding_after_closing_time_is_rejected(self):
        self.listing.closing_time = timezone.now() - timedelta(minutes=1)
        self.listing.save(update_fields=["closing_time"])
        with self.assertRaises(ListingAlreadyClosed):
            place_bid(listing_id=self.listing.id, bidder=self.bidder1, amount=Decimal("550"))

    def test_anti_snipe_extends_closing_time_when_bid_lands_in_final_window(self):
        self.listing.closing_time = timezone.now() + timedelta(seconds=30)
        self.listing.save(update_fields=["closing_time"])
        before = self.listing.closing_time

        place_bid(listing_id=self.listing.id, bidder=self.bidder1, amount=Decimal("550"))

        self.listing.refresh_from_db()
        self.assertGreater(self.listing.closing_time, before)
        self.assertGreaterEqual(self.listing.closing_time, timezone.now() + timedelta(minutes=1, seconds=50))

    def test_bid_outside_anti_snipe_window_does_not_extend_closing_time(self):
        original_closing_time = self.listing.closing_time  # 1 hour out, set in setUp

        place_bid(listing_id=self.listing.id, bidder=self.bidder1, amount=Decimal("550"))

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.closing_time, original_closing_time)


@skipUnlessDBFeature("has_select_for_update")
class BidConcurrencyTests(TransactionTestCase):
    """
    The actual test of the locking pattern this whole service exists for:
    fire two bids at the same listing from two real, separate database
    connections/threads at (as close to) the same instant as possible, and
    prove the row lock actually serializes them instead of both succeeding
    or corrupting the listing's cached state. Uses TransactionTestCase
    (not TestCase) specifically because TestCase wraps each test in one
    transaction that would itself defeat the point of testing real
    concurrent transactions.

    Skipped entirely on SQLite (the local dev default): SQLite has no real
    row-level locking, Django's own DatabaseFeatures reports
    has_select_for_update=False for it, and select_for_update() silently
    becomes a no-op there. Firing two real concurrent writers at SQLite
    doesn't prove the lock works, it just proves SQLite's own coarse
    whole-database lock rejects the second writer outright with
    "database is locked", a different failure mode that has nothing to do
    with this project's own locking logic. This test only means something
    against Postgres (the real production database, see DATABASES above),
    run it there (e.g. via DATABASE_URL pointed at a local Postgres) to
    actually exercise the guarantee it's checking.
    """

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+911111111111"))
        MemberStanding.objects.create(user=self.seller)
        self.bidder1 = _complete_profile(User.objects.create(phone="+912222222222"))
        MemberStanding.objects.create(user=self.bidder1)
        self.bidder2 = _complete_profile(User.objects.create(phone="+913333333333"))
        MemberStanding.objects.create(user=self.bidder2)

        self.listing = Listing.objects.create(
            seller=self.seller, title="Redline Custom Camaro", description="test",
            condition="moc", starting_price=Decimal("500"), min_increment=Decimal("50"),
            closing_time=timezone.now() + timedelta(hours=1), status="live",
        )

    def test_two_concurrent_bids_at_the_same_amount_only_one_wins(self):
        results = {}

        def place(name, bidder):
            try:
                place_bid(listing_id=self.listing.id, bidder=bidder, amount=Decimal("600"))
                results[name] = "accepted"
            except BidTooLow:
                results[name] = "rejected_too_low"
            finally:
                connections.close_all()  # each thread gets its own DB connection

        t1 = threading.Thread(target=place, args=("t1", self.bidder1))
        t2 = threading.Thread(target=place, args=("t2", self.bidder2))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Exactly one thread's bid of 600 should have gone through -- the
        # second, serialized behind the Listing row lock, re-reads the
        # fresh current_high (600) and correctly finds its own 600 no
        # longer meets the minimum-increment requirement.
        accepted = [name for name, outcome in results.items() if outcome == "accepted"]
        rejected = [name for name, outcome in results.items() if outcome == "rejected_too_low"]
        self.assertEqual(len(accepted), 1, f"expected exactly one accepted bid, got {results}")
        self.assertEqual(len(rejected), 1, f"expected exactly one rejected bid, got {results}")

        self.assertEqual(Bid.objects.filter(listing=self.listing).count(), 1)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.current_high_bid_amount, Decimal("600"))
        self.assertEqual(self.listing.bid_count, 1)
