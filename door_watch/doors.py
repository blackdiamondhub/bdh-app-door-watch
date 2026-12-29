"""Reading doors from Home Assistant.

Reads are scoped to the doors the admin chose (plus each garage door's own
obstruction and close-refused sensors). A failed read is never taken as
"closed", and nor is ``unavailable`` or ``unknown``.
"""
import logging
import threading
import time

from bdh_sdk import ha

from . import clock
from .models import CONTACT, COVER, Door

log = logging.getLogger(__name__)

OPEN = "open"
CLOSED = "closed"
UNKNOWN = "unknown"

COVER_OPEN = frozenset({"open", "opening", "closing"})
COVER_CLOSED = frozenset({"closed"})
CONTACT_OPEN = frozenset({"on"})
CONTACT_CLOSED = frozenset({"off"})

# A read older than this is stale (rule 18: clock glyph and "last seen").
STALE_S = 30


def raw(state):
    """The state string of an HA state dict, or "" when there's none."""
    return (state or {}).get("state") or ""


def classify(kind, state):
    """OPEN, CLOSED or UNKNOWN for one door's HA state dict."""
    s = raw(state)
    if kind == COVER:
        if s in COVER_OPEN:
            return OPEN
        if s in COVER_CLOSED:
            return CLOSED
    elif kind == CONTACT:
        if s in CONTACT_OPEN:
            return OPEN
        if s in CONTACT_CLOSED:
            return CLOSED
    return UNKNOWN


def is_on(state):
    return raw(state) == "on"


def watched_ids(doors):
    ids = []
    for d in doors:
        ids.append(d.entity_id)
        if d.kind == COVER:
            ids += [e for e in (d.obstruction_eid, d.refused_eid) if e]
    return list(dict.fromkeys(ids))


def read(ids):
    """Fresh states for ``ids`` ({eid: state dict}), or None when the read failed.

    ``get_entity_states`` answers ``{}`` on a failure, and behind the broker
    may raise; either way nothing is known. Entities HA doesn't have are
    missing from the dict (UNKNOWN for that door)."""
    if not ids:
        return {}
    try:
        got = ha.get_entity_states(ids)
    except Exception as exc:  # noqa: BLE001 - BrokerError, HAError, transport
        log.warning("reading doors failed: %s", exc)
        return None
    if not isinstance(got, dict) or not got:
        return None
    return got


class Cache:
    """The latest read, shared by the worker and the pages (so a page poll
    doesn't call HA on every screen every 2 s)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.states = {}
        self.read_at = None        # UTC datetime of the last good read
        self.mono = 0.0            # time.monotonic() of the last good read
        self.tried_mono = 0.0
        self.last_known = {}       # eid -> (classified, UTC datetime)

    def store(self, states, now):
        with self._lock:
            self.tried_mono = time.monotonic()
            if states is None:
                return
            self.states = dict(states)
            self.read_at = now
            self.mono = time.monotonic()
            for d in Door.objects.all():
                c = classify(d.kind, states.get(d.entity_id))
                if c != UNKNOWN:
                    self.last_known[d.entity_id] = (c, now)

    def snapshot(self):
        with self._lock:
            return dict(self.states), self.read_at, self.mono

    def age(self):
        with self._lock:
            return None if not self.mono else time.monotonic() - self.mono

    def clear(self):
        with self._lock:
            self.states, self.read_at, self.mono, self.tried_mono = {}, None, 0.0, 0.0
            self.last_known = {}


cache = Cache()


def fresh(max_age=10, min_gap=3):
    """The cached states, re-read when older than ``max_age`` seconds (at most
    every ``min_gap`` seconds, however many screens are polling)."""
    age = cache.age()
    if age is None or age > max_age:
        if not cache.tried_mono or time.monotonic() - cache.tried_mono >= min_gap:
            doors = list(Door.objects.filter(enabled=True))
            cache.store(read(watched_ids(doors)), clock.now())
    return cache.snapshot()
