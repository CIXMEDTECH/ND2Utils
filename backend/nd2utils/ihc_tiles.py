"""Tile export for brightfield / IHC images.

Cuts a whole slide (or a single field) into fixed-size images at a chosen magnification,
pixel size or scale factor. Every tile carries a scale bar recomputed for its own pixel
size and physical resolution metadata (DPI / pHYs), so figures stay calibrated.

Magnification convention (Aperio / Hamamatsu / QuPath, CAP & DPA WSI guidance):
    40x ~ 0.25 um/px, 20x ~ 0.5 um/px, 10x ~ 1.0 um/px  ->  um/px = 10 / magnification.
Tiles are only downsampled by default; asking for more detail than the scan has is capped
at native resolution unless `allow_upsample` is set (upsampling adds no information).
"""

from __future__ import annotations

import io
import json
import logging
import math
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image

from nd2utils import ihc, ihc_results, render
from nd2utils.scalebar import auto_scale_um
from nd2utils.slide_export import saturation_matrix
from nd2utils.store import JobCancelled

log = logging.getLogger("nd2utils.ihc_tiles")

UM_AT_1X = 10.0  # um/px at "1x"; 40x -> 0.25 um/px
MAX_SIDE = 8192  # output px per tile side
MAX_TILES = 5000
MAX_GRID = 400_000  # candidate positions before tissue filtering
MODES = ("magnification", "um_per_px", "scale")
REGIONS = ("tissue", "all", "rois")
FORMATS = {"png": ("PNG", "png"), "jpg": ("JPEG", "jpg"), "tiff": ("TIFF", "tif")}


@dataclass
class TileParams:
    mode: str = "magnification"  # magnification | um_per_px | scale
    magnification: float = 20.0
    um_per_px: float = 0.5
    scale: float = 0.5  # output px per level-0 px
    size_unit: str = "px"  # px | um (physical field of view)
    tile_w: float = 1024
    tile_h: float = 1024
    overlap: float = 0.0  # same unit as the tile size
    region: str = "tissue"  # tissue | all | rois
    rois: list[list[float]] = field(default_factory=list)  # [x, y, w, h] in um (px if uncalibrated)
    min_tissue: float = 0.5  # tissue fraction a tile needs in "tissue" mode
    max_tiles: int = 500
    scale_bar: bool = True
    scale_bar_um: float | None = None  # fixed bar length; None = automatic
    overlay: bool = False  # also write cell-class overlays (needs an IHC analysis)
    format: str = "png"
    jpeg_quality: int = 92
    allow_upsample: bool = False

    @classmethod
    def parse(cls, d: dict[str, Any] | None) -> "TileParams":
        known = set(cls.__dataclass_fields__)
        p = cls(**{k: v for k, v in (d or {}).items() if k in known and v is not None})
        if p.mode not in MODES:
            raise ValueError(f"Unknown tile mode: {p.mode}")
        if p.region not in REGIONS:
            raise ValueError(f"Unknown tile region: {p.region}")
        if p.size_unit not in ("px", "um"):
            raise ValueError(f"Unknown size unit: {p.size_unit}")
        if p.format not in FORMATS:
            raise ValueError(f"Unknown image format: {p.format}")
        p.magnification = float(np.clip(float(p.magnification), 0.1, 200.0))
        p.um_per_px = float(np.clip(float(p.um_per_px), 0.01, 100.0))
        p.scale = float(np.clip(float(p.scale), 0.001, 8.0))
        p.tile_w, p.tile_h, p.overlap = float(p.tile_w), float(p.tile_h), max(0.0, float(p.overlap))
        if p.tile_w <= 0 or p.tile_h <= 0:
            raise ValueError("Tile size must be positive.")
        if p.overlap >= min(p.tile_w, p.tile_h):
            raise ValueError("Overlap must be smaller than the tile.")
        p.min_tissue = float(np.clip(float(p.min_tissue), 0.0, 1.0))
        p.max_tiles = int(np.clip(int(p.max_tiles), 1, MAX_TILES))
        p.jpeg_quality = int(np.clip(int(p.jpeg_quality), 50, 100))
        p.scale_bar_um = float(p.scale_bar_um) if p.scale_bar_um and float(p.scale_bar_um) > 0 else None
        p.rois = [[float(v) for v in r[:4]] for r in (p.rois or []) if len(r) >= 4 and r[2] > 0 and r[3] > 0]
        return p


