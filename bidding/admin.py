from django.contrib import admin

from .models import Bid, BidAnomalyFlag


@admin.register(Bid)
class BidAdmin(admin.ModelAdmin):
    list_display = ("listing", "bidder", "amount", "ip_address", "created_at")
    search_fields = ("listing__title", "bidder__phone")
    readonly_fields = ("listing", "bidder", "amount", "ip_address", "created_at")


@admin.register(BidAnomalyFlag)
class BidAnomalyFlagAdmin(admin.ModelAdmin):
    list_display = ("bid", "reason", "reviewed", "detected_at")
    list_filter = ("reason", "reviewed")
    actions = ["mark_reviewed"]

    @admin.action(description="Mark selected flags reviewed")
    def mark_reviewed(self, request, queryset):
        from django.utils import timezone
        queryset.update(reviewed=True, reviewed_by=request.user, reviewed_at=timezone.now())
