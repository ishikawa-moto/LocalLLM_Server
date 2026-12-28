"""Deadline-bounded operations on already-owned overlapped Win32 pipe handles."""
import ctypes as c
from ctypes import wintypes as w
import math
import time


class Overlapped(c.Structure):
    _fields_ = [("internal", c.c_size_t), ("internal_high", c.c_size_t),
                ("offset", w.DWORD), ("offset_high", w.DWORD), ("event", w.HANDLE)]


class Win32PipeAPI:
    _unresolved = []

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        kernel = c.WinDLL("kernel32", use_last_error=True)
        def bind(name, result, *args):
            fn = getattr(kernel, name)
            fn.restype, fn.argtypes = result, args
            return fn
        h, d, p, b = w.HANDLE, w.DWORD, c.c_void_p, w.BOOL
        self.close = bind("CloseHandle", b, h)
        self.wait = bind("WaitForSingleObject", d, h, d)
        self.pid = bind("GetProcessId", d, h)
        self.client_pid = bind("GetNamedPipeClientProcessId", b, h, c.POINTER(d))
        self.server_pid = bind("GetNamedPipeServerProcessId", b, h, c.POINTER(d))
        self.event = bind("CreateEventW", h, p, b, b, w.LPCWSTR)
        self.read = bind("ReadFile", b, h, p, d, c.POINTER(d), c.POINTER(Overlapped))
        self.write = bind("WriteFile", b, h, p, d, c.POINTER(d), c.POINTER(Overlapped))
        self.result = bind("GetOverlappedResult", b, h, c.POINTER(Overlapped), c.POINTER(d), b)
        self.cancel = bind("CancelIoEx", b, h, c.POINTER(Overlapped))
        self.pending = []  # Retain buffers/events for unresolved cancellation.

    def peer(self, pipe, process, *, local_is_server):
        expected = self.pid(process)
        owner = w.DWORD()
        query = self.client_pid if local_is_server else self.server_pid
        return bool(expected and self.wait(process, 0) == 258
                    and query(pipe, c.byref(owner)) and owner.value == expected)

    def _io(self, handle, buffer, count, deadline, *, writing):
        now = self.clock()
        if not math.isfinite(deadline) or not now < deadline:
            raise TimeoutError("PIPE_DEADLINE")
        event = self.event(None, True, False, None)
        if not event:
            raise c.WinError(c.get_last_error())
        op = Overlapped(event=event)
        size = w.DWORD()
        retain = False
        try:
            command = self.write if writing else self.read
            if command(handle, buffer, count, c.byref(size), c.byref(op)):
                return size.value
            error = c.get_last_error()
            if not writing and error == 109:
                return 0
            if error != 997:
                raise c.WinError(error)
            retain = True
            wait = min(0xfffffffe, max(0, math.floor((deadline - self.clock()) * 1000)))
            if self.wait(event, wait) != 0:
                self.cancel(handle, c.byref(op))
                raise TimeoutError("PIPE_IO_UNCONFIRMED")
            ok = self.result(handle, c.byref(op), c.byref(size), False)
            error = c.get_last_error()
            retain = not ok and error in (996, 997)
            if not ok and (writing or error != 109):
                raise c.WinError(error)
            return size.value if ok else 0
        finally:
            if retain:
                record = (event, op, buffer)
                self.pending.append(record)
                self._unresolved.append(record)
            else:
                self.close(event)

    def read_some(self, handle, limit, deadline):
        buffer = c.create_string_buffer(limit)
        count = self._io(handle, buffer, limit, deadline, writing=False)
        return buffer.raw[:count]

    def write_once(self, handle, data, deadline):
        return self._io(handle, c.create_string_buffer(data), len(data), deadline,
                        writing=True) == len(data)

    def reap(self):
        pending = []
        for event, op, buffer in self.pending:
            if self.wait(event, 0) == 0:
                self.close(event)
                self._unresolved[:] = [entry for entry in self._unresolved if entry[0] != event]
            else:
                pending.append((event, op, buffer))
        self.pending = pending
        return not pending


class PrivatePipe:
    def __init__(self, api, inbound, outbound):
        if not inbound or not outbound or inbound == outbound:
            raise ValueError("PIPE_HANDLES")
        self.api, self.inbound, self.outbound = api, inbound, outbound
        self.pending = bytearray()

    def read_line(self, limit, deadline):
        while len(self.pending) < limit and b"\n" not in self.pending:
            chunk = self.api.read_some(self.inbound, min(4096, limit - len(self.pending)), deadline)
            if not chunk:
                break
            self.pending.extend(chunk)
        boundary = self.pending.find(b"\n", 0, limit)
        end = min(limit, len(self.pending)) if boundary < 0 else boundary + 1
        line = bytes(self.pending[:end])
        del self.pending[:end]
        return line

    def write_all(self, data, deadline):
        return self.outbound is not None and self.api.write_once(self.outbound, data, deadline)

    def close_write(self, deadline):
        if self.outbound is None:
            return False
        handle, self.outbound = self.outbound, None
        return bool(self.api.close(handle))

    def peer_is(self, process, *, local_is_server):
        handles = [handle for handle in (self.inbound, self.outbound) if handle is not None]
        return bool(handles) and all(self.api.peer(handle, process, local_is_server=local_is_server)
                                     for handle in handles)

    def abort_owned(self):
        inbound, outbound = self.inbound, self.outbound
        self.inbound = self.outbound = None
        return all([bool(self.api.close(h)) for h in (inbound, outbound) if h is not None])


def verify_pipe_peer(api23, pipe, process, executable, owner_record, *, local_is_server):
    """Use the retained handle, its live peer PID, image, and native token."""
    return (pipe.peer_is(process, local_is_server=local_is_server)
            and api23.child_image(process) == executable
            and api23.owner_matches(owner_record, process) is True)