@dataclass
class Tile:
    row: int
    col: int
    x0: int  # level-0 px (may be negative: padded)
    y0: int
    w0: int
    h0: int
    tissue: float
    roi: int | None


@dataclass
class Plan:
    width: int  # output px
    height: int
    factor: float  # output px per level-0 px
    um_per_px: float  # output um/px; 0 when uncalibrated
    magnification: float | None
    capped: bool  # requested more detail than the scan has
    tiles: list[Tile]
    candidates: int
    dropped: int


@dataclass
class ColorMap:
    """Colour adjustment of the viewer, for the exported pictures only: display window (min / max in
    0-255, gamma) of R, G and B, then saturation. Scores never use it."""

    levels: list[tuple[float, float, float]]
    saturation: float = 1.0

    @classmethod
    def parse(cls, d: dict[str, Any]) -> "ColorMap":
        levels = [tuple(float(v) for v in lv) for lv in d["levels"]]
        saturation = float(d.get("saturation", 1.0))
        if len(levels) != 3 or any(len(lv) != 3 for lv in levels):
            raise ValueError("three channels with min, max and gamma are needed")
        if not all(math.isfinite(v) for lv in levels for v in lv) or not math.isfinite(saturation) or any(g <= 0 for *_, g in levels):
            raise ValueError("values out of range")
        return cls(levels, min(max(saturation, 0.0), 3.0))

    def to_dict(self) -> dict[str, Any]:
        return {"levels": [list(lv) for lv in self.levels], "saturation": self.saturation}

    def apply(self, rgb: np.ndarray) -> np.ndarray:
        values = np.arange(256, dtype=np.float32)
        out = np.empty(rgb.shape, np.float32)
        for c, (lo, hi, gamma) in enumerate(self.levels):
            table = np.clip((values - lo) / max(hi - lo, 1e-6), 0.0, 1.0) ** (1.0 / gamma)
            out[..., c] = table[rgb[..., c]]
        matrix = saturation_matrix(self.saturation)
        if matrix is not None:
            out = np.clip(out @ matrix.T, 0.0, 1.0)
        return (out * 255.0 + 0.5).astype(np.uint8)


@dataclass
class Item:
    file_id: str
    name: str
    group: str
    file_rec: dict[str, Any]
    params: ihc.IhcParams
    analysis_id: str | None = None
    color: ColorMap | None = None


# --- planning ----------------------------------------------------------------------------


def resolve(p: TileParams, native_um: float) -> tuple[float, float, bool]:
    """(output px per level-0 px, output um/px or 0, capped-at-native)."""
    if p.mode == "scale":
        f = p.scale
    else:
        if not native_um or native_um <= 0:
            raise ValueError("This image has no pixel size. Set the um/px of the image, or export by scale factor.")
        target = UM_AT_1X / p.magnification if p.mode == "magnification" else p.um_per_px
        f = native_um / target
    capped = f > 1.0 + 1e-6 and not p.allow_upsample
    if capped:
        f = 1.0
    return f, (native_um / f if native_um and native_um > 0 else 0.0), capped


def _out_size(p: TileParams, um: float) -> tuple[int, int, int]:
    if p.size_unit == "um":
        if um <= 0:
            raise ValueError("Tile size in um needs a calibrated image.")
        w, h, ov = p.tile_w / um, p.tile_h / um, p.overlap / um
    else:
        w, h, ov = p.tile_w, p.tile_h, p.overlap
    w, h = int(round(w)), int(round(h))
    if w > MAX_SIDE or h > MAX_SIDE:
        raise ValueError(f"A tile would be {w} x {h} px; the limit is {MAX_SIDE} px per side.")
    if w < 16 or h < 16:
        raise ValueError(f"A tile would be {w} x {h} px; use at least 16 px per side.")
    return w, h, int(round(min(ov, min(w, h) - 1)))


