# moderation/models.py
from django.conf import settings
from django.db import models


class Report(models.Model):
    """
    A member reporting another member's behavior. The transactional log;
    accounts.MemberStanding is the cached current state it drives (see
    services/report_service.py). No money is refundable through this in
    MVP, since nothing moves through the platform yet -- this exists purely
    to build a reliability record ahead of Phase 2, where real money (and a
    much more structured Dispute flow) enters the picture.
    """
    REASON_CHOICES = (
        ("no_show", "No-show after winning"),
        ("not_as_described", "Item not as described"),
        ("unresponsive", "Seller unresponsive"),
        ("other", "Other"),
    )
    STATUS_CHOICES = (
        ("open", "Open"),
        ("reviewed", "Reviewed"),
    )
    ACTION_CHOICES = (
        ("none", "No Action"),
        ("warn", "Warn"),
        ("suspend", "Suspend"),
    )

    reporter = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="reports_filed")
    reported_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="reports_against")
    listing = models.ForeignKey("listings.Listing", null=True, blank=True, on_delete=models.SET_NULL, related_name="reports")

    reason = models.CharField(max_length=20, choices=REASON_CHOICES)
    details = models.TextField(blank=True)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="open")
    admin_action = models.CharField(max_length=10, choices=ACTION_CHOICES, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["reported_user", "status"])]

    def __str__(self):
        return f"Report against {self.reported_user} ({self.get_reason_display()})"
