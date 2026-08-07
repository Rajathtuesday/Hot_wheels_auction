# listings/templatetags/listing_extras.py
"""
Custom template filters for listings templates. One filter so far:
time_with_ms, for the bid history table -- Django's built-in `date` filter
format characters go down to whole seconds ("s"), or all the way to
microseconds ("u", 6 digits) with nothing in between. Near-simultaneous
bids near a closing time can still be genuinely ambiguous at second
resolution; millisecond (3-digit) resolution is precise enough to tell
them apart without the extra noise of full microsecond precision.
"""
from django import template
from django.utils import timezone as dj_timezone

register = template.Library()


@register.filter
def time_with_ms(value):
    """Formats a datetime as e.g. "Aug 07, 10:05:23.456 AM" -- local
    timezone (Asia/Kolkata, see settings.TIME_ZONE), milliseconds always
    shown as exactly 3 digits."""
    if value is None:
        return ""
    local_value = dj_timezone.localtime(value)
    milliseconds = local_value.microsecond // 1000
    date_and_time = local_value.strftime("%b %d, %I:%M:%S")
    am_pm = local_value.strftime("%p")
    return f"{date_and_time}.{milliseconds:03d} {am_pm}"
