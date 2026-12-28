"""Independent, one-shot completion input for an owned G1 helper."""
from dataclasses import dataclass
from threading import Event, Lock


@dataclass(frozen=True)
class Notice:
    binding: object
    pipe: object
    process: object
    job: object
    tls_received_bytes: bytes | None
    tls_closed: bool
    tls_error: str | None
    exit_code: int | None
    stdout_eof: bool
    stderr_eof: bool
    job_query_ok: bool
    job_total: int | None
    job_active: int | None
    job_terminated: int | None


@dataclass
class Progress:
    parent_result: object = None
    response_written: bool = False
    tls_received_bytes: bytes | None = None
    tls_closed: bool | None = None
    notice: Notice | None = None
    helper_exit_confirmed: bool = False
    cleanup_complete: bool | None = None
    error: str | None = None


class CompletionReader:
    def __init__(self):
        self._ready = Event()
        self._lock = Lock()
        self._notice = None
        self._published = self._started = self._closed = False

    def _publish(self, notice):
        with self._lock:
            if self._published or self._closed:
                raise ValueError("COMPLETION_ALREADY_PUBLISHED_OR_CLOSED")
            self._notice = notice
            self._published = True
            self._ready.set()

    def read(self, guard, deadline):
        with self._lock:
            if self._started:
                raise ValueError("COMPLETION_ALREADY_READ")
            self._started = True
        try:
            while True:
                now, = guard.check(deadline)
                if self._ready.wait(min(0.02, deadline - now)):
                    guard.check(deadline)
                    with self._lock:
                        return self._notice
        finally:
            with self._lock:
                self._closed = True


def completion_channel():
    """Give the reader to the parent and the publisher only to the outside observer."""
    reader = CompletionReader()
    return reader, reader._publish


def confirm_helper(notice, binding, helper, reply, progress):
    native = helper.native
    if (type(notice) is not Notice or notice.binding is not binding
            or notice.pipe is not helper.exchange or notice.process is not native.process
            or notice.job is not native.job):
        raise ValueError("HELPER_COMPLETION_IDENTITY")
    progress.notice = notice
    if type(notice.tls_received_bytes) is bytes and notice.tls_received_bytes == reply:
        progress.tls_received_bytes = notice.tls_received_bytes
        progress.tls_closed = notice.tls_closed is True and notice.tls_error is None
    if progress.tls_closed is not True:
        raise ValueError("HELPER_TLS_UNCONFIRMED")
    if (not native.job or native.assigned is not True
            or notice.stdout_eof is not True or notice.stderr_eof is not True
            or notice.job_query_ok is not True
            or any(type(value) is not int or value != expected for value, expected in (
                (notice.exit_code, 0), (notice.job_total, 1),
                (notice.job_active, 0), (notice.job_terminated, 0)))):
        raise ValueError("HELPER_EXIT_UNCONFIRMED")

    # Recheck the actual retained helper handles, independent of notice claims.
    code = native.stopped_code()
    ok, total, active, terminated = native.accounting()
    if (type(code) is not int or code != 0 or ok is not True
            or any(type(value) is not int or value != expected
                   for value, expected in ((total, 1), (active, 0), (terminated, 0)))):
        raise ValueError("HELPER_EXIT_READBACK")
    progress.helper_exit_confirmed = True
