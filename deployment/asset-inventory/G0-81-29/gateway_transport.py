"""Single request on a caller-owned TLS pair. This module has no launch entry."""
from _sha2 import sha256
from dataclasses import dataclass
from datetime import datetime, timezone
import math
from pathlib import Path
import re
import sys
from threading import Lock
import time
from types import ModuleType

ROOT = Path(__file__).absolute().parents[2]
CORE = ROOT / "PAIR-IO-23/pair_tls.py"
CORE_SHA = "b575475fe6aabe3accb4927218af791f458a23ca5254e70d75c40a317193f3e7"


def load_fixed_core():
    source = CORE.read_bytes()
    if sha256(source).hexdigest() != CORE_SHA or "g1_fixed_pair_tls" in sys.modules:
        raise ValueError("CORE_PIN_OR_RELOAD")
    module = ModuleType("g1_fixed_pair_tls")
    module.__file__ = str(CORE)
    sys.modules[module.__name__] = module
    exec(compile(source, str(CORE), "exec"), vars(module))
    return module.open_pair


def tlv(data, offset, tag):
    if offset + 2 > len(data) or data[offset] != tag:
        raise ValueError("PUBLIC_LEAF_DER")
    size = data[offset + 1]
    start = offset + 2
    if size >= 128:
        width = size - 128
        if not 1 <= width <= 3 or start + width > len(data) or data[start] == 0:
            raise ValueError("PUBLIC_LEAF_DER")
        size = int.from_bytes(data[start:start + width], "big")
        if size < 128:
            raise ValueError("PUBLIC_LEAF_DER")
        start += width
    end = start + size
    if end > len(data):
        raise ValueError("PUBLIC_LEAF_DER")
    return data[start:end], end


def leaf_window(der):
    cert, end = tlv(der, 0, 0x30)
    if end != len(der):
        raise ValueError("PUBLIC_LEAF_DER")
    tbs, _ = tlv(cert, 0, 0x30)
    _, cursor = tlv(tbs, 0, 0xa0)  # Fixed core issues X.509 v3.
    for tag in (0x02, 0x30, 0x30):  # serial, signature, issuer
        _, cursor = tlv(tbs, cursor, tag)
    validity, _ = tlv(tbs, cursor, 0x30)
    times = []
    cursor = 0
    for _ in range(2):
        tag = validity[cursor:cursor + 1]
        if tag not in (b"\x17", b"\x18"):
            raise ValueError("PUBLIC_LEAF_TIME")
        raw, cursor = tlv(validity, cursor, tag[0])
        digits = 12 if tag == b"\x17" else 14
        if not re.fullmatch(rb"[0-9]{%d}Z" % digits, raw):
            raise ValueError("PUBLIC_LEAF_TIME")
        stamp = raw.decode("ascii")
        if digits == 12:
            stamp = ("19" if int(stamp[:2]) >= 50 else "20") + stamp
        times.append(datetime.strptime(stamp, "%Y%m%d%H%M%SZ").replace(tzinfo=timezone.utc).timestamp())
    if cursor != len(validity) or not times[0] < times[1]:
        raise ValueError("PUBLIC_LEAF_TIME")
    return tuple(times)


def original_leaf_windows(pair, accepted, client):
    if pair.sockets[0] is not accepted or pair.sockets[1] is not client:
        raise ValueError("PAIR_IDENTITY")
    core = pair.core
    if not core.ready:
        raise ValueError("PAIR_NOT_AUTHENTICATED")
    windows = []
    for side in (0, 1):
        core.peer(side)
        leaf = core.a.SSL_get0_peer_certificate(core.streams[side])
        actual = core.der(leaf) if leaf else None
        if actual is None or actual != core.expected[side]:
            raise ValueError("PAIR_PUBLIC_LEAF")
        windows.append(leaf_window(actual))
    return tuple(windows)


@dataclass(frozen=True)
class ParentResult:
    binding: object
    answer_at_done: object
    exit_confirmed: bool
    reply: bytes | None
    exit_receipt: object = None


@dataclass
class Evidence:
    parent: ParentResult | None = None
    tls_received: bool = False
    reverse_started: bool = False
    reverse_returned: bool = False
    received_bytes: bytes | None = None
    closed: bool = False
    error: str | None = None


