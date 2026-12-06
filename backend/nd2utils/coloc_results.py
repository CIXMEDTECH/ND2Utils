"""Colocalization results: running, caching, Prism tables, figure export, and ZIP archive."""

from __future__ import annotations

import csv
import io
import json
import logging
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from nd2utils import analyses, coloc, coloc_plot, comet, jsoncache, scalebar, store
from nd2utils.config import settings

log = logging.getLogger("nd2utils.coloc")

METRIC_LABELS = {
    "pearson_r": "Pearson's r (unthresholded)",
    "pearson_r_above": "Pearson's r (above threshold)",
    "pearson_r_below": "Pearson's r (below threshold)",
    "r2": "R²",
    "spearman_rho": "Spearman's ρ",
    "kendall_tau": "Kendall's τ-b",
    "overlap_r": "Manders' Overlap R",
    "manders_m1": "Manders' M1 (no threshold)",
    "manders_m2": "Manders' M2 (no threshold)",
    "manders_tm1": "Manders' tM1 (above Ch2 thr)",
    "manders_tm2": "Manders' tM2 (above Ch1 thr)",
    "icq": "Li's ICQ",
    "coloc_area_pct": "Colocalized Area (%)",
}


def _stats_of(res: dict[str, Any]) -> dict[str, Any]:
    g = res.get("global") or {}
    rois = res.get("rois") or []
    return {
        "analyzed_at": res.get("analyzed_at"),
        "error": res.get("error"),
        "um_per_px": res.get("um_per_px"),
        "channel_a": res.get("channel_a"),
        "channel_b": res.get("channel_b"),
        "channels": res.get("channels") or [],
        "global_metrics": g.get("metrics") or {},
        "global_thresholds": g.get("thresholds") or {},
        "roi_metrics": {rid: (rr.get("metrics") or {}) for rid, rr in (res.get("roi_results") or {}).items()},
        "line_count": len(res.get("lines") or []),
        "roi_count": len(rois),
        "roi_auto_count": sum(1 for r in rois if r.get("source") == "auto"),
    }


def read_stats(analysis_id: str, file_id: str) -> dict[str, Any] | None:
    data = jsoncache.read(analyses.stats_path(analysis_id, file_id), lambda: None)
    return data if isinstance(data, dict) else None


def _write(analysis_id: str, file_id: str, res: dict[str, Any]) -> None:
    analyses._write_result(analysis_id, file_id, res)  # noqa: SLF001
    jsoncache.write(analyses.stats_path(analysis_id, file_id), _stats_of(res))


def _sanitize_lines(raw_lines: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_lines or []):
        if not isinstance(item, dict):
            continue
        pts = [
            [round(float(p[0]), 2), round(float(p[1]), 2)]
            for p in (item.get("points") or [])
            if isinstance(p, (list, tuple)) and len(p) >= 2
        ]
        if len(pts) < 2:
            continue
        lid = str(item.get("id") or f"line_{idx + 1}")[:64]
        lw = max(1, min(21, int(item.get("line_width") or 1)))
        sc = item.get("scale") if item.get("scale") in coloc.PROFILE_SCALES else "raw"
        sm = round(max(0.0, min(5.0, float(item.get("smooth") or 0.0))), 2)
        chs = [int(c) for c in item["channels"]] if isinstance(item.get("channels"), list) else None
        out.append(
            {
                "id": lid,
                "name": str(item.get("name") or f"L{idx + 1}")[:60],
                "points": pts,
                "line_width": lw,
                "scale": sc,
                "smooth": sm,
                "channels": chs,
            }
        )
    return out


def _sanitize_rois(raw_rois: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_rois or []):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "rect").lower()
        if kind not in ("rect", "ellipse", "polygon"):
            continue
        pts = [
            [round(float(p[0]), 2), round(float(p[1]), 2)]
            for p in (item.get("points") or [])
            if isinstance(p, (list, tuple)) and len(p) >= 2
        ]
        if kind == "polygon" and len(pts) < 3:
            continue
        if kind in ("rect", "ellipse") and len(pts) < 2:
            continue
        rid = str(item.get("id") or f"roi_{idx + 1}")[:64]
        roi_out: dict[str, Any] = {
            "id": rid,
            "name": str(item.get("name") or f"ROI {idx + 1}")[:60],
            "type": kind,
            "points": pts,
        }
        if kind == "polygon" and isinstance(item.get("holes"), list):
            clean_holes: list[list[list[float]]] = []
            for hole in item["holes"]:
                hpts = [
                    [round(float(p[0]), 2), round(float(p[1]), 2)]
                    for p in (hole or [])
                    if isinstance(p, (list, tuple)) and len(p) >= 2
                ]
                if len(hpts) >= 3:
                    clean_holes.append(hpts)
            if clean_holes:
                roi_out["holes"] = clean_holes
        if item.get("source") in ("auto", "manual"):
            roi_out["source"] = item["source"]
        if item.get("mode") in coloc.AUTO_ROI_MODES:
            roi_out["mode"] = item["mode"]
        out.append(roi_out)
    return out


def effective_um_per_px(file_rec: dict[str, Any], params: coloc.ColocParams | None = None) -> float | None:
    if params is not None and params.um_per_px_override is not None and params.um_per_px_override > 0:
        return float(params.um_per_px_override)
    um = analyses.um_per_px(file_rec)
    return float(um) if um and um > 0 else None


def compute_preview(
    rec: dict[str, Any],
    file_id: str,
    file_rec: dict[str, Any],
    params: coloc.ColocParams,
    cache: bool = True,
) -> dict[str, Any]:
    prev = analyses.read_result(rec["id"], file_id) or {}
    lines = _sanitize_lines(prev.get("lines"))
    rois = _sanitize_rois(prev.get("rois"))
    plot_style = prev.get("plot_style") or {}
    planes = analyses.load_planes(file_id, file_rec, cache=cache)
    um = effective_um_per_px(file_rec, params)
    channels_meta = file_rec.get("channels") or []
    res = coloc.analyze_image(planes, channels_meta, params, um, rois=rois, lines=lines)
    res.update(
        {
            "file_id": file_id,
            "file_um_per_px": (analyses.um_per_px(file_rec) or None),
            "lines": lines,
            "rois": rois,
            "plot_style": plot_style,
            "suggested_psf_px": coloc.suggest_psf_px(file_rec, res["channel_a"], res["channel_b"]),
        }
    )
    return res


