"""Background preparation of imported ND2 and OME-TIFF files.

Right after import every file is queued here. A worker reads its first plane once and stores,
under cache/<file id>/:

- display_0_0_0.bin.gz  8-bit, auto-contrasted channels (what the workspace preview shows),
                        reduced to at most DISPLAY_EDGE pixels on the long side
- autoscale_0_0_0.json  per-channel auto-contrast limits (from the full-resolution plane)

When a file is ready its record gets `prepared_at`, the version of these cache files. Browsers key
their local copies of the preview by it, so a rebuild (see `rebuild`) replaces them everywhere.

Opening a file afterwards only streams a small pre-compressed blob instead of reading the ND2,
sending megabytes of raw 16-bit data and auto-contrasting it in the browser.
For (OME-)TIFF slides the preview comes from a coarse pyramid level, and large images without a
pyramid get one first (see ometiff.build_pyramid), so the slide viewer can open them right away.

Raw planes (detailed view) and other T/Z/P positions are read on demand and sent gzip-compressed;
they are not stored, which would roughly duplicate the ND2 data on disk.
"""

from __future__ import annotations

import gzip
import json
import logging
import math
import shutil
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from io import BytesIO
from pathlib import Path
from threading import Lock, RLock, Timer
from typing import Any

import numpy as np

from nd2utils import ometiff
from nd2utils.config import settings
from nd2utils.nd2io import OpenNd2, extract_channels, open_nd2, open_uncached, pack_planes
from nd2utils.render import autoscale_limits

log = logging.getLogger("nd2utils.prepare")

DEFAULT = (0, 0, 0)
_KINDS = ("display", "autoscale")
# The workspace preview is drawn at most this large, so the display data never needs more pixels.
DISPLAY_EDGE = 2048

_GUARD = Lock()
_FILE_LOCKS: dict[str, RLock] = {}
_QUEUED: dict[str, Future] = {}
# Files whose cache was rebuilt while a worker was already preparing them: run them once more.
_AGAIN: set[str] = set()
_EXECUTOR: ThreadPoolExecutor | None = None
# Dedicated urgent workers for files someone is waiting for (opened while still queued).
_URGENT: ThreadPoolExecutor | None = None
_WORKERS = 2

_FLUSH_LOCK = Lock()
_PENDING_UPDATES: dict[str, dict[str, Any]] = {}
_FLUSH_TIMER: Timer | None = None


class Pending(Exception):
    """The preview is not ready yet; it has been moved to the front of the queue."""


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _GUARD:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="nd2-prepare")
        return _EXECUTOR


