"""The alert loop: deadlines, batches, restarts, HA and broker outages, phones."""
from datetime import timedelta
from threading import Event
from unittest.mock import patch

from bdh_sdk import alerts, notify
from bdh_sdk.testing import FakeBroker
from django.test import TestCase

from door_watch import engine, pages, sound
from door_watch.delivery import delivery
from door_watch.models import (
    PHONE_ACCEPTED, PHONE_ATTEMPTING, PHONE_OFF, PHONE_SKIPPED, PHONE_UNKNOWN, Door, Opening, Prefs,
)

from .base import GARAGE, OBSTRUCTION, REFUSED, SIDE, SKI, SONOS, Hub


class Lifecycle(Hub, TestCase):
    def setUp(self):
        super().setUp()
        self.garage = self.door()
        self.prefs(speakers=[SONOS["id"]])
        self.ha[GARAGE] = "closed"
        self.tick()
        self.ha[GARAGE] = "open"
        self.t0 = self.now
        self.tick()

    def test_first_alert_after_ten_minutes_then_every_fifteen(self):
        self.tick(minutes=9, seconds=59)
        self.assertEqual(self.pushes(), [])
        self.tick(seconds=1)
        self.assertEqual(len(self.pushes()), 1)
        push = self.pushes()[0]
        self.assertEqual(push["title"], "Garage door left open")
        self.assertEqual(push["body"], "Open since 12:00 PM")
        self.assertEqual(push["key"], "doors")
        self.assertEqual(push["sound"], alerts.SILENT)
        self.assertEqual(push["embed_url"], "/door_watch/popup/")
        self.assertEqual([a["message"] for a in self.announces()], ["The garage door has been left open."])
        self.assertEqual(self.announces()[0]["speakers"], [SONOS["id"]])
        self.tick(minutes=14, seconds=59)
        self.assertEqual(len(self.pushes()), 1)
        self.tick(seconds=1)
        self.assertEqual(len(self.pushes()), 2)
        self.assertEqual(self.announces()[-1]["message"], "The garage door is still open.")
        self.assertEqual(len(self.phones()), 1, "only the first alert of an opening goes to phones")

    def test_per_door_times(self):
        Door.objects.filter(pk=self.garage.pk).update(first_min=3, repeat_min=5)
        Opening.objects.update(first_due=self.t0 + timedelta(minutes=3), next_due=self.t0 + timedelta(minutes=3))
        self.tick(minutes=3)
        self.assertEqual(len(self.pushes()), 1)
        self.tick(minutes=5)
        self.assertEqual(len(self.pushes()), 2)

    def test_closed_before_the_deadline_sends_nothing(self):
        self.tick(minutes=5)
        self.ha[GARAGE] = "closed"
        self.tick(minutes=1)
        self.tick(minutes=10)
        self.assertEqual(self.pushes(), [])
        self.assertEqual(self.phones(), [])
        self.assertEqual(self.opening().closed_why, "closed")

    def test_a_door_closing_is_not_alerted_and_stays_open_until_closed(self):
        self.tick(minutes=9, seconds=55)
        self.ha[GARAGE] = "closing"
        self.tick(seconds=10)
        self.assertEqual(self.pushes(), [])
        self.assertIsNone(self.opening().closed_at, "closing is still open until HA says closed")
        # It reversed: the held deadline alerts on the next tick.
        self.ha[GARAGE] = "open"
        self.tick(seconds=5)
        self.assertEqual(len(self.pushes()), 1)

    def test_unavailable_is_not_closed(self):
        self.tick(minutes=5)
        for word in ("unavailable", "unknown"):
            self.ha[GARAGE] = word
            self.tick(minutes=1)
        self.assertIsNone(self.opening().closed_at)
        self.tick(minutes=10)
        self.assertEqual(self.pushes(), [], "no alert while the door can't be read")
        self.ha[GARAGE] = "open"
        self.tick(seconds=5)
        self.assertEqual(len(self.pushes()), 1, "HA back: one alert for the overdue deadline")
        self.assertEqual(self.opening().opened_at, self.t0, "the timer survives the outage")

    def test_ha_unreachable_changes_nothing(self):
        self.tick(minutes=5)
        self.ha_down = True
        for _ in range(10):
            self.tick(minutes=1)
        self.assertEqual(self.pushes(), [])
        self.assertIsNone(self.opening().closed_at)
        self.ha_down = False
        self.tick(seconds=5)
        self.assertEqual(len(self.pushes()), 1)
        self.tick(minutes=1)
        self.assertEqual(len(self.pushes()), 1, "no burst")

    def test_door_already_open_at_start_is_open_since_at_least_now(self):
        Opening.objects.all().delete()
        self.restart()
        self.tick(minutes=2)
        op = self.opening()
        self.assertFalse(op.opened_known)
        self.assertEqual(op.opened_at, self.t0 + timedelta(minutes=2))
        self.tick(minutes=10)
        self.assertEqual(self.pushes()[0]["body"], "Open since 12:02 PM or earlier")


