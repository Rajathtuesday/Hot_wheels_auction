# accounts/tests.py
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.test import TestCase
from django.utils import timezone

from .models import MemberStanding, PhoneOTP, User
from .services.otp_service import (
    OTPExpired,
    OTPInvalid,
    OTPTooManyAttempts,
    verify_otp,
)

PHONE = "+919876543210"


def _make_otp(code="123456", **overrides):
    defaults = {"phone": PHONE, "code_hash": make_password(code), "expires_at": timezone.now() + timedelta(minutes=10)}
    defaults.update(overrides)
    return PhoneOTP.objects.create(**defaults)


class OTPServiceTests(TestCase):
    def test_verify_with_correct_code_creates_a_new_user_and_standing(self):
        _make_otp("123456")

        user = verify_otp(PHONE, "123456")

        self.assertEqual(user.phone, PHONE)
        self.assertIsNotNone(user.phone_verified_at)
        self.assertTrue(MemberStanding.objects.filter(user=user).exists())

    def test_verify_with_wrong_code_raises_and_increments_attempts(self):
        otp = _make_otp("123456")

        with self.assertRaises(OTPInvalid):
            verify_otp(PHONE, "000000")

        otp.refresh_from_db()
        self.assertEqual(otp.attempts, 1)

    def test_verify_after_expiry_raises(self):
        _make_otp("123456", expires_at=timezone.now() - timedelta(seconds=1))

        with self.assertRaises(OTPExpired):
            verify_otp(PHONE, "123456")

    def test_verify_locks_out_after_max_attempts(self):
        _make_otp("123456", attempts=settings.OTP_MAX_ATTEMPTS)

        with self.assertRaises(OTPTooManyAttempts):
            verify_otp(PHONE, "123456")

    def test_a_consumed_code_cannot_be_replayed(self):
        _make_otp("123456")
        verify_otp(PHONE, "123456")  # first use succeeds

        with self.assertRaises(OTPInvalid):
            verify_otp(PHONE, "123456")  # second use finds no pending (unconsumed) code

    def test_second_verify_does_not_create_a_duplicate_user(self):
        _make_otp("111111")
        user1 = verify_otp(PHONE, "111111")

        _make_otp("222222")
        user2 = verify_otp(PHONE, "222222")

        self.assertEqual(user1.id, user2.id)
        self.assertEqual(User.objects.filter(phone=PHONE).count(), 1)
