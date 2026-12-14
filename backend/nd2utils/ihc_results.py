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
from collections import OrderedDict
from pathlib import Path
from typing import Any

import numpy as np

from nd2utils import analyses, comet, ihc, ometiff, prepare, store
from nd2utils.config import settings

log = logging.getLogger("nd2utils.ihc_results")

SCORING_KEYS = {"thresholds", "pixel_dab_threshold", "compartment", "tile_px"}
KEY_METRICS = (
    "h_score", "positive_pct", "pct_1plus", "pct_2plus", "pct_3plus", "allred_score", "irs",
    "n_cells", "positive_per_mm2", "cells_per_mm2", "pixel_positive_pct", "pixel_h_score", "tissue_area_mm2",
)
CLASS_NAMES = ("Negative", "1+", "2+", "3+")
MIN_CELLS = 500  # IKWG (Ki-67) / common practice: score at least 500 tumour cells
PREVIEW_MAX_UM = 1000.0

_BG_LOCK = threading.Lock()
_BG: OrderedDict[tuple, tuple[list[float], np.ndarray, float]] = OrderedDict()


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
        return ihc.slide_source(slide, um)
    planes = analyses.load_planes(file_id, file_rec, cache=cache)
    if len(planes) < 3:
        raise ValueError("IHC analysis needs an RGB brightfield image.")
    return ihc.array_source(planes, um)


def _tissue(file_id: str, src: ihc.Source, params: ihc.IhcParams) -> tuple[list[float], np.ndarray, float]:
    """(background I0, tissue mask, overview µm/px), cached per file and tissue settings."""
    try:
        st = store.source_path(file_id).stat()
        key = (file_id, st.st_mtime_ns, params.tissue_od, params.tissue_min_area_um2, tuple(params.background or ()), src.um_per_px)
    except OSError:
        key = None
    if key is not None:
        with _BG_LOCK:
            hit = _BG.get(key)
            if hit is not None:
                _BG.move_to_end(key)
                return hit
    mask, ov_um, bg = ihc.tissue_overview(src, params)
    val = (bg, mask, ov_um)
    if key is not None:
        with _BG_LOCK:
            _BG[key] = val
            while len(_BG) > 8:
                _BG.popitem(last=False)
    return val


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
        "name": file_rec.get("name"),
    }


def compute_job(data_dir_str: str, job: dict[str, Any]) -> dict[str, Any]:
    data_dir = Path(data_dir_str)
    if settings.data_dir != data_dir:
        settings.data_dir = data_dir
    params = ihc.IhcParams.from_dict(job["params_dict"])
    file_id = job["file_id"]
    try:
        src = open_source(file_id, job["file_rec"], params)
        res = ihc.analyze(src, params)
        cells = res.pop("cells")
        path = cells_path(job["analysis_id"], file_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "wb") as fh:
            np.savez_compressed(fh, **cells)
        tmp.replace(path)
        res.update({"n_detected": int(len(cells["x_um"])), "image_um_per_px": src.um_per_px,
                    "width_um": src.width * src.um_per_px, "height_um": src.height * src.um_per_px, "error": None})
        return res
    except Exception as exc:
        log.warning("IHC analysis of %s failed: %s", file_id, exc)
        return {"error": str(exc)}


def finish_job(analysis_id: str, job: dict[str, Any], res: dict[str, Any]) -> None:
    file_id = job["file_id"]
    file_rec = job["file_rec"]
    res.update({
        "file_id": file_id,
        "name": job["name"],
        "folder": file_rec.get("folder") or "",
        "params": job["params_dict"],
        "analyzed_at": time.time(),
    })
    analyses._write_result(analysis_id, file_id, res)  # noqa: SLF001
    for stale in analyses._dir(analysis_id).glob(f"{file_id}.ihc*.png"):  # noqa: SLF001
        stale.unlink(missing_ok=True)


