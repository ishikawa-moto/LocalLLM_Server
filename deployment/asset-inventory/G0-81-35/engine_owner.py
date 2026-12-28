"""Owned Engine process/pipe adapter. There is no production launch entry."""
import ctypes as c
from ctypes import wintypes as w
from threading import Event, Lock, Thread
import time


class NativeJob:
    """Attach an externally prepared suspended process to an exclusive Job."""

    def __init__(self, api23, process, thread, commit_cap_bytes):
        if type(commit_cap_bytes) is not int or commit_cap_bytes <= 0:
            raise ValueError("G1_APPROVED_CAP_REQUIRED")
        self.process, self.thread = process, thread
        self.api23 = api23
        self.create, self.set_limits, self.assign, self.query, self.close = api23.job_functions()
        api = api23.windows_api
        self.terminate = api("kernel32", "TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
        self.terminate_process = api("kernel32", "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
        self.resume = api("kernel32", "ResumeThread", w.DWORD, w.HANDLE)
        self.wait = api("kernel32", "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        self.exit_code = api("kernel32", "GetExitCodeProcess", w.BOOL, w.HANDLE, c.POINTER(w.DWORD))
        self.member = api("kernel32", "IsProcessInJob", w.BOOL, w.HANDLE, w.HANDLE, c.POINTER(w.BOOL))
        self.cap = commit_cap_bytes
        self.job = None
        self.assigned = False
        self.verified = False

    def attach_suspended(self, verify_owner):
        if self.job is not None or verify_owner(self.process, self.thread) is not True:
            raise ValueError("SUSPENDED_OWNER")
        self.verified = True
        self.job = self.create(None, None)
        if not self.job:
            raise c.WinError(c.get_last_error())
        limits = self.api23.JobLimits()
        flags = 0x0008 | 0x0200 | 0x2000  # one member, Job commit cap, kill on close
        limits.basic.flags, limits.basic.active, limits.job_mem = flags, 1, self.cap
        if not self.set_limits(self.job, 9, c.byref(limits), c.sizeof(limits)):
            raise c.WinError(c.get_last_error())
        actual = self.api23.JobLimits()
        if (not self.query(self.job, 9, c.byref(actual), c.sizeof(actual), None)
                or (actual.basic.flags, actual.basic.active, actual.job_mem) != (flags, 1, self.cap)):
            raise ValueError("JOB_LIMIT_READBACK")
        if not self.assign(self.job, self.process):
            raise c.WinError(c.get_last_error())
        self.assigned = True
        if not self.bound():
            raise ValueError("JOB_MEMBERSHIP")

    def bound(self):
        present = w.BOOL()
        return (self.assigned and bool(self.member(self.process, self.job, c.byref(present)))
                and bool(present.value) and self.accounting()[:3] == (True, 1, 1))

    def resume_verified(self):
        if not self.bound() or self.resume(self.thread) != 1:
            raise ValueError("RESUME_UNCONFIRMED")

    def accounting(self):
        data = self.api23.JobAccounting()
        ok = self.job and self.query(self.job, 1, c.byref(data), c.sizeof(data), None)
        return (True, data.total, data.active, data.terminated) if ok else (False, None, None, None)

    def stopped_code(self):
        code = w.DWORD()
        if self.wait(self.process, 0) == 0 and self.exit_code(self.process, c.byref(code)):
            return int(code.value)
        return None

    def stop_owned(self):
        if self.assigned:
            self.terminate(self.job, 125)
        elif self.verified:
            self.terminate_process(self.process, 125)

    def close_owned(self):
        handles = (self.job, self.thread, self.process)
        self.job = self.thread = self.process = None
        return all([bool(self.close(handle)) for handle in handles if handle])


class EngineOwner:
    """Adapter passed to 29. Gate, resource guard, and real process are separate bindings."""

    def __init__(self, native, stdin_stdout, stderr, *, receipt_type, check, await_ready,
                 verify_owner, g0_verified, approval_verified, claim_unused, cleanup):
        self.native, self.exchange, self.stderr = native, stdin_stdout, stderr
        self.receipt_type, self.check, self.await_ready = receipt_type, check, await_ready
        self.verify_owner, self.cleanup = verify_owner, cleanup
        self.g0_verified, self.approval_verified, self.claim_unused = (
            g0_verified, approval_verified, claim_unused)
        self._lock, self._used = Lock(), False

    def run_owned(self, binding, command, feed, observe_exit, deadline):
        with self._lock:
            if self._used:
                raise ValueError("ENGINE_TURN_SPENT")
            self._used = True
        if (self.g0_verified(binding) is not True or self.approval_verified(binding) is not True
                or self.claim_unused(binding) is not True):
            raise ValueError("G0_OR_G1_UNCONFIRMED")
        eof = {"stdout": False, "stderr": False}
        errors = []
        reader = None
        watchdog = None
        done = Event()

        def watch():
            while not done.wait(0.025):
                try:
                    self.check(deadline)
                except Exception as error:
                    errors.append(error)
                    self.native.stop_owned()
                    return

        def drain_stderr():
            try:
                while self.stderr.read_line(4096, deadline):
                    self.check(deadline)
                eof["stderr"] = True
            except Exception as error:
                errors.append(error)

        try:
            self.check(deadline)
            self.native.attach_suspended(self.verify_owner)
            watchdog = Thread(target=watch, daemon=True)
            watchdog.start()
            reader = Thread(target=drain_stderr, daemon=True)
            reader.start()
            self.check(deadline)
            self.native.resume_verified()
            if self.await_ready(self.exchange, deadline) is not True:
                raise ValueError("ENGINE_READY_UNCONFIRMED")
            self.check(deadline)
            if self.exchange.write_all(command, deadline) is not True:
                raise ValueError("GEN_WRITE_UNCONFIRMED")
            if self.exchange.close_write(deadline) is not True:
                raise ValueError("GEN_EOF_UNCONFIRMED")
            while line := self.exchange.read_line(4097, deadline):
                self.check(deadline)
                feed(line)
            eof["stdout"] = True
            self.cleanup.wait_until_exit(self.native, reader, deadline)
            if reader.is_alive() or errors or not eof["stderr"] or self.native.stopped_code() is None:
                raise ValueError("ENGINE_OR_PIPE_EXIT_UNCONFIRMED")
        except BaseException:
            self.native.stop_owned()
            raise
        finally:
            done.set()
            try:
                if watchdog is not None:
                    watchdog.join(max(0.0, self.cleanup.deadline - self.cleanup.clock()))
                    if watchdog.is_alive():
                        raise TimeoutError("ENGINE_WATCHDOG_UNCONFIRMED")
                self.cleanup.drain_owned(self.exchange, self.stderr, reader)
            finally:
                try:
                    receipt = self.receipt_type(binding, self.native.stopped_code(), eof["stdout"],
                                                eof["stderr"], *self.native.accounting())
                    observe_exit(receipt)
                finally:
                    if watchdog is not None and watchdog.is_alive():
                        # The retained handles remain owned by the outside supervisor.
                        raise TimeoutError("ENGINE_WATCHDOG_HANDLES_RETAINED")
                    if not self.native.close_owned():
                        raise ValueError("ENGINE_HANDLE_CLOSE_UNCONFIRMED")
        return receipt


class Cleanup:
    def __init__(self, cleanup_deadline, *, clock=time.monotonic, pause=time.sleep):
        self.deadline, self.clock, self.pause = cleanup_deadline, clock, pause

    def wait_until_exit(self, native, reader, deadline):
        while self.clock() < deadline:
            if native.stopped_code() is not None and not reader.is_alive():
                return
            self.pause(min(0.01, max(0.0, deadline - self.clock())))
        raise TimeoutError("ENGINE_EXIT_DEADLINE")

    def drain_owned(self, exchange, stderr, reader):
        closed = [pipe.abort_owned() for pipe in (exchange, stderr)]
        if reader is not None and reader.is_alive():
            reader.join(max(0.0, self.deadline - self.clock()))
        while self.clock() < self.deadline:
            reaped = [pipe.api.reap() for pipe in (exchange, stderr)]
            if all(reaped) and (reader is None or not reader.is_alive()):
                if all(closed):
                    return
                break
            self.pause(min(0.01, max(0.0, self.deadline - self.clock())))
        raise TimeoutError("OWNED_PIPE_CLEANUP_UNCONFIRMED")
