# accounts/services/otp_service.py
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.utils import timezone

from core.services.resend_client import send_otp_email
from core.services.whatsapp_client import send_whatsapp_otp
from ..models import MemberStanding, PhoneOTP, User


class OTPRequestThrottled(Exception):
    """A code was already requested very recently -- distinct from the
    django_ratelimit layer at the view, this is a business-rule cooldown
    (don't let someone spam-resend and burn through SMS credits)."""


class OTPInvalid(Exception):
    """Raised for a wrong code, or when there's no pending (unconsumed,
    unexpired) code for the phone number at all -- e.g. it was already
    used, or none was ever requested."""


class OTPExpired(Exception):
    """Raised when the most recent code for this phone exists but its
    expires_at has already passed (see settings.OTP_VALIDITY_MINUTES)."""


class OTPTooManyAttempts(Exception):
    """Raised once a code's wrong-guess count reaches settings.OTP_MAX_ATTEMPTS
    -- caps brute-forcing a short numeric OTP. The caller has to request a
    fresh code; this one is permanently dead even if the validity window
    hasn't expired yet."""


RESEND_COOLDOWN = timedelta(seconds=30)


def request_otp(phone: str, ip: str = "", email: str = "") -> PhoneOTP:
    """Generate and "send" (see core.services.whatsapp_client, or
    core.services.resend_client when settings.OTP_DELIVERY_CHANNEL ==
    "email") a fresh OTP code for a phone number.

    `email` is only used (and only required by the caller) when the
    delivery channel is "email" -- a temporary stand-in for testers while
    real WhatsApp sending isn't set up yet. It's persisted on the PhoneOTP
    row purely for support traceability ("what address did we actually
    send this to"), the same reasoning as requested_ip below.

    Enforces a short cooldown (RESEND_COOLDOWN) against the SAME phone
    requesting another code while an unconsumed one is still outstanding --
    a business-rule guard distinct from the per-IP/per-phone rate limits
    already applied at the view layer, this one exists specifically so a
    user mashing "resend" doesn't burn through message credits for no reason.

    Does not return the plaintext code -- it only ever leaves this function
    via the SMS itself (or the console log, in DEBUG). Raises
    OTPRequestThrottled if the cooldown hasn't elapsed yet.
    """
    recent = PhoneOTP.objects.filter(phone=phone, consumed_at__isnull=True).order_by("-created_at").first()
    if recent and (timezone.now() - recent.created_at) < RESEND_COOLDOWN:
        raise OTPRequestThrottled("Wait a few seconds before requesting another code.")

    # secrets.randbelow(), not random.randint() -- this code gates account
    # access, it needs a CSPRNG, not the Mersenne Twister `random` uses
    # (predictable from enough prior output, the wrong primitive for
    # anything security-critical even though attempts are already capped
    # at OTP_MAX_ATTEMPTS and the code expires in OTP_VALIDITY_MINUTES).
    code = f"{secrets.randbelow(10 ** settings.OTP_LENGTH):0{settings.OTP_LENGTH}d}"
    otp = PhoneOTP.objects.create(
        phone=phone,
        code_hash=make_password(code),
        expires_at=timezone.now() + timedelta(minutes=settings.OTP_VALIDITY_MINUTES),
        requested_ip=ip,
        email=email,
    )
    if settings.OTP_DELIVERY_CHANNEL == "email":
        send_otp_email(email, code)
    else:
        send_whatsapp_otp(phone, code)
    return otp


def verify_otp(phone: str, code: str) -> User:
    """Verifies the most recent unconsumed code for this phone. On success,
    creates the User (+ MemberStanding) if this is their first successful
    verification -- registration and login share this exact path, there's
    no separate "sign up" step beyond verifying your phone for the first time."""
    otp = PhoneOTP.objects.filter(phone=phone, consumed_at__isnull=True).order_by("-created_at").first()
    if otp is None:
        raise OTPInvalid("No pending code for this number, request a new one.")

    if timezone.now() >= otp.expires_at:
        raise OTPExpired("This code has expired, request a new one.")

    if otp.attempts >= settings.OTP_MAX_ATTEMPTS:
        raise OTPTooManyAttempts("Too many incorrect attempts, request a new code.")

    if not check_password(code, otp.code_hash):
        otp.attempts += 1
        otp.save(update_fields=["attempts"])
        raise OTPInvalid("Incorrect code.")

    otp.consumed_at = timezone.now()
    otp.save(update_fields=["consumed_at"])

    user, created = User.objects.get_or_create(phone=phone, defaults={"phone_verified_at": timezone.now()})
    if not created and user.phone_verified_at is None:
        user.phone_verified_at = timezone.now()
        user.save(update_fields=["phone_verified_at"])
    if created:
        MemberStanding.objects.create(user=user)

    return user
