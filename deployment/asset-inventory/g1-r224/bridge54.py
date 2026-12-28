"""Internal G1 bridge. No process, socket, or Job creation entry point."""
from _sha2 import sha256
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path
import json
import math
import re
import sys
from threading import Lock
from types import ModuleType, SimpleNamespace

from completion import CompletionReader, Progress, confirm_helper

ROOT = Path(__file__).absolute().parents[2]
INV = ROOT / "asset-inventory"


def load_pinned(name, path, expected):
    source = path.read_bytes()
    if sha256(source).hexdigest() != expected or name in sys.modules:
        raise ValueError("SOURCE_PIN_OR_COLLISION")
    module = ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    try:
        exec(compile(source, str(path), "exec"), vars(module))
    except BaseException:
        del sys.modules[name]
        raise
    return module


transport = load_pinned("gateway_transport", INV / "G0-81-29/gateway_transport.py",
    "2f0cfaaa4056e5b529d91b6e2207978e59936b5f2d8d9901b8e15cb6acef4a47")
child23 = load_pinned("g1_child23", ROOT / "PAIR-IO-23/pair_child.py",
    "2bd7693f6f58018cb99fc43ca0f3920ab53a98c56f8780b844066b47a6e7dbcd")


attempt37 = load_pinned("g1_attempt57", INV / "r96/owned_attempt56.py",
    "27bc4f7c2ae7071b8172e1ac80c035cb6ebcc5c3deb6303dd514e2f710f6f084")


@cache
def load_parent_adapter():
    return load_pinned("g1_gateway_parent", INV / "g1-r224/gateway_parent.py",
        "a7ec3646c7eb5370b1775311eb8d7a64584431cf30ea7d7fe808dd9e66ed1812")


def open_fixed_original_pair(life, phases, check_leaf, prepared):
    core, api = prepared
    life.check(phases.first)
    if core._get_api() is not api:
        raise ValueError("G1_TLS_API_CHANGED")
    child23.verify_core_dlls(api)

    @contextmanager
    def opened(accepted, client, deadline):
        life.check(deadline)
        child23.inspect_pair(accepted, client)
        pair = core.open_pair(accepted, client, deadline)
        try:
            # R3 cancel is flag-only, supported while hello/transfer/close spins.
            with life.interrupt(pair.cancel):
                life.check(deadline)
                with pair:
                    yield pair
                    # The fixed core inherits the last transfer limit. Only shorten it.
                    pair.close_deadline = min(pair.close_deadline, phases.close)
                    life.check(pair.close_deadline)
                    check_leaf(pair.close_deadline)
                life.check(pair.close_deadline)
        finally:
            child23.verify_core_dlls(api)
            child23.inspect_pair(accepted, client)
    return opened


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("DUPLICATE_FIELD")
        result[key] = value
    return result


