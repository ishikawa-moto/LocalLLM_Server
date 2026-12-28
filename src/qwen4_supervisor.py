"""Browser engine execution using an independently reviewed per-request Attempt.
Only the deployment owner supplies acquire(). No diagnostic grants are imported.
"""
from hashlib import sha256
from math import isfinite
from threading import Lock, get_ident
from types import SimpleNamespace
from qwen4_frames import require
from qwen4_issuer import RefusedBeforeClaim, ReleasedLowMemory
import startup_gate


class NotAdmitted(Exception):
    """This request has no engine and the preparation lease was released."""


class StartMemoryLow(NotAdmitted):
    pass


class Supervisor:
    def __init__(self, issuer):
        self.issuer = issuer
        self.lock = Lock()
        self.holding = None

    def ready(self):
        return self.holding is None and self.issuer.ready() is True

    def run_once(self, rid, wire, cancel):
        digest = sha256(wire).hexdigest()
        require(self.lock.acquire(False), 'busy')
        try:
            require(not cancel.is_set() and self.ready(), 'closed')
            try:
                lease = self.issuer.acquire(rid, digest, cancel)
            except ReleasedLowMemory as error:
                raise StartMemoryLow(*error.args) from error
            except RefusedBeforeClaim as error:
                raise NotAdmitted() from error
            self.holding = lease
            denied = object()
            failure = None
            try:
                self._stage="prepare"
                result = self._run(lease,rid,wire,digest,cancel,denied)
            except BaseException as fault:
                failure = fault
                raise
            finally:
                # Keep the original lease on any unconfirmed OS or monitor exit.
                try:
                    released = lease.release_if_confirmed() is True
                except BaseException as release_error:
                    _observe_failure(lease,failure,False,release_error,stage=self._stage)
                    raise
                if failure is not None or not released:
                    _observe_failure(lease,failure,released,stage=self._stage)
                if released:
                    self.holding = None
                else:
                    raise RuntimeError('retained')
            if isinstance(result,StartMemoryLow):
                raise result
            if result is StartMemoryLow:
                raise StartMemoryLow()
            if result is denied:
                raise NotAdmitted()
            # The native cancellation handle belongs to the now closed lease.
            now = lease.attempt.clock()
            try:
                require(isfinite(now) and now < lease.phases.overall and not cancel.is_set(),'deadline')
            except BaseException as fault:
                _observe_failure(lease,fault,True,stage="final_deadline")
                raise
            return result
        finally:
            self.lock.release()

    def _run(self, lease, rid, wire, digest, cancel,denied):
        a, op, creator, phases = lease.attempt, lease.operation, lease.creator, lease.phases
        m = a.resources
        require(lease.request_id==rid and lease.wire==digest and lease.cancel is cancel,'request')
        require(creator.attempt is a and creator.operation is op and m.attempt is a and m.operation is op,'ownership')
        require(m.caps['engine']==20<<30 and m.ssd_budget==32<<30,'budget')
        require(phases.first<=phases.parent<=phases.close<=phases.overall,'phases')
        with a._lock:
            require(not a._used and not a.owned and not a.consumed,'replay')
            a._used=True
        # Keep the native OwnerCancellation intact. Resource failure signals its
        # Windows event through .request(), including after the browser disconnects.
        require(a.cancelled.external is cancel and callable(a.cancelled.request),'cancel_owner')
        a._check(phases.first)
        require(a.g0_verified(op) is True,'g0')
        decision = a.approval_verified(op)
        if decision is False:
            require(not a.owned and not a.consumed and not a._engine_used,'ownership')
            return denied
        require(decision is True,'permission')
        try:
            m.check(phases.first,full=True)
        except ValueError as error:
            if (type(error) is not ValueError or error.args!=('G1_RESOURCE_FLOOR_OR_BUDGET',)
                    or a.owned or a.consumed or a._engine_used or creator.used or m.originals):
                raise
            if m.close(deadline=phases.overall) is not True:
                raise
            denial=m.denial() or {}
            if denial.get('full') is not True or denial.get('reason') not in ('allocation','floor') or denial.get('counter') not in ('ram','commit','vram','disk_free'):
                raise
            self.issuer.withdraw_before_claim(lease,rid,digest)
            return StartMemoryLow('start_resource_'+denial['counter'])
        try:
            m.start_margin(phases.first)
        except ValueError as error:
            if type(error) is not ValueError or error.args != ('G2_START_RAM_MARGIN',):
                raise
            require(not a.owned and not a.consumed and not a._engine_used,'ownership')
            self.issuer.withdraw_before_claim(lease,rid,digest)
            return StartMemoryLow
        a._check(phases.first)
        try:
            self._stage="claim"
            require(not cancel.is_set() and self.issuer.claim(lease,rid,digest,cancel) is True,'request_claim')
        except RefusedBeforeClaim:
            require(not a.owned and not a.consumed and not a._engine_used,'ownership')
            return denied
        a._check(phases.first)
        self._stage="consume"
        require(startup_gate.opened() and not cancel.is_set() and a.claim_unused(op) is True,'claim')
        a.consumed=True
        a._binding,a._deadline,a._create_engine=op,phases.overall,creator
        observed=[]
        a._exchange_thread=get_ident()
        try:
            a._active=True
            self._stage="monitor"
            m.start(phases.overall,start_deadline=phases.first)
            require(startup_gate.opened(),'activation_closed')
            self._stage="exchange"
            receipt=a.run_owned(op,wire,lambda line:None,observed.append,phases.parent)
            self._stage="exit"
            require(len(observed)==1 and observed[0] is receipt and receipt.confirms(op) is True,'exit')
            a._check(phases.close)
        finally:
            a._active=False
            a._exchange_thread=None
            try:
                a.cleanup_complete=a.reap()
            except BaseException:
                self._stage="reap"
                raise
        self._stage="cleanup"
        require(a.cleanup_complete is True and len(a.owned)==1 and a.owned[0].released is True,'reap')
        item=a.owned[0]
        self._stage="direct"
        require(creator.transferred and creator.ple_mode=='direct' and creator.ple_receipt['commit']==[] and creator.ple_receipt['count']==1 and creator.ple_receipt['invalid'] is False and creator.ple_receipt['overlong'] is False,'direct')
        self._stage="metrics"
        require(m.close(deadline=phases.overall) is True and not m.failed.is_set(),'monitor')
        metrics=m.measurement()
        require(not metrics['aborted'] and not metrics['rejected_intervals'] and
                metrics['accepted_intervals']>0 and 0<=metrics['volume_read_delta']<=m.ssd_budget and
                0<=metrics['max_start_gap_seconds']<0.25,'metrics')
        self._stage="frames"
        frames=tuple(item.exchange.frames)
        require(item.exchange.written_sha256==digest,'wire')
        self._stage="write_receipt"
        self.issuer.confirm_write(lease,wire)
        a._check(phases.overall)
        self._stage="return"
        from g1_engine import ENGINE_SHA as m_engine_sha
        return SimpleNamespace(request_id=rid,wire=digest,cleanup=True,closed=True,
            operation=op.operation_id,metrics=metrics,ple_receipt=creator.ple_receipt,
            projection_sha256=creator.review.projection_sha256,engine_sha256=m_engine_sha,
            stdout_eof=receipt.stdout_eof,stderr_eof=receipt.stderr_eof,
            frames=frames,frames_sha256=sha256(b''.join(frames)).hexdigest(),
            owned=[dict(exit=item.exit_code,job=item.job_snapshot,released=item.released,stop=item.stop_requested)])


