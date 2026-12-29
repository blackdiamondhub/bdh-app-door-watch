"""The alert loop: openings, deadlines, the one pop-up, sound and phones.

Everything that must survive a restart is in the database before anything is
sent, so a crash or restart at any point can miss a push but never repeats
one early or bursts several (an overdue deadline sends one alert).

The tick only reads and decides. Sound, phone pushes and the pop-up's
dismissal go to delivery lanes (delivery.py), so a slow speaker never
holds up the read that watches a Close, a phone push or the dismissal; their outcomes come back to
:func:`collect` at the start of the next tick.
"""
import logging
import threading
import time
from datetime import datetime, timedelta

from bdh_sdk import alerts, ha, notify, rpc
from django.db import transaction
from django.db.models import Max

from . import clock, closer, doors, sound
from .delivery import CONTROL, PHONE, SOUND, SOUND_MAX_AGE_S, delivery
from .models import (
    COVER, PHONE_ACCEPTED, PHONE_ATTEMPTING, PHONE_NONE, PHONE_OFF, PHONE_SKIPPED, PHONE_UNKNOWN, Door, Opening,
    Prefs,
)

log = logging.getLogger(__name__)

APP = "door_watch"
ALERT_KEY = "doors"
POPUP_URL = "/door_watch/popup/"
PHONE_CLICK = "/"  # a path within the app: the app page, with the same hold
# The hub's Manage page for this app ("What it can control").
HUB_MANAGE = "/settings/apps/door_watch/manage/"
ALERT_TTL = 600
# A tick that last saw the door open longer ago than this was interrupted
# (the worker ticks every few seconds).
TICK_GAP_S = 20
# When HA's state carries no last_changed, a gap this long asks history.
HISTORY_GAP_S = 60
# The pop-up shows "✓ Closed" this long before the app dismisses it.
CLOSED_SHOW_S = 5
UNREACHABLE_S = 60
# A dismissal the hub didn't take is tried again after this long.
DISMISS_RETRY_S = 15

_tick_lock = threading.Lock()
# What the last tick saw for each door (OPEN/CLOSED/UNKNOWN), kept by the
# tick alone: page polls also refresh the read cache, and mustn't hide a
# closed -> open.
_seen = {}
# The dismissal in flight, in memory only: a restart sends it again.
_dismiss = {"pending": False, "after": None}
# Openings that ended in this process. A queued "left open" push checks it
# just before sending (the phone lane touches no database). A restart drops
# the queue too, so memory is enough.
_ended = set()
_ended_lock = threading.Lock()


def _has_ended(pk):
    with _ended_lock:
        return pk in _ended


# --- openings ---------------------------------------------------------------

def open_opening(eid):
    return Opening.objects.filter(entity_id=eid, closed_at__isnull=True).order_by("-opened_at").first()


def _new_opening(door, now, known):
    first = now + timedelta(minutes=door.first_min)
    return Opening.objects.create(entity_id=door.entity_id, opened_at=now, opened_known=known,
                                  first_due=first, next_due=first, last_seen_open=now)


def finish(op, when, why, prefs=None):
    """End ``op``. Only a real close ("closed") may send the all-clear, and
    only after the hub accepted the open push; it is sent at most once."""
    n = Opening.objects.filter(pk=op.pk, closed_at__isnull=True).update(closed_at=when, closed_why=why)
    if not n:
        return
    with _ended_lock:
        _ended.add(op.pk)
    op.refresh_from_db()
    _maybe_clear(op, prefs or Prefs.get())


def _maybe_clear(op, prefs):
    """The all-clear for a closed opening, once the hub is known to have
    accepted its "left open" push (that can come after the close: see
    :func:`_collect`)."""
    if (op.closed_at is None or op.closed_why != "closed" or op.phone_state != PHONE_ACCEPTED
            or op.clear_sent or not prefs.phones):
        return
    # Claimed before it's sent: never twice, and never retried.
    if not Opening.objects.filter(pk=op.pk, clear_sent=False).update(clear_sent=True):
        return
    door = Door.objects.filter(entity_id=op.entity_id).first()
    name = door.shown_as if door else op.entity_id
    delivery.submit(PHONE, "clear", _send_clear, f"{name} closed",
                    f"It was open from {clock.span(op.opened_at, op.closed_at)}.",
                    f"clear:{op.pk.hex}")


