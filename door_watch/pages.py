"""What the pages show, built from the latest read, the database and any
Close in progress. Views and the tile share it."""
import logging
from datetime import timedelta

from bdh_sdk import ha, speakers

from . import clock, closer, doors, engine, navpath
from .models import COVER, FIRST_MIN, NIGHT_CHIME, REPEAT_MIN, Door, Opening, Prefs

log = logging.getLogger(__name__)

# Pill tones (fixed fills, rule 33) and their glyphs (always icon + word).
OK, WARN, SLATE = "ok", "warn", "slate"

KIND_LABEL = {"display": "Wall screen", "sonos": "Sonos", "alexa": "Alexa"}


# Close isn't approved on the hub (rule 60): admins get the fix and a link,
# guests a line that names no setting.
NOT_AVAILABLE_ADMIN = {
    "enabled": False, "tone": "warn", "label": "Not available",
    "sub": (f"Allow closing under \u201c{navpath.whole('What it can control')}\u201d in "
            f"{navpath.settings('Apps', 'Door Alerts')}."),
    "link": engine.HUB_MANAGE, "link_text": navpath.after("Go to Door Alerts"),
}
NOT_AVAILABLE_GUEST = {"enabled": False, "tone": "info", "label": "Not available",
                       "sub": "Use the button in the garage."}


# Choose doors when the list can't load (the saved choice is untouched).
CHOOSE_ERROR = ("Couldn\u2019t reach Home Assistant, so the door list can\u2019t load. "
                "Your chosen doors haven\u2019t changed.")


def not_available(admin):
    return dict(NOT_AVAILABLE_ADMIN if admin else NOT_AVAILABLE_GUEST)


def for_viewer(attempt, admin):
    """A Close answer as this viewer should read it."""
    if attempt and attempt.get("state") in ("not_available", closer.NOT_AVAILABLE):
        na = not_available(admin)
        return {**attempt, **{k: v for k, v in na.items() if k != "enabled"}}
    return attempt


def _since(dt, now):
    """'2:14 PM' today, else 'Dec 24'."""
    return clock.when(dt, now)


def _open_word(mins, known):
    """"Open" under a minute; "Open 25 min"; "Open 12+ min" when the app only
    found the door open (it may have been open longer)."""
    if mins < 1:
        return "Open"
    dur = clock.duration(mins)
    if not known:
        dur = dur[:-4] + "+ min" if dur.endswith(" min") else dur[:-2] + "+ h"
    return f"Open {dur}"


def _closed_since(d, st):
    """When the door last closed: the app's record, else HA's last_changed."""
    last = (Opening.objects.filter(entity_id=d.entity_id, closed_at__isnull=False)
            .order_by("-closed_at").values_list("closed_at", flat=True).first())
    if last is None:
        last = engine._parse((st or {}).get("last_changed"))
    return last


def _door_row(d, states, read_at, stale, approved, now, admin):
    st = states.get(d.entity_id)
    raw = doors.raw(st)
    c = doors.classify(d.kind, st) if not stale else doors.UNKNOWN
    op = engine.open_opening(d.entity_id)
    attempt = closer.current(d.entity_id, now)
    if attempt is not None and attempt.state == closer.CLOSED and c != doors.CLOSED and not stale \
            and raw in ("opening", "open", "closing"):
        # Reopened since: the fresh state wins over the old "✓ Closed".
        attempt = None
    row = {"entity_id": d.entity_id, "name": d.shown_as, "kind": d.kind, "state": c, "raw": raw,
           "alerting": bool(op and op.alerts_sent), "hold": None, "note": None,
           "attempt": for_viewer(attempt.as_dict(), admin) if attempt else None}
    if row["attempt"] is not None and attempt.done_at is not None:
        # Seconds since the result, by the hub's clock: a page loaded later
        # shows an old failure as the line under the hold, without the red.
        row["attempt"]["age_s"] = max(0, int((now - attempt.done_at).total_seconds()))
    known = op is None or op.opened_known
    if c == doors.UNKNOWN:
        seen_at = doors.cache.last_known.get(d.entity_id)
        seen = seen_at[1] if seen_at else read_at
        row["pill"] = {"tone": SLATE, "icon": "clock",
                       "word": _open_word(clock.minutes(op.opened_at, now), known) if op else "Unknown"}
        row["sub"] = f"last seen {_since(seen, now)}" if seen else "not seen yet"
    elif c == doors.OPEN:
        start = op.opened_at if op else now
        if d.kind == COVER and raw == "closing":
            row["pill"] = {"tone": SLATE, "icon": "down", "word": "Closing"}
        else:
            row["pill"] = {"tone": WARN, "icon": "warn", "word": _open_word(clock.minutes(start, now), known)}
        row["sub"] = f"since {_since(start, now)}" + ("" if known else " or earlier")
    else:
        last = _closed_since(d, st)
        row["pill"] = {"tone": OK, "icon": "check", "word": "Closed"}
        row["sub"] = f"since {_since(last, now)}" if last else ""
    if d.kind == COVER:
        row["hold"] = _hold(d, c, raw, approved, attempt, admin)
    return row


