"""Fiji Coloc 2-based fluorescence colocalization analysis and line-scan intensity profiling.

Implements the pixel-intensity correlation, thresholded Manders' co-occurrence,
automatic threshold regression (Bisection & Costes), statistical significance testing
(Costes randomization with PSF), and diagnostic checks of Fiji's Coloc 2 plugin
(https://imagej.net/plugins/coloc-2), plus multi-channel line-scan profiling:

- Pearson's correlation coefficient (unthresholded r, above-threshold r_above, below-threshold r_below, R², OLS & TLS fit)
- Non-parametric rank correlations: Spearman's ρ and Kendall's τ-b
- Manders' split coefficients (M1, M2 and thresholded tM1, tM2) & Overlap (R, k1, k2)
- Auto threshold regression: Bisection (Coloc 2 default) & Costes + Otsu / Li / Triangle / Percentile / Manual
- Li's intensity correlation analysis (ICA & ICQ)
- Van Steensel's cross-correlation function (CCF)
- Costes' PSF-block randomization significance test (Coloc 2 Costes P-Value ∈ [0, 1], ≥ 0.95 significant)
- Diagnostic warnings (high y-intercept, negative correlation, non-convergence, saturation, zero-heavy background)
- Sub-pixel multi-segment line-scan intensity profiles with orthogonal width averaging
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage, stats
from skimage import filters

THRESHOLD_METHODS = ("bisection", "costes", "otsu", "li", "triangle", "percentile", "manual")
PROFILE_SCALES = ("raw", "8bit", "normalized")
AUTO_ROI_MODES = ("cell_expand", "nucleus", "cytoplasm", "signal")
AUTO_ROI_THRESHOLD_METHODS = ("otsu", "li", "triangle")
KEY_METRICS = (
    "pearson_r",
    "pearson_r_above",
    "pearson_r_below",
    "r2",
    "spearman_rho",
    "kendall_tau",
    "overlap_r",
    "manders_m1",
    "manders_m2",
    "manders_tm1",
    "manders_tm2",
    "icq",
    "coloc_area_pct",
)

_BF_EXACT = {"bf", "brightfield", "tl", "phase", "dic", "trans", "ph"}
_BF_CONTAINS = ("bright", "phase", "dic", "trans")


@dataclass
class ColocParams:
    channel_a: int | None = None
    channel_b: int | None = None
    profile_channels: list[int] | None = None
    background_subtract: bool = False
    background_radius: float = 0.0
    threshold_method: str = "bisection"
    threshold_a: float = 0.0
    threshold_b: float = 0.0
    threshold_percentile: float = 50.0
    zero_zero_exclude: bool = False
    compute_ccf: bool = True
    ccf_max_shift: int = 20
    compute_costes_rand: bool = False
    costes_rand_iterations: int = 100
    psf_px: float = 3.0
    costes_block_size: int = 0
    cyto_bins: int = 128
    line_width: int = 1
    profile_scale: str = "raw"
    um_per_px_override: float | None = None

    _CHOICES = {
        "threshold_method": THRESHOLD_METHODS,
        "profile_scale": PROFILE_SCALES,
    }
    _RANGES = {
        "background_radius": (0.0, 2000.0, False),
        "threshold_a": (0.0, 1e9, False),
        "threshold_b": (0.0, 1e9, False),
        "threshold_percentile": (0.0, 99.9, False),
        "ccf_max_shift": (1, 200, True),
        "costes_rand_iterations": (10, 2000, True),
        "psf_px": (1.0, 50.0, False),
        "costes_block_size": (0, 128, True),
        "cyto_bins": (32, 256, True),
        "line_width": (1, 21, True),
    }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ColocParams":
        raw = raw or {}
        out = cls()
        for key in ("channel_a", "channel_b"):
            value = raw.get(key)
            if value is not None and value != "":
                try:
                    out_val = max(0, int(value))
                    setattr(out, key, out_val)
                except (TypeError, ValueError):
                    pass
        if isinstance(raw.get("profile_channels"), list):
            chs: list[int] = []
            for item in raw["profile_channels"]:
                try:
                    idx = int(item)
                    if idx >= 0 and idx not in chs:
                        chs.append(idx)
                except (TypeError, ValueError):
                    pass
            out.profile_channels = chs or None
        for key, choices in cls._CHOICES.items():
            if raw.get(key) in choices:
                setattr(out, key, raw[key])
        for key in ("background_subtract", "zero_zero_exclude", "compute_ccf", "compute_costes_rand"):
            if key in raw and raw[key] is not None:
                setattr(out, key, bool(raw[key]))
        for key, (lo, hi, integer) in cls._RANGES.items():
            value = raw.get(key)
            if value is None or value == "":
                continue
            try:
                num = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(num):
                continue
            num = min(hi, max(lo, num))
            setattr(out, key, int(round(num)) if integer else num)
        if "psf_px" not in raw and out.costes_block_size > 0:
            out.psf_px = float(max(1.0, min(50.0, out.costes_block_size)))
        raw_um = raw.get("um_per_px_override")
        if raw_um is not None and raw_um != "":
            try:
                um_val = float(raw_um)
                if math.isfinite(um_val) and um_val > 0:
                    out.um_per_px_override = round(max(1e-4, min(100.0, um_val)), 6)
            except (TypeError, ValueError):
                pass
        return out

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def _is_brightfield(ch: dict[str, Any]) -> bool:
    name = re.sub(r"[^a-z0-9]", "", str(ch.get("name") or "").lower())
    if not name:
        return False
    if name in _BF_EXACT:
        return True
    return any(p in name for p in _BF_CONTAINS)


def resolve_channels(
    channels_meta: list[dict[str, Any]],
    n_planes: int,
    params: ColocParams,
) -> tuple[int, int, list[int]]:
    """Resolve (channel_a, channel_b, profile_channels) against available planes."""
    if n_planes < 2:
        raise ValueError("Colocalization requires at least 2 channels.")
    non_bf = [i for i in range(n_planes) if not _is_brightfield(channels_meta[i] if i < len(channels_meta) else {})]
    candidates = non_bf if len(non_bf) >= 2 else list(range(n_planes))

    ch_a = params.channel_a if params.channel_a is not None and 0 <= params.channel_a < n_planes else candidates[0]
    ch_b = params.channel_b if params.channel_b is not None and 0 <= params.channel_b < n_planes else None
    if ch_b is None or ch_b == ch_a:
        ch_b = next((i for i in candidates if i != ch_a), next(i for i in range(n_planes) if i != ch_a))

    if params.profile_channels:
        prof = [i for i in params.profile_channels if 0 <= i < n_planes]
    else:
        prof = list(non_bf) if non_bf else [ch_a, ch_b]
    if not prof:
        prof = [ch_a, ch_b]
    return ch_a, ch_b, prof


def subtract_background(plane: np.ndarray, radius: float = 0.0) -> np.ndarray:
    """Smooth morphological background subtraction (matching edu.py strategy)."""
    arr = np.asarray(plane, dtype=np.float32)
    h, w = arr.shape[-2], arr.shape[-1]
    r = float(radius) if radius and radius > 0 else float(max(15, min(h, w) // 16))
    f = int(max(1, min(8, r // 6)))
    if f > 1:
        hs, ws = (h // f) * f, (w // f) * f
        small = arr[:hs, :ws].reshape(hs // f, f, ws // f, f).min(axis=(1, 3))
    else:
        small = arr
    win = max(3, int(round(2 * r / f)) | 1)
    bg_small = ndimage.grey_opening(small, size=(win, win))
    bg_small = ndimage.uniform_filter(bg_small, size=max(3, win // 3))
    if f > 1:
        bg = ndimage.zoom(bg_small, (h / bg_small.shape[0], w / bg_small.shape[1]), order=1)[:h, :w]
    else:
        bg = bg_small
    return np.maximum(arr - bg, 0.0).astype(np.float32)


def rasterize_roi(shape: tuple[int, int], roi: dict[str, Any]) -> np.ndarray:
    """Rasterize rect / ellipse / polygon ROI dictionary into a boolean (H, W) mask."""
    h, w = int(shape[0]), int(shape[1])
    mask_img = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(mask_img)
    kind = str(roi.get("type") or "rect").lower()
    pts = [(float(p[0]), float(p[1])) for p in (roi.get("points") or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
    if kind in ("rect", "ellipse"):
        if len(pts) >= 2:
            x0, y0 = pts[0]
            x1, y1 = pts[1]
            box = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
        elif all(k in roi for k in ("x", "y", "w", "h")):
            x0, y0 = float(roi["x"]), float(roi["y"])
            box = [x0, y0, x0 + float(roi["w"]), y0 + float(roi["h"])]
        else:
            box = None
        if box is not None and box[2] > box[0] and box[3] > box[1]:
            if kind == "rect":
                draw.rectangle(box, fill=255)
            else:
                draw.ellipse(box, fill=255)
    elif kind == "polygon" and len(pts) >= 3:
        draw.polygon(pts, fill=255)
        for hole in roi.get("holes") or []:
            hpts = [(float(p[0]), float(p[1])) for p in (hole or []) if isinstance(p, (list, tuple)) and len(p) >= 2]
            if len(hpts) >= 3:
                draw.polygon(hpts, fill=0)
    return np.asarray(mask_img) > 0


def _clean_float(val: float | None, digits: int = 6) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), digits)


def pearson_and_regression(a: np.ndarray, b: np.ndarray) -> dict[str, float | None]:
    """Pearson r, R², OLS fit and orthogonal (Deming/TLS) regression."""
    if a.size < 2 or b.size < 2:
        return {"r": None, "r2": None, "ols_slope": None, "ols_intercept": None, "tls_slope": None, "tls_intercept": None}
    af = np.asarray(a, dtype=np.float64)
    bf = np.asarray(b, dtype=np.float64)
    ma = float(np.mean(af))
    mb = float(np.mean(bf))
    da = af - ma
    db = bf - mb
    ss_a = float(np.dot(da, da))
    ss_b = float(np.dot(db, db))
    ss_ab = float(np.dot(da, db))
    denom = math.sqrt(ss_a * ss_b)
    if denom <= 1e-18:
        return {"r": None, "r2": None, "ols_slope": None, "ols_intercept": None, "tls_slope": None, "tls_intercept": None}
    r = max(-1.0, min(1.0, ss_ab / denom))
    ols_slope = ss_ab / ss_a if ss_a > 1e-18 else None
    ols_intercept = (mb - ols_slope * ma) if ols_slope is not None else None

    if abs(ss_ab) > 1e-18:
        diff = ss_b - ss_a
        # Sign of discriminant root picks the principal eigenvector direction matching cov sign.
        tls_slope = (diff + math.hypot(diff, 2.0 * ss_ab)) / (2.0 * ss_ab)
        tls_intercept = mb - tls_slope * ma
    else:
        tls_slope = None
        tls_intercept = None
    return {
        "r": r,
        "r2": r * r,
        "ols_slope": ols_slope,
        "ols_intercept": ols_intercept,
        "tls_slope": tls_slope,
        "tls_intercept": tls_intercept,
    }


def spearman_rho(a: np.ndarray, b: np.ndarray) -> float | None:
    """Spearman rank correlation coefficient (deterministically subsampled on huge planes)."""
    n = a.size
    if n < 3:
        return None
    if n > 400_000:
        step = int(math.ceil(n / 400_000))
        a = a[::step]
        b = b[::step]
    if float(np.ptp(a)) <= 1e-12 or float(np.ptp(b)) <= 1e-12:
        return None
    res = stats.spearmanr(a, b)
    rho = float(res.statistic)
    return rho if math.isfinite(rho) else None


def kendall_tau(a: np.ndarray, b: np.ndarray) -> float | None:
    """Kendall's τ-b rank correlation coefficient (Fiji Coloc 2 metric)."""
    n = a.size
    if n < 3:
        return None
    if n > 30_000:
        step = int(math.ceil(n / 30_000))
        a = a[::step]
        b = b[::step]
    if float(np.ptp(a)) <= 1e-12 or float(np.ptp(b)) <= 1e-12:
        return None
    res = stats.kendalltau(a, b, variant="b")
    tau = float(res.statistic)
    return tau if math.isfinite(tau) else None


