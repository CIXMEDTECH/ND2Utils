from __future__ import annotations

import io
import json
import time
from pathlib import Path

import httpx
import numpy as np
import pytest
import tifffile
from PIL import Image

from nd2utils import auth, dupelens
from nd2utils.config import settings
from nd2utils.main import app
from fastapi.testclient import TestClient


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (20, 180, 90)).save(buf, format="PNG")
    return buf.getvalue()


def _upload_tiff(client: TestClient, path: Path, folder: str = "samples") -> dict:
    with path.open("rb") as fh:
        res = client.post("/api/files", params={"folder": folder}, files={"file": (path.name, fh)})
    assert res.status_code == 200, res.text
    return res.json()


def _wait_dedupe(client: TestClient, job_id: str, timeout: float = 15.0) -> dict:
    end = time.time() + timeout
    while True:
        res = client.get(f"/api/dedupe/{job_id}")
        assert res.status_code == 200, res.text
        data = res.json()
        if data["status"] in ("done", "error", "cancelled") or time.time() > end:
            return data
        time.sleep(0.05)


@pytest.fixture
def configure_dupelens(monkeypatch):
    monkeypatch.setattr(settings, "dupelens_url", "http://dupelens.test:8282")
    monkeypatch.setattr(settings, "dupelens_code", "secret-dupelens-12345")
    monkeypatch.setattr(settings, "dupelens_engine", "dupelens-scientific")
    monkeypatch.setattr(settings, "dupelens_timeout_seconds", 60)
    yield
    monkeypatch.setattr(dupelens, "_CLIENT_FACTORY", None)


def test_settings_and_config_never_leak_raw_code(client, admin, monkeypatch):
    monkeypatch.setattr(settings, "dupelens_url", "")
    monkeypatch.setattr(settings, "dupelens_code", "")
    res = client.get("/api/settings")
    assert res.status_code == 200
    data = res.json()
    assert data["dupelens_configured"] is False
    assert "dupelens_code" not in json.dumps(data)

    monkeypatch.setattr(settings, "dupelens_url", "http://dupelens:8080")
    monkeypatch.setattr(settings, "dupelens_code", "dl_super_secret_9876")
    s2 = client.get("/api/settings").json()
    assert s2["dupelens_configured"] is True
    assert "dl_super_secret_9876" not in json.dumps(s2)

    user_cfg = client.get("/api/dupelens/config").json()
    assert user_cfg["configured"] is True
    assert "url" not in user_cfg
    assert "code_hint" not in user_cfg

    admin_cfg = admin.get("/api/dupelens/config").json()
    assert admin_cfg["url"] == "http://dupelens:8080"
    assert admin_cfg["code_hint"] == "••••9876"
    assert "dl_super_secret_9876" not in json.dumps(admin_cfg)


