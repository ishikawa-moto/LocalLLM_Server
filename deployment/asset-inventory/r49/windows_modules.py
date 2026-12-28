"""Inspect loaded image paths from the originally owned Windows process handle."""
import ctypes as c
from ctypes import wintypes as w
from pathlib import PureWindowsPath

LIST_MODULES_ALL = 3
MAX_MODULES = 4096


class WindowsModules:
    def __init__(self):
        kernel = c.WinDLL("kernel32", winmode=0x800, use_last_error=True)
        psapi = c.WinDLL("psapi", winmode=0x800, use_last_error=True)
        self.pid = kernel.GetProcessId
        self.pid.argtypes = [w.HANDLE]
        self.pid.restype = w.DWORD
        self.enumerate = psapi.EnumProcessModulesEx
        self.enumerate.argtypes = [w.HANDLE, c.POINTER(w.HMODULE), w.DWORD, c.POINTER(w.DWORD), w.DWORD]
        self.enumerate.restype = w.BOOL
        self.name = psapi.GetModuleFileNameExW
        self.name.argtypes = [w.HANDLE, w.HMODULE, w.LPWSTR, w.DWORD]
        self.name.restype = w.DWORD

    def paths(self, process):
        pid = self.pid(process)
        if not pid:
            raise OSError("G1_MODULE_PID")
        modules = (w.HMODULE * MAX_MODULES)()
        needed = w.DWORD()
        if not self.enumerate(process, modules, c.sizeof(modules), c.byref(needed), LIST_MODULES_ALL):
            raise OSError("G1_MODULE_ENUM")
        size = c.sizeof(w.HMODULE)
        if needed.value == 0 or needed.value % size or needed.value > c.sizeof(modules):
            raise ValueError("G1_MODULE_LIST_INCOMPLETE")
        paths = []
        for module in modules[:needed.value // size]:
            buf = c.create_unicode_buffer(32768)
            n = self.name(process, module, buf, len(buf))
            if not n or n >= len(buf) - 1:
                raise OSError("G1_MODULE_PATH")
            paths.append(buf.value)
        if self.pid(process) != pid:
            raise ValueError("G1_MODULE_PROCESS_CHANGED")
        return pid, tuple(paths)


def inspect(api, process, expected_pid, expected_paths, still_owned):
    """Inspect twice; owner verification must use original handles, not child output."""
    if not process or type(expected_pid) is not int or expected_pid <= 0:
        raise ValueError("G1_MODULE_SCOPE")
    if still_owned() is not True:
        raise ValueError("G1_MODULE_OWNER")
    pid, first = api.paths(process)
    if pid != expected_pid:
        raise ValueError("G1_MODULE_PID_MISMATCH")
    wanted = {PureWindowsPath(path).name.lower(): PureWindowsPath(path) for path in expected_paths}
    if len(wanted) != len(expected_paths):
        raise ValueError("G1_MODULE_EXPECTED_DUPLICATE")
    def selected(paths):
        found = {}
        for path in paths:
            path = PureWindowsPath(path)
            key = path.name.lower()
            if key in wanted:
                if key in found or path != wanted[key]:
                    raise ValueError("G1_MODULE_PATH_MISMATCH")
                found[key] = path
        if found != wanted:
            raise ValueError("G1_MODULE_MISSING")
        return found
    selected(first)
    pid2, second = api.paths(process)
    selected(second)
    if pid2 != pid or still_owned() is not True:
        raise ValueError("G1_MODULE_OWNER_CHANGED")
    return True