def manders_overlap(a: np.ndarray, b: np.ndarray) -> dict[str, float | None]:
    """Manders' overall overlap coefficient R and split overlap factors k1, k2."""
    ap = np.maximum(np.asarray(a, dtype=np.float64), 0.0)
    bp = np.maximum(np.asarray(b, dtype=np.float64), 0.0)
    sum_ab = float(np.dot(ap, bp))
    sum_a2 = float(np.dot(ap, ap))
    sum_b2 = float(np.dot(bp, bp))
    if sum_a2 <= 1e-18 or sum_b2 <= 1e-18:
        return {"overlap_r": None, "k1": None, "k2": None}
    return {
        "overlap_r": max(0.0, min(1.0, sum_ab / math.sqrt(sum_a2 * sum_b2))),
        "k1": sum_ab / sum_a2,
        "k2": sum_ab / sum_b2,
    }


def _pearson_pair(a: np.ndarray, b: np.ndarray) -> float | None:
    if a.size < 3:
        return None
    ma = float(np.mean(a))
    mb = float(np.mean(b))
    da = a - ma
    db = b - mb
    denom = math.sqrt(float(np.dot(da, da)) * float(np.dot(db, db)))
    if denom <= 1e-18:
        return None
    return max(-1.0, min(1.0, float(np.dot(da, db)) / denom))


def costes_auto_threshold(a: np.ndarray, b: np.ndarray, n_steps: int = 256) -> dict[str, Any]:
    """Costes et al. (2004) automatic thresholding via orthogonal regression.

    Steps down from max intensity along the orthogonal regression line B = m*A + c
    until pixels below threshold (A <= Ta OR B <= Tb) have Pearson r <= 0.
    """
    reg = pearson_and_regression(a, b)
    r = reg["r"]
    slope = reg["tls_slope"]
    intercept = reg["tls_intercept"]
    if r is None or r <= 0.0 or slope is None or intercept is None or slope <= 0.0:
        return {"converged": False, "ta": None, "tb": None, "r_below": None, "slope": slope, "intercept": intercept}

    af = np.asarray(a, dtype=np.float64)
    bf = np.asarray(b, dtype=np.float64)
    # Subsample deterministically only for the threshold search if > 1M pixels for speed.
    if af.size > 1_000_000:
        step = int(math.ceil(af.size / 1_000_000))
        af_s = af[::step]
        bf_s = bf[::step]
    else:
        af_s = af
        bf_s = bf

    a_min = float(np.min(af_s))
    a_max = float(np.max(af_s))
    b_min = float(np.min(bf_s))
    if a_max <= a_min:
        return {"converged": False, "ta": None, "tb": None, "r_below": None, "slope": slope, "intercept": intercept}

    # Lower bound on Ta where Tb = slope*Ta + intercept stays >= b_min
    ta_floor = max(a_min, (b_min - intercept) / slope)
    if ta_floor >= a_max:
        ta_floor = a_min

    candidates = np.linspace(a_max, ta_floor, n_steps)

    def eval_ta(ta_val: float) -> tuple[float | None, float]:
        tb_val = slope * ta_val + intercept
        below = (af_s <= ta_val) | (bf_s <= tb_val)
        if int(below.sum()) < 10:
            return None, tb_val
        r_val = _pearson_pair(af_s[below], bf_s[below])
        return r_val, tb_val

    prev_ta = float(candidates[0])
    chosen_ta: float | None = None
    chosen_tb: float | None = None
    chosen_r: float | None = None

    for idx, ta_val in enumerate(candidates[1:], start=1):
        ta_f = float(ta_val)
        r_val, tb_val = eval_ta(ta_f)
        if r_val is not None and r_val <= 0.0:
            # Binary search refinement between prev_ta (r > 0 or sparse) and ta_f (r <= 0).
            hi = prev_ta
            lo = ta_f
            best_ta, best_tb, best_r = ta_f, tb_val, r_val
            for _ in range(12):
                mid = 0.5 * (hi + lo)
                mr, mtb = eval_ta(mid)
                if mr is not None and mr <= 0.0:
                    best_ta, best_tb, best_r = mid, mtb, mr
                    lo = mid
                else:
                    hi = mid
            chosen_ta, chosen_tb, chosen_r = best_ta, best_tb, best_r
            break
        prev_ta = ta_f

    if chosen_ta is None:
        return {"converged": False, "ta": None, "tb": None, "r_below": None, "slope": slope, "intercept": intercept}

    chosen_ta = max(a_min, chosen_ta)
    chosen_tb = max(b_min, chosen_tb if chosen_tb is not None else b_min)
    return {
        "converged": True,
        "ta": float(chosen_ta),
        "tb": float(chosen_tb),
        "r_below": float(chosen_r) if chosen_r is not None else None,
        "slope": float(slope),
        "intercept": float(intercept),
    }


