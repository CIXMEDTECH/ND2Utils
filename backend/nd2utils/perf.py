"""Runtime performance settings, edited by administrators (Settings → Performance).

Stored in data/performance.json and applied immediately, without a restart:
caches are resized, the preparation pool is replaced for new work, and the export gate lets
more (or fewer) jobs run at once.
"""

from __future__ import annotations

import math
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Condition, Lock, RLock
from typing import Any, Iterator

from nd2utils import jsoncache
from nd2utils.config import settings

RENDER_MODES = ("auto", "browser", "server")

# name -> (default, minimum, maximum)
_NUMBERS: dict[str, tuple[int, int, int]] = {
    "tile_cache_mb": (192, 32, 16384),
    "render_cache_mb": (256, 0, 16384),
    "server_tile_quality": (85, 50, 98),
    "max_open_files": (6, 2, 64),
    "prepare_workers": (2, 1, 32),
    "analysis_workers": (2, 1, 32),
    "export_workers": (2, 1, 16),
    "raster_max_mpx": (64, 4, 1024),
    # Browsers keep previews in IndexedDB up to this size (per browser profile).
    "local_cache_mb": (2048, 64, 16384),
}
# name -> default
_SWITCHES: dict[str, bool] = {
    # Browsers keep downloaded previews locally, so browsing a folder again needs no network.
    "local_cache": True,
    # ...and download every prepared preview of the workspace in the background (new imports too).
    "local_cache_auto": True,
    # Non-admin users may rebuild caches from the file tree (administrators always can).
    "cache_rebuild_users": True,
}
DEFAULTS: dict[str, Any] = {
    "render_mode": "auto",
    **{name: spec[0] for name, spec in _NUMBERS.items()},
    **_SWITCHES,
}

_BASE_IN_MEMORY_LIMIT = settings.in_memory_limit_bytes
_LOCK = RLock()


class PerfError(ValueError):
    pass


