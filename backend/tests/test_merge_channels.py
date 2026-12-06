from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import tifffile
from conftest import ROOT

from nd2utils import field_groups, ometiff, prepare


def _evos_ome_desc(image_name: str, channel_name: str, color_hex: str, emission_nm: float, group_id: str | None) -> str:
    vendor = {
        "Software": "Evos2 1.4",
        "MicronsPerPixel": 0.6142,
        "ObjectiveSettings": {"Manufacturer": "EVOS", "PartNumber": "AMEP4633", "Magnification": 10.0, "NumericalAperture": 0.25},
        "ChannelSettings": {"Name": channel_name, "Color": color_hex},
        "Emission Wavelength": emission_nm,
    }
    if group_id:
        vendor["CompositeGroupId"] = group_id
    return (
        '<?xml version="1.0" encoding="utf-16"?>\r\n'
        '<OME xmlns="http://www.openmicroscopy.org/Schemas/OME/2016-06">'
        '<Instrument ID="Instrument:1"><Microscope Manufacturer="Thermo Fisher Scientific" Model="EVOS M5000" /></Instrument>'
        f'<Image ID="Image:1" Name="{image_name}"><AcquisitionDate>2026-06-18T08:35:05+00:00</AcquisitionDate>'
        '<Pixels ID="Pixels:1" DimensionOrder="XYZCT" Type="uint8" SizeX="64" SizeY="48" SizeZ="1" SizeC="1" SizeT="1" '
        'PhysicalSizeX="39.3088" PhysicalSizeY="29.4816" PhysicalSizeZ="1">'
        f'<Channel ID="Channel:{channel_name}" Name="{channel_name}" SamplesPerPixel="1" /><TiffData /></Pixels></Image></OME>\r\n'
        f"<!--\r\n{json.dumps(vendor)}\r\n-->"
    )


def _write_evos_tiff(path: Path, arr: np.ndarray, *, channel_name: str, color_hex: str, emission_nm: float, group_id: str | None) -> None:
    desc = _evos_ome_desc(path.stem, channel_name, color_hex, emission_nm, group_id)
    tifffile.imwrite(path, arr, photometric="minisblack", description=desc)


def _upload(client, path: Path, folder: str) -> dict:
    with path.open("rb") as fh:
        res = client.post("/api/files", params={"folder": folder}, files={"file": (path.name, fh)})
    assert res.status_code == 200, res.text
    return res.json()


def test_evos_composite_group_id_extraction_and_renamed_grouping(client, tmp_path):
    arr1 = np.full((48, 64), 40, dtype=np.uint8)
    arr1[10:25, 10:25] = 200
    arr2 = np.full((48, 64), 10, dtype=np.uint8)
    arr2[20:40, 30:55] = 220

    # Completely unrelated filenames sharing CompositeGroupId
    p_a = tmp_path / "alpha.tiff"
    p_b = tmp_path / "beta.tiff"
    p_c = tmp_path / "gamma.tiff"
    p_d = tmp_path / "delta.tiff"
    _write_evos_tiff(p_a, arr1, channel_name="DAPI", color_hex="#ff0000ff", emission_nm=447.0, group_id="grp-evos-1")
    _write_evos_tiff(p_b, arr2, channel_name="GFP", color_hex="#ff00ff00", emission_nm=510.0, group_id="grp-evos-1")
    _write_evos_tiff(p_c, arr1, channel_name="DAPI", color_hex="#ff0000ff", emission_nm=447.0, group_id="grp-evos-2")
    _write_evos_tiff(p_d, arr2, channel_name="GFP", color_hex="#ff00ff00", emission_nm=510.0, group_id="grp-evos-2")

    f_a = _upload(client, p_a, "evos_renamed")
    f_b = _upload(client, p_b, "evos_renamed")
    f_c = _upload(client, p_c, "evos_renamed")
    f_d = _upload(client, p_d, "evos_renamed")
    assert f_a["composite_group_id"] == "grp-evos-1"
    assert f_b["composite_group_id"] == "grp-evos-1"

    # DupeLens preview groups 4 renamed files into 2 field groups via CompositeGroupId
    pv = client.post("/api/dedupe/preview", json={"folders": ["evos_renamed"], "auto_group": True}).json()
    assert pv["file_count"] == 4
    assert pv["group_count"] == 2
    assert pv["multi_file_groups"] == 2
    assert all(g["match_reason"] == "metadata_group_id" for g in pv["groups"])

    # Merge preview & apply (keep source files)
    plan = client.post("/api/organize/merge-channels", json={"folder": "evos_renamed", "apply": False}).json()
    assert plan["group_count"] == 2
    assert plan["source_file_count"] == 4

    merged = client.post(
        "/api/organize/merge-channels",
        json={"folder": "evos_renamed", "apply": True, "source_action": "keep"},
    )
    assert merged.status_code == 200, merged.text
    mdata = merged.json()
    assert mdata["created_count"] == 2
    new_rec = mdata["created"][0]
    assert new_rec["merged"] is True
    assert prepare.is_slide(new_rec) is False
    assert [ch["name"] for ch in new_rec["channels"]] == ["DAPI", "GFP"]
    assert new_rec["magnification"] == 10.0
    assert new_rec["voxel_um"][0] == pytest.approx(0.6142, rel=1e-3)

    # Merged file supports independent channel toggling and display streaming like native ND2
    disp = client.get(f"/api/files/{new_rec['id']}/display")
    assert disp.status_code == 200
    p_dapi = client.get(f"/api/files/{new_rec['id']}/preview", params={"visible": "1,0"})
    p_gfp = client.get(f"/api/files/{new_rec['id']}/preview", params={"visible": "0,1"})
    assert p_dapi.status_code == 200 and p_gfp.status_code == 200
    assert p_dapi.content != p_gfp.content

    # Renaming merged .ome.tif works
    rn = client.patch(f"/api/files/{new_rec['id']}", json={"name": "field_merged.ome.tif"})
    assert rn.status_code == 200
    assert rn.json()["name"] == "field_merged.ome.tif"

    # Keep kept the 4 original files; total files in folder = 4 + 2
    listing = client.get("/api/files").json()["files"]
    assert len([f for f in listing if f["folder"] == "evos_renamed"]) == 6
    _ = (f_c, f_d)


