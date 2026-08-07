# bidding/views.py
import logging
from decimal import Decimal, InvalidOperation

from django.shortcuts import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.services.turnstile_client import verify_turnstile
from core.utils import get_client_ip
from listings.models import Listing
from .services.bid_service import (
    BidRejected,
    flag_if_anomalous,
    place_bid,
)
from .throttles import BidPerIPThrottle, BidPerUserThrottle

# See accounts/views.py's identical logger for why: the bid form's JS shows
# a rejection reason in the browser only -- this is what makes it visible
# in server logs too, the highest-value place in the app to have that,
# since this is the most security-sensitive write path.
logger = logging.getLogger("hotwheels_auction.bidding")


class PlaceBidView(APIView):
    """
    The one endpoint in this app that's a DRF APIView instead of a plain
    Django view, specifically to get two independent throttle classes
    enforced simultaneously (see throttles.py).

    Request order matters and is enforced by this method's structure:
    throttles (DRF, before dispatch even reaches here) -> Turnstile (a
    network call to Cloudflare) -> only then bid_service.place_bid(), which
    opens the database lock. Turnstile must never run inside that lock --
    holding a hot Listing row across an external HTTP round trip would
    serialize every bidder on a popular listing behind Cloudflare's latency.
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [BidPerUserThrottle, BidPerIPThrottle]

    def post(self, request, public_id):
        """Handle one bid attempt. Every rejection reason is logged server-
        side (not just returned as JSON) -- the bid form's JS only shows the
        error in the browser, this is what makes "why was my bid rejected"
        answerable from the server console/log alone.

        The URL carries the listing's public_id (a UUID), never its
        integer pk -- see listings.models.Listing.public_id. This one
        extra lookup translates that external id to the internal one
        place_bid() actually uses; place_bid() itself stays keyed on the
        integer id everywhere internally (its own select_for_update() re-
        fetches and locks it by id right after), so this is a single added
        query at the request boundary, not a per-row cost anywhere.
        """
        listing = get_object_or_404(Listing, public_id=public_id)

        token = request.data.get("turnstile_token", "")
        if not verify_turnstile(token, get_client_ip(request)):
            logger.warning("Bid on listing %s by %s rejected: Turnstile verification failed", listing.id, request.user.phone)
            return Response({"error": "Verification failed, please try again."}, status=403)

        raw_amount = request.data.get("amount")
        try:
            amount = Decimal(str(raw_amount))
        except (InvalidOperation, TypeError):
            logger.warning("Bid on listing %s by %s rejected: invalid amount %r", listing.id, request.user.phone, raw_amount)
            return Response({"error": "Invalid bid amount."}, status=400)

        try:
            bid = place_bid(listing_id=listing.id, bidder=request.user, amount=amount, ip_address=get_client_ip(request))
        except BidRejected as e:
            logger.warning("Bid on listing %s by %s for %s rejected (%s): %s", listing.id, request.user.phone, amount, type(e).__name__, e)
            return Response({"error": str(e)}, status=409)

        # Deliberately after place_bid()'s transaction has committed --
        # anomaly-detection queries must never run while holding the
        # Listing lock.
        flag_if_anomalous(bid)

        logger.info("Bid accepted: listing %s, bidder %s, amount %s", listing.id, request.user.phone, bid.amount)
        return Response({
            "status": "accepted",
            "amount": str(bid.amount),
            "listing_current_high": str(bid.listing.current_high_bid_amount),
        }, status=201)