def _axis(start: float, length: float, extent: float, tile: float, step: float, cover: bool) -> list[float]:
    """Tile origins (level-0 px) along one axis.

    cover=False (whole image / tissue): complete tiles inside the image, grid centred so the
    unused margin (< one step) is split between both edges. cover=True (ROIs): enough tiles
    to cover the region, centred on it and kept inside the image when possible."""
    if tile >= extent:
        return [(extent - tile) / 2]
    span = max(length - tile, 0.0) / step
    n = max(1, (math.ceil(span - 1e-9) if cover else math.floor(span + 1e-9)) + 1)
    total = tile + (n - 1) * step
    o = start + (length - total) / 2
    o = min(max(o, 0.0), extent - total) if total <= extent else (extent - total) / 2
    return [o + i * step for i in range(n)]


def _tissue_frac(mask: np.ndarray, k: float, x0: float, y0: float, w0: float, h0: float) -> float:
    """Fraction of the tile covered by tissue; area outside the image counts as background."""
    mh, mw = mask.shape
    xa, ya = int(math.floor(x0 * k)), int(math.floor(y0 * k))
    xb, yb = max(xa + 1, int(math.ceil((x0 + w0) * k))), max(ya + 1, int(math.ceil((y0 + h0) * k)))
    sub = mask[max(ya, 0) : min(yb, mh), max(xa, 0) : min(xb, mw)]
    return float(sub.sum()) / float((xb - xa) * (yb - ya))


def plan(src: ihc.Source, p: TileParams, mask: np.ndarray | None = None) -> Plan:
    f, um, capped = resolve(p, src.um_per_px)
    tw, th, ov = _out_size(p, um)
    w0, h0 = tw / f, th / f
    sx, sy = (tw - ov) / f, (th - ov) / f
    if p.region == "rois":
        if not p.rois:
            raise ValueError("Draw at least one region to export.")
        k = 1.0 / src.um_per_px if src.um_per_px > 0 else 1.0
        regions = [(r[0] * k, r[1] * k, r[2] * k, r[3] * k) for r in p.rois]
        cover = True
    else:
        regions = [(0.0, 0.0, float(src.width), float(src.height))]
        cover = False
    grids = [(_axis(rx, rw, src.width, w0, sx, cover), _axis(ry, rh, src.height, h0, sy, cover)) for rx, ry, rw, rh in regions]
    if sum(len(xs) * len(ys) for xs, ys in grids) > MAX_GRID:
        raise ValueError("Far too many tiles: choose a lower magnification, larger tiles or a smaller region.")
    kmask = mask.shape[1] / src.width if mask is not None and mask.size else 0.0
    iw0, ih0 = max(1, int(round(w0))), max(1, int(round(h0)))
    tiles: list[Tile] = []
    seen: set[tuple[int, int]] = set()
    for ri, (xs, ys) in enumerate(grids):
        for r, y in enumerate(ys):
            for c, x in enumerate(xs):
                key = (int(round(x)), int(round(y)))
                if key in seen:
                    continue
                seen.add(key)
                frac = _tissue_frac(mask, kmask, x, y, w0, h0) if kmask else 1.0
                tiles.append(Tile(r, c, key[0], key[1], iw0, ih0, frac, ri if p.region == "rois" else None))
    if p.region == "tissue" and kmask:
        tiles = [t for t in tiles if t.tissue >= p.min_tissue]
    candidates = len(tiles)
    if candidates > p.max_tiles:  # keep the tiles with most tissue
        tiles = sorted(tiles, key=lambda t: -t.tissue)[: p.max_tiles]
    tiles.sort(key=lambda t: (t.roi or 0, t.row, t.col))
    mag = UM_AT_1X / um if um > 0 else None
    return Plan(tw, th, f, um, mag, capped, tiles, candidates, candidates - len(tiles))


# --- rendering ---------------------------------------------------------------------------


