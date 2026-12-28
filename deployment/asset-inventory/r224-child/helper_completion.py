"""G1 completion sender and outside observer. No OS creator or executable entry."""
from _sha2 import sha256
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
import math
from pathlib import Path
import re
import sys
from threading import Lock, Thread
import time
from types import ModuleType

INV = Path(__file__).absolute().parents[1]


def fixed(name, path, digest):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest or name in sys.modules:
        raise ValueError("G1_SOURCE_PIN")
    module = ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    try:
        exec(compile(raw, str(path), "exec"), vars(module))
    except BaseException:
        del sys.modules[name]
        raise
    return module


completion = fixed("completion", INV / "G0-81-39/completion.py",
                   "8306189526d4f5680b92dc99e14cd342d11982e608f6bffd73941c5e4c8e54ac")
bridge = fixed("g1_bridge57", Path(__file__).absolute().with_name("bridge54.py"),
               "efb5aaf40da727a6ce17ec3d04b33b2a21e307b1ab6a45027d20d69ec8119724")
io35 = fixed("g1_pipe35", INV / "r94/io/win32_io.py",
             "511cb762891332566c8b7d36db198c5b6d6e4e87f1154d197b87839152f7735f")
job35 = fixed("g1_job35", INV / "G0-81-35/engine_owner.py",
              "006e626fa0be91e3164912ab84a7fc3bd46c519c39f4240cc2e707ce1e5dbf34")
_native37 = bridge.attempt37

_PREFIX = b"G1-CLOSE/1 "
_FRAME = re.compile(rb"G1-CLOSE/1 ([0-9a-f]{64}) ([0-9a-f]{2})\n")
_FRAME_BYTES = len(_PREFIX) + 64 + 1 + 2 + 1
_GO_PREFIX = b"G1-GO/1 "


class EvidencePipeAPI(io35.Win32PipeAPI):
    """Win32 overlapped read that represents only broken pipe as EOF."""

    live_guard = None

    def read_some(self, handle, limit, deadline):
        if self.live_guard is not None:
            self.live_guard.check(deadline)
        data = super().read_some(handle, limit, deadline)
        if self.live_guard is not None:
            self.live_guard.check(deadline)
        return data

    def write_once(self, handle, data, deadline):
        if self.live_guard is not None:
            self.live_guard.check(deadline)
        accepted = super().write_once(handle, data, deadline)
        if self.live_guard is not None:
            self.live_guard.check(deadline)
        return accepted

    def read_evidence(self, handle, limit, deadline):
        now = self.clock()
        if not math.isfinite(deadline) or now >= deadline or not 1 <= limit <= _FRAME_BYTES + 1:
            raise TimeoutError("HELPER_EVIDENCE_READ_BOUND")
        buffer = c.create_string_buffer(limit)
        op = io35.Overlapped()
        size = w.DWORD()
        retain = True
        record = self.begin_io(op, (buffer, size))
        event = record[0]
        try:
            if not self.read(handle, buffer, limit, c.byref(size), c.byref(op)):
                error = c.get_last_error()
                retain = error in (996, 997)
                if error == 109:
                    return None
                if error != 997:
                    raise OSError("HELPER_EVIDENCE_READ")
                retain = True
                wait_ms = min(0xfffffffe, max(0, math.floor((deadline - self.clock()) * 1000)))
                if self.wait(event, wait_ms) != 0:
                    self.cancel(handle, c.byref(op))
                    raise TimeoutError("HELPER_EVIDENCE_READ_DEADLINE")
                ok = self.result(handle, c.byref(op), c.byref(size), False)
                error = c.get_last_error()
                retain = not ok and error in (996, 997)
                if not ok:
                    if error == 109:
                        return None
                    raise OSError("HELPER_EVIDENCE_READ_RESULT")
            retain = False
            if not 1 <= size.value <= limit:
                raise ValueError("HELPER_EVIDENCE_ZERO_OR_SIZE")
            return buffer.raw[:size.value]
        finally:
            self.finish_io(record, not retain)


@dataclass
class ReadEnd:
    api: object
    inbound: object
    outbound: None = None

    def read(self, limit, deadline):
        return self.api.read_evidence(self.inbound, limit, deadline)