def run_one(rec: dict[str, Any], file_id: str, file_rec: dict[str, Any]) -> None:
    job = prepare_job(rec, file_id, file_rec)
    finish_job(rec["id"], job, compute_job(str(settings.data_dir), job))


def result_view(rec: dict[str, Any], file_id: str) -> dict[str, Any] | None:
    """Stored result for the UI, scored with the current parameters."""
    res = analyses.read_result(rec["id"], file_id)
    if res is None:
        return None
    params = analyses.file_params(rec, file_id)
    out = {k: v for k, v in res.items() if k not in ("hist", "pixel_hist")}
    if not res.get("error"):
        out["summary"] = image_score(res, params)
        out["hist"] = (res.get("hist") or {}).get(params.compartment)
        out["needs_rerun"] = needs_rerun(res, params)
    return out


# --- preview ---------------------------------------------------------------------------


def _png_data_url(rgb: np.ndarray) -> str:
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(rgb).save(buf, format="PNG", optimize=False)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _default_region(src: ihc.Source, mask: np.ndarray, ov_um: float, size_um: float) -> list[float]:
    w_um, h_um = src.width * src.um_per_px, src.height * src.um_per_px
    if w_um <= size_um and h_um <= size_um:
        return [0.0, 0.0, w_um, h_um]
    ys, xs = np.nonzero(mask)
    if len(xs):
        # Tissue pixel closest to the tissue centroid (always inside tissue, also for rings).
        cx, cy = xs.mean(), ys.mean()
        i = int(np.argmin((xs - cx) ** 2 + (ys - cy) ** 2))
        cx_um, cy_um = (xs[i] + 0.5) * ov_um, (ys[i] + 0.5) * ov_um
    else:
        cx_um, cy_um = w_um / 2, h_um / 2
    rw, rh = min(size_um, w_um), min(size_um, h_um)
    x = float(np.clip(cx_um - rw / 2, 0, w_um - rw))
    y = float(np.clip(cy_um - rh / 2, 0, h_um - rh))
    return [x, y, rw, rh]


def compute_preview(rec: dict[str, Any], file_id: str, file_rec: dict[str, Any], params: ihc.IhcParams,
                    region: list[float] | None = None, cache: bool = True) -> dict[str, Any]:
    """Detect cells in one region (µm: x, y, w, h; default ~500 µm around the tissue centre, or
    the whole image if it is small) and return overlay + original as PNG data URLs."""
    src = open_source(file_id, file_rec, params, cache=cache)
    if src.um_per_px <= 0:
        raise ValueError("IHC analysis needs a calibrated image (µm per pixel). Set µm/px in the parameters.")
    bg, mask, ov_um = _tissue(file_id, src, params)
    w_um, h_um = src.width * src.um_per_px, src.height * src.um_per_px
    if region and len(region) == 4:
        x, y, rw, rh = (float(v) for v in region)
        rw, rh = max(10.0, min(rw, PREVIEW_MAX_UM)), max(10.0, min(rh, PREVIEW_MAX_UM))
        x, y = float(np.clip(x, 0, max(0.0, w_um - rw))), float(np.clip(y, 0, max(0.0, h_um - rh)))
        reg = [x, y, min(rw, w_um), min(rh, h_um)]
    else:
        reg = _default_region(src, mask, ov_um, 500.0)
    pr = ihc.preview_region(src, params, *reg, bg=bg)
    r = pr["result"]
    cells = r["cells"]
    vals = cells[params.compartment]
    return {
        "region_um": reg,
        "image_size_um": [w_um, h_um],
        "view_um_per_px": r["um_per_px"],
        "background": bg,
        "overlay_png": _png_data_url(pr["overlay"]),
        "image_png": _png_data_url(r["rgb"]),
        "summary": pr["summary"],
        "hist": r["hist"][params.compartment].tolist(),
        "cells": [[round(float(cx - reg[0]), 2), round(float(cy - reg[1]), 2), int(c), round(float(v), 4) if np.isfinite(v) else None]
                  for cx, cy, c, v in zip(cells["x_um"], cells["y_um"], pr["classes"], vals)],
        "error": None,
    }


