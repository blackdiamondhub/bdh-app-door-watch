import json
import logging
from functools import wraps

from bdh_sdk.auth import is_admin
from django.db import transaction
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import closer, engine, pages, sound
from .models import (
    CONTACT, COVER, DEFAULT_FIRST, DEFAULT_REPEAT, FIRST_MIN, NIGHT_CHIME, NIGHT_NONE, REPEAT_MIN, Door, Prefs,
)

log = logging.getLogger(__name__)

HUB_MANAGE = engine.HUB_MANAGE
MAX_DOORS = 12


def staff(request):
    """A signed-in admin in admin mode (the hub's signed identity in a container)."""
    return is_admin(request) and getattr(request, "bdh_mode", "admin") == "admin"


def staff_only(view):
    """Admin pages and their writes check the identity on every request:
    hiding a link isn't the protection."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not staff(request):
            if request.path.endswith(".json") or request.method == "POST":
                return JsonResponse({"error": "Admins only."}, status=403)
            return HttpResponseForbidden("Admins only.")
        return view(request, *args, **kwargs)
    return wrapped


# --- everyone (guests included) -----------------------------------------------

@require_GET
def index(request):
    return render(request, "door_watch/index.html", {
        "data": pages.page_state(admin=staff(request)),
        "admin": staff(request),
    })


@require_GET
def state(request):
    return JsonResponse(pages.page_state(admin=staff(request)))


_SDK_STATIC = {}


def sdk_static():
    """Where the SDK's shared assets (hold.js) are: ``bdh/`` in the app's
    container, ``sdk/bdh/`` when the hub serves them (hub-mode tests)."""
    if "p" not in _SDK_STATIC:
        from django.contrib.staticfiles import finders
        _SDK_STATIC["p"] = "sdk/bdh/" if finders.find("sdk/bdh/hold.js") else "bdh/"
    return _SDK_STATIC["p"]


@require_GET
def popup(request):
    p = sdk_static()
    return render(request, "door_watch/popup.html", {"data": pages.popup_state(admin=staff(request)),
                                                     "hold_js": p + "hold.js", "hold_css": p + "hold.css"})


@require_GET
def popup_state(request):
    return JsonResponse(pages.popup_state(admin=staff(request)))


@require_POST
def close(request):
    """Close a garage door. Anyone at a screen the app is shared with may;
    the hub's approval, the door being watched and on, and a fresh "open"
    are checked on every press. CSRF applies (no exemption)."""
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid JSON."}, status=400)
    eid = data.get("entity_id") if isinstance(data, dict) else None
    if not isinstance(eid, str) or not eid.startswith("cover.") or len(eid) > 255:
        return JsonResponse({"error": "entity_id must be a garage door."}, status=400)
    try:
        attempt, created = closer.request(eid)
    except closer.Refused as exc:
        return JsonResponse({"attempt": pages.for_viewer(exc.as_dict(), staff(request))}, status=exc.status)
    log.info("close %s by %s: %s", eid, "admin" if staff(request) else "guest", attempt["state"])
    return JsonResponse({"attempt": pages.for_viewer(attempt, staff(request)), "created": created})


# --- admins only ----------------------------------------------------------------

def _int(value, lo, hi, default):
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default, False
    return (n, True) if lo <= n <= hi else (default, False)


@staff_only
@require_http_methods(["GET", "POST"])
def settings_page(request):
    prefs = Prefs.get()
    errors = {}
    if request.method == "POST":
        doors = list(Door.objects.all())
        updates = []
        for d in doors:
            p = f"d{d.pk}-"
            shown = (request.POST.get(p + "shown") or "").strip()[:60]
            first, ok1 = _int(request.POST.get(p + "first"), *FIRST_MIN, d.first_min)
            repeat, ok2 = _int(request.POST.get(p + "repeat"), *REPEAT_MIN, d.repeat_min)
            if not shown:
                errors[p + "shown"] = "Give the door a name."
            if not ok1:
                errors[p + "first"] = f"{FIRST_MIN[0]}–{FIRST_MIN[1]} min."
            if not ok2:
                errors[p + "repeat"] = f"{REPEAT_MIN[0]}–{REPEAT_MIN[1]} min."
            updates.append((d, shown or d.shown_as, first, repeat, request.POST.get(p + "on") == "1"))
        offered = {s["id"] for s in pages.speaker_choices()}
        picked = [s for s in request.POST.getlist("speakers") if s in offered or s in (prefs.speakers or [])]
        volume, okv = _int(request.POST.get("volume"), 0, 100, prefs.volume)
        night = request.POST.get("night_sound")
        if night not in (NIGHT_CHIME, NIGHT_NONE):
            errors["night_sound"] = "Pick one."
        if not okv:
            errors["volume"] = "0–100."
        if not errors:
            with transaction.atomic():
                for d, shown, first, repeat, on in updates:
                    d.shown_as, d.first_min, d.repeat_min, d.enabled = shown, first, repeat, on
                    d.save()
                    _retime(d)
                Prefs.objects.filter(pk=prefs.pk).update(
                    speakers=picked, volume=volume, night_sound=night, phones=request.POST.get("phones") == "1")
            engine.close_unwatched(engine.clock.now())
            return redirect(reverse("door_watch_settings") + "?saved=1")
    return render(request, "door_watch/settings.html", {
        "page": pages.settings_state(prefs, errors=errors, posted=request.POST if errors else None),
        "saved": request.GET.get("saved") == "1",
        "hub_manage": HUB_MANAGE,
    })


def _retime(door):
    """A changed first-alert time moves a not-yet-alerted opening's deadline;
    a changed repeat applies from the next alert."""
    from datetime import timedelta

    from .models import Opening
    for op in Opening.objects.filter(entity_id=door.entity_id, closed_at__isnull=True, alerts_sent=0):
        due = op.opened_at + timedelta(minutes=door.first_min)
        Opening.objects.filter(pk=op.pk).update(first_due=due, next_due=due)


@staff_only
@require_http_methods(["GET", "POST"])
def choose(request):
    if request.method == "POST":
        # Only a page that loaded the doors may save: a page showing the
        # "couldn't read Home Assistant" state has no list to save, and a
        # missing list must never read as "remove every door".
        raw = request.POST.get("chosen")
        if request.POST.get("loaded") != "1" or raw is None:
            return render(request, "door_watch/choose.html", {
                "page": pages.choose_state(), "error": "Nothing was changed. Load the list, then save."},
                status=400)
        try:
            wanted = json.loads(raw)
        except ValueError:
            wanted = None
        if not isinstance(wanted, list) or not all(isinstance(e, str) for e in wanted) or len(wanted) > MAX_DOORS:
            return render(request, "door_watch/choose.html", {
                "page": pages.choose_state(), "error": f"Choose up to {MAX_DOORS} doors."}, status=400)
        cands = pages.candidates()
        if cands is None:
            return render(request, "door_watch/choose.html", {
                "page": pages.choose_state(), "error": "Couldn't read Home Assistant. Nothing was changed."},
                status=503)
        found = {c["entity_id"]: c for c in cands}
        keep = set()
        with transaction.atomic():
            for eid in wanted:
                c = found.get(eid)
                if c is None and not Door.objects.filter(entity_id=eid).exists():
                    continue  # not a door this app can read
                keep.add(eid)
                if Door.objects.filter(entity_id=eid).exists():
                    if c:
                        Door.objects.filter(entity_id=eid).update(
                            ha_name=c["name"][:120], room=c["room"][:80],
                            obstruction_eid=c.get("obstruction") or "", refused_eid=c.get("refused") or "")
                    continue
                Door.objects.create(
                    entity_id=eid, kind=COVER if eid.startswith("cover.") else CONTACT,
                    shown_as=pages.default_name(c)[:60], ha_name=c["name"][:120], room=c["room"][:80],
                    first_min=DEFAULT_FIRST, repeat_min=DEFAULT_REPEAT,
                    obstruction_eid=c.get("obstruction") or "", refused_eid=c.get("refused") or "")
            Door.objects.exclude(entity_id__in=keep).delete()
        engine.close_unwatched(engine.clock.now())
        return redirect(reverse("door_watch_settings") + "?saved=1")
    return render(request, "door_watch/choose.html", {"page": pages.choose_state()})


@staff_only
@require_GET
def candidates(request):
    found = pages.candidates()
    if found is None:
        return JsonResponse({"error": "Couldn't read Home Assistant."}, status=503)
    return JsonResponse({"doors": found})


@staff_only
@require_POST
def test_sound(request):
    """The night chime, exactly as at night (every wall screen, capped)."""
    res = sound.night_chime(Prefs.get())
    out = test_sound_result(res)
    out["message"] = " ".join(x for x in (out["label"] + ".", out["sub"]) if x.strip("."))
    out["screens"] = res["screens"]
    return JsonResponse(out)


# Why a screen didn't play the chime, as the line under "Not played on ...".
NOT_PLAYED_WHY = {"offline": ("It's offline.", "They're offline."),
                  "unsupported": ("It can't play sounds.", "They can't play sounds.")}


def _names(names):
    names = list(names)
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def test_sound_result(res):
    """What "Play the night chime" says: ``{"ok", "label", "sub"}``."""
    result = res["result"]
    if result == "off":
        return {"ok": False, "label": "Not played", "sub": "At night is set to No sound."}
    if result == "no_screens":
        return {"ok": False, "label": "Not played", "sub": "No wall screens are offered to Door Alerts."}
    if not isinstance(result, dict):
        return {"ok": False, "label": "Not played", "sub": "The hub didn't answer. Try again."}
    names = res.get("names") or {}
    played = [i for i, v in result.items() if v == "played"]
    missed = {i: v for i, v in result.items() if v != "played"}
    if not missed:
        n = len(played)
        return {"ok": True, "label": f"Played on {n} wall screen{'s' if n != 1 else ''}", "sub": ""}
    whys = set(missed.values())
    one = len(missed) == 1
    why = NOT_PLAYED_WHY.get(whys.pop(), ("It didn't play.", "They didn't play.")) if len(whys) == 1 else (
        "It didn't play.", "They didn't play.")
    sub = why[0] if one else why[1]
    if played:
        sub += f" Played on {_names(names.get(i, i) for i in played)}."
    return {"ok": False, "label": f"Not played on {_names(names.get(i, i) for i in missed)}", "sub": sub}