def prepare_job(rec: dict[str, Any], file_id: str, file_rec: dict[str, Any]) -> dict[str, Any]:
    params = analyses.file_params(rec, file_id)
    prev = analyses.read_result(rec["id"], file_id) or {}
    return {
        "file_id": file_id,
        "file_rec": file_rec,
        "params_dict": params.to_dict(),
        "lines": _sanitize_lines(prev.get("lines")),
        "rois": _sanitize_rois(prev.get("rois")),
        "plot_style": prev.get("plot_style") or {},
        "name": file_rec.get("name"),
    }


def compute_job(data_dir_str: str, job: dict[str, Any]) -> dict[str, Any]:
    data_dir = Path(data_dir_str)
    if settings.data_dir != data_dir:
        settings.data_dir = data_dir
    params = coloc.ColocParams.from_dict(job["params_dict"])
    file_id = job["file_id"]
    file_rec = job["file_rec"]
    try:
        planes = analyses.load_planes(file_id, file_rec, cache=False)
        um = effective_um_per_px(file_rec, params)
        channels_meta = file_rec.get("channels") or []
        lines = job.get("lines") or []
        res = coloc.analyze_image(
            planes,
            channels_meta,
            params,
            um,
            rois=job.get("rois") or [],
            lines=lines,
        )
        res["error"] = None
        return res
    except Exception as exc:
        log.warning("Colocalization analysis of %s failed: %s", file_id, exc)
        return {"global": {}, "roi_results": {}, "line_profiles": {}, "error": str(exc)}


def finish_job(analysis_id: str, job: dict[str, Any], res: dict[str, Any]) -> None:
    file_id = job["file_id"]
    file_rec = job["file_rec"]
    res.update(
        {
            "file_id": file_id,
            "file_um_per_px": (analyses.um_per_px(file_rec) or None),
            "name": job["name"],
            "folder": file_rec.get("folder") or "",
            "params": job["params_dict"],
            "lines": job.get("lines") or [],
            "rois": job.get("rois") or [],
            "plot_style": job.get("plot_style") or {},
            "suggested_psf_px": coloc.suggest_psf_px(file_rec, res.get("channel_a", 0), res.get("channel_b", 1))
            if not res.get("error")
            else None,
            "analyzed_at": time.time(),
        }
    )
    _write(analysis_id, file_id, res)


def run_one(rec: dict[str, Any], file_id: str, file_rec: dict[str, Any]) -> None:
    job = prepare_job(rec, file_id, file_rec)
    res = compute_job(str(settings.data_dir), job)
    finish_job(rec["id"], job, res)


def field_summary(rec: dict[str, Any], file_id: str) -> dict[str, Any]:
    stats = read_stats(rec["id"], file_id)
    if not stats:
        res = analyses.read_result(rec["id"], file_id)
        if not res:
            return {"analyzed": False}
        stats = _stats_of(res)
    if stats.get("error"):
        return {"analyzed": True, "error": stats["error"], "analyzed_at": stats.get("analyzed_at")}
    gm = stats.get("global_metrics") or {}
    roi_rs = [
        float(rm["pearson_r"])
        for rm in (stats.get("roi_metrics") or {}).values()
        if isinstance(rm, dict) and rm.get("pearson_r") is not None and np.isfinite(rm["pearson_r"])
    ]
    roi_mean_r = round(sum(roi_rs) / len(roi_rs), 4) if roi_rs else None
    return {
        "analyzed": True,
        "error": None,
        "analyzed_at": stats.get("analyzed_at"),
        "coloc": {
            "pearson_r": gm.get("pearson_r"),
            "manders_tm1": gm.get("manders_tm1"),
            "manders_tm2": gm.get("manders_tm2"),
            "icq": gm.get("icq"),
            "overlap_r": gm.get("overlap_r"),
        },
        "line_count": stats.get("line_count", 0),
        "roi_count": stats.get("roi_count", 0),
        "roi_mean_pearson_r": roi_mean_r,
    }


def set_annotations(
    rec: dict[str, Any],
    owner_id: str,
    file_id: str,
    lines: list[dict[str, Any]] | None,
    rois: list[dict[str, Any]] | None,
    plot_style: dict[str, Any] | None,
) -> dict[str, Any]:
    """Update lines, ROIs, and/or plot_style on one image and recompute affected profiles/ROIs."""
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    params = analyses.file_params(rec, file_id)
    existing = analyses.read_result(rec["id"], file_id)

    clean_lines = _sanitize_lines(lines) if lines is not None else _sanitize_lines((existing or {}).get("lines"))
    clean_rois = _sanitize_rois(rois) if rois is not None else _sanitize_rois((existing or {}).get("rois"))
    style_obj = coloc_plot.PlotStyle.from_dict(plot_style if plot_style is not None else (existing or {}).get("plot_style"))

    planes = analyses.load_planes(file_id, file_rec, cache=True)
    um = effective_um_per_px(file_rec, params)
    channels_meta = file_rec.get("channels") or []

    if existing and not existing.get("error") and existing.get("global"):
        res = dict(existing)
        ch_a, ch_b, prof_chs = coloc.resolve_channels(channels_meta, len(planes), params)
        h, w = planes[0].shape[-2], planes[0].shape[-1]

        if rois is not None:
            work_planes = [coloc.subtract_background(p, params.background_radius) for p in planes] if params.background_subtract else [np.asarray(p, dtype=np.float32) for p in planes]
            pa, pb = work_planes[ch_a], work_planes[ch_b]
            roi_results = {}
            compact_rois = len(clean_rois) > 10
            for roi in clean_rois:
                mask = coloc.rasterize_roi((h, w), roi)
                roi_results[roi["id"]] = {
                    "id": roi["id"],
                    "name": roi["name"],
                    **coloc.analyze_region(pa, pb, mask, params, um, compact=compact_rois),
                }
            res["roi_results"] = roi_results

        if lines is not None:
            prof_source = [coloc.subtract_background(p, params.background_radius) for p in planes] if params.background_subtract else planes
            line_profiles = {}
            for ln in clean_lines:
                use_chs = [i for i in (ln.get("channels") or prof_chs) if 0 <= i < len(planes)] or prof_chs
                lp = coloc.sample_line_profile(
                    prof_source,
                    channels_meta,
                    use_chs,
                    ln["points"],
                    um_per_px=um,
                    line_width=ln["line_width"],
                    scale=ln["scale"],
                    channel_a=ch_a,
                    channel_b=ch_b,
                    smooth=ln["smooth"],
                )
                lp["id"] = ln["id"]
                lp["name"] = ln["name"]
                line_profiles[ln["id"]] = lp
            res["line_profiles"] = line_profiles
    else:
        res = coloc.analyze_image(planes, channels_meta, params, um, rois=clean_rois, lines=clean_lines)
        res["error"] = None

    res.update(
        {
            "file_id": file_id,
            "file_um_per_px": (analyses.um_per_px(file_rec) or None),
            "name": file_rec.get("name"),
            "folder": file_rec.get("folder") or "",
            "params": params.to_dict(),
            "lines": clean_lines,
            "rois": clean_rois,
            "plot_style": style_obj.to_dict(),
            "suggested_psf_px": coloc.suggest_psf_px(file_rec, res.get("channel_a", 0), res.get("channel_b", 1)),
            "analyzed_at": (existing or {}).get("analyzed_at") or time.time(),
        }
    )
    _write(rec["id"], file_id, res)
    return res


