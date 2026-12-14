from __future__ import annotations

import json
import os
import shutil
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock
from typing import Any

import numpy as np
import tifffile
from PIL import Image

from nd2utils import lifio, mirax, perf
from nd2utils.config import settings
from nd2utils.jsonutil import jsonable
from nd2utils.models import ExportRequest
from nd2utils.nd2io import axis_size, extract_channels, iter_coords, open_nd2
from nd2utils.render import build_luts, composite_rgb, draw_scale_bar, encode_image, render_standalone_scale_bars
from nd2utils.store import JobCancelled, get_file_detail, get_owned_file, get_owned_job, job_cancelled, source_path, upsert_job

_FORMAT_LABELS = {
    "ome-tiff": "OME-TIFF",
    "tiff": "TIFF",
    "png": "PNG",
    "jpeg": "JPEG",
    "original": "ORIGINAL",
}

_META_KEYS = (
    "id",
    "name",
    "version",
    "dtype",
    "shape",
    "axes",
    "channels",
    "voxel_um",
    "objective",
    "acquired",
    "instrument",
    "software",
    "text_info",
    "events",
)


_ILLEGAL = set('<>:"/\\|?*')


_SOURCE_SUFFIXES = {".nd2", ".tif", ".tiff", ".lif"}


def _safe_stem(name: str) -> str:
    # Images of a LIF project have no extension: "Position 1.5" must not lose ".5".
    stem = Path(name).stem if Path(name).suffix.lower() in _SOURCE_SUFFIXES else name
    out = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in stem)
    return out or "nd2"


def _coord_tag(t: int, z: int, p: int, sizes: dict[str, int]) -> str:
    parts: list[str] = []
    if axis_size(sizes, "T") > 1:
        parts.append(f"T{t + 1:03d}")
    if axis_size(sizes, "Z") > 1:
        parts.append(f"Z{z + 1:03d}")
    if axis_size(sizes, "P") > 1:
        parts.append(f"XY{p + 1:02d}")
    return "_".join(parts)


def _export_filename(stem: str, *, tag: str = "", role: str = "", ext: str) -> str:
    parts = [stem]
    if tag:
        parts.append(tag)
    if role:
        parts.append(role)
    return "_".join(parts) + "." + ext.lstrip(".")


def _archive_name(stems: list[str], fmt: str, created_at: float, job_id: str) -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(created_at))
    label = _FORMAT_LABELS.get(fmt, fmt.upper())
    unique = [s for s in dict.fromkeys(stems) if s]
    if not unique:
        base = "Lucida"
    elif len(unique) == 1:
        base = unique[0]
    elif len(unique) == 2:
        base = f"{unique[0]}_{unique[1]}"
    else:
        base = f"{unique[0]}_and_{len(unique) - 1}_more"
    name = f"{base}_{label}_{stamp}.zip"
    if len(name) > 120:
        name = f"{unique[0]}_and_{len(unique) - 1}_more_{label}_{stamp}.zip"
    # keep names unique if two jobs finish in the same second
    candidate = name
    dest_dir = settings.exports_dir
    if (dest_dir / candidate).exists():
        candidate = f"{Path(name).stem}_{job_id[:6]}.zip"
    return candidate


def _as_yx(plane: np.ndarray) -> np.ndarray:
    arr = np.squeeze(np.asarray(plane))
    if arr.ndim != 2:
        arr = np.reshape(arr, arr.shape[-2:])
    return arr


def _resolution(voxel: list[float] | None) -> tuple[float, float] | None:
    if not voxel or not voxel[0]:
        return None
    y = float(voxel[1]) if len(voxel) > 1 and voxel[1] else float(voxel[0])
    if y <= 0:
        return None
    return (1.0 / float(voxel[0]), 1.0 / y)


def _as_rgb8(rgb: np.ndarray) -> np.ndarray:
    arr = np.asarray(rgb)
    if arr.dtype == np.uint8:
        return np.ascontiguousarray(arr)
    if np.issubdtype(arr.dtype, np.floating):
        finite = arr[np.isfinite(arr)]
        if finite.size and float(finite.min()) >= 0.0 and float(finite.max()) <= 1.0:
            arr = arr * 255.0
    return np.ascontiguousarray(np.clip(arr, 0, 255).astype(np.uint8))