def _send_clear(title, body, key, waited=0):
    try:
        notify.phone(title, body, key=key, priority="low", click=PHONE_CLICK)
    except Exception as exc:  # noqa: BLE001 - phone() shouldn't raise; never retried
        log.warning("all-clear push failed: %s", exc)


def close_unwatched(now):
    """Openings of doors that are off or no longer chosen end silently."""
    enabled = set(Door.objects.filter(enabled=True).values_list("entity_id", flat=True))
    for op in Opening.objects.filter(closed_at__isnull=True).exclude(entity_id__in=enabled):
        why = "disabled" if Door.objects.filter(entity_id=op.entity_id).exists() else "removed"
        finish(op, now, why)


def _parse(iso):
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else None


def _closed_between(eid, start, end):
    """When HA's history shows the door closed between ``start`` and ``end``,
    that time; None when it didn't or history can't be read."""
    door = Door.objects.filter(entity_id=eid).first()
    if door is None:
        return None
    try:
        hist = ha.get_history([eid], start, end) or {}
    except Exception as exc:  # noqa: BLE001
        log.warning("history for %s failed: %s", eid, exc)
        return None
    for iso, state in hist.get(eid) or ():
        if doors.classify(door.kind, {"state": state}) == doors.CLOSED:
            t = _parse(iso)
            if t is not None and start <= t <= end:
                return t
    return None


def alerting_openings():
    """Openings the pop-up is about: alerted at least once, not closed, door on."""
    enabled = Door.objects.filter(enabled=True).values_list("entity_id", flat=True)
    return list(Opening.objects.filter(closed_at__isnull=True, alerts_sent__gt=0, entity_id__in=list(enabled))
                .order_by("opened_at"))


# --- the tick -----------------------------------------------------------------

def tick(now=None):
    """One pass. Returns a small dict of what happened (for tests and logs)."""
    with _tick_lock:
        now = now or clock.now()
        _collect(now)
        return _tick(now)


def collect(now=None):
    """Apply what the delivery thread has finished (tests call this after
    ``delivery.drain()``; the tick calls it first)."""
    with _tick_lock:
        return _collect(now or clock.now())


def _collect(now):
    got = delivery.results()
    prefs = None
    for name, value in got:
        if name == "phones":
            for pk, outcome in value.items():
                state = {"accepted": PHONE_ACCEPTED, "skipped": PHONE_SKIPPED}.get(outcome, PHONE_UNKNOWN)
                if not Opening.objects.filter(pk=pk, phone_state=PHONE_ATTEMPTING).update(phone_state=state):
                    continue
                if state == PHONE_ACCEPTED:
                    # In flight when the door closed: the close already
                    # happened, so the all-clear follows now (never the
                    # open push again).
                    op = Opening.objects.filter(pk=pk).first()
                    if op is not None and op.closed_at is not None:
                        prefs = prefs or Prefs.get()
                        _maybe_clear(op, prefs)
        elif name == "dismiss":
            _dismiss["pending"] = False
            if value["ok"]:
                q = Prefs.objects.filter(pk=1, alert_active=True)
                # Only the pop-up this dismissal was for: a newer push stays.
                q = q.filter(alert_pushed_at=value["stamp"]) if value["stamp"] else q.filter(
                    alert_pushed_at__isnull=True)
                q.update(alert_active=False)
            else:
                _dismiss["after"] = now + timedelta(seconds=DISMISS_RETRY_S)
    return got


