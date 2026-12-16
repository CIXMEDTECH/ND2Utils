"""Brightfield IHC quantification (DAB / haematoxylin), single images and whole slides.

Method follows the commonly used QuPath / ImageJ workflow:

* colour deconvolution (Ruifrok & Johnston 2001, H-DAB vectors) of optical density
  OD = -log10(I / I0), with I0 estimated from the empty glass;
* tissue detection on a low-resolution overview (OD sum threshold, set per slide by default),
  leaving out black marker pen;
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
from typing import Any, Callable, NamedTuple

import numpy as np
from scipy import ndimage as ndi
from skimage import filters, morphology, segmentation

from nd2utils import ihc_regions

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
    tissue_od: float = 0.0  # OD sum above which a pixel is tissue; 0 = set per image (`auto_tissue_od`)
    tissue_min_area_um2: float = 10000.0
    exclude_ink: bool = True  # leave out black marker pen (tissue, area and cells)
    ink_od: float = 0.3  # neutral OD above which a spot is pen, see `find_ink`
    tissue_only: bool = True  # slides: count only cells inside the tissue outline (single fields: all)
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
        # A complete record from before these settings existed keeps its results.
        missing = names - set(d or {})
        if missing <= {"exclude_ink", "ink_od", "tissue_only"}:
            p.exclude_ink = p.exclude_ink and "exclude_ink" not in missing
            p.tissue_only = p.tissue_only and "tissue_only" not in missing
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
    bg = np.asarray(background, np.float32)
    if rgb.dtype == np.uint8:  # 256 possible values per channel: look them up
        v = np.clip(np.arange(256, dtype=np.float32), 1.0, None)[:, None]
        lut = np.maximum(-np.log10(v / bg), 0.0)
        out = np.empty(rgb.shape, np.float32)
        for c in range(3):
            np.take(lut[:, c], rgb[..., c], out=out[..., c])
        return out
    x = rgb.astype(np.float32)
    return np.maximum(-np.log10(np.clip(x, 1.0, None) / bg), 0.0)


def deconvolve(od: np.ndarray, inv: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    c = od.reshape(-1, 3) @ inv.astype(np.float32)
    c = c.reshape(*od.shape[:2], 3).clip(min=0)
    return c[..., 0], c[..., 1]


def estimate_background(rgb: np.ndarray) -> list[float]:
    """I0 = mean of the brightest 1 % of non-black pixels (the empty glass)."""
    flat = rgb.reshape(-1, 3)
    s = flat.sum(1, dtype=np.uint32)
    lit = s > 0
    if not lit.any():
        return [255.0] * 3
    top = flat[s >= np.quantile(s[lit], 0.99)]
    return [float(max(v, 1.0)) for v in top.mean(0, dtype=np.float64)]


# --- image source ------------------------------------------------------------------------


@dataclass
class Source:
    width: int  # level-0 px
    height: int
    um_per_px: float  # level 0
    read: Callable[[int, int, int, int, float], np.ndarray]  # x0, y0, w0, h0, scale -> RGB
    # x, y, w, h in output px, scale -> RGB. The image resampled to `scale` as a whole, and w x h px
    # of that: a pixel has the same value whichever rectangle it is read with.
    grid: Callable[[int, int, int, int, float], np.ndarray]


def _grid_reader(raw: Callable[[int, int, int, int, int], np.ndarray], downs: list[float]) -> Callable[..., np.ndarray]:
    """`Source.grid` from `raw` (level, x, y, w, h -> RGB, black outside the image)."""
    from PIL import Image

    def grid(x: int, y: int, w: int, h: int, scale: float) -> np.ndarray:
        li = max((i for i, d in enumerate(downs) if d <= 1.01 / scale), default=0)
        f = 1.0 / (scale * downs[li])  # level px per output px
        if abs(f - 1.0) < 1e-9:
            return raw(li, x, y, w, h)
        margin = int(np.ceil(f)) + 1  # reach of the filter
        lx, ly = int(np.floor(x * f)) - margin, int(np.floor(y * f)) - margin
        rgb = raw(li, lx, ly, int(np.ceil((x + w) * f)) + margin - lx, int(np.ceil((y + h) * f)) + margin - ly)
        box = (x * f - lx, y * f - ly, (x + w) * f - lx, (y + h) * f - ly)
        return np.asarray(Image.fromarray(rgb).resize((w, h), Image.BILINEAR, box=box))

    return grid


def _as_rgb(planes: list[np.ndarray]) -> np.ndarray:
    if len(planes) >= 3:
        rgb = np.stack(planes[:3], -1)
    else:
        rgb = np.stack([planes[0]] * 3, -1)
    return _to_uint8(rgb)


def _to_uint8(rgb: np.ndarray) -> np.ndarray:
    if rgb.dtype != np.uint8:
        hi = float(np.percentile(rgb, 99.9)) or 1.0
        rgb = (rgb.astype(np.float32) / hi * 255).clip(0, 255).astype(np.uint8)
    return rgb


def array_source(planes: list[np.ndarray], um_per_px: float) -> Source:
    rgb = _as_rgb(planes)
    h, w = rgb.shape[:2]

    def raw(_level, x0, y0, w0, h0):
        out = np.zeros((h0, w0, 3), np.uint8)
        xs, ys = max(x0, 0), max(y0, 0)
        xe, ye = min(x0 + w0, w), min(y0 + h0, h)
        if xe > xs and ye > ys:
            out[ys - y0 : ye - y0, xs - x0 : xe - x0] = rgb[ys:ye, xs:xe]
        return out

    def read(x0, y0, w0, h0, scale):
        return _resize(raw(0, x0, y0, w0, h0), scale)

    return Source(w, h, um_per_px, read, _grid_reader(raw, [1.0]))


def slide_source(slide, um_per_px: float) -> Source:
    from . import ometiff

    lv0 = slide.levels[0]
    downs = [lv0.width / lv.width for lv in slide.levels]

    def raw(li, x, y, w, h):
        lw, lh = slide.levels[li].width, slide.levels[li].height
        out = np.zeros((h, w, 3), np.uint8)
        xs, ys = max(x, 0), max(y, 0)
        xe, ye = min(x + w, lw), min(y + h, lh)
        if xe > xs and ye > ys:
            out[ys - y : ye - y, xs - x : xe - x] = _to_uint8(ometiff.read_rgb(slide, li, xs, ys, xe - xs, ye - ys))
        return out

    def read(x0, y0, w0, h0, scale):
        want = 1.0 / scale  # level-0 px per output px
        li = max((i for i, d in enumerate(downs) if d <= want * 1.01), default=0)
        d = downs[li]
        out = raw(li, int(np.floor(x0 / d)), int(np.floor(y0 / d)), max(1, int(np.ceil(w0 / d))), max(1, int(np.ceil(h0 / d))))
        return _resize_to(out, max(1, round(w0 * scale)), max(1, round(h0 * scale)))

    return Source(lv0.width, lv0.height, um_per_px, read, _grid_reader(raw, downs))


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
    # Nothing further than 2r from the mask can change: work on its bounding box only.
    pad = 2 * int(np.ceil(r)) + 2
    box = tuple(slice(max(0, int(i[0]) - pad), int(i[-1]) + 1 + pad) for i in (np.flatnonzero(mask.any(1 - a)) for a in (0, 1)))
    dil = ndi.distance_transform_edt(~mask[box]) <= r
    out = np.zeros_like(mask)
    out[box] = ndi.distance_transform_edt(dil) > r
    return out


# Automatic tissue threshold: never stricter than the former fixed value, never down in the noise.
TISSUE_OD_RANGE = (0.02, 0.15)


class Tissue(NamedTuple):
    mask: np.ndarray  # at overview scale
    um: float  # overview µm/px (0 = uncalibrated)
    background: list[float]  # I0
    od: float  # threshold used
    found: bool  # False: nothing above the threshold, the whole image is used
    ink: np.ndarray | None = None  # marker pen that was left out, at overview scale

    @property
    def ink_area_mm2(self) -> float:
        return float(self.ink.sum()) * self.um**2 / 1e6 if self.ink is not None else 0.0


class Density(NamedTuple):
    """Smoothed maps at overview scale that tissue and pen are cut from."""
    od: np.ndarray  # OD sum
    neutral: np.ndarray  # OD common to R, G and B beyond what stains reach
    um: float
    background: list[float]


def auto_tissue_od(od: np.ndarray) -> float:
    """Threshold between glass and tissue on the smoothed OD sum of the overview.

    Otsu on log(OD), because pale tissue and glass differ by a factor, not by a step that stands
    out next to dark tissue. Left out: the pure white a scanner fills in where it did not scan
    (often > 90 % of a slide, < 0.01) and marker pen (> 0.6), which would pull the threshold up."""
    lo, hi = 0.01, 0.6
    v = od[(od > lo) & (od < hi)]
    if v.size < 100:
        return TISSUE_OD_RANGE[1]
    counts, edges = np.histogram(np.log(v), bins=256, range=(np.log(lo), np.log(hi)))
    t = float(np.exp(filters.threshold_otsu(hist=(counts, (edges[1:] + edges[:-1]) / 2))))
    return round(float(np.clip(t, *TISSUE_OD_RANGE)), 3)


def tissue_density(src: Source, p: IhcParams, max_side: int = 2048, max_um: float = 8.0) -> Density:
    """Overview resolution: as fine as the source allows while the longest side stays ≤ `max_side`,
    but never coarser than `max_um` µm/px. Single fields are therefore checked at full resolution."""
    long_side = max(src.width, src.height)
    if src.um_per_px > 0:
        ov_um = max(src.um_per_px, min(max_um, long_side * src.um_per_px / max_side))
        scale = src.um_per_px / ov_um
    else:
        ov_um, scale = 0.0, min(1.0, max_side / long_side)
    rgb = src.read(0, 0, src.width, src.height, scale)
    bg = p.background or estimate_background(rgb)
    rgb = _no_data(rgb, bg)
    od = to_od(rgb, bg)
    neutral = np.maximum(2 * od.min(-1) - od.max(-1), 0)
    sigma = max(1.0, 2.0 / ov_um) if ov_um else 1.0
    return Density(ndi.gaussian_filter(od.sum(-1), sigma), ndi.gaussian_filter(neutral, sigma).astype(np.float16), ov_um, list(bg))


INK_FRINGE_OD = 0.08  # blurred edge of a pen line …
INK_REACH_UM = 300.0  # … at most this far from its dark core
INK_MARGIN_UM = 40.0
INK_MIN_AREA_UM2 = 20000.0  # smaller spots are pigment or dust


def find_ink(density: Density, p: IhcParams) -> np.ndarray | None:
    """Black marker pen on the overview, or None.

    Haematoxylin hardly absorbs blue and DAB hardly absorbs red, so 2·min - max of the three ODs
    stays near 0 even for strong staining, while black ink absorbs all three alike."""
    core = density.neutral > p.ink_od
    if density.um <= 0 or not core.any():
        return None
    reach = int(np.ceil((INK_REACH_UM + INK_MARGIN_UM) / density.um)) + 1
    box = tuple(slice(max(0, int(i[0]) - reach), int(i[-1]) + 1 + reach) for i in (np.flatnonzero(core.any(1 - a)) for a in (0, 1)))
    core = core[box]
    near = ndi.distance_transform_edt(~core) <= INK_REACH_UM / density.um
    lab, n = ndi.label(core | (near & (density.neutral[box] > INK_FRINGE_OD)))
    ok = np.zeros(n + 1, bool)
    ok[lab[core]] = True
    ok &= np.bincount(lab.ravel(), minlength=n + 1) >= INK_MIN_AREA_UM2 / density.um**2
    if not ok.any():
        return None
    ink = np.zeros(density.od.shape, bool)
    ink[box] = ndi.distance_transform_edt(~ok[lab]) <= INK_MARGIN_UM / density.um
    return ink


def find_tissue(density: Density, p: IhcParams, ink: np.ndarray | None = None) -> Tissue:
    """Tissue of an overview without `ink`. If nothing qualifies (e.g. a sparse cytospin field), the
    whole image is used."""
    od, ov_um = density.od, density.um
    threshold = p.tissue_od if p.tissue_od > 0 else auto_tissue_od(od if ink is None else od[~ink])
    mask = od > threshold
    if ink is not None:
        mask &= ~ink  # before holes are filled: a circle drawn around the tissue is not tissue
    if ov_um > 0:
        mask = _close(mask, 10.0 / ov_um)
    mask = ndi.binary_fill_holes(mask)
    if ink is not None:
        mask &= ~ink
    if ov_um > 0:
        mask = _remove_small(mask, max(1, int(p.tissue_min_area_um2 / ov_um**2)))
    found = bool(mask.any())
    if not found:
        mask = np.ones_like(mask, dtype=bool) if ink is None else ~ink
    return Tissue(mask, ov_um, list(density.background), float(threshold), found, ink)


def tissue_overview(src: Source, p: IhcParams) -> Tissue:
    density = tissue_density(src, p)
    return find_tissue(density, p, find_ink(density, p) if p.exclude_ink else None)


# --- detection ---------------------------------------------------------------------------


def detect_mode(p: IhcParams) -> str:
    if p.detect_channel in ("hematoxylin", "optical_density_sum"):
        return p.detect_channel
    return "optical_density_sum" if p.compartment == "nucleus" else "hematoxylin"


def _h_peaks(f: np.ndarray, h: float, where: np.ndarray) -> np.ndarray:
    """`morphology.h_maxima(f, h) & where`, computed on the nuclei only.

    A pixel is an h-maximum unless a path of values above f - h leads to something higher, so
    pixels below min(f[where]) - h can never matter. skimage sorts the whole tile for this;
    nuclei cover a few percent of it. Dense masks (ink, folds) fall back to skimage."""
    if not where.any():
        return where
    dom = f > f[where].min() - h * 1.001
    m = int(np.count_nonzero(dom))
    if m <= 0.25 * f.size:
        rows, cols = np.nonzero(dom)
        index = np.full((f.shape[0] + 2, f.shape[1] + 2), m, np.int32)  # m = outside the domain
        index[rows + 1, cols + 1] = np.arange(m, dtype=np.int32)
        neighbours = np.stack([index[rows + 1 + dy, cols + 1 + dx] for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx], 1)
        top = f[rows, cols]
        # Reconstruction by dilation of (f - h) under f; the same rounding margin as skimage.
        rec = np.append(top - h - 2 * np.finfo(f.dtype).resolution * np.abs(top), -np.inf)
        active = np.arange(m)
        for _ in range(200):
            new = np.minimum(top[active], rec[neighbours[active]].max(1))
            up = new > rec[active]
            if not up.any():
                out = np.zeros(f.shape, bool)
                out[rows, cols] = top - rec[:-1] >= h
                return out & where
            changed = active[up]
            rec[changed] = new[up]
            touched = np.zeros(m + 1, bool)
            touched[neighbours[changed]] = True
            active = np.flatnonzero(touched[:m])
    return morphology.h_maxima(f, h).astype(bool) & where


def detect_cells(h: np.ndarray, dab: np.ndarray, um: float, p: IhcParams) -> tuple[np.ndarray, np.ndarray]:
    """(nucleus labels, cell labels) at the analysis scale `um` µm/px."""
    mode = detect_mode(p)
    base = h if mode == "hematoxylin" else h + dab
    if not (base > p.detect_threshold).any():  # glass: smoothing cannot lift anything above it
        none = np.zeros(base.shape, np.int32)
        return none, none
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
        peaks = _h_peaks(ndi.gaussian_filter(dist, 1.0), 0.5, dist > rad * 0.6)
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
        at = np.flatnonzero(nuc)
        np.maximum.at(peak, nuc.ravel()[at], sig.ravel()[at])
        nuc = np.where(sig >= np.maximum(p.detect_threshold, 0.5 * peak[nuc]), nuc, 0)
    return nuc.astype(np.int32), cells.astype(np.int32)


def _membrane(cells: np.ndarray, um: float, p: IhcParams) -> np.ndarray:
    k = max(1, int(round(p.membrane_um / um)))
    size = 2 * k + 1
    mx = ndi.maximum_filter(cells, size=size)
    mn = ndi.minimum_filter(cells, size=size)
    return (cells > 0) & ((mx != cells) | (mn != cells))


def _mean(values: np.ndarray, labels: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """Per-label mean and pixel count (labels 1 … n) of two flat arrays."""
    cnt = np.bincount(labels, minlength=n + 1)
    s = np.bincount(labels, weights=values, minlength=n + 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(cnt > 0, s / np.maximum(cnt, 1), np.nan)[1:], cnt[1:]


def _hist(v: np.ndarray) -> np.ndarray:
    v = v[np.isfinite(v)]
    idx = np.clip((v / BIN).astype(np.int64), 0, N_BINS - 1)
    return np.bincount(idx, minlength=N_BINS).astype(np.int64)


def analyze_tile(rgb: np.ndarray, bg: list[float], inv: np.ndarray, um: float, p: IhcParams,
                 keep: np.ndarray | None = None, tissue: np.ndarray | None = None, region: np.ndarray | None = None,
                 offset: tuple[float, float] = (0.0, 0.0), with_labels: bool = False) -> dict[str, Any]:
    """Analyse one RGB tile at `um` µm/px. `keep` = pixels whose cells are counted (core of a
    padded tile ∩ ROI); `tissue` = tissue pixels for area metrics; `region` = pixels inside regions
    drawn by hand, measured separately. `offset` = tile origin in µm."""
    rgb = _no_data(rgb, bg)
    od = to_od(rgb, bg)
    h, dab = deconvolve(od, inv)
    nuc, cells = detect_cells(h, dab, um, p)
    n = int(nuc.max())
    keep = np.ones(nuc.shape, bool) if keep is None else keep
    tissue = (od.sum(-1) > (p.tissue_od or TISSUE_OD_RANGE[1])) if tissue is None else tissue

    # Only pixels inside cells matter for the means (nuclei lie within their cells).
    at = np.flatnonzero(cells)
    lab_c, lab_n, d_at = cells.ravel()[at], nuc.ravel()[at], dab.ravel()[at]
    on_memb, in_nuc = _membrane(cells, um, p).ravel()[at], lab_n > 0
    m_nuc, a_nuc = _mean(d_at[in_nuc], lab_n[in_nuc], n)
    m_cyt, _ = _mean(d_at[~in_nuc], lab_c[~in_nuc], n)
    m_mem, _ = _mean(d_at[on_memb], lab_c[on_memb], n)
    m_cel, a_cel = _mean(d_at, lab_c, n)
    m_h, _ = _mean(h.ravel()[at][in_nuc], lab_n[in_nuc], n)

    if n:
        rows, cols = np.divmod(at[in_nuc], nuc.shape[1])
        cy, _ = _mean(rows, lab_n[in_nuc], n)
        cx, _ = _mean(cols, lab_n[in_nuc], n)
        cy, cx = np.nan_to_num(cy), np.nan_to_num(cx)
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
    if region is not None:
        tk = tk & region
        out["region"] = {"pixel_hist": _hist(dab[tk]), "tissue_px": int(tk.sum())}
    if with_labels:
        label_of = np.zeros(n + 1, np.int32)
        label_of[1:][sel] = np.arange(1, int(sel.sum()) + 1)
        out["nuclei"] = label_of[nuc]
        out["labels"] = label_of[cells]
        out["rgb"] = rgb
        out["dab"] = dab
    return out


# --- whole image / slide -----------------------------------------------------------------


@dataclass
class Tile:
    x: int  # core of the tile, analysis px
    y: int
    w: int
    h: int
    tissue: np.ndarray  # tissue mask of the padded tile, overview px
    rows: np.ndarray  # row / column of `tissue` for every analysis px of the padded tile
    cols: np.ndarray
    ink: np.ndarray | None = None  # marker pen, like `tissue`
    region: np.ndarray | None = None  # inside regions drawn by hand, like `tissue`


@dataclass
class Plan:
    um: float  # analysis µm/px
    scale: float  # analysis px per level-0 px
    pad: int
    background: list[float]
    tissue_od: float  # threshold used
    ink_area_mm2: float
    tissue_only: bool  # count only cells inside `Tile.tissue`
    tiles: list[Tile]


def _overview_index(start: int, n: int, ratio: float, size: int) -> np.ndarray:
    """Row / column of the tissue mask for `n` analysis px from `start`."""
    return np.clip(((np.arange(n) + start) * ratio).astype(int), 0, size - 1)


# Up to this size an image is a single field: its tissue mask is for the area only and every cell
# counts, because loose cells (cytology) are no "tissue".
FIELD_MAX_UM = 3000.0


def _plan(src: Source, p: IhcParams, tissue: Tissue) -> Plan:
    """Scales and settings shared by all tiles, without tiles."""
    if src.um_per_px <= 0:
        raise ValueError("IHC analysis needs a calibrated image (µm per pixel).")
    um = max(p.analysis_um_per_px, src.um_per_px)
    pad = int(np.ceil((np.sqrt(p.max_nucleus_um2 / np.pi) + p.cell_expansion_um + p.background_radius_um) / um)) + 4
    inside = p.tissue_only and tissue.found and max(src.width, src.height) * src.um_per_px > FIELD_MAX_UM
    return Plan(um, src.um_per_px / um, pad, list(tissue.background), tissue.od, tissue.ink_area_mm2, inside, [])


def _tile(plan: Plan, tissue: Tissue, region: np.ndarray | None, x: int, y: int, w: int, h: int) -> Tile:
    ratio = plan.um / tissue.um if tissue.um else 1.0
    rows = _overview_index(y - plan.pad, h + 2 * plan.pad, ratio, tissue.mask.shape[0])
    cols = _overview_index(x - plan.pad, w + 2 * plan.pad, ratio, tissue.mask.shape[1])
    at = (slice(rows[0], rows[-1] + 1), slice(cols[0], cols[-1] + 1))  # small: cheap to send to a worker
    pen = tissue.ink[at].copy() if tissue.ink is not None and tissue.ink[at].any() else None
    return Tile(x, y, w, h, tissue.mask[at].copy(), rows - rows[0], cols - cols[0], pen, None if region is None else region[at].copy())


def plan_tiles(src: Source, p: IhcParams, roi_um: tuple[float, float, float, float] | None = None,
               tissue: Tissue | None = None, regions: list[ihc_regions.Region] | None = None) -> Plan:
    """Tiles that touch tissue (or `roi_um` = x, y, w, h in µm). Each is independent of the others,
    so they can be analysed in any order and in several processes."""
    if src.um_per_px <= 0:
        raise ValueError("IHC analysis needs a calibrated image (µm per pixel).")
    tissue = tissue or tissue_overview(src, p)
    plan = _plan(src, p, tissue)
    um, mask = plan.um, tissue.mask
    region = ihc_regions.raster(regions or [], mask.shape, tissue.um)

    aw, ah = int(src.width * plan.scale), int(src.height * plan.scale)
    x0a, y0a, x1a, y1a = 0, 0, aw, ah
    if roi_um:
        rx, ry, rw, rh = roi_um
        x0a, y0a = max(0, int(rx / um)), max(0, int(ry / um))
        x1a, y1a = min(aw, int((rx + rw) / um)), min(ah, int((ry + rh) / um))
    T = p.tile_px
    ratio = um / tissue.um if tissue.um else 1.0
    for ty in range(y0a, y1a, T):
        for tx in range(x0a, x1a, T):
            cw, ch = min(T, x1a - tx), min(T, y1a - ty)
            oy0, ox0 = int(ty * ratio), int(tx * ratio)
            oy1, ox1 = int(np.ceil((ty + ch) * ratio)) + 1, int(np.ceil((tx + cw) * ratio)) + 1
            if mask[oy0:oy1, ox0:ox1].any():
                plan.tiles.append(_tile(plan, tissue, region, tx, ty, cw, ch))
    return plan


def run_tile(src: Source, p: IhcParams, plan: Plan, tile: Tile, with_labels: bool = False) -> dict[str, Any]:
    """Cells and histograms of one tile. Reads a padded tile so nuclei on the seam are whole, and
    counts only cells whose centre is in the core."""
    pad, scale, um = plan.pad, plan.scale, plan.um
    bx, by = tile.x - pad, tile.y - pad
    bw, bh = tile.w + 2 * pad, tile.h + 2 * pad
    rgb = src.grid(bx, by, bw, bh, scale)
    at = np.ix_(tile.rows, tile.cols)
    tissue = tile.tissue[at]
    keep = np.zeros((bh, bw), bool)
    keep[pad : pad + tile.h, pad : pad + tile.w] = True
    if tile.ink is not None:
        keep &= ~tile.ink[at]
    if plan.tissue_only:
        keep &= tissue
    return analyze_tile(rgb, plan.background, stain_matrix(p), um, p, keep=keep, tissue=tissue,
                        region=None if tile.region is None else tile.region[at], offset=(bx * um, by * um), with_labels=with_labels)


def merge_tiles(parts: list[dict[str, Any]], plan: Plan, p: IhcParams) -> dict[str, Any]:
    """One result from the results of all tiles, in tile order."""
    hist = {c: np.zeros(N_BINS, np.int64) for c in COMPARTMENTS}
    phist = np.zeros(N_BINS, np.int64)
    for r in parts:
        for c in COMPARTMENTS:
            hist[c] += r["hist"][c]
        phist += r["pixel_hist"]
    region = [r["region"] for r in parts if "region" in r]
    return {
        "cells": {k: np.concatenate([r["cells"][k] for r in parts]) if parts else np.zeros(0, np.float32) for k in CELL_KEYS},
        "hist": {c: hist[c].tolist() for c in COMPARTMENTS},
        "pixel_hist": phist.tolist(),
        "tissue_area_mm2": sum(r["tissue_px"] for r in parts) * plan.um * plan.um / 1e6,
        "region": {"pixel_hist": sum(r["pixel_hist"] for r in region).tolist(),
                   "tissue_area_mm2": sum(r["tissue_px"] for r in region) * plan.um * plan.um / 1e6} if region else None,
        "um_per_px": plan.um,
        "background": plan.background,
        "tissue_od": plan.tissue_od,
        "ink_area_mm2": plan.ink_area_mm2,
        "params": p.to_dict(),
    }


def analyze(src: Source, p: IhcParams, roi_um: tuple[float, float, float, float] | None = None,
            progress: Callable[[float], None] | None = None, regions: list[ihc_regions.Region] | None = None) -> dict[str, Any]:
    """Tile over the tissue (or `roi_um` = x, y, w, h in µm) and merge, in this process."""
    plan = plan_tiles(src, p, roi_um, regions=regions)
    parts = []
    for i, tile in enumerate(plan.tiles):
        parts.append(run_tile(src, p, plan, tile))
        if progress: progress((i + 1) / len(plan.tiles))
    return merge_tiles(parts, plan, p)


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


def bins(values: np.ndarray) -> np.ndarray:
    """Histogram bin of each value; what `classify` compares with the thresholds."""
    return np.clip((np.nan_to_num(values, nan=0.0) / BIN).astype(np.int64), 0, N_BINS - 1)


def classify(values: np.ndarray, thresholds: list[float]) -> np.ndarray:
    """Per-cell class 0-3 using the same bin quantisation as `score`."""
    return np.searchsorted(np.array([_bin(t) for t in thresholds]), bins(values), side="right").astype(np.uint8)


# --- preview / overlays ------------------------------------------------------------------

CLASS_RGB = np.array([[60, 110, 230], [250, 220, 40], [250, 140, 20], [220, 30, 30]], np.uint8)


def preview_region(src: Source, p: IhcParams, x_um: float, y_um: float, w_um: float, h_um: float,
                   tissue: Tissue | None = None, regions: list[ihc_regions.Region] | None = None) -> dict[str, Any]:
    """Cells of one small region with the label images, found the way the analysis finds them: as a
    tile on the same pixel grid, with the same margin and the same rules for what counts."""
    tissue = tissue or tissue_overview(src, p)
    plan = _plan(src, p, tissue)
    um, pad = plan.um, plan.pad
    w, h = max(1, round(w_um / um)), max(1, round(h_um / um))
    tile = _tile(plan, tissue, ihc_regions.raster(regions or [], tissue.mask.shape, tissue.um), round(x_um / um), round(y_um / um), w, h)
    if tile.region is not None:  # shown and counted: only what is inside
        outside = ~tile.region
        tile.ink = outside if tile.ink is None else tile.ink | outside
        tile.region = None
    out = run_tile(src, p, plan, tile, with_labels=True)
    core = np.s_[pad : pad + h, pad : pad + w]
    for k in ("nuclei", "labels", "rgb", "dab"):
        out[k] = out[k][core]
    out["region_um"] = [tile.x * um, tile.y * um, w * um, h * um]
    return out


def boundaries(labels: np.ndarray) -> np.ndarray:
    return segmentation.find_boundaries(labels, mode="inner")


def save_cells(path, cells: dict[str, np.ndarray]) -> None:
    np.savez_compressed(path, **cells)


def load_cells(path) -> dict[str, np.ndarray]:
    with np.load(path) as z:
        return {k: z[k] for k in z.files}
