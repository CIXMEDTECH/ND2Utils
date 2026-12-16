import io
import zipfile

import numpy as np
import pytest
from PIL import Image

from nd2utils import ihc, ihc_results, ihc_tiles


def _src(w=2000, h=1500, um=0.25):
    planes = [np.full((h, w), 235, np.uint8) for _ in range(3)]
    planes[0][300:1200, 400:1600] = 120
    planes[1][300:1200, 400:1600] = 90
    planes[2][300:1200, 400:1600] = 160
    return ihc.array_source(planes, um)


def _mask(src, k=0.1):
    m = np.zeros((int(src.height * k), int(src.width * k)), bool)
    m[30:120, 40:160] = True
    return m


def test_resolve_magnification_and_cap():
    p = ihc_tiles.TileParams.parse({"mode": "magnification", "magnification": 20})
    f, um, capped = ihc_tiles.resolve(p, 0.25)
    assert f == pytest.approx(0.5) and um == pytest.approx(0.5) and not capped
    f, um, capped = ihc_tiles.resolve(ihc_tiles.TileParams.parse({"magnification": 80}), 0.25)
    assert f == 1.0 and um == pytest.approx(0.25) and capped
    f, um, _ = ihc_tiles.resolve(ihc_tiles.TileParams.parse({"mode": "um_per_px", "um_per_px": 1.0}), 0.25)
    assert f == pytest.approx(0.25) and um == pytest.approx(1.0)
    with pytest.raises(ValueError):
        ihc_tiles.resolve(p, 0.0)
    f, um, _ = ihc_tiles.resolve(ihc_tiles.TileParams.parse({"mode": "scale", "scale": 0.5}), 0.0)
    assert f == 0.5 and um == 0.0


def test_parse_rejects_bad_input():
    for bad in ({"mode": "x"}, {"region": "x"}, {"format": "bmp"}, {"tile_w": 0}, {"tile_w": 100, "tile_h": 100, "overlap": 100}):
        with pytest.raises(ValueError):
            ihc_tiles.TileParams.parse(bad)


def test_plan_whole_image_centred_grid():
    src = _src()
    pl = ihc_tiles.plan(src, ihc_tiles.TileParams.parse({"magnification": 20, "tile_w": 256, "tile_h": 256, "region": "all"}))
    assert (pl.width, pl.height) == (256, 256)
    assert len(pl.tiles) == 3 * 2  # 512 level-0 px tiles in 2000 x 1500
    assert min(t.x0 for t in pl.tiles) == 232 and min(t.y0 for t in pl.tiles) == 238
    assert all(t.x0 >= 0 and t.x0 + t.w0 <= src.width for t in pl.tiles)


def test_plan_tissue_filter_and_cap():
    src = _src()
    p = ihc_tiles.TileParams.parse({"magnification": 40, "tile_w": 200, "tile_h": 200, "region": "tissue", "min_tissue": 0.9})
    pl = ihc_tiles.plan(src, p, _mask(src))
    assert pl.tiles and all(t.tissue >= 0.9 for t in pl.tiles)
    all_tiles = ihc_tiles.plan(src, ihc_tiles.TileParams.parse({**p.__dict__, "region": "all"}), _mask(src))
    assert len(pl.tiles) < len(all_tiles.tiles)
    capped = ihc_tiles.plan(src, ihc_tiles.TileParams.parse({**p.__dict__, "max_tiles": 3}), _mask(src))
    assert len(capped.tiles) == 3 and capped.dropped == pl.candidates - 3


def test_plan_size_in_um_and_rois():
    src = _src()
    p = ihc_tiles.TileParams.parse({"magnification": 20, "size_unit": "um", "tile_w": 128, "tile_h": 64,
                                    "region": "rois", "rois": [[100, 100, 200, 100]]})
    pl = ihc_tiles.plan(src, p)
    assert (pl.width, pl.height) == (256, 128)
    # 200 x 100 um region = 800 x 400 level-0 px, tiles 512 x 256 -> 2 x 2 covering it
    assert len(pl.tiles) == 4 and all(t.roi == 0 for t in pl.tiles)
    xs = sorted({t.x0 for t in pl.tiles})
    assert xs[0] <= 400 and xs[-1] + 512 >= 1200
    with pytest.raises(ValueError):
        ihc_tiles.plan(src, ihc_tiles.TileParams.parse({"region": "rois"}))


