"""Shared field-of-view grouping combining acquisition metadata and filenames.

Used by both DupeLens deduplication (so split channels of one field count as one
field_group) and the workspace "Merge channels" feature (combining split single-channel
files into a single multi-channel OME-TIFF composite).
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path
from typing import Any

_IMAGE_EXTS = (".ome.tiff", ".ome.tif", ".tiff", ".tif", ".nd2", ".png", ".jpeg", ".jpg", ".lif")

_GENERIC_CHANNEL_NAMES = frozenset(
    {"", "channel 1", "channel1", "c0", "c1", "ch0", "ch1", "ch00", "ch01", "gray", "grey", "unknown"}
)

_FILENAME_CHANNEL_MAP: dict[str, str] = {
    "hoechst": "Hoechst",
    "h33342": "Hoechst",
    "h33258": "Hoechst",
    "dapi": "DAPI",
    "bfp": "DAPI",
    "405": "DAPI",
    "fitc": "FITC",
    "gfp": "GFP",
    "egfp": "GFP",
    "af488": "GFP",
    "alexa488": "GFP",
    "a488": "GFP",
    "488": "GFP",
    "cy2": "GFP",
    "green": "GFP",
    "yfp": "GFP",
    "venus": "GFP",
    "edu": "EdU",
    "tritc": "TRITC",
    "cy3": "Cy3",
    "rfp": "RFP",
    "mcherry": "RFP",
    "af555": "RFP",
    "af568": "RFP",
    "af594": "RFP",
    "alexa555": "RFP",
    "alexa568": "RFP",
    "alexa594": "RFP",
    "txred": "RFP",
    "texasred": "RFP",
    "dsred": "RFP",
    "tdtomato": "RFP",
    "red": "RFP",
    "pi": "RFP",
    "555": "RFP",
    "561": "RFP",
    "594": "RFP",
    "cy5": "Cy5",
    "af647": "Cy5",
    "alexa647": "Cy5",
    "af680": "Cy5",
    "farred": "Cy5",
    "cy7": "Cy5",
    "640": "Cy5",
    "647": "Cy5",
    "merge": "Merge",
    "merged": "Merge",
    "overlay": "Merge",
    "composite": "Merge",
    "rgb": "Merge",
    "bf": "BF",
    "brightfield": "BF",
    "tl": "BF",
    "phase": "BF",
    "dic": "BF",
    "trans": "BF",
    "td": "BF",
    "ph": "BF",
}

_CN_CHANNEL_MAP: dict[str, str] = {
    "蓝": "DAPI",
    "绿": "GFP",
    "红": "RFP",
    "远红": "Cy5",
    "明场": "BF",
    "合并": "Merge",
}

_CANONICAL_COLORS: dict[str, list[int]] = {
    "DAPI": [40, 110, 255],
    "Hoechst": [40, 110, 255],
    "GFP": [0, 255, 0],
    "FITC": [0, 255, 0],
    "EdU": [0, 255, 0],
    "RFP": [255, 0, 0],
    "TRITC": [255, 0, 0],
    "Cy3": [255, 0, 0],
    "Cy5": [255, 0, 255],
    "BF": [255, 255, 255],
    "Merge": [255, 255, 255],
}

_GENERIC_CHANNEL_TOKEN = re.compile(r"^(?:ch|c|w)\d{1,2}$", re.I)

CHANNEL_ORDER = {
    "DAPI": 0,
    "Hoechst": 1,
    "GFP": 2,
    "FITC": 3,
    "EdU": 4,
    "RFP": 5,
    "TRITC": 6,
    "Cy3": 7,
    "Cy5": 8,
    "BF": 9,
    "Merge": 10,
}


def strip_image_ext(name: str) -> str:
    lower = name.lower()
    for ext in _IMAGE_EXTS:
        if lower.endswith(ext):
            return name[: len(name) - len(ext)]
    return Path(name).stem


def _canonical_from_text(text: str) -> str | None:
    stripped = str(text or "").strip()
    if stripped in _CN_CHANNEL_MAP:
        return _CN_CHANNEL_MAP[stripped]
    norm = re.sub(r"[^a-z0-9]", "", stripped.lower())
    if not norm:
        return None
    if norm in _FILENAME_CHANNEL_MAP:
        return _FILENAME_CHANNEL_MAP[norm]
    return None


def _is_nonwhite_color(color: Any) -> bool:
    if not isinstance(color, (list, tuple)) or len(color) < 3:
        return False
    r, g, b = int(color[0]), int(color[1]), int(color[2])
    return max(r, g, b) > 0 and not (min(r, g, b) > 200)


def _channel_from_color(color: list[int]) -> str | None:
    r, g, b = color[:3]
    if b > r and b > g:
        return "DAPI"
    if g > r and g > b:
        return "GFP"
    if r >= g and b > 120:
        return "Cy5"
    if r > g:
        return "RFP"
    return None


def _channel_from_emission(em: Any) -> str | None:
    try:
        val = float(em) if em is not None else None
    except (TypeError, ValueError):
        return None
    if val is None or val <= 0:
        return None
    if 410 <= val <= 485:
        return "DAPI"
    if 495 <= val <= 545:
        return "GFP"
    if 555 <= val <= 625:
        return "RFP"
    if 645 <= val <= 720:
        return "Cy5"
    return None


def is_rgb_like(rec: dict[str, Any]) -> bool:
    """Return True if the record represents a baked RGB/RGBA image rather than separate raw channels."""
    if bool(rec.get("is_rgb")):
        return True
    channels = [c for c in (rec.get("channels") or []) if isinstance(c, dict)]
    names = [str(c.get("name") or "").strip().lower() for c in channels]
    return names in (["red", "green", "blue"], ["red", "green", "blue", "alpha"])


def _prepare_bare_member_info(info: dict[str, Any]) -> dict[str, Any]:
    """Normalize a bare-stem sibling (no channel suffix) to Merge when channel is unknown/merged."""
    if info["key"] == "UNKNOWN" or info["is_merge"]:
        return {
            **info,
            "key": "Merge",
            "name": "Merge",
            "color": [255, 255, 255],
            "is_merge": True,
        }
    return info


def infer_channel_info(rec: dict[str, Any]) -> dict[str, Any]:
    """Resolve channel key, display name, color, and emission wavelength from metadata + filename."""
    if is_rgb_like(rec):
        return {
            "key": "Merge",
            "name": "Merge",
            "color": [255, 255, 255],
            "emission_nm": None,
            "from_metadata": True,
            "is_merge": True,
        }
    channels = [c for c in (rec.get("channels") or []) if isinstance(c, dict)]
    ch0 = channels[0] if channels else {}
    raw_meta_name = str(ch0.get("name") or "").strip()
    meta_lower = raw_meta_name.lower()
    has_meta_name = bool(raw_meta_name and meta_lower not in _GENERIC_CHANNEL_NAMES)
    em = ch0.get("emission_nm")
    raw_color = [int(c) for c in (ch0.get("color") or [])[:3]] if isinstance(ch0.get("color"), (list, tuple)) else []
    has_meta_color = len(raw_color) == 3 and _is_nonwhite_color(raw_color)

    from_meta = False
    key: str | None = None
    display_name = ""

    if has_meta_name:
        from_meta = True
        display_name = raw_meta_name
        key = _canonical_from_text(raw_meta_name) or re.sub(r"[^a-z0-9]+", "_", raw_meta_name.lower()).strip("_") or raw_meta_name.lower()

    if key is None:
        em_ch = _channel_from_emission(em)
        if em_ch:
            from_meta = True
            key = em_ch
            display_name = em_ch

    # Check filename tokens
    stem = strip_image_ext(str(rec.get("name") or ""))
    parts = re.split(r"([_\-\s.]+)", stem)
    fn_token: str | None = None
    for part in reversed([p for p in parts[::2] if p]):
        canon = _canonical_from_text(part)
        if canon:
            fn_token = canon
            break
        if _GENERIC_CHANNEL_TOKEN.match(part):
            fn_token = part.upper()
            break

    if key is None and fn_token:
        key = fn_token
        display_name = fn_token

    if key is None and has_meta_color:
        from_meta = True
        col_ch = _channel_from_color(raw_color)
        if col_ch:
            key = col_ch
            display_name = col_ch

    if key is None:
        key = "UNKNOWN"
        display_name = raw_meta_name or "Channel 1"

    color = raw_color if has_meta_color else list(_CANONICAL_COLORS.get(key, raw_color if len(raw_color) == 3 else [255, 255, 255]))
    is_merge = key == "Merge" or (fn_token == "Merge")

    return {
        "key": key,
        "name": display_name,
        "color": color,
        "emission_nm": float(em) if em else None,
        "from_metadata": from_meta,
        "is_merge": is_merge,
    }


def extract_field_stem(
    rec: dict[str, Any],
    ch_info: dict[str, Any] | None = None,
) -> tuple[str | None, str | None, str]:
    """Return (field_key_lower, field_display, channel_label) by stripping channel token from filename.

    Strips either a known fluorophore/channel token OR the file's own metadata channel name.
    Multi-channel files return (None, None, "").
    """
    channels = [c for c in (rec.get("channels") or []) if isinstance(c, dict)]
    if len(channels) >= 2 and not is_rgb_like(rec):
        return None, None, ""

    info = ch_info or infer_channel_info(rec)
    name = str(rec.get("name") or "")
    stem = strip_image_ext(name)
    if not stem:
        return None, None, ""

    meta_norm = ""
    if info["from_metadata"] and info["name"]:
        meta_norm = re.sub(r"[^a-z0-9]", "", str(info["name"]).lower())

    parts = re.split(r"([_\-\s.]+)", stem)
    token_indices = [i for i in range(0, len(parts), 2) if parts[i]]
    drop_idx: int | None = None
    ch_label = info["name"]

    for i in reversed(token_indices):
        tok = parts[i]
        norm = re.sub(r"[^a-z0-9]", "", tok.lower())
        canon = _canonical_from_text(tok)
        if canon is not None:
            drop_idx = i
            ch_label = canon
            break
        if meta_norm and norm == meta_norm:
            drop_idx = i
            ch_label = info["name"]
            break
        if _GENERIC_CHANNEL_TOKEN.match(tok):
            drop_idx = i
            ch_label = info["name"] if info["from_metadata"] else tok.upper()
            break

    if drop_idx is None:
        return None, None, ""

    kept = list(parts)
    if drop_idx > 0:
        del kept[drop_idx - 1 : drop_idx + 1]
    elif len(kept) > 1:
        del kept[0:2]
    else:
        del kept[0]

    display = "".join(kept).strip("_- .")
    if not display:
        return None, None, ""
    return display.lower(), display, ch_label


def _stem_prefix(name: str) -> tuple[str | None, str | None]:
    """Prefix before the last separator (_ - space .), for Tier 3 prefix+metadata grouping."""
    stem = strip_image_ext(name)
    parts = re.split(r"([_\-\s.]+)", stem)
    token_indices = [i for i in range(0, len(parts), 2) if parts[i]]
    if len(token_indices) < 2:
        return None, None
    last_idx = token_indices[-1]
    prefix = "".join(parts[: last_idx - 1]).strip("_- .")
    if not prefix:
        return None, None
    return prefix.lower(), prefix


def _parse_iso_ts(value: Any) -> float | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _timestamps_compatible(members: list[tuple[dict[str, Any], dict[str, Any], str | None]]) -> bool:
    stamps = [_parse_iso_ts(m[0].get("acquired")) for m in members]
    valid = [s for s in stamps if s is not None]
    if len(valid) < 2:
        return True
    return (max(valid) - min(valid)) <= 120.0


def _common_group_name(members: list[tuple[dict[str, Any], dict[str, Any], str | None]], fallback_prefix: str | None = None) -> str:
    for _, _, stripped in members:
        if stripped:
            return stripped
    if fallback_prefix:
        return fallback_prefix
    stems = [strip_image_ext(str(m[0].get("name") or m[0]["id"])) for m in members]
    if len(stems) >= 2:
        prefix = stems[0]
        for s in stems[1:]:
            limit = min(len(prefix), len(s))
            i = 0
            while i < limit and prefix[i] == s[i]:
                i += 1
            prefix = prefix[:i]
        cleaned = prefix.strip("_- .")
        if len(cleaned) >= 2:
            return cleaned
    return stems[0]


def _allocate_subgroups(
    items: list[tuple[dict[str, Any], dict[str, Any], str | None]],
    max_per_group: int,
    *,
    check_timestamps: bool = False,
) -> list[list[tuple[dict[str, Any], dict[str, Any], str | None]]]:
    ordered = sorted(
        items,
        key=lambda it: (
            CHANNEL_ORDER.get(it[1]["key"], 50),
            str(it[0].get("name") or "").lower(),
            it[0]["id"],
        ),
    )
    subgroups: list[tuple[list[tuple[dict[str, Any], dict[str, Any], str | None]], set[str]]] = []
    limit = max(1, int(max_per_group or 8))
    for rec, info, stripped in ordered:
        ch_key = info["key"]
        placed = False
        for sg_items, sg_used in subgroups:
            if ch_key in sg_used or len(sg_items) >= limit:
                continue
            if check_timestamps and not _timestamps_compatible([*sg_items, (rec, info, stripped)]):
                continue
            sg_items.append((rec, info, stripped))
            sg_used.add(ch_key)
            placed = True
            break
        if not placed:
            subgroups.append(([(rec, info, stripped)], {ch_key}))
    return [sg_items for sg_items, _ in subgroups]


def group_files(
    file_records: list[dict[str, Any]],
    *,
    auto_group: bool = True,
    max_per_group: int = 8,
    for_merge: bool = False,
) -> dict[str, dict[str, Any]]:
    """Group split single-channel files of the same field of view using metadata + filenames.

    Tiers (when ``auto_group=True``):
      1. ``metadata_group_id``: shared ``composite_group_id`` (e.g. EVOS CompositeGroupId)
      2. ``filename_and_channel``: shared stripped filename stem + distinct channels
      3. ``prefix_and_metadata``: shared stem prefix + distinct metadata channels & close acquisition time
    """
    raw_groups: list[tuple[str, str, list[tuple[dict[str, Any], dict[str, Any], str | None]]]] = []
    remaining: list[tuple[dict[str, Any], dict[str, Any], str | None, str | None]] = []

    for rec in file_records:
        channels = [c for c in (rec.get("channels") or []) if isinstance(c, dict)]
        is_multi = len(channels) >= 2 and not is_rgb_like(rec)
        if not auto_group or is_multi:
            info = infer_channel_info(rec)
            raw_groups.append(
                (
                    str(rec.get("name") or rec["id"]),
                    "composite" if is_multi else "single",
                    [(rec, info, None)],
                )
            )
            continue

        info = infer_channel_info(rec)
        if for_merge and (is_rgb_like(rec) or info["is_merge"]):
            raw_groups.append((str(rec.get("name") or rec["id"]), "single", [(rec, info, None)]))
            continue

        field_key, field_display, stripped_ch = extract_field_stem(rec, info)
        if stripped_ch and not info["from_metadata"]:
            info = {**info, "name": stripped_ch}
        remaining.append((rec, info, field_key, field_display))

    # Tier 1: metadata composite_group_id
    tier1_buckets: dict[tuple[Any, ...], list[tuple[dict[str, Any], dict[str, Any], str | None]]] = {}
    after_tier1: list[tuple[dict[str, Any], dict[str, Any], str | None, str | None]] = []
    for rec, info, field_key, field_display in remaining:
        cgid = str(rec.get("composite_group_id") or "").strip()
        if cgid:
            bkey = (rec.get("folder") or "", cgid, rec.get("width"), rec.get("height"))
            tier1_buckets.setdefault(bkey, []).append((rec, info, field_display))
        else:
            after_tier1.append((rec, info, field_key, field_display))

    for items in tier1_buckets.values():
        for sg in _allocate_subgroups(items, max_per_group):
            if len(sg) == 1:
                rec, info, fd = sg[0]
                after_tier1.append((rec, info, fd.lower() if fd else None, fd))
            else:
                raw_groups.append((_common_group_name(sg), "metadata_group_id", sg))

    # Tier 2: filename stem + channel token
    tier2_buckets: dict[tuple[Any, ...], tuple[str, list[tuple[dict[str, Any], dict[str, Any], str | None]]]] = {}
    after_tier2: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for rec, info, field_key, field_display in after_tier1:
        if field_key is not None and field_display is not None:
            bkey = (rec.get("folder") or "", field_key, rec.get("width"), rec.get("height"))
            if bkey not in tier2_buckets:
                tier2_buckets[bkey] = (field_display, [])
            tier2_buckets[bkey][1].append((rec, info, field_display))
        else:
            after_tier2.append((rec, info))

    # Attach bare-stem files (e.g. A_0001.tiff alongside A_0001_DAPI.tiff / A_0001_RFP.tiff) to Tier 2 buckets.
    if not for_merge:
        still_after_tier2: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for rec, info in after_tier2:
            bare_key = strip_image_ext(str(rec.get("name") or "")).strip("_- .").lower()
            bkey = (rec.get("folder") or "", bare_key, rec.get("width"), rec.get("height"))
            if bare_key and bkey in tier2_buckets:
                field_display, items = tier2_buckets[bkey]
                cand_info = _prepare_bare_member_info(info)
                items.append((rec, cand_info, field_display))
            else:
                still_after_tier2.append((rec, info))
        after_tier2 = still_after_tier2

    for field_display, items in tier2_buckets.values():
        for sg in _allocate_subgroups(items, max_per_group):
            if len(sg) == 1:
                after_tier2.append((sg[0][0], sg[0][1]))
            else:
                raw_groups.append((field_display, "filename_and_channel", sg))

    # Tier 3: stem prefix + distinct metadata channels (+ acquisition timestamp proximity)
    tier3_buckets: dict[tuple[Any, ...], tuple[str, list[tuple[dict[str, Any], dict[str, Any], str | None]]]] = {}
    for rec, info in after_tier2:
        has_meta = info["from_metadata"] and info["key"] != "UNKNOWN"
        pkey, pdisp = _stem_prefix(str(rec.get("name") or "")) if has_meta else (None, None)
        if pkey and pdisp:
            bkey = (rec.get("folder") or "", pkey, rec.get("width"), rec.get("height"))
            if bkey not in tier3_buckets:
                tier3_buckets[bkey] = (pdisp, [])
            tier3_buckets[bkey][1].append((rec, info, None))
        else:
            raw_groups.append((str(rec.get("name") or rec["id"]), "single", [(rec, info, None)]))

    for pdisp, items in tier3_buckets.values():
        for sg in _allocate_subgroups(items, max_per_group, check_timestamps=True):
            if len(sg) == 1:
                rec, info, _ = sg[0]
                raw_groups.append((str(rec.get("name") or rec["id"]), "single", [(rec, info, None)]))
            else:
                raw_groups.append((_common_group_name(sg, pdisp), "prefix_and_metadata", sg))

    # Attach remaining bare-stem files (e.g. A_0001.tiff) to Tier 1 / Tier 3 multi-file groups.
    if auto_group and not for_merge:
        limit = max(1, int(max_per_group or 8))
        group_index: dict[tuple[Any, ...], list[int]] = {}
        for idx, (display_name, reason, members) in enumerate(raw_groups):
            if reason != "composite" and len(members) >= 2:
                m0 = members[0][0]
                gkey = (m0.get("folder") or "", display_name.strip("_- .").lower(), m0.get("width"), m0.get("height"))
                group_index.setdefault(gkey, []).append(idx)

        absorbed: set[int] = set()
        for idx, (_display_name, reason, members) in enumerate(raw_groups):
            if reason != "single" or len(members) != 1:
                continue
            rec, info, _ = members[0]
            bare_key = strip_image_ext(str(rec.get("name") or "")).strip("_- .").lower()
            gkey = (rec.get("folder") or "", bare_key, rec.get("width"), rec.get("height"))
            if not bare_key or gkey not in group_index:
                continue
            cand_info = _prepare_bare_member_info(info)
            for target_idx in group_index[gkey]:
                target_display, _target_reason, target_members = raw_groups[target_idx]
                if len(target_members) >= limit:
                    continue
                used_keys = {m[1]["key"] for m in target_members}
                if cand_info["key"] in used_keys:
                    continue
                target_members.append((rec, cand_info, target_display))
                target_members.sort(
                    key=lambda it: (
                        CHANNEL_ORDER.get(it[1]["key"], 50),
                        str(it[0].get("name") or "").lower(),
                        it[0]["id"],
                    )
                )
                absorbed.add(idx)
                break
        if absorbed:
            raw_groups = [entry for i, entry in enumerate(raw_groups) if i not in absorbed]

    field_groups: dict[str, dict[str, Any]] = {}
    for display_name, reason, members in raw_groups:
        fids = [m[0]["id"] for m in members]
        if len(members) == 1:
            rec, info, _ = members[0]
            gid = rec["id"]
            name = str(rec.get("name") or gid)
            channels = [str(c.get("name") or f"C{i}") for i, c in enumerate(rec.get("channels") or []) if isinstance(c, dict)]
            if not channels and info["name"]:
                channels = [info["name"]]
        else:
            digest = hashlib.sha256("|".join(sorted(fids)).encode("utf-8")).hexdigest()[:16]
            gid = f"grp_{digest}"
            name = display_name
            channels = [m[1]["name"] or f"C{i}" for i, m in enumerate(members)]

        channel_details = [
            {
                "file_id": m[0]["id"],
                "file_name": str(m[0].get("name") or m[0]["id"]),
                "key": m[1]["key"],
                "name": m[1]["name"],
                "color": m[1]["color"],
                "emission_nm": m[1]["emission_nm"],
            }
            for m in members
        ]
        field_groups[gid] = {
            "id": gid,
            "name": name,
            "folder": members[0][0].get("folder") or "",
            "match_reason": reason,
            "file_ids": fids,
            "file_channels": {m[0]["id"]: m[1]["name"] for m in members if m[1]["name"]},
            "channel_details": channel_details,
            "channels": channels,
            "primary_file_id": fids[0],
            "size_bytes": sum(int(m[0].get("size_bytes") or 0) for m in members),
            "width": members[0][0].get("width"),
            "height": members[0][0].get("height"),
            "cropped": all(bool(m[0].get("cropped")) for m in members),
            "created_at": min((float(m[0].get("created_at") or 0.0) for m in members), default=0.0),
            "acquired": next((m[0].get("acquired") for m in members if m[0].get("acquired")), None),
            "composite_group_id": next((m[0].get("composite_group_id") for m in members if m[0].get("composite_group_id")), None),
        }

    return field_groups
