# listings/urls.py
from django.urls import path

from . import views

app_name = "listings"

urlpatterns = [
    path("", views.listing_list_view, name="list"),
    path("submit/", views.submit_listing_view, name="submit"),
    path("mine/", views.my_listings_view, name="my_listings"),
    path("<int:pk>/", views.listing_detail_view, name="detail"),
    path("<int:pk>/current-bid/", views.listing_current_bid_partial, name="current_bid_partial"),
    path("<int:pk>/contact/", views.contact_reveal_view, name="contact_reveal"),
]