class Restarts(Hub, TestCase):
    """App restarts (memory gone, /data kept) and hub restarts (broker down)
    before and after the first alert."""

    def setUp(self):
        super().setUp()
        self.door()
        self.ha[GARAGE] = "closed"
        self.tick()
        self.ha[GARAGE] = "open"
        self.t0 = self.now
        self.tick()

    def broker_down(self, down=True):
        if down:
            self._handle = self.broker._handle
            self.broker._handle = lambda *a: (503, {"ok": False, "error": {"code": "unavailable",
                                                                           "message": "hub restarting"}})
        else:
            self.broker._handle = self._handle

    def test_app_restart_before_the_first_alert_keeps_the_timer(self):
        self.tick(minutes=5)
        self.restart()
        self.tick(seconds=30)
        self.assertEqual(Opening.objects.count(), 1)
        self.assertEqual(self.opening().opened_at, self.t0)
        self.tick(minutes=4, seconds=29)
        self.assertEqual(self.pushes(), [], "not early")
        self.tick(seconds=1)
        self.assertEqual(len(self.pushes()), 1)

    def test_app_restart_after_the_first_alert_neither_repeats_nor_loses_it(self):
        self.tick(minutes=10)
        self.assertEqual(len(self.pushes()), 1)
        self.restart()
        self.tick(minutes=2)
        self.tick(minutes=12, seconds=59)
        self.assertEqual(len(self.pushes()), 1)
        self.tick(seconds=1)
        self.assertEqual(len(self.pushes()), 2)
        self.assertEqual(len(self.phones()), 1, "no second first-push")

    def test_long_app_downtime_sends_one_alert_for_overdue_deadlines(self):
        self.tick(minutes=10)
        self.restart()
        # Down for 50 minutes: the 25 and 40 minute alerts were missed.
        self.history[GARAGE] = [[(self.t0).isoformat(), "open"]]
        self.tick(minutes=50)
        caught_up = self.now
        self.assertEqual(len(self.pushes()), 2, "one alert, not a burst")
        self.tick(seconds=5)
        self.tick(minutes=1)
        self.assertEqual(len(self.pushes()), 2)
        self.assertEqual(self.opening().next_due, caught_up + timedelta(minutes=15),
                         "the next one is a full repeat after the catch-up")

    def test_closed_during_downtime_ends_the_opening(self):
        self.tick(minutes=10)
        self.restart()
        self.now += timedelta(minutes=4)
        self.ha[GARAGE] = "closed"
        closed_at = self.now
        self.tick(minutes=30)
        op = Opening.objects.get()
        self.assertEqual(op.closed_why, "closed")
        self.assertEqual(op.closed_at, closed_at, "HA's last_changed is when it closed")
        self.assertEqual(len(self.pushes()), 1)

    def down_then(self, minutes, events):
        """The app is down for ``minutes``; HA's door goes through
        ``events`` ([(seconds after the stop, state)]) meanwhile."""
        self.restart()
        start = self.now
        for at, state in events:
            self.now = start + timedelta(seconds=at)
            self.ha[GARAGE] = state
        self.now = start + timedelta(minutes=minutes)
        return self.tick()

    def test_closed_and_reopened_during_downtime_is_a_new_opening(self):
        self.tick(minutes=10)
        # Down 8 min (under the pop-up's 10 min TTL, so there is one to dismiss).
        closed_at = self.now + timedelta(minutes=2)
        self.down_then(8, [(120, "closed"), (240, "open")])
        old, new = Opening.objects.order_by("opened_at")
        self.assertEqual(old.closed_at, closed_at)
        self.assertEqual(old.closed_why, "closed_while_away")
        self.assertIsNone(new.closed_at)
        self.assertFalse(new.opened_known)
        self.assertEqual(len(self.pushes()), 1, "the new opening starts its own 10 minutes")
        self.tick(seconds=5)
        self.assertEqual(len(self.dismissals()), 1, "the old pop-up goes")
        self.assertEqual([n["title"] for n in self.phones()], ["Garage door left open"],
                         "no 'Garage door closed' push for a door that is open now")

    def test_closed_and_reopened_within_a_short_restart_is_a_new_opening(self):
        """A restart well under a minute: a newer last_changed is what asks
        history, not the length of the gap."""
        self.tick(minutes=10)
        self.assertEqual(len(self.pushes()), 1)
        old_id = self.opening().pk
        self.down_then(minutes=50 / 60, events=[(15, "closing"), (30, "closed"), (40, "opening"), (45, "open")])
        new = self.opening()
        self.assertNotEqual(new.pk, old_id, "a new opening, not the old one carried on")
        self.assertEqual(Opening.objects.get(pk=old_id).closed_why, "closed_while_away")
        self.tick(seconds=5)
        self.assertEqual(len(self.dismissals()), 1)
        self.tick(minutes=9, seconds=50)
        self.assertEqual(len(self.pushes()), 1, "the new opening waits its own 10 minutes")
        self.assertEqual(len(self.phones()), 1)

    def test_a_newer_last_changed_without_a_close_keeps_the_opening(self):
        """HA restarted (open -> unavailable -> open bumps last_changed):
        history shows no close, so the opening and its timer stay."""
        self.tick(minutes=5)
        self.down_then(minutes=1, events=[(10, "unavailable"), (30, "open")])
        self.assertEqual(Opening.objects.count(), 1)
        self.assertEqual(self.opening().opened_at, self.t0)
        self.assertEqual(len(self.broker.ops("ha.get_history")), 1, "history was asked")
        self.tick(minutes=4)
        self.assertEqual(len(self.pushes()), 1)

    def test_no_history_read_without_an_interruption(self):
        for _ in range(30):
            self.tick(seconds=5)
        self.assertEqual(self.broker.ops("ha.get_history"), [])

    def test_history_unreadable_after_a_gap_keeps_the_opening(self):
        self.tick(minutes=5)
        self.broker.on("ha.get_history", lambda p: (_ for _ in ()).throw(
            FakeBroker.Error("unavailable", "no history", 503)))
        self.down_then(minutes=15, events=[(10, "unavailable"), (30, "open")])
        self.assertEqual(Opening.objects.count(), 1)
        self.assertEqual(len(self.pushes()), 1)

    def test_hub_restart_before_the_first_alert(self):
        self.tick(minutes=5)
        self.broker_down()
        for _ in range(10):
            self.tick(minutes=1)
        self.broker_down(False)
        self.assertEqual(self.pushes(), [])
        self.tick(seconds=5)
        self.assertEqual(len(self.pushes()), 1, "the deadline fell due while the hub was down: one alert")
        self.assertEqual(len(self.phones()), 1)
        self.tick(minutes=1)
        self.assertEqual(len(self.pushes()), 1)

    def test_hub_restart_after_the_first_alert(self):
        self.tick(minutes=10)
        self.broker_down()
        for _ in range(40):
            self.tick(minutes=1)
        self.broker_down(False)
        self.tick(seconds=5)
        self.assertEqual(len(self.pushes()), 2, "two missed repeats: one alert")
        self.assertEqual(len(self.phones()), 1, "no duplicate first push")

    def test_ha_recovering_after_the_hub_restart(self):
        self.tick(minutes=5)
        self.ha_down = True
        self.tick(minutes=10)
        self.ha_down = False
        self.ha[GARAGE] = "unavailable"
        self.tick(minutes=1)
        self.assertEqual(self.pushes(), [])
        self.ha[GARAGE] = "open"
        self.tick(minutes=1)
        self.assertEqual(len(self.pushes()), 1)

    def test_restart_with_a_pop_up_showing_but_no_door_alerting_dismisses_it(self):
        Prefs.objects.update(alert_active=True)
        self.restart()
        self.tick(seconds=5)
        self.assertEqual(len(self.dismissals()), 1, "a queued copy from before the restart goes too")
        self.tick(seconds=5)
        self.assertEqual(len(self.dismissals()), 1)


