import { useEffect, useState } from "react";
import { HIST_BINS, addToHistogram, adjustToDisplay, emptyHistogram, isNeutral, saturationMatrix, type ChannelHistogram, type ColorAdjust } from "./colorAdjust";
import type { ChannelDisplay, Rect } from "./slide";

/** The slide viewer's colour adjustment for ordinary images (an overview, a region preview).
 * Display only: analyses always measure the original pixels. */

/** What the Color Adjust panel needs from the thing it adjusts (SlideViewer or ImageHistogram). */
export interface HistogramSource {
  subscribe(listener: (state: { level: number; rect: Rect }) => void): () => void;
  visibleHistogram(options: { full: number }): Promise<ChannelHistogram | null>;
}

/** 8-bit images: levels span 0..255. */
export const IMAGE_INFO = { dtype: "uint8", autoscale: [] };

const RGB: ChannelDisplay[] = [0, 1, 2].map((i) => ({ visible: true, color: [0, 1, 2].map((c) => (c === i ? 255 : 0)), min: 0, max: 255, gamma: 1 }));

/** For exports rendered by the server: [min, max, gamma] of R, G, B; null when nothing is adjusted. */
export function colorMap(adjust: ColorAdjust): { levels: [number, number, number][]; saturation: number } | null {
  if (isNeutral(adjust)) return null;
  return { levels: adjustToDisplay(RGB, adjust, 255).map((d) => [d.min, d.max, d.gamma]), saturation: adjust.saturation };
}

export interface Pixels {
  src: string;
  image: ImageData;
}

/** Decoded pixels of an image. Keeps the previous image until the next one is ready. */
export function usePixels(src: string | null): Pixels | null {
  const [pixels, setPixels] = useState<Pixels | null>(null);
  useEffect(() => {
    if (!src) {
      setPixels(null);
      return;
    }
    let cancelled = false;
    const img = new Image();
    img.onload = () => {
      if (cancelled) return;
      const canvas = document.createElement("canvas");
      canvas.width = img.naturalWidth;
      canvas.height = img.naturalHeight;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      if (!ctx) return;
      ctx.drawImage(img, 0, 0);
      setPixels({ src, image: ctx.getImageData(0, 0, canvas.width, canvas.height) });
    };
    img.src = src;
    return () => {
      cancelled = true;
      img.onload = null;
    };
  }, [src]);
  return pixels;
}

/** Draw the adjusted image; the same arithmetic as the slide viewer and the exports. */
export function drawAdjusted(canvas: HTMLCanvasElement, source: ImageData, adjust: ColorAdjust): void {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const tables = adjustToDisplay(RGB, adjust, 255).map((d) => {
    const span = Math.max(d.max - d.min, 1e-6);
    return Float32Array.from({ length: 256 }, (_, v) => 255 * Math.pow(Math.min(1, Math.max(0, (v - d.min) / span)), 1 / d.gamma));
  });
  const [tr, tg, tb] = tables;
  const m = Math.abs(adjust.saturation - 1) > 1e-3 ? saturationMatrix(adjust.saturation) : null;
  const out = ctx.createImageData(source.width, source.height);
  const a = source.data;
  const b = out.data; // clamped and rounded on assignment
  for (let i = 0; i < a.length; i += 4) {
    const r = tr[a[i]];
    const g = tg[a[i + 1]];
    const bl = tb[a[i + 2]];
    b[i] = m ? m[0] * r + m[1] * g + m[2] * bl : r;
    b[i + 1] = m ? m[3] * r + m[4] * g + m[5] * bl : g;
    b[i + 2] = m ? m[6] * r + m[7] * g + m[8] * bl : bl;
    b[i + 3] = 255;
  }
  ctx.putImageData(out, 0, 0);
}

/** Histogram of the part of an image that is on screen inside a ZoomStage. */
export class ImageHistogram implements HistogramSource {
  private listeners = new Set<(state: { level: number; rect: Rect }) => void>();

  constructor(
    private image: ImageData,
    private root: () => Element | null,
  ) {}

  subscribe(listener: (state: { level: number; rect: Rect }) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  /** Call when the image was moved or zoomed. */
  notify(): void {
    if (!this.listeners.size) return;
    const state = { level: 0, rect: this.visible() };
    this.listeners.forEach((fn) => fn(state));
  }

  private visible(): Rect {
    const { width, height } = this.image;
    const img = this.root()?.querySelector(".stage-canvas-well img");
    const stage = img?.closest(".stage-canvas-well");
    if (img && stage) {
      const i = img.getBoundingClientRect();
      const s = stage.getBoundingClientRect();
      const x0 = Math.max(i.left, s.left);
      const y0 = Math.max(i.top, s.top);
      const x1 = Math.min(i.right, s.right);
      const y1 = Math.min(i.bottom, s.bottom);
      if (i.width && i.height && x1 > x0 && y1 > y0) {
        const x = Math.floor(((x0 - i.left) / i.width) * width);
        const y = Math.floor(((y0 - i.top) / i.height) * height);
        return { x, y, w: Math.max(1, Math.round(((x1 - x0) / i.width) * width)), h: Math.max(1, Math.round(((y1 - y0) / i.height) * height)) };
      }
    }
    return { x: 0, y: 0, w: width, h: height };
  }

  async visibleHistogram({ full }: { full: number }): Promise<ChannelHistogram | null> {
    const { width, height, data } = this.image;
    const r = this.visible();
    const hist = emptyHistogram(3, full, HIST_BINS);
    const step = Math.max(1, Math.ceil(Math.sqrt((r.w * r.h) / 1_000_000)));
    for (let y = r.y; y < Math.min(height, r.y + r.h); y += step) {
      const row = data.subarray((y * width + r.x) * 4, (y * width + Math.min(width, r.x + r.w)) * 4);
      for (let c = 0; c < 3; c++) addToHistogram(hist, c, row.subarray(c), step * 4);
    }
    return hist.total.some((n) => n > 0) ? hist : null;
  }
}
