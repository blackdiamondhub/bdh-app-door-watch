"""Close: who may press it, what is checked on every press, one call per
press, and how the answer is read (including a replay of the real ratgdo)."""
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from bdh_sdk import ha
from bdh_sdk.testing import FakeBroker
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from door_watch import closer, engine

from .base import GARAGE, OBSTRUCTION, REFUSED, SIDE, Hub, ratgdo_history


class CloseBase(Hub):
    def setUp(self):
        super().setUp()
        self.garage = self.door()
        self.ha.update({GARAGE: "open", OBSTRUCTION: "off", REFUSED: "off"})
        self.tick()
        self.url = reverse("door_watch_close")

    def press(self, eid=GARAGE, client=None):
        r = (client or Client()).post(self.url, json.dumps({"entity_id": eid}), content_type="application/json")
        return r.status_code, r.json()

    def watch(self, seconds, step=1):
        for _ in range(int(seconds / step)):
            self.tick(seconds=step)


class WhoAndWhat(CloseBase, TestCase):
    def test_a_guest_may_close(self):
        status, body = self.press()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["attempt"]["state"], closer.WAITING)
        self.assertEqual(len(self.service_calls), 1)
        call = self.service_calls[0]
        self.assertEqual((call["domain"], call["service"]), ("cover", "close_cover"))
        self.assertEqual(call["entity_id"], GARAGE, "one entity id string, not a set or list")
        self.assertEqual(call["path"], closer.PATH)

    def test_an_admin_may_close(self):
        c = Client()
        c.force_login(get_user_model().objects.create_user("admin", password="x", is_staff=True))
        self.assertEqual(self.press(client=c)[0], 200)
        self.assertEqual(len(self.service_calls), 1)

    def test_csrf_applies(self):
        status, _ = self.press(client=Client(enforce_csrf_checks=True))
        self.assertEqual(status, 403)
        self.assertEqual(self.service_calls, [])

    def test_get_is_refused(self):
        self.assertEqual(Client().get(self.url).status_code, 405)

    def test_approval_revoked(self):
        self.broker.ha_picks.clear()
        status, body = self.press()
        self.assertEqual(status, 409)
        self.assertEqual(body["attempt"]["label"], "Not available")
        self.assertEqual(self.service_calls, [])

    def test_approval_unknown_refuses(self):
        self.broker.on("ha.targets", lambda p: (_ for _ in ()).throw(FakeBroker.Error("unavailable", "x", 503)))
        status, _ = self.press()
        self.assertEqual(status, 409)
        self.assertEqual(self.service_calls, [])

    def test_approved_cover_that_is_not_watched(self):
        self.broker.pick("pick:cover.*", "cover.shed")
        self.ha["cover.shed"] = "open"
        status, body = self.press("cover.shed")
        self.assertEqual(status, 409)
        self.assertEqual(body["attempt"]["state"], "not_watched")
        self.assertEqual(self.service_calls, [])

    def test_door_turned_off(self):
        self.garage.enabled = False
        self.garage.save()
        self.assertEqual(self.press()[0], 409)
        self.assertEqual(self.service_calls, [])

    def test_not_a_garage_door(self):
        self.door(SIDE)
        self.assertEqual(self.press(SIDE)[0], 400)
        self.assertEqual(self.press("")[0], 400)
        self.assertEqual(Client().post(self.url, "x", content_type="application/json").status_code, 400)
        self.assertEqual(self.service_calls, [])

    def test_unavailable_or_unknown_state(self):
        for word in ("unavailable", "unknown"):
            self.ha[GARAGE] = word
            status, body = self.press()
            self.assertEqual(status, 503, word)
            self.assertEqual(body["attempt"]["label"], "Can't reach the garage door right now.")
        self.ha_down = True
        self.assertEqual(self.press()[0], 503)
        self.assertEqual(self.service_calls, [])

    def test_state_is_read_fresh_not_from_the_cache(self):
        # The cache says open; HA now says closed.
        self.ha[GARAGE] = "closed"
        status, body = self.press()
        self.assertEqual(status, 409)
        self.assertEqual(body["attempt"]["state"], "already_closed")
        self.ha[GARAGE] = "closing"
        self.assertEqual(self.press()[1]["attempt"]["state"], "already_closing")
        self.ha[GARAGE] = "opening"
        self.assertEqual(self.press()[1]["attempt"]["state"], "opening", "not while it is still opening")
        self.assertEqual(self.service_calls, [])

    def test_overlapping_presses_make_one_call(self):
        real = ha.call_service
        second = {}

        def slow_call(*a, **kw):
            # A phone presses while the wall's call is still in flight.
            second["answer"] = self.press()
            return real(*a, **kw)

        with patch.object(ha, "call_service", slow_call):
            status, body = self.press()
        self.assertEqual(status, 200)
        self.assertEqual(second["answer"][0], 200)
        self.assertFalse(second["answer"][1]["created"])
        self.assertEqual(second["answer"][1]["attempt"]["state"], closer.SENDING)
        self.assertEqual(len(self.service_calls), 1)
        # And again while it waits for the door.
        self.assertFalse(self.press()[1]["created"])
        self.assertEqual(len(self.service_calls), 1)


