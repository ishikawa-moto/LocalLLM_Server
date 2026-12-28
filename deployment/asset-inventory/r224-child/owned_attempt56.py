"""G1 admission and ownership for the nonproduction component. No launch entry."""
from dataclasses import dataclass, field
import math
from threading import Event, Lock, Thread, get_ident
import time


# Win32PipeAPI._unresolved is shared across API instances. Tracked removals
# must be serialized; the pinned I/O code only appends during capture.
_UNRESOLVED_REMOVE_LOCK = Lock()


def _remove_record_identity(ledger, record):
    for index, candidate in enumerate(ledger):
        if candidate is record:
            del ledger[index]
            return
    raise RuntimeError("PIPE_PENDING_RECORD_LOST")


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
    closing: bool = False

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
        self._recovery_started = False
        self.owned = []
        self.resources = None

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
        from g1_resources import Resources

        if (type(self.resources) is not Resources or self.resources.attempt is not self
                or self.resources.operation is not binding):
            raise ValueError("G1_RESOURCE_EVIDENCE_HELD")
        self.resources.check(deadline, full=True)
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
        self._check(deadline)
        return result

    def run_owned(self, binding, command, feed, observe_exit, deadline):
        with self._lock:
            if (not self._active or get_ident() != self._exchange_thread
                    or binding is not self._binding or self._engine_used
                    or not math.isfinite(deadline) or deadline > self._deadline):
                raise ValueError("G1_ENGINE_NOT_ADMITTED")
            self._engine_used = True
        self._check(deadline)
        engine = self._make(lambda register: self._create_engine(register, deadline))
        native = engine.native
        eof = {"stdout": False, "stderr": False}
        watch_ready = Event()

        def watch():
            while not engine.done.is_set():
                try:
                    self._check(deadline)
                    self.resources.fresh(deadline)
                except Exception as error:
                    engine.errors.append(type(error).__name__)
                    if self.clock() < self._deadline:
                        engine.stop()
                    return
                watch_ready.set()
                if engine.done.wait(0.025):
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
            if (not watch_ready.wait(max(0.0, deadline - self.clock()))
                    or not engine.threads[0].is_alive() or engine.stop_requested):
                raise ValueError("G1_ENGINE_WATCH_NOT_READY")
            self._check(deadline)
            native.resume_verified()
            if self.await_ready(engine.exchange, deadline) is not True:
                raise ValueError("ENGINE_READY_UNCONFIRMED")
            self._check(deadline)
            self.resources.check(deadline, full=True)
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
        if self._deadline is None:
            return not self.owned
        now = self.clock()
        deadline = min(self._deadline, now + self.cleanup_seconds)
        allow_stop = not self._recovery_started and now < deadline
        self._recovery_started = True
        for resource in reversed(self.owned):
            if resource.released:
                continue
            resource.done.set()
            for thread in resource.threads:
                thread.revoke()
            if resource.closing or not allow_stop or self.clock() >= deadline:
                continue
            try:
                resource.cancel_io()
            except Exception:
                # Retain the original IO handles for the observation pass.
                pass
            try:
                if not resource.observe() and not resource.stop_requested and self.clock() < deadline:
                    resource.stop()
            except Exception:
                if not resource.stop_requested and self.clock() < deadline:
                    resource.stop()
        if self.resources is not None and not self.resources.quiesce(deadline=deadline):
            return False
        # Always allow one observation pass, including after expiry. It can
        # release confirmed dead resources but cannot issue another stop.
        while True:
            for resource in reversed(self.owned):
                if resource.released:
                    continue
                try:
                    if not resource.closing:
                        if (not resource.observe() or any(t.is_alive() for t in resource.threads)
                                or resource.io_drained() is not True):
                            continue
                        # This Owned exclusively holds the observed child and Job.
                        # Keep their terminal snapshot across partial CloseHandle failures.
                        resource.closing = True
                    if resource.closing:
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
    """Retire the original outbound field as part of its tracked close."""
    close_write_end = getattr(pipe.api, "close_write_end", None)
    if not callable(close_write_end):
        raise ValueError("PIPE_EVENTS_NOT_TRACKED")
    return close_write_end(pipe)