class ChildEvidenceWriter:
    """One dedicated original write handle, separate from the result pipe."""

    def __init__(self, api, handle, parent_process):
        if not handle or not parent_process:
            raise ValueError("CHILD_EVIDENCE_HANDLES")
        self.api, self.outbound, self.parent_process = api, handle, parent_process
        self._used = False
        self._lock = Lock()

    @property
    def handle(self):
        return self.outbound

    def send(self, frame, guard, deadline):
        with self._lock:
            if self._used:
                raise ValueError("CHILD_EVIDENCE_ALREADY_USED")
            self._used = True
        guard.check(deadline)
        if (type(frame) is not bytes or len(frame) != _FRAME_BYTES
                or _FRAME.fullmatch(frame) is None
                or self.api.peer(self.handle, self.parent_process, local_is_server=False) is not True):
            raise ValueError("CHILD_EVIDENCE_ORIGIN")
        if self.api.write_once(self.handle, frame, deadline) is not True:
            raise ValueError("CHILD_EVIDENCE_WRITE")
        if not _native37.keep_owned_write_handle(self, deadline):
            raise ValueError("CHILD_EVIDENCE_CLOSE")
        guard.check(deadline)


def run_child_once(child, writer, question, open_sockets, *, monotonic, wall=time.time):
    """Only the returning fixed GatewayTurn can provide the completion frame."""
    if type(child) is not bridge.ChildBridge or type(writer) is not ChildEvidenceWriter:
        raise ValueError("CHILD_EVIDENCE_BOUNDARY")
    with child.channel.lock:
        if getattr(child.channel, "_bootstrap_claimed", False):
            raise ValueError("HELPER_BOOTSTRAP_SPENT")
        child.channel._bootstrap_claimed = True
    # The resumed child may connect its private endpoints, but cannot begin TLS
    # until the original parent pipe delivers the correlated bootstrap frame.
    deadline = child.phases.first
    child.channel.check(deadline)
    go = _GO_PREFIX + child.channel.operation.encode("ascii") + b"\n"
    if child.channel.pipe.read_line(len(go) + 1, deadline) != go:
        raise ValueError("HELPER_BOOTSTRAP_FRAME")
    child.channel.check(deadline)
    with open_sockets(deadline) as (accepted, client):
        evidence = child.run(question, accepted, client, monotonic=monotonic, wall=wall)
    if (evidence.error is None and evidence.reverse_started is True
            and evidence.reverse_returned is True and evidence.tls_received is True
            and evidence.closed is True and type(evidence.received_bytes) is bytes
            and len(evidence.received_bytes) == 1):
        # The owner's outer socket cleanup must finish inside the TLS close cap too.
        child.check(child.close_deadline)
        frame = (_PREFIX + child.channel.operation.encode("ascii") + b" "
                 + evidence.received_bytes.hex().encode("ascii") + b"\n")
        writer.send(frame, child, child.completion_deadline)
    return evidence


@dataclass(frozen=True)
class Helper:
    owned: object
    stdout: ReadEnd
    stderr: ReadEnd
    resume: object


def own_win32_helper(register, native, exchange, stdout_handle, stderr_handle, evidence_api,
                     verify_suspended, resume):
    """Register exact, already acquired handles before assignment or resume."""
    if (type(native) is not job35.NativeJob or type(exchange) is not io35.PrivatePipe
            or type(evidence_api) is not EvidencePipeAPI or not stdout_handle or not stderr_handle):
        raise ValueError("WIN32_HELPER_HANDLES")
    stdout, stderr = ReadEnd(evidence_api, stdout_handle), ReadEnd(evidence_api, stderr_handle)
    owned = _native37.windows_owned(native, verify_suspended, exchange, stderr, stdout)
    register(owned)
    return Helper(owned, stdout, stderr, resume)


@dataclass
class Observation:
    frame_seen: bool = False
    stdout_eof: bool = False
    stderr_eof: bool = False
    exit_code: int | None = None
    accounting: tuple | None = None
    published: bool = False
    error: str | None = None
    stage: str = "WAIT_FRAME"


