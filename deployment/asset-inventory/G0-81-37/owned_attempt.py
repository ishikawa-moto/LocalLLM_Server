"""G1 admission and ownership for the nonproduction component. No launch entry."""
from dataclasses import dataclass, field
import math
from threading import Event, Lock, Thread, get_ident
import time


@dataclass
class Owned:
    """Created locally, registered before any fallible setup or handoff."""
    native: object
    verify_suspended: object
    exchange: object
    stderr: object
    cancel_io: object
    io_drained: object
    close_confirmed: object
    threads: list = field(default_factory=list)
    done: Event = field(default_factory=Event)
    errors: list = field(default_factory=list)
    stop_requested: bool = False
    stop_lock: Lock = field(default_factory=Lock)
    stop_failed: bool = False
    exit_code: int | None = None
    job_snapshot: tuple | None = None
    io_confirmed: bool = False
    released: bool = False
    exit_confirmed: bool = False
    close_input: object = None

    def observe(self):
        self.exit_code = self.native.stopped_code()
        self.job_snapshot = self.native.accounting() if self.native.job or self.native.assigned else None
        self.exit_confirmed = (type(self.exit_code) is int
                and (self.job_snapshot is None
                     or (self.job_snapshot[0] is True
                         and type(self.job_snapshot[2]) is int
                         and self.job_snapshot[2] == 0)))
        return self.exit_confirmed

    def stop(self):
        with self.stop_lock:
            if self.stop_requested:
                return
            self.stop_requested = True
        try:
            # Registration is by the creating side, which holds these exact handles.
            # Use the process handle before assignment, never a PID lookup.
            if self.native.assigned:
                accepted = self.native.terminate(self.native.job, 125)
            else:
                accepted = self.native.terminate_process(self.native.process, 125)
            self.stop_failed |= not bool(accepted)
        except Exception:
            self.stop_failed = True


class RetainedWorker:
    def __init__(self, factory, target):
        self._lock = Lock()
        self._revoked = self._running = False

        def guarded():
            with self._lock:
                if self._revoked:
                    return
                self._running = True
            try:
                target()
            finally:
                with self._lock:
                    self._running = False

        guarded.__name__ = target.__name__
        self.thread = factory(target=guarded, daemon=True)

    def start(self):
        self.thread.start()

    def revoke(self):
        with self._lock:
            self._revoked = True

    def is_alive(self):
        with self._lock:
            return self._running or self.thread.is_alive()


