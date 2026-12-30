"""Sound, phone pushes and the pop-up's dismissal, off the polling path.

The worker's tick reads the doors and watches a Close every second; a slow
speaker or phone call must not hold that up. So the tick decides and records
everything first (deadlines, the phone claim), then hands the sending to a
delivery lane: one thread with a short, bounded queue. There are three lanes,
so a stalled speaker holds up neither a phone push nor the dismissal of the
pop-up: "sound", "phone" and "control" (the dismissal). A job that can't be
queued is dropped, never replayed. Jobs touch no database: what the tick needs to know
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
    """One lane."""

    def __init__(self, name="delivery"):
        self.name = name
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
                self._thread = threading.Thread(target=self._run, name=f"door-watch-{self.name}", daemon=True)
                self._thread.start()
            gen = self._gen
        try:
            self._jobs.put_nowait((gen, name, fn, args, time.monotonic()))
            return True
        except queue.Full:
            log.warning("%s queue full: dropping %s", self.name, name)
            return False

    def _run(self):
        while True:
            gen, name, fn, args, queued = self._jobs.get()
            try:
                value = fn(*args, waited=time.monotonic() - queued)
            except Exception:  # noqa: BLE001 - a job never kills the thread
                log.exception("%s %s failed", self.name, name)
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


class Lanes:
    """The app's lanes, by name. ``results``, ``drain``, ``busy`` and
    ``reset`` cover all of them."""

    def __init__(self, *names):
        self.lanes = {n: Delivery(n) for n in names}

    def __getitem__(self, lane):
        return self.lanes[lane]

    def submit(self, lane, name, fn, *args):
        return self.lanes[lane].submit(name, fn, *args)

    def results(self):
        out = []
        for d in self.lanes.values():
            out.extend(d.results())
        return out

    def drain(self, timeout=10.0):
        deadline = time.monotonic() + timeout
        return all(d.drain(max(0.0, deadline - time.monotonic())) for d in self.lanes.values())

    def busy(self, lane=None):
        if lane is not None:
            return self.lanes[lane].busy()
        return any(d.busy() for d in self.lanes.values())

    def reset(self):
        for d in self.lanes.values():
            d.reset()


SOUND, PHONE, CONTROL = "sound", "phone", "control"
delivery = Lanes(SOUND, PHONE, CONTROL)