class Batches(Hub, TestCase):
    def setUp(self):
        super().setUp()
        self.door()
        self.door(SIDE, "Side door")
        self.prefs(speakers=[SONOS["id"]])
        self.ha.update({GARAGE: "closed", SIDE: "off"})
        self.tick()

    def test_simultaneous_deadlines_make_one_pop_up_and_one_announcement(self):
        self.ha[GARAGE] = "open"
        self.tick()
        self.ha[SIDE] = "on"
        self.tick(seconds=1)
        out = self.tick(minutes=10)
        self.assertEqual(sorted(out["due"]), [SIDE, GARAGE])
        self.assertEqual(len(self.pushes()), 1)
        self.assertEqual(self.pushes()[0]["title"], "2 doors left open")
        self.assertEqual(self.pushes()[0]["body"], "Garage door, Side door")
        self.assertEqual([a["message"] for a in self.announces()],
                         ["The garage door and the side door are open."])
        self.assertEqual(sorted(n["title"] for n in self.phones()),
                         ["Garage door left open", "Side door left open"], "phones stay per opening")

    def test_the_batch_alert_is_a_real_sdk_alert(self):
        self.ha.update({GARAGE: "open", SIDE: "on"})
        self.tick()
        self.tick(minutes=10)
        named = [(op, Door.objects.get(entity_id=op.entity_id)) for op in engine.alerting_openings()]
        alert = engine.build_alert(named)  # raises ValueError if any field is invalid
        self.assertIsInstance(alert, alerts.Alert)
        self.assertEqual(alert.sound, "none")
        self.assertEqual(alert.as_dict(), {k: v for k, v in self.pushes()[0].items() if k in alert.as_dict()})

    def test_staggered_deadlines_advance_only_the_due_door(self):
        self.ha[GARAGE] = "open"
        self.tick()
        self.tick(minutes=3)
        self.ha[SIDE] = "on"
        self.tick()
        out = self.tick(minutes=7)
        self.assertEqual(out["due"], [GARAGE])
        self.assertEqual(self.pushes()[-1]["title"], "Garage door left open")
        garage_next = self.opening(GARAGE).next_due
        out = self.tick(minutes=3)
        self.assertEqual(out["due"], [SIDE])
        self.assertEqual(self.pushes()[-1]["title"], "2 doors left open", "the pop-up lists every alerting door")
        self.assertEqual(self.announces()[-1]["message"], "The side door has been left open.",
                         "only the door that fell due is spoken")
        self.assertEqual(self.opening(GARAGE).next_due, garage_next, "the garage deadline didn't move")
        self.assertEqual(self.opening(GARAGE).alerts_sent, 1)

    def test_disable_while_showing_updates_without_a_re_push(self):
        self.ha.update({GARAGE: "open", SIDE: "on"})
        self.tick()
        self.tick(minutes=10)
        Door.objects.filter(entity_id=SIDE).update(enabled=False)
        self.tick(seconds=5)
        self.assertEqual(len(self.pushes()), 1)
        self.assertEqual(self.dismissals(), [])
        self.assertEqual(self.opening(SIDE).closed_why, "disabled")
        self.assertEqual([r["entity_id"] for r in pages.popup_state(now=self.now)["doors"]], [GARAGE])
        Door.objects.filter(entity_id=GARAGE).update(enabled=False)
        self.tick(seconds=5)
        self.assertEqual(len(self.dismissals()), 1)
        self.assertEqual(len(self.pushes()), 1)
        self.assertEqual([n["title"] for n in self.phones()].count("Garage door closed"), 0,
                         "turning a door off is not an all-clear")

    def test_one_door_closing_while_another_stays_open(self):
        self.ha.update({GARAGE: "open", SIDE: "on"})
        self.tick()
        self.tick(minutes=10)
        self.ha[GARAGE] = "closing"
        self.tick(seconds=5)
        rows = {r["entity_id"]: r for r in pages.popup_state(now=self.now)["doors"]}
        self.assertEqual(rows[GARAGE]["pill"]["word"], "Closing")
        self.assertIsNone(self.opening(GARAGE).closed_at)
        self.ha[GARAGE] = "closed"
        self.tick(seconds=5)
        rows = {r["entity_id"]: r for r in pages.popup_state(now=self.now)["doors"]}
        self.assertTrue(rows[GARAGE]["closed"])
        self.assertEqual(rows[SIDE]["state"], "open")
        self.tick(seconds=10)
        self.assertEqual([r["entity_id"] for r in pages.popup_state(now=self.now)["doors"]], [SIDE])
        self.assertEqual(self.dismissals(), [])
        self.assertEqual(len(self.pushes()), 1, "a close redraws the pop-up; it isn't pushed again")
        self.tick(minutes=15)
        self.assertEqual(self.pushes()[-1]["title"], "Side door left open")
        self.assertEqual(self.announces()[-1]["message"], "The side door is still open.")

    def test_all_closed_dismisses_after_showing_closed(self):
        self.ha.update({GARAGE: "open"})
        self.tick()
        self.tick(minutes=10)
        self.ha[GARAGE] = "closed"
        self.tick(seconds=1)
        self.assertEqual(self.dismissals(), [], "the pop-up shows Closed for a moment")
        self.tick(seconds=5)
        self.assertEqual(len(self.dismissals()), 1)
        self.tick(seconds=5)
        self.assertEqual(len(self.dismissals()), 1)

    def test_three_doors(self):
        self.door(SKI, "Ski room door")
        self.ha.update({GARAGE: "open", SIDE: "on", SKI: "on"})
        self.tick()
        self.tick(minutes=10)
        self.assertEqual(self.announces()[-1]["message"], "Three doors are open.")
        self.assertEqual(self.pushes()[-1]["title"], "3 doors left open")

    def test_speech_skips_a_closing_door_and_an_unavailable_one(self):
        self.door(SKI, "Ski room door")
        self.ha.update({GARAGE: "open", SIDE: "on", SKI: "on"})
        self.tick()
        self.tick(minutes=10)
        self.assertEqual(self.announces()[-1]["message"], "Three doors are open.")
        self.ha.update({GARAGE: "closing", SKI: "unavailable"})
        self.tick(minutes=15)
        self.assertEqual(self.announces()[-1]["message"], "The side door is still open.",
                         "a door on its way down or unreadable isn't due, so isn't spoken")
        self.assertEqual(self.pushes()[-1]["title"], "3 doors left open", "the pop-up still lists them")


