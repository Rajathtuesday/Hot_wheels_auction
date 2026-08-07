# payments/views.py
"""
HTTP layer for Razorpay webhooks ONLY -- parse the signed payload, verify
it, call one payment_service function, return 200. No business logic
here, same views.py/services.py split as every other app in this project.
"""
import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.http import HttpResponse, HttpResponseBadRequest
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .services.payment_service import confirm_payment, mark_payment_failed

logger = logging.getLogger("hotwheels_auction.payments")


def _verify_signature(payload_body: bytes, signature: str) -> bool:
    """Verifies a Razorpay webhook's X-Razorpay-Signature header --
    HMAC-SHA256 of the raw request body, keyed with
    settings.RAZORPAY_WEBHOOK_SECRET, hex-digested. Uses
    hmac.compare_digest, never `==` -- a naive string comparison leaks
    timing information (it returns as soon as the first byte differs),
    which is exactly the kind of side channel an attacker can use to
    forge a valid signature one byte at a time. Fails CLOSED: a missing
    signature, an unconfigured secret, or any mismatch all return False,
    same posture as core.services.turnstile_client.verify_turnstile.
    """
    if not signature or not settings.RAZORPAY_WEBHOOK_SECRET:
        return False
    expected = hmac.new(
        settings.RAZORPAY_WEBHOOK_SECRET.encode(), payload_body, hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


@csrf_exempt
@require_POST
def razorpay_webhook_view(request):
    """Entry point for every Razorpay webhook event this project
    subscribes to (see the Phase 2 plan for the exact list and why each
    one's there). @csrf_exempt because Razorpay can't send a Django CSRF
    token -- but that's not a hole: every request is signature-verified
    below BEFORE anything else runs, which is what actually protects this
    endpoint. csrf_exempt without that check would be the real hole.
    """
    signature = request.META.get("HTTP_X_RAZORPAY_SIGNATURE", "")
    if not _verify_signature(request.body, signature):
        logger.warning("Razorpay webhook rejected: invalid or missing signature.")
        return HttpResponseBadRequest("Invalid signature")

    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("Razorpay webhook rejected: body wasn't valid JSON.")
        return HttpResponseBadRequest("Invalid payload")

    event = payload.get("event", "")
    logger.info("Razorpay webhook received: %s", event)

    if event == "payment.captured":
        entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
        confirm_payment(razorpay_order_id=entity.get("order_id"), razorpay_payment_id=entity.get("id"))
    elif event == "payment.failed":
        entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
        mark_payment_failed(razorpay_order_id=entity.get("order_id"), razorpay_status=entity.get("status", "failed"))
    else:
        # Every other subscribed event (payment.dispute.*, account.*,
        # fund_account.validation.*) is logged for now, not yet acted on --
        # handlers for those land with the seller payout-KYC flow, not
        # built yet (see this project's Phase 2 plan for why that's a
        # deliberate, separate next step, not an oversight here).
        logger.info("Razorpay webhook event '%s' received but not yet handled.", event)

    # Always 200 once the signature checks out, even for an event this
    # project doesn't act on yet -- a non-2xx response makes Razorpay
    # retry (and eventually disable) the webhook, which is the wrong
    # outcome for "we got this, just don't do anything with it yet".
    return HttpResponse(status=200)
