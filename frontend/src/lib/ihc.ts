import { IHC_BIN, IHC_SCORING_KEYS, type IhcCellKey, type IhcCellMap, type IhcCompartment, type IhcOutline, type IhcParams, type IhcPreview, type IhcRegion, type IhcRings, type IhcScore, type IhcTissue } from "./api";

/** IHC scoring and cell colouring in the browser. Thresholds only re-grade cells that were already
 * detected, so dragging them needs no request. The rules match backend/nd2utils/ihc.py. */

/** QuPath convention: negative blue, 1+ yellow, 2+ orange, 3+ red. */
export const CLASS_COLORS = ["#3b82f6", "#facc15", "#f97316", "#dc2626"];
const CLASS_RGB = CLASS_COLORS.map((c) => [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16)));

// --- scoring -------------------------------------------------------------------------------------

/** Half to even, like Python's round(). */
function round(v: number): number {
  const r = Math.round(v);
  return Math.abs(v % 1) === 0.5 && r % 2 !== 0 ? r - 1 : r;
}

const toBin = (od: number) => Math.max(0, round(od / IHC_BIN));

const sum = (hist: number[], from: number, to = hist.length) => {
  let n = 0;
  for (let i = from; i < Math.min(to, hist.length); i++) n += hist[i];
  return n;
};

function classCounts(hist: number[], thresholds: number[]): number[] {
  const [a, b, c] = thresholds.map(toBin);
  return [sum(hist, 0, a), sum(hist, a, b), sum(hist, b, c), sum(hist, c)];
}

const allredProportion = (p: number) => (p <= 0 ? 0 : p < 1 ? 1 : p <= 10 ? 2 : p <= 33.3 ? 3 : p <= 66.7 ? 4 : 5);
const irsProportion = (p: number) => (p <= 0 ? 0 : p < 10 ? 1 : p <= 50 ? 2 : p <= 80 ? 3 : 4);

export type IhcMeasured = { hists?: Record<IhcCompartment, number[]>; pixel_hist?: number[]; tissue_area_mm2?: number };

export function scoreIhc(m: IhcMeasured, p: Pick<IhcParams, "compartment" | "thresholds" | "pixel_dab_threshold">): IhcScore | null {
  const hist = m.hists?.[p.compartment];
  if (!hist) return null;
  const [n0, n1, n2, n3] = classCounts(hist, p.thresholds);
  const total = n0 + n1 + n2 + n3;
  const pos = n1 + n2 + n3;
  const pct = (n: number) => (total ? (100 * n) / total : 0);
  const positive = pct(pos);
  const intensity = pos ? round((n1 + 2 * n2 + 3 * n3) / pos) : 0;
  const area = m.tissue_area_mm2 ?? 0;
  const out: IhcScore = {
    n_cells: total,
    n_negative: n0,
    n_1plus: n1,
    n_2plus: n2,
    n_3plus: n3,
    pct_1plus: pct(n1),
    pct_2plus: pct(n2),
    pct_3plus: pct(n3),
    positive_pct: positive,
    h_score: pct(n1) + 2 * pct(n2) + 3 * pct(n3),
    mean_intensity_score: intensity,
    allred_proportion: allredProportion(positive),
    allred_intensity: intensity,
    allred_score: pos ? allredProportion(positive) + intensity : 0,
    irs_proportion: irsProportion(positive),
    irs: irsProportion(positive) * intensity,
    cells_per_mm2: area ? total / area : null,
    positive_per_mm2: area ? pos / area : null,
    tissue_area_mm2: area,
    er_pr_category: !total ? "n/a" : positive < 1 ? "negative" : positive <= 10 ? "low positive" : "positive",
  };
  const ph = m.pixel_hist;
  if (ph) {
    const px = sum(ph, 0);
    const [, p1, p2, p3] = classCounts(ph, p.thresholds);
    out.pixel_positive_pct = px ? (100 * sum(ph, toBin(p.pixel_dab_threshold || p.thresholds[0]))) / px : 0;
    out.pixel_mean_dab_od = px ? ph.reduce((acc, n, i) => acc + n * (i + 0.5) * IHC_BIN, 0) / px : 0;
    out.pixel_h_score = px ? (100 * (p1 + 2 * p2 + 3 * p3)) / px : 0;
  }
  return out;
}

