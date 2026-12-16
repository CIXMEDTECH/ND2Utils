"""Whole slides: tiles over worker processes, stopping, and the data the browser scores with."""
import base64
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future

import numpy as np
import pytest
import tifffile

from nd2utils import analyses, ihc, ihc_results, prepare, store

H = np.array([0.650, 0.704, 0.286])
D = np.array([0.268, 0.570, 0.776])


@pytest.fixture
def slide(client, tmp_path):
    """RGB pyramid with ~500 nuclei of known staining on glass, uploaded."""
    rng = np.random.default_rng(3)
    od = np.zeros((1400, 1800, 3), np.float32)
    od[200:1200, 200:1600] = 0.1 * H
    yy, xx = np.mgrid[-9:10, -9:10]
    disk = yy**2 + xx**2 < 81
    for i, (y, x) in enumerate((y, x) for y in range(230, 1180, 44) for x in range(230, 1580, 44)):
        od[y - 9 : y + 10, x - 9 : x + 10][disk] = 0.5 * H + (0.0, 0.3, 0.5, 0.8)[i % 4] * D
    img = (240 * 10**-od + rng.normal(0, 2, od.shape)).clip(0, 255).astype(np.uint8)
    path = tmp_path / "slide.ome.tif"
    with tifffile.TiffWriter(path, ome=True) as tif:
        meta = {"axes": "YXS", "PhysicalSizeX": 0.5, "PhysicalSizeY": 0.5, "PhysicalSizeXUnit": "µm", "PhysicalSizeYUnit": "µm"}
        tif.write(img, tile=(256, 256), photometric="rgb", subifds=1, metadata=meta)
        tif.write(img[::4, ::4], tile=(256, 256), photometric="rgb", subfiletype=1)
    with path.open("rb") as fh:
        rec = client.post("/api/files", files={"file": (path.name, fh, "image/tiff")}).json()
    prepare.wait_idle()
    return rec


def _create(client, file, **params):
    body = {"type": "ihc", "file_ids": [file["id"]], "params": {"tile_px": 512, "tissue_od": 0.05, **params}, "run": False}
    return client.post("/api/analyses", json=body).json()["id"]


