"""Close a garage door from the pop-up or the app page.

One call per press, never resent by the app. The request is checked on every
POST (door chosen, on, a garage door, approved on the hub, freshly open) and
the door's attempt is reserved before HA is called, so a press on the wall
and one on a phone at the same moment make one call.
"""
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime

from bdh_sdk import ha
from bdh_sdk.rpc import BrokerError, PermissionDenied

from . import clock, doors

log = logging.getLogger(__name__)

PATH = "on_demand:close_door"

# Attempt states. ACTIVE ones hold the door's reservation.
CHECKING = "checking"
SENDING = "sending"
WAITING = "waiting"
ACTIVE = frozenset({CHECKING, SENDING, WAITING})
CLOSED = "closed"
OBSTRUCTED = "obstructed"
REVERSED = "reversed"
REFUSED = "refused"
NOT_MOVED = "not_moved"
NOT_SENT = "not_sent"
HA_REFUSED = "ha_refused"
NOT_AVAILABLE = "not_available"
NOT_CONFIRMED = "not_confirmed"
UNREACHABLE = "unreachable"

NO_MOVE_S = 30          # a sent close that hasn't moved the door by now failed
AMBIGUOUS_S = 60        # a call with no clear answer: watch this long
CLOSING_MAX_S = 60      # the ratgdo closes in ~18 s
STALE_S = 15            # no good read this long while waiting: can't confirm
KEEP_S = 60             # how long a result stays on screen (a failed Close: until
                        # the door closes or Close is held again)

MESSAGES = {
    CHECKING: ("ok", "Sending", ""),
    SENDING: ("ok", "Sending", ""),
    WAITING: ("ok", "Sent", "Waiting for the garage door"),
    CLOSED: ("ok", "Closed", ""),
    # Only when the opener's obstruction sensor said so.
    OBSTRUCTED: ("err", "Not closed", "Something is in the doorway. Clear it, then try again."),
    REVERSED: ("err", "Not closed", "The door stopped and went back up."),
    REFUSED: ("err", "Not closed", "The opener wouldn't close it. Use the button in the garage."),
    NOT_MOVED: ("err", "Not closed", "The door didn't move. Use the button in the garage."),
    NOT_SENT: ("err", "Not sent", "Couldn't reach the garage door. Try again."),
    HA_REFUSED: ("err", "Not sent", "Home Assistant turned it down. Try again, or use the button in the garage."),
    NOT_AVAILABLE: ("warn", "Not available", "Closing this door isn't allowed on the hub."),
    NOT_CONFIRMED: ("warn", "Not confirmed", "Check the garage door."),
    UNREACHABLE: ("info", "Can't reach the garage door right now.", ""),
}
# What the hold itself says for a failed Close, short enough for a phone. The
# full sentence (``sub``) goes on the line under the hold once it resets.
HOLD_SUB = {
    OBSTRUCTED: "Something is in the way.",
    REVERSED: "It went back up.",
    REFUSED: "Use the button in the garage.",
    NOT_MOVED: "Use the button in the garage.",
    NOT_SENT: "Try again.",
    HA_REFUSED: "Try again.",
}
# A call with no clear answer may or may not have reached the opener: it
# isn't "Sent".
WAITING_AMBIGUOUS = ("ok", "Waiting for the garage door", "")


@dataclass
class Attempt:
    eid: str
    started: datetime
    state: str = CHECKING
    ambiguous: bool = False
    saw_closing: bool = False
    saw_obstruction: bool = False
    saw_refused: bool = False
    last_read: datetime | None = None
    done_at: datetime | None = None
    calls: int = 0
    extra: dict = field(default_factory=dict)

    @property
    def active(self):
        return self.state in ACTIVE

    def as_dict(self):
        tone, label, sub = WAITING_AMBIGUOUS if self.state == WAITING and self.ambiguous else MESSAGES[self.state]
        return {"state": self.state, "tone": tone, "label": label, "sub": sub, "active": self.active,
                "hold_sub": HOLD_SUB.get(self.state, sub),
                "started": self.started.isoformat(),
                "done_at": self.done_at.isoformat() if self.done_at else None,
                # The result's time in the hub's time zone (not the browser's).
                "done_hm": clock.hm(self.done_at) if self.done_at else ""}


