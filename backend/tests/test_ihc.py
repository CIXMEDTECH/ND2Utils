import numpy as np
import pytest
from scipy import ndimage as ndi
from skimage import morphology

from nd2utils import ihc, ihc_regions

H = np.array([0.650, 0.704, 0.286])
D = np.array([0.268, 0.570, 0.776])
LEVELS = [0.0, 0.3, 0.5, 0.8]  # negative, 1+, 2+, 3+ against thresholds 0.2 / 0.4 / 0.6
COUNTS = [40, 20, 15, 10]


def synthetic(noise=4.0, blur=1.2, spacing=45, size=1200, seed=1):
    rng = np.random.default_rng(seed)
    od = np.zeros((size, size, 3), np.float32)
    yy, xx = np.mgrid[:size, :size]
    grid = [(y, x) for y in range(30, size - 30, spacing) for x in range(30, size - 30, spacing)]
    rng.shuffle(grid)
    k = 0
    for lv, n in zip(LEVELS, COUNTS):
        for _ in range(n):
            cy, cx = grid[k]
            k += 1
            od[(yy - cy) ** 2 + (xx - cx) ** 2 < 81] = 0.5 * H + lv * D
    if blur:
        od = np.stack([ndi.gaussian_filter(od[..., c], blur) for c in range(3)], -1)
    od += 0.04 * np.array([0.3, 0.5, 0.4])
    img = 235 * 10 ** (-od) + rng.normal(0, noise, od.shape)
    img = img.clip(0, 255).astype(np.uint8)
    return ihc.array_source([img[..., 0], img[..., 1], img[..., 2]], 0.5)


def test_deconvolution_separates_stains():
    inv = ihc.stain_matrix(ihc.IhcParams())
    od = (0.4 * H + 0.7 * D)[None, None, :].astype(np.float32)
    h, d = ihc.deconvolve(od, inv)
    assert h[0, 0] == pytest.approx(0.4, abs=0.01)
    assert d[0, 0] == pytest.approx(0.7, abs=0.01)


@pytest.mark.parametrize("tile", [2048, 256])
@pytest.mark.parametrize("spacing", [45, 17])
def test_scores_match_ground_truth(tile, spacing):
    p = ihc.IhcParams.from_dict({"tile_px": tile})
    s = ihc.summarize(ihc.analyze(synthetic(spacing=spacing), p), p)
    assert [s["n_negative"], s["n_1plus"], s["n_2plus"], s["n_3plus"]] == COUNTS
    assert s["h_score"] == pytest.approx((20 + 30 + 30) / 85 * 100)
    assert s["positive_pct"] == pytest.approx(45 / 85 * 100)
    assert s["allred_proportion"] == 4 and s["irs_proportion"] == 3


def test_rescoring_without_redetection():
    p = ihc.IhcParams()
    res = ihc.analyze(synthetic(), p)
    strict = ihc.score(res["hist"]["nucleus"], [0.45, 0.55, 0.7])
    assert strict["n_negative"] == 60 and strict["n_3plus"] == 10
    cls = ihc.classify(res["cells"]["nucleus"], p.thresholds)
    assert np.bincount(cls, minlength=4).tolist() == COUNTS


def test_blank_image_and_uncalibrated():
    blank = ihc.array_source([np.full((300, 300), 240, np.uint8)] * 3, 0.5)
    assert ihc.summarize(ihc.analyze(blank, ihc.IhcParams()), ihc.IhcParams())["n_cells"] == 0
    with pytest.raises(ValueError):
        ihc.analyze(ihc.array_source([np.zeros((50, 50), np.uint8)] * 3, 0.0), ihc.IhcParams())


def test_score_bins():
    assert [ihc.allred_proportion(x) for x in (0, 0.5, 5, 20, 50, 90)] == [0, 1, 2, 3, 4, 5]
    assert [ihc.irs_proportion(x) for x in (0, 5, 30, 70, 95)] == [0, 1, 2, 3, 4]