/** The parameters that decide which cells are found. "auto" picks the detection channel from the
 * compartment, so changing the compartment only matters here when that choice changes. */
export function detectionKey(p: IhcParams): string {
  const channel = p.detect_channel !== "auto" ? p.detect_channel : p.compartment === "nucleus" ? "optical_density_sum" : "hematoxylin";
  const rest = Object.entries(p).filter(([k]) => !(IHC_SCORING_KEYS as readonly string[]).includes(k));
  return JSON.stringify({ ...Object.fromEntries(rest), detect_channel: channel });
}

// --- drawing -------------------------------------------------------------------------------------

function bytes(b64: string): ArrayBuffer {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out.buffer;
}

/** Class 0-3 of every histogram bin. */
function classOfBin(thresholds: number[]): Uint8Array {
  const cuts = thresholds.map(toBin);
  return Uint8Array.from({ length: 600 }, (_, b) => cuts.filter((c) => b >= c).length);
}

/** Not among the class colours. */
export const TISSUE_COLOR = "#16a34a";
export const INK_COLOR = "#d946ef";
export const REGION_COLORS = { include: "#0284c7", exclude: "#334155" };

type Grading = Pick<IhcParams, "compartment" | "thresholds">;

/** Where the image lies on a canvas: canvas px = (µm - x) * k, for a canvas of w x h px. */
export interface UmView {
  k: number;
  x: number;
  y: number;
  w: number;
  h: number;
}

/** Draws one layer in µm, so it stays sharp at every zoom level. */
export type Layer = (ctx: CanvasRenderingContext2D, view: UmView, grading: Grading) => void;

/** Everything drawn by `draw` is in µm; lines of `px(n)` µm are n pixels wide. */
function inUm(ctx: CanvasRenderingContext2D, view: UmView, draw: (px: (n: number) => number) => void): void {
  ctx.save();
  ctx.scale(view.k, view.k);
  ctx.translate(-view.x, -view.y);
  ctx.lineJoin = "round";
  draw((n) => n / view.k);
  ctx.restore();
}

/** Distance (µm) of the points kept for the outlines of a whole slide, where it is below a pixel. */
const COARSE_UM = 30;

/** Path of the rings; points closer than `apart` µm to the last one are left out. */
function ringPath(rings: IhcRings, apart = 0): Path2D | null {
  if (!rings.sizes.length) return null;
  const p = new Uint16Array(bytes(rings.points));
  const s = rings.step_um;
  const path = new Path2D();
  let i = 0;
  for (const n of rings.sizes) {
    let x = 0;
    let y = 0;
    for (let k = 0; k < n; k++, i += 2) {
      const nx = p[i] * s;
      const ny = p[i + 1] * s;
      if (k && Math.abs(nx - x) + Math.abs(ny - y) < apart) continue;
      if (k) path.lineTo(nx, ny);
      else path.moveTo(nx, ny);
      x = nx;
      y = ny;
    }
    path.closePath();
  }
  return path;
}

/** Outline of the tissue, and the pen that is left out. */
export function tissueLayer(info: IhcTissue): Layer {
  const full = [ringPath(info.tissue), ringPath(info.ink)];
  const coarse = [ringPath(info.tissue, COARSE_UM), ringPath(info.ink, COARSE_UM)];
  return (ctx, view) =>
    inUm(ctx, view, (px) => {
      const [tissue, ink] = px(1) > COARSE_UM ? coarse : full;
      if (ink) {
        ctx.fillStyle = `${INK_COLOR}59`;
        ctx.fill(ink, "evenodd");
        ctx.strokeStyle = INK_COLOR;
        ctx.lineWidth = px(1);
        ctx.stroke(ink);
      }
      if (tissue) {
        ctx.strokeStyle = TISSUE_COLOR;
        ctx.lineWidth = px(1.5);
        ctx.stroke(tissue);
      }
    });
}