def run_randomization(
    rec: dict[str, Any],
    owner_id: str,
    file_id: str,
    roi_id: str | None = None,
    iterations: int | None = None,
    psf_px: float | None = None,
    block_size: int | None = None,
) -> dict[str, Any]:
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    params = analyses.file_params(rec, file_id)
    res = analyses.read_result(rec["id"], file_id)
    if res is None or res.get("error"):
        res = set_annotations(rec, owner_id, file_id, None, None, None)

    planes = analyses.load_planes(file_id, file_rec, cache=True)
    um = analyses.um_per_px(file_rec) or None
    ch_a, ch_b, _ = coloc.resolve_channels(file_rec.get("channels") or [], len(planes), params)
    pa = coloc.subtract_background(planes[ch_a], params.background_radius) if params.background_subtract else np.asarray(planes[ch_a], dtype=np.float32)
    pb = coloc.subtract_background(planes[ch_b], params.background_radius) if params.background_subtract else np.asarray(planes[ch_b], dtype=np.float32)

    mask = None
    if roi_id:
        roi = next((r for r in (res.get("rois") or []) if r.get("id") == roi_id), None)
        if roi is None:
            raise ValueError(f"ROI {roi_id} not found.")
        mask = coloc.rasterize_roi(pa.shape[-2:], roi)

    rand = coloc.costes_randomization(
        pa,
        pb,
        mask,
        psf_px=psf_px if psf_px is not None else params.psf_px,
        block_size=block_size if block_size is not None else params.costes_block_size,
        iterations=iterations if iterations is not None else params.costes_rand_iterations,
        um_per_px=um,
    )

    if roi_id:
        rr = dict((res.get("roi_results") or {}).get(roi_id) or {})
        rr["randomization"] = rand
        res.setdefault("roi_results", {})[roi_id] = rr
    else:
        g = dict(res.get("global") or {})
        g["randomization"] = rand
        res["global"] = g

    _write(rec["id"], file_id, res)
    return rand


def summary(rec: dict[str, Any], scope: str = "global") -> dict[str, Any]:
    use_scope = "roi" if scope == "roi" else "global"
    groups_of = rec.get("groups") or {}
    order = list(dict.fromkeys(groups_of.get(fid, "/") for fid in rec["file_ids"]))
    rows: list[dict[str, Any]] = []
    image_total = 0
    roi_total = 0
    for fid in rec["file_ids"]:
        st = read_stats(rec["id"], fid)
        if not st:
            res = analyses.read_result(rec["id"], fid)
            st = _stats_of(res) if res else None
        if not st or st.get("error"):
            continue
        gm = st.get("global_metrics") or {}
        if gm:
            image_total += 1
        roi_map = st.get("roi_metrics") or {}
        valid_rois = [rm for rm in roi_map.values() if isinstance(rm, dict) and rm]
        roi_total += len(valid_rois)
        grp = groups_of.get(fid, "/")
        if use_scope == "roi":
            for rm in valid_rois:
                rows.append({"group": grp, "file_id": fid, "metrics": rm})
        else:
            if not gm:
                continue
            rows.append({"group": grp, "file_id": fid, "metrics": gm})

    groups = []
    for label in order:
        members = [r for r in rows if r["group"] == label]
        metrics_desc = {
            m: comet.describe([r["metrics"].get(m) for r in members if r["metrics"].get(m) is not None])
            for m in coloc.KEY_METRICS
        }
        values = {
            m: [round(float(r["metrics"][m]), 4) for r in members if r["metrics"].get(m) is not None]
            for m in coloc.KEY_METRICS
        }
        groups.append(
            {
                "group": label,
                "n": len(members),
                "image_n": len({r["file_id"] for r in members}),
                "metrics": metrics_desc,
                "values": values,
            }
        )
    return {
        "type": "coloc",
        "scope": use_scope,
        "groups": groups,
        "total": len(rows),
        "image_total": image_total,
        "roi_total": roi_total,
    }


# --- images & overlays ------------------------------------------------------------------------


def channel_png(rec: dict[str, Any], owner_id: str, file_id: str, channel: int) -> bytes:
    from PIL import Image

    ch_idx = max(0, int(channel))
    path = analyses._dir(rec["id"]) / f"{file_id}.c{ch_idx}.png"  # noqa: SLF001
    try:
        return path.read_bytes()
    except OSError:
        pass
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    planes = analyses.load_planes(file_id, file_rec, cache=True)
    if ch_idx >= len(planes):
        raise ValueError(f"Channel {ch_idx + 1} does not exist in {file_rec.get('name')}.")
    gray, _ = comet.to_gray8(planes, ch_idx)
    buf = io.BytesIO()
    Image.fromarray(gray, "L").save(buf, format="PNG", optimize=False)
    body = buf.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return body


def _stretch(arr: np.ndarray) -> np.ndarray:
    lo, hi = np.percentile(arr, [0.2, 99.8])
    hi = max(float(hi), float(lo) + 1.0)
    return np.clip((arr.astype(np.float32) - float(lo)) / (hi - float(lo)), 0.0, 1.0)


