"""Prepare the Windows Job, resource monitor and engine acquisition for one Gateway request."""
import ctypes
import hashlib
import json
import os
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from types import MappingProxyType

import startup_gate
from qwen4_issuer import ReleasedLowMemory
from qwen4_frames import require

PACKAGE = 'deployment/engine-owner'


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def pinned(release, paths, name):
    require(name in paths, 'native_dependency_missing')
    path = startup_gate.safe(release / name)
    raw = path.read_bytes()
    require(digest(raw) == paths[name], 'native_dependency_drift')
    return path, raw


def open_acquisition(spec, release, data):
    release, data = Path(release), Path(data)
    raw_manifest = startup_gate.safe(release / 'release-manifest.json').read_bytes()
    require(digest(raw_manifest) == spec['manifest_sha256'], 'native_manifest')
    paths = {r['path']: r['sha256'] for r in json.loads(raw_manifest)['files']}
    profile_path, raw = pinned(release, paths, PACKAGE + '/profile.json')
    profile = json.loads(raw)
    require(set(profile) == {'schema', 'bootstrap', 'projection', 'engine', 'helper_cap',
                             'engine_cap', 'resource', 'deadlines_seconds'}
            and profile['schema'] == 'localbrain.qwen4-acquisition/1'
            and profile['engine_cap'] == 20 << 30 and profile['helper_cap'] == 512 << 20, 'native_profile')
    # A separately reviewed acquisition package exposes the already pinned Job,
    # pipe, module observation and resource implementations as one module.
    path, source = pinned(release, paths, PACKAGE + '/windows_stack.py')
    namespace = {'__name__': 'localbrain_reviewed_windows_stack', '__file__': str(path)}
    exec(compile(source, str(path), 'exec', dont_inherit=True), namespace)
    root = startup_gate.safe(data / 'runtime/qwen4-native')
    kit = namespace['open_stack'](profile_path.parent, profile, paths, root)
    require(kit.binding() == {k: profile[k] for k in ('bootstrap', 'projection', 'engine')}, 'native_stack_binding')
    require(not hasattr(kit.review, '_ID') and not kit.review.BOOTSTRAPS and
            not kit.review.ENGINES and not kit.review._RELEASES, 'trial_stack_refused')

    def prepare(permit, cancel, is_approved):
        lease = Acquisition(kit, profile_path, raw, profile, root, permit, cancel, is_approved)
        # The WindowsRuntime reservation survives a failed or interrupted prepare.
        try:
            lease.prepare()
        except BaseException as error:
            released = lease.release_if_confirmed() is True
            # No raw exception text, command lines, paths, prompts or credentials.
            reason = 'start_ram_margin' if lease.low_memory else 'preparation_failed'
            if (released and lease.stage=='resources' and type(error) is ValueError
                    and error.args==('G1_RESOURCE_FLOOR_OR_BUDGET',)
                    and not lease.creator.used and not lease.attempt.owned and not lease.attempt.consumed
                    and not lease.attempt._engine_used and not lease.resources.originals):
                denial=lease.resources.denial() or {}
                if denial.get('full') is True and denial.get('reason') in ('allocation','floor') and denial.get('counter') in ('ram','commit','vram','disk_free'):
                    reason='start_resource_'+denial['counter']
            with (root/('prepare-'+permit.operation+'.json')).open('x',encoding='ascii') as log:
                json.dump(dict(stage=lease.stage, reason=reason, released=released,
                               error=type(error).__name__),log)
                log.flush()
                os.fsync(log.fileno())
            if reason.startswith('start_resource_'):
                raise ReleasedLowMemory(reason) from error
            if released and lease.low_memory and not lease.attempt.owned and not lease.attempt.consumed:
                raise ReleasedLowMemory('start_ram_margin') from error
            raise
        return lease
    prepare.warm = kit.warm
    return prepare


