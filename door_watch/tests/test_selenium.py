"""The pages in a real browser: the Close hold, the pop-up redrawing as doors
close, Settings and Choose doors. With ``DW_SHOTS=<dir>`` every screen is
saved as ``<name>-<width>.png`` for the UX review."""
import os
import pathlib
import time

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import tag
from django.urls import reverse

from door_watch import closer, engine
from door_watch.models import Door, Prefs

from .base import GARAGE, HA_NAMES, OBSTRUCTION, PICK, REFUSED, SIDE, SKI, SONOS, Hub

SHOTS = os.environ.get("DW_SHOTS")
WIDTHS = ((1920, 1080), (1680, 1050), (1440, 900), (1280, 800), (390, 844))
POPUP = (1098, 618)

SMALL = r"""
const out = [];
for (const el of document.querySelectorAll('button, a[href], input:not([type=hidden]), select, [role=button]')) {
  const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
  if (!r.width || !r.height || cs.visibility === 'hidden' || cs.display === 'none' || el.closest('[hidden]')) continue;
  if (el.closest('.navbar, nav')) continue;
  const box = el.closest('label') ? el.closest('label').getBoundingClientRect() : r;
  if (Math.max(r.width, box.width) < 47.5 || Math.max(r.height, box.height) < 47.5)
    out.push((el.textContent.trim() || el.getAttribute('aria-label') || el.outerHTML.slice(0, 60))
             + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
}
return out;
"""
OVERFLOW = "return document.documentElement.scrollWidth - window.innerWidth;"
# Anything inside a door card that pokes out of the card (the page itself may
# hide the spill, as the pop-up does with overflow: hidden).
CARD_SPILL = """
var out = [];
document.querySelectorAll('.dw-card').forEach(function (card) {
  var c = card.getBoundingClientRect();
  card.querySelectorAll('*').forEach(function (el) {
    var r = el.getBoundingClientRect();
    if (r.width && (r.right > c.right + 1 || r.left < c.left - 1))
      out.push((el.className && el.className.baseVal === undefined ? el.className : el.tagName) + ' ' + Math.round(r.right - c.right));
  });
  if (c.right > window.innerWidth + 1) out.push('card ' + Math.round(c.right - window.innerWidth));
});
return out.slice(0, 5);
"""
# The gap between the hub's floating save bar and the last settings card.
BAR_GAP = ("var b = document.getElementById('hst-dirty').getBoundingClientRect(),"
           " cards = document.querySelectorAll('.hst-main .hst-card:not([hidden])'),"
           " last = cards[cards.length - 1].getBoundingClientRect(); return b.top - last.bottom;")
SCROLL_TO_END = ("window.scrollTo(0, document.documentElement.scrollHeight);"
                 "document.querySelectorAll('*').forEach(function (e) { if (e.scrollHeight > e.clientHeight + 4 &&"
                 " /(auto|scroll)/.test(getComputedStyle(e).overflowY)) e.scrollTop = e.scrollHeight; });")
# Every scroll position on the page plus the save bar's box, as one comparable string.
SCROLL_STATE = """
var s = [window.scrollX, window.scrollY];
document.querySelectorAll('*').forEach(function (e) { if (e.scrollTop || e.scrollLeft) s.push(e.scrollTop, e.scrollLeft); });
var b = document.getElementById('hst-dirty');
if (b) { var r = b.getBoundingClientRect(); s.push(r.top, r.left, r.width, r.height, getComputedStyle(b).opacity); }
return s.join(',');
"""
# The volume box: inside the viewport, and the element at its centre is the box (or inside it).
VOLUME_CLEAR = """
var box = document.getElementById('dw-volume'), r = box.getBoundingClientRect();
var inside = r.top >= 0 && r.left >= 0 && r.bottom <= window.innerHeight && r.right <= window.innerWidth;
var hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
return {inside: inside, hit: !!hit && (hit === box || box.contains(hit)),
        at: hit ? (hit.id || hit.className || hit.tagName) + '' : null};
"""
# How many lines the bar's summary takes.
BAR_LINES = """
var s = document.querySelector('#hst-dirty > span'), r = document.createRange(), tops = {};
r.selectNodeContents(s);
Array.prototype.forEach.call(r.getClientRects(), function (c) { tops[Math.round(c.top)] = 1; });
return Object.keys(tops).length;
"""


