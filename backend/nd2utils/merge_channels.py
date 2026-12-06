"""Merge split single-channel files of the same field of view into composite OME-TIFF files."""

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from nd2utils import export_jobs, field_groups, nd2io, ometiff, prepare, store

log = logging.getLogger("nd2utils.merge_channels")

DEFAULT_ARCHIVE_FOLDER = "_single_channels"
_SKIP_DIRS = frozenset({DEFAULT_ARCHIVE_FOLDER, "_duplicates"})


class MergeError(Exception):
    def __init__(self, code: str, status_code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message


def _in_skip_dir(folder: str, root: str) -> bool:
    if not folder:
        return False
    root_parts = set(root.split("/")) if root else set()
    for part in folder.split("/"):
        if part in _SKIP_DIRS and part not in root_parts:
            return True
    return False


def _unique_filename(owner_id: str, folder: str, desired: str) -> str:
    if not store.find_file(owner_id, folder, desired):
        return desired
    lower = desired.lower()
    ext = ""
    stem = desired
    for suffix in (".ome.tiff", ".ome.tif", ".tiff", ".tif", ".nd2", ".lif"):
        if lower.endswith(suffix):
            ext = desired[-len(suffix) :]
            stem = desired[: -len(suffix)]
            break
    n = 2
    while True:
        candidate = f"{stem} ({n}){ext}"
        if not store.find_file(owner_id, folder, candidate):
            return candidate
        n += 1


def _collect_records(
    owner_id: str,
    *,
    folder: str = "",
    file_ids: list[str] | None = None,
    recursive: bool = True,
) -> list[dict[str, Any]]:
    if file_ids:
        out: list[dict[str, Any]] = []
        for fid in dict.fromkeys(file_ids):
            rec = store.get_owned_file(fid, owner_id)
            if rec:
                out.append(rec)
        return out

    root = store.normalize_folder(folder)
    if root and root not in store.list_folders(owner_id):
        raise MergeError("not_found", 404, "Folder not found.")

    out = []
    for rec in store.list_files(owner_id):
        rec_folder = rec.get("folder") or ""
        if recursive:
            if root and rec_folder != root and not rec_folder.startswith(root + "/"):
                continue
        elif rec_folder != root:
            continue
        if _in_skip_dir(rec_folder, root):
            continue
        out.append(rec)
    return out


def plan_merge(
    owner_id: str,
    *,
    folder: str = "",
    file_ids: list[str] | None = None,
    recursive: bool = True,
) -> dict[str, Any]:
    records = _collect_records(owner_id, folder=folder, file_ids=file_ids, recursive=recursive)
    ready_records = [r for r in records if r.get("status") == "ready"]
    skipped_count = len(records) - len(ready_records)

    groups = field_groups.group_files(ready_records, auto_group=True, max_per_group=8, for_merge=True)
    candidates: list[dict[str, Any]] = []
    for grp in groups.values():
        fids = grp.get("file_ids") or []
        if len(fids) < 2:
            continue
        # Ensure all members have matching dimensions (when known)
        dims = {(grp.get("width"), grp.get("height"))}
        for ch in grp.get("channel_details") or []:
            rec = store.get_owned_file(ch["file_id"], owner_id)
            if rec and rec.get("width") and rec.get("height"):
                dims.add((rec["width"], rec["height"]))
        dims.discard((None, None))
        if len(dims) > 1:
            skipped_count += len(fids)
            continue

        output_name = _unique_filename(owner_id, grp["folder"], f"{grp['name']}.ome.tif")
        candidates.append(
            {
                "id": grp["id"],
                "name": grp["name"],
                "output_name": output_name,
                "folder": grp["folder"],
                "match_reason": grp.get("match_reason", "filename_and_channel"),
                "width": grp.get("width"),
                "height": grp.get("height"),
                "size_bytes": grp.get("size_bytes", 0),
                "file_ids": fids,
                "channels": grp.get("channel_details") or [],
            }
        )

    candidates.sort(key=lambda g: (g["folder"].lower(), g["name"].lower()))
    return {
        "groups": candidates,
        "group_count": len(candidates),
        "source_file_count": sum(len(g["file_ids"]) for g in candidates),
        "skipped_count": skipped_count,
    }


def _read_single_plane(file_id: str) -> tuple[np.ndarray, dict[str, Any]]:
    src = store.source_path(file_id)
    handle = nd2io.open_nd2(src)
    planes, _ = nd2io.extract_channels(handle, t=0, z=0, p=0)
    if not planes:
        raise MergeError("empty", 400, f"No image data in file {file_id}.")
    arr = np.asarray(planes[0])
    if arr.ndim > 2:
        arr = np.squeeze(arr)
        if arr.ndim > 2:
            arr = arr[..., 0]
    return arr, {}


def _merge_one_group(
    owner_id: str,
    group_plan: dict[str, Any],
    source_records: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    channels_plan: list[dict[str, Any]] = list(group_plan["channels"])
    if len(channels_plan) < 2:
        raise MergeError("empty", 400, "At least 2 channels are required to merge.")

    planes: list[np.ndarray] = []
    names: list[str] = []
    colors: list[list[int]] = []
    channel_records: list[dict[str, Any]] = []
    merge_sources: list[dict[str, str]] = []

    for idx, ch_spec in enumerate(channels_plan):
        fid = ch_spec["file_id"]
        src_rec = source_records[fid]
        arr, _ = _read_single_plane(fid)
        if planes and arr.shape != planes[0].shape:
            raise MergeError(
                "shape_mismatch",
                400,
                f"Channel image dimensions do not match ({arr.shape} vs {planes[0].shape}).",
            )
        planes.append(arr)
        ch_name = str(ch_spec.get("name") or f"C{idx + 1}")
        ch_color = [int(c) & 255 for c in (ch_spec.get("color") or [255, 255, 255])[:3]]
        if len(ch_color) < 3:
            ch_color = [255, 255, 255]
        names.append(ch_name)
        colors.append(ch_color)
        src_ch0 = (src_rec.get("channels") or [{}])[0] if src_rec.get("channels") else {}
        merge_sources.append({"id": fid, "name": str(src_rec.get("name") or fid), "channel": ch_name})
        channel_records.append(
            {
                "index": idx,
                "name": ch_name,
                "color": ch_color,
                "emission_nm": ch_spec.get("emission_nm") or src_ch0.get("emission_nm"),
                "excitation_nm": src_ch0.get("excitation_nm"),
                "modality": list(src_ch0.get("modality") or []),
                "lut_min": None,
                "lut_max": None,
                "lut_gamma": 1.0,
                "brightness": 1.0,
                "min_pct": 0.0,
                "max_pct": 100.0,
                "visible": True,
                "suggested_min": 0.0,
                "suggested_max": 255.0,
            }
        )

    common_dtype = np.result_type(*(p.dtype for p in planes))
    cast_planes = [np.asarray(p, dtype=common_dtype) for p in planes]
    data_max = float(np.iinfo(common_dtype).max) if np.issubdtype(common_dtype, np.integer) else 1.0

    primary_rec = source_records[channels_plan[0]["file_id"]]
    primary_detail = store.get_file_detail(primary_rec["id"], owner_id) or primary_rec
    bits_sig = primary_rec.get("bits_significant")
    if bits_sig and np.issubdtype(common_dtype, np.integer) and 0 < int(bits_sig) < np.iinfo(common_dtype).bits:
        data_max = float(2 ** int(bits_sig) - 1)
    for ch_rec in channel_records:
        ch_rec["suggested_max"] = data_max

    voxel = list(primary_rec.get("voxel_um") or [1.0, 1.0, 1.0])
    folder = group_plan["folder"]
    final_name = _unique_filename(owner_id, folder, f"{group_plan['name']}.ome.tif")
    new_id = uuid.uuid4().hex
    dst_file = store.source_path(new_id)
    dst_file.parent.mkdir(parents=True, exist_ok=True)

    try:
        export_jobs._write_ome_tiff(  # noqa: SLF001
            dst_file,
            cast_planes,
            names,
            colors,
            voxel,
            bits_significant=bits_sig,
        )

        h, w = cast_planes[0].shape[-2], cast_planes[0].shape[-1]
        c_count = len(cast_planes)
        sizes = {"T": 1, "Z": 1, "C": c_count, "Y": int(h), "X": int(w)}
        axes = [{"name": k, "size": v} for k, v in sizes.items()]
        shape = [c_count, int(h), int(w)]
        size_bytes = dst_file.stat().st_size

        primary_text = dict(primary_detail.get("text_info") or {})
        text_info: dict[str, str] = {}
        text_info["Merged channels"] = "\n".join(
            f"{m['channel']}: {m['name']}" for m in merge_sources
        )
        for key in ("Acquisition", "ImageDescription", "OME-XML"):
            if primary_text.get(key):
                text_info[key] = primary_text[key]

        now = time.time()
        new_rec: dict[str, Any] = {
            "id": new_id,
            "name": final_name,
            "folder": folder,
            "format": "ome-tiff",
            "size_bytes": size_bytes,
            "status": "ready",
            "error": None,
            "version": None,
            "dtype": str(common_dtype),
            "shape": shape,
            "axes": axes,
            "sizes": sizes,
            "width": int(w),
            "height": int(h),
            "channels": channel_records,
            "voxel_um": voxel,
            "objective": primary_rec.get("objective"),
            "magnification": primary_rec.get("magnification"),
            "magnification_source": primary_rec.get("magnification_source"),
            "zoom": primary_rec.get("zoom"),
            "calibrated": primary_rec.get("calibrated"),
            "na": primary_rec.get("na"),
            "acquired": primary_rec.get("acquired"),
            "instrument": primary_rec.get("instrument"),
            "software": primary_rec.get("software"),
            "bits_significant": bits_sig,
            "is_rgb": False,
            "created_at": now,
            "cropped": False,
            "edited": False,
            "merged": True,
            "merge_sources": merge_sources,
            "composite_group_id": primary_rec.get("composite_group_id"),
            "meta_rev": prepare.META_REV,
            "text_info": text_info,
            "experiment": [],
            "events": [],
            "metadata": primary_detail.get("metadata") or {},
            "app_info": {},
            "groups": {
                "file": {
                    "name": final_name,
                    "size_bytes": size_bytes,
                    "format": "ome-tiff",
                    "dtype": str(common_dtype),
                    "axes": "CYX",
                    "shape": shape,
                    "merged_from": merge_sources,
                }
            },
            "prepare": "pending",
            store.OWNER_FIELD: owner_id,
        }

        prepare.get(new_id, new_rec, dst_file, "display", prepare.DEFAULT, wait=True)
        new_rec["prepare"] = "ready"
        new_rec["prepared_at"] = round(time.time(), 3)
        store.upsert_file(new_rec)
        return new_rec
    except Exception:
        store.remove_file_data(new_id)
        raise


def apply_merge(
    owner_id: str,
    *,
    folder: str = "",
    file_ids: list[str] | None = None,
    recursive: bool = True,
    group_ids: list[str] | None = None,
    source_action: str = "archive",
    archive_folder: str = DEFAULT_ARCHIVE_FOLDER,
) -> dict[str, Any]:
    if source_action not in {"archive", "keep", "delete"}:
        raise MergeError("bad_request", 400, "source_action must be 'archive', 'keep', or 'delete'.")

    plan = plan_merge(owner_id, folder=folder, file_ids=file_ids, recursive=recursive)
    selected_groups = plan["groups"]
    if group_ids is not None:
        wanted = set(group_ids)
        selected_groups = [g for g in selected_groups if g["id"] in wanted]

    if not selected_groups:
        return {
            **plan,
            "created": [],
            "created_count": 0,
            "source_count": 0,
            "source_action": source_action,
            "undo": None,
        }

    source_records: dict[str, dict[str, Any]] = {}
    for grp in selected_groups:
        for fid in grp["file_ids"]:
            rec = store.get_owned_file(fid, owner_id)
            if not rec:
                raise MergeError("not_found", 404, f"Source file {fid} not found.")
            source_records[fid] = rec

    created_records: list[dict[str, Any]] = []
    source_ids_by_folder: dict[str, list[str]] = {}

    for grp in selected_groups:
        new_rec = _merge_one_group(owner_id, grp, source_records)
        created_records.append(new_rec)
        source_ids_by_folder.setdefault(grp["folder"], []).extend(grp["file_ids"])

    combined_undo: dict[str, Any] | None = None
    all_source_ids = [fid for fids in source_ids_by_folder.values() for fid in fids]
    if source_action == "archive" and all_source_ids:
        try:
            sub = store.normalize_folder(archive_folder or DEFAULT_ARCHIVE_FOLDER) or DEFAULT_ARCHIVE_FOLDER
        except store.PathError as exc:
            raise MergeError("bad_path", 400, str(exc)) from exc
        combined_undo = {"files": [], "folders_added": [], "folders_removed": []}
        for src_folder, fids in source_ids_by_folder.items():
            target = "/".join(p for p in (src_folder, sub) if p)
            move_res = store.move_items(owner_id, file_ids=fids, folders=[], target_folder=target, conflict="rename")
            u = move_res.get("undo") or {}
            combined_undo["files"].extend(u.get("files") or [])
            for fa in u.get("folders_added") or []:
                if fa not in combined_undo["folders_added"]:
                    combined_undo["folders_added"].append(fa)
            for fr in u.get("folders_removed") or []:
                if fr not in combined_undo["folders_removed"]:
                    combined_undo["folders_removed"].append(fr)
    elif source_action == "delete" and all_source_ids:
        store.delete_files_batch(all_source_ids, owner_id)

    public_created = [{k: v for k, v in rec.items() if not k.startswith("_")} for rec in created_records]
    return {
        **plan,
        "created": public_created,
        "created_count": len(public_created),
        "source_count": len(all_source_ids),
        "source_action": source_action,
        "undo": combined_undo,
    }