class Phones(Hub, TestCase):
    def setUp(self):
        super().setUp()
        self.door()
        self.ha[GARAGE] = "closed"
        self.tick()
        self.ha[GARAGE] = "open"
        self.tick()

    def test_all_clear_after_a_known_acceptance_once(self):
        self.tick(minutes=10)
        self.assertEqual(self.opening().phone_state, PHONE_ACCEPTED)
        self.ha[GARAGE] = "closed"
        self.tick(minutes=5)
        self.restart()
        self.tick(minutes=1)
        titles = [n["title"] for n in self.phones()]
        self.assertEqual(titles, ["Garage door left open", "Garage door closed"])
        self.assertEqual(self.phones()[1]["message"], "It was open from 12:00 to 12:15 PM.")

    def test_crash_after_the_hub_accepted_never_resends(self):
        real = notify.phone

        def accepted_then_crash(*a, **kw):
            real(*a, **kw)
            raise SystemExit("killed")

        with patch.object(notify, "phone", accepted_then_crash):
            self.now += timedelta(minutes=10)
            engine.tick(self.now)
            self.assertTrue(delivery.drain())
        # The process died before the next tick applied the outcome.
        self.restart()
        self.assertEqual(self.opening().phone_state, PHONE_ATTEMPTING)
        self.tick(seconds=5)
        self.tick(minutes=15)
        self.assertEqual(len(self.phones()), 1, "an ambiguous push is never retried")
        self.ha[GARAGE] = "closed"
        self.tick(seconds=5)
        self.assertEqual(len(self.phones()), 1, "no all-clear without a known acceptance")

    def test_a_dropped_delivery_is_unknown_not_retried(self):
        with patch.object(delivery, "submit", return_value=False):
            self.tick(minutes=10)
        self.assertEqual(self.opening().phone_state, PHONE_UNKNOWN)
        self.tick(minutes=15)
        self.assertEqual(self.phones(), [])

    def test_unknown_outcome_is_not_retried_and_gets_no_all_clear(self):
        self.broker.on("notify.phone", lambda p: (_ for _ in ()).throw(
            FakeBroker.Error("unavailable", "ntfy down", 503)))
        self.tick(minutes=10)
        self.assertEqual(self.opening().phone_state, PHONE_UNKNOWN)
        del self.broker.handlers["notify.phone"]
        self.tick(minutes=15)
        self.ha[GARAGE] = "closed"
        self.tick(seconds=5)
        self.assertEqual(self.phones(), [])

    def test_a_queued_open_push_is_skipped_once_the_door_has_closed(self):
        # The phone lane is stuck on an earlier job, so the "left open" push
        # waits; the door closes before it runs.
        release = Event()
        self.addCleanup(release.set)
        delivery.submit("phone", "block", lambda waited=0: release.wait(30) and None)
        self.now += timedelta(minutes=10)
        engine.tick(self.now)
        self.assertEqual(self.opening().phone_state, PHONE_ATTEMPTING)
        self.ha[GARAGE] = "closed"
        self.now += timedelta(seconds=5)
        engine.tick(self.now)
        release.set()
        self.tick(seconds=5)
        self.tick(minutes=15)
        self.assertEqual(self.phones(), [], "no 'left open' for a door that has closed, and no all-clear")
        self.assertEqual(self.opening().phone_state, PHONE_SKIPPED)

    def test_an_open_push_in_flight_at_the_close_gets_the_all_clear_after_it_is_accepted(self):
        real = notify.phone
        started, release = Event(), Event()
        self.addCleanup(release.set)

        def slow(*a, **kw):
            started.set()
            release.wait(30)
            return real(*a, **kw)

        with patch.object(notify, "phone", slow):
            self.now += timedelta(minutes=10)
            engine.tick(self.now)
            self.assertTrue(started.wait(10), "the open push is being sent")
            self.ha[GARAGE] = "closed"
            self.now += timedelta(seconds=5)
            engine.tick(self.now)
            self.assertIsNotNone(self.opening().closed_at)
            self.assertEqual(self.opening().phone_state, PHONE_ATTEMPTING, "not known yet: no all-clear")
            release.set()
            self.tick(seconds=1)
        self.tick(seconds=5)
        self.tick(minutes=15)
        titles = [n["title"] for n in self.phones()]
        self.assertEqual(titles, ["Garage door left open", "Garage door closed"],
                         "the open push once, then the all-clear; never the open push again")
        self.assertEqual(self.opening().phone_state, PHONE_ACCEPTED)

    def test_phones_off(self):
        self.prefs(phones=False)
        self.tick(minutes=10)
        self.assertEqual(self.opening().phone_state, PHONE_OFF)
        self.assertEqual(self.phones(), [])

    def test_night_push_is_low_priority(self):
        self.night()
        self.tick(minutes=10)
        self.assertEqual(self.phones()[0]["priority"], "low")


