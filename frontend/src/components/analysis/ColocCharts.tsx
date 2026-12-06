import { useEffect, useMemo, useRef, useState } from "react";
import type {
  ChannelBrief,
  ColocDistanceUnit,
  ColocLineProfile,
  ColocPlotStyle,
  ColocRegionResult,
  ColocSummary,
} from "../../lib/api";
import { GROUP_COLORS, fmt } from "./shared";

/** Convert channel RGB to a high-contrast hex color readable on white paper (mirrors coloc_plot.py). */
export function paperReadableColor(rgb: number[] | undefined, fallback = "#111827"): string {
  if (!rgb || rgb.length < 3) return fallback;
  let [r, g, b] = rgb.slice(0, 3).map((v) => Math.max(0, Math.min(255, Math.round(v))));
  if (r === 0 && g === 0 && b === 0) return fallback;
  if (Math.min(r, g, b) > 205) return "#111827";
  const lum = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
  if (lum > 0.72) {
    const scale = 0.62 / lum;
    r = Math.round(r * scale);
    g = Math.round(g * scale);
    b = Math.round(b * scale);
  }
  if (r > 220 && g < 40 && b < 40) return "#d91e18";
  if (b > 220 && r < 40 && g < 80) return "#1d4ed8";
  if (g > 220 && r < 40 && b < 40) return "#16a34a";
  return `#${r.toString(16).padStart(2, "0")}${g.toString(16).padStart(2, "0")}${b.toString(16).padStart(2, "0")}`;
}

