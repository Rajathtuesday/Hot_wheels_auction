from django.shortcuts import render


def terms_view(request):
    """Static legal content -- no DB, no auth. See the template's own
    disclaimer for why this is a draft, not reviewed legal advice."""
    return render(request, "core/terms.html")


def privacy_view(request):
    return render(request, "core/privacy.html")
