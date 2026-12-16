import { IHC_BIN, IHC_SCORING_KEYS, type IhcCellMap, type IhcCompartment, type IhcOutline, type IhcParams, type IhcPreview, type IhcScore, type IhcTissue } from "./api";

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

function paint(canvas: HTMLCanvasElement, draw: (px: Uint8ClampedArray) => void): void {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const image = ctx.createImageData(canvas.width, canvas.height);
  draw(image.data);
  ctx.putImageData(image, 0, 0);
}

function dot(px: Uint8ClampedArray, at: number, cls: number, alpha: number): void {
  const rgb = CLASS_RGB[cls];
  px[at * 4] = rgb[0];
  px[at * 4 + 1] = rgb[1];
  px[at * 4 + 2] = rgb[2];
  px[at * 4 + 3] = alpha;
}

export interface CellLayer {
  width: number;
  height: number;
  draw: (canvas: HTMLCanvasElement, p: Pick<IhcParams, "compartment" | "thresholds">) => void;
}

/** Overview: every cell a dot, stronger classes on top. */
export function mapLayer(map: IhcCellMap): CellLayer {
  const at = new Uint32Array(bytes(map.at));
  const bins = new Uint16Array(bytes(map.bins));
  const { width: w, height: h, radius: r } = map;
  const disk: [number, number][] = [];
  for (let dy = -r; dy <= r; dy++) for (let dx = -r; dx <= r; dx++) if (dx * dx + dy * dy <= r * r) disk.push([dx, dy]);
  return {
    width: w,
    height: h,
    draw: (canvas, p) => {
      const cls = classOfBin(p.thresholds);
      paint(canvas, (px) => {
        for (let i = 0; i < at.length; i++) {
          const x = at[i] % w;
          const y = (at[i] - x) / w;
          for (const [dx, dy] of disk) {
            if (x + dx >= 0 && x + dx < w && y + dy >= 0 && y + dy < h) dot(px, (y + dy) * w + x + dx, cls[bins[i]], 255);
          }
        }
      });
    },
  };
}

/** Not one of the class colours. */
export const TISSUE_COLOR = "#16a34a";
export const INK_COLOR = "#e879f9";

/** Outline of the tissue on the overview, and stripes over the pen that is left out. */
export function tissueLayer(tissue: IhcTissue): CellLayer {
  const decode = (gaps: string) => {
    const at = new Uint32Array(bytes(gaps));
    for (let i = 1; i < at.length; i++) at[i] += at[i - 1];
    return at;
  };
  const rgba = (color: string) => [...[1, 3, 5].map((i) => parseInt(color.slice(i, i + 2), 16)), 255];
  const w = tissue.width;
  const outline = decode(tissue.gaps);
  const stripes = decode(tissue.ink).filter((i) => ((i % w) + Math.floor(i / w)) % 12 < 6);
  return {
    width: tissue.width,
    height: tissue.height,
    draw: (canvas) =>
      paint(canvas, (px) => {
        const ink = rgba(INK_COLOR);
        const line = rgba(TISSUE_COLOR);
        stripes.forEach((i) => px.set(ink, i * 4));
        outline.forEach((i) => px.set(line, i * 4));
      }),
  };
}

/** Region preview: nucleus outlines, and cell outlines at half strength. */
export function outlineLayer(pv: IhcPreview): CellLayer {
  const decode = (o: IhcOutline) => {
    const at = new Uint32Array(bytes(o.gaps));
    for (let i = 1; i < at.length; i++) at[i] += at[i - 1];
    return { at, cells: new Uint32Array(bytes(o.cells)) };
  };
  const nuclei = decode(pv.nuclei);
  const outlines = decode(pv.outlines);
  const bins = Object.fromEntries(Object.entries(pv.bins).map(([k, v]) => [k, new Uint16Array(bytes(v))])) as Record<IhcCompartment, Uint16Array>;
  return {
    width: pv.width,
    height: pv.height,
    draw: (canvas, p) => {
      const cls = classOfBin(p.thresholds);
      const b = bins[p.compartment];
      paint(canvas, (px) => {
        for (let i = 0; i < outlines.at.length; i++) dot(px, outlines.at[i], cls[b[outlines.cells[i]]], 128);
        for (let i = 0; i < nuclei.at.length; i++) dot(px, nuclei.at[i], cls[b[nuclei.cells[i]]], 255);
      });
    },
  };
}