def _write_display_tiff(path: Path, rgb: np.ndarray, voxel: list[float] | None = None) -> None:
    rgb8 = _as_rgb8(rgb)
    kwargs: dict = {
        "photometric": "rgb",
        "compression": "adobe_deflate",
        "metadata": False,
    }
    res = _resolution(voxel)
    if res:
        kwargs["resolution"] = res
    tifffile.imwrite(path, rgb8, **kwargs)


def _ome_channel_color(rgb: list[int]) -> int:
    r, g, b = (int(rgb[0]) & 255, int(rgb[1]) & 255, int(rgb[2]) & 255) if len(rgb) >= 3 else (255, 255, 255)
    value = (r << 24) | (g << 16) | (b << 8) | 255
    if value >= 2**31:
        value -= 2**32
    return value


def _apply_raw_brightness(plane: np.ndarray, brightness: float) -> np.ndarray:
    arr = _as_yx(plane)
    gain = max(0.0, float(brightness if brightness is not None else 1.0))
    if abs(gain - 1.0) <= 1e-6:
        return arr
    scaled = np.asarray(arr, dtype=np.float32) * gain
    if np.issubdtype(arr.dtype, np.integer):
        info = np.iinfo(arr.dtype)
        return np.clip(scaled + 0.5, info.min, info.max).astype(arr.dtype)
    return scaled.astype(arr.dtype)


def _write_ome_tiff(
    path: Path,
    planes: list[np.ndarray],
    names: list[str],
    colors: list[list[int]],
    voxel: list[float],
    bits_significant: int | None = None,
    brightnesses: list[float] | None = None,
) -> None:
    arr = np.stack(
        [
            _apply_raw_brightness(p, brightnesses[i] if brightnesses and i < len(brightnesses) else 1.0)
            for i, p in enumerate(planes)
        ],
        axis=0,
    )
    metadata: dict = {
        "axes": "CYX",
        "Channel": {
            "Name": names,
            "Color": [_ome_channel_color(c) for c in colors],
        },
    }
    if voxel and voxel[0]:
        metadata["PhysicalSizeX"] = float(voxel[0])
        metadata["PhysicalSizeXUnit"] = "µm"
        metadata["PhysicalSizeY"] = float(voxel[1] if len(voxel) > 1 and voxel[1] else voxel[0])
        metadata["PhysicalSizeYUnit"] = "µm"
    if bits_significant:
        metadata["SignificantBits"] = int(bits_significant)
    kwargs: dict = {
        "photometric": "minisblack",
        "metadata": metadata,
        "ome": True,
    }
    res = _resolution(voxel)
    if res:
        kwargs["resolution"] = res
    tifffile.imwrite(path, arr, **kwargs)


def _significant_bits(meta: dict, handle: object) -> int | None:
    value = meta.get("bits_significant")
    if not value:
        nd = getattr(handle, "nd", None)
        attributes = getattr(nd, "attributes", None)
        value = getattr(attributes, "bitsPerComponentSignificant", None)
    try:
        bits = int(value)
    except (TypeError, ValueError):
        return None
    return bits if bits > 0 else None


def _save_display(path: Path, rgb: np.ndarray, fmt: str, jpeg_quality: int, voxel: list[float] | None) -> None:
    rgb8 = _as_rgb8(rgb)
    if fmt == "png":
        Image.fromarray(rgb8, mode="RGB").save(path)
    elif fmt == "jpeg":
        path.write_bytes(encode_image(rgb8, "jpeg", jpeg_quality))
    else:
        _write_display_tiff(path, rgb8, voxel)


def _display_ext(fmt: str) -> str:
    if fmt == "png":
        return "png"
    if fmt == "jpeg":
        return "jpg"
    return "tif"


