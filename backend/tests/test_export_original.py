from __future__ import annotations

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import tifffile

from conftest import wait_job
from test_lif import make_lif


def _make_ome_tiff(path: Path, shape: tuple[int, int, int] = (2, 48, 64)) -> bytes:
    rng = np.random.default_rng(7)
    arr = rng.integers(0, 4096, size=shape, dtype=np.uint16)
    tifffile.imwrite(
        path,
        arr,
        photometric="minisblack",
        ome=True,
        metadata={
            "axes": "CYX",
            "Channel": {"Name": ["DAPI", "GFP"]},
            "PhysicalSizeX": 0.5,
            "PhysicalSizeXUnit": "µm",
            "PhysicalSizeY": 0.5,
            "PhysicalSizeYUnit": "µm",
        },
    )
    return path.read_bytes()


def _upload(client, path: Path, folder: str = "") -> dict:
    r = client.post(
        "/api/files",
        params={"folder": folder},
        files={"file": (path.name, path.read_bytes(), "application/octet-stream")},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_export_original_single_nd2_and_direct_download(client, sample_files):
    sample = sample_files[0]
    raw_bytes = sample.read_bytes()
    uploaded = _upload(client, sample, folder="ExpA")
    file_id = uploaded["id"]

    # Direct single-file download endpoint returns exact uploaded bytes and filename.
    dl = client.get(f"/api/files/{file_id}/download")
    assert dl.status_code == 200
    assert dl.content == raw_bytes
    assert sample.name in dl.headers.get("content-disposition", "")

    # Export job with format="original" for 1 file returns the exact original file (no zip).
    resp = client.post("/api/export", json={"file_ids": [file_id], "format": "original"})
    assert resp.status_code == 200, resp.text
    job = wait_job(client, resp.json()["id"])
    assert job["status"] == "done", job
    assert job["download_name"] == sample.name

    job_dl = client.get(f"/api/jobs/{job['id']}/download")
    assert job_dl.status_code == 200
    assert job_dl.content == raw_bytes

    # Deleting the export job must NOT remove or corrupt the uploaded source file.
    del_resp = client.delete(f"/api/jobs/{job['id']}")
    assert del_resp.status_code == 200
    dl_after = client.get(f"/api/files/{file_id}/download")
    assert dl_after.status_code == 200
    assert dl_after.content == raw_bytes


def test_export_original_slide_and_inplace_cropped_slide(client, tmp_path):
    slide_path = tmp_path / "sample_slide.ome.tiff"
    raw_bytes = _make_ome_tiff(slide_path)
    uploaded = _upload(client, slide_path, folder="Slides")
    file_id = uploaded["id"]

    # Export via /api/export format="original" works for slides too (returns exact file, not zip).
    resp = client.post("/api/export", json={"file_ids": [file_id], "format": "original"})
    assert resp.status_code == 200, resp.text
    job = wait_job(client, resp.json()["id"])
    assert job["status"] == "done", job
    assert job["download_name"] == "sample_slide.ome.tiff"
    assert client.get(f"/api/jobs/{job['id']}/download").content == raw_bytes

    # Export via /api/files/{id}/slide/export format="original" also returns exact original bytes.
    sresp = client.post(f"/api/files/{file_id}/slide/export", json={"format": "original"})
    assert sresp.status_code == 200, sresp.text
    sjob = wait_job(client, sresp.json()["id"])
    assert sjob["status"] == "done", sjob
    assert sjob["download_name"] == "sample_slide.ome.tiff"
    assert client.get(f"/api/jobs/{sjob['id']}/download").content == raw_bytes

    # After an in-place crop, original export STILL returns the originally uploaded bytes.
    crop_resp = client.post(
        f"/api/files/{file_id}/crop",
        json={"x": 4, "y": 4, "w": 32, "h": 32, "mode": "inplace"},
    )
    assert crop_resp.status_code == 200, crop_resp.text
    assert client.get(f"/api/files/{file_id}/download").content == raw_bytes


def test_export_original_multiple_files_and_folder_structure(client, tmp_path, sample_files):
    nd2_path = sample_files[0]
    nd2_bytes = nd2_path.read_bytes()
    tif_path = tmp_path / "field_01.ome.tif"
    tif_bytes = _make_ome_tiff(tif_path)

    _upload(client, nd2_path, folder="Batch/Sub1")
    _upload(client, tif_path, folder="Batch/Sub2")

    # Export folder with mixed ND2 + OME-TIFF preserves folder hierarchy and exact bytes.
    resp = client.post("/api/export", json={"folders": ["Batch"], "format": "original"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["file_count"] == 2
    job = wait_job(client, resp.json()["id"])
    assert job["status"] == "done", job
    assert job["download_name"].endswith(".zip")

    zbytes = client.get(f"/api/jobs/{job['id']}/download").content
    with ZipFile(BytesIO(zbytes)) as zf:
        names = set(zf.namelist())
        assert names == {f"Batch/Sub1/{nd2_path.name}", "Batch/Sub2/field_01.ome.tif"}
        assert zf.read(f"Batch/Sub1/{nd2_path.name}") == nd2_bytes
        assert zf.read("Batch/Sub2/field_01.ome.tif") == tif_bytes

    # With flat_structure=True, files sit at the zip root.
    flat_resp = client.post(
        "/api/export",
        json={"folders": ["Batch"], "format": "original", "flat_structure": True},
    )
    assert flat_resp.status_code == 200, flat_resp.text
    flat_job = wait_job(client, flat_resp.json()["id"])
    assert flat_job["status"] == "done", flat_job
    flat_zbytes = client.get(f"/api/jobs/{flat_job['id']}/download").content
    with ZipFile(BytesIO(flat_zbytes)) as zf:
        assert set(zf.namelist()) == {nd2_path.name, "field_01.ome.tif"}
        assert zf.read(nd2_path.name) == nd2_bytes
        assert zf.read("field_01.ome.tif") == tif_bytes


def test_export_original_lif_deduplicates_project_file(client, tmp_path):
    lif_path = tmp_path / "DemoProject.lif"
    make_lif(lif_path)
    lif_bytes = lif_path.read_bytes()

    uploaded = _upload(client, lif_path, folder="Leica")
    assert uploaded["imported"]["count"] == 2

    # Direct download of any image from the LIF returns the original .lif project.
    dl = client.get(f"/api/files/{uploaded['id']}/download")
    assert dl.status_code == 200
    assert dl.content == lif_bytes
    assert "DemoProject.lif" in dl.headers.get("content-disposition", "")

    # Exporting the whole folder containing both LIF images deduplicates to 1 .lif file (no zip!).
    resp = client.post("/api/export", json={"folders": ["Leica"], "format": "original"})
    assert resp.status_code == 200, resp.text
    job = wait_job(client, resp.json()["id"])
    assert job["status"] == "done", job
    assert job["download_name"] == "DemoProject.lif"
    assert client.get(f"/api/jobs/{job['id']}/download").content == lif_bytes

    # Exporting a folder with LIF + another TIFF places DemoProject.lif in its uploaded folder.
    tif_path = tmp_path / "extra.tiff"
    tif_bytes = _make_ome_tiff(tif_path)
    _upload(client, tif_path, folder="Leica")

    mixed_resp = client.post("/api/export", json={"folders": ["Leica"], "format": "original"})
    assert mixed_resp.status_code == 200, mixed_resp.text
    mixed_job = wait_job(client, mixed_resp.json()["id"])
    assert mixed_job["status"] == "done", mixed_job
    assert mixed_job["download_name"].endswith(".zip")
    with ZipFile(BytesIO(client.get(f"/api/jobs/{mixed_job['id']}/download").content)) as zf:
        assert set(zf.namelist()) == {"Leica/DemoProject.lif", "Leica/extra.tiff"}
        assert zf.read("Leica/DemoProject.lif") == lif_bytes
        assert zf.read("Leica/extra.tiff") == tif_bytes
