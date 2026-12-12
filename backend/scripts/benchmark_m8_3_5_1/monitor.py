"""Low-overhead cgroup v2, /proc, and disk resource monitor for container benchmarks."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def parse_key_value_file(text: str) -> dict[str, int]:
    """Parse space-separated 'key value' lines (memory.stat, memory.events, cpu.stat)."""
    result: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) == 2:
            key, raw_val = parts
            with contextlib.suppress(ValueError):
                result[key] = int(raw_val)
    return result


def parse_smaps_rollup(text: str) -> dict[str, int]:
    """Parse /proc/<pid>/smaps_rollup kB values into bytes."""
    result: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        tokens = rest.strip().split()
        if not tokens:
            continue
        with contextlib.suppress(ValueError):
            val_kb = int(tokens[0])
            result[key.strip()] = val_kb * 1024
    return result


def parse_proc_cgroup(text: str) -> str | None:
    """Extract cgroup v2 relative path from /proc/<pid>/cgroup content."""
    for line in text.splitlines():
        parts = line.strip().split(":", 2)
        if len(parts) == 3 and parts[0] == "0":
            rel = parts[2].lstrip("/")
            return rel
    return None


def resolve_container_cgroup_dir(container_id: str, host_pid: int | None = None) -> Path | None:
    """Locate the host cgroup v2 directory for a running Docker container."""
    candidates: list[Path] = []
    if host_pid and host_pid > 0:
        proc_cg = Path(f"/proc/{host_pid}/cgroup")
        if proc_cg.exists():
            with contextlib.suppress(OSError):
                rel = parse_proc_cgroup(proc_cg.read_text(encoding="utf-8"))
                if rel:
                    candidates.append(Path("/sys/fs/cgroup") / rel)
    candidates.extend(
        [
            Path(f"/sys/fs/cgroup/docker/{container_id}"),
            Path(f"/sys/fs/cgroup/system.slice/docker-{container_id}.scope"),
        ]
    )
    for path in candidates:
        if path.exists() and (path / "memory.current").exists():
            return path
    return None


def _read_int_file(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if raw == "max":
            return None
        return int(raw)
    except (OSError, ValueError):
        return None


def _read_text_file(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def directory_size_bytes(path: Path) -> int:
    """Recursively compute total file bytes under a directory."""
    if not path.exists():
        return 0
    total = 0
    for entry in path.rglob("*"):
        if entry.is_file():
            with contextlib.suppress(OSError):
                total += entry.stat().st_size
    return total


@dataclass
class ResourceSample:
    """Single point-in-time resource sample."""

    timestamp_s: float
    memory_current_bytes: int | None
    memory_peak_bytes: int | None
    memory_anon_bytes: int | None
    memory_file_bytes: int | None
    memory_swap_bytes: int | None
    cpu_usage_usec: int | None
    cpu_nr_throttled: int | None
    cpu_throttled_usec: int | None
    rss_bytes: int | None
    pss_bytes: int | None
    uss_bytes: int | None
    storage_bytes: int | None


@dataclass
class ResourceSummary:
    """Aggregated resource telemetry across a benchmark phase or scenario."""

    sample_count: int = 0
    duration_s: float = 0.0
    memory_limit_bytes: int | None = None
    memory_swap_limit_bytes: int | None = None
    cpu_quota_vcpus: float | None = None
    cgroup_peak_bytes: int | None = None
    sample_max_current_bytes: int | None = None
    sample_min_current_bytes: int | None = None
    max_anon_bytes: int | None = None
    max_file_bytes: int | None = None
    max_swap_bytes: int | None = None
    max_rss_bytes: int | None = None
    max_pss_bytes: int | None = None
    max_uss_bytes: int | None = None
    cpu_usage_delta_usec: int | None = None
    cpu_nr_throttled_delta: int | None = None
    cpu_throttled_delta_usec: int | None = None
    cpu_avg_utilization_pct: float | None = None
    oom_events: int = 0
    oom_kill_events: int = 0
    container_oom_killed: bool = False
    container_exit_code: int | None = None
    max_storage_bytes: int = 0
    samples: list[dict[str, Any]] = field(default_factory=list)


def inspect_container(container_name: str) -> dict[str, Any]:
    """Inspect Docker container state, PID, and cgroup limits."""
    docker_bin = shutil.which("docker") or "docker"
    res = subprocess.run(  # noqa: S603
        [docker_bin, "inspect", container_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return {}
    data = json.loads(res.stdout)
    return data[0] if data else {}


class ContainerResourceMonitor:
    """Samples cgroup v2, /proc/<pid>/smaps_rollup, and disk usage at 100-200ms."""

    def __init__(
        self,
        container_name: str,
        storage_dir: Path | None = None,
        sample_interval_s: float = 0.15,
        keep_samples: bool = False,
    ) -> None:
        self.container_name = container_name
        self.storage_dir = storage_dir
        self.sample_interval_s = sample_interval_s
        self.keep_samples = keep_samples

        self._cgroup_dir: Path | None = None
        self._host_pid: int | None = None
        self._samples: list[ResourceSample] = []
        self._task: asyncio.Task[None] | None = None
        self._exec_proc: asyncio.subprocess.Process | None = None
        self._stop_event = asyncio.Event()
        self._start_t = 0.0
        self._initial_cpu_stat: dict[str, int] = {}
        self._initial_mem_events: dict[str, int] = {}
        self._last_cgroup_peak: int | None = None
        self._last_cpu_stat: dict[str, int] = {}
        self._last_mem_events: dict[str, int] = {}
        self._memory_limit_bytes: int | None = None
        self._memory_swap_limit_bytes: int | None = None
        self._cpu_quota_vcpus: float | None = None

    def attach(self) -> bool:
        """Resolve container PID and host cgroup v2 path (or fallback to in-container stream)."""
        info = inspect_container(self.container_name)
        if not info:
            return False
        cid = str(info.get("Id", ""))
        state = info.get("State", {})
        self._host_pid = state.get("Pid")
        host_cfg = info.get("HostConfig", {})
        mem = host_cfg.get("Memory")
        self._memory_limit_bytes = int(mem) if mem and int(mem) > 0 else None
        swap = host_cfg.get("MemorySwap")
        self._memory_swap_limit_bytes = int(swap) if swap and int(swap) > 0 else None
        nano_cpus = host_cfg.get("NanoCpus")
        self._cpu_quota_vcpus = (int(nano_cpus) / 1e9) if nano_cpus and int(nano_cpus) > 0 else None

        self._cgroup_dir = resolve_container_cgroup_dir(cid, self._host_pid)
        return True

    def _parse_in_container_block(self, block: str, now_s: float) -> ResourceSample:
        sections: dict[str, str] = {}
        cur_name = ""
        cur_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("@@"):
                if cur_name:
                    sections[cur_name] = "\n".join(cur_lines)
                cur_name = line[2:].strip()
                cur_lines = []
            else:
                cur_lines.append(line)
        if cur_name:
            sections[cur_name] = "\n".join(cur_lines)

        def _p_int(key: str) -> int | None:
            raw = sections.get(key, "").strip()
            if not raw or raw == "max":
                return None
            with contextlib.suppress(ValueError):
                return int(raw)
            return None

        mem_cur = _p_int("memory.current")
        mem_peak = _p_int("memory.peak")
        if mem_peak is not None:
            self._last_cgroup_peak = mem_peak
        mem_swap = _p_int("memory.swap.current")
        mem_stat = parse_key_value_file(sections.get("memory.stat", ""))
        cpu_stat = parse_key_value_file(sections.get("cpu.stat", ""))
        mem_events = parse_key_value_file(sections.get("memory.events", ""))

        if cpu_stat and not self._initial_cpu_stat:
            self._initial_cpu_stat = dict(cpu_stat)
        if cpu_stat:
            self._last_cpu_stat = cpu_stat
        if mem_events and not self._initial_mem_events:
            self._initial_mem_events = dict(mem_events)
        if mem_events:
            self._last_mem_events = mem_events

        smaps = parse_smaps_rollup(sections.get("smaps_rollup", ""))
        rss = smaps.get("Rss")
        pss = smaps.get("Pss")
        uss = None
        if "Private_Clean" in smaps and "Private_Dirty" in smaps:
            uss = smaps["Private_Clean"] + smaps["Private_Dirty"]

        storage_b = directory_size_bytes(self.storage_dir) if self.storage_dir else None
        return ResourceSample(
            timestamp_s=now_s,
            memory_current_bytes=mem_cur,
            memory_peak_bytes=mem_peak,
            memory_anon_bytes=mem_stat.get("anon"),
            memory_file_bytes=mem_stat.get("file"),
            memory_swap_bytes=mem_swap,
            cpu_usage_usec=cpu_stat.get("usage_usec"),
            cpu_nr_throttled=cpu_stat.get("nr_throttled"),
            cpu_throttled_usec=cpu_stat.get("throttled_usec"),
            rss_bytes=rss,
            pss_bytes=pss,
            uss_bytes=uss,
            storage_bytes=storage_b,
        )

    async def _in_container_loop(self) -> None:
        shell_script = (
            "while true; do "
            "echo '@@memory.current'; cat /sys/fs/cgroup/memory.current 2>/dev/null; "
            "echo '@@memory.peak'; cat /sys/fs/cgroup/memory.peak 2>/dev/null; "
            "echo '@@memory.swap.current'; cat /sys/fs/cgroup/memory.swap.current 2>/dev/null; "
            "echo '@@memory.stat'; cat /sys/fs/cgroup/memory.stat 2>/dev/null; "
            "echo '@@memory.events'; cat /sys/fs/cgroup/memory.events 2>/dev/null; "
            "echo '@@cpu.stat'; cat /sys/fs/cgroup/cpu.stat 2>/dev/null; "
            "echo '@@smaps_rollup'; cat /proc/1/smaps_rollup 2>/dev/null; "
            "echo '@@END'; "
            f"sleep {self.sample_interval_s}; "
            "done"
        )
        with contextlib.suppress(Exception):
            self._exec_proc = await asyncio.create_subprocess_exec(
                "docker",
                "exec",
                self.container_name,
                "/bin/sh",
                "-c",
                shell_script,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert self._exec_proc.stdout is not None
            buf: list[str] = []
            while not self._stop_event.is_set():
                line_b = await self._exec_proc.stdout.readline()
                if not line_b:
                    break
                line = line_b.decode("utf-8", errors="replace").rstrip("\n")
                if line == "@@END":
                    sample = self._parse_in_container_block(
                        "\n".join(buf), time.monotonic() - self._start_t
                    )
                    self._samples.append(sample)
                    buf = []
                else:
                    buf.append(line)

    def _read_sample(self, now_s: float) -> ResourceSample:
        cg = self._cgroup_dir
        mem_cur = _read_int_file(cg / "memory.current") if cg else None
        mem_peak = _read_int_file(cg / "memory.peak") if cg else None
        mem_swap = _read_int_file(cg / "memory.swap.current") if cg else None

        mem_stat_raw = _read_text_file(cg / "memory.stat") if cg else None
        mem_stat = parse_key_value_file(mem_stat_raw) if mem_stat_raw else {}

        cpu_stat_raw = _read_text_file(cg / "cpu.stat") if cg else None
        cpu_stat = parse_key_value_file(cpu_stat_raw) if cpu_stat_raw else {}

        rss = pss = uss = None
        if self._host_pid and self._host_pid > 0:
            smaps_raw = _read_text_file(Path(f"/proc/{self._host_pid}/smaps_rollup"))
            if smaps_raw:
                smaps = parse_smaps_rollup(smaps_raw)
                rss = smaps.get("Rss")
                pss = smaps.get("Pss")
                if "Private_Clean" in smaps and "Private_Dirty" in smaps:
                    uss = smaps["Private_Clean"] + smaps["Private_Dirty"]

        storage_b = directory_size_bytes(self.storage_dir) if self.storage_dir else None
        return ResourceSample(
            timestamp_s=now_s,
            memory_current_bytes=mem_cur,
            memory_peak_bytes=mem_peak,
            memory_anon_bytes=mem_stat.get("anon"),
            memory_file_bytes=mem_stat.get("file"),
            memory_swap_bytes=mem_swap,
            cpu_usage_usec=cpu_stat.get("usage_usec"),
            cpu_nr_throttled=cpu_stat.get("nr_throttled"),
            cpu_throttled_usec=cpu_stat.get("throttled_usec"),
            rss_bytes=rss,
            pss_bytes=pss,
            uss_bytes=uss,
            storage_bytes=storage_b,
        )

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._samples.append(self._read_sample(time.monotonic() - self._start_t))
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.sample_interval_s)

    def start(self) -> None:
        """Start background sampling loop."""
        if not self._cgroup_dir:
            self.attach()
        self._samples = []
        self._stop_event.clear()
        self._start_t = time.monotonic()
        self._initial_cpu_stat = {}
        self._initial_mem_events = {}
        self._last_cpu_stat = {}
        self._last_mem_events = {}
        self._last_cgroup_peak = None

        if self._cgroup_dir:
            cpu_raw = _read_text_file(self._cgroup_dir / "cpu.stat")
            self._initial_cpu_stat = parse_key_value_file(cpu_raw) if cpu_raw else {}
            ev_raw = _read_text_file(self._cgroup_dir / "memory.events")
            self._initial_mem_events = parse_key_value_file(ev_raw) if ev_raw else {}
            self._samples.append(self._read_sample(0.0))
            self._task = asyncio.create_task(self._loop())
        else:
            self._task = asyncio.create_task(self._in_container_loop())

    async def stop(self) -> ResourceSummary:
        """Stop sampling and return aggregated resource summary."""
        self._stop_event.set()
        if self._exec_proc is not None and self._exec_proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._exec_proc.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._exec_proc.wait(), timeout=2.0)
            self._exec_proc = None
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

        end_t = time.monotonic() - self._start_t
        if self._cgroup_dir:
            self._samples.append(self._read_sample(end_t))
        elif not self._samples:
            # Fast scenarios (<150ms) may finish before the background exec emits.
            docker_bin = shutil.which("docker") or "docker"
            snap_cmd = (
                "echo '@@memory.current'; cat /sys/fs/cgroup/memory.current 2>/dev/null; "
                "echo '@@memory.peak'; cat /sys/fs/cgroup/memory.peak 2>/dev/null; "
                "echo '@@memory.swap.current'; cat /sys/fs/cgroup/memory.swap.current 2>/dev/null; "
                "echo '@@memory.stat'; cat /sys/fs/cgroup/memory.stat 2>/dev/null; "
                "echo '@@memory.events'; cat /sys/fs/cgroup/memory.events 2>/dev/null; "
                "echo '@@cpu.stat'; cat /sys/fs/cgroup/cpu.stat 2>/dev/null; "
                "echo '@@smaps_rollup'; cat /proc/1/smaps_rollup 2>/dev/null; "
                "echo '@@END'"
            )
            with contextlib.suppress(Exception):
                snap = subprocess.run(  # noqa: S603
                    [docker_bin, "exec", self.container_name, "/bin/sh", "-c", snap_cmd],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if snap.returncode == 0 and snap.stdout:
                    self._samples.append(self._parse_in_container_block(snap.stdout, end_t))

        final_cpu: dict[str, int] = dict(self._last_cpu_stat)
        final_ev: dict[str, int] = dict(self._last_mem_events)
        cgroup_peak = self._last_cgroup_peak
        if self._cgroup_dir:
            cpu_raw = _read_text_file(self._cgroup_dir / "cpu.stat")
            final_cpu = parse_key_value_file(cpu_raw) if cpu_raw else {}
            ev_raw = _read_text_file(self._cgroup_dir / "memory.events")
            final_ev = parse_key_value_file(ev_raw) if ev_raw else {}
            cgroup_peak = _read_int_file(self._cgroup_dir / "memory.peak")

        info = inspect_container(self.container_name)
        state = info.get("State", {})

        def _max(vals: list[int | None]) -> int | None:
            clean = [v for v in vals if v is not None]
            return max(clean) if clean else None

        def _min(vals: list[int | None]) -> int | None:
            clean = [v for v in vals if v is not None]
            return min(clean) if clean else None

        cpu_delta = None
        if "usage_usec" in final_cpu and "usage_usec" in self._initial_cpu_stat:
            cpu_delta = max(0, final_cpu["usage_usec"] - self._initial_cpu_stat["usage_usec"])
        nr_throttled_delta = None
        if "nr_throttled" in final_cpu and "nr_throttled" in self._initial_cpu_stat:
            nr_throttled_delta = max(
                0, final_cpu["nr_throttled"] - self._initial_cpu_stat["nr_throttled"]
            )
        throttled_delta = None
        if "throttled_usec" in final_cpu and "throttled_usec" in self._initial_cpu_stat:
            throttled_delta = max(
                0, final_cpu["throttled_usec"] - self._initial_cpu_stat["throttled_usec"]
            )

        cpu_avg_pct = None
        if cpu_delta is not None and end_t > 0:
            cpu_avg_pct = round((cpu_delta / (end_t * 1_000_000.0)) * 100.0, 2)

        oom_events = max(0, final_ev.get("oom", 0) - self._initial_mem_events.get("oom", 0))
        oom_kill_events = max(
            0, final_ev.get("oom_kill", 0) - self._initial_mem_events.get("oom_kill", 0)
        )

        storage_vals = [s.storage_bytes for s in self._samples if s.storage_bytes is not None]
        return ResourceSummary(
            sample_count=len(self._samples),
            duration_s=round(end_t, 4),
            memory_limit_bytes=self._memory_limit_bytes,
            memory_swap_limit_bytes=self._memory_swap_limit_bytes,
            cpu_quota_vcpus=self._cpu_quota_vcpus,
            cgroup_peak_bytes=cgroup_peak,
            sample_max_current_bytes=_max([s.memory_current_bytes for s in self._samples]),
            sample_min_current_bytes=_min([s.memory_current_bytes for s in self._samples]),
            max_anon_bytes=_max([s.memory_anon_bytes for s in self._samples]),
            max_file_bytes=_max([s.memory_file_bytes for s in self._samples]),
            max_swap_bytes=_max([s.memory_swap_bytes for s in self._samples]),
            max_rss_bytes=_max([s.rss_bytes for s in self._samples]),
            max_pss_bytes=_max([s.pss_bytes for s in self._samples]),
            max_uss_bytes=_max([s.uss_bytes for s in self._samples]),
            cpu_usage_delta_usec=cpu_delta,
            cpu_nr_throttled_delta=nr_throttled_delta,
            cpu_throttled_delta_usec=throttled_delta,
            cpu_avg_utilization_pct=cpu_avg_pct,
            oom_events=oom_events,
            oom_kill_events=oom_kill_events,
            container_oom_killed=bool(state.get("OOMKilled", False)),
            container_exit_code=state.get("ExitCode"),
            max_storage_bytes=max(storage_vals) if storage_vals else 0,
            samples=[asdict(s) for s in self._samples] if self.keep_samples else [],
        )
