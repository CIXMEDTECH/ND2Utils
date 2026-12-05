from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import tifffile
from conftest import ROOT

from nd2utils import naming, prepare, store

EVOS_JSON = {
    "Objective NA": 0.65,
    "ObjectiveSettings": {"Manufacturer": "EVOS", "PartNumber": "AMEP4935", "Magnification": 40.0, "NumericalAperture": 0.65},
    "Software": "Evos2 1.4",
    "MicronsPerPixel": 0.15537301516224949,
    "ChannelSettings": {"Name": "RFP", "Color": "#ffff0000"},
    "EpiChannelSettings": {"PseudoColor": "#ffff0000", "PseudoColorEnabled": True},
    "Emission Wavelength": 593.0,
}


def _evos_description(width: int, height: int, fov: float) -> str:
    return (
        '<?xml version="1.0" encoding="utf-16"?>\r\n'
        '<OME xmlns="http://www.openmicroscopy.org/Schemas/OME/2016-06">'
        '<Instrument ID="Instrument:1"><Microscope Manufacturer="Thermo Fisher Scientific" Model="EVOS M5000" /></Instrument>'
        '<Image ID="Image:1" Name="oe_-_40x_0008_RFP"><AcquisitionDate>2020-11-18T06:07:52</AcquisitionDate>'
        f'<Pixels ID="Pixels:1" DimensionOrder="XYZCT" Type="uint16" SizeX="{width}" SizeY="{height}" SizeZ="1" SizeC="1" SizeT="1" '
        f'PhysicalSizeX="{fov}" PhysicalSizeY="{fov * height / width}" PhysicalSizeZ="1">'
        '<Channel ID="Channel:RFP" Name="RFP" SamplesPerPixel="1" /><TiffData /></Pixels></Image></OME>\r\n'
        f"<!--\r\n{json.dumps(EVOS_JSON, indent=2)}\r\n-->"
    )


def _upload(client, path: Path, folder: str = "evos") -> dict:
    with path.open("rb") as fh:
        r = client.post("/api/files", params={"folder": folder}, files={"file": (path.name, fh)})
    assert r.status_code == 200, r.text
    return client.get(f"/api/files/{r.json()['id']}").json()


def _palette_tiff(path: Path, description: str | None) -> None:
    data = (np.arange(256 * 320, dtype=np.uint32).reshape(256, 320) % 256).astype(np.uint8)
    cmap = np.zeros((3, 256), np.uint16)
    cmap[0] = np.arange(256) * 257  # black → red ramp
    tifffile.imwrite(path, data, photometric="palette", colormap=cmap, description=description)


def test_evos_tiff_metadata(client, tmp_path):
    path = tmp_path / "oe_-_40x_0008_RFP.tiff"
    _palette_tiff(path, _evos_description(320, 256, 0.15537301516224949 * 320))
    rec = _upload(client, path)
    ch = rec["channels"][0]
    assert ch["name"] == "RFP" and ch["color"] == [255, 0, 0] and ch["emission_nm"] == 593.0
    assert rec["voxel_um"][0] == pytest.approx(0.155373, rel=1e-4) and rec["calibrated"] is True
    assert rec["magnification"] == 40 and rec["na"] == 0.65
    assert "40x" in rec["objective"] and "EVOS" in rec["instrument"]
    assert "MicronsPerPixel" in rec["text_info"]["Acquisition"]


def test_field_width_in_physical_size_is_converted(client, tmp_path):
    path = tmp_path / "fov.tif"
    desc = _evos_description(320, 256, 50.0).split("<!--")[0]  # OME only, no vendor JSON
    _palette_tiff(path, desc)
    rec = _upload(client, path)
    assert rec["voxel_um"][0] == pytest.approx(50.0 / 320)


def test_palette_colour_and_file_name_hints(client, tmp_path):
    path = tmp_path / "well3_20x_GFP.tif"
    tifffile.imwrite(path, np.zeros((64, 64), np.uint16))
    rec = _upload(client, path)
    assert rec["magnification"] == 20 and rec["magnification_source"] == "filename"
    assert rec["channels"][0]["name"] == "GFP" and rec["channels"][0]["color"] == [0, 255, 0]
    # A palette image without metadata takes its colour from the colormap.
    path2 = tmp_path / "plain.tif"
    _palette_tiff(path2, None)
    assert _upload(client, path2)["channels"][0]["color"] == [255, 0, 0]


