# core/services/sms_client.py
"""
SMS sending, pluggable behind one function so swapping in a real provider
(MSG91, Twilio, etc.) later is a one-function change, not a rewrite.

Right now this only has a console backend -- same idea as Django's own
console email backend for local dev: in DEBUG, the OTP is logged instead of
actually sent, so the whole registration/login flow is fully testable
without a real SMS account or spending money per test run. Wire a real
provider in here before any real phone number ever needs to receive
anything, this is the one place that needs it.
"""
import logging

from django.conf import settings

logger = logging.getLogger("hotwheels_auction.core")


def send_sms(phone: str, message: str) -> bool:
    """Send a text message to a phone number.

    Args:
        phone: E.164 phone number (e.g. "+919876543210").
        message: the plain-text message body.

    Returns:
        True if the message was (or, in DEBUG, would have been) sent
        successfully; False otherwise. In DEBUG, always logs the message
        to the console and returns True without a real provider configured.
        Outside DEBUG with no provider wired in yet, logs an error and
        returns False -- callers (see accounts.services.otp_service) should
        treat a False return as "the OTP didn't actually go out."
    """
    if settings.DEBUG:
        logger.info("[DEV SMS to %s] %s", phone, message)
        return True

    # TODO: wire a real provider here (MSG91 / Twilio) before public launch.
    # Raw `requests` call, no SDK, same house style as turnstile_client.py
    # and the Razorpay integrations in the sibling codebases.
    logger.error("No real SMS provider configured -- message to %s NOT sent: %s", phone, message)
    return False
