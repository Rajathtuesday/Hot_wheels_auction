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
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .forms import DisputeForm, SellerPayoutForm
from .models import Payment
from .services.payment_service import (
    ACCOUNT_EVENT_TO_STATUS,
    PayoutSetupError,
    confirm_payment,
    create_seller_payout_account,
    mark_payment_failed,
    raise_dispute,
    update_linked_account_status,
)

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
    elif event in ACCOUNT_EVENT_TO_STATUS:
        entity = payload.get("payload", {}).get("account", {}).get("entity", {})
        update_linked_account_status(razorpay_account_id=entity.get("id"), status=ACCOUNT_EVENT_TO_STATUS[event])
    else:
        # payment.dispute.* (Razorpay's own bank/card chargeback mechanism, separate
        # from this project's own Dispute model) and fund_account.validation.* (bank
        # penny-drop verification) are logged for now, not acted on -- explicitly out
        # of scope, see this project's Phase 2 payout-KYC plan for why.
        logger.info("Razorpay webhook event '%s' received but not yet handled.", event)

    # Always 200 once the signature checks out, even for an event this
    # project doesn't act on yet -- a non-2xx response makes Razorpay
    # retry (and eventually disable) the webhook, which is the wrong
    # outcome for "we got this, just don't do anything with it yet".
    return HttpResponse(status=200)


@login_required
def seller_payout_setup_view(request):
    """One-time form for a seller to submit Razorpay Route payout details -- see
    payment_service.create_seller_payout_account for why this is a plain Form, not a
    ModelForm (PAN/bank details never touch a model field). If the seller already has a
    RazorpayLinkedAccount, there's nothing to fill in -- show its current status instead
    of the form (no edit-after-submit in this pass, matches Razorpay reviewing what was
    actually submitted)."""
    existing = getattr(request.user, "razorpay_linked_account", None)
    if existing is not None:
        return render(request, "payments/payout_setup.html", {"existing_account": existing})

    if request.method == "POST":
        form = SellerPayoutForm(request.POST)
        if form.is_valid():
            try:
                create_seller_payout_account(user=request.user, **form.cleaned_data)
                messages.success(request, "Payout details submitted. Razorpay will review them shortly.")
                return redirect("payments:payout_setup")
            except PayoutSetupError as e:
                form.add_error(None, str(e))
    else:
        form = SellerPayoutForm(initial={"legal_business_name": request.user.get_full_name()})
    return render(request, "payments/payout_setup.html", {"form": form})


@login_required
def payment_status_view(request, public_id):
    """One page, two roles -- same "one view, two parties" shape as
    listings.contact_reveal_view. Shows the buyer their pay-now link / hold status, and
    the seller their payout-setup prompt / payout status, depending on which one is
    looking. Neither party can see the other's side is any different -- the template
    branches entirely on who request.user is relative to this Payment."""
    payment = get_object_or_404(
        Payment.objects.select_related("listing", "winner", "seller"), public_id=public_id,
    )
    if request.user.id not in (payment.winner_id, payment.seller_id) and not request.user.is_staff:
        return HttpResponseForbidden("Not available.")

    is_buyer = request.user.id == payment.winner_id
    linked_account = getattr(payment.seller, "razorpay_linked_account", None)
    has_dispute = hasattr(payment, "dispute")
    return render(request, "payments/payment_status.html", {
        "payment": payment, "is_buyer": is_buyer, "linked_account": linked_account, "has_dispute": has_dispute,
    })


@login_required
def raise_dispute_view(request, public_id):
    """"Report a problem" -- either party can open one Dispute per Payment, and only
    while the money is actually paid_held (see raise_dispute's own docstring: its whole
    effect is pausing auto_release_at, which is meaningless before payment or after the
    payment has already left/refunded/expired)."""
    payment = get_object_or_404(Payment, public_id=public_id)
    if request.user.id not in (payment.winner_id, payment.seller_id):
        return HttpResponseForbidden("Not available.")

    if payment.status != "paid_held":
        messages.error(request, "A dispute can only be raised while payment is held in escrow.")
        return redirect("payments:status", public_id=public_id)
    if hasattr(payment, "dispute"):
        messages.error(request, "A dispute has already been raised for this payment.")
        return redirect("payments:status", public_id=public_id)

    if request.method == "POST":
        form = DisputeForm(request.POST, request.FILES)
        if form.is_valid():
            raise_dispute(
                payment=payment, raised_by=request.user,
                reason=form.cleaned_data["reason"], details=form.cleaned_data["details"],
                evidence_photo=form.cleaned_data.get("evidence_photo"),
            )
            logger.info("Dispute raised on payment %s by %s", payment.id, request.user.phone)
            messages.success(request, "Your report has been submitted. An admin will review it shortly.")
            return redirect("payments:status", public_id=public_id)
    else:
        form = DisputeForm()
    return render(request, "payments/raise_dispute.html", {"payment": payment, "form": form})
