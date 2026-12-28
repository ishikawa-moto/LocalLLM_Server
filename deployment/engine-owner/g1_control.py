"""Original-parent cancellation handles and bounded observation."""
from contextlib import contextmanager
import math
import time
from threading import Event, RLock, Thread

POLL = 0.01  # Observation cadence, not a G1 phase budget or a hard stop guarantee.


class OwnerCancellation:
    """Constructed by the owning parent around its dedicated native event."""
    def __init__(self, handle, wait, signal):
        if type(handle) is not int or handle <= 0:
            raise ValueError("G1_CANCEL_EVENT")
        self.handle, self.wait, self.signal = handle, wait, signal
        self.failed = self.requested = False

    def request(self):
        # Stop is latched even if setting the Windows event fails.
        self.requested = True
        try:
            if not self.signal(self.handle):
                self.failed = True
        except Exception:
            self.failed = True
        return not self.failed

    def __call__(self):
        if self.requested or self.failed:
            return True
        try:
            result = self.wait(self.handle, 0)
        except Exception:
            self.failed = True
            return True
        if result != 258:
            self.requested = True
            return True
        return False


class ParentRelay:
    """The child also holds a wait reference to this exact thread."""
    def __init__(self, source):
        self.source = source
        self.ready, self.done = Event(), Event()
        self.worker = Thread(target=self.watch, name="g1-parent-cancel", daemon=True)

    def watch(self):
        try:
            if self.source() is False:
                self.ready.set()
                while not self.done.wait(POLL) and self.source() is False:
                    pass
        finally:
            # Even if SetEvent fails, this retained thread will be signalled by Windows.
            self.source.request()

    def close(self, *, deadline=None, clock=time.monotonic):
        self.done.set()
        if self.worker.ident is not None:
            timeout = .1 if deadline is None else max(0., min(.1, deadline - clock()))
            self.worker.join(timeout)
        return not self.worker.is_alive()


class ChildLife:
    """Only three unambiguous WAIT_TIMEOUT results mean the owner is still live."""
    def __init__(self, handles, wait, clock):
        self.handles, self.wait, self.clock = handles, wait, clock
        self.last = None
        self.lost, self.done = Event(), Event()
        self.lock, self.actions = RLock(), []
        self.worker = Thread(target=self.watch, name="g1-child-cancel", daemon=True)

    def cancelled(self):
        if self.lost.is_set() or self.worker.ident is not None and not self.worker.is_alive():
            return True
        try:
            live = all(self.wait(handle, 0) == 258 for handle in self.handles)
        except Exception:
            live = False
        if not live:
            self.lost.set()
        return not live or self.lost.is_set()

    def check(self, deadline):
        if self.cancelled():
            raise ValueError("CANCEL_OR_UNKNOWN")
        now = self.clock()
        if (type(now) not in (float, int) or not math.isfinite(now) or not now < deadline
                or self.last is not None and now < self.last):
            self.lost.set()
            raise ValueError("CLOCK_OR_DEADLINE")
        self.last = now
        return (now,)

    def watch(self):
        while not self.done.is_set():
            if self.cancelled():
                with self.lock:
                    for action in self.actions:
                        try:
                            action()
                        except Exception:
                            pass
            self.done.wait(POLL)

    @contextmanager
    def interrupt(self, action):
        with self.lock:
            self.actions.append(action)
        try:
            yield
        finally:
            with self.lock:
                self.actions.remove(action)
