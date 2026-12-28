"""Parent-side conversion and owned-pipe contract. Contains no process launcher."""
import hashlib
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from threading import Lock
import time

from gateway_transport import ParentResult, TimeGuard

PIPE = Path(__file__).absolute().parent.parent / "g1-r224/gateway_pipe.py"
PIN = "f6ba0d789c1130a980309fd4ebafb9e184331e17bb46bd74ba0c9d2adbcdc904"
GEN_SHA = "ee9d50ea1ccf6941d4885c3f45c78c545538c954b26ea23bc8c4d06e84e291b9"


@dataclass(frozen=True)
class ExitReceipt:
    binding: object
    exit_code: int
    stdout_eof: bool
    stderr_eof: bool
    job_query_ok: bool
    job_total: int
    job_active: int
    job_terminated: int

    def confirms(self, binding):
        return (self.binding is binding and self.stdout_eof is True and self.stderr_eof is True
                and self.job_query_ok is True
                and all(type(value) is int and value == expected for value, expected in (
                    (self.exit_code, 0), (self.job_total, 1), (self.job_active, 0), (self.job_terminated, 0))))


@cache
def fixed_exchange():
    source = PIPE.read_bytes()
    if hashlib.sha256(source).hexdigest() != PIN:
        raise ValueError("EXCHANGE_PIN")
    namespace = {"__file__": str(PIPE), "__name__": "g1_fixed_exchange"}
    exec(compile(source, str(PIPE), "exec"), namespace)
    return namespace["Exchange"], namespace["load_codec"]()


class ParentAdapter:
    def __init__(self, owner, *, cancelled, clock=time.monotonic):
        if owner is None:
            raise RuntimeError("ENGINE_OWNER_UNAVAILABLE")
        self.exchange, self.codec = fixed_exchange()
        self.owner = owner
        self.cancelled = cancelled
        self.clock = clock
        self.used = False
        self._claim = Lock()

    def __call__(self, binding, payload, deadline):
        with self._claim:
            if self.used:
                raise ValueError("PARENT_TURN_SPENT")
            self.used = True
        work = None
        receipt = None
        receipt_conflict = False
        guard = TimeGuard(self.cancelled, self.clock)

        def observe_exit(value):
            nonlocal receipt, receipt_conflict
            if type(value) is not ExitReceipt or (receipt is not None and value is not receipt):
                receipt_conflict = True
                raise ValueError("ENGINE_EXIT_RECEIPT")
            receipt = value

        try:
            if type(payload) is not bytes or payload != b"2 + 2":
                raise ValueError("PARENT_REQUEST")
            guard.check(deadline)
            work = self.exchange(self.codec, binding, payload.decode("utf-8", "strict"))
            command = work.take_input(binding)
            if len(work.prompt_ids) != 27 or hashlib.sha256(command).hexdigest() != GEN_SHA:
                raise ValueError("GEN_PIN")
            # run_owned must enforce this deadline independently, keep the
            # dedicated stdout, and stop only the Job it owns on failure.
            def feed(line):
                guard.check(deadline)
                work.feed(binding, line)

            reported = self.owner.run_owned(binding, command, feed, observe_exit, deadline)
            observe_exit(reported)
            if receipt_conflict or not receipt.confirms(binding):
                raise ValueError("ENGINE_EXIT_UNCONFIRMED")
            guard.check(deadline)
            answer = work.finish(binding, stdout_eof=True)
            return ParentResult(binding, work.answer_at_done, True, answer.encode("utf-8"), receipt)
        except Exception as exc:
            import re,traceback
            self.owner.failure=(type(exc).__name__,str(exc) if re.fullmatch('[A-Z_0-9]{1,70}',str(exc)) else None,
                getattr(exc,'winerror',None),[(Path(f.filename).name,f.lineno) for f in traceback.extract_tb(exc.__traceback__)],
                len(work.output_ids) if work is not None else None)
            confirmed = not receipt_conflict and receipt is not None and receipt.confirms(binding)
            return ParentResult(binding, work.answer_at_done if work else None, confirmed, None, receipt)
