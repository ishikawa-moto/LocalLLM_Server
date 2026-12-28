"""Bind an authorized G1 acquisition handoff to the fixed 39/40 protocol.

There is no executable bootstrap, acquisition implementation, or configured profile.
The R3 diagnostic entry is never an admissible G1 bootstrap.
"""
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys
from threading import get_ident
import time

import helper_completion as integration

bridge = integration.bridge
io35 = integration.io35
job35 = integration.job35
owner37 = bridge.attempt37
r3 = integration.fixed("g1_owner23", bridge.ROOT / "PAIR-IO-23/pair_auth.py",
                       "9de989c3022ab66dfab64c6931a610e975a7f35659e91911acdc7077103a0789")
_OWNER_PIN = "f8793a22984929fb0022c07cd2d850212f6e86dcdb183913659f25df25a43768"


@dataclass(frozen=True, eq=False)
class OriginalHelper:
    operation: object
    bootstrap_sha256: str
    native: object
    api: object
    inbound: int
    outbound: int
    stdout: int
    stderr: int
    connect: object


class ResourceFresh:
    def __init__(self, resources):
        self.resources = resources

    def check(self, deadline):
        self.resources.fresh(deadline)


def _distinct_handles(*handles):
    return (all(type(handle) is int and handle > 0 for handle in handles)
            and len(set(handles)) == len(handles))


def _owner_record(raw):
    if type(raw) is not bytes or integration.sha256(raw).hexdigest() != _OWNER_PIN:
        raise ValueError("G1_OWNER_RECORD_PIN")
    return json.loads(raw, object_pairs_hook=bridge.unique_object)


def _retained_pipe(api, inbound, outbound):
    pipe = io35.PrivatePipe(api, inbound, outbound)
    pipe.close_write = lambda deadline: owner37.keep_owned_write_handle(pipe, deadline)

    def cancel_only():
        # The owner retains the handles and drains pending operations before closing.
        for handle in (pipe.inbound, pipe.outbound):
            if handle is not None:
                api.cancel(handle, None)

    pipe.abort_owned = cancel_only
    return pipe


PARENT_PYTHON = bridge.ROOT / "components/control/0.1.82-windows-x86_64/python/python.exe"

def _original_image_and_owner(record, process, *, parent=False):
    image = PARENT_PYTHON if parent else r3.PYTHON
    return r3.child_image(process) == image and r3.owner_matches(record, process) is True


def _fixed_runtime(*, parent=False):
    image = PARENT_PYTHON if parent else r3.PYTHON
    if (Path(sys.executable) != image or sys.version_info[:3] != (3, 12, 15)
            or not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
            or c.sizeof(c.c_void_p) != 8):
        raise ValueError("G1_HELPER_RUNTIME")


