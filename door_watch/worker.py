"""The one background worker: a tick every few seconds (every second while a
Close is being watched). It survives broker and HA errors, backing off."""
import logging
import os
import sys
import threading

log = logging.getLogger(__name__)

TICK_S = 5
FAST_S = 1
BACKOFF_MAX_S = 60
START_DELAY_S = 3

_start_lock = threading.Lock()
_thread = None
_stop = threading.Event()


def _is_runtime(path):
    """``python -m bdh_sdk.runtime`` (the app's container) runs ``bdh_sdk/runtime/__main__.py``."""
    parts = path.replace("\\", "/").split("/")
    return parts[-3:] == ["bdh_sdk", "runtime", "__main__.py"]


def is_server(argv=None):
    """True only in the server process (not migrate, test, shell or collectstatic)."""
    argv = sys.argv if argv is None else argv
    if os.environ.get("BDH_DOOR_WATCH_WORKER", "").lower() in ("0", "false", "off", "no"):
        return False
    if argv and _is_runtime(argv[0]):
        return True
    prog = os.path.basename(argv[0]) if argv else ""
    if "daphne" in prog:
        return True
    if len(argv) > 1 and prog in ("manage.py", "django-admin", "__main__.py") and argv[1] == "runserver":
        return os.environ.get("RUN_MAIN") == "true" or "--noreload" in argv
    return False


def run_once():
    """One guarded tick. Returns True when it worked."""
    from django.db import close_old_connections

    from . import engine

    close_old_connections()
    try:
        engine.tick()
        return True
    except Exception:  # noqa: BLE001 - log and go on; the next tick retries the reads
        log.exception("door check failed")
        return False
    finally:
        close_old_connections()


def _loop():
    from . import closer

    backoff = TICK_S
    # The runtime migrates after the apps load; give it a moment.
    if _stop.wait(START_DELAY_S):
        return
    while not _stop.is_set():
        ok = run_once()
        if ok:
            backoff = TICK_S
            wait = FAST_S if closer.any_active() else TICK_S
        else:
            wait = backoff
            backoff = min(BACKOFF_MAX_S, backoff * 2)
        _stop.wait(wait)


def start():
    """Start the worker once per process (idempotent)."""
    global _thread
    with _start_lock:
        if _thread is not None and _thread.is_alive():
            return False
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="door-watch", daemon=True)
        _thread.start()
        return True


def stop(timeout=5):
    _stop.set()
    t = _thread
    if t is not None:
        t.join(timeout)


def alive():
    return _thread is not None and _thread.is_alive()