def test_name_hints():
    assert naming.magnification_from_name("oe_-_4x_0008_RFP.tiff") == 4
    assert naming.magnification_from_name("img_100X.tif") == 100
    assert naming.magnification_from_name("sample_2024x.tif") is None
    assert naming.magnification_from_name("cell_1x2.tif") is None
    assert naming.fluor_from_name("a_DAPI.tif")[1] == [0, 0, 255]


def test_startup_refresh_upgrades_old_records(client, tmp_path):
    path = tmp_path / "oe_-_40x_0009_RFP.tiff"
    _palette_tiff(path, _evos_description(320, 256, 0.15537301516224949 * 320))
    rec = _upload(client, path)
    # As an older version stored it: generic channel, no optics, no revision.
    store.patch_files({rec["id"]: {"channels": [{**rec["channels"][0], "name": "Channel 1", "color": [255, 255, 255]}], "magnification": None, "meta_rev": 0}})
    prepare.backfill_metadata()
    fresh = client.get(f"/api/files/{rec['id']}").json()
    assert fresh["channels"][0]["name"] == "RFP" and fresh["channels"][0]["color"] == [255, 0, 0]
    assert fresh["magnification"] == 40 and fresh["meta_rev"] == prepare.META_REV


@pytest.mark.skipif(not (ROOT / "ND2demo" / "TIF").is_dir(), reason="local EVOS samples")
def test_real_evos_samples(client):
    for path in sorted((ROOT / "ND2demo" / "TIF").glob("*.tif*")):
        rec = _upload(client, path, "real")
        expected = naming.magnification_from_name(path.name)
        assert rec["magnification"] == expected and rec["channels"][0]["color"] == [255, 0, 0]
        assert rec["voxel_um"][0] < 2


def _evos_composite_desc(width: int, height: int, ch1_name: str, ch1_color: str, ch1_em: float, ch2_name: str, ch2_color: str, ch2_em: float) -> str:
    vendor = {
        "Software": "Evos2 1.4.1031.622-e97bca",
        "MicronsPerPixel": 1.518817,
        "CompositeGroupId": "grp-evos-rgb-1",
        "ChannelImageIds": ["cid-1", "cid-2"],
        "ObjectiveSettings": {"Manufacturer": "EVOS", "PartNumber": "AMEP4980", "Magnification": 4.0, "NumericalAperture": 0.13},
        "CompositeProperties": {
            "cid-1": {"ChannelSettings": {"Name": ch1_name, "Color": ch1_color}, "Emission Wavelength": ch1_em},
            "cid-2": {"ChannelSettings": {"Name": ch2_name, "Color": ch2_color}, "Emission Wavelength": ch2_em},
        },
    }
    return (
        '<?xml version="1.0" encoding="utf-16"?>\r\n'
        '<OME xmlns="http://www.openmicroscopy.org/Schemas/OME/2016-06">'
        '<Instrument ID="Instrument:1"><Microscope Manufacturer="Thermo Fisher Scientific" Model="EVOS M5000" /></Instrument>'
        '<Image ID="Image:1" Name="A_0011"><AcquisitionDate>2020-11-21T00:49:43+00:00</AcquisitionDate>'
        f'<Pixels ID="Pixels:1" DimensionOrder="XYZCT" Type="uint8" SizeX="{width}" SizeY="{height}" SizeZ="1" SizeC="1" SizeT="1" '
        f'PhysicalSizeX="{1.518817 * width}" PhysicalSizeY="{1.518817 * height}" PhysicalSizeZ="1">'
        f'<Channel ID="Channel:1" Name="{ch1_name}" SamplesPerPixel="1" />'
        f'<Channel ID="Channel:2" Name="{ch2_name}" SamplesPerPixel="1" />'
        '<TiffData /></Pixels></Image></OME>\r\n'
        f"<!--\r\n{json.dumps(vendor)}\r\n-->"
    )


