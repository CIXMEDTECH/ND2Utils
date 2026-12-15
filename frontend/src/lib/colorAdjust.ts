/**
 * Colour adjustment of native RGB (brightfield) slides, modelled on 3DHISTECH CaseViewer /
 * SlideViewer "Color Adjust": levels (black point, white point, midtone gamma) on a histogram,
 * brightness / contrast, saturation and a one-click auto ("best fit") from the visible area.
 *
 * Levels, brightness and contrast are folded into each channel's display window (min / max /
 * gamma), so the existing pipeline (WebGL, CPU fallback, server tiles, minimap, exports) renders
 * them unchanged. Saturation mixes channels and is applied after compositing: a CSS
 * `saturate()` on the slide canvas, and the same matrix (saturationMatrix) in exports.
 *
 * Linked levels (the default) use one window for R, G and B, so contrast is stretched without
 * shifting hues. Per-channel levels and auto white balance are opt-in.
 */
import type { ChannelDisplay } from "./slide";
import type { SlideInfo } from "./types";
import { readPref, writePref } from "./storage";

export interface Levels {
  /** Black point, 0..1 of the value range. */
  black: number;
  /** White point, 0..1 of the value range (always > black). */
  white: number;
  /** Midtone gamma: 1 = linear, > 1 brightens midtones, < 1 darkens them. */
  gamma: number;
}

export interface ColorAdjust {
  /** One set of levels for all channels (no colour shift). */
  linked: boolean;
  /** Levels used while linked. */
  master: Levels;
  /** Per-channel levels used while unlinked (R, G, B). */
  channels: Levels[];
  /** -1..1, 0 = neutral: shifts the window by up to half the value range. */
  brightness: number;
  /** -1..1, 0 = neutral: narrows (+) or widens (-) the window up to 2x. */
  contrast: number;
  /** 0..3, 1 = neutral (0 = greyscale). */
  saturation: number;
}

export const LIMITS = {
  brightness: [-1, 1],
  contrast: [-1, 1],
  saturation: [0, 3],
  gamma: [0.1, 5],
} as const;

/** Smallest black→white distance (one 8-bit step). */
const MIN_WINDOW = 1 / 255;
const EPS = 1e-4;

export const NEUTRAL_LEVELS: Levels = { black: 0, white: 1, gamma: 1 };

export function defaultAdjust(channels = 3): ColorAdjust {
  return {
    linked: true,
    master: { ...NEUTRAL_LEVELS },
    channels: Array.from({ length: channels }, () => ({ ...NEUTRAL_LEVELS })),
    brightness: 0,
    contrast: 0,
    saturation: 1,
  };
}

const clamp = (v: number, lo: number, hi: number) => (Number.isFinite(v) ? Math.min(hi, Math.max(lo, v)) : lo);

/** Valid levels: 0 <= black < white <= 1, gamma within LIMITS. */
export function sanitizeLevels(lv: Partial<Levels> | null | undefined): Levels {
  let black = clamp(Number(lv?.black ?? 0), 0, 1 - MIN_WINDOW);
  let white = clamp(Number(lv?.white ?? 1), MIN_WINDOW, 1);
  if (white - black < MIN_WINDOW) {
    if (black + MIN_WINDOW <= 1) white = black + MIN_WINDOW;
    else black = white - MIN_WINDOW;
  }
  const gamma = clamp(Number(lv?.gamma ?? 1), LIMITS.gamma[0], LIMITS.gamma[1]);
  return { black, white, gamma };
}

export function isNeutralLevels(lv: Levels): boolean {
  return Math.abs(lv.black) < EPS && Math.abs(lv.white - 1) < EPS && Math.abs(lv.gamma - 1) < EPS;
}

export function isNeutral(a: ColorAdjust): boolean {
  const levelsNeutral = a.linked ? isNeutralLevels(a.master) : a.channels.every(isNeutralLevels);
  return levelsNeutral && Math.abs(a.brightness) < EPS && Math.abs(a.contrast) < EPS && Math.abs(a.saturation - 1) < EPS;
}

/** The levels channel `index` is drawn with. */
export function effectiveLevels(a: ColorAdjust, index: number): Levels {
  return a.linked ? a.master : (a.channels[index] ?? a.master);
}

