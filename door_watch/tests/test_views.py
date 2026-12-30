"""Pages, admin-only routes, settings, Choose doors, sound and the worker."""
import json
from unittest.mock import patch

from bdh_sdk.testing import FakeBroker
from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from door_watch import engine, pages, sound, views, worker
from door_watch.models import NIGHT_NONE, Door, Opening, Prefs

from .base import GARAGE, OBSTRUCTION, REFUSED, SCREEN, SCREEN2, SIDE, SKI, SONOS, Hub

ADMIN_GETS = ("door_watch_settings", "door_watch_choose", "door_watch_candidates")
ADMIN_POSTS = ("door_watch_settings", "door_watch_choose", "door_watch_test_sound")


def admin_client():
    c = Client()
    user = get_user_model().objects.filter(username="admin").first() or \
        get_user_model().objects.create_user("admin", password="x", is_staff=True)
    c.force_login(user)
    return c


class AdminOnly(Hub, TestCase):
    def test_guests_get_403_on_every_admin_route(self):
        guest = Client()
        for name in ADMIN_GETS:
            self.assertEqual(guest.get(reverse(name)).status_code, 403, name)
        for name in ADMIN_POSTS:
            self.assertEqual(guest.post(reverse(name), {"loaded": "1", "chosen": json.dumps([GARAGE])}).status_code,
                             403, name)
        self.assertFalse(Door.objects.exists())
        self.assertEqual(self.plays(), [])
        self.assertEqual(self.broker.ops("ha.get_all_states"), [], "no broad discovery for guests")

    def test_a_staff_user_in_guest_mode_is_a_guest(self):
        """In the container the hub's signed identity says the mode."""
        rf = RequestFactory()
        user = get_user_model().objects.create_user("admin", password="x", is_staff=True)
        for view in (views.settings_page, views.choose, views.candidates):
            req = rf.get("/")
            req.user, req.bdh_mode = user, "guest"
            self.assertEqual(view(req).status_code, 403)
        req = rf.post("/")
        req.user, req.bdh_mode = user, "guest"
        self.assertEqual(views.test_sound(req).status_code, 403)

    def test_guest_page_has_no_admin_links(self):
        self.door()
        self.ha[GARAGE] = "open"
        self.tick()
        html = Client().get(reverse("door_watch_index")).content.decode()
        self.assertNotIn(reverse("door_watch_settings"), html)
        self.assertNotIn(engine.HUB_MANAGE, html)
        html = admin_client().get(reverse("door_watch_index")).content.decode()
        self.assertIn(reverse("door_watch_settings"), html)


