"""Statistical analyses of workspace images (v1.1: comet assay, EdU proliferation).

An analysis is a named set of images with parameters and a `type` ("comet" or "edu");
results are stored per image under data/analyses/<analysis id>/<file id>.json (comets with
outlines, head discs, metrics and the ids the user deleted by hand; for EdU the nuclei and
EdU objects, with a small <file id>.stats.json beside it for the statistics). Images are
analysed one at a time on a dedicated thread, so a batch never competes with request threads;
progress lives on the analysis record.

An EdU field may span two files (nuclear stain and EdU stored separately): `file_ids` holds
the primary (nuclear or multi-channel) file of each field and `partners` maps it to the EdU
file. Groups, overrides and results are keyed by the primary file.

`preview()` analyses one image with draft parameters without storing anything, so parameters
can be tuned before a batch runs.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import multiprocessing
import os
import shutil
import time
import uuid
import zipfile
from collections import OrderedDict
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import BoundedSemaphore, Lock, RLock, Thread
from typing import Any

import numpy as np

from nd2utils import coloc, comet, edu, ihc, jsoncache, ometiff, prepare, store
from nd2utils.config import settings
from nd2utils.nd2io import extract_channels, open_nd2

log = logging.getLogger("nd2utils.analyses")

KEY_METRICS = ("TailDNAPercent", "TailMoment", "OliveMoment", "TailLength", "CometLength", "HeadDNAPercent")
MAX_PIXELS = 80_000_000

TYPES = ("comet", "edu", "coloc", "ihc")
DEFAULT_NAMES = {"comet": "Comet assay", "edu": "EdU assay", "coloc": "Colocalization", "ihc": "IHC quantification"}

_ANALYSES_LOCK = RLock()
_EXECUTOR: ThreadPoolExecutor | None = None
_PROC_POOL: ProcessPoolExecutor | None = None
_POOL_LOCK = Lock()
_WORKERS = 2
_GUARD = Lock()
_RUNNING: dict[str, set[str]] = {}  # analysis id -> files queued or running
_STOPPED: set[str] = set()  # running analyses the user (or a shutdown) asked to stop
# Previews run on request threads; scaled to avoid queuing on multi-user servers.
_LATEST_PREVIEW: dict[tuple[str, str], int] = {}
_PREVIEW = BoundedSemaphore(max(4, min(8, (os.cpu_count() or 4) // 2)))


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _POOL_LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="analysis")
        return _EXECUTOR


def _exit_with_parent() -> None:
    parent = multiprocessing.parent_process()
    if parent is not None:
        parent.join()
        os._exit(0)


def _init_pool_worker() -> None:
    """Keep BLAS/OpenMP single-threaded inside each analysis worker process, and end the worker
    when the server goes away. The pool only dismisses its workers when Python exits normally;
    uvicorn ends with the signal that stopped it, and a crash does not tell them either."""
    Thread(target=_exit_with_parent, name="parent-watch", daemon=True).start()
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
        os.environ[var] = "1"


def worker_count() -> int:
    return _WORKERS


def running_count() -> int:
    with _GUARD:
        return sum(len(s) for s in _RUNNING.values())


def set_workers(count: int) -> None:
    global _WORKERS, _PROC_POOL
    count = max(1, min(32, int(count)))
    with _POOL_LOCK:
        if count == _WORKERS:
            return
        _WORKERS = count
        old, _PROC_POOL = _PROC_POOL, None
    if old:
        old.shutdown(wait=False)


def _process_pool() -> ProcessPoolExecutor:
    global _PROC_POOL
    with _POOL_LOCK:
        if _PROC_POOL is None:
            ctx = multiprocessing.get_context("spawn")
            _PROC_POOL = ProcessPoolExecutor(
                max_workers=_WORKERS,
                mp_context=ctx,
                initializer=_init_pool_worker,
            )
        return _PROC_POOL


def _submit(fn: Any, *args: Any) -> Future:
    """Run `fn` in a worker process. A pool that was replaced (worker count changed) or broke
    (a worker was killed, e.g. out of memory) is renewed once."""
    global _PROC_POOL
    pool = _process_pool()
    try:
        return pool.submit(fn, *args)
    except RuntimeError:
        with _POOL_LOCK:
            if _PROC_POOL is pool:
                _PROC_POOL = None
        return _process_pool().submit(fn, *args)


def stopped(analysis_id: str) -> bool:
    with _GUARD:
        return analysis_id in _STOPPED


def stop(analysis_id: str, owner_id: str) -> bool:
    """Ask a running analysis to stop. Images already finished keep their results."""
    if get_owned(analysis_id, owner_id) is None:
        return False
    with _GUARD:
        if not _RUNNING.get(analysis_id):
            return False
        _STOPPED.add(analysis_id)
    return True


def shutdown() -> None:
    global _EXECUTOR, _PROC_POOL
    with _GUARD:
        _STOPPED.update(_RUNNING)
    with _POOL_LOCK:
        pool, _PROC_POOL = _PROC_POOL, None
        exec_pool, _EXECUTOR = _EXECUTOR, None
    if pool:
        pool.shutdown(wait=False, cancel_futures=True)
    if exec_pool:
        exec_pool.shutdown(wait=False, cancel_futures=True)


class NoFields(ValueError):
    """No EdU field (nuclear + EdU channel) among the chosen files."""

    def __init__(self, unpaired: list[dict[str, Any]]):
        super().__init__("No image with both a nuclear and an EdU channel.")
        self.unpaired = unpaired


def rec_type(rec: dict[str, Any]) -> str:
    kind = rec.get("type")
    return kind if kind in TYPES else "comet"


def params_class(kind: str):
    if kind == "edu":
        return edu.EduParams
    if kind == "coloc":
        return coloc.ColocParams
    if kind == "ihc":
        return ihc.IhcParams
    return comet.CometParams


# Per-image overrides: everything but what must hold for the whole analysis.
_NO_OVERRIDE = {"comet": set(), "edu": {"count_mode", "edu_scope", "edu_kind", "edu_method", "edu_threshold"}, "coloc": set(), "ihc": set()}


def override_keys(kind: str) -> set[str]:
    return set(params_class(kind).__dataclass_fields__) - _NO_OVERRIDE[kind]


# --- records ---------------------------------------------------------------------------


def _load() -> dict[str, dict[str, Any]]:
    data = store._read_json(settings.analyses_path, {})  # noqa: SLF001
    return data if isinstance(data, dict) else {}


def _save(data: dict[str, dict[str, Any]]) -> None:
    store._write_json(settings.analyses_path, data)  # noqa: SLF001


def _dir(analysis_id: str) -> Path:
    return settings.analyses_dir / analysis_id


def _result_path(analysis_id: str, file_id: str) -> Path:
    return _dir(analysis_id) / f"{file_id}.json"


def stats_path(analysis_id: str, file_id: str) -> Path:
    return _dir(analysis_id) / f"{file_id}.stats.json"


def _drop_results(analysis_id: str, file_id: str) -> None:
    for suffix in (".json", ".stats.json", ".png", ".nucleus.png", ".edu.png", ".cells.npz", ".regions.json"):
        path = _dir(analysis_id) / f"{file_id}{suffix}"
        path.unlink(missing_ok=True)
        jsoncache.forget(path)
    for pattern in (f"{file_id}.c*.png", f"{file_id}.ihc*.png"):
        for path in _dir(analysis_id).glob(pattern):
            path.unlink(missing_ok=True)
            jsoncache.forget(path)


def list_analyses(owner_id: str) -> list[dict[str, Any]]:
    items = [rec for _, rec in store._snapshot(_load) if store._owned(rec, owner_id)]  # noqa: SLF001
    items.sort(key=lambda r: r.get("updated_at") or r.get("created_at") or 0, reverse=True)
    return items


def get_owned(analysis_id: str, owner_id: str) -> dict[str, Any] | None:
    rec = store._get_copy(_load, analysis_id)  # noqa: SLF001
    return rec if store._owned(rec, owner_id) else None  # noqa: SLF001


def _patch(analysis_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    with _ANALYSES_LOCK:
        data = _load()
        rec = data.get(analysis_id)
        if rec is None:
            return None
        data[analysis_id] = {**rec, **changes, "updated_at": time.time()}
        _save(data)
        return dict(data[analysis_id])


def _pairing(files: list[dict[str, Any]], edu_kind: str) -> dict[str, Any]:
    """file_ids / partners / names / unpaired of an EdU analysis over these file records."""
    units, unpaired = edu.pair_files(files, edu_kind)
    return {
        "file_ids": [u["file_id"] for u in units],
        "partners": {u["file_id"]: u["partner"] for u in units if u["partner"]},
        "names": {u["file_id"]: u["name"] for u in units},
        "unpaired": unpaired,
    }


def pairing_preview(owner_id: str, file_ids: list[str], edu_kind: str) -> dict[str, Any]:
    files = [f for f in (store.get_owned_file(fid, owner_id) for fid in dict.fromkeys(file_ids)) if f]
    by_id = {f["id"]: f for f in files}
    out = _pairing(files, edu_kind)
    fields = [
        {
            "file_id": fid,
            "name": out["names"][fid],
            "folder": by_id[fid].get("folder") or "",
            "nucleus": by_id[fid].get("name"),
            "edu": by_id[out["partners"][fid]].get("name") if fid in out["partners"] else None,
        }
        for fid in out["file_ids"]
    ]
    return {"fields": fields, "unpaired": out["unpaired"]}


def create(owner_id: str, *, name: str, file_ids: list[str], params: dict[str, Any] | None, kind: str = "comet") -> dict[str, Any]:
    kind = kind if kind in TYPES else "comet"
    files = [store.get_owned_file(fid, owner_id) for fid in dict.fromkeys(file_ids)]
    files = [f for f in files if f]
    folders = {f["id"]: f.get("folder") or "/" for f in files}
    parsed = params_class(kind).from_dict(params)
    extra: dict[str, Any] = {}
    ids = [f["id"] for f in files]
    if kind == "edu":
        extra = _pairing(files, parsed.edu_kind)
        if not extra["file_ids"]:
            raise NoFields(extra["unpaired"])
        ids = extra.pop("file_ids")
        extra["source_ids"] = [f["id"] for f in files]
    now = time.time()
    rec = {
        "id": uuid.uuid4().hex,
        "type": kind,
        "name": (name or "").strip()[:120] or DEFAULT_NAMES[kind],
        "file_ids": ids,
        # Default groups: the folder each image sits in (one condition per folder).
        "groups": {fid: folders[fid] for fid in ids},
        "params": parsed.to_dict(),
        "overrides": {},
        "status": "idle",
        "progress": 0.0,
        "created_at": now,
        "updated_at": now,
        **extra,
        store.OWNER_FIELD: owner_id,
    }
    with _ANALYSES_LOCK:
        data = _load()
        data[rec["id"]] = rec
        _save(data)
    return dict(rec)


def update(analysis_id: str, owner_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    rec = get_owned(analysis_id, owner_id)
    if rec is None:
        return None
    out: dict[str, Any] = {}
    if "name" in changes and changes["name"]:
        out["name"] = str(changes["name"]).strip()[:120]
    kind = rec_type(rec)
    if "params" in changes and changes["params"] is not None:
        out["params"] = params_class(kind).from_dict({**rec.get("params", {}), **changes["params"]}).to_dict()
        if kind == "edu" and out["params"]["edu_kind"] != (rec.get("params") or {}).get("edu_kind", "auto"):
            out.update(_repair(rec, owner_id, out["params"]["edu_kind"]))
            rec = {**rec, **out}
    if "groups" in changes and isinstance(changes["groups"], dict):
        groups = dict(rec.get("groups") or {})
        for fid, label in changes["groups"].items():
            if fid in rec["file_ids"]:
                groups[fid] = str(label or "/").strip()[:120] or "/"
        out["groups"] = groups
    if "file_ids" in changes and isinstance(changes["file_ids"], list):
        keep = []
        groups = dict(out.get("groups") or rec.get("groups") or {})
        for fid in dict.fromkeys(changes["file_ids"]):
            if kind == "edu" and fid not in rec["file_ids"]:
                continue  # EdU fields come from pairing; they can only be removed here
            f = store.get_owned_file(fid, owner_id)
            if f:
                keep.append(fid)
                groups.setdefault(fid, f.get("folder") or "/")
        for fid in set(rec["file_ids"]) - set(keep):
            _drop_results(analysis_id, fid)
            groups.pop(fid, None)
        out["file_ids"] = keep
        out["groups"] = groups
        if kind == "edu":
            out["partners"] = {k: v for k, v in (rec.get("partners") or {}).items() if k in keep}
    return _patch(analysis_id, out)


def _repair(rec: dict[str, Any], owner_id: str, edu_kind: str) -> dict[str, Any]:
    """Pair the analysis' files again (another EdU colour was chosen)."""
    files = [f for f in (store.get_owned_file(fid, owner_id) for fid in rec.get("source_ids") or rec["file_ids"]) if f]
    paired = _pairing(files, edu_kind)
    old_groups = rec.get("groups") or {}
    folders = {f["id"]: f.get("folder") or "/" for f in files}
    ids = paired.pop("file_ids")
    partners = rec.get("partners") or {}
    for fid in rec["file_ids"]:
        if fid not in ids or partners.get(fid) != paired["partners"].get(fid):
            _drop_results(rec["id"], fid)
    return {**paired, "file_ids": ids, "groups": {fid: old_groups.get(fid) or folders[fid] for fid in ids}}