def overlay_rgb(rec: dict[str, Any], owner_id: str, file_id: str, res: dict[str, Any] | None = None) -> np.ndarray | None:
    from PIL import Image, ImageDraw

    from nd2utils.render import _font

    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        return None
    if res is None:
        res = analyses.read_result(rec["id"], file_id) or {}
    planes = analyses.load_planes(file_id, file_rec, cache=True)
    if not planes:
        return None
    channels_meta = file_rec.get("channels") or []
    h, w = planes[0].shape[-2], planes[0].shape[-1]
    acc = np.zeros((h, w, 3), dtype=np.float32)
    for i, p in enumerate(planes):
        meta = channels_meta[i] if i < len(channels_meta) else {}
        if coloc._is_brightfield(meta):  # noqa: SLF001
            continue
        col = np.array(list(meta.get("color") or [255, 255, 255])[:3], dtype=np.float32)
        if col.max() <= 0:
            col = np.array([255, 255, 255], dtype=np.float32)
        acc += _stretch(p)[..., None] * col

    img = Image.fromarray(np.clip(acc, 0, 255).astype(np.uint8), "RGB")
    draw = ImageDraw.Draw(img)
    lw = max(2, w // 400)
    font = _font(max(13, w // 55))

    rois_list = res.get("rois") or []
    roi_font = _font(max(10, w // 75)) if len(rois_list) > 15 else font
    for idx, roi in enumerate(rois_list):
        pts = [(float(p[0]), float(p[1])) for p in (roi.get("points") or [])]
        kind = roi.get("type")
        if kind == "rect" and len(pts) >= 2:
            draw.rectangle([min(pts[0][0], pts[1][0]), min(pts[0][1], pts[1][1]), max(pts[0][0], pts[1][0]), max(pts[0][1], pts[1][1])], outline=(56, 189, 248), width=lw)
        elif kind == "ellipse" and len(pts) >= 2:
            draw.ellipse([min(pts[0][0], pts[1][0]), min(pts[0][1], pts[1][1]), max(pts[0][0], pts[1][0]), max(pts[0][1], pts[1][1])], outline=(56, 189, 248), width=lw)
        elif kind == "polygon" and len(pts) >= 3:
            draw.line(pts + [pts[0]], fill=(56, 189, 248), width=lw)
            for hole in roi.get("holes") or []:
                hpts = [(float(p[0]), float(p[1])) for p in (hole or []) if len(p) >= 2]
                if len(hpts) >= 3:
                    draw.line(hpts + [hpts[0]], fill=(56, 189, 248), width=max(1, lw - 1))
        if pts:
            draw.text((pts[0][0] + 4, max(2.0, pts[0][1] - 18)), str(roi.get("name") or f"ROI {idx + 1}"), fill=(56, 189, 248), font=roi_font)

    for idx, ln in enumerate(res.get("lines") or []):
        pts = [(float(p[0]), float(p[1])) for p in (ln.get("points") or [])]
        if len(pts) >= 2:
            draw.line(pts, fill=(250, 204, 21), width=lw + 1)
            draw.text((pts[0][0] + 4, max(2.0, pts[0][1] - 18)), str(ln.get("name") or f"L{idx + 1}"), fill=(250, 204, 21), font=font)

    um = effective_um_per_px(file_rec, analyses.file_params(rec, file_id)) or 0.0
    sb = scalebar.auto_scale_um(um, w, file_rec.get("magnification"), file_rec.get("zoom")) if um > 0 else None
    if sb:
        bar_um, bar_px = sb
        pad = max(16, w // 40)
        bar_h = max(4, h // 180)
        x1 = w - pad
        x0 = max(pad, x1 - bar_px)
        y1 = h - pad
        y0 = y1 - bar_h
        draw.rectangle([x0, y0, x1, y1], fill=(255, 255, 255))
        lbl = f"{int(bar_um) if float(bar_um).is_integer() else bar_um} µm"
        draw.text((x0, max(2, y0 - max(16, w // 45))), lbl, fill=(255, 255, 255), font=font)

    return np.asarray(img)


def _get_result_or_compute(rec: dict[str, Any], owner_id: str, file_id: str) -> dict[str, Any]:
    res = analyses.read_result(rec["id"], file_id)
    if res is not None and not res.get("error"):
        return res
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    run_one(rec, file_id, file_rec)
    res = analyses.read_result(rec["id"], file_id)
    if not res or res.get("error"):
        raise ValueError((res or {}).get("error") or "Analysis failed.")
    return res


def _region_and_channels(res: dict[str, Any], roi_id: str | None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    channels = res.get("channels") or []
    ca = int(res.get("channel_a", 0))
    cb = int(res.get("channel_b", 1))
    ch_a = channels[ca] if ca < len(channels) else {"index": ca, "name": f"C{ca + 1}", "color": [0, 255, 0]}
    ch_b = channels[cb] if cb < len(channels) else {"index": cb, "name": f"C{cb + 1}", "color": [255, 0, 0]}
    if roi_id:
        region = (res.get("roi_results") or {}).get(roi_id)
        if not region:
            raise ValueError(f"ROI {roi_id} not found.")
    else:
        region = res.get("global") or {}
    return region, ch_a, ch_b


def render_figure_for_analysis(
    rec: dict[str, Any],
    owner_id: str,
    chart: str,
    fmt: str = "png",
    file_id: str | None = None,
    line_id: str | None = None,
    roi_id: str | None = None,
    metric: str = "pearson_r",
    style_dict: dict[str, Any] | None = None,
    scope: str = "global",
) -> tuple[bytes, str, str]:
    """Build payload and render any coloc figure directly into requested image/vector format."""
    if chart == "group_summary":
        s = summary(rec, scope=scope)
        if not any(g["n"] > 0 for g in s["groups"]):
            raise ValueError("No data available for group summary.")
        style = coloc_plot.PlotStyle.from_dict(style_dict)
        m_key = metric if metric in coloc.KEY_METRICS else "pearson_r"
        body, mime, ext = coloc_plot.render_figure(
            "group_summary",
            {"summary": s, "metric": m_key, "metric_label": METRIC_LABELS.get(m_key, m_key)},
            style,
            fmt,
        )
        prefix = "coloc_cells_" if scope == "roi" else "coloc_"
        return body, mime, f"{prefix}{m_key}.{ext}"

    if not file_id:
        raise ValueError("file_id is required for this chart.")
    res = _get_result_or_compute(rec, owner_id, file_id)
    merged_style = {**(res.get("plot_style") or {}), **(style_dict or {})}
    style = coloc_plot.PlotStyle.from_dict(merged_style)
    stem = Path(str(res.get("name") or file_id)).stem

    if chart == "line_profile":
        profiles = res.get("line_profiles") or {}
        if not profiles:
            raise ValueError("Draw at least one line on the image first.")
        lp = profiles.get(line_id) if line_id else next(iter(profiles.values()))
        if not lp:
            raise ValueError(f"Line {line_id} not found.")
        body, mime, ext = coloc_plot.render_figure("line_profile", {"line_profile": lp}, style, fmt)
        return body, mime, f"{stem}_{lp.get('name', 'profile')}.{ext}"

    region, ch_a, ch_b = _region_and_channels(res, roi_id)
    if chart in ("cytofluorogram", "ica", "ccf"):
        body, mime, ext = coloc_plot.render_figure(chart, {"region": region, "ch_a": ch_a, "ch_b": ch_b}, style, fmt)
        return body, mime, f"{stem}_{chart}.{ext}"

    if chart == "composite":
        profiles = res.get("line_profiles") or {}
        lp = (profiles.get(line_id) if line_id else next(iter(profiles.values()), None)) if profiles else None
        img_rgb = overlay_rgb(rec, owner_id, file_id, res)
        body, mime, ext = coloc_plot.render_figure(
            "composite",
            {"overlay_img": img_rgb, "line_profile": lp, "region": region, "ch_a": ch_a, "ch_b": ch_b},
            style,
            fmt,
        )
        return body, mime, f"{stem}_composite.{ext}"

    raise ValueError(f"Unsupported chart type: {chart}")


# --- Prism tables & ZIP export ----------------------------------------------------------------


def _table_bytes(rows: list[list[Any]], fmt: str = "csv") -> tuple[bytes, str, str]:
    is_tsv = fmt.lower() == "tsv"
    buf = io.StringIO()
    csv.writer(buf, delimiter="\t" if is_tsv else ",", lineterminator="\n").writerows(rows)
    text = buf.getvalue()
    if is_tsv:
        return text.encode("utf-8"), "text/tab-separated-values; charset=utf-8", "tsv"
    return ("\ufeff" + text).encode("utf-8"), "text/csv; charset=utf-8", "csv"


def _metric_row(group: str, name: str, region_name: str, ch_a_name: str, ch_b_name: str, reg: dict[str, Any]) -> list[Any]:
    m = reg.get("metrics") or {}
    thr = reg.get("thresholds") or {}
    ccf = reg.get("ccf") or {}
    rand = reg.get("randomization") or {}
    warns = ";".join(str(w.get("code") or "") for w in (reg.get("warnings") or []) if w.get("code"))
    return [
        group,
        name,
        region_name,
        ch_a_name,
        ch_b_name,
        m.get("pearson_r", ""),
        m.get("pearson_r_above", ""),
        m.get("pearson_r_below", ""),
        m.get("r2", ""),
        m.get("spearman_rho", ""),
        m.get("kendall_tau", ""),
        m.get("overlap_r", ""),
        m.get("k1", ""),
        m.get("k2", ""),
        m.get("manders_m1", ""),
        m.get("manders_m2", ""),
        m.get("manders_tm1", ""),
        m.get("manders_tm2", ""),
        thr.get("method_used", ""),
        thr.get("ta", ""),
        thr.get("tb", ""),
        m.get("tls_slope", ""),
        m.get("tls_intercept", ""),
        m.get("icq", ""),
        m.get("coloc_area_pct", ""),
        ccf.get("peak_dx_um") if ccf.get("peak_dx_um") is not None else ccf.get("peak_dx_px", ""),
        ccf.get("peak_r", ""),
        rand.get("costes_p", ""),
        rand.get("p_value", ""),
        rand.get("psf_px", ""),
        reg.get("pixel_count", ""),
        warns,
    ]


_SUMMARY_HEADER = [
    "Group",
    "FileName",
    "Region",
    "ChannelA",
    "ChannelB",
    "Pearson_r",
    "Pearson_r_above",
    "Pearson_r_below",
    "R2",
    "Spearman_rho",
    "Kendall_tau",
    "Overlap_R",
    "k1",
    "k2",
    "M1",
    "M2",
    "tM1",
    "tM2",
    "Threshold_Method",
    "Threshold_A",
    "Threshold_B",
    "TLS_Slope",
    "TLS_Intercept",
    "Li_ICQ",
    "Coloc_Area_Pct",
    "CCF_Peak_dx",
    "CCF_Peak_r",
    "Costes_P_Value",
    "Empirical_p_value",
    "PSF_px",
    "Pixels",
    "Warnings",
]


def prism_table(
    rec: dict[str, Any],
    owner_id: str,
    kind: str,
    file_id: str | None = None,
    line_id: str | None = None,
    roi_id: str | None = None,
    metric: str = "pearson_r",
    fmt: str = "csv",
    distance_unit: str | None = None,
    scope: str = "global",
) -> tuple[bytes, str, str, str]:
    """Generate Prism-ready CSV/TSV tables. Returns (bytes, mime, ext, filename)."""
    if kind == "line_profile":
        if not file_id:
            raise ValueError("file_id is required.")
        res = _get_result_or_compute(rec, owner_id, file_id)
        profiles = res.get("line_profiles") or {}
        if not profiles:
            raise ValueError("No line profiles on this image.")
        lp = profiles.get(line_id) if line_id else next(iter(profiles.values()))
        if not lp:
            raise ValueError("Line profile not found.")
        style = coloc_plot.PlotStyle.from_dict(res.get("plot_style"))
        unit = distance_unit if distance_unit in coloc_plot.DISTANCE_UNITS else style.distance_unit
        use_um = (unit != "px") and bool(lp.get("distances_um"))
        dist = (lp.get("distances_um") if use_um else lp.get("distances_px")) or []
        dist_hdr = "Distance (um)" if use_um else "Distance (px)"
        chs = lp.get("channels") or []
        headers = [dist_hdr] + [coloc_plot._resolve_channel_label(int(c["index"]), str(c["name"]), style) for c in chs]  # noqa: SLF001
        rows: list[list[Any]] = [headers]
        for i, d in enumerate(dist):
            rows.append([d] + [c["values"][i] if i < len(c["values"]) else "" for c in chs])
        body, mime, ext = _table_bytes(rows, fmt)
        stem = Path(str(res.get("name") or file_id)).stem
        return body, mime, ext, f"{stem}_{lp.get('name', 'profile')}_prism_xy.{ext}"

    if kind == "group_column":
        s = summary(rec, scope=scope)
        m_key = metric if metric in coloc.KEY_METRICS else "pearson_r"
        groups = s.get("groups") or []
        headers = [str(g["group"]) for g in groups]
        cols = [(g.get("values") or {}).get(m_key, []) for g in groups]
        max_len = max((len(c) for c in cols), default=0)
        rows = [headers]
        for r_i in range(max_len):
            rows.append([c[r_i] if r_i < len(c) else "" for c in cols])
        body, mime, ext = _table_bytes(rows, fmt)
        prefix = "prism_cells_group_" if scope == "roi" else "prism_group_"
        return body, mime, ext, f"{prefix}{m_key}.{ext}"

    if kind == "summary":
        groups_of = rec.get("groups") or {}
        rows = [_SUMMARY_HEADER]
        for fid in rec["file_ids"]:
            res = analyses.read_result(rec["id"], fid)
            if not res or res.get("error"):
                continue
            grp = groups_of.get(fid, "/")
            fname = str(res.get("name") or fid)
            _, ch_a, ch_b = _region_and_channels(res, None)
            rows.append(_metric_row(grp, fname, "Whole Image", ch_a["name"], ch_b["name"], res.get("global") or {}))
            for rr in (res.get("roi_results") or {}).values():
                rows.append(_metric_row(grp, fname, rr.get("name") or rr.get("id") or "ROI", ch_a["name"], ch_b["name"], rr))
        body, mime, ext = _table_bytes(rows, fmt)
        return body, mime, ext, f"colocalization_summary.{ext}"

    if kind in ("ccf", "cytofluorogram"):
        if not file_id:
            raise ValueError("file_id is required.")
        res = _get_result_or_compute(rec, owner_id, file_id)
        region, ch_a, ch_b = _region_and_channels(res, roi_id)
        stem = Path(str(res.get("name") or file_id)).stem
        if kind == "ccf":
            ccf = region.get("ccf") or {}
            style = coloc_plot.PlotStyle.from_dict(res.get("plot_style"))
            unit = distance_unit if distance_unit in coloc_plot.DISTANCE_UNITS else style.distance_unit
            use_um = (unit != "px") and bool(ccf.get("shifts_um"))
            xs = (ccf.get("shifts_um") if use_um else ccf.get("shifts_px")) or []
            rs = ccf.get("r_values") or []
            rows = [["Shift_dx (um)" if use_um else "Shift_dx (px)", "Pearson_r"]]
            for i, xv in enumerate(xs):
                rows.append([xv, rs[i] if i < len(rs) else ""])
            body, mime, ext = _table_bytes(rows, fmt)
            return body, mime, ext, f"{stem}_ccf.{ext}"
        cyto = region.get("cytofluorogram") or {}
        nb = max(1, int(cyto.get("bins") or 128))
        a0, a1 = float(cyto.get("a_min", 0.0)), float(cyto.get("a_max", 1.0))
        b0, b1 = float(cyto.get("b_min", 0.0)), float(cyto.get("b_max", 1.0))
        rows = [[f"{ch_a['name']}_bin_center", f"{ch_b['name']}_bin_center", "PixelCount"]]
        for ix, iy, cnt in cyto.get("cells") or []:
            va = a0 + (ix + 0.5) * (a1 - a0) / nb
            vb = b0 + (iy + 0.5) * (b1 - b0) / nb
            rows.append([round(va, 3), round(vb, 3), cnt])
        body, mime, ext = _table_bytes(rows, fmt)
        return body, mime, ext, f"{stem}_cytofluorogram.{ext}"

    raise ValueError(f"Unsupported table kind: {kind}")


def export_archive(rec: dict[str, Any], owner_id: str, dest: Path, progress=None) -> None:
    """Export all tables, Prism XY/Column files, publication figures, overlays and parameters."""
    groups_of = rec.get("groups") or {}
    metric_rows = [_SUMMARY_HEADER]
    line_metric_rows = [["Group", "FileName", "Line", "Length_px", "Length_um", "LineWidth_px", "Scale", "Pearson_r", "R2", "Spearman_rho", "Overlap_R", "M1", "M2", "tM1", "tM2", "ICQ"]]

    items: list[tuple[str, str, str, dict[str, Any]]] = []
    for fid in rec["file_ids"]:
        res = analyses.read_result(rec["id"], fid)
        if not res or res.get("error"):
            continue
        grp = groups_of.get(fid, "/")
        fname = str(res.get("name") or fid)
        items.append((fid, grp, fname, res))
        _, ch_a, ch_b = _region_and_channels(res, None)
        metric_rows.append(_metric_row(grp, fname, "Whole Image", ch_a["name"], ch_b["name"], res.get("global") or {}))
        for rr in (res.get("roi_results") or {}).values():
            metric_rows.append(_metric_row(grp, fname, rr.get("name") or rr.get("id") or "ROI", ch_a["name"], ch_b["name"], rr))
        for lp in (res.get("line_profiles") or {}).values():
            lm = lp.get("metrics") or {}
            line_metric_rows.append(
                [
                    grp,
                    fname,
                    lp.get("name") or lp.get("id"),
                    lp.get("length_px"),
                    lp.get("length_um") or "",
                    lp.get("line_width"),
                    lp.get("scale"),
                    lm.get("pearson_r", ""),
                    lm.get("r2", ""),
                    lm.get("spearman_rho", ""),
                    lm.get("overlap_r", ""),
                    lm.get("manders_m1", ""),
                    lm.get("manders_m2", ""),
                    lm.get("manders_tm1", ""),
                    lm.get("manders_tm2", ""),
                    lm.get("icq", ""),
                ]
            )

    s = summary(rec)
    summary_rows = [["Group", "Metric", "n", "Mean", "SD", "SEM", "Median", "Min", "Max"]]
    for g in s["groups"]:
        for m_key, st in g["metrics"].items():
            summary_rows.append([g["group"], m_key, st["n"], st["mean"], st["sd"], st["sem"], st["median"], st["min"], st["max"]])

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("colocalization_metrics.csv", _table_bytes(metric_rows, "csv")[0])
        zf.writestr("group_summary.csv", _table_bytes(summary_rows, "csv")[0])
        zf.writestr("line_profiles_metrics.csv", _table_bytes(line_metric_rows, "csv")[0])
        zf.writestr("parameters.json", json.dumps({"params": rec.get("params"), "overrides": rec.get("overrides"), "groups": groups_of}, ensure_ascii=False, indent=2))

        for m_key in ("pearson_r", "manders_tm1", "manders_tm2", "icq", "overlap_r"):
            body, _, _, _ = prism_table(rec, owner_id, "group_column", metric=m_key, fmt="csv")
            zf.writestr(f"prism/group_{m_key}.csv", body)

        if s["groups"]:
            for fmt in ("png", "svg"):
                fig_bytes, _, _ = render_figure_for_analysis(rec, owner_id, "group_summary", fmt=fmt, metric="pearson_r")
                zf.writestr(f"figures/group_comparison_pearson_r.{fmt}", fig_bytes)

        s_roi = summary(rec, scope="roi")
        if s_roi["total"] > 0:
            roi_summary_rows = [["Group", "Metric", "n", "Mean", "SD", "SEM", "Median", "Min", "Max"]]
            for g in s_roi["groups"]:
                for m_key, st in g["metrics"].items():
                    roi_summary_rows.append([g["group"], m_key, st["n"], st["mean"], st["sd"], st["sem"], st["median"], st["min"], st["max"]])
            zf.writestr("group_summary_cells.csv", _table_bytes(roi_summary_rows, "csv")[0])
            for m_key in ("pearson_r", "manders_tm1", "manders_tm2", "icq", "overlap_r"):
                body, _, _, _ = prism_table(rec, owner_id, "group_column", metric=m_key, fmt="csv", scope="roi")
                zf.writestr(f"prism/cells_group_{m_key}.csv", body)
            for fmt in ("png", "svg"):
                fig_bytes, _, _ = render_figure_for_analysis(rec, owner_id, "group_summary", fmt=fmt, metric="pearson_r", scope="roi")
                zf.writestr(f"figures/group_comparison_cells_pearson_r.{fmt}", fig_bytes)

        total = max(1, len(items))
        for idx, (fid, grp, fname, res) in enumerate(items):
            folder = grp.strip("/").replace("/", "_") or "root"
            stem = "".join(ch if ch.isalnum() or ch in "-_+. " else "_" for ch in Path(fname).stem).strip() or fid
            style = coloc_plot.PlotStyle.from_dict(res.get("plot_style"))

            # Cytofluorogram
            reg, ch_a, ch_b = _region_and_channels(res, None)
            if (reg.get("cytofluorogram") or {}).get("cells"):
                cy_bytes, _, _ = coloc_plot.render_figure("cytofluorogram", {"region": reg, "ch_a": ch_a, "ch_b": ch_b}, style, "png")
                zf.writestr(f"figures/cytofluorograms/{folder}/{stem}_cyto.png", cy_bytes)

            # Line profiles: Prism XY table + PNG + SVG
            for lp in (res.get("line_profiles") or {}).values():
                lname = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(lp.get("name") or lp.get("id"))).strip() or "line"
                tbl_bytes, _, _, _ = prism_table(rec, owner_id, "line_profile", file_id=fid, line_id=lp["id"], fmt="csv")
                zf.writestr(f"prism/line_profiles/{folder}/{stem}_{lname}.csv", tbl_bytes)
                for fmt in ("png", "svg"):
                    lp_bytes, _, _ = coloc_plot.render_figure("line_profile", {"line_profile": lp}, style, fmt)
                    zf.writestr(f"figures/line_profiles/{folder}/{stem}_{lname}.{fmt}", lp_bytes)

            # Composite overlay
            rgb = overlay_rgb(rec, owner_id, fid, res)
            if rgb is not None:
                from PIL import Image

                buf = io.BytesIO()
                Image.fromarray(rgb, "RGB").save(buf, format="PNG")
                zf.writestr(f"overlays/{folder}/{stem}_coloc.png", buf.getvalue(), compress_type=zipfile.ZIP_STORED)

            if progress:
                progress((idx + 1) / total)


def apply_batch_lines(
    rec: dict[str, Any],
    owner_id: str,
    *,
    mode: str,
    file_ids: list[str] | None = None,
    source_file_id: str | None = None,
    line_id: str | None = None,
    length_um: float | None = None,
    length_px: float | None = None,
    angle_deg: float = 0.0,
    line_width: int = 3,
    scale: str = "raw",
    smooth: float = 1.0,
    replace: bool = True,
    selected_file_id: str | None = None,
) -> dict[str, Any]:
    """Batch-manage profile lines per image (independent auto placement, copy-to-all, or clear)."""
    if mode not in ("auto_per_image", "copy_to_all", "clear"):
        raise ValueError(f"Unsupported batch line mode: {mode}")

    allowed = set(rec.get("file_ids") or [])
    targets = [fid for fid in (file_ids or rec.get("file_ids") or []) if fid in allowed]
    if not targets:
        raise ValueError("No matching images in this analysis.")

    source_line: dict[str, Any] | None = None
    if mode == "copy_to_all":
        if not source_file_id or source_file_id not in allowed:
            raise FileNotFoundError(source_file_id or "")
        src_res = analyses.read_result(rec["id"], source_file_id) or {}
        src_lines = _sanitize_lines(src_res.get("lines"))
        if line_id:
            source_line = next((ln for ln in src_lines if ln["id"] == line_id), None)
        elif src_lines:
            source_line = src_lines[0]
        if source_line is None:
            raise ValueError("Source line not found on the selected image.")

    updated_count = 0
    selected_result: dict[str, Any] | None = None
    for fid in targets:
        file_rec = store.get_owned_file(fid, owner_id)
        if file_rec is None:
            continue
        existing = analyses.read_result(rec["id"], fid) or {}
        existing_lines = _sanitize_lines(existing.get("lines"))

        if mode == "clear":
            next_lines: list[dict[str, Any]] = []
        elif mode == "copy_to_all":
            assert source_line is not None
            w = float(file_rec.get("width") or 0)
            h = float(file_rec.get("height") or 0)
            if w <= 0 or h <= 0:
                planes = analyses.load_planes(fid, file_rec, cache=True)
                h, w = float(planes[0].shape[-2]), float(planes[0].shape[-1])
            clamped_pts = [
                [round(max(0.0, min(w - 1.0, float(p[0]))), 2), round(max(0.0, min(h - 1.0, float(p[1]))), 2)]
                for p in source_line["points"]
            ]
            copied = {
                **source_line,
                "id": source_line["id"] if replace else f"l_copy_{fid[:6]}_{len(existing_lines) + 1}",
                "name": source_line["name"] if replace else f"L{len(existing_lines) + 1}",
                "points": clamped_pts,
            }
            next_lines = [copied] if replace else [*existing_lines, copied]
        else:
            planes = analyses.load_planes(fid, file_rec, cache=True)
            if len(planes) < 2:
                continue
            params = analyses.file_params(rec, fid)
            um = effective_um_per_px(file_rec, params)
            channels_meta = file_rec.get("channels") or []
            ch_a, ch_b, _ = coloc.resolve_channels(channels_meta, len(planes), params)
            lid = "l_auto" if replace else f"l_auto_{fid[:6]}_{len(existing_lines) + 1}"
            lname = "L1" if replace else f"L{len(existing_lines) + 1}"
            auto_ln = coloc.auto_default_line(
                planes,
                ch_a,
                ch_b,
                um,
                length_um=length_um,
                length_px=length_px,
                angle_deg=angle_deg,
                line_width=line_width,
                scale=scale,
                smooth=smooth,
                line_id=lid,
                name=lname,
            )
            next_lines = [auto_ln] if replace else [*existing_lines, auto_ln]

        saved_res = set_annotations(rec, owner_id, fid, next_lines, None, None)
        updated_count += 1
        if fid == selected_file_id:
            selected_result = saved_res

    return {"updated": updated_count, "selected_result": selected_result}


def apply_auto_rois(
    rec: dict[str, Any],
    owner_id: str,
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
    replace: str = "auto",
    file_ids: list[str] | None = None,
    selected_file_id: str | None = None,
) -> dict[str, Any]:
    """Automatically segment single-cell / nuclear / cytoplasm ROIs across selected images."""
    allowed_modes = (*coloc.AUTO_ROI_MODES, "clear_auto", "clear_all")
    if mode not in allowed_modes:
        raise ValueError(f"Unsupported auto-ROI mode: {mode}")
    if replace not in ("auto", "all", "append"):
        raise ValueError(f"Unsupported replace mode: {replace}")

    allowed = set(rec.get("file_ids") or [])
    targets = [fid for fid in (file_ids or rec.get("file_ids") or []) if fid in allowed]
    if not targets:
        raise ValueError("No matching images in this analysis.")

    updated_count = 0
    total_rois = 0
    per_file: dict[str, int] = {}
    errors: dict[str, str] = {}
    selected_result: dict[str, Any] | None = None
    selected_meta: dict[str, Any] | None = None

    for fid in targets:
        file_rec = store.get_owned_file(fid, owner_id)
        if file_rec is None:
            continue
        existing = analyses.read_result(rec["id"], fid) or {}
        existing_rois = _sanitize_rois(existing.get("rois"))

        if mode == "clear_all":
            next_rois: list[dict[str, Any]] = []
            meta = {"mode": mode, "seed_channel": None, "detected": 0, "kept": 0, "expand_px": 0, "diameter": 0.0}
        elif mode == "clear_auto":
            next_rois = [r for r in existing_rois if r.get("source") != "auto"]
            meta = {"mode": mode, "seed_channel": None, "detected": 0, "kept": 0, "expand_px": 0, "diameter": 0.0}
        else:
            try:
                planes = analyses.load_planes(fid, file_rec, cache=True)
                if len(planes) < 2:
                    raise ValueError("Colocalization requires at least 2 channels.")
                params = analyses.file_params(rec, fid)
                channels_meta = file_rec.get("channels") or []
                ch_a, ch_b, _ = coloc.resolve_channels(channels_meta, len(planes), params)
                new_rois, meta = coloc.auto_segment_rois(
                    planes,
                    channels_meta,
                    ch_a,
                    ch_b,
                    mode=mode,
                    seed_channel=seed_channel,
                    threshold_method=threshold_method,
                    threshold_factor=threshold_factor,
                    expand_px=expand_px,
                    split_touching=split_touching,
                    split_strength=split_strength,
                    min_area=min_area,
                    max_area=max_area,
                    exclude_border=exclude_border,
                    double_positive_only=double_positive_only,
                    max_cells=max_cells,
                )
            except ValueError as exc:
                if len(targets) == 1:
                    raise
                errors[fid] = str(exc)
                continue

            if replace == "all":
                next_rois = new_rois
            elif replace == "auto":
                kept_manual = [r for r in existing_rois if r.get("source") != "auto"]
                used_ids = {r["id"] for r in kept_manual}
                merged = list(kept_manual)
                for r in new_rois:
                    rid = r["id"]
                    if rid in used_ids:
                        suffix = 1
                        while f"{rid}_{suffix}" in used_ids:
                            suffix += 1
                        rid = f"{rid}_{suffix}"
                    used_ids.add(rid)
                    merged.append({**r, "id": rid})
                next_rois = merged
            else:
                used_ids = {r["id"] for r in existing_rois}
                merged = list(existing_rois)
                start_n = len(existing_rois) + 1
                for idx, r in enumerate(new_rois, start=start_n):
                    rid = f"cell_{idx}"
                    while rid in used_ids:
                        idx += 1
                        rid = f"cell_{idx}"
                    used_ids.add(rid)
                    merged.append({**r, "id": rid, "name": f"Cell {idx}"})
                next_rois = merged

        saved_res = set_annotations(rec, owner_id, fid, None, next_rois, None)
        updated_count += 1
        roi_n = len(saved_res.get("rois") or [])
        total_rois += roi_n
        per_file[fid] = roi_n
        if fid == selected_file_id:
            selected_result = saved_res
            selected_meta = meta
        elif selected_meta is None:
            selected_meta = meta

    if updated_count == 0 and errors:
        first_err = next(iter(errors.values()))
        raise ValueError(first_err)

    return {
        "updated": updated_count,
        "total_rois": total_rois,
        "per_file": per_file,
        "errors": errors,
        "selected_result": selected_result,
        "meta": selected_meta,
    }