class Acquisition:
    def __init__(self, kit, profile_path, raw, profile, root, permit, cancel, is_approved):
        self.kit, self.profile_path, self.profile_raw = kit, profile_path, raw
        self.profile, self.root, self.approved = profile, root, is_approved
        self.request_id, self.wire, self.release_sha = permit.request_id, permit.wire, permit.release_sha
        self.cancel, self.permit = cancel, permit
        self.operation = kit.wiring.bridge.ParentOperation(permit.operation)
        self.stack = ExitStack()
        self.attempt = self.creator = self.resources = None
        self.review_bound = False
        self.closed = False
        self.low_memory = False
        self.stage = 'inputs'

    def prepare(self):
        kit, p, op = self.kit, self.profile, self.operation
        require(self.approved() and startup_gate.opened(), 'native_admission')
        require(startup_gate.safe(self.profile_path).read_bytes() == self.profile_raw, 'native_profile_drift')
        kit.wiring._fixed_runtime(parent=True)
        kit.retain_inputs(self.stack)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        handle = ctypes.c_void_p
        u32 = ctypes.c_uint32

        def bind(name, restype, *args):
            fn = getattr(kernel, name)
            fn.restype, fn.argtypes = restype, args
            return fn

        close = bind('CloseHandle', ctypes.c_int, handle)

        def retain(value):
            require(value, 'native_handle')
            self.stack.callback(lambda: require(close(value), 'handle_close'))
            return value

        parent = retain(bind('OpenProcess', handle, u32, ctypes.c_int, u32)(0x101410, 0, os.getpid()))
        event = retain(bind('CreateEventW', handle, handle, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p)(None, 1, 0, None))
        wait = bind('WaitForSingleObject', u32, handle, u32)
        cancellation = kit.cancellation(event, lambda h, ms: 0 if self.cancel.is_set() else wait(h, ms),
                                         bind('SetEvent', ctypes.c_int, handle))
        cancellation.external = self.cancel

        offsets = p['deadlines_seconds']
        require(type(offsets) is list and len(offsets) == 5 and
                all(type(t) is int and 0 < t <= 1800 for t in offsets) and offsets == sorted(offsets), 'native_deadlines')
        require(time.time() + offsets[-1] < self.permit.expires, 'permit_runtime_window')
        begin = time.monotonic()
        self.phases = kit.deadlines(op.operation_id, digest(self.profile_raw), *(begin + t for t in offsets))
        resource = {**p['resource'], 'operation': op.operation_id}
        basis = json.dumps(resource, separators=(',', ':'), sort_keys=True).encode()
        review = kit.review
        require(not review.BOOTSTRAPS and not review.ENGINES and not review._RELEASES, 'native_review_busy')
        helper = review.Review(p['helper_cap'], self.phases)
        engine = review.EngineReview(p['engine_cap'], p['projection'], digest(basis))
        review.BOOTSTRAPS = MappingProxyType({(p['bootstrap'], op.operation_id): helper})
        review.ENGINES = MappingProxyType({op.operation_id: engine})
        review._RELEASES = MappingProxyType({op.operation_id: (
            p['bootstrap'], self.phases.basis_sha256, p['projection'], digest(basis), p['helper_cap'], p['engine_cap']
        )})
        self.review_bound = True

        def approved(operation):
            return operation is op and not cancellation() and self.approved() and startup_gate.opened()

        def claim(operation):
            require(approved(operation), 'native_approval_lost')
            self.observer.parent_check()
            self.attempt._check(self.phases.first)
            return kit.claim_once(self.folder, self.permit) is True

        self.folder = self.root / op.operation_id
        self.folder.mkdir(exist_ok=False)
        self.stage = 'owner'
        record = kit.owner_record(self.stack)
        attempt = self.attempt = kit.wiring.owner37.Attempt(
            g0_verified=lambda operation: operation is op and kit.verify_inputs() is True,
            approval_verified=approved, claim_unused=claim, cancelled=cancellation,
            receipt_type=kit.wiring.bridge.load_parent_adapter().ExitReceipt, await_ready=kit.await_ready,
            cleanup_seconds=25.,
        )
        bound, _ = kit.parent_wiring(attempt, op, self.phases.overall, bootstrap_sha256=p['bootstrap'],
                                     parent_process=parent, owner_raw=record)
        self.creator = kit.engine_acquisition(attempt, op, record, self.folder, self.wire, lambda: approved(op))
        self.stage = 'projection'
        self.creator.fixed_launch()
        review.require_release(op.operation_id, p['bootstrap'], helper, engine)
        self.observer = kit.observation(bound)
        self.stack.callback(self.observer.release)
        self.stage = 'image'
        self.observer.before_claim()
        self.stage = 'resources'
        resources = self.resources = attempt.resources = kit.resources(attempt, op, p['bootstrap'], basis, engine)
        require(resources.ssd_budget == 32 << 30 and resources.caps['engine'] == 20 << 30, 'native_budget')
        resources.open()
        resources.check(self.phases.first, full=True)
        self.stage = 'margin'
        try:
            resources.start_margin(self.phases.first)
        except ValueError as error:
            self.low_memory = type(error) is ValueError and error.args == ('G2_START_RAM_MARGIN',)
            raise

    def release_if_confirmed(self):
        if self.closed:
            return False
        if self.resources is not None and self.resources.close(deadline=self.phases.overall) is not True:
            return False
        a, c = self.attempt, self.creator
        if c is not None and not ((not c.used and not a.owned) or
                (c.transferred and a.cleanup_complete and a.owned and all(o.released for o in a.owned)) or
                (not c.transferred and c.cleanup_complete is True and not a.owned)):
            return False
        self.stack.close()
        if self.review_bound:
            review = self.kit.review
            review.BOOTSTRAPS = review.ENGINES = review._RELEASES = MappingProxyType({})
            self.review_bound = False
        self.closed = True
        return True
