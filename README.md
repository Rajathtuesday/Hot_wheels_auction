# Hot Wheels Auctions

A phone+OTP auction platform for the (currently WhatsApp/Facebook-scattered)
India Hot Wheels collector community. MVP (listings + bidding, no money
moving) plus a full Razorpay escrow engine (built and tested, currently
switched off - see "Payment mode" below) - see `DJANGO_APPS_AND_MODELS_PLAN.md`
for the original design and `TESTING_PHASE2_PAYMENTS.md` for how to exercise
the payments app, including a live signed-webhook test against a real running
server.

## Payment mode: direct UPI now, escrow later, one env var apart

`settings.PAYMENT_MODE` (`direct_upi` | `escrow`, env var `PAYMENT_MODE`,
defaults to `direct_upi`) decides what happens the moment a listing sells --
see `listings/services/listing_service.py::close_listing_if_due`, the one
place this branches.

- **`direct_upi`** (the default): contact info (including the seller's UPI
  ID, if they've added one) releases to the buyer immediately at close, same
  as this project's original MVP behavior. The buyer pays the seller
  directly, off-platform, the same trust model as OLX/Facebook Marketplace.
  No Razorpay call happens at all. A seller adds their UPI ID lazily, the
  first time something of theirs actually sells (`accounts:add_upi_id`,
  prompted from `my_listings.html`) -- reused for every sale after that.
- **`escrow`**: the full Phase 2 flow -- contact stays withheld until a
  `payment.captured` webhook confirms the money is actually held, a seller
  goes through payout KYC instead of just sharing a UPI ID, and the platform
  holds funds until release. Built and tested end-to-end (see
  `TESTING_PHASE2_PAYMENTS.md`), but currently blocked from real use by
  Razorpay Route not being approved on the account yet -- an external
  dependency, tracked, not a code gap. Flip `PAYMENT_MODE=escrow` once that's
  resolved and this path has had proper testing; nothing about the
  `payments` app needs to change to do it.

## Folder structure, and why it's shaped this way

Every app follows the exact same internal shape, on purpose, so once you've
understood one app you already understand all of them:

```
<app>/
  models.py       # data only, no business logic
  views.py        # HTTP layer ONLY: parse the request, call a service, render a response
  forms.py        # form/validation definitions
  urls.py         # this app's routes, included into the project's urls.py under its own namespace
  admin.py        # Django admin registration, wired from day one, not an afterthought
  services/       # the actual business logic and rules live here, not in views.py
  tests.py        # real, runnable tests -- `manage.py test` runs all of them
  templates/<app>/  # this app's own templates (Django's APP_DIRS convention)
```

**The one rule that matters most:** if you're about to write `Model.objects.create(...)`
or any real decision-making logic inside a `views.py` function, stop, that
belongs in `services/` instead. `views.py` should only ever: read what the
request sent, call one service function, and render/return a response.
Every app in this project already follows this, don't be the one to break it.

```
hotwheels_auction/        # Django project settings, root urls.py
core/                     # cross-cutting utilities every other app can depend on
  utils.py                #   get_client_ip() -- real client IP behind a reverse proxy
  forms.py                #   HoneypotMixin -- anti-bot honeypot field for public forms
  middleware.py            #   ProfileCompletionMiddleware -- forces a logged-in member to
                            #   finish their profile before using the rest of the site
  context_processors.py   #   TURNSTILE_SITE_KEY + the staff "pending review" nav badge,
                            #   available in every template without each view passing them
  services/
    turnstile_client.py   #   Cloudflare Turnstile verification, fails CLOSED on error
    whatsapp_client.py     #   OTP delivery via Meta's WhatsApp Cloud API directly, logs
                            #   to console in DEBUG -- needs a Meta Business/WhatsApp
                            #   Business Platform registration + an approved AUTHENTICATION
                            #   template before it can send anything for real
  management/commands/
    seed_demo_data.py      #   re-runnable: 4 demo members + 5 listings spanning every
                            #   status, for clicking through the running site by hand
accounts/                 # identity: phone+OTP is the real login, not username/password
  services/otp_service.py #   request_otp() / verify_otp() -- registration and login are
                            #   the same path, there's no separate "sign up" step
  views.py                 #   complete_profile_view -- a forced second step (name, email,
                            #   city, address, pincode) for every member before they can
                            #   bid or list, gated by core.middleware.ProfileCompletionMiddleware
listings/                 # the cars up for auction
  services/
    listing_service.py     #   submit_listing() / approve_listing() / reject_listing() /
                            #   withdraw_listing() -- also where trusted-seller auto-approval
                            #   and the minimum listing duration are enforced
    photo_service.py       #   process_uploaded_photo() -- EVERY uploaded photo is decoded
                            #   and re-encoded via Pillow before it's ever saved, never the
                            #   original bytes; this is what actually blocks a malicious file
                            #   masquerading as an image (see "Security" below)
    presence_service.py    #   record_and_count_viewers() -- the approximate "N people
                            #   viewing this" counter, piggybacked on the existing bid poll
  management/commands/
    close_expired_listings.py  # run every minute (cron), locks + determines the winner
bidding/                  # the highest-frequency, most security-sensitive write path
  services/bid_service.py #   place_bid() -- THE concurrency-safe locking logic, read the
                            #   big comment at the top of this file before touching it
  throttles.py             #   per-user AND per-IP rate limits on the bid endpoint
payments/                 # Phase 2: Razorpay escrow -- Payment/Dispute/PlatformFeeConfig/
                            # RazorpayLinkedAccount models, webhook endpoint, scheduled
                            # expire/release jobs, seller payout KYC, buyer/seller-facing
                            # payment status + dispute UI. See TESTING_PHASE2_PAYMENTS.md.
  forms.py                 #   SellerPayoutForm (plain Form, never a ModelForm -- PAN/
                            #   bank fields must never be able to land on a model field)
                            #   and DisputeForm
  services/
    razorpay_client.py     #   raw `requests` + HTTP Basic Auth, no SDK -- one function
                            #   per Razorpay API call actually used
    payment_service.py     #   start_payment_for_listing() / confirm_payment() /
                            #   expire_if_due() / release_if_due() / raise_dispute() /
                            #   create_seller_payout_account() / update_linked_account_status()
                            #   -- the orchestration layer, same views/services split as
                            #   every other app
  views.py                 #   razorpay_webhook_view -- HMAC-verified (fail-closed),
                            #   the ONLY unauthenticated write path in this project;
                            #   seller_payout_setup_view, payment_status_view,
                            #   raise_dispute_view -- all login_required
  management/commands/
    expire_unpaid_wins.py      # run every minute (cron) -- unpaid win past 48h cascades
                                # to the next bidder or closes the listing unsold
    release_pending_payouts.py # run every minute (cron) -- paid_held past the
                                # auto-release window, no open Dispute, an activated
                                # payout account, pays the seller
moderation/                # member behavior reports (report -> warn/suspend; not
                            # wired to a Dispute automatically, admin judgment either way)
auditlog/                  # a persisted copy of everything the app's loggers emit --
                            # console output disappears on restart, this survives in the
                            # database and is browsable (read-only) at /admin/auditlog/
static/css/theme.css       # THE one swappable styling layer -- every color/spacing/font
                            # choice lives here. When the client's real 2D design shows
                            # up, this file (and maybe template markup) is the only thing
                            # that should need to change, never the views/models/services.
static/js/                 # listing_detail.js (countdown, photo lightbox, bid form) and
                            # listing_form.js (multi-photo picker + thumbnail previews)
templates/base.html        # the shared page shell every template extends
DJANGO_APPS_AND_MODELS_PLAN.md  # the original design doc this was built from
```

## The one piece of logic worth understanding before changing anything

`bidding/services/bid_service.py::place_bid()` locks the `Listing` row
(`select_for_update()`, guaranteed to already exist) before checking or
writing anything, inside `transaction.atomic()`. This is copied directly
from a proven pattern in a sibling codebase (the exact reasoning is in the
file's own docstring). **Never** call an external service (Turnstile,
anything over the network) from inside that locked block, it would
serialize every bidder on a popular listing behind that network call's
latency. `listings/management/commands/close_expired_listings.py` uses the
identical lock for the same reason, from the other direction.

Every public-facing listing/bid URL is keyed on `Listing.public_id` (a
UUID), never the sequential integer `id` - see that field's docstring in
`listings/models.py`. Internally (FKs, joins, `place_bid()`'s own
`listing_id` parameter) everything still uses the plain integer id; the
UUID only exists at the URL/API boundary, translated once per request,
specifically so a listing's URL can't be walked/enumerated by guessing
small integers.

## Security, beyond auth

- **Photo uploads are never trusted as images just because they claim to
  be one.** `listings/services/photo_service.py::process_uploaded_photo()`
  decodes every upload with Pillow and re-encodes a brand-new file from
  the decoded pixels - this is what actually rejects a malicious file
  disguised as a `.jpg` (including SVG, the classic image-based XSS
  vector, which Pillow can't decode at all and so is rejected outright),
  strips all EXIF/ICC metadata, and compresses/downscales the result
  (capped at 1600px, quality 82, 8MB input limit). A listing's photos are
  validated *before* the listing itself is ever written to the database -
  see `listing_service.submit_listing()`'s docstring for why order matters
  there.
- **Phone numbers are never shown to other members outside one gated
  place.** `listings.contact_reveal_view` is the only page that shows a
  raw phone number to another member, and only to the winner/seller, and
  (Phase 2) only once payment is actually confirmed held in escrow, not
  the moment a listing closes -- see "Payments (Phase 2)" below for why
  that timing matters. Everywhere else a member's identity needs to be
  visible (bid history, the "Seller: ..." line) uses
  `accounts.models.User.display_name` (first name + last initial)
  instead.
- **The Razorpay webhook is the one unauthenticated write path in this
  project, and it's signature-verified before anything else runs.**
  `payments/views.py::_verify_signature` computes HMAC-SHA256 of the raw
  request body against `RAZORPAY_WEBHOOK_SECRET` and compares with
  `hmac.compare_digest` (never `==`, which leaks timing information one
  byte at a time). A missing/invalid signature is rejected with 400 before
  the payload is even parsed as JSON. `@csrf_exempt` is safe here only
  *because* of this check -- see the docstring on that view.

## Running locally

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
python manage.py migrate
python manage.py seed_demo_data     # optional but recommended -- see below
python manage.py runserver
```

**`.env` gotchas that have already bitten this project once, don't repeat
them:**
- `DJANGO_SECRET_KEY` must be a real, stable value, not left blank. Left
  blank, `settings.py` falls back to generating a fresh random one on
  every process start - which means every time the dev server
  auto-reloads (i.e. constantly, while editing), every existing session
  cookie and CSRF token silently becomes invalid, and every POST starts
  failing with a 403 that has nothing to do with the code you just
  changed. Generate one with
  `python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"`.
- `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` need real values for
  registration to actually complete locally - an empty site key means the
  Turnstile widget never produces a token, so verification always fails.
  Cloudflare publishes official dummy keys that always pass, made exactly
  for this: site key `1x00000000000000000000AA`, secret key
  `1x0000000000000000000000000000000AA`. Not a real Cloudflare site,
  works on localhost, swap for the project's real keys before public
  launch.

In `DEBUG` mode, OTP codes are logged to the console (and persisted in
`/admin/auditlog/logentry/`, see below) instead of actually sent over
WhatsApp (see `core/services/whatsapp_client.py`), so the whole register →
verify → log in flow is testable without a real WhatsApp Business API
account.

**`python manage.py seed_demo_data`** populates the database with 4 demo
members (phones `+919000000101`–`104`) and 5 listings covering every
status - one live with real bids, one closing in 90 seconds (to watch the
countdown), one sitting in the approval queue, one closed & sold, one
closed & unsold - plus an open moderation report. Safe to re-run any time,
upserts rather than duplicating.

**Logs**, beyond the console: `/admin/auditlog/logentry/` has a persisted,
searchable, filterable copy of every `hotwheels_auction.*` log line -
survives a server restart, which the console does not.

## Deployment

Deploys to **Render** via `render.yaml` (a Blueprint - web service + a free
Postgres instance + three Cron Jobs, one per minute, for
`close_expired_listings`/`expire_unpaid_wins`/`release_pending_payouts`).
`gunicorn`, `dj-database-url`, `psycopg2-binary`, and `whitenoise` were
already in `requirements.txt` before this was ever actually deployed
anywhere - the app itself was deployment-ready from early on, it just took a
while to get a host.

**CI/CD** (`.github/workflows/ci.yml`): every push/PR runs the full test
suite. On a push to `main`, *only after tests pass*, a second job calls
Render's Deploy Hook to trigger the actual deploy - `render.yaml` has
`autoDeploy: false` on the web service specifically so this hook is the only
thing that can trigger one, meaning a broken `main` never reaches
production. Set the `RENDER_DEPLOY_HOOK_URL` GitHub Actions secret (Render
dashboard → the web service → Settings → Deploy Hook) once the Blueprint's
first deploy exists.

**Uploaded photos need R2, not local disk, anywhere that isn't a laptop.**
Render (like most PaaS hosts) wipes local disk on every redeploy - real
testers' uploaded listing photos would silently vanish the next push if
`R2_*` env vars aren't set. `STORAGES["default"]` in `settings.py` switches
to Cloudflare R2 automatically once `R2_ACCOUNT_ID`/`R2_ACCESS_KEY_ID`/
`R2_SECRET_ACCESS_KEY`/`R2_BUCKET_NAME` are all present (see
`.env.example`), falling back to plain disk otherwise - local dev is
unaffected either way.

`DJANGO_CSRF_TRUSTED_ORIGINS` needs setting manually once the real
`*.onrender.com` host (or a custom domain) is known - `render.yaml` can't
derive `https://<host>` from Render's own `fromService` host substitution,
so this is the one env var that has to be set by hand in the dashboard after
the first deploy. Without it, every real POST (login, bidding, listing
submission) fails CSRF verification the moment this is live on a real
domain - not something local dev ever catches, since it never goes through
a reverse proxy.

## Testing

```
python manage.py test
```

207 tests as of this writing, including a real two-thread concurrency test
proving the bid lock actually works (not just that the code reads
correctly), a suite in `listings/tests.py::PhotoServiceTests` that feeds
`process_uploaded_photo()` an actual non-image file, an actual SVG, and an
actual oversized file to prove the security checks reject them, not just
that they're present in the code, and `payments/tests.py` (46 tests)
covering the whole escrow lifecycle plus the payout-KYC, payment-status,
and dispute views, with real HMAC-signed webhook requests against
`override_settings`, not just mocked assertions. See
`TESTING_PHASE2_PAYMENTS.md` for how to also run a live signed webhook
against your real running dev server (via ngrok), not just the automated
suite, plus where to look (ngrok's inspector, Razorpay's own webhook logs,
the console, `/admin/auditlog/`) when a webhook doesn't land.

## What's built vs. what's still ahead

**Built (MVP):** phone+OTP login with a mandatory second registration step
(name, email, city, address, pincode - gated centrally by
`core.middleware.ProfileCompletionMiddleware`, enforced again independently
in the bid/listing services as defense-in-depth), which doubles afterward as
a self-service "My profile" edit page (same view/form/template, no separate
edit flow, see `accounts.views.complete_profile_view`'s docstring) -
including WhatsApp number and UPI ID, both optional; a "My wins" page
(`listings:my_wins`) showing everything a member has actually won with a
per-item "next step" link (pay the seller directly in `direct_upi` mode, or
the live payment status in `escrow` mode); listings (member
submission with multi-photo upload + client-side previews, sanitized and
compressed server-side, trusted-seller auto-approval after a clean track
record, a staff review queue with approve/reject-with-reason, admin
bulk-approve as an alternative, admin revoke on a live listing); seller
self-withdraw within an hour of posting as long as nobody's bid yet; a
minimum 3-hour listing duration; the full bidding engine (locking,
anti-sniping, shill-bid prevention, a live JS countdown, live-updating
current bid *and* bid history via htmx polling with millisecond-precision
timestamps, an approximate "N people viewing" counter); the close job
(self-healing: also runs lazily, capped, from page views, so a dead cron
doesn't leave listings stuck showing "Live" past their closing time);
public status badges on every listing everywhere one appears; a staff
closed-auctions page (search + status filter, proven N+1-safe) and a public
past-auctions page (title search only, a short `confirmation_code` instead
of the sequential id, no phone numbers) so buyers can look up a specific
past sale without exposing enumerable IDs; member reporting with
warn/suspend, a staff front-end queue for resolving open reports
(`moderation:reports`, with a nav badge, same shape as the listing review
queue -- previously only resolvable through raw Django admin), plus direct
admin suspend/ban independent of a report; account suspension is enforced,
not just recorded; Turnstile + dual rate limiting on
the bid endpoint; honeypot fields; hashed (UUID) public URLs; a persisted,
admin-browsable log of every significant event; a swappable theme layer.

**Built (direct UPI mode - the current live default, see "Payment mode"
above):** contact info (phone/WhatsApp, plus the seller's UPI ID once
they've added one) releases to the buyer the moment a listing closes sold,
same as this project's original MVP behavior; a seller adds their UPI ID
lazily, the first time something of theirs sells, reused for every sale
after; no Razorpay involved at all in this mode.

**Built (Phase 2 - Razorpay escrow payments, currently switched off, see
"Payment mode" above):** a `Payment` created the
moment a listing closes sold, with a Razorpay Payment Link sent straight to
the buyer; a signature-verified webhook (`payment.captured`/`payment.failed`/
`account.*`) that's the *only* place `contact_released_at` gets set for a
real sale - buyer and seller can no longer see each other's contact info
until money is actually confirmed held, closing the "just settle directly
and skip payment" gap that existed if contact released at close; an unpaid
win past its 48h window automatically cascades to the next-highest bidder
or closes the listing unsold; a `paid_held` payment past its auto-release
window with no open `Dispute`, and whose seller has an **activated**
payout account, automatically releases to the seller; both of those
scheduled paths are self-healing the same way the listing close job is
(bulk cron command + lazy capped fallback). A seller payout-KYC form
(`payments:payout_setup`) collects PAN + bank details and submits them
straight to Razorpay Route (`create_linked_account` + the settlement
product-configuration call) - never stored locally, only Razorpay's own
account id comes back; `account.*` webhook events keep that account's
status current, and `release_if_due()` only ever pays out to one Razorpay
has actually finished reviewing (`status == "activated"`), not just one
that merely exists. A buyer/seller payment-status page
(`payments:status`, linked from the listing detail page) shows the pay-now
link, escrow/payout status, and amount breakdown, role-aware for whichever
party is looking. Either party can raise one `Dispute` per payment while
it's held (`payments:raise_dispute`), which immediately pauses the
auto-release clock. Tested end-to-end including a real signed webhook
through a live ngrok tunnel, not just mocks - see
`TESTING_PHASE2_PAYMENTS.md`.

**Not built yet:** admin resolution of a raised `Dispute` (refund to buyer
vs. release to seller) - needs a Razorpay refund API call that doesn't
exist yet in `razorpay_client.py`; a raised dispute is visible in Django
admin today but needs manual handling. Handling for
`fund_account.validation.*` webhook events (bank penny-drop verification) -
`account.*` status tracking already answers "is this seller's KYC good
enough to pay," which was the more pressing question. A dedicated "my
wins" list page (the payment-status page is reachable from the relevant
listing's own page, which covers the actual need; a list view is a
nice-to-have, not a gap). Also still deferred: Google OAuth as a secondary
login (scaffolded as a UI stub only), a real WhatsApp Business API
registration with Meta (currently console-only in DEBUG, see
`core/services/whatsapp_client.py`), a shared cache (Redis) so the
viewer-presence counter and rate limiting stay accurate across more than
one server process.

See `DJANGO_APPS_AND_MODELS_PLAN.md` for the original Phase 2 design and
`TESTING_PHASE2_PAYMENTS.md` for how to test any of the above yourself.
