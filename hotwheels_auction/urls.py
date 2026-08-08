# hotwheels_auction/urls.py
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

urlpatterns = [
    path("admin/", admin.site.urls),
    path("", include("core.urls")),
    path("accounts/", include("accounts.urls")),
    path("moderation/", include("moderation.urls")),
    path("api/", include("bidding.urls")),
    path("payments/", include("payments.urls")),
    path("", include("listings.urls")),  # mounted at root: "" -> listings:list is the homepage
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