export function resolveChannelColor(idx: number, rgb: number[] | undefined, style: Partial<ColocPlotStyle>): string {
  const custom = style.channel_colors?.[String(idx)];
  if (custom && /^#[0-9a-fA-F]{3,6}$/.test(custom)) return custom;
  return paperReadableColor(rgb);
}

export function resolveChannelLabel(idx: number, name: string, style: Partial<ColocPlotStyle>): string {
  const custom = style.channel_labels?.[String(idx)];
  return custom && custom.trim() ? custom.trim() : name;
}

function niceTicks(min: number, max: number, step: number | null | undefined, count = 4): number[] {
  if (!Number.isFinite(min) || !Number.isFinite(max) || max <= min) return [min];
  if (step && step > 0) {
    const out: number[] = [];
    const span = max - min;
    const maxTicks = 20;
    const actualStep = span / step > maxTicks ? span / maxTicks : step;
    for (let v = Math.ceil(min / actualStep) * actualStep; v <= max + actualStep * 1e-6; v += actualStep) {
      out.push(Number(v.toPrecision(4)));
    }
    return out.length ? out : [min, max];
  }
  const rawStep = (max - min) / count;
  const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const norm = rawStep / mag;
  const niceStep = (norm < 1.5 ? 1 : norm < 3.5 ? 2 : norm < 7.5 ? 5 : 10) * mag;
  const start = Math.ceil(min / niceStep) * niceStep;
  const out: number[] = [];
  for (let v = start; v <= max + niceStep * 1e-6; v += niceStep) {
    out.push(Number(v.toPrecision(4)));
  }
  return out.length ? out : [Number(min.toPrecision(3)), Number(max.toPrecision(3))];
}

/** GraphPad Prism style interactive SVG preview for multi-channel line-scan intensity profiles. */
export function PrismLineProfileSvg({
  profile,
  style,
}: {
  profile: ColocLineProfile;
  style: Partial<ColocPlotStyle>;
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const isUm = style.distance_unit !== "px" && Boolean(profile.distances_um);
  const dist = isUm ? (profile.distances_um ?? profile.distances_px) : profile.distances_px;
  const channels = profile.channels;

  const w = 460;
  const h = 290;
  const hasOutsideLegend = (style.legend_pos ?? "outside right") === "outside right" && channels.length > 0;
  const padLeft = 56;
  const padRight = hasOutsideLegend ? 102 : 20;
  const padTop = style.title ? 34 : 18;
  const padBottom = 46;
  const plotW = w - padLeft - padRight;
  const plotH = h - padTop - padBottom;

  const xMin = style.x_min ?? 0;
  const xMax = style.x_max ?? Math.max(1e-6, dist[dist.length - 1] ?? 1);
  const allVals = channels.flatMap((c) => c.values);
  const yMaxAuto = profile.scale === "normalized" ? 105 : Math.max(1, ...(allVals.length ? allVals : [1])) * 1.1;
  const yMin = style.y_min ?? 0;
  const yMax = style.y_max ?? yMaxAuto;

  const xPx = (v: number) => padLeft + ((v - xMin) / Math.max(1e-9, xMax - xMin)) * plotW;
  const yPx = (v: number) => padTop + plotH - ((v - yMin) / Math.max(1e-9, yMax - yMin)) * plotH;

  const xTicks = useMemo(() => niceTicks(xMin, xMax, style.x_step, 4), [xMin, xMax, style.x_step]);
  const yTicks = useMemo(() => niceTicks(yMin, yMax, style.y_step, 4), [yMin, yMax, style.y_step]);
  const spineW = style.spine_width ?? 2;
  const lineW = style.line_width ?? 1.8;

  const defaultXLabel = isUm ? "Distance (µm)" : "Distance (px)";
  const defaultYLabel = profile.scale === "normalized" ? "Intensity (%)" : "Fluorescence intensity";

  function onPointerMove(e: React.PointerEvent<SVGSVGElement>) {
    if (!dist.length) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const sx = ((e.clientX - rect.left) / rect.width) * w;
    if (sx < padLeft || sx > padLeft + plotW) {
      setHoverIdx(null);
      return;
    }
    const targetX = xMin + ((sx - padLeft) / plotW) * (xMax - xMin);
    let best = 0;
    let bestDist = Infinity;
    for (let i = 0; i < dist.length; i++) {
      const d = Math.abs(dist[i] - targetX);
      if (d < bestDist) {
        bestDist = d;
        best = i;
      }
    }
    setHoverIdx(best);
  }

  return (
    <div className="rounded-xl border border-[var(--line)] bg-white p-2 text-black shadow-sm">
      <svg
        viewBox={`0 0 ${w} ${h}`}
        className="w-full select-none"
        style={{ fontFamily: style.font_family === "serif" ? "'Times New Roman', Georgia, serif" : undefined }}
        role="img"
        aria-label={style.title || profile.name}
        onPointerMove={onPointerMove}
        onPointerLeave={() => setHoverIdx(null)}
      >
        <defs>
          <clipPath id={`lp-clip-${profile.id}`}>
            <rect x={padLeft} y={padTop} width={plotW} height={plotH} />
          </clipPath>
        </defs>

        {style.title && (
          <text x={padLeft + plotW / 2} y={20} textAnchor="middle" fontSize={14} fontWeight={700} fill="#000000">
            {style.title}
          </text>
        )}

        {/* Data curves */}
        <g clipPath={`url(#lp-clip-${profile.id})`}>
          {channels.map((ch) => {
            const col = resolveChannelColor(ch.index, ch.color, style);
            const path = ch.values
              .map((val, i) => `${i === 0 ? "M" : "L"}${xPx(dist[i] ?? 0).toFixed(1)},${yPx(val).toFixed(1)}`)
              .join(" ");
            return <path key={ch.index} d={path} fill="none" stroke={col} strokeWidth={lineW} strokeLinecap="round" strokeLinejoin="round" />;
          })}
        </g>

        {/* Hover crosshair */}
        {hoverIdx !== null && dist[hoverIdx] !== undefined && (
          <g pointerEvents="none">
            <line
              x1={xPx(dist[hoverIdx])}
              x2={xPx(dist[hoverIdx])}
              y1={padTop}
              y2={padTop + plotH}
              stroke="#94a3b8"
              strokeWidth={1}
              strokeDasharray="3 3"
            />
            {channels.map((ch) => (
              <circle
                key={ch.index}
                cx={xPx(dist[hoverIdx])}
                cy={yPx(ch.values[hoverIdx] ?? 0)}
                r={3}
                fill={resolveChannelColor(ch.index, ch.color, style)}
                stroke="#ffffff"
                strokeWidth={1}
              />
            ))}
          </g>
        )}

        {/* Prism axes: bottom & left only, bold black, outward ticks */}
        <line x1={padLeft} x2={padLeft + plotW} y1={padTop + plotH} y2={padTop + plotH} stroke="#000000" strokeWidth={spineW} strokeLinecap="square" />
        <line x1={padLeft} x2={padLeft} y1={padTop} y2={padTop + plotH} stroke="#000000" strokeWidth={spineW} strokeLinecap="square" />

        {xTicks.map((tk) => {
          const x = xPx(tk);
          if (x < padLeft - 1 || x > padLeft + plotW + 1) return null;
          return (
            <g key={`xt-${tk}`}>
              <line x1={x} x2={x} y1={padTop + plotH} y2={padTop + plotH + 5} stroke="#000000" strokeWidth={spineW} />
              <text x={x} y={padTop + plotH + 17} textAnchor="middle" fontSize={10.5} fontWeight={700} fill="#000000">
                {tk}
              </text>
            </g>
          );
        })}

        {yTicks.map((tk) => {
          const y = yPx(tk);
          if (y < padTop - 1 || y > padTop + plotH + 1) return null;
          return (
            <g key={`yt-${tk}`}>
              <line x1={padLeft - 5} x2={padLeft} y1={y} y2={y} stroke="#000000" strokeWidth={spineW} />
              <text x={padLeft - 8} y={y + 3.5} textAnchor="end" fontSize={10.5} fontWeight={700} fill="#000000">
                {tk}
              </text>
            </g>
          );
        })}

        {/* Axis labels */}
        <text x={padLeft + plotW / 2} y={h - 6} textAnchor="middle" fontSize={12} fontWeight={700} fill="#000000">
          {style.x_label || defaultXLabel}
        </text>
        <text
          x={15}
          y={padTop + plotH / 2}
          textAnchor="middle"
          fontSize={12}
          fontWeight={700}
          fill="#000000"
          transform={`rotate(-90 15 ${padTop + plotH / 2})`}
        >
          {style.y_label || defaultYLabel}
        </text>

        {/* Legend */}
        {(style.legend_pos ?? "outside right") !== "none" &&
          channels.map((ch, i) => {
            const col = resolveChannelColor(ch.index, ch.color, style);
            const lbl = resolveChannelLabel(ch.index, ch.name, style);
            const pos = style.legend_pos ?? "outside right";
            const lx = pos === "outside right" ? padLeft + plotW + 10 : pos === "upper left" ? padLeft + 10 : padLeft + plotW - 88;
            const ly = padTop + 12 + i * 17;
            return (
              <g key={`leg-${ch.index}`}>
                <line x1={lx} x2={lx + 14} y1={ly} y2={ly} stroke={col} strokeWidth={2} />
                <text x={lx + 18} y={ly + 3.5} fontSize={10.5} fontWeight={600} fill="#111827">
                  {lbl.length > 12 ? `${lbl.slice(0, 11)}…` : lbl}
                </text>
              </g>
            );
          })}

        {/* Optional stats badge */}
        {style.show_stats && profile.metrics?.pearson_r !== undefined && profile.metrics?.pearson_r !== null && (
          <text x={padLeft + 8} y={padTop + 14} fontSize={9.5} fontWeight={600} fill="#334155">
            r = {fmt(profile.metrics.pearson_r, 3)} · R² = {fmt(profile.metrics.r2, 3)}
          </text>
        )}
      </svg>

      {/* Hover readout */}
      <div className="flex min-h-5 flex-wrap items-center justify-between gap-2 px-2 pb-1 text-[11px] text-slate-600">
        {hoverIdx !== null && dist[hoverIdx] !== undefined ? (
          <>
            <span className="font-mono font-semibold text-slate-900">
              {dist[hoverIdx].toFixed(2)} {isUm ? "µm" : "px"}
            </span>
            <div className="flex flex-wrap gap-2.5">
              {channels.map((ch) => (
                <span key={ch.index} className="inline-flex items-center gap-1 font-mono">
                  <span className="h-2 w-2 rounded-full" style={{ background: resolveChannelColor(ch.index, ch.color, style) }} />
                  {resolveChannelLabel(ch.index, ch.name, style)}: {(ch.values[hoverIdx] ?? 0).toFixed(1)}
                </span>
              ))}
            </div>
          </>
        ) : (
          <span className="text-slate-400">
            {profile.length_um ? `${profile.length_um.toFixed(2)} µm` : `${profile.length_px.toFixed(1)} px`} · {profile.n} pts
          </span>
        )}
      </div>
    </div>
  );
}

/** Inferno-like palette lookup for Cytofluorogram log1p density. */
function infernoColor(t: number): [number, number, number] {
  const x = Math.max(0, Math.min(1, t));
  if (x < 0.25) {
    const k = x / 0.25;
    return [Math.round(15 + 75 * k), Math.round(10 + 10 * k), Math.round(45 + 75 * k)];
  }
  if (x < 0.55) {
    const k = (x - 0.25) / 0.3;
    return [Math.round(90 + 115 * k), Math.round(20 + 45 * k), Math.round(120 - 30 * k)];
  }
  if (x < 0.85) {
    const k = (x - 0.55) / 0.3;
    return [Math.round(205 + 45 * k), Math.round(65 + 115 * k), Math.round(90 - 65 * k)];
  }
  const k = (x - 0.85) / 0.15;
  return [Math.round(250 + 5 * k), Math.round(180 + 72 * k), Math.round(25 + 145 * k)];
}

export function CytofluorogramCanvas({
  region,
  chA,
  chB,
}: {
  region: ColocRegionResult;
  chA: ChannelBrief;
  chB: ChannelBrief;
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const cyto = region.cytofluorogram;

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !cyto) return;
    const nb = cyto.bins || 128;
    if (canvas.width !== nb) canvas.width = nb;
    if (canvas.height !== nb) canvas.height = nb;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const img = ctx.createImageData(nb, nb);
    const px = img.data;
    // White background
    for (let i = 0; i < px.length; i += 4) {
      px[i] = 248;
      px[i + 1] = 250;
      px[i + 2] = 252;
      px[i + 3] = 255;
    }
    const denom = Math.log1p(Math.max(1, cyto.max_count));
    for (const [ix, iy, cnt] of cyto.cells) {
      if (ix < 0 || ix >= nb || iy < 0 || iy >= nb) continue;
      // Flip Y so low intensity is at bottom
      const row = nb - 1 - iy;
      const off = (row * nb + ix) * 4;
      const [r, g, b] = infernoColor(Math.log1p(cnt) / denom);
      px[off] = r;
      px[off + 1] = g;
      px[off + 2] = b;
      px[off + 3] = 255;
    }
    ctx.putImageData(img, 0, 0);
  }, [cyto]);

  if (!cyto) return null;
  const { a_min: a0, a_max: a1, b_min: b0, b_max: b1 } = cyto;
  const ta = region.thresholds?.ta;
  const tb = region.thresholds?.tb;
  const slope = region.metrics.ols_slope;
  const intercept = region.metrics.ols_intercept;

  const toPctX = (v: number) => Math.max(0, Math.min(100, ((v - a0) / Math.max(1e-9, a1 - a0)) * 100));
  const toPctY = (v: number) => Math.max(0, Math.min(100, 100 - ((v - b0) / Math.max(1e-9, b1 - b0)) * 100));

  return (
    <div className="rounded-xl border border-[var(--line)] bg-white p-3 text-black">
      <div className="grid grid-cols-[auto_1fr] gap-2">
        <div className="flex items-center justify-center">
          <span className="origin-center -rotate-90 whitespace-nowrap text-[11px] font-bold text-slate-800">{chB.name}</span>
        </div>
        <div className="relative aspect-square w-full max-w-[260px] justify-self-center border-b-2 border-l-2 border-black">
          <canvas ref={canvasRef} className="block h-full w-full" style={{ imageRendering: "pixelated" }} />
          <svg viewBox="0 0 100 100" preserveAspectRatio="none" className="pointer-events-none absolute inset-0 h-full w-full">
            {slope !== null && slope !== undefined && intercept !== null && intercept !== undefined && (
              <line
                x1={0}
                y1={toPctY(slope * a0 + intercept)}
                x2={100}
                y2={toPctY(slope * a1 + intercept)}
                stroke="#0ea5e9"
                strokeWidth={1.3}
              />
            )}
            {ta !== null && ta !== undefined && (
              <line x1={toPctX(ta)} x2={toPctX(ta)} y1={0} y2={100} stroke="#ef4444" strokeWidth={1} strokeDasharray="3 2" />
            )}
            {tb !== null && tb !== undefined && (
              <line x1={0} x2={100} y1={toPctY(tb)} y2={toPctY(tb)} stroke="#ef4444" strokeWidth={1} strokeDasharray="3 2" />
            )}
          </svg>
        </div>
        <span />
        <div className="flex items-center justify-between px-1 text-[10px] font-mono text-slate-600">
          <span>{Math.round(a0)}</span>
          <span className="font-sans text-[11px] font-bold text-slate-800">{chA.name}</span>
          <span>{Math.round(a1)}</span>
        </div>
      </div>
    </div>
  );
}