class Attempt:
    def __init__(self, *, g0_verified, approval_verified, claim_unused, cancelled,
                 receipt_type, await_ready, cleanup_seconds, clock=time.monotonic,
                 pause=time.sleep, thread_factory=Thread):
        if not math.isfinite(cleanup_seconds) or cleanup_seconds <= 0:
            raise ValueError("CLEANUP_BUDGET")
        self.g0_verified, self.approval_verified, self.claim_unused = (
            g0_verified, approval_verified, claim_unused)
        self.cancelled, self.receipt_type, self.await_ready = cancelled, receipt_type, await_ready
        self.cleanup_seconds, self.clock, self.pause = cleanup_seconds, clock, pause
        self.thread_factory = thread_factory
        self._lock = Lock()
        self._used = self._engine_used = self.consumed = self.cleanup_complete = False
        self._binding = self._deadline = self._create_engine = self.exit_receipt = None
        self._active = False
        self._exchange_thread = None
        self.owned = []

    def _check(self, deadline):
        now = self.clock()
        if (not math.isfinite(now) or not math.isfinite(deadline) or now >= deadline
                or self.cancelled() is not False):
            raise TimeoutError("G1_CANCELLED_OR_EXPIRED")

    def _make(self, factory):
        # A factory must publish the exact held handles immediately when acquired.
        # Before registration it must unwind its own partial OS allocations.
        registered = []

        def register(resource):
            if (type(resource) is not Owned or registered
                    or any(resource is item for item in self.owned)):
                raise ValueError("OWNED_REGISTRATION")
            self.owned.append(resource)
            registered.append(resource)

        resource = factory(register)
        if not registered or registered[0] is not resource:
            raise ValueError("OWNED_HANDOFF")
        return resource

    def run(self, binding, deadline, create_helper, create_engine, exchange):
        with self._lock:
            if self._used:
                raise ValueError("G1_ATTEMPT_SPENT")
            self._used = True
        self._check(deadline)
        if self.g0_verified(binding) is not True or self.approval_verified(binding) is not True:
            raise ValueError("G0_OR_G1_UNCONFIRMED")
        self._check(deadline)
        # The external supervisor provides the actual durable exclusive claim.
        # A raising/ambiguous claim is terminal as well.
        if self.claim_unused(binding) is not True:
            raise ValueError("G1_CLAIM_UNCONFIRMED")
        self.consumed = True
        self._binding, self._deadline, self._create_engine = binding, deadline, create_engine
        self._exchange_thread = get_ident()
        self._active = True
        try:
            self._check(deadline)
            helper = self._make(create_helper)
            self._check(deadline)
            result = exchange(helper, self)
            self._check(deadline)
        finally:
            with self._lock:
                self._active = False
                self._exchange_thread = None
            self.cleanup_complete = self.reap()
        if not self.cleanup_complete:
            raise TimeoutError("G1_OWNED_CLEANUP_PENDING")
        return result

    def run_owned(self, binding, command, feed, observe_exit, deadline):
        with self._lock:
            if (not self._active or get_ident() != self._exchange_thread
                    or binding is not self._binding or self._engine_used
                    or not math.isfinite(deadline) or deadline > self._deadline):
                raise ValueError("G1_ENGINE_NOT_ADMITTED")
            self._engine_used = True
        self._check(deadline)
        engine = self._make(self._create_engine)
        native = engine.native
        eof = {"stdout": False, "stderr": False}

        def watch():
            while not engine.done.wait(0.025):
                try:
                    self._check(deadline)
                except Exception as error:
                    engine.errors.append(type(error).__name__)
                    engine.stop()
                    return

        def stderr():
            try:
                while engine.stderr.read_line(4096, deadline):
                    self._check(deadline)
                eof["stderr"] = True
            except Exception as error:
                engine.errors.append(type(error).__name__)

        # A Thread object is retained before start, including start-then-raise.
        try:
            native.attach_suspended(engine.verify_suspended)
            for worker in (watch, stderr):
                thread = RetainedWorker(self.thread_factory, worker)
                engine.threads.append(thread)
                thread.start()
            self._check(deadline)
            native.resume_verified()
            if self.await_ready(engine.exchange, deadline) is not True:
                raise ValueError("ENGINE_READY_UNCONFIRMED")
            self._check(deadline)
            close_input = engine.close_input or engine.exchange.close_write
            if (engine.exchange.write_all(command, deadline) is not True
                    or close_input(deadline) is not True):
                raise ValueError("ENGINE_INPUT_UNCONFIRMED")
            while line := engine.exchange.read_line(4097, deadline):
                self._check(deadline)
                feed(line)
            eof["stdout"] = True
            while True:
                self._check(deadline)
                if engine.observe() and not engine.threads[-1].is_alive():
                    break
                self.pause(min(0.01, max(0.0, deadline - self.clock())))
            if engine.errors or not eof["stderr"]:
                raise ValueError("ENGINE_IO_UNCONFIRMED")
        finally:
            engine.done.set()
            # The receipt describes what is observable now, independent of reap.
            if engine.job_snapshot is None:
                snapshot = (False, None, None, None)
            else:
                snapshot = engine.job_snapshot
            self.exit_receipt = self.receipt_type(
                binding, engine.exit_code, eof["stdout"], eof["stderr"], *snapshot)
            observe_exit(self.exit_receipt)
        return self.exit_receipt

    def reap(self):
        """Called by the same supervisor after exchange unwinds, or to observe it later."""
        with self._lock:
            if self._active:
                raise ValueError("G1_EXCHANGE_ACTIVE")
            return self._reap_owned()

    def _reap_owned(self):
        deadline = self.clock() + self.cleanup_seconds
        for resource in reversed(self.owned):
            if resource.released:
                continue
            resource.done.set()
            for thread in resource.threads:
                thread.revoke()
            try:
                resource.cancel_io()
                if not resource.observe() and not resource.stop_requested:
                    resource.stop()
            except Exception:
                # Even a failed I/O cancel must not prevent a stop request.
                if not resource.stop_requested:
                    resource.stop()
        while True:
            for resource in reversed(self.owned):
                if resource.released:
                    continue
                try:
                    if (resource.observe() and not any(t.is_alive() for t in resource.threads)
                            and resource.io_drained() is True):
                        resource.io_confirmed = True
                        resource.released = resource.close_confirmed() is True
                except Exception:
                    # The supervisor keeps the resource with its remaining handles.
                    continue
            if all(resource.released for resource in self.owned):
                self.cleanup_complete = True
                return True
            remaining = deadline - self.clock()
            if remaining <= 0:
                return False
            self.pause(min(0.01, remaining))


