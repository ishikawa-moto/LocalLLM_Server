"""Reviewed joint resource budget and observations for one G1 operation."""
from contextlib import ExitStack
from hashlib import sha256
import json
import math
from threading import Event, Lock, Thread

import helper_wiring as wiring
import g1_review

_FIXED = {
    "nvml_identity": "c26c5933a267f05f7b14ae923f89a975755d1f869d12374bb712fa2107e24ccc",
    "hardware": "9f2860492f4ca9da2825e80ed29c32602c1729d36728dedbdbb286673a4275bd",
    "assembly": "c5288d31aeb5de0e5ef75a7aadd5b89e625f5c45f12b2bb6f2aa939a62b62d15",
    "fixed_source": "1d0303c6c83ac90031ff64c8eed96c5e8aad1e4b3a8aa29ac268be1ba8f6682a",
}
_GPU = "df2f92a8cc55919010fd1d7ead8b8c5188d5fa54b1dbe6c07d8cb8e487abb850"
_VOLUME = "6bf8dba984521e6f793b4ab4a1bf61d901203b2f31b8f8552b0d44f7a7b49c0f"
GEN_REQUIRED = (2+4)<<30
_KEYS = ("ram", "commit", "vram", "disk_free")
_bounds = wiring.integration.fixed(
    "g1_amount_bounds50", wiring.integration.INV / "50/load/commit_evidence.py",
    "c9dd48e869ea4e7b4b6b530bce0ca17e88fbe8a56a81abd77251c3b84825bdb4")


def _amount(value, minimum=0):
    try:
        return _bounds._amount(value, minimum)
    except ValueError as exc:
        raise ValueError("G1_RESOURCE_AMOUNT") from exc


def _vector(data, minimum=0):
    if type(data) is not dict or set(data) != set(_KEYS):
        raise ValueError("G1_RESOURCE_VECTOR")
    return tuple(_amount(data[key], minimum) for key in _KEYS)


def resource_terms(operation, bootstrap, raw, engine_review):
    from g1_engine import CANDIDATE_SHA, ENGINE_SHA
    profile = g1_review.BOOTSTRAPS.get((bootstrap, operation.operation_id))
    if (type(profile) is not g1_review.Review or type(engine_review) is not g1_review.EngineReview
            or g1_review.ENGINES.get(operation.operation_id) is not engine_review
            or type(raw) is not bytes or len(raw) > 16384
            or sha256(raw).hexdigest() != engine_review.resource_basis_sha256):
        raise ValueError("G1_RESOURCE_EVIDENCE_HELD")
    evidence = json.loads(raw, object_pairs_hook=wiring.bridge.unique_object)
    scope = dict(schema="localbrain-browser/1", operation=operation.operation_id, bootstrap_sha256=bootstrap,
                 projection_sha256=CANDIDATE_SHA, engine_sha256=ENGINE_SHA, gpu_record_sha256=_GPU,
                 ple_volume_record_sha256=_VOLUME, helper_job_bytes=_amount(profile.cap_bytes, 1),
                 engine_job_bytes=_amount(engine_review.cap_bytes, 1))
    terms = {"minimum_floor", "background_increment", "os_headroom", "trial_increment",
             "ssd_read_budget", "maximum_age_ms", "sample_interval_ms"}
    if (type(evidence) is not dict or set(evidence) != set(scope) | terms
            or any(type(evidence[key]) is not type(value) or evidence[key] != value for key, value in scope.items())):
        raise ValueError("G1_RESOURCE_EVIDENCE_SCOPE")
    if engine_review.projection_sha256 != CANDIDATE_SHA:
        raise ValueError("G1_RESOURCE_PROJECTION")
    # The live sample already excludes occupied memory; never credit expected releases.
    # background_increment is additional non-trial demand, not old service capacity.
    floor = _vector(evidence["minimum_floor"], 1)
    background, system = _vector(evidence["background_increment"]), _vector(evidence["os_headroom"], 1)
    reserve = tuple(_amount(max(a, b + c)) for a, b, c in zip(floor, background, system))
    ram, outside_commit, vram, disk = _vector(evidence["trial_increment"])
    demand = (ram, _amount(scope["helper_job_bytes"] + scope["engine_job_bytes"] + outside_commit), vram, disk)
    max_age, interval = (_amount(evidence[name], 1)/1000 for name in ("maximum_age_ms", "sample_interval_ms"))
    if interval >= max_age:
        raise ValueError("G1_RESOURCE_OBSERVATION_INTERVAL")
    return (reserve, demand, _amount(evidence["ssd_read_budget"], 1), max_age, interval,
            {"helper": scope["helper_job_bytes"], "engine": scope["engine_job_bytes"]})


