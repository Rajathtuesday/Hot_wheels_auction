# bidding/urls.py
from django.urls import path

from .views import PlaceBidView

app_name = "bidding"

urlpatterns = [
    path("listings/<int:pk>/bid/", PlaceBidView.as_view(), name="place_bid"),
]
