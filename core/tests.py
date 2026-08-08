from unittest.mock import patch

from django.conf import settings
from django.template import Context, Template
from django.test import TestCase, override_settings

from core.services.whatsapp_client import send_whatsapp_otp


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
