# core/templatetags/upi_qr.py
"""
{% upi_qr_code upi_id amount payee_name %} -- renders a scannable UPI
payment QR code as an inline data: URI, so a buyer can scan-and-pay
instead of manually typing a UPI ID and amount into their payment app.

Uses the standard UPI deep-link URI scheme (upi://pay?...) every major UPI
app (Google Pay, PhonePe, Paytm, BHIM, ...) recognizes when scanned -- a
well-established, publicly documented format (NPCI's own UPI Linking
Specification), not a guess the way some of this project's other
third-party integrations have had to be while waiting on approval.

Generated server-side (python-qrcode + Pillow, both already dependencies)
and embedded directly as base64 -- no external QR-generation API, so the
UPI ID and amount never leave this server to render the code, and the page
still works even if some third-party QR service is down or blocked.
"""
import base64
import io
from urllib.parse import quote

import qrcode
from django import template

register = template.Library()


def build_upi_uri(upi_id, amount, payee_name=""):
    """The actual upi://pay deep link -- split out from upi_qr_code() below
    so this can be tested directly for correct content (right UPI ID,
    right amount, properly escaped) without needing a QR *decoder*
    dependency just to verify a QR *encoder*."""
    return (
        f"upi://pay?pa={quote(upi_id)}&pn={quote(payee_name or upi_id)}"
        f"&am={quote(str(amount))}&cu=INR&tn={quote('Hot Wheels Auctions')}"
    )


@register.simple_tag
def upi_qr_code(upi_id, amount, payee_name=""):
    if not upi_id:
        return ""
    img = qrcode.make(build_upi_uri(upi_id, amount, payee_name), box_size=8, border=2)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"