/** Switch linked / per-channel without a visible jump (unlinking copies the master). */
export function setLinked(a: ColorAdjust, linked: boolean): ColorAdjust {
  if (linked === a.linked) return a;
  if (!linked) return { ...a, linked, channels: a.channels.map(() => ({ ...a.master })) };
  return { ...a, linked };
}

/** Full value range of the slide's samples (the 0..1 of the levels). */
export function valueRange(info: Pick<SlideInfo, "dtype" | "autoscale">): number {
  if (info.dtype === "uint8") return 255;
  const hi = Math.max(0, ...info.autoscale.map((a) => a.max));
  if (info.dtype === "uint16") return Math.max(255, 2 ** Math.ceil(Math.log2(Math.max(hi, 255) + 1)) - 1);
  return hi > 0 ? hi : 1;
}

/**
 * Apply the adjustment to the slide's channel displays: every channel visible, white-balance gain
 * and brightness multipliers reset to neutral, window and gamma from levels + brightness/contrast.
 */
export function adjustToDisplay(base: ChannelDisplay[], a: ColorAdjust, full: number): ChannelDisplay[] {
  const factor = 2 ** clamp(a.contrast, LIMITS.contrast[0], LIMITS.contrast[1]);
  const shift = clamp(a.brightness, LIMITS.brightness[0], LIMITS.brightness[1]) * 0.5;
  return base.map((d, i) => {
    const lv = sanitizeLevels(effectiveLevels(a, i));
    const half = (lv.white - lv.black) / 2 / factor;
    const center = (lv.black + lv.white) / 2 - shift;
    return {
      ...d,
      visible: true,
      min: (center - half) * full,
      max: (center + half) * full,
      gamma: lv.gamma,
      gain: 1,
      brightness: 1,
    };
  });
}

/** CSS filter for the slide canvas ("" when saturation is neutral). */
export function saturationFilter(saturation: number): string {
  const s = clamp(saturation, LIMITS.saturation[0], LIMITS.saturation[1]);
  return Math.abs(s - 1) < EPS ? "" : `saturate(${s.toFixed(3)})`;
}

/** Row-major 3x3 matrix of CSS `saturate(s)` (Filter Effects spec), for exports. */
export function saturationMatrix(saturation: number): number[] {
  const s = clamp(saturation, LIMITS.saturation[0], LIMITS.saturation[1]);
  return [
    0.213 + 0.787 * s, 0.715 - 0.715 * s, 0.072 - 0.072 * s,
    0.213 - 0.213 * s, 0.715 + 0.285 * s, 0.072 - 0.072 * s,
    0.213 - 0.213 * s, 0.715 - 0.715 * s, 0.072 + 0.928 * s,
  ];
}

// --- histogram & auto --------------------------------------------------------------------

export const HIST_BINS = 256;

/** Per-channel histogram of raw sample values over 0..full. */
export interface ChannelHistogram {
  full: number;
  bins: number;
  counts: Float64Array[];
  /** Samples counted per channel. */
  total: number[];
}

export function emptyHistogram(channels: number, full: number, bins = HIST_BINS): ChannelHistogram {
  return {
    full,
    bins,
    counts: Array.from({ length: channels }, () => new Float64Array(bins)),
    total: new Array<number>(channels).fill(0),
  };
}

/** Count every `step`-th sample of one channel plane. */
export function addToHistogram(h: ChannelHistogram, channel: number, data: ArrayLike<number>, step = 1): void {
  const counts = h.counts[channel];
  if (!counts) return;
  const scale = h.bins / (h.full || 1);
  const last = h.bins - 1;
  let n = 0;
  for (let i = 0; i < data.length; i += step) {
    const v = data[i];
    if (!(v >= 0)) {
      if (v < 0) counts[0]++;
      else continue; // NaN
    } else {
      const bin = Math.floor(v * scale);
      counts[bin > last ? last : bin]++;
    }
    n++;
  }
  h.total[channel] += n;
}

