# accounts/forms.py
from django import forms

from core.forms import HoneypotMixin


class RequestOTPForm(HoneypotMixin, forms.Form):
    phone = forms.CharField(max_length=15, help_text="E.164 format, e.g. +919876543210.")
    turnstile_token = forms.CharField(widget=forms.HiddenInput)


class VerifyOTPForm(forms.Form):
    phone = forms.CharField(max_length=15, widget=forms.HiddenInput)
    code = forms.CharField(max_length=10)