def _class_counts(cls: np.ndarray) -> dict[str, Any]:
    n = np.bincount(cls, minlength=4)[:4] if len(cls) else np.zeros(4, np.int64)
    tot = int(n.sum())
    return {
        "n_cells": tot,
        "n_negative": int(n[0]), "n_1plus": int(n[1]), "n_2plus": int(n[2]), "n_3plus": int(n[3]),
        "positive_pct": float((n[1] + n[2] + n[3]) / tot * 100) if tot else None,
        "h_score": float((n[1] + 2 * n[2] + 3 * n[3]) / tot * 100) if tot else None,
    }


def render_tile(
    src: ihc.Source,
    t: Tile,
    pl: Plan,
    p: TileParams,
    bg: list[float] | None,
    cells: dict[str, np.ndarray] | None = None,
    cls: np.ndarray | None = None,
    color: ColorMap | None = None,
) -> tuple[np.ndarray, np.ndarray | None, dict[str, Any] | None]:
    """(tile RGB, overlay RGB or None, per-tile class counts or None)."""
    rgb = src.read(t.x0, t.y0, t.w0, t.h0, pl.factor)
    if rgb.shape[1] != pl.width or rgb.shape[0] != pl.height:
        rgb = ihc._resize_to(rgb, pl.width, pl.height)
    rgb = np.array(rgb, dtype=np.uint8, copy=True)
    fx, fy = pl.width / t.w0, pl.height / t.h0
    glass = np.clip(np.asarray(bg if bg else (255, 255, 255), np.float32)[:3], 0, 255).astype(np.uint8)
    left, right = int(np.clip(round(-t.x0 * fx), 0, pl.width)), int(np.clip(round((src.width - t.x0) * fx), 0, pl.width))
    top, bottom = int(np.clip(round(-t.y0 * fy), 0, pl.height)), int(np.clip(round((src.height - t.y0) * fy), 0, pl.height))
    rgb[:, :left], rgb[:, right:], rgb[:top], rgb[bottom:] = glass, glass, glass, glass

    if color is not None:  # before the cells and the scale bar are drawn
        rgb = color.apply(rgb)

    overlay, counts = None, None
    if cells is not None and cls is not None and src.um_per_px > 0:
        px = cells["x_um"] / src.um_per_px
        py = cells["y_um"] / src.um_per_px
        sel = (px >= t.x0) & (px < t.x0 + t.w0) & (py >= t.y0) & (py < t.y0 + t.h0)
        counts = _class_counts(cls[sel])
        if p.overlay:
            overlay = rgb.copy()
            c = cls[sel]
            order = np.argsort(c, kind="stable")  # positives on top
            xs = ((px[sel][order] - t.x0) * fx).astype(np.int64)
            ys = ((py[sel][order] - t.y0) * fy).astype(np.int64)
            colors = ihc.CLASS_RGB[c[order]]
            r = int(np.clip(round(3.0 / pl.um_per_px), 2, 10)) if pl.um_per_px else 3
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    if dx * dx + dy * dy <= r * r:
                        overlay[np.clip(ys + dy, 0, pl.height - 1), np.clip(xs + dx, 0, pl.width - 1)] = colors

    if p.scale_bar and pl.um_per_px > 0:
        kw = {"magnification": pl.magnification, "length_um": p.scale_bar_um}
        rgb = render.draw_scale_bar(rgb, pl.um_per_px, **kw)
        if overlay is not None:
            overlay = render.draw_scale_bar(overlay, pl.um_per_px, **kw)
    return rgb, overlay, counts


def encode(rgb: np.ndarray, p: TileParams, um_per_px: float) -> bytes:
    fmt = FORMATS[p.format][0]
    kw: dict[str, Any] = {}
    if um_per_px > 0:
        dpi = 25400.0 / um_per_px
        kw["dpi"] = (dpi, dpi)
    if fmt == "JPEG":
        kw.update(quality=p.jpeg_quality, subsampling=0)
    elif fmt == "TIFF":
        kw["compression"] = "tiff_lzw"
    buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format=fmt, **kw)
    return buf.getvalue()


