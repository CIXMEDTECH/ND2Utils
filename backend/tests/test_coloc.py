from __future__ import annotations

import math

import numpy as np
import pytest

from nd2utils import coloc, coloc_plot


def _synth_correlated(h: int = 128, w: int = 128, shift_x: int = 0, seed: int = 7):
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w]
    centers = [(32, 32), (32, 90), (88, 42), (90, 92), (60, 62)]
    a = rng.normal(10.0, 2.0, size=(h, w)).clip(0, None)
    b = rng.normal(12.0, 2.0, size=(h, w)).clip(0, None)
    for cy, cx in centers:
        spot_a = 180.0 * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * 6.0**2))
        spot_b = 150.0 * np.exp(-((yy - cy) ** 2 + (xx - (cx + shift_x)) ** 2) / (2 * 6.0**2))
        a += spot_a
        b += spot_b
    return a.astype(np.float32), b.astype(np.float32)


def test_perfect_positive_coloc_and_bisection():
    a, b = _synth_correlated(shift_x=0)
    # Default threshold_method is Fiji Coloc 2's Bisection
    res = coloc.analyze_region(a, b, None, coloc.ColocParams(background_subtract=False), um_per_px=0.2)
    m = res["metrics"]
    assert m["pearson_r"] > 0.96
    assert m["pearson_r_below"] is not None and m["pearson_r_below"] <= 0.05
    assert m["r2"] > 0.92
    assert m["spearman_rho"] > 0.5
    assert m["kendall_tau"] > 0.35
    assert m["overlap_r"] > 0.96
    assert m["icq"] > 0.25
    assert res["thresholds"]["method_used"] == "bisection"
    assert res["thresholds"]["costes_converged"] is True
    assert res["ccf"]["peak_dx_px"] == 0

    # With background subtracted, Coloc 2's tM1/tM2 approach 1.0 for co-localized spots
    res_bg = coloc.analyze_region(
        coloc.subtract_background(a, 20),
        coloc.subtract_background(b, 20),
        None,
        coloc.ColocParams(threshold_method="costes"),
        um_per_px=0.2,
    )
    assert res_bg["thresholds"]["method_used"] == "costes"
    assert res_bg["metrics"]["manders_tm1"] > 0.75
    assert res_bg["metrics"]["manders_tm2"] > 0.75

    rand = coloc.costes_randomization(a, b, None, psf_px=3.0, iterations=60, um_per_px=0.2)
    assert rand["costes_p"] >= 0.95
    assert rand["p_value"] < 0.05
    assert rand["psf_px"] == 3.0
    assert rand["r_obs"] > 0.96