_lock = threading.Lock()
_attempts = {}
_loaded = False


def reset():
    global _loaded
    with _lock:
        _attempts.clear()
        _loaded = False


def _failed(state):
    return MESSAGES.get(state, ("",))[0] == "err"


def _load():
    """Failed Closes kept in /data, back in memory after a restart (lock held)."""
    global _loaded
    if _loaded:
        return
    from .models import CloseResult

    for r in CloseResult.objects.all():
        if r.entity_id not in _attempts and _failed(r.state):
            _attempts[r.entity_id] = Attempt(eid=r.entity_id, started=r.started, state=r.state, done_at=r.done_at)
    _loaded = True


def _forget(eid):
    """Drop the door's kept failure (lock held): it closed, or Close was held again."""
    from .models import CloseResult

    CloseResult.objects.filter(entity_id=eid).delete()


def current(eid, now=None):
    """The door's attempt to show, or None (results are kept :data:`KEEP_S`;
    a failed one until the door closes or Close is held again)."""
    now = now or clock.now()
    with _lock:
        _load()
        a = _attempts.get(eid)
        if a is None:
            return None
        if (not a.active and a.done_at and MESSAGES[a.state][0] != "err"
                and (now - a.done_at).total_seconds() > KEEP_S):
            del _attempts[eid]
            return None
        return a


def any_active():
    with _lock:
        return any(a.active for a in _attempts.values())


def _end(a, state, now):
    from .models import CloseResult

    a.state = state
    a.done_at = now
    if _failed(state):
        CloseResult.objects.update_or_create(entity_id=a.eid, defaults={
            "state": state, "started": a.started, "done_at": now})


class Refused(Exception):
    """Close refused before anything was sent. ``status`` is the HTTP status."""

    def __init__(self, code, status, label, sub=""):
        super().__init__(code)
        self.code, self.status, self.label, self.sub = code, status, label, sub

    def as_dict(self):
        return {"state": self.code, "tone": "warn" if self.status == 409 else "info",
                "label": self.label, "sub": self.sub, "active": False}


def request(eid, now=None):
    """Handle one Close press. Returns ``(attempt_dict, created)``; raises
    :class:`Refused` when nothing may be sent."""
    from .models import COVER, Door

    now = now or clock.now()
    door = Door.objects.filter(entity_id=eid).first()
    if door is None or not door.enabled or door.kind != COVER:
        raise Refused("not_watched", 409, "Not available", "Door Alerts isn't watching this door.")
    # Reserve first, so overlapping presses share one attempt.
    with _lock:
        _load()
        a = _attempts.get(eid)
        if a is not None and a.active:
            return a.as_dict(), False
        a = Attempt(eid=eid, started=now)
        _attempts[eid] = a
        # Held again: the last failure's line goes.
        _forget(eid)
    try:
        _check(eid)
    except Refused:
        with _lock:
            if _attempts.get(eid) is a:
                del _attempts[eid]
        raise
    with _lock:
        a.state = SENDING
        a.calls += 1
    try:
        ok, err = ha.call_service("cover", "close_cover", eid, path=PATH)
    except PermissionDenied as exc:
        log.info("close refused by the hub: %s", getattr(exc, "reason", exc))
        with _lock:
            _end(a, NOT_AVAILABLE, now)
        return a.as_dict(), True
    except BrokerError as exc:
        with _lock:
            if exc.maybe_sent:
                a.state, a.ambiguous = WAITING, True
            else:
                _end(a, NOT_SENT, now)
        return a.as_dict(), True
    except Exception as exc:  # noqa: BLE001 - unknown outcome: watch, don't resend
        log.warning("close call failed: %s", exc)
        with _lock:
            a.state, a.ambiguous = WAITING, True
        return a.as_dict(), True
    with _lock:
        if ok:
            a.state = WAITING
        elif _ha_status(err) is not None and 400 <= _ha_status(err) < 500:
            # A definite no from Home Assistant (a 4xx): nothing happened.
            log.info("close refused by HA: %s", err)
            _end(a, HA_REFUSED, now)
        else:
            # A 5xx, "Request failed: ..." and the like: it may still apply.
            # Keep the reservation and watch the door.
            a.state, a.ambiguous = WAITING, True
    return a.as_dict(), True


