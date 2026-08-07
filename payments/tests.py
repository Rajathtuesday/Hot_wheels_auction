# payments/tests.py
import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import MemberStanding, User
from bidding.models import Bid
from listings.models import Listing
from .forms import SellerPayoutForm
from .models import Dispute, Payment, PlatformFeeConfig, RazorpayLinkedAccount
from .services.payment_service import (
    PayoutSetupError,
    confirm_payment,
    create_seller_payout_account,
    expire_if_due,
    mark_payment_failed,
    raise_dispute,
    release_if_due,
    start_payment_for_listing,
    to_paise,
    update_linked_account_status,
)


def _complete_profile(user):
    """Same helper as listings/bidding/accounts tests -- see their
    identical copies for why every fixture user needs this."""
    user.first_name, user.last_name = "Test", "User"
    user.email = f"{user.phone.lstrip('+')}@example.com"
    user.city, user.address_line, user.pincode = "Bengaluru", "123 MG Road", "560001"
    user.save()
    return user


class ToPaiseTests(TestCase):
    def test_converts_rupees_to_paise(self):
        self.assertEqual(to_paise(Decimal("150.00")), 15000)

    def test_rounds_half_up_not_banker_rounding(self):
        """Decimal's default quantize rounding (ROUND_HALF_EVEN) would
        round 0.005 differently depending on whether the preceding digit
        is even or odd -- money should always round the way a human
        expects, the same direction every time."""
        self.assertEqual(to_paise(Decimal("10.005")), 1001)
        self.assertEqual(to_paise(Decimal("10.015")), 1002)


class StartPaymentForListingTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000200"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000201"))
        MemberStanding.objects.create(user=self.winner)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Test Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("1000.00"),
        )

    def test_creates_a_payment_with_the_correct_fee_split(self):
        """Default PlatformFeeConfig: 10% commission + 5% processing =
        15% total, on a Rs.1000 winning bid."""
        with patch("payments.services.payment_service.create_payment_link", return_value={"id": "plink_1"}):
            payment = start_payment_for_listing(self.listing)

        self.assertEqual(payment.amount_paise, 100000)
        self.assertEqual(payment.commission_paise, 10000)
        self.assertEqual(payment.processing_fee_paise, 5000)
        self.assertEqual(payment.payout_amount_paise, 85000)
        self.assertEqual(payment.status, "payment_pending")

    def test_sets_a_48_hour_payment_window(self):
        with patch("payments.services.payment_service.create_payment_link", return_value={"id": "plink_1"}):
            payment = start_payment_for_listing(self.listing)

        expected = timezone.now() + timedelta(hours=48)
        self.assertAlmostEqual(payment.payment_window_expires_at, expected, delta=timedelta(seconds=5))

    def test_fee_split_uses_the_config_at_time_of_sale(self):
        """If an admin changes the percentages tomorrow, that must never
        retroactively change what a buyer already agreed to pay today --
        proven here by changing the config AFTER creating the payment and
        confirming the already-created Payment's amounts don't move."""
        with patch("payments.services.payment_service.create_payment_link", return_value={"id": "plink_1"}):
            payment = start_payment_for_listing(self.listing)
        original_commission = payment.commission_paise

        config = PlatformFeeConfig.current()
        config.commission_percent = Decimal("50.00")
        config.save()

        payment.refresh_from_db()
        self.assertEqual(payment.commission_paise, original_commission)

    def test_survives_a_razorpay_api_failure(self):
        """A network/API failure while creating the payment link must
        never crash the caller (close_listing_if_due) -- the Payment row
        still gets created, just without a razorpay_order_id yet, so an
        admin can see and retry it rather than the whole close silently
        failing."""
        with patch("payments.services.payment_service.create_payment_link", side_effect=Exception("network error")):
            payment = start_payment_for_listing(self.listing)

        self.assertIsNotNone(payment.id)
        self.assertIsNone(payment.razorpay_order_id)


