# bidding/views.py
from decimal import Decimal, InvalidOperation

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.services.turnstile_client import verify_turnstile
from core.utils import get_client_ip
from .services.bid_service import (
    BidRejected,
    flag_if_anomalous,
    place_bid,
)
from .throttles import BidPerIPThrottle, BidPerUserThrottle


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

    def post(self, request, pk):
        token = request.data.get("turnstile_token", "")
        if not verify_turnstile(token, get_client_ip(request)):
            return Response({"error": "Verification failed, please try again."}, status=403)

        raw_amount = request.data.get("amount")
        try:
            amount = Decimal(str(raw_amount))
        except (InvalidOperation, TypeError):
            return Response({"error": "Invalid bid amount."}, status=400)

        try:
            bid = place_bid(listing_id=pk, bidder=request.user, amount=amount, ip_address=get_client_ip(request))
        except BidRejected as e:
            return Response({"error": str(e)}, status=409)

        # Deliberately after place_bid()'s transaction has committed --
        # anomaly-detection queries must never run while holding the
        # Listing lock.
        flag_if_anomalous(bid)

        return Response({
            "status": "accepted",
            "amount": str(bid.amount),
            "listing_current_high": str(bid.listing.current_high_bid_amount),
        }, status=201)
