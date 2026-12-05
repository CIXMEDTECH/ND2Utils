from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from edu_synth import edu_field

from nd2utils import edu

DEMO = Path(__file__).resolve().parents[2] / "ND2demo" / "EdU"


def test_synthetic_counts_both_modes():
    dapi, edu_img, truth = edu_field()
    res = edu.analyze(dapi, edu_img, edu.EduParams())
    means = [n["edu"] for n in res["nuclei"]]
    c = edu.counts(means, res["auto_thresholds"]["li"], {}, len(res["edu_objects"]), [])
    # Touching nuclei are split; every nucleus is found once.
    assert abs(c["nuclei"] - truth["nuclei"]) <= 2
    assert abs(c["positive"] - truth["positive"]) <= 1
    # Independent counting also counts EdU specks outside nuclei; nucleus counting does not.
    assert c["independent"] == pytest.approx(truth["positive"] + truth["debris"], abs=2)
    assert c["ratio"] == pytest.approx(truth["positive"] / truth["nuclei"], abs=0.02)
    # Outlines are flat [x, y, …] lists around the centre.
    n = res["nuclei"][0]
    xs, ys = n["outline"][::2], n["outline"][1::2]
    assert len(xs) >= 6 and min(xs) <= n["cx"] <= max(xs) and min(ys) <= n["cy"] <= max(ys)


def test_without_splitting_touching_nuclei_merge():
    dapi, edu_img, truth = edu_field(touching=6)
    res = edu.analyze(dapi, edu_img, edu.EduParams(split_touching=False))
    assert len(res["nuclei"]) <= truth["nuclei"] - 4


def test_parameters_are_clamped_and_split():
    p = edu.EduParams.from_dict({"nucleus_factor": 99, "edu_method": "bogus", "min_area": "-5", "split_touching": 0, "edu_channel": "2"})
    assert p.nucleus_factor == 5.0 and p.edu_method == "li" and p.min_area == 0 and p.split_touching is False and p.edu_channel == 2
    a = edu.segmentation_key({"edu_threshold": 10, "count_mode": "independent"})
    b = edu.segmentation_key({"edu_threshold": 99})
    assert a == b  # classification parameters never invalidate hand edits


def test_classify_marks_and_thresholds():
    means = [1, 2, 3, 50, 60, 70]
    assert edu.classify(means, 10, {"1": "positive", "6": "excluded"}) == ["positive", "negative", "negative", "positive", "positive", "excluded"]
    c = edu.counts(means, 10, {"6": "excluded"}, 4, [1])
    assert c["nuclei"] == 5 and c["positive"] == 2 and c["independent"] == 3 and c["excluded"] == 1
    bimodal = list(np.r_[np.random.default_rng(1).normal(5, 1, 200), np.random.default_rng(2).normal(80, 10, 50)])
    for method in ("li", "log-otsu", "otsu"):
        t = edu.auto_threshold(bimodal, method)
        assert 48 <= sum(v > t for v in bimodal) <= 52, (method, t)
    assert edu.auto_threshold([3.0], "li") is None


def _rec(fid, name, channels, folder="exp"):
    return {"id": fid, "name": name, "folder": folder, "channels": channels}


def _ch(name, color=None):
    return {"index": 0, "name": name, "color": color or [255, 255, 255]}


def test_pairing_single_channel_files():
    files = [
        _rec("a", "2940+3247_0066_DAPI.tiff", [_ch("DAPI", [0, 0, 255])]),
        _rec("b", "2940+3247_0066_GFP.tiff", [_ch("GFP", [0, 255, 0])]),
        _rec("c", "2940+3247_0067_DAPI.tiff", [_ch("DAPI", [0, 0, 255])]),
        _rec("d", "2940+3247_0067_GFP.tiff", [_ch("GFP", [0, 255, 0])]),
        _rec("e", "lonely_DAPI.tif", [_ch("DAPI")]),
        _rec("f", "well1_ch00.tif", [_ch("Channel 1", [0, 0, 255])]),
        _rec("g", "well1_ch01.tif", [_ch("Channel 2", [255, 0, 0])]),
        # Same stem in another folder: not paired across folders.
        _rec("h", "2940+3247_0066_GFP.tiff", [_ch("GFP", [0, 255, 0])], folder="other"),
    ]
    units, unpaired = edu.pair_files(files)
    pairs = {u["file_id"]: u["partner"] for u in units}
    assert pairs == {"a": "b", "c": "d", "f": "g"}
    assert {u["name"] for u in units} == {"2940+3247_0066", "2940+3247_0067", "well1"}
    reasons = {u["file_id"]: u["reason"] for u in unpaired}
    assert reasons == {"e": "no_edu", "h": "no_nucleus"}


