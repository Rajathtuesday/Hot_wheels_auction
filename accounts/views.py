# accounts/views.py
from django.contrib.auth import login, logout
from django.shortcuts import redirect, render
from django_ratelimit.decorators import ratelimit

from core.services.turnstile_client import verify_turnstile
from core.utils import get_client_ip
from .forms import RequestOTPForm, VerifyOTPForm
from .services.otp_service import (
    OTPExpired,
    OTPInvalid,
    OTPRequestThrottled,
    OTPTooManyAttempts,
    request_otp,
    verify_otp,
)


# SMS sending costs real money per message -- this is the single highest-
# value abuse target in the whole app, hence two independent rate limits
# stacked (per-IP and per-phone), both blocking, matching Rasova's existing
# @ratelimit(key=..., rate=..., block=True) convention.
@ratelimit(key="ip", rate="10/h", block=True)
@ratelimit(key="post:phone", rate="5/h", block=True)
def request_otp_view(request):
    if request.method == "POST":
        form = RequestOTPForm(request.POST)
        if form.is_valid():
            token = form.cleaned_data["turnstile_token"]
            if not verify_turnstile(token, get_client_ip(request)):
                form.add_error(None, "Verification failed, please try again.")
            else:
                phone = form.cleaned_data["phone"]
                try:
                    request_otp(phone, ip=get_client_ip(request))
                    return redirect(f"/accounts/verify/?phone={phone}")
                except OTPRequestThrottled as e:
                    form.add_error(None, str(e))
    else:
        form = RequestOTPForm()
    return render(request, "accounts/request_otp.html", {"form": form})


@ratelimit(key="ip", rate="20/h", block=True)
@ratelimit(key="post:phone", rate="10/h", block=True)
def verify_otp_view(request):
    phone = request.GET.get("phone", "")
    if request.method == "POST":
        form = VerifyOTPForm(request.POST)
        if form.is_valid():
            try:
                user = verify_otp(form.cleaned_data["phone"], form.cleaned_data["code"])
                login(request, user)
                return redirect("listings:list")
            except (OTPInvalid, OTPExpired, OTPTooManyAttempts) as e:
                form.add_error(None, str(e))
    else:
        form = VerifyOTPForm(initial={"phone": phone})
    return render(request, "accounts/verify_otp.html", {"form": form, "phone": phone})


def logout_view(request):
    logout(request)
    return redirect("listings:list")