@pytest.mark.parametrize("level,sigma", [(1.2, 4), (1.2, 3), (0.3, 6)])  # sparse, sparse, dense (skimage fallback)
def test_h_peaks_match_skimage(level, sigma):
    noise = ndi.gaussian_filter(np.random.default_rng(0).normal(size=(500, 500)), sigma)
    dist = ndi.distance_transform_edt(noise / noise.std() > level)
    f, where = ndi.gaussian_filter(dist, 1.0), dist > 2.1
    expected = morphology.h_maxima(f, 0.5).astype(bool) & where
    assert expected.any()
    assert np.array_equal(ihc._h_peaks(f, 0.5, where), expected)


def test_closing_near_the_mask_equals_closing_everywhere():
    mask = np.zeros((120, 150), bool)
    mask[0:20, 0:30] = mask[24:40, 5:30] = mask[60:70, 100:110] = mask[60:70, 114:120] = True
    r = 5.0
    dil = ndi.distance_transform_edt(~mask) <= r
    assert np.array_equal(ihc._close(mask, r), ndi.distance_transform_edt(dil) > r)


@pytest.mark.parametrize("tissue_od, ink", [(0.06, False), (0.06, True), (0.1, True), (0.6, False)])
def test_automatic_tissue_threshold(tissue_od, ink):
    """A mostly unscanned (pure white) slide: pale or dark tissue, with and without marker pen."""
    rng = np.random.default_rng(0)
    od = np.zeros((1200, 1200), np.float32)
    od[300:900, 300:900] = rng.lognormal(np.log(0.006), 0.3, (600, 600))  # scanned glass
    od[400:800, 400:800] = rng.lognormal(np.log(tissue_od), 0.35, (400, 400))
    if ink:
        od[300:900, 310:350] = 3.0
    rgb = (255 * 10 ** -(od[..., None] * np.array([0.4, 0.45, 0.15]))).round().astype(np.uint8)
    tissue = ihc.tissue_overview(ihc.array_source(list(np.moveaxis(rgb, -1, 0)), 4.0), ihc.IhcParams())
    assert tissue.found and ihc.TISSUE_OD_RANGE[0] <= tissue.od <= ihc.TISSUE_OD_RANGE[1]
    assert tissue.mask[410:790, 410:790].mean() > 0.97
    glass = tissue.mask.copy()
    glass[390:810, 390:810] = glass[290:910, 300:360] = False
    assert glass.mean() < 0.002


def test_tissue_threshold_can_be_fixed():
    d = np.full((200, 200), 0.1, np.float32)
    density = ihc.Density(d, np.zeros_like(d), 4.0, [255.0] * 3)
    assert not ihc.find_tissue(density, ihc.IhcParams(tissue_od=0.15)).found
    t = ihc.find_tissue(density, ihc.IhcParams(tissue_od=0.05))
    assert t.found and t.od == 0.05
    assert ihc.auto_tissue_od(np.zeros((50, 50), np.float32)) == ihc.TISSUE_OD_RANGE[1]  # nothing to go by


def _slide_with(areas, um=4.0, size=600):
    """White slide with (rows, cols, OD of R/G/B) painted on it."""
    od = np.zeros((size, size, 3))
    for rows, cols, v in areas:
        od[rows, cols] = v
    return ihc.array_source(list(np.moveaxis((255 * 10**-od).round().astype(np.uint8), -1, 0)), um)




def test_pen_is_left_out_also_as_a_circle_around_the_tissue():
    s = np.s_
    pen = [(s[50:550, 50:70], 1.5), (s[50:550, 530:550], 1.5), (s[50:70, 50:550], 1.5), (s[530:550, 50:550], 1.5)]
    src = _slide_with([(r, c, v) for (r, c), v in pen] + [(*s[200:400, 200:400], 0.15 * H)])
    t = ihc.tissue_overview(src, ihc.IhcParams())
    assert t.found and all(t.ink[r, c].all() for (r, c), _ in pen)
    assert t.mask[205:395, 205:395].all() and not (t.mask & t.ink).any()
    assert abs(t.mask.sum() / 200**2 - 1) < 0.1  # neither the pen nor the glass inside the circle
    off = ihc.tissue_overview(src, ihc.IhcParams(exclude_ink=False))
    assert off.ink is None and off.mask[60, 300] and off.ink_area_mm2 == 0