def bisection_auto_threshold(a: np.ndarray, b: np.ndarray, max_iter: int = 32) -> dict[str, Any]:
    """Fiji Coloc 2 Bisection threshold regression along orthogonal fit B = m*A + c.

    Directly bisects the candidate interval [ta_floor, a_max] to locate the point where
    Pearson's r of sub-threshold pixels (A <= Ta OR B <= Tb) crosses zero.
    """
    reg = pearson_and_regression(a, b)
    r = reg["r"]
    slope = reg["tls_slope"]
    intercept = reg["tls_intercept"]
    if r is None or r <= 0.0 or slope is None or intercept is None or slope <= 0.0:
        return {"converged": False, "ta": None, "tb": None, "r_below": None, "slope": slope, "intercept": intercept}

    af = np.asarray(a, dtype=np.float64)
    bf = np.asarray(b, dtype=np.float64)
    if af.size > 1_000_000:
        step = int(math.ceil(af.size / 1_000_000))
        af_s = af[::step]
        bf_s = bf[::step]
    else:
        af_s = af
        bf_s = bf

    a_min, a_max = float(np.min(af_s)), float(np.max(af_s))
    b_min = float(np.min(bf_s))
    if a_max <= a_min:
        return {"converged": False, "ta": None, "tb": None, "r_below": None, "slope": slope, "intercept": intercept}

    ta_floor = max(a_min, (b_min - intercept) / slope)
    if ta_floor >= a_max:
        ta_floor = a_min

    def eval_ta(ta_val: float) -> tuple[float | None, float]:
        tb_val = slope * ta_val + intercept
        below = (af_s <= ta_val) | (bf_s <= tb_val)
        if int(below.sum()) < 10:
            return None, tb_val
        return _pearson_pair(af_s[below], bf_s[below]), tb_val

    # Check if a crossing exists across [ta_floor, a_max]; start slightly below a_max so below is non-trivial
    lo = ta_floor
    hi = a_max
    r_lo, _ = eval_ta(lo)
    r_hi, tb_hi = eval_ta(hi)
    if r_hi is None:
        return {"converged": False, "ta": None, "tb": None, "r_below": None, "slope": slope, "intercept": intercept}
    if r_lo is not None and r_lo > 0.0:
        # Even at the floor, sub-threshold pixels remain positively correlated: fall back to step scan
        return costes_auto_threshold(af_s, bf_s, n_steps=128)

    best_ta: float | None = None
    best_tb: float | None = None
    best_r: float | None = None
    if r_hi <= 0.0:
        best_ta, best_tb, best_r = hi, tb_hi, r_hi
    else:
        tol = 1e-3 * max(1.0, a_max - a_min)
        for _ in range(max_iter):
            mid = 0.5 * (lo + hi)
            rm, tbm = eval_ta(mid)
            if rm is None:
                lo = mid
                continue
            if rm <= 0.0:
                best_ta, best_tb, best_r = mid, tbm, rm
                lo = mid
            else:
                hi = mid
            if abs(rm) <= 1e-3 or (hi - lo) <= tol:
                break

    if best_ta is None:
        return costes_auto_threshold(af_s, bf_s, n_steps=128)

    best_ta = max(a_min, best_ta)
    best_tb = max(b_min, best_tb if best_tb is not None else b_min)
    return {
        "converged": True,
        "ta": float(best_ta),
        "tb": float(best_tb),
        "r_below": float(best_r) if best_r is not None else None,
        "slope": float(slope),
        "intercept": float(intercept),
    }


def _skimage_threshold(arr: np.ndarray, method: str) -> float:
    if arr.size < 2 or float(np.ptp(arr)) <= 1e-12:
        return float(arr[0]) if arr.size else 0.0
    fn = getattr(filters, f"threshold_{method}")
    try:
        return float(fn(arr))
    except Exception:
        return float(np.median(arr))


def compute_thresholds(a: np.ndarray, b: np.ndarray, params: ColocParams) -> dict[str, Any]:
    """Compute intensity thresholds Ta, Tb for channels A and B using the configured method."""
    method = params.threshold_method
    if method in ("bisection", "costes"):
        info = bisection_auto_threshold(a, b) if method == "bisection" else costes_auto_threshold(a, b)
        if info and info["converged"]:
            return {
                "method_requested": method,
                "method_used": method,
                "ta": info["ta"],
                "tb": info["tb"],
                "costes_converged": True,
                "r_below": info["r_below"],
                "tls_slope": info["slope"],
                "tls_intercept": info["intercept"],
            }
        # Safe fallback when correlation <= 0 or regression threshold didn't converge
        ta = _skimage_threshold(a, "otsu")
        tb = _skimage_threshold(b, "otsu")
        return {
            "method_requested": method,
            "method_used": "otsu",
            "ta": ta,
            "tb": tb,
            "costes_converged": False,
            "r_below": None,
            "tls_slope": info["slope"] if info else None,
            "tls_intercept": info["intercept"] if info else None,
        }
    if method in ("otsu", "li", "triangle"):
        return {
            "method_requested": method,
            "method_used": method,
            "ta": _skimage_threshold(a, method),
            "tb": _skimage_threshold(b, method),
            "costes_converged": None,
            "r_below": None,
        }
    if method == "percentile":
        p = float(params.threshold_percentile)
        return {
            "method_requested": "percentile",
            "method_used": "percentile",
            "ta": float(np.percentile(a, p)) if a.size else 0.0,
            "tb": float(np.percentile(b, p)) if b.size else 0.0,
            "costes_converged": None,
            "r_below": None,
        }
    # manual
    return {
        "method_requested": "manual",
        "method_used": "manual",
        "ta": float(params.threshold_a),
        "tb": float(params.threshold_b),
        "costes_converged": None,
        "r_below": None,
    }


def manders_split(a: np.ndarray, b: np.ndarray, ta: float, tb: float) -> dict[str, Any]:
    """Fiji Coloc 2 Manders' split coefficients:
    - M1 / M2 (no threshold): fraction of Ch1 with Ch2 > 0, and Ch2 with Ch1 > 0
    - tM1 / tM2 (thresholded): sum(A where B > Tb) / sum(A), and sum(B where A > Ta) / sum(B)
    """
    ap = np.maximum(np.asarray(a, dtype=np.float64), 0.0)
    bp = np.maximum(np.asarray(b, dtype=np.float64), 0.0)
    sum_a = float(np.sum(ap))
    sum_b = float(np.sum(bp))
    m1 = float(np.sum(ap[bp > 0.0])) / sum_a if sum_a > 1e-18 else None
    m2 = float(np.sum(bp[ap > 0.0])) / sum_b if sum_b > 1e-18 else None

    mask_a = ap > ta
    mask_b = bp > tb
    both = mask_a & mask_b

    tm1 = float(np.sum(ap[mask_b])) / sum_a if sum_a > 1e-18 else None
    tm2 = float(np.sum(bp[mask_a])) / sum_b if sum_b > 1e-18 else None

    n = max(1, ap.size)
    coloc_px = int(both.sum())
    return {
        "manders_m1": m1,
        "manders_m2": m2,
        "manders_tm1": tm1,
        "manders_tm2": tm2,
        "coloc_pixels": coloc_px,
        "coloc_area_pct": 100.0 * coloc_px / n,
        "a_above_pct": 100.0 * int(mask_a.sum()) / n,
        "b_above_pct": 100.0 * int(mask_b.sum()) / n,
    }


