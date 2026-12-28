"""G1-specific suspended acquisition. The reviewed profile table starts empty."""
from contextlib import ExitStack
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path
import secrets
import time
from subprocess import list2cmdline
from threading import Lock, get_ident

import helper_wiring as wiring
import g1_review
from g1_windows import NoHandle, native_windows, pipe_names
from g1_control import OwnerCancellation, ParentRelay
from g1_limits import Deadlines

_START_LOCK = Lock()
_DIR = Path(__file__).absolute().parent
_BOOTSTRAP = wiring.integration.INV / "r224-child/g1_child.py"
# This loader executes only the exact reviewed source. -I intentionally leaves the
# candidate directory off sys.path. Child dependencies are verified by that source.
_LOADER = """import sys,_sha2,types,pathlib
try:
    path = pathlib.Path(sys.argv[1])
    raw = path.read_bytes()
    if _sha2.sha256(raw).hexdigest() != sys.argv[2]:
        raise ValueError()
    module = types.ModuleType('localbrain_g1_child')
    module.__file__ = str(path)
    sys.modules[module.__name__] = module
    exec(compile(raw, str(path), 'exec'), vars(module))
    code = module.entry(sys.argv[2:])
except BaseException:
    code = 1
raise SystemExit(code)
"""


@dataclass
class Receipt:
    native: object
    state: str = "before"
    attributes: tuple | None = None

    def begin(self):
        if self.state != "before":
            raise ValueError("G1_CREATE_ALREADY_ATTEMPTED")
        self.state = "unknown"

    def rejected(self):
        self.state = "rejected"

    def returned(self, process, thread):
        self.native.process, self.native.thread = process, thread
        if not wiring._distinct_handles(process, thread, self.native.job):
            raise ValueError("G1_CREATED_HANDLES")
        self.state = "returned"


class _RetainedParentRelay(ParentRelay):
    """Keep the original cancellation source if thread startup is uncertain."""

    def __init__(self, source):
        super().__init__(source)
        self._start_lock = Lock()
        self._start_state = "NEW"

    def start(self):
        with self._start_lock:
            if self._start_state != "NEW" or self.done.is_set():
                raise ValueError("G1_RELAY_START_SPENT")
            self._start_state = "UNCONFIRMED"
        self.worker.start()
        with self._start_lock:
            self._start_state = "STARTED"

    def close(self, **kwargs):
        with self._start_lock:
            self.done.set()
            state = self._start_state
        if state == "UNCONFIRMED":
            return False
        return state == "NEW" or super().close(**kwargs)


