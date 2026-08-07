# auditlog/models.py
from django.db import models


class LogEntry(models.Model):
    """
    A persisted copy of everything the app's own loggers (every
    "hotwheels_auction.<app>" logger -- see accounts/listings/bidding/
    moderation/core's views.py and services/) emit at INFO level or above.

    Written automatically by auditlog.logging_handler.DatabaseLogHandler,
    which is wired into settings.LOGGING as a second handler alongside the
    console one -- every logger.info()/warning()/error() call already
    scattered through this project's views (OTP request/verify, bid
    accepted/rejected, listing submitted/rejected, report filed) lands here
    too, with no per-call-site changes needed. The point is safety: console
    output is gone the moment the dev server restarts or a terminal window
    closes; this survives, is queryable, and is visible in admin.
    """

    LEVEL_CHOICES = (
        ("DEBUG", "Debug"),
        ("INFO", "Info"),
        ("WARNING", "Warning"),
        ("ERROR", "Error"),
        ("CRITICAL", "Critical"),
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    level = models.CharField(max_length=10, choices=LEVEL_CHOICES, db_index=True)
    logger_name = models.CharField(
        max_length=100, db_index=True,
        help_text='e.g. "hotwheels_auction.bidding" -- which app/module emitted this.',
    )
    message = models.TextField(help_text="The fully-formatted log message, e.g. 'Bid on listing 3 by +91... rejected: ...'.")

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["logger_name", "level", "created_at"])]

    def __str__(self):
        return f"[{self.level}] {self.logger_name}: {self.message[:80]}"
