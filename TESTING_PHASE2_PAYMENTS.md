# Testing Phase 2 (Razorpay payments) — and where things stand operationally

How to actually exercise the payments app end-to-end on your own machine —
automated tests, a live signed webhook against your real running server, and
where to look when something doesn't land. Written after the exact session
where the ngrok + `ALLOWED_HOSTS` + stale-server issues below were hit and
fixed for real, not hypothetically. Section 7 covers questions that came up
later and aren't payments-specific: where logs actually live, whether the
scheduled jobs are running anywhere, and two other bugs fixed the same day.

## 1. Automated tests (do this first, every time)

```
python manage.py test
```

173 tests as of this writing, all apps included. The payments-specific ones
live in `payments/tests.py` (24 tests) and cover, with real HMAC signatures
and real `CaptureQueriesContext` assertions, not just comment-claimed
behavior:

- `to_paise()` rounding
- `start_payment_for_listing` — correct fee split, correct 48h window, the
  Razorpay client call is mocked (no real network call in tests, ever)
- `confirm_payment` — marks `paid_held`, sets `auto_release_at`, and is the
  one place `Listing.contact_released_at` gets set for a real sale
- `mark_payment_failed`
- `expire_if_due` — cascades to the next-highest bidder, or closes unsold
- `release_if_due` — including the "no `RazorpayLinkedAccount` yet" case,
  which must leave the `Payment` safely `paid_held`, not crash or silently
  lose the money
- `raise_dispute` — nulls `auto_release_at` immediately
- the webhook view itself — a request with a bad/missing signature is
  rejected with 400 *before* any event handling runs; a genuine signature
  (computed the same way Razorpay computes it) is accepted

Every test that would otherwise hit Razorpay's real API mocks
`payments.services.payment_service.create_payment_link` /
`create_transfer` via `unittest.mock.patch`. If you add a new code path that
calls `razorpay_client`, mock it the same way — a test suite that makes real
network calls is flaky by construction and this project has zero tolerance
for that.

## 2. Local server + ngrok, so Razorpay can actually reach you

Razorpay's webhooks come from the public internet; `127.0.0.1:8000` isn't
reachable from there. ngrok tunnels a public HTTPS URL to your local dev
server.

```
python manage.py runserver 127.0.0.1:8000
ngrok http 8000
```

ngrok prints a URL like `https://<something>.ngrok-free.dev`. Two things
that will silently break this and did during development:

