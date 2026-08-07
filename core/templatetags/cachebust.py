# core/templatetags/cachebust.py
"""
{% cachebust_static 'css/theme.css' %} -- a drop-in replacement for
{% static %} that also fixes a real local-dev annoyance: editing
static/css/theme.css (or a JS file) and refreshing the browser keeps
showing the OLD version until a hard refresh.

Why this happens: in production, STATICFILES_STORAGE is WhiteNoise's
CompressedManifestStaticFilesStorage (see settings.py), which bakes a
content hash into every static URL -- any edit produces a brand-new URL,
so browsers can cache the old one forever with zero staleness risk, no
extra code needed there. In DEBUG, the plain StaticFilesStorage is used
instead (the manifest one requires collectstatic to have already run,
which never happens automatically in local dev -- see settings.py's own
comment on STATICFILES_STORAGE), so every edit is served from the SAME
url (/static/css/theme.css) with no explicit Cache-Control header at all.
Browsers still apply their own heuristic freshness (RFC 7234 4.2.2) to a
response with no explicit caching directive, decided once at first fetch
and not re-evaluated on later edits -- which is exactly what produces
"looks stale until I hard refresh." A real, well-known browser-caching
artifact of serving unversioned files, not a template or data bug.

The fix: in DEBUG only, append the static file's own mtime as a query
string (?v=<mtime>) -- editing the file changes its mtime, which changes
the URL, which the browser has never cached before. In production this
tag is a no-op passthrough to {% static %} -- the manifest storage's own
hashed filename already makes this unnecessary there.
"""
import os

from django import template
from django.conf import settings
from django.templatetags.static import static as static_tag

register = template.Library()


@register.simple_tag
def cachebust_static(path):
    url = static_tag(path)
    if not settings.DEBUG:
        return url
    # STATICFILES_DIRS[0] is where static/ actually lives in dev (see
    # settings.py) -- STATIC_ROOT/staticfiles only gets populated by
    # collectstatic, which DEBUG mode deliberately never requires.
    disk_path = settings.STATICFILES_DIRS[0] / path
    try:
        version = int(os.path.getmtime(disk_path))
    except OSError:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}v={version}"