def delete(analysis_id: str, owner_id: str) -> bool:
    with _ANALYSES_LOCK:
        data = _load()
        if not store._owned(data.get(analysis_id), owner_id):  # noqa: SLF001
            return False
        data.pop(analysis_id, None)
        _save(data)
    shutil.rmtree(_dir(analysis_id), ignore_errors=True)
    return True


def delete_owner(owner_id: str) -> None:
    for rec in list_analyses(owner_id):
        delete(rec["id"], owner_id)


# --- results ---------------------------------------------------------------------------------


def read_result(analysis_id: str, file_id: str) -> dict[str, Any] | None:
    try:
        return json.loads(_result_path(analysis_id, file_id).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_result(analysis_id: str, file_id: str, payload: dict[str, Any]) -> None:
    path = _result_path(analysis_id, file_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def set_deleted(analysis_id: str, file_id: str, keys: list[int]) -> dict[str, Any] | None:
    with _RESULT_LOCK:
        res = read_result(analysis_id, file_id)
        if res is None:
            return None
        known = {c["key"] for c in res.get("comets", [])}
        res["deleted"] = sorted({int(k) for k in keys if int(k) in known})
        _write_result(analysis_id, file_id, res)
        return res


# Comets added by hand: keys far above the ones the analysis numbers from 1.
MANUAL_KEY = 1_000_000
_RESULT_LOCK = RLock()


def _centre(points: list[list[float]]) -> tuple[float, float]:
    a = np.asarray(points, np.float64)
    return float(a[:, 0].mean()), float(a[:, 1].mean())


def _covered(new: dict[str, Any], old: dict[str, Any]) -> bool:
    """Whether a comet added by hand stands for `old`: most of it lies inside, or it lies on its
    centre. Then `old` (a merged blob, a duplicate) is left out."""
    from skimage.measure import points_in_poly

    mine, theirs = np.asarray(new.get("hull") or new["outline"]), np.asarray(old.get("hull") or old["outline"])
    if len(mine) < 3 or len(theirs) < 3:
        return False
    return bool(points_in_poly(theirs, mine).mean() >= 0.5 or points_in_poly([_centre(new["outline"])], theirs)[0])


def _place_manual(res: dict[str, Any], entry: dict[str, Any], key: int) -> list[int]:
    """Number a comet added by hand after the others and add it; returns the keys it replaces."""
    entry["key"] = key
    entry["num"] = max((c.get("num") or 0 for c in res["comets"]), default=0) + 1
    replaced = [c["key"] for c in res["comets"] if _covered(entry, c)]
    res["comets"].append(entry)
    return replaced


def add_comet(rec: dict[str, Any], owner_id: str, file_id: str, seed: dict[str, Any]) -> dict[str, Any]:
    """Find and measure the comet at a click (`{"point": [x, y]}`) or inside an outline
    (`{"polygon": [[x, y], ...]}`) and add it to the result, counted like the others. Comets it
    stands for are marked deleted. Raises LookupError when there is no comet there."""
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    point, polygon = seed.get("point"), seed.get("polygon")
    if polygon is not None:
        if not isinstance(polygon, list) or not 3 <= len(polygon) <= 2000:
            raise ValueError("An outline needs 3 to 2000 points.")
        seed = {"polygon": [[round(float(x), 1), round(float(y), 1)] for x, y in polygon]}
    elif isinstance(point, list) and len(point) == 2:
        seed = {"point": [round(float(point[0]), 1), round(float(point[1]), 1)]}
    else:
        raise ValueError("Give a point or an outline.")
    with _RESULT_LOCK:
        res = read_result(rec["id"], file_id)
        if not res or res.get("error"):
            raise ValueError("Analyse the image first.")
        params = comet.CometParams.from_dict(res.get("params"))
        entry = comet.manual_comet(load_planes(file_id, file_rec, cache=True), params, seed, res.get("um_per_px"))
        if entry is None:
            raise LookupError("No comet found there.")
        key = max([MANUAL_KEY, *(c["key"] + 1 for c in res["comets"] if c.get("manual"))])
        replaced = _place_manual(res, entry, key)
        res["deleted"] = sorted(set(res.get("deleted") or []) | set(replaced))
        _write_result(rec["id"], file_id, res)
    return {"result": res, "added": key, "replaced": replaced}


def file_params(rec: dict[str, Any], file_id: str) -> Any:
    raw = {**(rec.get("params") or {}), **((rec.get("overrides") or {}).get(file_id) or {})}
    return params_class(rec_type(rec)).from_dict(raw)


def set_override(analysis_id: str, owner_id: str, file_id: str, params: dict[str, Any] | None) -> dict[str, Any] | None:
    rec = get_owned(analysis_id, owner_id)
    if rec is None or file_id not in rec["file_ids"]:
        return None
    overrides = dict(rec.get("overrides") or {})
    allowed = override_keys(rec_type(rec))
    picked = {k: v for k, v in (params or {}).items() if k in allowed}
    if picked:
        overrides[file_id] = picked
    else:
        overrides.pop(file_id, None)
    return _patch(analysis_id, {"overrides": overrides})


def flag(c: dict[str, Any], deleted: set[int]) -> str:
    return "deleted" if c["key"] in deleted else c["status"]


def file_summary(res: dict[str, Any] | None) -> dict[str, Any]:
    if not res:
        return {"analyzed": False}
    if res.get("error"):
        return {"analyzed": True, "error": res["error"]}
    deleted = set(res.get("deleted") or [])
    counts = {"valid": 0, "outlier": 0, "invalid": 0, "deleted": 0}
    for c in res.get("comets", []):
        counts[flag(c, deleted)] += 1
    return {"analyzed": True, "counts": counts, "analyzed_at": res.get("analyzed_at")}


# --- running ---------------------------------------------------------------------------------


# Recently read images for previews: tuning parameters re-reads the same file many times.
_PLANES: OrderedDict[tuple[str, int, int], list[np.ndarray]] = OrderedDict()
_PLANES_LOCK = Lock()
PLANE_CACHE_PIXELS = 96_000_000


def _read_planes(file_id: str, rec: dict[str, Any]) -> list[np.ndarray]:
    source = store.source_path(file_id)
    if prepare.is_slide(rec):
        slide = ometiff.open_slide(source, file_id)
        lv = slide.levels[0]
        if lv.width * lv.height > MAX_PIXELS:
            raise ValueError("Image too large for the analysis.")
        return [ometiff.read_region(slide, 0, c, 0, 0, lv.width, lv.height) for c in range(slide.n_channels)]
    planes, _ = extract_channels(open_nd2(source))
    return planes


def load_planes(file_id: str, rec: dict[str, Any], cache: bool = False) -> list[np.ndarray]:
    """Full-resolution channels of an image (first T/Z/position). With `cache`, recently read
    images are reused (read-only arrays)."""
    if not cache:
        return _read_planes(file_id, rec)
    try:
        st = store.source_path(file_id).stat()
        key = (file_id, st.st_mtime_ns, st.st_size)
    except OSError:
        return _read_planes(file_id, rec)
    with _PLANES_LOCK:
        hit = _PLANES.get(key)
        if hit is not None:
            _PLANES.move_to_end(key)
            return hit
    planes = _read_planes(file_id, rec)
    for p in planes:
        p.setflags(write=False)
    with _PLANES_LOCK:
        for old in [k for k in _PLANES if k[0] == file_id]:
            _PLANES.pop(old, None)
        _PLANES[key] = planes
        while len(_PLANES) > 1 and sum(p.size for v in _PLANES.values() for p in v) > PLANE_CACHE_PIXELS:
            _PLANES.popitem(last=False)
    return planes


def um_per_px(file_rec: dict[str, Any]) -> float:
    return float((file_rec.get("voxel_um") or [0])[0] or 0) if file_rec.get("calibrated") is not False else 0.0


def _compute_comet_worker(
    data_dir_str: str,
    file_id: str,
    file_rec: dict[str, Any],
    params_dict: dict[str, Any],
    um: float | None,
) -> dict[str, Any]:
    """Pure-compute comet entrypoint safe for spawned worker processes."""
    data_dir = Path(data_dir_str)
    if settings.data_dir != data_dir:
        settings.data_dir = data_dir
    params = comet.CometParams.from_dict(params_dict)
    try:
        planes = load_planes(file_id, file_rec)
        res = comet.analyze(planes, params, um)
        res["error"] = None
        return res
    except Exception as exc:  # unreadable image, nothing found to threshold, …
        log.warning("Comet analysis of %s failed: %s", file_id, exc)
        return {"comets": [], "error": str(exc)}


def _finish_comet(analysis_id: str, file_id: str, file_rec: dict[str, Any], params: comet.CometParams, um: float, res: dict[str, Any]) -> None:
    with _RESULT_LOCK:
        _finish_comet_locked(analysis_id, file_id, file_rec, params, um, res)


def _finish_comet_locked(analysis_id: str, file_id: str, file_rec: dict[str, Any], params: comet.CometParams, um: float, res: dict[str, Any]) -> None:
    previous = read_result(analysis_id, file_id)
    res.update(
        {
            "file_id": file_id,
            "name": file_rec.get("name"),
            "folder": file_rec.get("folder") or "",
            "um_per_px": um or None,
            "params": params.to_dict(),
            "analyzed_at": time.time(),
            # Hand deletions survive a re-run only when nothing changed in the segmentation.
            "deleted": previous.get("deleted", [])
            if previous and comet.CometParams.from_dict(previous.get("params")).to_dict() == params.to_dict()
            else [],
        }
    )
    # Comets added by hand are found again with the new parameters, under the same keys.
    manual = [c for c in (previous or {}).get("comets", []) if c.get("manual") and c.get("seed")]
    if manual and not res.get("error"):
        planes = load_planes(file_id, file_rec)
        gone = set((previous or {}).get("deleted") or [])
        deleted = set(res["deleted"])
        for old in manual:
            entry = comet.manual_comet(planes, params, old["seed"], um or None)
            if entry is None:
                continue
            replaced = _place_manual(res, entry, old["key"])
            deleted |= set(replaced) | ({old["key"]} & gone)
        res["deleted"] = sorted(deleted)
    _write_result(analysis_id, file_id, res)
    image_cache(analysis_id, file_id).unlink(missing_ok=True)


def _run_one(analysis_id: str, owner_id: str, file_id: str) -> None:
    rec = get_owned(analysis_id, owner_id)
    file_rec = store.get_owned_file(file_id, owner_id)
    if rec is None or file_rec is None:
        return
    kind = rec_type(rec)
    if kind == "edu":
        from nd2utils import edu_results

        edu_results.run_one(rec, owner_id, file_id, file_rec)
        return
    if kind == "coloc":
        from nd2utils import coloc_results

        coloc_results.run_one(rec, file_id, file_rec)
        return
    if kind == "ihc":
        from nd2utils import ihc_results

        ihc_results.run_one(rec, file_id, file_rec)
        return
    params = file_params(rec, file_id)
    um = um_per_px(file_rec)
    res = _compute_comet_worker(str(settings.data_dir), file_id, file_rec, params.to_dict(), um or None)
    _finish_comet(analysis_id, file_id, file_rec, params, um, res)


def _worker(analysis_id: str, owner_id: str, file_ids: list[str]) -> None:
    from nd2utils import coloc_results, edu_results, ihc_results

    total = max(len(file_ids), 1)
    _patch(analysis_id, {"status": "running", "progress": 0.0})
    last_patch = time.monotonic()
    done_count = 0

    def record_progress(fraction: float | None = None) -> None:
        nonlocal last_patch
        now = time.monotonic()
        if now - last_patch >= 0.3 or done_count >= total:
            _patch(analysis_id, {"progress": round(done_count / total if fraction is None else fraction, 4)})
            last_patch = now

    def release(file_id: str) -> None:
        with _GUARD:
            _RUNNING.get(analysis_id, set()).discard(file_id)

    def halted() -> bool:
        return stopped(analysis_id) or get_owned(analysis_id, owner_id) is None

    try:
        rec = get_owned(analysis_id, owner_id)
        if rec is None:
            return
        use_pool = len(file_ids) > 1 and _WORKERS > 1
        file_recs = {fid: f for fid in file_ids if (f := store.get_owned_file(fid, owner_id)) is not None}
        if rec_type(rec) == "ihc" and ihc_results.has_slide(list(file_recs.values())):
            # Whole slides are split into tiles over the worker processes, even a single one.
            ihc_results.run_batch(rec, file_recs, _submit, worker_count, record_progress, release, halted)
        elif not use_pool:
            for file_id in file_ids:
                if halted():
                    break
                try:
                    _run_one(analysis_id, owner_id, file_id)
                finally:
                    with _GUARD:
                        _RUNNING.get(analysis_id, set()).discard(file_id)
                done_count += 1
                record_progress()
        else:
            kind = rec_type(rec)
            data_dir_str = str(settings.data_dir)
            pool = _process_pool()
            future_map: dict[Any, tuple[str, Any]] = {}
            for file_id in file_ids:
                file_rec = store.get_owned_file(file_id, owner_id)
                if file_rec is None:
                    with _GUARD:
                        _RUNNING.get(analysis_id, set()).discard(file_id)
                    done_count += 1
                    continue
                if kind == "edu":
                    job = edu_results.prepare_job(rec, owner_id, file_id, file_rec)
                    fut = pool.submit(edu_results.compute_job, data_dir_str, job)
                    future_map[fut] = (file_id, job)
                elif kind == "coloc":
                    job = coloc_results.prepare_job(rec, file_id, file_rec)
                    fut = pool.submit(coloc_results.compute_job, data_dir_str, job)
                    future_map[fut] = (file_id, job)
                elif kind == "ihc":
                    job = ihc_results.prepare_job(rec, file_id, file_rec)
                    fut = pool.submit(ihc_results.compute_job, data_dir_str, job)
                    future_map[fut] = (file_id, job)
                else:
                    params = file_params(rec, file_id)
                    um = um_per_px(file_rec)
                    fut = pool.submit(_compute_comet_worker, data_dir_str, file_id, file_rec, params.to_dict(), um or None)
                    future_map[fut] = (file_id, (file_rec, params, um))
            for fut in as_completed(future_map):
                file_id, ctx = future_map[fut]
                try:
                    if halted():
                        for pending in future_map:
                            pending.cancel()
                        break
                    res = fut.result()
                    if kind == "edu":
                        edu_results.finish_job(analysis_id, ctx, res)
                    elif kind == "coloc":
                        coloc_results.finish_job(analysis_id, ctx, res)
                    elif kind == "ihc":
                        ihc_results.finish_job(analysis_id, ctx, res)
                    else:
                        file_rec, params, um = ctx
                        _finish_comet(analysis_id, file_id, file_rec, params, um, res)
                except Exception as exc:
                    log.warning("Analysis task for %s failed: %s", file_id, exc)
                finally:
                    with _GUARD:
                        _RUNNING.get(analysis_id, set()).discard(file_id)
                done_count += 1
                record_progress()
    finally:
        with _GUARD:
            left = _RUNNING.get(analysis_id)
            if left is not None:
                left.difference_update(file_ids)
                if not left:
                    _RUNNING.pop(analysis_id, None)
            busy = bool(_RUNNING.get(analysis_id))
            halted_early = analysis_id in _STOPPED
            if not busy:
                _STOPPED.discard(analysis_id)
    if not busy and get_owned(analysis_id, owner_id) is not None:
        _patch(analysis_id, {"status": "idle", "progress": 0.0} if halted_early else {"status": "done", "progress": 1.0})


def run(analysis_id: str, owner_id: str, file_ids: list[str] | None = None) -> int:
    rec = get_owned(analysis_id, owner_id)
    if rec is None:
        return 0
    ids = [fid for fid in (file_ids or rec["file_ids"]) if fid in rec["file_ids"]]
    with _GUARD:
        running = _RUNNING.setdefault(analysis_id, set())
        ids = [fid for fid in ids if fid not in running]
        running.update(ids)
    if ids:
        _patch(analysis_id, {"status": "queued", "progress": 0.0})
        _executor().submit(_worker, analysis_id, owner_id, ids)
    return len(ids)


def preview(rec: dict[str, Any], owner_id: str, file_id: str, params: dict[str, Any] | None) -> dict[str, Any]:
    """Analyse one image with draft parameters (on top of its own) without storing anything."""
    file_rec = store.get_owned_file(file_id, owner_id)
    if file_rec is None:
        raise FileNotFoundError(file_id)
    kind = rec_type(rec)
    params = dict(params or {})
    region = params.pop("region", None)  # IHC: preview window in µm (x, y, w, h)
    image = params.pop("image", True)  # IHC: False when a slide viewer shows the pixels already
    parsed = params_class(kind).from_dict({**file_params(rec, file_id).to_dict(), **params})
    # Panning a slide asks for one view after the other. A request still waiting when a newer one
    # for the same image arrives is not worth computing: the browser has dropped it.
    slot = (rec["id"], file_id)
    with _GUARD:
        ticket = _LATEST_PREVIEW[slot] = _LATEST_PREVIEW.get(slot, 0) + 1
    with _PREVIEW:
        if _LATEST_PREVIEW.get(slot) != ticket:
            return {"file_id": file_id, "error": "superseded", "superseded": True, "preview": True}
        try:
            if kind == "edu":
                from nd2utils import edu_results

                res = edu_results.compute(rec, owner_id, file_id, file_rec, parsed, cache=True)
            elif kind == "coloc":
                from nd2utils import coloc_results

                res = coloc_results.compute_preview(rec, file_id, file_rec, parsed, cache=True)
            elif kind == "ihc":
                from nd2utils import ihc_results

                res = ihc_results.compute_preview(rec, file_id, file_rec, parsed, region=region, cache=True, image=bool(image))
            else:
                res = comet.analyze(load_planes(file_id, file_rec, cache=True), parsed, um_per_px(file_rec) or None)
            res["error"] = None
        except Exception as exc:
            log.info("Preview of %s failed: %s", file_id, exc)
            res = {"comets": [], "nuclei": [], "edu_objects": [], "global": {}, "error": str(exc)}
    res.update({"file_id": file_id, "name": file_rec.get("name"), "params": parsed.to_dict(), "preview": True, "deleted": [], "analyzed_at": None})
    return res


def reset_interrupted() -> None:
    """At startup: analyses that were running when the server stopped."""
    with _ANALYSES_LOCK:
        data = _load()
        changed = False
        for rec in data.values():
            if rec.get("status") in ("queued", "running"):
                rec["status"] = "idle"
                changed = True
        if changed:
            _save(data)


# --- statistics --------------------------------------------------------------------------------


def collect(rec: dict[str, Any], include_outliers: bool) -> list[dict[str, Any]]:
    """Counted comets (valid, plus outliers when asked; never deleted or invalid) with their
    image and group."""
    out = []
    groups = rec.get("groups") or {}
    for fid in rec["file_ids"]:
        res = read_result(rec["id"], fid)
        if not res:
            continue
        deleted = set(res.get("deleted") or [])
        for c in res.get("comets", []):
            status = flag(c, deleted)
            if status == "valid" or (include_outliers and status == "outlier"):
                out.append({"group": groups.get(fid, "/"), "file_id": fid, "name": res.get("name"), "num": c.get("num"), "metrics": c["metrics"]})
    return out


def summary(rec: dict[str, Any], include_outliers: bool = False, scope: str = "global") -> dict[str, Any]:
    kind = rec_type(rec)
    if kind == "edu":
        from nd2utils import edu_results

        return edu_results.summary(rec)
    if kind == "coloc":
        from nd2utils import coloc_results

        return coloc_results.summary(rec, scope=scope)
    if kind == "ihc":
        from nd2utils import ihc_results

        return ihc_results.summary(rec)
    return comet_summary(rec, include_outliers)


def comet_summary(rec: dict[str, Any], include_outliers: bool) -> dict[str, Any]:
    rows = collect(rec, include_outliers)
    order = list(dict.fromkeys((rec.get("groups") or {}).get(fid, "/") for fid in rec["file_ids"]))
    groups = []
    for label in order:
        members = [r for r in rows if r["group"] == label]
        groups.append(
            {
                "group": label,
                "metrics": {m: comet.describe([r["metrics"].get(m) for r in members]) for m in KEY_METRICS},
                # Raw values for the plots (per metric, in comet order).
                "values": {m: [round(r["metrics"].get(m, 0.0), 3) for r in members] for m in KEY_METRICS[:3]},
            }
        )
    return {"groups": groups, "total": len(rows), "include_outliers": include_outliers}


# --- images and export -----------------------------------------------------------------------------


def image_cache(analysis_id: str, file_id: str) -> Path:
    return _dir(analysis_id) / f"{file_id}.png"


def analysis_image(analysis_id: str, owner_id: str, file_id: str, role: str | None = None, channel: int | None = None) -> bytes:
    """The analysed 8-bit channel as PNG (what the overlay coordinates refer to). EdU analyses
    have two: role "nucleus" and "edu". A comet `channel` picks that channel (previews)."""
    rec = get_owned(analysis_id, owner_id)
    if rec is not None:
        kind = rec_type(rec)
        if kind == "edu":
            from nd2utils import edu_results

            return edu_results.channel_png(rec, owner_id, file_id, "edu" if role == "edu" else "nucleus")
        if kind == "coloc":
            from nd2utils import coloc_results

            return coloc_results.channel_png(rec, owner_id, file_id, 0 if channel is None else channel)
        if kind == "ihc":
            from nd2utils import ihc_results

            # `channel` doubles as the longest side in px for the overview.
            return ihc_results.image_png(rec, owner_id, file_id, overlay=role == "overlay", max_side=channel or 2048)
    path = image_cache(analysis_id, file_id) if channel is None else _dir(analysis_id) / f"{file_id}.c{int(channel)}.png"
    try:
        return path.read_bytes()
    except OSError:
        pass
    rec = get_owned(analysis_id, owner_id)
    file_rec = store.get_owned_file(file_id, owner_id)
    if rec is None or file_rec is None:
        raise FileNotFoundError(file_id)
    from PIL import Image

    params = file_params(rec, file_id)
    gray, _ = comet.to_gray8(load_planes(file_id, file_rec, cache=True), params.channel if channel is None else channel)
    buf = io.BytesIO()
    Image.fromarray(gray, "L").save(buf, format="PNG", optimize=False)
    body = buf.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return body


_COLORS = {"valid": (239, 68, 68), "outlier": (249, 115, 22), "invalid": (148, 163, 184), "deleted": (100, 116, 139)}


def overlay_png(analysis_id: str, owner_id: str, file_id: str) -> bytes | None:
    from PIL import Image, ImageDraw

    from nd2utils.render import _font

    res = read_result(analysis_id, file_id)
    if not res or res.get("error"):
        return None
    gray = Image.open(io.BytesIO(analysis_image(analysis_id, owner_id, file_id))).convert("RGB")
    draw = ImageDraw.Draw(gray)
    deleted = set(res.get("deleted") or [])
    font = _font(max(14, gray.width // 60))
    line = max(1, gray.width // 600)
    for c in res.get("comets", []):
        status = flag(c, deleted)
        color = _COLORS[status]
        pts = [tuple(p) for p in (c.get("hull") or c.get("outline") or [])]
        if len(pts) > 2:
            draw.line(pts + [pts[0]], fill=color, width=line)
        head = c.get("head")
        if head and status != "invalid":
            r = head["r"]
            draw.ellipse([head["cx"] - r, head["cy"] - r, head["cx"] + r, head["cy"] + r], outline=color, width=line)
        if c.get("num") and pts:
            x = max(p[0] for p in pts)
            y = min(p[1] for p in pts)
            draw.text((x + 3, y), str(c["num"]), fill=color, font=font)
    buf = io.BytesIO()
    gray.save(buf, format="PNG")
    return buf.getvalue()


def _csv_bytes(rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM: Excel opens UTF-8 correctly


def export_archive(analysis_id: str, owner_id: str, dest: Path, progress=None) -> None:
    rec = get_owned(analysis_id, owner_id)
    if rec is None:
        raise FileNotFoundError(analysis_id)
    kind = rec_type(rec)
    if kind == "edu":
        from nd2utils import edu_results

        edu_results.export_archive(rec, owner_id, dest, progress)
        return
    if kind == "coloc":
        from nd2utils import coloc_results

        coloc_results.export_archive(rec, owner_id, dest, progress)
        return
    if kind == "ihc":
        from nd2utils import ihc_results

        ihc_results.export_archive(rec, owner_id, dest, progress)
        return
    groups = rec.get("groups") or {}
    calibrated = False
    rows: list[list[Any]] = []
    results = []
    for fid in rec["file_ids"]:
        res = read_result(analysis_id, fid)
        if res and not res.get("error"):
            results.append((fid, res))
            calibrated = calibrated or bool(res.get("um_per_px"))
    extra = ["CometLength_um", "HeadLength_um", "TailLength_um", "CometArea_um2", "TailMoment_um", "OliveMoment_um"] if calibrated else []
    rows.append(["Group", "FileName", "Num", "Flag", *comet.METRICS, *extra, "Source"])
    for fid, res in results:
        deleted = set(res.get("deleted") or [])
        for c in res.get("comets", []):
            status = flag(c, deleted)
            if c["status"] == "invalid":  # not measured, also when deleted (replaced by a hand-drawn one)
                continue
            m = c["metrics"]
            rows.append([groups.get(fid, "/"), res.get("name"), c.get("num"), {"valid": "normal"}.get(status, status), *(m.get(k) for k in comet.METRICS), *(m.get(k, "") for k in extra),
                         "manual" if c.get("manual") else "auto"])
    summary_rows: list[list[Any]] = [["Group", "Comets", "Metric", "n", "Mean", "SD", "SEM", "Median", "Min", "Max"]]
    for include in (False, True):
        for g in comet_summary(rec, include)["groups"]:
            for metric, st in g["metrics"].items():
                summary_rows.append([g["group"], "normal+outlier" if include else "normal", metric, st["n"], st["mean"], st["sd"], st["sem"], st["median"], st["min"], st["max"]])
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("comets.csv", _csv_bytes(rows))
        zf.writestr("summary.csv", _csv_bytes(summary_rows))
        params = {"params": rec.get("params"), "overrides": rec.get("overrides"), "groups": groups}
        zf.writestr("parameters.json", json.dumps(params, ensure_ascii=False, indent=2))
        if results:
            workers = min(len(results), max(2, _WORKERS))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="comet-overlay") as pool:
                rendered = pool.map(lambda item: (item[0], item[1], overlay_png(analysis_id, owner_id, item[0])), results)
                for i, (fid, res, png) in enumerate(rendered):
                    if png:
                        stem = Path(str(res.get("name") or fid)).stem
                        folder = groups.get(fid, "/").strip("/").replace("/", "_") or "root"
                        zf.writestr(f"overlays/{folder}/{stem}_comets.png", png, compress_type=zipfile.ZIP_STORED)
                    if progress:
                        progress((i + 1) / max(len(results), 1))
