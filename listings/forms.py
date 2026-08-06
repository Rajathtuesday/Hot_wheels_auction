# listings/forms.py
from django import forms

from core.forms import HoneypotMixin
from .models import Listing


class ListingForm(HoneypotMixin, forms.ModelForm):
    class Meta:
        model = Listing
        fields = ["title", "description", "condition", "starting_price", "min_increment", "closing_time"]
        widgets = {
            "closing_time": forms.DateTimeInput(attrs={"type": "datetime-local"}),
            "description": forms.Textarea(attrs={"rows": 4}),
        }