def _clean_segment(part: str) -> str:
    out = "".join("_" if ch in _ILLEGAL or ord(ch) < 32 else ch for ch in part).strip().rstrip(".")
    return out or "_"


def _archive_folder(folder: str) -> str:
    """Workspace folder -> folder inside the zip (same structure, portable names)."""
    return "/".join(_clean_segment(p) for p in folder.split("/") if p)


_KNOWN_SUFFIXES = (".ome.tiff", ".ome.tif", ".tiff", ".tif", ".nd2", ".lif")


def _split_name(name: str) -> tuple[str, str]:
    lower = name.lower()
    for suffix in _KNOWN_SUFFIXES:
        if lower.endswith(suffix):
            return name[: -len(suffix)], name[-len(suffix) :]
    stem, dot, ext = name.partition(".")
    return stem, f"{dot}{ext}" if dot else ""


def _unique(path: Path, taken: set[Path]) -> Path:
    candidate = path
    n = 2
    while candidate in taken:
        stem, suffix = _split_name(path.name)
        candidate = path.with_name(f"{stem}_{n}{suffix}")
        n += 1
    taken.add(candidate)
    return candidate


def _link_or_copy(src: Path, dest: Path) -> None:
    try:
        os.link(src, dest)
    except OSError:
        shutil.copy2(src, dest)


def resolve_original_file(file_id: str, meta: dict[str, Any]) -> tuple[Path, str, str]:
    """Return (disk_path, original_filename, relative_folder) for the originally uploaded file."""
    src = source_path(file_id)
    orig_backup = src.parent / "source.orig.nd2"
    disk_path = orig_backup if orig_backup.is_file() else src
    if not disk_path.is_file():
        raise FileNotFoundError(f"Source file missing for {file_id}")

    folder = str(meta.get("folder") or "")
    lif_info = meta.get("lif")
    if isinstance(lif_info, dict) and lif_info.get("project"):
        project_name = str(lif_info["project"])
        orig_name = _clean_segment(project_name)
        # Recover the folder where the .lif was uploaded by stripping its project folder & inner path.
        folder_parts = [p for p in folder.split("/") if p]
        lif_path = str(lif_info.get("path") or "")
        inner_parts = [lifio._clean_name(p) or "_" for p in lif_path.split("/") if p][:-1]  # noqa: SLF001
        if inner_parts and len(folder_parts) >= len(inner_parts) and folder_parts[-len(inner_parts) :] == inner_parts:
            folder_parts = folder_parts[: -len(inner_parts)]
        proj_dir = lifio.project_folder_name(project_name)
        if folder_parts and folder_parts[-1] == proj_dir:
            folder_parts = folder_parts[:-1]
        return disk_path, orig_name, "/".join(folder_parts)

    raw_name = str(meta.get("name") or f"{file_id}.nd2")
    return disk_path, _clean_segment(raw_name), folder


def _visible_channels(n: int, luts: list, visible: list[bool] | None) -> list[int]:
    out = []
    for i in range(n):
        if visible is not None and i < len(visible) and not visible[i]:
            continue
        if i < len(luts) and not luts[i].visible:
            continue
        out.append(i)
    return out


def _channel_rgb(plane: np.ndarray, lut, color: list[int]) -> np.ndarray:
    # A channel whose LUT colour is black/near-black would render as an all-black file.
    rgb_color = lut.color or color
    if not rgb_color or max(int(c) for c in rgb_color[:3]) < 32:
        rgb_color = [255, 255, 255]
    return composite_rgb([plane], [lut.model_copy(update={"visible": True})], [rgb_color], [True])


_README = (
    "*.ome.tif  - original pixel values (native bit depth, e.g. 12-bit data in 16-bit files) with OME metadata.\n"
    "             Use these in Fiji/ImageJ, QuPath or napari for quantification. Ordinary photo viewers\n"
    "             show them very dark because 12-bit values only fill a small part of the 16-bit range.\n"
    "*.tif      - files with the same name but without .ome are 8-bit images with the display LUT applied,\n"
    "             for presentations and ordinary viewers. Do not use them for quantification.\n\n"
    "*.ome.tif  - 原始像素值（原始位深，例如 12 位数据存放在 16 位文件中）并带 OME 元数据，\n"
    "             请在 Fiji/ImageJ、QuPath 或 napari 中用于定量分析；普通看图软件会显示得很暗。\n"
    "*.tif      - 同名但不带 .ome 的文件是已应用显示 LUT 的 8 位图，可直接用系统看图或放入 PPT，\n"
    "             请勿用于定量分析。\n"
)