def test_custom_metadata_channel_and_prefix_fallback():
    # Custom marker names in metadata + arbitrary suffixes in filename -> Tier 2 & Tier 3
    recs = [
        {
            "id": "1",
            "name": "fov01_Ki67.tif",
            "folder": "f",
            "width": 512,
            "height": 512,
            "channels": [{"name": "Ki67", "color": [0, 255, 0], "emission_nm": 520.0}],
            "size_bytes": 100,
        },
        {
            "id": "2",
            "name": "fov01_NeuN.tif",
            "folder": "f",
            "width": 512,
            "height": 512,
            "channels": [{"name": "NeuN", "color": [255, 0, 0], "emission_nm": 610.0}],
            "size_bytes": 100,
        },
        # Tier 3: arbitrary suffix _chA / _chB with distinct metadata channels & close timestamps
        {
            "id": "3",
            "name": "slide2_chA.tif",
            "folder": "f",
            "width": 512,
            "height": 512,
            "acquired": "2026-06-18T08:35:05+00:00",
            "channels": [{"name": "Channel 1", "color": [0, 0, 255], "emission_nm": 447.0}],
            "size_bytes": 100,
        },
        {
            "id": "4",
            "name": "slide2_chB.tif",
            "folder": "f",
            "width": 512,
            "height": 512,
            "acquired": "2026-06-18T08:35:07+00:00",
            "channels": [{"name": "Channel 1", "color": [0, 255, 0], "emission_nm": 510.0}],
            "size_bytes": 100,
        },
    ]
    groups = field_groups.group_files(recs, auto_group=True, for_merge=True)
    assert len(groups) == 2
    by_name = {g["name"]: g for g in groups.values()}
    assert by_name["fov01"]["match_reason"] == "filename_and_channel"
    assert set(by_name["fov01"]["file_ids"]) == {"1", "2"}
    assert by_name["slide2"]["match_reason"] == "prefix_and_metadata"
    assert set(by_name["slide2"]["file_ids"]) == {"3", "4"}