class Answers(CloseBase, TestCase):
    def test_broker_denial(self):
        # Approved when checked, revoked before the call reached the hub.
        with patch.object(engine, "approved_ids", return_value={GARAGE}):
            self.broker.ha_picks.clear()
            status, body = self.press()
        self.assertEqual(status, 200)
        self.assertEqual(body["attempt"]["state"], closer.NOT_AVAILABLE)
        self.assertEqual(len(self.service_calls), 0, "the hub refused it before Home Assistant")

    def test_definite_ha_refusal(self):
        self.service_answer = [False, "HA returned 400: entity not found"]
        body = self.press()[1]
        self.assertEqual(body["attempt"]["state"], closer.HA_REFUSED)
        self.assertEqual(body["attempt"]["label"], "Not sent")
        self.watch(90)
        self.assertEqual(len(self.service_calls), 1)
        self.service_answer = [True, None]
        self.assertEqual(self.press()[1]["attempt"]["state"], closer.WAITING, "a new press may try again")
        self.assertEqual(len(self.service_calls), 2)

    def test_ambiguous_false_is_watched_not_resent(self):
        self.service_answer = [False, "Request failed: timed out"]
        body = self.press()[1]
        self.assertEqual(body["attempt"]["state"], closer.WAITING)
        self.assertEqual(body["attempt"]["label"], "Waiting for the garage door", "an unclear send is not 'Sent'")
        self.watch(closer.AMBIGUOUS_S + 2)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.NOT_CONFIRMED)
        self.assertEqual(len(self.service_calls), 1)

    def test_ambiguous_that_did_close(self):
        self.service_answer = [False, "Request failed: timed out"]
        self.press()
        self.ha[GARAGE] = "closing"
        self.watch(5)
        self.ha[GARAGE] = "closed"
        self.watch(1)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.CLOSED)

    def test_broker_timeout_is_ambiguous(self):
        self.broker.on("ha.call_service", lambda p: (_ for _ in ()).throw(FakeBroker.Error("timeout", "x", 504)))
        self.assertEqual(self.press()[1]["attempt"]["state"], closer.WAITING)

    def test_readable_broker_no_is_not_sent(self):
        self.broker.on("ha.call_service", lambda p: (_ for _ in ()).throw(FakeBroker.Error("invalid", "x", 400)))
        self.assertEqual(self.press()[1]["attempt"]["state"], closer.NOT_SENT)

    def test_not_moved_and_never_resent(self):
        self.press()
        self.watch(closer.NO_MOVE_S + 2)
        a = closer.current(GARAGE, self.now)
        self.assertEqual(a.state, closer.NOT_MOVED)
        self.assertEqual(a.as_dict()["sub"], "The door didn't move. Use the button in the garage.")
        self.watch(120, step=5)
        self.assertEqual(len(self.service_calls), 1)

    def test_fresh_closed_without_closing(self):
        self.press()
        self.watch(2)
        self.ha[GARAGE] = "closed"
        self.watch(1)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.CLOSED)

    def test_reversal_with_obstruction(self):
        self.press()
        self.ha[GARAGE] = "closing"
        self.watch(3)
        self.ha[OBSTRUCTION] = "on"
        self.ha[GARAGE] = "opening"
        self.watch(1)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.OBSTRUCTED)

    def test_ha_5xx_is_not_a_definite_refusal(self):
        self.service_answer = [False, "HA returned 502: Bad Gateway"]
        body = self.press()[1]
        self.assertEqual(body["attempt"]["state"], closer.WAITING, "a 5xx may still have reached the opener")
        self.assertFalse(self.press()[1]["created"], "the reservation is kept")
        self.ha[GARAGE] = "closing"
        self.watch(3)
        self.ha[GARAGE] = "closed"
        self.watch(1)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.CLOSED)
        self.assertEqual(len(self.service_calls), 1)

    def test_a_clear_send_says_sent(self):
        body = self.press()[1]
        self.assertEqual((body["attempt"]["label"], body["attempt"]["sub"]), ("Sent", "Waiting for the garage door"))

    def test_reversal_without_the_obstruction_sensor_names_no_cause(self):
        self.press()
        self.ha[GARAGE] = "closing"
        self.watch(3)
        self.ha[GARAGE] = "opening"
        self.watch(1)
        a = closer.current(GARAGE, self.now).as_dict()
        self.assertEqual(a["state"], closer.REVERSED)
        self.assertEqual((a["label"], a["sub"]), ("Not closed", "The door stopped and went back up."))
        self.assertNotIn("doorway", a["sub"])

    def test_result_time_is_in_the_hub_time_zone(self):
        self.press()
        self.ha[GARAGE] = "closed"
        self.watch(1)
        self.assertEqual(closer.current(GARAGE, self.now).as_dict()["done_hm"], "12:00 PM")

    def test_refused_by_the_opener(self):
        self.press()
        self.ha[REFUSED] = "on"
        self.watch(1)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.REFUSED)

    def test_reads_lost_while_waiting(self):
        self.press()
        self.ha_down = True
        self.watch(closer.STALE_S + 2)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.NOT_CONFIRMED)

    def row(self):
        st = Client().get(reverse("door_watch_state")).json()
        return next(r for r in st["doors"] if r["entity_id"] == GARAGE)

    def test_a_reopened_door_drops_the_closed_result_and_gets_close_back_when_open(self):
        self.press()
        self.ha[GARAGE] = "closing"
        self.watch(3)
        self.ha[GARAGE] = "closed"
        self.watch(1)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.CLOSED)
        self.assertEqual(self.row()["attempt"]["state"], closer.CLOSED)
        # Someone opens it again well inside the result's 60 s.
        self.ha[GARAGE] = "opening"
        self.watch(1)
        self.assertIsNone(closer.current(GARAGE, self.now), "a fresh read of opening ends the Closed result")
        row = self.row()
        self.assertIsNone(row["attempt"])
        self.assertEqual((row["hold"]["enabled"], row["hold"]["label"]), (False, "Opening"))
        self.ha[GARAGE] = "open"
        self.watch(1)
        row = self.row()
        self.assertIsNone(row["attempt"])
        self.assertTrue(row["hold"]["enabled"], "Close is back once it is fully open")
        self.assertEqual(self.press()[0], 200, "and a new press is a new attempt")
        self.assertEqual(len(self.service_calls), 2)

    def test_a_failed_close_stays_until_the_door_closes(self):
        self.press()
        self.watch(closer.NO_MOVE_S + 2)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.NOT_MOVED)
        self.now += timedelta(seconds=closer.KEEP_S * 3)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.NOT_MOVED, "the line under stays")
        a = closer.current(GARAGE, self.now).as_dict()
        self.assertEqual((a["hold_sub"], a["sub"]),
                         ("Use the button in the garage.", "The door didn't move. Use the button in the garage."))
        self.ha[GARAGE] = "closed"
        self.watch(1)
        self.assertIsNone(closer.current(GARAGE, self.now), "cleared once the door is closed")

    def test_a_failed_close_survives_the_door_reversing_a_reload_and_a_restart(self):
        from door_watch.models import CloseResult

        self.press()
        self.ha[GARAGE] = "closing"
        self.watch(3)
        # It stops and goes back up: REVERSED, with the obstruction sensor clear.
        self.ha[GARAGE] = "opening"
        self.watch(1)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.REVERSED)
        row = self.row()
        self.assertEqual((row["attempt"]["state"], row["attempt"]["label"], row["attempt"]["sub"]),
                         (closer.REVERSED, "Not closed", "The door stopped and went back up."))
        self.assertEqual(row["attempt"]["done_hm"], "12:00 PM")
        self.assertEqual((row["hold"]["enabled"], row["hold"]["label"]), (False, "Opening"),
                         "Close waits while it goes up; the failure stays as the line")
        self.ha[GARAGE] = "open"
        # Fully open again, and polled on well past the time a result is kept.
        self.watch(closer.KEEP_S * 3, step=5)
        row = self.row()
        self.assertEqual(row["attempt"]["state"], closer.REVERSED, "a reload still shows it")
        self.assertGreaterEqual(row["attempt"]["age_s"], closer.KEEP_S * 3, "old: the page skips the red")
        self.assertTrue(row["hold"]["enabled"])
        # The app restarts: memory is gone, /data isn't.
        closer.reset()
        self.assertEqual(CloseResult.objects.get(entity_id=GARAGE).state, closer.REVERSED)
        self.assertEqual(self.row()["attempt"]["state"], closer.REVERSED, "kept across an app restart")
        # Held again: the old line goes with the new attempt.
        self.assertEqual(self.press()[0], 200)
        self.assertFalse(CloseResult.objects.exists())
        self.assertEqual(self.row()["attempt"]["state"], closer.WAITING)

    def test_a_kept_failure_goes_once_the_door_closes_even_after_a_restart(self):
        from door_watch.models import CloseResult

        self.press()
        self.watch(closer.NO_MOVE_S + 2)
        closer.reset()
        self.ha[GARAGE] = "closed"
        self.watch(1)
        self.assertIsNone(closer.current(GARAGE, self.now))
        self.assertFalse(CloseResult.objects.exists())

    def test_a_successful_close_is_not_kept_in_data(self):
        from door_watch.models import CloseResult

        self.press()
        self.ha[GARAGE] = "closed"
        self.watch(1)
        self.assertEqual(closer.current(GARAGE, self.now).state, closer.CLOSED)
        self.assertFalse(CloseResult.objects.exists(), "only failures outlive a restart")

    def test_hold_wording_is_short_and_the_line_under_is_full(self):
        cases = {closer.NOT_MOVED: ("Use the button in the garage.",
                                    "The door didn't move. Use the button in the garage."),
                 closer.REVERSED: ("It went back up.", "The door stopped and went back up."),
                 closer.OBSTRUCTED: ("Something is in the way.",
                                     "Something is in the doorway. Clear it, then try again.")}
        for state, (short, full) in cases.items():
            self.assertEqual((closer.HOLD_SUB[state], closer.MESSAGES[state][2]), (short, full))

    def test_result_shows_then_clears(self):
        self.press()
        self.ha[GARAGE] = "closed"
        self.watch(1)
        self.assertIsNotNone(closer.current(GARAGE, self.now))
        self.now += timedelta(seconds=closer.KEEP_S + 1)
        self.assertIsNone(closer.current(GARAGE, self.now))


