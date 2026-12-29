"""Settings served by the app itself (the SDK runtime), not inside the hub
checkout: exactly one save bar, and it says what changes.

Runs only under the runtime's settings::

    DJANGO_SETTINGS_MODULE=bdh_sdk.runtime.settings BDH_APP_ID=door_watch \\
    BDH_APP_TOKEN=<any> BDH_DATA_DIR=<tmp dir> django-admin test door_watch.tests.test_appmode

The browser talks to a small proxy that signs every request as the hub would
(an admin's identity), then forwards it to the live server.
"""
import http.client
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from django.conf import settings
from django.test import tag
from django.urls import reverse

from . import test_selenium as ts

ADMIN = {"u": "admin", "n": "Admin", "staff": True, "mode": "admin", "uid": 1}
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authenticate",
       "proxy-authorization", "content-length"}


def _proxy(target, token, identity):
    from bdh_sdk.identity import signed_headers

    host, port = target

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _go(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP and not k.lower().startswith("x-bdh-")}
            headers.update(signed_headers(token, self.command, self.path, identity))
            conn = http.client.HTTPConnection(host, port, timeout=30)
            conn.request(self.command, self.path, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
            self.send_response(r.status, r.reason)
            for k, v in r.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            conn.close()

        do_GET = do_POST = do_HEAD = _go

    srv = ThreadingHTTPServer(("localhost", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@tag("selenium")
class AppMode(ts.Browser):
    @classmethod
    def setUpClass(cls):
        if settings.ROOT_URLCONF != "bdh_sdk.runtime.urls":
            raise unittest.SkipTest("app-mode shots run under bdh_sdk.runtime.settings only")
        super().setUpClass()
        u = urlsplit(cls.live_server_url)
        cls.proxy = _proxy((u.hostname, u.port), os.environ.get("BDH_APP_TOKEN", ""), ADMIN)
        cls.via = f"http://localhost:{cls.proxy.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.proxy.shutdown()
        super().tearDownClass()

    def open(self, url, w, h):
        self.size(w, h)
        self.driver.get(self.via + url)

    def test_appmode_settings_save_bar(self):
        for w, h in ((1920, 1080), (390, 844)):
            self.open(reverse("door_watch_settings"), w, h)
            self.see("At night")
            bars = self.js("return Array.from(document.querySelectorAll('.dw-savebar, #hst-dirty'))"
                           ".filter(function (b) { return b.offsetParent !== null; }).length")
            self.assertEqual(bars, 1, "one save bar, the page's own")
            self.assertEqual(self.css(".dw-savebar .dw-sum").text, "", "no change: nothing but the disabled Save")
            self.assertFalse(self.css(".dw-savebar [data-save]").is_enabled())
            f = self.css(f"#d{self.garage.pk}-first")
            f.clear()
            f.send_keys("5")
            self.until(lambda d: self.css(".dw-savebar .dw-sum").text ==
                       "Garage door: first alert after 5 min (was 10 min)", "the change summary")
            self.assertTrue(self.css(".dw-savebar [data-save]").is_enabled())
            # Nothing shows through the bar's text: it sits below the bar's 16 px fade.
            gap = self.js("var s = document.querySelector('.dw-savebar .dw-sum').getBoundingClientRect(),"
                          " b = document.querySelector('.dw-savebar').getBoundingClientRect(); return s.top - b.top;")
            self.assertGreaterEqual(gap, 16, f"@{w}: the change text sits on the bar's solid part")
            self.assertEqual(self.css(".dw-savebar a").text, "Discard", "the same word as the hub's bar")
            self.to_end()
            self.check("settings-appmode-bar", w)

    def test_appmode_choose_save_bar(self):
        ts.Browser.ha_doors(self)
        self.open(reverse("door_watch_choose"), 1920, 1080)
        self.see("Front Door Contact")
        self.jsclick("input[value='binary_sensor.front_door']")
        self.until(lambda d: self.css("#dw-count").text == "Adds Front Door Contact", "the summary")
        bars = self.js("return Array.from(document.querySelectorAll('.dw-savebar, #hst-dirty'))"
                       ".filter(function (b) { return b.offsetParent !== null; }).length")
        self.assertEqual(bars, 1)
        self.assertEqual(self.css(".dw-savebar a").text, "Discard")
        self.to_end()
        self.check("choose-appmode-bar", 1920)

    def to_end(self):
        """Scrolled to the end: the SDK's "more below" chevron has gone and the
        bar covers no row."""
        import time
        self.js("window.scrollTo(0, document.documentElement.scrollHeight);"
                "document.querySelectorAll('*').forEach(function (e) { if (e.scrollHeight > e.clientHeight + 4 &&"
                " /(auto|scroll)/.test(getComputedStyle(e).overflowY)) e.scrollTop = e.scrollHeight; });")
        time.sleep(0.8)
        self.assertEqual(self.js("return Array.from(document.querySelectorAll('.hub-scroll-hint.on'))"
                                 ".filter(function (h) { return h.offsetParent !== null; }).length"), 0,
                         "no more-below chevron at the end")
        gap = self.js("var b = document.querySelector('.dw-savebar').getBoundingClientRect(),"
                      " cards = document.querySelectorAll('.hst-card:not([hidden])'),"
                      " last = cards[cards.length - 1].getBoundingClientRect(); return b.top - last.bottom;")
        self.assertGreaterEqual(gap, 0, "the bar covers the last card")


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the inherited hub-mode ones run in test_selenium."""
    suite = unittest.TestSuite()
    for name in sorted(n for n in AppMode.__dict__ if n.startswith("test_")):
        suite.addTest(AppMode(name))
    return suite
