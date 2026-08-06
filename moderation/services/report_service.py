# moderation/services/report_service.py
from django.utils import timezone

from ..models import Report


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