def bar_um(pl: Plan, p: TileParams) -> float | None:
    if not p.scale_bar or pl.um_per_px <= 0:
        return None
    fit = auto_scale_um(pl.um_per_px, pl.width, pl.magnification, None, p.scale_bar_um)
    return fit[0] if fit else None


def plan_view(src: ihc.Source, p: TileParams, mask: np.ndarray | None, limit: int = 3000) -> dict[str, Any]:
    """Planned tiles for the viewer, in um (px when the image is uncalibrated)."""
    pl = plan(src, p, mask)
    k = src.um_per_px if src.um_per_px > 0 else 1.0
    return {
        "tile_count": len(pl.tiles),
        "candidates": pl.candidates,
        "dropped": pl.dropped,
        "width": pl.width,
        "height": pl.height,
        "factor": pl.factor,
        "um_per_px": pl.um_per_px or None,
        "magnification": pl.magnification,
        "capped": pl.capped,
        "field_um": [pl.width * pl.um_per_px, pl.height * pl.um_per_px] if pl.um_per_px else None,
        "scale_bar_um": bar_um(pl, p),
        "units": "um" if src.um_per_px > 0 else "px",
        "tiles": [[t.x0 * k, t.y0 * k, t.w0 * k, t.h0 * k, round(t.tissue, 3)] for t in pl.tiles[:limit]],
    }


# --- export ------------------------------------------------------------------------------

README = """IHC tile export
==============

tiles/<image>/       one image per tile; names end in _r<row>_c<col> (grid position).
overlays/<image>/    same tiles with every counted cell drawn by class (blue negative,
                     yellow 1+, orange 2+, red 3+); only when an IHC analysis was used.
tiles.csv            one row per tile: position on the source (um and level-0 px), output
                     size, um/px, equivalent magnification, tissue fraction, scale bar
                     length and - with an analysis - the cell counts, % positive and
                     H-score of the cells whose centre lies in the tile.
parameters.json      export settings and the scoring parameters of each image.

Resolution
----------
Magnification follows the whole-slide scanner convention (40x ~ 0.25 um/px, 20x ~ 0.5,
10x ~ 1.0; um/px = 10 / magnification). The true um/px of every tile is in tiles.csv and is
stored in the image itself (PNG pHYs / TIFF / JPEG resolution), so ImageJ / Fiji and QuPath
read the calibration. The scale bar is recomputed for the exported pixel size. Tiles are
never upsampled beyond the scan's native resolution unless that was explicitly allowed.

Tiling
------
Whole image / tissue: complete tiles only, the grid is centred on the image so the unused
margin is split between both edges. Tissue mode keeps tiles whose tissue fraction reaches
the threshold (glass and scanner borders excluded); if the tile cap is reached, the tiles
with most tissue are kept. Regions: each region is covered completely by a grid centred on
it; areas beyond the image edge are filled with the glass background colour.

Colour
------
If a colour adjustment was set in the viewer and kept for the export, the tiles show it (levels
and saturation per image: parameters.json, color_adjustment). Such tiles are for figures; do not
measure staining on them. Scores always come from the original pixels.

Per-tile scores are descriptive. Report scores from the whole-image/region analysis, and
mind small cell counts in single tiles (IKWG recommends >= 500 cells for Ki-67).
"""


