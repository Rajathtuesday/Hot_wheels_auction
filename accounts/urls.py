# accounts/urls.py
from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    path("request-otp/", views.request_otp_view, name="request_otp"),
    path("verify/", views.verify_otp_view, name="verify_otp"),
    path("logout/", views.logout_view, name="logout"),
]
