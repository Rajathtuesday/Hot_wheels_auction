# payments/services/razorpay_client.py
"""
Thin Razorpay API wrapper -- raw `requests` + HTTP Basic Auth, no SDK.
Same house style as core.services.turnstile_client.py in this project and
the Razorpay integrations in the Silvora reference codebase this pattern
was copied from: one small function per API call actually used, nothing
more general-purpose than that.

Every function raises requests.RequestException (via raise_for_status())
on a non-2xx response -- callers (payment_service) decide what a failure
means for the Payment/Dispute state, this module never swallows an error
or returns a fake success.

RAZORPAY_ACCOUNT_CREATION_FIELDS below is the one place in this file
that's a best-effort against Razorpay's public Route/Linked Accounts
documentation, not something already exercised against the real API in
this project -- verify the exact required fields against
https://razorpay.com/docs/api/partners/route/linked-account/ before the
first real seller KYC submission goes through it; Route's onboarding
payload has changed shape across Razorpay API versions before.
"""
import requests
from django.conf import settings

BASE_URL = "https://api.razorpay.com/v1"


def _auth():
    """HTTP Basic Auth tuple `requests` accepts directly -- Razorpay's
    Key ID is the username, Key Secret is the password, for every API
    call in this module."""
    return (settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)


def create_order(*, amount_paise: int, receipt: str, notes: dict | None = None) -> dict:
    """Create a Razorpay Order for one payment -- the first step before a
    buyer can pay. `receipt` should be something reconcilable on our side
    (e.g. the Payment's public_id) -- Razorpay stores it verbatim but
    doesn't enforce uniqueness itself. Returns the full Razorpay order
    object (dict); callers care about `["id"]`.
    """
    response = requests.post(
        f"{BASE_URL}/orders",
        auth=_auth(),
        json={"amount": amount_paise, "currency": "INR", "receipt": receipt, "notes": notes or {}},
        timeout=15,
    )
    response.raise_for_status()
    return response.json()


def create_payment_link(*, amount_paise: int, description: str, reference_id: str, customer_phone: str) -> dict:
    """Create a Payment Link -- what the buyer actually receives (e.g. via
    WhatsApp/SMS, once that's wired in) and clicks to pay. `reference_id`
    ties this back to our own Payment row for reconciliation, same role
    as `receipt` on create_order(). Returns the full Razorpay payment
    link object; callers care about `["short_url"]` (send this to the
    buyer) and `["id"]`.
    """
    response = requests.post(
        f"{BASE_URL}/payment_links",
        auth=_auth(),
        json={
            "amount": amount_paise,
            "currency": "INR",
            "description": description,
            "reference_id": reference_id,
            "customer": {"contact": customer_phone},
            "notify": {"sms": True},
        },
        timeout=15,
    )
    response.raise_for_status()
    return response.json()


def create_linked_account(*, legal_business_name: str, contact_name: str, email: str, phone: str, pan: str) -> dict:
    """Create a Razorpay Route Linked Account for a seller's payout --
    see this module's docstring for why the exact payload shape here is
    lower-confidence than the rest of this file. `business_type` fixed to
    "individual" -- every seller on this platform is a private collector,
    not a registered business, for the entire foreseeable scope of this
    project. Returns the full linked account object; callers care about
    `["id"]` (stored as RazorpayLinkedAccount.razorpay_account_id).
    """
    response = requests.post(
        f"{BASE_URL}/accounts",
        auth=_auth(),
        json={
            "email": email,
            "phone": phone,
            "type": "route",
            "legal_business_name": legal_business_name,
            "business_type": "individual",
            "contact_name": contact_name,
            "profile": {"category": "others", "subcategory": "others"},
            "legal_info": {"pan": pan},
        },
        timeout=15,
    )
    response.raise_for_status()
    return response.json()


def configure_route_settlement(*, account_id: str, account_number: str, ifsc: str, beneficiary_name: str) -> dict:
    """Second of Razorpay Route's two onboarding calls -- create_linked_account() above
    only establishes identity/KYC (PAN, contact info); this requests the "route" product
    configuration on that account with the actual settlement bank details, which is what
    lets Razorpay send it money at all. Same lower-confidence caveat as
    create_linked_account's own docstring: verify the exact payload shape (this module's
    docstring) against https://razorpay.com/docs/api/partners/route/linked-account/
    before the first real seller's submission goes through it -- Route's onboarding
    payload has changed shape across API versions before.
    """
    response = requests.post(
        f"{BASE_URL}/accounts/{account_id}/products",
        auth=_auth(),
        json={
            "product_name": "route",
            "tnc_accepted": True,
            "settlements": {
                "account_number": account_number,
                "ifsc_code": ifsc,
                "beneficiary_name": beneficiary_name,
            },
        },
        timeout=15,
    )
    response.raise_for_status()
    return response.json()


def create_transfer(*, payment_id: str, linked_account_id: str, amount_paise: int) -> dict:
    """Split a captured payment to a seller's linked account -- the Route
    transfer that actually moves the payout portion (amount minus both
    platform fees) out of the platform's own balance. `payment_id` is
    Razorpay's payment id (Payment.razorpay_payment_id), not our own pk.
    Returns the full transfer object; callers care about `["id"]`
    (stored as Payment.razorpay_transfer_id).
    """
    response = requests.post(
        f"{BASE_URL}/payments/{payment_id}/transfers",
        auth=_auth(),
        json={"transfers": [{"account": linked_account_id, "amount": amount_paise, "currency": "INR"}]},
        timeout=15,
    )
    response.raise_for_status()
    return response.json()