def _read_int(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw or raw == "max":
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val >= 0 else None


def _container_cpu_count() -> int:
    """Detect effective CPU count, respecting Docker/cgroup quotas when lower than host cores."""
    host_cpus = os.cpu_count() or 2
    # cgroup v2: "<quota> <period>"
    try:
        raw = Path("/sys/fs/cgroup/cpu.max").read_text(encoding="utf-8").strip().split()
        if len(raw) >= 2 and raw[0] != "max":
            quota = int(raw[0])
            period = int(raw[1])
            if quota > 0 and period > 0:
                return max(1, min(host_cpus, math.floor(quota / period)))
    except (OSError, ValueError):
        pass
    # cgroup v1
    quota_v1 = _read_int(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"))
    period_v1 = _read_int(Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us"))
    if quota_v1 and quota_v1 > 0 and period_v1 and period_v1 > 0:
        return max(1, min(host_cpus, math.floor(quota_v1 / period_v1)))
    return max(1, host_cpus)


def _container_memory() -> tuple[int | None, int | None]:
    """Detect (total, available) RAM bytes, clamping to Docker/cgroup limits if present."""
    total, available = _memory()
    if available is None:
        try:
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        available = int(parts[1]) * 1024
                    break
        except (OSError, ValueError):
            pass
    # cgroup v2
    limit = _read_int(Path("/sys/fs/cgroup/memory.max"))
    current = _read_int(Path("/sys/fs/cgroup/memory.current"))
    if limit is None:
        # cgroup v1 (unbounded is typically >= 2^60)
        v1_limit = _read_int(Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"))
        if v1_limit is not None and v1_limit < (1 << 50):
            limit = v1_limit
            current = _read_int(Path("/sys/fs/cgroup/memory/memory.usage_in_bytes"))
    if limit is not None and limit > 0:
        total = min(total, limit) if total is not None else limit
        if current is not None:
            cg_avail = max(0, limit - current)
            available = min(available, cg_avail) if available is not None else cg_avail
        else:
            available = min(available, limit) if available is not None else limit
    return total, available


def recommended() -> dict[str, Any]:
    """Hardware-scaled defaults tailored to the detected container/host CPU & RAM."""
    cpus = _container_cpu_count()
    total, _ = _container_memory()
    mem_mb = (total // (1024 * 1024)) if total else 4096
    tile_mb = min(4096, max(192, ((mem_mb // 16) // 32) * 32))
    render_mb = min(4096, max(256, ((mem_mb // 16) // 32) * 32))
    return {
        "render_mode": "auto",
        "tile_cache_mb": tile_mb,
        "render_cache_mb": render_mb,
        "server_tile_quality": 85,
        "max_open_files": min(32, max(6, cpus)),
        "prepare_workers": min(16, max(2, cpus // 2)),
        "analysis_workers": min(16, max(2, cpus // 2)),
        "export_workers": min(8, max(2, cpus // 4)),
        "raster_max_mpx": 64,
        "local_cache_mb": 2048,
        **_SWITCHES,
    }


def _path():
    return settings.data_dir / "performance.json"


def schema() -> dict[str, Any]:
    rec = recommended()
    out: dict[str, Any] = {"render_mode": {"type": "choice", "choices": list(RENDER_MODES), "default": rec["render_mode"]}}
    for name, (_, lo, hi) in _NUMBERS.items():
        out[name] = {"type": "int", "min": lo, "max": hi, "default": rec[name]}
    for name in _SWITCHES:
        out[name] = {"type": "bool", "default": rec[name]}
    return out


def _clean(raw: dict[str, Any]) -> dict[str, Any]:
    out = recommended()
    mode = raw.get("render_mode")
    if mode in RENDER_MODES:
        out["render_mode"] = mode
    for name, (_, lo, hi) in _NUMBERS.items():
        value = raw.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[name] = int(min(max(int(value), lo), hi))
    for name in _SWITCHES:
        if isinstance(raw.get(name), bool):
            out[name] = raw[name]
    return out


def get() -> dict[str, Any]:
    data = jsoncache.read(_path(), dict)
    return _clean(data if isinstance(data, dict) else {})


def value(name: str) -> Any:
    return get()[name]


def update(changes: dict[str, Any]) -> dict[str, Any]:
    """Validate and store `changes` (unknown keys and out-of-range numbers are refused)."""
    with _LOCK:
        current = get()
        for name, new in changes.items():
            if name == "render_mode":
                if new not in RENDER_MODES:
                    raise PerfError(f"render_mode must be one of {', '.join(RENDER_MODES)}.")
            elif name in _NUMBERS:
                _, lo, hi = _NUMBERS[name]
                if isinstance(new, bool) or not isinstance(new, (int, float)) or not lo <= new <= hi:
                    raise PerfError(f"{name} must be a number between {lo} and {hi}.")
                new = int(new)
            elif name in _SWITCHES:
                if not isinstance(new, bool):
                    raise PerfError(f"{name} must be true or false.")
            else:
                raise PerfError(f"Unknown setting {name!r}.")
            current[name] = new
        jsoncache.write(_path(), current)
    apply(current)
    return current


def reset() -> dict[str, Any]:
    rec = recommended()
    with _LOCK:
        jsoncache.write(_path(), rec)
    apply(rec)
    return rec


def apply_recommended() -> dict[str, Any]:
    return reset()


def apply(values: dict[str, Any] | None = None) -> None:
    """Push settings into the running modules."""
    from nd2utils import analyses, nd2io, ometiff, prepare, slide_render  # local: they import config only

    v = values or get()
    ometiff.set_limits(segment_bytes=v["tile_cache_mb"] * 1024 * 1024, max_open=v["max_open_files"])
    nd2io.set_max_open(v["max_open_files"])
    slide_render.set_cache_limit(v["render_cache_mb"] * 1024 * 1024)
    prepare.set_workers(v["prepare_workers"])
    analyses.set_workers(v["analysis_workers"])
    _GATE.set_limit(v["export_workers"])
    total, _ = _container_memory()
    if total:
        mem_mb = total // (1024 * 1024)
        scaled_limit = min(1024 * 1024 * 1024, (mem_mb // 32) * 1024 * 1024)
        settings.in_memory_limit_bytes = max(_BASE_IN_MEMORY_LIMIT, scaled_limit)


# --- export gate ------------------------------------------------------------------


class _Gate:
    """A semaphore whose size can change while jobs wait on it."""

    def __init__(self, limit: int):
        self._cond = Condition()
        self._limit = limit
        self.running = 0
        self.waiting = 0

    def set_limit(self, limit: int) -> None:
        with self._cond:
            self._limit = max(1, int(limit))
            self._cond.notify_all()

    @contextmanager
    def slot(self) -> Iterator[None]:
        with self._cond:
            self.waiting += 1
            try:
                while self.running >= self._limit:
                    self._cond.wait()
            finally:
                self.waiting -= 1
            self.running += 1
        try:
            yield
        finally:
            with self._cond:
                self.running -= 1
                self._cond.notify_all()


_GATE = _Gate(DEFAULTS["export_workers"])


_EXPORT_POOL: ThreadPoolExecutor | None = None
_EXPORT_POOL_GUARD = Lock()


def export_executor() -> ThreadPoolExecutor:
    """Threads for export jobs (queued ones wait on the gate here, not in the request pool)."""
    global _EXPORT_POOL
    with _EXPORT_POOL_GUARD:
        if _EXPORT_POOL is None:
            _EXPORT_POOL = ThreadPoolExecutor(max_workers=32, thread_name_prefix="export")
        return _EXPORT_POOL


def export_slot():
    """Hold this while an export job runs; extra jobs wait (status "queued")."""
    return _GATE.slot()


# --- status -----------------------------------------------------------------------


def _memory() -> tuple[int | None, int | None]:
    try:
        page = os.sysconf("SC_PAGE_SIZE")
        total = page * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        return None, None
    try:
        available = page * os.sysconf("SC_AVPHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        available = None
    return total, available


def status() -> dict[str, Any]:
    from nd2utils import analyses, ometiff, slide_render

    total, available = _container_memory()
    return {
        "cpu_count": _container_cpu_count(),
        "memory_total": total,
        "memory_available": available,
        "tile_cache_bytes": ometiff.segment_cache_bytes(),
        "render_cache_bytes": slide_render.cache_bytes(),
        "open_slides": ometiff.open_count(),
        "exports_running": _GATE.running,
        "exports_waiting": _GATE.waiting,
        "analyses_running": analyses.running_count(),
        "recommended": recommended(),
    }
