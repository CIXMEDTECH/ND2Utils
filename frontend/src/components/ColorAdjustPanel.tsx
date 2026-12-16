import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type PointerEvent as ReactPointerEvent } from "react";
import { ArrowCounterClockwise, LinkSimple, LinkSimpleBreak, MagicWand, SpinnerGap } from "@phosphor-icons/react";
import {
  LIMITS,
  NEUTRAL_LEVELS,
  autoAdjust,
  defaultAdjust,
  effectiveLevels,
  isNeutral,
  sanitizeLevels,
  setLinked,
  valueRange,
  type ChannelHistogram,
  type ColorAdjust,
  type Levels,
} from "../lib/colorAdjust";
import type { HistogramSource } from "../lib/imageAdjust";
import type { SlideInfo } from "../lib/types";
import { useApp } from "../store";

const CHANNELS = [
  { key: "R", fill: "rgb(239 68 68 / 0.30)", stroke: "rgb(239 68 68)", text: "text-red-500" },
  { key: "G", fill: "rgb(34 197 94 / 0.30)", stroke: "rgb(34 197 94)", text: "text-green-500" },
  { key: "B", fill: "rgb(59 130 246 / 0.30)", stroke: "rgb(59 130 246)", text: "text-blue-500" },
];
const W = 256;
const H = 64;
const STEP = 1 / 255;

type Handle = "black" | "gamma" | "white";
type Label = (zh: string, en: string) => string;

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

function useLabel(): Label {
  const lang = useApp((s) => s.lang);
  return (zh, en) => (String(lang).startsWith("zh") ? zh : en);
}