def _hold(d, c, raw, approved, attempt, admin):
    """The Close hold for a garage door: None (no button), or what it shows."""
    busy = attempt is not None and attempt.active
    if attempt is not None and attempt.state == closer.CLOSED:
        # "✓ Closed" with its time, never a greyed-out button.
        return {"enabled": False, "done": True, "tone": "ok"}
    if c == doors.CLOSED and not (attempt and not attempt.active):
        return None
    if c == doors.UNKNOWN and not attempt:
        return {"enabled": False, "tone": "info", "label": "Can't reach the garage door right now.", "sub": ""}
    if approved is None or d.entity_id not in approved:
        return not_available(admin)
    if raw == "closing" or busy:
        return {"enabled": False, "busy": busy, "tone": "ok"}
    if raw == "opening":
        return {"enabled": False, "tone": "info", "label": "Opening", "sub": "Wait until it has stopped."}
    return {"enabled": c == doors.OPEN and raw == "open", "tone": "ok"}

def _stale(read_at, now):
    return read_at is None or (now - read_at).total_seconds() > doors.STALE_S


def _lead(rows):
    n = sum(1 for r in rows if r["state"] == doors.OPEN)
    if not rows:
        return "No doors are chosen yet."
    if n == 0:
        if any(r["state"] == doors.UNKNOWN for r in rows):
            return "Can't check every door right now."
        return "All doors are closed."
    return "1 door is open." if n == 1 else f"{n} doors are open."


def _footer(prefs, door_list):
    if not door_list:
        return ""
    firsts = {d.first_min for d in door_list}
    repeats = {d.repeat_min for d in door_list}
    when = (f"after {firsts.pop()} min, then again every {repeats.pop()} min while it stays open"
            if len(firsts) == 1 and len(repeats) == 1
            else "after the time set for each door, then again while it stays open")
    text = f"A door left open gets a pop-up on the wall screens {when}."
    names = speaker_names(prefs.speakers)
    if names:
        text += f" It\u2019s also spoken on {_and(names)}, except at night."
    else:
        text += " Nothing is spoken: no speakers are picked."
    return text


