"""G1-only Engine creation in an already configured Job."""
from contextlib import ExitStack
import ctypes as c
from hashlib import sha256
import json
from pathlib import Path
import re
from secrets import token_hex
from subprocess import list2cmdline
from threading import get_ident

import helper_wiring as wiring
import g1_review
from g1_parent import Receipt, _START_LOCK
from g1_windows import NoHandle, native_windows, pipe_names

CANDIDATE = Path(__file__).with_name("projection.json")
CANDIDATE_SHA = "cd249092afbb40af4d5c4dcdfc7d9b82fd4acc302c1f42707438b12d41bff70f"
ENGINE_SHA = "69260c4c96084a05b270db2b0ac1175da63fb079dac2634679689982910a8923"
READY = re.compile(rb"READY 131072(?: [A-Za-z0-9_.=-]+)*\r?\n")
LIMIT_FLAGS = 0x2208


_INFO = re.compile(rb"INFO [ -~]{1,2048}\r?\n")
_INFO_FIELD = re.compile(rb"([a-z][a-z_0-9]{0,47})=([!-~]{1,96})")
_REQUIRED_INFO = {b"logit_bias": b"1", b"context": b"131072", b"kv": b"int8",
                  b"prefill_cap": b"512", b"engine": b"0.1.81"}


def engine_info(line):
    if _INFO.fullmatch(line) is None:
        return None
    fields = {}
    for item in line.rstrip(b"\r\n").split(b" ")[1:]:
        match = _INFO_FIELD.fullmatch(item)
        if match is None or match[1] in fields:
            return None
        fields[match[1]] = match[2]
    if any(fields.get(key) != expected for key, expected in _REQUIRED_INFO.items()):
        return None
    resident = fields.get(b"arena_mib", b"")
    if re.fullmatch(rb"[0-9]{1,8}", resident) is None:
        return None
    return {key.decode("ascii"): value.decode("ascii") for key, value in fields.items()}


def await_ready(exchange, deadline):
    exchange.ready_audit = []

    def read():
        line = exchange.read_line(4097, deadline)
        exchange.ready_audit.append((len(line), sha256(line).hexdigest()))
        exchange.audit_line(len(exchange.ready_audit), line)
        return line

    line = read()
    # The pinned build may announce its file-backed expert tier before INFO.
    if ARENA.fullmatch(line):
        return False  # unexpected automatic fallback on explicit mmap experts
    info = engine_info(line)
    if info is None or info["arena_mib"]!="0" or READY.fullmatch(read()) is None:
        return False
    exchange.confirmed_info = info
    return True


ARENA=re.compile(re.escape(b"strata generate: not enough RAM for the expert arena (")+
    rb"[ -~]{1,1024}"+re.escape(b"): this run reads the experts from the file, like --mmap-experts (slower; the answers are the same). To get the arena back, free that RAM and start again")+rb"\r?\n")


def record_once(folder,name,raw):
    import os
    path=folder/name
    with path.open("xb") as f:
        if f.write(raw)!=len(raw): raise OSError("SHORT_AUDIT")
        f.flush()
        os.fsync(f.fileno())
    if path.read_bytes()!=raw: raise ValueError("AUDIT_READBACK")

def observe_protocol(exchange,folder,resources,parser,expected_wire,approved):
    from hashlib import sha256
    def line(index,raw):
        if index not in (1, 2, 3):raise ValueError("READY_ORDER")
        if ARENA.fullmatch(raw) or READY.fullmatch(raw) or engine_info(raw) is not None:
            record_once(folder,"startup-%d.bin"%index,raw)
        else:
            # Native Engine stdout before the first request is diagnostic data.
            # Keep the bounded original locally for failure analysis.
            if raw:
                record_once(folder,"unexpected-%d.bin"%index,raw)
            record_once(folder,"unexpected-%d.json"%index,json.dumps(
                dict(length=len(raw), sha256=sha256(raw).hexdigest(),
                     prefix="INFO" if raw.startswith(b"INFO ") else
                            "READY" if raw.startswith(b"READY") else
                            "ERR" if raw.startswith(b"ERR ") else
                            "EOF" if not raw else "other")).encode())
    exchange.audit_line=line
    write=exchange.write_all
    sent=False
    def gen(command,deadline):
        nonlocal sent
        digest=sha256(command).hexdigest()
        if sent or digest!=expected_wire or approved() is not True:
            raise ValueError("GEN_COMMAND")
        info = getattr(exchange, "confirmed_info", None)
        if (info is None or not resources.gen_budget or parser.count != 1 or parser.invalid
                or parser.overlong or parser.mode != "direct" or parser.commit):
            raise ValueError("GEN_PLE_OR_BUDGET")
        record_once(folder,"gen-start.json",json.dumps(dict(sha256=digest,expert_warning=getattr(exchange,"arena_file",False),
            budget=resources.gen_budget,ple=parser.receipt(),info=info)).encode())
        resources.fresh(deadline)
        if approved() is not True:raise ValueError("GEN_APPROVAL_LOST")
        sent=True
        if write(command,deadline) is not True:return False
        record_once(folder,"gen-written.sha256",digest.encode())
        exchange.written_sha256=digest
        sent=True
        return True
    exchange.write_all=gen
    self_log=exchange.frames=[]
    original_read=exchange.read_line
    count=0
    def audited_read(size,deadline):
        nonlocal count
        raw=original_read(size,deadline)
        if raw and sent:
            count+=1
            if count>8192 or len(raw)>4097:raise ValueError("FRAME_LIMIT")
            self_log.append(raw)
        return raw
    exchange.read_line=audited_read

