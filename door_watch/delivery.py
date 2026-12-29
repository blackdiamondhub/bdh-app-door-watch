"""Sound, phone pushes and the pop-up's dismissal, off the polling path.

The worker's tick reads the doors and watches a Close every second; a slow
speaker or phone call must not hold that up. So the tick decides and records
everything first (deadlines, the phone claim), then hands the sending to one
delivery thread with a short, bounded queue. A job that can't be queued is
dropped, never replayed. Jobs touch no database: what the tick needs to know
afterwards (was the phone push accepted? the dismissal?) comes back as a
result that the next tick applies.
"""
import logging
import queue
import threading
import time

log = logging.getLogger(__name__)

QUEUE_MAX = 4
# Sound that waited this long behind a slow call is out of date: skipped.
SOUND_MAX_AGE_S = 60


class Delivery:
    def __init__(self):
        self._jobs = queue.Queue(maxsize=QUEUE_MAX)
        self._results = queue.Queue()
        self._lock = threading.Lock()
        self._thread = None
        self._gen = 0

    def submit(self, name, fn, *args):
        """Queue ``fn(*args)``. Returns False (and runs nothing) when the
        queue is full. ``fn``'s return value, if not None, comes back from
        :meth:`results` as ``(name, value)``."""
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="door-watch-delivery", daemon=True)
                self._thread.start()
            gen = self._gen
        try:
            self._jobs.put_nowait((gen, name, fn, args, time.monotonic()))
            return True
        except queue.Full:
            log.warning("delivery queue full: dropping %s", name)
            return False

    def _run(self):
        while True:
            gen, name, fn, args, queued = self._jobs.get()
            try:
                value = fn(*args, waited=time.monotonic() - queued)
            except Exception:  # noqa: BLE001 - a job never kills the thread
                log.exception("delivery %s failed", name)
                value = None
            finally:
                self._jobs.task_done()
            with self._lock:
                current = gen == self._gen
            if value is not None and current:
                self._results.put((name, value))

    def results(self):
        out = []
        while True:
            try:
                out.append(self._results.get_nowait())
            except queue.Empty:
                return out

    def drain(self, timeout=10.0):
        """Wait until every queued job has run (tests, shutdown)."""
        deadline = time.monotonic() + timeout
        while self._jobs.unfinished_tasks:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.005)
        return True

    def busy(self):
        return bool(self._jobs.unfinished_tasks)

    def reset(self):
        """A process restart, for tests: queued jobs and unread results are lost."""
        with self._lock:
            self._gen += 1
        while True:
            try:
                self._jobs.get_nowait()
                self._jobs.task_done()
            except queue.Empty:
                break
        self.results()


delivery = Delivery()
