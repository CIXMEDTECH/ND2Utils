"""Regions drawn by hand on an IHC image: what to analyse and what to leave out.

A region is a closed polygon in µm, `{"id", "kind": "include" | "exclude", "points": [[x, y], …]}`.
With at least one "include" region only cells inside such regions count; "exclude" regions are
taken out in any case. Cells are tested by their centre, so regions re-score stored cells without
detecting them again."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
from skimage.measure import points_in_poly

KINDS = ("include", "exclude")
MAX_REGIONS = 200
MAX_POINTS = 2000

Region = dict[str, Any]


def parse(raw: Any) -> list[Region]:
    if not isinstance(raw, list) or len(raw) > MAX_REGIONS:
        raise ValueError(f"Expected a list of at most {MAX_REGIONS} regions.")
    out: list[Region] = []
    for i, r in enumerate(raw):
        if not isinstance(r, dict) or r.get("kind") not in KINDS:
            raise ValueError("A region is either 'include' or 'exclude'.")
        points = [[round(float(x), 2), round(float(y), 2)] for x, y in r.get("points") or []]
        if not 3 <= len(points) <= MAX_POINTS or not all(math.isfinite(v) for p in points for v in p):
            raise ValueError(f"A region needs 3 to {MAX_POINTS} points.")
        out.append({"id": str(r.get("id") or i)[:40], "kind": r["kind"], "points": points})
    return out


def key(regions: list[Region]) -> str:
    """Same key = same area."""
    return hashlib.sha1(json.dumps([[r["kind"], r["points"]] for r in regions]).encode()).hexdigest() if regions else ""


def _combine(regions: list[Region], covered: Any, empty: np.ndarray) -> np.ndarray:
    keep = empty.copy()
    if any(r["kind"] == "include" for r in regions):
        for r in regions:
            if r["kind"] == "include":
                keep |= covered(r)
    else:
        keep[...] = True
    for r in regions:
        if r["kind"] == "exclude":
            keep &= ~covered(r)
    return keep


def inside(regions: list[Region], x_um: np.ndarray, y_um: np.ndarray) -> np.ndarray:
    """Which points count."""
    xy = np.column_stack([x_um, y_um]).astype(np.float64)

    def covered(r: Region) -> np.ndarray:
        poly = np.asarray(r["points"], np.float64)
        hit = np.zeros(len(xy), bool)
        near = np.flatnonzero(((xy >= poly.min(0)) & (xy <= poly.max(0))).all(1))
        if len(near):
            hit[near] = points_in_poly(xy[near], poly)
        return hit

    return _combine(regions, covered, np.zeros(len(xy), bool))


def raster(regions: list[Region], shape: tuple[int, int], um: float) -> np.ndarray | None:
    """Mask of what counts on a grid of `um` µm/px; None = everything."""
    if not regions or um <= 0:
        return None

    def covered(r: Region) -> np.ndarray:
        img = Image.new("1", (shape[1], shape[0]))
        ImageDraw.Draw(img).polygon([(x / um - 0.5, y / um - 0.5) for x, y in r["points"]], fill=1, outline=1)
        return np.asarray(img, bool)

    return _combine(regions, covered, np.zeros(shape, bool))
