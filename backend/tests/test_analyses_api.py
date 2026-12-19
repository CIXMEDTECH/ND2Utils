from __future__ import annotations

import math
import time
from io import BytesIO
from zipfile import ZipFile

import tifffile
from comet_synth import SPECS, comet_image
from conftest import wait_job


def _upload_tiff(client, tmp_path, name="comets.tif", tail="right"):
    img, _ = comet_image(SPECS, tail=tail)
    path = tmp_path / name
    tifffile.imwrite(path, img)
    with path.open("rb") as fh:
        r = client.post("/api/files", params={"folder": "assay/ctrl"}, files={"file": (name, fh)})
    assert r.status_code == 200, r.text
    return r.json()


def _wait(client, analysis_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        rec = client.get(f"/api/analyses/{analysis_id}").json()
        if rec["status"] == "done":
            return rec
        time.sleep(0.1)
    raise AssertionError(rec)


def test_comet_analysis_end_to_end(client, tmp_path):
    f = _upload_tiff(client, tmp_path)
    r = client.post("/api/analyses", json={"name": "ctrl vs dox", "file_ids": [f["id"]]})
    assert r.status_code == 200, r.text
    aid = r.json()["id"]
    rec = _wait(client, aid)
    item = rec["files"][0]
    assert item["group"] == "assay/ctrl" and item["counts"]["valid"] + item["counts"]["outlier"] == len(SPECS)

    res = client.get(f"/api/analyses/{aid}/results/{f['id']}").json()
    counted = [c for c in res["comets"] if c["status"] != "invalid"]
    assert len(counted) == len(SPECS)
    assert client.get(f"/api/analyses/{aid}/image/{f['id']}").headers["content-type"] == "image/png"

    # Delete one comet by hand: it leaves the statistics, not the result.
    victim = counted[0]["key"]
    client.patch(f"/api/analyses/{aid}/results/{f['id']}", json={"deleted": [victim]})
    stats = client.get(f"/api/analyses/{aid}/summary", params={"include_outliers": True}).json()
    assert stats["total"] == len(SPECS) - 1
    group = stats["groups"][0]
    assert group["group"] == "assay/ctrl" and group["metrics"]["TailDNAPercent"]["n"] == len(SPECS) - 1

    # Regroup and rename.
    rec = client.patch(f"/api/analyses/{aid}", json={"groups": {f["id"]: "Control"}, "name": "Exp 1"}).json()
    assert rec["files"][0]["group"] == "Control" and rec["name"] == "Exp 1"

    job = wait_job(client, client.post(f"/api/analyses/{aid}/export").json()["id"])
    assert job["status"] == "done", job
    zf = ZipFile(BytesIO(client.get(f"/api/jobs/{job['id']}/download").content))
    names = zf.namelist()
    assert "comets.csv" in names and "summary.csv" in names and any(n.startswith("overlays/") for n in names)
    rows = zf.read("comets.csv").decode("utf-8-sig").splitlines()
    assert rows[0].startswith("Group,FileName,Num,Flag,CometArea")
    assert sum(1 for row in rows[1:] if ",deleted," in row) == 1

    assert client.delete(f"/api/analyses/{aid}").status_code == 200
    assert client.get(f"/api/analyses/{aid}").status_code == 404


def test_comets_added_by_hand(client, tmp_path):
    from test_comet import _with_trouble

    path = tmp_path / "trouble.tif"
    tifffile.imwrite(path, _with_trouble())
    with path.open("rb") as fh:
        f = client.post("/api/files", params={"folder": "assay/ctrl"}, files={"file": ("trouble.tif", fh)}).json()
    aid = client.post("/api/analyses", json={"file_ids": [f["id"]]}).json()["id"]
    _wait(client, aid)
    url = f"/api/analyses/{aid}/results/{f['id']}"
    total = lambda: client.get(f"/api/analyses/{aid}/summary", params={"include_outliers": True}).json()["total"]
    before = total()

    assert client.patch(url, json={"add_comet": {"point": [30, 700]}}).status_code == 422  # glass
    faint = client.patch(url, json={"add_comet": {"point": [640, 400]}}).json()
    assert faint["added"] >= 1_000_000 and faint["replaced"] == [] and total() == before + 1
    split = [client.patch(url, json={"add_comet": {"polygon": poly}}).json() for poly in (
        [[268, 300], [430, 300], [430, 352], [268, 352]], [[286, 352], [450, 352], [450, 410], [286, 410]])]
    blob = split[0]["replaced"]
    assert len(blob) == 1 and split[1]["added"] == split[0]["added"] + 1
    res = client.get(url).json()
    assert blob[0] in res["deleted"] and total() == before + 3
    added = [c for c in res["comets"] if c.get("manual")]
    assert [c["num"] for c in added] == sorted(c["num"] for c in added) and all(c["metrics"] for c in added)

    # Deleting one by hand works as for the others; a re-run finds them again under the same keys.
    client.patch(url, json={"deleted": [*res["deleted"], faint["added"]]})
    client.patch(f"/api/analyses/{aid}", json={"params": {"threshold_offset": 1}})
    client.post(f"/api/analyses/{aid}/run", json={})
    time.sleep(0.2)
    _wait(client, aid)
    again = client.get(url).json()
    assert sorted(c["key"] for c in again["comets"] if c.get("manual")) == sorted(c["key"] for c in added)
    assert faint["added"] in again["deleted"] and total() == before + 2
    assert any(c["status"] == "invalid" and c["key"] in again["deleted"] for c in again["comets"])  # the blob

    job = wait_job(client, client.post(f"/api/analyses/{aid}/export").json()["id"])
    assert job["status"] == "done", job
    rows = ZipFile(BytesIO(client.get(f"/api/jobs/{job['id']}/download").content)).read("comets.csv").decode("utf-8-sig").splitlines()
    assert rows[0].endswith(",Source") and sum(row.endswith(",manual") for row in rows[1:]) == 3


def test_per_image_direction_override(client, tmp_path):
    f = _upload_tiff(client, tmp_path, "up.tif", tail="up")
    aid = client.post("/api/analyses", json={"file_ids": [f["id"]], "params": {"tail": "right"}}).json()["id"]
    _wait(client, aid)
    client.patch(f"/api/analyses/{aid}/results/{f['id']}", json={"params": {"tail": "up"}})
    rec = _wait(client, aid)
    assert rec["files"][0]["override"] == {"tail": "up"}
    assert rec["files"][0]["counts"]["valid"] + rec["files"][0]["counts"]["outlier"] == len(SPECS)


def test_analyses_are_private(client, admin, tmp_path):
    f = _upload_tiff(client, tmp_path)
    aid = client.post("/api/analyses", json={"file_ids": [f["id"]], "run": False}).json()["id"]
    assert admin.get(f"/api/analyses/{aid}").status_code == 404
    assert admin.post("/api/analyses", json={"file_ids": [f["id"]]}).status_code == 404


def _upload_array(client, tmp_path, name, array, folder):
    path = tmp_path / name
    tifffile.imwrite(path, array)
    with path.open("rb") as fh:
        r = client.post("/api/files", params={"folder": folder}, files={"file": (name, fh)})
    assert r.status_code == 200, r.text
    return r.json()


def test_comet_preview_stores_nothing(client, tmp_path):
    f = _upload_tiff(client, tmp_path)
    aid = client.post("/api/analyses", json={"file_ids": [f["id"]], "run": False}).json()["id"]
    r = client.post(f"/api/analyses/{aid}/preview", json={"file_id": f["id"], "params": {"min_area": 200, "threshold_offset": 3}})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["preview"] is True and res["params"]["min_area"] == 200 and res["params"]["threshold_offset"] == 3
    assert len([c for c in res["comets"] if c["status"] != "invalid"]) == len(SPECS)
    # Nothing analysed or stored.
    assert client.get(f"/api/analyses/{aid}/results/{f['id']}").status_code == 202
    rec = client.get(f"/api/analyses/{aid}").json()
    assert rec["status"] == "idle" and rec["params"]["threshold_offset"] == 0


def test_edu_analysis_end_to_end(client, tmp_path):
    from edu_synth import edu_field

    dapi, edu_img, truth = edu_field()
    d = _upload_array(client, tmp_path, "well1_0001_DAPI.tif", dapi, "edu/ctrl")
    g = _upload_array(client, tmp_path, "well1_0001_GFP.tif", edu_img, "edu/ctrl")
    lonely = _upload_array(client, tmp_path, "well2_0001_DAPI.tif", dapi, "edu/ctrl")

    pairing = client.post("/api/analyses/pairing", json={"folders": ["edu/ctrl"]}).json()
    assert [(f["nucleus"], f["edu"]) for f in pairing["fields"]] == [("well1_0001_DAPI.tif", "well1_0001_GFP.tif")]
    assert pairing["unpaired"] == [{"file_id": lonely["id"], "name": "well2_0001_DAPI.tif", "reason": "no_edu"}]
    # Nothing to pair → a clear error.
    r = client.post("/api/analyses", json={"type": "edu", "file_ids": [lonely["id"]]})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "no_fields"

    rec = client.post("/api/analyses", json={"type": "edu", "folders": ["edu/ctrl"], "run": False}).json()
    aid = rec["id"]
    assert rec["type"] == "edu" and rec["file_count"] == 1 and rec["status"] == "idle"
    item = rec["files"][0]
    assert item["file_id"] == d["id"] and item["partner"]["file_id"] == g["id"] and item["name"] == "well1_0001"

    prev = client.post(f"/api/analyses/{aid}/preview", json={"file_id": d["id"], "params": {"split_strength": 2.5}}).json()
    assert prev["preview"] is True and abs(len(prev["nuclei"]) - truth["nuclei"]) <= 2
    assert prev["nucleus"]["file_id"] == d["id"] and prev["edu"]["file_id"] == g["id"]
    assert client.get(f"/api/analyses/{aid}/results/{d['id']}").status_code == 202

    client.post(f"/api/analyses/{aid}/run", json={})
    rec = _wait(client, aid)
    counts = rec["files"][0]["counts"]
    assert abs(counts["nuclei"] - truth["nuclei"]) <= 2 and abs(counts["positive"] - truth["positive"]) <= 1
    assert rec["pooled_thresholds"]["li"] > 0
    for role in ("nucleus", "edu"):
        assert client.get(f"/api/analyses/{aid}/image/{d['id']}", params={"role": role}).headers["content-type"] == "image/png"

    # Flip a negative nucleus to positive and exclude another.
    res = client.get(f"/api/analyses/{aid}/results/{d['id']}").json()
    threshold = rec["files"][0]["threshold"]
    neg = [n["key"] for n in res["nuclei"] if n["edu"] <= threshold]
    client.patch(f"/api/analyses/{aid}/results/{d['id']}", json={"marks": {str(neg[0]): "positive", str(neg[1]): "excluded"}})
    rec = client.get(f"/api/analyses/{aid}").json()
    assert rec["files"][0]["counts"]["positive"] == counts["positive"] + 1
    assert rec["files"][0]["counts"]["nuclei"] == counts["nuclei"] - 1
    assert client.get(f"/api/analyses/{aid}/results/{d['id']}").json()["marks"][str(neg[0])] == "positive"

    # Classification-only parameters keep the hand edits; switching the counting mode needs no run.
    client.patch(f"/api/analyses/{aid}", json={"params": {"count_mode": "independent", "edu_method": "otsu"}})
    stats = client.get(f"/api/analyses/{aid}/summary").json()
    assert stats["count_mode"] == "independent"
    group = stats["groups"][0]
    assert group["group"] == "edu/ctrl" and group["fields"] == 1 and group["nuclei"] == counts["nuclei"] - 1
    assert group["independent"] >= truth["positive"]

    job = wait_job(client, client.post(f"/api/analyses/{aid}/export").json()["id"])
    assert job["status"] == "done", job
    zf = ZipFile(BytesIO(client.get(f"/api/jobs/{job['id']}/download").content))
    names = zf.namelist()
    for n in ("fields.csv", "summary.csv", "nuclei.csv", "edu_objects.csv", "parameters.json"):
        assert n in names
    assert any(n.startswith("overlays/") and n.endswith("_edu.png") for n in names)
    fields = zf.read("fields.csv").decode("utf-8-sig").splitlines()
    assert fields[0].startswith("Group,Field,NucleusFile") and "well1_0001" in fields[1]
    nuclei = zf.read("nuclei.csv").decode("utf-8-sig").splitlines()
    assert sum(1 for row in nuclei[1:] if row.endswith(",yes")) == 2


def _upload_multichannel_tiff(client, tmp_path, name, array, folder):
    path = tmp_path / name
    tifffile.imwrite(path, array, photometric="minisblack", metadata={"axes": "CYX"})
    with path.open("rb") as fh:
        r = client.post("/api/files", params={"folder": folder}, files={"file": (name, fh)})
    assert r.status_code == 200, r.text
    return r.json()


def test_coloc_analysis_end_to_end(client, tmp_path):
    import numpy as np

    rng = np.random.default_rng(11)
    yy, xx = np.mgrid[0:96, 0:96]
    spot1 = 200.0 * np.exp(-((yy - 40) ** 2 + (xx - 40) ** 2) / 32.0)
    spot2 = 180.0 * np.exp(-((yy - 70) ** 2 + (xx - 70) ** 2) / 32.0)
    noise_a = rng.normal(10.0, 2.0, size=(96, 96)).clip(0, None)
    noise_b = rng.normal(12.0, 2.0, size=(96, 96)).clip(0, None)
    ctrl_stack = np.stack(
        [
            (noise_a + spot1 + spot2).astype(np.uint16),
            (noise_b + 0.9 * spot1 + 0.85 * spot2).astype(np.uint16),
        ],
        axis=0,
    )
    treat_stack = np.stack(
        [
            (10.0 + spot1).astype(np.uint16),
            (12.0 + spot2).astype(np.uint16),
        ],
        axis=0,
    )
    f_ctrl = _upload_multichannel_tiff(client, tmp_path, "ctrl_01.tif", ctrl_stack, "coloc/Control")
    f_treat = _upload_multichannel_tiff(client, tmp_path, "treat_01.tif", treat_stack, "coloc/BX795")

    created = client.post(
        "/api/analyses",
        json={"type": "coloc", "name": "Coloc Exp", "file_ids": [f_ctrl["id"], f_treat["id"]], "run": False},
    )
    assert created.status_code == 200, created.text
    aid = created.json()["id"]
    assert created.json()["type"] == "coloc"

    # Preview before running (default Bisection threshold regression + per-image line isolation)
    prev = client.post(
        f"/api/analyses/{aid}/preview",
        json={"file_id": f_ctrl["id"], "params": {"threshold_method": "bisection"}},
    )
    assert prev.status_code == 200, prev.text
    prev_body = prev.json()
    assert prev_body["lines"] == []
    assert prev_body["line_profiles"] == {}
    g_prev = prev_body["global"]
    assert g_prev["thresholds"]["method_used"] == "bisection"
    assert g_prev["metrics"]["pearson_r"] > 0.9
    assert g_prev["metrics"]["kendall_tau"] is not None
    assert g_prev["metrics"]["pearson_r_below"] is not None and g_prev["metrics"]["pearson_r_below"] <= 0.05
    assert isinstance(g_prev.get("warnings"), list)

    # Run batch
    assert client.post(f"/api/analyses/{aid}/run", json={}).status_code == 200
    rec = _wait(client, aid)
    assert rec["files"][0]["coloc"]["pearson_r"] > 0.9
    assert rec["files"][1]["coloc"]["pearson_r"] < 0.0
    assert rec["files"][0]["line_count"] == 0
    assert rec["files"][1]["line_count"] == 0

    # Patch lines, ROIs, and Prism plot style onto f_ctrl only
    patched = client.patch(
        f"/api/analyses/{aid}/results/{f_ctrl['id']}",
        json={
            "lines": [{"id": "l1", "name": "L1", "points": [[10, 40], [80, 40]], "line_width": 3, "scale": "raw"}],
            "rois": [{"id": "r1", "name": "ROI 1", "type": "rect", "points": [[25, 25], [55, 55]]}],
            "plot_style": {"title": "Control", "dpi": 150},
        },
    )
    assert patched.status_code == 200, patched.text
    res_ctrl = patched.json()["result"]
    assert "l1" in res_ctrl["line_profiles"]
    assert "r1" in res_ctrl["roi_results"]
    assert res_ctrl["roi_results"]["r1"]["metrics"]["pearson_r"] > 0.9

    # Verify f_treat remains untouched and has 0 lines
    res_treat_only = client.get(f"/api/analyses/{aid}/results/{f_treat['id']}").json()
    assert res_treat_only["lines"] == []
    assert res_treat_only["line_profiles"] == {}

    # Direct figure export in all 5 formats
    for fmt, prefix in (("png", b"\x89PNG"), ("jpg", b"\xff\xd8\xff"), ("tiff", b"II*"), ("svg", b"<svg"), ("pdf", b"%PDF-")):
        r_fig = client.post(
            f"/api/analyses/{aid}/coloc/figure",
            json={"chart": "line_profile", "format": fmt, "file_id": f_ctrl["id"], "line_id": "l1"},
        )
        assert r_fig.status_code == 200, r_fig.text
        if fmt == "svg":
            assert prefix in r_fig.content[:512]
        elif fmt == "tiff":
            assert r_fig.content[:3] in (b"II*", b"MM\x00")
        else:
            assert r_fig.content.startswith(prefix)

    # Prism XY table (TSV) and Group Column table (CSV)
    r_tsv = client.post(
        f"/api/analyses/{aid}/coloc/table",
        json={"kind": "line_profile", "file_id": f_ctrl["id"], "line_id": "l1", "format": "tsv"},
    )
    assert r_tsv.status_code == 200
    assert "\t" in r_tsv.text and "Distance" in r_tsv.text.splitlines()[0]

    r_col = client.post(
        f"/api/analyses/{aid}/coloc/table",
        json={"kind": "group_column", "metric": "pearson_r", "format": "csv"},
    )
    assert r_col.status_code == 200
    lines = r_col.content.decode("utf-8-sig").splitlines()
    assert "coloc/Control" in lines[0] and "coloc/BX795" in lines[0]

    # Costes randomization test (with PSF = 3.0 px -> Costes P >= 0.95)
    r_rand = client.post(
        f"/api/analyses/{aid}/coloc/randomization",
        json={"file_id": f_ctrl["id"], "iterations": 40, "psf_px": 3.0},
    )
    assert r_rand.status_code == 200, r_rand.text
    assert r_rand.json()["costes_p"] >= 0.95
    assert r_rand.json()["p_value"] < 0.05

    # Batch per-image smart auto-line (independent hotspot per image, fixed length = 30 px)
    r_auto = client.post(
        f"/api/analyses/{aid}/coloc/batch-lines",
        json={"mode": "auto_per_image", "length_px": 30.0, "replace": True, "selected_file_id": f_ctrl["id"]},
    )
    assert r_auto.status_code == 200, r_auto.text
    assert r_auto.json()["updated"] == 2
    res_c_auto = client.get(f"/api/analyses/{aid}/results/{f_ctrl['id']}").json()
    res_t_auto = client.get(f"/api/analyses/{aid}/results/{f_treat['id']}").json()
    assert len(res_c_auto["lines"]) == 1 and len(res_t_auto["lines"]) == 1
    pts_c = res_c_auto["lines"][0]["points"]
    pts_t = res_t_auto["lines"][0]["points"]
    assert abs(math.hypot(pts_c[1][0] - pts_c[0][0], pts_c[1][1] - pts_c[0][1]) - 30.0) <= 0.5
    assert abs(math.hypot(pts_t[1][0] - pts_t[0][0], pts_t[1][1] - pts_t[0][1]) - 30.0) <= 0.5

    # Optional copy_to_all replicates selected line cleanly while preserving subsequent per-image edits
    client.patch(
        f"/api/analyses/{aid}/results/{f_ctrl['id']}",
        json={"lines": [{"id": "l_shared", "name": "L1", "points": [[5, 10], [45, 10]], "line_width": 3, "scale": "raw"}]},
    )
    r_copy = client.post(
        f"/api/analyses/{aid}/coloc/batch-lines",
        json={
            "mode": "copy_to_all",
            "source_file_id": f_ctrl["id"],
            "line_id": "l_shared",
            "replace": True,
            "selected_file_id": f_ctrl["id"],
        },
    )
    assert r_copy.status_code == 200, r_copy.text
    assert r_copy.json()["updated"] == 2
    res_t_copy = client.get(f"/api/analyses/{aid}/results/{f_treat['id']}").json()
    assert res_t_copy["lines"][0]["points"] == [[5.0, 10.0], [45.0, 10.0]]

    # Editing f_ctrl afterwards does NOT affect f_treat
    client.patch(
        f"/api/analyses/{aid}/results/{f_ctrl['id']}",
        json={"lines": [{"id": "l1", "name": "L1", "points": [[10, 40], [80, 40]], "line_width": 3, "scale": "raw"}]},
    )
    res_t_after = client.get(f"/api/analyses/{aid}/results/{f_treat['id']}").json()
    assert res_t_after["lines"][0]["points"] == [[5.0, 10.0], [45.0, 10.0]]

    # Manual pixel-size calibration override + explicit distance_unit switching on Prism table export
    prev_cal = client.post(
        f"/api/analyses/{aid}/preview",
        json={"file_id": f_ctrl["id"], "params": {"um_per_px_override": 0.25}},
    )
    assert prev_cal.status_code == 200, prev_cal.text
    prev_cal_json = prev_cal.json()
    assert prev_cal_json["um_per_px"] == 0.25
    assert prev_cal_json["line_profiles"]["l1"]["distances_um"] is not None

    assert client.patch(
        f"/api/analyses/{aid}/results/{f_ctrl['id']}",
        json={"params": {"um_per_px_override": 0.25}},
    ).status_code == 200
    _wait(client, aid)
    tbl_um = client.post(
        f"/api/analyses/{aid}/coloc/table",
        json={"kind": "line_profile", "file_id": f_ctrl["id"], "line_id": "l1", "format": "tsv", "distance_unit": "um"},
    )
    assert tbl_um.status_code == 200
    assert "Distance (um)" in tbl_um.text.splitlines()[0]
    tbl_px = client.post(
        f"/api/analyses/{aid}/coloc/table",
        json={"kind": "line_profile", "file_id": f_ctrl["id"], "line_id": "l1", "format": "tsv", "distance_unit": "px"},
    )
    assert tbl_px.status_code == 200
    assert "Distance (px)" in tbl_px.text.splitlines()[0]

    # Full ZIP export
    job = wait_job(client, client.post(f"/api/analyses/{aid}/export").json()["id"])
    assert job["status"] == "done", job
    zf = ZipFile(BytesIO(client.get(f"/api/jobs/{job['id']}/download").content))
    names = zf.namelist()
    assert "colocalization_metrics.csv" in names
    assert "group_summary.csv" in names
    assert "prism/group_pearson_r.csv" in names
    assert any(n.startswith("figures/line_profiles/") and n.endswith(".svg") for n in names)
    assert any(n.startswith("overlays/") and n.endswith("_coloc.png") for n in names)


def test_coloc_auto_single_cell_rois_and_roi_summary(client, tmp_path):
    import numpy as np

    h, w = 160, 160
    yy, xx = np.mgrid[0:h, 0:w]

    def make_3ch(correlate: bool, seed: int):
        rng = np.random.default_rng(seed)
        dapi = rng.normal(6.0, 1.0, size=(h, w)).clip(0, None)
        cha = rng.normal(8.0, 1.0, size=(h, w)).clip(0, None)
        chb = rng.normal(8.0, 1.0, size=(h, w)).clip(0, None)
        for cy, cx in ((44, 44), (44, 114), (114, 44), (114, 114)):
            r2 = (yy - cy) ** 2 + (xx - cx) ** 2
            dapi[r2 <= 8.0**2] += 220.0
            ring = (r2 > 9.0**2) & (r2 <= 18.0**2)
            if correlate:
                sig = 180.0 * (0.5 + 0.5 * np.sin(xx / 2.2) * np.cos(yy / 2.2))
                cha[ring] += sig[ring]
                chb[ring] += 0.9 * sig[ring]
            else:
                cha[ring & (xx < cx)] += 180.0
                chb[ring & (xx >= cx)] += 180.0
        return np.stack([dapi.astype(np.uint16), cha.astype(np.uint16), chb.astype(np.uint16)], axis=0)

    f_ctrl = _upload_multichannel_tiff(client, tmp_path, "ctrl_cells.tif", make_3ch(True, 1), "coloc/Ctrl")
    f_treat = _upload_multichannel_tiff(client, tmp_path, "treat_cells.tif", make_3ch(False, 2), "coloc/Treat")

    created = client.post(
        "/api/analyses",
        json={
            "type": "coloc",
            "name": "Single-Cell Coloc",
            "file_ids": [f_ctrl["id"], f_treat["id"]],
            "params": {"channel_a": 1, "channel_b": 2},
            "run": True,
        },
    )
    assert created.status_code == 200, created.text
    aid = created.json()["id"]
    _wait(client, aid)

    # Batch auto-segment all images in cell_expand mode using DAPI seed channel 0
    r_auto = client.post(
        f"/api/analyses/{aid}/coloc/auto-rois",
        json={
            "mode": "cell_expand",
            "seed_channel": 0,
            "expand_px": 10,
            "exclude_border": True,
            "selected_file_id": f_ctrl["id"],
        },
    )
    assert r_auto.status_code == 200, r_auto.text
    auto_data = r_auto.json()
    assert auto_data["updated"] == 2
    assert auto_data["total_rois"] >= 8
    assert auto_data["selected_result"]["rois"][0]["source"] == "auto"

    # Analysis detail returns roi_count and roi_mean_pearson_r per image
    detail = client.get(f"/api/analyses/{aid}").json()
    by_id = {f["file_id"]: f for f in detail["files"]}
    assert by_id[f_ctrl["id"]]["roi_count"] >= 4
    assert by_id[f_ctrl["id"]]["roi_mean_pearson_r"] > 0.6
    assert by_id[f_treat["id"]]["roi_mean_pearson_r"] < 0.0

    # Summary scope=global (1 per group) vs scope=roi (4+ cells per group)
    sum_global = client.get(f"/api/analyses/{aid}/summary", params={"scope": "global"}).json()
    sum_roi = client.get(f"/api/analyses/{aid}/summary", params={"scope": "roi"}).json()
    assert sum_global["scope"] == "global"
    assert sum_global["total"] == 2
    assert sum_roi["scope"] == "roi"
    assert sum_roi["total"] >= 8
    assert all(g["n"] >= 4 for g in sum_roi["groups"])

    # Prism table and figure export with scope=roi
    r_tbl = client.post(
        f"/api/analyses/{aid}/coloc/table",
        json={"kind": "group_column", "metric": "pearson_r", "format": "csv", "scope": "roi"},
    )
    assert r_tbl.status_code == 200
    tbl_lines = r_tbl.content.decode("utf-8-sig").splitlines()
    assert len(tbl_lines) >= 5  # header + >=4 cells per group

    r_fig = client.post(
        f"/api/analyses/{aid}/coloc/figure",
        json={"chart": "group_summary", "format": "svg", "metric": "pearson_r", "scope": "roi"},
    )
    assert r_fig.status_code == 200
    assert b"<svg" in r_fig.content[:512]

    # Add a manual ROI, then re-run cytoplasm auto-ROI with replace="auto": manual ROI survives and holes are preserved
    ctrl_res = client.get(f"/api/analyses/{aid}/results/{f_ctrl['id']}").json()
    manual_roi = {"id": "manual_1", "name": "Manual 1", "type": "rect", "points": [[20, 20], [70, 70]], "source": "manual"}
    patch_r = client.patch(
        f"/api/analyses/{aid}/results/{f_ctrl['id']}",
        json={"rois": [*ctrl_res["rois"], manual_roi]},
    )
    assert patch_r.status_code == 200

    r_cyto = client.post(
        f"/api/analyses/{aid}/coloc/auto-rois",
        json={
            "mode": "cytoplasm",
            "seed_channel": 0,
            "expand_px": 10,
            "replace": "auto",
            "file_ids": [f_ctrl["id"]],
            "selected_file_id": f_ctrl["id"],
        },
    )
    assert r_cyto.status_code == 200, r_cyto.text
    cyto_rois = r_cyto.json()["selected_result"]["rois"]
    assert any(r["id"] == "manual_1" for r in cyto_rois)
    auto_cyto = [r for r in cyto_rois if r.get("source") == "auto"]
    assert len(auto_cyto) >= 4
    assert all(len(r.get("holes") or []) == 1 for r in auto_cyto)

    # Re-running the analysis preserves cytoplasm ROI holes through prepare_job
    assert client.post(f"/api/analyses/{aid}/run", json={"file_ids": [f_ctrl["id"]]}).status_code == 200
    _wait(client, aid)
    after_rerun = client.get(f"/api/analyses/{aid}/results/{f_ctrl['id']}").json()
    auto_after = [r for r in after_rerun["rois"] if r.get("source") == "auto"]
    assert all(len(r.get("holes") or []) == 1 for r in auto_after)

    # Export ZIP includes per-cell summary & Prism files alongside global files
    job = wait_job(client, client.post(f"/api/analyses/{aid}/export").json()["id"])
    assert job["status"] == "done", job
    zf = ZipFile(BytesIO(client.get(f"/api/jobs/{job['id']}/download").content))
    names = zf.namelist()
    assert "group_summary.csv" in names
    assert "group_summary_cells.csv" in names
    assert "prism/cells_group_pearson_r.csv" in names
    assert "figures/group_comparison_cells_pearson_r.svg" in names

    # Clear auto ROIs keeps manual ROI
    r_clear = client.post(
        f"/api/analyses/{aid}/coloc/auto-rois",
        json={"mode": "clear_auto", "file_ids": [f_ctrl["id"]], "selected_file_id": f_ctrl["id"]},
    )
    assert r_clear.status_code == 200
    remaining = r_clear.json()["selected_result"]["rois"]
    assert [r["id"] for r in remaining] == ["manual_1"]
