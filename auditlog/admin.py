# auditlog/admin.py
from django.contrib import admin

from .models import LogEntry


@admin.register(LogEntry)
class LogEntryAdmin(admin.ModelAdmin):
    """Read-only by design -- an audit trail that admins can silently edit
    or fabricate isn't a trustworthy one. Deletion stays allowed (see
    has_delete_permission), that's just log retention/cleanup, not
    falsifying what happened."""

    list_display = ["created_at", "level", "logger_name", "message"]
    list_filter = ["level", "logger_name"]
    search_fields = ["message", "logger_name"]
    date_hierarchy = "created_at"
    ordering = ["-created_at"]

    def has_add_permission(self, request):
        """Log entries only ever come from DatabaseLogHandler.emit(), never
        hand-typed in admin."""
        return False

    def has_change_permission(self, request, obj=None):
        """A log entry that could be edited after the fact isn't evidence
        of anything."""
        return False
