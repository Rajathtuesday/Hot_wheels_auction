from django.contrib import admin

from .models import Report
from .services.report_service import resolve_report


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    list_display = ("reported_user", "reporter", "reason", "status", "admin_action", "created_at")
    list_filter = ("status", "reason", "admin_action")
    actions = ["warn_reported_user", "suspend_reported_user", "dismiss_report"]
    # "reported_user" and "reporter" in list_display each render via
    # User.__str__() per row -- two extra queries per row without this.
    list_select_related = ("reported_user", "reporter")

    # Every action below iterates the selection and resolve_report() reads
    # report.reported_user.standing per row (to apply_warning()/suspend())
    # -- select_related two levels deep so warning/suspending N reports at
    # once costs one query, not up to 2N.
    _RESOLVE_SELECT_RELATED = ("reported_user", "reported_user__standing")

    @admin.action(description="Warn reported user")
    def warn_reported_user(self, request, queryset):
        for report in queryset.filter(status="open").select_related(*self._RESOLVE_SELECT_RELATED):
            resolve_report(report, "warn", request.user)

    @admin.action(description="Suspend reported user")
    def suspend_reported_user(self, request, queryset):
        for report in queryset.filter(status="open").select_related(*self._RESOLVE_SELECT_RELATED):
            resolve_report(report, "suspend", request.user)

    @admin.action(description="Dismiss (no action)")
    def dismiss_report(self, request, queryset):
        for report in queryset.filter(status="open"):
            resolve_report(report, "none", request.user)