@pytest.mark.parametrize("od", [2.0 * D, 1.5 * D + 0.3 * H, 1.2 * H, 0.2 * H + 0.2 * D, 0.5 * H + 0.5 * D])
def test_strong_staining_is_not_pen(od):
    src = _slide_with([(*np.s_[200:400, 200:400], od)])
    t = ihc.tissue_overview(src, ihc.IhcParams())
    assert t.ink is None and t.mask[205:395, 205:395].all()


def test_small_black_specks_are_not_pen():
    src = _slide_with([(*np.s_[100:400, 100:400], 0.2 * H), (*np.s_[250:260, 250:260], 2.0)])
    assert ihc.tissue_overview(src, ihc.IhcParams()).ink is None


def test_cells_under_pen_are_not_counted():
    """Scratches in the ink look like nuclei; only those outside it count."""
    yy, xx = np.mgrid[-8:9, -8:9]
    disk = yy**2 + xx**2 < 64
    od = np.zeros((1200, 1200, 3))
    od[:, :500] = 0.9
    for y in range(40, 1180, 50):
        for x in range(40, 1180, 50):
            od[y - 8 : y + 9, x - 8 : x + 9][disk] = 2.2 if x < 500 else 0.5 * H + 0.5 * D
    src = ihc.array_source(list(np.moveaxis((255 * 10**-od).round().astype(np.uint8), -1, 0)), 0.5)
    on, off = (ihc.analyze(src, ihc.IhcParams(tile_px=512, exclude_ink=v)) for v in (True, False))
    assert on["cells"]["x_um"].min() > 250 + ihc.INK_MARGIN_UM - 2
    assert len(off["cells"]["x_um"]) > 1.5 * len(on["cells"]["x_um"]) > 200
    assert on["ink_area_mm2"] == pytest.approx(0.6 * (0.25 + ihc.INK_MARGIN_UM / 1000), rel=0.05) and off["ink_area_mm2"] == 0
    region = ihc.preview_region(src, ihc.IhcParams(), 0, 0, 600, 600)
    assert region["cells"]["x_um"].min() > 250 + ihc.INK_MARGIN_UM - 2


def test_saved_analyses_keep_counting_everything():
    new = ihc.IhcParams().to_dict()
    assert new["exclude_ink"] and ihc.IhcParams.from_dict({}).exclude_ink and ihc.IhcParams.from_dict({"tissue_od": 0.1}).exclude_ink
    old = {k: v for k, v in new.items() if k not in ("exclude_ink", "ink_od", "tissue_only")}
    assert not ihc.IhcParams.from_dict(old).exclude_ink and not ihc.IhcParams.from_dict(old).tissue_only
    newer = ihc.IhcParams.from_dict({**old, "exclude_ink": True, "ink_od": 0.4})
    assert newer.exclude_ink and newer.ink_od == 0.4 and not newer.tissue_only
    assert new["tissue_only"] and ihc.IhcParams.from_dict(new).tissue_only


def _nuclei(size, um, tissue, debris, seed=0):
    """Slide with nuclei in a tissue rectangle and single dark specks on the glass."""
    od = np.zeros((size, size, 3), np.float32)
    yy, xx = np.mgrid[-5:6, -5:6]
    disk = yy**2 + xx**2 < 25
    rows, cols = tissue
    od[rows, cols] = 0.08 * H
    rng = np.random.default_rng(seed)
    for y in range(rows.start + 15, rows.stop - 15, 24):
        for x in range(cols.start + 15, cols.stop - 15, 24):
            od[y - 5 : y + 6, x - 5 : x + 6][disk] = 0.4 * H + rng.choice([0, 0.4, 0.8]) * D
    for y, x in debris:
        od[y - 5 : y + 6, x - 5 : x + 6][disk] = 0.5 * H + 0.5 * D
    rgb = (245 * 10**-od + rng.normal(0, 1.5, od.shape)).clip(1, 255).astype(np.uint8)
    return ihc.array_source(list(np.moveaxis(rgb, -1, 0)), um)


