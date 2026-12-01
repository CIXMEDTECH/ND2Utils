from __future__ import annotations

import gzip
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest
import tifffile
from comet_synth import SPECS, comet_image
from edu_synth import edu_field

from nd2utils import ometiff, perf, prepare, store
from nd2utils.config import settings


def _upload_bytes(client, name: str, data: bytes, folder: str = "") -> dict:
    r = client.post(
        "/api/files",
        params={"folder": folder},
        files={"file": (name, data, "application/octet-stream")},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _upload_array(client, tmp_path: Path, name: str, array: np.ndarray, folder: str = "") -> dict:
    path = tmp_path / name
    tifffile.imwrite(path, array)
    return _upload_bytes(client, name, path.read_bytes(), folder=folder)


def _wait_analysis(client, aid: str, timeout: float = 60.0) -> dict:
    end = time.time() + timeout
    rec = {}
    while time.time() < end:
        rec = client.get(f"/api/analyses/{aid}").json()
        if rec["status"] in ("done", "error"):
            return rec
        time.sleep(0.1)
    raise AssertionError(f"analysis timeout: {rec}")


def test_perf_recommended_scales_with_16c32g_and_endpoint(admin, client, monkeypatch):
    monkeypatch.setattr(perf, "_container_cpu_count", lambda: 16)
    monkeypatch.setattr(perf, "_container_memory", lambda: (32 * 1024**3, 28 * 1024**3))

    rec = perf.recommended()
    assert rec["analysis_workers"] >= 6
    assert rec["prepare_workers"] >= 6
    assert rec["tile_cache_mb"] >= 2048

    try:
        # Non-admin cannot invoke admin performance endpoint.
        assert client.post("/api/admin/performance/recommended").status_code == 403

        r = admin.post("/api/admin/performance/recommended")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["values"]["analysis_workers"] == rec["analysis_workers"]
        assert body["values"]["prepare_workers"] == rec["prepare_workers"]
        assert body["values"]["tile_cache_mb"] == rec["tile_cache_mb"]
        assert body["status"]["recommended"]["analysis_workers"] == rec["analysis_workers"]
    finally:
        admin.post("/api/admin/performance/reset")


def test_multiprocess_comet_and_edu_batch_analysis(admin, client, tmp_path):
    admin.put("/api/admin/performance", json={"analysis_workers": 2})
    try:
        # Batch Comet assay across 3 synthetic images
        img, _ = comet_image(SPECS, tail="right")
        comet_ids = [_upload_array(client, tmp_path, f"comet_{i}.tif", img, "batch/ctrl")["id"] for i in range(3)]
        aid = client.post("/api/analyses", json={"name": "mp-comet", "file_ids": comet_ids}).json()["id"]
        rec = _wait_analysis(client, aid)
        assert rec["status"] == "done", rec
        assert len(rec["files"]) == 3
        for item in rec["files"]:
            assert item["counts"]["valid"] + item["counts"]["outlier"] == len(SPECS)

        # Batch EdU assay across 2 paired fields (4 TIFFs)
        dapi, edu_img, truth = edu_field()
        for i in range(2):
            _upload_array(client, tmp_path, f"f{i}_DAPI.tif", dapi, "batch/edu")
            _upload_array(client, tmp_path, f"f{i}_GFP.tif", edu_img, "batch/edu")
        edu_rec = client.post("/api/analyses", json={"type": "edu", "folders": ["batch/edu"]}).json()
        edu_done = _wait_analysis(client, edu_rec["id"])
        assert edu_done["status"] == "done", edu_done
        assert len(edu_done["files"]) == 2
        for item in edu_done["files"]:
            assert abs(item["counts"]["nuclei"] - truth["nuclei"]) <= 2
            assert abs(item["counts"]["positive"] - truth["positive"]) <= 1
    finally:
        admin.post("/api/admin/performance/reset")


def test_files_etag_304_gzip_and_wire_gzip_not_double_compressed(client, tmp_path):
    # Upload enough files so /api/files JSON exceeds GZip minimum_size (1024 B)
    arr = np.zeros((32, 32), dtype=np.uint8)
    uploaded = []
    for i in range(10):
        uploaded.append(_upload_array(client, tmp_path, f"sample_long_filename_{i:02d}.tif", arr, "gzip_test"))
    prepare.wait_idle()

    r1 = client.get("/api/files", headers={"Accept-Encoding": "gzip"})
    assert r1.status_code == 200
    assert "etag" in r1.headers
    assert r1.headers.get("content-encoding") == "gzip"
    etag = r1.headers["etag"]

    r2 = client.get("/api/files", headers={"If-None-Match": etag, "Accept-Encoding": "gzip"})
    assert r2.status_code == 304

    # Binary pre-gzipped display payload must NOT get double-compressed by GZipMiddleware.
    fid = uploaded[0]["id"]
    disp = client.get(f"/api/files/{fid}/display", params={"wire": "gzip"}, headers={"Accept-Encoding": "gzip"})
    assert disp.status_code == 200
    assert "content-encoding" not in disp.headers
    assert gzip.decompress(disp.content)[:4] == b"ND2P"


def test_delete_folder_uses_single_index_save(client, tmp_path, monkeypatch):
    arr = np.zeros((32, 32), dtype=np.uint8)
    for i in range(5):
        _upload_array(client, tmp_path, f"f_{i}.tif", arr, "to_delete/sub")
    prepare.wait_idle()

    me = client.get("/api/auth/me").json()["user"]["id"]
    save_calls = 0
    orig_save = store.save_index

    def tracked_save(index):
        nonlocal save_calls
        save_calls += 1
        return orig_save(index)

    monkeypatch.setattr(store, "save_index", tracked_save)
    deleted = store.delete_folder(me, "to_delete")
    assert len(deleted) == 5
    assert save_calls == 1


def test_prepare_pregenerates_thumb_and_flushes_on_wait_idle(client, tmp_path):
    data = np.random.default_rng(7).integers(0, 4000, (2, 128, 128), dtype=np.uint16)
    path = tmp_path / "slide_thumb.ome.tif"
    tifffile.imwrite(path, data, ome=True, metadata={"axes": "CYX", "Channel": {"Name": ["DAPI", "GFP"]}})
    rec = _upload_bytes(client, path.name, path.read_bytes(), folder="thumbs")
    fid = rec["id"]

    prepare.wait_idle()

    thumb_path = settings.cache_dir / fid / "thumb.jpg"
    assert thumb_path.is_file()
    assert thumb_path.read_bytes()[:2] == b"\xff\xd8"

    listed = next(f for f in client.get("/api/files").json()["files"] if f["id"] == fid)
    assert listed["prepare"] == "ready"
    assert listed["prepared_at"] is not None


def test_concurrent_ometiff_tile_reads_with_aggressive_eviction(tmp_path):
    rng = np.random.default_rng(11)
    paths = []
    for idx in range(3):
        p = tmp_path / f"s_{idx}.ome.tif"
        data = rng.integers(0, 2000, (2, 512, 512), dtype=np.uint16)
        with tifffile.TiffWriter(p, ome=True) as tif:
            tif.write(data, tile=(128, 128), photometric="minisblack", metadata={"axes": "CYX"})
        paths.append(p)

    prev_limit = ometiff._MAX_OPEN
    ometiff.set_limits(max_open=1)
    try:
        def worker(i: int) -> None:
            p = paths[i % len(paths)]
            s = ometiff.open_slide(p, f"k{i % len(paths)}")
            for ch in (0, 1):
                region = ometiff.read_region(s, level=0, channel=ch, x=0, y=0, w=512, h=512)
                assert region.shape == (512, 512)

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(worker, i) for i in range(40)]
            for fut in futs:
                fut.result()
    finally:
        ometiff.set_limits(max_open=prev_limit)
        for p in paths:
            ometiff.close_slide(p)