class HelperWiring:
    def __init__(self, attempt, binding, deadline, *, acquire=None, bootstrap_sha256=None,
                 owner_raw=None, parent_process=None):
        from g1_review import BOOTSTRAPS, Review
        from g1_limits import Deadlines

        profile = (BOOTSTRAPS.get((bootstrap_sha256, binding.operation_id))
                   if type(bootstrap_sha256) is str and type(binding) is bridge.ParentOperation else None)
        cap = profile.cap_bytes if type(profile) is Review else None
        if (type(cap) is not int or not 0 < cap < 1 << (8 * c.sizeof(c.c_size_t))
                or re.fullmatch("[0-9a-f]{64}", bootstrap_sha256) is None
                or bootstrap_sha256 == r3.CHILD_PIN or not callable(acquire)):
            raise ValueError("G1_HELPER_SOURCE_HELD")
        if (type(attempt) is not owner37.Attempt or type(binding) is not bridge.ParentOperation
                or not _distinct_handles(parent_process)):
            raise ValueError("G1_HELPER_OPERATION")
        _fixed_runtime(parent=True)
        self.phases = profile.deadlines
        if type(self.phases) is not Deadlines or self.phases.operation != binding.operation_id or self.phases.overall != deadline:
            raise ValueError("G1_PHASE_DEADLINES_UNPROVEN")
        self.attempt, self.binding, self.deadline = attempt, binding, deadline
        self.guard = bridge.transport.TimeGuard(attempt.cancelled, attempt.clock)
        self.guard.check(deadline)
        self.acquire, self.bootstrap_sha256, self.cap = acquire, bootstrap_sha256, cap
        self.parent_process, self.record = parent_process, _owner_record(owner_raw)
        self._prepared = None
        self._prepare_used = self._resumed = self._channel_used = False
        self._original = self._pipe = None

    def _active(self):
        self.guard.check(self.deadline)
        if (self.attempt._binding is not self.binding or self.attempt.consumed is not True
                or self.attempt._deadline != self.deadline or not self.attempt._active
                or self.attempt._exchange_thread != get_ident()):
            raise ValueError("G1_HELPER_NOT_ADMITTED")

    def prepare_helper(self, register):
        self._active()
        if self._prepare_used:
            raise ValueError("G1_HELPER_ALREADY_PREPARED")
        self._prepare_used = True

        def adopt(original, transferred):
            self._active()
            if (self._prepared is not None or type(original) is not OriginalHelper
                    or original.operation is not self.binding or original.bootstrap_sha256 != self.bootstrap_sha256
                    or type(original.api) is not integration.EvidencePipeAPI
                    or type(original.native) is not job35.NativeJob or original.native.api23 is not r3
                    or not callable(original.connect) or not callable(transferred)):
                raise ValueError("G1_HELPER_ORIGINAL_HANDOFF")
            api, native = original.api, original.native
            process, thread, job = native.process, native.thread, native.job
            if not _distinct_handles(process, thread, job, self.parent_process, original.inbound,
                                     original.outbound, original.stdout, original.stderr):
                raise ValueError("G1_HELPER_HANDLE_ALIAS")
            owner37.track_pipe_events(api)
            pipe = _retained_pipe(api, original.inbound, original.outbound)
            self._original, self._pipe = original, pipe

            def identity(candidate, primary):
                return (candidate is process and primary is thread and native.job is job
                        and _original_image_and_owner(self.record, self.parent_process, parent=True)
                        and _original_image_and_owner(self.record, process)
                        and r3.windows_api("kernel32", "GetProcessIdOfThread", w.DWORD, w.HANDLE)(thread)
                        == api.pid(process) != 0
                        and r3.windows_api("kernel32", "GetCurrentProcessId", w.DWORD)()
                        == api.pid(self.parent_process) != 0)

            def register_owned(owned):
                self.acquire.pending_owner = owned
                register(owned)
                transferred()

            self._prepared = integration.own_win32_helper(register_owned, native, pipe, original.stdout, original.stderr,
                                                          api, identity, self._resume)
            self._check_original(self._prepared.owned, before_resume=True)
            self.attempt.resources.attach("helper", native)
            return self._prepared

        # The provider owns any unpublished partial acquisition. Once adopt registers,
        # only the Attempt owns cleanup, even if subsequent validation raises.
        provided = self.acquire(adopt)
        if self._prepared is None or provided is not self._prepared:
            raise ValueError("G1_HELPER_HANDOFF_RESULT")
        return provided

    def _check_original(self, owned, *, before_resume=False):
        self._active()
        helper, original = self._prepared, self._original
        if (helper is None or helper.owned is not owned or owned.native is not original.native
                or owned.exchange is not self._pipe or self._pipe.api is not original.api
                or helper.stdout.api is not original.api or helper.stderr.api is not original.api
                or (self._pipe.inbound, self._pipe.outbound, helper.stdout.inbound, helper.stderr.inbound)
                != (original.inbound, original.outbound, original.stdout, original.stderr)):
            raise ValueError("G1_HELPER_ORIGINAL_CHANGED")
        native = owned.native
        if (not owned.verify_suspended(native.process, native.thread)
                or type(native.cap) is not int or native.cap != self.cap):
            raise ValueError("G1_HELPER_OWNER_OR_CAP")
        present, limits = w.BOOL(), r3.JobLimits()
        if (not native.member(native.process, native.job, c.byref(present)) or not present.value
                or native.accounting() != (True, 1, 1, 0)
                or not native.query(native.job, 9, c.byref(limits), c.sizeof(limits), None)
                or (limits.basic.flags, limits.basic.active, limits.job_mem) != (0x2208, 1, self.cap)):
            raise ValueError("G1_HELPER_ORIGINAL_JOB")
        if before_resume:
            native.assigned = native.verified = True
        self.guard.check(self.deadline)

    def _resume(self, owned, deadline):
        if self._resumed or deadline != self.deadline:
            raise ValueError("G1_HELPER_RESUME_SCOPE")
        self._check_original(owned, before_resume=True)
        self.guard.check(self.phases.first)
        self.attempt.resources.check(self.phases.first, full=True)
        self.acquire.observer.before_resume(owned)
        self.attempt.resources.start(self.deadline, start_deadline=self.phases.first)
        self.attempt.resources.fresh(self.phases.first)
        self._resumed = True
        owned.native.resume_verified()

    def make_parent_channel(self, owned, operation, deadline):
        if (not self._resumed or self._channel_used or deadline != self.deadline
                or operation != self.binding.operation_id):
            raise ValueError("G1_HELPER_CHANNEL_SCOPE")
        self._check_original(owned)
        from preparation import Preparation
        self._channel_used = True
        helper, original = self._prepared, self._original
        pipe, process = owned.exchange, owned.native.process
        original.connect(self.phases.first)
        self.guard.check(self.phases.first)

        def endpoints_current():
            return (owned.exchange is self._pipe and pipe.api is original.api
                    and helper.stdout.api is original.api and helper.stderr.api is original.api
                    and pipe.inbound == original.inbound and pipe.outbound in (original.outbound, None)
                    and (helper.stdout.inbound, helper.stderr.inbound) == (original.stdout, original.stderr))

        def check_peer(peer, exchange):
            return (peer is process and exchange is pipe and endpoints_current()
                    and owned.native.process is process and owned.native.bound() is True
                    and owned.verify_suspended(owned.native.process, owned.native.thread) is True
                    and pipe.peer_is(process, local_is_server=True))

        # A publisher must open its genuine client ends after resume. Origin cannot
        # be inferred from the handle list or from a filename supplied by the child.
        while True:
            now, = self.guard.check(self.phases.first)
            if not endpoints_current() or pipe.outbound is None:
                raise ValueError("G1_HELPER_ORIGINAL_PIPE_CHANGED")
            if (pipe.peer_is(process, local_is_server=True)
                    and all(end.api.peer(end.inbound, process, local_is_server=True)
                            for end in (helper.stdout, helper.stderr))):
                break
            time.sleep(min(0.005, self.phases.first - now))
        channel = bridge.PipeTurn(pipe, operation, process, check_peer, self.attempt.cancelled, self.attempt.clock)
        def observe():
            self._check_original(owned)
            channel.check(self.phases.first)
            return self.acquire.observer.before_go(owned)
        Preparation(operation, pipe, channel).parent(self.phases.first, observe)
        channel.check(self.phases.first)
        channel.check(deadline)
        return channel