export function IcaChartSvg({
  region,
  chA,
  chB,
}: {
  region: ColocRegionResult;
  chA: ChannelBrief;
  chB: ChannelBrief;
}) {
  const ica = region.ica;
  if (!ica || !ica.pdm_norm.length) return null;
  const w = 180;
  const h = 130;
  const pad = 18;
  const xPx = (v: number) => pad + ((v + 1) / 2) * (w - pad - 8);
  const yPx = (v: number) => 12 + (1 - v) * (h - pad - 12);
  const colA = paperReadableColor(chA.color);
  const colB = paperReadableColor(chB.color);

  return (
    <div className="grid grid-cols-2 gap-2 rounded-xl border border-[var(--line)] bg-white p-2 text-black">
      {[
        { title: chA.name, vals: ica.a_norm, col: colA },
        { title: chB.name, vals: ica.b_norm, col: colB },
      ].map((panel) => (
        <svg key={panel.title} viewBox={`0 0 ${w} ${h}`} className="w-full">
          <text x={w / 2} y={10} textAnchor="middle" fontSize={9.5} fontWeight={700} fill="#000000">
            {panel.title}
          </text>
          <line x1={xPx(0)} x2={xPx(0)} y1={12} y2={h - pad} stroke="#64748b" strokeWidth={1} strokeDasharray="3 2" />
          <line x1={pad} x2={w - 8} y1={h - pad} y2={h - pad} stroke="#000000" strokeWidth={1.5} />
          <line x1={pad} x2={pad} y1={12} y2={h - pad} stroke="#000000" strokeWidth={1.5} />
          {ica.pdm_norm.map((pdm, i) => (
            <circle key={i} cx={xPx(pdm)} cy={yPx(panel.vals[i] ?? 0)} r={1.3} fill={panel.col} opacity={0.45} />
          ))}
          <text x={w / 2} y={h - 4} textAnchor="middle" fontSize={8} fontWeight={600} fill="#334155">
            PDM
          </text>
        </svg>
      ))}
    </div>
  );
}

