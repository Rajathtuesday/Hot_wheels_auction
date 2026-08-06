# core/services/turnstile_client.py
"""
Cloudflare Turnstile verification. Raw `requests`, no SDK, same house style
as the Razorpay integrations in the sibling Rasova/Silvora codebases (a
Turnstile SDK's only real value-add over a plain HTTP call is the same kind
of thin wrapper this module already is).

Deliberately fails CLOSED, not open: if Cloudflare's siteverify endpoint is
unreachable, the request is rejected rather than silently let through. This
is the opposite default from rate-limiting's fail-open elsewhere in this
project -- rate limiting is a capacity guard (fail open protects legitimate
users if the limiter backend hiccups), Turnstile is an anti-bot gate (fail
open here would mean a Cloudflare outage becomes a free pass for every bot).
Don't "fix" this to match rate limiting's convention, they're solving
different problems on purpose.
"""
import logging

import requests
from django.conf import settings

logger = logging.getLogger("hotwheels_auction.core")

TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def verify_turnstile(token: str, remote_ip: str = "") -> bool:
    """Ask Cloudflare whether a Turnstile challenge response is genuine.

    Args:
        token: the client-side widget's response token (submitted by the
            frontend as e.g. "turnstile_token" in the form/request body).
        remote_ip: the real visitor IP (use core.utils.get_client_ip, not
            request.META['REMOTE_ADDR'] directly), passed to Cloudflare as
            an extra signal, optional.

    Returns:
        True only on an explicit Cloudflare success response. Everything
        else -- a missing token, a network failure, a timeout, an HTTP
        error status, or a JSON response with "success": false -- returns
        False. There is no "unknown, assume it's fine" outcome here on
        purpose, see the module docstring above.
    """
    if not token:
        return False

    payload = {
        "secret": settings.TURNSTILE_SECRET_KEY,
        "response": token,
    }
    if remote_ip:
        payload["remoteip"] = remote_ip

    try:
        response = requests.post(TURNSTILE_VERIFY_URL, data=payload, timeout=10)
        response.raise_for_status()
    except requests.RequestException as e:
        logger.error("Turnstile verification request failed, failing closed: %s", e)
        return False

    return bool(response.json().get("success"))
