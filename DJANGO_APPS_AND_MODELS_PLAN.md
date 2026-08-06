# Hot Wheels Auction Platform — Django App & Model Plan

# Context

New, unrelated side project: a Hot Wheels collectible auction platform for Rajath (unpaid client work, MVP first, real payments deferred to a documented Phase 2). This plan covers the Django app and model design only, no code yet.

Two real, proven patterns were pulled directly from Rajath's existing codebases rather than inventing conventions from scratch:
- **Concurrency-safe locking** — `F:\pos\crm\views.py` lines 237-286 (`create_reservation`): the naive `select_for_update()` on a conflict-check query doesn't close a race if zero rows currently conflict (nothing to lock). The fix is locking a row **guaranteed to already exist** (`Table`, not `Reservation`), inside `transaction.atomic()`, then re-checking the conflict, then creating. Direct analogue for bidding: lock `Listing` (guaranteed to exist), not `Bid`.
- **Razorpay house style** (Phase 2 only) — `F:\silvora\silvora_backend\billing\`: raw `requests`, no SDK; manual HMAC webhook verification (`hmac.compare_digest`, never `==`); `views.py` HTTP-only, `services/razorpay_client.py` thin API wrapper, `services/<domain>_service.py` orchestration; config-model + transactional-log-model split (`RazorpayPlan`/`Subscription`); scheduled jobs as Django management commands + Render cron, not Celery.

Full product scope (accumulated over today's planning conversation) is already written to `F:\pos\md_files\hotwheels_auction_plan_2026-08-06.html` — this plan is specifically the Django app/model layer underneath that scope.

# App Breakdown

Domain-per-app, mirroring how both existing codebases split (Rasova: `crm`/`orders`/`payments`; Silvora: `users`/`billing`/`files`). Five apps build in MVP, one (`payments`) is designed now, built in Phase 2.

| App | Domain | Phase |
|---|---|---|
| `core` | Cross-cutting: Turnstile client, `get_client_ip`, honeypot helper | MVP |
| `accounts` | User (phone+OTP, Google OAuth optional), `PhoneOTP`, `MemberStanding` | MVP |
| `listings` | `Listing`, `ListingPhoto`, admin approval | MVP |
| `bidding` | `Bid`, the locking service, `BidAnomalyFlag` | MVP |
| `moderation` | `Report` (MVP) | MVP |
| `payments` | Razorpay Route, escrow, `Dispute`, fees, seller KYC | Phase 2 |

`bidding` is split from `listings` because it's the highest-frequency, most security-sensitive write path (locking, dual rate limiting, anomaly detection) and deserves its own service/test boundary, the same reason Rasova's `payments` split out of `orders`. `moderation.Report` is the transactional log; `accounts.MemberStanding` is the cached current state it mutates, mirroring how `billing.Subscription` (log) drives `users.UserQuota.set_tier()` (state) across the app boundary in Silvora.

**No `TenantScopedModel`/tenant FK anywhere** — Rasova's multi-tenancy solves "many restaurants share one deployment"; this is a single-operator platform, don't copy that infrastructure reflexively.

# Core Models

### `accounts`
- `User(AbstractUser)` — `phone` (unique, E.164), `phone_verified_at`, `google_sub`/`google_email` (optional secondary login), `whatsapp_number`.
- `PhoneOTP` — `phone`, `code_hash` (via `make_password`, never plaintext), `attempts` (caps brute-force), `expires_at`, `consumed_at` (blocks replay), `requested_ip`. Index on `(phone, consumed_at)`.
- `MemberStanding` — `OneToOneField(User)`, `warning_count`, `is_suspended`, `suspended_at/reason/by`, `dispute_count` (Phase 2, admin-visible only, no automation).

### `listings`
- `Listing` — `seller` FK, `title`, `description`, `condition` (choices), `starting_price`/`min_increment` (Decimal rupees), `closing_time` (mutable, anti-snipe extends it), `status` (draft/pending_approval/live/closed_sold/closed_unsold/cancelled — **local vocabulary**, no external provider owns this state), `approved_by`/`approved_at`. Denormalized read cache: `current_high_bid_amount`, `current_high_bidder`, `bid_count` — always re-derived from `Bid` inside the locked transaction that writes it, never the sole source of truth. `winner`, `winning_bid_amount`, `contact_released_at` (gates the contact-reveal view). Index on `(status, closing_time)` for the close job.
- `ListingPhoto` — FK to `Listing`, `image`, `sort_order`.

### `bidding`
- `Bid` — `listing` FK, `bidder` FK, `amount` (Decimal rupees), `ip_address`. Indexes on `(listing, -amount)` and `(listing, -created_at)`. **Deliberately no `UniqueConstraint`** unlike `Reservation` — repeated bids against one listing are valid data, the row lock is the only defense needed here.
- `BidAnomalyFlag` — `OneToOneField(Bid)`, `reason` (rapid_fire/regular_interval), populated synchronously in the bid service **after** the locked transaction commits, never while holding the lock.

### `moderation`
- `Report` — `reporter`/`reported_user` FKs, `listing` FK (nullable), `reason` choices (no_show/not_as_described/unresponsive/other), `status` (open/reviewed), `admin_action` (none/warn/suspend), `resolved_by/at`. `report_service.resolve_report()` mutates `Report` and calls `reported_user.standing.apply_warning()`/`.suspend()`.

### `payments` (Phase 2 — designed now)
- `PlatformFeeConfig` — admin-edited singleton: `commission_percent` (default 10.00), `processing_percent` (default 5.00). Shown to users as two itemized lines, never hidden as one number.
- `RazorpayLinkedAccount` — seller KYC, `OneToOneField(User)`, `razorpay_account_id` (unique), `status` (mirrors Razorpay verbatim).
- `Payment` — `listing` FK (`PROTECT`), `winner`/`seller` FKs (`PROTECT`). Amounts in `*_paise` `PositiveIntegerField`s (crosses the Razorpay boundary, unlike `listings`/`bidding` which stay Decimal rupees since MVP never touches Razorpay at all): `amount_paise`, `commission_paise`, `processing_fee_paise`, `payout_amount_paise`. `razorpay_order_id`/`payment_id`/`transfer_id` (unique), `razorpay_status` (raw audit mirror only). `status` — **local vocabulary** (payment_pending/paid_held/released/refunded/expired), deliberately *not* mirroring Razorpay verbatim like `Subscription` does, because this lifecycle (escrow hold, buyer-confirms, dispute-pause) is platform-invented, not something Razorpay's API exposes. `payment_window_expires_at` (48h), `paid_at`, `buyer_marked_received_at`, `auto_release_at` (nulled when a `Dispute` opens), `released_at`. `UniqueConstraint(fields=["listing"], condition=Q(status__in=["payment_pending","paid_held"]))` — only one live payment/offer per listing, same partial-constraint idiom as `Reservation`. No separate `WinOffer` model — a cascade to the next-highest bidder is just a new `Payment` row.
- `Dispute` — `OneToOneField(Payment)`, `raised_by`, `reason` choices, `details`, `evidence_photo`, `status` (open/awaiting_seller_response/admin_review/resolved), `seller_response`, `sla_response_due_at` (48-72h), `admin_outcome` (release_to_seller/refund_to_buyer/manual_split), `resolved_by/at`.

**Money field split, resolved explicitly:** `listings`/`bidding` stay Decimal rupees (never touch Razorpay in MVP). Only `payments` switches to `*_paise` integers, because that convention exists *because* those fields cross the Razorpay API boundary, not as a blanket rule. Phase 2 needs a small `to_paise()` conversion utility in `payments/services/` — neither source codebase has one to reuse, this is new.

# The Locking Pattern (bidding)

```python
with transaction.atomic():
    listing = Listing.objects.select_for_update().get(id=listing_id, status="live")
    if listing.seller_id == request.user.id:
        raise ShillBidRejected()
    if timezone.now() >= listing.closing_time:
        raise ListingAlreadyClosed()

    current_high = listing.bids.order_by("-amount").first()  # re-read authoritative max, not the cached field
    min_required = (current_high.amount if current_high else listing.starting_price) + listing.min_increment
    if new_amount < min_required:
        raise BidTooLow(min_required)

    bid = Bid.objects.create(listing=listing, bidder=request.user, amount=new_amount, ip_address=ip)
    listing.current_high_bid_amount = new_amount
    listing.current_high_bidder = request.user
    listing.bid_count = F("bid_count") + 1
    if listing.closing_time - timezone.now() <= timedelta(minutes=2):  # anti-snipe, covered for free by the same lock
        listing.closing_time = timezone.now() + timedelta(minutes=2)
    listing.save(update_fields=[...])
