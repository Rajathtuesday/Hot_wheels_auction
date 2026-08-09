# accounts/tests.py
import os
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import MemberStanding, PhoneOTP, User
from .services.otp_service import (
    OTPExpired,
    OTPInvalid,
    OTPTooManyAttempts,
    request_otp,
    verify_otp,
)

PHONE = "+919876543210"


def _make_otp(code="123456", **overrides):
    defaults = {"phone": PHONE, "code_hash": make_password(code), "expires_at": timezone.now() + timedelta(minutes=10)}
    defaults.update(overrides)
    return PhoneOTP.objects.create(**defaults)


def _complete_profile_data():
    """The full set of fields accounts.forms.CompleteProfileForm requires."""
    return {
        "first_name": "Test", "last_name": "User", "email": "test@example.com",
        "city": "Bengaluru", "address_line": "123 MG Road", "pincode": "560001",
    }


class RequestOTPViewRedirectTests(TestCase):
    """Regression test for a real bug: the redirect from request_otp_view to
    verify_otp_view used to build the query string via a raw f-string,
    leaving the phone number's leading "+" unescaped -- "+" decodes as a
    space in a query string, which VerifyOTPForm's default whitespace-
    stripping then silently dropped entirely, breaking verification for
    every real browser user (while every automated test still passed,
    since the test client posts a phone string directly, never through
    this redirect). QueryDict.urlencode() fixes it."""

    @override_settings(OTP_DELIVERY_CHANNEL="whatsapp")
    def test_redirect_preserves_the_full_phone_number_including_the_plus(self):
        with patch("accounts.views.verify_turnstile", return_value=True):
            res = self.client.post(reverse("accounts:request_otp"), {
                "phone": PHONE, "turnstile_token": "test-token",
            })

        self.assertEqual(res.status_code, 302)
        self.assertIn(f"phone={PHONE.replace('+', '%2B')}", res.url)

    @override_settings(OTP_DELIVERY_CHANNEL="whatsapp")
    def test_the_verify_page_after_redirect_has_the_correct_phone_prefilled(self):
        with patch("accounts.views.verify_turnstile", return_value=True):
            redirect_res = self.client.post(reverse("accounts:request_otp"), {
                "phone": PHONE, "turnstile_token": "test-token",
            }, follow=True)

        self.assertEqual(redirect_res.context["phone"], PHONE)
        self.assertContains(redirect_res, PHONE)


class RequestOTPEmailChannelTests(TestCase):
    """The temporary email-delivery path through request_otp_view itself
    (not just the service layer above) -- settings.OTP_DELIVERY_CHANNEL ==
    "email" makes the email field actually required, and routes the send
    through Resend instead of WhatsApp."""

    @override_settings(OTP_DELIVERY_CHANNEL="email")
    def test_email_is_required_when_channel_is_email(self):
        with patch("accounts.views.verify_turnstile", return_value=True):
            res = self.client.post(reverse("accounts:request_otp"), {
                "phone": PHONE, "turnstile_token": "test-token",
            })

        self.assertEqual(res.status_code, 200)  # re-rendered form, not a redirect
        self.assertFormError(res.context["form"], "email", "Email is required while OTP testing is in email mode.")

    @override_settings(OTP_DELIVERY_CHANNEL="email")
    def test_valid_submission_with_email_sends_via_resend_and_redirects(self):
        with patch("accounts.views.verify_turnstile", return_value=True), \
             patch("accounts.services.otp_service.send_otp_email") as mock_email:
            res = self.client.post(reverse("accounts:request_otp"), {
                "phone": PHONE, "email": "tester@example.com", "turnstile_token": "test-token",
            })

        self.assertEqual(res.status_code, 302)
        mock_email.assert_called_once()

    @override_settings(OTP_DELIVERY_CHANNEL="whatsapp")
    def test_email_field_not_required_on_the_default_whatsapp_channel(self):
        with patch("accounts.views.verify_turnstile", return_value=True):
            res = self.client.post(reverse("accounts:request_otp"), {
                "phone": PHONE, "turnstile_token": "test-token",
            })

        self.assertEqual(res.status_code, 302)


