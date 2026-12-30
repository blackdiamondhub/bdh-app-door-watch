"""Times: stored in UTC, shown in the hub's time zone. Tests replace :func:`now`."""
import threading
import time
from datetime import datetime, timezone

_tz = {"at": 0.0, "tz": None}
_tz_lock = threading.Lock()
TZ_TTL = 300


def now():
    return datetime.now(timezone.utc)


def tz():
    """The hub's time zone, cached for a few minutes (a broker call)."""
    with _tz_lock:
        if _tz["tz"] is None or time.monotonic() - _tz["at"] > TZ_TTL:
            try:
                from bdh_sdk.location import tzinfo
                _tz["tz"] = tzinfo()
            except Exception:  # noqa: BLE001 - show UTC rather than fail a page
                _tz["tz"] = _tz["tz"] or timezone.utc
            _tz["at"] = time.monotonic()
        return _tz["tz"]


def reset_tz():
    with _tz_lock:
        _tz["tz"] = None


def local(dt):
    return dt.astimezone(tz()) if dt else None


def hm(dt):
    """'2:14 PM' in the hub's time zone."""
    if dt is None:
        return ""
    d = local(dt)
    return f"{d.hour % 12 or 12}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def when(dt, ref=None):
    """'2:14 PM' today (in the hub's time zone), 'Dec 24' on an earlier day."""
    if dt is None:
        return ""
    d, r = local(dt), local(ref or now())
    if d.date() == r.date():
        return hm(dt)
    return f"{MONTHS[d.month - 1]} {d.day}"


def span(start, end):
    """'2:14 to 2:52 PM', or '11:50 AM to 12:20 PM' across noon."""
    a, b = local(start), local(end)
    if (a.hour < 12) == (b.hour < 12) and a.date() == b.date():
        return f"{a.hour % 12 or 12}:{a.minute:02d} to {hm(end)}"
    return f"{hm(start)} to {hm(end)}"


def minutes(start, end):
    return max(0, int((end - start).total_seconds() // 60))


def duration(mins):
    """'25 min', '1 h 5 min', '3 h'."""
    if mins < 60:
        return f"{mins} min"
    h, m = divmod(mins, 60)
    return f"{h} h {m} min" if m else f"{h} h"