def bind_child(operation, api, inbound, outbound, stdout, parent_process, owner_raw, *,
               phases, life, clock):
    """Adapt the original child ends to G1-GO and the fixed R3 TLS functions via 39."""
    if (type(api) is not integration.EvidencePipeAPI
            or not _distinct_handles(inbound, outbound, stdout, parent_process)):
        raise ValueError("G1_CHILD_PIPE_SCOPE")
    record = _owner_record(owner_raw)
    pipe = _retained_pipe(api, inbound, outbound)

    def check_peer(parent, exchange):
        return (parent is parent_process and exchange is pipe and pipe.inbound == inbound
                and pipe.outbound in (outbound, None)
                and _original_image_and_owner(record, parent, parent=True)
                and pipe.peer_is(parent, local_is_server=False))

    if phases.operation != operation:
        raise ValueError("G1_CHILD_PHASE_SCOPE")
    channel = bridge.PipeTurn(pipe, operation, parent_process, check_peer, life.cancelled, clock)
    channel.check(phases.first)
    if api.peer(stdout, parent_process, local_is_server=False) is not True:
        raise ValueError("G1_CHILD_COMPLETION_ORIGIN")
    return bridge.ChildBridge(channel, phases, life), integration.ChildEvidenceWriter(api, stdout, parent_process)
