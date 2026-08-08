# listings/urls.py
from django.urls import path

from . import views

app_name = "listings"

urlpatterns = [
    path("", views.home_view, name="home"),
    path("live/", views.listing_list_view, name="list"),
    path("submit/", views.submit_listing_view, name="submit"),
    path("mine/", views.my_listings_view, name="my_listings"),
    path("wins/", views.my_wins_view, name="my_wins"),
    path("past/", views.past_auctions_view, name="past_auctions"),
    path("review/", views.pending_listings_view, name="pending_review"),
    path("review/<int:pk>/approve/", views.approve_listing_view, name="approve_listing"),
    path("review/<int:pk>/reject/", views.reject_listing_view, name="reject_listing"),
    path("results/", views.closed_listings_view, name="closed_results"),
    # Public-facing routes are keyed on public_id (a UUID), never the
    # sequential integer pk -- see Listing.public_id's docstring for why.
    # /review/ above stays pk-based: it's staff-only (staff_member_required)
    # and never linked from a public page, so there's nothing to enumerate.
    path("<uuid:public_id>/", views.listing_detail_view, name="detail"),
    path("<uuid:public_id>/current-bid/", views.listing_current_bid_partial, name="current_bid_partial"),
    path("<uuid:public_id>/bid-history/", views.listing_bid_history_partial, name="bid_history_partial"),
    path("<uuid:public_id>/contact/", views.contact_reveal_view, name="contact_reveal"),
    path("<uuid:public_id>/withdraw/", views.withdraw_listing_view, name="withdraw_listing"),
    path("<uuid:public_id>/revoke/", views.revoke_listing_view, name="revoke_listing"),
]
