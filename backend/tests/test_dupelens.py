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
