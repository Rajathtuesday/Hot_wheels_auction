# accounts/urls.py
from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    path("request-otp/", views.request_otp_view, name="request_otp"),
    path("verify/", views.verify_otp_view, name="verify_otp"),
    path("profile/", views.complete_profile_view, name="complete_profile"),
    path("upi-id/", views.add_upi_id_view, name="add_upi_id"),
    path("logout/", views.logout_view, name="logout"),
]