/** Lowest bin edge with at least `q` (0..1) of the samples below it, as 0..1 of the range. */
function lowerPercentile(counts: Float64Array, total: number, q: number): number {
  const target = total * q;
  let acc = 0;
  for (let i = 0; i < counts.length; i++) {
    acc += counts[i];
    if (acc > target) return i / counts.length;
  }
  return 0;
}

/** Highest bin edge with at least `q` (0..1) of the samples above it, as 0..1 of the range. */
function upperPercentile(counts: Float64Array, total: number, q: number): number {
  const target = total * q;
  let acc = 0;
  for (let i = counts.length - 1; i >= 0; i--) {
    acc += counts[i];
    if (acc > target) return (i + 1) / counts.length;
  }
  return 1;
}

export interface AutoOptions {
  /** Per-channel black/white points: neutralises a colour cast (white balance). Default false. */
  whiteBalance?: boolean;
  /** Fraction of samples clipped to black (default 0.1 %). */
  clipLow?: number;
  /** Fraction of samples clipped to white (default 0.5 %). */
  clipHigh?: number;
}

/**
 * Best fit from a histogram of the visible area: black / white points moved onto the darkest and
 * lightest tones that actually occur, gamma 1, brightness / contrast reset; saturation is kept.
 * Linked (default): one window spanning all channels, so hues are preserved. Returns null when the
 * histogram is empty or flat.
 */
export function autoAdjust(h: ChannelHistogram, current: ColorAdjust, options: AutoOptions = {}): ColorAdjust | null {
  const clipLow = options.clipLow ?? 0.001;
  const clipHigh = options.clipHigh ?? 0.005;
  const per = h.counts.map((counts, i) =>
    h.total[i] > 0
      ? { black: lowerPercentile(counts, h.total[i], clipLow), white: upperPercentile(counts, h.total[i], clipHigh) }
      : null,
  );
  const valid = per.filter((p): p is { black: number; white: number } => p !== null);
  if (!valid.length) return null;
  const usable = (p: { black: number; white: number }) => p.white - p.black >= 2 / h.bins;

  if (options.whiteBalance) {
    if (!valid.every(usable)) return null;
    const channels = per.map((p, i) => sanitizeLevels(p ? { ...p, gamma: 1 } : (current.channels[i] ?? NEUTRAL_LEVELS)));
    return { ...current, linked: false, channels, brightness: 0, contrast: 0 };
  }

  const master = {
    black: Math.min(...valid.map((p) => p.black)),
    white: Math.max(...valid.map((p) => p.white)),
  };
  if (!usable(master)) return null;
  const levels = sanitizeLevels({ ...master, gamma: 1 });
  return {
    ...current,
    linked: true,
    master: levels,
    channels: current.channels.map(() => ({ ...levels })),
    brightness: 0,
    contrast: 0,
  };
}

// --- persistence -------------------------------------------------------------------------

/** Validate a stored adjustment (localStorage / slide prefs); null when unusable. */
export function parseAdjust(raw: unknown, channels = 3): ColorAdjust | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Partial<ColorAdjust>;
  const fallback = defaultAdjust(channels);
  const list = Array.isArray(r.channels) ? r.channels : [];
  return {
    linked: r.linked !== false,
    master: sanitizeLevels(r.master),
    channels: fallback.channels.map((_, i) => sanitizeLevels(list[i])),
    brightness: clamp(Number(r.brightness ?? 0), LIMITS.brightness[0], LIMITS.brightness[1]),
    contrast: clamp(Number(r.contrast ?? 0), LIMITS.contrast[0], LIMITS.contrast[1]),
    saturation: clamp(Number(r.saturation ?? 1), LIMITS.saturation[0], LIMITS.saturation[1]),
  };
}

const ADJUST_KEY = "nd2utils.slide.color.";

/** The colour adjustment last used for this slide (neutral when none was saved). */
export function loadAdjust(id: string, channels = 3): ColorAdjust {
  try {
    return parseAdjust(JSON.parse(readPref(ADJUST_KEY + id) ?? "null"), channels) ?? defaultAdjust(channels);
  } catch {
    return defaultAdjust(channels);
  }
}

export function saveAdjust(id: string, a: ColorAdjust): void {
  writePref(ADJUST_KEY + id, JSON.stringify(a));
}
