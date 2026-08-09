# core/services/whatsapp_client.py
"""
Outbound WhatsApp messages via Meta's WhatsApp Cloud API, called directly -- not
through a BSP reseller (Gupshup/MSG91/Twilio all just wrap this same underlying
API). Raw `requests`, no SDK, same house style as turnstile_client.py/razorpay_client.py.

Requires, before any real message can send:
  1. A Meta Business Account + WhatsApp Business Platform access (the "Meta API
     registration" this was built ahead of -- see WHATSAPP_* in settings.py, all
     blank until that's done).
  2. An APPROVED message template for each thing this sends -- WhatsApp does not
     allow free-form business-initiated text at all -- every send references a
     pre-approved template by name, with the actual content passed as template
     parameters, never composed here. See WHATSAPP_*_TEMPLATE_NAME in settings.py,
     one per template: OTP (AUTHENTICATION category), win/sale notifications
     (UTILITY category -- transactional, tied to a specific auction, not a
     marketing message).

Same DEBUG-console pattern as core.services.sms_client used to -- the whole
register/login/close flow stays fully testable, at zero cost, with no WhatsApp
credentials configured at all.

The exact template payload shapes below (particularly the OTP button component,
a "copy code" button -- appropriate here since this is a website, not a native
app that could use one-tap autofill) are a best-effort against Meta's
public Cloud API docs, not yet exercised against a real approved template -- verify
against https://developers.facebook.com/docs/whatsapp/cloud-api/guides/send-message-templates
before the first real send of each one. Meta has changed template requirements
before; don't treat this as more certain than it is.
"""
import logging

import requests
from django.conf import settings

logger = logging.getLogger("hotwheels_auction.core")

GRAPH_API_VERSION = "v21.0"


def _send_template_message(phone: str, template_name: str, components: list, *, log_label: str) -> bool:
    """Shared plumbing behind every WhatsApp send in this module -- one
    Graph API call, one auth header, one DEBUG/credentials/error-handling
    shape. `components` is Meta's own template-components structure
    (body/button parameter lists), built by each caller below since the
    parameters differ per template."""
    if settings.DEBUG:
        logger.info("[DEV WHATSAPP %s to %s] template=%s components=%s", log_label, phone, template_name, components)
        return True

    if not (settings.WHATSAPP_ACCESS_TOKEN and settings.WHATSAPP_PHONE_NUMBER_ID):
        logger.error("No WhatsApp Business API credentials configured -- %s to %s NOT sent", log_label, phone)
        return False

    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": phone.lstrip("+"),
        "type": "template",
        "template": {"name": template_name, "language": {"code": "en_US"}, "components": components},
    }
    try:
        response = requests.post(
            url, json=payload, timeout=15,
            headers={"Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}"},
        )
        response.raise_for_status()
        return True
    except requests.RequestException as e:
        logger.error("WhatsApp %s send to %s failed: %s", log_label, phone, e)
        return False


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
    components = [
        {"type": "body", "parameters": [{"type": "text", "text": code}]},
        # "Copy code" button, not one-tap autofill -- autofill only works
        # from inside a native Android app (needs the app's package name +
        # signature hash registered on the template button), which doesn't
        # apply here since this is a website. Copy-code just puts the code
        # on the clipboard, works from any device.
        {"type": "button", "sub_type": "copy_code", "index": "0", "parameters": [{"type": "coupon_code", "coupon_code": code}]},
    ]
    return _send_template_message(phone, settings.WHATSAPP_OTP_TEMPLATE_NAME, components, log_label="OTP")


def send_win_notification(phone: str, *, listing_title: str, amount: str) -> bool:
    """Tell the winning bidder they won, the moment a listing closes sold
    -- see listings.services.listing_service.close_listing_if_due, called
    outside its row lock like every other external call in this project.
    Template parameter order (title, then amount) must match whatever the
    approved WHATSAPP_WIN_TEMPLATE_NAME template actually expects."""
    components = [{"type": "body", "parameters": [
        {"type": "text", "text": listing_title}, {"type": "text", "text": amount},
    ]}]
    return _send_template_message(phone, settings.WHATSAPP_WIN_TEMPLATE_NAME, components, log_label="WIN NOTIFICATION")


def send_sale_notification(phone: str, *, listing_title: str, amount: str) -> bool:
    """Tell the seller their listing sold, the moment it closes -- same
    trigger point as send_win_notification above, just the other party."""
    components = [{"type": "body", "parameters": [
        {"type": "text", "text": listing_title}, {"type": "text", "text": amount},
    ]}]
    return _send_template_message(phone, settings.WHATSAPP_SALE_TEMPLATE_NAME, components, log_label="SALE NOTIFICATION")
