# payments/admin.py
from django.contrib import admin

from .models import Dispute, Payment, PlatformFeeConfig, RazorpayLinkedAccount


@admin.register(PlatformFeeConfig)
class PlatformFeeConfigAdmin(admin.ModelAdmin):
    list_display = ("commission_percent", "processing_percent", "updated_at")

    def has_add_permission(self, request):
        """A singleton -- PlatformFeeConfig.current() get_or_create()s the
        one row it needs, admin should only ever edit it, never add a
        second one."""
        return not PlatformFeeConfig.objects.exists()


@admin.register(RazorpayLinkedAccount)
class RazorpayLinkedAccountAdmin(admin.ModelAdmin):
    list_display = ("user", "razorpay_account_id", "status", "updated_at")
    list_filter = ("status",)
    search_fields = ("user__phone", "razorpay_account_id")
    list_select_related = ("user",)
    readonly_fields = ("razorpay_account_id",)


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("listing", "winner", "seller", "amount_paise", "status", "payment_window_expires_at", "created_at")
    list_filter = ("status",)
    search_fields = ("listing__title", "winner__phone", "seller__phone", "razorpay_order_id", "razorpay_payment_id")
    # "listing"/"winner"/"seller" in list_display each render via __str__()
    # per row -- without this, three extra queries per row on this page.
    list_select_related = ("listing", "winner", "seller")
    readonly_fields = (
        "public_id", "amount_paise", "commission_paise", "processing_fee_paise", "payout_amount_paise",
        "razorpay_order_id", "razorpay_payment_id", "razorpay_transfer_id", "razorpay_status",
    )


@admin.register(Dispute)
class DisputeAdmin(admin.ModelAdmin):
    list_display = ("payment", "raised_by", "reason", "status", "sla_response_due_at", "created_at")
    list_filter = ("status", "reason")
    list_select_related = ("payment", "raised_by")