def li_ica(a: np.ndarray, b: np.ndarray, max_points: int = 1500) -> dict[str, Any]:
    """Li's Intensity Correlation Analysis (PDM & ICQ in [-0.5, +0.5])."""
    if a.size < 2:
        return {"icq": None, "a_norm": [], "b_norm": [], "pdm_norm": []}
    af = np.asarray(a, dtype=np.float64)
    bf = np.asarray(b, dtype=np.float64)
    ma = float(np.mean(af))
    mb = float(np.mean(bf))
    da = af - ma
    db = bf - mb
    pdm = da * db
    if float(np.ptp(af)) <= 1e-12 or float(np.ptp(bf)) <= 1e-12:
        icq = 0.0
    else:
        icq = float(np.mean(pdm > 0.0) - 0.5)

    n = af.size
    step = max(1, int(math.ceil(n / max_points)))
    as_ = af[::step]
    bs_ = bf[::step]
    ps_ = pdm[::step]

    a_lo, a_hi = float(np.min(af)), float(np.max(af))
    b_lo, b_hi = float(np.min(bf)), float(np.max(bf))
    a_norm = (as_ - a_lo) / max(a_hi - a_lo, 1e-12)
    b_norm = (bs_ - b_lo) / max(b_hi - b_lo, 1e-12)
    pdm_scale = max(float(np.max(np.abs(pdm))), 1e-12)
    pdm_norm = ps_ / pdm_scale

    return {
        "icq": _clean_float(icq),
        "a_norm": [round(float(v), 4) for v in a_norm],
        "b_norm": [round(float(v), 4) for v in b_norm],
        "pdm_norm": [round(float(v), 4) for v in pdm_norm],
    }