class Dismissal(Hub, TestCase):
    """The pop-up's dismissal stays pending until the hub takes it."""

    def setUp(self):
        super().setUp()
        self.door()
        self.ha[GARAGE] = "closed"
        self.tick()
        self.ha[GARAGE] = "open"
        self.tick()
        self.tick(minutes=10)
        self.assertEqual(len(self.pushes()), 1)

    def broker_down(self, down=True):
        Restarts.broker_down(self, down)

    def test_a_dismissal_lost_while_the_hub_is_down_is_sent_after(self):
        self.ha[GARAGE] = "closed"
        self.tick(seconds=1)
        self.broker_down()
        self.tick(seconds=10)
        self.assertTrue(Prefs.get().alert_active, "the hub didn't take it: still pending")
        self.tick(seconds=5)
        self.broker_down(False)
        self.assertEqual(self.dismissals(), [])
        self.tick(seconds=30)
        self.assertEqual(len(self.dismissals()), 1)
        self.assertFalse(Prefs.get().alert_active)
        self.tick(seconds=30)
        self.assertEqual(len(self.dismissals()), 1, "once")

    def test_a_dismissal_pending_over_a_restart_is_sent(self):
        self.ha[GARAGE] = "closed"
        self.tick(seconds=1)
        self.broker_down()
        self.tick(seconds=10)
        self.restart()
        self.broker_down(False)
        self.tick(seconds=5)
        self.assertEqual(len(self.dismissals()), 1)
        self.assertFalse(Prefs.get().alert_active)

    def test_an_expired_pop_up_needs_no_dismissal(self):
        self.ha[GARAGE] = "closed"
        self.tick(seconds=1)
        self.broker_down()
        self.tick(seconds=engine.ALERT_TTL)
        self.broker_down(False)
        self.tick(seconds=5)
        self.assertFalse(Prefs.get().alert_active)
        self.assertEqual(self.dismissals(), [], "it expired on the screens by itself")

    def test_the_dismissal_is_not_held_up_by_a_stalled_speaker(self):
        self.prefs(speakers=[SONOS["id"]])
        started, release = Event(), Event()
        self.addCleanup(release.set)
        real = sound.announce

        def hangs(*a, **kw):
            started.set()
            release.wait(30)
            return real(*a, **kw)

        with patch.object(sound, "announce", hangs):
            self.now += timedelta(minutes=15)
            engine.tick(self.now)                       # the repeat: its announcement hangs
            self.assertTrue(started.wait(10))
            self.ha[GARAGE] = "closed"
            self.now += timedelta(seconds=1)
            engine.tick(self.now)
            self.now += timedelta(seconds=engine.CLOSED_SHOW_S + 1)
            engine.tick(self.now)
            self.assertTrue(delivery["control"].drain(), "the dismissal went out")
            self.assertTrue(delivery.busy("sound"), "the speaker call is still blocked")
            self.assertEqual(len(self.dismissals()), 1)
            engine.collect(self.now)
            self.assertFalse(Prefs.get().alert_active)
            release.set()
        self.assertTrue(delivery.drain())

    def test_a_stale_dismissal_does_not_clear_a_newer_pop_up(self):
        stamp = Prefs.get().alert_pushed_at
        Prefs.objects.update(alert_pushed_at=stamp + timedelta(minutes=1))
        delivery["control"]._results.put(("dismiss", {"ok": True, "stamp": stamp}))
        engine.collect(self.now)
        self.assertTrue(Prefs.get().alert_active)