def _urgent_workers() -> int:
    return max(2, min(4, _WORKERS // 2))


def set_workers(count: int) -> None:
    """New pool size (performance settings). Work already queued finishes on the old pool."""
    global _EXECUTOR, _URGENT, _WORKERS
    with _GUARD:
        count = max(1, int(count))
        if count == _WORKERS:
            return
        _WORKERS = count
        old_exec, _EXECUTOR = _EXECUTOR, None
        old_urgent, _URGENT = _URGENT, None
    if old_exec:
        old_exec.shutdown(wait=False)
    if old_urgent:
        old_urgent.shutdown(wait=False)


def _urgent() -> ThreadPoolExecutor:
    global _URGENT
    if _URGENT is None:  # caller holds _GUARD
        _URGENT = ThreadPoolExecutor(max_workers=_urgent_workers(), thread_name_prefix="nd2-prepare-urgent")
    return _URGENT


def _flush_updates() -> None:
    from nd2utils import store

    with _FLUSH_LOCK:
        global _FLUSH_TIMER
        if _FLUSH_TIMER is not None:
            _FLUSH_TIMER.cancel()
            _FLUSH_TIMER = None
        if not _PENDING_UPDATES:
            return
        batch = dict(_PENDING_UPDATES)
        _PENDING_UPDATES.clear()
    store.patch_files(batch)


def _queue_update(file_id: str, fields: dict[str, Any]) -> None:
    global _FLUSH_TIMER
    flush_now = False
    with _FLUSH_LOCK:
        _PENDING_UPDATES[file_id] = fields
        if len(_PENDING_UPDATES) >= 16:
            flush_now = True
        elif _FLUSH_TIMER is None:
            _FLUSH_TIMER = Timer(0.25, _flush_updates)
            _FLUSH_TIMER.daemon = True
            _FLUSH_TIMER.start()
    if flush_now:
        _flush_updates()


def shutdown() -> None:
    global _EXECUTOR, _URGENT
    _flush_updates()
    with _GUARD:
        executors = [_EXECUTOR, _URGENT]
        _EXECUTOR = _URGENT = None
        _QUEUED.clear()
        _AGAIN.clear()
    for executor in executors:
        if executor:
            executor.shutdown(wait=False, cancel_futures=True)


def _file_lock(file_id: str) -> RLock:
    with _GUARD:
        return _FILE_LOCKS.setdefault(file_id, RLock())


def _path(file_id: str, kind: str, coords: tuple[int, int, int] = DEFAULT) -> Path:
    t, z, p = coords
    ext = "json" if kind == "autoscale" else "bin.gz"
    return settings.cache_dir / file_id / f"{kind}_{t}_{z}_{p}.{ext}"


def is_prepared(file_id: str) -> bool:
    return all(_path(file_id, kind).is_file() for kind in _KINDS)


# --- building ---------------------------------------------------------------


def _limits(planes: list[np.ndarray], channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for i, plane in enumerate(planes):
        meta = channels[i] if i < len(channels) else {}
        lo, hi = autoscale_limits(plane)
        file_max = meta.get("lut_max")
        if file_max:
            # Same rule as the viewer: the stored LUT is often on a 16-bit scale for 12-bit data.
            hi = max(min(hi, float(file_max)), lo + 1.0)
        min_pct = float(meta.get("min_pct") if meta.get("min_pct") is not None else 0.0)
        max_pct = float(meta.get("max_pct") if meta.get("max_pct") is not None else 100.0)
        span = max(hi - lo, 1.0)
        eff_min = lo + (min_pct / 100.0) * span
        eff_max = max(eff_min + 1e-3, lo + (max_pct / 100.0) * span)
        out.append(
            {
                "index": i,
                "name": meta.get("name"),
                "min": eff_min,
                "max": eff_max,
                "raw_min": lo,
                "raw_max": hi,
                "gamma": float(meta.get("lut_gamma") or 1.0),
                "brightness": float(meta.get("brightness") if meta.get("brightness") is not None else 1.0),
                "min_pct": min_pct,
                "max_pct": max_pct,
                "color": meta.get("color"),
            }
        )
    return out


def _shrink(plane: np.ndarray, edge: int = DISPLAY_EDGE) -> np.ndarray:
    """Block-average a plane until its long side is at most `edge` (a few edge pixels may drop)."""
    if plane.ndim != 2:
        return plane
    h, w = plane.shape
    f = math.ceil(max(h, w) / edge)
    if f <= 1:
        return plane
    hh, ww = h // f * f, w // f * f
    return np.asarray(plane[:hh, :ww]).reshape(hh // f, f, ww // f, f).mean(axis=(1, 3), dtype=np.float32)


def _display_planes(
    planes: list[np.ndarray], channels: list[dict[str, Any]], limits: list[dict[str, Any]]
) -> tuple[list[np.ndarray], bytes]:
    mapped = []
    for plane, lim in zip(planes, limits):
        span = max(lim["max"] - lim["min"], 1e-6)
        y = np.clip((np.asarray(_shrink(plane), dtype=np.float32) - lim["min"]) / span, 0.0, 1.0)
        gamma = lim["gamma"] if lim["gamma"] > 0 else 1.0
        if abs(gamma - 1.0) > 1e-6:
            y = np.power(y, 1.0 / gamma)
        brightness = float(lim.get("brightness") if lim.get("brightness") is not None else 1.0)
        if abs(brightness - 1.0) > 1e-6:
            y = np.clip(y * max(0.0, brightness), 0.0, 1.0)
        mapped.append((y * 255.0 + 0.5).astype(np.uint8))
    # Already contrast-mapped: the viewer displays 0..255 linearly.
    meta = [{**(channels[i] if i < len(channels) else {}), "suggested_min": 0, "suggested_max": 255} for i in range(len(mapped))]
    return mapped, pack_planes(mapped, meta)


def _display_bytes(planes: list[np.ndarray], channels: list[dict[str, Any]], limits: list[dict[str, Any]]) -> bytes:
    return _display_planes(planes, channels, limits)[1]


def _thumb_from_planes(
    planes: list[np.ndarray],
    channels: list[dict[str, Any]],
    colors_fallback: list[tuple[int, int, int]] | None = None,
) -> bytes:
    """Downsample each 2D channel plane to <= THUMB_EDGE *before* RGB compositing (64x faster)."""
    from PIL import Image

    if not planes:
        buf = BytesIO()
        Image.new("RGB", (1, 1)).save(buf, format="JPEG", quality=82)
        return buf.getvalue()
    h0, w0 = planes[0].shape[-2], planes[0].shape[-1]
    step = max(1, math.ceil(max(h0, w0) / THUMB_EDGE))
    small0 = planes[0][::step, ::step]
    sh, sw = small0.shape
    acc = np.zeros((sh, sw, 3), dtype=np.float32)
    for i, plane in enumerate(planes):
        meta = channels[i] if i < len(channels) else {}
        if meta.get("visible") is False:
            continue
        fallback = colors_fallback[i] if colors_fallback and i < len(colors_fallback) else (255, 255, 255)
        color = meta.get("color") or fallback
        small = small0 if i == 0 else plane[::step, ::step]
        acc += small[..., None].astype(np.float32) * (np.asarray(color, dtype=np.float32) / 255.0)
    img = Image.fromarray(np.clip(acc, 0, 255).astype(np.uint8), "RGB")
    if max(img.size) > THUMB_EDGE:
        img.thumbnail((THUMB_EDGE, THUMB_EDGE))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=82)
    return buf.getvalue()


def _build(rec: dict[str, Any], handle: OpenNd2, coords: tuple[int, int, int]) -> dict[str, Any]:
    t, z, p = coords
    planes, _ = extract_channels(handle, t=t, z=z, p=p)
    channels = rec.get("channels") or []
    limits = _limits(planes, channels)
    mapped, packed = _display_planes(planes, channels, limits)
    return {
        "display": gzip.compress(packed, compresslevel=3),
        "autoscale": {"channels": limits},
        "thumb": _thumb_from_planes(mapped, channels),
    }


def is_slide(rec: dict[str, Any]) -> bool:
    return rec.get("format") in ("ome-tiff", "tiff", "mrxs") and not rec.get("cropped") and not rec.get("merged")


def ensure_slide(file_id: str, source: Path) -> ometiff.Slide:
    """The slide handle, with virtual pyramid levels built first when the file lacks them."""
    slide = ometiff.open_slide(source, file_id)
    if not ometiff.needs_pyramid(slide):
        return slide
    with _file_lock(file_id):
        slide = ometiff.open_slide(source, file_id)
        if ometiff.needs_pyramid(slide) and not ometiff.pyramid_ready(file_id):
            ometiff.build_pyramid(source, file_id)
            slide = ometiff.open_slide(source, file_id)
    return slide


def _slide_limits(planes: list[np.ndarray], channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Like _limits, but sparse channels (whole slides: mostly empty background) take their
    white point from the foreground, otherwise faint noise in a near-empty channel is blown up."""
    limits = _limits(planes, channels)
    for lim, plane in zip(limits, planes):
        fg = plane[plane > plane.min()]
        if 0 < fg.size < plane.size * 0.5:
            hi = float(np.percentile(fg, 99.9))
            lim["max"] = max(hi, lim["min"] + 1.0)
    return limits


def _build_slide(rec: dict[str, Any], slide: ometiff.Slide, coords: tuple[int, int, int]) -> dict[str, Any]:
    t, z, _ = coords
    planes = ometiff.overview_planes(slide, t=t, z=z)
    channels = rec.get("channels") or []
    limits = _slide_limits(planes, channels)
    if slide.mirax:
        # Preserve the scanner's RGB balance instead of stretching each component independently.
        for limit in limits:
            limit.update(min=0, max=255, raw_min=0, raw_max=255)
    mapped, packed = _display_planes(planes, channels, limits)
    return {
        "display": gzip.compress(packed, compresslevel=3),
        "autoscale": {"channels": limits},
        "thumb": _thumb_from_planes(mapped, channels),
    }


def _build_any(rec: dict[str, Any], file_id: str, source: Path, coords: tuple[int, int, int]) -> dict[str, Any]:
    if is_slide(rec):
        return _build_slide(rec, ensure_slide(file_id, source), coords)
    return _build(rec, open_nd2(source), coords)


def raw_plane(rec: dict[str, Any], source: Path, coords: tuple[int, int, int]) -> bytes:
    """Raw channels (native bit depth) for the detailed view, gzip-compressed for transfer.

    Slides are far too large for one plane: they get their overview level instead."""
    t, z, p = coords
    if is_slide(rec):
        slide = ometiff.open_slide(source, rec.get("id"))
        planes = [ometiff.wire_dtype(plane) for plane in ometiff.overview_planes(slide, t=t, z=z)]
    else:
        planes, _ = extract_channels(open_nd2(source), t=t, z=z, p=p)
    return gzip.compress(pack_planes(planes, rec.get("channels") or []), compresslevel=1)


def _store(file_id: str, built: dict[str, Any]) -> None:
    folder = settings.cache_dir / file_id
    folder.mkdir(parents=True, exist_ok=True)
    for kind in _KINDS:
        path = _path(file_id, kind)
        tmp = path.with_name(path.name + ".tmp")
        if kind == "autoscale":
            tmp.write_text(json.dumps(built[kind]), encoding="utf-8")
        else:
            tmp.write_bytes(built[kind])
        tmp.replace(path)
    thumb_path = folder / THUMB_NAME
    if built.get("thumb") is not None:
        tmp = thumb_path.with_name(THUMB_NAME + ".tmp")
        tmp.write_bytes(built["thumb"])
        tmp.replace(thumb_path)
    else:
        thumb_path.unlink(missing_ok=True)  # derived from the display data


THUMB_NAME = "thumb.jpg"
THUMB_EDGE = 256


def _unpack_display(raw: bytes) -> tuple[list[np.ndarray], list[tuple[int, int, int]]]:
    """8-bit planes and colours from the packed display data (see nd2io.pack_planes)."""
    n = int.from_bytes(raw[6:8], "little")
    h = int.from_bytes(raw[8:12], "little")
    w = int.from_bytes(raw[12:16], "little")
    offset = 20
    planes, colors = [], []
    for _ in range(n):
        offset += 32
        colors.append((raw[offset], raw[offset + 1], raw[offset + 2]))
        offset += 12
        planes.append(np.frombuffer(raw, dtype=np.uint8, count=h * w, offset=offset).reshape(h, w))
        offset += h * w
    return planes, colors


def thumbnail(file_id: str, rec: dict[str, Any]) -> bytes:
    """Small JPEG of the workspace preview (folder view), built from the display cache once.
    Raises Pending while the file is still being prepared."""
    path = settings.cache_dir / file_id / THUMB_NAME
    try:
        return path.read_bytes()
    except OSError:
        pass
    try:
        raw = gzip.decompress(_read(file_id, "display"))
    except (OSError, json.JSONDecodeError):
        prioritize(file_id)
        raise Pending(file_id)
    planes, colors = _unpack_display(raw)
    body = _thumb_from_planes(planes, rec.get("channels") or [], colors)
    tmp = path.with_name(path.name + ".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(body)
    tmp.replace(path)
    return body


def _read(file_id: str, kind: str) -> Any:
    path = _path(file_id, kind)
    if kind == "autoscale":
        return json.loads(path.read_text(encoding="utf-8"))
    return path.read_bytes()


def get(
    file_id: str,
    rec: dict[str, Any],
    source: Path,
    kind: str,
    coords: tuple[int, int, int],
    *,
    wait: bool = True,
) -> Any:
    """Gzip bytes for 'display'/'plane', a dict for 'autoscale'.

    With `wait=False` an unprepared file raises Pending (after moving it to the front of
    the queue) instead of building it on the calling request thread."""
    if kind == "plane":
        return raw_plane(rec, source, coords)
    if coords != DEFAULT:
        return _build_any(rec, file_id, source, coords)[kind]
    try:
        return _read(file_id, kind)
    except (OSError, json.JSONDecodeError):
        pass
    if not wait:
        prioritize(file_id)
        raise Pending(file_id)
    # Not prepared yet (queued, or cache removed): build it now, once, and keep it.
    with _file_lock(file_id):
        if is_prepared(file_id):
            return _read(file_id, kind)
        built = _build_any(rec, file_id, source, DEFAULT)
        _store(file_id, built)
        return built[kind]


# --- queue ------------------------------------------------------------------


def _run(file_id: str) -> None:
    from nd2utils import store  # local import: store imports nd2io too

    try:
        rec = store.index_get(file_id)
        if not rec:
            return
        owner = rec.get(store.OWNER_FIELD) or ""
        built = False
        if not is_prepared(file_id):
            source = store.source_path(file_id)
            with _file_lock(file_id):
                if not is_prepared(file_id):
                    if is_slide(rec):
                        _store(file_id, _build_any(rec, file_id, source, DEFAULT))
                    else:
                        with open_uncached(source) as handle:
                            _store(file_id, _build(rec, handle, DEFAULT))
                    built = True
        current = store.index_get(file_id)
        if current is None:
            # Deleted while we were working.
            shutil.rmtree(settings.cache_dir / file_id, ignore_errors=True)
            return
        if built or current.get("prepare") != "ready" or not current.get("prepared_at"):
            # prepared_at versions the browsers' cached previews: bump it only when the
            # cache really changed (not when a moved/transferred file is re-checked).
            _queue_update(file_id, {"prepare": "ready", "prepared_at": round(time.time(), 3)})
    except Exception:
        log.exception("Preparing %s failed", file_id)
        rec = store.index_get(file_id)
        if rec:
            _queue_update(file_id, {"prepare": "error"})
    finally:
        with _GUARD:
            _QUEUED.pop(file_id, None)
            again = file_id in _AGAIN
            _AGAIN.discard(file_id)
        if again:
            schedule(file_id)


def prioritize(file_id: str) -> None:
    """Someone is waiting for this file: prepare it next, ahead of the import backlog."""
    with _GUARD:
        future = _QUEUED.get(file_id)
        if future is not None:
            if future.running() or future.done() or not future.cancel():
                return  # being prepared right now (or just finished)
        _QUEUED[file_id] = _urgent().submit(_run, file_id)


def schedule(file_id: str, *, again: bool = False) -> None:
    """Queue `file_id`; with `again`, a file that is being prepared right now runs once more."""
    executor = _executor()
    with _GUARD:
        if file_id in _QUEUED:
            if again:
                _AGAIN.add(file_id)
            return
        _QUEUED[file_id] = executor.submit(_run, file_id)


def rebuild(file_ids: list[str]) -> int:
    """Drop the prepared previews of these files and prepare them again in the background.

    Slide pyramid levels are kept: they are derived from the unchanged source and written
    atomically, and rebuilding them can take minutes. Returns the number of files queued."""
    from nd2utils import slide_render, store

    index = dict(store.index_items())
    ids = [file_id for file_id in dict.fromkeys(file_ids) if file_id in index]
    for file_id in ids:
        with _file_lock(file_id):
            for kind in _KINDS:
                _path(file_id, kind).unlink(missing_ok=True)
        slide_render.forget(file_id)
    store.patch_files({file_id: {"prepare": "pending"} for file_id in ids})
    for file_id in ids:
        schedule(file_id, again=True)
    return len(ids)


def schedule_missing() -> int:
    """Queue every file that is not prepared yet (e.g. imported by an older version)."""
    from nd2utils import store

    count = 0
    stamps: dict[str, dict[str, Any]] = {}
    for file_id, rec in store.index_items():
        if rec.get("prepare") != "ready" or not is_prepared(file_id):
            schedule(file_id)
            count += 1
        elif not rec.get("prepared_at"):
            # Prepared by a version without cache versions: the files' age is the version.
            stamps[file_id] = {"prepared_at": round(_path(file_id, "display").stat().st_mtime, 3)}
    if stamps:
        store.patch_files(stamps)
    return count


def _optics_of(file_id: str, rec: dict[str, Any]) -> dict[str, Any]:
    """zoom / calibrated for a record imported before v1.1 recorded them (metadata only)."""
    voxel = rec.get("voxel_um") or [1.0]
    out: dict[str, Any] = {"zoom": rec.get("zoom"), "calibrated": bool(voxel and float(voxel[0] or 1.0) != 1.0)}
    source = settings.uploads_dir / file_id / "source.nd2"
    fmt = rec.get("format") or "nd2"
    try:
        if fmt == "nd2" and not rec.get("cropped"):
            import nd2

            with nd2.ND2File(source) as nd:
                ch = (nd.metadata.channels or [None])[0] if nd.metadata else None
                micro = getattr(ch, "microscope", None)
                zoom = getattr(micro, "zoomMagnification", None)
                out["zoom"] = float(zoom) if zoom else None
                volume = getattr(ch, "volume", None)
                if volume is not None and getattr(volume, "axesCalibrated", None):
                    out["calibrated"] = bool(volume.axesCalibrated[0])
        elif fmt == "lif":
            detail = json.loads((settings.uploads_dir / file_id / "detail.json").read_text(encoding="utf-8"))
            raw = (detail.get("text_info") or {}).get("Zoom")
            out["zoom"] = float(raw) if raw else None
    except Exception:
        log.debug("Could not read optics of %s", file_id, exc_info=True)
    return out


# Version of the metadata readers. Records below it are re-read at startup: 2 = TIFF
# descriptions with OME-XML the TIFF library missed, vendor JSON (EVOS), palette colours and
# file-name hints; 3 = CompositeGroupId extraction; 4 = RGB TIFF is_rgb flag; 5 = EVOS
# composite RGB channel mapping; 6 = native blue [0, 0, 255] and accurate LIF/ND2 file LUT limits.
# 7: MIRAX slides are recorded as is_rgb (white balance instead of R/G/B channel lists).
META_REV = 7
_TIFF_FIELDS = (
    "channels",
    "voxel_um",
    "calibrated",
    "objective",
    "magnification",
    "na",
    "instrument",
    "software",
    "acquired",
    "composite_group_id",
    "is_rgb",
    "sizes",
    "axes",
)


def _tiff_metadata(file_id: str, rec: dict[str, Any]) -> dict[str, Any] | None:
    from nd2utils import naming, store

    source = store.source_path(file_id)
    try:
        fresh = ometiff.identify_path(source, file_id, rec.get("name") or "", int(rec.get("size_bytes") or 0), float(rec.get("created_at") or 0))
    except Exception:
        log.debug("Could not re-read TIFF metadata of %s", file_id, exc_info=True)
        return None
    naming.enrich(fresh)
    changes = {k: fresh.get(k) for k in _TIFF_FIELDS}
    if fresh.get("magnification_source"):
        changes["magnification_source"] = fresh["magnification_source"]
    # Keep the user's channel adjustments (visibility, LUT) when only names/colours improve.
    old = rec.get("channels") or []
    if len(old) == len(changes["channels"] or []):
        merged = []
        for prev, new in zip(old, changes["channels"]):
            item = dict(prev)
            if str(prev.get("name") or "").startswith("Channel ") or not prev.get("name"):
                item["name"] = new.get("name")
            if not prev.get("color") or list(prev["color"]) in ([255, 255, 255], [40, 110, 255]):
                item["color"] = new.get("color")
            for key in ("emission_nm", "excitation_nm"):
                item[key] = item.get(key) or new.get(key)
            merged.append(item)
        changes["channels"] = merged
    detail_path = settings.uploads_dir / file_id / "detail.json"
    try:
        detail = json.loads(detail_path.read_text(encoding="utf-8"))
        detail["text_info"] = fresh.get("text_info") or detail.get("text_info")
        detail["metadata"] = fresh.get("metadata") or detail.get("metadata")
        tmp = detail_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(detail, ensure_ascii=False), encoding="utf-8")
        tmp.replace(detail_path)
    except (OSError, json.JSONDecodeError):
        pass
    return changes


def backfill_metadata() -> int:
    """Bring records of older versions up to date (startup, background): zoom / calibration
    (1.1) and the improved TIFF metadata reader (META_REV)."""
    from nd2utils import naming, store

    changes: dict[str, dict[str, Any]] = {}
    requeue: list[str] = []
    count = 0
    for file_id, rec in store.index_items():
        update: dict[str, Any] = {}
        if "calibrated" not in rec:
            update.update(_optics_of(file_id, rec))
        if int(rec.get("meta_rev") or 0) < META_REV:
            if not rec.get("edited"):
                if is_slide(rec):
                    update.update(_tiff_metadata(file_id, rec) or {})
                elif rec.get("format") == "lif":
                    chs = [dict(c) for c in (rec.get("channels") or [])]
                    bits_sig = rec.get("bits_significant")
                    fallback_max = float(2 ** int(bits_sig) - 1) if bits_sig else 255.0
                    changed_ch = False
                    for ch in chs:
                        if ch.get("color") == [40, 110, 255]:
                            ch["color"] = [0, 0, 255]
                            changed_ch = True
                        if ch.get("lut_min") is None:
                            ch["lut_min"] = 0.0
                            changed_ch = True
                        if ch.get("lut_max") is None:
                            ch["lut_max"] = float(ch.get("suggested_max") or fallback_max)
                            changed_ch = True
                    if changed_ch:
                        update["channels"] = chs
                elif rec.get("format") == "nd2" and not rec.get("cropped"):
                    source = settings.uploads_dir / file_id / "source.nd2"
                    if source.is_file():
                        try:
                            import nd2
                            from nd2utils.nd2io import _lut_from_custom

                            with nd2.ND2File(source) as nd:
                                bits_sig = getattr(nd.attributes, "bitsPerComponentSignificant", None)
                                data_max = float(np.iinfo(nd.dtype).max) if np.issubdtype(nd.dtype, np.integer) else 1.0
                                if bits_sig:
                                    data_max = float(2 ** int(bits_sig) - 1)
                                custom = dict(nd.custom_data or {})
                                chs = [dict(c) for c in (rec.get("channels") or [])]
                                lut_guess = _lut_from_custom(custom, len(chs) or 1, data_max)
                                changed_ch = False
                                for idx, ch in enumerate(chs):
                                    vmin, vmax, gamma = lut_guess[idx] if idx < len(lut_guess) else (None, None, 1.0)
                                    if ch.get("suggested_max") is None or float(ch["suggested_max"]) != data_max:
                                        ch["suggested_max"] = data_max
                                        changed_ch = True
                                    if ch.get("lut_min") != vmin or ch.get("lut_max") != vmax or ch.get("lut_gamma") != gamma:
                                        ch["lut_min"] = vmin
                                        ch["lut_max"] = vmax
                                        ch["lut_gamma"] = gamma
                                        changed_ch = True
                                if changed_ch:
                                    update["channels"] = chs
                        except Exception:
                            log.debug("Could not refresh ND2 LUTs for %s", file_id, exc_info=True)
                else:
                    hinted = naming.enrich({k: rec.get(k) for k in ("name", "magnification", "channels", "is_rgb")})
                    if hinted.get("magnification_source"):
                        update["magnification"] = hinted["magnification"]
                        update["magnification_source"] = hinted["magnification_source"]
            update["meta_rev"] = META_REV
            if update.get("channels") is not None and update["channels"] != rec.get("channels"):
                # Thumbnails are coloured from the record: drop them and move the cache
                # version on so browsers fetch the new look.
                (settings.cache_dir / file_id / THUMB_NAME).unlink(missing_ok=True)
                if len(update["channels"]) != len(rec.get("channels") or []):
                    for kind in _KINDS:
                        _path(file_id, kind).unlink(missing_ok=True)
                    requeue.append(file_id)
                if rec.get("prepared_at"):
                    update["prepared_at"] = round(time.time(), 3)
        if update:
            changes[file_id] = update
            count += 1
        if len(changes) >= 200:
            store.patch_files(changes)
            changes = {}
    if changes:
        store.patch_files(changes)
    for fid in requeue:
        if store.index_get(fid) is not None:
            schedule(fid)
    return count


def wait_idle(timeout: float = 60) -> None:
    with _GUARD:
        pending = list(_QUEUED.values())
    if pending:
        wait(pending, timeout=timeout)
    _flush_updates()
