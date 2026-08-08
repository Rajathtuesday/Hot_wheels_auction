# moderation/urls.py
from django.urls import path

from . import views

app_name = "moderation"

urlpatterns = [
    path("report/<int:user_id>/", views.submit_report_view, name="submit_report"),
    path("reports/", views.reports_view, name="reports"),
    path("reports/<int:pk>/resolve/", views.resolve_report_view, name="resolve_report"),
]