class RatgdoReplay(CloseBase, TestCase):
    """A ratgdo's recorded states (HA history; ids made generic and times
    shifted) played back one second at a time from the moment a close was sent."""

    def replay(self, series, start):
        events = sorted((datetime.fromisoformat(t), eid, s) for eid, pts in series.items() for t, s in pts
                        if start <= datetime.fromisoformat(t) <= start + timedelta(seconds=40))
        t = start
        for when, eid, state in events:
            while t + timedelta(seconds=1) <= when:
                t += timedelta(seconds=1)
                self.tick(seconds=1)
            self.ha[eid] = state
        self.watch(3)

    def test_every_recorded_close_is_confirmed(self):
        series = ratgdo_history()
        cover = series[GARAGE]
        starts = [datetime.fromisoformat(cover[i][0]) for i in range(1, len(cover))
                  if cover[i][1] == "closing" and cover[i - 1][1] == "open"
                  and i + 1 < len(cover) and cover[i + 1][1] == "closed"]
        self.assertGreaterEqual(len(starts), 2, "the fixture holds real open -> closing -> closed runs")
        for n, closing_at in enumerate(starts):
            with self.subTest(run=n):
                closer.reset()
                self.ha.update({GARAGE: "open", OBSTRUCTION: "off", REFUSED: "off"})
                self.tick(seconds=5)
                calls = len(self.service_calls)
                self.press()
                self.assertEqual(len(self.service_calls), calls + 1)
                self.replay(series, closing_at - timedelta(seconds=1))
                a = closer.current(GARAGE, self.now)
                self.assertEqual(a.state, closer.CLOSED, f"close starting {closing_at}")
                self.assertTrue(a.saw_closing)
                self.assertEqual(len(self.service_calls), calls + 1)
