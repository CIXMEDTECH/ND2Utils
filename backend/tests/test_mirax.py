from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image

from conftest import wait_job

from nd2utils import mirax, prepare


def test_bundle_validation(client):
    assert client.post("/api/files", files={"file": ("a.mrxs", b"x")}).status_code == 400
    data = {"filename": "a.mrxs", "size": 2, "members": [
        {"name": "a.mrxs", "size": 0}, {"name": "Slidedat.ini", "size": 1},
        {"name": "../test.dat", "size": 1},
    ]}
    assert client.post("/api/uploads/init", json=data).status_code == 400
    data["members"][2]["name"] = "Index.dat"
    uid = client.post("/api/uploads/init", json=data).json()["upload_id"]
    assert client.post(f"/api/uploads/{uid}/complete").status_code == 400
    assert not client.get("/api/files").json()["files"]


def test_original_bundle(tmp_path):
    marker = tmp_path / "slide.mrxs"
    marker.touch()
    marker.with_suffix("").mkdir()
    (tmp_path / "slide/Index.dat").write_bytes(b"index")
    dest = tmp_path / "out.zip"
    mirax.pack(dest, marker, "renamed.mrxs")
    with ZipFile(dest) as archive:
        assert archive.namelist() == ["renamed.mrxs", "renamed/Index.dat"]
        assert archive.read("renamed/Index.dat") == b"index"


DEMO = Path(__file__).resolve().parents[2] / "ND2demo/mrxsDEMO"


@pytest.mark.skipif(not DEMO.is_dir(), reason="local MIRAX samples unavailable")
def test_nested_demo(client):
    markers = sorted(DEMO.rglob("*.mrxs"))
    assert len(markers) >= 4
    tiles = set()
    ids = []
    try:
        for marker in markers:
            files = [marker, *sorted(marker.with_suffix("").glob("*.dat")), marker.with_suffix("") / "Slidedat.ini"]
            members = [{"name": f.name, "size": f.stat().st_size} for f in files]
            size = sum(m["size"] for m in members)
            folder = marker.parent.relative_to(DEMO.parent).as_posix()
            init = client.post("/api/uploads/init", json={
                "filename": marker.name, "folder": folder, "size": size, "members": members,
            })
            assert init.status_code == 200, init.text
            url = "/api/uploads/" + init.json()["upload_id"]
            for i, path in enumerate(files):
                with path.open("rb") as fh:
                    while chunk := fh.read(8 * 1024 * 1024):
                        res = client.put(url + "/chunk", params={"offset": fh.tell() - len(chunk), "member": i},
                                         files={"file": (path.name, chunk)})
                        assert res.status_code == 200, res.text
            res = client.post(url + "/complete")
            assert res.status_code == 200, res.text
            rec = res.json()
            ids.append(rec["id"])
            assert rec["size_bytes"] == size and rec["format"] == "mrxs"
            assert rec["folder"] == folder and rec["name"] == marker.name
            prepare.wait_idle()
            base = f"/api/files/{rec['id']}/slide"
            info = client.get(base).json()
            assert info["magnification"] == 20 and info["um_per_px"] == pytest.approx(0.27381, abs=1e-5)
            assert len(info["levels"]) == 9
            tile = client.get(base + "/tile?level=8&x=0&y=0")
            assert tile.status_code == 200
            tiles.add(tile.content)
            assert all(c["min"] == 0 and c["max"] == 255 for c in info["autoscale"])
            assert client.get(base + "/render", params={
                "level": 8, "x": 0, "y": 0, "d": "0,0,255,1,ff0000;1,0,255,1,00ff00;2,0,255,1,0000ff",
            }).status_code == 200
            assert client.get(base + "/tile?level=0&x=70&y=200").status_code == 200
        listing = client.get("/api/files").json()["files"]
        assert len(listing) == len(tiles) == len(markers)
        assert all(item["prepare"] == "ready" for item in listing)
        url = f"/api/files/{ids[-1]}"
        assert client.patch(url, json={"name": "renamed.mrxs", "folder": "moved"}).status_code == 200
        res = client.post(url + "/slide/export", json={"format": "png", "region": [30000, 90000, 256, 128]})
        job = wait_job(client, res.json()["id"])
        assert job["status"] == "done", job
        image = Image.open(BytesIO(client.get(f"/api/jobs/{job['id']}/download").content))
        assert image.size == (256, 128)
        with ZipFile(BytesIO(client.get(url + "/download").content)) as archive:
            assert "renamed.mrxs" in archive.namelist()
            assert "renamed/Slidedat.ini" in archive.namelist()
            assert len(archive.namelist()) == len(files)
    finally:
        for uid in ids:
            client.delete(f"/api/files/{uid}")