class Pages(Hub, TestCase):
    def setUp(self):
        super().setUp()
        self.door()
        self.door(SIDE, "Side door")
        self.ha.update({GARAGE: "closed", SIDE: "off", OBSTRUCTION: "off", REFUSED: "off"})
        self.tick()

    def test_state_and_tile(self):
        self.assertEqual(pages.tile_status(), ("All closed", "on"))
        self.ha[GARAGE] = "open"
        self.tick()
        st = Client().get(reverse("door_watch_state")).json()
        self.assertEqual(st["lead"], "1 door is open.")
        row = next(r for r in st["doors"] if r["entity_id"] == GARAGE)
        self.assertEqual(row["pill"]["word"], "Open", "under a minute: no \"Open 0 min\"")
        self.assertEqual(row["sub"], "since 12:00 PM")
        self.assertTrue(row["hold"]["enabled"])
        self.tick(minutes=7)
        row = next(r for r in Client().get(reverse("door_watch_state")).json()["doors"] if r["entity_id"] == GARAGE)
        self.assertEqual((row["pill"]["word"], row["sub"]), ("Open 7 min", "since 12:00 PM"))
        side = next(r for r in Client().get(reverse("door_watch_state")).json()["doors"] if r["entity_id"] == SIDE)
        self.assertEqual(side["sub"], "since 12:00 PM", "closed doors say since when too")
        self.assertEqual(pages.tile_status(), ("Garage door open", "warn"))
        self.ha[SIDE] = "on"
        self.tick()
        self.assertEqual(pages.tile_status(), ("2 doors open", "warn"))

    def test_unapproved_garage_door(self):
        self.broker.ha_picks.clear()
        self.ha[GARAGE] = "open"
        self.tick()
        engine.reset_caches()
        self.tick()
        guest = next(r for r in Client().get(reverse("door_watch_state")).json()["doors"] if r["entity_id"] == GARAGE)
        self.assertEqual(guest["hold"], {"enabled": False, "tone": "info", "label": "Not available",
                                         "sub": "Use the button in the garage."})
        admin = next(r for r in admin_client().get(reverse("door_watch_state")).json()["doors"]
                     if r["entity_id"] == GARAGE)
        self.assertEqual(admin["hold"]["tone"], "warn")
        self.assertEqual(admin["hold"]["sub"], "Allow closing under \u201cWhat\u00a0it\u00a0can\u00a0control\u201d in "
                                               "Settings\u00a0\u2192\u00a0Apps\u00a0\u2192\u00a0Door\u00a0Alerts.")
        self.assertEqual(admin["hold"]["link"], engine.HUB_MANAGE)
        self.assertEqual(admin["hold"]["link_text"], "Go to Door Alerts\u00a0\u203a")
        # The settings hint lives in Settings only, never on the app page.
        for c in (Client(), admin_client()):
            self.assertNotContains(c.get(reverse("door_watch_index")), "Opens to the outside")
        # A Close POST answers in the same words, per viewer.
        g = Client().post(reverse("door_watch_close"), json.dumps({"entity_id": GARAGE}),
                          content_type="application/json").json()["attempt"]
        self.assertEqual((g["tone"], g["sub"]), ("info", "Use the button in the garage."))
        a = admin_client().post(reverse("door_watch_close"), json.dumps({"entity_id": GARAGE}),
                                content_type="application/json").json()["attempt"]
        self.assertEqual((a["tone"], a["link"]), ("warn", engine.HUB_MANAGE))
        self.assertEqual(self.broker.ops("ha.call_service"), [])

    def test_stale_read_shows_last_seen(self):
        self.ha[GARAGE] = "open"
        self.tick()
        self.ha_down = True
        self.tick(minutes=2)
        with patch.object(pages.doors, "fresh", lambda **kw: pages.doors.cache.snapshot()):
            st = pages.page_state(now=self.now)
        self.assertTrue(st["stale"])
        row = next(r for r in st["doors"] if r["entity_id"] == GARAGE)
        self.assertEqual(row["pill"]["icon"], "clock")
        self.assertEqual(row["sub"], "last seen 12:00 PM")
        self.assertFalse(row["hold"]["enabled"])

    def test_popup_lists_alerting_doors_only(self):
        self.ha[GARAGE] = "open"
        self.tick()
        r = Client().get(reverse("door_watch_popup_state")).json()
        self.assertTrue(r["empty"])
        self.tick(minutes=10)
        r = Client().get(reverse("door_watch_popup_state")).json()
        self.assertEqual([d["entity_id"] for d in r["doors"]], [GARAGE])
        self.assertEqual(Client().get(reverse("door_watch_popup")).status_code, 200)

    def test_popup_assets_exist_where_it_runs(self):
        from django.contrib.staticfiles import finders

        html = Client().get(reverse("door_watch_popup")).content.decode()
        p = views.sdk_static()
        self.assertIn(f"{p}hold.js", html)
        for name in ("hold.js", "hold.css"):
            self.assertTrue(finders.find(p + name), p + name)