def test_render_tile_pads_edges_and_encodes_calibration():
    src = _src()
    p = ihc_tiles.TileParams.parse({"magnification": 10, "tile_w": 1024, "tile_h": 1024, "region": "all"})
    pl = ihc_tiles.plan(src, p)
    assert len(pl.tiles) == 1 and pl.tiles[0].x0 < 0  # tile larger than the image: centred, padded
    rgb, ov, counts = ihc_tiles.render_tile(src, pl.tiles[0], pl, p, [250, 250, 250])
    assert rgb.shape == (1024, 1024, 3) and ov is None and counts is None
    assert tuple(rgb[5, 512]) == (250, 250, 250)  # glass fill above the image
    img = Image.open(io.BytesIO(ihc_tiles.encode(rgb, p, pl.um_per_px)))
    assert img.info["dpi"][0] == pytest.approx(25400 / 1.0, rel=1e-3)
    assert ihc_tiles.bar_um(pl, p)


def test_render_tile_counts_cells():
    src = _src()
    p = ihc_tiles.TileParams.parse({"magnification": 20, "tile_w": 256, "tile_h": 256, "region": "all", "overlay": True})
    pl = ihc_tiles.plan(src, p)
    t = pl.tiles[0]
    cx = (t.x0 + 100) * src.um_per_px
    cy = (t.y0 + 100) * src.um_per_px
    cells = {"x_um": np.array([cx, cx + 5, 0.1]), "y_um": np.array([cy, cy, 0.1])}
    cls = np.array([0, 3, 2])
    _, ov, counts = ihc_tiles.render_tile(src, t, pl, p, None, cells, cls)
    assert counts["n_cells"] == 2 and counts["n_3plus"] == 1 and counts["h_score"] == pytest.approx(150)
    assert ov is not None and ov.shape == (256, 256, 3)


def test_export_zip(tmp_path, monkeypatch):
    src = _src()
    monkeypatch.setattr(ihc_results, "open_source", lambda *a, **k: src)
    monkeypatch.setattr(ihc_results, "_tissue", lambda *a, **k: ihc.Tissue(_mask(src), 2.5, [240.0, 240.0, 240.0], 0.1, True))
    items = [ihc_tiles.Item("f1", "slide one.svs", "/", {}, ihc.IhcParams())]
    p = ihc_tiles.TileParams.parse({"magnification": 20, "tile_w": 256, "tile_h": 256, "format": "jpg"})
    dest = tmp_path / "t.zip"
    n = ihc_tiles.export(items, p, dest)
    with zipfile.ZipFile(dest) as zf:
        names = zf.namelist()
        assert "tiles.csv" in names and "README.txt" in names and "parameters.json" in names
        jpgs = [x for x in names if x.endswith(".jpg")]
        assert len(jpgs) == n > 0
        assert len(zf.read("tiles.csv").decode("utf-8-sig").strip().splitlines()) == n + 1


def test_color_adjustment_changes_the_picture_only():
    src = _src()
    p = ihc_tiles.TileParams.parse({"magnification": 20, "tile_w": 256, "tile_h": 256, "region": "all", "scale_bar": False})
    pl = ihc_tiles.plan(src, p)
    cells = {"x_um": np.array([pl.tiles[0].x0 * 0.25 + 5]), "y_um": np.array([pl.tiles[0].y0 * 0.25 + 5])}
    args = (src, pl.tiles[0], pl, p, [240, 240, 240], cells, np.array([2]))
    plain, _, counts = ihc_tiles.render_tile(*args)
    neutral = ihc_tiles.ColorMap.parse({"levels": [[0, 255, 1]] * 3})
    assert np.array_equal(ihc_tiles.render_tile(*args, neutral)[0], plain)
    stretched = ihc_tiles.ColorMap.parse({"levels": [[51, 204, 2]] * 3, "saturation": 0})
    rgb, _, same = ihc_tiles.render_tile(*args, stretched)
    assert same == counts
    v = np.clip((plain.astype(float) - 51) / 153, 0, 1) ** 0.5 @ (0.213, 0.715, 0.072)
    assert np.abs(rgb - v[..., None] * 255).max() <= 1
    for bad in ({"levels": [[0, 255, 1]]}, {"levels": [[0, 255, 0]] * 3}, {"levels": [[0, float("nan"), 1]] * 3}):
        with pytest.raises(ValueError):
            ihc_tiles.ColorMap.parse(bad)
