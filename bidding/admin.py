from django.contrib import admin

from .models import Bid, BidAnomalyFlag


@admin.register(Bid)
class BidAdmin(admin.ModelAdmin):
    list_display = ("listing", "bidder", "amount", "ip_address", "created_at")
    search_fields = ("listing__title", "bidder__phone")
    readonly_fields = ("listing", "bidder", "amount", "ip_address", "created_at")
    # "listing" and "bidder" in list_display each render via __str__() per
    # row -- without this, that's two extra queries per row on this page.
    list_select_related = ("listing", "bidder")


@admin.register(BidAnomalyFlag)
class BidAnomalyFlagAdmin(admin.ModelAdmin):
    list_display = ("bid", "reason", "reviewed", "detected_at")
    list_filter = ("reason", "reviewed")
    actions = ["mark_reviewed"]
    # "bid" in list_display renders via Bid.__str__(), which itself reads
    # bid.bidder -- so this has to select_related two levels deep, or
    # displaying "bid" here just relocates the N+1 instead of fixing it.
    list_select_related = ("bid", "bid__bidder")

    @admin.action(description="Mark selected flags reviewed")
    def mark_reviewed(self, request, queryset):
        from django.utils import timezone
        queryset.update(reviewed=True, reviewed_by=request.user, reviewed_at=timezone.now())