class Observer:
    def __init__(self, binding, prepared, state, cancelled, clock):
        self.binding, self.prepared, self.state = binding, prepared, state
        self.native = prepared.owned.native
        self.pipe, self.process, self.job = prepared.owned.exchange, self.native.process, self.native.job
        self.parent_inbound = self.pipe.inbound
        self.stdout, self.stderr = prepared.stdout, prepared.stderr
        self.handles = self.stdout.inbound, self.stderr.inbound
        self.cancelled, self.clock = cancelled, clock
        self._used = False
        self._lock = Lock()

    def check_origin(self, channel, deadline):
        channel.check(deadline)
        if (channel.pipe is not self.pipe or channel.child is not self.process
                or channel.operation != self.binding.operation_id or not self.job
                or self.native.bound() is not True or self.handles[0] == self.handles[1]
                or not all(handle and end.api.peer(handle, self.process, local_is_server=True) is True
                           for end, handle in zip((self.stdout, self.stderr), self.handles))):
            raise ValueError("HELPER_COMPLETION_ORIGIN")
        channel.check(deadline)

    def receive(self, publish, deadline):
        with self._lock:
            if self._used:
                raise ValueError("HELPER_OBSERVER_ALREADY_USED")
            self._used = True
        state = self.state
        guard = bridge.transport.TimeGuard(self.cancelled, self.clock)
        try:
            guard.check(deadline)
            frame = bytearray()
            while True:
                part = self.stdout.read(_FRAME_BYTES + 1 - len(frame), deadline)
                guard.check(deadline)
                if part is None:
                    state.stdout_eof = True
                    break
                if type(part) is not bytes or not part or len(frame) + len(part) > _FRAME_BYTES:
                    raise ValueError("HELPER_COMPLETION_FRAME_LIMIT")
                frame.extend(part)
            parsed = _FRAME.fullmatch(frame)
            if parsed is None or parsed[1] != self.binding.operation_id.encode("ascii"):
                raise ValueError("HELPER_COMPLETION_FRAME")
            state.frame_seen = True
            state.stage = "WAIT_STDERR_EOF"
            if self.stderr.read(1, deadline) is not None:
                raise ValueError("HELPER_COMPLETION_STDERR")
            guard.check(deadline)
            state.stderr_eof = True
            state.stage = "WAIT_NATURAL_EXIT"
            while True:
                now, = guard.check(deadline)
                if (self.prepared.owned.native is not self.native or self.native.process is not self.process
                        or self.native.job is not self.job or self.native.assigned is not True
                        or self.prepared.owned.exchange is not self.pipe
                        or self.pipe.inbound != self.parent_inbound
                        or (self.stdout.inbound, self.stderr.inbound) != self.handles
                        or self.prepared.owned.stop_requested):
                    raise ValueError("HELPER_COMPLETION_HANDLE_CHANGED")
                state.exit_code = self.native.stopped_code()
                if state.exit_code is not None:
                    break
                time.sleep(min(0.01, deadline - now))
            state.stage = "READ_JOB"
            state.accounting = self.native.accounting()
            ok, total, active, forced = state.accounting
            if (ok is not True or any(type(value) is not int or value != expected
                    for value, expected in ((state.exit_code, 0), (total, 1), (active, 0), (forced, 0)))):
                raise ValueError("HELPER_COMPLETION_EXIT")
            guard.check(deadline)
            state.stage = "PUBLISH"
            publish(completion.Notice(self.binding, self.pipe, self.process, self.job,
                                      bytes.fromhex(parsed[2].decode("ascii")), True, None,
                                      state.exit_code, True, True, ok, total, active, forced))
            state.published = True
            state.stage = "DONE"
        except Exception as exc:
            # No textual error message, frame, token value, or response body escapes.
            state.error = type(exc).__name__


def serve_with_observer(attempt, binding, deadline, prepare_helper, create_engine,
                        make_parent_channel, progress, observation, phases):
    """Only an authorized caller can supply OS acquisition; this module cannot create it."""
    reader, publish = completion.completion_channel()
    prepared = None

    def create_helper(register):
        nonlocal prepared
        prepared = prepare_helper(register)
        if type(prepared) is not Helper:
            raise ValueError("HELPER_COMPLETION_HANDOFF")
        return prepared.owned

    def start_observer(helper, op):
        prepared.resume(helper, deadline)
        channel = make_parent_channel(helper, op, deadline)
        if type(channel) is not bridge.PipeTurn or prepared.owned is not helper:
            raise ValueError("HELPER_COMPLETION_CHANNEL")
        observer = Observer(binding, prepared, observation, attempt.cancelled, attempt.clock)
        observer.check_origin(channel, phases.first)
        worker = _native37.RetainedWorker(Thread, lambda: observer.receive(publish, deadline))
        helper.threads.append(worker)
        worker.start()
        observer.check_origin(channel, phases.first)
        go = _GO_PREFIX + op.encode("ascii") + b"\n"
        if channel.pipe.write_all(go, phases.first) is not True:
            raise ValueError("HELPER_BOOTSTRAP_WRITE")
        channel.check(phases.first)
        return channel

    return bridge.serve_admitted_once(attempt, binding, deadline, create_helper, create_engine,
                                      start_observer, reader, progress, phases)
