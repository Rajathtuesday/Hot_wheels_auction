# Hot Wheels Auctions — MVP

A phone+OTP auction platform for the (currently WhatsApp/Facebook-scattered)
India Hot Wheels collector community. No payments in this version, on
purpose, see `DJANGO_APPS_AND_MODELS_PLAN.md` for why and what Phase 2 adds.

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
  context_processors.py   #   makes TURNSTILE_SITE_KEY available in every template
  services/
    turnstile_client.py   #   Cloudflare Turnstile verification, fails CLOSED on error
    sms_client.py          #   pluggable SMS sending, logs to console in DEBUG, needs a
                            #   real provider (MSG91/Twilio) wired in before public launch
accounts/                 # identity: phone+OTP is the real login, not username/password
  services/otp_service.py #   request_otp() / verify_otp() -- registration and login are
                            #   the same path, there's no separate "sign up" step
listings/                 # the cars up for auction
  services/listing_service.py  # submit_listing()
  management/commands/
    close_expired_listings.py  # run every minute (cron), locks + determines the winner
bidding/                  # the highest-frequency, most security-sensitive write path
  services/bid_service.py #   place_bid() -- THE concurrency-safe locking logic, read the
                            #   big comment at the top of this file before touching it
  throttles.py             #   per-user AND per-IP rate limits on the bid endpoint
moderation/                # member behavior reports (no refunds yet, nothing to refund
                            # until Phase 2, this just builds a reliability record)
static/css/theme.css       # THE one swappable styling layer -- every color/spacing/font
                            # choice lives here. When the client's real 2D design shows
                            # up, this file (and maybe template markup) is the only thing
                            # that should need to change, never the views/models/services.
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

## Running locally

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env      # fill in TURNSTILE_SITE_KEY / TURNSTILE_SECRET_KEY to test registration for real
python manage.py migrate
python manage.py runserver
```

In `DEBUG` mode, OTP codes are logged to the console instead of actually
sent by SMS (see `core/services/sms_client.py`), so the whole
register → verify → log in flow is testable without a real SMS account.

## Testing

```
python manage.py test
```

19 tests as of this writing, including a real two-thread concurrency test
proving the bid lock actually works, not just that the code reads correctly.

## What's built vs. what's still ahead

**Built (MVP):** phone+OTP registration/login, listings (member submission +
admin approval, admin direct-upload), the full bidding engine (locking,
anti-sniping, shill-bid prevention, live-updating current bid via htmx
polling), the daily close job, contact reveal after a listing closes,
member reporting, Turnstile + dual rate limiting on the bid endpoint,
honeypot fields, a swappable theme layer.

**Not built yet, deliberately Phase 2:** all Razorpay/payments (registration
fee, escrow, payouts, disputes tied to a payout hold), Google OAuth as a
secondary login (scaffolded as a UI stub only, needs real Google credentials
to function), a real SMS provider (currently console-only in DEBUG), file
storage on R2/S3 instead of local disk for `ListingPhoto`.

See `DJANGO_APPS_AND_MODELS_PLAN.md` for the full Phase 2 design, already
written, not yet built.