def test_evos_composite_rgb_drops_unused_green_and_backfills_display(client, tmp_path):
    from nd2utils import ometiff

    w, h = 64, 48
    rgb = np.zeros((h, w, 3), dtype=np.uint8)
    rgb[10:25, 10:25, 0] = 210  # Red (RFP)
    rgb[20:40, 30:50, 2] = 180  # Blue (DAPI)
    # Sample 1 (Green) intentionally stays all zero

    path = tmp_path / "A_0011.tiff"
    tifffile.imwrite(
        path,
        rgb,
        photometric="rgb",
        description=_evos_composite_desc(w, h, "DAPI", "#ff0000ff", 447.0, "RFP", "#ffff0000", 593.0),
    )
    rec = _upload(client, path, "evos_comp")
    assert rec["is_rgb"] is True
    assert rec["sizes"]["C"] == 2
    assert [(c["name"], c["color"], c["emission_nm"]) for c in rec["channels"]] == [
        ("DAPI", [0, 0, 255], 447.0),
        ("RFP", [255, 0, 0], 593.0),
    ]

    slide = ometiff.open_slide(store.source_path(rec["id"]), rec["id"])
    try:
        assert slide.n_channels == 2
        assert np.array_equal(ometiff.read_region(slide, 0, 0, 0, 0, w, h), rgb[:, :, 2])
        assert np.array_equal(ometiff.read_region(slide, 0, 1, 0, 0, w, h), rgb[:, :, 0])
    finally:
        ometiff.close_slide(store.source_path(rec["id"]))

    # Simulate an older cached 3-channel RGB record and ensure backfill_metadata upgrades + clears stale display cache
    disp1 = client.get(f"/api/files/{rec['id']}/display")
    assert disp1.status_code == 200
    old_channels = [
        {"index": 0, "name": "Red", "color": [255, 0, 0]},
        {"index": 1, "name": "Green", "color": [0, 255, 0]},
        {"index": 2, "name": "Blue", "color": [0, 0, 255]},
    ]
    store.patch_files({rec["id"]: {"channels": old_channels, "sizes": {**rec["sizes"], "C": 3}, "meta_rev": 2}})
    prepare.backfill_metadata()
    prepare.wait_idle()
    fresh = client.get(f"/api/files/{rec['id']}").json()
    assert [c["name"] for c in fresh["channels"]] == ["DAPI", "RFP"]
    assert fresh["sizes"]["C"] == 2
    assert fresh["meta_rev"] == prepare.META_REV
    disp2 = client.get(f"/api/files/{rec['id']}/display")
    assert disp2.status_code == 200
    planes, _ = prepare._unpack_display(disp2.content)  # noqa: SLF001
    assert len(planes) == 2

    # Non-primary colors (e.g. Cy5 magenta #ffff00ff) must preserve full 3-channel RGB instead of dropping pixels
    path_cy5 = tmp_path / "A_0012.tiff"
    tifffile.imwrite(
        path_cy5,
        rgb,
        photometric="rgb",
        description=_evos_composite_desc(w, h, "DAPI", "#ff0000ff", 447.0, "Cy5", "#ffff00ff", 690.0),
    )
    rec_cy5 = _upload(client, path_cy5, "evos_comp")
    assert [c["name"] for c in rec_cy5["channels"]] == ["Red", "Green", "Blue"]


@pytest.mark.skipif(not (ROOT / "ND2demo" / "EdU_Check" / "A_0011.tiff").is_file(), reason="local EdU_Check sample")
def test_real_edu_check_composite_tiff_channels():
    from nd2utils import ometiff

    path = ROOT / "ND2demo" / "EdU_Check" / "A_0011.tiff"
    rec = ometiff.identify_path(path, "chk1", path.name, path.stat().st_size, 1.0)
    assert rec["is_rgb"] is True
    assert rec["sizes"]["C"] == 2
    assert [c["name"] for c in rec["channels"]] == ["DAPI", "RFP"]
    assert rec["composite_group_id"] == "2b16b487-9e7b-4005-a956-ba5d64215963"

    raw = tifffile.imread(path)
    slide = ometiff.open_slide(path, "chk1")
    try:
        assert slide.n_channels == 2
        assert np.array_equal(ometiff.read_region(slide, 0, 0, 0, 0, slide.width, slide.height), raw[:, :, 2])
        assert np.array_equal(ometiff.read_region(slide, 0, 1, 0, 0, slide.width, slide.height), raw[:, :, 0])
    finally:
        ometiff.close_slide(path)
