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
    list_display = ("user", "warning_count", "is_suspended", "dispute_count")
    list_filter = ("is_suspended",)
    # "user" in list_display renders via User.__str__() per row -- without
    # this, Django admin's changelist fires one extra query per row to
    # resolve it (a genuine N+1 on this page, not a hypothetical one).
    list_select_related = ("user",)