class PipeTurn:
    """One endpoint of a pair of independently deadline-bounded private pipes."""

    def __init__(self, pipe, operation, expected_child, check_owner, cancelled, clock):
        if type(operation) is not str or not re.fullmatch("[0-9a-f]{64}", operation):
            raise ValueError("OPERATION_ID")
        if expected_child is None:
            raise ValueError("CHILD_ID")
        self.pipe, self.operation, self.child = pipe, operation, expected_child
        self.check_owner = check_owner
        self.guard = transport.TimeGuard(cancelled, clock)
        self.used = False
        self.lock = Lock()

    def check(self, deadline):
        self.guard.check(deadline)
        if self.check_owner(self.child, self.pipe) is not True:
            raise ValueError("PIPE_OWNER")

    def claim(self):
        with self.lock:
            if self.used:
                raise ValueError("PIPE_TURN_SPENT")
            self.used = True

    def send(self, kind, payload, deadline, *, peer_may_exit=False):
        self.check(deadline)
        body = json.dumps({"operation": self.operation, "kind": kind, "payload": payload},
                          ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
        if len(body) > 4096 or self.pipe.write_all(body + b"\n", deadline) is not True:
            raise ValueError("PIPE_WRITE_UNCONFIRMED")
        if self.pipe.close_write(deadline) is not True:
            raise ValueError("PIPE_WRITE_CLOSE")
        if peer_may_exit:
            self.guard.check(deadline)
        else:
            self.check(deadline)

    def receive(self, kind, deadline):
        self.check(deadline)
        line = self.pipe.read_line(4097, deadline)
        if type(line) is not bytes or not 1 < len(line) <= 4097 or not line.endswith(b"\n"):
            raise ValueError("PIPE_FRAME")
        frame = json.loads(line.decode("ascii"), object_pairs_hook=unique_object)
        if (type(frame) is not dict or set(frame) != {"operation", "kind", "payload"}
                or frame["operation"] != self.operation or frame["kind"] != kind):
            raise ValueError("PIPE_CORRELATION")
        if self.pipe.read_line(1, deadline) != b"":
            raise ValueError("PIPE_TRAILING_DATA")
        self.check(deadline)
        return frame["payload"]

    @contextmanager
    def owned(self, deadline):
        self.claim()
        try:
            self.check(deadline)
            yield
        except BaseException:
            # This handle belongs only to the current operation. The outside
            # supervisor must also enforce its own deadline and stop ownership.
            self.pipe.abort_owned()
            raise


class ChildBridge:
    def __init__(self, channel, phases, life):
        self.channel = channel
        self.phases, self.life = phases, life
        self.turn = transport.GatewayTurn()
        self.completion_deadline = None

    def prepare_tls(self):
        from preparation import Preparation
        if hasattr(self, "_prepared"):
            raise ValueError("G1_PREP_SPENT")
        self._prepared = None
        def load():
            core = child23.load_core(child23.CORE_PIN)
            api = core._get_api()
            child23.verify_core_dlls(api)
            return core, api
        self._prepared = Preparation(self.channel.operation, self.channel.pipe, self.channel).child(
            self.phases.first, load)

    def run(self, question, accepted, client, *, monotonic, wall, leaves=transport.original_leaf_windows):
        prepared = getattr(self, "_prepared", None)
        self._prepared = None
        if prepared is None:
            raise ValueError("G1_TLS_NOT_PREPARED")
        self.completion_guard = transport.TimeGuard(self.life.cancelled, monotonic, wall)
        self.close_deadline = None

        def checked_leaves(pair, left, right):
            windows = leaves(pair, left, right)
            now, civil = self.completion_guard.check(self.phases.first)
            # The fixed core requires True's deadline to equal the hello bound.
            # If a leaf would expire earlier, decline True rather than extending it.
            if len(windows) != 2 or any(now + end - civil < self.phases.first for _, end in windows):
                raise ValueError("G1_FIRST_EXCEEDS_LEAF")
            self.leaf_windows = windows
            return windows

        def before_close(deadline):
            self.check(deadline)
            self.close_deadline = deadline

        return self.turn.run(question, accepted, client, self.call_parent,
                             handshake_until=self.phases.first, overall_until=self.phases.overall,
                             reply_until=lambda: self.phases.reverse, cancelled=self.life.cancelled,
                             open_pair=lambda: open_fixed_original_pair(self.life, self.phases, before_close, prepared),
                             leaves=checked_leaves, monotonic=monotonic, wall=wall)

    def check(self, deadline):
        _, civil = self.completion_guard.check(deadline)
        if not all(start <= civil < end for start, end in self.leaf_windows):
            raise ValueError("G1_COMPLETION_LEAF_EXPIRED")

    def call_parent(self, binding, received, deadline):
        self.completion_deadline = min(deadline, self.phases.overall)
        parent_until = min(deadline, self.phases.parent)
        with self.channel.owned(parent_until):
            if type(received) is not bytes or received != b"2 + 2":
                raise ValueError("AUTHENTICATED_REQUEST")
            self.channel.send("request", {"question": received.hex(), "deadline": parent_until,
                                          "completion_until": self.completion_deadline}, parent_until)
            data = self.channel.receive("result", parent_until)
            if type(data) is not dict or set(data) != {"answer", "matches", "exit", "reply"}:
                raise ValueError("PIPE_RESULT")
            if (data["answer"] is not None and type(data["answer"]) is not str or
                    data["matches"] is not None and type(data["matches"]) is not bool or
                    (data["answer"] is None) != (data["matches"] is None) or
                    type(data["exit"]) is not bool):
                raise ValueError("PIPE_RESULT")
            reply = data["reply"]
            if reply is not None and (reply != "34" or data["answer"] != "4"
                                      or data["matches"] is not True or data["exit"] is not True):
                raise ValueError("PIPE_RESULT")
            answer = None if data["answer"] is None else SimpleNamespace(
                decoded_answer=data["answer"], matches_expected=data["matches"])
            return transport.ParentResult(binding, answer, data["exit"],
                                          None if reply is None else bytes.fromhex(reply))


@dataclass(frozen=True, eq=False)
class ParentOperation:
    """Parent-only admission identity. The wire carries operation_id, not this object."""
    operation_id: str

    def __post_init__(self):
        if type(self.operation_id) is not str or not re.fullmatch("[0-9a-f]{64}", self.operation_id):
            raise ValueError("OPERATION_ID")


class ParentBridge:
    def __init__(self, channel, adapter, binding, phases):
        if type(binding) is not ParentOperation or channel.operation != binding.operation_id:
            raise ValueError("PARENT_OPERATION")
        self.channel, self.adapter, self._binding = channel, adapter, binding
        self.result = None
        self.reply_deadline = None
        self.completion_deadline = None
        self.phases = phases
        self.response_written = False

    def serve_once(self, deadline):
        parent_until = min(deadline, self.phases.parent)
        with self.channel.owned(parent_until):
            request = self.channel.receive("request", parent_until)
            if (type(request) is not dict or set(request) != {"question", "deadline", "completion_until"}
                    or request["question"] != b"2 + 2".hex()
                    or not all(type(request[key]) is float and math.isfinite(request[key])
                               for key in ("deadline", "completion_until"))
                    or not 0 < request["deadline"] <= request["completion_until"] <= deadline):
                raise ValueError("PIPE_REQUEST")
            self.completion_deadline = request["completion_until"]
            deadline = min(parent_until, request["deadline"])
            self.channel.check(deadline)
            binding = self._binding
            self.result = result = self.adapter(binding, bytes.fromhex(request["question"]), deadline)
            if type(result) is not transport.ParentResult or result.binding is not binding:
                raise ValueError("PARENT_BINDING")
            answer = result.answer_at_done
            self.reply_deadline = deadline
            self.channel.send("result", {
                "answer": None if answer is None else answer.decoded_answer,
                "matches": None if answer is None else answer.matches_expected,
                "exit": result.exit_confirmed,
                "reply": None if result.reply is None else result.reply.hex(),
            }, deadline, peer_may_exit=True)
            self.response_written = True
        return self.result


def serve_admitted_once(attempt, binding, deadline, create_helper, create_engine,
                        make_parent_channel, completion, progress, phases):
    """Keep the admitted lease through the outside observer's helper completion."""
    if type(attempt) is not attempt37.Attempt or type(binding) is not ParentOperation:
        raise ValueError("PARENT_OPERATION")
    if type(completion) is not CompletionReader or type(progress) is not Progress:
        raise ValueError("COMPLETION_BOUNDARY")
    parent = load_parent_adapter()

    def exchange(helper, admitted):
        channel = make_parent_channel(helper, binding.operation_id)
        if (type(channel) is not PipeTurn or channel.pipe is not helper.exchange
                or channel.child is not helper.native.process):
            raise ValueError("PARENT_CHANNEL_NOT_OWNED")
        adapter = parent.ParentAdapter(admitted, cancelled=admitted.cancelled, clock=admitted.clock)
        bridge = ParentBridge(channel, adapter, binding, phases)
        try:
            result = bridge.serve_once(deadline)
        finally:
            progress.parent_result = bridge.result
            progress.response_written = bridge.response_written
        if (result.exit_confirmed is not True or type(result.reply) is not bytes
                or not result.reply):
            raise ValueError("PARENT_REPLY_UNCONFIRMED")
        # Both application pipes can be at EOF now. A separate observer still
        # must confirm TLS shutdown and the original helper's natural exit.
        notice = completion.read(channel.guard, bridge.completion_deadline)
        confirm_helper(notice, binding, helper, result.reply, progress)
        channel.guard.check(bridge.completion_deadline)
        return result

    try:
        return attempt.run(binding, deadline, create_helper, create_engine, exchange)
    except Exception as exc:
        progress.error = type(exc).__name__
        raise
    finally:
        progress.cleanup_complete = attempt.cleanup_complete if attempt.consumed else None


class SupervisorBoundary:
    """For the later G1 owner, holding the original child's process and pipe handles."""

    def __init__(self, channel, child_exit_verified, stop_owned):
        self.channel = channel
        self.child_exit_verified = child_exit_verified
        self.stop_owned = stop_owned

    def finish(self, tls_evidence, deadline):
        try:
            self.channel.guard.check(deadline)
            if (tls_evidence.error is not None or tls_evidence.tls_received is not True
                    or tls_evidence.closed is not True
                    or self.child_exit_verified(self.channel.child, self.channel.pipe, deadline) is not True):
                raise ValueError("CHILD_OR_TLS_UNCONFIRMED")
            self.channel.guard.check(deadline)
        except BaseException:
            try:
                self.channel.pipe.abort_owned()
            finally:
                self.stop_owned(self.channel.child)
            raise
