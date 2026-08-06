# bidding/throttles.py
"""
Two independent throttle classes stacked on the bid endpoint at once -- DRF
enforces every throttle class listed on a view, the request fails if ANY
one is exceeded. Per-user AND per-IP together close the gap a single
per-user limit would leave open (one person, many accounts) and a single
per-IP limit would leave open (shared/NAT'd IPs, e.g. a college wifi,
legitimately have many real users).
"""
from rest_framework.throttling import ScopedRateThrottle, SimpleRateThrottle

from core.utils import get_client_ip


class BidPerUserThrottle(ScopedRateThrottle):
    scope = "bid_user"


class BidPerIPThrottle(SimpleRateThrottle):
    scope = "bid_ip"

    def get_cache_key(self, request, view):
        # DRF's default keys off request.META['REMOTE_ADDR'], which is
        # wrong behind a reverse proxy (always the proxy's own address) --
        # same reason core.utils.get_client_ip exists in the first place.
        ident = get_client_ip(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}