class TimeGuard:
    def __init__(self, cancelled, monotonic, wall=None):
        self.cancelled, self.monotonic, self.wall = cancelled, monotonic, wall
        self.previous = None

    def check(self, limit):
        if self.cancelled() is not False:
            raise ValueError("CANCEL_OR_UNKNOWN")
        sample = (self.monotonic(),) if self.wall is None else (self.monotonic(), self.wall())
        if (not all(type(v) in (int, float) and math.isfinite(v) for v in (*sample, limit))
                or sample[0] >= limit
                or self.previous is not None and any(a < b for a, b in zip(sample, self.previous))):
            raise ValueError("CLOCK_OR_DEADLINE")
        self.previous = sample
        return sample


class GatewayTurn:
    """Owner supplies the original sockets and its one authenticated parent channel."""

    def __init__(self):
        self.used = False
        self._claim = Lock()
        self.evidence = Evidence()

    def run(self, question, accepted, client, parent_call, *, handshake_until, overall_until,
            reply_until, cancelled, open_pair=load_fixed_core, leaves=original_leaf_windows,
            monotonic=time.monotonic, wall=time.time):
        with self._claim:
            if self.used:
                raise ValueError("TURN_SPENT")
            self.used = True
        evidence = self.evidence
        try:
            if type(question) is not str or question != "2 + 2":
                raise ValueError("REQUEST")
            if not all(type(x) is float and math.isfinite(x) for x in (handshake_until, overall_until)):
                raise ValueError("DEADLINE")
            if handshake_until > overall_until:
                raise ValueError("DEADLINE_OR_CANCEL")
            guard = TimeGuard(cancelled, monotonic, wall)
            guard.check(handshake_until)
            binding = object()
            factory = open_pair()
            body_completed = False
            with factory(accepted, client, handshake_until) as pair:
                windows = leaves(pair, accepted, client)
                if len(windows) != 2 or not all(
                    type(start) in (int, float) and type(end) in (int, float)
                    and math.isfinite(start) and math.isfinite(end) and start < end
                    for start, end in windows
                ):
                    raise ValueError("LEAF_COUNT")
                observed_mono, observed_wall = guard.check(handshake_until)
                leaf_until = min(observed_mono + end - observed_wall for _, end in windows)

                def check(limit):
                    _, clock = guard.check(min(limit, leaf_until, overall_until))
                    if not all(start <= clock < end for start, end in windows):
                        raise ValueError("DEADLINE_CANCEL_OR_LEAF")

                check(handshake_until)
                payload = pair.transfer(True, question.encode("utf-8"), handshake_until)
                check(handshake_until)
                if type(payload) is not bytes or payload != b"2 + 2":
                    raise ValueError("SERVER_REQUEST")
                result = parent_call(binding, payload, min(overall_until, leaf_until))
                if type(result) is not ParentResult or result.binding is not binding:
                    raise ValueError("PARENT_RESULT")
                evidence.parent = result
                if result.exit_confirmed is not True or type(result.reply) is not bytes or not result.reply:
                    raise ValueError("PARENT_UNCONFIRMED")
                answer = result.answer_at_done
                if (answer is None or answer.matches_expected is not True or
                        type(answer.decoded_answer) is not str or
                        result.reply != answer.decoded_answer.encode("utf-8", "strict")):
                    raise ValueError("PARENT_ANSWER_MISMATCH")
                latest = reply_until()
                if type(latest) is not float or not math.isfinite(latest):
                    raise ValueError("REPLY_DEADLINE")
                reverse_until = min(latest, overall_until, leaf_until)
                check(reverse_until)
                evidence.reverse_started = True
                received = pair.transfer(False, result.reply, reverse_until)
                evidence.reverse_returned = True
                if type(received) is bytes:
                    evidence.received_bytes = received
                if type(received) is not bytes or received != result.reply:
                    raise ValueError("TLS_REPLY")
                evidence.tls_received = True
                check(reverse_until)
                body_completed = True
            if not body_completed:
                raise ValueError("TLS_CONTEXT_SUPPRESSED_FAILURE")
            evidence.closed = True
            check(reverse_until)
        except Exception:
            evidence.error = "UNCONFIRMED"
        return evidence
