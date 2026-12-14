"""Brightfield IHC quantification (DAB / haematoxylin), single images and whole slides.

Method follows the commonly used QuPath / ImageJ workflow:

* colour deconvolution (Ruifrok & Johnston 2001, H-DAB vectors) of optical density
  OD = -log10(I / I0), with I0 estimated from the empty glass;
* tissue detection on a low-resolution overview (OD sum threshold);
* nucleus detection on haematoxylin (or haematoxylin + DAB) OD, background subtraction,
  hole filling and distance-transform watershed; cells = nuclei expanded by a fixed distance;
* per-cell mean DAB OD in the scoring compartment (nucleus, cytoplasm, membrane or cell),
  classified 0 / 1+ / 2+ / 3+ against three thresholds;
* scores: % positive, H-score = 1·%1+ + 2·%2+ + 3·%3+ (0-300, McCarty 1985),
  Allred score (proportion 0-5 + intensity 0-3; Allred 1998), IRS (Remmele & Stegner 1987:
  proportion 0-4 × intensity 0-3), positive cells / mm²,
  plus pixel-level DAB-positive area fraction and pixel H-score.

Classification runs on fixed 0.005 OD histogram bins so thresholds can be changed later
without re-running detection, and backend and frontend agree.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any, Callable

import numpy as np
from scipy import ndimage as ndi
from skimage import measure, morphology, segmentation

BIN = 0.005
N_BINS = 600  # 0 … 3 OD
COMPARTMENTS = ("nucleus", "cytoplasm", "membrane", "cell")
CELL_KEYS = ("x_um", "y_um", "nucleus_area_um2", "cell_area_um2", "hematoxylin") + COMPARTMENTS

# Ruifrok & Johnston H-DAB (rows: haematoxylin, DAB, residual). QuPath defaults
# (0.651 0.701 0.290 / 0.269 0.568 0.778) are very close.
STAIN_HDAB = np.array([[0.650, 0.704, 0.286], [0.268, 0.570, 0.776], [0.0, 0.0, 0.0]])


@dataclass
class IhcParams:
    analysis_um_per_px: float = 0.5  # detection resolution (~20x)
    stain_h: list[float] = field(default_factory=lambda: STAIN_HDAB[0].tolist())
    stain_dab: list[float] = field(default_factory=lambda: STAIN_HDAB[1].tolist())
    background: list[float] | None = None  # I0 per channel; None = estimate
    tissue_od: float = 0.15  # OD sum above which a pixel is tissue
    tissue_min_area_um2: float = 10000.0
    # "auto" = OD sum when scoring nuclei (brown nuclei of Ki-67/ER/PR carry little
    # haematoxylin), haematoxylin otherwise; or "hematoxylin" / "optical_density_sum".
    detect_channel: str = "auto"
    detect_threshold: float = 0.1
    background_radius_um: float = 8.0
    smooth_sigma_um: float = 1.0
    min_nucleus_um2: float = 10.0
    max_nucleus_um2: float = 400.0
    split_nuclei: bool = True
    nucleus_boundary: str = "half_max"  # or "threshold" (QuPath-like, detection threshold contour)
    cell_expansion_um: float = 5.0
    membrane_um: float = 1.0
    compartment: str = "nucleus"
    thresholds: list[float] = field(default_factory=lambda: [0.2, 0.4, 0.6])  # 1+ 2+ 3+
    pixel_dab_threshold: float = 0.2
    tile_px: int = 2048
    um_per_px_override: float | None = None  # for uncalibrated images

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "IhcParams":
        names = {f.name for f in fields(cls)}
        p = cls(**{k: v for k, v in (d or {}).items() if k in names})
        if p.compartment not in COMPARTMENTS:
            p.compartment = "nucleus"
        t = sorted(float(x) for x in (p.thresholds or [0.2, 0.4, 0.6])[:3])
        p.thresholds = (t + [t[-1]] * 3)[:3]
        return p

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --- stains ------------------------------------------------------------------------------


def stain_matrix(p: IhcParams) -> np.ndarray:
    m = np.array([p.stain_h, p.stain_dab, [0.0, 0.0, 0.0]], dtype=np.float64)
    m[:2] /= np.linalg.norm(m[:2], axis=1, keepdims=True)
    r = np.cross(m[0], m[1])
    m[2] = r / (np.linalg.norm(r) or 1.0)
    return np.linalg.inv(m)


def to_od(rgb: np.ndarray, background: np.ndarray) -> np.ndarray:
    x = rgb.astype(np.float32)
    bg = np.asarray(background, np.float32)
    return np.maximum(-np.log10(np.clip(x, 1.0, None) / bg), 0.0)


def deconvolve(od: np.ndarray, inv: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    c = od.reshape(-1, 3) @ inv.astype(np.float32)
    c = c.reshape(*od.shape[:2], 3).clip(min=0)
    return c[..., 0], c[..., 1]


def estimate_background(rgb: np.ndarray) -> list[float]:
    """I0 = mean of the brightest 1 % of non-black pixels (the empty glass)."""
    flat = rgb.reshape(-1, 3).astype(np.float64)
    flat = flat[flat.sum(1) > 0]
    if flat.size == 0:
        return [255.0] * 3
    s = flat.sum(1)
    top = flat[s >= np.quantile(s, 0.99)]
    return [float(max(v, 1.0)) for v in top.mean(0)]


# --- image source ------------------------------------------------------------------------


@dataclass
class Source:
    width: int  # level-0 px
    height: int
    um_per_px: float  # level 0
    read: Callable[[int, int, int, int, float], np.ndarray]  # x0, y0, w0, h0, scale -> RGB


def _as_rgb(planes: list[np.ndarray]) -> np.ndarray:
    if len(planes) >= 3:
        rgb = np.stack(planes[:3], -1)
    else:
        rgb = np.stack([planes[0]] * 3, -1)
    if rgb.dtype != np.uint8:
        hi = float(np.percentile(rgb, 99.9)) or 1.0
        rgb = (rgb.astype(np.float32) / hi * 255).clip(0, 255).astype(np.uint8)
    return rgb


def array_source(planes: list[np.ndarray], um_per_px: float) -> Source:
    rgb = _as_rgb(planes)
    h, w = rgb.shape[:2]

    def read(x0, y0, w0, h0, scale):
        out = np.zeros((h0, w0, 3), np.uint8)
        xs, ys = max(x0, 0), max(y0, 0)
        xe, ye = min(x0 + w0, w), min(y0 + h0, h)
        if xe > xs and ye > ys:
            out[ys - y0 : ye - y0, xs - x0 : xe - x0] = rgb[ys:ye, xs:xe]
        return _resize(out, scale)

    return Source(w, h, um_per_px, read)


def slide_source(slide, um_per_px: float) -> Source:
    from . import ometiff

    lv0 = slide.levels[0]
    downs = [lv0.width / lv.width for lv in slide.levels]

    def read(x0, y0, w0, h0, scale):
        want = 1.0 / scale  # level-0 px per output px
        li = max((i for i, d in enumerate(downs) if d <= want * 1.01), default=0)
        d = downs[li]
        lw, lh = slide.levels[li].width, slide.levels[li].height
        lx, ly = int(np.floor(x0 / d)), int(np.floor(y0 / d))
        lw_req, lh_req = max(1, int(np.ceil(w0 / d))), max(1, int(np.ceil(h0 / d)))
        out = np.zeros((lh_req, lw_req, 3), np.uint8)
        xs, ys = max(lx, 0), max(ly, 0)
        xe, ye = min(lx + lw_req, lw), min(ly + lh_req, lh)
        if xe > xs and ye > ys:
            chans = [ometiff.read_region(slide, li, c, xs, ys, xe - xs, ye - ys) for c in range(min(3, slide.n_channels))]
            out[ys - ly : ye - ly, xs - lx : xe - lx] = _as_rgb(chans)
        tw, th = max(1, round(w0 * scale)), max(1, round(h0 * scale))
        return _resize_to(out, tw, th)

    return Source(lv0.width, lv0.height, um_per_px, read)


def _resize(rgb: np.ndarray, scale: float) -> np.ndarray:
    if abs(scale - 1.0) < 1e-6:
        return rgb
    return _resize_to(rgb, max(1, round(rgb.shape[1] * scale)), max(1, round(rgb.shape[0] * scale)))


def _resize_to(rgb: np.ndarray, w: int, h: int) -> np.ndarray:
    if rgb.shape[1] == w and rgb.shape[0] == h:
        return rgb
    from PIL import Image

    return np.asarray(Image.fromarray(rgb).resize((w, h), Image.BILINEAR))


def _no_data(rgb: np.ndarray, bg: np.ndarray) -> np.ndarray:
    """Pure black (outside the scan) → glass, so it is not mistaken for dense tissue."""
    m = rgb.max(-1) == 0
    if m.any():
        rgb = rgb.copy()
        rgb[m] = np.asarray(bg).clip(0, 255).astype(np.uint8)
    return rgb


# --- tissue ------------------------------------------------------------------------------


def _remove_small(mask: np.ndarray, min_px: int) -> np.ndarray:
    """Drop connected components smaller than `min_px` (version-independent)."""
    if min_px <= 1 or not mask.any():
        return mask
    lab, n = ndi.label(mask)
    areas = np.bincount(lab.ravel())
    ok = areas >= min_px
    ok[0] = False
    return ok[lab]


def _close(mask: np.ndarray, r: float) -> np.ndarray:
    """Binary closing with a disk of radius `r` px via distance transforms (fast for large r)."""
    if r < 1 or not mask.any():
        return mask
    dil = ndi.distance_transform_edt(~mask) <= r
    return ndi.distance_transform_edt(dil) > r


def tissue_overview(src: Source, p: IhcParams, max_side: int = 2048, max_um: float = 8.0) -> tuple[np.ndarray, float, list[float]]:
    """(tissue mask at overview scale, overview µm/px, background I0).

    Overview resolution: as fine as the source allows while the longest side stays ≤ `max_side`,
    but never coarser than `max_um` µm/px. Single fields are therefore checked at full resolution.
    If nothing qualifies as tissue (e.g. a sparse cytospin field), the whole image is used."""
    long_side = max(src.width, src.height)
    if src.um_per_px > 0:
        ov_um = max(src.um_per_px, min(max_um, long_side * src.um_per_px / max_side))
        scale = src.um_per_px / ov_um
    else:
        ov_um, scale = 0.0, min(1.0, max_side / long_side)
    rgb = src.read(0, 0, src.width, src.height, scale)
    bg = p.background or estimate_background(rgb)
    rgb = _no_data(rgb, bg)
    od = to_od(rgb, bg).sum(-1)
    sigma = max(1.0, 2.0 / ov_um) if ov_um else 1.0
    mask = ndi.gaussian_filter(od, sigma) > p.tissue_od
    if ov_um > 0:
        mask = _close(mask, 10.0 / ov_um)
    mask = ndi.binary_fill_holes(mask)
    if ov_um > 0:
        mask = _remove_small(mask, max(1, int(p.tissue_min_area_um2 / ov_um**2)))
    if not mask.any():
        mask = np.ones_like(mask, dtype=bool)
    return mask, ov_um, list(bg)


# --- detection ---------------------------------------------------------------------------


def detect_mode(p: IhcParams) -> str:
    if p.detect_channel in ("hematoxylin", "optical_density_sum"):
        return p.detect_channel
    return "optical_density_sum" if p.compartment == "nucleus" else "hematoxylin"


def detect_cells(h: np.ndarray, dab: np.ndarray, um: float, p: IhcParams) -> tuple[np.ndarray, np.ndarray]:
    """(nucleus labels, cell labels) at the analysis scale `um` µm/px."""
    mode = detect_mode(p)
    base = h if mode == "hematoxylin" else h + dab
    sm = ndi.gaussian_filter(base, max(p.smooth_sigma_um / um, 0.5))
    r = max(1, int(round(p.background_radius_um / um)))
    bgimg = ndi.grey_opening(sm, size=(2 * r + 1, 2 * r + 1))
    mask = ndi.binary_fill_holes(sm - bgimg > p.detect_threshold)
    # Smoothing widens objects by ~sigma; trim the rim back to the true edge so the rim does not
    # dilute per-nucleus intensities.
    sig = ndi.gaussian_filter(base, 0.5) - bgimg
    mask = ndi.binary_fill_holes(mask & (sig > p.detect_threshold))
    mask = ndi.binary_opening(mask, structure=ndi.generate_binary_structure(2, 1))
    min_px = max(1, int(p.min_nucleus_um2 / um**2))
    mask = _remove_small(mask, min_px)
    if p.split_nuclei:
        dist = ndi.distance_transform_edt(mask)
        rad = max(1.5, np.sqrt(p.min_nucleus_um2 / np.pi) / um)
        peaks = morphology.h_maxima(ndi.gaussian_filter(dist, 1.0), 0.5) & (dist > rad * 0.6)
        markers, _ = ndi.label(peaks)
        nuc = segmentation.watershed(-dist, markers, mask=mask)
        rest, _ = ndi.label(mask & (nuc == 0))
        nuc = np.where(rest > 0, rest + nuc.max(), nuc)
    else:
        nuc, _ = ndi.label(mask)
    areas = np.bincount(nuc.ravel())
    bad = (areas < min_px) | (areas > p.max_nucleus_um2 / um**2)
    bad[0] = False
    nuc[bad[nuc]] = 0
    nuc, _, _ = segmentation.relabel_sequential(nuc)
    cells = segmentation.expand_labels(nuc, distance=p.cell_expansion_um / um)
    n = int(nuc.max())
    if n and p.nucleus_boundary == "half_max":
        # Per-nucleus FWHM boundary: independent of stain intensity and edge blur, so the
        # nuclear mean is not diluted by the soft rim a fixed threshold picks up.
        peak = np.zeros(n + 1, np.float32)
        peak[1:] = ndi.maximum(sig, nuc, index=np.arange(1, n + 1))
        nuc = np.where(sig >= np.maximum(p.detect_threshold, 0.5 * peak[nuc]), nuc, 0)
    return nuc.astype(np.int32), cells.astype(np.int32)


def _membrane(cells: np.ndarray, um: float, p: IhcParams) -> np.ndarray:
    k = max(1, int(round(p.membrane_um / um)))
    size = 2 * k + 1
    mx = ndi.maximum_filter(cells, size=size)
    mn = ndi.minimum_filter(cells, size=size)
    return (cells > 0) & ((mx != cells) | (mn != cells))


def _mean(values: np.ndarray, labels: np.ndarray, mask: np.ndarray | None, n: int) -> tuple[np.ndarray, np.ndarray]:
    lab = labels if mask is None else np.where(mask, labels, 0)
    cnt = np.bincount(lab.ravel(), minlength=n + 1)
    s = np.bincount(lab.ravel(), weights=values.ravel(), minlength=n + 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(cnt > 0, s / np.maximum(cnt, 1), np.nan)[1:], cnt[1:]


def _hist(v: np.ndarray) -> np.ndarray:
    v = v[np.isfinite(v)]
    idx = np.clip((v / BIN).astype(np.int64), 0, N_BINS - 1)
    return np.bincount(idx, minlength=N_BINS).astype(np.int64)


def analyze_tile(rgb: np.ndarray, bg: list[float], inv: np.ndarray, um: float, p: IhcParams,
                 keep: np.ndarray | None = None, tissue: np.ndarray | None = None,
                 offset: tuple[float, float] = (0.0, 0.0), with_labels: bool = False) -> dict[str, Any]:
    """Analyse one RGB tile at `um` µm/px. `keep` = pixels whose cells are counted (core of a
    padded tile ∩ ROI); `tissue` = tissue pixels for area metrics. `offset` = tile origin in µm."""
    rgb = _no_data(rgb, bg)
    od = to_od(rgb, bg)
    h, dab = deconvolve(od, inv)
    nuc, cells = detect_cells(h, dab, um, p)
    n = int(nuc.max())
    keep = np.ones(nuc.shape, bool) if keep is None else keep
    tissue = (od.sum(-1) > p.tissue_od) if tissue is None else tissue

    memb = _membrane(cells, um, p)
    cyto = (cells > 0) & (nuc == 0)
    m_nuc, a_nuc = _mean(dab, nuc, None, n)
    m_cyt, _ = _mean(dab, cells, cyto, n)
    m_mem, _ = _mean(dab, cells, memb, n)
    m_cel, a_cel = _mean(dab, cells, None, n)
    m_h, _ = _mean(h, nuc, None, n)

    if n:
        props = measure.regionprops_table(nuc, properties=("label", "centroid"))
        cy = np.zeros(n); cx = np.zeros(n)
        cy[props["label"] - 1] = props["centroid-0"]; cx[props["label"] - 1] = props["centroid-1"]
        iy = np.clip(cy.round().astype(int), 0, nuc.shape[0] - 1)
        ix = np.clip(cx.round().astype(int), 0, nuc.shape[1] - 1)
        sel = keep[iy, ix]
    else:
        cy = cx = np.zeros(0); sel = np.zeros(0, bool)

    cellrec = {
        "x_um": (cx[sel] * um + offset[0]).astype(np.float32),
        "y_um": (cy[sel] * um + offset[1]).astype(np.float32),
        "nucleus_area_um2": (a_nuc[sel] * um * um).astype(np.float32),
        "cell_area_um2": (a_cel[sel] * um * um).astype(np.float32),
        "hematoxylin": m_h[sel].astype(np.float32),
        "nucleus": m_nuc[sel].astype(np.float32),
        "cytoplasm": m_cyt[sel].astype(np.float32),
        "membrane": m_mem[sel].astype(np.float32),
        "cell": m_cel[sel].astype(np.float32),
    }
    tk = tissue & keep
    out = {
        "cells": cellrec,
        "hist": {c: _hist(cellrec[c]) for c in COMPARTMENTS},
        "pixel_hist": _hist(dab[tk]),
        "tissue_px": int(tk.sum()),
        "um_per_px": um,
    }
    if with_labels:
        label_of = np.zeros(n + 1, np.int32)
        label_of[1:][sel] = np.arange(1, int(sel.sum()) + 1)
        out["nuclei"] = label_of[nuc]
        out["labels"] = label_of[cells]
        out["rgb"] = rgb
        out["dab"] = dab
    return out


# --- whole image / slide -----------------------------------------------------------------


def analyze(src: Source, p: IhcParams, roi_um: tuple[float, float, float, float] | None = None,
            progress: Callable[[float], None] | None = None) -> dict[str, Any]:
    """Tile over the tissue (or `roi_um` = x, y, w, h in µm) and merge."""
    if src.um_per_px <= 0:
        raise ValueError("IHC analysis needs a calibrated image (µm per pixel).")
    um = max(p.analysis_um_per_px, src.um_per_px)
    scale = src.um_per_px / um
    inv = stain_matrix(p)
    tissue, ov_um, bg = tissue_overview(src, p)

    aw, ah = int(src.width * scale), int(src.height * scale)
    x0a, y0a, x1a, y1a = 0, 0, aw, ah
    if roi_um:
        rx, ry, rw, rh = roi_um
        x0a, y0a = max(0, int(rx / um)), max(0, int(ry / um))
        x1a, y1a = min(aw, int((rx + rw) / um)), min(ah, int((ry + rh) / um))
    pad = int(np.ceil((np.sqrt(p.max_nucleus_um2 / np.pi) + p.cell_expansion_um + p.background_radius_um) / um)) + 4
    T = p.tile_px
    tiles = [(x, y) for y in range(y0a, y1a, T) for x in range(x0a, x1a, T)]
    ratio = um / ov_um if ov_um else 1.0

    cells: dict[str, list[np.ndarray]] = {}
    hist = {c: np.zeros(N_BINS, np.int64) for c in COMPARTMENTS}
    phist = np.zeros(N_BINS, np.int64)
    tissue_px = 0
    for i, (tx, ty) in enumerate(tiles):
        cw, ch = min(T, x1a - tx), min(T, y1a - ty)
        oy0, ox0 = int(ty * ratio), int(tx * ratio)
        oy1, ox1 = int(np.ceil((ty + ch) * ratio)) + 1, int(np.ceil((tx + cw) * ratio)) + 1
        if not tissue[oy0:oy1, ox0:ox1].any():
            if progress: progress((i + 1) / len(tiles))
            continue
        bx, by = tx - pad, ty - pad
        bw, bh = cw + 2 * pad, ch + 2 * pad
        rgb = src.read(int(bx / scale), int(by / scale), int(np.ceil(bw / scale)), int(np.ceil(bh / scale)), scale)
        rgb = _resize_to(rgb, bw, bh)
        keep = np.zeros((bh, bw), bool)
        keep[pad : pad + ch, pad : pad + cw] = True
        yy = np.clip(((np.arange(bh) + by) * ratio).astype(int), 0, tissue.shape[0] - 1)
        xx = np.clip(((np.arange(bw) + bx) * ratio).astype(int), 0, tissue.shape[1] - 1)
        tmask = tissue[np.ix_(yy, xx)]
        r = analyze_tile(rgb, bg, inv, um, p, keep=keep, tissue=tmask, offset=(bx * um, by * um))
        for k, v in r["cells"].items():
            cells.setdefault(k, []).append(v)
        for c in COMPARTMENTS:
            hist[c] += r["hist"][c]
        phist += r["pixel_hist"]
        tissue_px += r["tissue_px"]
        if progress: progress((i + 1) / len(tiles))

    merged = {k: np.concatenate(cells[k]) if cells.get(k) else np.zeros(0, np.float32) for k in CELL_KEYS}
    return {
        "cells": merged,
        "hist": {c: hist[c].tolist() for c in COMPARTMENTS},
        "pixel_hist": phist.tolist(),
        "tissue_area_mm2": tissue_px * um * um / 1e6,
        "um_per_px": um,
        "background": bg,
        "params": p.to_dict(),
    }


# --- scoring -----------------------------------------------------------------------------


def _bin(t: float) -> int:
    return int(np.clip(round(t / BIN), 0, N_BINS))


def class_counts(hist: list[int] | np.ndarray, thresholds: list[float]) -> list[int]:
    h = np.asarray(hist, np.int64)
    b = [0] + [_bin(t) for t in thresholds] + [N_BINS]
    return [int(h[b[i] : b[i + 1]].sum()) for i in range(4)]


def allred_proportion(pct: float) -> int:
    if pct <= 0: return 0
    if pct < 1: return 1
    if pct <= 10: return 2
    if pct <= 33.3: return 3
    if pct <= 66.7: return 4
    return 5


def irs_proportion(pct: float) -> int:
    if pct <= 0: return 0
    if pct < 10: return 1
    if pct <= 50: return 2
    if pct <= 80: return 3
    return 4


def er_pr_category(pct: float, total: int) -> str:
    """ASCO/CAP 2020 ER/PR: <1 % negative, 1-10 % low positive, >10 % positive."""
    if not total:
        return "n/a"
    return "negative" if pct < 1 else "low positive" if pct <= 10 else "positive"


def score(hist: list[int], thresholds: list[float], tissue_area_mm2: float = 0.0,
          pixel_hist: list[int] | None = None, pixel_threshold: float | None = None) -> dict[str, Any]:
    out = score_counts(class_counts(hist, thresholds), tissue_area_mm2)
    if pixel_hist is not None:
        ph = np.asarray(pixel_hist, np.int64)
        tot = int(ph.sum())
        centers = (np.arange(N_BINS) + 0.5) * BIN
        pc = class_counts(ph, thresholds)
        out.update({
            "pixel_positive_pct": float(100.0 * ph[_bin(pixel_threshold or thresholds[0]):].sum() / tot) if tot else 0.0,
            "pixel_mean_dab_od": float((ph * centers).sum() / tot) if tot else 0.0,
            "pixel_h_score": float(100.0 * (pc[1] + 2 * pc[2] + 3 * pc[3]) / tot) if tot else 0.0,
        })
    return out


def score_counts(counts: list[int], tissue_area_mm2: float = 0.0) -> dict[str, Any]:
    n0, n1, n2, n3 = (int(c) for c in counts)
    total = n0 + n1 + n2 + n3
    pos = n1 + n2 + n3
    pct = lambda x: 100.0 * x / total if total else 0.0
    hscore = pct(n1) + 2 * pct(n2) + 3 * pct(n3)
    intensity = int(round((n1 + 2 * n2 + 3 * n3) / pos)) if pos else 0
    ps = pct(pos)
    out = {
        "n_cells": total, "n_negative": n0, "n_1plus": n1, "n_2plus": n2, "n_3plus": n3,
        "pct_1plus": pct(n1), "pct_2plus": pct(n2), "pct_3plus": pct(n3),
        "positive_pct": ps, "h_score": hscore,
        "mean_intensity_score": intensity,
        "allred_proportion": allred_proportion(ps), "allred_intensity": intensity,
        "allred_score": allred_proportion(ps) + intensity if pos else 0,
        "irs_proportion": irs_proportion(ps), "irs": irs_proportion(ps) * intensity,
        "cells_per_mm2": total / tissue_area_mm2 if tissue_area_mm2 else None,
        "positive_per_mm2": pos / tissue_area_mm2 if tissue_area_mm2 else None,
        "tissue_area_mm2": tissue_area_mm2,
        "er_pr_category": er_pr_category(ps, total),
    }
    return out


def summarize(res: dict[str, Any], p: IhcParams) -> dict[str, Any]:
    return score(res["hist"][p.compartment], p.thresholds, res.get("tissue_area_mm2", 0.0),
                 res.get("pixel_hist"), p.pixel_dab_threshold)


def classify(values: np.ndarray, thresholds: list[float]) -> np.ndarray:
    """Per-cell class 0-3 using the same bin quantisation as `score`."""
    idx = np.clip((np.nan_to_num(values, nan=0.0) / BIN).astype(np.int64), 0, N_BINS - 1)
    return np.searchsorted(np.array([_bin(t) for t in thresholds]), idx, side="right").astype(np.uint8)


# --- preview / overlays ------------------------------------------------------------------

CLASS_RGB = np.array([[60, 110, 230], [250, 220, 40], [250, 140, 20], [220, 30, 30]], np.uint8)


def preview_region(src: Source, p: IhcParams, x_um: float, y_um: float, w_um: float, h_um: float,
                   bg: list[float] | None = None) -> dict[str, Any]:
    """Detect cells in a small region and return an RGB overlay + per-cell values."""
    if src.um_per_px <= 0:
        raise ValueError("IHC analysis needs a calibrated image (µm per pixel).")
    um = max(p.analysis_um_per_px, src.um_per_px)
    scale = src.um_per_px / um
    if bg is None:
        _, _, bg = tissue_overview(src, p)
    w, h = max(1, int(w_um / um)), max(1, int(h_um / um))
    rgb = _resize_to(src.read(int(x_um / src.um_per_px), int(y_um / src.um_per_px), int(np.ceil(w / scale)), int(np.ceil(h / scale)), scale), w, h)
    r = analyze_tile(rgb, bg, stain_matrix(p), um, p, offset=(x_um, y_um), with_labels=True)
    vals = r["cells"][p.compartment]
    cls = classify(vals, p.thresholds)
    return {"result": r, "classes": cls, "overlay": overlay(r["rgb"], r["labels"], r["nuclei"], cls),
            "summary": score(r["hist"][p.compartment], p.thresholds, r["tissue_px"] * um * um / 1e6, r["pixel_hist"], p.pixel_dab_threshold)}


def overlay(rgb: np.ndarray, labels: np.ndarray, nuclei: np.ndarray, classes: np.ndarray) -> np.ndarray:
    out = rgb.copy()
    lut = np.zeros((len(classes) + 1, 3), np.uint8)
    lut[1:] = CLASS_RGB[classes]
    nb = segmentation.find_boundaries(nuclei, mode="inner")
    cb = segmentation.find_boundaries(labels, mode="inner")
    out[cb] = (0.5 * out[cb] + 0.5 * lut[labels[cb]]).astype(np.uint8)
    out[nb] = lut[nuclei[nb]]
    return out


def save_cells(path, cells: dict[str, np.ndarray]) -> None:
    np.savez_compressed(path, **cells)


def load_cells(path) -> dict[str, np.ndarray]:
    with np.load(path) as z:
        return {k: z[k] for k in z.files}
