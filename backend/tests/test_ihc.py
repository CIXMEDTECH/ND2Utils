import numpy as np
import pytest
from scipy import ndimage as ndi

from nd2utils import ihc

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