@tag("selenium")
class Browser(Hub, StaticLiveServerTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from selenium import webdriver

        options = webdriver.ChromeOptions()
        for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--hide-scrollbars",
                    "--force-device-scale-factor=1", "--window-size=1920,1080"):
            options.add_argument(arg)
        options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
        cls.driver = webdriver.Chrome(options=options)

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        from selenium.webdriver.support.ui import WebDriverWait

        self.wait = WebDriverWait(self.driver, 12)
        if self.driver.current_url.startswith("http"):
            self.driver.delete_all_cookies()
        self.problems = []
        self.garage = self.door(ha_name=HA_NAMES[GARAGE], room="Garage")
        self.side = self.door(SIDE, "Side door", ha_name=HA_NAMES[SIDE], room="Garage")
        self.ski = self.door(SKI, "Ski room door", first_min=5, ha_name=HA_NAMES[SKI], room="Ski room")
        self.prefs(speakers=[SONOS["id"]])
        self.ha.update({GARAGE: "closed", SIDE: "off", SKI: "off", OBSTRUCTION: "off", REFUSED: "off"})
        self.tick()

    def tearDown(self):
        self.assertEqual(self.problems, [])
        super().tearDown()

    # --- helpers -------------------------------------------------------------

    def login_admin(self):
        from django.contrib.auth import get_user_model
        from django.test import Client

        c = Client()
        c.force_login(get_user_model().objects.create_user("admin", password="x", is_staff=True))
        self.driver.get(self.live_server_url + "/favicon.ico")
        self.driver.add_cookie({"name": "sessionid", "value": c.cookies["sessionid"].value, "path": "/"})

    def css(self, sel):
        return self.driver.find_element("css selector", sel)

    def text(self):
        return self.css("body").text

    def size(self, w, h):
        self.driver.set_window_size(w, h + 200)
        self.driver.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
            "width": w, "height": h, "deviceScaleFactor": 1, "mobile": w < 600})

    def until(self, cond, what):
        from selenium.common.exceptions import TimeoutException

        try:
            return self.wait.until(cond)
        except TimeoutException:
            raise AssertionError(f"timed out waiting for {what}; page says:\n{self.text()[:1500]}") from None

    def see(self, words):
        self.until(lambda d: words.lower() in self.text().lower(), repr(words))

    def check(self, name, w, full=False, pause=0.4):
        if pause:
            time.sleep(pause)
        small = self.driver.execute_script(SMALL)
        if small:
            self.problems.append(f"{name} @{w}: controls under 48 px: {small}")
        spill = self.driver.execute_script(OVERFLOW)
        if spill > 1:
            self.problems.append(f"{name} @{w}: {spill}px wider than the screen")
        poke = self.driver.execute_script(CARD_SPILL)
        if poke:
            self.problems.append(f"{name} @{w}: sticks out of its card: {poke}")
        errors = [e["message"] for e in self.driver.get_log("browser") if e["level"] == "SEVERE"
                  and "/ws/hub/alerts/" not in e["message"] and "favicon.ico" not in e["message"]]
        if errors:
            self.problems.append(f"{name} @{w}: console errors {errors}")
        if SHOTS:
            pathlib.Path(SHOTS).mkdir(parents=True, exist_ok=True)
            if full:
                # The whole page: grow the viewport by whatever scrolls (the
                # hub's settings scroll inside a pane), shoot, put it back.
                vh = self.driver.execute_script("return window.innerHeight")
                extra = self.driver.execute_script(
                    "var m = document.documentElement.scrollHeight - innerHeight;"
                    "document.querySelectorAll('*').forEach(function (e) {"
                    " var o = getComputedStyle(e).overflowY;"
                    " if ((o === 'auto' || o === 'scroll') && e.scrollHeight - e.clientHeight > m)"
                    "  m = e.scrollHeight - e.clientHeight; });"
                    "return Math.max(0, m);")
                self.size(w, vh + extra)
                time.sleep(0.3)
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"{name}-{w}.png"))
                self.size(w, vh)
            else:
                self.driver.save_screenshot(str(pathlib.Path(SHOTS) / f"{name}-{w}.png"))

    def shoot(self, name, url, expect, sizes=WIDTHS, full=False):
        for w, h in sizes:
            self.size(w, h)
            self.driver.get(self.live_server_url + url)
            self.see(expect)
            self.check(name, w, full=full)

    def px(self, sel):
        return float(self.js("return parseFloat(getComputedStyle(document.querySelector(arguments[0])).fontSize)", sel))

    def assert_bar_clears_the_end(self, name, w):
        """Scrolled to the end, the hub's floating save bar covers nothing."""
        time.sleep(0.4)
        self.js("window.scrollTo(0, document.documentElement.scrollHeight);"
                "document.querySelectorAll('*').forEach(function (e) { if (e.scrollHeight > e.clientHeight + 4 &&"
                " /(auto|scroll)/.test(getComputedStyle(e).overflowY)) e.scrollTop = e.scrollHeight; });")
        time.sleep(0.3)
        gap = self.js(BAR_GAP)
        self.assertGreaterEqual(gap, 8, f"{name} @{w}: the bar covers the last card by {-gap:.0f}px")
        self.check(name, w)

    # --- sleep-free variants: wait on the page's state, not the clock ---------------

    def size_settled(self, w, h):
        """size(), then wait until the page's viewport really is w x h."""
        self.size(w, h)
        self.until(lambda d: self.js("return [window.innerWidth, window.innerHeight]") == [w, h], f"a {w}x{h} viewport")

    def scroll_settled(self, script, *args):
        """Run a scrolling script, then wait until every scroll position and the
        save bar's box read the same twice in a row."""
        self.js(script, *args)
        last = [None]

        def still(d):
            now = self.js(SCROLL_STATE)
            same, last[0] = now == last[0], now
            return same
        self.until(still, "the scroll to settle")

    def assert_bar_clears_the_end_settled(self, name, w):
        """assert_bar_clears_the_end without fixed sleeps."""
        self.scroll_settled(SCROLL_TO_END)
        gap = self.js(BAR_GAP)
        self.assertGreaterEqual(gap, 8, f"{name} @{w}: the bar covers the last card by {-gap:.0f}px")
        self.check(name, w, pause=0)

    def js(self, script, *args):
        return self.driver.execute_script(script, *args)

    def jsclick(self, sel):
        self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'}); arguments[0].click()", self.css(sel))

    def hold(self, sel=".dw-hold", ms=3300):
        from selenium.webdriver.common.action_chains import ActionChains

        btn = self.css(sel)
        ActionChains(self.driver).click_and_hold(btn).pause(ms / 1000).release().perform()

    def open_doors(self, *eids, minutes=10):
        for e in eids:
            self.ha[e] = "on" if e.startswith("binary_sensor.") else "open"
        self.tick()
        if minutes:
            self.tick(minutes=minutes)

    # --- the app page ------------------------------------------------------------

    def test_app_page_shots(self):
        self.shoot("app-all-closed", reverse("door_watch_index"), "All doors are closed.")
        self.assertIn("since 12:00 PM", self.text(), "closed doors say since when")
        self.open_doors(GARAGE, SIDE, minutes=12)
        self.shoot("app-guest-open", reverse("door_watch_index"), "2 doors are open.")
        self.assertIn("Open 12 min", self.text())
        self.assertNotIn("settings", self.text().lower())
        self.login_admin()
        self.shoot("app-admin-open", reverse("door_watch_index"), "Door Alerts settings")
        foot = self.css(".dw-foot").text
        self.assertIn("after the time set for each door, then again while it stays open.", foot)
        self.assertIn("spoken on Kitchen (Sonos), except at night.", foot)
        # Cards keep their own height (align-items: start).
        self.assertEqual(self.js("return getComputedStyle(document.getElementById('dw-list')).alignItems"), "start")

    def test_app_page_short_and_unknown_open_times(self):
        self.ha[GARAGE] = "open"
        self.tick()
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("door_watch_index"))
        self.see("since 12:00 PM")
        self.assertNotIn("Open 0 min", self.text())
        self.assertEqual(self.css(f".dw-card[data-eid='{GARAGE}'] .dw-pill").text, "Open")
        # The app started after the side door opened: it can't know since when.
        self.restart()
        self.ha[SIDE] = "on"
        self.tick()
        self.tick(minutes=12)
        self.shoot("app-unknown-start", reverse("door_watch_index"), "or earlier", sizes=((1920, 1080), (390, 844)))
        self.assertEqual(self.css(f".dw-card[data-eid='{SIDE}'] .dw-pill").text, "Open 12+ min")
        self.assertEqual(self.css(f".dw-card[data-eid='{SIDE}'] .dw-sub").text, "since 12:00 PM or earlier")

    def test_app_page_not_approved(self):
        self.broker.ha_picks.clear()
        engine.reset_caches()
        self.open_doors(GARAGE, minutes=0)
        self.shoot("app-guest-not-approved", reverse("door_watch_index"), "Use the button in the garage.",
                   sizes=((1920, 1080), (390, 844)))
        self.assertTrue(self.css(".dw-hold").get_attribute("disabled"))
        self.assertIn("info", self.css(".dw-msg").get_attribute("class"))
        self.assertNotIn("What it can control", self.text())
        self.assertNotIn("Opens to the outside", self.text())
        self.login_admin()
        self.shoot("app-admin-not-approved", reverse("door_watch_index"), "Go to Door Alerts",
                   sizes=((1920, 1080), (390, 844)))
        self.assertIn("warn", self.css(".dw-msg").get_attribute("class"))
        link = self.css(".dw-msg .dw-link")
        self.assertEqual(link.get_attribute("target"), "_top")
        self.assertGreaterEqual(link.size["height"], 48)
        # The path never wraps inside "Door Alerts".
        self.assertIn("Settings\u00a0\u2192\u00a0Apps\u00a0\u2192\u00a0Door\u00a0Alerts",
                      self.css(".dw-msg span").get_attribute("textContent"))
        self.assertNotIn("Opens to the outside", self.text())

    def _hold_until_closed(self, w, h):
        self.open_doors(GARAGE, minutes=0)
        self.size(w, h)
        self.driver.get(self.live_server_url + reverse("door_watch_index"))
        self.see("since 12:00 PM")
        # A tap isn't a hold: nothing is sent.
        self.css(".dw-hold").click()
        time.sleep(0.5)
        self.assertEqual(self.service_calls, [])
        self.hold()
        self.until(lambda d: len(self.service_calls) == 1, "the close call")
        self.assertEqual(self.service_calls[0]["entity_id"], GARAGE)
        self.see("Sent")
        self.check("app-hold-sent", w)
        self.ha[GARAGE] = "closing"
        self.tick(seconds=2)
        self.see("Closing")
        self.ha[GARAGE] = "closed"
        self.tick(seconds=17)
        self.see("All doors are closed.")
        self.until(lambda d: self.css(".dw-done").is_displayed(), "the closed result")
        self.assertEqual(self.css(".dw-done").text.replace("\n", " "), "Closed 12:00 PM")
        self.assertIn("since 12:00 PM", self.css(f".dw-card[data-eid='{GARAGE}']").text)
        self.check("app-hold-closed", w)
        self.assertEqual(len(self.service_calls), 1)
        # Opened again inside the result's minute: "Closed" goes, Close waits
        # for the door to stop, then comes back.
        self.ha[GARAGE] = "opening"
        self.tick(seconds=2)
        self.until(lambda d: not self.css(".dw-done").is_displayed(), "the Closed result gone")
        self.until(lambda d: "Opening" in self.css(".dw-msg").text, "the hold waits while opening")
        self.assertTrue(self.css(".dw-hold").get_attribute("disabled"))
        self.check("app-reopening", w)
        self.ha[GARAGE] = "open"
        self.tick(seconds=15)
        self.until(lambda d: not self.css(".dw-hold").get_attribute("disabled"), "Close back once open")
        self.assertIn("Close garage door", self.css(".dw-hold").text)
        self.check("app-reopened", w)

    def test_hold_closes_1920(self):
        self._hold_until_closed(1920, 1080)

    def test_hold_closes_390(self):
        self._hold_until_closed(390, 844)

    def _hold_not_moved(self, w, h, reset=False):
        self.open_doors(GARAGE, minutes=0)
        self.size(w, h)
        self.driver.get(self.live_server_url + reverse("door_watch_index"))
        self.see("since 12:00 PM")
        self.hold()
        self.until(lambda d: len(self.service_calls) == 1, "the close call")
        for _ in range(closer.NO_MOVE_S + 2):
            self.tick(seconds=1)
        # On the hold: the short line. The full sentence comes once it resets.
        self.until(lambda d: "Use the button in the garage." in self.css(".dw-hold").text, "the short line on the hold")
        self.assertNotIn("The door didn't move", self.css(".dw-hold").text)
        self.check("app-hold-not-moved", w)
        if w < 600:
            # One short line under "Not closed" at 390.
            lines = self.js("var s = document.querySelector('.dw-hold .sub, .dw-hold [class*=sub]');"
                            "if (!s) return 1; var lh = parseFloat(getComputedStyle(s).lineHeight) || 20;"
                            "return Math.round(s.getBoundingClientRect().height / lh);")
            self.assertLessEqual(lines, 2)
        if reset:
            # After 9 s of red the hold is ready again; the result stays as a
            # line under it, with its time, until the door closes.
            from selenium.webdriver.support.ui import WebDriverWait
            WebDriverWait(self.driver, 20).until(lambda d: "Close garage door" in self.css(".dw-hold").text)
            self.until(lambda d: self.css(".dw-msg").is_displayed(), "the line under the hold")
            self.assertEqual(self.css(".dw-msg b").text, "Not closed \u00b7 12:00 PM")
            self.assertEqual(self.css(".dw-msg span").text, "The door didn't move. Use the button in the garage.")
            self.assertFalse(self.css(".dw-hold").get_attribute("disabled"))
            self.check("app-hold-not-moved-after", w)
            self.ha[GARAGE] = "closed"
            self.tick(seconds=1)
            self.until(lambda d: not self.css(".dw-msg").is_displayed(), "the line clears once it is closed")

    def test_hold_outcome_not_moved_1920(self):
        self._hold_not_moved(1920, 1080, reset=True)

    def test_hold_outcome_not_moved_390(self):
        self._hold_not_moved(390, 844, reset=True)

    def _hold_reversed(self, w, h):
        """It starts down, then goes back up: the failure stays as the line
        under the hold through the reversal, a reload and the door fully open."""
        from selenium.webdriver.support.ui import WebDriverWait

        self.open_doors(GARAGE, minutes=0)
        self.size(w, h)
        self.driver.get(self.live_server_url + reverse("door_watch_index"))
        self.see("since 12:00 PM")
        self.hold()
        self.until(lambda d: len(self.service_calls) == 1, "the close call")
        self.ha[GARAGE] = "closing"
        self.tick(seconds=2)
        self.ha[GARAGE] = "opening"
        self.tick(seconds=1)
        self.until(lambda d: "It went back up." in self.css(".dw-hold").text, "the short line on the hold")
        WebDriverWait(self.driver, 20).until(lambda d: self.css(".dw-msg").is_displayed()
                                             and "went back up" in self.css(".dw-msg").text)
        self.assertEqual(self.css(".dw-msg b").text, "Not closed \u00b7 12:00 PM")
        self.assertEqual(self.css(".dw-msg span").text, "The door stopped and went back up.")
        self.assertTrue(self.css(".dw-hold").get_attribute("disabled"), "Close waits while it goes up")
        self.check("app-reversed-opening", w)
        self.ha[GARAGE] = "open"
        self.tick(seconds=15)
        self.until(lambda d: not self.css(".dw-hold").get_attribute("disabled"), "Close back once open")
        self.assertEqual(self.css(".dw-msg span").text, "The door stopped and went back up.")
        # A reload keeps the line, without replaying the red.
        self.tick(seconds=30)
        self.driver.get(self.live_server_url + reverse("door_watch_index"))
        self.until(lambda d: self.css(".dw-msg").is_displayed(), "the line after a reload")
        self.assertEqual(self.css(".dw-msg b").text, "Not closed \u00b7 12:00 PM")
        self.assertIn("Close garage door", self.css(".dw-hold").text)
        self.check("app-reversed-reload", w)

    def test_hold_outcome_reversed_1920(self):
        self._hold_reversed(1920, 1080)

    def test_hold_outcome_reversed_390(self):
        self._hold_reversed(390, 844)

    # --- the pop-up -----------------------------------------------------------------

    def test_popup_one_door(self):
        self.open_doors(GARAGE)
        self.shoot("popup-one", reverse("door_watch_popup"), "Garage door", sizes=(POPUP, (390, 844)))
        self.size(*POPUP)
        self.driver.get(self.live_server_url + reverse("door_watch_popup"))
        self.see("Garage door")
        for sel in (".dw-pill", ".dw-sub"):
            self.assertGreaterEqual(float(self.js(f"return parseFloat(getComputedStyle(document.querySelector('{sel}')).fontSize)")), 26, sel)

    def test_popup_redraws_as_doors_close(self):
        self.open_doors(GARAGE, SIDE, SKI)
        self.shoot("popup-three", reverse("door_watch_popup"), "Ski room door", sizes=((390, 844), POPUP))
        self.assertEqual(self.js("return document.getElementById('dw-list').dataset.count"), "3")
        sizes = self.js("var c = document.querySelector('.dw-card'), f = function (s) {"
                        " return parseFloat(getComputedStyle(c.querySelector(s)).fontSize); };"
                        "return [f('.dw-nm'), f('.dw-pill'), f('.dw-sub')];")
        self.assertGreaterEqual(sizes[0], 36)
        self.assertGreaterEqual(min(sizes[1:]), 24)
        # The rows fill the pop-up's height.
        gap = self.js("var l = document.getElementById('dw-list').getBoundingClientRect();"
                      "return window.innerHeight - l.bottom;")
        self.assertLess(gap, 40)
        self.ha[SKI] = "off"
        self.tick(seconds=1)
        self.until(lambda d: self.js("return !!document.querySelector('.dw-card.gone')"), "the closed card")
        self.check("popup-one-closed", POPUP[0])
        self.tick(seconds=engine.CLOSED_SHOW_S + 1)
        self.until(lambda d: self.js("return document.getElementById('dw-list').dataset.count") == "2", "two cards")
        self.check("popup-two", POPUP[0])
        self.assertEqual(len(self.pushes()), 1, "redrawn, not pushed again")

    def test_popup_twelve_doors_all_reachable(self):
        """Up to 12 doors may alert; every row and its Close must be reachable."""
        names = []
        for n in range(7):
            eid = f"binary_sensor.door_{n}"
            self.door(eid, f"Door {n + 1}")
            self.ha[eid] = "off"
            names.append(eid)
        for n in range(1, 3):
            eid = f"cover.garage_{n}"
            self.door(eid, f"Garage {n + 1}")
            self.ha[eid] = "closed"
            self.broker.pick(PICK, eid)
        engine.reset_caches()
        self.tick()
        self.open_doors(GARAGE, SIDE, SKI, *names, "cover.garage_1", "cover.garage_2", minutes=10)
        self.size(*POPUP)
        self.driver.get(self.live_server_url + reverse("door_watch_popup"))
        self.until(lambda d: self.js("return document.getElementById('dw-list').dataset.count") == "12", "12 rows")
        self.until(lambda d: self.js("return document.body.classList.contains('dw-more')"), "the fade at the bottom")
        self.assertTrue(self.css(".dw-fade").is_displayed())
        self.check("popup-twelve", POPUP[0])
        holds = [h for h in self.driver.find_elements("css selector", ".dw-act:not([hidden]) .dw-hold")]
        self.assertEqual(len(holds), 3)
        for el in holds + self.driver.find_elements("css selector", ".dw-card"):
            self.js("arguments[0].scrollIntoView({block: 'nearest'})", el)
            r = self.js("var r = arguments[0].getBoundingClientRect(); return [r.top, r.bottom];", el)
            self.assertGreaterEqual(r[0], -1)
            self.assertLessEqual(r[1], POPUP[1] + 1, el.text)
        self.js("var s = document.querySelector('.dw'); s.scrollTop = s.scrollHeight;")
        self.until(lambda d: not self.js("return document.body.classList.contains('dw-more')"), "no fade at the end")
        self.check("popup-twelve-end", POPUP[0])

    def test_popup_not_approved_guest_and_admin(self):
        self.broker.ha_picks.clear()
        engine.reset_caches()
        self.open_doors(GARAGE)
        self.size(*POPUP)
        self.driver.get(self.live_server_url + reverse("door_watch_popup"))
        self.see("Use the button in the garage.")
        self.assertTrue(self.css(".dw-hold").get_attribute("disabled"))
        self.assertGreaterEqual(self.px(".dw-msg b"), 24)
        self.assertGreaterEqual(self.px(".dw-msg span"), 22)
        self.check("popup-not-approved-guest", POPUP[0])
        self.login_admin()
        self.driver.get(self.live_server_url + reverse("door_watch_popup"))
        self.see("Go to Door Alerts")
        self.assertGreaterEqual(self.px(".dw-msg b"), 24, "the Not available heading")
        self.assertGreaterEqual(self.px(".dw-msg span"), 22, "its second line")
        self.check("popup-not-approved-admin", POPUP[0])

    def test_popup_obstructed(self):
        self.open_doors(GARAGE)
        self.size(*POPUP)
        self.driver.get(self.live_server_url + reverse("door_watch_popup"))
        self.see("Garage door")
        self.hold()
        self.until(lambda d: len(self.service_calls) == 1, "the close call")
        self.ha[GARAGE] = "closing"
        self.tick(seconds=2)
        self.ha.update({GARAGE: "opening", OBSTRUCTION: "on"})
        self.tick(seconds=2)
        self.until(lambda d: "Something is in the way." in self.css(".dw-hold").text, "the short line")
        self.assertGreaterEqual(self.px(".dw-hold .sub"), 22, "the result's second line")
        self.check("popup-obstructed", POPUP[0])

    def test_popup_reversed_without_the_sensor(self):
        self.open_doors(GARAGE)
        self.size(*POPUP)
        self.driver.get(self.live_server_url + reverse("door_watch_popup"))
        self.see("Garage door")
        self.hold()
        self.until(lambda d: len(self.service_calls) == 1, "the close call")
        self.ha[GARAGE] = "closing"
        self.tick(seconds=2)
        self.ha[GARAGE] = "opening"
        self.tick(seconds=2)
        self.until(lambda d: "It went back up." in self.css(".dw-hold").text, "the short line")
        self.assertNotIn("doorway", self.text())
        self.assertNotIn("in the way", self.text())
        self.assertGreaterEqual(self.px(".dw-hold .sub"), 22)
        self.check("popup-reversed", POPUP[0])

    # --- settings ------------------------------------------------------------------

    def test_settings_shots(self):
        self.login_admin()
        self.shoot("settings", reverse("door_watch_settings"), "At night", full=True)
        self.assertNotIn(GARAGE, self.text(), "entity ids only under Details for support")
        self.assertIn("In Home Assistant: " + HA_NAMES[GARAGE] + " \u00b7 Garage", self.text())
        # "Shown as" stays on one line at 390.
        label = self.css(f"label[for='d{self.garage.pk}-shown']")
        self.assertLess(label.size["height"], 30)
        # Minute boxes are typed, not spun.
        self.assertEqual(self.js("return getComputedStyle(document.querySelector('.hst-in.num')).appearance"), "textfield")
        self.assertEqual(self.css(".hst-in.num").get_attribute("inputmode"), "numeric")
        # The check icon stays on the line of "Door Alerts can close it." at 390.
        gap = self.js("var p = document.querySelector('.dw-perm.ok'), i = p.querySelector('svg').getBoundingClientRect(),"
                      " s = p.querySelector('span').getBoundingClientRect(); return Math.abs(i.top - s.top);")
        self.assertLess(gap, 12)
        self.assertEqual(self.js("return document.querySelectorAll('.dw-savebar, #hst-dirty').length"
                                 " - document.querySelectorAll('.dw-nobar .dw-savebar').length"), 1,
                         "one save bar")

    def test_settings_save_bar_says_what_changes(self):
        self.login_admin()
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("door_watch_settings"))
        f = self.css(f"#d{self.garage.pk}-first")
        f.clear()
        f.send_keys("5")
        self.until(lambda d: self.css("#hst-dirty").is_displayed(), "the hub's bar")
        self.until(lambda d: self.css("#hst-dirty > span").text == "Garage door: first alert after 5 min (was 10 min)",
                   "the change summary")
        self.check("settings-bar", 1920)
        self.size(390, 844)
        self.check("settings-bar", 390)
        for w, h in ((390, 844), (1920, 1080)):
            self.size(w, h)
            self.assert_bar_clears_the_end(f"settings-bar-end", w)

    def test_settings_save_bar_volume(self):
        """At each width: the bar reads exactly "Announcement volume 60% (was 40%)",
        on one line, and the volume box is in view and not under the bar. No fixed
        sleeps: it waits for the viewport size and for the scroll to settle."""
        summary = "Announcement volume 60% (was 40%)"
        self.login_admin()
        self.size_settled(1920, 1080)
        self.driver.get(self.live_server_url + reverse("door_watch_settings"))
        v = self.css("#dw-volume")
        v.clear()
        v.send_keys("60")
        self.until(lambda d: self.css("#hst-dirty").is_displayed(), "the hub's bar")
        for w, h in ((1920, 1080), (390, 844)):
            self.size_settled(w, h)
            self.scroll_settled("document.getElementById('dw-volume').scrollIntoView({block: 'center'})")
            bar = self.css("#hst-dirty > span")
            self.assertTrue(bar.is_displayed(), f"@{w}: the bar is shown")
            self.assertEqual(bar.text, summary, f"@{w}: the bar's text")
            self.assertEqual(self.js(BAR_LINES), 1, f"@{w}: the summary wraps")
            clear = self.js(VOLUME_CLEAR)
            self.assertTrue(clear["inside"], f"@{w}: the volume box is outside the viewport")
            self.assertTrue(clear["hit"], f"@{w}: the volume box is covered by {clear['at']}")
            self.check("settings-bar-volume", w, pause=0)
            self.assert_bar_clears_the_end_settled("settings-bar-volume-end", w)

    def test_settings_no_speaker_warning(self):
        self.prefs(speakers=[])
        self.login_admin()
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("door_watch_settings"))
        self.see("Nothing will be spoken until you pick a speaker.")
        self.jsclick(f"input[name=speakers][value='{SONOS['id']}']")
        self.see("If none is picked, nothing is spoken.")

    def test_settings_save(self):
        self.login_admin()
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("door_watch_settings"))
        f = self.css(f"#d{self.side.pk}-first")
        f.clear()
        f.send_keys("7")
        self.jsclick("input[name=night_sound][value=none]")
        self.until(lambda d: self.css("#hst-dirty").is_displayed(), "the hub's bar")
        self.driver.execute_script("document.querySelector('#hst-dirty [data-act=save]').click()")
        # The hub's settings layout drops ?saved=1 for a toast; wait on the data.
        self.until(lambda d: Prefs.get().night_sound == "none", "the save")
        self.side.refresh_from_db()
        self.assertEqual(self.side.first_min, 7)

    def test_settings_test_sound(self):
        self.login_admin()
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("door_watch_settings"))
        self.jsclick("#dw-test")
        self.until(lambda d: self.css("#dw-test").text == "\u2713 Played on 2 wall screens", "the result on the button")
        self.assertEqual(self.css("#dw-test-out").text, "", "success: the button and the toast say it")
        self.until(lambda d: "Played on 2 wall screens" in self.js(
            "return Array.from(document.querySelectorAll('.bdh-toast')).map(function (t) { return t.textContent; }).join('|')"),
            "the toast")
        self.assertNotRegex(self.js("return document.querySelector('.bdh-toast').textContent"), "[\u2713\u2715]",
                            "the toast has its own icon: no second mark")
        self.check("settings-test-sound", 1920)
        self.assertTrue(self.plays()[0]["night"])
        from .base import SCREEN, SCREEN2
        self.broker.speakers = [dict(SCREEN), dict(SCREEN2, online=False), dict(SONOS)]
        self.until(lambda d: self.css("#dw-test").is_enabled(), "the button back")
        self.jsclick("#dw-test")
        self.until(lambda d: self.css("#dw-test").text == "\u2715 Not played on Mud room screen", "the offline result")
        self.assertEqual(self.css("#dw-test-out").text, "It's offline. Played on Lodge screen.", "only the detail")
        self.check("settings-test-sound-offline", 1920)
        from selenium.webdriver.support.ui import WebDriverWait
        WebDriverWait(self.driver, 15).until(lambda d: self.css("#dw-test").text == "Play the night chime")

    # --- choose doors -----------------------------------------------------------------

    def ha_doors(self):
        inst = self.broker._default_instance()
        self.broker.ha_states[inst] = [
            {"entity_id": GARAGE, "state": "closed", "attributes": {"device_class": "garage",
                                                                      "friendly_name": HA_NAMES[GARAGE]}},
            {"entity_id": SIDE, "state": "off", "attributes": {"device_class": "door",
                                                               "friendly_name": HA_NAMES[SIDE]}},
            {"entity_id": SKI, "state": "off", "attributes": {"device_class": "door",
                                                              "friendly_name": HA_NAMES[SKI]}},
            {"entity_id": "binary_sensor.front_door", "state": "off",
             "attributes": {"device_class": "door", "friendly_name": "Front Door Contact"}},
        ]
        self.broker.registry = {"entities": [{"entity_id": GARAGE, "area_id": "garage"},
                                             {"entity_id": SIDE, "area_id": "garage"}],
                                "devices": [], "areas": [{"area_id": "garage", "name": "Garage"}]}

    def test_choose_doors(self):
        self.ha_doors()
        self.login_admin()
        self.shoot("choose", reverse("door_watch_choose"), "Front Door Contact")
        self.assertIn("Garage door opener", self.text())
        self.assertIn("Door sensor", self.text())
        self.assertNotIn("Door opener", self.text().replace("Garage door opener", ""))
        self.size(1920, 1080)
        self.driver.get(self.live_server_url + reverse("door_watch_choose"))
        self.see("Front Door Contact")
        self.jsclick("input[value='binary_sensor.front_door']")
        self.until(lambda d: self.css("#hst-dirty > span").text == "Adds Front Door Contact", "the summary")
        self.check("choose-bar", 1920)
        self.size(390, 844)
        self.assert_bar_clears_the_end("choose-bar-end", 390)
        self.size(1920, 1080)
        self.jsclick(f"input[value='{SKI}']")
        self.until(lambda d: self.css("#hst-dirty > span").text == "3 doors chosen: adds 1, removes 1", "the summary")
        self.jsclick(f"input[value='{SIDE}']")
        self.until(lambda d: self.css("#hst-dirty > span").text == "2 doors chosen (was 3)", "the summary")
        self.jsclick(f"input[value='{SIDE}']")
        self.driver.execute_script("document.querySelector('#hst-dirty [data-act=save]').click()")
        self.until(lambda d: Door.objects.filter(entity_id="binary_sensor.front_door").exists(), "the save")
        self.assertEqual(set(Door.objects.values_list("entity_id", flat=True)),
                         {GARAGE, SIDE, "binary_sensor.front_door"})

    def test_choose_doors_error_state_cannot_save(self):
        """HA down: no list and no Save. Saving from here used to wipe every door."""
        self.broker.on("ha.get_all_states", lambda p: (_ for _ in ()).throw(RuntimeError("down")))
        self.login_admin()
        self.shoot("choose-error", reverse("door_watch_choose"), "Your chosen doors haven\u2019t changed",
                   sizes=((1920, 1080), (390, 844)))
        self.assertEqual(self.driver.find_elements("css selector", "[data-save]"), [])
        self.assertTrue(self.css(".dw-err svg").is_displayed(), "the red cross")
        self.assertEqual([b.text for b in self.driver.find_elements("css selector", ".dw-retry .hst-btn")], ["Try again", "Back"])
        self.assertEqual(Door.objects.count(), 3)