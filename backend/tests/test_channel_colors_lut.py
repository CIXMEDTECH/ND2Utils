from __future__ import annotations

from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import tifffile

from conftest import wait_job
from nd2utils import nd2io
from test_lif import make_lif


def _upload(client, path: Path, folder: str = "") -> dict:
    r = client.post(
        "/api/files",
        params={"folder": folder},
        files={"file": (path.name, path.read_bytes(), "application/octet-stream")},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_lif_native_blue_and_full_display_range(client, tmp_path):
    lif_path = tmp_path / "NativeColor.lif"
    make_lif(lif_path)

    uploaded = _upload(client, lif_path)
    files = client.get("/api/files").json()["files"]
    stack = next(f for f in files if f["name"] == "Stack")
    single = next(f for f in files if f["name"] == "Series 1.5x")

    assert stack["channels"][0]["color"] == [0, 0, 255]
    assert stack["channels"][0]["lut_min"] == 0.0
    assert stack["channels"][0]["lut_max"] == 4095.0
    assert single["channels"][0]["lut_min"] == 0.0
    assert single["channels"][0]["lut_max"] == 255.0

    # Export with default use_file_lut=True: strict native blue [0, 0, 255] and full 0..4095 range.
    resp = client.post(
        "/api/export",
        json={
            "file_ids": [stack["id"]],
            "format": "tiff",
            "scope": "current",
            "channels_mode": "split",
            "scale_bar": False,
            "separate_scale_bar": False,
            "include_metadata": False,
        },
    )
    assert resp.status_code == 200, resp.text
    job = wait_job(client, resp.json()["id"])
    assert job["status"] == "done", job
    zbytes = client.get(f"/api/jobs/{job['id']}/download").content
    with ZipFile(BytesIO(zbytes)) as zf:
        ch0_name = next(n for n in zf.namelist() if "Channel_1" in n and n.endswith(".tif"))
        img = tifffile.imread(BytesIO(zf.read(ch0_name)))
        assert img.dtype == np.uint8
        # Pure blue: R and G must stay 0 everywhere.
        assert int(img[..., 0].max()) == 0
        assert int(img[..., 1].max()) == 0
        assert int(img[..., 2].max()) > 100

    # Export with use_file_lut=False and display_color_overrides={"blue": [40, 110, 255]}:
    resp_custom = client.post(
        "/api/export",
        json={
            "file_ids": [stack["id"]],
            "format": "tiff",
            "scope": "current",
            "channels_mode": "split",
            "scale_bar": False,
            "separate_scale_bar": False,
            "include_metadata": False,
            "use_file_lut": False,
            "display_color_overrides": {"blue": [40, 110, 255]},
        },
    )
    assert resp_custom.status_code == 200, resp_custom.text
    job_custom = wait_job(client, resp_custom.json()["id"])
    assert job_custom["status"] == "done", job_custom
    zbytes_custom = client.get(f"/api/jobs/{job_custom['id']}/download").content
    with ZipFile(BytesIO(zbytes_custom)) as zf:
        ch0_name = next(n for n in zf.namelist() if "Channel_1" in n and n.endswith(".tif"))
        img_custom = tifffile.imread(BytesIO(zf.read(ch0_name)))
        assert int(img_custom[..., 2].max()) == 255
        assert int(img_custom[..., 0].max()) == 40
        assert int(img_custom[..., 1].max()) == 110


def test_nd2_lut_from_custom_scales_to_12bit(sample_files):
    # Synthetic 16-bit CompLutParam scaled to 12-bit data_max (4095.0)
    custom = {
        "LUTDataV1_0": {
            "LutParam": {
                "CompLutParam": {
                    "00": {"i0000000000": 8190, "i0000000001": 65535, "GammaSrc": 1.0, "MaxDst": 65535},
                    "01": {"i0000000000": 16380, "i0000000001": 32768, "GammaSrc": 1.2, "MaxDst": 65535},
                }
            }
        }
    }
    luts = nd2io._lut_from_custom(custom, 2, data_max=4095.0)  # noqa: SLF001
    assert abs(luts[0][0] - (8190 * 4095.0 / 65535.0)) < 1e-3
    assert abs(luts[0][1] - 4095.0) < 1e-3
    assert abs(luts[1][0] - (16380 * 4095.0 / 65535.0)) < 1e-3
    assert abs(luts[1][1] - (32768 * 4095.0 / 65535.0)) < 1e-3
    assert luts[1][2] == 1.2

    # Real sample ND2 files also report lut_max within their bit depth
    rec = nd2io.identify_path(sample_files[0], "fid", sample_files[0].name, sample_files[0].stat().st_size, 0.0)
    for ch in rec["channels"]:
        assert ch["suggested_max"] > 0
        if ch["lut_max"] is not None:
            assert ch["lut_max"] <= ch["suggested_max"] + 1e-3


def test_slide_export_respects_use_file_lut(client, tmp_path):
    # Dim 16-bit image (max value 2000 out of 65535) with explicit channel color & full range
    arr = np.full((1, 32, 32), 2000, dtype=np.uint16)
    slide_path = tmp_path / "dim_slide.ome.tiff"
    tifffile.imwrite(
        slide_path,
        arr,
        photometric="minisblack",
        ome=True,
        metadata={
            "axes": "CYX",
            "Channel": {"Name": ["DAPI"], "Color": [65535]},  # 0x0000FFFF -> [0, 0, 255]
        },
    )
    uploaded = _upload(client, slide_path)
    fid = uploaded["id"]

    # use_file_lut=True uses native 0..65535 range and [0, 0, 255] color -> 2000/65535*255 ≈ 8
    r_native = client.post(
        f"/api/files/{fid}/slide/export",
        json={
            "format": "png",
            "region": [0, 0, 32, 32],
            "level": 0,
            "channels": [0],
            "luts": [{"min": 0, "max": 2000, "gamma": 1.0, "visible": True, "color": [40, 110, 255]}],
            "scale_bar": False,
            "use_file_lut": True,
        },
    )
    assert r_native.status_code == 200, r_native.text
    j_native = wait_job(client, r_native.json()["id"])
    assert j_native["status"] == "done", j_native
    from PIL import Image

    img_native = np.asarray(Image.open(BytesIO(client.get(f"/api/jobs/{j_native['id']}/download").content)))
    assert int(img_native[..., 0].max()) == 0
    assert int(img_native[..., 1].max()) == 0
    assert 6 <= int(img_native[..., 2].max()) <= 10

    # use_file_lut=False applies the request's custom LUT [0, 2000] and color [40, 110, 255]
    r_custom = client.post(
        f"/api/files/{fid}/slide/export",
        json={
            "format": "png",
            "region": [0, 0, 32, 32],
            "level": 0,
            "channels": [0],
            "luts": [{"min": 0, "max": 2000, "gamma": 1.0, "visible": True, "color": [40, 110, 255]}],
            "scale_bar": False,
            "use_file_lut": False,
        },
    )
    assert r_custom.status_code == 200, r_custom.text
    j_custom = wait_job(client, r_custom.json()["id"])
    assert j_custom["status"] == "done", j_custom
    img_custom = np.asarray(Image.open(BytesIO(client.get(f"/api/jobs/{j_custom['id']}/download").content)))
    assert img_custom[0, 0].tolist() == [40, 110, 255]