class ConfirmPaymentTests(TestCase):
    """confirm_payment() -- the Phase 2 behavioral change: this is now
    the ONLY place contact_released_at gets set for a real sale."""

    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000202"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000203"))
        MemberStanding.objects.create(user=self.winner)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Test Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("500"),
        )
        self.payment = Payment.objects.create(
            listing=self.listing, winner=self.winner, seller=self.seller,
            amount_paise=50000, commission_paise=5000, processing_fee_paise=2500, payout_amount_paise=42500,
            razorpay_order_id="order_test123",
            payment_window_expires_at=timezone.now() + timedelta(hours=48),
        )

    def test_marks_paid_held_and_releases_contact(self):
        result = confirm_payment(razorpay_order_id="order_test123", razorpay_payment_id="pay_test123")

        self.assertIsNotNone(result)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "paid_held")
        self.assertEqual(self.payment.razorpay_payment_id, "pay_test123")
        self.assertIsNotNone(self.payment.auto_release_at)

        self.listing.refresh_from_db()
        self.assertIsNotNone(self.listing.contact_released_at)

    def test_unknown_order_id_does_nothing(self):
        result = confirm_payment(razorpay_order_id="order_does_not_exist", razorpay_payment_id="pay_x")

        self.assertIsNone(result)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "payment_pending")

    def test_a_replayed_webhook_for_an_already_confirmed_payment_does_nothing(self):
        confirm_payment(razorpay_order_id="order_test123", razorpay_payment_id="pay_test123")
        result = confirm_payment(razorpay_order_id="order_test123", razorpay_payment_id="pay_test123")
        self.assertIsNone(result)


class MarkPaymentFailedTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000204"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000205"))
        MemberStanding.objects.create(user=self.winner)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Test Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("500"),
        )
        self.payment = Payment.objects.create(
            listing=self.listing, winner=self.winner, seller=self.seller,
            amount_paise=50000, commission_paise=5000, processing_fee_paise=2500, payout_amount_paise=42500,
            razorpay_order_id="order_test456",
            payment_window_expires_at=timezone.now() + timedelta(hours=48),
        )

    def test_records_the_failure_but_leaves_the_window_open(self):
        mark_payment_failed(razorpay_order_id="order_test456", razorpay_status="failed")

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "payment_pending")
        self.assertEqual(self.payment.razorpay_status, "failed")


class ExpireIfDueTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000206"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000207"))
        MemberStanding.objects.create(user=self.winner)
        self.next_bidder = _complete_profile(User.objects.create(phone="+919000000208"))
        MemberStanding.objects.create(user=self.next_bidder)

        self.listing = Listing.objects.create(
            seller=self.seller, title="Test Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("500"),
        )
        Bid.objects.create(listing=self.listing, bidder=self.winner, amount=Decimal("500"))
        self.payment = Payment.objects.create(
            listing=self.listing, winner=self.winner, seller=self.seller,
            amount_paise=50000, commission_paise=5000, processing_fee_paise=2500, payout_amount_paise=42500,
            payment_window_expires_at=timezone.now() - timedelta(minutes=1),
        )

    def test_not_due_yet_does_nothing(self):
        self.payment.payment_window_expires_at = timezone.now() + timedelta(hours=1)
        self.payment.save()

        self.assertFalse(expire_if_due(payment_id=self.payment.id))

    def test_cascades_the_win_to_the_next_highest_bidder(self):
        Bid.objects.create(listing=self.listing, bidder=self.next_bidder, amount=Decimal("450"))

        with patch("payments.services.payment_service.create_payment_link", return_value={"id": "plink_2"}):
            result = expire_if_due(payment_id=self.payment.id)

        self.assertTrue(result)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "expired")

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.winner_id, self.next_bidder.id)
        self.assertEqual(self.listing.winning_bid_amount, Decimal("450"))
        self.assertTrue(Payment.objects.filter(listing=self.listing, winner=self.next_bidder, status="payment_pending").exists())

    def test_closes_unsold_when_no_other_bidder_exists(self):
        result = expire_if_due(payment_id=self.payment.id)

        self.assertTrue(result)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, "closed_unsold")
        self.assertIsNone(self.listing.winner)


class ReleaseIfDueTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000209"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000210"))
        MemberStanding.objects.create(user=self.winner)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Test Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("500"),
        )
        self.payment = Payment.objects.create(
            listing=self.listing, winner=self.winner, seller=self.seller,
            amount_paise=50000, commission_paise=5000, processing_fee_paise=2500, payout_amount_paise=42500,
            razorpay_payment_id="pay_release_test",
            status="paid_held", auto_release_at=timezone.now() - timedelta(minutes=1),
            payment_window_expires_at=timezone.now() - timedelta(hours=1),
        )

    def test_does_nothing_without_a_linked_account(self):
        """The known, explicit gap: no seller payout-KYC form exists yet
        to create a RazorpayLinkedAccount. Must leave the Payment held,
        never crash, never guess at payout details."""
        result = release_if_due(payment_id=self.payment.id)

        self.assertFalse(result)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "paid_held")

    def test_releases_and_transfers_when_a_linked_account_exists(self):
        RazorpayLinkedAccount.objects.create(user=self.seller, razorpay_account_id="acc_test", status="activated")

        with patch("payments.services.payment_service.create_transfer", return_value={"id": "trf_test"}):
            result = release_if_due(payment_id=self.payment.id)

        self.assertTrue(result)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "released")
        self.assertEqual(self.payment.razorpay_transfer_id, "trf_test")

    def test_blocked_by_an_open_dispute(self):
        RazorpayLinkedAccount.objects.create(user=self.seller, razorpay_account_id="acc_test", status="activated")
        Dispute.objects.create(
            payment=self.payment, raised_by=self.winner, reason="item_not_received", details="d",
            sla_response_due_at=timezone.now() + timedelta(hours=72),
        )

        result = release_if_due(payment_id=self.payment.id)

        self.assertFalse(result)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "paid_held")

    def test_not_due_yet_does_nothing(self):
        self.payment.auto_release_at = timezone.now() + timedelta(days=1)
        self.payment.save()

        self.assertFalse(release_if_due(payment_id=self.payment.id))

    def test_does_nothing_while_the_linked_account_is_still_under_review(self):
        """A RazorpayLinkedAccount existing isn't enough -- Razorpay has to have
        actually finished reviewing it. This is the release_if_due bug this
        session's plan explicitly called out and fixed."""
        RazorpayLinkedAccount.objects.create(user=self.seller, razorpay_account_id="acc_test", status="under_review")

        result = release_if_due(payment_id=self.payment.id)

        self.assertFalse(result)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, "paid_held")


class CreateSellerPayoutAccountTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000216"))
        MemberStanding.objects.create(user=self.seller)

    def test_creates_a_linked_account_on_success(self):
        with patch("payments.services.payment_service.create_linked_account", return_value={"id": "acc_new"}), \
             patch("payments.services.payment_service.configure_route_settlement", return_value={}):
            account = create_seller_payout_account(
                user=self.seller, legal_business_name="Test Seller", pan="ABCDE1234F",
                bank_account_number="1234567890", bank_ifsc="HDFC0001234", beneficiary_name="Test Seller",
            )

        self.assertEqual(account.razorpay_account_id, "acc_new")
        self.assertEqual(account.status, "created")
        self.assertEqual(RazorpayLinkedAccount.objects.filter(user=self.seller).count(), 1)

    def test_blocks_a_second_submission(self):
        RazorpayLinkedAccount.objects.create(user=self.seller, razorpay_account_id="acc_existing", status="created")

        with self.assertRaises(PayoutSetupError):
            create_seller_payout_account(
                user=self.seller, legal_business_name="Test Seller", pan="ABCDE1234F",
                bank_account_number="1234567890", bank_ifsc="HDFC0001234", beneficiary_name="Test Seller",
            )

    def test_a_razorpay_failure_creates_no_local_row(self):
        with patch("payments.services.payment_service.create_linked_account", side_effect=Exception("network error")):
            with self.assertRaises(PayoutSetupError):
                create_seller_payout_account(
                    user=self.seller, legal_business_name="Test Seller", pan="ABCDE1234F",
                    bank_account_number="1234567890", bank_ifsc="HDFC0001234", beneficiary_name="Test Seller",
                )

        self.assertFalse(RazorpayLinkedAccount.objects.filter(user=self.seller).exists())

    def test_a_settlement_configuration_failure_creates_no_local_row(self):
        """The account.create call can succeed while the follow-up product
        configuration call fails -- must not leave an orphaned local row
        pointing at an account with no settlement details."""
        with patch("payments.services.payment_service.create_linked_account", return_value={"id": "acc_new"}), \
             patch("payments.services.payment_service.configure_route_settlement", side_effect=Exception("bad ifsc")):
            with self.assertRaises(PayoutSetupError):
                create_seller_payout_account(
                    user=self.seller, legal_business_name="Test Seller", pan="ABCDE1234F",
                    bank_account_number="1234567890", bank_ifsc="HDFC0001234", beneficiary_name="Test Seller",
                )

        self.assertFalse(RazorpayLinkedAccount.objects.filter(user=self.seller).exists())


