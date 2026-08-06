def get_client_ip(request):
    """
    Real client IP behind Cloudflare -> Nginx/Render -> Gunicorn.

    A reverse proxy in front of Gunicorn means request.META['REMOTE_ADDR'] is
    always the proxy's own address, never the real visitor. Anything keying
    off REMOTE_ADDR directly (rate limits, throttles) would silently treat
    every visitor as the same client.

    CF-Connecting-IP is set by Cloudflare itself and can't be spoofed by the
    client, so it's authoritative when present (this app sits behind
    Cloudflare for Turnstile anyway). Falls back to the first hop in
    X-Forwarded-For, then REMOTE_ADDR for direct/local connections (e.g.
    local dev, or hitting the app without Cloudflare in front).
    """
    cf_ip = request.META.get("HTTP_CF_CONNECTING_IP")
    if cf_ip:
        return cf_ip
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")