def test_dupelens_test_connection_cases(client, monkeypatch):
    monkeypatch.setattr(settings, "dupelens_url", "")
    monkeypatch.setattr(settings, "dupelens_code", "")
    r_unconf = client.post("/api/dupelens/test").json()
    assert r_unconf["ok"] is False
    assert r_unconf["error_code"] == "dupelens_unconfigured"

    monkeypatch.setattr(settings, "dupelens_url", "http://dupelens.test:8282")
    monkeypatch.setattr(settings, "dupelens_code", "code-abc-1234")
    monkeypatch.setattr(settings, "dupelens_engine", "dupelens-scientific")

    # 1. Success
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer code-abc-1234"
        assert request.headers.get("X-Auth-Code") == "code-abc-1234"
        if request.url.path == "/v1/auth/verify":
            return httpx.Response(
                200,
                json={
                    "authenticated": True,
                    "is_admin": False,
                    "max_groups": 100,
                    "max_images_per_group": 8,
                    "task_quota": 20,
                    "tasks_remaining": 17.5,
                    "quota_exhausted": False,
                    "label": "Lucida CI",
                },
            )
        if request.url.path == "/v1/engines":
            return httpx.Response(
                200,
                json=[
                    {"id": "dupelens-scientific", "version": "0.1.5", "quota_units": 1, "available": True},
                    {"id": "dupeengine-general", "version": "1.0", "quota_units": 0.5, "available": True},
                ],
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        dupelens,
        "_CLIENT_FACTORY",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(ok_handler), **kw),
    )
    r_ok = client.post("/api/dupelens/test").json()
    assert r_ok["ok"] is True
    assert r_ok["tasks_remaining"] == 17.5
    assert r_ok["default_engine_available"] is True
    assert len(r_ok["engines"]) == 2

    # 2. 401 unauthorized
    def auth_err(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Invalid auth code"})

    monkeypatch.setattr(
        dupelens,
        "_CLIENT_FACTORY",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(auth_err), **kw),
    )
    r_401 = client.post("/api/dupelens/test").json()
    assert r_401["ok"] is False
    assert r_401["status_code"] == 401
    assert r_401["error_code"] == "dupelens_auth"

    # 3. 403 forbidden
    def forbid_err(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "API disabled"})

    monkeypatch.setattr(
        dupelens,
        "_CLIENT_FACTORY",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(forbid_err), **kw),
    )
    r_403 = client.post("/api/dupelens/test").json()
    assert r_403["ok"] is False
    assert r_403["status_code"] == 403
    assert r_403["error_code"] == "dupelens_forbidden"

    # 4. Network error
    def net_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(
        dupelens,
        "_CLIENT_FACTORY",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(net_err), **kw),
    )
    r_net = client.post("/api/dupelens/test").json()
    assert r_net["ok"] is False
    assert r_net["error_code"] == "dupelens_unreachable"


def test_channel_normalization_and_clustering():
    used: set[str] = set()
    assert dupelens.normalize_channel_name({"name": "DAPI 405"}, 0, used) == "DAPI"
    assert dupelens.normalize_channel_name({"name": "EGFP"}, 1, used) == "GFP"
    assert dupelens.normalize_channel_name({"name": "Channel X", "emission_nm": 610}, 2, used) == "RFP"
    assert dupelens.normalize_channel_name({"name": "Channel Y", "emission_nm": 670}, 3, used) == "Cy5"
    # Duplicate canonical channel falls back cleanly without colliding in `used`
    assert dupelens.normalize_channel_name({"name": "DAPI_2"}, 4, used) == "DAPI_2"

    snaps = {
        "orig": {"id": "orig", "name": "orig.nd2", "folder": "a", "width": 1024, "height": 1024, "channels": [1, 2], "size_bytes": 5000, "cropped": False, "created_at": 100},
        "crop": {"id": "crop", "name": "crop.nd2", "folder": "a", "width": 512, "height": 512, "channels": [1, 2], "size_bytes": 2000, "cropped": True, "created_at": 50},
        "small": {"id": "small", "name": "small.nd2", "folder": "b/c", "width": 1024, "height": 1024, "channels": [1], "size_bytes": 3000, "cropped": False, "created_at": 120},
    }
    pairs = [
        {
            "id": "crop:orig",
            "file_a_id": "crop",
            "file_b_id": "orig",
            "status": "high_confidence",
            "score": 0.98,
            "finding_id": "f1",
            "review": None,
        },
        {
            "id": "orig:small",
            "file_a_id": "orig",
            "file_b_id": "small",
            "status": "needs_review",
            "score": 0.72,
            "finding_id": "f2",
            "review": None,
        },
    ]
    clusters, summary = dupelens.compute_clusters(pairs, snaps)
    assert len(clusters) == 1
    assert clusters[0]["recommended_keep"] == "orig"
    assert summary["cluster_count"] == 1
    assert summary["high_confidence_pairs"] == 1
    assert summary["needs_review_pairs"] == 1

    # Excluding f2 splits small out
    pairs[1]["review"] = {"decision": "excluded"}
    clusters2, summary2 = dupelens.compute_clusters(pairs, snaps)
    assert len(clusters2) == 1
    assert set(clusters2[0]["file_ids"]) == {"orig", "crop"}
    assert summary2["needs_review_pairs"] == 0