def van_steensel_ccf(
    plane_a: np.ndarray,
    plane_b: np.ndarray,
    mask: np.ndarray | None = None,
    max_shift: int = 20,
    um_per_px: float | None = None,
) -> dict[str, Any]:
    """Van Steensel's Cross-Correlation Function: Pearson r across horizontal shifts dx."""
    h, w = plane_a.shape[-2], plane_a.shape[-1]
    lim = min(int(max_shift), max(1, w // 4))
    shifts = list(range(-lim, lim + 1))

    if mask is not None:
        ys, xs = np.where(mask)
        if ys.size == 0:
            return {
                "shifts_px": shifts,
                "shifts_um": [round(dx * um_per_px, 4) for dx in shifts] if um_per_px else None,
                "r_values": [None for _ in shifts],
                "peak_dx_px": 0,
                "peak_dx_um": 0.0 if um_per_px else None,
                "peak_r": None,
            }
        y0, y1 = int(ys.min()), int(ys.max()) + 1
        cx0 = max(0, int(xs.min()) - lim)
        cx1 = min(w, int(xs.max()) + 1 + lim)
        a_f = np.asarray(plane_a[y0:y1, cx0:cx1], dtype=np.float64)
        b_f = np.asarray(plane_b[y0:y1, cx0:cx1], dtype=np.float64)
        m_f = np.asarray(mask[y0:y1, cx0:cx1], dtype=bool)
    else:
        a_f = np.asarray(plane_a, dtype=np.float64)
        b_f = np.asarray(plane_b, dtype=np.float64)
        m_f = None

    w_crop = a_f.shape[-1]
    r_values: list[float | None] = []
    for dx in shifts:
        if abs(dx) >= w_crop:
            r_values.append(None)
            continue
        if dx == 0:
            sa, sb, sm = a_f, b_f, m_f
        elif dx > 0:
            sa = a_f[:, dx:]
            sb = b_f[:, : w_crop - dx]
            sm = m_f[:, dx:] if m_f is not None else None
        else:
            k = -dx
            sa = a_f[:, : w_crop - k]
            sb = b_f[:, k:]
            sm = m_f[:, : w_crop - k] if m_f is not None else None
        va = sa[sm] if sm is not None else sa.ravel()
        vb = sb[sm] if sm is not None else sb.ravel()
        r_val = _pearson_pair(va, vb)
        r_values.append(_clean_float(r_val))

    valid = [(dx, rv) for dx, rv in zip(shifts, r_values) if rv is not None]
    if valid:
        peak_dx, peak_r = max(valid, key=lambda item: item[1])
    else:
        peak_dx, peak_r = 0, None

    return {
        "shifts_px": shifts,
        "shifts_um": [round(dx * um_per_px, 4) for dx in shifts] if um_per_px else None,
        "r_values": r_values,
        "peak_dx_px": peak_dx,
        "peak_dx_um": round(peak_dx * um_per_px, 4) if um_per_px else None,
        "peak_r": peak_r,
    }


def costes_randomization(
    plane_a: np.ndarray,
    plane_b: np.ndarray,
    mask: np.ndarray | None = None,
    psf_px: float | None = None,
    block_size: int = 0,
    iterations: int = 100,
    um_per_px: float | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    """Fiji Coloc 2 Costes' PSF-block randomization significance test.

    Returns Coloc 2's `costes_p` in [0, 1] (fraction of shuffled images with r_rand < r_obs;
    >= 0.95 indicates statistically significant colocalization) as well as empirical `p_value`.
    """
    a_arr = np.asarray(plane_a, dtype=np.float64)
    b_arr = np.asarray(plane_b, dtype=np.float64)

    if mask is not None:
        ys, xs = np.where(mask)
        if ys.size < 9:
            return {"r_obs": None, "p_value": None, "costes_p": None, "iterations": 0, "block_size": 0, "psf_px": 0.0, "error": "ROI too small."}
        y0, y1 = int(ys.min()), int(ys.max()) + 1
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        a_arr = a_arr[y0:y1, x0:x1]
        b_arr = b_arr[y0:y1, x0:x1]
        m_sub = mask[y0:y1, x0:x1]
    else:
        m_sub = None

    h, w = a_arr.shape
    eff_psf = psf_px if (psf_px is not None and psf_px > 0) else (float(block_size) if block_size > 0 else 3.0)
    bs = max(2, int(round(eff_psf)))
    bs = min(bs, max(2, min(h, w) // 2))

    ny, nx = h // bs, w // bs
    if ny * nx < 4:
        bs = max(2, min(h, w) // 4)
        ny, nx = h // bs, w // bs
    if ny * nx < 4:
        return {"r_obs": None, "p_value": None, "costes_p": None, "iterations": 0, "block_size": bs, "psf_px": round(eff_psf, 2), "error": "Region too small for block randomization."}

    hc, wc = ny * bs, nx * bs
    a_crop = a_arr[:hc, :wc]
    b_crop = b_arr[:hc, :wc]
    m_crop = m_sub[:hc, :wc] if m_sub is not None else None

    if m_crop is not None:
        a_vec = a_crop[m_crop]
        r_obs = _pearson_pair(a_vec, b_crop[m_crop])
    else:
        a_vec = a_crop.ravel()
        r_obs = _pearson_pair(a_vec, b_crop.ravel())

    if r_obs is None:
        return {"r_obs": None, "p_value": None, "costes_p": None, "iterations": 0, "block_size": bs, "psf_px": round(eff_psf, 2), "error": "Constant signal."}

    # Reshape into PSF blocks (ny * nx, bs, bs) for fast permutation
    blocks_b = b_crop.reshape(ny, bs, nx, bs).transpose(0, 2, 1, 3).reshape(ny * nx, bs, bs)
    rng = np.random.default_rng(seed)
    iters = max(10, min(2000, int(iterations)))
    r_rand = np.empty(iters, dtype=np.float64)

    ma = float(np.mean(a_vec))
    da = a_vec - ma
    ss_a = float(np.dot(da, da))

    for i in range(iters):
        perm = rng.permutation(ny * nx)
        b_shuf = blocks_b[perm].reshape(ny, nx, bs, bs).transpose(0, 2, 1, 3).reshape(hc, wc)
        b_vec = b_shuf[m_crop] if m_crop is not None else b_shuf.ravel()
        db = b_vec - float(np.mean(b_vec))
        denom = math.sqrt(ss_a * float(np.dot(db, db)))
        r_rand[i] = float(np.dot(da, db)) / denom if denom > 1e-18 else 0.0

    ge_count = int(np.sum(r_rand >= r_obs))
    lt_count = int(np.sum(r_rand < r_obs))
    costes_p = lt_count / float(iters)
    p_value = (1.0 + ge_count) / (iters + 1.0)
    counts, edges = np.histogram(r_rand, bins=20)

    return {
        "r_obs": _clean_float(r_obs),
        "r_rand_mean": _clean_float(float(np.mean(r_rand))),
        "r_rand_sd": _clean_float(float(np.std(r_rand))),
        "costes_p": _clean_float(costes_p, 4),
        "p_value": _clean_float(p_value),
        "jacop_pct": round(100.0 * costes_p, 2),
        "iterations": iters,
        "block_size": bs,
        "psf_px": round(eff_psf, 2),
        "hist_edges": [round(float(v), 5) for v in edges],
        "hist_counts": [int(c) for c in counts],
    }


def suggest_psf_px(file_rec: dict[str, Any] | None, ch_a: int = 0, ch_b: int = 1) -> float | None:
    """Estimate optical PSF width in pixels from voxel size, objective NA, and emission nm."""
    if not file_rec:
        return None
    voxel = file_rec.get("voxel_um") or []
    um_per_px = float(voxel[0]) if voxel and voxel[0] and file_rec.get("calibrated") is not False else 0.0
    na = float(file_rec.get("na") or 0.0)
    if um_per_px <= 0.0 or na <= 0.0:
        return None
    channels = file_rec.get("channels") or []
    ems = [float(channels[i]["emission_nm"]) for i in (ch_a, ch_b) if 0 <= i < len(channels) and channels[i].get("emission_nm")]
    em_nm = sum(ems) / len(ems) if ems else 520.0
    psf_um = 0.61 * (em_nm / 1000.0) / na
    return round(max(1.5, min(25.0, psf_um / um_per_px)), 1)


def diagnose_warnings(
    a: np.ndarray,
    b: np.ndarray,
    reg: dict[str, Any],
    thr: dict[str, Any],
    has_mask: bool,
) -> list[dict[str, Any]]:
    """Generate Coloc 2 diagnostic warnings (high y-intercept, negative r, non-convergence, saturation, large background)."""
    warnings: list[dict[str, Any]] = []
    r_val = reg.get("r")
    if r_val is not None and r_val <= 0.0:
        warnings.append({"code": "negative_correlation", "severity": "info"})

    if thr.get("method_requested") in ("bisection", "costes") and thr.get("costes_converged") is False:
        warnings.append({"code": "threshold_not_converged", "severity": "warning", "fallback": thr.get("method_used")})

    intercept = reg.get("tls_intercept")
    mean_b = float(np.mean(b)) if b.size else 0.0
    if intercept is not None and abs(mean_b) > 1e-6:
        ratio = abs(float(intercept)) / abs(mean_b)
        if ratio > 0.05 and r_val is not None and r_val > 0.1:
            warnings.append(
                {
                    "code": "y_intercept_high",
                    "severity": "warning",
                    "ratio": round(ratio, 3),
                    "intercept": round(float(intercept), 2),
                }
            )

    def sat_pct(arr: np.ndarray) -> float:
        if arr.size < 4:
            return 0.0
        mx = float(np.max(arr))
        for ceil in (255.0, 4095.0, 65535.0):
            if abs(mx - ceil) <= 0.5:
                return 100.0 * float(np.mean(arr >= ceil - 0.5))
        return 0.0

    sa = sat_pct(a)
    sb = sat_pct(b)
    if sa >= 1.0 or sb >= 1.0:
        warnings.append({"code": "saturated_pixels", "severity": "warning", "pct_a": round(sa, 2), "pct_b": round(sb, 2)})

    if not has_mask and a.size > 0:
        a_lo, b_lo = float(np.min(a)), float(np.min(b))
        bg_frac = float(np.mean((a <= a_lo + 1e-6) & (b <= b_lo + 1e-6)))
        if bg_frac >= 0.65:
            warnings.append({"code": "zero_heavy_background", "severity": "info", "pct": round(100.0 * bg_frac, 1)})

    return warnings


def cytofluorogram_hist(a: np.ndarray, b: np.ndarray, bins: int = 128) -> dict[str, Any]:
    """Sparse 2D intensity histogram for the cytofluorogram scatter density plot."""
    if a.size == 0 or b.size == 0:
        return {"bins": bins, "a_min": 0.0, "a_max": 1.0, "b_min": 0.0, "b_max": 1.0, "max_count": 0, "cells": []}
    a_min, a_max = float(np.min(a)), float(np.max(a))
    b_min, b_max = float(np.min(b)), float(np.max(b))
    if a_max <= a_min:
        a_max = a_min + 1.0
    if b_max <= b_min:
        b_max = b_min + 1.0
    nb = max(16, min(256, int(bins)))
    hist, _, _ = np.histogram2d(a, b, bins=nb, range=[[a_min, a_max], [b_min, b_max]])
    nz_x, nz_y = np.nonzero(hist)
    cells = [[int(ix), int(iy), int(hist[ix, iy])] for ix, iy in zip(nz_x, nz_y)]
    return {
        "bins": nb,
        "a_min": round(a_min, 3),
        "a_max": round(a_max, 3),
        "b_min": round(b_min, 3),
        "b_max": round(b_max, 3),
        "max_count": int(hist.max()) if hist.size else 0,
        "cells": cells,
    }


def _to_8bit_factor(plane: np.ndarray) -> tuple[float, float]:
    lo = float(np.min(plane))
    hi = float(np.max(plane))
    if plane.dtype == np.uint8:
        return 0.0, 255.0
    if hi <= lo:
        return lo, lo + 1.0
    return lo, hi


def auto_default_line(
    planes: list[np.ndarray],
    ch_a: int,
    ch_b: int,
    um_per_px: float | None = None,
    *,
    length_um: float | None = None,
    length_px: float | None = None,
    angle_deg: float = 0.0,
    line_width: int = 3,
    scale: str = "raw",
    smooth: float = 1.0,
    channels: list[int] | None = None,
    line_id: str = "l_auto",
    name: str = "L1",
) -> dict[str, Any]:
    """Place a smart profile line centered on this image's own brightest colocalized region."""
    pa = np.asarray(planes[ch_a], dtype=np.float32)
    pb = np.asarray(planes[ch_b], dtype=np.float32)
    h, w = pa.shape[-2], pa.shape[-1]

    def norm01(arr: np.ndarray) -> np.ndarray:
        lo = float(np.percentile(arr, 1.0)) if arr.size > 16 else float(np.min(arr))
        hi = float(np.percentile(arr, 99.8)) if arr.size > 16 else float(np.max(arr))
        return np.clip((arr - lo) / max(hi - lo, 1e-6), 0.0, 1.0)

    na = norm01(pa)
    nb = norm01(pb)
    score = 0.65 * np.sqrt(na * nb) + 0.35 * 0.5 * (na + nb)
    sigma = max(2.0, min(h, w) / 64.0)
    blurred = ndimage.gaussian_filter(score, sigma=sigma)
    if float(np.max(blurred)) > 1e-6:
        idx_y, idx_x = np.unravel_index(int(np.argmax(blurred)), blurred.shape)
        cy, cx = float(idx_y), float(idx_x)
    else:
        cy, cx = h / 2.0, w / 2.0

    if length_um is not None and length_um > 0 and um_per_px and um_per_px > 0:
        target_len = float(length_um) / float(um_per_px)
    elif length_px is not None and length_px > 0:
        target_len = float(length_px)
    elif um_per_px and um_per_px > 0:
        target_len = min(w * 0.56, max(40.0, 20.0 / um_per_px))
    else:
        target_len = w * 0.44

    rad = math.radians(float(angle_deg))
    ux, uy = math.cos(rad), math.sin(rad)
    min_x, max_x = 1.0, max(1.0, w - 2.0)
    min_y, max_y = 1.0, max(1.0, h - 2.0)
    span_x = (max_x - min_x) / abs(ux) if abs(ux) > 1e-6 else float("inf")
    span_y = (max_y - min_y) / abs(uy) if abs(uy) > 1e-6 else float("inf")
    max_len = max(1.0, min(span_x, span_y))
    use_len = max(min(4.0, max_len), min(target_len, max_len))
    half = use_len / 2.0

    x0, x1 = cx - ux * half, cx + ux * half
    y0, y1 = cy - uy * half, cy + uy * half

    min_xs, max_xs = min(x0, x1), max(x0, x1)
    if min_xs < min_x:
        shift_x = min_x - min_xs
        x0 += shift_x
        x1 += shift_x
    elif max_xs > max_x:
        shift_x = max_xs - max_x
        x0 -= shift_x
        x1 -= shift_x

    min_ys, max_ys = min(y0, y1), max(y0, y1)
    if min_ys < min_y:
        shift_y = min_y - min_ys
        y0 += shift_y
        y1 += shift_y
    elif max_ys > max_y:
        shift_y = max_ys - max_y
        y0 -= shift_y
        y1 -= shift_y

    x0 = max(0.0, min(max(0.0, w - 1.0), x0))
    x1 = max(0.0, min(max(0.0, w - 1.0), x1))
    y0 = max(0.0, min(max(0.0, h - 1.0), y0))
    y1 = max(0.0, min(max(0.0, h - 1.0), y1))

    return {
        "id": line_id,
        "name": name,
        "points": [[round(x0, 1), round(y0, 1)], [round(x1, 1), round(y1, 1)]],
        "line_width": max(1, min(21, int(line_width))),
        "scale": scale if scale in PROFILE_SCALES else "raw",
        "smooth": round(max(0.0, min(5.0, float(smooth))), 2),
        "channels": channels,
    }


def sample_line_profile(
    planes: list[np.ndarray],
    channels_meta: list[dict[str, Any]],
    channel_indices: list[int],
    points: list[list[float]],
    um_per_px: float | None = None,
    line_width: int = 1,
    scale: str = "raw",
    channel_a: int = 0,
    channel_b: int = 1,
    smooth: float = 0.0,
) -> dict[str, Any]:
    """Sample multi-channel intensity profiles along a straight line or polyline."""
    if len(points) < 2:
        raise ValueError("Line profile requires at least 2 points.")
    pts = np.asarray([[float(p[0]), float(p[1])] for p in points], dtype=np.float64)
    diffs = np.diff(pts, axis=0)
    seg_lens = np.hypot(diffs[:, 0], diffs[:, 1])
    total_len = float(np.sum(seg_lens))
    if total_len < 1e-3:
        total_len = 1.0

    n = min(4096, max(2, int(math.ceil(total_len)) + 1))
    cum = np.concatenate([[0.0], np.cumsum(seg_lens)])
    s_vals = np.linspace(0.0, cum[-1], n)

    xs = np.empty(n, dtype=np.float64)
    ys = np.empty(n, dtype=np.float64)
    nxs = np.empty(n, dtype=np.float64)
    nys = np.empty(n, dtype=np.float64)

    for seg_i in range(len(seg_lens)):
        s0, s1 = cum[seg_i], cum[seg_i + 1]
        slen = seg_lens[seg_i]
        dx = diffs[seg_i, 0] / max(slen, 1e-9)
        dy = diffs[seg_i, 1] / max(slen, 1e-9)
        nx, ny = -dy, dx
        if seg_i == len(seg_lens) - 1:
            mask = (s_vals >= s0) & (s_vals <= s1 + 1e-9)
        else:
            mask = (s_vals >= s0) & (s_vals < s1)
        t = (s_vals[mask] - s0) / max(slen, 1e-9)
        xs[mask] = pts[seg_i, 0] + t * diffs[seg_i, 0]
        ys[mask] = pts[seg_i, 1] + t * diffs[seg_i, 1]
        nxs[mask] = nx
        nys[mask] = ny

    lw = max(1, min(21, int(line_width)))
    offsets = np.linspace(-(lw - 1) / 2.0, (lw - 1) / 2.0, lw) if lw > 1 else np.array([0.0])

    h, w = planes[0].shape[-2], planes[0].shape[-1]
    sample_x = np.clip(xs[:, None] + nxs[:, None] * offsets[None, :], 0.0, max(0.0, w - 1.0))
    sample_y = np.clip(ys[:, None] + nys[:, None] * offsets[None, :], 0.0, max(0.0, h - 1.0))

    raw_by_idx: dict[int, np.ndarray] = {}
    channels_out: list[dict[str, Any]] = []
    scale_mode = scale if scale in PROFILE_SCALES else "raw"

    needed = list(dict.fromkeys([*channel_indices, channel_a, channel_b]))
    for idx in needed:
        if idx < 0 or idx >= len(planes):
            continue
        arr = np.asarray(planes[idx], dtype=np.float32)
        sampled = ndimage.map_coordinates(arr, [sample_y.ravel(), sample_x.ravel()], order=1, mode="nearest")
        prof_raw = sampled.reshape(n, lw).mean(axis=1)
        raw_by_idx[idx] = prof_raw

    smooth_sigma = max(0.0, min(5.0, float(smooth or 0.0)))
    for idx in channel_indices:
        if idx not in raw_by_idx:
            continue
        prof_raw = raw_by_idx[idx]
        if scale_mode == "8bit":
            lo, hi = _to_8bit_factor(planes[idx])
            vals = np.clip((prof_raw - lo) / max(hi - lo, 1e-9), 0.0, 1.0) * 255.0
        elif scale_mode == "normalized":
            vmin = float(np.min(prof_raw))
            vmax = float(np.max(prof_raw))
            vals = (prof_raw - vmin) / max(vmax - vmin, 1e-9) * 100.0
        else:
            vals = prof_raw
        if smooth_sigma > 0.0 and vals.size >= 4:
            vals = ndimage.gaussian_filter1d(vals.astype(np.float64), sigma=smooth_sigma, mode="nearest")

        meta = channels_meta[idx] if idx < len(channels_meta) else {}
        channels_out.append(
            {
                "index": idx,
                "name": meta.get("name") or f"C{idx + 1}",
                "color": list(meta.get("color") or [255, 255, 255])[:3],
                "values": [round(float(v), 3) for v in vals],
                "min": round(float(np.min(vals)), 3),
                "max": round(float(np.max(vals)), 3),
                "mean": round(float(np.mean(vals)), 3),
            }
        )

    # Line-level colocalization metrics between channel_a and channel_b (always on raw sampled profiles)
    line_metrics: dict[str, float | None] = {}
    if channel_a in raw_by_idx and channel_b in raw_by_idx:
        pa = raw_by_idx[channel_a].astype(np.float64)
        pb = raw_by_idx[channel_b].astype(np.float64)
        reg = pearson_and_regression(pa, pb)
        ov = manders_overlap(pa, pb)
        ta = _skimage_threshold(pa, "otsu")
        tb = _skimage_threshold(pb, "otsu")
        ms = manders_split(pa, pb, ta, tb)
        icq_val = li_ica(pa, pb, max_points=64)["icq"]
        line_metrics = {
            "pearson_r": _clean_float(reg["r"]),
            "r2": _clean_float(reg["r2"]),
            "spearman_rho": _clean_float(spearman_rho(pa, pb)),
            "kendall_tau": _clean_float(kendall_tau(pa, pb)),
            "overlap_r": _clean_float(ov["overlap_r"]),
            "manders_m1": _clean_float(ms["manders_m1"]),
            "manders_m2": _clean_float(ms["manders_m2"]),
            "manders_tm1": _clean_float(ms["manders_tm1"]),
            "manders_tm2": _clean_float(ms["manders_tm2"]),
            "icq": icq_val,
        }

    dist_px = [round(float(s), 3) for s in s_vals]
    dist_um = [round(float(s * um_per_px), 4) for s in s_vals] if um_per_px else None

    return {
        "n": n,
        "length_px": round(total_len, 3),
        "length_um": round(total_len * um_per_px, 4) if um_per_px else None,
        "line_width": lw,
        "scale": scale_mode,
        "smooth": round(smooth_sigma, 2),
        "distances_px": dist_px,
        "distances_um": dist_um,
        "channels": channels_out,
        "metrics": line_metrics,
    }


def detect_nucleus_channel(channels_meta: list[dict[str, Any]], n_planes: int) -> int | None:
    """Return the first nuclear (DAPI/Hoechst) channel index if present."""
    from nd2utils import edu

    for i in range(n_planes):
        meta = channels_meta[i] if i < len(channels_meta) else {}
        if edu.channel_kind(meta) == "nucleus":
            return i
    return None


def _mask_to_polygon(binary_crop: np.ndarray, x0: int, y0: int, w: int, h: int, max_points: int = 40) -> list[list[float]]:
    """Extract an outer polygon contour [x, y] from a cropped binary mask."""
    from skimage.measure import find_contours

    padded = np.pad(binary_crop, 1).astype(np.uint8)
    contours = find_contours(padded, 0.5)
    if not contours:
        return []
    pts = max(contours, key=len)[:-1]
    if len(pts) < 3:
        return []
    if len(pts) > max_points:
        idx = np.linspace(0, len(pts) - 1, max_points, dtype=int)
        pts = pts[idx]
    out: list[list[float]] = []
    max_x = max(0.0, float(w - 1))
    max_y = max(0.0, float(h - 1))
    for row, col in pts:
        px = min(max_x, max(0.0, float(col) + x0 - 0.5))
        py = min(max_y, max(0.0, float(row) + y0 - 0.5))
        out.append([round(px, 1), round(py, 1)])
    return out


def auto_segment_rois(
    planes: list[np.ndarray],
    channels_meta: list[dict[str, Any]],
    ch_a: int,
    ch_b: int,
    *,
    mode: str = "cell_expand",
    seed_channel: int | None = None,
    threshold_method: str = "otsu",
    threshold_factor: float = 1.0,
    expand_px: int = 0,
    split_touching: bool = True,
    split_strength: float = 2.0,
    min_area: int = 0,
    max_area: int = 0,
    exclude_border: bool = True,
    double_positive_only: bool = False,
    max_cells: int = 150,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Automatically segment single-cell / nuclear / cytoplasm ROIs for per-cell colocalization."""
    from nd2utils import edu

    if mode not in AUTO_ROI_MODES:
        raise ValueError(f"Unsupported auto-ROI mode: {mode}")
    if threshold_method not in AUTO_ROI_THRESHOLD_METHODS:
        raise ValueError(f"Unsupported threshold method: {threshold_method}")

    threshold_factor = min(5.0, max(0.2, float(threshold_factor)))
    expand_px = min(300, max(0, int(expand_px)))
    split_strength = min(50.0, max(0.2, float(split_strength)))
    max_cells = min(500, max(1, int(max_cells)))
    min_area = max(0, int(min_area))
    max_area = max(0, int(max_area))

    n_planes = len(planes)
    if n_planes == 0:
        raise ValueError("Image has no channels.")
    h, w = planes[0].shape[-2], planes[0].shape[-1]

    if mode == "signal":
        if seed_channel is not None and 0 <= seed_channel < n_planes:
            seg_plane = np.asarray(planes[seed_channel], dtype=np.float32)
            seed_idx: int | None = int(seed_channel)
        else:
            def _norm01(arr: np.ndarray) -> np.ndarray:
                f = np.asarray(arr, dtype=np.float32)
                lo = float(np.percentile(f, 1.0)) if f.size > 16 else float(np.min(f))
                hi = float(np.percentile(f, 99.8)) if f.size > 16 else float(np.max(f))
                return np.clip((f - lo) / max(hi - lo, 1e-6), 0.0, 1.0)

            seg_plane = np.maximum(_norm01(planes[ch_a]), _norm01(planes[ch_b])) * 1000.0
            seed_idx = None
    else:
        if seed_channel is not None and 0 <= seed_channel < n_planes:
            seed_idx = int(seed_channel)
        else:
            seed_idx = detect_nucleus_channel(channels_meta, n_planes)
        if seed_idx is None:
            raise ValueError("No nuclear (DAPI/Hoechst) channel detected. Choose a seed channel or switch to Fluorescence Signal mode.")
        seg_plane = np.asarray(planes[seed_idx], dtype=np.float32)

    sigma = 1.5
    smooth0 = ndimage.gaussian_filter(seg_plane, sigma)
    diameter = edu.estimate_diameter(smooth0)
    bg_radius = max(12.0, 1.5 * diameter) if mode == "signal" else max(8.0, 1.2 * diameter)
    seg_img, _ = edu.prepare(seg_plane, sigma, bg_radius)
    seed_labels, _, median_area = edu.segment(
        seg_img,
        method=threshold_method,
        factor=threshold_factor,
        manual=0.0,
        diameter=diameter,
        split=bool(split_touching),
        strength=split_strength,
        min_area=min_area,
        max_area=max_area,
        exclude_border=False,
    )
    eff_diameter = 2.0 * math.sqrt(median_area / math.pi) if median_area > 0 else float(diameter)
    n_seed = int(seed_labels.max())
    if n_seed == 0:
        return [], {
            "mode": mode,
            "seed_channel": seed_idx,
            "detected": 0,
            "kept": 0,
            "expand_px": 0,
            "diameter": round(float(eff_diameter), 1),
        }

    border_ids = set(np.unique(np.concatenate([seed_labels[0], seed_labels[-1], seed_labels[:, 0], seed_labels[:, -1]]))) - {0}

    if mode in ("cell_expand", "cytoplasm"):
        eff_expand = int(expand_px) if expand_px > 0 else int(round(max(6.0, min(120.0, 0.45 * eff_diameter))))
        dist, (iy, ix) = ndimage.distance_transform_edt(seed_labels == 0, return_indices=True)
        nearest = seed_labels[iy, ix]
        outer_labels = np.where((seed_labels > 0) | (dist <= eff_expand), nearest, 0).astype(np.int32)
    else:
        eff_expand = 0
        outer_labels = seed_labels

    candidates = [k for k in range(1, n_seed + 1) if not (exclude_border and k in border_ids)]
    detected_count = len(candidates)

    outer_slices = ndimage.find_objects(outer_labels)
    seed_slices = ndimage.find_objects(seed_labels)

    if double_positive_only and candidates:
        pa_bg = subtract_background(planes[ch_a])
        pb_bg = subtract_background(planes[ch_b])
        thr_a = _skimage_threshold(pa_bg, "otsu") * 0.6
        thr_b = _skimage_threshold(pb_bg, "otsu") * 0.6
    else:
        pa_bg = pb_bg = None
        thr_a = thr_b = 0.0

    kept_cells: list[tuple[float, float, list[list[float]], list[list[float]] | None]] = []
    for k in candidates:
        sl = outer_slices[k - 1] if k - 1 < len(outer_slices) else None
        if sl is None:
            continue
        y0, y1 = sl[0].start, sl[0].stop
        x0, x1 = sl[1].start, sl[1].stop
        outer_crop = outer_labels[sl] == k
        if not np.any(outer_crop):
            continue

        if mode == "cytoplasm":
            ring_crop = outer_crop & (seed_labels[sl] != k)
            if int(ring_crop.sum()) < 16:
                continue
        else:
            ring_crop = outer_crop

        if double_positive_only and pa_bg is not None and pb_bg is not None:
            pa_vals = pa_bg[sl][ring_crop]
            pb_vals = pb_bg[sl][ring_crop]
            if pa_vals.size == 0 or float(np.percentile(pa_vals, 90)) <= thr_a or float(np.percentile(pb_vals, 90)) <= thr_b:
                continue

        outer_pts = _mask_to_polygon(outer_crop, x0, y0, w, h)
        if len(outer_pts) < 3:
            continue

        hole_pts: list[list[float]] | None = None
        if mode == "cytoplasm":
            ssl = seed_slices[k - 1] if k - 1 < len(seed_slices) else None
            if ssl is None:
                continue
            sy0, sx0 = ssl[0].start, ssl[1].start
            hole_pts = _mask_to_polygon(seed_labels[ssl] == k, sx0, sy0, w, h)
            if len(hole_pts) < 3:
                continue

        ys_c, xs_c = np.where(outer_crop)
        cx = float(xs_c.mean()) + x0
        cy = float(ys_c.mean()) + y0
        kept_cells.append((cy, cx, outer_pts, hole_pts))

    row_band = max(20.0, eff_diameter * 0.8)
    kept_cells.sort(key=lambda item: (int(item[0] // row_band), item[1]))
    kept_cells = kept_cells[:max_cells]

    rois: list[dict[str, Any]] = []
    for idx, (_cy, _cx, outer_pts, hole_pts) in enumerate(kept_cells, start=1):
        roi: dict[str, Any] = {
            "id": f"cell_{idx}",
            "name": f"Cell {idx}",
            "type": "polygon",
            "points": outer_pts,
            "source": "auto",
            "mode": mode,
        }
        if hole_pts is not None:
            roi["holes"] = [hole_pts]
        rois.append(roi)

    return rois, {
        "mode": mode,
        "seed_channel": seed_idx,
        "detected": detected_count,
        "kept": len(rois),
        "expand_px": eff_expand,
        "diameter": round(float(eff_diameter), 1),
    }


def analyze_region(
    plane_a: np.ndarray,
    plane_b: np.ndarray,
    mask: np.ndarray | None,
    params: ColocParams,
    um_per_px: float | None = None,
    *,
    compact: bool = False,
) -> dict[str, Any]:
    """Run the full Fiji Coloc 2 suite on the whole image or a masked ROI."""
    if mask is not None:
        ys, xs = np.where(mask)
        if ys.size == 0:
            a = np.empty(0, dtype=np.float64)
            b = np.empty(0, dtype=np.float64)
        else:
            y0, y1 = int(ys.min()), int(ys.max()) + 1
            x0, x1 = int(xs.min()), int(xs.max()) + 1
            pa_crop = plane_a[y0:y1, x0:x1]
            pb_crop = plane_b[y0:y1, x0:x1]
            sel = np.asarray(mask[y0:y1, x0:x1], dtype=bool)
            if params.zero_zero_exclude:
                sel = sel & ((pa_crop > 0) | (pb_crop > 0))
            a = np.asarray(pa_crop[sel], dtype=np.float64)
            b = np.asarray(pb_crop[sel], dtype=np.float64)
    else:
        if params.zero_zero_exclude:
            sel = (plane_a > 0) | (plane_b > 0)
            a = np.asarray(plane_a[sel], dtype=np.float64)
            b = np.asarray(plane_b[sel], dtype=np.float64)
        else:
            a = np.asarray(plane_a, dtype=np.float64).ravel()
            b = np.asarray(plane_b, dtype=np.float64).ravel()

    if a.size < 4:
        return {
            "pixel_count": int(a.size),
            "error": "Region contains too few pixels.",
            "metrics": {k: None for k in KEY_METRICS},
            "warnings": [],
        }

    reg = pearson_and_regression(a, b)
    rho = spearman_rho(a, b)
    tau = kendall_tau(a, b)
    ov = manders_overlap(a, b)
    thr = compute_thresholds(a, b, params)
    ta = float(thr["ta"])
    tb = float(thr["tb"])
    ms = manders_split(a, b, ta, tb)

    above_mask = (a > ta) & (b > tb)
    below_mask = (a <= ta) | (b <= tb)
    reg_above = pearson_and_regression(a[above_mask], b[above_mask]) if int(above_mask.sum()) >= 3 else {"r": None}
    reg_below = pearson_and_regression(a[below_mask], b[below_mask]) if int(below_mask.sum()) >= 3 else {"r": None}
    ica = li_ica(a, b, max_points=400 if compact else 1500)
    cyto = cytofluorogram_hist(a, b, bins=min(params.cyto_bins, 64) if compact else params.cyto_bins)
    ccf = van_steensel_ccf(plane_a, plane_b, mask, params.ccf_max_shift, um_per_px) if params.compute_ccf else None
    rand = (
        costes_randomization(
            plane_a,
            plane_b,
            mask,
            psf_px=params.psf_px,
            block_size=params.costes_block_size,
            iterations=params.costes_rand_iterations,
            um_per_px=um_per_px,
        )
        if params.compute_costes_rand
        else None
    )
    warnings = diagnose_warnings(a, b, reg, thr, has_mask=mask is not None)

    metrics = {
        "pearson_r": _clean_float(reg["r"]),
        "pearson_r_above": _clean_float(reg_above["r"]),
        "pearson_r_below": _clean_float(reg_below["r"]),
        "r2": _clean_float(reg["r2"]),
        "spearman_rho": _clean_float(rho),
        "kendall_tau": _clean_float(tau),
        "overlap_r": _clean_float(ov["overlap_r"]),
        "k1": _clean_float(ov["k1"]),
        "k2": _clean_float(ov["k2"]),
        "manders_m1": _clean_float(ms["manders_m1"]),
        "manders_m2": _clean_float(ms["manders_m2"]),
        "manders_tm1": _clean_float(ms["manders_tm1"]),
        "manders_tm2": _clean_float(ms["manders_tm2"]),
        "icq": ica["icq"],
        "coloc_pixels": ms["coloc_pixels"],
        "coloc_area_pct": _clean_float(ms["coloc_area_pct"], 4),
        "a_above_pct": _clean_float(ms["a_above_pct"], 4),
        "b_above_pct": _clean_float(ms["b_above_pct"], 4),
        "ols_slope": _clean_float(reg["ols_slope"]),
        "ols_intercept": _clean_float(reg["ols_intercept"]),
        "tls_slope": _clean_float(reg["tls_slope"]),
        "tls_intercept": _clean_float(reg["tls_intercept"]),
    }

    return {
        "pixel_count": int(a.size),
        "metrics": metrics,
        "thresholds": {
            "method_requested": thr["method_requested"],
            "method_used": thr["method_used"],
            "ta": _clean_float(ta, 4),
            "tb": _clean_float(tb, 4),
            "costes_converged": thr["costes_converged"],
            "r_below": _clean_float(thr["r_below"]) if thr.get("r_below") is not None else _clean_float(reg_below["r"]),
        },
        "warnings": warnings,
        "cytofluorogram": cyto,
        "ica": ica,
        "ccf": ccf,
        "randomization": rand,
    }


def analyze_image(
    planes: list[np.ndarray],
    channels_meta: list[dict[str, Any]],
    params: ColocParams,
    um_per_px: float | None = None,
    rois: list[dict[str, Any]] | None = None,
    lines: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Analyze a multi-channel 2D image: global JACoP, per-ROI JACoP, and line profiles."""
    if not planes:
        raise ValueError("Image has no channels.")
    h, w = planes[0].shape[-2], planes[0].shape[-1]
    ch_a, ch_b, prof_chs = resolve_channels(channels_meta, len(planes), params)

    work_planes: list[np.ndarray] = []
    if params.background_subtract:
        for p in planes:
            work_planes.append(subtract_background(p, params.background_radius))
    else:
        work_planes = [np.asarray(p, dtype=np.float32) for p in planes]

    pa, pb = work_planes[ch_a], work_planes[ch_b]
    global_res = analyze_region(pa, pb, None, params, um_per_px)

    roi_results: dict[str, Any] = {}
    compact_rois = len(rois or []) > 10
    for roi in rois or []:
        rid = str(roi.get("id") or "")
        if not rid:
            continue
        mask = rasterize_roi((h, w), roi)
        roi_results[rid] = {
            "id": rid,
            "name": str(roi.get("name") or rid),
            **analyze_region(pa, pb, mask, params, um_per_px, compact=compact_rois),
        }

    line_profiles: dict[str, Any] = {}
    prof_source = work_planes if params.background_subtract else planes
    for ln in lines or []:
        lid = str(ln.get("id") or "")
        pts = ln.get("points") or []
        if not lid or len(pts) < 2:
            continue
        l_chs = ln.get("channels")
        if isinstance(l_chs, list) and l_chs:
            use_chs = [int(i) for i in l_chs if 0 <= int(i) < len(planes)] or prof_chs
        else:
            use_chs = prof_chs
        lw = int(ln.get("line_width") or params.line_width or 1)
        sc = str(ln.get("scale") or params.profile_scale or "raw")
        sm = float(ln.get("smooth") or 0.0)
        try:
            lp = sample_line_profile(
                prof_source,
                channels_meta,
                use_chs,
                pts,
                um_per_px=um_per_px,
                line_width=lw,
                scale=sc,
                channel_a=ch_a,
                channel_b=ch_b,
                smooth=sm,
            )
            lp["id"] = lid
            lp["name"] = str(ln.get("name") or lid)
            line_profiles[lid] = lp
        except Exception:
            continue

    ch_list = [
        {
            "index": i,
            "name": (channels_meta[i].get("name") if i < len(channels_meta) else None) or f"C{i + 1}",
            "color": list((channels_meta[i].get("color") if i < len(channels_meta) else None) or [255, 255, 255])[:3],
        }
        for i in range(len(planes))
    ]

    return {
        "width": int(w),
        "height": int(h),
        "um_per_px": um_per_px,
        "channels": ch_list,
        "channel_a": ch_a,
        "channel_b": ch_b,
        "profile_channels": prof_chs,
        "global": global_res,
        "roi_results": roi_results,
        "line_profiles": line_profiles,
    }
