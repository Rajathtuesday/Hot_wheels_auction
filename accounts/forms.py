# accounts/forms.py
import re

from django import forms

from core.forms import HoneypotMixin
from .models import User

UPI_ID_RE = re.compile(r"^[\w.-]+@[\w]+$")


class RequestOTPForm(HoneypotMixin, forms.Form):
    phone = forms.CharField(max_length=15, help_text="E.164 format, e.g. +919876543210.")
    turnstile_token = forms.CharField(widget=forms.HiddenInput)


class VerifyOTPForm(forms.Form):
    phone = forms.CharField(max_length=15, widget=forms.HiddenInput)
    code = forms.CharField(max_length=10)


class CompleteProfileForm(forms.ModelForm):
    """The one-time "finish registering" form shown by complete_profile_view.
    Every field here is required for THIS form even though the underlying
    User model fields stay blank=True -- a user can legitimately exist with
    them blank (right after phone verification, before this form is ever
    submitted), but this form is exactly the gate that gets them filled in."""

    class Meta:
        model = User
        fields = ["first_name", "last_name", "email", "city", "address_line", "pincode"]
        widgets = {
            "address_line": forms.TextInput(attrs={"placeholder": "House/flat no., street, area"}),
            "pincode": forms.TextInput(attrs={"inputmode": "numeric", "maxlength": "6"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.required = True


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
