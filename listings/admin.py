from django.contrib import admin

from .models import Listing, ListingPhoto


class ListingPhotoInline(admin.TabularInline):
    model = ListingPhoto
    extra = 1


@admin.register(Listing)
class ListingAdmin(admin.ModelAdmin):
    list_display = ("title", "seller", "status", "current_high_bid_amount", "bid_count", "closing_time")
    list_filter = ("status", "condition")
    search_fields = ("title", "seller__phone")
    readonly_fields = ("current_high_bid_amount", "current_high_bidder", "bid_count", "winner", "winning_bid_amount", "contact_released_at")
    inlines = [ListingPhotoInline]
    actions = ["approve_listings"]
    # "seller" in list_display renders via User.__str__() (its phone) per
    # row -- without this, one extra query per row on this page.
    list_select_related = ("seller",)

    @admin.action(description="Approve selected listings (moves to live)")
    def approve_listings(self, request, queryset):
        from django.utils import timezone
        queryset.filter(status="pending_approval").update(status="live", approved_by=request.user, approved_at=timezone.now())