class OTPServiceTests(TestCase):
    @override_settings(OTP_DELIVERY_CHANNEL="whatsapp")
    def test_request_otp_sends_via_whatsapp(self):
        with patch("accounts.services.otp_service.send_whatsapp_otp") as mock_send:
            otp = request_otp(PHONE, ip="127.0.0.1")

        mock_send.assert_called_once()
        called_phone, called_code = mock_send.call_args[0]
        self.assertEqual(called_phone, PHONE)
        self.assertTrue(check_password(called_code, otp.code_hash))

    @override_settings(OTP_DELIVERY_CHANNEL="email")
    def test_request_otp_sends_via_email_when_channel_is_email(self):
        """settings.OTP_DELIVERY_CHANNEL == "email" -- the temporary
        Resend-based testing channel (see core.services.resend_client),
        used while WhatsApp isn't registered yet."""
        with patch("accounts.services.otp_service.send_otp_email") as mock_email, \
             patch("accounts.services.otp_service.send_whatsapp_otp") as mock_whatsapp:
            otp = request_otp(PHONE, ip="127.0.0.1", email="tester@example.com")

        mock_email.assert_called_once()
        mock_whatsapp.assert_not_called()
        called_email, called_code = mock_email.call_args[0]
        self.assertEqual(called_email, "tester@example.com")
        self.assertTrue(check_password(called_code, otp.code_hash))
        self.assertEqual(otp.email, "tester@example.com")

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


class ProfileCompletionMiddlewareTests(TestCase):
    """core.middleware.ProfileCompletionMiddleware -- the central redirect
    gate for the human-browsing UX (see bidding/listings tests for the
    independent service-layer enforcement of the same rule)."""

    def setUp(self):
        self.user = User.objects.create(phone="+919000000010")
        MemberStanding.objects.create(user=self.user)

    def test_incomplete_profile_is_redirected_to_complete_profile(self):
        self.client.force_login(self.user)
        res = self.client.get(reverse("listings:list"))
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("accounts:complete_profile"), res.url)

    def test_complete_profile_is_never_redirected(self):
        for field, value in _complete_profile_data().items():
            setattr(self.user, field, value)
        self.user.save()

        self.client.force_login(self.user)
        res = self.client.get(reverse("listings:list"))
        self.assertEqual(res.status_code, 200)

    def test_anonymous_visitors_are_never_redirected(self):
        res = self.client.get(reverse("listings:list"))
        self.assertEqual(res.status_code, 200)

    def test_the_complete_profile_page_itself_is_exempt(self):
        """Otherwise an incomplete profile would redirect to a page that
        immediately redirects back to itself."""
        self.client.force_login(self.user)
        res = self.client.get(reverse("accounts:complete_profile"))
        self.assertEqual(res.status_code, 200)

    def test_admin_is_exempt_even_with_an_incomplete_profile(self):
        self.user.is_staff = True
        self.user.is_superuser = True
        self.user.save()

        self.client.force_login(self.user)
        res = self.client.get("/admin/")
        self.assertEqual(res.status_code, 200)


class CompleteProfileViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(phone="+919000000011")
        MemberStanding.objects.create(user=self.user)
        self.client.force_login(self.user)

    def test_saves_profile_and_redirects_to_the_homepage_by_default(self):
        res = self.client.post(reverse("accounts:complete_profile"), _complete_profile_data())

        self.assertEqual(res.status_code, 302)
        self.assertEqual(res.url, reverse("listings:list"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.has_complete_profile)

    def test_redirects_to_a_same_site_next_url_when_given(self):
        target = reverse("listings:my_listings")
        data = {**_complete_profile_data(), "next": target}

        res = self.client.post(reverse("accounts:complete_profile"), data)

        self.assertEqual(res.url, target)

    def test_rejects_an_off_site_next_url(self):
        """django.utils.http.url_has_allowed_host_and_scheme guards this --
        without it, ?next= would be an open redirect."""
        data = {**_complete_profile_data(), "next": "https://evil.example.com/"}

        res = self.client.post(reverse("accounts:complete_profile"), data)

        self.assertEqual(res.url, reverse("listings:list"))

    def test_whatsapp_and_upi_id_are_optional(self):
        """Neither field is in _complete_profile_data() -- the form must
        still validate without them, since has_complete_profile never
        checks either one."""
        res = self.client.post(reverse("accounts:complete_profile"), _complete_profile_data())
        self.assertEqual(res.status_code, 302)

    def test_can_set_whatsapp_and_upi_id_together_with_the_rest(self):
        data = {**_complete_profile_data(), "whatsapp_number": "+919876500000", "upi_id": "test@okhdfcbank"}

        self.client.post(reverse("accounts:complete_profile"), data)

        self.user.refresh_from_db()
        self.assertEqual(self.user.whatsapp_number, "+919876500000")
        self.assertEqual(self.user.upi_id, "test@okhdfcbank")

    def test_a_malformed_upi_id_is_rejected(self):
        data = {**_complete_profile_data(), "upi_id": "not a upi id"}

        res = self.client.post(reverse("accounts:complete_profile"), data)

        self.assertEqual(res.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.upi_id, "")


class EditExistingProfileViewTests(TestCase):
    """Once a profile is already complete, accounts:complete_profile
    doubles as a self-service "edit your profile" page -- same view, same
    URL, no separate gate re-triggered."""

    def setUp(self):
        self.user = User.objects.create(phone="+919000000012")
        for field, value in _complete_profile_data().items():
            setattr(self.user, field, value)
        self.user.save()
        MemberStanding.objects.create(user=self.user)
        self.client.force_login(self.user)

    def test_shows_the_edit_heading_not_the_registration_one(self):
        res = self.client.get(reverse("accounts:complete_profile"))
        self.assertContains(res, "Your profile")
        self.assertNotContains(res, "Finish setting up your account")

    def test_editing_a_field_saves_and_does_not_re_trigger_the_gate(self):
        data = {**_complete_profile_data(), "city": "Mumbai"}

        res = self.client.post(reverse("accounts:complete_profile"), data)

        self.assertEqual(res.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.city, "Mumbai")

    def test_links_to_my_wins(self):
        res = self.client.get(reverse("accounts:complete_profile"))
        self.assertContains(res, reverse("listings:my_wins"))


class UPIIDFormTests(TestCase):
    def test_valid_upi_id_passes(self):
        from .forms import UPIIDForm
        form = UPIIDForm({"upi_id": "rajath@okhdfcbank"})
        self.assertTrue(form.is_valid())

    def test_malformed_upi_id_is_rejected(self):
        from .forms import UPIIDForm
        form = UPIIDForm({"upi_id": "not a upi id"})
        self.assertFalse(form.is_valid())
        self.assertIn("upi_id", form.errors)


class AddUPIIDViewTests(TestCase):
    """accounts:add_upi_id -- collected lazily (see User.upi_id's own
    comment), used only in settings.PAYMENT_MODE == "direct_upi". Not
    gated by ProfileCompletionMiddleware -- every /accounts/ path is
    exempt (see core.middleware.EXEMPT_PREFIXES), so an incomplete
    profile doesn't block reaching this view."""

    def setUp(self):
        self.user = User.objects.create(phone="+919000000024")
        MemberStanding.objects.create(user=self.user)
        self.client.force_login(self.user)

    def test_login_required(self):
        self.client.logout()
        res = self.client.get(reverse("accounts:add_upi_id"))
        self.assertNotEqual(res.status_code, 200)

    def test_saves_a_valid_upi_id_and_redirects_to_my_listings(self):
        res = self.client.post(reverse("accounts:add_upi_id"), {"upi_id": "rajath@okhdfcbank"})

        self.assertEqual(res.status_code, 302)
        self.assertEqual(res.url, reverse("listings:my_listings"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.upi_id, "rajath@okhdfcbank")

    def test_malformed_upi_id_is_rejected_with_no_save(self):
        res = self.client.post(reverse("accounts:add_upi_id"), {"upi_id": "garbage"})

        self.assertEqual(res.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.upi_id, "")


class DisplayNameTests(TestCase):
    """User.display_name -- what's shown to OTHER members in bid history
    and on a listing's "Seller: ..." line instead of a phone number."""

    def test_first_name_and_last_initial(self):
        user = User.objects.create(phone="+919000000030", first_name="Arjun", last_name="Rao")
        self.assertEqual(user.display_name, "Arjun R.")

    def test_first_name_only_has_no_trailing_initial(self):
        user = User.objects.create(phone="+919000000031", first_name="Arjun", last_name="")
        self.assertEqual(user.display_name, "Arjun")

    def test_falls_back_to_a_generic_label_when_no_name_is_set(self):
        """Covers an account that bypassed profile completion entirely
        (e.g. one created directly via createsuperuser) -- must never fall
        back to showing the phone number instead."""
        user = User.objects.create(phone="+919000000032")
        self.assertEqual(user.display_name, "Member")


class MemberStandingSuspensionTests(TestCase):
    """suspend()/unsuspend() directly, plus the admin bulk actions that
    let a staff member ban/unban a member without going through
    moderation.Report first (see accounts.admin.MemberStandingAdmin)."""

    def setUp(self):
        self.member = User.objects.create(phone="+919000000035")
        self.standing = MemberStanding.objects.create(user=self.member)
        self.admin = User.objects.create(phone="+919000000036", is_staff=True, is_superuser=True)

    def test_unsuspend_lifts_the_ban(self):
        self.standing.suspend(reason="test")
        self.assertTrue(self.standing.is_suspended)

        self.standing.unsuspend()

        self.assertFalse(self.standing.is_suspended)

    def test_unsuspend_keeps_the_suspension_history(self):
        """The reason/who/when a suspension happened stays on the record
        even after it's lifted -- unsuspend() only flips is_suspended."""
        self.standing.suspend(reason="Fraudulent listing.", by_user=self.admin)

        self.standing.unsuspend()

        self.standing.refresh_from_db()
        self.assertEqual(self.standing.suspended_reason, "Fraudulent listing.")
        self.assertEqual(self.standing.suspended_by_id, self.admin.id)

    def test_admin_suspend_selected_action_bans_the_member(self):
        self.client.force_login(self.admin)
        self.client.post(
            "/admin/accounts/memberstanding/",
            {"action": "suspend_selected", "_selected_action": [self.standing.pk]},
        )

        self.standing.refresh_from_db()
        self.assertTrue(self.standing.is_suspended)
        self.assertEqual(self.standing.suspended_by_id, self.admin.id)

    def test_admin_unsuspend_selected_action_lifts_the_ban(self):
        self.standing.suspend(reason="test")

        self.client.force_login(self.admin)
        self.client.post(
            "/admin/accounts/memberstanding/",
            {"action": "unsuspend_selected", "_selected_action": [self.standing.pk]},
        )

        self.standing.refresh_from_db()
        self.assertFalse(self.standing.is_suspended)


class CreateSuperuserIfMissingCommandTests(TestCase):
    """The create_superuser_if_missing management command -- bootstraps one
    admin account from env vars on hosts (Render's free tier included) with
    no shell/one-off-job access to run `createsuperuser` interactively."""

    def test_does_nothing_when_env_vars_are_unset(self):
        call_command("create_superuser_if_missing")

        self.assertFalse(User.objects.exists())

    def test_creates_a_staff_superuser_that_can_authenticate_by_phone(self):
        with patch.dict(os.environ, {
            "DJANGO_SUPERUSER_PHONE": PHONE,
            "DJANGO_SUPERUSER_PASSWORD": "a-real-strong-password-123!",
        }):
            call_command("create_superuser_if_missing")

        user = User.objects.get(phone=PHONE)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.check_password("a-real-strong-password-123!"))

    def test_is_a_no_op_the_second_time_it_runs(self):
        with patch.dict(os.environ, {
            "DJANGO_SUPERUSER_PHONE": PHONE,
            "DJANGO_SUPERUSER_PASSWORD": "first-password-123!",
        }):
            call_command("create_superuser_if_missing")
            call_command("create_superuser_if_missing")  # must not error or overwrite

        self.assertEqual(User.objects.filter(phone=PHONE).count(), 1)
        user = User.objects.get(phone=PHONE)
        self.assertTrue(user.check_password("first-password-123!"))
