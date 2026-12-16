"""IHC analyses: per-image runs, stored results, statistics, overlays and export.

Per image the result JSON holds the class-free histograms (per compartment, 0.005 OD bins),
the pixel DAB histogram, tissue area and the parameters used; per-cell measurements live in
<file id>.cells.npz beside it. Scores are always recomputed from the histograms with the
current thresholds, so changing thresholds / compartment re-scores without re-detection
(unless the detection itself depends on it, see `needs_rerun`).
"""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import re
import threading
import time
import zipfile
from collections import OrderedDict, deque
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import numpy as np
from scipy import ndimage as ndi
from skimage.measure import find_contours

from nd2utils import analyses, comet, ihc, ihc_regions, jsoncache, ometiff, prepare, store
from nd2utils.config import settings

log = logging.getLogger("nd2utils.ihc_results")

SCORING_KEYS = {"thresholds", "pixel_dab_threshold", "compartment", "tile_px"}
KEY_METRICS = (
    "h_score", "positive_pct", "pct_1plus", "pct_2plus", "pct_3plus", "allred_score", "irs",
    "n_cells", "positive_per_mm2", "cells_per_mm2", "pixel_positive_pct", "pixel_h_score", "tissue_area_mm2",
)
CLASS_NAMES = ("Negative", "1+", "2+", "3+")
MIN_CELLS = 500  # IKWG (Ki-67) / common practice: score at least 500 tumour cells
PREVIEW_MAX_UM = 2000.0
PREVIEW_MAX_UM2 = 1.5e6  # about 1.2 s at 0.5 µm/px

_BG_LOCK = threading.Lock()
_BG: OrderedDict[tuple, ihc.Tissue] = OrderedDict()
_DENSITY: OrderedDict[tuple, ihc.Density] = OrderedDict()
_INK: OrderedDict[tuple, np.ndarray | None] = OrderedDict()

# Slide regions read for previews: tuning re-reads the same overview and region many times.
_READ_LOCK = threading.Lock()
_READS: OrderedDict[tuple, np.ndarray] = OrderedDict()
READ_CACHE_BYTES = 192 * 1024 * 1024


# --- sources ---------------------------------------------------------------------------


def effective_um(file_rec: dict[str, Any], params: ihc.IhcParams) -> float:
    if params.um_per_px_override and params.um_per_px_override > 0:
        return float(params.um_per_px_override)
    return float(analyses.um_per_px(file_rec) or 0.0)


def open_source(file_id: str, file_rec: dict[str, Any], params: ihc.IhcParams, cache: bool = False) -> ihc.Source:
    um = effective_um(file_rec, params)
    if prepare.is_slide(file_rec):
        slide = ometiff.open_slide(store.source_path(file_id), file_id)
        if slide.n_channels < 3:
            raise ValueError("IHC analysis needs an RGB brightfield image.")
        src = ihc.slide_source(slide, um)
        if cache:
            src.read = _cached_read(file_id, src.read)
        return src
    planes = analyses.load_planes(file_id, file_rec, cache=cache)
    if len(planes) < 3:
        raise ValueError("IHC analysis needs an RGB brightfield image.")
    return ihc.array_source(planes, um)


def _cached_read(file_id: str, read: Callable[..., np.ndarray]) -> Callable[..., np.ndarray]:
    try:
        st = store.source_path(file_id).stat()
    except OSError:
        return read

    def cached(*region) -> np.ndarray:
        key = (file_id, st.st_mtime_ns, st.st_size, *region)
        with _READ_LOCK:
            hit = _READS.get(key)
            if hit is not None:
                _READS.move_to_end(key)
                return hit
        rgb = read(*region)
        rgb.setflags(write=False)
        with _READ_LOCK:
            _READS[key] = rgb
            while len(_READS) > 1 and sum(a.nbytes for a in _READS.values()) > READ_CACHE_BYTES:
                _READS.popitem(last=False)
        return rgb

    return cached


def _remember(cache: OrderedDict, key: tuple | None, keep: int, make: Callable[[], Any]) -> Any:
    if key is None:
        return make()
    with _BG_LOCK:
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
    val = make()
    with _BG_LOCK:
        cache[key] = val
        while len(cache) > keep:
            cache.popitem(last=False)
    return val


def _tissue(file_id: str, src: ihc.Source, params: ihc.IhcParams) -> ihc.Tissue:
    """Tissue of an image, cached per file and tissue settings. The density map it is cut from is
    kept for the last image, so trying another threshold does not read the slide again."""
    try:
        st = store.source_path(file_id).stat()
        key = (file_id, st.st_mtime_ns, tuple(params.background or ()), src.um_per_px)
    except OSError:
        key = None

    def find() -> ihc.Tissue:
        density = _remember(_DENSITY, key, 1, lambda: ihc.tissue_density(src, params))
        ink = _remember(_INK, key and (*key, params.ink_od), 2, lambda: ihc.find_ink(density, params)) if params.exclude_ink else None
        return ihc.find_tissue(density, params, ink)

    return _remember(_BG, key and (*key, params.tissue_od, params.tissue_min_area_um2, params.exclude_ink and params.ink_od), 8, find)


