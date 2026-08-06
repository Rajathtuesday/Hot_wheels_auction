# bidding/models.py
from django.conf import settings
from django.db import models


class Bid(models.Model):
    listing = models.ForeignKey("listings.Listing", on_delete=models.CASCADE, related_name="bids")
    bidder = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bids")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    ip_address = models.GenericIPAddressField(null=True, blank=True, help_text="For abuse investigation and anomaly detection input, not displayed to other users.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["listing", "-amount"]),
            models.Index(fields=["listing", "-created_at"]),
        ]
        # Deliberately NO UniqueConstraint here, unlike listings.Listing's
        # eventual Phase-2 sibling (payments.Payment). Repeated bids against
        # one listing are valid, expected data -- the select_for_update()
        # lock in bid_service is the only defense this model needs.

    def __str__(self):
        return f"{self.bidder} bid {self.amount} on {self.listing_id}"


class BidAnomalyFlag(models.Model):
    """
    Lightweight anomaly flagging for admin review, not automated fraud
    detection -- right-sized for v1. Populated synchronously in
    bid_service.place_bid() AFTER the locked transaction commits; anomaly
    queries must never run while holding the Listing row lock.
    """
    REASON_CHOICES = (
        ("rapid_fire", "Rapid Fire"),
        ("regular_interval", "Suspiciously Regular Interval"),
    )

    bid = models.OneToOneField(Bid, on_delete=models.CASCADE, related_name="anomaly_flag")
    reason = models.CharField(max_length=30, choices=REASON_CHOICES)
    detected_at = models.DateTimeField(auto_now_add=True)

    reviewed = models.BooleanField(default=False)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Anomaly ({self.reason}) on bid {self.bid_id}"
