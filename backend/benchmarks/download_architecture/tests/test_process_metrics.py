from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from benchmarks.download_architecture import process_metrics as metrics


def test_resource_calculations_and_sampler_shutdown(monkeypatch):
    rss = [100]
    cpu = [10.0]
    wall = [20.0]
    monkeypatch.setattr(metrics, "current_rss_bytes", lambda: rss[0])
    monkeypatch.setattr(metrics.time, "process_time", lambda: cpu[0])
    monkeypatch.setattr(metrics.time, "perf_counter", lambda: wall[0])

    async def scenario():
        sampler = metrics.ProcessSampler(0.01)
        task = sampler.start()
        rss[0] = 150
        await asyncio.sleep(0.02)
        rss[0] = 120
        cpu[0], wall[0] = 11, 22
        snapshot = sampler.snapshot()
        assert snapshot["baseline_rss_bytes"] == 100
        assert snapshot["peak_rss_bytes"] == 150
        assert snapshot["rss_growth_bytes"] == 50
        assert snapshot["process_cpu_seconds"] == 1
        assert snapshot["process_cpu_percent_one_core"] == 50
        assert snapshot["elapsed_seconds"] == 2
        assert snapshot["sampling_interval_seconds"] == 0.01
        assert sampler.reset()["rss_growth_bytes"] == 0
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_visible_cgroup_limits_include_parent_constraints(monkeypatch):
    contents = {
        "/proc/self/cgroup": "0::/work/job\n",
        "/proc/self/mountinfo": "1 2 0:1 / /sys/fs/cgroup rw - cgroup2 cgroup rw",
        "/sys/fs/cgroup/work/job/memory.max": "max",
        "/sys/fs/cgroup/work/job/cpu.max": "200000 100000",
        "/sys/fs/cgroup/work/memory.max": "536870912",
        "/sys/fs/cgroup/work/cpu.max": "50000 100000",
        "/sys/fs/cgroup/memory.max": "max",
        "/sys/fs/cgroup/cpu.max": "max 100000",
    }

    def read(path, *args, **kwargs):
        key = path.as_posix()
        if key not in contents:
            raise FileNotFoundError()
        return contents[key]

    monkeypatch.setattr(Path, "read_text", read)
    result = metrics.container_limits()
    assert result["memory_limit_bytes"] == 536870912
    assert result["cpu_quota_cores"] == 0.5
    assert result["source"] == "cgroup_v2_visible_hierarchy"


def test_unavailable_container_limits_are_unknown(monkeypatch):
    def missing(*args, **kwargs):
        raise OSError()

    monkeypatch.setattr(Path, "read_text", missing)
    result = metrics.container_limits()
    assert result["memory_limit_bytes"] is None
    assert result["cpu_quota_cores"] is None
    assert result["source"] == "unknown"
