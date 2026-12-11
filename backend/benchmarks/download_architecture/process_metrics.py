from __future__ import annotations

import asyncio
import ctypes
import os
import time
from ctypes import wintypes
from pathlib import Path, PurePosixPath


def current_rss_bytes() -> int:
    """Read process RSS using the host OS; no third-party sampler required."""
    if os.name == "nt":

        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(ProcessMemoryCounters),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        process = kernel32.GetCurrentProcess()
        ok = psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb)
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return int(counters.WorkingSetSize)

    try:
        with open("/proc/self/status", encoding="ascii") as status_file:
            for line in status_file:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except FileNotFoundError:
        pass
    raise OSError("Process RSS sampling is unsupported on this operating system")


class ProcessSampler:
    def __init__(self, interval_seconds: float = 0.05) -> None:
        self.interval_seconds = interval_seconds
        self.baseline_rss_bytes = 0
        self.peak_rss_bytes = 0
        self._cpu_baseline = 0.0
        self._started_at = 0.0

    async def _sample(self) -> None:
        while True:
            try:
                self.peak_rss_bytes = max(self.peak_rss_bytes, current_rss_bytes())
            except OSError:
                pass
            await asyncio.sleep(self.interval_seconds)

    def start(self) -> asyncio.Task[None]:
        initial = current_rss_bytes()
        self.baseline_rss_bytes = initial
        self.peak_rss_bytes = initial
        self._cpu_baseline = time.process_time()
        self._started_at = time.perf_counter()
        return asyncio.create_task(self._sample())

    def reset(self) -> dict[str, int | float]:
        self.baseline_rss_bytes = current_rss_bytes()
        self.peak_rss_bytes = self.baseline_rss_bytes
        self._cpu_baseline = time.process_time()
        self._started_at = time.perf_counter()
        return self.snapshot()

    def snapshot(self) -> dict[str, int | float]:
        current = current_rss_bytes()
        self.peak_rss_bytes = max(self.peak_rss_bytes, current)
        elapsed = time.perf_counter() - self._started_at
        cpu = time.process_time() - self._cpu_baseline
        return {
            "baseline_rss_bytes": self.baseline_rss_bytes,
            "current_rss_bytes": current,
            "peak_rss_bytes": self.peak_rss_bytes,
            "rss_growth_bytes": max(0, self.peak_rss_bytes - self.baseline_rss_bytes),
            "process_cpu_seconds": cpu,
            "elapsed_seconds": elapsed,
            "process_cpu_percent_one_core": 100 * cpu / elapsed if elapsed > 0 else 0,
            "sampling_interval_seconds": self.interval_seconds,
        }


def container_limits() -> dict[str, object]:
    """Best-effort cgroup v2 limits; unknown stays null, never host RAM/CPU."""
    result: dict[str, object] = {
        "source": "unknown",
        "memory_limit_bytes": None,
        "cpu_quota_cores": None,
        "cpu_affinity_count": None,
    }
    if hasattr(os, "sched_getaffinity"):
        try:
            result["cpu_affinity_count"] = len(os.sched_getaffinity(0))
        except OSError:
            pass
    try:
        member = next(
            line[3:]
            for line in Path("/proc/self/cgroup").read_text().splitlines()
            if line.startswith("0::")
        )
        if ".." in PurePosixPath(member).parts:
            return result
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            if " - cgroup2 " not in line:
                continue
            fields = line.split()
            root, mount = PurePosixPath(fields[3]), PurePosixPath(fields[4])
            # Escaped mount paths are left unknown rather than misinterpreted.
            if "\\" in str(root) + str(mount):
                continue
            relative = PurePosixPath(member).relative_to(root)
            current = mount / relative
            memory, cpu = [], []
            for _ in range(64):
                try:
                    value = Path(str(current / "memory.max")).read_text().strip()
                    if value != "max":
                        memory.append(int(value))
                    quota, period = Path(str(current / "cpu.max")).read_text().split()
                    if quota != "max" and int(period) > 0:
                        cpu.append(int(quota) / int(period))
                except (OSError, ValueError):
                    pass
                if current == mount:
                    break
                current = current.parent
            else:
                return result
            result.update(
                source="cgroup_v2_visible_hierarchy",
                memory_limit_bytes=min(memory) if memory else None,
                cpu_quota_cores=min(cpu) if cpu else None,
            )
            break
    except (OSError, ValueError, StopIteration):
        pass
    return result