"""Load the pinned hardware modules once. Hardware and samples remain per operation."""
def _modules():
    import sys
    if not hasattr(_modules,'pinned'):
        result={}
        for name,pin in _FIXED.items():
            path=wiring.integration.INV/'g1-r224/load'/(name+'.py')
            result[name]=wiring.integration.fixed(name,path,pin)
        _modules.pinned=result
    for key, expected in _FIXED.items():
        path=wiring.integration.INV/'g1-r224/load'/(key+'.py')
        if sys.modules.get(key) is not _modules.pinned[key] or sha256(path.read_bytes()).hexdigest()!=expected:
            raise ValueError('RESOURCE_MODULE_DRIFT')
    return _modules.pinned


def _open_fixed(stack):
    modules = _modules()
    source = stack.enter_context(modules["fixed_source"].fixed_source())
    assembly = modules["assembly"]

    def sample(process):
        source.verify()
        reading = assembly.resource_reader(source.hardware, process)
        source.verify()
        return reading

    return sample


class _ResourceStopped(ValueError):
    """Normal stop is not a resource failure or cancellation request."""


class Resources:
    def __init__(self, attempt, operation, bootstrap, raw, review):
        self.gen_budget=None
        self.reserve, self.demand, self.ssd_budget, self.max_age, self.interval, self.caps = resource_terms(
            operation, bootstrap, raw, review)
        self.attempt, self.operation = attempt, operation
        self.stack = ExitStack()
        self.sample = None
        self.lock = Lock()
        self.originals = {}
        self.last = self.baseline = self.previous_ssd = None
        self.stop = Event()
        self.failed = Event()
        self.sampler = None
        self.watcher = None
        self._lifecycle = Lock()
        self._starting = False
        self._start_spent = False
        self._release_state = "OPEN"
        self._summary = None
        self._ram_bins = []
        self._stages = {}
        self._rejected_sample = None
        self._init_summary_tail()

    def start_margin(self,deadline):
        # Only before spending. This threshold is independent of the Engine Job commit cap.
        now=self._clock(deadline)
        if self.originals or self._summary is None or self.last is None or not 0<=now-self.last<self.max_age:
            raise ValueError('G2_BASELINE_MISSING')
        available=self._summary[0][0]
        print('G2_BASELINE_MIN_BYTES',available,flush=True)
        if type(available) is not int or available < (37 << 29):
            raise ValueError('G2_START_RAM_MARGIN')
        self._clock(deadline)

    def _init_summary_tail(self):
        self._rejections = 0
        self._first_denial = None

    def _publish(self, values, start, end, ssd):
        previous=self._summary
        minima=values if previous is None else tuple(map(min,previous[0],values))
        first=start if previous is None else previous[1]
        count=1 if previous is None else previous[3]+1
        gap=0.0 if previous is None else max(previous[4],start-self.last)
        self._summary=(minima,first,end,count,gap,ssd-self.baseline)
        sec=int(start-first)
        if not self._ram_bins or self._ram_bins[-1][0]!=sec:
            self._ram_bins.append([sec,values[0]])
        else:
            self._ram_bins[-1][1]=min(self._ram_bins[-1][1],values[0])

    def measurement(self):
        # Report sampled values only after the actual observer has quiesced.
        if self._release_state != "CLOSED" or self._summary is None:
            return None
        values,start,end,count,gap,delta=self._summary
        stages = {name:dict(seconds=at-start,free=dict(zip(_KEYS,row)),volume_read_delta=volume)
                  for name,(at,row,volume) in self._stages.items()}
        return dict(unit="bytes",stages=stages,gen_budget=self.gen_budget,sampled_free_min=dict(zip(_KEYS,values)),
                    volume_read_delta=delta,accepted_intervals=count,
                    sample_span_seconds=end-start,max_start_gap_seconds=gap,
                    rejected_intervals=self._rejections,aborted=self.failed.is_set(),
                    first_denial=self.denial(),continuous_peak_known=False,
                    ram_min_by_second=self._ram_bins,rejected_sample=self._rejected_sample)

    def denial(self):
        if self._release_state != 'CLOSED' or self._first_denial is None:
            return None
        return dict(self._first_denial)

    def _reason(self,counters,ssd,full,demand):
        if self.previous_ssd is not None and ssd<self.previous_ssd:
            return dict(counter="ssd_read",reason="regression")
        if ssd-self.baseline>self.ssd_budget:
            return dict(counter="ssd_read",reason="budget",excess_bytes=ssd-self.baseline-self.ssd_budget)
        for key,value,floor,extra in zip(_KEYS,counters,self.reserve,demand):
            minimum=floor+max(1,extra if full else 0)
            if _amount(value)<minimum:
                return dict(counter=key,reason="floor" if value<=floor else "allocation",
                            full=full,shortfall_bytes=minimum-value)
        raise RuntimeError("UNCLASSIFIED_DENIAL")


    def open(self):
        self.sample = _open_fixed(self.stack)

    def abort(self):
        self.failed.set()
        self.attempt.cancelled.request()

    def _clock(self, deadline):
        now = self.attempt.clock()
        if self.stop.is_set():
            raise _ResourceStopped("G1_RESOURCE_STOPPED")
        if (self.failed.is_set() or self.attempt.cancelled() is not False
                or not math.isfinite(now) or not now < deadline):
            raise ValueError("G1_RESOURCE_CANCEL_OR_DEADLINE")
        return now

    def attach(self, role, native):
        if not self.lock.acquire(timeout=self.max_age):
            self.abort()
            raise ValueError("G1_RESOURCE_SAMPLER_BUSY")
        try:
            if (self.stop.is_set() or role not in self.caps or role in self.originals or native.cap != self.caps[role]
                    or not native.process or not native.job):
                raise ValueError("G1_RESOURCE_HANDLE")
            if any(native.process == handles[0] or native.job == handles[2] for _, handles in self.originals.values()):
                raise ValueError("G1_RESOURCE_HANDLE_ALIAS")
            self.originals[role] = (native, (native.process, native.thread, native.job))
        finally:
            self.lock.release()

    def check(self, deadline, *, full=False):
        try:
            now = self._clock(deadline)
            if not self.lock.acquire(timeout=min(self.max_age, deadline-now)):
                raise ValueError("G1_RESOURCE_SAMPLER_BUSY")
            try:
                start = self._clock(deadline)
                entries = tuple(self.originals.values())
                minima = None
                demand = self.demand
                if full and "engine" in self.originals:
                    native,original = self.originals["engine"]
                    if native.resume_called:
                        if original != (native.process,native.thread,native.job) or not native.bound():
                            raise ValueError("G1_CURRENT_OWNER")
                        current = private_bytes(native.process)
                        demand = generation_demand(self.demand,self.caps["engine"],current)

                for native, handles in entries or ((None, (None, None, None)),):
                    if native is not None and handles != (native.process, native.thread, native.job):
                        raise ValueError("G1_RESOURCE_ORIGINAL_CHANGED")
                    s = self.sample(handles[0])
                    if native is not None:
                        _amount(s.process_read_bytes)
                        _amount(s.process_write_bytes)
                        if handles != (native.process, native.thread, native.job):
                            raise ValueError("G1_RESOURCE_ORIGINAL_CHANGED")
                    counters = (s.available_ram_bytes, s.commit_headroom_bytes, s.dedicated_vram_free_bytes, s.disk_free_bytes)
                    ssd = _amount(s.ssd_read_bytes)
                    if self.baseline is None:
                        self.baseline = ssd
                    if (self.previous_ssd is not None and ssd < self.previous_ssd
                            or ssd - self.baseline > self.ssd_budget
                            or any(_amount(value) <= floor or full and value < floor + extra
                                   for value, floor, extra in zip(counters, self.reserve, demand))):
                        self._rejections += 1
                        if self._first_denial is None:
                            self._first_denial=self._reason(counters,ssd,full,demand)
                            self._rejected_sample=dict(free=dict(zip(_KEYS,counters)),volume_read_delta=ssd-self.baseline,
                                                       seconds=start-self._summary[1] if self._summary else None)
                        raise ValueError("G1_RESOURCE_FLOOR_OR_BUDGET")
                    minima=counters if minima is None else tuple(map(min,minima,counters))
                    self.previous_ssd = ssd
                if full and "engine" in self.originals:
                    engine,bound=self.originals["engine"]
                    if engine.resume_called:
                        if bound!=(engine.process,engine.thread,engine.job) or engine.cap!=self.caps["engine"]:
                            raise ValueError("G1_GEN_IDENTITY")
                        room=engine.generation_headroom()
                        self.gen_budget=dict(job_floor=room,required=GEN_REQUIRED,system_free=minima[1],current_private=current,remaining_demand=demand)
                        if room<GEN_REQUIRED:
                            self._rejections+=1
                            if self._first_denial is None:
                                self._first_denial=dict(counter="job_commit",reason="headroom",shortfall_bytes=GEN_REQUIRED-room)
                            raise ValueError("G1_JOB_HEADROOM")
                end = self._clock(deadline)
                if (not 0 <= end-start < self.max_age or self.last is not None and start < self.last
                        or entries != tuple(self.originals.values())):
                    raise ValueError("G1_RESOURCE_OBSERVATION_STALE")
                if full:
                    snapshot=(start,minima,ssd-self.baseline)
                    self._stages.setdefault("first_full",snapshot)
                    if not entries:
                        self._stages["before_create"]=snapshot
                    elif "engine" in self.originals:
                        self._stages["before_gen" if engine.resume_called else "before_resume"]=snapshot
                self._publish(minima,start,end,ssd)
                self.last = start
            finally:
                self.lock.release()
        except _ResourceStopped:
            raise
        except Exception:
            self.abort()
            raise

    def fresh(self, deadline):
        now = self._clock(deadline)
        last = self.last
        if last is None or not 0 <= now-last < self.max_age:
            self.abort()
            raise ValueError("G1_RESOURCE_MONITOR_STALE")

    def start(self, deadline, *, start_deadline):
        with self._lifecycle:
            if self._start_spent or self.stop.is_set():
                raise ValueError("G1_RESOURCE_MONITOR_SPENT")
            self._start_spent = True
            self._starting = True
        start_unknown = False

        def check_start():
            if (not math.isfinite(start_deadline) or not math.isfinite(deadline)
                    or start_deadline > deadline):
                raise ValueError("G1_RESOURCE_START_SCOPE")
            self._clock(start_deadline)
            # _clock may consult the original cancel reference. Recheck time
            # after that call and before issuing a native thread start.
            now = self.attempt.clock()
            if self.stop.is_set():
                raise _ResourceStopped("G1_RESOURCE_STOPPED")
            if not math.isfinite(now) or now >= start_deadline:
                raise TimeoutError("G1_RESOURCE_START_DEADLINE")

        def watch(action):
            try:
                while not self.stop.wait(self.interval):
                    action(deadline)
            except _ResourceStopped:
                return
            except Exception:
                self.abort()

        try:
            self.sampler = Thread(target=watch, args=(self.check,), daemon=True, name="g1-resource-sampler")
            self.watcher = Thread(target=watch, args=(self.fresh,), daemon=True, name="g1-resource-freshness")
            for worker in (self.sampler, self.watcher):
                check_start()
                start_unknown = True
                worker.start()
                start_unknown = False
            self.fresh(start_deadline)
        finally:
            if not start_unknown:
                with self._lifecycle:
                    self._starting = False
                    if self.stop.is_set():
                        raise ValueError("G1_RESOURCE_MONITOR_INTERRUPTED")

    def quiesce(self, *, deadline=None):
        with self._lifecycle:
            self.stop.set()
            if self._starting:
                return False
        for worker in (self.watcher, self.sampler):
            if worker is not None and worker.ident is not None:
                timeout = .1 if deadline is None else max(0., min(.1, deadline - self.attempt.clock()))
                worker.join(timeout)
        return not any(worker is not None and worker.is_alive() for worker in (self.watcher, self.sampler))

    def close(self, *, deadline=None):
        if not self.quiesce(deadline=deadline):
            return False
        # Wait for an already-running direct sample to leave. Later samples
        # refuse stop again under self.lock, before using the pinned source.
        wait = .1 if deadline is None else max(0., min(.1, deadline - self.attempt.clock()))
        if not self.lock.acquire(timeout=wait):
            return False
        self.lock.release()
        with self._lifecycle:
            if self._release_state != "OPEN":
                return self._release_state == "CLOSED"
            # ExitStack removes callbacks as it runs them. After an exception
            # an empty stack does not prove that the original release succeeded.
            self._release_state = "UNCONFIRMED"
        self.stack.close()
        with self._lifecycle:
            self._release_state = "CLOSED"
        return True


def generation_demand(initial,cap,current):
    if not 0<current<=cap:raise ValueError('CURRENT_COMMIT')
    # Allow the entire remaining Job exposure, plus the unchanged helper and driver budgets.
    return (initial[0], initial[1]-min(current,cap-GEN_REQUIRED), 1<<30, initial[3])

def private_bytes(process):
    import ctypes as c
    class Counters(c.Structure):
        _fields_=[('cb',c.c_uint32),('faults',c.c_uint32)]+[('v'+str(i),c.c_size_t) for i in range(9)]
    data=Counters()
    data.cb=c.sizeof(data)
    fn=c.WinDLL('kernel32',use_last_error=True).K32GetProcessMemoryInfo
    fn.argtypes=c.c_void_p,c.POINTER(Counters),c.c_uint32
    fn.restype=c.c_int
    if data.cb!=80 or not fn(process,c.byref(data),data.cb):raise ValueError('MEMORY_INFORMATION')
    return data.v8