def test_pairing_prefers_requested_colour_and_multichannel():
    files = [
        _rec("a", "x_DAPI.tif", [_ch("DAPI")]),
        _rec("b", "x_GFP.tif", [_ch("GFP")]),
        _rec("c", "x_RFP.tif", [_ch("RFP")]),
        _rec("m", "multi.nd2", [{"index": 0, "name": "DAPI", "color": [0, 0, 255]}, {"index": 1, "name": "Alexa Fluor 594", "color": [255, 0, 0]}]),
        _rec("n", "nonuc.nd2", [{"index": 0, "name": "GFP", "color": [0, 255, 0]}, {"index": 1, "name": "RFP", "color": [255, 0, 0]}]),
    ]
    units, unpaired = edu.pair_files(files, "red")
    assert {u["file_id"]: u["partner"] for u in units} == {"a": "c", "m": None}
    assert [u["reason"] for u in unpaired] == ["no_nucleus"]
    units, _ = edu.pair_files(files, "auto")
    assert {u["file_id"]: u["partner"] for u in units}["a"] == "b"  # green first
    p = edu.EduParams()
    assert edu.resolve_channels(files[3]["channels"], "multi.nd2", p) == (0, 1)


@pytest.mark.skipif(not DEMO.is_dir(), reason="ND2demo fixtures are local-only")
def test_demo_evos_fields():
    import tifffile

    stems = sorted({p.name.rsplit("_", 1)[0] for p in DEMO.glob("*_DAPI.tiff")})
    assert stems
    for stem in stems:
        dapi = tifffile.imread(DEMO / f"{stem}_DAPI.tiff")
        gfp = tifffile.imread(DEMO / f"{stem}_GFP.tiff")
        res = edu.analyze(dapi, gfp)
        means = [n["edu"] for n in res["nuclei"]]
        c = edu.counts(means, res["auto_thresholds"]["li"], {}, len(res["edu_objects"]), [])
        assert 900 <= c["nuclei"] <= 1900, (stem, c)
        assert 0.15 <= c["ratio"] <= 0.35, (stem, c)
        assert 0.12 <= c["ratio_independent"] <= 0.35, (stem, c)


def test_pairing_skips_redundant_merged_files():
    # 1) DAPI + RFP + bare-stem Merge (both with and without composite_group_id), plus _Merge and merged .ome.tif
    files = [
        {"id": "d1", "name": "A_0011_DAPI.tiff", "folder": "f", "composite_group_id": "g1", "channels": [_ch("DAPI", [0, 0, 255])]},
        {"id": "r1", "name": "A_0011_RFP.tiff", "folder": "f", "composite_group_id": "g1", "channels": [_ch("RFP", [255, 0, 0])]},
        {"id": "m1", "name": "A_0011.tiff", "folder": "f", "composite_group_id": "g1", "is_rgb": True, "channels": [_ch("DAPI"), _ch("RFP")]},
        {"id": "m2", "name": "A_0011_Merge.tiff", "folder": "f", "is_rgb": True, "channels": [_ch("Red"), _ch("Green"), _ch("Blue")]},
        {"id": "m3", "name": "A_0011.ome.tif", "folder": "f", "merged": True, "merge_sources": ["d1", "r1"], "channels": [_ch("DAPI"), _ch("RFP")]},
        # Field without composite_group_id
        {"id": "d2", "name": "A_0012_DAPI.tiff", "folder": "f", "channels": [_ch("DAPI", [0, 0, 255])]},
        {"id": "r2", "name": "A_0012_RFP.tiff", "folder": "f", "channels": [_ch("RFP", [255, 0, 0])]},
        {"id": "m4", "name": "A_0012.tiff", "folder": "f", "is_rgb": True, "channels": [_ch("Red"), _ch("Green"), _ch("Blue")]},
        # Standalone merged multi-channel file with no split singles -> kept as 1 unit
        {"id": "s1", "name": "A_0013.tiff", "folder": "f", "is_rgb": True, "channels": [_ch("DAPI", [0, 0, 255]), _ch("RFP", [255, 0, 0])]},
        # Renamed single-channel EVOS pair sharing composite_group_id + merged file
        {"id": "d3", "name": "alpha.tiff", "folder": "f2", "composite_group_id": "g3", "channels": [_ch("DAPI", [0, 0, 255])]},
        {"id": "r3", "name": "beta.tiff", "folder": "f2", "composite_group_id": "g3", "channels": [_ch("RFP", [255, 0, 0])]},
        {"id": "m5", "name": "combined.tiff", "folder": "f2", "composite_group_id": "g3", "is_rgb": True, "channels": [_ch("DAPI"), _ch("RFP")]},
    ]
    units, unpaired = edu.pair_files(files)
    assert unpaired == []
    assert [(u["file_id"], u["partner"], u["name"]) for u in units] == [
        ("d1", "r1", "A_0011"),
        ("d2", "r2", "A_0012"),
        ("s1", None, "A_0013"),
        ("d3", "r3", "alpha"),
    ]