export function CcfChartSvg({ region, distanceUnit = "auto" }: { region: ColocRegionResult; distanceUnit?: ColocDistanceUnit }) {
  const ccf = region.ccf;
  if (!ccf || !ccf.shifts_px.length) return null;
  const isUm = distanceUnit !== "px" && Boolean(ccf.shifts_um);
  const xs = isUm ? (ccf.shifts_um ?? ccf.shifts_px) : ccf.shifts_px;
  const w = 360;
  const h = 150;
  const padL = 38;
  const padR = 14;
  const padT = 14;
  const padB = 30;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;
  const x0 = xs[0] ?? -20;
  const x1 = xs[xs.length - 1] ?? 20;
  const valid = ccf.r_values.filter((v): v is number => v !== null);
  const y0 = Math.min(-0.1, ...(valid.length ? valid : [0])) - 0.05;
  const y1 = Math.max(0.2, ...(valid.length ? valid : [1])) + 0.08;
  const xPx = (v: number) => padL + ((v - x0) / Math.max(1e-9, x1 - x0)) * plotW;
  const yPx = (v: number) => padT + plotH - ((v - y0) / Math.max(1e-9, y1 - y0)) * plotH;

  const path = ccf.r_values
    .map((rv, i) => (rv === null ? null : `${i === 0 ? "M" : "L"}${xPx(xs[i]).toFixed(1)},${yPx(rv).toFixed(1)}`))
    .filter(Boolean)
    .join(" ");

  return (
    <div className="rounded-xl border border-[var(--line)] bg-white p-2 text-black">
      <svg viewBox={`0 0 ${w} ${h}`} className="w-full">
        <line x1={xPx(0)} x2={xPx(0)} y1={padT} y2={padT + plotH} stroke="#94a3b8" strokeWidth={1} strokeDasharray="3 2" />
        <line x1={padL} x2={padL + plotW} y1={yPx(0)} y2={yPx(0)} stroke="#cbd5e1" strokeWidth={1} />
        <path d={path} fill="none" stroke="#2563eb" strokeWidth={1.8} />
        {ccf.peak_r !== null && (
          <circle cx={xPx(isUm ? (ccf.peak_dx_um ?? 0) : ccf.peak_dx_px)} cy={yPx(ccf.peak_r)} r={3.5} fill="#dc2626" />
        )}
        <line x1={padL} x2={padL + plotW} y1={padT + plotH} y2={padT + plotH} stroke="#000000" strokeWidth={1.6} />
        <line x1={padL} x2={padL} y1={padT} y2={padT + plotH} stroke="#000000" strokeWidth={1.6} />
        <text x={padL - 5} y={padT + 8} textAnchor="end" fontSize={8.5} fontWeight={700} fill="#000000">
          {y1.toFixed(1)}
        </text>
        <text x={padL - 5} y={padT + plotH} textAnchor="end" fontSize={8.5} fontWeight={700} fill="#000000">
          {y0.toFixed(1)}
        </text>
        <text x={padL + plotW / 2} y={h - 5} textAnchor="middle" fontSize={9.5} fontWeight={700} fill="#000000">
          Shift dx ({isUm ? "µm" : "px"}) · Peak {isUm ? ccf.peak_dx_um : ccf.peak_dx_px} (r = {fmt(ccf.peak_r, 3)})
        </text>
      </svg>
    </div>
  );
}

