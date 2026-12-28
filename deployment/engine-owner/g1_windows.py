"""Win32 transport for the G1 child. Importing this file acquires no OS objects."""
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import math
import os
import re
import sys

import helper_completion as integration

ABI = integration.fixed("g1_startup_abi", integration.INV / "51/load/job_process.py",
                        "057365892ff0fa38dd40bb67eeab655e1ebdd658f2974a164aad4c457b5eb441")
_INVALID = c.c_void_p(-1).value
_OVERLAPPED = 0x40000000
_ACCESS = (2, 1, 1, 1)  # host-to-child, child-to-host, completion, stderr
_CREATE_FLAGS = (ABI.CREATE_FLAGS & ~0x08000000) | 0x00000008


def pipe_names(instance):
    if type(instance) is not str or not re.fullmatch("[a-f0-9]{32}", instance):
        raise ValueError("G1_PIPE_LOCATOR")
    base = "\\\\.\\pipe\\LocalBrain.G1." + instance
    return tuple(base + suffix for suffix in (".input", ".result", ".completion", ".stderr"))


class SecurityAttributes(c.Structure):
    _fields_ = [("size", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]


class NoHandle(ValueError):
    """A native call returned its documented failure sentinel."""


class Windows:
    def __init__(self, kernel, advapi):
        if (c.sizeof(c.c_void_p), c.sizeof(c.c_wchar), c.sizeof(ABI.StartupInfoEx),
                c.sizeof(ABI.ProcessInfo), c.sizeof(SecurityAttributes)) != (8, 2, 112, 24, 24):
            raise ValueError("G1_WIN32_ABI")

        def bind(dll, name, result, *args):
            function = getattr(dll, name)
            function.restype, function.argtypes = result, args
            return function

        p, d, b, h = c.c_void_p, w.DWORD, w.BOOL, w.HANDLE
        self.sddl = bind(advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", b, w.LPCWSTR, d,
                         c.POINTER(p), c.POINTER(d))
        self.free = bind(kernel, "LocalFree", p, p)
        self.server = bind(kernel, "CreateNamedPipeW", h, w.LPCWSTR, d, d, d, d, d, d, c.POINTER(SecurityAttributes))
        self.client = bind(kernel, "CreateFileW", h, w.LPCWSTR, d, d, p, d, d, h)
        self.connect_api = bind(kernel, "ConnectNamedPipe", b, h, c.POINTER(integration.io35.Overlapped))
        self.get_current = bind(kernel, "GetCurrentProcess", h)
        self.duplicate = bind(kernel, "DuplicateHandle", b, h, h, h, c.POINTER(h), d, b, d)
        self.open_thread = bind(kernel, "OpenThread", h, d, b, d)
        self.set_event = bind(kernel, "SetEvent", b, h)
        self.init_attrs = bind(kernel, "InitializeProcThreadAttributeList", b, p, d, d, c.POINTER(c.c_size_t))
        self.update_attrs = bind(kernel, "UpdateProcThreadAttribute", b, p, d, c.c_size_t, p, c.c_size_t, p,
                                 c.POINTER(c.c_size_t))
        self.delete_attrs = bind(kernel, "DeleteProcThreadAttributeList", None, p)
        self.create = bind(kernel, "CreateProcessW", b, w.LPCWSTR, w.LPWSTR, p, p, b, d, p, w.LPCWSTR,
                           c.POINTER(ABI.StartupInfo), c.POINTER(ABI.ProcessInfo))
        self.security_pending = []
        self.security_acquire_unknown = False
        self.security_release_unknown = False

    @contextmanager
    def owner_pipe_security(self, sid):
        if type(sid) is not str or not re.fullmatch(r"S-1-(?:[0-9]{1,10}-){1,15}[0-9]{1,10}", sid):
            raise ValueError("G1_PIPE_OWNER_SID")
        descriptor = c.c_void_p()
        self.security_acquire_unknown = True
        if not self.sddl(f"D:P(A;;GA;;;{sid})", 1, c.byref(descriptor), None) or not descriptor.value:
            self.security_acquire_unknown = False
            raise ValueError("G1_PIPE_SECURITY")
        self.security_pending.append(descriptor)
        self.security_acquire_unknown = False
        try:
            yield SecurityAttributes(c.sizeof(SecurityAttributes), descriptor.value, False)
        finally:
            if not self._free_security(descriptor):
                raise ValueError("G1_PIPE_SECURITY_RELEASE")

    def _free_security(self, descriptor):
        if self.security_release_unknown:
            return False
        self.security_release_unknown = True
        remaining = self.free(descriptor)
        if remaining:
            # A definite native failure leaves the descriptor owned.
            self.security_release_unknown = False
            return False
        # Keep the latch through retirement; an interrupted bookkeeping
        # step must not let a later reap pass the stale pointer to LocalFree.
        self.security_pending.remove(descriptor)
        self.security_release_unknown = False
        return True

    def reap_security(self):
        if self.security_acquire_unknown or self.security_release_unknown:
            return False
        for descriptor in self.security_pending.copy():
            self._free_security(descriptor)
        return not self.security_pending

    def server_end(self, name, index, security):
        handle = self.server(name, _ACCESS[index] | _OVERLAPPED | 0x00080000, 0x8, 1, 4096, 4096, 0,
                             c.byref(security))
        if not handle or handle == _INVALID:
            raise NoHandle("G1_SERVER_PIPE")
        return handle

    def client_end(self, name, index, *, overlapped=True):
        desired = 0x80000000 if index == 0 else 0x40000000
        # Identification-only QoS. None means the client handle is noninheritable.
        handle = self.client(name, desired, 0, None, 3, (_OVERLAPPED if overlapped else 0) | 0x00110000, None)
        if not handle or handle == _INVALID:
            raise NoHandle("G1_CLIENT_PIPE")
        return handle

    def wait_reference(self, original, access):
        current, result = self.get_current(), w.HANDLE()
        if not self.duplicate(current, original, current, c.byref(result), access, False, 0) or not result.value:
            raise NoHandle("G1_WAIT_REFERENCE")
        return result.value

    def relay_reference(self, native_tid):
        handle = self.open_thread(0x00100800, False, native_tid)
        if not handle:
            raise NoHandle("G1_CANCEL_RELAY_REFERENCE")
        return handle

    def connected(self, api, handle, deadline, guard):
        guard.check(deadline)
        op = integration.io35.Overlapped()
        size = w.DWORD()
        pending = True
        record = api.begin_io(op, size)
        event = record[0]
        try:
            if self.connect_api(handle, c.byref(op)):
                pending = False
            else:
                error = c.get_last_error()
                pending = error in (996, 997)
                if error != 535:
                    if error != 997:
                        raise ValueError("G1_PIPE_CONNECT")
                    wait_ms = min(0xfffffffe, max(0, math.floor((deadline - api.clock()) * 1000)))
                    if api.wait(event, wait_ms) != 0:
                        api.cancel(handle, c.byref(op))
                        raise TimeoutError("G1_PIPE_CONNECT_DEADLINE")
                    ok = api.result(handle, c.byref(op), c.byref(size), False)
                    pending = not ok and c.get_last_error() in (996, 997)
                    if not ok:
                        raise ValueError("G1_PIPE_CONNECT_RESULT")
            guard.check(deadline)
        finally:
            api.finish_io(record, not pending)

    def start(self, executable, command, directory, environment, job, refs, receipt, guard, deadline, *,
              use_standard_handles=False):
        if use_standard_handles and (len(refs) != 3 or len(set((*refs, job))) != 4):
            raise ValueError("G1_ENGINE_STANDARD_HANDLES")
        command_line = c.create_unicode_buffer(command)
        env = ABI._environment(environment)
        sys.audit("_winapi.CreateProcess", executable, command, directory)
        size = c.c_size_t()
        c.set_last_error(0)
        if self.init_attrs(None, 2, 0, c.byref(size)) or c.get_last_error() != 122 or not size.value:
            raise ValueError("G1_JOB_ATTRIBUTES_SIZE")
        attrs = c.create_string_buffer(size.value)
        jobs, inherited = (w.HANDLE * 1)(job), (w.HANDLE * len(refs))(*refs)
        receipt.attributes = (attrs, jobs, inherited)
        if not self.init_attrs(attrs, 2, 0, c.byref(size)):
            receipt.attributes = None
            raise ValueError("G1_JOB_ATTRIBUTES_INIT")
        marked = []
        try:
            if not self.update_attrs(attrs, 0, ABI.JOB_LIST, jobs, c.sizeof(jobs), None, None):
                raise ValueError("G1_CREATION_JOB_LIST")
            guard.check(deadline)
            for handle in refs:
                marked.append(handle)
                os.set_handle_inheritable(handle, True)
            if not self.update_attrs(attrs, 0, ABI.HANDLE_LIST, inherited, c.sizeof(inherited), None, None):
                raise ValueError("G1_CREATION_HANDLE_LIST")
            startup, result = ABI.StartupInfoEx(), ABI.ProcessInfo()
            startup.startup.cb, startup.attributes = c.sizeof(startup), c.addressof(attrs)
            if use_standard_handles:
                startup.startup.flags = ABI.STARTF_USESTDHANDLES
                startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = refs
            guard.check(deadline)
            receipt.begin()
            if not self.create(executable, command_line, None, None, True, _CREATE_FLAGS, env, directory,
                               c.byref(startup.startup), c.byref(result)):
                receipt.rejected()
                raise ValueError("G1_CREATE_PROCESS")
            receipt.returned(result.process, result.thread)
        finally:
            try:
                reset_failed = False
                for handle in marked:
                    try:
                        os.set_handle_inheritable(handle, False)
                    except OSError:
                        reset_failed = True
                if reset_failed:
                    raise ValueError("G1_WAIT_REFERENCE_INHERITANCE")
            finally:
                self.delete_attrs(attrs)
                receipt.attributes = None


def native_windows():
    return Windows(c.WinDLL("kernel32", winmode=0x800, use_last_error=True),
                   c.WinDLL("advapi32", winmode=0x800, use_last_error=True))