def test_end_to_end_dedupe_and_isolation(client, configure_dupelens, monkeypatch, tmp_path):
    # Upload 3 synthetic TIFF images: two duplicates (a1, a2) and one distinct (b1)
    img_a = np.zeros((64, 64), dtype=np.uint16)
    img_a[16:48, 16:48] = 40000
    img_b = np.zeros((64, 64), dtype=np.uint16)
    img_b[4:20, 40:60] = 35000

    p1 = tmp_path / "field_01_GFP.tif"
    p2 = tmp_path / "field_01_copy_GFP.tif"
    p3 = tmp_path / "field_02_GFP.tif"
    tifffile.imwrite(p1, img_a)
    tifffile.imwrite(p2, img_a)
    tifffile.imwrite(p3, img_b)

    f1 = _upload_tiff(client, p1, "exp1")
    f2 = _upload_tiff(client, p2, "exp1")
    f3 = _upload_tiff(client, p3, "exp1")

    png_bytes = _make_png_bytes()
    captured: dict[str, object] = {}

    def mock_dupelens(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/auth/verify":
            return httpx.Response(200, json={"authenticated": True, "max_groups": 100, "max_images_per_group": 8, "quota_exhausted": False})
        if path == "/v1/jobs" and request.method == "POST":
            captured["submit_len"] = len(request.content)
            return httpx.Response(
                202,
                json={
                    "analysis_id": "remote-a1",
                    "status": "queued",
                    "quota_reserved": 1,
                    "tasks_remaining": 19,
                    "upload_warnings": [],
                },
            )
        if path == "/v1/analyses/remote-a1/wait":
            return httpx.Response(200, json={"id": "remote-a1", "status": "completed", "progress": 1.0})
        if path == "/v1/analyses/remote-a1/results":
            return httpx.Response(
                200,
                json={
                    "analysis_id": "remote-a1",
                    "status": "completed",
                    "groups": [f1["id"], f2["id"], f3["id"]],
                    "engine_results": [
                        {
                            "run": {"engine_id": "dupelens-scientific", "duration_ms": 120},
                            "pair_results": [
                                {
                                    "group_a": f1["id"],
                                    "group_b": f2["id"],
                                    "status": "high_confidence",
                                    "evidence_insufficient": False,
                                    "score": 0.991,
                                    "findings": [
                                        {
                                            "id": "find-1",
                                            "overlap_fraction": 0.98,
                                            "used_channels": ["GFP"],
                                            "visuals": {"overlay": "/v1/analyses/remote-a1/artifacts/find-1/overlay"},
                                            "review": None,
                                        }
                                    ],
                                },
                                {
                                    "group_a": f1["id"],
                                    "group_b": f3["id"],
                                    "status": "no_match",
                                    "score": 0.05,
                                    "findings": [],
                                },
                            ],
                        }
                    ],
                    "warnings": [],
                },
            )
        if path == "/v1/analyses/remote-a1/artifacts/find-1/overlay":
            return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"})
        if path == "/v1/analyses/remote-a1/report":
            return httpx.Response(200, content=b"<html><body>DupeLens Report</body></html>", headers={"Content-Type": "text/html"})
        if path == "/v1/findings/find-1/review" and request.method == "POST":
            return httpx.Response(200, json={"ok": True})
        if path == "/v1/analyses/remote-a1" and request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404, json={"detail": f"Unexpected mock call: {request.method} {path}"})

    monkeypatch.setattr(
        dupelens,
        "_CLIENT_FACTORY",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(mock_dupelens), **kw),
    )

    # Too few files rejected
    bad = client.post("/api/dedupe", json={"file_ids": [f1["id"]]})
    assert bad.status_code == 400
    assert bad.json()["detail"]["code"] == "dupelens_too_few"

    # Submit folder-based dedupe job
    created = client.post("/api/dedupe", json={"name": "Exp1 check", "folders": ["exp1"], "upload_mode": "channels"})
    assert created.status_code == 200, created.text
    job_id = created.json()["id"]

    job = _wait_dedupe(client, job_id)
    assert job["status"] == "done", job
    assert job["summary"]["cluster_count"] == 1
    assert job["summary"]["high_confidence_pairs"] == 1
    cluster = job["clusters"][0]
    assert set(cluster["file_ids"]) == {f1["id"], f2["id"]}
    keep_id = cluster["recommended_keep"]
    remove_id = f2["id"] if keep_id == f1["id"] else f1["id"]

    # Artifact proxy returns PNG for whitelisted visual, rejects arbitrary path
    art_ok = client.get(f"/api/dedupe/{job_id}/artifact", params={"path": "/v1/analyses/remote-a1/artifacts/find-1/overlay"})
    assert art_ok.status_code == 200
    assert art_ok.content == png_bytes

    art_bad = client.get(f"/api/dedupe/{job_id}/artifact", params={"path": "/v1/admin/settings"})
    assert art_bad.status_code == 400

    # Report download returns HTML
    rep = client.get(f"/api/dedupe/{job_id}/report")
    assert rep.status_code == 200
    assert b"DupeLens Report" in rep.content

    # Workspace isolation: another user cannot access the job
    other_code = auth.create_code(label="other", kind="temporary", expires_at=None)
    with TestClient(app) as other:
        assert other.post("/api/auth/login", json={"code": other_code["code"]}).status_code == 200
        assert other.get(f"/api/dedupe/{job_id}").status_code == 404
        assert other.get(f"/api/dedupe/{job_id}/artifact", params={"path": "/v1/analyses/remote-a1/artifacts/find-1/overlay"}).status_code == 404
        assert other.post(f"/api/dedupe/{job_id}/apply", json={"remove_file_ids": [remove_id], "action": "move"}).status_code == 404

    # One-click move deduplication + undo
    moved = client.post(
        f"/api/dedupe/{job_id}/apply",
        json={"remove_file_ids": [remove_id], "action": "move", "target_folder": "_duplicates"},
    )
    assert moved.status_code == 200, moved.text
    mdata = moved.json()
    assert mdata["count"] == 1
    assert mdata["target_folder"] == "_duplicates"
    moved_file = client.get(f"/api/files/{remove_id}").json()
    assert moved_file["folder"] == "_duplicates"

    undone = client.post("/api/items/undo-move", json=mdata["undo"])
    assert undone.status_code == 200
    restored_file = client.get(f"/api/files/{remove_id}").json()
    assert restored_file["folder"] == "exp1"

    # Review finding as excluded updates clusters
    rev = client.post(f"/api/dedupe/{job_id}/findings/find-1/review", json={"decision": "excluded", "note": "Different region"})
    assert rev.status_code == 200
    assert rev.json()["clusters"] == []

    # Re-confirm and permanently delete duplicate
    rev2 = client.post(f"/api/dedupe/{job_id}/findings/find-1/review", json={"decision": "confirmed"})
    assert rev2.status_code == 200
    assert len(rev2.json()["clusters"]) == 1

    deleted = client.post(f"/api/dedupe/{job_id}/apply", json={"remove_file_ids": [remove_id], "action": "delete"})
    assert deleted.status_code == 200
    assert deleted.json()["count"] == 1
    assert client.get(f"/api/files/{remove_id}").status_code == 404
    assert client.get(f"/api/files/{keep_id}").status_code == 200

    # Delete dedupe job
    assert client.delete(f"/api/dedupe/{job_id}").status_code == 200
    assert client.get(f"/api/dedupe/{job_id}").status_code == 404