export function regionLayer(regions: IhcRegion[]): Layer {
  const shapes = regions.map((r) => {
    const path = new Path2D();
    r.points.forEach(([x, y], i) => (i ? path.lineTo(x, y) : path.moveTo(x, y)));
    path.closePath();
    return { kind: r.kind, path };
  });
  return (ctx, view) =>
    inUm(ctx, view, (px) => {
      for (const { kind, path } of shapes) {
        ctx.strokeStyle = REGION_COLORS[kind];
        ctx.lineWidth = px(2);
        ctx.setLineDash(kind === "exclude" ? [px(6), px(4)] : []);
        if (kind === "exclude") {
          ctx.fillStyle = `${REGION_COLORS.exclude}40`;
          ctx.fill(path);
        }
        ctx.stroke(path);
      }
    });
}

const RIM = [40, 16, 0, 200];
/** More cells than this are drawn from a picture of `CLOUD` px while zoomed out. */
const CLOUD_CELLS = 20_000;
const CLOUD = 2048;

/** Every cell as a dot, stronger classes on top. `except` = µm rectangle drawn in detail instead,
 * read at every frame. */
export function cellLayer(map: IhcCellMap, except: { readonly current: readonly number[] | null } = { current: null }): Layer {
  const at = [map.x, map.y].map((s) => Float32Array.from(new Uint16Array(bytes(s)), (v) => v * map.step_um));
  const bins = new Uint16Array(bytes(map.bins));
  const cloudK = CLOUD / (map.step_um * 65535 || 1);
  let cloud: { key: string; canvas: HTMLCanvasElement } | null = null;

  const dots = (ctx: CanvasRenderingContext2D, view: UmView, thresholds: number[], r: number, skip: readonly number[] | null) => {
    const cls = classOfBin(thresholds);
    for (let c = 0; c < 4; c++) {
      ctx.fillStyle = CLASS_COLORS[c];
      for (let i = 0; i < bins.length; i++) {
        if (cls[bins[i]] !== c) continue;
        const ux = at[0][i];
        const uy = at[1][i];
        const x = (ux - view.x) * view.k;
        const y = (uy - view.y) * view.k;
        if (x < -r || y < -r || x > view.w + r || y > view.h + r) continue;
        if (skip && ux >= skip[0] && ux < skip[0] + skip[2] && uy >= skip[1] && uy < skip[1] + skip[3]) continue;
        if (r < 2.5) ctx.fillRect(x - r, y - r, 2 * r, 2 * r);
        else {
          ctx.beginPath();
          ctx.arc(x, y, r, 0, 2 * Math.PI);
          ctx.fill();
        }
      }
    }
  };
  return (ctx, view, { thresholds }) => {
    if (!map.n) return;
    if (map.n < CLOUD_CELLS || view.k > cloudK * 1.5) {
      dots(ctx, view, thresholds, Math.min(6, Math.max(1.25, 3 * view.k)), except.current);
      return;
    }
    // Zoomed out on a whole slide: one picture of all cells, redrawn only when a threshold moves.
    const key = thresholds.join();
    if (cloud?.key !== key) {
      const canvas = cloud?.canvas ?? document.createElement("canvas");
      canvas.width = canvas.height = CLOUD; // also clears it
      const c = canvas.getContext("2d");
      if (c) dots(c, { k: cloudK, x: 0, y: 0, w: CLOUD, h: CLOUD }, thresholds, 0.75, null);
      cloud = { key, canvas };
    }
    const size = (CLOUD / cloudK) * view.k;
    ctx.drawImage(cloud.canvas, -view.x * view.k, -view.y * view.k, size, size);
  };
}