```

**Critical rule:** Turnstile verification is a network call to Cloudflare — it must happen **before** `transaction.atomic()`, never inside it. Holding a hot `Listing` lock across an external HTTP round trip would serialize every bidder on a popular listing behind Cloudflare's latency. Request order: rate limit → honeypot → Turnstile → the atomic block above.

**The close job needs the identical lock** — without it, `close_expired_listings` could read a listing as closable while a concurrent bid is mid-flight extending `closing_time`; if the close job wins that race, a bid lands on an already-closed listing. The management command must `select_for_update()` the same row and re-check `closing_time <= now()` after acquiring it.

# Security (MVP, explicit requirement, not a later pass)

- Phone+OTP required for every account before any bid — no free/instant bot account creation.
- Cloudflare Turnstile on registration and bid placement, **fails closed** (if Cloudflare's siteverify is unreachable, reject the request) — opposite default from rate-limiting's fail-open, for a different reason (anti-bot gate vs. capacity guard), don't let one precedent silently dictate the other.
- Bid endpoint is a DRF `APIView` specifically to stack two independent throttle classes at once: `BidPerUserThrottle` (scope `bid_user`, 20/min) and `BidPerIPThrottle` (scope `bid_ip`, 30/min, using `core.get_client_ip` not DRF's default `REMOTE_ADDR`, wrong behind Nginx). Everywhere else (OTP request, listing submission) uses `django_ratelimit` decorators, matching Rasova's existing convention — deliberate split, not an inconsistency to "fix."
- `django-axes` doesn't transfer to phone+OTP (assumes username/password) — don't add it reflexively; `PhoneOTP.attempts` + rate limiting is the real equivalent. Can still guard `/admin/` separately.
- Honeypot fields on registration and listing-submission forms.
- `BidAnomalyFlag` for admin review, not full automated fraud detection — right-sized for v1.

# Scheduled Jobs (management commands + Render cron, not Celery)

- **MVP** — `listings/management/commands/close_expired_listings.py`, every 1 minute (`* * * * *`, tighter than Silvora's daily crons). Locks each due `Listing`, re-checks `closing_time` after acquiring the lock, determines winner from `Bid`, sets status/winner/`contact_released_at`.
- **Phase 2** — `payments/management/commands/expire_unpaid_wins.py` (cascades the win offer to the next bidder or closes unsold) and `release_pending_payouts.py` (direct analogue of `process_subscription_grace_periods`: due `auto_release_at`, no open `Dispute`, trigger the Route transfer, null the timestamp so it never re-fires).

# Other Explicit Decisions

- **PK strategy**: plain auto-increment throughout, not UUIDs. Silvora uses UUIDs because it's a security-sensitive encrypted vault; this is an operational marketplace closer to Rasova's shape — don't inherit UUIDs from Silvora by habit.
- **Razorpay account identity** (Phase 2) read from Django settings/env, never hardcoded — this is what makes "MVP/closed testing runs on Rajath's own already-KYC'ed account, cuts over to the client's account before public launch" a config change instead of a rebuild.
- Config models (`PlatformFeeConfig`, `RazorpayLinkedAccount`) use the same shape as `RazorpayPlan`: hand-entered/admin-edited, `PROTECT` FKs from transactional rows pointing at them.

# Critical Files to Reference While Building

- `F:\pos\crm\views.py` (~220-290) — the `Table`-lock pattern `bidding`'s locking service replicates
- `F:\pos\crm\models.py` — `Reservation`'s local-vocabulary status + `UniqueConstraint(condition=Q(...))`, reused for `payments.Payment`
- `F:\silvora\silvora_backend\billing\models.py` — config/log split (`RazorpayPlan`/`Subscription`) for `payments`
- `F:\silvora\silvora_backend\billing\services\razorpay_client.py` — raw-`requests` + manual HMAC house style, replicated for `core.services.turnstile_client` now and Phase-2 `payments.services.razorpay_client` later
- `F:\silvora\silvora_backend\billing\management\commands\process_subscription_grace_periods.py` + `render.yaml` — cron-command shape for `close_expired_listings`/`release_pending_payouts`
- `F:\pos\core\utils.py` — `get_client_ip`, reused for the per-IP DRF throttle and anomaly-flag logging

# Verification (once implementation starts)

- A concurrency test for the bid-locking service: fire N parallel bids at the same amount against one listing (threading or `TransactionTestCase`, same pattern already used elsewhere in these codebases for race-condition tests), assert exactly one succeeds and the rest get a clean rejection, not a 500 or a double-win.
- A concurrency test for the close job racing a late bid: start the close job and a same-instant bid in parallel, assert the outcome is consistent (either the bid is rejected because the listing closed first, or the closing_time genuinely extended and the listing stays live), never a bid silently lost or a listing double-closed.
- Manual check: confirm Turnstile actually rejects when siteverify is unreachable (fail-closed), not silently passes.
- Manual check: confirm the DRF per-IP throttle actually reads `core.get_client_ip` correctly behind whatever proxy this ends up deployed behind (same Nginx/Cloudflare-header check Rasova already had to get right once).
