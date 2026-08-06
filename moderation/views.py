# moderation/views.py
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render

from accounts.models import User
from .forms import ReportForm
from .services.report_service import SelfReportError, submit_report


@login_required
def submit_report_view(request, user_id):
    reported_user = get_object_or_404(User, id=user_id)

    if request.method == "POST":
        form = ReportForm(request.POST)
        if form.is_valid():
            try:
                submit_report(reporter=request.user, reported_user=reported_user, form=form)
                return render(request, "moderation/report_submitted.html")
            except SelfReportError:
                return redirect("listings:list")
    else:
        form = ReportForm()
    return render(request, "moderation/submit_report.html", {"form": form, "reported_user": reported_user})