class PreassignedJob(wiring.job35.NativeJob):
    def check_limits(self, counts):
        actual = self.api23.JobLimits()
        if (not self.query(self.job, 9, c.byref(actual), c.sizeof(actual), None)
                or (actual.basic.flags, actual.basic.active, actual.job_mem) != (LIMIT_FLAGS, 1, self.cap)
                or self.accounting() != counts):
            raise ValueError("G1_ENGINE_JOB_READBACK")

        return actual

    def generation_headroom(self):
        if not self.resume_called or self.original != (self.process,self.thread,self.job) or not self.bound():
            raise ValueError("G1_GEN_OWNER")
        m=self.check_limits((True,1,1,0))
        if not 0 < m.peak_process <= m.peak_job <= self.cap or self.original != (self.process,self.thread,self.job):
            raise ValueError("G1_GEN_PEAK")
        return self.cap-m.peak_job

    def attach_suspended(self, verify_owner):
        # Attempt's hook verifies the existing assignment. It makes no assignment.
        if (self.original != (self.process, self.thread, self.job)
                or verify_owner(self.process, self.thread) is not True or not self.bound()):
            raise ValueError("G1_ENGINE_ORIGINAL")
        self.check_limits((True, 1, 1, 0))
        self.verify_owner = verify_owner

    def resume_verified(self):
        if self.resume_called:
            raise ValueError("G1_ENGINE_RESUME_SPENT")
        self.attach_suspended(self.verify_owner)
        self.check_deadline()
        restrict_residency(self.process)
        self.check_deadline()
        self.resume_called = True
        if self.resume(self.thread) != 1:
            raise ValueError("G1_ENGINE_RESUME_UNCONFIRMED")


def restrict_residency(handle):
    """Bound pageable working set only for this suspended Engine, not pinned or driver RAM."""
    if not handle:
        raise ValueError("ENGINE_WS_HANDLE")
    api = c.WinDLL("kernel32.dll", use_last_error=True)
    query = api.GetProcessWorkingSetSizeEx
    query.argtypes = [c.c_void_p, c.POINTER(c.c_size_t), c.POINTER(c.c_size_t), c.POINTER(c.c_ulong)]
    query.restype = c.c_int
    apply = api.SetProcessWorkingSetSizeEx
    apply.argtypes = [c.c_void_p, c.c_size_t, c.c_size_t, c.c_ulong]
    apply.restype = c.c_int
    def limits():
        lo, hi, flags = c.c_size_t(), c.c_size_t(), c.c_ulong()
        if not query(handle, c.byref(lo), c.byref(hi), c.byref(flags)):
            raise c.WinError(c.get_last_error())
        return lo.value, hi.value, flags.value
    lower, upper, flags = limits()
    cap = 10 << 30
    if flags & 4:
        if upper != cap:
            raise ValueError("ENGINE_WS_CONFLICT")
    elif lower <= 0 or lower > cap or flags & 1:
        raise ValueError("ENGINE_WS_MIN")
    elif not apply(handle, lower, cap, 4):
        raise c.WinError(c.get_last_error())
    lo, hi, active = limits()
    if lo != lower or hi != cap or active & 12 != 4:
        raise ValueError("ENGINE_WS_VERIFY")
    return hi



