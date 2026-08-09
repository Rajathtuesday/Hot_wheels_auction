# accounts/views.py
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.http import QueryDict
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django_ratelimit.decorators import ratelimit

from core.services.turnstile_client import verify_turnstile
from core.utils import get_client_ip
from .forms import CompleteProfileForm, RequestOTPForm, UPIIDForm, VerifyOTPForm
from .services.otp_service import (
    OTPExpired,
    OTPInvalid,
    OTPRequestThrottled,
    OTPTooManyAttempts,
    request_otp,
    verify_otp,
)

# Every rejection/success path in this file logs one line at INFO/WARNING
# through this logger -- reaches the console via the "hotwheels_auction"
# entry in settings.LOGGING (same pattern core.services.turnstile_client and
# whatsapp_client already use). The point: a rendered form error is invisible
# to anyone reading server logs instead of the page -- these lines make "why
# did this request fail" answerable from the terminal alone, not a guess
# from an HTTP status code.
logger = logging.getLogger("hotwheels_auction.accounts")


# SMS sending costs real money per message -- this is the single highest-
# value abuse target in the whole app, hence two independent rate limits
# stacked (per-IP and per-phone), both blocking, matching Rasova's existing
# @ratelimit(key=..., rate=..., block=True) convention.
@ratelimit(key="ip", rate="10/h", block=True)
@ratelimit(key="post:phone", rate="5/h", block=True)
def request_otp_view(request):
    """Step 1 of login/registration: collect a phone number, verify the
    submitter isn't a bot (Turnstile), and send an OTP to it."""
    if request.method == "POST":
        form = RequestOTPForm(request.POST)
        if form.is_valid():
            token = form.cleaned_data["turnstile_token"]
            phone = form.cleaned_data["phone"]
            if not verify_turnstile(token, get_client_ip(request)):
                logger.warning("OTP request for %s rejected: Turnstile verification failed", phone)
                form.add_error(None, "Verification failed, please try again.")
            else:
                try:
                    request_otp(phone, ip=get_client_ip(request), email=form.cleaned_data.get("email", ""))
                    logger.info("OTP request for %s accepted, redirecting to verify", phone)
                    # Phone numbers start with "+", which a raw f-string into
                    # a query string would leave unescaped -- "+" decodes as
                    # a space in a query string, silently corrupting every
                    # phone number here (then VerifyOTPForm's default
                    # whitespace-stripping drops it entirely), which broke
                    # verification for every real browser user while every
                    # automated test still passed (the test client posts a
                    # phone string directly, never through this redirect).
                    # QueryDict.urlencode() encodes "+" correctly.
                    query = QueryDict(mutable=True)
                    query["phone"] = phone
                    return redirect(f"/accounts/verify/?{query.urlencode()}")
                except OTPRequestThrottled as e:
                    logger.warning("OTP request for %s throttled: %s", phone, e)
                    form.add_error(None, str(e))
        else:
            logger.warning("OTP request form failed validation: %s", form.errors.as_text())
    else:
        form = RequestOTPForm()
    return render(request, "accounts/request_otp.html", {"form": form, "otp_channel": settings.OTP_DELIVERY_CHANNEL})


@ratelimit(key="ip", rate="20/h", block=True)
@ratelimit(key="post:phone", rate="10/h", block=True)
def verify_otp_view(request):
    """Step 2: check the code the member typed against the OTP sent in
    request_otp_view, log them in on success."""
    phone = request.GET.get("phone", "")
    if request.method == "POST":
        form = VerifyOTPForm(request.POST)
        if form.is_valid():
            try:
                user = verify_otp(form.cleaned_data["phone"], form.cleaned_data["code"])
                login(request, user)
                logger.info("OTP verified for %s, user logged in", user.phone)
                return redirect("listings:list")
            except (OTPInvalid, OTPExpired, OTPTooManyAttempts) as e:
                logger.warning("OTP verify for %s failed (%s): %s", form.cleaned_data["phone"], type(e).__name__, e)
                form.add_error(None, str(e))
        else:
            logger.warning("OTP verify form failed validation: %s", form.errors.as_text())
    else:
        form = VerifyOTPForm(initial={"phone": phone})
    return render(request, "accounts/verify_otp.html", {"form": form, "phone": phone})


@login_required
def complete_profile_view(request):
    """The "finish registering" page every new member is forced to via
    core.middleware.ProfileCompletionMiddleware before they can use the
    rest of the site -- and, once that's already done, the same view/form/
    template double as a self-service "edit your profile" page (reached
    via the "My profile" nav link, not forced on anyone). GET prefills
    whatever the user has already saved (letting them fix a typo without
    retyping everything); POST validates and saves, then returns them to
    wherever they were headed (`?next=`) or the homepage. The template
    reads request.user.has_complete_profile itself to show the right
    heading/copy for whichever of the two situations this actually is."""
    if request.method == "POST":
        form = CompleteProfileForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            logger.info("Profile completed for %s", request.user.phone)
            next_url = request.POST.get("next") or request.GET.get("next")
            if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                return redirect(next_url)
            return redirect("listings:list")
        else:
            logger.warning("Complete-profile form by %s failed validation: %s", request.user.phone, form.errors.as_text())
    else:
        form = CompleteProfileForm(instance=request.user)
    return render(request, "accounts/complete_profile.html", {
        "form": form, "next": request.GET.get("next", ""),
    })


@login_required
def add_upi_id_view(request):
    """Lazily collected -- see User.upi_id's own comment. Reached from a
    prompt on my_listings.html the first time one of a seller's listings
    sells while settings.PAYMENT_MODE == "direct_upi". Not gated by
    core.middleware.ProfileCompletionMiddleware -- unlike CompleteProfileForm,
    this is genuinely optional for anyone who's only ever bought, never sold."""
    if request.method == "POST":
        form = UPIIDForm(request.POST)
        if form.is_valid():
            request.user.upi_id = form.cleaned_data["upi_id"]
            request.user.save(update_fields=["upi_id"])
            logger.info("UPI ID added for %s", request.user.phone)
            messages.success(request, "Your UPI ID has been saved.")
            return redirect("listings:my_listings")
        else:
            logger.warning("Add-UPI-ID form by %s failed validation: %s", request.user.phone, form.errors.as_text())
    else:
        form = UPIIDForm(initial={"upi_id": request.user.upi_id})
    return render(request, "accounts/add_upi_id.html", {"form": form})


def logout_view(request):
    logout(request)
    return redirect("listings:list")