def _ha_status(err):
    """The HTTP status in the SDK's "HA returned 4xx: ..." error, else None."""
    m = re.match(r"HA returned (\d{3})", str(err or ""))
    return int(m.group(1)) if m else None


def _check(eid):
    from . import engine

    ids = engine.approved_ids(fresh=True)
    if ids is None or eid not in ids:
        raise Refused("not_available", 409, "Not available", "Closing this door isn't allowed on the hub.")
    try:
        st = ha.get_entity_state(eid)
    except Exception:  # noqa: BLE001
        st = None
    s = doors.raw(st)
    if not s or s in ("unavailable", "unknown"):
        raise Refused("unreachable", 503, "Can't reach the garage door right now.")
    if s == "closed":
        raise Refused("already_closed", 409, "Closed", "The garage door is already closed.")
    if s == "closing":
        raise Refused("already_closing", 409, "Closing", "The garage door is already closing.")
    if s == "opening":
        raise Refused("opening", 409, "Opening", "Wait until it has stopped.")
    if s != "open":
        raise Refused("not_open", 409, "Not now", "Wait until the garage door has stopped.")


def watch(states, now):
    """Move each waiting attempt on from a fresh read (None: the read failed)."""
    from .models import Door

    with _lock:
        _load()
        if states is not None:
            # A "✓ Closed" result is about that close only: once a fresh read
            # shows the door moving or open again, it goes, so the page shows
            # the door as it is (Close comes back once it is fully open).
            for eid, a in list(_attempts.items()):
                raw = doors.raw(states.get(eid))
                if a.state == CLOSED and raw in ("opening", "open", "closing"):
                    del _attempts[eid]
                elif not a.active and a.state != CLOSED and raw == "closed":
                    # A failed Close's line goes once the door is closed;
                    # nothing else clears it (a reversal, a reload, a restart).
                    del _attempts[eid]
                    _forget(eid)
        waiting = [a for a in _attempts.values() if a.state == WAITING]
    if not waiting:
        return
    sensors = {d.entity_id: d for d in Door.objects.filter(entity_id__in=[a.eid for a in waiting])}
    for a in waiting:
        with _lock:
            _step(a, states, sensors.get(a.eid), now)


def _step(a, states, door, now):
    age = (now - a.started).total_seconds()
    st = doors.raw((states or {}).get(a.eid)) if states is not None else ""
    if not st or st in ("unavailable", "unknown"):
        since = (now - (a.last_read or a.started)).total_seconds()
        if since > STALE_S:
            _end(a, NOT_CONFIRMED, now)
        return
    a.last_read = now
    if door is not None:
        if door.obstruction_eid and doors.is_on(states.get(door.obstruction_eid)):
            a.saw_obstruction = True
        if door.refused_eid and doors.is_on(states.get(door.refused_eid)):
            a.saw_refused = True
    if st == "closed":
        # Polls can miss the ~18 s move: a fresh closed is enough.
        _end(a, CLOSED, now)
    elif st == "closing":
        a.saw_closing = True
        if age > CLOSING_MAX_S:
            _end(a, NOT_CONFIRMED, now)
    elif a.saw_closing:
        # Back to open or opening after it started down: it reversed. Say
        # why only when the opener's own sensor said so.
        _end(a, REFUSED if a.saw_refused else OBSTRUCTED if a.saw_obstruction else REVERSED, now)
    elif a.saw_refused:
        _end(a, REFUSED, now)
    elif age > (AMBIGUOUS_S if a.ambiguous else NO_MOVE_S):
        if a.ambiguous:
            _end(a, NOT_CONFIRMED, now)
        else:
            _end(a, OBSTRUCTED if a.saw_obstruction else NOT_MOVED, now)
