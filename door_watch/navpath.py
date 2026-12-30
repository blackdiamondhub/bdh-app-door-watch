"""Navigation paths in copy ("Settings → Apps → Door Alerts") that never break across lines.

A copy of the hub's ``hub/navpath.py`` (BlackDiamondHub), so this app's paths read and wrap
exactly like the hub's own pages. The SDK has no equivalent yet. "→" is for Settings paths,
"›" for links; never write either by hand in copy (``tests/test_copy.py`` checks).
"""
NBSP = "\u00a0"
ARROW = "→"
CHEVRON = "›"


def _whole(part):
    return NBSP.join(str(part).split())


def path(*parts):
    """``path("Settings", "Display")`` -> "Settings → Display" that can't break."""
    return f"{NBSP}{ARROW}{NBSP}".join(_whole(p) for p in parts if str(p).strip())


def settings(*parts):
    """A path under Settings: ``settings("Apps", "Door Alerts")``."""
    return path("Settings", *parts)


def after(words):
    """Link words with a trailing chevron that stays on the words' line: "Go to Door Alerts ›"."""
    return f"{words}{NBSP}{CHEVRON}"


def whole(words):
    """A quoted setting name that can't break: "Pop-up sound volume"."""
    return _whole(words)