def _tick(now):
    prefs = Prefs.get()
    close_unwatched(now)
    door_list = list(Door.objects.filter(enabled=True))
    states = doors.read(doors.watched_ids(door_list))
    doors.cache.store(states, now)
    closer.watch(states, now)
    out = {"read": states is not None, "due": [], "pushed": False, "dismissed": False}
    if states is None:
        # Nothing is known: no alert, no deadline moves, nothing is closed.
        for d in door_list:
            _seen[d.entity_id] = doors.UNKNOWN
        _maybe_dismiss(prefs, now, out)
        return out

    current = {}
    for d in door_list:
        state = states.get(d.entity_id)
        c = doors.classify(d.kind, state)
        current[d.entity_id] = c
        prev = _seen.get(d.entity_id)
        _seen[d.entity_id] = c
        if c == doors.UNKNOWN:
            continue
        op = open_opening(d.entity_id)
        changed = _parse((state or {}).get("last_changed"))
        if c == doors.CLOSED:
            if op is not None:
                # After a gap, HA's last_changed is when it closed.
                when = changed if changed and op.last_seen_open < changed <= now else now
                finish(op, when, "closed", prefs)
            continue
        # Open (for a garage door: open, opening or closing).
        if op is None:
            # Seen closed by this process just before: a real opening now.
            # Otherwise (first read after a start, a door just chosen or
            # turned on) it has been open since at least now.
            _new_opening(d, now, known=(prev == doors.CLOSED))
            continue
        gap = (now - op.last_seen_open).total_seconds()
        interrupted = prev != doors.OPEN or gap > TICK_GAP_S
        # A newer last_changed after an interruption means something
        # happened while the app wasn't looking (or HA restarted): history
        # says whether that was a close. Without last_changed, a long gap.
        if interrupted and ((changed > op.last_seen_open) if changed else gap > HISTORY_GAP_S):
            closed_at = _closed_between(d.entity_id, op.last_seen_open, now)
            if closed_at is not None:
                # It closed and opened again: the old opening ends quietly
                # (no "closed" push for a door that is open now).
                finish(op, closed_at, "closed_while_away", prefs)
                _new_opening(d, now, known=False)
                continue
        Opening.objects.filter(pk=op.pk).update(last_seen_open=now)

    # A door on its way down isn't alerted (it stays open until HA says closed);
    # its deadline holds, so a reversal alerts on the next tick.
    due = [op for op in Opening.objects.filter(closed_at__isnull=True, next_due__lte=now)
           if current.get(op.entity_id) == doors.OPEN
           and doors.raw(states.get(op.entity_id)) != "closing"]
    if due:
        _alert(due, prefs, now, out)
    _maybe_dismiss(prefs, now, out)
    return out


def _alert(due, prefs, now, out):
    by_eid = {d.entity_id: d for d in Door.objects.filter(entity_id__in=[o.entity_id for o in due])}
    firsts = []
    # 1. Persist first: a crash after this can miss the alert, never repeat it.
    with transaction.atomic():
        for op in due:
            door = by_eid[op.entity_id]
            op.alerts_sent += 1
            op.last_alert_at = now
            if op.first_alert_at is None:
                op.first_alert_at = now
                firsts.append(op)
            op.next_due = now + timedelta(minutes=door.repeat_min)
            op.save(update_fields=["alerts_sent", "last_alert_at", "first_alert_at", "next_due"])
        Prefs.objects.filter(pk=prefs.pk).update(alert_active=True, alert_pushed_at=now)
        prefs.alert_active, prefs.alert_pushed_at = True, now
        # Phones: the first alert of each opening, decided once. The claim is
        # made before sending: a crash mid-send leaves ATTEMPTING, which
        # never sends again (the hub's own dedupe is in memory only).
        phones = []
        for op in firsts:
            if not prefs.phones:
                Opening.objects.filter(pk=op.pk, phone_state=PHONE_NONE).update(phone_state=PHONE_OFF)
            elif Opening.objects.filter(pk=op.pk, phone_state=PHONE_NONE).update(phone_state=PHONE_ATTEMPTING):
                door = by_eid[op.entity_id]
                phones.append((op.pk, f"{door.shown_as} left open", f"Open {since_text(op)}.", f"open:{op.pk.hex}"))
    out["due"] = [op.entity_id for op in due]

    showing = alerting_openings()
    named = [(op, Door.objects.filter(entity_id=op.entity_id).first()) for op in showing]
    named = [(op, d) for op, d in named if d is not None]
    # 2. One pop-up for the whole app, with every door now alerting.
    try:
        alerts.push(build_alert(named))
        out["pushed"] = True
    except Exception as exc:  # noqa: BLE001
        log.warning("pop-up failed: %s", exc)
    # 3. One sound for the batch: only the doors that fell due now are spoken.
    first = len(due) == 1 and due[0].alerts_sent == 1
    said = sound.sentence([by_eid[op.entity_id].shown_as for op in due], first)
    out["sentence"] = said
    delivery.submit(SOUND, "sound", _deliver_sound, prefs, said)
    if phones and not delivery.submit(PHONE, "phones", _deliver_phones, phones):
        # Dropped: the phone outcome is unknown and is never retried.
        Opening.objects.filter(pk__in=[p[0] for p in phones], phone_state=PHONE_ATTEMPTING).update(
            phone_state=PHONE_UNKNOWN)


def _deliver_sound(prefs, said, waited=0):
    """Sound lane. No database here."""
    night = sound.is_night()
    res = {"night": night, "sound": "stale"}
    if waited <= SOUND_MAX_AGE_S:
        res["sound"] = sound.night_chime(prefs) if night else sound.announce(said, prefs)
    return res


