"""Publication-grade GraphPad Prism-style figure renderer for colocalization analysis.

Uses Matplotlib's object-oriented Figure API with explicit Agg/SVG/PDF canvases
(never matplotlib.pyplot global state) so concurrent FastAPI request threads are
thread-safe. Supports PNG, JPG, TIFF (LZW + DPI metadata), SVG (editable text),
and PDF (TrueType font embedding).
"""

from __future__ import annotations

import io
import math
import os
import tempfile
from dataclasses import dataclass, field
from typing import Any

os.environ.setdefault("MPLCONFIGDIR", tempfile.gettempdir())

import matplotlib

matplotlib.use("Agg")
matplotlib.rcParams["svg.fonttype"] = "none"
matplotlib.rcParams["pdf.fonttype"] = 42
matplotlib.rcParams["font.family"] = "sans-serif"
matplotlib.rcParams["font.sans-serif"] = ["Arial", "Helvetica", "PingFang SC", "Noto Sans CJK SC", "DejaVu Sans"]
matplotlib.rcParams["font.serif"] = ["Times New Roman", "Georgia", "Songti SC", "Noto Serif CJK SC", "DejaVu Serif"]
matplotlib.rcParams["axes.unicode_minus"] = False

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.backends.backend_pdf import FigureCanvasPdf
from matplotlib.backends.backend_svg import FigureCanvasSVG
from matplotlib.figure import Figure
from matplotlib.ticker import MultipleLocator
from PIL import Image

FIGURE_FORMATS = ("png", "jpg", "tiff", "svg", "pdf")
LEGEND_POSITIONS = ("outside right", "upper right", "upper left", "none")
FONT_FAMILIES = ("sans", "serif")
DISTANCE_UNITS = ("auto", "um", "px")