# --- results ---------------------------------------------------------------------------


def cells_path(analysis_id: str, file_id: str) -> Path:
    return analyses._dir(analysis_id) / f"{file_id}.cells.npz"  # noqa: SLF001


def _signature(p: ihc.IhcParams) -> dict[str, Any]:
    d = p.to_dict()
    for k in SCORING_KEYS:
        d.pop(k, None)
    d["detect_channel"] = ihc.detect_mode(p)
    return d


def needs_rerun(res: dict[str, Any] | None, params: ihc.IhcParams) -> bool:
    if not res or res.get("error"):
        return True
    return _signature(ihc.IhcParams.from_dict(res.get("params"))) != _signature(params)


def image_score(res: dict[str, Any], params: ihc.IhcParams) -> dict[str, Any]:
    hist = (res.get("hist") or {}).get(params.compartment) or [0] * ihc.N_BINS
    return ihc.score(hist, params.thresholds, res.get("tissue_area_mm2") or 0.0, res.get("pixel_hist"), params.pixel_dab_threshold)


def prepare_job(rec: dict[str, Any], file_id: str, file_rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "analysis_id": rec["id"],
        "file_id": file_id,
        "file_rec": file_rec,
        "params_dict": analyses.file_params(rec, file_id).to_dict(),
        "regions": read_regions(rec["id"], file_id),
        "name": file_rec.get("name"),
    }


def _use_data_dir(data_dir_str: str) -> None:
    data_dir = Path(data_dir_str)
    if settings.data_dir != data_dir:
        settings.data_dir = data_dir


