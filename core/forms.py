# core/forms.py
from django import forms


class HoneypotMixin(forms.Form):
    """
    A hidden field real users never see or fill in (styled off-screen in the
    template, not `type="hidden"`, since some bots specifically skip hidden
    inputs). Any submission with this field non-empty is a bot filling in
    every field it finds. Cheap, catches a real chunk of unsophisticated
    bot traffic before it ever reaches rate limiting or Turnstile.
    """
    website = forms.CharField(required=False, widget=forms.TextInput(attrs={
        "autocomplete": "off", "tabindex": "-1", "class": "honeypot-field",
    }))

    def clean_website(self):
        value = self.cleaned_data.get("website")
        if value:
            raise forms.ValidationError("Submission rejected.")
        return value