def test_real_nd2demo_edu_merge_archive_and_delete(client, tmp_path):
    edu_dir = ROOT / "ND2demo" / "EdU"
    tiffs = sorted(edu_dir.glob("*.tiff")) if edu_dir.is_dir() else []
    if len(tiffs) < 2:
        pytest.skip("ND2demo/EdU fixtures are local-only")

    for p in tiffs:
        rec = _upload(client, p, "edu_demo")
        assert rec["composite_group_id"]

    plan = client.post("/api/organize/merge-channels", json={"folder": "edu_demo", "apply": False}).json()
    assert plan["group_count"] == 3
    assert plan["source_file_count"] == 6
    assert all(g["match_reason"] == "metadata_group_id" for g in plan["groups"])

    # Merge + archive source single-channel files
    res = client.post(
        "/api/organize/merge-channels",
        json={"folder": "edu_demo", "apply": True, "source_action": "archive"},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["created_count"] == 3
    assert data["source_count"] == 6
    assert data["undo"] is not None

    listing = client.get("/api/files").json()["files"]
    in_root = [f for f in listing if f["folder"] == "edu_demo"]
    in_archive = [f for f in listing if f["folder"] == "edu_demo/_single_channels"]
    assert len(in_root) == 3
    assert len(in_archive) == 6
    assert all(f["merged"] is True and len(f["channels"]) == 2 for f in in_root)

    # Undo archive moves the 6 single-channel files back
    undone = client.post("/api/items/undo-move", json=data["undo"])
    assert undone.status_code == 200
    assert undone.json()["restored"] == 6
    listing2 = client.get("/api/files").json()["files"]
    assert len([f for f in listing2 if f["folder"] == "edu_demo"]) == 9

    # Test delete source action on one newly created temp group
    p1 = tmp_path / "del_001_DAPI.tif"
    p2 = tmp_path / "del_001_GFP.tif"
    tifffile.imwrite(p1, np.zeros((32, 32), dtype=np.uint16))
    tifffile.imwrite(p2, np.ones((32, 32), dtype=np.uint16) * 500)
    f1 = _upload(client, p1, "del_test")
    f2 = _upload(client, p2, "del_test")
    res_del = client.post(
        "/api/organize/merge-channels",
        json={"folder": "del_test", "apply": True, "source_action": "delete"},
    )
    assert res_del.status_code == 200
    assert res_del.json()["created_count"] == 1
    assert client.get(f"/api/files/{f1['id']}").status_code == 404
    assert client.get(f"/api/files/{f2['id']}").status_code == 404


def test_rgb_tiff_identify_and_bare_stem_edge_cases(tmp_path):
    rgb = np.zeros((48, 64, 3), dtype=np.uint8)
    rgb[:, :, 0] = 180
    rgb[:, :, 2] = 90
    rgb_path = tmp_path / "A_0001.tiff"
    tifffile.imwrite(rgb_path, rgb, photometric="rgb")

    identified = ometiff.identify_path(rgb_path, "rgb1", "A_0001.tiff", rgb_path.stat().st_size, 1.0)
    assert identified["is_rgb"] is True
    assert [c["name"] for c in identified["channels"]] == ["Red", "Green", "Blue"]

    # 1) 2-file pair: A_0001_DAPI.tiff + A_0001.tiff (RGB)
    pair = [
        {"id": "1", "name": "A_0001_DAPI.tiff", "folder": "f", "width": 64, "height": 48, "channels": [{"name": "Channel 1"}], "size_bytes": 10},
        {"id": "2", "name": "A_0001.tiff", "folder": "f", "width": 64, "height": 48, "is_rgb": False, "channels": [{"name": "Red"}, {"name": "Green"}, {"name": "Blue"}], "size_bytes": 30},
    ]
    g_pair = field_groups.group_files(pair, auto_group=True, for_merge=False)
    assert len(g_pair) == 1
    only_pair = next(iter(g_pair.values()))
    assert only_pair["name"] == "A_0001"
    assert only_pair["channels"] == ["DAPI", "Merge"]
    # Excluded in for_merge=True
    assert len(field_groups.group_files(pair, auto_group=True, for_merge=True)) == 2

    # 2) Tier 1 CompositeGroupId on DAPI+RFP + bare-stem RGB A_0001.tiff WITHOUT CompositeGroupId
    tier1_plus_bare = [
        {"id": "1", "name": "A_0001_DAPI.tiff", "folder": "f", "width": 64, "height": 48, "composite_group_id": "cg-1", "channels": [{"name": "DAPI"}], "size_bytes": 10},
        {"id": "2", "name": "A_0001_RFP.tiff", "folder": "f", "width": 64, "height": 48, "composite_group_id": "cg-1", "channels": [{"name": "RFP"}], "size_bytes": 10},
        {"id": "3", "name": "A_0001.tiff", "folder": "f", "width": 64, "height": 48, "is_rgb": True, "channels": [{"name": "Red"}, {"name": "Green"}, {"name": "Blue"}], "size_bytes": 30},
    ]
    g_t1 = field_groups.group_files(tier1_plus_bare, auto_group=True, for_merge=False)
    assert len(g_t1) == 1
    only_t1 = next(iter(g_t1.values()))
    assert set(only_t1["file_ids"]) == {"1", "2", "3"}
    assert only_t1["channels"] == ["DAPI", "RFP", "Merge"]

    # 3) Grayscale bare-stem A_0001.tiff attaches as Merge, while mismatched size/folder stays separate
    gray_and_mismatch = [
        {"id": "1", "name": "A_0001_DAPI.tiff", "folder": "f", "width": 64, "height": 48, "channels": [{"name": "Channel 1"}], "size_bytes": 10},
        {"id": "2", "name": "A_0001_RFP.tiff", "folder": "f", "width": 64, "height": 48, "channels": [{"name": "Channel 1"}], "size_bytes": 10},
        {"id": "3", "name": "A_0001.tiff", "folder": "f", "width": 64, "height": 48, "is_rgb": False, "channels": [{"name": "Channel 1"}], "size_bytes": 10},
        {"id": "4", "name": "A_0001.tiff", "folder": "f", "width": 128, "height": 96, "is_rgb": True, "channels": [{"name": "Red"}, {"name": "Green"}, {"name": "Blue"}], "size_bytes": 10},
        {"id": "5", "name": "A_0001.tiff", "folder": "other", "width": 64, "height": 48, "is_rgb": True, "channels": [{"name": "Red"}, {"name": "Green"}, {"name": "Blue"}], "size_bytes": 10},
    ]
    g_gray = field_groups.group_files(gray_and_mismatch, auto_group=True, for_merge=False)
    assert len(g_gray) == 3
    merged_g = [g for g in g_gray.values() if len(g["file_ids"]) > 1][0]
    assert set(merged_g["file_ids"]) == {"1", "2", "3"}
    assert merged_g["channels"] == ["DAPI", "RFP", "Merge"]

