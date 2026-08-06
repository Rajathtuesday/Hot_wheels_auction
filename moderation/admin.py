from django.contrib import admin

from .models import Report
from .services.report_service import resolve_report


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    list_display = ("reported_user", "reporter", "reason", "status", "admin_action", "created_at")
    list_filter = ("status", "reason", "admin_action")
    actions = ["warn_reported_user", "suspend_reported_user", "dismiss_report"]

    @admin.action(description="Warn reported user")
    def warn_reported_user(self, request, queryset):
        for report in queryset.filter(status="open"):
            resolve_report(report, "warn", request.user)

    @admin.action(description="Suspend reported user")
    def suspend_reported_user(self, request, queryset):
        for report in queryset.filter(status="open"):
            resolve_report(report, "suspend", request.user)

    @admin.action(description="Dismiss (no action)")
    def dismiss_report(self, request, queryset):
        for report in queryset.filter(status="open"):
            resolve_report(report, "none", request.user)