class Settings(Hub, TestCase):
    def setUp(self):
        super().setUp()
        self.garage = self.door()
        self.side = self.door(SIDE, "Side door")
        self.c = admin_client()

    def form(self, **over):
        data = {"volume": "40", "night_sound": "chime", "phones": "1", "speakers": [SONOS["id"]]}
        for d in (self.garage, self.side):
            data.update({f"d{d.pk}-shown": d.shown_as, f"d{d.pk}-first": "10", f"d{d.pk}-repeat": "15",
                         f"d{d.pk}-on": "1"})
        data.update(over)
        return data

    def test_page_renders(self):
        r = self.c.get(reverse("door_watch_settings"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Garage door")

    def test_no_entity_ids_outside_details_for_support(self):
        Door.objects.filter(pk=self.garage.pk).update(ha_name="ratgdov2.5i 0a1b2c Door", room="Garage")
        html = self.c.get(reverse("door_watch_settings")).content.decode()
        self.assertIn("In Home Assistant: ratgdov2.5i 0a1b2c Door &middot; Garage", html)
        before, _, support = html.partition("Details for support")
        self.assertTrue(support, "has a Details for support section")
        for eid in (GARAGE, SIDE):
            self.assertNotIn(">" + eid, before.replace("data-door=\"" + eid, ""), eid)
            self.assertIn(eid, support)
        self.assertNotIn("The pop-up can close it", html)
        self.assertNotIn("half the", html)

    def test_help_texts(self):
        html = self.c.get(reverse("door_watch_settings")).content.decode()
        self.assertIn("Nothing is spoken at night: from &ldquo;Dark&nbsp;from&rdquo; to &ldquo;Dark&nbsp;until&rdquo;", html)
        self.assertIn("The pop-up still shows at night. Choose what the wall screens play with it.", html)
        self.assertIn("Plays at 30% volume, or quieter if the screen&rsquo;s &ldquo;Pop-up\u00a0sound\u00a0volume&rdquo; "
                      "in Settings\u00a0\u2192\u00a0Display is lower.", html)
        self.assertIn("in Settings\u00a0\u2192\u00a0Display when", html, "built with the path helper")
        self.assertEqual(html.count("class=\"dw-savebar\""), 1, "one save bar of its own")

    def test_volume_label_covers_every_speaker(self):
        # The volume is the cap for every picked daytime speaker, wall screen included,
        # so its label and help must not say it is for Sonos only.
        html = self.c.get(reverse("door_watch_settings")).content.decode()
        self.assertIn('<label for="dw-volume">Announcement volume</label>', html)
        self.assertIn("Applies to each speaker picked above, wall screens too.", html)
        self.assertIn("'Announcement volume ' +", html, "the save bar's change summary uses the same name")
        for sonos_only in ("Sonos volume", "Sonos speakers", "For the Sonos"):
            self.assertNotIn(sonos_only, html)
        self.assertEqual(Prefs.get().volume, 40, "same setting, same default")

    def test_save(self):
        r = self.c.post(reverse("door_watch_settings"), self.form(**{
            f"d{self.side.pk}-first": "5", f"d{self.side.pk}-repeat": "30", f"d{self.side.pk}-shown": "Mud room door",
            "night_sound": NIGHT_NONE, "volume": "55"}))
        self.assertEqual(r.status_code, 302)
        self.side.refresh_from_db()
        self.assertEqual((self.side.shown_as, self.side.first_min, self.side.repeat_min), ("Mud room door", 5, 30))
        p = Prefs.get()
        self.assertEqual((p.night_sound, p.volume, p.phones, p.speakers), (NIGHT_NONE, 55, True, [SONOS["id"]]))

    def test_bad_values_save_nothing(self):
        r = self.c.post(reverse("door_watch_settings"), self.form(**{f"d{self.side.pk}-first": "0",
                                                                     f"d{self.side.pk}-shown": ""}))
        self.assertEqual(r.status_code, 200)
        self.side.refresh_from_db()
        self.assertEqual(self.side.first_min, 10)
        self.assertEqual(self.side.shown_as, "Side door")

    def test_speakers_not_offered_are_dropped(self):
        self.c.post(reverse("door_watch_settings"), self.form(speakers=[SONOS["id"], "sonos:nowhere"]))
        self.assertEqual(Prefs.get().speakers, [SONOS["id"]])

    def test_changed_first_time_moves_a_waiting_deadline(self):
        self.ha.update({GARAGE: "closed", SIDE: "off"})
        self.tick()
        self.ha[SIDE] = "on"
        self.tick()
        self.c.post(reverse("door_watch_settings"), self.form(**{f"d{self.side.pk}-first": "3"}))
        self.tick(minutes=3)
        self.assertEqual(len(self.pushes()), 1)

    def test_turning_a_door_off_ends_its_opening(self):
        self.ha.update({GARAGE: "closed", SIDE: "off"})
        self.tick()
        self.ha[SIDE] = "on"
        self.tick()
        form = self.form()
        del form[f"d{self.side.pk}-on"]
        self.c.post(reverse("door_watch_settings"), form)
        self.assertEqual(Opening.objects.get(entity_id=SIDE).closed_why, "disabled")
        self.tick(minutes=20)
        self.assertEqual(self.pushes(), [])


class ChooseDoors(Hub, TestCase):
    def setUp(self):
        super().setUp()
        inst = self.broker._default_instance()
        self.broker.ha_states[inst] = [
            {"entity_id": GARAGE, "state": "closed",
             "attributes": {"device_class": "garage", "friendly_name": "ratgdov2.5i 0a1b2c Door"}},
            {"entity_id": OBSTRUCTION, "state": "off",
             "attributes": {"device_class": "problem", "friendly_name": "Obstruction"}},
            {"entity_id": SIDE, "state": "off",
             "attributes": {"device_class": "door", "friendly_name": "Garage Side Door Contact"}},
            {"entity_id": SKI, "state": "on",
             "attributes": {"device_class": "door", "friendly_name": "Ski Room to Garage Contact"}},
            {"entity_id": "light.kitchen", "state": "on", "attributes": {}},
        ]
        self.broker.registry = {
            "entities": [{"entity_id": GARAGE, "device_id": "rat"}, {"entity_id": OBSTRUCTION, "device_id": "rat"},
                         {"entity_id": REFUSED, "device_id": "rat"}, {"entity_id": SIDE, "area_id": "garage"}],
            "devices": [{"id": "rat", "area_id": "garage"}],
            "areas": [{"area_id": "garage", "name": "Garage"}],
        }
        self.c = admin_client()

    def test_candidates(self):
        found = {c["entity_id"]: c for c in self.c.get(reverse("door_watch_candidates")).json()["doors"]}
        self.assertEqual(set(found), {GARAGE, SIDE, SKI})
        self.assertEqual(found[GARAGE]["kind"], "cover")
        self.assertEqual(found[GARAGE]["obstruction"], OBSTRUCTION)

    def test_type_lines(self):
        html = self.c.get(reverse("door_watch_choose")).content.decode()
        self.assertIn("ratgdov2.5i 0a1b2c Door<small>Garage door opener</small>", html)
        self.assertIn("Garage Side Door Contact<small>Door sensor</small>", html)
        self.assertIn("Ski Room to Garage Contact<small>Door sensor</small>", html)
        self.assertNotIn("Contact<small>Door opener", html)

    def test_choose_saves_and_removes(self):
        r = self.c.post(reverse("door_watch_choose"), {"loaded": "1", "chosen": json.dumps([GARAGE, SIDE])})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(set(Door.objects.values_list("entity_id", flat=True)), {GARAGE, SIDE})
        self.assertEqual(Door.objects.get(entity_id=SIDE).shown_as, "Garage Side Door")
        self.assertEqual(Door.objects.get(entity_id=GARAGE).obstruction_eid, OBSTRUCTION)
        self.c.post(reverse("door_watch_choose"), {"loaded": "1", "chosen": json.dumps([SIDE, "light.kitchen"])})
        self.assertEqual(list(Door.objects.values_list("entity_id", flat=True)), [SIDE])

    def test_deliberate_remove_all_from_a_loaded_list(self):
        Door.objects.create(entity_id=SIDE, kind="contact", shown_as="Side")
        r = self.c.post(reverse("door_watch_choose"), {"loaded": "1", "chosen": "[]"})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Door.objects.exists())

    def test_a_post_without_a_loaded_list_changes_nothing(self):
        """The error page had a Save; if HA came back before it was pressed,
        an empty list wiped every door."""
        Door.objects.create(entity_id=SIDE, kind="contact", shown_as="Side")
        for data in ({"chosen": "[]"}, {"loaded": "1"}, {}, {"loaded": "0", "chosen": "[]"}):
            r = self.c.post(reverse("door_watch_choose"), data)
            self.assertEqual(r.status_code, 400, data)
            self.assertContains(r, "Nothing was changed", status_code=400)
        self.assertEqual(list(Door.objects.values_list("entity_id", flat=True)), [SIDE])

    def test_error_state_has_nothing_to_save(self):
        Door.objects.create(entity_id=SIDE, kind="contact", shown_as="Side")
        self.broker.on("ha.get_all_states", lambda p: (_ for _ in ()).throw(FakeBroker.Error("x", "x", 503)))
        html = self.c.get(reverse("door_watch_choose")).content.decode()
        self.assertIn("so the door list can\u2019t load. Your chosen doors haven\u2019t changed.", html)
        self.assertNotIn("data-save>", html)
        self.assertNotIn("data-save disabled", html)
        self.assertNotIn("name=\"loaded\"", html)
        self.assertNotIn("id=\"dw-choose\"", html)

    def test_ha_down_changes_nothing(self):
        Door.objects.create(entity_id=SIDE, kind="contact", shown_as="Side")
        self.broker.on("ha.get_all_states", lambda p: (_ for _ in ()).throw(FakeBroker.Error("x", "x", 503)))
        r = self.c.post(reverse("door_watch_choose"), {"loaded": "1", "chosen": "[]"})
        self.assertEqual(r.status_code, 503)
        self.assertTrue(Door.objects.exists())

    def test_reads_are_scoped_to_the_chosen_doors(self):
        Door.objects.create(entity_id=SIDE, kind="contact", shown_as="Side")
        self.ha[SIDE] = "off"
        self.tick()
        reads = self.broker.ops("ha.get_entity_states")
        self.assertEqual([r["entity_ids"] for r in reads], [[SIDE]])
        self.assertEqual(self.broker.ops("ha.get_all_states"), [])


class Sound(Hub, TestCase):
    def setUp(self):
        super().setUp()
        self.door()
        self.prefs(speakers=[SONOS["id"], SCREEN["id"]], volume=60)
        self.ha[GARAGE] = "closed"
        self.tick()
        self.ha[GARAGE] = "open"
        self.tick()

    def test_night_chime_on_every_wall_screen_only(self):
        self.night()
        self.tick(minutes=10)
        self.assertEqual(len(self.pushes()), 1, "the pop-up still shows at night")
        self.assertEqual(self.announces(), [], "nothing spoken at night")
        [play] = self.plays()
        self.assertEqual(play["speakers"], [SCREEN["id"], SCREEN2["id"]], "every wall screen, never Sonos")
        self.assertEqual(play["volume"], 30)
        self.assertTrue(play["night"])
        self.assertEqual(self.pushes()[0]["sound"], "none")

    def test_no_sound_at_night(self):
        self.night()
        self.prefs(night_sound=NIGHT_NONE)
        self.tick(minutes=10)
        self.assertEqual(self.plays(), [])
        self.assertEqual(self.announces(), [])

    def test_no_wall_screens_plays_nothing(self):
        self.night()
        self.broker.speakers = [dict(SONOS)]
        self.tick(minutes=10)
        self.assertEqual(self.plays(), [])
        self.assertEqual(self.announces(), [], "no fallback to Sonos")

    def test_speaker_list_unreadable_plays_nothing(self):
        self.night()
        self.broker.on("speakers.devices", lambda p: (_ for _ in ()).throw(FakeBroker.Error("x", "x", 503)))
        self.tick(minutes=10)
        self.assertEqual(self.plays(), [])
        self.assertEqual(self.announces(), [])

    def test_quiet_hours_unknown_is_night(self):
        self.broker.on("hub.quiet_hours", lambda p: (_ for _ in ()).throw(
            FakeBroker.Error("unavailable", "x", 503)))
        self.tick(minutes=10)
        self.assertEqual(self.announces(), [])
        self.assertEqual(len(self.plays()), 1)

    def test_quiet_hours_boundary(self):
        self.tick(minutes=10)
        self.night()
        self.tick(minutes=15)
        self.night(False)
        self.tick(minutes=15)
        self.assertEqual([a["message"] for a in self.announces()],
                         ["The garage door has been left open.", "The garage door is still open."])
        self.assertEqual([a["volume"] for a in self.announces()], [60, 60])
        self.assertEqual(len(self.plays()), 1)
        self.assertEqual(self.plays()[0]["volume"], 30)

    def test_day_announce_goes_to_the_picked_speakers(self):
        self.tick(minutes=10)
        [a] = self.announces()
        self.assertEqual(a["speakers"], [SONOS["id"], SCREEN["id"]])
        self.assertTrue(a["respect_quiet_hours"])
        self.assertEqual(self.plays(), [])

    def test_test_sound_is_the_night_chime_and_admin_only(self):
        url = reverse("door_watch_test_sound")
        self.assertEqual(Client().post(url).status_code, 403)
        c = Client(enforce_csrf_checks=True)
        c.force_login(get_user_model().objects.create_user("admin", password="x", is_staff=True))
        self.assertEqual(c.post(url).status_code, 403, "CSRF")
        r = admin_client_for(self).post(url)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["screens"], 2)
        [play] = self.plays()
        self.assertEqual((play["speakers"], play["volume"], play["night"]), ([SCREEN["id"], SCREEN2["id"]], 30, True))

    def test_test_sound_says_where_it_played_and_where_not(self):
        url = reverse("door_watch_test_sound")
        get_user_model().objects.create_user("admin", password="x", is_staff=True)
        j = admin_client_for(self).post(url).json()
        self.assertEqual((j["ok"], j["label"], j["sub"]), (True, "Played on 2 wall screens", ""))
        self.broker.speakers = [dict(SCREEN), dict(SCREEN2, online=False), dict(SONOS)]
        j = admin_client_for(self).post(url).json()
        self.assertEqual((j["ok"], j["label"]), (False, "Not played on Mud room screen"))
        self.assertTrue(j["sub"].startswith("It's offline."), j["sub"])
        self.assertIn("Played on Lodge screen.", j["sub"])
        self.broker.speakers = [dict(SCREEN, online=False), dict(SCREEN2, online=False)]
        j = admin_client_for(self).post(url).json()
        self.assertEqual((j["label"], j["sub"]), ("Not played on Lodge screen and Mud room screen", "They're offline."))
        self.prefs(night_sound="none")
        j = admin_client_for(self).post(url).json()
        self.assertEqual((j["ok"], j["sub"]), (False, "At night is set to No sound."))
        self.assertEqual(len(self.plays()), 3, "No sound plays nothing")

    def test_sentences(self):
        self.assertEqual(sound.sentence(["Garage door"], True), "The garage door has been left open.")
        self.assertEqual(sound.sentence(["Garage door", "Side door"], False), "The garage door and the side door are open.")
        self.assertEqual(sound.sentence(["a"] * 12, False), "Several doors are open.")


def admin_client_for(test):
    c = Client()
    c.force_login(get_user_model().objects.get(username="admin"))
    return c


class Worker(Hub, TestCase):
    def test_survives_errors(self):
        with patch.object(engine, "tick", side_effect=RuntimeError("broker gone")):
            self.assertFalse(worker.run_once())
        self.assertTrue(worker.run_once())

    def test_only_in_the_server(self):
        self.assertFalse(worker.is_server(["manage.py", "test"]))
        self.assertFalse(worker.is_server(["manage.py", "migrate"]))
        self.assertTrue(worker.is_server(["/usr/lib/python3/site-packages/bdh_sdk/runtime/__main__.py"]))