@pytest.mark.skipif(not (Path(__file__).resolve().parents[2] / "ND2demo" / "EdU_Check").is_dir(), reason="local EdU_Check sample")
def test_real_edu_check_trio_end_to_end(client, tmp_path):
    from PIL import Image
    from nd2utils import dupelens, store

    sample_dir = Path(__file__).resolve().parents[2] / "ND2demo" / "EdU_Check"
    uploaded = []
    for p in sorted(sample_dir.glob("*.tiff")):
        with p.open("rb") as fh:
            r = client.post("/api/files", params={"folder": "4x"}, files={"file": (p.name, fh)})
        assert r.status_code == 200, r.text
        uploaded.append(r.json())

    by_name = {f["name"]: f for f in uploaded}
    merged_rec = by_name["A_0011.tiff"]
    assert [c["name"] for c in merged_rec["channels"]] == ["DAPI", "RFP"]
    assert merged_rec["is_rgb"] is True

    # EdU pairing preview -> single field (DAPI + RFP), no duplicate for A_0011.tiff
    epv = client.post("/api/analyses/pairing", json={"file_ids": [f["id"] for f in uploaded], "edu_kind": "auto"})
    assert epv.status_code == 200, epv.text
    edata = epv.json()
    assert len(edata["fields"]) == 1
    assert edata["unpaired"] == []
    assert edata["fields"][0]["name"] == "A_0011"
    assert edata["fields"][0]["nucleus"] == "A_0011_DAPI.tiff"
    assert edata["fields"][0]["edu"] == "A_0011_RFP.tiff"

    # DupeLens preview -> 1 field group with all 3 files
    dpv = client.post("/api/dedupe/preview", json={"folders": ["4x"], "auto_group": True})
    assert dpv.status_code == 200, dpv.text
    ddata = dpv.json()
    assert ddata["file_count"] == 3
    assert ddata["group_count"] == 1
    assert ddata["groups"][0]["name"] == "A_0011"
    assert ddata["groups"][0]["channels"] == ["DAPI", "RFP", "Merge"]

    # DupeLens group rendering uploads A_0011.tiff as RGB PNG (channel="Merge") even though it now has 2 planes
    full_recs = [store.index_get(f["id"]) for f in uploaded]
    owner_id = str(full_recs[0][store.OWNER_FIELD])
    groups = dupelens.group_files(full_recs, auto_group=True)
    assert len(groups) == 1
    rendered = dupelens._render_group_for_upload(next(iter(groups.values())), owner_id, "channels", 8, tmp_path)  # noqa: SLF001
    assert len(rendered) == 3
    merge_items = [(p, meta) for p, meta in rendered if meta["channel"] == "Merge"]
    assert len(merge_items) == 1
    with Image.open(merge_items[0][0]) as im:
        assert im.mode == "RGB"

    # Merge channels plan only stacks A_0011_DAPI.tiff + A_0011_RFP.tiff
    mplan = client.post("/api/organize/merge-channels", json={"folder": "4x", "apply": False})
    assert mplan.status_code == 200, mplan.text
    mdata = mplan.json()
    assert mdata["group_count"] == 1
    assert set(mdata["groups"][0]["file_ids"]) == {by_name["A_0011_DAPI.tiff"]["id"], by_name["A_0011_RFP.tiff"]["id"]}