- **`ALLOWED_HOSTS`.** Django rejects any `Host` header not in
  `DJANGO_ALLOWED_HOSTS` with a 400 `DisallowedHost`, before your view ever
  runs. `.env` already includes `.ngrok-free.dev` (the leading dot is
  Django's wildcard-subdomain syntax) so this survives ngrok handing you a
  different random subdomain on a future restart — you shouldn't need to
  touch this again unless ngrok changes domains entirely.
- **Stale `runserver` processes.** Killing a background dev server with
  `pkill -f runserver` from Git Bash does **not** reliably kill a native
  Windows Python process — it'll keep the port bound with the *old*
  `.env` values loaded (env vars are read once, at process start;
  `load_dotenv()` doesn't override values already in `os.environ`, so even a
  correctly-edited `.env` won't reach an already-running process). If a
  webhook test is behaving like your `.env` changes aren't taking effect,
  check for duplicate processes before anything else:
  ```
  netstat -ano | findstr :8000
  taskkill /F /PID <pid>
  ```
  Confirm the port is actually free (`netstat -ano | findstr :8000` returns
  nothing), then start exactly one `runserver`.

Sanity-check before touching Razorpay at all:

```
curl http://127.0.0.1:8000/          # expect 200
curl https://<your-ngrok-domain>/    # expect 200, same as above
```

If the second one 400s with `DisallowedHost`, it's one of the two issues
above — check `tail -f` on wherever you're logging server output.

## 3. Sending a real signed webhook yourself (no Razorpay dashboard needed)

This proves the *deployed* code path — real HTTP, real settings, real
database — not just the mocked unit tests. Useful any time you touch
`payments/views.py` or the webhook secret.

**Step 1 — create a `payment_pending` Payment to target.** Use a real
listing/winner/seller from your dev data (`manage.py seed_demo_data` gives
you some), or `manage.py shell`:

```python
import uuid
from datetime import timedelta
from django.utils import timezone
from listings.models import Listing
from payments.models import Payment
from accounts.models import User

seller = User.objects.get(phone="+919000000101")
buyer = User.objects.get(phone="+919000000102")
listing = Listing.objects.filter(seller=seller).first()

order_id = f"order_livetest_{uuid.uuid4().hex[:10]}"
Payment.objects.create(
    listing=listing, winner=buyer, seller=seller,
    amount_paise=150000, commission_paise=15000, processing_fee_paise=7500,
    payout_amount_paise=127500,
    razorpay_order_id=order_id,
    status="payment_pending",
    payment_window_expires_at=timezone.now() + timedelta(hours=48),
)
print(order_id)
```

**Step 2 — build a payload matching Razorpay's real shape and sign it**
with the exact secret in `.env` (`RAZORPAY_WEBHOOK_SECRET`):

```python
import json, hmac, hashlib

order_id = "order_livetest_..."  # from step 1
payload = {
    "entity": "event", "account_id": "acc_test", "event": "payment.captured",
    "contains": ["payment"],
    "payload": {"payment": {"entity": {
        "id": "pay_livetest123", "order_id": order_id,
        "status": "captured", "amount": 150000,
    }}},
    "created_at": 1234567890,
}
body = json.dumps(payload).encode()
secret = "<paste RAZORPAY_WEBHOOK_SECRET from .env>"
sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
open("webhook_body.json", "wb").write(body)
print(sig)
```

Write the body file somewhere your shell can actually find it — on
Windows, a bare `/tmp/...` path resolves differently for native Python
(`F:\tmp\...`) than for Git Bash (`/tmp/...` under its own root). Use a full
Windows path, or a directory you've confirmed both tools agree on, or you'll
get a confusing "signature invalid" that's actually "wrong file entirely."

**Step 3 — send it:**

```bash
# wrong signature -> expect 400
curl -X POST https://<your-ngrok-domain>/payments/webhook/razorpay/ \
  -H "Content-Type: application/json" -H "X-Razorpay-Signature: deadbeef" \
  --data-binary @webhook_body.json

# real signature -> expect 200
curl -X POST https://<your-ngrok-domain>/payments/webhook/razorpay/ \
  -H "Content-Type: application/json" -H "X-Razorpay-Signature: <sig from step 2>" \
  --data-binary @webhook_body.json
```

**Step 4 — confirm the database actually moved**, not just the HTTP status:

```python
from payments.models import Payment
p = Payment.objects.get(razorpay_order_id=order_id)
print(p.status, p.razorpay_payment_id, p.paid_at, p.auto_release_at)
print(p.listing.contact_released_at)   # should now be set
```

Expect `status="paid_held"`, `auto_release_at` six days out
(`AUTO_RELEASE_WINDOW` in `payment_service.py`), and — the whole point of
the Phase 2 behavioral change — `listing.contact_released_at` now set, when
it wasn't at close time.

**Clean up** the synthetic Payment/listing state afterward if this wasn't a
real sale (`Payment.objects.get(...).delete()`, reset
`listing.contact_released_at = None`), so dev data doesn't accumulate fake
"paid" records.

## 4. Using Razorpay's own dashboard test tool instead

Once the webhook is registered in Razorpay's dashboard (Settings →
Webhooks), pointed at `https://<your-ngrok-domain>/payments/webhook/razorpay/`,
with the Secret field matching `RAZORPAY_WEBHOOK_SECRET` exactly:

- Razorpay's dashboard lets you resend any past delivery, and in test mode
  you can trigger real test-mode payments (test card/UPI credentials) that
  produce genuine `payment.captured` events against your real endpoint.
- Only subscribe to the events this project actually handles (see
  `payments/views.py` and the Phase 2 plan) — `payment.captured`,
  `payment.failed`, plus the KYC-related ones logged-but-not-yet-acted-on
  (`account.*`, `fund_account.validation.*`, `payment.dispute.created`).
  Don't blanket-subscribe to every category the setup screen offers; more
  events just means more noise in a handler that ignores most of them
  anyway right now.

## 5. Where to actually look when a webhook doesn't land

Four places, in the order that finds the problem fastest:

1. **ngrok's local inspector** — `http://127.0.0.1:4040` while ngrok is
   running. Shows every request that hit the tunnel, full headers and body,
   and the response your server sent back. This tells you immediately
   whether Razorpay even reached you, and with what status code — the
   fastest way to tell "Razorpay never sent it" from "it arrived and got
   rejected."
2. **Razorpay's dashboard webhook logs** — Settings → Webhooks → click the
   specific webhook → its delivery log shows every attempt, response code,
   and response body Razorpay recorded, plus automatic retries. If ngrok's
   inspector shows nothing arrived, the problem is on Razorpay's side
   (webhook not saved, wrong URL, wrong events subscribed) — check here.
3. **Django's own console / server log** — every webhook hit logs
   `"Razorpay webhook received: <event>"` or the specific rejection reason
   (`"invalid or missing signature"`, `"body wasn't valid JSON"`) from
   `payments/views.py`. This is where you find out *why* a 400 happened.
4. **`/admin/auditlog/logentry/`** — the same log lines, persisted, so they
   survive a server restart (the console doesn't). Filter by logger name
   `hotwheels_auction.payments`.

A signature rejection with everything else looking correct is almost always
the secret not matching between `.env` and the dashboard's Secret field —
re-paste it in both places rather than guessing.

## 6. What "Phase 2 complete" does and doesn't mean right now

Tested and working end-to-end (all of section 1-3 above pass, including a
live non-mocked webhook through a real ngrok tunnel, plus the additions
below verified through Django's real test client — real templates, real
URL routing, real permission checks, 46 payments tests total):

- Payment created + Razorpay payment link requested the moment a listing
  closes sold
- Webhook signature verification, fail-closed
- `payment.captured` → `Payment` marked `paid_held`, contact info released
  to buyer/seller (and *only* then, not at close — this is the confirmed
  Phase 2 behavioral change)
- `payment.failed` → tracked, doesn't fake success
- Unpaid win past the 48h window → cascades to the next-highest bidder, or
  closes unsold
- `paid_held` past the auto-release window, no open Dispute, and the
  seller's Razorpay Route account actually `activated` → releases to the
  seller. (`release_if_due` used to only check that a `RazorpayLinkedAccount`
  *existed* — fixed to also check Razorpay has finished reviewing it, so a
  payout is never attempted against an account still under review.)
- Seller payout KYC (`/payments/payout/setup/`) — PAN + bank details go
  straight to Razorpay's Route API (`create_linked_account` then a
  settlement product-configuration call) and are never written to any
  model field; only Razorpay's own account id comes back and gets stored.
  `account.*` webhook events keep that account's status current.
- Buyer/seller payment-status page (`/payments/<public_id>/`, linked from
  the listing detail page once sold) — role-aware: buyer sees the pay-now
  link and escrow status, seller sees the payout-setup prompt or payout
  status, whichever applies.
- Dispute reporting (`/payments/<public_id>/dispute/`) — either party can
  raise one `Dispute` per payment while it's `paid_held`, which immediately
  pauses `auto_release_at`.

**Not yet built**: admin resolution of a raised `Dispute` (deciding refund
vs. release) — needs a Razorpay refund API call that doesn't exist yet;
today a raised dispute is visible in Django admin and needs manual
handling. `fund_account.validation.*` webhook handling (bank penny-drop
verification) — `account.*` status tracking already covers "is this
seller's KYC good enough to pay." See `README.md`'s "What's built vs.
what's still ahead" for the full, current list.

## 7. Logs, scheduled jobs, and two other bugs fixed the same day

### Where logs actually are

Three places, and they're not redundant with each other — each shows
something the others don't:

1. **The console** (`docker logs`/terminal locally, or whatever your host
   captures stdout into — Render, for instance, captures it automatically
   into that service's own "Logs" tab, no extra setup needed). Shows
   everything, but it's ephemeral: gone the moment the process restarts,
   unless your host retains it for you.
2. **`/admin/auditlog/logentry/`** — a persisted, searchable, filterable
   database copy of every `hotwheels_auction.*` log line (see `LOGGING` in
   `settings.py`). Survives a restart. This is where `payments`, `listings`,
   `bidding`, `accounts`, `moderation`'s own application-level log lines
   live long-term — payment link creation, webhook events, listing
   approvals, OTP requests, all of it.
3. **NOT currently persisted anywhere but the console**: Django's own
   `django.request` logger (uncaught exceptions, 500 errors) is wired to
   `console` only, deliberately kept separate from the database handler so
   it can never loop on Django's own internal logging (see the comment on
   `LOGGING["handlers"]["database"]` in `settings.py`). If a real crash
   happens in production, the traceback is only as durable as your host's
   own log retention — worth pointing a proper error tracker (Sentry or
   similar) at this before relying on it for anything beyond local dev.

### Scheduled jobs — not wired to run anywhere yet

This is a real, currently-open gap, not a false alarm: `close_expired_listings`,
`expire_unpaid_wins`, and `release_pending_payouts` exist as management
commands and are individually tested, but nothing in this repository
schedules them to actually run. Each one has a lazy, capped fallback that
fires from ordinary page views (see `LAZY_CLOSE_BATCH_LIMIT`/`LAZY_BATCH_LIMIT`
in the respective service modules), so the app doesn't silently break
without a cron — but that fallback only processes what a real visitor's
page load happens to trigger, at a capped rate. It is not a substitute for
the real thing at any meaningful volume; it's a safety net, not a plan.

There's no `render.yaml`, `Procfile`, or similar in this repo yet, so I
don't know your actual deployment target well enough to wire this up
without guessing — if you're deploying to Render, this needs three
scheduled **Cron Job** services (Render's own primitive for this, separate
from the web service), each running once a minute:

```
python manage.py close_expired_listings
python manage.py expire_unpaid_wins
python manage.py release_pending_payouts
```

Tell me the actual host once it's decided and I'll wire the exact config
(a `render.yaml` Blueprint, a systemd timer, whatever fits) rather than
guessing at a platform you may not be using.

### Testing the reference-number search fix

`listings:closed_results` (`?q=`) used to let a purely-numeric query (meant
as "look up Ref #N") also fuzzy-match any seller/winner phone number that
happened to contain those same digits anywhere — since phone numbers are
12-digit strings, a short numeric query was nearly guaranteed to pull in
unrelated listings. Fixed: a digit-only query now does an exact `id=`
lookup only (plus a title match, in case the digits are part of a model
name/year), never the phone/name OR. Covered by
`ClosedListingsSearchTests.test_reference_number_search_does_not_also_match_a_phone_substring`
in `listings/tests.py`. To see it by hand: open `/results/` as staff, note
a listing's own Ref # and a *different* listing's seller phone number,
search a 4-6 digit chunk lifted from that phone number, and confirm the
listing it belongs to no longer appears unless that chunk happens to
genuinely equal a real Ref #.

### The stale-CSS-until-hard-refresh issue

Not a template or data bug — a well-known browser-caching artifact of
serving unversioned static files during local development. In `DEBUG`
mode, `static/css/theme.css` (and the two JS files) are served from the
same URL on every request with no explicit `Cache-Control` header, so
browsers apply their own heuristic freshness and can go on serving an
old cached copy for a while after you've edited the file, without ever
re-checking the server. Production was never affected — WhiteNoise's
`CompressedManifestStaticFilesStorage` already bakes a content hash into
every static URL there, so any real change gets a brand-new URL
automatically.

Fixed for local dev with `core/templatetags/cachebust.py` — a
`{% cachebust_static %}` tag (drop-in for `{% static %}`, now used in
`base.html`, `listing_detail.html`, `submit_listing.html`) that appends
the file's own on-disk modified time as a `?v=` query string, only when
`DEBUG=True`. Editing the file changes its mtime, which changes the URL,
which the browser has never cached before — no more hard refresh needed
while iterating. Outside `DEBUG` it's a no-op passthrough, since the
manifest storage already handles this. Covered by
`core/tests.py::CachebustStaticTagTests`.
