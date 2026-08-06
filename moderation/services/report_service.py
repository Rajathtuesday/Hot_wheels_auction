# moderation/services/report_service.py
from django.utils import timezone

from ..models import Report


class SelfReportError(Exception):
    """Raised if a user somehow tries to report themselves (the UI never
    offers this link on your own profile, but the view double-checks it
    here too rather than trusting the frontend alone)."""


def submit_report(*, reporter, reported_user, form) -> Report:
    """Create a Report from a member against another member.

    `form` must already be validated (form.is_valid() already returned
    True). Always saves with status="open" -- this function only creates
    the report, it never resolves it (see resolve_report() below for the
    admin side of that).
    """
    if reporter.id == reported_user.id:
        raise SelfReportError("You can't report yourself.")

    report = form.save(commit=False)
    report.reporter = reporter
    report.reported_user = reported_user
    report.save()
    return report


def resolve_report(report: Report, action: str, admin_user) -> Report:
    """
    Mutates the Report AND the reported user's MemberStanding -- the same
    cross-app shape as billing/views.py calling users.UserQuota.set_tier()
    in the Silvora codebase: the log (Report) lives in one app, the state
    it drives (MemberStanding) lives next to User in another.
    """
    report.status = "reviewed"
    report.admin_action = action
    report.resolved_by = admin_user
    report.resolved_at = timezone.now()
    report.save(update_fields=["status", "admin_action", "resolved_by", "resolved_at"])

    if action == "warn":
        report.reported_user.standing.apply_warning()
    elif action == "suspend":
        report.reported_user.standing.suspend(
            reason=f"Report #{report.id}: {report.get_reason_display()}", by_user=admin_user
        )

    return report
