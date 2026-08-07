# payments/urls.py
from django.urls import path

from . import views

app_name = "payments"

urlpatterns = [
    path("webhook/razorpay/", views.razorpay_webhook_view, name="razorpay_webhook"),
]
