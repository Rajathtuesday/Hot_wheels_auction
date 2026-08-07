# moderation/views.py
import logging

from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render

from accounts.models import User
from .forms import ReportForm
from .services.report_service import SelfReportError, submit_report

logger = logging.getLogger("hotwheels_auction.moderation")


@login_required
def submit_report_view(request, user_id):
    """A member reporting another member -- admin-only visibility, see
    moderation.services.report_service.resolve_report for what an admin
    can do with it afterward."""
    reported_user = get_object_or_404(User, id=user_id)

    if request.method == "POST":
        form = ReportForm(request.POST)
        if form.is_valid():
            try:
                report = submit_report(reporter=request.user, reported_user=reported_user, form=form)
                logger.info("Report %s submitted: %s reported %s (reason=%s)", report.id, request.user.phone, reported_user.phone, report.reason)
                return render(request, "moderation/report_submitted.html")
            except SelfReportError:
                logger.warning("%s attempted to report themselves, rejected", request.user.phone)
                return redirect("listings:list")
        else:
            logger.warning("Report form by %s failed validation: %s", request.user.phone, form.errors.as_text())
    else:
        form = ReportForm()
    return render(request, "moderation/submit_report.html", {"form": form, "reported_user": reported_user})
