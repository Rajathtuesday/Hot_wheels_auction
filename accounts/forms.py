# accounts/forms.py
import re

from django import forms
from django.conf import settings

from core.forms import HoneypotMixin
from .models import User

UPI_ID_RE = re.compile(r"^[\w.-]+@[\w]+$")


class RequestOTPForm(HoneypotMixin, forms.Form):
    phone = forms.CharField(max_length=15, help_text="E.164 format, e.g. +919876543210.")
    # Only actually required while settings.OTP_DELIVERY_CHANNEL == "email"
    # (see accounts.services.otp_service) -- the temporary Resend-based
    # testing channel used before WhatsApp is registered. Left as a plain
    # optional field otherwise so this form doesn't change shape depending
    # on settings when the real (default) WhatsApp channel is active.
    email = forms.EmailField(required=False, help_text="Where to send your code -- WhatsApp isn't wired up yet for testing.")
    turnstile_token = forms.CharField(widget=forms.HiddenInput)

    def clean(self):
        cleaned_data = super().clean()
        if settings.OTP_DELIVERY_CHANNEL == "email" and not cleaned_data.get("email"):
            self.add_error("email", "Email is required while OTP testing is in email mode.")
        return cleaned_data


class VerifyOTPForm(forms.Form):
    phone = forms.CharField(max_length=15, widget=forms.HiddenInput)
    code = forms.CharField(max_length=10)


class CompleteProfileForm(forms.ModelForm):
    """Both the one-time "finish registering" gate (complete_profile_view,
    forced by core.middleware.ProfileCompletionMiddleware) AND, once a
    profile is already complete, the same view/form doubles as a
    self-service "edit your profile" page -- see that view's docstring.

    whatsapp_number/upi_id are deliberately NOT in OPTIONAL_FIELDS'
    required set below -- has_complete_profile (the gate this form exists
    to satisfy) never checks either of them, and upi_id has its own
    focused, lower-friction lazy-collection form (UPIIDForm/add_upi_id_view)
    for the moment a seller actually needs it. Including both here too is
    just about giving someone a way to review/correct everything about
    their account in one place, not a second mandatory gate."""

    OPTIONAL_FIELDS = {"whatsapp_number", "upi_id"}

    class Meta:
        model = User
        fields = ["first_name", "last_name", "email", "city", "address_line", "pincode", "whatsapp_number", "upi_id"]
        widgets = {
            "address_line": forms.TextInput(attrs={"placeholder": "House/flat no., street, area"}),
            "pincode": forms.TextInput(attrs={"inputmode": "numeric", "maxlength": "6"}),
            "whatsapp_number": forms.TextInput(attrs={"placeholder": "+919876543210 (optional, if different from your login number)"}),
            "upi_id": forms.TextInput(attrs={"placeholder": "yourname@okhdfcbank (optional)"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name not in self.OPTIONAL_FIELDS:
                field.required = True

    def clean_upi_id(self):
        upi_id = self.cleaned_data["upi_id"].strip()
        if upi_id and not UPI_ID_RE.match(upi_id):
            raise forms.ValidationError("Enter a valid UPI ID, e.g. yourname@okhdfcbank.")
        return upi_id


class UPIIDForm(forms.Form):
    """Collected lazily -- see User.upi_id's own comment for why this isn't
    part of CompleteProfileForm above: it's only ever needed by a seller,
    only once something of theirs has actually sold, not by every member
    up front."""

    upi_id = forms.CharField(max_length=100, label="Your UPI ID")

    def clean_upi_id(self):
        upi_id = self.cleaned_data["upi_id"].strip()
        if not UPI_ID_RE.match(upi_id):
            raise forms.ValidationError("Enter a valid UPI ID, e.g. yourname@okhdfcbank.")
        return upi_id