def _deliver_phones(phones, waited=0):
    """Phone lane: each opening's "left open" push, unless that opening has
    ended since it was queued. No database here."""
    night = None
    res = {}
    for pk, title, body, key in phones:
        if _has_ended(pk):
            res[pk] = "skipped"
            continue
        if night is None:
            night = sound.is_night()
        try:
            ok = notify.phone(title, body, key=key, priority="low" if night else "default", click=PHONE_CLICK)
        except Exception as exc:  # noqa: BLE001
            log.warning("phone push failed: %s", exc)
            ok = False
        res[pk] = "accepted" if ok is True else "unknown"
    return res


def since_text(op):
    """"since 12:00 PM", or "since 12:00 PM or earlier" when the app only
    found the door open (it started after the door opened)."""
    s = f"since {clock.when(op.opened_at)}"
    return s if op.opened_known else f"{s} or earlier"


def build_alert(named):
    """The app's one pop-up (key "doors") for the doors now alerting."""
    if len(named) == 1:
        op, door = named[0]
        title = f"{door.shown_as} left open"
        body = f"Open {since_text(op)}"
    else:
        title = f"{len(named)} doors left open"
        body = ", ".join(d.shown_as for _, d in named)
    return alerts.Alert(app=APP, key=ALERT_KEY, title=title[:120], embed_url=POPUP_URL, body=body[:200],
                        ttl=ALERT_TTL, wake=True, sound=alerts.SILENT)


def _maybe_dismiss(prefs, now, out):
    """Close the pop-up (shown or queued) once no door is alerting. The flag
    stays set until the hub takes the dismissal, or the pop-up has expired."""
    if not prefs.alert_active or alerting_openings():
        return
    # A real close shows "✓ Closed" for a moment first; a door turned off doesn't.
    last = (Opening.objects.filter(alerts_sent__gt=0, closed_at__isnull=False, closed_why="closed")
            .aggregate(m=Max("closed_at"))["m"])
    if last is not None and (now - last).total_seconds() < CLOSED_SHOW_S:
        return
    stamp = prefs.alert_pushed_at
    if stamp is not None and (now - stamp).total_seconds() > ALERT_TTL:
        # Gone on its own: nothing to dismiss.
        Prefs.objects.filter(pk=prefs.pk, alert_pushed_at=stamp).update(alert_active=False)
        prefs.alert_active = False
        return
    if _dismiss["pending"] or (_dismiss["after"] is not None and now < _dismiss["after"]):
        return
    if delivery.submit(CONTROL, "dismiss", _send_dismiss, stamp):
        _dismiss.update(pending=True, after=None)
        out["dismissed"] = True


def _send_dismiss(stamp, waited=0):
    try:
        rpc.client().call("alerts.dismiss", {"app": APP, "key": ALERT_KEY}, timeout=10)
        ok = True
    except Exception as exc:  # noqa: BLE001 - kept pending, tried again
        log.warning("dismiss failed: %s", exc)
        ok = False
    return {"ok": ok, "stamp": stamp}


# --- approvals (the hub's "What it can control" pick) --------------------------

_approved = {"at": 0.0, "ids": None, "ok": False}
_approved_lock = threading.Lock()
APPROVAL_TTL = 20


def approved_ids(fresh=False):
    """Entity ids the admin let this app close, or None when the hub can't say.
    Cached briefly for pages; Close always asks afresh."""
    with _approved_lock:
        if not fresh and _approved["ok"] and time.monotonic() - _approved["at"] < APPROVAL_TTL:
            return _approved["ids"]
    try:
        recs = ha.allowed_targets("cover", "close_cover")
    except Exception as exc:  # noqa: BLE001
        log.warning("reading the close approval failed: %s", exc)
        with _approved_lock:
            _approved.update(ok=False)
        return None
    ids = None if recs is None else {r.get("entity_id") for r in recs if isinstance(r, dict)}
    with _approved_lock:
        _approved.update(at=time.monotonic(), ids=ids, ok=True)
    return ids


def reset_caches():
    """What a process restart loses (tests): memory, queued deliveries."""
    with _approved_lock:
        _approved.update(at=0.0, ids=None, ok=False)
    _seen.clear()
    _dismiss.update(pending=False, after=None)
    with _ended_lock:
        _ended.clear()
    delivery.reset()
    doors.cache.clear()
    closer.reset()


def is_cover(door):
    return door is not None and door.kind == COVER