/** Histogram of the visible area, refreshed shortly after the view stops moving. */
function useVisibleHistogram(viewer: HistogramSource | null, full: number): ChannelHistogram | null {
  const [hist, setHist] = useState<ChannelHistogram | null>(null);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    if (!viewer) return;
    let timer = 0;
    let last = "";
    const unsubscribe = viewer.subscribe((state) => {
      const r = state.rect;
      const key = `${state.level}|${Math.round(r.x)}|${Math.round(r.y)}|${Math.round(r.w)}|${Math.round(r.h)}`;
      if (key === last) return;
      last = key;
      window.clearTimeout(timer);
      timer = window.setTimeout(() => setTick((n) => n + 1), 450);
    });
    return () => {
      unsubscribe();
      window.clearTimeout(timer);
    };
  }, [viewer]);
  useEffect(() => {
    if (!viewer) {
      setHist(null);
      return;
    }
    let cancelled = false;
    void viewer
      .visibleHistogram({ full })
      .then((h) => {
        if (!cancelled) setHist(h);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [viewer, full, tick]);
  return hist;
}

/** Step outline of one channel (sqrt scale, so the white background peak does not flatten the rest). */
function histPath(counts: Float64Array, total: number, peak: number): string {
  const n = counts.length;
  let d = `M0 ${H}`;
  for (let i = 0; i < n; i++) {
    const y = H - (Math.sqrt(counts[i] / total) / peak) * (H - 2);
    d += ` L${((i / n) * W).toFixed(1)} ${y.toFixed(1)} L${(((i + 1) / n) * W).toFixed(1)} ${y.toFixed(1)}`;
  }
  return `${d} L${W} ${H} Z`;
}

function Triangle({ fill }: { fill: string }) {
  return (
    <svg width="12" height="10" viewBox="0 0 12 10" aria-hidden>
      <path d="M6 0.8 L11.2 9.2 H0.8 Z" fill={fill} stroke="currentColor" strokeWidth="1" strokeLinejoin="round" />
    </svg>
  );
}

/** Histogram with black point, midtone (gamma) and white point handles. */
function LevelsEditor({
  levels,
  onChange,
  hist,
  focus,
  linked,
  full,
  L,
}: {
  levels: Levels;
  onChange: (next: Levels) => void;
  hist: ChannelHistogram | null;
  focus: number;
  linked: boolean;
  full: number;
  L: Label;
}) {
  const trackRef = useRef<HTMLDivElement>(null);
  const drag = useRef<Handle | null>(null);
  const midtone = levels.black + (levels.white - levels.black) * Math.pow(0.5, levels.gamma);

  const paths = useMemo(() => {
    if (!hist) return [];
    let peak = 0;
    hist.counts.forEach((counts, c) => {
      const total = hist.total[c] || 1;
      for (let i = 0; i < counts.length; i++) peak = Math.max(peak, Math.sqrt(counts[i] / total));
    });
    if (!peak) return [];
    return hist.counts.map((counts, c) => (hist.total[c] ? histPath(counts, hist.total[c], peak) : ""));
  }, [hist]);

  const set = (kind: Handle, f: number) => {
    if (kind === "black") onChange(sanitizeLevels({ ...levels, black: Math.min(f, levels.white - STEP) }));
    else if (kind === "white") onChange(sanitizeLevels({ ...levels, white: Math.max(f, levels.black + STEP) }));
    else {
      const x = clamp((f - levels.black) / (levels.white - levels.black), 0.01, 0.99);
      onChange(sanitizeLevels({ ...levels, gamma: Math.log(x) / Math.log(0.5) }));
    }
  };
  const reset = (kind: Handle) => onChange(sanitizeLevels({ ...levels, [kind]: NEUTRAL_LEVELS[kind] }));
  const fraction = (e: ReactPointerEvent) => {
    const r = trackRef.current?.getBoundingClientRect();
    return r && r.width > 0 ? clamp((e.clientX - r.left) / r.width, 0, 1) : 0;
  };
  const start = (kind: Handle, e: ReactPointerEvent) => {
    if (e.button !== 0) return;
    drag.current = kind;
    trackRef.current?.setPointerCapture(e.pointerId);
  };
  const onTrackDown = (e: ReactPointerEvent) => {
    if (e.button !== 0) return;
    const f = fraction(e);
    const near = (["black", "gamma", "white"] as Handle[])
      .map((k) => ({ k, d: Math.abs((k === "black" ? levels.black : k === "white" ? levels.white : midtone) - f) }))
      .sort((a, b) => a.d - b.d)[0].k;
    start(near, e);
    set(near, f);
  };
  const onKey = (kind: Handle, e: KeyboardEvent) => {
    const dir = e.key === "ArrowLeft" || e.key === "ArrowDown" ? -1 : e.key === "ArrowRight" || e.key === "ArrowUp" ? 1 : 0;
    if (!dir) return;
    e.preventDefault();
    const delta = dir * STEP * (e.shiftKey ? 10 : 1);
    if (kind === "gamma") onChange(sanitizeLevels({ ...levels, gamma: levels.gamma * (1 - delta * 4) }));
    else set(kind, (kind === "black" ? levels.black : levels.white) + delta);
  };
  const fmt = (v: number) => String(Math.round(v * full));
  const handles: { kind: Handle; at: number; fill: string; label: string; value: string }[] = [
    { kind: "black", at: levels.black, fill: "#111", label: L("黑点", "Black point"), value: fmt(levels.black) },
    { kind: "gamma", at: midtone, fill: "#8a8f98", label: L("中间调 (Gamma)", "Midtones (gamma)"), value: levels.gamma.toFixed(2) },
    { kind: "white", at: levels.white, fill: "#fff", label: L("白点", "White point"), value: fmt(levels.white) },
  ];

  return (
    <div className="grid gap-1">
      <div className="relative h-16 overflow-hidden rounded-md border border-[var(--line)] bg-[var(--bg)]">
        {paths.length ? (
          <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" className="absolute inset-0 h-full w-full" aria-hidden>
            {paths.map((d, c) =>
              d ? (
                <path
                  key={c}
                  d={d}
                  fill={CHANNELS[c]?.fill ?? "rgb(148 163 184 / 0.3)"}
                  stroke={CHANNELS[c]?.stroke ?? "rgb(148 163 184)"}
                  strokeWidth={0.6}
                  vectorEffect="non-scaling-stroke"
                  opacity={linked || c === focus ? 1 : 0.25}
                />
              ) : null,
            )}
            <rect x={0} y={0} width={levels.black * W} height={H} fill="rgb(0 0 0 / 0.28)" />
            <rect x={levels.white * W} y={0} width={(1 - levels.white) * W} height={H} fill="rgb(0 0 0 / 0.28)" />
          </svg>
        ) : (
          <span className="absolute inset-0 flex items-center justify-center text-2xs text-[var(--text-dim)]">
            {L("正在统计当前区域…", "Reading the visible area…")}
          </span>
        )}
      </div>
      <div
        ref={trackRef}
        className="relative h-3 cursor-pointer touch-none text-[var(--text-dim)]"
        onPointerDown={onTrackDown}
        onPointerMove={(e) => drag.current && set(drag.current, fraction(e))}
        onPointerUp={() => (drag.current = null)}
        onPointerCancel={() => (drag.current = null)}
      >
        {handles.map((h) => (
          <button
            key={h.kind}
            type="button"
            role="slider"
            aria-label={h.label}
            aria-valuetext={h.value}
            title={`${h.label}: ${h.value} · ${L("双击恢复默认", "double-click to reset")}`}
            className="absolute top-0 -translate-x-1/2 rounded-sm leading-none hover:text-[var(--text)] focus-visible:text-[var(--accent)] focus-visible:outline-none"
            style={{ left: `${h.at * 100}%` }}
            onPointerDown={(e) => {
              e.stopPropagation();
              start(h.kind, e);
            }}
            onDoubleClick={() => reset(h.kind)}
            onContextMenu={(e) => {
              e.preventDefault();
              reset(h.kind);
            }}
            onKeyDown={(e) => onKey(h.kind, e)}
          >
            <Triangle fill={h.fill} />
          </button>
        ))}
      </div>
      <div className="flex justify-between font-mono text-2xs tabular-nums text-[var(--text-dim)]">
        {handles.map((h) => (
          <span key={h.kind}>{h.value}</span>
        ))}
      </div>
    </div>
  );
}

function Slider({
  label,
  value,
  min,
  max,
  neutral,
  format,
  onChange,
  L,
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  neutral: number;
  format: (v: number) => string;
  onChange: (v: number) => void;
  L: Label;
}) {
  return (
    <label className="grid grid-cols-[3.4rem_minmax(0,1fr)_2.8rem] items-center gap-2 text-xs" title={L("双击恢复默认", "Double-click to reset")}>
      <span className="truncate text-[var(--text-dim)]">{label}</span>
      <input
        type="range"
        min={min}
        max={max}
        step={0.01}
        value={value}
        onChange={(e) => onChange(Number(e.target.value))}
        onDoubleClick={() => onChange(neutral)}
        className="stage-zoom-slider"
      />
      <span className="text-right font-mono tabular-nums">{format(value)}</span>
    </label>
  );
}

const signed = (v: number) => `${v > 0.004 ? "+" : ""}${Math.round(v * 100)}`;

/**
 * Colour adjustment of native RGB slides (CaseViewer / SlideViewer "Color Adjust"): levels on a
 * histogram of the visible area, brightness / contrast / saturation and one-click auto levels.
 * Display and image exports only; the pixels in the file are not changed.
 */
export function ColorAdjustPanel({
  info,
  viewer,
  adjust,
  onChange,
}: {
  info: Pick<SlideInfo, "dtype" | "autoscale">;
  viewer: HistogramSource | null;
  adjust: ColorAdjust;
  onChange: (next: ColorAdjust) => void;
}) {
  const L = useLabel();
  const full = useMemo(() => valueRange(info), [info]);
  const hist = useVisibleHistogram(viewer, full);
  const [focus, setFocus] = useState(0);
  const [whiteBalance, setWhiteBalance] = useState(false);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const levels = effectiveLevels(adjust, focus);

  const setLevels = (next: Levels) =>
    onChange(adjust.linked ? { ...adjust, master: next } : { ...adjust, channels: adjust.channels.map((c, i) => (i === focus ? next : c)) });

  async function runAuto() {
    if (!viewer || busy) return;
    setBusy(true);
    setNote(null);
    try {
      const h = await viewer.visibleHistogram({ full });
      const next = h ? autoAdjust(h, adjust, { whiteBalance }) : null;
      if (next) onChange(next);
      else setNote(L("当前区域几乎没有明暗差异，无法自动调整。", "The visible area is too flat to adjust automatically."));
    } catch {
      setNote(L("自动调整失败，请重试。", "Auto adjust failed. Please try again."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="grid gap-2.5">
      <div className="flex items-center gap-1.5">
        <button
          type="button"
          onClick={() => void runAuto()}
          disabled={!viewer || busy}
          title={L("按当前可见区域设置最佳对比度", "Best fit for the visible area")}
          className="inline-flex items-center gap-1 rounded-md bg-[var(--accent)] px-2 py-1 text-xs font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-50"
        >
          {busy ? <SpinnerGap size={12} className="animate-spin" /> : <MagicWand size={12} />}
          {L("自动", "Auto")}
        </button>
        <label className="inline-flex cursor-pointer items-center gap-1 text-2xs text-[var(--text-dim)]" title={L("自动时按 R/G/B 分别设黑白点，去除偏色", "Auto sets black / white points per channel to remove a colour cast")}>
          <input type="checkbox" checked={whiteBalance} onChange={(e) => setWhiteBalance(e.target.checked)} className="accent-[var(--accent)]" />
          {L("同时校正偏色", "Also fix colour cast")}
        </label>
        <button
          type="button"
          onClick={() => onChange(defaultAdjust(adjust.channels.length))}
          disabled={isNeutral(adjust)}
          title={L("全部恢复默认", "Reset all")}
          className="ml-auto inline-flex items-center gap-1 rounded-md px-1.5 py-1 text-xs text-[var(--accent)] hover:bg-[var(--accent-soft)] disabled:text-[var(--text-dim)] disabled:opacity-50 disabled:hover:bg-transparent"
        >
          <ArrowCounterClockwise size={12} />
          {L("重置", "Reset")}
        </button>
      </div>

      <div className="flex items-center gap-1">
        <span className="text-xs font-medium">{L("色阶", "Levels")}</span>
        {!adjust.linked &&
          adjust.channels.slice(0, CHANNELS.length).map((_, i) => (
            <button
              key={i}
              type="button"
              onClick={() => setFocus(i)}
              aria-pressed={focus === i}
              className={`rounded px-1.5 font-mono text-2xs font-semibold ${CHANNELS[i].text} ${focus === i ? "bg-[var(--accent-soft)]" : "opacity-60 hover:opacity-100"}`}
            >
              {CHANNELS[i].key}
            </button>
          ))}
        <button
          type="button"
          onClick={() => onChange(setLinked(adjust, !adjust.linked))}
          aria-pressed={adjust.linked}
          title={adjust.linked ? L("R/G/B 联动：不改变色相。点击分通道调整", "R/G/B linked: hues are kept. Click to adjust per channel") : L("点击恢复 R/G/B 联动", "Click to link R/G/B again")}
          className="ml-auto inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-2xs text-[var(--text-dim)] hover:bg-[var(--bg)] hover:text-[var(--text)]"
        >
          {adjust.linked ? <LinkSimple size={12} /> : <LinkSimpleBreak size={12} />}
          {adjust.linked ? L("RGB 联动", "RGB linked") : L("分通道", "Per channel")}
        </button>
      </div>
      <LevelsEditor levels={levels} onChange={setLevels} hist={hist} focus={focus} linked={adjust.linked} full={full} L={L} />

      <div className="grid gap-1.5">
        <Slider L={L} label={L("亮度", "Brightness")} value={adjust.brightness} min={LIMITS.brightness[0]} max={LIMITS.brightness[1]} neutral={0} format={signed} onChange={(v) => onChange({ ...adjust, brightness: v })} />
        <Slider L={L} label={L("对比度", "Contrast")} value={adjust.contrast} min={LIMITS.contrast[0]} max={LIMITS.contrast[1]} neutral={0} format={signed} onChange={(v) => onChange({ ...adjust, contrast: v })} />
        <Slider L={L} label={L("饱和度", "Saturation")} value={adjust.saturation} min={LIMITS.saturation[0]} max={LIMITS.saturation[1]} neutral={1} format={(v) => `${Math.round(v * 100)}%`} onChange={(v) => onChange({ ...adjust, saturation: v })} />
      </div>

      {note && <p className="text-2xs leading-4 text-amber-500">{note}</p>}
      <p className="text-2xs leading-4 text-[var(--text-dim)]">
        {L("直方图来自当前可见区域；双击滑块恢复默认。只影响显示与图像导出，不改动原文件。", "Histogram of the visible area; double-click a control to reset. Affects display and image exports only.")}
      </p>
    </div>
  );
}