# --- statistics ------------------------------------------------------------------------


def summary(rec: dict[str, Any]) -> dict[str, Any]:
    groups_of = rec.get("groups") or {}
    order = list(dict.fromkeys(groups_of.get(fid, "/") for fid in rec["file_ids"]))
    images: list[dict[str, Any]] = []
    pooled: dict[str, list[float]] = {}
    for fid in rec["file_ids"]:
        res = analyses.read_result(rec["id"], fid)
        if not res or res.get("error"):
            continue
        params = analyses.file_params(rec, fid)
        s = image_score(res, params)
        grp = groups_of.get(fid, "/")
        images.append({"file_id": fid, "name": res.get("name"), "group": grp, "needs_rerun": needs_rerun(res, params),
                       "low_cell_count": s["n_cells"] < MIN_CELLS, **s})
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
    cells = load_cells(rec["id"], file_id)
    if not cells or not ov_um or not len(cells["x_um"]):
        return rgb
    params = analyses.file_params(rec, file_id)
    cls = ihc.classify(cells[params.compartment], params.thresholds)
    order = np.argsort(cls, kind="stable")  # positives drawn on top
    xs = (cells["x_um"][order] / ov_um).astype(np.int64)
    ys = (cells["y_um"][order] / ov_um).astype(np.int64)
    colors = ihc.CLASS_RGB[cls[order]]
    h, w = rgb.shape[:2]
    r = int(np.clip(round(4.0 / ov_um), 0, 6))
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


def cells_in_region(rec: dict[str, Any], file_id: str, x: float, y: float, w: float, h: float, limit: int = 50000) -> dict[str, Any]:
    """Cells inside a viewport (µm) for the slide viewer: [[x_um, y_um, class], ...]."""
    cells = load_cells(rec["id"], file_id)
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
Tissue detection on a low-resolution overview (OD sum threshold, closing, hole filling).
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
    rows = [["Group", "FileName", *img_cols, "LowCellCount", "NeedsRerun"]]
    for im in summ["images"]:
        rows.append([im["group"], im["name"], *(_r(im.get(c)) for c in img_cols), im["low_cell_count"], im["needs_rerun"]])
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
            res = analyses.read_result(rec["id"], fid)
            if not res or res.get("error"):
                continue
            params = analyses.file_params(rec, fid)
            base = f"{i + 1:03d}_{_safe(res.get('name') or fid)}"
            hist_rows.append([res.get("name"), params.compartment, *(res.get("hist") or {}).get(params.compartment, [])])
            hist_rows.append([res.get("name"), "pixel", *(res.get("pixel_hist") or [])])
            cells = load_cells(rec["id"], fid)
            if cells is not None:
                cls = ihc.classify(cells[params.compartment], params.thresholds)
                keys = list(ihc.CELL_KEYS)
                with zf.open(f"cells/{base}.csv", "w") as raw:
                    txt = io.TextIOWrapper(raw, encoding="utf-8", newline="")
                    txt.write("\ufeff")
                    w = csv.writer(txt)
                    w.writerow(["Group", "FileName", "Cell", *[k if k in ("x_um", "y_um") or k.endswith("um2") else f"{k}_mean_OD" for k in keys], "Class"])
                    grp, name = groups_of.get(fid, "/"), res.get("name")
                    cols = [cells[k] for k in keys]
                    for j in range(len(cls)):
                        w.writerow([grp, name, j + 1, *(_r(c[j], 4) for c in cols), CLASS_NAMES[cls[j]]])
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
        zf.writestr("parameters.json", json.dumps({"params": rec.get("params"), "overrides": rec.get("overrides"), "groups": groups_of},
                                                  ensure_ascii=False, indent=2))
        zf.writestr("METHODS.txt", METHODS)
