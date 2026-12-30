"""A fake hub (the SDK's FakeBroker, with this app's manifest grants), a
fake Home Assistant behind it, and a clock the tests move."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bdh_sdk import rpc
from bdh_sdk.testing import FakeBroker

from door_watch import clock, engine
from door_watch.delivery import delivery
from door_watch.models import CONTACT, COVER, Door, Opening, Prefs
from door_watch.plugin import spec

# Generic ids: the repo is public, so no real entity ids or times.
GARAGE = "cover.garage_door"
OBSTRUCTION = "binary_sensor.garage_door_obstruction"
REFUSED = "binary_sensor.garage_door_close_refused"
SIDE = "binary_sensor.side_door"
SKI = "binary_sensor.ski_room_door"
# The names Home Assistant gives them (a ratgdo opener, two door contacts).
HA_NAMES = {GARAGE: "ratgdov2.5i 0a1b2c Door", SIDE: "Garage Side Door Contact", SKI: "Ski Room to Garage Contact"}
PICK = "pick:cover.*"
PACIFIC = ZoneInfo("America/Los_Angeles")
# 12:00 PM Pacific: daytime under the FakeBroker's quiet hours.
NOON = datetime(2026, 12, 29, 20, 0, tzinfo=timezone.utc)
SCREEN = {"id": "screen:lodge", "legacy_id": "", "name": "Lodge screen", "kind": "display",
          "caps": {"audio": True, "text": False}, "online": True}
SCREEN2 = {"id": "screen:mud", "legacy_id": "", "name": "Mud room screen", "kind": "display",
           "caps": {"audio": True, "text": False}, "online": True}
SONOS = {"id": "sonos:kitchen", "legacy_id": "media_player.kitchen", "name": "Kitchen", "kind": "sonos",
         "caps": {"audio": True, "text": True}, "online": True}
FIXTURES = Path(__file__).parent / "fixtures"


def ratgdo_history():
    return json.loads((FIXTURES / "ratgdo_history.json").read_text())["series"]


class HAStates(dict):
    """Entity -> state string, like HA: a change stamps ``last_changed`` at
    the test's clock and is added to the test's history."""

    def __init__(self, test):
        super().__init__()
        self.test = test
        self.changed = {}

    def __setitem__(self, eid, state):
        if self.get(eid) != state:
            self.changed[eid] = self.test.now
            self.test.history.setdefault(eid, []).append([self.test.now.isoformat(), state])
        super().__setitem__(eid, state)

    def update(self, *a, **kw):
        for k, v in dict(*a, **kw).items():
            self[k] = v


def _when(v):
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


class Hub:
    """Mixin for TestCase: ``self.broker``, ``self.ha`` (entity -> state
    string), ``self.now`` and helpers."""

    def setUp(self):
        super().setUp()
        self.broker = FakeBroker.for_plugin(spec, install=True).start()
        self.addCleanup(self.broker.stop)
        self.history = {}
        self.ha = HAStates(self)
        self.ha_down = False
        self.service_calls = []
        self.service_answer = [True, None]
        self.broker.on("ha.get_entity_states", self._states)
        self.broker.on("ha.get_entity_state", self._state)
        self.broker.on("ha.get_history", self._history)
        self.broker.on("ha.call_service", self._call)
        self.broker.speakers = [dict(SCREEN), dict(SCREEN2), dict(SONOS)]
        self.broker.pick(PICK, GARAGE)
        self.now = NOON
        patch.object(clock, "now", lambda: self.now).start()
        patch.object(clock, "tz", lambda: PACIFIC).start()
        self.addCleanup(patch.stopall)
        engine.reset_caches()
        self.addCleanup(engine.reset_caches)

    # --- fake Home Assistant --------------------------------------------------

    def _down(self):
        if self.ha_down:
            raise FakeBroker.Error("unavailable", "Home Assistant is down", 503)

    def _entity(self, e):
        st = {"entity_id": e, "state": self.ha[e], "attributes": {}}
        if e in self.ha.changed:
            st["last_changed"] = self.ha.changed[e].isoformat()
        return st

    def _states(self, p):
        self._down()
        return {e: self._entity(e) for e in p.get("entity_ids") or () if e in self.ha}

    def _state(self, p):
        self._down()
        e = p.get("entity_id")
        return self._entity(e) if e in self.ha else None

    def _history(self, p):
        """Like HA: the state at ``start`` plus every change up to ``end``."""
        self._down()
        start, end = _when(p.get("start")), _when(p.get("end"))
        out = {}
        for e in p.get("entity_ids") or ():
            pts = self.history.get(e, [])
            if start is None:
                out[e] = list(pts)
                continue
            before = [x for x in pts if _when(x[0]) <= start]
            inside = [x for x in pts if start < _when(x[0]) and (end is None or _when(x[0]) <= end)]
            out[e] = ([[start.isoformat(), before[-1][1]]] if before else []) + inside
        return out

    def _call(self, p):
        self.service_calls.append(p)
        ans = self.service_answer
        if isinstance(ans, Exception):
            raise ans
        return list(ans)

    # --- the app ----------------------------------------------------------------

    def door(self, eid=GARAGE, name=None, **kw):
        kind = COVER if eid.startswith("cover.") else CONTACT
        defaults = {"kind": kind, "shown_as": name or ("Garage door" if kind == COVER else "Side door")}
        if kind == COVER and eid == GARAGE:
            defaults.update(obstruction_eid=OBSTRUCTION, refused_eid=REFUSED)
        defaults.update(kw)
        return Door.objects.create(entity_id=eid, **defaults)

    def tick(self, **advance):
        """One worker tick, then the delivery thread's work and its outcome
        (sound, phones, dismissal) as the next tick would apply it."""
        if advance:
            self.now += timedelta(**advance)
        out = engine.tick(self.now)
        self.assertTrue(delivery.drain(), "delivery stuck")
        for name, value in engine.collect(self.now):
            if name == "sound":
                out.update(night=value["night"], sound=value["sound"])
        rpc.flush()
        return out

    def restart(self):
        """The app process restarts: memory and queued deliveries are gone, /data stays."""
        rpc.flush()
        engine.reset_caches()

    def pushes(self):
        rpc.flush()
        return self.broker.ops("alerts.push")

    def dismissals(self):
        rpc.flush()
        return self.broker.ops("alerts.dismiss")

    def plays(self):
        return self.broker.ops("speakers.play")

    def announces(self):
        return self.broker.ops("speakers.announce")

    def phones(self):
        return [n for n in self.broker.phone_notifications]

    def opening(self, eid=GARAGE):
        return Opening.objects.filter(entity_id=eid).order_by("-opened_at").first()

    def prefs(self, **kw):
        p = Prefs.get()
        for k, v in kw.items():
            setattr(p, k, v)
        p.save()
        return p

    def night(self, on=True):
        self.broker.quiet_hours = dict(self.broker.quiet_hours, quiet=on)