def _and(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def page_state(admin=False, now=None):
    now = now or clock.now()
    states, read_at, _ = doors.fresh()
    stale = _stale(read_at, now)
    door_list = list(Door.objects.filter(enabled=True))
    approved = engine.approved_ids() if any(d.kind == COVER for d in door_list) else set()
    rows = [_door_row(d, states, read_at, stale, approved, now, admin) for d in door_list]
    out = {"doors": rows, "lead": _lead(rows), "stale": stale, "admin": admin,
           "now": now.isoformat(), "last_seen": clock.hm(read_at) if read_at else ""}
    if admin:
        out["footer"] = _footer(Prefs.get(), door_list)
        out["none_chosen"] = not Door.objects.exists()
    return out


def popup_state(admin=False, now=None):
    """The doors the pop-up is about: alerting now, or alerted and closed in
    the last few seconds (shown as "✓ Closed")."""
    now = now or clock.now()
    states, read_at, _ = doors.fresh(max_age=3)
    stale = _stale(read_at, now)
    enabled = {d.entity_id: d for d in Door.objects.filter(enabled=True)}
    approved = engine.approved_ids() if any(d.kind == COVER for d in enabled.values()) else set()
    recent = now - timedelta(seconds=engine.CLOSED_SHOW_S)
    ops = list(Opening.objects.filter(entity_id__in=list(enabled), alerts_sent__gt=0)
               .filter(closed_at__isnull=True) | Opening.objects.filter(
                   entity_id__in=list(enabled), alerts_sent__gt=0, closed_why="closed", closed_at__gte=recent))
    seen, rows = set(), []
    for op in sorted(ops, key=lambda o: o.opened_at):
        if op.entity_id in seen:
            continue
        seen.add(op.entity_id)
        d = enabled[op.entity_id]
        if op.closed_at is not None:
            rows.append({"entity_id": d.entity_id, "name": d.shown_as, "kind": d.kind, "state": doors.CLOSED,
                         "pill": {"tone": OK, "icon": "check", "word": "Closed"},
                         "sub": f"since {_since(op.closed_at, now)}", "hold": None, "closed": True,
                         "attempt": None})
            continue
        row = _door_row(d, states, read_at, stale, approved, now, admin)
        row["closed"] = False
        rows.append(row)
    return {"doors": rows, "empty": not rows, "stale": stale, "admin": admin, "now": now.isoformat()}


# --- settings ----------------------------------------------------------------

def speaker_choices():
    """The hub's speakers for "Announce on", wall screens first."""
    try:
        devs = speakers.devices() or []
    except Exception as exc:  # noqa: BLE001
        log.warning("listing speakers failed: %s", exc)
        return []
    out = []
    for d in devs:
        if not isinstance(d, dict) or not d.get("id"):
            continue
        kind = d.get("kind") or ""
        label = f"{d.get('name') or d['id']} ({KIND_LABEL.get(kind, kind.title() or 'Speaker')})"
        if d.get("online") is False:
            label += " - offline"
        out.append({"id": d["id"], "label": label, "screen": kind == "display", "online": d.get("online", True)})
    out.sort(key=lambda s: (not s["screen"], s["label"].lower()))
    return out


def speaker_names(ids):
    by_id = {s["id"]: s["label"].split(" - offline")[0] for s in speaker_choices()}
    return [by_id[i] for i in ids or () if i in by_id]


def settings_state(prefs, errors=None, posted=None):
    errors = errors or {}
    approved = engine.approved_ids(fresh=True)
    rows = []
    for d in Door.objects.all():
        p = f"d{d.pk}-"
        rows.append({
            "pk": d.pk, "p": p, "entity_id": d.entity_id, "kind": d.kind, "ha_name": d.ha_name,
            "room": d.room, "enabled": (posted.get(p + "on") == "1") if posted is not None else d.enabled,
            "shown_as": posted.get(p + "shown", "") if posted is not None else d.shown_as,
            "first": posted.get(p + "first", "") if posted is not None else d.first_min,
            "repeat": posted.get(p + "repeat", "") if posted is not None else d.repeat_min,
            "approved": None if approved is None else d.entity_id in approved,
            "err_shown": errors.get(p + "shown"), "err_first": errors.get(p + "first"),
            "err_repeat": errors.get(p + "repeat"),
        })
    choices = speaker_choices()
    picked = set(prefs.speakers or ())
    known = {c["id"] for c in choices}
    # A saved pick the hub no longer offers stays listed, so saving doesn't drop it silently.
    choices += [{"id": i, "label": f"{i} - not offered", "screen": False, "online": False}
                for i in prefs.speakers or () if i not in known]
    return {"doors": rows, "speakers": [{**c, "on": c["id"] in picked} for c in choices],
            "volume": posted.get("volume", prefs.volume) if posted is not None else prefs.volume,
            "night_sound": posted.get("night_sound", prefs.night_sound) if posted is not None else prefs.night_sound,
            "phones": (posted.get("phones") == "1") if posted is not None else prefs.phones,
            "errors": errors, "first_range": FIRST_MIN, "repeat_range": REPEAT_MIN,
            "chime": NIGHT_CHIME, "hub_manage": engine.HUB_MANAGE}


# --- choose doors -------------------------------------------------------------

COVER_CLASSES = frozenset({"garage", "door", "gate"})
SENSOR_CLASSES = frozenset({"door", "garage_door", "opening"})
# What each kind is, by HA domain and device class: a cover is an opener, a
# binary sensor a contact.
COVER_TEXT = {"garage": "Garage door opener", "gate": "Gate opener", "door": "Door opener"}
SENSOR_TEXT = {"door": "Door sensor", "garage_door": "Garage door sensor", "opening": "Opening sensor"}


def _state_word(kind, st):
    c = doors.classify(kind, st)
    return {doors.OPEN: "Open", doors.CLOSED: "Closed"}.get(c, "Unavailable")


def candidates():
    """Doors Home Assistant has that this app can watch, or None when HA can't be read.

    Covers with device class garage, door or gate, and door-like binary
    sensors. Each garage door carries its opener's obstruction and
    close-refused sensors (same HA device), when there are any."""
    try:
        states = ha.get_all_states() or []
    except Exception as exc:  # noqa: BLE001
        log.warning("listing doors failed: %s", exc)
        return None
    try:
        reg = ha.get_registry() or {}
    except Exception as exc:  # noqa: BLE001 - rooms are a nicety
        log.info("registry unavailable: %s", exc)
        reg = {}
    ents = {e.get("entity_id"): e for e in reg.get("entities") or () if isinstance(e, dict)}
    devs = {d.get("id"): d for d in reg.get("devices") or () if isinstance(d, dict)}
    areas = {a.get("area_id"): a.get("name") for a in reg.get("areas") or () if isinstance(a, dict)}
    by_device = {}
    for eid, e in ents.items():
        if e.get("device_id"):
            by_device.setdefault(e["device_id"], []).append(eid)

    def room(eid):
        e = ents.get(eid) or {}
        area = e.get("area_id") or (devs.get(e.get("device_id")) or {}).get("area_id")
        return areas.get(area) or ""

    def sibling(eid, word):
        e = ents.get(eid) or {}
        for other in by_device.get(e.get("device_id"), ()):
            if other.startswith("binary_sensor.") and word in other:
                return other
        return ""

    out = []
    for s in states:
        if not isinstance(s, dict):
            continue
        eid = s.get("entity_id") or ""
        attrs = s.get("attributes") or {}
        dc = attrs.get("device_class") or ""
        if eid.startswith("cover.") and dc in COVER_CLASSES:
            kind = COVER
        elif eid.startswith("binary_sensor.") and dc in SENSOR_CLASSES:
            kind = "contact"
        else:
            continue
        if (ents.get(eid) or {}).get("disabled_by"):
            continue
        item = {"entity_id": eid, "name": attrs.get("friendly_name") or eid, "room": room(eid),
                "kind": kind, "type": (COVER_TEXT if kind == COVER else SENSOR_TEXT).get(dc, "Door sensor"),
                "state": _state_word(kind, s)}
        if kind == COVER:
            item["obstruction"] = sibling(eid, "obstruction")
            item["refused"] = sibling(eid, "close_refused") or sibling(eid, "refused")
        out.append(item)
    out.sort(key=lambda c: (c["room"] == "", c["room"].lower(), c["name"].lower()))
    return out


def default_name(c):
    """A first "Shown as": the HA name without its sensor words."""
    name = (c or {}).get("name") or ""
    if (c or {}).get("kind") == COVER and (c or {}).get("type") == "Garage door opener":
        return "Garage door"
    for suffix in (" Contact", " Door Position Sensor", " Sensor"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    name = name.strip() or "Door"
    return name[0].upper() + name[1:].lower() if name.isupper() else name[0].upper() + name[1:]


def choose_state():
    chosen = list(Door.objects.values_list("entity_id", flat=True))
    found = candidates()
    if found is None:
        return {"error": CHOOSE_ERROR, "groups": [], "chosen": chosen}
    known = {c["entity_id"] for c in found}
    # A chosen door HA no longer lists stays visible so it can be removed.
    for d in Door.objects.exclude(entity_id__in=known):
        found.append({"entity_id": d.entity_id, "name": d.ha_name or d.entity_id, "room": d.room,
                      "kind": d.kind, "type": "Not in Home Assistant", "state": "Unavailable"})
    groups = {}
    for c in found:
        groups.setdefault(c["room"] or "No room", []).append({**c, "on": c["entity_id"] in chosen})
    order = sorted(groups, key=lambda r: (r == "No room", r.lower()))
    return {"groups": [{"room": r, "items": groups[r]} for r in order], "chosen": chosen, "error": None}


def tile_status():
    """(text, level) for the home tile."""
    now = clock.now()
    states, read_at, _ = doors.fresh(max_age=20)
    door_list = list(Door.objects.filter(enabled=True))
    if not door_list:
        return "No doors chosen", "info"
    if read_at is None or (now - read_at).total_seconds() > engine.UNREACHABLE_S:
        return "Can't check doors", "info"
    open_ = [d for d in door_list if doors.classify(d.kind, states.get(d.entity_id)) == doors.OPEN]
    if not open_:
        if any(doors.classify(d.kind, states.get(d.entity_id)) == doors.UNKNOWN for d in door_list):
            return "Can't check doors", "info"
        return "All closed", "on"
    if len(open_) == 1:
        return f"{open_[0].shown_as} open", "warn"
    return f"{len(open_)} doors open", "warn"
