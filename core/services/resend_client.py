# core/services/resend_client.py
"""
Temporary OTP delivery channel via Resend (https://resend.com), used while
settings.OTP_DELIVERY_CHANNEL == "email" -- a stand-in for real testers to
receive codes before the Meta WhatsApp Business Platform registration (see
whatsapp_client.py) is actually done. Plain transactional email needs no
template pre-approval, unlike WhatsApp, which is exactly why this unblocks
testing today.

Same house style as whatsapp_client.py/turnstile_client.py/razorpay_client.py:
raw `requests`, no SDK, DEBUG-console fallback so the whole OTP flow stays
testable with zero Resend credentials configured.
"""
import logging

import requests
from django.conf import settings

logger = logging.getLogger("hotwheels_auction.core")

RESEND_API_URL = "https://api.resend.com/emails"


def send_otp_email(email: str, code: str) -> bool:
    """Send an OTP code to an email address via Resend.

    Returns:
        True if the email was (or, in DEBUG, would have been) sent
        successfully; False otherwise -- callers (see accounts.services.
        otp_service) should treat a False return as "the OTP didn't
        actually go out."
    """
    subject = f"{code} is your Hot Wheels Auctions code"
    # A bare one-line "here's your code" plain-text email is exactly the
    # shape Gmail's spam filter is most suspicious of, especially from a
    # brand-new sending address with no prior reputation -- a real HTML
    # part, a plain-text part that isn't just the code alone, and an
    # identifiable sender/footer all help, though the DNS-level fixes
    # (SPF/DKIM/DMARC on the sending domain) matter more than content ever
    # can. See the deliverability checklist in this function's caller-facing
    # docs / chat history for what to check on the Resend/DNS side.
    text = (
        f"Hi,\n\n"
        f"Someone (hopefully you) requested a login code for Hot Wheels Auctions.\n\n"
        f"Your code: {code}\n\n"
        f"This code expires in {settings.OTP_VALIDITY_MINUTES} minutes and can only be used once. "
        "If you didn't request this, you can safely ignore this email -- no account changes were made.\n\n"
        "-- Hot Wheels Auctions"
    )
    html = (
        "<div style=\"font-family:sans-serif;font-size:15px;color:#222;line-height:1.5\">"
        "<p>Hi,</p>"
        "<p>Someone (hopefully you) requested a login code for <strong>Hot Wheels Auctions</strong>.</p>"
        f"<p style=\"font-size:28px;font-weight:bold;letter-spacing:4px;margin:24px 0\">{code}</p>"
        f"<p>This code expires in {settings.OTP_VALIDITY_MINUTES} minutes and can only be used once. "
        "If you didn't request this, you can safely ignore this email &mdash; no account changes were made.</p>"
        "<p style=\"color:#888;font-size:13px;margin-top:32px\">Hot Wheels Auctions</p>"
        "</div>"
    )

    if settings.DEBUG:
        logger.info("[DEV EMAIL OTP to %s] code=%s", email, code)
        return True

    if not (settings.RESEND_API_KEY and settings.RESEND_FROM_EMAIL):
        logger.error("No Resend credentials configured -- OTP email to %s NOT sent", email)
        return False

    try:
        response = requests.post(
            RESEND_API_URL,
            json={
                "from": settings.RESEND_FROM_EMAIL,
                "to": [email],
                "subject": subject,
                "text": text,
                "html": html,
            },
            headers={"Authorization": f"Bearer {settings.RESEND_API_KEY}"},
            timeout=15,
        )
        response.raise_for_status()
        return True
    except requests.RequestException as e:
        logger.error("OTP email send to %s failed: %s", email, e)
        return False
