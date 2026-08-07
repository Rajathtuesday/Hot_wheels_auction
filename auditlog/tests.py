# auditlog/tests.py
import logging

from django.test import TestCase

from .admin import LogEntryAdmin
from .models import LogEntry

# Matches the real pattern every app's views.py uses (e.g.
# logging.getLogger("hotwheels_auction.bidding")) -- a child of the
# "hotwheels_auction" logger configured in settings.LOGGING, so it
# propagates up to the same handlers real application code hits.
logger = logging.getLogger("hotwheels_auction.tests")


class DatabaseLogHandlerTests(TestCase):
    """Confirms the settings.LOGGING wiring actually works end-to-end --
    not just that DatabaseLogHandler.emit() is correct in isolation, but
    that a normal logger.warning() call from anywhere under the
    "hotwheels_auction" namespace really does land in the database."""

    def test_a_warning_log_call_persists_a_log_entry(self):
        logger.warning("something worth remembering: %s", "test-detail")

        entry = LogEntry.objects.get(logger_name="hotwheels_auction.tests")
        self.assertEqual(entry.level, "WARNING")
        self.assertIn("test-detail", entry.message)

    def test_an_info_log_call_also_persists(self):
        logger.info("routine event")

        self.assertTrue(LogEntry.objects.filter(logger_name="hotwheels_auction.tests", level="INFO").exists())


class LogEntryAdminTests(TestCase):
    """LogEntry is meant to be a trustworthy audit trail -- admins can view
    and delete (retention/cleanup) but never add or edit one by hand."""

    def test_log_entries_cannot_be_added_via_admin(self):
        admin_instance = LogEntryAdmin(LogEntry, None)
        self.assertFalse(admin_instance.has_add_permission(None))

    def test_log_entries_cannot_be_changed_via_admin(self):
        admin_instance = LogEntryAdmin(LogEntry, None)
        self.assertFalse(admin_instance.has_change_permission(None))