class Acquisition:
    def __init__(self, attempt, operation, deadline, bootstrap_sha256, parent_process, owner_raw, phases):
        self.attempt, self.operation, self.deadline = attempt, operation, deadline
        self.bootstrap_sha256, self.parent_process, self.owner_raw = bootstrap_sha256, parent_process, owner_raw
        self.guard = wiring.bridge.transport.TimeGuard(attempt.cancelled, attempt.clock)
        self.receipt = self.api = self.windows = None
        self.pipes = []
        self.refs = []
        self.relay = None
        self.phases = phases
        self.pending_owner = None
        self.used = self.stop_sent = self.allocation_unknown = False
        self.exit_confirmed = False
        self.close_unknown = False
        self.cleanup_complete = None
        self.resources = None
        self.observer = None

    def serve(self, bound, create_engine, progress, observation, *, resource_raw=None):
        if type(bound) is not wiring.HelperWiring or bound.acquire is not self:
            raise ValueError("G1_ACQUISITION_WIRING")
        from g1_engine import EngineAcquisition, await_ready

        if (type(create_engine) is not EngineAcquisition or create_engine.attempt is not self.attempt
                or create_engine.operation is not self.operation
                or self.attempt.receipt_type is not wiring.bridge.load_parent_adapter().ExitReceipt
                or self.attempt.await_ready is not await_ready):
            raise ValueError("G1_ENGINE_ACQUISITION_WIRING")
        import g1_provenance
        if (type(progress) is not wiring.integration.completion.Progress or progress.cleanup_complete is not None
                or self.used or create_engine.used):
            raise ValueError("G1_OBSERVATION_STALE")
        if self.observer is not None or bound.binding is not self.operation or bound.parent_process is not self.parent_process:
            raise ValueError("G1_OBSERVATION_SCOPE")
        key=self.operation.operation_id
        child=self.bootstrap_sha256
        profile=g1_review.BOOTSTRAPS.get((child,key))
        g1_review.require_release(key,child,profile,create_engine.review)
        if profile.deadlines is not self.phases:
            raise ValueError("G1_PHASE_IDENTITY")
        self.observer = g1_provenance.Observation(bound)
        entered = False
        try:
            self.observer.before_claim()
            entered = True
            result = self._observed_serve(bound, create_engine, progress, observation, resource_raw)
        finally:
            if (not entered or (not self.used and not create_engine.used and self.resources is None)
                    or (progress.cleanup_complete is True and not self.allocation_unknown
                        and not self.close_unknown and not create_engine.unknown)):
                prior = progress.cleanup_complete
                progress.cleanup_complete = False
                self.observer.release()
                if self.observer.released is not True:
                    raise TimeoutError("G1_IMAGE_RELEASE_UNCONFIRMED")
                progress.cleanup_complete = prior

        if self.attempt.clock() >= self.deadline:
            raise TimeoutError("G1_FINAL_RELEASE_LATE")
        return result

    def _observed_serve(self, bound, create_engine, progress, observation, resource_raw):

        from g1_resources import Resources

        if self.resources is not None:
            raise ValueError("G1_RESOURCE_SCOPE_SPENT")
        self.resources = Resources(self.attempt, self.operation, self.bootstrap_sha256, resource_raw, create_engine.review)
        self.attempt.resources = self.resources
        try:
            self.resources.open()
            result = wiring.integration.serve_with_observer(
                self.attempt, self.operation, self.deadline, bound.prepare_helper, create_engine,
                bound.make_parent_channel, progress, observation, self.phases)
        finally:
            # Attempt only knows what was registered. Report retained pre-handoff
            # custody separately from, and in addition to, the Attempt's cleanup.
            if self.used and not self.transferred:
                progress.cleanup_complete = progress.cleanup_complete is True and self.cleanup_complete is True
            if create_engine.used and not create_engine.transferred:
                progress.cleanup_complete = progress.cleanup_complete is True and create_engine.cleanup_complete is True
            prior = progress.cleanup_complete is True
            progress.cleanup_complete = False
            try:
                relay_closed = self.relay is None or self.relay.close(
                    deadline=self.deadline, clock=self.attempt.clock) is True
            finally:
                resources_closed = self.resources.close(deadline=self.deadline) is True
            progress.cleanup_complete = prior and relay_closed and resources_closed
        if progress.cleanup_complete is not True or self.attempt.clock() >= self.deadline:
            raise TimeoutError("G1_FINAL_CLEANUP_OR_DEADLINE")
        return result

    def _check_attempt(self):
        self.guard.check(self.phases.first)
        if (type(self.attempt) is not wiring.owner37.Attempt or self.attempt._binding is not self.operation
                or self.attempt._deadline != self.deadline or self.attempt.consumed is not True
                or not self.attempt._active or self.attempt._exchange_thread != get_ident()):
            raise ValueError("G1_ACQUIRE_NOT_ADMITTED")

    def __call__(self, adopt):
        if self.used:
            raise ValueError("G1_ACQUISITION_ALREADY_USED")
        profile = g1_review.BOOTSTRAPS.get((self.bootstrap_sha256, self.operation.operation_id))
        if type(profile) is not g1_review.Review or profile.deadlines is not self.phases:
            raise ValueError("G1_PHASE_DEADLINES_UNPROVEN")
        cap = profile.cap_bytes
        if (type(cap) is not int or not 0 < cap < 1 << (8 * c.sizeof(c.c_size_t))
                or self.bootstrap_sha256 == wiring.r3.CHILD_PIN):
            raise ValueError("G1_HELPER_SOURCE_HELD")
        self._check_attempt()
        self.used = True
        wiring._fixed_runtime(parent=True)
        r3 = wiring.r3
        owner = wiring._owner_record(self.owner_raw)
        self.windows = native_windows()
        self.api = wiring.integration.EvidencePipeAPI(clock=self.attempt.clock)
        self.api.live_guard = wiring.ResourceFresh(self.resources)
        if (not wiring._original_image_and_owner(owner, self.parent_process, parent=True)
                or r3.windows_api("kernel32", "GetCurrentProcessId", w.DWORD)()
                != self.api.pid(self.parent_process)):
            raise ValueError("G1_ACQUIRE_PARENT_ORIGIN")
        native = wiring.job35.NativeJob(r3, None, None, cap)
        self.receipt = Receipt(native)
        try:
            with ExitStack() as pins:
                r3.pin(pins, r3.PYTHON, r3.PYTHON_PIN)
                r3.pin(pins, wiring.PARENT_PYTHON, r3.PYTHON_PIN)
                r3.pin(pins, _BOOTSTRAP, self.bootstrap_sha256)
                dlls = r3.open_dlls(pins)
                r3.check_dlls(dlls)
                return self._acquire(adopt, owner, native, cap)
        except BaseException:
            if not self.transferred:
                self.reap()
            raise

    def _acquire(self, adopt, owner, native, cap):
        instance = secrets.token_hex(16)
        locators = pipe_names(instance)
        with self.windows.owner_pipe_security(owner["effectiveUserSid"]) as security:
            for index, name in enumerate(locators):
                self.guard.check(self.phases.first)
                self.allocation_unknown = True
                try:
                    self.pipes.append(self.windows.server_end(name, index, security))
                except NoHandle:
                    self.allocation_unknown = False
                    raise
                self.allocation_unknown = False

        self._wait_references()
        self.allocation_unknown = True
        native.job = native.create(None, None) or None
        self.allocation_unknown = False
        if not native.job:
            raise ValueError("G1_HELPER_JOB_CREATE")
        limits = wiring.r3.JobLimits()
        limits.basic.flags, limits.basic.active, limits.job_mem = 0x2208, 1, cap
        if not native.set_limits(native.job, 9, c.byref(limits), c.sizeof(limits)):
            raise ValueError("G1_HELPER_JOB_SET")
        actual = wiring.r3.JobLimits()
        if (not native.query(native.job, 9, c.byref(actual), c.sizeof(actual), None)
                or (actual.basic.flags, actual.basic.active, actual.job_mem) != (0x2208, 1, cap)
                or native.accounting() != (True, 0, 0, 0)):
            raise ValueError("G1_HELPER_JOB_PRECREATE")

        command = list2cmdline([str(wiring.r3.PYTHON), "-I", "-S", "-B", "-c", _LOADER, str(_BOOTSTRAP),
                               self.bootstrap_sha256, self.operation.operation_id, instance,
                               *map(str, self.refs), *self.phases.wire()])
        with _START_LOCK:
            self._check_attempt()
            self.resources.check(self.phases.first, full=True)
            self.windows.start(str(wiring.r3.PYTHON), command, str(_DIR), {"SystemRoot": r"C:\Windows"},
                               native.job, tuple(self.refs), self.receipt, wiring.ResourceFresh(self.resources),
                               self.phases.first)
        for handle in self.refs.copy():
            if not self._close(self.api.close, handle, self.refs.remove):
                raise ValueError("G1_WAIT_REFERENCE_LOCAL_CLOSE")
        outbound, inbound, stdout, stderr = self.pipes

        def connect(deadline):
            for handle in (outbound, inbound, stdout, stderr):
                self.windows.connected(self.api, handle, deadline, self.guard)

        def transferred():
            self.pipes.clear()

        return adopt(wiring.OriginalHelper(self.operation, self.bootstrap_sha256, native, self.api,
                                           inbound, outbound, stdout, stderr, connect), transferred)

    def reap(self):
        """Reap only unpublished acquisitions. Uncertain boundaries retain custody."""
        self.cleanup_complete = self._reap()
        return self.cleanup_complete

    def _wait_references(self):
        source = self.attempt.cancelled
        self.relay = _RetainedParentRelay(source)
        self.relay.start()
        now, = self.guard.check(self.phases.first)
        if not self.relay.ready.wait(min(.25, self.phases.first - now)):
            raise ValueError("G1_CANCEL_RELAY_START")
        for obtain, args in ((self.windows.wait_reference, (self.parent_process, 0x00101000)),
                             (self.windows.wait_reference, (source.handle, 0x00100000)),
                             (self.windows.relay_reference, (self.relay.worker.native_id,))):
            self.allocation_unknown = True
            try:
                self.refs.append(obtain(*args))
            except NoHandle:
                self.allocation_unknown = False
                raise
            self.allocation_unknown = False
        if (not wiring._distinct_handles(*self.refs)
                or any(self.api.wait(handle, 0) != 258 for handle in self.refs)):
            raise ValueError("G1_CANCEL_WAIT_REFERENCES")

    @property
    def transferred(self):
        return self.pending_owner is not None and any(
            item is self.pending_owner for item in self.attempt.owned)

    def _reap(self):
        if self.close_unknown or self.transferred or self.receipt is None:
            return False
        native = self.receipt.native
        try:
            if self.receipt.state in ("returned", "unknown") and not self.exit_confirmed:
                if not self.stop_sent and self.attempt.clock() < self.deadline:
                    self.stop_sent = True
                    native.terminate(native.job, 125)
                if (self.receipt.state == "unknown" or native.stopped_code() is None
                        or native.accounting() not in ((True, 1, 0, 0), (True, 1, 0, 1))):
                    return False
                self.exit_confirmed = True
            if native.job and self.receipt.state in ("before", "rejected") and native.accounting() != (True, 0, 0, 0):
                return False
            if self.close_unknown or self.receipt.attributes is not None or not self.windows.reap_security():
                return False
            for handle in reversed(self.pipes.copy()):
                self._close(self.api.close, handle, self.pipes.remove)
            for handle in self.refs.copy():
                self._close(self.api.close, handle, self.refs.remove)
            # Keep the Job until the remaining original handles are closed.
            for name in ("thread", "process"):
                handle = getattr(native, name)
                if handle:
                    self._close(native.close, handle, lambda _: setattr(native, name, None))
            if (not self.pipes and not self.refs and native.thread is None and native.process is None
                    and native.job):
                self._close(native.close, native.job, lambda _: setattr(native, "job", None))
            return (not self.allocation_unknown and not self.pipes and not self.refs
                    and native.thread is None and native.process is None and native.job is None)
        except Exception:
            return False

    def _close(self, close, handle, retire):
        if self.close_unknown:
            return False
        self.close_unknown = True
        result = close(handle)
        if result:
            retire(handle)
        elif result is None:
            return False
        self.close_unknown = False
        return result


def parent_wiring(attempt, operation, deadline, *, bootstrap_sha256=None, parent_process=None, owner_raw=None):
    profile = (g1_review.BOOTSTRAPS.get((bootstrap_sha256, operation.operation_id))
               if type(bootstrap_sha256) is str and type(operation) is wiring.bridge.ParentOperation else None)
    if type(profile) is not g1_review.Review:
        raise ValueError("G1_HELPER_SOURCE_HELD")
    phases = profile.deadlines
    if (type(phases) is not Deadlines or phases.operation != operation.operation_id or phases.overall != deadline
            or type(attempt) is not wiring.owner37.Attempt or attempt.clock is not time.monotonic
            or type(attempt.cancelled) is not OwnerCancellation):
        raise ValueError("G1_PHASE_DEADLINES_UNPROVEN")
    acquire = Acquisition(attempt, operation, deadline, bootstrap_sha256, parent_process, owner_raw, phases)
    return wiring.HelperWiring(attempt, operation, deadline, acquire=acquire, bootstrap_sha256=bootstrap_sha256,
                               owner_raw=owner_raw, parent_process=parent_process), acquire