class SellerPayoutFormTests(TestCase):
    def _data(self, **overrides):
        data = {
            "legal_business_name": "Test Seller", "pan": "ABCDE1234F",
            "bank_account_number": "1234567890", "bank_ifsc": "HDFC0001234",
            "beneficiary_name": "Test Seller",
        }
        data.update(overrides)
        return data

    def test_valid_data_passes(self):
        form = SellerPayoutForm(self._data())
        self.assertTrue(form.is_valid())

    def test_malformed_pan_is_rejected(self):
        form = SellerPayoutForm(self._data(pan="not-a-pan"))
        self.assertFalse(form.is_valid())
        self.assertIn("pan", form.errors)

    def test_malformed_ifsc_is_rejected(self):
        form = SellerPayoutForm(self._data(bank_ifsc="12345"))
        self.assertFalse(form.is_valid())
        self.assertIn("bank_ifsc", form.errors)


class SellerPayoutSetupViewTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000217"))
        MemberStanding.objects.create(user=self.seller)
        self.client.force_login(self.seller)

    def test_login_required(self):
        self.client.logout()
        res = self.client.get(reverse("payments:payout_setup"))
        self.assertNotEqual(res.status_code, 200)

    def test_get_shows_the_form_when_no_account_exists_yet(self):
        res = self.client.get(reverse("payments:payout_setup"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Submit payout details")

    def test_get_shows_status_instead_of_the_form_once_submitted(self):
        RazorpayLinkedAccount.objects.create(user=self.seller, razorpay_account_id="acc_x", status="under_review")
        res = self.client.get(reverse("payments:payout_setup"))
        self.assertNotContains(res, "Submit payout details")

    def test_post_creates_the_linked_account(self):
        with patch("payments.services.payment_service.create_linked_account", return_value={"id": "acc_new"}), \
             patch("payments.services.payment_service.configure_route_settlement", return_value={}):
            res = self.client.post(reverse("payments:payout_setup"), {
                "legal_business_name": "Test Seller", "pan": "ABCDE1234F",
                "bank_account_number": "1234567890", "bank_ifsc": "HDFC0001234",
                "beneficiary_name": "Test Seller",
            })

        self.assertEqual(res.status_code, 302)
        self.assertTrue(RazorpayLinkedAccount.objects.filter(user=self.seller).exists())


class PaymentStatusViewTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000218"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000219"))
        MemberStanding.objects.create(user=self.winner)
        self.stranger = _complete_profile(User.objects.create(phone="+919000000220"))
        MemberStanding.objects.create(user=self.stranger)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Test Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("500"),
        )
        self.payment = Payment.objects.create(
            listing=self.listing, winner=self.winner, seller=self.seller,
            amount_paise=50000, commission_paise=5000, processing_fee_paise=2500, payout_amount_paise=42500,
            status="payment_pending", payment_link_url="https://rzp.io/i/test",
            payment_window_expires_at=timezone.now() + timedelta(hours=48),
        )

    def test_buyer_sees_the_pay_now_link_when_pending_with_a_link(self):
        self.client.force_login(self.winner)
        res = self.client.get(reverse("payments:status", args=[self.payment.public_id]))
        self.assertContains(res, "Pay now")

    def test_seller_sees_the_payout_setup_prompt_when_paid_held_with_no_account(self):
        self.payment.status = "paid_held"
        self.payment.save()
        self.client.force_login(self.seller)
        res = self.client.get(reverse("payments:status", args=[self.payment.public_id]))
        self.assertContains(res, "Set up your payout details")

    def test_a_non_party_gets_403(self):
        self.client.force_login(self.stranger)
        res = self.client.get(reverse("payments:status", args=[self.payment.public_id]))
        self.assertEqual(res.status_code, 403)

    def test_staff_can_view_any_payment(self):
        self.stranger.is_staff = True
        self.stranger.save()
        self.client.force_login(self.stranger)
        res = self.client.get(reverse("payments:status", args=[self.payment.public_id]))
        self.assertEqual(res.status_code, 200)


class RaiseDisputeViewTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000221"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000222"))
        MemberStanding.objects.create(user=self.winner)
        self.stranger = _complete_profile(User.objects.create(phone="+919000000223"))
        MemberStanding.objects.create(user=self.stranger)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Test Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("500"),
        )
        self.payment = Payment.objects.create(
            listing=self.listing, winner=self.winner, seller=self.seller,
            amount_paise=50000, commission_paise=5000, processing_fee_paise=2500, payout_amount_paise=42500,
            status="paid_held", auto_release_at=timezone.now() + timedelta(days=3),
            payment_window_expires_at=timezone.now() - timedelta(hours=1),
        )

    def test_creates_a_dispute_and_pauses_release(self):
        self.client.force_login(self.winner)
        res = self.client.post(reverse("payments:raise_dispute", args=[self.payment.public_id]), {
            "reason": "item_not_received", "details": "Never showed up.",
        })
        self.assertEqual(res.status_code, 302)
        self.assertTrue(Dispute.objects.filter(payment=self.payment).exists())
        self.payment.refresh_from_db()
        self.assertIsNone(self.payment.auto_release_at)

    def test_a_second_dispute_on_the_same_payment_is_blocked(self):
        Dispute.objects.create(
            payment=self.payment, raised_by=self.seller, reason="other", details="d",
            sla_response_due_at=timezone.now() + timedelta(hours=72),
        )
        self.client.force_login(self.winner)
        res = self.client.post(reverse("payments:raise_dispute", args=[self.payment.public_id]), {
            "reason": "item_not_received", "details": "Never showed up.",
        })
        self.assertEqual(res.status_code, 302)
        self.assertEqual(Dispute.objects.filter(payment=self.payment).count(), 1)

    def test_blocked_when_payment_is_not_paid_held(self):
        self.payment.status = "released"
        self.payment.save()
        self.client.force_login(self.winner)
        res = self.client.post(reverse("payments:raise_dispute", args=[self.payment.public_id]), {
            "reason": "item_not_received", "details": "Never showed up.",
        })
        self.assertEqual(res.status_code, 302)
        self.assertFalse(Dispute.objects.filter(payment=self.payment).exists())

    def test_a_non_party_gets_403(self):
        self.client.force_login(self.stranger)
        res = self.client.get(reverse("payments:raise_dispute", args=[self.payment.public_id]))
        self.assertEqual(res.status_code, 403)


class RaiseDisputeTests(TestCase):
    def setUp(self):
        self.seller = _complete_profile(User.objects.create(phone="+919000000211"))
        MemberStanding.objects.create(user=self.seller)
        self.winner = _complete_profile(User.objects.create(phone="+919000000212"))
        MemberStanding.objects.create(user=self.winner)
        self.listing = Listing.objects.create(
            seller=self.seller, title="Test Redline", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold",
            winner=self.winner, winning_bid_amount=Decimal("500"),
        )
        self.payment = Payment.objects.create(
            listing=self.listing, winner=self.winner, seller=self.seller,
            amount_paise=50000, commission_paise=5000, processing_fee_paise=2500, payout_amount_paise=42500,
            status="paid_held", auto_release_at=timezone.now() + timedelta(days=3),
            payment_window_expires_at=timezone.now() - timedelta(hours=1),
        )

    def test_nulls_auto_release_at_immediately(self):
        raise_dispute(payment=self.payment, raised_by=self.winner, reason="item_not_received", details="Never showed up.")

        self.payment.refresh_from_db()
        self.assertIsNone(self.payment.auto_release_at)