def _wait(client, aid, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        rec = client.get(f"/api/analyses/{aid}").json()
        if rec["status"] in ("done", "idle"):
            return rec
        time.sleep(0.05)
    raise AssertionError(rec)


def _array(b64, dtype):
    return np.frombuffer(base64.b64decode(b64), dtype)


def test_tiled_run_equals_single_process(client, slide):
    aid = _create(client, slide)
    assert client.post(f"/api/analyses/{aid}/run", json={}).json()["queued"] == 1
    rec = _wait(client, aid)
    assert rec["status"] == "done" and not rec["files"][0].get("error"), rec
    params = ihc.IhcParams.from_dict(rec["params"])
    file_rec = store.get_owned_file(slide["id"], client.code_id)
    src = ihc_results.open_source(slide["id"], file_rec, params)
    assert len(ihc.plan_tiles(src, params).tiles) > 4
    expected = ihc.analyze(src, params)
    res = client.get(f"/api/analyses/{aid}/results/{slide['id']}").json()
    assert res["hists"] == expected["hist"] and res["pixel_hist"] == expected["pixel_hist"]
    assert res["summary"]["n_cells"] > 600
    stored = ihc_results.load_cells(aid, slide["id"])
    for key in ihc.CELL_KEYS:
        assert np.array_equal(stored[key], expected["cells"][key], equal_nan=True), key

    # The overview map holds every occupied pixel with its strongest cell, strongest last.
    cm = client.get(f"/api/analyses/{aid}/ihc/cell-map/{slide['id']}?compartment=cytoplasm").json()
    at, bins = _array(cm["at"], "<u4"), _array(cm["bins"], "<u2")
    assert (cm["width"], cm["height"]) == (1800, 1400) and len(at) == len(bins) == len(np.unique(at))
    assert (np.diff(bins.astype(int)) >= 0).all()
    assert bins.max() == ihc.bins(stored["cytoplasm"]).max()


def test_preview_carries_everything_needed_to_score(client, slide):
    aid = _create(client, slide)
    body = {"file_id": slide["id"], "params": {"region": [100, 100, 250, 250]}}
    pv = client.post(f"/api/analyses/{aid}/preview", json=body).json()
    assert pv["error"] is None and pv["image"].startswith("data:image/jpeg;base64,")
    bins = _array(pv["bins"]["nucleus"], "<u2")
    assert np.bincount(bins, minlength=ihc.N_BINS).tolist() == pv["hists"]["nucleus"]
    for part in ("nuclei", "outlines"):
        at, cells = np.cumsum(_array(pv[part]["gaps"], "<u4")), _array(pv[part]["cells"], "<u4")
        assert len(at) == len(cells) > 0 and at.max() < pv["width"] * pv["height"] and (np.diff(at) > 0).all()
        assert set(np.unique(cells)) <= set(range(len(bins)))


def test_tissue_outline_and_automatic_threshold(client, slide):
    aid = _create(client, slide, tissue_od=0)
    url = f"/api/analyses/{aid}/ihc/tissue/{slide['id']}"
    auto = client.get(url).json()
    assert auto["auto"] and auto["found"] and (auto["width"], auto["height"]) == (1800, 1400)
    assert auto["area_mm2"] == pytest.approx(0.35, rel=0.06)  # 1400 x 1000 px of 0.5 um
    at = np.cumsum(_array(auto["gaps"], "<u4")).astype(int)
    rows, cols = at // 1800, at % 1800
    assert abs(rows.min() - 200) < 12 and abs(rows.max() - 1200) < 12 and abs(cols.min() - 200) < 12 and abs(cols.max() - 1600) < 12
    # Settings not saved yet
    fixed = client.get(url, params={"tissue_od": 2.5}).json()
    assert not fixed["auto"] and not fixed["found"] and fixed["gaps"] == ""
    # The run uses and stores the same threshold; the preview reports it as well.
    client.post(f"/api/analyses/{aid}/run", json={})
    _wait(client, aid)
    res = client.get(f"/api/analyses/{aid}/results/{slide['id']}").json()
    assert res["tissue_od"] == auto["tissue_od"] and not res["needs_rerun"]
    assert res["summary"]["tissue_area_mm2"] == pytest.approx(auto["area_mm2"], rel=0.01)
    pv = client.post(f"/api/analyses/{aid}/preview", json={"file_id": slide["id"], "params": {"region": [0, 0, 200, 200]}}).json()
    assert pv["tissue_od"] == auto["tissue_od"]
    assert pv["tissue_area_mm2"] == pytest.approx(0.01, rel=0.1)  # the tissue corner only


def test_stop_keeps_no_partial_result(client, slide, monkeypatch):
    aid = _create(client, slide)
    started = threading.Event()
    submitted = []

    def submit(fn, *args):
        fut = Future()
        submitted.append(fn)
        if fn is ihc_results.plan_job:
            fut.set_result(fn(*args))
        else:  # tiles never finish: the run can only end by stopping
            started.set()
        return fut

    monkeypatch.setattr(analyses, "_submit", submit)
    assert client.post(f"/api/analyses/{aid}/stop", json={}).json() == {"stopping": False}
    client.post(f"/api/analyses/{aid}/run", json={})
    assert started.wait(30)
    assert client.post(f"/api/analyses/{aid}/stop", json={}).json() == {"stopping": True}
    rec = _wait(client, aid, 10)
    assert rec["status"] == "idle" and rec["files"][0]["analyzed"] is False
    assert submitted.count(ihc_results.tile_job) <= analyses.worker_count() * 2  # only a few handed out

    monkeypatch.undo()
    client.post(f"/api/analyses/{aid}/run", json={})
    assert _wait(client, aid)["status"] == "done"


def test_failed_tile_is_reported(client, slide, monkeypatch):
    aid = _create(client, slide)

    def submit(fn, *args):
        fut = Future()
        if fn is ihc_results.plan_job:
            fut.set_result(fn(*args))
        else:
            fut.set_exception(RuntimeError("tile unreadable"))
        return fut

    monkeypatch.setattr(analyses, "_submit", submit)
    client.post(f"/api/analyses/{aid}/run", json={})
    rec = _wait(client, aid)
    assert rec["status"] == "done" and rec["files"][0]["error"] == "tile unreadable"


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_workers_end_with_the_server(tmp_path):
    """The server killed by a signal (how uvicorn ends, too) must not leave workers behind."""
    # The PID goes through a file: a worker left behind would keep a pipe open and block the test.
    code = (
        "import os, pathlib, signal, sys, time\n"
        "from nd2utils import analyses\n"
        "if __name__ == '__main__':\n"
        "    pathlib.Path(sys.argv[1]).write_text(str(analyses._submit(os.getpid).result()))\n"
        "    analyses._submit(time.sleep, 60)\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code, str(tmp_path / "pid")], timeout=60,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert proc.returncode == -signal.SIGTERM
    worker = int((tmp_path / "pid").read_text())
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            os.kill(worker, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(worker, signal.SIGKILL)
    pytest.fail("the worker process outlived the server")