def track_pipe_events(api):
    """Install on a fresh, exclusively owned 35 Win32PipeAPI before its first I/O."""
    if api.pending or hasattr(api, "drain_event_handles"):
        raise ValueError("PIPE_API_NOT_FRESH")
    create_event, close_handle = api.event, api.close
    cancel_handle = getattr(api, "cancel", None)
    events = set()
    retired_writes = set()
    lock = Lock()
    uncertain = set()
    event_creation_unknown = False

    issuing = {}

    def create_locked(*args):
        nonlocal event_creation_unknown
        if event_creation_unknown or uncertain:
            raise RuntimeError("EVENT_CUSTODY_UNCONFIRMED")
        # Retain a fail-closed record even if native creation or bookkeeping
        # is interrupted after the event has already been created.
        event_creation_unknown = True
        handle = create_event(*args)
        if handle is None or (type(handle) is int and handle == 0):
            event_creation_unknown = False
            return handle
        if type(handle) is not int or handle <= 0 or handle in events:
            raise RuntimeError("EVENT_CUSTODY_UNCONFIRMED")
        events.add(handle)
        event_creation_unknown = False
        return handle

    def event(*args):
        with lock:
            return create_locked(*args)

    def begin_io(op, storage):
        # Publish the exact objects before a native call can retain pointers.
        # Reaping cannot observe the creation-to-registration interval.
        with lock:
            handle = create_locked(None, True, False, None)
            if not handle:
                raise OSError("PIPE_EVENT")
            op.event = handle
            record = (handle, op, storage)
            issuing[handle] = record
            with _UNRESOLVED_REMOVE_LOCK:
                api._unresolved.append(record)
                api.pending.append(record)
            return record

    def finish_io(record, terminal):
        with lock:
            handle = record[0]
            if issuing.get(handle) is not record:
                raise RuntimeError("PIPE_ISSUE_OWNER")
            if terminal is True:
                # A synchronous error need not signal its event. A definite
                # Close failure leaves only that event for the drain pass.
                with _UNRESOLVED_REMOVE_LOCK:
                    _remove_record_identity(api._unresolved, record)
                    _remove_record_identity(api.pending, record)
                close_locked(handle)
            del issuing[handle]

    def close_locked(handle, retire=None):
        if handle in uncertain or handle in retired_writes and handle not in events:
            raise RuntimeError("CLOSE_UNCONFIRMED")
        uncertain.add(handle)
        result = close_handle(handle)
        if result is None:
            raise RuntimeError("CLOSE_UNCONFIRMED")
        if result:
            if handle in events:
                # The per-API lock is already held. Remove only this API's
                # exact records, leaving concurrent appends to the shared
                # class ledger intact. Do not publish a stale snapshot.
                with _UNRESOLVED_REMOVE_LOCK:
                    for record in tuple(api.pending):
                        if record[0] == handle:
                            _remove_record_identity(api._unresolved, record)
                            _remove_record_identity(api.pending, record)
                events.remove(handle)
            if retire is not None:
                retire()
        uncertain.remove(handle)
        return result

    def close(handle):
        with lock:
            if handle in events and any(rec[0] == handle for rec in api.pending):
                raise RuntimeError("PIPE_EVENT_IN_USE")
            return close_locked(handle)

    def close_write_end(pipe):
        with lock:
            if pipe.api is not api:
                raise ValueError("WRITE_PIPE_OWNER")
            handle = pipe.outbound
            if handle is None:
                return False
            if handle in events:
                raise RuntimeError("WRITE_PIPE_EVENT_ALIAS")

            def retire():
                if pipe.outbound != handle:
                    raise RuntimeError("WRITE_PIPE_OWNER_CHANGED")
                retired_writes.add(handle)
                pipe.outbound = None

            return bool(close_locked(handle, retire))

    def cancel(handle, *args):
        with lock:
            if handle in uncertain or handle in retired_writes:
                raise RuntimeError("CANCEL_PIPE_UNCONFIRMED")
            return cancel_handle(handle, *args)

    def reap():
        with lock:
            if issuing or event_creation_unknown or uncertain:
                return False
            for handle, _, _ in tuple(api.pending):
                if handle not in events or api.wait(handle, 0) != 0:
                    return False
                if not close_locked(handle):
                    return False
            return not api.pending

    def drain_event_handles():
        if not reap():
            return False
        with lock:
            if issuing or event_creation_unknown or uncertain or api.pending:
                return False
            for handle in tuple(events):
                if not close_locked(handle):
                    return False
            return not events

    api.begin_io, api.finish_io = begin_io, finish_io
    api.reap = reap
    api.event, api.close, api.drain_event_handles = event, close, drain_event_handles
    api.close_write_end = close_write_end
    if callable(cancel_handle):
        api.cancel = cancel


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

    close_unknown = False

    def close_confirmed():
        nonlocal close_unknown
        if close_unknown:
            return False
        ok = True
        for item, entries, close in (
                *((pipe, ("inbound", "outbound"), pipe.api.close) for pipe in pipes),
                (native, ("job", "thread", "process"), native.close)):
            for name in entries:
                handle = getattr(item, name)
                if handle is not None:
                    # A raised call may already have retired this numeric handle.
                    close_unknown = True
                    result = close(handle)
                    if result:
                        setattr(item, name, None)
                    elif result is False or type(result) is int and result == 0:
                        ok = False
                    else:
                        return False
                    close_unknown = False
        return ok

    return Owned(native, verify_suspended, exchange, stderr, cancel_io, drained, close_confirmed,
                 close_input=lambda deadline: keep_owned_write_handle(exchange, deadline))
