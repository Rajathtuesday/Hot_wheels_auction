# payments/forms.py
"""
SellerPayoutForm is a plain forms.Form, NOT a ModelForm, on purpose -- there is no
model field for PAN or bank account details anywhere in this project (see
RazorpayLinkedAccount in models.py), and it must stay that way. A ModelForm would
tempt a future edit to add `fields = [..., "pan", ...]` and accidentally wire a save
path straight into the database. This form's cleaned_data only ever gets passed as
plain arguments into payment_service.create_seller_payout_account(), which forwards
them to Razorpay and keeps nothing but Razorpay's own account id.
"""
import re

from django import forms

from .models import Dispute

PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")


class SellerPayoutForm(forms.Form):
    legal_business_name = forms.CharField(max_length=255, label="Full name (as per PAN)")
    pan = forms.CharField(max_length=10, label="PAN")
    bank_account_number = forms.CharField(max_length=34, label="Bank account number")
    bank_ifsc = forms.CharField(max_length=11, label="IFSC code")
    beneficiary_name = forms.CharField(max_length=255, label="Account holder name (as per bank records)")

    def clean_pan(self):
        pan = self.cleaned_data["pan"].strip().upper()
        if not PAN_RE.match(pan):
            raise forms.ValidationError("Enter a valid PAN, e.g. ABCDE1234F.")
        return pan

    def clean_bank_ifsc(self):
        ifsc = self.cleaned_data["bank_ifsc"].strip().upper()
        if not IFSC_RE.match(ifsc):
            raise forms.ValidationError("Enter a valid IFSC code, e.g. HDFC0001234.")
        return ifsc

    def clean_bank_account_number(self):
        return self.cleaned_data["bank_account_number"].strip()


class DisputeForm(forms.ModelForm):
    class Meta:
        model = Dispute
        fields = ["reason", "details", "evidence_photo"]
        widgets = {"details": forms.Textarea(attrs={"rows": 4})}