class SlowDelivery(Hub, TestCase):
    """A speaker call that hangs must not hold up the tick that watches a Close."""

    def test_close_progress_is_seen_while_an_announcement_hangs(self):
        from threading import Event

        from door_watch import closer
        self.door()
        self.prefs(speakers=[SONOS["id"]])
        self.ha.update({GARAGE: "closed", OBSTRUCTION: "off", REFUSED: "off"})
        self.tick()
        self.ha[GARAGE] = "open"
        self.tick()
        release = Event()
        real = sound.announce
        self.addCleanup(release.set)

        def hangs(*a, **kw):
            release.wait(30)
            return real(*a, **kw)

        with patch.object(sound, "announce", hangs):
            self.now += timedelta(minutes=10)
            engine.tick(self.now)
            self.assertTrue(delivery.busy("sound"), "the announcement is still running")
            res, created = closer.request(GARAGE, now=self.now)
            self.assertEqual((res["state"], created), (closer.WAITING, True))
            for state in ("closing", "closed"):
                self.now += timedelta(seconds=2)
                self.ha[GARAGE] = state
                engine.tick(self.now)
            self.assertEqual(closer.current(GARAGE, self.now).state, closer.CLOSED)
            self.assertTrue(delivery.busy())
            release.set()
        self.assertTrue(delivery.drain())
        self.assertEqual(len(self.announces()), 1, "sent once, never replayed")