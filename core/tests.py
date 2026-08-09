from unittest.mock import patch

from django.conf import settings
from django.template import Context, Template
from django.test import TestCase, override_settings
from django.urls import reverse

from core.services.resend_client import send_otp_email
from core.services.whatsapp_client import send_sale_notification, send_whatsapp_otp, send_win_notification
from core.templatetags.upi_qr import build_upi_uri, upi_qr_code


class CachebustStaticTagTests(TestCase):
    """core.templatetags.cachebust -- fixes the "edited CSS, still looks
    old until I hard refresh" local-dev annoyance. See the tag's own
    docstring for why: DEBUG mode serves static files from an unversioned
    url with no explicit Cache-Control header, which browsers then cache
    on their own heuristic terms."""

    def _render(self):
        template = Template("{% load cachebust %}{% cachebust_static 'css/theme.css' %}")
        return template.render(Context({}))

    @override_settings(DEBUG=True)
    def test_appends_the_file_mtime_as_a_version_query_param_in_debug(self):
        rendered = self._render()
        disk_path = settings.STATICFILES_DIRS[0] / "css/theme.css"
        expected_version = int(disk_path.stat().st_mtime)
        self.assertIn(f"?v={expected_version}", rendered)

    @override_settings(DEBUG=False)
    def test_is_a_plain_passthrough_outside_debug(self):
        """Production already gets real cache-busting for free from
        WhiteNoise's hashed manifest filenames (see STORAGES["staticfiles"]
        in settings.py) -- this tag must not add its own query string on
        top of that there, it would be redundant at best."""
        rendered = self._render()
        self.assertNotIn("?v=", rendered)


class SendWhatsappOTPTests(TestCase):
    """core.services.whatsapp_client.send_whatsapp_otp -- OTP delivery via
    Meta's WhatsApp Cloud API directly. See that module's own docstring for
    why: no BSP reseller, and every send references a pre-approved
    AUTHENTICATION-category template rather than composing free text."""

    @override_settings(DEBUG=True)
    def test_debug_mode_never_makes_a_real_call(self):
        with patch("core.services.whatsapp_client.requests.post") as mock_post:
            result = send_whatsapp_otp("+919876543210", "123456")

        self.assertTrue(result)
        mock_post.assert_not_called()

    @override_settings(DEBUG=False, WHATSAPP_ACCESS_TOKEN="", WHATSAPP_PHONE_NUMBER_ID="")
    def test_returns_false_with_no_credentials_configured(self):
        with patch("core.services.whatsapp_client.requests.post") as mock_post:
            result = send_whatsapp_otp("+919876543210", "123456")

        self.assertFalse(result)
        mock_post.assert_not_called()

    @override_settings(DEBUG=False, WHATSAPP_ACCESS_TOKEN="test-token", WHATSAPP_PHONE_NUMBER_ID="123", WHATSAPP_OTP_TEMPLATE_NAME="otp_login")
    def test_sends_the_code_as_a_template_parameter(self):
        with patch("core.services.whatsapp_client.requests.post") as mock_post:
            mock_post.return_value.raise_for_status.return_value = None
            result = send_whatsapp_otp("+919876543210", "654321")

        self.assertTrue(result)
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-token")
        body_params = kwargs["json"]["template"]["components"][0]["parameters"]
        self.assertEqual(body_params[0]["text"], "654321")

    @override_settings(DEBUG=False, WHATSAPP_ACCESS_TOKEN="test-token", WHATSAPP_PHONE_NUMBER_ID="123")
    def test_a_failed_request_returns_false_not_an_exception(self):
        import requests
        with patch("core.services.whatsapp_client.requests.post", side_effect=requests.RequestException("network error")):
            result = send_whatsapp_otp("+919876543210", "123456")

        self.assertFalse(result)


class SendOtpEmailTests(TestCase):
    """core.services.resend_client.send_otp_email -- the temporary
    Resend-based OTP channel used while settings.OTP_DELIVERY_CHANNEL ==
    "email", standing in for testers before WhatsApp is registered."""

    @override_settings(DEBUG=True)
    def test_debug_mode_never_makes_a_real_call(self):
        with patch("core.services.resend_client.requests.post") as mock_post:
            result = send_otp_email("tester@example.com", "123456")

        self.assertTrue(result)
        mock_post.assert_not_called()

    @override_settings(DEBUG=False, RESEND_API_KEY="", RESEND_FROM_EMAIL="")
    def test_returns_false_with_no_credentials_configured(self):
        with patch("core.services.resend_client.requests.post") as mock_post:
            result = send_otp_email("tester@example.com", "123456")

        self.assertFalse(result)
        mock_post.assert_not_called()

    @override_settings(DEBUG=False, RESEND_API_KEY="test-key", RESEND_FROM_EMAIL="otp@example.com")
    def test_sends_the_code_in_the_email_body(self):
        with patch("core.services.resend_client.requests.post") as mock_post:
            mock_post.return_value.raise_for_status.return_value = None
            result = send_otp_email("tester@example.com", "654321")

        self.assertTrue(result)
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(kwargs["json"]["from"], "otp@example.com")
        self.assertEqual(kwargs["json"]["to"], ["tester@example.com"])
        self.assertIn("654321", kwargs["json"]["text"])
        self.assertIn("654321", kwargs["json"]["subject"])

    @override_settings(DEBUG=False, RESEND_API_KEY="test-key", RESEND_FROM_EMAIL="otp@example.com")
    def test_a_failed_request_returns_false_not_an_exception(self):
        import requests
        with patch("core.services.resend_client.requests.post", side_effect=requests.RequestException("network error")):
            result = send_otp_email("tester@example.com", "123456")

        self.assertFalse(result)


