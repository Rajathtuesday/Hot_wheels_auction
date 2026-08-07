# payments/urls.py
from django.urls import path

from . import views

app_name = "payments"

urlpatterns = [
    path("webhook/razorpay/", views.razorpay_webhook_view, name="razorpay_webhook"),
    path("payout/setup/", views.seller_payout_setup_view, name="payout_setup"),
    path("<uuid:public_id>/", views.payment_status_view, name="status"),
    path("<uuid:public_id>/dispute/", views.raise_dispute_view, name="raise_dispute"),
]
