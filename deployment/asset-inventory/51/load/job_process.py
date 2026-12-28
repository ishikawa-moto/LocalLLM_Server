"""Windows x64 CreateProcessW with a retained, preconfigured Job and three pipe ends."""
import ctypes as c
from ctypes import wintypes as w
import os
import re
import sys

HANDLE_LIST = 0x00020002
JOB_LIST = 0x0002000D
CREATE_FLAGS = 0x00000004 | 0x08000000 | 0x00000400 | 0x00080000
STARTF_USESTDHANDLES = 0x00000100


class StartupInfo(c.Structure):
    _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                ("x", w.DWORD), ("y", w.DWORD), ("width", w.DWORD), ("height", w.DWORD),
                ("chars_x", w.DWORD), ("chars_y", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
                ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_data", c.c_void_p),
                ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE)]


class StartupInfoEx(c.Structure):
    _fields_ = [("startup", StartupInfo), ("attributes", c.c_void_p)]


class ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


def _environment(env):
    entries = {}
    for key, value in env.items():
        if (type(key) is not str or not re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", key)
                or key.upper() in entries or type(value) is not str or "\0" in value):
            raise ValueError("LOAD_WIN32_ENVIRONMENT")
        entries[key.upper()] = f"{key}={value}"
    if not entries:
        raise ValueError("LOAD_WIN32_ENVIRONMENT")
    # The buffer includes its own terminating NUL in addition to the final entry's NUL.
    return c.create_unicode_buffer("\0".join(entries[key] for key in sorted(entries)) + "\0")


class JobProcess:
    def __init__(self, kernel32):
        if (c.sizeof(c.c_void_p), c.sizeof(c.c_wchar), c.sizeof(StartupInfo),
                c.sizeof(StartupInfoEx), c.sizeof(ProcessInfo)) != (8, 2, 104, 112, 24):
            raise ValueError("LOAD_JOB_LIST_ABI_UNSUPPORTED")

        def bind(name, result, *args):
            try:
                func = getattr(kernel32, name)
            except AttributeError as error:
                raise ValueError("LOAD_JOB_LIST_API_UNAVAILABLE") from error
            func.restype, func.argtypes = result, args
            return func

        self.initialize = bind("InitializeProcThreadAttributeList", w.BOOL, c.c_void_p, w.DWORD, w.DWORD,
                               c.POINTER(c.c_size_t))
        self.update = bind("UpdateProcThreadAttribute", w.BOOL, c.c_void_p, w.DWORD, c.c_size_t, c.c_void_p,
                           c.c_size_t, c.c_void_p, c.POINTER(c.c_size_t))
        self.delete = bind("DeleteProcThreadAttributeList", None, c.c_void_p)
        self.create = bind("CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p,
                           w.BOOL, w.DWORD, c.c_void_p, w.LPCWSTR, c.POINTER(StartupInfo), c.POINTER(ProcessInfo))

    def start(self, executable, command, env, folder, job, pipes, permit_create, retain, trace):
        handles = (*pipes, job)
        if (len(handles) != 4 or any(type(h) is not int or not 0 < h < (1 << 64) - 1 for h in handles)
                or len(set(handles)) != 4):
            raise ValueError("LOAD_JOB_LIST_HANDLES")
        if any(type(value) is not str or not value or "\0" in value for value in (executable, command, folder)):
            raise ValueError("LOAD_WIN32_COMMAND")
        sys.audit("_winapi.CreateProcess", executable, command, folder)
        line = c.create_unicode_buffer(command)
        environment = _environment(env)
        size = c.c_size_t()
        c.set_last_error(0)
        if self.initialize(None, 2, 0, c.byref(size)) or c.get_last_error() != 122 or not size.value:
            raise ValueError("LOAD_JOB_LIST_SIZE")
        attrs = c.create_string_buffer(size.value)
        trace.attributes_pending = True
        if not self.initialize(attrs, 2, 0, c.byref(size)):
            trace.attributes_pending = False
            raise ValueError("LOAD_JOB_LIST_INITIALIZE")
        jobs = (w.HANDLE * 1)(job)
        inherited = (w.HANDLE * 3)(*pipes)
        marked = []
        try:
            if not self.update(attrs, 0, JOB_LIST, jobs, c.sizeof(jobs), None, None):
                raise ValueError("LOAD_JOB_LIST_UNAVAILABLE")
            fresh = permit_create()
            if not callable(fresh):
                raise ValueError("LOAD_PRECREATE_COMMIT_BOUND")
            for handle in pipes:
                os.set_handle_inheritable(handle, True)
                marked.append(handle)
            if not self.update(attrs, 0, HANDLE_LIST, inherited, c.sizeof(inherited), None, None):
                raise ValueError("LOAD_HANDLE_LIST_UNAVAILABLE")
            startup = StartupInfoEx()
            startup.startup.cb = c.sizeof(startup)
            startup.startup.flags = STARTF_USESTDHANDLES
            startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = pipes
            startup.attributes = c.addressof(attrs)
            result = ProcessInfo()
            if fresh() is not True:
                raise ValueError("LOAD_PRECREATE_COMMIT_BOUND")
            trace.before_create()
            if not self.create(executable, line, None, None, True, CREATE_FLAGS,
                               environment, folder, c.byref(startup.startup), c.byref(result)):
                raise ValueError("LOAD_CREATE_IN_JOB_FAILED")
            # Publish raw ownership before any later check or attribute-list disposal.
            retain(result.process, result.thread)
        finally:
            try:
                reset_failed = False
                for handle in marked:
                    try:
                        os.set_handle_inheritable(handle, False)
                    except OSError:
                        reset_failed = True
                if reset_failed:
                    raise ValueError("LOAD_INHERITED_FLAGS_UNCONFIRMED")
            finally:
                self.delete(attrs)
                trace.attributes_pending = False