def run_export(job_id: str, req: ExportRequest, owner_id: str) -> None:
    if job_cancelled(job_id):
        return  # deleted while it was queued
    created = time.time()
    rec = {
        "id": job_id,
        "status": "running",
        "progress": 0.02,
        "message": "Preparing export",
        "created_at": created,
        "download_name": None,
        "error": None,
        "format": req.format,
        "file_ids": req.file_ids,
        "label": req.label,
        "_owner": owner_id,
    }
    existing = get_owned_job(job_id, owner_id)
    if existing:
        rec["created_at"] = existing.get("created_at") or created
    upsert_job(rec)
    out_dir = settings.exports_dir / job_id
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    taken: set[Path] = set()
    readme_dirs: set[Path] = set()
    seen_scale_specs: set[tuple[Path, int, int, float, int]] = set()
    stems_used: list[str] = [""] * len(req.file_ids)
    total = max(len(req.file_ids), 1)
    zip_path: Path | None = None
    # OME-TIFF keeps native values. TIFF/PNG/JPEG are 8-bit display images.
    write_raw = req.format == "ome-tiff" and not req.burn_lut
    lock = Lock()
    progress_state = {"done": 0.0, "last_write": time.monotonic()}

    def maybe_upsert_progress(msg: str, progress: float, *, force: bool = False) -> None:
        now = time.monotonic()
        with lock:
            if not force and now - progress_state["last_write"] < 0.35:
                return
            progress_state["last_write"] = now
            rec["message"] = msg
            rec["progress"] = progress
            snapshot = dict(rec)
        upsert_job(snapshot)

    def export_one(fi: int, file_id: str) -> None:
        if job_cancelled(job_id):
            raise JobCancelled(job_id)
        meta = get_file_detail(file_id, owner_id)
        if not meta:
            raise FileNotFoundError(f"Unknown file {file_id}")
        file_label = meta.get("name") or file_id
        maybe_upsert_progress(f"Exporting {file_label}", 0.05 + 0.85 * (fi / total))
        src = source_path(file_id)
        handle = open_nd2(src)
        sizes = handle.sizes
        stem = _safe_stem(file_label)
        stems_used[fi] = stem
        # Exported files sit in the same folder as the ND2 file unless flat_structure is requested.
        folder = (
            out_dir
            if req.flat_structure or not meta.get("folder")
            else out_dir / _archive_folder(meta.get("folder") or "")
        )
        folder.mkdir(parents=True, exist_ok=True)

        def target(name: str) -> Path:
            with lock:
                path = _unique(folder / name, taken)
                written.append(path)
                return path

        channels = [dict(c) for c in (meta.get("channels") or [])]
        if not req.use_file_lut:
            # Apply optional per-file channel edits passed from Studio live session
            file_ch_edits = (req.channel_edits_by_file or {}).get(file_id)
            if file_ch_edits:
                for idx, ed in enumerate(file_ch_edits):
                    target_idx = ed.index if ed.index is not None else idx
                    if 0 <= target_idx < len(channels):
                        ch = channels[target_idx]
                        if ed.brightness is not None:
                            ch["brightness"] = float(ed.brightness)
                        if ed.min_pct is not None:
                            ch["min_pct"] = float(ed.min_pct)
                        if ed.max_pct is not None:
                            ch["max_pct"] = float(ed.max_pct)
                        if ed.gamma is not None:
                            ch["lut_gamma"] = float(ed.gamma)
                        if ed.visible is not None:
                            ch["visible"] = bool(ed.visible)
                        if ed.color and len(ed.color) >= 3:
                            ch["color"] = [int(ed.color[0]) & 255, int(ed.color[1]) & 255, int(ed.color[2]) & 255]

        file_crop = (req.crops_by_file or {}).get(file_id)

        names = [c.get("name") or f"C{i}" for i, c in enumerate(channels)]
        colors = [c.get("color") or [255, 255, 255] for c in channels]
        voxel = meta.get("voxel_um") or [1, 1, 1]
        # No pixel size in the file: a bar would be made up.
        calibrated = meta.get("calibrated") is not False
        bar_ok = bool(req.scale_bar and voxel and voxel[0] and calibrated)
        bar_opts = {
            "magnification": meta.get("magnification"),
            "zoom": meta.get("zoom"),
            "length_um": req.scale_bar_um,
        }
        bits_sig = _significant_bits(meta, handle)
        if bits_sig and not meta.get("bits_significant"):
            meta = {**meta, "bits_significant": bits_sig}
        coords_list = (
            list(iter_coords(sizes))
            if req.scope == "all"
            else [(req.coords.t, req.coords.z, req.coords.p)]
        )
        n_coords = max(len(coords_list), 1)
        composite_role = "composite" if req.channels_mode == "both" else ""
        ext = "tif" if write_raw else _display_ext(req.format)
        display_fmt = "tiff" if write_raw else req.format
        for ci, (t, z, p) in enumerate(coords_list):
            if job_cancelled(job_id):
                raise JobCancelled(job_id)
            planes, _ = extract_channels(handle, t=t, z=z, p=p)
            if file_crop and planes:
                ph, pw = int(planes[0].shape[-2]), int(planes[0].shape[-1])
                cx0 = max(0, min(pw - 2, int(file_crop.x)))
                cy0 = max(0, min(ph - 2, int(file_crop.y)))
                cx1 = max(cx0 + 2, min(pw, cx0 + int(file_crop.w)))
                cy1 = max(cy0 + 2, min(ph, cy0 + int(file_crop.h)))
                planes = [np.ascontiguousarray(pl[..., cy0:cy1, cx0:cx1]) for pl in planes]
                meta = {**meta, "width": cx1 - cx0, "height": cy1 - cy0}
            tag = _coord_tag(t, z, p, sizes)
            luts = build_luts(
                planes,
                channels,
                req.luts,
                req.visible,
                use_file_lut=req.use_file_lut,
                display_color_overrides=req.display_color_overrides,
                bits_significant=bits_sig,
            )
            lut_colors = [
                (luts[i].color if i < len(luts) and luts[i].color else None) or (colors[i] if i < len(colors) else [255, 255, 255])
                for i in range(len(planes))
            ]
            shown = _visible_channels(len(planes), luts, req.visible)
            ch_names = [_safe_stem(names[i] if i < len(names) else f"C{i}") for i in range(len(planes))]
            want_composite = req.channels_mode in ("composite", "both")
            want_split = req.channels_mode in ("split", "both")

            if write_raw:
                ch_gains = [float(getattr(luts[i], "brightness", 1.0)) if i < len(luts) else 1.0 for i in range(len(planes))]
                if want_composite:
                    dest = target(_export_filename(stem, tag=tag, role=composite_role, ext="ome.tif"))
                    _write_ome_tiff(dest, planes, names, lut_colors, voxel, bits_sig, ch_gains)
                if want_split:
                    for i in shown:
                        dest = target(_export_filename(stem, tag=tag, role=ch_names[i], ext="ome.tif"))
                        _write_ome_tiff(
                            dest,
                            [planes[i]],
                            [names[i] if i < len(names) else f"C{i}"],
                            [lut_colors[i]],
                            voxel,
                            bits_sig,
                            [ch_gains[i]],
                        )
                with lock:
                    readme_dirs.add(folder)

            # Viewable 8-bit images. For OME-TIFF they are companions with the same base name,
            # so ordinary viewers never only get the (dark looking) raw 12/16-bit files.
            if want_composite and shown:
                rgb = composite_rgb(planes, luts, lut_colors, req.visible)
                if bar_ok:
                    rgb = draw_scale_bar(rgb, float(voxel[0]), **bar_opts)
                dest = target(_export_filename(stem, tag=tag, role=composite_role, ext=ext))
                _save_display(dest, rgb, display_fmt, req.jpeg_quality, voxel)
            if want_split:
                for i in shown:
                    ch_rgb = _channel_rgb(planes[i], luts[i], lut_colors[i])
                    if bar_ok:
                        ch_rgb = draw_scale_bar(ch_rgb, float(voxel[0]), **bar_opts)
                    dest = target(_export_filename(stem, tag=tag, role=ch_names[i], ext=ext))
                    _save_display(dest, ch_rgb, display_fmt, req.jpeg_quality, voxel)

            # Standalone scale bar images (one set per unique scale bar specification)
            if req.separate_scale_bar and planes and voxel and float(voxel[0] or 0) > 0 and calibrated:
                img_h, img_w = int(planes[0].shape[-2]), int(planes[0].shape[-1])
                um_val, px_val, bar_pngs = render_standalone_scale_bars(img_w, img_h, float(voxel[0]), **bar_opts)
                scale_dir = folder if req.flat_structure else (folder / "scale_bars")
                spec_key = (scale_dir, img_w, img_h, round(um_val, 4), px_val)
                with lock:
                    add_bars = spec_key not in seen_scale_specs
                    if add_bars:
                        seen_scale_specs.add(spec_key)
                if add_bars:
                    scale_dir.mkdir(parents=True, exist_ok=True)
                    um_str = f"{um_val:g}".replace(".", "p")
                    for style_name, png_bytes in bar_pngs.items():
                        bar_name = f"scalebar_{um_str}um_{px_val}px_{img_w}x{img_h}_{style_name}.png"
                        with lock:
                            bar_path = _unique(scale_dir / bar_name, taken)
                            written.append(bar_path)
                        bar_path.write_bytes(png_bytes)
            with lock:
                progress_state["done"] += 1.0 / n_coords
                done_frac = progress_state["done"]
            maybe_upsert_progress(f"Exporting {file_label}", 0.05 + 0.85 * (done_frac / total))
        if req.include_metadata:
            sidecar = target(_export_filename(stem, role="metadata", ext="json"))
            payload = {k: jsonable(meta.get(k)) for k in _META_KEYS}
            payload["folder"] = meta.get("folder") or ""
            sidecar.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    keep_out_dir = False

    if req.format == "original":
        try:
            entries: list[tuple[Path, str, str]] = []
            seen_lif: set[tuple[Any, ...]] = set()
            for fi, file_id in enumerate(req.file_ids):
                if job_cancelled(job_id):
                    raise JobCancelled(job_id)
                meta = get_owned_file(file_id, owner_id)
                if not meta:
                    raise FileNotFoundError(f"Unknown file {file_id}")
                src_path, orig_name, rel_folder = resolve_original_file(file_id, meta)
                maybe_upsert_progress(f"Exporting {orig_name}", 0.05 + 0.7 * (fi / total))
                arch_folder = "" if req.flat_structure or not rel_folder else _archive_folder(rel_folder)
                if isinstance(meta.get("lif"), dict) and meta["lif"].get("project"):
                    st = src_path.stat()
                    dedupe_key: tuple[Any, ...] = (
                        (arch_folder, "inode", st.st_dev, st.st_ino)
                        if st.st_nlink > 1
                        else (arch_folder, "lif", orig_name, st.st_size)
                    )
                    if dedupe_key in seen_lif:
                        continue
                    seen_lif.add(dedupe_key)
                entries.append((src_path, orig_name, arch_folder))
                stems_used[fi] = _safe_stem(orig_name)

            if not entries:
                raise ValueError("Nothing to export.")

            if len(entries) == 1 and entries[0][0].suffix != ".mrxs":
                src_path, orig_name, _ = entries[0]
                dest = out_dir / orig_name
                _link_or_copy(src_path, dest)
                keep_out_dir = True
                rec["status"] = "done"
                rec["progress"] = 1.0
                rec["message"] = "Export complete"
                rec["download_name"] = orig_name
                rec["zip_path"] = str(dest)
                upsert_job(rec)
            else:
                label = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (req.label or "")).strip("_")
                zip_name = _archive_name([label] if label else stems_used, req.format, rec["created_at"], job_id)
                zip_path = settings.exports_dir / zip_name
                rec["message"] = "Packing archive"
                rec["progress"] = 0.8
                upsert_job(rec)
                taken_arc: set[Path] = set()
                n_entries = len(entries)
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
                    for idx, (src_path, orig_name, arch_folder) in enumerate(entries):
                        if job_cancelled(job_id):
                            raise JobCancelled(job_id)
                        rel_path = Path(arch_folder) / orig_name if arch_folder else Path(orig_name)
                        unique_rel = _unique(rel_path, taken_arc)
                        if src_path.suffix == ".mrxs":
                            mirax.write_original(zf, src_path, unique_rel)
                        else:
                            zf.write(src_path, arcname=unique_rel.as_posix(), compress_type=zipfile.ZIP_STORED)
                        maybe_upsert_progress(
                            f"Packing {orig_name}",
                            0.8 + 0.19 * ((idx + 1) / n_entries),
                        )
                rec["status"] = "done"
                rec["progress"] = 1.0
                rec["message"] = "Export complete"
                rec["download_name"] = zip_name
                rec["zip_path"] = str(zip_path)
                upsert_job(rec)
        except JobCancelled:
            keep_out_dir = False
            if zip_path is not None:
                zip_path.unlink(missing_ok=True)
        except Exception as exc:
            keep_out_dir = False
            if zip_path is not None:
                zip_path.unlink(missing_ok=True)
            rec["status"] = "error"
            rec["error"] = str(exc)
            rec["message"] = str(exc)
            upsert_job(rec)
        finally:
            if not keep_out_dir:
                shutil.rmtree(out_dir, ignore_errors=True)
        return

    try:
        if len(req.file_ids) <= 1:
            for fi, file_id in enumerate(req.file_ids):
                export_one(fi, file_id)
        else:
            workers = min(len(req.file_ids), max(2, min(8, (perf._container_cpu_count() or 4) // 2)))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="export-file") as pool:
                futures = [pool.submit(export_one, fi, file_id) for fi, file_id in enumerate(req.file_ids)]
                for fut in as_completed(futures):
                    fut.result()
        for directory in sorted(readme_dirs):
            note = _unique(directory / "README_EXPORT.txt", taken)
            note.write_text(_README, encoding="utf-8")
            written.append(note)
        if not written:
            raise ValueError("Nothing to export: all channels are hidden.")
        label = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (req.label or "")).strip("_")
        zip_name = _archive_name([label] if label else stems_used, req.format, rec["created_at"], job_id)
        zip_path = settings.exports_dir / zip_name
        rec["message"] = "Packing archive"
        rec["progress"] = 0.95
        upsert_job(rec)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in written:
                ctype = zipfile.ZIP_STORED if path.suffix.lower() in {".png", ".jpg", ".jpeg"} else zipfile.ZIP_DEFLATED
                zf.write(path, arcname=path.relative_to(out_dir).as_posix(), compress_type=ctype)
        rec["status"] = "done"
        rec["progress"] = 1.0
        rec["message"] = "Export complete"
        rec["download_name"] = zip_name
        rec["zip_path"] = str(zip_path)
        upsert_job(rec)
    except JobCancelled:
        # Deleted by the user while running: drop whatever was produced.
        if zip_path is not None:
            zip_path.unlink(missing_ok=True)
    except Exception as exc:
        rec["status"] = "error"
        rec["error"] = str(exc)
        rec["message"] = str(exc)
        upsert_job(rec)
    finally:
        # The zip is the deliverable; the loose files would only double disk usage.
        shutil.rmtree(out_dir, ignore_errors=True)


def new_job_id() -> str:
    return uuid.uuid4().hex
