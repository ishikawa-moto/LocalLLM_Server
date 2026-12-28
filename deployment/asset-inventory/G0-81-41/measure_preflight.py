"""Live observations, called only by the eventual approved load supervisor."""
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass


class Performance(c.Structure):
    _fields_ = [("cb", w.DWORD)] + [
        (name, c.c_size_t) for name in (
            "commit_total", "commit_limit", "commit_peak", "physical_total",
            "physical_available", "system_cache", "kernel_total", "kernel_paged",
            "kernel_nonpaged", "page_size")] + [
        (name, w.DWORD) for name in ("handles", "processes", "threads")]


class Counters(c.Structure):
    _fields_ = [(name, c.c_ulonglong) for name in (
        "read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]


@dataclass(frozen=True)
class Reading:
    available_ram_bytes: int
    commit_headroom_bytes: int
    dedicated_vram_free_bytes: int
    disk_free_bytes: int
    ssd_read_bytes: int
    process_read_bytes: int | None
    process_write_bytes: int | None


def read(host_gpu_free, ssd_read_counter, ssd_free, process=None):
    perf = Performance(cb=c.sizeof(Performance))
    if not c.windll.psapi.GetPerformanceInfo(c.byref(perf), c.sizeof(perf)):
        raise OSError("LOAD_PERFORMANCE_INFO")
    io = Counters()
    if process is not None and not c.windll.kernel32.GetProcessIoCounters(
            w.HANDLE(process), c.byref(io)):
        raise OSError("LOAD_PROCESS_IO")
    gpu, disk, disk_free = host_gpu_free(), ssd_read_counter(), ssd_free()
    if any(type(value) is not int or value < 0 for value in (gpu, disk, disk_free)):
        raise ValueError("LOAD_GPU_OR_SSD_UNKNOWN")
    if not perf.page_size or perf.commit_total > perf.commit_limit:
        raise ValueError("LOAD_MEMORY_COUNTERS")
    return Reading(perf.physical_available * perf.page_size,
                   (perf.commit_limit - perf.commit_total) * perf.page_size, gpu, disk_free, disk,
                   io.read_bytes if process is not None else None,
                   io.write_bytes if process is not None else None)