def test_only_cells_inside_the_outline_count():
    debris = [(y, x) for y in range(1300, 1700, 60) for x in range(200, 1700, 60)]
    src = _nuclei(3200, 1.0, np.s_[300:1200, 300:1500], debris)
    p = ihc.IhcParams(analysis_um_per_px=1.0)
    res, everything = ihc.analyze(src, p), ihc.analyze(src, ihc.IhcParams(analysis_um_per_px=1.0, tissue_only=False))
    assert len(res["cells"]["x_um"]) > 1500 and res["cells"]["y_um"].max() < 1215
    assert len(everything["cells"]["x_um"]) - len(res["cells"]["x_um"]) == pytest.approx(len(debris), abs=5)
    # A single field has no such rule: loose cells are what it shows.
    field = _nuclei(1800, 1.0, np.s_[300:1200, 300:1500], debris)
    assert ihc.analyze(field, p)["cells"]["y_um"].max() > 1600


def test_region_view_equals_the_analysis():
    """What is checked by eye is what was counted: same cells, same values, up to the edge."""
    src = _nuclei(3200, 1.0, np.s_[300:1200, 300:1500], [(1250, 700)])
    p = ihc.IhcParams(analysis_um_per_px=1.0, tile_px=700)
    res = ihc.analyze(src, p)["cells"]
    x, y, w, h = 640.0, 590.0, 333.0, 250.0  # across tile borders
    view = ihc.preview_region(src, p, x, y, w, h)
    sel = (res["x_um"] >= x) & (res["x_um"] < x + w) & (res["y_um"] >= y) & (res["y_um"] < y + h)
    a = np.column_stack([res[k][sel] for k in ihc.CELL_KEYS])
    b = np.column_stack([view["cells"][k] for k in ihc.CELL_KEYS])
    assert view["labels"].shape == (250, 333) and view["region_um"] == [x, y, w, h]
    assert abs(len(a) - len(b)) <= 2  # centres right on the border
    for row in b[(b[:, 0] > x + 2) & (b[:, 0] < x + w - 2) & (b[:, 1] > y + 2) & (b[:, 1] < y + h - 2)]:
        assert np.allclose(a[np.abs(a[:, :2] - row[:2]).sum(1).argmin()], row, atol=1e-3, equal_nan=True)


def test_pixels_do_not_depend_on_the_tile():
    """Resampled as one image: a cell at the threshold is the same in every tile and view."""
    rgb = np.random.default_rng(1).integers(0, 255, (900, 1100, 3), np.uint8)
    src = ihc.array_source(list(np.moveaxis(rgb, -1, 0)), 0.2738)
    scale = 0.2738 / 0.5
    whole = src.grid(0, 0, 500, 400, scale).astype(int)
    for x, y, w, h in ((37, 51, 120, 90), (301, 222, 64, 133)):
        assert np.abs(src.grid(x, y, w, h, scale) - whole[y : y + h, x : x + w]).max() <= 1
    assert not src.grid(-40, -40, 30, 30, scale).any()  # outside the image


def test_regions_select_cells_and_pixels():
    square = lambda kind, x, y, s: {"kind": kind, "points": [[x, y], [x + s, y], [x + s, y + s], [x, y + s]]}
    regions = ihc_regions.parse([square("include", 100, 100, 100), square("exclude", 150, 150, 100)])
    x, y = np.array([50, 120, 180, 220]), np.array([50, 120, 180, 220])
    assert ihc_regions.inside(regions, x, y).tolist() == [False, True, False, False]
    assert ihc_regions.inside(regions[1:], x, y).tolist() == [True, True, False, False]
    mask = ihc_regions.raster(regions, (300, 300), 1.0)
    assert mask.sum() == pytest.approx(100**2 - 50**2, rel=0.03) and mask[120, 120] and not mask[180, 180]
    assert ihc_regions.raster([], (300, 300), 1.0) is None and ihc_regions.key([]) == ""
    for bad in (None, [{"kind": "x", "points": [[0, 0]] * 3}], [square("include", 0, 0, 1) | {"points": [[0, 0], [1, 1]]}],
                [{"kind": "include", "points": [[0, 0], [1, float("nan")], [2, 2]]}]):
        with pytest.raises(ValueError):
            ihc_regions.parse(bad)
