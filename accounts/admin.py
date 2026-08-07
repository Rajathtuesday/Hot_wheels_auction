from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin

from .models import MemberStanding, PhoneOTP, User


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    model = User
    list_display = ("phone", "phone_verified_at", "is_staff", "date_joined")
    search_fields = ("phone", "google_email")
    ordering = ("-date_joined",)
    fieldsets = (
        (None, {"fields": ("phone", "password")}),
        ("Identity", {"fields": ("phone_verified_at", "google_sub", "google_email", "whatsapp_number")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = ((None, {"classes": ("wide",), "fields": ("phone", "password1", "password2")}),)


@admin.register(PhoneOTP)
class PhoneOTPAdmin(admin.ModelAdmin):
    list_display = ("phone", "purpose", "attempts", "expires_at", "consumed_at", "created_at")
    list_filter = ("purpose",)
    readonly_fields = ("code_hash",)


@admin.register(MemberStanding)
class MemberStandingAdmin(admin.ModelAdmin):
    list_display = ("user", "warning_count", "is_suspended", "suspended_reason", "dispute_count")
    list_filter = ("is_suspended",)
    search_fields = ("user__phone", "user__first_name", "user__last_name")
    # "user" in list_display renders via User.__str__() per row -- without
    # this, Django admin's changelist fires one extra query per row to
    # resolve it (a genuine N+1 on this page, not a hypothetical one).
    list_select_related = ("user",)
    actions = ["suspend_selected", "unsuspend_selected"]

    @admin.action(description="Suspend (ban) selected members")
    def suspend_selected(self, request, queryset):
        """Direct ban path, independent of moderation.Report -- resolving
        a report is one way to suspend someone (see
        moderation.services.report_service.resolve_report), this is the
        other: an admin who's already decided a member is a problem
        doesn't need to file and resolve a report against them first."""
        count = 0
        for standing in queryset.filter(is_suspended=False):
            standing.suspend(reason="Suspended directly by admin (bulk action, no linked report).", by_user=request.user)
            count += 1
        self.message_user(request, f"Suspended {count} member(s).")

    @admin.action(description="Lift suspension on selected members")
    def unsuspend_selected(self, request, queryset):
        count = 0
        for standing in queryset.filter(is_suspended=True):
            standing.unsuspend()
            count += 1
        self.message_user(request, f"Unsuspended {count} member(s).")
