# core/services/whatsapp_client.py
"""
OTP delivery via Meta's WhatsApp Cloud API, called directly -- not through a BSP
reseller (Gupshup/MSG91/Twilio all just wrap this same underlying API). Raw
`requests`, no SDK, same house style as turnstile_client.py/razorpay_client.py.

Requires, before any real message can send:
  1. A Meta Business Account + WhatsApp Business Platform access (the "Meta API
     registration" this was built ahead of -- see WHATSAPP_* in settings.py, all
     blank until that's done).
  2. An APPROVED message template in the AUTHENTICATION category. WhatsApp does not
     allow free-form text for OTP messages -- every send references a pre-approved
     template by name (WHATSAPP_OTP_TEMPLATE_NAME), with the code passed as a
     template parameter, not composed here.

Same DEBUG-console pattern as core.services.sms_client -- the whole register/login
flow stays fully testable, at zero cost, with no WhatsApp credentials configured at
all, exactly like SMS already was.

The exact template payload shape below (particularly the "button" component, used
for WhatsApp's one-tap autofill on Android) is a best-effort against Meta's public
Cloud API docs, not yet exercised against a real approved template -- verify against
https://developers.facebook.com/docs/whatsapp/cloud-api/guides/send-message-templates
before the first real send. Meta has changed authentication-template requirements
before; don't treat this as more certain than it is.
"""
import logging

import requests
from django.conf import settings

logger = logging.getLogger("hotwheels_auction.core")

GRAPH_API_VERSION = "v21.0"


def send_whatsapp_otp(phone: str, code: str) -> bool:
    """Send an OTP code to a phone number via a pre-approved WhatsApp
    AUTHENTICATION template.

    Args:
        phone: E.164 phone number (e.g. "+919876543210").
        code: the plain OTP digits -- passed as a template parameter, WhatsApp
            renders the actual message text from the approved template, this
            function never composes free-form message copy.

    Returns:
        True if the message was (or, in DEBUG, would have been) sent
        successfully; False otherwise -- callers (see accounts.services.otp_service)
        should treat a False return as "the OTP didn't actually go out."
    """
    if settings.DEBUG:
        logger.info("[DEV WHATSAPP OTP to %s] code: %s", phone, code)
        return True

    if not (settings.WHATSAPP_ACCESS_TOKEN and settings.WHATSAPP_PHONE_NUMBER_ID):
        logger.error("No WhatsApp Business API credentials configured -- OTP to %s NOT sent", phone)
        return False

    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": phone.lstrip("+"),
        "type": "template",
        "template": {
            "name": settings.WHATSAPP_OTP_TEMPLATE_NAME,
            "language": {"code": "en_US"},
            "components": [
                {"type": "body", "parameters": [{"type": "text", "text": code}]},
                # One-tap autofill on Android -- the button's own parameter must
                # repeat the code (Meta's template spec, not this function's choice).
                {"type": "button", "sub_type": "url", "index": "0", "parameters": [{"type": "text", "text": code}]},
            ],
        },
    }
    try:
        response = requests.post(
            url, json=payload, timeout=15,
            headers={"Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}"},
        )
        response.raise_for_status()
        return True
    except requests.RequestException as e:
        logger.error("WhatsApp OTP send to %s failed: %s", phone, e)
        return False
