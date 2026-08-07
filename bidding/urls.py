# bidding/urls.py
from django.urls import path

from .views import PlaceBidView

app_name = "bidding"

urlpatterns = [
    # Keyed on the listing's public_id (UUID), not its integer pk -- same
    # reasoning as listings/urls.py's public routes: a sequential id in a
    # URL that's fetched from the browser makes every listing trivially
    # enumerable by walking small integers.
    path("listings/<uuid:public_id>/bid/", PlaceBidView.as_view(), name="place_bid"),
]
