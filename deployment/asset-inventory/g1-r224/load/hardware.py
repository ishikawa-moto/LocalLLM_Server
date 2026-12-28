"""In-process telemetry. The caller opens it only for an authorized future run."""
import ctypes as c
from ctypes import wintypes as w
import shutil
import hashlib
import re


class Memory(c.Structure):
    _fields_ = [(key, c.c_ulonglong) for key in ("total", "free", "used")]


class RawCounter(c.Structure):
    _fields_ = [("status", w.DWORD), ("timestamp", w.FILETIME), ("first", c.c_longlong),
                ("second", c.c_longlong), ("multiple", w.DWORD)]


class Hardware:
    def __init__(self, nvml_path, expected_uuid, drive, *, gpu_fingerprint=None):
        if gpu_fingerprint is not None and (expected_uuid is not None or re.fullmatch("[0-9a-f]{64}",gpu_fingerprint) is None):
            raise ValueError("GPU_FINGERPRINT_BINDING")
        self.gpu_fingerprint=gpu_fingerprint
        self.nv = c.CDLL(str(nvml_path), winmode=0x900)
        self.pdh = c.WinDLL("pdh", winmode=0x800)
        self.gpu, self.query, self.counter = (w.HANDLE() for _ in range(3))
        self.drive, self.started = drive, False
        if len(drive) != 2 or not drive[0].isalpha() or drive[1:] != ":":
            raise ValueError("VOLUME")
        init = self.nv.nvmlInit_v2
        select = self.nv.nvmlDeviceGetHandleByUUID
        select.argtypes = [c.c_char_p, c.POINTER(w.HANDLE)]
        self.memory = self.nv.nvmlDeviceGetMemoryInfo
        self.memory.argtypes = [w.HANDLE, c.POINTER(Memory)]
        self.pdh.PdhOpenQueryW.argtypes = [w.LPCWSTR, c.c_size_t, c.POINTER(w.HANDLE)]
        self.pdh.PdhAddEnglishCounterW.argtypes = [w.HANDLE, w.LPCWSTR, c.c_size_t, c.POINTER(w.HANDLE)]
        self.pdh.PdhCollectQueryData.argtypes = [w.HANDLE]
        self.pdh.PdhCloseQuery.argtypes = [w.HANDLE]
        self.pdh.PdhGetRawCounterValue.argtypes = [w.HANDLE, c.POINTER(w.DWORD), c.POINTER(RawCounter)]
        try:
            self.check(init())
            self.started = True
            if gpu_fingerprint is not None:
                count=c.c_uint()
                self.check(self.nv.nvmlDeviceGetCount_v2(c.byref(count)))
                if count.value!=1:
                    raise ValueError("GPU_SELECTION_UNPROVEN")
                original=w.HANDLE()
                self.check(self.nv.nvmlDeviceGetHandleByIndex_v2(0,c.byref(original)))
                uuid=self._uuid(original)
                match_gpu(uuid,gpu_fingerprint)
            else:
                uuid=expected_uuid.encode("ascii")
            self.check(select(uuid,c.byref(self.gpu)))
            self.verify_gpu()
            self.check(self.pdh.PdhOpenQueryW(None, 0, c.byref(self.query)))
            self.check(self.pdh.PdhAddEnglishCounterW(
                self.query, rf"\LogicalDisk({drive})\Disk Read Bytes/sec", 0, c.byref(self.counter)))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def check(status):
        if status:
            raise OSError("GPU_OR_VOLUME_COUNTER")

    def _uuid(self,handle):
        value=c.create_string_buffer(96)
        self.check(self.nv.nvmlDeviceGetUUID(handle,value,len(value)))
        return value.value

    def verify_gpu(self):
        if self.gpu_fingerprint is not None:
            match_gpu(self._uuid(self.gpu),self.gpu_fingerprint)

    def gpu_free(self):
        self.verify_gpu()
        memory = Memory()
        self.check(self.memory(self.gpu, c.byref(memory)))
        if memory.total != 12288 * 1024**2 or not 0 <= memory.free <= memory.total:
            raise ValueError("GPU_MEMORY_IDENTITY")
        return memory.free

    def ssd_read(self):
        self.check(self.pdh.PdhCollectQueryData(self.query))
        raw = RawCounter()
        self.check(self.pdh.PdhGetRawCounterValue(self.counter, None, c.byref(raw)))
        if raw.status not in (0, 1) or raw.first < 0:
            raise ValueError("VOLUME_READ_COUNTER")
        return raw.first

    def free(self):
        return shutil.disk_usage(self.drive + "\\").free

    def close(self):
        failures = []
        if self.query:
            status=self.pdh.PdhCloseQuery(self.query)
            if status: failures.append(status)
            else: self.query=w.HANDLE()
        if self.started:
            status=self.nv.nvmlShutdown()
            if status: failures.append(status)
            else: self.started=False
        if failures: raise OSError("RESOURCE_CLOSE_UNCONFIRMED")


def match_gpu(raw, expected):
    if not raw.startswith(b"GPU-") or hashlib.sha256(raw).hexdigest()!=expected:
        raise ValueError("GPU_FINGERPRINT_MISMATCH")