class UpiQrCodeTagTests(TestCase):
    """core.templatetags.upi_qr.upi_qr_code -- the scannable UPI payment
    QR on the contact-reveal page (direct_upi mode). Generated server-side,
    embedded as base64, never round-trips through a third-party QR API."""

    def test_returns_a_png_data_uri_for_a_valid_upi_id(self):
        result = upi_qr_code("seller@okhdfcbank", "420.00", "Seller Name")
        self.assertTrue(result.startswith("data:image/png;base64,"))
        self.assertGreater(len(result), len("data:image/png;base64,"))

    def test_returns_empty_string_when_no_upi_id(self):
        self.assertEqual(upi_qr_code("", "420.00"), "")
        self.assertEqual(upi_qr_code(None, "420.00"), "")

    def test_encodes_the_upi_id_and_amount_into_the_underlying_uri(self):
        uri = build_upi_uri("seller@okhdfcbank", "420.00", "Seller Name")
        self.assertTrue(uri.startswith("upi://pay?"))
        self.assertIn("pa=seller%40okhdfcbank", uri)
        self.assertIn("am=420.00", uri)
        self.assertIn("pn=Seller%20Name", uri)
        self.assertIn("cu=INR", uri)

    def test_falls_back_to_the_upi_id_as_payee_name_when_none_given(self):
        uri = build_upi_uri("seller@okhdfcbank", "420.00")
        self.assertIn("pn=seller%40okhdfcbank", uri)


class WinAndSaleNotificationTests(TestCase):
    """send_win_notification/send_sale_notification -- announced the
    moment a listing closes sold (listings.services.listing_service.close_listing_if_due),
    independent of PAYMENT_MODE. Share _send_template_message with
    send_whatsapp_otp, just a different template + parameters."""

    @override_settings(DEBUG=True)
    def test_debug_mode_never_makes_a_real_call_for_either(self):
        with patch("core.services.whatsapp_client.requests.post") as mock_post:
            won = send_win_notification("+919876543210", listing_title="Twin Mill", amount="500")
            sold = send_sale_notification("+919876543211", listing_title="Twin Mill", amount="500")

        self.assertTrue(won)
        self.assertTrue(sold)
        mock_post.assert_not_called()

    @override_settings(DEBUG=False, WHATSAPP_ACCESS_TOKEN="test-token", WHATSAPP_PHONE_NUMBER_ID="123", WHATSAPP_WIN_TEMPLATE_NAME="auction_won")
    def test_win_notification_sends_the_title_and_amount_as_template_parameters(self):
        with patch("core.services.whatsapp_client.requests.post") as mock_post:
            mock_post.return_value.raise_for_status.return_value = None
            send_win_notification("+919876543210", listing_title="Twin Mill", amount="500")

        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["json"]["template"]["name"], "auction_won")
        params = kwargs["json"]["template"]["components"][0]["parameters"]
        self.assertEqual(params[0]["text"], "Twin Mill")
        self.assertEqual(params[1]["text"], "500")

    @override_settings(DEBUG=False, WHATSAPP_ACCESS_TOKEN="", WHATSAPP_PHONE_NUMBER_ID="")
    def test_returns_false_with_no_credentials_configured(self):
        result = send_sale_notification("+919876543210", listing_title="Twin Mill", amount="500")
        self.assertFalse(result)


class TermsAndPrivacyPageTests(TestCase):
    """core:terms/core:privacy -- static legal pages, no auth, no DB."""

    def test_terms_page_renders(self):
        res = self.client.get(reverse("core:terms"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Terms and Conditions")

    def test_privacy_page_renders(self):
        res = self.client.get(reverse("core:privacy"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Privacy Policy")

    def test_terms_links_to_privacy(self):
        res = self.client.get(reverse("core:terms"))
        self.assertContains(res, reverse("core:privacy"))

    def test_footer_links_appear_on_every_page(self):
        res = self.client.get(reverse("listings:home"))
        self.assertContains(res, reverse("core:terms"))
        self.assertContains(res, reverse("core:privacy"))