@override_settings(RAZORPAY_WEBHOOK_SECRET="test-webhook-secret")
class WebhookViewTests(TestCase):
    """The webhook endpoint itself -- signature verification has to be
    airtight since this is the one URL in the whole project that accepts
    unauthenticated POST requests by design. @override_settings pins the
    secret for the whole test class, independent of whatever's actually
    in .env when these run."""

    def _signed_post(self, payload: dict, secret: str = "test-webhook-secret"):
        body = json.dumps(payload).encode()
        signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return self.client.post(
            reverse("payments:razorpay_webhook"), data=body,
            content_type="application/json", HTTP_X_RAZORPAY_SIGNATURE=signature,
        )

    def test_rejects_a_request_with_no_signature_header(self):
        res = self.client.post(
            reverse("payments:razorpay_webhook"), data=json.dumps({"event": "payment.captured"}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)

    def test_rejects_a_request_with_the_wrong_signature(self):
        res = self._signed_post({"event": "payment.captured"}, secret="wrong-secret")
        self.assertEqual(res.status_code, 400)

    def test_accepts_a_genuinely_signed_request(self):
        res = self._signed_post({"event": "payment.captured", "payload": {"payment": {"entity": {"order_id": "order_x", "id": "pay_x"}}}})
        self.assertEqual(res.status_code, 200)

    def test_a_genuinely_signed_payment_captured_event_confirms_the_payment(self):
        seller = _complete_profile(User.objects.create(phone="+919000000213"))
        MemberStanding.objects.create(user=seller)
        winner = _complete_profile(User.objects.create(phone="+919000000214"))
        MemberStanding.objects.create(user=winner)
        listing = Listing.objects.create(
            seller=seller, title="Webhook Test", description="d", condition="moc",
            starting_price=Decimal("100"), min_increment=Decimal("10"),
            closing_time=timezone.now() - timedelta(minutes=1), status="closed_sold",
            winner=winner, winning_bid_amount=Decimal("300"),
        )
        payment = Payment.objects.create(
            listing=listing, winner=winner, seller=seller,
            amount_paise=30000, commission_paise=3000, processing_fee_paise=1500, payout_amount_paise=25500,
            razorpay_order_id="order_webhook_test",
            payment_window_expires_at=timezone.now() + timedelta(hours=48),
        )

        self._signed_post({
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"order_id": "order_webhook_test", "id": "pay_webhook_test"}}},
        })

        payment.refresh_from_db()
        self.assertEqual(payment.status, "paid_held")

    def test_a_get_request_is_rejected(self):
        res = self.client.get(reverse("payments:razorpay_webhook"))
        self.assertEqual(res.status_code, 405)

    def test_an_unhandled_but_genuinely_signed_event_still_returns_200(self):
        """Returning non-200 makes Razorpay retry and eventually disable
        the webhook -- the right response to "we got this, don't act on
        it yet" is still 200, not an error. payment.dispute.created is
        Razorpay's own chargeback mechanism, deliberately not handled --
        see razorpay_webhook_view's docstring."""
        res = self._signed_post({"event": "payment.dispute.created", "payload": {}})
        self.assertEqual(res.status_code, 200)

    def test_account_activated_event_updates_the_linked_account_status(self):
        seller = _complete_profile(User.objects.create(phone="+919000000215"))
        MemberStanding.objects.create(user=seller)
        linked_account = RazorpayLinkedAccount.objects.create(user=seller, razorpay_account_id="acc_webhook_test", status="created")

        res = self._signed_post({
            "event": "account.activated",
            "payload": {"account": {"entity": {"id": "acc_webhook_test"}}},
        })

        self.assertEqual(res.status_code, 200)
        linked_account.refresh_from_db()
        self.assertEqual(linked_account.status, "activated")

    def test_account_event_for_an_unknown_account_id_does_not_crash(self):
        res = self._signed_post({
            "event": "account.rejected",
            "payload": {"account": {"entity": {"id": "acc_does_not_exist"}}},
        })
        self.assertEqual(res.status_code, 200)