@dataclass
class PlotStyle:
    title: str = ""
    x_label: str = ""
    y_label: str = ""
    x_min: float | None = None
    x_max: float | None = None
    x_step: float | None = None
    y_min: float | None = None
    y_max: float | None = None
    y_step: float | None = None
    line_width: float = 1.8
    spine_width: float = 2.0
    tick_length: float = 6.0
    font_size: float = 12.0
    width_in: float = 6.2
    height_in: float = 4.2
    dpi: int = 300
    legend_pos: str = "outside right"
    font_family: str = "sans"
    distance_unit: str = "auto"
    show_stats: bool = False
    transparent: bool = False
    channel_labels: dict[str, str] = field(default_factory=dict)
    channel_colors: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "PlotStyle":
        raw = raw or {}
        out = cls()
        for key in ("title", "x_label", "y_label"):
            if key in raw and raw[key] is not None:
                setattr(out, key, str(raw[key])[:160])
        if raw.get("legend_pos") in LEGEND_POSITIONS:
            out.legend_pos = raw["legend_pos"]
        if raw.get("font_family") in FONT_FAMILIES:
            out.font_family = raw["font_family"]
        if raw.get("distance_unit") in DISTANCE_UNITS:
            out.distance_unit = raw["distance_unit"]
        for key in ("show_stats", "transparent"):
            if key in raw and raw[key] is not None:
                setattr(out, key, bool(raw[key]))
        for key in ("x_min", "x_max", "x_step", "y_min", "y_max", "y_step"):
            val = raw.get(key)
            if val is not None and val != "":
                try:
                    num = float(val)
                    if math.isfinite(num):
                        setattr(out, key, num)
                except (TypeError, ValueError):
                    pass
        ranges = {
            "line_width": (0.5, 6.0, False),
            "spine_width": (0.8, 5.0, False),
            "tick_length": (2.0, 12.0, False),
            "font_size": (7.0, 24.0, False),
            "width_in": (3.0, 16.0, False),
            "height_in": (2.5, 12.0, False),
            "dpi": (72, 600, True),
        }
        for key, (lo, hi, is_int) in ranges.items():
            val = raw.get(key)
            if val is None or val == "":
                continue
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if math.isfinite(num):
                num = min(hi, max(lo, num))
                setattr(out, key, int(round(num)) if is_int else num)
        if isinstance(raw.get("channel_labels"), dict):
            out.channel_labels = {str(k): str(v)[:60] for k, v in raw["channel_labels"].items() if v is not None}
        if isinstance(raw.get("channel_colors"), dict):
            out.channel_colors = {str(k): str(v)[:32] for k, v in raw["channel_colors"].items() if v}
        return out

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def paper_color(rgb: list[int] | tuple[int, ...] | None, fallback: str = "#111827") -> str:
    """Convert an image channel RGB triplet to a readable high-contrast color on white paper."""
    if not rgb or len(rgb) < 3:
        return fallback
    r, g, b = [max(0, min(255, int(c))) for c in rgb[:3]]
    if r == 0 and g == 0 and b == 0:
        return fallback
    # Pure white / near-white -> slate black on white paper
    if min(r, g, b) > 205:
        return "#111827"
    # Relative luminance check (avoid pale yellow/cyan disappearing on white)
    lum = (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
    if lum > 0.72:
        scale = 0.62 / lum
        r, g, b = int(r * scale), int(g * scale), int(b * scale)
    # Classic Prism-clean red/blue/green readability tweaks for pure primaries
    if r > 220 and g < 40 and b < 40:
        return "#d91e18"
    if b > 220 and r < 40 and g < 80:
        return "#1d4ed8"
    if g > 220 and r < 40 and b < 40:
        return "#16a34a"
    return f"#{r:02x}{g:02x}{b:02x}"


def _resolve_channel_color(idx: int, rgb: list[int] | None, style: PlotStyle) -> str:
    key = str(idx)
    custom = style.channel_colors.get(key)
    if custom and custom.startswith("#") and len(custom) in (4, 7):
        return custom
    return paper_color(rgb)


def _resolve_channel_label(idx: int, name: str, style: PlotStyle) -> str:
    custom = style.channel_labels.get(str(idx))
    return custom.strip() if custom and custom.strip() else name


def _apply_prism_axes(ax, style: PlotStyle) -> None:
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#000000")
        ax.spines[side].set_linewidth(style.spine_width)
    ax.tick_params(
        axis="both",
        which="major",
        direction="out",
        length=style.tick_length,
        width=style.spine_width,
        color="#000000",
        labelcolor="#000000",
        labelsize=style.font_size - 1.0,
        pad=5,
    )
    ff = "serif" if style.font_family == "serif" else "sans-serif"
    for lbl in ax.get_xticklabels() + ax.get_yticklabels():
        lbl.set_fontweight("bold")
        lbl.set_fontfamily(ff)
    if style.x_step and style.x_step > 0:
        ax.xaxis.set_major_locator(MultipleLocator(style.x_step))
    if style.y_step and style.y_step > 0:
        ax.yaxis.set_major_locator(MultipleLocator(style.y_step))


def _apply_legend(ax, style: PlotStyle) -> None:
    if style.legend_pos == "none":
        return
    handles, labels = ax.get_legend_handles_labels()
    if not handles:
        return
    ff = "serif" if style.font_family == "serif" else "sans-serif"
    kw = {
        "frameon": False,
        "fontsize": max(8.0, style.font_size - 1.0),
        "handlelength": 1.6,
        "handletextpad": 0.6,
        "prop": {"family": ff, "size": max(8.0, style.font_size - 1.0)},
    }
    if style.legend_pos == "outside right":
        ax.legend(loc="upper left", bbox_to_anchor=(1.02, 0.98), borderaxespad=0.0, **kw)
    elif style.legend_pos == "upper left":
        ax.legend(loc="upper left", **kw)
    else:
        ax.legend(loc="upper right", **kw)


def _fmt_num(val: float | None, digits: int = 3) -> str:
    if val is None or not math.isfinite(val):
        return "–"
    return f"{val:.{digits}f}"


def _use_um(has_um: bool, unit: str) -> bool:
    return False if unit == "px" else bool(has_um)


def draw_line_profile(ax, line_profile: dict[str, Any], style: PlotStyle) -> None:
    is_um = _use_um(bool(line_profile.get("distances_um")), style.distance_unit)
    dist = (line_profile.get("distances_um") if is_um else line_profile.get("distances_px")) or []
    channels = line_profile.get("channels") or []

    all_y: list[float] = []
    for ch in channels:
        vals = ch.get("values") or []
        all_y.extend(vals)
        col = _resolve_channel_color(int(ch.get("index", 0)), ch.get("color"), style)
        lbl = _resolve_channel_label(int(ch.get("index", 0)), str(ch.get("name") or ""), style)
        ax.plot(dist, vals, color=col, linewidth=style.line_width, label=lbl, solid_capstyle="round")

    _apply_prism_axes(ax, style)

    if style.x_min is not None or style.x_max is not None:
        x0 = style.x_min if style.x_min is not None else (min(dist) if dist else 0.0)
        x1 = style.x_max if style.x_max is not None else (max(dist) if dist else 1.0)
        ax.set_xlim(x0, x1)
    elif dist:
        ax.set_xlim(0.0, max(dist))

    if style.y_min is not None or style.y_max is not None:
        y0 = style.y_min if style.y_min is not None else 0.0
        y1 = style.y_max if style.y_max is not None else (max(all_y) * 1.08 if all_y else 1.0)
        ax.set_ylim(y0, y1)
    elif all_y:
        top = max(all_y)
        ax.set_ylim(0.0, 105.0 if line_profile.get("scale") == "normalized" else max(1.0, top * 1.1))

    ff = "serif" if style.font_family == "serif" else "sans-serif"
    default_x = "Distance (µm)" if is_um else "Distance (px)"
    scale = line_profile.get("scale")
    default_y = "Intensity (%)" if scale == "normalized" else "Fluorescence intensity"
    ax.set_xlabel(style.x_label or default_x, fontsize=style.font_size + 0.5, fontweight="bold", fontfamily=ff, labelpad=8, color="#000000")
    ax.set_ylabel(style.y_label or default_y, fontsize=style.font_size + 0.5, fontweight="bold", fontfamily=ff, labelpad=8, color="#000000")

    if style.title:
        ax.set_title(style.title, fontsize=style.font_size + 2.0, fontweight="bold", fontfamily=ff, pad=14, color="#000000")

    if style.show_stats:
        m = line_profile.get("metrics") or {}
        if m.get("pearson_r") is not None:
            txt = f"r = {_fmt_num(m.get('pearson_r'))}\nR² = {_fmt_num(m.get('r2'))}"
            ax.text(
                0.03,
                0.95,
                txt,
                transform=ax.transAxes,
                va="top",
                ha="left",
                fontsize=max(8.0, style.font_size - 2.0),
                bbox={"boxstyle": "round,pad=0.3", "facecolor": "white", "edgecolor": "#cbd5e1", "alpha": 0.9},
            )

    _apply_legend(ax, style)


def draw_cytofluorogram(
    ax,
    fig: Figure,
    region: dict[str, Any],
    ch_a: dict[str, Any],
    ch_b: dict[str, Any],
    style: PlotStyle,
) -> None:
    cyto = region.get("cytofluorogram") or {}
    nb = int(cyto.get("bins") or 128)
    grid = np.zeros((nb, nb), dtype=np.float64)
    for ix, iy, cnt in cyto.get("cells") or []:
        if 0 <= ix < nb and 0 <= iy < nb:
            grid[ix, iy] = cnt

    a_min, a_max = float(cyto.get("a_min", 0.0)), float(cyto.get("a_max", 1.0))
    b_min, b_max = float(cyto.get("b_min", 0.0)), float(cyto.get("b_max", 1.0))
    img_data = np.log1p(grid.T)
    masked = np.ma.masked_where(grid.T <= 0, img_data)
    cmap = matplotlib.colormaps["inferno"].with_extremes(bad="#f8fafc" if not style.transparent else (0, 0, 0, 0))

    im = ax.imshow(
        masked,
        origin="lower",
        extent=[a_min, a_max, b_min, b_max],
        aspect="auto",
        cmap=cmap,
        interpolation="nearest",
    )
    cbar = fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
    cbar.set_label("log(count + 1)", fontsize=max(8.0, style.font_size - 2.0))
    cbar.ax.tick_params(labelsize=max(7.0, style.font_size - 3.0))

    m = region.get("metrics") or {}
    thr = region.get("thresholds") or {}
    slope = m.get("ols_slope")
    intercept = m.get("ols_intercept")
    if slope is not None and intercept is not None:
        xs = np.array([a_min, a_max], dtype=np.float64)
        ys = slope * xs + intercept
        ax.plot(xs, ys, color="#0ea5e9", linewidth=1.6, linestyle="-", label="Linear fit")

    ta = thr.get("ta")
    tb = thr.get("tb")
    if ta is not None:
        ax.axvline(float(ta), color="#ef4444", linewidth=1.2, linestyle="--", alpha=0.85)
    if tb is not None:
        ax.axhline(float(tb), color="#ef4444", linewidth=1.2, linestyle="--", alpha=0.85)

    _apply_prism_axes(ax, style)
    ax.set_xlim(style.x_min if style.x_min is not None else a_min, style.x_max if style.x_max is not None else a_max)
    ax.set_ylim(style.y_min if style.y_min is not None else b_min, style.y_max if style.y_max is not None else b_max)

    lbl_a = _resolve_channel_label(int(ch_a.get("index", 0)), str(ch_a.get("name") or "Ch A"), style)
    lbl_b = _resolve_channel_label(int(ch_b.get("index", 1)), str(ch_b.get("name") or "Ch B"), style)
    ax.set_xlabel(style.x_label or f"{lbl_a} intensity", fontsize=style.font_size, fontweight="bold", labelpad=8)
    ax.set_ylabel(style.y_label or f"{lbl_b} intensity", fontsize=style.font_size, fontweight="bold", labelpad=8)
    ax.set_title(style.title or "Cytofluorogram", fontsize=style.font_size + 1.5, fontweight="bold", pad=12)

    if style.show_stats or style.title == "":
        lines = [
            f"r = {_fmt_num(m.get('pearson_r'))}",
            f"r (>thr) = {_fmt_num(m.get('pearson_r_above'))}",
            f"τ-b = {_fmt_num(m.get('kendall_tau'))}",
            f"tM1 = {_fmt_num(m.get('manders_tm1'))}",
            f"tM2 = {_fmt_num(m.get('manders_tm2'))}",
            f"ICQ = {_fmt_num(m.get('icq'))}",
        ]
        ax.text(
            0.03,
            0.97,
            "\n".join(lines),
            transform=ax.transAxes,
            va="top",
            ha="left",
            fontsize=max(7.5, style.font_size - 2.5),
            bbox={"boxstyle": "round,pad=0.35", "facecolor": "white", "edgecolor": "#cbd5e1", "alpha": 0.92},
        )


def draw_ica(fig: Figure, region: dict[str, Any], ch_a: dict[str, Any], ch_b: dict[str, Any], style: PlotStyle) -> None:
    ica = region.get("ica") or {}
    pdm = ica.get("pdm_norm") or []
    a_vals = ica.get("a_norm") or []
    b_vals = ica.get("b_norm") or []

    ax1 = fig.add_subplot(1, 2, 1)
    ax2 = fig.add_subplot(1, 2, 2, sharey=ax1)

    lbl_a = _resolve_channel_label(int(ch_a.get("index", 0)), str(ch_a.get("name") or "Ch A"), style)
    lbl_b = _resolve_channel_label(int(ch_b.get("index", 1)), str(ch_b.get("name") or "Ch B"), style)
    col_a = _resolve_channel_color(int(ch_a.get("index", 0)), ch_a.get("color"), style)
    col_b = _resolve_channel_color(int(ch_b.get("index", 1)), ch_b.get("color"), style)

    for ax, xvals, yvals, col, lbl in ((ax1, pdm, a_vals, col_a, lbl_a), (ax2, pdm, b_vals, col_b, lbl_b)):
        ax.scatter(xvals, yvals, s=7, alpha=0.45, color=col, edgecolors="none")
        ax.axvline(0.0, color="#000000", linewidth=1.2, linestyle="--")
        ax.set_xlim(-1.05, 1.05)
        ax.set_ylim(-0.03, 1.05)
        _apply_prism_axes(ax, style)
        ax.set_xlabel("Normalized PDM", fontsize=style.font_size - 1.0, fontweight="bold")
        ax.set_title(lbl, fontsize=style.font_size, fontweight="bold", pad=8)

    ax1.set_ylabel("Normalized intensity", fontsize=style.font_size - 1.0, fontweight="bold")
    icq_str = _fmt_num(ica.get("icq"))
    fig.suptitle(style.title or f"Li's ICA (ICQ = {icq_str})", fontsize=style.font_size + 1.5, fontweight="bold")


def draw_ccf(ax, region: dict[str, Any], style: PlotStyle) -> None:
    ccf = region.get("ccf") or {}
    is_um = _use_um(bool(ccf.get("shifts_um")), style.distance_unit)
    xs = (ccf.get("shifts_um") if is_um else ccf.get("shifts_px")) or []
    ys = ccf.get("r_values") or []
    valid_pts = [(x, y) for x, y in zip(xs, ys) if y is not None]
    if valid_pts:
        vx, vy = zip(*valid_pts)
        ax.plot(vx, vy, color="#2563eb", linewidth=style.line_width, marker="o", markersize=3.2)
        pk_dx = ccf.get("peak_dx_um") if is_um else ccf.get("peak_dx_px")
        pk_r = ccf.get("peak_r")
        if pk_dx is not None and pk_r is not None:
            ax.scatter([pk_dx], [pk_r], color="#dc2626", s=45, zorder=5)
            ax.annotate(
                f"Peak ({pk_dx}, {_fmt_num(pk_r)})",
                xy=(pk_dx, pk_r),
                xytext=(8, 8),
                textcoords="offset points",
                fontsize=max(8.0, style.font_size - 2.0),
                fontweight="bold",
                color="#dc2626",
            )
    ax.axvline(0.0, color="#64748b", linewidth=1.2, linestyle="--")
    ax.axhline(0.0, color="#cbd5e1", linewidth=1.0, linestyle=":")
    _apply_prism_axes(ax, style)
    ax.set_xlabel(style.x_label or ("Shift dx (µm)" if is_um else "Shift dx (px)"), fontsize=style.font_size, fontweight="bold", labelpad=8)
    ax.set_ylabel(style.y_label or "Pearson's r", fontsize=style.font_size, fontweight="bold", labelpad=8)
    ax.set_title(style.title or "Van Steensel's CCF", fontsize=style.font_size + 1.5, fontweight="bold", pad=12)
    if style.y_min is not None or style.y_max is not None:
        ax.set_ylim(style.y_min if style.y_min is not None else -1.0, style.y_max if style.y_max is not None else 1.05)


def draw_group_summary(ax, summary: dict[str, Any], metric: str, metric_label: str, style: PlotStyle) -> None:
    groups = summary.get("groups") or []
    palette = ["#0ea5e9", "#f97316", "#22c55e", "#a855f7", "#ef4444", "#eab308", "#14b8a6", "#ec4899"]

    labels: list[str] = []
    for gi, g in enumerate(groups):
        vals = [v for v in (g.get("values") or {}).get(metric, []) if v is not None]
        st = (g.get("metrics") or {}).get(metric) or {}
        mean = st.get("mean")
        sd = st.get("sd") or 0.0
        col = palette[gi % len(palette)]
        labels.append(str(g.get("group") or "/"))
        if mean is not None:
            ax.bar(
                gi,
                mean,
                width=0.55,
                color=f"{col}33",
                edgecolor=col,
                linewidth=1.6,
                yerr=sd if st.get("n", 0) > 1 else None,
                error_kw={"ecolor": "#000000", "elinewidth": 1.4, "capsize": 5, "capthick": 1.4},
                zorder=2,
            )
        if vals:
            rng = np.random.default_rng(100 + gi)
            jitter = rng.uniform(-0.16, 0.16, size=len(vals))
            ax.scatter(np.full(len(vals), gi) + jitter, vals, color=col, edgecolors="#000000", linewidths=0.6, s=28, zorder=4)

    _apply_prism_axes(ax, style)
    ax.set_xticks(range(len(labels)))
    ax.set_xticklabels(labels, rotation=15 if any(len(l) > 10 for l in labels) else 0, ha="right" if any(len(l) > 10 for l in labels) else "center")
    ax.set_ylabel(style.y_label or metric_label, fontsize=style.font_size, fontweight="bold", labelpad=8)
    if style.x_label:
        ax.set_xlabel(style.x_label, fontsize=style.font_size, fontweight="bold", labelpad=8)
    ax.set_title(style.title or metric_label, fontsize=style.font_size + 1.5, fontweight="bold", pad=12)
    if style.y_min is not None or style.y_max is not None:
        ax.set_ylim(style.y_min, style.y_max)


def draw_composite(
    fig: Figure,
    overlay_img: np.ndarray | None,
    line_profile: dict[str, Any] | None,
    region: dict[str, Any] | None,
    ch_a: dict[str, Any],
    ch_b: dict[str, Any],
    style: PlotStyle,
) -> None:
    gs = fig.add_gridspec(1, 3 if line_profile else 2, wspace=0.35)
    idx = 0
    ax_img = fig.add_subplot(gs[0, idx])
    idx += 1
    if overlay_img is not None:
        ax_img.imshow(overlay_img)
    ax_img.set_axis_off()
    ax_img.set_title(style.title or "Image & Annotations", fontsize=style.font_size, fontweight="bold", pad=8)

    if line_profile:
        ax_lp = fig.add_subplot(gs[0, idx])
        idx += 1
        lp_style = PlotStyle.from_dict({**style.to_dict(), "title": "Intensity Profile", "legend_pos": "upper right"})
        draw_line_profile(ax_lp, line_profile, lp_style)

    if region:
        ax_cy = fig.add_subplot(gs[0, idx])
        cy_style = PlotStyle.from_dict({**style.to_dict(), "title": "Cytofluorogram", "show_stats": True})
        draw_cytofluorogram(ax_cy, fig, region, ch_a, ch_b, cy_style)


def render_figure(
    chart: str,
    payload: dict[str, Any],
    style: PlotStyle,
    fmt: str = "png",
) -> tuple[bytes, str, str]:
    """Render any colocalization chart into PNG, JPG, TIFF, SVG or PDF bytes."""
    fmt_norm = fmt.lower().strip()
    if fmt_norm == "jpeg":
        fmt_norm = "jpg"
    if fmt_norm not in FIGURE_FORMATS:
        raise ValueError(f"Unsupported format: {fmt}")

    w_in, h_in = style.width_in, style.height_in
    if chart == "ica":
        w_in = max(w_in, 7.6)
        h_in = max(h_in, 3.8)
    elif chart == "composite":
        w_in = max(w_in, 12.0 if payload.get("line_profile") else 8.8)
        h_in = max(h_in, 4.2)

    facecolor = "none" if (style.transparent and fmt_norm in ("png", "svg", "pdf")) else "#ffffff"
    fig = Figure(figsize=(w_in, h_in), dpi=style.dpi, facecolor=facecolor, layout="constrained")

    if chart == "line_profile":
        ax = fig.add_subplot(1, 1, 1)
        ax.set_facecolor(facecolor)
        draw_line_profile(ax, payload["line_profile"], style)
    elif chart == "cytofluorogram":
        ax = fig.add_subplot(1, 1, 1)
        ax.set_facecolor(facecolor)
        draw_cytofluorogram(ax, fig, payload["region"], payload["ch_a"], payload["ch_b"], style)
    elif chart == "ica":
        draw_ica(fig, payload["region"], payload["ch_a"], payload["ch_b"], style)
    elif chart == "ccf":
        ax = fig.add_subplot(1, 1, 1)
        ax.set_facecolor(facecolor)
        draw_ccf(ax, payload["region"], style)
    elif chart == "group_summary":
        ax = fig.add_subplot(1, 1, 1)
        ax.set_facecolor(facecolor)
        draw_group_summary(ax, payload["summary"], payload["metric"], payload.get("metric_label") or payload["metric"], style)
    elif chart == "composite":
        draw_composite(
            fig,
            payload.get("overlay_img"),
            payload.get("line_profile"),
            payload.get("region"),
            payload["ch_a"],
            payload["ch_b"],
            style,
        )
    else:
        raise ValueError(f"Unsupported chart type: {chart}")

    buf = io.BytesIO()
    if fmt_norm == "svg":
        FigureCanvasSVG(fig)
        fig.savefig(buf, format="svg", bbox_inches="tight", pad_inches=0.15, transparent=style.transparent)
        return buf.getvalue(), "image/svg+xml", "svg"
    if fmt_norm == "pdf":
        FigureCanvasPdf(fig)
        fig.savefig(buf, format="pdf", bbox_inches="tight", pad_inches=0.15, transparent=style.transparent)
        return buf.getvalue(), "application/pdf", "pdf"

    FigureCanvasAgg(fig)
    if fmt_norm == "png":
        fig.savefig(buf, format="png", dpi=style.dpi, bbox_inches="tight", pad_inches=0.15, transparent=style.transparent)
        return buf.getvalue(), "image/png", "png"

    # JPG and TIFF: render PNG at exact DPI first, then convert cleanly via Pillow with DPI metadata.
    fig.savefig(buf, format="png", dpi=style.dpi, bbox_inches="tight", pad_inches=0.15, transparent=False)
    buf.seek(0)
    pil_img = Image.open(buf)
    if pil_img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", pil_img.size, (255, 255, 255))
        rgba = pil_img.convert("RGBA")
        bg.paste(rgba, mask=rgba.split()[3])
        pil_img = bg
    else:
        pil_img = pil_img.convert("RGB")

    out = io.BytesIO()
    dpi_tuple = (int(style.dpi), int(style.dpi))
    if fmt_norm == "jpg":
        pil_img.save(out, format="JPEG", quality=95, subsampling=0, dpi=dpi_tuple)
        return out.getvalue(), "image/jpeg", "jpg"
    pil_img.save(out, format="TIFF", compression="tiff_lzw", dpi=dpi_tuple)
    return out.getvalue(), "image/tiff", "tiff"
