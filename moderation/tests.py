from django.test import TestCase
from django.urls import reverse

from accounts.models import MemberStanding, User
from .models import Report


def _complete_profile(user):
    user.first_name, user.last_name = "Test", "User"
    user.email = f"{user.phone.lstrip('+')}@example.com"
    user.city, user.address_line, user.pincode = "Bengaluru", "123 MG Road", "560001"
    user.save()
    return user


class ReportsViewTests(TestCase):
    """moderation:reports -- the staff-only front-end queue for open
    reports, the front-end equivalent of listings.pending_listings_view.
    Previously only resolvable through raw Django admin."""

    def setUp(self):
        self.admin = User.objects.create(phone="+919000000300", is_staff=True)
        self.reporter = _complete_profile(User.objects.create(phone="+919000000301"))
        MemberStanding.objects.create(user=self.reporter)
        self.reported = _complete_profile(User.objects.create(phone="+919000000302"))
        MemberStanding.objects.create(user=self.reported)
        self.report = Report.objects.create(
            reporter=self.reporter, reported_user=self.reported,
            reason="no_show", details="Never showed up to hand over the item.",
        )

    def test_login_required(self):
        res = self.client.get(reverse("moderation:reports"))
        self.assertNotEqual(res.status_code, 200)

    def test_non_staff_forbidden(self):
        self.client.force_login(self.reporter)
        res = self.client.get(reverse("moderation:reports"))
        self.assertNotEqual(res.status_code, 200)

    def test_staff_sees_the_open_report(self):
        self.client.force_login(self.admin)
        res = self.client.get(reverse("moderation:reports"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "No-show after winning")

    def test_resolved_reports_do_not_appear(self):
        self.report.status = "reviewed"
        self.report.save()
        self.client.force_login(self.admin)
        res = self.client.get(reverse("moderation:reports"))
        self.assertNotContains(res, "No-show after winning")

    def test_nav_badge_shows_the_open_count_for_staff(self):
        self.client.force_login(self.admin)
        res = self.client.get(reverse("listings:list"))
        self.assertContains(res, "Reports (1)")

    def test_nav_badge_absent_for_non_staff(self):
        self.client.force_login(self.reporter)
        res = self.client.get(reverse("listings:list"))
        self.assertNotContains(res, "Reports (1)")


class ResolveReportViewTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create(phone="+919000000310", is_staff=True)
        self.reporter = _complete_profile(User.objects.create(phone="+919000000311"))
        MemberStanding.objects.create(user=self.reporter)
        self.reported = _complete_profile(User.objects.create(phone="+919000000312"))
        MemberStanding.objects.create(user=self.reported)
        self.report = Report.objects.create(
            reporter=self.reporter, reported_user=self.reported,
            reason="unresponsive", details="d",
        )
        self.client.force_login(self.admin)

    def test_a_get_request_is_rejected(self):
        """require_POST -- the CSRF-via-GET reason, same as every other
        state-changing view in this project."""
        res = self.client.get(reverse("moderation:resolve_report", args=[self.report.pk]))
        self.assertEqual(res.status_code, 405)

    def test_warn_action_applies_a_warning_and_closes_the_report(self):
        res = self.client.post(reverse("moderation:resolve_report", args=[self.report.pk]), {"action": "warn"})

        self.assertEqual(res.status_code, 302)
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, "reviewed")
        self.assertEqual(self.report.admin_action, "warn")
        self.reported.standing.refresh_from_db()
        self.assertEqual(self.reported.standing.warning_count, 1)

    def test_suspend_action_suspends_the_account(self):
        res = self.client.post(reverse("moderation:resolve_report", args=[self.report.pk]), {"action": "suspend"})

        self.assertEqual(res.status_code, 302)
        self.reported.standing.refresh_from_db()
        self.assertTrue(self.reported.standing.is_suspended)

    def test_dismiss_action_takes_no_standing_action(self):
        res = self.client.post(reverse("moderation:resolve_report", args=[self.report.pk]), {"action": "none"})

        self.assertEqual(res.status_code, 302)
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, "reviewed")
        self.reported.standing.refresh_from_db()
        self.assertEqual(self.reported.standing.warning_count, 0)
        self.assertFalse(self.reported.standing.is_suspended)

    def test_an_already_resolved_report_cannot_be_resolved_again(self):
        self.report.status = "reviewed"
        self.report.save()

        res = self.client.post(reverse("moderation:resolve_report", args=[self.report.pk]), {"action": "warn"})

        self.assertEqual(res.status_code, 404)

    def test_non_staff_cannot_resolve_a_report(self):
        """staff_member_required redirects a non-staff member to login,
        the same 302 an anonymous visitor gets -- the status code alone
        can't distinguish the two, so what actually proves this is
        blocked is that the report stays untouched."""
        self.client.logout()
        self.client.force_login(self.reporter)
        self.client.post(reverse("moderation:resolve_report", args=[self.report.pk]), {"action": "warn"})

        self.report.refresh_from_db()
        self.assertEqual(self.report.status, "open")
