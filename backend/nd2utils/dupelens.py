"""DupeLens API integration for workspace image deduplication.

Connects to an external DupeLens service configured via environment variables
(``ND2UTILS_DUPELENS_URL``, ``ND2UTILS_DUPELENS_CODE``, ``ND2UTILS_DUPELENS_ENGINE``).
Dedupe jobs are persisted in ``data/dedupe.json`` with artifacts, reports, and
raw results cached under ``data/dedupe/<job_id>/``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
import shutil
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Lock, RLock
from typing import Any, Callable

import httpx
import numpy as np
from PIL import Image

from nd2utils import field_groups, jsoncache, prepare, store
from nd2utils.config import ensure_dirs, settings

log = logging.getLogger("nd2utils.dupelens")

MAX_IMAGE_EDGE = 4096
DEFAULT_TARGET_FOLDER = "_duplicates"
TERMINAL_REMOTE_STATUSES = frozenset(
    {"completed", "completed_with_warnings", "failed", "terminated", "cancelled", "expired"}
)
ACTIVE_LOCAL_STATUSES = frozenset({"queued", "preparing", "uploading", "running"})
VALID_DECISIONS = frozenset({"confirmed", "excluded", "uncertain"})

_DEDUPE_LOCK = RLock()
_EXECUTOR: ThreadPoolExecutor | None = None
_POOL_LOCK = Lock()
_CANCELLED: set[str] = set()

# Test hook: callable(base_url=..., headers=..., timeout=...) -> httpx.Client
_CLIENT_FACTORY: Callable[..., httpx.Client] | None = None


class DupeLensError(Exception):
    def __init__(self, code: str, status_code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _POOL_LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="dupelens")
        return _EXECUTOR


def shutdown() -> None:
    global _EXECUTOR
    with _POOL_LOCK:
        pool, _EXECUTOR = _EXECUTOR, None
    if pool:
        pool.shutdown(wait=False, cancel_futures=True)


def is_configured() -> bool:
    return bool(settings.dupelens_url.strip() and settings.dupelens_code.strip())


def _mask_code(code: str) -> str:
    clean = code.strip()
    if not clean:
        return ""
    if len(clean) >= 8:
        return f"••••{clean[-4:]}"
    return "••••"


def config_summary(is_admin: bool = False) -> dict[str, Any]:
    url = settings.dupelens_url.strip()
    code = settings.dupelens_code.strip()
    out: dict[str, Any] = {
        "configured": bool(url and code),
        "url_configured": bool(url),
        "code_configured": bool(code),
        "default_engine": settings.dupelens_engine.strip() or "dupelens-scientific",
        "timeout_seconds": int(settings.dupelens_timeout_seconds),
    }
    if is_admin:
        out["url"] = url
        out["code_hint"] = _mask_code(code)
    return out


def _auth_headers() -> dict[str, str]:
    code = settings.dupelens_code.strip()
    return {
        "Authorization": f"Bearer {code}",
        "X-Auth-Code": code,
    }


def _http_client(timeout: float = 30.0) -> httpx.Client:
    base_url = settings.dupelens_url.strip().rstrip("/")
    headers = _auth_headers()
    if _CLIENT_FACTORY is not None:
        return _CLIENT_FACTORY(base_url=base_url, headers=headers, timeout=timeout)
    return httpx.Client(base_url=base_url, headers=headers, timeout=timeout)


def _extract_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict) and "detail" in payload:
            detail = payload["detail"]
            if isinstance(detail, str):
                return detail
            if isinstance(detail, dict):
                return str(detail.get("message") or json.dumps(detail, ensure_ascii=False))
            return json.dumps(detail, ensure_ascii=False)
    except Exception:
        pass
    text = response.text.strip()
    return text[:400] if text else f"HTTP {response.status_code}"


def _map_http_error(response: httpx.Response) -> DupeLensError:
    status = response.status_code
    detail = _extract_error_detail(response)
    if status == 401:
        return DupeLensError("dupelens_auth", 401, detail)
    if status == 403:
        lower = detail.lower()
        code = "dupelens_quota" if ("quota" in lower or "额度" in detail) else "dupelens_forbidden"
        return DupeLensError(code, 403, detail)
    if status == 413:
        return DupeLensError("dupelens_too_many", 413, detail)
    if status == 422:
        return DupeLensError("dupelens_error", 422, detail)
    return DupeLensError("dupelens_error", status, detail)


def _parse_engines_payload(payload: Any) -> list[dict[str, Any]]:
    raw_list = payload.get("engines", []) if isinstance(payload, dict) else payload
    if not isinstance(raw_list, list):
        return []
    engines: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        engines.append(
            {
                "id": str(item["id"]),
                "name": str(item.get("name") or item["id"]),
                "version": str(item.get("version") or ""),
                "quota_units": item.get("quota_units"),
                "available": item.get("available", True) is not False,
                "description": item.get("description") or "",
                "capabilities": item.get("capabilities") or {},
            }
        )
    return engines


def test_connection() -> dict[str, Any]:
    if not is_configured():
        return {
            "ok": False,
            "configured": False,
            "error_code": "dupelens_unconfigured",
            "error": "DupeLens URL or auth code is not configured.",
        }
    t0 = time.monotonic()
    try:
        with _http_client(timeout=15.0) as client:
            verify_res = client.get("/v1/auth/verify", headers={"Accept": "application/json"})
            if verify_res.status_code >= 400:
                err = _map_http_error(verify_res)
                return {
                    "ok": False,
                    "configured": True,
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                    "status_code": err.status_code,
                    "error_code": err.code,
                    "error": err.message,
                }
            verify_data = verify_res.json()

            engines_res = client.get("/v1/engines", headers={"Accept": "application/json"})
            if engines_res.status_code >= 400:
                err = _map_http_error(engines_res)
                return {
                    "ok": False,
                    "configured": True,
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                    "status_code": err.status_code,
                    "error_code": err.code,
                    "error": err.message,
                }
            engines = _parse_engines_payload(engines_res.json())
    except httpx.RequestError as exc:
        return {
            "ok": False,
            "configured": True,
            "latency_ms": round((time.monotonic() - t0) * 1000),
            "error_code": "dupelens_unreachable",
            "error": str(exc) or "Cannot reach DupeLens service.",
        }
    except Exception as exc:
        return {
            "ok": False,
            "configured": True,
            "latency_ms": round((time.monotonic() - t0) * 1000),
            "error_code": "dupelens_error",
            "error": str(exc) or "Unexpected DupeLens response.",
        }

    default_engine = settings.dupelens_engine.strip() or "dupelens-scientific"
    matched = next((e for e in engines if e["id"] == default_engine), None)
    return {
        "ok": True,
        "configured": True,
        "latency_ms": round((time.monotonic() - t0) * 1000),
        "authenticated": bool(verify_data.get("authenticated", True)),
        "is_admin": bool(verify_data.get("is_admin", False)),
        "label": verify_data.get("label") or "",
        "max_groups": int(verify_data.get("max_groups") or verify_data.get("max_images") or 100),
        "max_images_per_group": int(verify_data.get("max_images_per_group") or 8),
        "task_quota": verify_data.get("task_quota"),
        "tasks_remaining": verify_data.get("tasks_remaining"),
        "quota_exhausted": bool(verify_data.get("quota_exhausted", False)),
        "default_engine": default_engine,
        "default_engine_available": bool(matched and matched.get("available", True)),
        "engines": engines,
    }


def list_engines() -> list[dict[str, Any]]:
    if not is_configured():
        raise DupeLensError("dupelens_unconfigured", 400, "DupeLens is not configured.")
    try:
        with _http_client(timeout=15.0) as client:
            res = client.get("/v1/engines", headers={"Accept": "application/json"})
            if res.status_code >= 400:
                raise _map_http_error(res)
            return _parse_engines_payload(res.json())
    except DupeLensError:
        raise
    except httpx.RequestError as exc:
        raise DupeLensError("dupelens_unreachable", 502, str(exc) or "Cannot reach DupeLens service.") from exc


# --- channel mapping & PNG rendering -------------------------------------------------

_CHANNEL_TOKENS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("hoechst",), "Hoechst"),
    (("dapi", "405", "uv"), "DAPI"),
    (("fitc",), "FITC"),
    (("gfp", "egfp", "alexa 488", "af488", "488"), "GFP"),
    (("tritc",), "TRITC"),
    (("cy3",), "Cy3"),
    (("rfp", "mcherry", "txred", "texas red", "561", "555", "546"), "RFP"),
    (("cy5", "farred", "far-red", "far red", "640", "647", "alexa 647", "af647"), "Cy5"),
    (("merge", "merged", "composite"), "Merge"),
)


def normalize_channel_name(channel_meta: dict[str, Any], index: int, used: set[str]) -> str:
    raw_name = str(channel_meta.get("name") or "").strip()
    lower = raw_name.lower()
    candidate: str | None = None

    for tokens, canonical in _CHANNEL_TOKENS:
        if any(tok in lower for tok in tokens):
            candidate = canonical
            break

    if candidate is None:
        em = channel_meta.get("emission_nm")
        try:
            em_val = float(em) if em is not None else None
        except (TypeError, ValueError):
            em_val = None
        if em_val is not None:
            if 410 <= em_val <= 485:
                candidate = "DAPI"
            elif 495 <= em_val <= 545:
                candidate = "GFP"
            elif 555 <= em_val <= 625:
                candidate = "RFP"
            elif 645 <= em_val <= 720:
                candidate = "Cy5"

    if candidate and candidate not in used:
        used.add(candidate)
        return candidate

    sanitized = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_name).strip("_")[:24]
    if sanitized and sanitized not in used:
        used.add(sanitized)
        return sanitized

    fallback = f"C{index}"
    suffix = 1
    while fallback in used:
        fallback = f"C{index}_{suffix}"
        suffix += 1
    used.add(fallback)
    return fallback


def _fit_max_edge(img: Image.Image, max_edge: int = MAX_IMAGE_EDGE) -> Image.Image:
    w, h = img.size
    longest = max(w, h)
    if longest <= max_edge:
        return img
    scale = max_edge / float(longest)
    nw = max(1, round(w * scale))
    nh = max(1, round(h * scale))
    return img.resize((nw, nh), Image.Resampling.LANCZOS)


def extract_field_and_channel(rec: dict[str, Any]) -> tuple[str | None, str | None, str]:
    """Delegate field stem and channel extraction to shared field_groups module."""
    return field_groups.extract_field_stem(rec)


def group_files(
    file_records: list[dict[str, Any]],
    *,
    auto_group: bool = True,
    max_per_group: int = 8,
) -> dict[str, dict[str, Any]]:
    """Group split single-channel files of the same field of view into DupeLens field groups."""
    return field_groups.group_files(file_records, auto_group=auto_group, max_per_group=max_per_group, for_merge=False)


def preview_groups(owner_id: str, file_ids: list[str], *, auto_group: bool = True) -> dict[str, Any]:
    records = [r for r in (store.get_owned_file(fid, owner_id) for fid in dict.fromkeys(file_ids)) if r]
    groups = group_files(records, auto_group=auto_group)
    multi = sum(1 for g in groups.values() if len(g["file_ids"]) > 1)
    return {
        "file_count": len(records),
        "group_count": len(groups),
        "multi_file_groups": multi,
        "groups": [
            {
                "id": g["id"],
                "name": g["name"],
                "folder": g["folder"],
                "file_count": len(g["file_ids"]),
                "channels": g["channels"],
                "match_reason": g.get("match_reason", "single"),
            }
            for g in groups.values()
        ],
    }


def _compose_rgb_image(
    planes: list[np.ndarray],
    channels: list[dict[str, Any]],
    colors: list[list[int]],
    indices: list[int],
) -> Image.Image:
    h, w = planes[0].shape
    acc = np.zeros((h, w, 3), dtype=np.float32)
    for i in indices:
        meta = channels[i] if i < len(channels) else {}
        color = meta.get("color") or (colors[i] if i < len(colors) else [255, 255, 255])
        rgb_vec = np.asarray(color[:3], dtype=np.float32) / 255.0
        acc += planes[i][..., None].astype(np.float32) * rgb_vec
    arr = np.clip(acc + 0.5, 0, 255).astype(np.uint8)
    return _fit_max_edge(Image.fromarray(arr, mode="RGB"))


def _render_file_for_upload(
    file_id: str,
    rec: dict[str, Any],
    mode: str,
    max_images_per_group: int,
    out_dir: Path,
    *,
    field_group: str | None = None,
) -> list[tuple[Path, dict[str, str]]]:
    group_id = field_group or file_id
    compressed = prepare.get(file_id, rec, store.source_path(file_id), "display", prepare.DEFAULT, wait=True)
    raw = gzip.decompress(compressed)
    planes, colors = prepare._unpack_display(raw)  # noqa: SLF001
    if not planes:
        raise DupeLensError("dupelens_error", 400, f"No image planes for {rec.get('name') or file_id}")

    channels = rec.get("channels") or []
    is_rgb = field_groups.is_rgb_like(rec) and len(planes) >= 2
    is_rgb_composite = mode == "composite" or is_rgb

    if is_rgb_composite:
        if is_rgb:
            visible_indices = [0, 1, 2] if len(planes) >= 3 else list(range(len(planes)))
        else:
            visible_indices = [
                i for i in range(len(planes)) if (channels[i].get("visible") if i < len(channels) else True) is not False
            ]
            if not visible_indices:
                visible_indices = list(range(len(planes)))
        img = _compose_rgb_image(planes, channels, colors, visible_indices)
        path = out_dir / f"{file_id}_merge.png"
        img.save(path, format="PNG")
        return [(path, {"filename": path.name, "field_group": group_id, "channel": "Merge"})]

    limit = max(1, min(len(planes), int(max_images_per_group or 8)))
    used: set[str] = set()
    out: list[tuple[Path, dict[str, str]]] = []
    for i in range(limit):
        meta = channels[i] if i < len(channels) else {}
        ch_name = normalize_channel_name(meta, i, used)
        img = _fit_max_edge(Image.fromarray(np.asarray(planes[i], dtype=np.uint8), mode="L"))
        path = out_dir / f"{file_id}_c{i}.png"
        img.save(path, format="PNG")
        out.append((path, {"filename": path.name, "field_group": group_id, "channel": ch_name}))
    return out


def _render_group_for_upload(
    group: dict[str, Any],
    owner_id: str,
    mode: str,
    max_images_per_group: int,
    out_dir: Path,
) -> list[tuple[Path, dict[str, str]]]:
    fids: list[str] = list(group["file_ids"])
    if len(fids) == 1:
        fid = fids[0]
        rec = store.get_owned_file(fid, owner_id)
        if not rec:
            raise DupeLensError("not_found", 404, f"File {fid} no longer exists.")
        return _render_file_for_upload(fid, rec, mode, max_images_per_group, out_dir, field_group=group["id"])

    limit = max(1, int(max_images_per_group or 8))
    used: set[str] = set()
    out: list[tuple[Path, dict[str, str]]] = []
    file_channels = group.get("file_channels") or {}
    for idx, fid in enumerate(fids[:limit]):
        rec = store.get_owned_file(fid, owner_id)
        if not rec:
            raise DupeLensError("not_found", 404, f"File {fid} no longer exists.")
        compressed = prepare.get(fid, rec, store.source_path(fid), "display", prepare.DEFAULT, wait=True)
        raw = gzip.decompress(compressed)
        planes, colors = prepare._unpack_display(raw)  # noqa: SLF001
        if not planes:
            raise DupeLensError("dupelens_error", 400, f"No image planes for {rec.get('name') or fid}")
        ch_hint = str(file_channels.get(fid) or "")
        if ch_hint and ch_hint not in used:
            used.add(ch_hint)
            ch_name = ch_hint
        else:
            meta = (rec.get("channels") or [{}])[0] if rec.get("channels") else {}
            ch_name = normalize_channel_name(meta, idx, used)

        if field_groups.is_rgb_like(rec) and len(planes) >= 2:
            indices = [0, 1, 2] if len(planes) >= 3 else list(range(len(planes)))
            img = _compose_rgb_image(planes, rec.get("channels") or [], colors, indices)
        else:
            img = _fit_max_edge(Image.fromarray(np.asarray(planes[0], dtype=np.uint8), mode="L"))
        path = out_dir / f"{fid}_g{idx}.png"
        img.save(path, format="PNG")
        out.append((path, {"filename": path.name, "field_group": group["id"], "channel": ch_name}))
    return out


# --- persistence & clustering --------------------------------------------------------


def _load() -> dict[str, dict[str, Any]]:
    data = jsoncache.read(settings.dedupe_path, dict)
    return data if isinstance(data, dict) else {}


def _save(data: dict[str, dict[str, Any]]) -> None:
    ensure_dirs()
    jsoncache.write(settings.dedupe_path, data)


def _job_dir(job_id: str) -> Path:
    return settings.dedupe_dir / job_id


def _patch(job_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    with _DEDUPE_LOCK:
        data = _load()
        rec = data.get(job_id)
        if rec is None:
            return None
        data[job_id] = {**rec, **changes, "updated_at": time.time()}
        _save(data)
        return dict(data[job_id])


def fail_interrupted() -> int:
    with _DEDUPE_LOCK:
        data = _load()
        changed = 0
        for rec in data.values():
            if isinstance(rec, dict) and rec.get("status") in ACTIVE_LOCAL_STATUSES:
                rec["status"] = "error"
                rec["error_code"] = "interrupted"
                rec["error"] = "Interrupted by a server restart"
                rec["updated_at"] = time.time()
                changed += 1
        if changed:
            _save(data)
        return changed


def list_jobs(owner_id: str) -> list[dict[str, Any]]:
    items = [rec for _, rec in store._snapshot(_load, _DEDUPE_LOCK) if store._owned(rec, owner_id)]  # noqa: SLF001
    items.sort(key=lambda r: r.get("updated_at") or r.get("created_at") or 0, reverse=True)
    return items


def get_owned(job_id: str, owner_id: str) -> dict[str, Any] | None:
    rec = store._get_copy(_load, job_id, _DEDUPE_LOCK)  # noqa: SLF001
    return rec if store._owned(rec, owner_id) else None  # noqa: SLF001


def _is_cancelled(job_id: str) -> bool:
    with _DEDUPE_LOCK:
        return job_id in _CANCELLED


def _snapshot_file(rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": rec["id"],
        "name": rec.get("name") or rec["id"],
        "folder": rec.get("folder") or "",
        "size_bytes": int(rec.get("size_bytes") or 0),
        "width": rec.get("width"),
        "height": rec.get("height"),
        "channels": rec.get("channels") or [],
        "acquired": rec.get("acquired"),
        "created_at": rec.get("created_at"),
        "cropped": bool(rec.get("cropped")),
        "prepared_at": rec.get("prepared_at"),
        "format": rec.get("format"),
    }


def _synthesize_groups(file_snapshots: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        fid: {
            "id": fid,
            "name": snap.get("name") or fid,
            "folder": snap.get("folder") or "",
            "file_ids": [fid],
            "file_channels": {},
            "channels": [str(c.get("name") or "") for c in (snap.get("channels") or []) if isinstance(c, dict)],
            "primary_file_id": fid,
            "size_bytes": int(snap.get("size_bytes") or 0),
            "width": snap.get("width"),
            "height": snap.get("height"),
            "cropped": bool(snap.get("cropped")),
            "created_at": float(snap.get("created_at") or 0.0),
            "acquired": snap.get("acquired"),
        }
        for fid, snap in file_snapshots.items()
    }


def parse_results(raw_results: dict[str, Any], field_groups: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    valid_ids = set(field_groups.keys())
    by_pair: dict[tuple[str, str], dict[str, Any]] = {}

    for engine in raw_results.get("engine_results") or []:
        if not isinstance(engine, dict):
            continue
        engine_id = str((engine.get("run") or {}).get("engine_id") or "")
        for pair in engine.get("pair_results") or []:
            if not isinstance(pair, dict):
                continue
            status = pair.get("status")
            if status not in {"high_confidence", "needs_review"}:
                continue
            ga = str(pair.get("group_a") or "")
            gb = str(pair.get("group_b") or "")
            if ga not in valid_ids or gb not in valid_ids or ga == gb:
                continue
            a, b = (ga, gb) if ga < gb else (gb, ga)
            key = (a, b)
            score = float(pair.get("score") or 0.0)
            findings = pair.get("findings") or []
            primary = findings[0] if findings and isinstance(findings[0], dict) else {}
            visuals = primary.get("visuals") if isinstance(primary.get("visuals"), dict) else {}
            clean_visuals = {str(k): str(v) for k, v in visuals.items() if isinstance(k, str) and isinstance(v, str) and v}
            finding_id = str(primary.get("id") or f"{a}_{b}")
            entry = {
                "engine_id": engine_id,
                "status": status,
                "score": score,
                "evidence_insufficient": bool(pair.get("evidence_insufficient", False)),
                "reason": pair.get("reason"),
                "finding_id": finding_id,
                "overlap_fraction": primary.get("overlap_fraction"),
                "used_channels": list(primary.get("used_channels") or []),
                "visuals": clean_visuals,
                "review": primary.get("review"),
            }
            existing = by_pair.get(key)
            if existing is None:
                fa = str(field_groups[a].get("primary_file_id") or a)
                fb = str(field_groups[b].get("primary_file_id") or b)
                by_pair[key] = {
                    "id": f"{a}:{b}",
                    "group_a_id": a,
                    "group_b_id": b,
                    "file_a_id": fa,
                    "file_b_id": fb,
                    "status": status,
                    "score": score,
                    "evidence_insufficient": entry["evidence_insufficient"],
                    "reason": entry["reason"],
                    "finding_id": finding_id,
                    "engine_id": engine_id,
                    "overlap_fraction": entry["overlap_fraction"],
                    "used_channels": entry["used_channels"],
                    "visuals": clean_visuals,
                    "review": entry["review"],
                    "all_engines": [entry],
                }
            else:
                existing["all_engines"].append(entry)
                rank_new = (1 if status == "high_confidence" else 0, score)
                rank_old = (1 if existing["status"] == "high_confidence" else 0, existing["score"])
                if rank_new > rank_old:
                    existing.update(
                        {
                            "status": status,
                            "score": score,
                            "evidence_insufficient": entry["evidence_insufficient"],
                            "reason": entry["reason"],
                            "finding_id": finding_id,
                            "engine_id": engine_id,
                            "overlap_fraction": entry["overlap_fraction"],
                            "used_channels": entry["used_channels"],
                            "visuals": clean_visuals or existing["visuals"],
                            "review": entry["review"] if entry["review"] is not None else existing["review"],
                        }
                    )

    pairs = list(by_pair.values())
    pairs.sort(key=lambda p: (0 if p["status"] == "high_confidence" else 1, -p["score"], p["id"]))
    return pairs


def _choose_recommended_keep(member_ids: list[str], groups: dict[str, dict[str, Any]]) -> str:
    def _rank(gid: str) -> tuple[Any, ...]:
        g = groups.get(gid) or {}
        return (
            1 if g.get("cropped") else 0,
            -(int(g.get("width") or 0) * int(g.get("height") or 0)),
            -len(g.get("channels") or []),
            -int(g.get("size_bytes") or 0),
            str(g.get("acquired") or "9999"),
            float(g.get("created_at") or 0.0),
            len(str(g.get("folder") or "")),
            str(g.get("name") or gid).lower(),
            gid,
        )

    return min(member_ids, key=_rank)


def compute_clusters(
    pairs: list[dict[str, Any]],
    entities: dict[str, dict[str, Any]],
    file_snapshots: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    # Support both field_groups dicts and legacy file_snapshots dicts.
    is_group_map = any(isinstance(v, dict) and "file_ids" in v for v in entities.values())
    groups = entities if is_group_map else _synthesize_groups(entities)
    snapshots = file_snapshots if file_snapshots is not None else ({} if is_group_map else entities)

    active_pairs = [p for p in pairs if ((p.get("review") or {}).get("decision") != "excluded")]
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return parent.setdefault(x, x)

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for p in active_pairs:
        ga = str(p.get("group_a_id") or p["file_a_id"])
        gb = str(p.get("group_b_id") or p["file_b_id"])
        union(ga, gb)

    components: dict[str, list[str]] = {}
    for gid in parent:
        components.setdefault(find(gid), []).append(gid)

    clusters: list[dict[str, Any]] = []
    for root, members in components.items():
        if len(members) < 2:
            continue
        member_set = set(members)
        cluster_pairs = [
            p
            for p in active_pairs
            if str(p.get("group_a_id") or p["file_a_id"]) in member_set
            and str(p.get("group_b_id") or p["file_b_id"]) in member_set
        ]
        keep_group = _choose_recommended_keep(members, groups)
        ordered_groups = [keep_group] + sorted(
            [m for m in members if m != keep_group],
            key=lambda gid: str((groups.get(gid) or {}).get("name") or gid).lower(),
        )
        ordered_files: list[str] = []
        for gid in ordered_groups:
            ordered_files.extend(groups.get(gid, {}).get("file_ids") or [gid])
        keep_primary = str(groups.get(keep_group, {}).get("primary_file_id") or keep_group)
        has_high = any(p["status"] == "high_confidence" for p in cluster_pairs)
        max_score = max((float(p.get("score") or 0.0) for p in cluster_pairs), default=0.0)
        clusters.append(
            {
                "id": f"cluster-{root[:12]}",
                "group_ids": ordered_groups,
                "recommended_keep_group": keep_group,
                "file_ids": ordered_files,
                "recommended_keep": keep_primary,
                "max_status": "high_confidence" if has_high else "needs_review",
                "max_score": max_score,
                "pair_ids": [p["id"] for p in cluster_pairs],
            }
        )

    clusters.sort(key=lambda c: (0 if c["max_status"] == "high_confidence" else 1, -c["max_score"], -len(c["group_ids"])))
    high_pairs = sum(1 for p in active_pairs if p["status"] == "high_confidence")
    review_pairs = sum(1 for p in active_pairs if p["status"] == "needs_review")
    high_clusters = [c for c in clusters if c["max_status"] == "high_confidence"]

    def _redundant_files(c: dict[str, Any]) -> int:
        keep_g = c["recommended_keep_group"]
        return sum(len(groups.get(gid, {}).get("file_ids") or [gid]) for gid in c["group_ids"] if gid != keep_g)

    total_files = len(snapshots) if snapshots else sum(len(g.get("file_ids") or [gid]) for gid, g in groups.items())
    summary = {
        "total_files": total_files,
        "total_groups": len(groups),
        "duplicate_pairs": len(active_pairs),
        "high_confidence_pairs": high_pairs,
        "needs_review_pairs": review_pairs,
        "cluster_count": len(clusters),
        "high_confidence_cluster_count": len(high_clusters),
        "redundant_groups": sum(max(0, len(c["group_ids"]) - 1) for c in high_clusters),
        "redundant_count": sum(_redundant_files(c) for c in high_clusters),
        "total_redundant_count": sum(_redundant_files(c) for c in clusters),
    }
    return clusters, summary


def create_job(
    owner_id: str,
    *,
    name: str,
    file_ids: list[str],
    engine_ids: list[str] | None = None,
    upload_mode: str = "channels",
    auto_group: bool = True,
) -> dict[str, Any]:
    if not is_configured():
        raise DupeLensError("dupelens_unconfigured", 400, "DupeLens is not configured.")
    unique_ids = list(dict.fromkeys(file_ids))
    if len(unique_ids) < 2:
        raise DupeLensError("dupelens_too_few", 400, "Select at least 2 field groups to check for duplicates.")

    records: list[dict[str, Any]] = []
    snapshots: dict[str, dict[str, Any]] = {}
    for fid in unique_ids:
        rec = store.get_owned_file(fid, owner_id)
        if not rec:
            raise DupeLensError("not_found", 404, f"File {fid} not found.")
        if rec.get("status") != "ready":
            raise DupeLensError("not_ready", 409, rec.get("error") or "File is not ready.")
        records.append(rec)
        snapshots[fid] = _snapshot_file(rec)

    field_groups = group_files(records, auto_group=auto_group)
    if len(field_groups) < 2:
        raise DupeLensError(
            "dupelens_too_few",
            400,
            "At least 2 distinct field groups are required (all selected files belong to the same field group).",
        )

    clean_mode = "composite" if upload_mode == "composite" else "channels"
    chosen_engines = [str(e).strip() for e in (engine_ids or []) if str(e).strip()]
    if not chosen_engines:
        chosen_engines = [settings.dupelens_engine.strip() or "dupelens-scientific"]

    now = time.time()
    job_id = uuid.uuid4().hex
    record: dict[str, Any] = {
        "id": job_id,
        "name": (name or "").strip()[:120] or f"Dedupe ({len(field_groups)})",
        "status": "queued",
        "stage": "queued",
        "progress": 0.0,
        "message": "Queued",
        "error": None,
        "error_code": None,
        "file_ids": unique_ids,
        "group_count": len(field_groups),
        "auto_group": bool(auto_group),
        "field_groups": field_groups,
        "file_snapshots": snapshots,
        "engine_ids": chosen_engines,
        "upload_mode": clean_mode,
        "remote_analysis_id": None,
        "remote_status": None,
        "quota_reserved": None,
        "tasks_remaining": None,
        "warnings": [],
        "pairs": [],
        "clusters": [],
        "summary": {
            "total_files": len(unique_ids),
            "total_groups": len(field_groups),
            "duplicate_pairs": 0,
            "high_confidence_pairs": 0,
            "needs_review_pairs": 0,
            "cluster_count": 0,
            "high_confidence_cluster_count": 0,
            "redundant_groups": 0,
            "redundant_count": 0,
            "total_redundant_count": 0,
        },
        "dedupe_history": [],
        "created_at": now,
        "updated_at": now,
        "finished_at": None,
        store.OWNER_FIELD: owner_id,
    }
    with _DEDUPE_LOCK:
        data = _load()
        data[job_id] = record
        _save(data)
    _executor().submit(_run_job, job_id)
    return dict(record)


def _run_job(job_id: str) -> None:
    rec = store._get_copy(_load, job_id, _DEDUPE_LOCK)  # noqa: SLF001
    if not rec:
        return
    owner_id = rec[store.OWNER_FIELD]
    snapshots: dict[str, dict[str, Any]] = dict(rec.get("file_snapshots") or {})
    field_groups: dict[str, dict[str, Any]] = dict(rec.get("field_groups") or _synthesize_groups(snapshots))
    engine_ids: list[str] = list(rec.get("engine_ids") or [])
    upload_mode: str = rec.get("upload_mode") or "channels"
    staging_dir = _job_dir(job_id) / "staging"

    try:
        if _is_cancelled(job_id):
            _patch(job_id, {"status": "cancelled", "stage": "cancelled", "message": "Cancelled"})
            return

        _patch(job_id, {"status": "preparing", "stage": "preparing", "progress": 0.05, "message": "Checking DupeLens quota"})
        with _http_client(timeout=20.0) as client:
            verify_res = client.get("/v1/auth/verify", headers={"Accept": "application/json"})
            if verify_res.status_code >= 400:
                raise _map_http_error(verify_res)
            verify_data = verify_res.json()

        if verify_data.get("quota_exhausted"):
            raise DupeLensError("dupelens_quota", 403, "DupeLens task quota is exhausted.")
        max_groups = int(verify_data.get("max_groups") or verify_data.get("max_images") or 100)
        max_per_group = int(verify_data.get("max_images_per_group") or 8)
        if len(field_groups) > max_groups:
            raise DupeLensError(
                "dupelens_too_many",
                413,
                f"Selected {len(field_groups)} field groups, exceeding DupeLens max_groups limit ({max_groups}).",
            )

        staging_dir.mkdir(parents=True, exist_ok=True)
        upload_items: list[tuple[Path, dict[str, str]]] = []
        group_list = list(field_groups.values())
        total = max(1, len(group_list))
        for idx, grp in enumerate(group_list):
            if _is_cancelled(job_id):
                _patch(job_id, {"status": "cancelled", "stage": "cancelled", "message": "Cancelled"})
                return
            upload_items.extend(_render_group_for_upload(grp, owner_id, upload_mode, max_per_group, staging_dir))
            progress = 0.05 + 0.35 * ((idx + 1) / total)
            _patch(job_id, {"progress": round(progress, 3), "message": f"Preparing field groups ({idx + 1}/{total})"})

        if _is_cancelled(job_id):
            _patch(job_id, {"status": "cancelled", "stage": "cancelled", "message": "Cancelled"})
            return

        _patch(job_id, {"status": "uploading", "stage": "uploading", "progress": 0.42, "message": "Uploading to DupeLens"})
        groups_meta = [grp for _, grp in upload_items]
        form_data = {
            "name": rec.get("name") or f"Lucida Dedupe {job_id[:8]}",
            "mode": "analysis",
            "engine_ids": json.dumps(engine_ids),
            "groups": json.dumps(groups_meta, ensure_ascii=False),
        }

        upload_timeout = max(120.0, float(settings.dupelens_timeout_seconds))
        with ExitStack() as stack:
            files_payload = [
                ("files", (path.name, stack.enter_context(path.open("rb")), "image/png"))
                for path, _ in upload_items
            ]
            with _http_client(timeout=upload_timeout) as client:
                submit_res = client.post("/v1/jobs", data=form_data, files=files_payload, headers={"Accept": "application/json"})
                if submit_res.status_code >= 400:
                    raise _map_http_error(submit_res)
                submit_data = submit_res.json()

        remote_id = str(submit_data.get("analysis_id") or "")
        if not remote_id:
            raise DupeLensError("dupelens_error", 502, "DupeLens did not return an analysis_id.")

        _patch(
            job_id,
            {
                "status": "running",
                "stage": "running",
                "progress": 0.55,
                "message": "Analysing duplicates in DupeLens",
                "remote_analysis_id": remote_id,
                "remote_status": submit_data.get("status") or "queued",
                "quota_reserved": submit_data.get("quota_reserved"),
                "tasks_remaining": submit_data.get("tasks_remaining"),
                "warnings": list(submit_data.get("upload_warnings") or []),
            },
        )

        deadline = time.monotonic() + max(30, int(settings.dupelens_timeout_seconds))
        final_remote: dict[str, Any] = {}
        while True:
            if _is_cancelled(job_id):
                try:
                    with _http_client(timeout=10.0) as client:
                        client.post(f"/v1/analyses/{remote_id}/terminate", headers={"Accept": "application/json"})
                except Exception:
                    pass
                _patch(job_id, {"status": "cancelled", "stage": "cancelled", "message": "Cancelled"})
                return

            if time.monotonic() >= deadline:
                raise DupeLensError("dupelens_error", 504, "DupeLens analysis timed out.")

            with _http_client(timeout=35.0) as client:
                wait_res = client.get(f"/v1/analyses/{remote_id}/wait", params={"timeout": "15"}, headers={"Accept": "application/json"})
                if wait_res.status_code >= 400:
                    raise _map_http_error(wait_res)
                final_remote = wait_res.json()

            remote_status = str(final_remote.get("status") or "")
            remote_prog = final_remote.get("progress")
            mapped_prog = 0.55 + 0.37 * float(remote_prog) if isinstance(remote_prog, (int, float)) else 0.72
            _patch(
                job_id,
                {
                    "progress": round(min(0.92, max(0.55, mapped_prog)), 3),
                    "remote_status": remote_status,
                    "message": str(final_remote.get("message") or f"DupeLens: {remote_status}"),
                },
            )
            if remote_status in TERMINAL_REMOTE_STATUSES:
                break

        remote_status = str(final_remote.get("status") or "")
        if remote_status not in {"completed", "completed_with_warnings"}:
            if remote_status in {"cancelled", "terminated"}:
                _patch(job_id, {"status": "cancelled", "stage": "cancelled", "remote_status": remote_status, "message": f"DupeLens {remote_status}"})
                return
            err_msg = str(final_remote.get("error") or final_remote.get("message") or f"DupeLens ended with status: {remote_status}")
            raise DupeLensError("dupelens_error", 502, err_msg)

        _patch(job_id, {"progress": 0.95, "message": "Fetching results"})
        with _http_client(timeout=60.0) as client:
            res_resp = client.get(f"/v1/analyses/{remote_id}/results", headers={"Accept": "application/json"})
            if res_resp.status_code >= 400:
                raise _map_http_error(res_resp)
            raw_results = res_resp.json()

        job_dir = _job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "results.json").write_text(json.dumps(raw_results, ensure_ascii=False), encoding="utf-8")

        pairs = parse_results(raw_results, field_groups)
        clusters, summary = compute_clusters(pairs, field_groups, snapshots)
        warnings = list(dict.fromkeys([*(rec.get("warnings") or []), *(raw_results.get("warnings") or [])]))

        _patch(
            job_id,
            {
                "status": "done",
                "stage": "done",
                "progress": 1.0,
                "message": "Completed",
                "remote_status": raw_results.get("status") or remote_status,
                "warnings": warnings,
                "pairs": pairs,
                "clusters": clusters,
                "summary": summary,
                "finished_at": time.time(),
            },
        )
    except DupeLensError as exc:
        log.warning("Dedupe job %s failed (%s): %s", job_id, exc.code, exc.message)
        _patch(
            job_id,
            {
                "status": "error",
                "stage": "error",
                "error_code": exc.code,
                "error": exc.message,
                "message": exc.message,
                "finished_at": time.time(),
            },
        )
    except httpx.RequestError as exc:
        log.warning("Dedupe job %s network error: %s", job_id, exc)
        msg = str(exc) or "Cannot reach DupeLens service."
        _patch(
            job_id,
            {
                "status": "error",
                "stage": "error",
                "error_code": "dupelens_unreachable",
                "error": msg,
                "message": msg,
                "finished_at": time.time(),
            },
        )
    except Exception as exc:
        log.exception("Dedupe job %s crashed", job_id)
        msg = str(exc) or "Unexpected error during deduplication."
        _patch(
            job_id,
            {
                "status": "error",
                "stage": "error",
                "error_code": "dupelens_error",
                "error": msg,
                "message": msg,
                "finished_at": time.time(),
            },
        )
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
        with _DEDUPE_LOCK:
            _CANCELLED.discard(job_id)


def cancel_job(job_id: str, owner_id: str) -> dict[str, Any] | None:
    rec = get_owned(job_id, owner_id)
    if rec is None:
        return None
    if rec.get("status") not in ACTIVE_LOCAL_STATUSES:
        return rec
    with _DEDUPE_LOCK:
        _CANCELLED.add(job_id)
    remote_id = rec.get("remote_analysis_id")
    if remote_id and is_configured():
        try:
            with _http_client(timeout=10.0) as client:
                client.post(f"/v1/analyses/{remote_id}/terminate", headers={"Accept": "application/json"})
        except Exception:
            pass
    return _patch(job_id, {"status": "cancelled", "stage": "cancelled", "message": "Cancelled"})


def delete_job(job_id: str, owner_id: str) -> bool:
    rec = get_owned(job_id, owner_id)
    if rec is None:
        return False
    with _DEDUPE_LOCK:
        if rec.get("status") in ACTIVE_LOCAL_STATUSES:
            _CANCELLED.add(job_id)
        data = _load()
        data.pop(job_id, None)
        _save(data)
    shutil.rmtree(_job_dir(job_id), ignore_errors=True)
    remote_id = rec.get("remote_analysis_id")
    if remote_id and is_configured():
        try:
            with _http_client(timeout=10.0) as client:
                client.delete(f"/v1/analyses/{remote_id}", headers={"Accept": "application/json"})
        except Exception:
            pass
    return True


def _allowed_visual_paths(rec: dict[str, Any]) -> set[str]:
    allowed: set[str] = set()
    for pair in rec.get("pairs") or []:
        for path in (pair.get("visuals") or {}).values():
            if isinstance(path, str) and path:
                allowed.add(path)
        for eng in pair.get("all_engines") or []:
            for path in (eng.get("visuals") or {}).values():
                if isinstance(path, str) and path:
                    allowed.add(path)
    return allowed


def get_artifact(job_id: str, owner_id: str, artifact_path: str) -> bytes:
    rec = get_owned(job_id, owner_id)
    if rec is None:
        raise DupeLensError("not_found", 404, "Dedupe job not found.")
    if artifact_path not in _allowed_visual_paths(rec):
        raise DupeLensError("bad_path", 400, "Artifact path does not belong to this dedupe job.")

    cache_dir = _job_dir(job_id) / "artifacts"
    digest = hashlib.sha256(artifact_path.encode("utf-8")).hexdigest()[:32]
    cache_file = cache_dir / f"{digest}.png"
    if cache_file.is_file():
        return cache_file.read_bytes()

    if not is_configured():
        raise DupeLensError("dupelens_unconfigured", 400, "DupeLens is not configured.")
    req_path = artifact_path if artifact_path.startswith("/") else f"/{artifact_path}"
    try:
        with _http_client(timeout=30.0) as client:
            res = client.get(req_path, headers={"Accept": "*/*"})
            if res.status_code >= 400:
                raise _map_http_error(res)
            body = res.content
    except DupeLensError:
        raise
    except httpx.RequestError as exc:
        raise DupeLensError("dupelens_unreachable", 502, str(exc) or "Cannot reach DupeLens service.") from exc

    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file.write_bytes(body)
    return body


def get_report(job_id: str, owner_id: str) -> bytes:
    rec = get_owned(job_id, owner_id)
    if rec is None:
        raise DupeLensError("not_found", 404, "Dedupe job not found.")
    cache_file = _job_dir(job_id) / "report.html"
    if cache_file.is_file():
        return cache_file.read_bytes()

    remote_id = rec.get("remote_analysis_id")
    if not remote_id:
        raise DupeLensError("not_ready", 409, "Report is not available for this job.")
    if not is_configured():
        raise DupeLensError("dupelens_unconfigured", 400, "DupeLens is not configured.")
    try:
        with _http_client(timeout=60.0) as client:
            res = client.get(f"/v1/analyses/{remote_id}/report", headers={"Accept": "text/html,*/*"})
            if res.status_code >= 400:
                raise _map_http_error(res)
            body = res.content
    except DupeLensError:
        raise
    except httpx.RequestError as exc:
        raise DupeLensError("dupelens_unreachable", 502, str(exc) or "Cannot reach DupeLens service.") from exc

    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_bytes(body)
    return body


def review_finding(
    job_id: str,
    owner_id: str,
    finding_id: str,
    decision: str,
    note: str = "",
) -> dict[str, Any]:
    if decision not in VALID_DECISIONS:
        raise DupeLensError("bad_request", 400, "Invalid review decision.")
    with _DEDUPE_LOCK:
        data = _load()
        rec = data.get(job_id)
        if not store._owned(rec, owner_id):  # noqa: SLF001
            raise DupeLensError("not_found", 404, "Dedupe job not found.")
        pairs = list(rec.get("pairs") or [])
        matched = False
        review_obj = {"decision": decision, "note": note.strip()[:500], "updated_at": time.time()}
        for pair in pairs:
            if pair.get("finding_id") == finding_id or any(e.get("finding_id") == finding_id for e in (pair.get("all_engines") or [])):
                pair["review"] = review_obj
                for eng in pair.get("all_engines") or []:
                    if eng.get("finding_id") == finding_id:
                        eng["review"] = review_obj
                matched = True
        if not matched:
            raise DupeLensError("not_found", 404, "Finding not found in this dedupe job.")
        snapshots = dict(rec.get("file_snapshots") or {})
        field_groups = dict(rec.get("field_groups") or _synthesize_groups(snapshots))
        clusters, summary = compute_clusters(pairs, field_groups, snapshots)
        rec["pairs"] = pairs
        rec["clusters"] = clusters
        rec["summary"] = summary
        rec["updated_at"] = time.time()
        data[job_id] = rec
        _save(data)

    if is_configured():
        try:
            with _http_client(timeout=10.0) as client:
                client.post(
                    f"/v1/findings/{finding_id}/review",
                    json={"decision": decision, "note": note.strip()[:500]},
                    headers={"Accept": "application/json"},
                )
        except Exception:
            pass
    return job_view(rec, owner_id, full=True)


def apply_dedupe(
    job_id: str,
    owner_id: str,
    *,
    remove_file_ids: list[str] | None = None,
    remove_group_ids: list[str] | None = None,
    action: str,
    target_folder: str = DEFAULT_TARGET_FOLDER,
) -> dict[str, Any]:
    if action not in {"move", "delete"}:
        raise DupeLensError("bad_request", 400, "Action must be 'move' or 'delete'.")
    rec = get_owned(job_id, owner_id)
    if rec is None:
        raise DupeLensError("not_found", 404, "Dedupe job not found.")

    field_groups = rec.get("field_groups") or {}
    expanded: list[str] = list(remove_file_ids or [])
    for gid in remove_group_ids or []:
        grp = field_groups.get(gid)
        if grp:
            expanded.extend(grp.get("file_ids") or [])
        else:
            expanded.append(gid)

    allowed = set(rec.get("file_ids") or [])
    requested = [fid for fid in dict.fromkeys(expanded) if fid in allowed]
    if not requested:
        raise DupeLensError("empty", 400, "Select duplicate files to process.")

    valid_ids: list[str] = []
    skipped_ids: list[str] = []
    for fid in requested:
        if store.get_owned_file(fid, owner_id):
            valid_ids.append(fid)
        else:
            skipped_ids.append(fid)

    if not valid_ids:
        raise DupeLensError("not_found", 404, "Selected files have already been removed from the workspace.")

    undo: dict[str, Any] | None = None
    clean_target = ""
    if action == "move":
        try:
            clean_target = store.normalize_folder(target_folder or DEFAULT_TARGET_FOLDER) or DEFAULT_TARGET_FOLDER
        except store.PathError as exc:
            raise DupeLensError("bad_path", 400, str(exc)) from exc
        move_res = store.move_items(
            owner_id,
            file_ids=valid_ids,
            folders=[],
            target_folder=clean_target,
            conflict="rename",
        )
        affected_count = int(move_res.get("moved") or len(valid_ids))
        undo = move_res.get("undo")
    else:
        removed = store.delete_files_batch(valid_ids, owner_id)
        affected_count = len(removed)

    history_entry = {
        "id": uuid.uuid4().hex[:12],
        "action": action,
        "target_folder": clean_target if action == "move" else None,
        "file_ids": valid_ids,
        "skipped_file_ids": skipped_ids,
        "count": affected_count,
        "undo": undo,
        "applied_at": time.time(),
    }

    with _DEDUPE_LOCK:
        data = _load()
        latest = data.get(job_id)
        if latest is not None:
            history = list(latest.get("dedupe_history") or [])
            history.append(history_entry)
            latest["dedupe_history"] = history
            latest["updated_at"] = time.time()
            data[job_id] = latest
            _save(data)
            rec = dict(latest)

    return {
        "action": action,
        "count": affected_count,
        "target_folder": clean_target if action == "move" else None,
        "skipped_file_ids": skipped_ids,
        "undo": undo,
        "job": job_view(rec, owner_id, full=True),
    }


def job_view(rec: dict[str, Any], owner_id: str, *, full: bool = False) -> dict[str, Any]:
    out = {k: v for k, v in rec.items() if not k.startswith("_")}
    snapshots = rec.get("file_snapshots") or {}
    raw_groups = rec.get("field_groups") or _synthesize_groups(snapshots)
    group_count = int(rec.get("group_count") or len(raw_groups) or len(rec.get("file_ids") or []))
    out["group_count"] = group_count
    out["file_count"] = len(rec.get("file_ids") or [])

    if not full:
        out.pop("pairs", None)
        out.pop("clusters", None)
        out.pop("file_snapshots", None)
        out.pop("field_groups", None)
        return out

    live_snapshots: dict[str, dict[str, Any]] = {}
    for fid, snap in snapshots.items():
        cur = store.get_owned_file(fid, owner_id)
        live_snapshots[fid] = {
            **snap,
            "exists": cur is not None,
            "current_folder": cur.get("folder") if cur else None,
            "current_name": cur.get("name") if cur else None,
        }

    live_groups: dict[str, dict[str, Any]] = {}
    for gid, grp in raw_groups.items():
        fids = list(grp.get("file_ids") or [gid])
        live_fids = [fid for fid in fids if live_snapshots.get(fid, {}).get("exists")]
        live_groups[gid] = {
            **grp,
            "live_file_ids": live_fids,
            "exists": len(live_fids) > 0,
            "current_folder": (live_snapshots.get(live_fids[0]) or {}).get("current_folder") if live_fids else grp.get("folder"),
        }

    out["file_snapshots"] = live_snapshots
    out["field_groups"] = live_groups
    return out