def test_mutually_exclusive_signals():
    h, w = 128, 128
    yy, _ = np.mgrid[0:h, 0:w]
    # Complementary spatial territories (top half vs bottom half): anti-correlated and negative ICQ
    a = np.where(yy < h // 2, 200.0, 5.0).astype(np.float32)
    b = np.where(yy >= h // 2, 200.0, 5.0).astype(np.float32)
    res = coloc.analyze_region(a, b, None, coloc.ColocParams(threshold_method="otsu"))
    m = res["metrics"]
    assert m["pearson_r"] < -0.9
    assert m["kendall_tau"] < -0.8
    # Under Coloc 2's tM1 = sum(A where B > Tb) / sum(A), non-zero floor (5 vs 200) gives 5/205 ≈ 0.0244
    assert m["manders_tm1"] == pytest.approx(5.0 / 205.0, abs=1e-3)
    assert m["manders_tm2"] == pytest.approx(5.0 / 205.0, abs=1e-3)
    assert m["icq"] < -0.4
    codes = {w_item["code"] for w_item in res["warnings"]}
    assert "negative_correlation" in codes


def test_independent_random_noise_not_significant():
    rng = np.random.default_rng(7)
    a = rng.normal(50.0, 10.0, size=(96, 96)).clip(0, None).astype(np.float32)
    b = rng.normal(50.0, 10.0, size=(96, 96)).clip(0, None).astype(np.float32)
    res = coloc.analyze_region(a, b, None, coloc.ColocParams())
    assert abs(res["metrics"]["pearson_r"]) < 0.1
    assert abs(res["metrics"]["kendall_tau"]) < 0.1
    assert abs(res["metrics"]["icq"]) < 0.05
    rand = coloc.costes_randomization(a, b, None, psf_px=3.0, iterations=100)
    assert rand["costes_p"] < 0.95
    assert rand["p_value"] > 0.05


def test_coloc2_diagnostic_warnings():
    h, w = 64, 64
    yy, xx = np.mgrid[0:h, 0:w]
    spot = 180.0 * np.exp(-((yy - 32) ** 2 + (xx - 32) ** 2) / 18.0)
    # Large offset in B + saturation at 255 + zero-heavy background in A
    a = np.where(spot > 10.0, np.minimum(255.0, spot * 3.0), 0.0).astype(np.float32)
    b = np.where(spot > 10.0, 100.0 + spot * 0.5, 0.0).astype(np.float32)
    res = coloc.analyze_region(a, b, None, coloc.ColocParams())
    codes = {w_item["code"] for w_item in res["warnings"]}
    assert "y_intercept_high" in codes
    assert "saturated_pixels" in codes
    assert "zero_heavy_background" in codes


def test_partial_overlap_manders_and_ccf_shift():
    h, w = 128, 128
    # Channel A has two equal blocks; Channel B overlaps only the first block -> tM1 ~ 0.5, tM2 ~ 1.0
    a = np.zeros((h, w), dtype=np.float32)
    b = np.zeros((h, w), dtype=np.float32)
    a[20:50, 20:50] = 100.0
    a[70:100, 70:100] = 100.0
    b[20:50, 20:50] = 100.0
    res = coloc.analyze_region(a, b, None, coloc.ColocParams(threshold_method="otsu"))
    assert res["metrics"]["manders_tm1"] == pytest.approx(0.5, abs=0.02)
    assert res["metrics"]["manders_tm2"] == pytest.approx(1.0, abs=0.02)

    # Known horizontal shift of +6 px between spots -> CCF peaks at dx = -6
    sa, sb = _synth_correlated(shift_x=6)
    ccf = coloc.van_steensel_ccf(sa, sb, None, max_shift=15, um_per_px=0.5)
    assert abs(ccf["peak_dx_px"]) == 6
    assert ccf["peak_r"] > 0.9


def test_line_profile_and_roi_masking():
    h, w = 64, 64
    ch0 = np.zeros((h, w), dtype=np.float32)
    ch1 = np.zeros((h, w), dtype=np.float32)
    ch0[30:35, 10:50] = 200.0
    ch1[30:35, 20:50] = 100.0

    lp = coloc.sample_line_profile(
        [ch0, ch1],
        [{"name": "DAPI", "color": [0, 0, 255]}, {"name": "p-IRF3", "color": [255, 0, 0]}],
        [0, 1],
        [[10, 32], [50, 32]],
        um_per_px=0.5,
        line_width=3,
        scale="raw",
        channel_a=0,
        channel_b=1,
    )
    assert lp["length_um"] == pytest.approx(20.0, abs=0.1)
    assert len(lp["channels"]) == 2
    assert max(lp["channels"][0]["values"]) == pytest.approx(200.0, abs=1.0)

    lp_norm = coloc.sample_line_profile(
        [ch0, ch1],
        [{"name": "DAPI"}, {"name": "p-IRF3"}],
        [0, 1],
        [[5, 32], [30, 32], [55, 32]],
        um_per_px=None,
        line_width=1,
        scale="normalized",
    )
    assert lp_norm["distances_um"] is None
    assert max(lp_norm["channels"][0]["values"]) == pytest.approx(100.0, abs=0.1)

    roi_mask = coloc.rasterize_roi((h, w), {"type": "rect", "points": [[20, 30], [49, 34]]})
    assert int(roi_mask.sum()) == 150
    roi_res = coloc.analyze_region(ch0, ch1, roi_mask, coloc.ColocParams(threshold_method="manual", threshold_a=10, threshold_b=10))
    assert roi_res["metrics"]["coloc_area_pct"] == pytest.approx(100.0, abs=0.1)


@pytest.mark.parametrize(
    ("fmt", "magic"),
    [
        ("png", b"\x89PNG"),
        ("jpg", b"\xff\xd8\xff"),
        ("tiff", (b"II*\x00", b"MM\x00*")),
        ("svg", b"<svg"),
        ("pdf", b"%PDF-"),
    ],
)
def test_plot_renderer_all_formats(fmt, magic):
    a, b = _synth_correlated(64, 64)
    img_res = coloc.analyze_image(
        [a, b],
        [{"name": "DAPI", "color": [0, 0, 255]}, {"name": "p-IRF3", "color": [255, 0, 0]}],
        coloc.ColocParams(),
        um_per_px=0.25,
        lines=[{"id": "l1", "name": "L1", "points": [[5, 32], [58, 32]], "line_width": 3, "scale": "raw"}],
    )
    style = coloc_plot.PlotStyle(title="BX795", dpi=150)
    ch_a = img_res["channels"][0]
    ch_b = img_res["channels"][1]
    lp = img_res["line_profiles"]["l1"]
    reg = img_res["global"]

    for chart, payload in (
        ("line_profile", {"line_profile": lp}),
        ("cytofluorogram", {"region": reg, "ch_a": ch_a, "ch_b": ch_b}),
        ("ica", {"region": reg, "ch_a": ch_a, "ch_b": ch_b}),
        ("ccf", {"region": reg}),
        ("composite", {"overlay_img": np.zeros((64, 64, 3), dtype=np.uint8), "line_profile": lp, "region": reg, "ch_a": ch_a, "ch_b": ch_b}),
    ):
        body, _, ext = coloc_plot.render_figure(chart, payload, style, fmt)
        assert ext == fmt
        assert len(body) > 200
        if isinstance(magic, tuple):
            assert body[:4] in magic
        elif fmt == "svg":
            assert magic in body[:512]
        else:
            assert body.startswith(magic)

    summary_payload = {
        "summary": {
            "groups": [
                {"group": "Ctrl", "n": 2, "metrics": {"pearson_r": {"n": 2, "mean": 0.85, "sd": 0.05}}, "values": {"pearson_r": [0.81, 0.89]}},
                {"group": "BX795", "n": 2, "metrics": {"pearson_r": {"n": 2, "mean": 0.15, "sd": 0.04}}, "values": {"pearson_r": [0.12, 0.18]}},
            ]
        },
        "metric": "pearson_r",
        "metric_label": "Pearson's r",
    }
    body, _, _ = coloc_plot.render_figure("group_summary", summary_payload, style, fmt)
    assert len(body) > 200


def test_auto_default_line_smoothing_and_serif_plot():
    a, b = _synth_correlated(64, 64)
    # Add high-frequency jitter along horizontal middle row
    rng = np.random.default_rng(7)
    a_noisy = a + rng.normal(0.0, 8.0, size=a.shape).astype(np.float32)
    b_noisy = b + rng.normal(0.0, 8.0, size=b.shape).astype(np.float32)

    default_ln = coloc.auto_default_line([a_noisy, b_noisy], 0, 1, um_per_px=0.2)
    assert default_ln["id"] == "l_auto"
    assert default_ln["name"] == "L1"
    assert len(default_ln["points"]) == 2
    assert default_ln["smooth"] == pytest.approx(1.0, abs=0.05)

    pts = default_ln["points"]
    lp_raw = coloc.sample_line_profile(
        [a_noisy, b_noisy],
        [{"name": "red", "color": [220, 38, 38]}, {"name": "Green", "color": [22, 163, 74]}],
        [0, 1],
        pts,
        um_per_px=0.2,
        line_width=1,
        smooth=0.0,
    )
    lp_smooth = coloc.sample_line_profile(
        [a_noisy, b_noisy],
        [{"name": "red", "color": [220, 38, 38]}, {"name": "Green", "color": [22, 163, 74]}],
        [0, 1],
        pts,
        um_per_px=0.2,
        line_width=1,
        smooth=1.5,
    )
    assert lp_smooth["smooth"] == pytest.approx(1.5, abs=0.01)
    diff_raw = np.std(np.diff(lp_raw["channels"][0]["values"]))
    diff_smooth = np.std(np.diff(lp_smooth["channels"][0]["values"]))
    assert diff_smooth < diff_raw

    serif_style = coloc_plot.PlotStyle(title="Test", font_family="serif")
    for fmt, magic in (("png", b"\x89PNG"), ("svg", b"<svg")):
        body, _, ext = coloc_plot.render_figure("line_profile", {"line_profile": lp_smooth}, serif_style, fmt)
        assert ext == fmt
        if fmt == "svg":
            assert magic in body[:512]
        else:
            assert body.startswith(magic)


def test_auto_default_line_per_image_hotspot_and_fixed_length():
    h, w = 80, 80
    yy, xx = np.mgrid[0:h, 0:w]
    spot1 = 220.0 * np.exp(-((yy - 16) ** 2 + (xx - 18) ** 2) / 14.0).astype(np.float32)
    spot2 = 220.0 * np.exp(-((yy - 60) ** 2 + (xx - 62) ** 2) / 14.0).astype(np.float32)

    ln1 = coloc.auto_default_line([spot1, spot1], 0, 1, um_per_px=0.2, length_um=6.0)
    ln2 = coloc.auto_default_line([spot2, spot2], 0, 1, um_per_px=0.2, length_px=24.0)

    mid_y1 = (ln1["points"][0][1] + ln1["points"][1][1]) / 2.0
    mid_y2 = (ln2["points"][0][1] + ln2["points"][1][1]) / 2.0
    assert abs(mid_y1 - 16.0) <= 3.0
    assert abs(mid_y2 - 60.0) <= 3.0
    assert abs(mid_y2 - mid_y1) > 30.0

    len1_px = math.hypot(ln1["points"][1][0] - ln1["points"][0][0], ln1["points"][1][1] - ln1["points"][0][1])
    len2_px = math.hypot(ln2["points"][1][0] - ln2["points"][0][0], ln2["points"][1][1] - ln2["points"][0][1])
    assert len1_px == pytest.approx(30.0, abs=0.5)
    assert len2_px == pytest.approx(24.0, abs=0.5)


def test_distance_unit_switching_in_plot():
    a, b = _synth_correlated(64, 64)
    lp = coloc.sample_line_profile(
        [a, b],
        [{"name": "Ch1", "color": [255, 0, 0]}, {"name": "Ch2", "color": [0, 255, 0]}],
        [0, 1],
        [[5, 32], [55, 32]],
        um_per_px=0.25,
    )
    assert lp["distances_um"] is not None
    svg_auto, _, _ = coloc_plot.render_figure("line_profile", {"line_profile": lp}, coloc_plot.PlotStyle(distance_unit="auto"), "svg")
    svg_px, _, _ = coloc_plot.render_figure("line_profile", {"line_profile": lp}, coloc_plot.PlotStyle(distance_unit="px"), "svg")
    assert b"Distance (" in svg_auto and b"\xc2\xb5m)" in svg_auto
    assert b"Distance (px)" in svg_px


def _synth_cells_3ch(h: int = 192, w: int = 192, seed: int = 19):
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w]
    dapi = rng.normal(5.0, 1.0, size=(h, w)).clip(0, None)
    cha = rng.normal(6.0, 1.0, size=(h, w)).clip(0, None)
    chb = rng.normal(6.0, 1.0, size=(h, w)).clip(0, None)

    # 4 interior cells:
    # (48, 48) and (48, 136): double-positive colocalized cytoplasm
    # (136, 48): double-positive anti-correlated cytoplasm
    # (136, 136): DAPI-only unstained cell (no ChA/ChB)
    # Plus 1 border-touching cell at (6, 96)
    cells = [
        (48.0, 48.0, "coloc"),
        (48.0, 136.0, "coloc"),
        (136.0, 48.0, "anti"),
        (136.0, 136.0, "unstained"),
        (6.0, 96.0, "coloc"),
    ]
    for cy, cx, kind in cells:
        r2 = (yy - cy) ** 2 + (xx - cx) ** 2
        dapi[r2 <= 9.0**2] += 220.0
        cyto = (r2 > 10.0**2) & (r2 <= 21.0**2)
        if kind == "coloc":
            sig = 180.0 * (0.5 + 0.5 * np.sin(xx / 2.5) * np.cos(yy / 2.5))
            cha[cyto] += sig[cyto]
            chb[cyto] += 0.9 * sig[cyto]
        elif kind == "anti":
            left = cyto & (xx < cx)
            right = cyto & (xx >= cx)
            cha[left] += 180.0
            chb[right] += 180.0

    channels_meta = [
        {"name": "DAPI", "color": [0, 0, 255]},
        {"name": "GFP", "color": [0, 255, 0]},
        {"name": "RFP", "color": [255, 0, 0]},
    ]
    return [dapi.astype(np.float32), cha.astype(np.float32), chb.astype(np.float32)], channels_meta


def test_auto_segment_rois_modes_and_holes():
    planes, meta = _synth_cells_3ch()
    assert coloc.detect_nucleus_channel(meta, len(planes)) == 0

    # 1) Nucleus mode: 4 interior nuclei when exclude_border=True, 5 when False
    nuc_rois, nuc_info = coloc.auto_segment_rois(planes, meta, 1, 2, mode="nucleus", exclude_border=True)
    assert nuc_info["kept"] == 4
    assert len(nuc_rois) == 4
    assert all(r["source"] == "auto" and r["mode"] == "nucleus" for r in nuc_rois)

    nuc_all, _ = coloc.auto_segment_rois(planes, meta, 1, 2, mode="nucleus", exclude_border=False)
    assert len(nuc_all) == 5

    # 2) Cell expand mode: larger area than nuclei & disjoint Voronoi partitions
    cell_rois, cell_info = coloc.auto_segment_rois(planes, meta, 1, 2, mode="cell_expand", expand_px=12, exclude_border=True)
    assert cell_info["expand_px"] == 12
    assert len(cell_rois) == 4
    cell_masks = [coloc.rasterize_roi((192, 192), r) for r in cell_rois]
    nuc_masks = [coloc.rasterize_roi((192, 192), r) for r in nuc_rois]
    assert sum(int(m.sum()) for m in cell_masks) > sum(int(m.sum()) for m in nuc_masks)
    overlap_sum = np.sum(np.stack(cell_masks, axis=0).astype(int), axis=0)
    assert int(overlap_sum.max()) == 1

    # 3) Cytoplasm ring mode: polygon holes exclude nucleus center and include ring
    cyto_rois, _ = coloc.auto_segment_rois(planes, meta, 1, 2, mode="cytoplasm", expand_px=12, exclude_border=True)
    assert len(cyto_rois) == 4
    assert all(len(r.get("holes") or []) == 1 for r in cyto_rois)
    first_mask = coloc.rasterize_roi((192, 192), cyto_rois[0])
    assert not bool(first_mask[48, 48])
    assert bool(first_mask[48, 62])

    # 4) Double-positive filter drops the DAPI-only unstained cell (4 -> 3)
    dp_rois, _ = coloc.auto_segment_rois(
        planes, meta, 1, 2, mode="cytoplasm", expand_px=12, exclude_border=True, double_positive_only=True
    )
    assert len(dp_rois) == 3

    # 5) Fluorescence signal mode works without DAPI
    sig_rois, _ = coloc.auto_segment_rois(planes[1:], meta[1:], 0, 1, mode="signal", exclude_border=True)
    assert len(sig_rois) >= 3

    # 6) Masked CCF on cropped ROI matches expected shift
    sa, sb = _synth_correlated(128, 128, shift_x=6)
    roi_mask = coloc.rasterize_roi((128, 128), {"type": "rect", "points": [[20, 20], [110, 110]]})
    ccf = coloc.van_steensel_ccf(sa, sb, roi_mask, max_shift=15, um_per_px=0.5)
    assert abs(ccf["peak_dx_px"]) == 6
    assert ccf["peak_r"] > 0.9
