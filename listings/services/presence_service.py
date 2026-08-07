# listings/services/presence_service.py
"""
Approximate per-listing "how many people are looking at this right now"
tracking. Piggybacks on the htmx poll every listing detail page already
makes every 7s (see listings/views.py::listing_current_bid_partial) --
no new JS, no new network calls, just one extra cache read+write on a
request that was already happening.

Deliberately approximate, not exact, in two ways:
- The viewer key is the logged-in user's id, or the raw IP for an
  anonymous visitor (see listings/views.py -- request.user.id when
  authenticated, otherwise core.utils.get_client_ip). Cheap, needs no
  session/cookie machinery, but under-counts multiple anonymous people
  behind the same NAT/office wifi as a single viewer. Fine for a
  social-proof number; nobody should build logic that depends on it
  being exact.
- Backed by Django's cache framework, which is settings.CACHES's
  LocMemCache -- per-process, not shared across multiple worker
  processes in production (see the comment there for what to do about
  that before it matters at scale).
"""
from time import time

from django.core.cache import cache

# A viewer counts as "active" if seen within this many seconds -- well
# above the 7s poll interval so a normal viewer never flickers in and out
# between polls just because one request landed a little late.
PRESENCE_WINDOW_SECONDS = 30
CACHE_KEY_PREFIX = "listing_viewers"


def record_and_count_viewers(*, listing_id: int, viewer_key: str) -> int:
    """Record that `viewer_key` is looking at `listing_id` right now, and
    return the number of distinct viewers seen within
    PRESENCE_WINDOW_SECONDS (including this one).

    Read-modify-write on a single cache key per listing -- under
    concurrent requests two viewers could theoretically race and one
    update be dropped, which is an acceptable trade-off for an
    approximate count like this, not worth a lock for.
    """
    now = time()
    cache_key = f"{CACHE_KEY_PREFIX}:{listing_id}"
    viewers = cache.get(cache_key) or {}
    viewers[viewer_key] = now

    # Prune anything stale before writing back -- otherwise this dict (and
    # the count) would only ever grow for as long as the cache key lives.
    viewers = {key: seen_at for key, seen_at in viewers.items() if now - seen_at <= PRESENCE_WINDOW_SECONDS}

    cache.set(cache_key, viewers, timeout=PRESENCE_WINDOW_SECONDS * 2)
    return len(viewers)