class EngineAcquisition:
    def __init__(self, attempt, operation, owner_raw, folder, expected_wire, approved):
        review = g1_review.ENGINES.get(operation.operation_id)
        if (type(review) is not g1_review.EngineReview or review.projection_sha256 != CANDIDATE_SHA
                or type(review.cap_bytes) is not int or not 0 < review.cap_bytes < 1 << (8 * c.sizeof(c.c_size_t))
                or type(review.resource_basis_sha256) is not str
                or not re.fullmatch("[a-f0-9]{64}", review.resource_basis_sha256)):
            raise ValueError("G1_ENGINE_CREATOR_HELD")
        raw = CANDIDATE.read_bytes()
        if sha256(raw).hexdigest() != CANDIDATE_SHA:
            raise ValueError("G1_ENGINE_PROJECTION_PIN")
        config = json.loads(raw)
        self.attempt, self.operation, self.review = attempt, operation, review
        self.folder, self.expected_wire, self.approved = Path(folder), expected_wire, approved
        self.image = Path(config["resolved_engine"])
        self.command = (str(self.image), "--serve", *config["argv_projection"])
        self.environment = dict(config["environment_candidate"], SystemRoot=r"C:\Windows")
        self.directory = Path(config["environment_candidate"]["STRATA_WORKSPACE"])
        self.record = wiring._owner_record(owner_raw)
        self.guard = wiring.bridge.transport.TimeGuard(attempt.cancelled, attempt.clock)
        self.used = self.exit_confirmed = self.stop_sent = self.unknown = False
        self.close_unknown = False
        self.cleanup_complete = None
        self.receipt = None
        self.handles = []

    def fixed_launch(self):
        # Only the verified bytes supply parameters to the OS. Reject drift before claim and creation.
        data=CANDIDATE.read_bytes()
        if sha256(data).hexdigest()!=CANDIDATE_SHA:
            raise ValueError("G1_ENGINE_PROJECTION_PIN")
        config=json.loads(data)
        image=Path(config['resolved_engine'])
        args=(str(image),'--serve',*config['argv_projection'])
        env=dict(config['environment_candidate'],SystemRoot=r'C:\Windows')
        work=Path(env['STRATA_WORKSPACE'])
        if (image.name!='strata.exe' or config['gsq_build']!='GSQ-RCO-IQ3_XXS'
                or self.command!=args or self.image!=image or self.directory!=work
                or self.environment!=env or self.review.projection_sha256!=CANDIDATE_SHA):
            raise ValueError("G1_QWEN4_ONLY")
        return str(image),list2cmdline(args),str(work),env

    def _check(self, deadline):
        attempt = self.attempt
        if (not attempt._active or not attempt.consumed or not attempt._engine_used
                or attempt._binding is not self.operation or attempt._exchange_thread != get_ident()
                or deadline > attempt._deadline
                or g1_review.ENGINES.get(self.operation.operation_id) is not self.review):
            raise ValueError("G1_ENGINE_CREATOR_SCOPE")
        self.guard.check(deadline)
        self.attempt.resources.fresh(deadline)

    def __call__(self, register, deadline):
        self._check(deadline)
        if self.used:
            raise ValueError("G1_ENGINE_CREATOR_SPENT")
        self.used = True
        self.windows = native_windows()
        self.api = wiring.integration.EvidencePipeAPI(clock=self.attempt.clock)
        self.api.live_guard = wiring.ResourceFresh(self.attempt.resources)
        wiring.owner37.track_pipe_events(self.api)
        native = PreassignedJob(wiring.r3, None, None, self.review.cap_bytes)
        self.receipt = Receipt(native)
        try:
            with ExitStack() as pins:
                launch=self.fixed_launch()
                wiring.r3.pin(pins, Path(launch[0]), ENGINE_SHA)
                wiring.r3.plain_path(Path(launch[2]))
                return self._create(register, deadline, native)
        except BaseException:
            if not self.transferred:
                self.reap()
            raise

    def _obtain_pipe(self, create):
        self.unknown = True
        try:
            handle = create()
        except NoHandle:
            self.unknown = False
            raise
        if not wiring._distinct_handles(*self.handles, handle):
            raise ValueError("G1_ENGINE_PIPE_ALIAS")
        self.handles.append(handle)
        self.unknown = False
        return handle

    def _create(self, register, deadline, native):
        parents, children = [], []
        with self.windows.owner_pipe_security(self.record["effectiveUserSid"]) as security:
            for index, name in enumerate(pipe_names(token_hex(16))[:3]):
                self._check(deadline)
                host = self._obtain_pipe(lambda: self.windows.server_end(name, index, security))
                child = self._obtain_pipe(lambda: self.windows.client_end(name, index, overlapped=False))
                self.windows.connected(self.api, host, deadline, self.guard)
                peer = wiring.w.DWORD()
                current = wiring.r3.windows_api("kernel32", "GetCurrentProcessId", wiring.w.DWORD)()
                if not current or not self.api.client_pid(host, c.byref(peer)) or peer.value != current:
                    raise ValueError("G1_ENGINE_PIPE_PEER")
                parents.append(host)
                children.append(child)

        self.unknown = True
        native.job = native.create(None, None) or None
        self.unknown = False
        if not native.job:
            raise ValueError("G1_ENGINE_JOB_CREATE")
        limits = wiring.r3.JobLimits()
        limits.basic.flags, limits.basic.active, limits.job_mem = LIMIT_FLAGS, 1, native.cap
        if not native.set_limits(native.job, 9, c.byref(limits), c.sizeof(limits)):
            raise ValueError("G1_ENGINE_JOB_SET")
        native.check_limits((True, 0, 0, 0))
        with _START_LOCK:
            self._check(deadline)
            self.attempt.resources.check(deadline, full=True)
            frozen=self.fixed_launch()
            self._check(deadline)
            self.windows.start(*frozen,
                               native.job, tuple(children), self.receipt, wiring.ResourceFresh(self.attempt.resources), deadline,
                               use_standard_handles=True)
        actual_image=Path(frozen[0])
        process, thread = native.process, native.thread
        if not wiring._distinct_handles(process, thread, native.job, *self.handles):
            self.unknown = True
            raise ValueError("G1_ENGINE_CREATED_HANDLE_ALIAS")
        native.original = (process, thread, native.job)
        native.assigned = True
        native.resume_called = False
        def check_resume():
            if self.fixed_launch()!=frozen:
                raise ValueError("G1_RESUME_CHANGED")
            self._check(deadline)
            self.attempt.resources.check(deadline, full=True)

        native.check_deadline = check_resume

        def verify(candidate, primary):
            return (candidate is process and primary is thread
                    and wiring.r3.child_image(process) == actual_image
                    and wiring.r3.owner_matches(self.record, process) is True
                    and wiring.r3.windows_api("kernel32", "GetProcessIdOfThread", wiring.w.DWORD,
                                               wiring.w.HANDLE)(thread) == self.api.pid(process) != 0)

        native.attach_suspended(verify)
        for handle in children:
            if not self._close(self.api.close, handle, self.handles.remove):
                raise ValueError("G1_ENGINE_CHILD_PIPE_CLOSE")

        from ple_mode import PleMode
        parser=PleMode()
        self.mtp_lines=[]
        self.mtp_partial=b''
        self.ple_mode='unconfirmed'
        source=self
        class Stderr(wiring.integration.ReadEnd):
            def read_line(self, size, end):
                chunk=wiring.io35.Win32PipeAPI.read_some(self.api, self.inbound, size, end)
                if chunk:
                    parser.feed(chunk)
                    parts=(source.mtp_partial+chunk).split(b'\n')
                    source.mtp_partial=parts.pop()[-4096:]
                    for line in parts:
                        if b'mtp' in line.lower() and len(source.mtp_lines)<32:
                            source.mtp_lines.append(line[:512].decode('utf8','replace').rstrip())
                elif chunk==b'':
                    source.ple_receipt=parser.receipt()
                    source.ple_mode=parser.result()
                return chunk

        exchange = wiring._retained_pipe(self.api, parents[1], parents[0])
        observe_protocol(exchange,self.folder,self.attempt.resources,parser,self.expected_wire,self.approved)
        owned = wiring.owner37.windows_owned(native, verify, exchange, Stderr(self.api, parents[2]))
        self.pending_owner = owned
        register(owned)
        self.handles.clear()
        self.attempt.resources.attach("engine", native)
        return owned

    @property
    def transferred(self):
        pending = getattr(self, "pending_owner", None)
        return pending is not None and any(item is pending for item in self.attempt.owned)

    def _close(self, close, handle, retire):
        if self.unknown:
            return False
        self.unknown = self.close_unknown = True
        result = close(handle)
        if result:
            retire(handle)
        elif result is None:
            return False
        self.unknown = self.close_unknown = False
        return result

    def reap(self):
        self.cleanup_complete = self._reap()
        return self.cleanup_complete

    def _reap(self):
        if self.close_unknown or self.transferred or self.receipt is None:
            return False
        native, state = self.receipt.native, self.receipt.state
        try:
            if state in ("returned", "unknown") and not self.exit_confirmed:
                if (not self.stop_sent and self.attempt._deadline is not None
                        and self.attempt.clock() < self.attempt._deadline):
                    self.stop_sent = True
                    native.terminate(native.job, 125)
                if (state == "unknown" or native.stopped_code() is None
                        or native.accounting() not in ((True, 1, 0, 0), (True, 1, 0, 1))):
                    return False
                self.exit_confirmed = True
            if self.unknown or self.receipt.attributes is not None or not self.windows.reap_security():
                return False
            if native.job and state in ("before", "rejected") and native.accounting() != (True, 0, 0, 0):
                return False
            if self.api.drain_event_handles() is not True:
                return False
            for handle in self.handles.copy():
                self._close(self.api.close, handle, self.handles.remove)
            for name in ("thread", "process"):
                handle = getattr(native, name)
                if handle:
                    self._close(native.close, handle, lambda _: setattr(native, name, None))
            if self.handles or native.thread is not None or native.process is not None:
                return False
            if native.job:
                self._close(native.close, native.job, lambda _: setattr(native, "job", None))
            return native.job is None
        except Exception:
            return False



