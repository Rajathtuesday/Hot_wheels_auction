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
    text = (
        f"Your verification code is {code}.\n\n"
        f"It expires in {settings.OTP_VALIDITY_MINUTES} minutes. "
        "If you didn't request this, you can ignore this email."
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
            },
            headers={"Authorization": f"Bearer {settings.RESEND_API_KEY}"},
            timeout=15,
        )
        response.raise_for_status()
        return True
    except requests.RequestException as e:
        logger.error("OTP email send to %s failed: %s", email, e)
        return False