export function ColocGroupChartSvg({
  summary,
  metric,
  label,
}: {
  summary: ColocSummary;
  metric: string;
  label: string;
}) {
  const groups = summary.groups.filter((g) => (g.values[metric] ?? []).length > 0);
  if (!groups.length) return null;
  const all = groups.flatMap((g) => g.values[metric] ?? []);
  const minVal = Math.min(0, ...all);
  const maxVal = Math.max(0.2, ...all) * 1.12;
  const w = 420;
  const h = 220;
  const padL = 46;
  const padR = 14;
  const padT = 22;
  const padB = 34;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;
  const bandW = plotW / groups.length;
  const yPx = (v: number) => padT + plotH - ((v - minVal) / Math.max(1e-6, maxVal - minVal)) * plotH;
  const ticks = niceTicks(minVal, maxVal, null, 3);

  return (
    <div className="rounded-xl border border-[var(--line)] bg-white p-2 text-black">
      <svg viewBox={`0 0 ${w} ${h}`} className="w-full" role="img" aria-label={label}>
        <text x={padL + plotW / 2} y={14} textAnchor="middle" fontSize={11.5} fontWeight={700} fill="#000000">
          {label}
        </text>
        <line x1={padL} x2={padL + plotW} y1={padT + plotH} y2={padT + plotH} stroke="#000000" strokeWidth={1.8} />
        <line x1={padL} x2={padL} y1={padT} y2={padT + plotH} stroke="#000000" strokeWidth={1.8} />
        {ticks.map((tk) => (
          <g key={tk}>
            <line x1={padL - 4} x2={padL} y1={yPx(tk)} y2={yPx(tk)} stroke="#000000" strokeWidth={1.5} />
            <text x={padL - 7} y={yPx(tk) + 3} textAnchor="end" fontSize={9.5} fontWeight={700} fill="#000000">
              {tk}
            </text>
          </g>
        ))}
        {groups.map((g, gi) => {
          const vals = g.values[metric] ?? [];
          const st = g.metrics[metric];
          const cx = padL + bandW * gi + bandW / 2;
          const bw = Math.min(48, bandW * 0.52);
          const col = GROUP_COLORS[gi % GROUP_COLORS.length];
          const mean = st?.mean ?? 0;
          const sd = st?.sd ?? 0;
          const yZero = yPx(Math.max(minVal, 0));
          const yMean = yPx(mean);
          return (
            <g key={g.group}>
              <rect
                x={cx - bw / 2}
                y={Math.min(yMean, yZero)}
                width={bw}
                height={Math.max(1, Math.abs(yZero - yMean))}
                fill={`${col}33`}
                stroke={col}
                strokeWidth={1.6}
              />
              {st && st.n > 1 && (
                <>
                  <line x1={cx} x2={cx} y1={yPx(mean - sd)} y2={yPx(mean + sd)} stroke="#000000" strokeWidth={1.4} />
                  <line x1={cx - 6} x2={cx + 6} y1={yPx(mean + sd)} y2={yPx(mean + sd)} stroke="#000000" strokeWidth={1.4} />
                  <line x1={cx - 6} x2={cx + 6} y1={yPx(mean - sd)} y2={yPx(mean - sd)} stroke="#000000" strokeWidth={1.4} />
                </>
              )}
              {vals.map((v, i) => (
                <circle
                  key={i}
                  cx={cx + (((i * 37) % 17) / 17 - 0.5) * bw * 0.72}
                  cy={yPx(v)}
                  r={2.8}
                  fill={col}
                  stroke="#000000"
                  strokeWidth={0.7}
                />
              ))}
              <text x={cx} y={h - 10} textAnchor="middle" fontSize={10} fontWeight={700} fill="#000000">
                {g.group.length > 14 ? `…${g.group.slice(-13)}` : g.group}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}