def _store_cells(job: dict[str, Any], src: ihc.Source, res: dict[str, Any]) -> dict[str, Any]:
    """Write the per-cell table beside the result; returns the JSON part."""
    cells = res.pop("cells")
    path = cells_path(job["analysis_id"], job["file_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "wb") as fh:
        np.savez_compressed(fh, **cells)
    tmp.replace(path)
    res.update({"n_detected": int(len(cells["x_um"])), "image_um_per_px": src.um_per_px,
                "width_um": src.width * src.um_per_px, "height_um": src.height * src.um_per_px, "error": None})
    return res


def compute_job(data_dir_str: str, job: dict[str, Any]) -> dict[str, Any]:
    """A whole image in one go (safe for spawned worker processes)."""
    _use_data_dir(data_dir_str)
    params = ihc.IhcParams.from_dict(job["params_dict"])
    try:
        src = open_source(job["file_id"], job["file_rec"], params)
        return _store_cells(job, src, ihc.analyze(src, params, regions=job.get("regions")))
    except Exception as exc:
        log.warning("IHC analysis of %s failed: %s", job["file_id"], exc)
        return {"error": str(exc)}


def plan_job(data_dir_str: str, job: dict[str, Any]) -> ihc.Plan | dict[str, Any]:
    """Worker: find the tissue of a slide and the tiles to analyse. An image of a single tile
    (e.g. one field saved as TIFF) is finished right here."""
    _use_data_dir(data_dir_str)
    params = ihc.IhcParams.from_dict(job["params_dict"])
    src = open_source(job["file_id"], job["file_rec"], params)
    plan = ihc.plan_tiles(src, params, regions=job.get("regions"))
    if len(plan.tiles) > 1:
        return plan
    return _store_cells(job, src, ihc.merge_tiles([ihc.run_tile(src, params, plan, t) for t in plan.tiles], plan, params))


def tile_job(data_dir_str: str, job: dict[str, Any], plan: ihc.Plan, tile: ihc.Tile) -> dict[str, Any]:
    """Worker: one tile. `plan` comes without its tile list."""
    _use_data_dir(data_dir_str)
    params = ihc.IhcParams.from_dict(job["params_dict"])
    return ihc.run_tile(open_source(job["file_id"], job["file_rec"], params), params, plan, tile)


def has_slide(file_recs: list[dict[str, Any] | None]) -> bool:
    return any(f is not None and prepare.is_slide(f) for f in file_recs)


def run_batch(rec: dict[str, Any], file_recs: dict[str, dict[str, Any]], submit: Callable[..., Future], workers: Callable[[], int],
              progress: Callable[[float], None], file_done: Callable[[str], None], stopped: Callable[[], bool]) -> None:
    """Analyse images with slides split into tiles over the worker processes.

    Only a few jobs are handed to the pool at a time, so stopping takes effect within a tile and
    analyses of other users get their turn. Slides are planned one after the other, as workers
    become free. Nothing is stored for an image that was stopped halfway."""
    data_dir = str(settings.data_dir)
    jobs = {fid: prepare_job(rec, fid, f) for fid, f in file_recs.items()}
    todo = deque(jobs)
    tiles: deque[tuple[str, int]] = deque()
    plans: dict[str, ihc.Plan] = {}
    heads: dict[str, ihc.Plan] = {}  # the plan without its tiles, sent along with each tile
    parts: dict[str, dict[int, dict[str, Any]]] = {}
    active: dict[Future, tuple[str, int | None]] = {}
    finished = 0

    def finish(fid: str, res: dict[str, Any]) -> None:
        nonlocal finished
        for d in (plans, heads, parts):
            d.pop(fid, None)
        finish_job(rec["id"], jobs[fid], res)
        finished += 1
        file_done(fid)

    def merge(fid: str) -> dict[str, Any]:
        params = ihc.IhcParams.from_dict(jobs[fid]["params_dict"])
        res = ihc.merge_tiles([parts[fid][i] for i in sorted(parts[fid])], plans[fid], params)
        return _store_cells(jobs[fid], open_source(fid, file_recs[fid], params), res)

    try:
        while (todo or tiles or active) and not stopped():
            while len(active) < workers() * 2 and (tiles or todo):
                if tiles:
                    fid, i = tiles.popleft()
                    if fid in plans:  # not failed meanwhile
                        active[submit(tile_job, data_dir, jobs[fid], heads[fid], plans[fid].tiles[i])] = (fid, i)
                else:
                    fid = todo.popleft()
                    active[submit(plan_job if prepare.is_slide(file_recs[fid]) else compute_job, data_dir, jobs[fid])] = (fid, None)
            done, _ = wait(active, timeout=0.25, return_when=FIRST_COMPLETED)
            for fut in done:
                fid, i = active.pop(fut)
                if i is not None and fid not in plans:
                    continue
                try:
                    res = fut.result()
                    if i is not None:
                        parts[fid][i] = res
                    elif isinstance(res, ihc.Plan):
                        plans[fid], parts[fid] = res, {}
                        heads[fid] = replace(res, tiles=[])
                        tiles.extend((fid, k) for k in range(len(res.tiles)))
                    else:
                        finish(fid, res)
                        continue
                    if len(parts[fid]) == len(plans[fid].tiles):
                        finish(fid, merge(fid))
                except Exception as exc:
                    if stopped():
                        break
                    log.warning("IHC analysis of %s failed: %s", fid, exc)
                    finish(fid, {"error": str(exc) or type(exc).__name__})
            if done:
                running = sum(len(parts[f]) / len(plans[f].tiles) for f in plans)
                progress((finished + running) / len(jobs))
    finally:
        for fut in active:
            fut.cancel()


def finish_job(analysis_id: str, job: dict[str, Any], res: dict[str, Any]) -> None:
    file_id = job["file_id"]
    file_rec = job["file_rec"]
    res.update({
        "file_id": file_id,
        "name": job["name"],
        "folder": file_rec.get("folder") or "",
        "params": job["params_dict"],
        "analyzed_at": time.time(),
        "region_key": ihc_regions.key(job.get("regions") or []),
    })
    with _REGION_LOCK:
        analyses._write_result(analysis_id, file_id, res)  # noqa: SLF001
        regions = read_regions(analysis_id, file_id)
        if regions:
            _write_regions(analysis_id, file_id, regions, file_rec)
    for stale in analyses._dir(analysis_id).glob(f"{file_id}.ihc*.png"):  # noqa: SLF001
        stale.unlink(missing_ok=True)


def run_one(rec: dict[str, Any], file_id: str, file_rec: dict[str, Any]) -> None:
    job = prepare_job(rec, file_id, file_rec)
    finish_job(rec["id"], job, compute_job(str(settings.data_dir), job))


# --- regions ---------------------------------------------------------------------------

_REGION_LOCK = threading.RLock()


def regions_path(analysis_id: str, file_id: str) -> Path:
    return analyses._dir(analysis_id) / f"{file_id}.regions.json"  # noqa: SLF001


def read_regions(analysis_id: str, file_id: str) -> list[ihc_regions.Region]:
    return jsoncache.read(regions_path(analysis_id, file_id), dict).get("regions") or []


def _write_regions(analysis_id: str, file_id: str, regions: list[ihc_regions.Region], file_rec: dict[str, Any]) -> None:
    """Store the regions together with the histograms of the cells inside them."""
    data: dict[str, Any] = {"regions": regions}
    res = analyses.read_result(analysis_id, file_id)
    cells = load_cells(analysis_id, file_id) if res and not res.get("error") else None
    if res and cells:
        keep = ihc_regions.inside(regions, cells["x_um"], cells["y_um"])
        measured = res.get("region") if res.get("region_key") == ihc_regions.key(regions) else None
        if measured:
            area = measured["tissue_area_mm2"]
        else:
            params = ihc.IhcParams.from_dict(res.get("params"))
            tissue = _tissue(file_id, open_source(file_id, file_rec, params, cache=True), params)
            area = float((tissue.mask & ihc_regions.raster(regions, tissue.mask.shape, tissue.um)).sum()) * tissue.um**2 / 1e6
        data["scored"] = {
            "analyzed_at": res.get("analyzed_at"),
            "hist": {c: ihc._hist(cells[c][keep]).tolist() for c in ihc.COMPARTMENTS},  # noqa: SLF001
            "tissue_area_mm2": area,
            # Pixels are not stored: their metrics need a run with these regions.
            "pixel_hist": measured["pixel_hist"] if measured else None,
        }
    path = regions_path(analysis_id, file_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    jsoncache.write(path, data)


def set_regions(rec: dict[str, Any], owner_id: str, file_id: str, raw: Any) -> list[ihc_regions.Region]:
    """Replace the regions of an image and re-score it."""
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    regions = ihc_regions.parse(raw)
    with _REGION_LOCK:
        if regions:
            _write_regions(rec["id"], file_id, regions, file_rec)
        else:
            path = regions_path(rec["id"], file_id)
            path.unlink(missing_ok=True)
            jsoncache.forget(path)
    return regions


def read_scored(analysis_id: str, file_id: str) -> dict[str, Any] | None:
    """Stored result, with the histograms and area of the regions drawn by hand, if any."""
    res = analyses.read_result(analysis_id, file_id)
    if res is None or res.get("error"):
        return res
    scored = jsoncache.read(regions_path(analysis_id, file_id), dict).get("scored")
    if scored and scored.get("analyzed_at") == res.get("analyzed_at"):
        res.update({k: scored[k] for k in ("hist", "tissue_area_mm2", "pixel_hist")})
    return res


def counted_cells(analysis_id: str, file_id: str) -> dict[str, np.ndarray] | None:
    """Stored cells inside the regions drawn by hand (all cells without regions)."""
    cells = load_cells(analysis_id, file_id)
    regions = read_regions(analysis_id, file_id)
    if not cells or not regions:
        return cells
    keep = ihc_regions.inside(regions, cells["x_um"], cells["y_um"])
    return {k: v[keep] for k, v in cells.items()}


def region_tissue(analysis_id: str | None, file_id: str, tissue: ihc.Tissue) -> np.ndarray:
    """Tissue mask limited to the regions drawn by hand."""
    region = ihc_regions.raster(read_regions(analysis_id, file_id), tissue.mask.shape, tissue.um) if analysis_id else None
    return tissue.mask if region is None else tissue.mask & region


def result_view(rec: dict[str, Any], file_id: str) -> dict[str, Any] | None:
    """Stored result for the UI, scored with the current parameters."""
    res = read_scored(rec["id"], file_id)
    if res is None:
        return None
    params = analyses.file_params(rec, file_id)
    out = {k: v for k, v in res.items() if k not in ("hist", "pixel_hist", "region", "region_key")}
    if not res.get("error"):
        out["summary"] = image_score(res, params)
        # Histograms of every compartment: the browser re-scores while thresholds are dragged.
        out["hists"], out["pixel_hist"] = res.get("hist"), res.get("pixel_hist")
        out["needs_rerun"] = needs_rerun(res, params)
    return out


# --- preview ---------------------------------------------------------------------------


def _jpeg_data_url(rgb: np.ndarray) -> str:
    """For display only (PNG of a noisy brightfield region is ten times larger and slower)."""
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(rgb).save(buf, format="JPEG", quality=92, subsampling=0)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _b64(a: np.ndarray, dtype: str) -> str:
    """A typed array for the browser (little-endian, base64)."""
    return base64.b64encode(np.ascontiguousarray(a, dtype=dtype).tobytes()).decode("ascii")


def _outline(labels: np.ndarray, at: np.ndarray) -> dict[str, str]:
    """Boundary pixels as (gap to the previous pixel, cell number); gaps compress well."""
    idx = np.flatnonzero(at)
    return {"gaps": _b64(np.diff(idx, prepend=0), "<u4"), "cells": _b64(labels.ravel()[idx] - 1, "<u4")}


def _default_region(src: ihc.Source, mask: np.ndarray, ov_um: float, size_um: float) -> list[float]:
    w_um, h_um = src.width * src.um_per_px, src.height * src.um_per_px
    if w_um <= size_um and h_um <= size_um:
        return [0.0, 0.0, w_um, h_um]
    k = max(1, int(size_um / ov_um / 16))  # a sixteenth of the region is precise enough
    coarse = mask[::k, ::k].astype(np.float32)
    if coarse.any():
        # Where tissue fills the region best, closest to the tissue centroid.
        share = ndi.uniform_filter(coarse, max(1, round(size_um / ov_um / k)), mode="constant")
        cy, cx = (v.mean() for v in np.nonzero(coarse))
        ys, xs = np.nonzero(share >= 0.95 * share.max())
        i = int(np.argmin((xs - cx) ** 2 + (ys - cy) ** 2))
        cx_um, cy_um = (xs[i] + 0.5) * k * ov_um, (ys[i] + 0.5) * k * ov_um
    else:
        cx_um, cy_um = w_um / 2, h_um / 2
    rw, rh = min(size_um, w_um), min(size_um, h_um)
    x = float(np.clip(cx_um - rw / 2, 0, w_um - rw))
    y = float(np.clip(cy_um - rh / 2, 0, h_um - rh))
    return [x, y, rw, rh]


def compute_preview(rec: dict[str, Any], file_id: str, file_rec: dict[str, Any], params: ihc.IhcParams,
                    region: list[float] | None = None, cache: bool = True, image: bool = True) -> dict[str, Any]:
    """Detect cells in one region (µm: x, y, w, h; default ~500 µm around the tissue centre, or
    the whole image if it is small): the image (unless the viewer has it), cell outlines and
    per-cell values."""
    src = open_source(file_id, file_rec, params, cache=cache)
    if src.um_per_px <= 0:
        raise ValueError("IHC analysis needs a calibrated image (µm per pixel). Set µm/px in the parameters.")
    tissue = _tissue(file_id, src, params)
    regions = read_regions(rec["id"], file_id)
    w_um, h_um = src.width * src.um_per_px, src.height * src.um_per_px
    if region and len(region) == 4:
        x, y, rw, rh = (float(v) for v in region)
        rw, rh = max(10.0, min(rw, PREVIEW_MAX_UM)), max(10.0, min(rh, PREVIEW_MAX_UM))
        x, y = float(np.clip(x, 0, max(0.0, w_um - rw))), float(np.clip(y, 0, max(0.0, h_um - rh)))
        reg = [x, y, min(rw, w_um), min(rh, h_um)]
        if reg[2] * reg[3] > PREVIEW_MAX_UM2:
            raise ValueError("The region is too large for a preview.")
    else:
        reg = _default_region(src, region_tissue(rec["id"], file_id, tissue), tissue.um, 500.0)
    r = ihc.preview_region(src, params, *reg, tissue=tissue, regions=regions)
    nuclei = ihc.boundaries(r["nuclei"])
    cells = r["cells"]
    return {
        "region_um": r["region_um"],
        "image_size_um": [w_um, h_um],
        "view_um_per_px": r["um_per_px"],
        "background": tissue.background,
        "tissue_od": tissue.od,
        "width": r["rgb"].shape[1],
        "height": r["rgb"].shape[0],
        "image": _jpeg_data_url(r["rgb"]) if image else "",
        # Outlines and measurements instead of a painted overlay: the browser colours the cells and
        # scores them, so thresholds and display options need no new request.
        "nuclei": _outline(r["nuclei"], nuclei),
        "outlines": _outline(r["labels"], ihc.boundaries(r["labels"]) & ~nuclei),
        "bins": {c: _b64(ihc.bins(cells[c]), "<u2") for c in ihc.COMPARTMENTS},
        "cells": {k: _b64(cells[k], "<f4") for k in ihc.CELL_KEYS},
        "hists": {c: r["hist"][c].tolist() for c in ihc.COMPARTMENTS},
        "pixel_hist": r["pixel_hist"].tolist(),
        "tissue_area_mm2": r["tissue_px"] * r["um_per_px"] ** 2 / 1e6,
        "error": None,
    }


# --- statistics ------------------------------------------------------------------------


def summary(rec: dict[str, Any]) -> dict[str, Any]:
    groups_of = rec.get("groups") or {}
    order = list(dict.fromkeys(groups_of.get(fid, "/") for fid in rec["file_ids"]))
    images: list[dict[str, Any]] = []
    pooled: dict[str, list[float]] = {}
    for fid in rec["file_ids"]:
        res = read_scored(rec["id"], fid)
        if not res or res.get("error"):
            continue
        params = analyses.file_params(rec, fid)
        s = image_score(res, params)
        grp = groups_of.get(fid, "/")
        images.append({"file_id": fid, "name": res.get("name"), "group": grp, "needs_rerun": needs_rerun(res, params),
                       "low_cell_count": s["n_cells"] < MIN_CELLS,
                       "tissue_od": res.get("tissue_od") or params.tissue_od or None,
                       "ink_area_mm2": res.get("ink_area_mm2"), **s})
        acc = pooled.setdefault(grp, [0, 0, 0, 0, 0.0])
        for i, k in enumerate(("n_negative", "n_1plus", "n_2plus", "n_3plus")):
            acc[i] += s[k]
        acc[4] += s["tissue_area_mm2"] or 0.0
    groups = []
    for label in order:
        members = [im for im in images if im["group"] == label]
        acc = pooled.get(label, [0, 0, 0, 0, 0.0])
        groups.append({
            "group": label,
            "n": len(members),
            "metrics": {m: comet.describe([im[m] for im in members if im.get(m) is not None]) for m in KEY_METRICS},
            "values": {m: [round(float(im[m]), 3) for im in members if im.get(m) is not None] for m in KEY_METRICS[:3]},
            # Cells of all images pooled (weights images by their cell count).
            "pooled": ihc.score_counts(acc[:4], acc[4]),
        })
    return {"type": "ihc", "groups": groups, "images": images, "total": len(images), "min_cells": MIN_CELLS}


# --- images and overlays ---------------------------------------------------------------


def _overview(rec: dict[str, Any], owner_id: str, file_id: str, max_side: int) -> tuple[np.ndarray, float]:
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    params = analyses.file_params(rec, file_id)
    src = open_source(file_id, file_rec, params, cache=True)
    scale = min(1.0, max_side / max(src.width, src.height))
    rgb = src.read(0, 0, src.width, src.height, scale)
    return rgb, (src.um_per_px / scale if src.um_per_px else 0.0)


def load_cells(analysis_id: str, file_id: str) -> dict[str, np.ndarray] | None:
    try:
        return ihc.load_cells(cells_path(analysis_id, file_id))
    except (OSError, ValueError):
        return None


def overlay_rgb(rec: dict[str, Any], owner_id: str, file_id: str, max_side: int = 2048) -> np.ndarray:
    """Whole-image overview with every counted cell as a dot coloured by class."""
    rgb, ov_um = _overview(rec, owner_id, file_id, max_side)
    rgb = rgb.copy()
    cells = counted_cells(rec["id"], file_id)
    if not cells or not ov_um or not len(cells["x_um"]):
        return rgb
    params = analyses.file_params(rec, file_id)
    cls = ihc.classify(cells[params.compartment], params.thresholds)
    order = np.argsort(cls, kind="stable")  # positives drawn on top
    xs = (cells["x_um"][order] / ov_um).astype(np.int64)
    ys = (cells["y_um"][order] / ov_um).astype(np.int64)
    colors = ihc.CLASS_RGB[cls[order]]
    h, w = rgb.shape[:2]
    r = _dot_radius(ov_um)
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dx * dx + dy * dy <= r * r:
                rgb[np.clip(ys + dy, 0, h - 1), np.clip(xs + dx, 0, w - 1)] = colors
    return rgb


def image_png(rec: dict[str, Any], owner_id: str, file_id: str, overlay: bool = False, max_side: int = 2048) -> bytes:
    from PIL import Image

    max_side = int(np.clip(max_side, 256, 4096))
    path = analyses._dir(rec["id"]) / f"{file_id}.ihc{'o' if overlay else ''}{max_side}.png"  # noqa: SLF001
    if not overlay:
        try:
            return path.read_bytes()
        except OSError:
            pass
    rgb = overlay_rgb(rec, owner_id, file_id, max_side) if overlay else _overview(rec, owner_id, file_id, max_side)[0]
    buf = io.BytesIO()
    Image.fromarray(rgb).save(buf, format="PNG", optimize=False)
    body = buf.getvalue()
    if not overlay:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return body


def cell_map(rec: dict[str, Any], owner_id: str, file_id: str, compartment: str | None = None) -> dict[str, Any]:
    """Every counted cell: position (0 … 65535 across the image's longest side) and histogram bin.
    Six bytes a cell, so thresholds and zooming need no further request."""
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    params = analyses.file_params(rec, file_id)
    src = open_source(file_id, file_rec, params, cache=True)
    step = max(src.width, src.height) * src.um_per_px / 65535
    cells = counted_cells(rec["id"], file_id)
    if not cells or not step:
        return {"n": 0, "step_um": step, "x": "", "y": "", "bins": ""}
    pos = {k: _b64(np.clip(np.round(cells[f"{k}_um"] / step), 0, 65535), "<u2") for k in ("x", "y")}
    b = ihc.bins(cells[compartment if compartment in ihc.COMPARTMENTS else params.compartment])
    return {"n": len(b), "step_um": step, **pos, "bins": _b64(b, "<u2")}


def _rings(mask: np.ndarray, um: float) -> dict[str, Any]:
    """Outlines of a mask as closed polygons: number of points of each, and x, y of all points in
    units of `step_um`. Outer outlines and holes alike (fill with the even-odd rule)."""
    out: dict[str, Any] = {"sizes": [], "points": "", "step_um": um / 4}
    if not mask.any() or um <= 0:
        return out
    rows, cols = np.flatnonzero(mask.any(1)), np.flatnonzero(mask.any(0))
    y0, x0 = int(rows[0]), int(cols[0])
    box = np.pad(mask[y0 : rows[-1] + 1, x0 : cols[-1] + 1], 1).astype(np.float32)
    rings = []
    for c in find_contours(box, 0.5):
        c = c[:-1]  # the last point repeats the first
        if len(c) >= 16:  # midpoints of pairs: half the points, and no stairs
            c = (c[: len(c) // 2 * 2 : 2] + c[1 : len(c) // 2 * 2 : 2]) / 2
        rings.append(c[:, ::-1] + (x0 - 0.5, y0 - 0.5))  # x, y with pixel (0, 0) covering 0 … 1
    out["sizes"] = [len(c) for c in rings]
    out["points"] = _b64(np.clip(np.round(np.concatenate(rings) * 4), 0, 65535), "<u2")
    return out


def tissue_view(rec: dict[str, Any], owner_id: str, file_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    """Outlines of the tissue and of marker pen, for the analysis parameters with `changes`
    (settings being tried out)."""
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    params = ihc.IhcParams.from_dict({**analyses.file_params(rec, file_id).to_dict(), **changes})
    src = open_source(file_id, file_rec, params, cache=True)
    tissue = _tissue(file_id, src, params)
    nothing = np.zeros((1, 1), bool)
    x, y, w, h = _default_region(src, region_tissue(rec["id"], file_id, tissue), tissue.um, 500.0)
    return {
        "width_um": src.width * src.um_per_px, "height_um": src.height * src.um_per_px,
        "tissue_od": tissue.od, "auto": params.tissue_od <= 0, "found": tissue.found,
        "area_mm2": float(tissue.mask.sum()) * tissue.um**2 / 1e6 if tissue.um else None,
        "tissue": _rings(tissue.mask if tissue.found else nothing, tissue.um),
        "ink_area_mm2": tissue.ink_area_mm2,
        "ink": _rings(nothing if tissue.ink is None else tissue.ink, tissue.um),
        "focus_um": [x, y, w, h],  # a first look at the cells
    }


def _dot_radius(ov_um: float) -> int:
    return int(np.clip(round(4.0 / ov_um), 0, 6))


def cells_in_region(rec: dict[str, Any], file_id: str, x: float, y: float, w: float, h: float, limit: int = 50000) -> dict[str, Any]:
    """Cells inside a viewport (µm) for the slide viewer: [[x_um, y_um, class], ...]."""
    cells = counted_cells(rec["id"], file_id)
    if not cells:
        return {"cells": [], "total": 0, "truncated": False}
    params = analyses.file_params(rec, file_id)
    xs, ys = cells["x_um"], cells["y_um"]
    sel = np.nonzero((xs >= x) & (xs < x + w) & (ys >= y) & (ys < y + h))[0]
    total = int(len(sel))
    if total > limit:
        sel = np.random.default_rng(0).choice(sel, limit, replace=False)
    cls = ihc.classify(cells[params.compartment][sel], params.thresholds)
    return {"cells": [[round(float(a), 1), round(float(b), 1), int(c)] for a, b, c in zip(xs[sel], ys[sel], cls)],
            "total": total, "truncated": total > limit}


# --- export ----------------------------------------------------------------------------

METHODS = """IHC quantification - methods

Colour deconvolution: optical density OD = -log10(I / I0) with I0 estimated from the empty glass
(brightest 1 % of pixels), separated into haematoxylin and DAB with the Ruifrok & Johnston
H-DAB stain vectors (Ruifrok AC, Johnston DA. Anal Quant Cytol Histol 2001;23:291-9).
Tissue detection on a low-resolution overview (OD sum threshold, closing, hole filling). With
tissue_od = 0 the threshold is set per image: Otsu's method on log(OD sum) between 0.01 and 0.6,
limited to 0.02 - 0.15. The value used is in summary_images.csv (TissueOD).
Black marker pen (exclude_ink): areas >= 0.02 mm2 whose neutral OD, 2 x min - max of the R, G and B
OD, exceeds ink_od, with their blurred edge and a 40 um margin. They are neither tissue nor are
cells in them counted (area: PenExcluded_mm2). Coloured pens are not recognised.
On slides only cells whose centre lies in the detected tissue are counted (tissue_only); in single
fields (up to 3 mm) every cell is. Regions drawn by hand (parameters.json, regions_um) limit all
scores to, or exclude, the cells whose centre they contain (cells/*.csv, Counted).
Cell detection (as in QuPath positive cell detection; Bankhead P et al. Sci Rep 2017;7:16878):
nuclei on the haematoxylin OD (or OD sum for nuclear markers), background subtraction by
morphological opening, Gaussian smoothing, threshold, distance-transform watershed; nucleus
boundary at half of each nucleus' peak signal; cells = nuclei expanded by a fixed distance.
Each cell is classified 0 / 1+ / 2+ / 3+ by the mean DAB OD of the scoring compartment.

Scores
- Positive % = (1+ + 2+ + 3+) / all cells.
- H-score = 1 x %1+ + 2 x %2+ + 3 x %3+ (0-300; McCarty KS et al. Cancer Res 1986;46:4244s).
- Allred score = proportion score (0: none, 1: <1 %, 2: 1-10 %, 3: 11-33 %, 4: 34-66 %, 5: >66 %)
  + intensity score (0-3, mean of positive cells) (Allred DC et al. Mod Pathol 1998;11:155-68).
- IRS = proportion (0: none, 1: <10 %, 2: 10-50 %, 3: 51-80 %, 4: >80 %) x intensity (0-3)
  (Remmele W, Stegner HE. Pathologe 1987;8:138-40).
- ER/PR category (ASCO/CAP 2020): <1 % negative, 1-10 % low positive, >10 % positive.
- Pixel metrics: DAB-positive area % of tissue and pixel H-score.

Notes: intensity thresholds are in DAB OD and must be validated per antibody, protocol and
scanner (e.g. against pathologist scoring). The Ki-67 IKWG recommends counting >= 500 tumour
cells (Nielsen TO et al. JNCI 2021;113:808-19); images below that are flagged. Automated
scores do not distinguish tumour from non-tumour cells unless a region is drawn.
"""


def _safe(name: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", name or "image").strip("_")[:80] or "image"


def _csv(rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _r(v: Any, nd: int = 4) -> Any:
    if isinstance(v, (float, np.floating)):
        return "" if not np.isfinite(v) else round(float(v), nd)
    return "" if v is None else v


def export_archive(rec: dict[str, Any], owner_id: str, dest: Path, progress=None) -> None:
    from PIL import Image

    summ = summary(rec)
    groups_of = rec.get("groups") or {}
    img_cols = ["n_cells", "n_negative", "n_1plus", "n_2plus", "n_3plus", "pct_1plus", "pct_2plus", "pct_3plus",
                "positive_pct", "h_score", "allred_proportion", "allred_intensity", "allred_score", "irs_proportion", "irs",
                "er_pr_category", "tissue_area_mm2", "cells_per_mm2", "positive_per_mm2", "pixel_positive_pct",
                "pixel_mean_dab_od", "pixel_h_score"]
    rows = [["Group", "FileName", *img_cols, "LowCellCount", "NeedsRerun", "TissueOD", "PenExcluded_mm2"]]
    for im in summ["images"]:
        rows.append([im["group"], im["name"], *(_r(im.get(c)) for c in img_cols), im["low_cell_count"], im["needs_rerun"], _r(im.get("tissue_od")), _r(im.get("ink_area_mm2"))])
    grows = [["Group", "Images", "Metric", "n", "Mean", "SD", "SEM", "Median", "Min", "Max"]]
    prow = [["Group", "Images", *img_cols[:16], "tissue_area_mm2", "cells_per_mm2", "positive_per_mm2"]]
    for g in summ["groups"]:
        for m, st in g["metrics"].items():
            grows.append([g["group"], g["n"], m, *(_r(st.get(k)) for k in ("n", "mean", "sd", "sem", "median", "min", "max"))])
        pl = g["pooled"]
        prow.append([g["group"], g["n"], *(_r(pl.get(c)) for c in img_cols[:16]), _r(pl.get("tissue_area_mm2")),
                     _r(pl.get("cells_per_mm2")), _r(pl.get("positive_per_mm2"))])
    hist_rows = [["FileName", "Compartment", *(f"{i * ihc.BIN:.3f}" for i in range(ihc.N_BINS))]]
    total = max(1, len(rec["file_ids"]))
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("summary_images.csv", _csv(rows))
        zf.writestr("summary_groups.csv", _csv(grows))
        zf.writestr("summary_groups_pooled.csv", _csv(prow))
        for i, fid in enumerate(rec["file_ids"]):
            res = read_scored(rec["id"], fid)
            if not res or res.get("error"):
                continue
            params = analyses.file_params(rec, fid)
            base = f"{i + 1:03d}_{_safe(res.get('name') or fid)}"
            hist_rows.append([res.get("name"), params.compartment, *(res.get("hist") or {}).get(params.compartment, [])])
            hist_rows.append([res.get("name"), "pixel", *(res.get("pixel_hist") or [])])
            cells = load_cells(rec["id"], fid)
            if cells is not None:
                cls = ihc.classify(cells[params.compartment], params.thresholds)
                regions = read_regions(rec["id"], fid)
                counted = ihc_regions.inside(regions, cells["x_um"], cells["y_um"]) if regions else np.ones(len(cls), bool)
                keys = list(ihc.CELL_KEYS)
                with zf.open(f"cells/{base}.csv", "w") as raw:
                    txt = io.TextIOWrapper(raw, encoding="utf-8", newline="")
                    txt.write("\ufeff")
                    w = csv.writer(txt)
                    w.writerow(["Group", "FileName", "Cell", *[k if k in ("x_um", "y_um") or k.endswith("um2") else f"{k}_mean_OD" for k in keys], "Class", "Counted"])
                    grp, name = groups_of.get(fid, "/"), res.get("name")
                    cols = [cells[k] for k in keys]
                    for j in range(len(cls)):
                        w.writerow([grp, name, j + 1, *(_r(c[j], 4) for c in cols), CLASS_NAMES[cls[j]], int(counted[j])])
                    txt.flush()
                    txt.detach()
            try:
                ov = overlay_rgb(rec, owner_id, fid, 2048)
                buf = io.BytesIO()
                Image.fromarray(ov).save(buf, format="PNG")
                zf.writestr(f"overlays/{base}.png", buf.getvalue())
            except Exception as exc:  # the table is what matters
                log.info("IHC overlay of %s failed: %s", fid, exc)
            if progress:
                progress((i + 1) / total)
        zf.writestr("histograms.csv", _csv(hist_rows))
        zf.writestr("parameters.json", json.dumps({"params": rec.get("params"), "overrides": rec.get("overrides"), "groups": groups_of,
                                                   "regions_um": {fid: r for fid in rec["file_ids"] if (r := read_regions(rec["id"], fid))}},
                                                  ensure_ascii=False, indent=2))
        zf.writestr("METHODS.txt", METHODS)