/** Cells found in a region: nucleus outlines, and cell outlines at half strength. */
export function outlineLayer(pv: IhcPreview): Layer {
  const decode = (o: IhcOutline) => {
    const at = new Uint32Array(bytes(o.gaps));
    for (let i = 1; i < at.length; i++) at[i] += at[i - 1];
    return { at, cells: new Uint32Array(bytes(o.cells)) };
  };
  const nuclei = decode(pv.nuclei);
  const outlines = decode(pv.outlines);
  const bins = Object.fromEntries(Object.entries(pv.bins).map(([k, v]) => [k, new Uint16Array(bytes(v))])) as Record<IhcCompartment, Uint16Array>;
  // Nucleus centres in px of the outline image.
  const [cx, cy] = (["x_um", "y_um"] as const).map((k, i) => new Float32Array(bytes(pv.cells[k])).map((v) => ((v - pv.region_um[i]) * pv.width) / pv.region_um[2]));
  let drawn: { key: string; canvas: HTMLCanvasElement } | null = null;
  return (ctx, view, p) => {
    const key = `${p.compartment}:${p.thresholds.join()}`;
    if (drawn?.key !== key) {
      const canvas = drawn?.canvas ?? document.createElement("canvas");
      canvas.width = pv.width;
      canvas.height = pv.height;
      const c = canvas.getContext("2d");
      if (!c) return;
      const image = c.createImageData(pv.width, pv.height);
      const cls = classOfBin(p.thresholds);
      const b = bins[p.compartment];
      const dot = (at: number, cell: number, alpha: number) => image.data.set([...CLASS_RGB[cls[b[cell]]], alpha], at * 4);
      // Yellow and orange vanish on brown: positive nuclei get a dark rim, on the outside only
      // (away from the centre), so that the staining stays visible.
      nuclei.at.forEach((at, i) => {
        const cell = nuclei.cells[i];
        if (!cls[b[cell]]) return;
        const x = at % pv.width;
        const y = (at - x) / pv.width;
        const dx = x + 0.5 - cx[cell];
        const dy = y + 0.5 - cy[cell];
        if (dx < 0 && x > 0) image.data.set(RIM, (at - 1) * 4);
        if (dx > 0 && x < pv.width - 1) image.data.set(RIM, (at + 1) * 4);
        if (dy < 0 && y > 0) image.data.set(RIM, (at - pv.width) * 4);
        if (dy > 0 && y < pv.height - 1) image.data.set(RIM, (at + pv.width) * 4);
      });
      outlines.at.forEach((at, i) => dot(at, outlines.cells[i], 128));
      nuclei.at.forEach((at, i) => dot(at, nuclei.cells[i], 255));
      c.putImageData(image, 0, 0);
      drawn = { key, canvas };
    }
    const [x, y, w, h] = pv.region_um;
    ctx.drawImage(drawn.canvas, (x - view.x) * view.k, (y - view.y) * view.k, w * view.k, h * view.k);
  };
}

// --- single cells ----------------------------------------------------------------------------------

export type IhcCell = Record<IhcCellKey, number>;

/** The cell at a point (µm) of a region, if there is one. */
export function cellAt(pv: IhcPreview, x: number, y: number): IhcCell | null {
  const cells = Object.fromEntries(Object.entries(pv.cells).map(([k, v]) => [k, new Float32Array(bytes(v))])) as Record<IhcCellKey, Float32Array>;
  let best = -1;
  let nearest = Infinity;
  for (let i = 0; i < cells.x_um.length; i++) {
    const d = Math.hypot(cells.x_um[i] - x, cells.y_um[i] - y);
    if (d < nearest) [best, nearest] = [i, d];
  }
  if (best < 0 || nearest > Math.sqrt(cells.cell_area_um2[best] / Math.PI) + 3) return null;
  return Object.fromEntries(Object.entries(cells).map(([k, v]) => [k, v[best]])) as IhcCell;
}

export const classOf = (od: number, thresholds: number[]) => classOfBin(thresholds)[Math.min(599, Math.max(0, Math.floor((od || 0) / IHC_BIN)))];

/** Thresholds with the i-th set to `od`; the others give way where they must. */
export function moveThreshold(thresholds: number[], i: number, od: number): number[] {
  const next = [...thresholds];
  next[i] = Math.min(3 - 0.01 * (next.length - 1 - i), Math.max(0.01 * (i + 1), od));
  for (let j = i + 1; j < next.length; j++) next[j] = Math.max(next[j], next[j - 1] + 0.01);
  for (let j = i - 1; j >= 0; j--) next[j] = Math.min(next[j], next[j + 1] - 0.01);
  return next.map((v) => Number(v.toFixed(3)));
}

/** Area of a polygon in mm². */
export function areaMm2(points: [number, number][]): number {
  let a = 0;
  points.forEach(([x, y], i) => {
    const [nx, ny] = points[(i + 1) % points.length];
    a += x * ny - nx * y;
  });
  return Math.abs(a) / 2e6;
}
