# moderation/views.py
import logging

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.models import User
from .forms import ReportForm
from .models import Report
from .services.report_service import SelfReportError, resolve_report, submit_report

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


@staff_member_required
def reports_view(request):
    """Staff-only queue of open reports -- everything still waiting on a
    human decision (resolved reports drop off this list once
    resolve_report_view acts on them). Previously only resolvable through
    raw Django admin (still works, unchanged) -- this is the front-end
    equivalent of listings.pending_listings_view, same reasoning: an
    operator doing their job shouldn't need /admin/ open in another tab.
    """
    reports = (
        Report.objects.filter(status="open")
        .select_related("reporter", "reported_user", "listing")
        .order_by("created_at")
    )
    return render(request, "moderation/reports.html", {"reports": reports})


@staff_member_required
@require_POST
def resolve_report_view(request, pk):
    """require_POST for the same CSRF-via-GET reason as every other
    state-changing view in this project -- Django's CSRF middleware never
    inspects GET requests at all."""
    report = get_object_or_404(Report, pk=pk, status="open")
    action = request.POST.get("action", "")
    if action not in ("warn", "suspend", "none"):
        messages.error(request, "Unrecognized action.")
        return redirect("moderation:reports")

    resolve_report(report, action, request.user)
    logger.info("Report %s resolved by %s: action=%s", report.id, request.user.phone, action)
    action_label = {"warn": "Warned", "suspend": "Suspended", "none": "Dismissed, no action taken on"}[action]
    messages.success(request, f"{action_label} {report.reported_user.display_name}.")
    return redirect("moderation:reports")