def test_field_grouping_by_filename_rules():
    # Single-channel split files in same folder merge into 1 group
    records = [
        {"id": "1", "name": "0163_DAPI.tif", "folder": "a", "width": 512, "height": 512, "channels": [{"name": "C0"}], "size_bytes": 100},
        {"id": "2", "name": "0163_GFP.tif", "folder": "a", "width": 512, "height": 512, "channels": [{"name": "C0"}], "size_bytes": 100},
        {"id": "3", "name": "0163_RFP.ome.tiff", "folder": "a", "width": 512, "height": 512, "channels": [{"name": "C0"}], "size_bytes": 100},
        # Different folder with same name -> separate group so cross-folder duplicates are compared
        {"id": "4", "name": "0163_DAPI.tif", "folder": "b", "width": 512, "height": 512, "channels": [{"name": "C0"}], "size_bytes": 100},
        # Same channel collision in same folder -> separate group
        {"id": "5", "name": "0163_GFP.tiff", "folder": "a", "width": 512, "height": 512, "channels": [{"name": "C0"}], "size_bytes": 100},
        # Multi-channel file -> standalone
        {"id": "6", "name": "0163_DAPI.nd2", "folder": "a", "width": 512, "height": 512, "channels": [{"name": "DAPI"}, {"name": "GFP"}], "size_bytes": 200},
        # No channel token -> standalone
        {"id": "7", "name": "sample_image.tif", "folder": "a", "width": 512, "height": 512, "channels": [{"name": "C0"}], "size_bytes": 100},
    ]
    groups = dupelens.group_files(records, auto_group=True)
    # Expected 5 groups: {1,2,3}, {4}, {5}, {6}, {7}
    assert len(groups) == 5
    multi = [g for g in groups.values() if len(g["file_ids"]) > 1]
    assert len(multi) == 1
    assert set(multi[0]["file_ids"]) == {"1", "2", "3"}
    assert multi[0]["name"] == "0163"
    assert multi[0]["channels"] == ["DAPI", "GFP", "RFP"]

    # auto_group=False keeps all 7 separate
    assert len(dupelens.group_files(records, auto_group=False)) == 7


