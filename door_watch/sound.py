"""What the speakers do at an alert: one sentence by day, a soft chime on the
wall screens at night, nothing on Sonos at night."""
import logging
from importlib import resources

from bdh_sdk import quiet_hours, speakers

from .models import NIGHT_NONE

log = logging.getLogger(__name__)

DISPLAY = "display"
NIGHT_VOLUME = 30            # the hub plays a screen at min(this, its Pop-up sound volume)
DAY_CHIME = "ding-dong"
NIGHT_CHIME = "soft-bell"

_wav = {}


def is_night():
    """True in the hub's quiet hours, and when they can't be read."""
    try:
        return bool(quiet_hours.now()["quiet"])
    except Exception as exc:  # noqa: BLE001 - Unavailable, or anything odd: treat as night
        log.info("quiet hours unknown (%s): treating it as night", exc)
        return True


def chime_wav():
    if "soft" not in _wav:
        _wav["soft"] = resources.files("bdh_sdk").joinpath("chimes", f"{NIGHT_CHIME}.wav").read_bytes()
    return _wav["soft"]


def wall_screens():
    """Every wall screen offered to this app, re-read each time. Never the
    daytime picks and never Sonos. [] when the list can't be read."""
    return list(wall_screen_names())


def wall_screen_names():
    """``{id: name}`` for :func:`wall_screens`."""
    try:
        devs = speakers.devices()
    except Exception as exc:  # noqa: BLE001
        log.warning("listing speakers failed: %s", exc)
        return {}
    return {d["id"]: str(d.get("name") or d["id"]) for d in devs or ()
            if isinstance(d, dict) and d.get("kind") == DISPLAY and d.get("id")}


def night_chime(prefs):
    """The soft chime on every wall screen. Returns ``{"screens": n, "result": ...}``."""
    if prefs.night_sound == NIGHT_NONE:
        return {"screens": 0, "result": "off"}
    names = wall_screen_names()
    ids = list(names)
    if not ids:
        return {"screens": 0, "result": "no_screens"}
    try:
        res = speakers.play(chime_wav(), ids, NIGHT_VOLUME, night=True, detail=True)
    except Exception as exc:  # noqa: BLE001 - never retried
        log.warning("night chime failed: %s", exc)
        return {"screens": len(ids), "result": "failed", "names": names}
    return {"screens": len(ids), "result": res, "names": names}


def announce(sentence, prefs):
    """One sentence on the speakers the admin picked (by day)."""
    ids = [s for s in prefs.speakers or () if isinstance(s, str) and s]
    if not ids:
        return "none_picked"
    try:
        return speakers.announce(sentence, ids, prefs.volume, chime=DAY_CHIME, respect_quiet_hours=True)
    except Exception as exc:  # noqa: BLE001 - never retried
        log.warning("announcement failed: %s", exc)
        return "failed"


def _the(name):
    name = (name or "").strip()
    if not name:
        return "the door"
    return "the " + name[0].lower() + name[1:]


NUMBERS = {3: "Three", 4: "Four", 5: "Five", 6: "Six", 7: "Seven", 8: "Eight", 9: "Nine"}


def sentence(names, first):
    """One sentence, no numerals (rule 77)."""
    if len(names) == 1:
        s = _the(names[0])
        return f"{s[0].upper()}{s[1:]} has been left open." if first else f"{s[0].upper()}{s[1:]} is still open."
    if len(names) == 2:
        s = f"{_the(names[0])} and {_the(names[1])}"
        return f"{s[0].upper()}{s[1:]} are open."
    return f"{NUMBERS.get(len(names), 'Several')} doors are open."