def export(items: list[Item], p: TileParams, dest: Path, progress: Callable[[float, str], None] | None = None) -> int:
    planned: list[tuple[Item, ihc.Source, list[float] | None, Plan]] = []
    errors: list[dict[str, str]] = []
    for it in items:
        try:
            src = ihc_results.open_source(it.file_id, it.file_rec, it.params)
            tissue = ihc_results._tissue(it.file_id, src, it.params)
            planned.append((it, src, tissue.background, plan(src, p, ihc_results.region_tissue(it.analysis_id, it.file_id, tissue))))
        except JobCancelled:
            raise
        except Exception as exc:
            log.info("Tile plan of %s failed: %s", it.file_id, exc)
            errors.append({"file": it.name, "error": str(exc)})
        if progress:
            progress(0.0, f"Planning tiles ({len(planned)}/{len(items)})")
    total = max(1, sum(len(pl.tiles) for *_, pl in planned))
    ext = FORMATS[p.format][1]
    head = ["Group", "FileName", "Tile", "Region", "Row", "Col", "x_um", "y_um", "width_um", "height_um",
            "x_px", "y_px", "width_px_source", "height_px_source", "out_width_px", "out_height_px", "um_per_px",
            "magnification", "tissue_pct", "scale_bar_um", "n_cells", "n_negative", "n_1plus", "n_2plus", "n_3plus",
            "positive_pct", "h_score"]
    rows: list[list[Any]] = [head]
    meta: list[dict[str, Any]] = []
    done = 0
    deflate = zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_STORED) as zf:
        for i, (it, src, bg, pl) in enumerate(planned):
            folder = f"{i + 1:03d}_{ihc_results._safe(it.name)}"
            cells = cls = None
            if it.analysis_id and src.um_per_px > 0:
                cells = ihc_results.counted_cells(it.analysis_id, it.file_id)
                if cells is not None and len(cells["x_um"]):
                    cls = ihc.classify(cells[it.params.compartment], it.params.thresholds)
                else:
                    cells = None
            bar = bar_um(pl, p)
            um0 = src.um_per_px
            meta.append({"file": it.name, "file_id": it.file_id, "folder": folder, "tiles": len(pl.tiles), "dropped": pl.dropped,
                         "source_um_per_px": um0 or None, "um_per_px": pl.um_per_px or None, "magnification": pl.magnification,
                         "capped_at_native": pl.capped, "scored": cells is not None,
                         "color_adjustment": it.color.to_dict() if it.color else None,
                         "ihc_params": asdict(it.params) if hasattr(it.params, "__dataclass_fields__") else None})
            for t in pl.tiles:
                name = f"{folder}{'' if t.roi is None else f'_roi{t.roi + 1:02d}'}_r{t.row + 1:03d}_c{t.col + 1:03d}"
                try:
                    tile, ov, counts = render_tile(src, t, pl, p, bg, cells, cls, it.color)
                    zf.writestr(f"tiles/{folder}/{name}.{ext}", encode(tile, p, pl.um_per_px))
                    if ov is not None:
                        zf.writestr(f"overlays/{folder}/{name}.{ext}", encode(ov, p, pl.um_per_px))
                except JobCancelled:
                    raise
                except Exception as exc:
                    log.info("Tile %s failed: %s", name, exc)
                    errors.append({"file": it.name, "tile": name, "error": str(exc)})
                    continue
                k = um0 if um0 > 0 else None
                c = counts or {}
                rows.append([
                    it.group, it.name, name, "" if t.roi is None else t.roi + 1, t.row + 1, t.col + 1,
                    *(ihc_results._r(v * k, 2) if k else None for v in (t.x0, t.y0, t.w0, t.h0)),
                    t.x0, t.y0, t.w0, t.h0, pl.width, pl.height, ihc_results._r(pl.um_per_px or None, 5),
                    ihc_results._r(pl.magnification, 3), ihc_results._r(t.tissue * 100, 2), bar,
                    c.get("n_cells"), c.get("n_negative"), c.get("n_1plus"), c.get("n_2plus"), c.get("n_3plus"),
                    ihc_results._r(c.get("positive_pct"), 2), ihc_results._r(c.get("h_score"), 2),
                ])
                done += 1
                if progress and (done % 4 == 0 or done == total):
                    progress(done / total, f"Writing tiles ({done}/{total})")
        zf.writestr("tiles.csv", ihc_results._csv(rows), compress_type=deflate)
        zf.writestr("parameters.json", json.dumps({"tiles": asdict(p), "images": meta}, ensure_ascii=False, indent=2, default=str),
                    compress_type=deflate)
        zf.writestr("README.txt", README, compress_type=deflate)
        if errors:
            zf.writestr("errors.json", json.dumps(errors, ensure_ascii=False, indent=2), compress_type=deflate)
    if not done:
        if errors:
            raise ValueError(errors[0]["error"])
        raise ValueError("No tile has enough tissue: lower the minimum tissue fraction or export the whole image.")
    return done