def test_grouped_upload_respects_group_limit_and_moves_all_channels(client, configure_dupelens, monkeypatch, tmp_path):
    dapi_arr = np.zeros((64, 64), dtype=np.uint16)
    dapi_arr[10:30, 10:30] = 30000
    gfp_arr = np.zeros((64, 64), dtype=np.uint16)
    gfp_arr[20:45, 20:45] = 45000

    files_meta = []
    for folder in ("exp1", "exp2"):
        p_dapi = tmp_path / f"{folder}_001_DAPI.tif"
        p_gfp = tmp_path / f"{folder}_001_GFP.tif"
        tifffile.imwrite(p_dapi, dapi_arr)
        tifffile.imwrite(p_gfp, gfp_arr)
        # Upload with identical field names across two folders: 001_DAPI.tif & 001_GFP.tif
        with p_dapi.open("rb") as fh:
            r1 = client.post("/api/files", params={"folder": folder}, files={"file": ("001_DAPI.tif", fh)})
        with p_gfp.open("rb") as fh:
            r2 = client.post("/api/files", params={"folder": folder}, files={"file": ("001_GFP.tif", fh)})
        assert r1.status_code == 200 and r2.status_code == 200
        files_meta.append((folder, r1.json(), r2.json()))

    # Preview for exp1 alone -> 2 files, 1 field group
    pv1 = client.post("/api/dedupe/preview", json={"folders": ["exp1"], "auto_group": True}).json()
    assert pv1["file_count"] == 2
    assert pv1["group_count"] == 1
    assert pv1["multi_file_groups"] == 1

    # Submitting exp1 alone fails because 2 channel files = only 1 field group
    bad = client.post("/api/dedupe", json={"folders": ["exp1"], "auto_group": True})
    assert bad.status_code == 400
    assert bad.json()["detail"]["code"] == "dupelens_too_few"

    # Preview across exp1 + exp2 -> 4 files, 2 field groups
    pv2 = client.post("/api/dedupe/preview", json={"folders": ["exp1", "exp2"], "auto_group": True}).json()
    assert pv2["file_count"] == 4
    assert pv2["group_count"] == 2
    assert pv2["multi_file_groups"] == 2

    submitted_groups: list[dict] = []

    def mock_dupelens_grouped(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/auth/verify":
            # max_groups = 2, while total files = 4! Must succeed because group_count == 2.
            return httpx.Response(200, json={"authenticated": True, "max_groups": 2, "max_images_per_group": 8, "quota_exhausted": False})
        if path == "/v1/jobs" and request.method == "POST":
            body_text = request.content.decode("latin-1")
            # Extract groups JSON from multipart body
            import re

            m = re.search(r'name="groups"\r\n\r\n(\[.*?\])\r\n', body_text, re.S)
            assert m, "groups field missing from multipart upload"
            submitted_groups.extend(json.loads(m.group(1)))
            return httpx.Response(202, json={"analysis_id": "remote-g2", "status": "queued"})
        if path == "/v1/analyses/remote-g2/wait":
            return httpx.Response(200, json={"id": "remote-g2", "status": "completed", "progress": 1.0})
        if path == "/v1/analyses/remote-g2/results":
            gids = sorted({g["field_group"] for g in submitted_groups})
            assert len(gids) == 2
            return httpx.Response(
                200,
                json={
                    "analysis_id": "remote-g2",
                    "status": "completed",
                    "groups": gids,
                    "engine_results": [
                        {
                            "run": {"engine_id": "dupelens-scientific", "duration_ms": 90},
                            "pair_results": [
                                {
                                    "group_a": gids[0],
                                    "group_b": gids[1],
                                    "status": "high_confidence",
                                    "score": 0.995,
                                    "findings": [{"id": "fg-1", "overlap_fraction": 1.0, "used_channels": ["DAPI", "GFP"], "visuals": {}}],
                                }
                            ],
                        }
                    ],
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        dupelens,
        "_CLIENT_FACTORY",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(mock_dupelens_grouped), **kw),
    )

    created = client.post("/api/dedupe", json={"folders": ["exp1", "exp2"], "auto_group": True})
    assert created.status_code == 200, created.text
    assert created.json()["group_count"] == 2
    job = _wait_dedupe(client, created.json()["id"])
    assert job["status"] == "done", job
    assert len(submitted_groups) == 4
    assert len({g["field_group"] for g in submitted_groups}) == 2
    assert {g["channel"] for g in submitted_groups} == {"DAPI", "GFP"}

    cluster = job["clusters"][0]
    assert len(cluster["group_ids"]) == 2
    keep_gid = cluster["recommended_keep_group"]
    remove_gid = [g for g in cluster["group_ids"] if g != keep_gid][0]

    # Moving the duplicate group moves BOTH its DAPI and GFP files together
    moved = client.post(
        f"/api/dedupe/{job['id']}/apply",
        json={"remove_group_ids": [remove_gid], "action": "move", "target_folder": "_duplicates"},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["count"] == 2
    for fid in job["field_groups"][remove_gid]["file_ids"]:
        assert client.get(f"/api/files/{fid}").json()["folder"] == "_duplicates"
    for fid in job["field_groups"][keep_gid]["file_ids"]:
        assert client.get(f"/api/files/{fid}").json()["folder"] != "_duplicates"


def test_bare_stem_merged_rgb_trio_end_to_end_with_dupelens_and_merge_safety(client, configure_dupelens, monkeypatch, tmp_path):
    """A_0001_DAPI.tiff + A_0001_RFP.tiff + bare-stem RGB A_0001.tiff group into 1 field group for DupeLens,
    while Merge Channels only stacks DAPI + RFP."""
    dapi_arr = np.zeros((64, 64), dtype=np.uint8)
    dapi_arr[8:28, 8:28] = 210
    rfp_arr = np.zeros((64, 64), dtype=np.uint8)
    rfp_arr[24:48, 24:48] = 190
    rgb_arr = np.zeros((64, 64, 3), dtype=np.uint8)
    rgb_arr[24:48, 24:48, 0] = 190
    rgb_arr[8:28, 8:28, 2] = 210

    a1_dapi_p = tmp_path / "A_0001_DAPI.tiff"
    a1_rfp_p = tmp_path / "A_0001_RFP.tiff"
    a1_merge_p = tmp_path / "A_0001.tiff"
    a2_dapi_p = tmp_path / "A_0002_DAPI.tiff"
    a2_rfp_p = tmp_path / "A_0002_RFP.tiff"
    a2_merge_p = tmp_path / "A_0002.tiff"

    for p, arr, photo in (
        (a1_dapi_p, dapi_arr, "minisblack"),
        (a1_rfp_p, rfp_arr, "minisblack"),
        (a1_merge_p, rgb_arr, "rgb"),
        (a2_dapi_p, dapi_arr, "minisblack"),
        (a2_rfp_p, rfp_arr, "minisblack"),
        (a2_merge_p, rgb_arr, "rgb"),
    ):
        tifffile.imwrite(p, arr, photometric=photo)

    a1_dapi = _upload_tiff(client, a1_dapi_p, "plate")
    a1_rfp = _upload_tiff(client, a1_rfp_p, "plate")
    a1_merge = _upload_tiff(client, a1_merge_p, "plate")
    assert a1_merge["is_rgb"] is True
    assert [c["name"] for c in a1_merge["channels"]] == ["Red", "Green", "Blue"]

    # Preview on just the 3 files of A_0001 -> 1 field group named A_0001 with DAPI, RFP, Merge
    pv1 = client.post(
        "/api/dedupe/preview",
        json={"file_ids": [a1_dapi["id"], a1_rfp["id"], a1_merge["id"]], "auto_group": True},
    ).json()
    assert pv1["file_count"] == 3
    assert pv1["group_count"] == 1
    assert pv1["groups"][0]["name"] == "A_0001"
    assert pv1["groups"][0]["channels"] == ["DAPI", "RFP", "Merge"]

    # Merge Channels (for_merge=True) must NOT mix baked RGB A_0001.tiff into composite channels
    merge_plan = client.post(
        "/api/organize/merge-channels",
        json={"folder": "plate", "apply": False},
    ).json()
    assert merge_plan["group_count"] == 1
    assert set(merge_plan["groups"][0]["file_ids"]) == {a1_dapi["id"], a1_rfp["id"]}
    assert [c["name"] for c in merge_plan["groups"][0]["channels"]] == ["DAPI", "RFP"]

    merged_res = client.post(
        "/api/organize/merge-channels",
        json={"folder": "plate", "apply": True, "source_action": "keep"},
    )
    assert merged_res.status_code == 200, merged_res.text
    created_comp = merged_res.json()["created"][0]
    assert [ch["name"] for ch in created_comp["channels"]] == ["DAPI", "RFP"]
    # Remove composite before testing 6-file DupeLens run
    assert client.delete(f"/api/files/{created_comp['id']}").status_code == 200

    # Upload second field A_0002 -> 6 files across 2 field groups
    a2_dapi = _upload_tiff(client, a2_dapi_p, "plate")
    a2_rfp = _upload_tiff(client, a2_rfp_p, "plate")
    a2_merge = _upload_tiff(client, a2_merge_p, "plate")

    pv2 = client.post("/api/dedupe/preview", json={"folders": ["plate"], "auto_group": True}).json()
    assert pv2["file_count"] == 6
    assert pv2["group_count"] == 2
    assert {g["name"] for g in pv2["groups"]} == {"A_0001", "A_0002"}

    submitted_groups: list[dict] = []
    uploaded_png_modes: dict[str, str] = {}

    def mock_dupelens_trio(request: httpx.Request) -> httpx.Response:
        import re

        path = request.url.path
        if path == "/v1/auth/verify":
            # max_groups=2 while total files=6 -> succeeds only because grouped into 2 field_groups
            return httpx.Response(200, json={"authenticated": True, "max_groups": 2, "max_images_per_group": 8, "quota_exhausted": False})
        if path == "/v1/jobs" and request.method == "POST":
            body = request.content
            body_text = body.decode("latin-1")
            m = re.search(r'name="groups"\r\n\r\n(\[.*?\])\r\n', body_text, re.S)
            assert m, "groups JSON missing from upload"
            submitted_groups.extend(json.loads(m.group(1)))
            for match in re.finditer(rb'filename="([^"]+\.png)"\r\nContent-Type: image/png\r\n\r\n(.*?)\r\n--', body, re.S):
                fname = match.group(1).decode("utf-8")
                with Image.open(io.BytesIO(match.group(2))) as im:
                    uploaded_png_modes[fname] = im.mode
            return httpx.Response(202, json={"analysis_id": "remote-trio", "status": "queued"})
        if path == "/v1/analyses/remote-trio/wait":
            return httpx.Response(200, json={"id": "remote-trio", "status": "completed", "progress": 1.0})
        if path == "/v1/analyses/remote-trio/results":
            gids = sorted({g["field_group"] for g in submitted_groups})
            assert len(gids) == 2
            return httpx.Response(
                200,
                json={
                    "analysis_id": "remote-trio",
                    "status": "completed",
                    "groups": gids,
                    "engine_results": [
                        {
                            "run": {"engine_id": "dupelens-scientific", "duration_ms": 80},
                            "pair_results": [
                                {
                                    "group_a": gids[0],
                                    "group_b": gids[1],
                                    "status": "high_confidence",
                                    "score": 0.99,
                                    "findings": [{"id": "ft-1", "overlap_fraction": 1.0, "used_channels": ["DAPI", "RFP", "Merge"], "visuals": {}}],
                                }
                            ],
                        }
                    ],
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        dupelens,
        "_CLIENT_FACTORY",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(mock_dupelens_trio), **kw),
    )

    created = client.post("/api/dedupe", json={"folders": ["plate"], "auto_group": True})
    assert created.status_code == 200, created.text
    job = _wait_dedupe(client, created.json()["id"])
    assert job["status"] == "done", job
    assert len(submitted_groups) == 6
    assert len({g["field_group"] for g in submitted_groups}) == 2
    assert {g["channel"] for g in submitted_groups} == {"DAPI", "RFP", "Merge"}

    # Verify A_0001.tiff (a1_merge) was uploaded as RGB PNG with channel="Merge"
    a1_merge_entries = [g for g in submitted_groups if g["filename"].startswith(a1_merge["id"])]
    assert len(a1_merge_entries) == 1
    assert a1_merge_entries[0]["channel"] == "Merge"
    assert uploaded_png_modes[a1_merge_entries[0]["filename"]] == "RGB"

    # One-click move of duplicate group moves all 3 files (DAPI, RFP, Merge)
    cluster = job["clusters"][0]
    keep_gid = cluster["recommended_keep_group"]
    remove_gid = [g for g in cluster["group_ids"] if g != keep_gid][0]
    moved = client.post(
        f"/api/dedupe/{job['id']}/apply",
        json={"remove_group_ids": [remove_gid], "action": "move", "target_folder": "_duplicates"},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["count"] == 3
    for fid in job["field_groups"][remove_gid]["file_ids"]:
        assert client.get(f"/api/files/{fid}").json()["folder"] == "_duplicates"
    for fid in job["field_groups"][keep_gid]["file_ids"]:
        assert client.get(f"/api/files/{fid}").json()["folder"] == "plate"
    _ = (a2_dapi, a2_rfp, a2_merge)


