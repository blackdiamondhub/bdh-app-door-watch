"""Copy rules shared with the hub: Settings paths come from the path helper,
so they never break across lines and read like the hub's own pages."""
import pathlib
import re

from django.test import SimpleTestCase

from door_watch import navpath

ROOT = pathlib.Path(__file__).resolve().parent.parent
# Hand-written arrows and chevrons in copy: "&rarr;", a spaced "→" or "›".
BANNED = [re.compile(r"&rarr;"), re.compile(r" \u2192 "), re.compile(r"\u00a0\u2192 | \u2192\u00a0"),
          re.compile(r" \u203a"), re.compile(r"&nbsp;&rsaquo;|\\u00a0\\u203a|\\u2192")]


class Paths(SimpleTestCase):
    def test_the_helper(self):
        self.assertEqual(navpath.settings("Apps", "Door Alerts"), "Settings\u00a0\u2192\u00a0Apps\u00a0\u2192\u00a0Door\u00a0Alerts")
        self.assertEqual(navpath.after("Go to Door Alerts"), "Go to Door Alerts\u00a0\u203a")
        self.assertEqual(navpath.whole("Pop-up sound volume"), "Pop-up\u00a0sound\u00a0volume")

    def test_no_hand_written_paths(self):
        bad = []
        for p in ROOT.rglob("*"):
            if p.suffix not in (".html", ".py", ".js") or "tests" in p.parts or p.name == "navpath.py":
                continue
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if any(rx.search(line) for rx in BANNED):
                    bad.append(f"{p.relative_to(ROOT)}:{n}: {line.strip()[:100]}")
        self.assertEqual(bad, [], "build paths with door_watch.navpath / {% dw_settings %}")