def _observe_failure(lease, reason, released, release_error=None,*,stage):
    """Only after the in-memory release decision. Never grant a retry."""
    import os,json
    try:
        try:
            m=lease.attempt.resources.measurement() or {}
        except Exception:
            m={}
        fields=("stages","rejected_sample","sampled_free_min","volume_read_delta","accepted_intervals","rejected_intervals",
                "max_start_gap_seconds","aborted","first_denial","sample_span_seconds")
        metrics={k:m[k] for k in fields if k in m}
        items=[]
        for item in lease.attempt.owned:
            j=getattr(item,"job_snapshot",None)
            items.append(dict(exit=getattr(item,"exit_code",None),job=j,
                stop=getattr(item,"stop_requested",None),released=getattr(item,"released",None)))
        receipt=getattr(lease.attempt,"exit_receipt",None)
        def eof(name):
            value=getattr(receipt,name,None)
            return value if type(value) is bool else None
        record=dict(schema=3,stage=stage,stdout_eof=eof("stdout_eof"),stderr_eof=eof("stderr_eof"),
                    cleanup=getattr(lease.attempt,"cleanup_complete",None),wire=lease.wire,release_confirmed=released,
                    release_error=type(release_error).__name__ if release_error is not None else None,
                    observed_metrics=bool(m),
                    error=type(reason).__name__ if reason else "retained",metrics=metrics,owned=items)
        raw=json.dumps(record,allow_nan=False,sort_keys=True).encode()
        if len(raw)>8192:return
        path=lease.creator.folder/"supervisor-failure.json"
        with path.open("xb") as f:
            if f.write(raw)==len(raw):
                f.flush()
                os.fsync(f.fileno())
    except Exception:
        # Independent observation must not mask or reclassify the primary failure.
        return