def keep_owned_write_handle(pipe, deadline):
    """Replacement for the 35 PrivatePipe close_write on this entry only."""
    handle = pipe.outbound
    if handle is None or not pipe.api.close(handle):
        return False
    pipe.outbound = None
    return True


def track_pipe_events(api):
    """Install on a fresh, exclusively owned 35 Win32PipeAPI before its first I/O."""
    if api.pending or hasattr(api, "drain_event_handles"):
        raise ValueError("PIPE_API_NOT_FRESH")
    create_event, close_handle = api.event, api.close
    events = set()
    lock = Lock()

    def event(*args):
        handle = create_event(*args)
        if handle:
            with lock:
                events.add(handle)
        return handle

    def close(handle):
        with lock:
            ok = close_handle(handle)
            if ok:
                events.discard(handle)
            return ok

    def drain_event_handles():
        if not api.reap():
            return False
        with lock:
            for handle in tuple(events):
                if close_handle(handle):
                    events.remove(handle)
            return not events

    api.event, api.close, api.drain_event_handles = event, close, drain_event_handles


def windows_owned(native, verify_suspended, exchange, stderr, *other_pipes):
    """Bind 35 NativeJob and dedicated pipe handles acquired by this attempt."""
    pipes = (exchange, stderr, *other_pipes)
    apis = tuple(dict.fromkeys(pipe.api for pipe in pipes))
    if any(not callable(getattr(api, "drain_event_handles", None)) for api in apis):
        raise ValueError("PIPE_EVENTS_NOT_TRACKED")
    seen = set()
    for pipe in pipes:
        for handle in (pipe.inbound, pipe.outbound):
            if handle is not None:
                if handle in seen:
                    raise ValueError("DUPLICATE_PIPE_HANDLE")
                seen.add(handle)

    def cancel_io():
        for pipe in pipes:
            for handle in (pipe.inbound, pipe.outbound):
                if handle is not None:
                    # Overlapped calls on only the retained, dedicated handle.
                    pipe.api.cancel(handle, None)

    def drained():
        return all([api.drain_event_handles() for api in apis])

    def close_confirmed():
        ok = True
        for item, entries, close in (
                *((pipe, ("inbound", "outbound"), pipe.api.close) for pipe in pipes),
                (native, ("job", "thread", "process"), native.close)):
            for name in entries:
                handle = getattr(item, name)
                if handle is not None:
                    if close(handle):
                        setattr(item, name, None)
                    else:
                        ok = False
        return ok

    return Owned(native, verify_suspended, exchange, stderr, cancel_io, drained, close_confirmed,
                 close_input=lambda deadline: keep_owned_write_handle(exchange, deadline))
