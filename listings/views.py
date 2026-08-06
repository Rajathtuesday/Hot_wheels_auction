# listings/views.py
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django_ratelimit.decorators import ratelimit

from .forms import ListingForm
from .models import Listing
from .services.listing_service import ListingSubmissionError, submit_listing


def listing_list_view(request):
    listings = Listing.objects.filter(status="live").order_by("closing_time")
    return render(request, "listings/listing_list.html", {"listings": listings})


def listing_detail_view(request, pk):
    listing = get_object_or_404(Listing, pk=pk)
    bids = listing.bids.select_related("bidder").order_by("-amount")[:20]
    can_view_contact = bool(
        listing.contact_released_at
        and request.user.is_authenticated
        and request.user.id in (listing.seller_id, listing.winner_id)
    )
    return render(request, "listings/listing_detail.html", {
        "listing": listing, "bids": bids, "can_view_contact": can_view_contact,
    })


def listing_current_bid_partial(request, pk):
    """Polled by htmx every few seconds from the listing detail page --
    this is the whole "hybrid" live-update mechanism, no WebSockets."""
    listing = get_object_or_404(Listing, pk=pk)
    return render(request, "listings/_current_bid.html", {"listing": listing})


@login_required
@ratelimit(key="user", rate="20/h", block=True)
def submit_listing_view(request):
    if request.method == "POST":
        form = ListingForm(request.POST)
        if form.is_valid():
            try:
                submit_listing(seller=request.user, form=form, photos=request.FILES.getlist("photos"))
                return redirect("listings:my_listings")
            except ListingSubmissionError as e:
                form.add_error("closing_time", str(e))
    else:
        form = ListingForm()
    return render(request, "listings/submit_listing.html", {"form": form})


@login_required
def my_listings_view(request):
    listings = Listing.objects.filter(seller=request.user).order_by("-created_at")
    return render(request, "listings/my_listings.html", {"listings": listings})


@login_required
def contact_reveal_view(request, pk):
    """Only shown to the winner or seller, and only once the listing has
    actually closed and released contact -- keeps bidding on-platform,
    never before close, matching the plan's explicit trust requirement."""
    listing = get_object_or_404(Listing, pk=pk, contact_released_at__isnull=False)
    if request.user.id not in (listing.seller_id, listing.winner_id):
        return render(request, "listings/contact_forbidden.html", status=403)
    counterpart = listing.seller if request.user.id == listing.winner_id else listing.winner
    return render(request, "listings/contact_reveal.html", {"listing": listing, "counterpart": counterpart})
