# moderation/urls.py
from django.urls import path

from . import views

app_name = "moderation"

urlpatterns = [
    path("report/<int:user_id>/", views.submit_report_view, name="submit_report"),
]
