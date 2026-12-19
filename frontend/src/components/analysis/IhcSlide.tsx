import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Crosshair, Polygon, Prohibit, X } from "@phosphor-icons/react";
import { ColorAdjustPanel } from "../ColorAdjustPanel";
import { SlideStage, SlideZoomControls, loadDisplay } from "../SlideStage";
import { t } from "../../i18n";
import { slideInfo, type IhcCompartment, type IhcParams, type IhcPreview, type IhcRegion } from "../../lib/api";
import { adjustToDisplay, valueRange, type ColorAdjust } from "../../lib/colorAdjust";
import type { HistogramSource } from "../../lib/imageAdjust";
import { CLASS_COLORS, REGION_COLORS, areaMm2, cellAt, classOf, type IhcCell, type Layer } from "../../lib/ihc";
import type { SlideViewer, ViewState } from "../../lib/slide";
import type { SlideInfo } from "../../lib/types";
import { useApp } from "../../store";
import { fmt } from "./shared";

/** Largest area (µm²) and side (µm) that is analysed live; the server accepts no more. */
const LIVE_UM2 = 1.5e6;
const LIVE_UM = 1900;
const GRADES = ["0", "1+", "2+", "3+"];

/** Description of a slide; null while it loads, undefined when the file has no tile pyramid. */
export function useSlide(fileId: string | null): SlideInfo | null | undefined {
  const [state, setState] = useState<{ id: string; info: SlideInfo | undefined } | null>(null);
  useEffect(() => {
    if (!fileId) return;
    let cancelled = false;
    void slideInfo(fileId)
      .then((info) => !cancelled && setState({ id: fileId, info: info.is_rgb ? info : undefined }))
      .catch(() => !cancelled && setState({ id: fileId, info: undefined }));
    return () => {
      cancelled = true;
    };
  }, [fileId]);
  if (!fileId) return undefined;
  return state?.id === fileId ? state.info : null;
}

/** The µm rectangle to analyse for a view: a little more than is visible, kept while the view stays
 * inside it. Null when zoomed out too far. */
function liveRegion(view: ViewState, info: SlideInfo, um: number, current: number[] | null): number[] | null {
  const x0 = Math.max(0, view.rect.x) * um;
  const y0 = Math.max(0, view.rect.y) * um;
  const x1 = Math.min(info.width, view.rect.x + view.rect.w) * um;
  const y1 = Math.min(info.height, view.rect.y + view.rect.h) * um;
  const w = x1 - x0;
  const h = y1 - y0;
  if (w <= 0 || h <= 0 || w * h > LIVE_UM2 || Math.max(w, h) > LIVE_UM) return null;
  if (current) {
    const [cx, cy, cw, ch] = current;
    if (x0 >= cx - 1 && y0 >= cy - 1 && x1 <= cx + cw + 1 && y1 <= cy + ch + 1 && cw * ch < 6 * w * h) return current;
  }
  // The margin stays a little inside the server's limit, which rounding could otherwise cross.
  const margin = Math.min(0.15, Math.max(0, (Math.sqrt((0.97 * LIVE_UM2) / (w * h)) - 1) / 2), Math.max(0, ((0.97 * LIVE_UM) / Math.max(w, h) - 1) / 2));
  const x = Math.max(0, x0 - margin * w);
  const y = Math.max(0, y0 - margin * h);
  return [x, y, Math.min(info.width * um, x1 + margin * w) - x, Math.min(info.height * um, y1 + margin * h) - y].map((v) => Math.round(v * 10) / 10);
}

/** Floating colour adjustment over the image. */
export function ColorCard({
  info,
  source,
  adjust,
  onChange,
  onClose,
}: {
  info: Pick<SlideInfo, "dtype" | "autoscale">;
  source: HistogramSource | null;
  adjust: ColorAdjust;
  onChange: (next: ColorAdjust) => void;
  onClose: () => void;
}) {
  const lang = useApp((s) => s.lang);
  const L = (a: string, b: string) => (String(lang).startsWith("zh") ? a : b);
  return (
    <div data-no-pan className="absolute left-3 top-3 z-20 max-h-[calc(100%-1.5rem)] w-72 overflow-auto rounded-xl border border-[var(--line)] bg-[var(--bg-elev)] p-3 text-[var(--text)] shadow-xl">
      <p className="mb-2 flex items-center justify-between text-sm font-medium">
        {t(lang, "colorAdjust")}
        <button type="button" onClick={onClose} aria-label={L("关闭", "Close")} className="rounded-md p-1 text-[var(--text-dim)] hover:bg-[var(--bg)] hover:text-[var(--text)]">
          <X size={13} />
        </button>
      </p>
      <ColorAdjustPanel info={info} viewer={source} adjust={adjust} onChange={onChange} />
      <p className="mt-1.5 text-2xs leading-4 text-[var(--text-dim)]">
        {L("只改变显示。细胞检测和评分始终使用原始颜色；要改变分析结果，请调右侧的阈值。", "Display only. Cells are always detected and scored on the original colours; change the thresholds on the right to change the results.")}
      </p>
    </div>
  );
}

/** One cell's measurements, and its staining as a starting point for the thresholds. */
function CellCard({ cell, grading, onThreshold, onClose }: { cell: IhcCell; grading: Pick<IhcParams, "compartment" | "thresholds">; onThreshold: (i: number, od: number) => void; onClose: () => void }) {
  const lang = useApp((s) => s.lang);
  const L = (a: string, b: string) => (String(lang).startsWith("zh") ? a : b);
  const names: [IhcCompartment, string][] = [
    ["nucleus", L("细胞核", "Nucleus")],
    ["cytoplasm", L("细胞质", "Cytoplasm")],
    ["membrane", L("细胞膜", "Membrane")],
    ["cell", L("整个细胞", "Whole cell")],
  ];
  const od = cell[grading.compartment];
  const grade = classOf(od, grading.thresholds);
  return (
    <div data-no-pan className="absolute bottom-16 left-2 z-20 w-60 rounded-xl border border-[var(--line)] bg-[var(--bg-elev)] p-3 text-xs text-[var(--text)] shadow-xl">
      <p className="mb-1.5 flex items-center gap-1.5 text-sm font-medium">
        <span className="h-2.5 w-2.5 rounded-sm" style={{ background: CLASS_COLORS[grade] }} />
        {grade ? GRADES[grade] : L("0（阴性）", "0 (negative)")}
        <button type="button" onClick={onClose} aria-label={L("关闭", "Close")} className="ml-auto rounded-md p-1 text-[var(--text-dim)] hover:bg-[var(--bg)] hover:text-[var(--text)]">
          <X size={13} />
        </button>
      </p>
      <dl className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-3 gap-y-0.5">
        {names.map(([key, label]) => (
          <div key={key} className={`contents ${key === grading.compartment ? "font-semibold" : "text-[var(--text-dim)]"}`}>
            <dt>DAB · {label}</dt>
            <dd className="text-right font-mono tabular-nums">{Number.isFinite(cell[key]) ? fmt(cell[key], 3) : "–"}</dd>
          </div>
        ))}
        <dt className="text-[var(--text-dim)]">{L("苏木精 OD", "Hematoxylin OD")}</dt>
        <dd className="text-right font-mono tabular-nums">{fmt(cell.hematoxylin, 3)}</dd>
        <dt className="text-[var(--text-dim)]">{L("细胞核面积", "Nucleus area")}</dt>
        <dd className="text-right font-mono tabular-nums">{fmt(cell.nucleus_area_um2, 0)} µm²</dd>
      </dl>
      {Number.isFinite(od) && od >= 0.01 && (
        <p className="mt-2 flex flex-wrap items-center gap-1 text-[var(--text-dim)]">
          {L("以它为最弱的", "Make it the weakest")}
          {[0, 1, 2].map((i) => (
            <button
              key={i}
              type="button"
              // Bins are 0.005 OD wide: round down, so that the cell itself is in.
              onClick={() => onThreshold(i, Math.floor(od * 200) / 200)}
              className="rounded-md border border-[var(--line-strong)] px-1.5 py-0.5 font-mono text-[var(--text)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
            >
              {GRADES[i + 1]}
            </button>
          ))}
        </p>
      )}
    </div>
  );
}

/**
 * The slide itself, at every magnification, with what the analysis found on top. Zoomed in to the
 * cells, the visible part is analysed live with the parameters being edited (`onLive` asks for it).
 */
export function IhcSlide({
  info,
  um,
  layers,
  grading,
  live,
  onLive,
  regions,
  onRegions,
  onThreshold,
  adjust,
  onAdjust,
  colorOpen,
  onColorClose,
  focus,
  show,
  toolbar,
  status,
}: {
  info: SlideInfo;
  /** µm per pixel of the analysis; 0 = not calibrated. */
  um: number;
  layers: Layer[];
  grading: Pick<IhcParams, "compartment" | "thresholds">;
  live: { preview: IhcPreview | null; busy: boolean; error: string | null };
  onLive: (region: number[] | null) => void;
  regions: IhcRegion[];
  onRegions: (next: IhcRegion[]) => void;
  onThreshold: (i: number, od: number) => void;
  adjust: ColorAdjust;
  onAdjust: (next: ColorAdjust) => void;
  colorOpen: boolean;
  onColorClose: () => void;
  /** µm rectangle to show first when zooming in to the cells. */
  focus: readonly number[] | null;
  /** µm rectangle to go to; `n` counts the requests. */
  show: { rect: number[]; n: number } | null;
  toolbar: ReactNode;
  status: ReactNode;
}) {
  const lang = useApp((s) => s.lang);
  const displayColors = useApp((s) => s.displayColors);
  const L = (a: string, b: string) => (String(lang).startsWith("zh") ? a : b);
  const [viewer, setViewer] = useState<SlideViewer | null>(null);
  const [view, setView] = useState<ViewState | null>(null);
  const [draw, setDraw] = useState<IhcRegion["kind"] | null>(null);
  const [cell, setCell] = useState<IhcCell | null>(null);
  const lasso = useRef<[number, number][]>([]);
  const scale = um || 1;

  const display = useMemo(() => {
    const base = loadDisplay(info, displayColors).map((d) => ({ ...d, visible: true }));
    return adjustToDisplay(base, adjust, valueRange(info));
  }, [adjust, displayColors, info]);

  // The layers are drawn with every frame of the viewer, so they never lag behind the slide.
  const key = `${grading.compartment}:${grading.thresholds.join()}`;
  useEffect(() => {
    if (!viewer) return;
    viewer.paint = (ctx, v) => {
      const at = { k: v.scale / scale, x: v.rect.x * scale, y: v.rect.y * scale, w: v.width, h: v.height };
      for (const layer of layers) layer(ctx, at, grading);
      const screen = (x: number, y: number): [number, number] => [(x - v.rect.x) * v.scale, (y - v.rect.y) * v.scale];
      if (cell) {
        ctx.strokeStyle = "#111827";
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(...screen(cell.x_um / scale, cell.y_um / scale), Math.max(9, (Math.sqrt(cell.cell_area_um2 / Math.PI) + 3) * at.k), 0, 2 * Math.PI);
        ctx.stroke();
      }
      if (draw && lasso.current.length > 1) {
        ctx.strokeStyle = REGION_COLORS[draw];
        ctx.lineWidth = 2;
        ctx.beginPath();
        lasso.current.forEach(([x, y], i) => (i ? ctx.lineTo(...screen(x, y)) : ctx.moveTo(...screen(x, y))));
        ctx.stroke();
      }
    };
    viewer.render();
    return () => {
      viewer.paint = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [viewer, layers, key, cell, draw, scale]);

  // Ask for the visible part once the view has come to rest.
  const asked = useRef<number[] | null>(null);
  useEffect(() => {
    if (!view || !um) return;
    const handle = window.setTimeout(() => {
      const next = liveRegion(view, info, um, asked.current);
      if (next === asked.current) return;
      asked.current = next;
      onLive(next);
    }, 150);
    return () => window.clearTimeout(handle);
  }, [view, info, um, onLive]);
  const shown = useRef(show?.n);
  useEffect(() => {
    if (!viewer || !show || show.n === shown.current) return;
    shown.current = show.n;
    const [x, y, w, h] = show.rect.map((v) => v / scale);
    viewer.showRect({ x, y, w, h });
  }, [viewer, show, scale]);

  // The same cell again after a change of parameters; gone if it is no longer found.
  useEffect(() => {
    const pv = live.preview;
    if (!pv) return;
    setCell((c) => {
      if (!c) return c;
      const [x, y, w, h] = pv.region_um;
      const within = c.x_um >= x && c.x_um < x + w && c.y_um >= y && c.y_um < y + h;
      return within ? cellAt(pv, c.x_um, c.y_um) : c;
    });
  }, [live.preview]);
  const zoomedIn = Boolean(view && um && liveRegion(view, info, um, null));

  const onTap = useCallback(
    (x: number, y: number) => setCell(live.preview && zoomedIn ? cellAt(live.preview, x * scale, y * scale) : null),
    [live.preview, scale, zoomedIn],
  );

  function onLasso(points: [number, number][], done: boolean) {
    lasso.current = done ? [] : points;
    if (done && draw) {
      const step = Math.ceil(points.length / 500);
      const shape = points.filter((_, i) => i % step === 0).map(([x, y]): [number, number] => [x * scale, y * scale]);
      // A click or a tiny squiggle is not a region.
      if (shape.length >= 3 && areaMm2(shape) * 1e6 > 100) {
        onRegions([...regions, { id: `${Date.now().toString(36)}${regions.length}`, kind: draw, points: shape }]);
        setDraw(null);
      }
    }
    viewer?.render();
  }

  useEffect(() => {
    if (!draw) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setDraw(null);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [draw]);

  function toCells() {
    if (!viewer || !view) return;
    // Already looking at a part of the slide: keep its middle. Otherwise the middle of the tissue.
    const part = view.rect.w < info.width * 0.6 && view.rect.h < info.height * 0.6;
    const size = 400 / scale;
    const [x, y] = part || !focus ? [view.cx, view.cy] : [(focus[0] + focus[2] / 2) / scale, (focus[1] + focus[3] / 2) / scale];
    viewer.showRect({ x: x - size / 2, y: y - size / 2, w: size, h: size });
  }

  const tool = (active: boolean) => `inline-flex items-center gap-1 rounded-md px-2 py-0.5 text-xs ${active ? "bg-sky-400 text-slate-950" : "hover:bg-white/10"}`;
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex min-h-11 flex-wrap items-center gap-1.5 border-b border-white/[0.07] bg-[#0b0e14]/90 px-3 py-1 text-xs text-white/65 backdrop-blur-md">
        <SlideZoomControls viewer={viewer} view={view} />
        <button type="button" onClick={toCells} disabled={!um} className={tool(false)} title={L("放大到能看清细胞，并实时检测当前视野", "Zoom in to the cells and analyse what is visible")}>
          <Crosshair size={13} />
          {L("放大到细胞", "To the cells")}
        </button>
        <span className="mx-1 h-4 w-px bg-white/10" aria-hidden />
        {toolbar}
        <span className="mx-1 h-4 w-px bg-white/10" aria-hidden />
        <button type="button" onClick={() => setDraw((d) => (d === "include" ? null : "include"))} disabled={!um} className={tool(draw === "include")} aria-pressed={draw === "include"} title={L("圈出要分析的区域（如肿瘤区），只统计圈内的细胞", "Outline what to analyse (e.g. the tumour); only cells inside count")}>
          <Polygon size={13} />
          {L("圈选分析", "Analyse area")}
        </button>
        <button type="button" onClick={() => setDraw((d) => (d === "exclude" ? null : "exclude"))} disabled={!um} className={tool(draw === "exclude")} aria-pressed={draw === "exclude"} title={L("圈出要排除的区域（如坏死、折叠、染色假象）", "Outline what to leave out (necrosis, folds, artefacts)")}>
          <Prohibit size={13} />
          {L("圈选排除", "Leave out")}
        </button>
      </div>
      <SlideStage info={info} display={display} saturation={adjust.saturation} tool={draw ? "lasso" : "pan"} onLasso={onLasso} onTap={onTap} onViewer={setViewer} onView={setView}>
        {colorOpen && <ColorCard info={info} source={viewer} adjust={adjust} onChange={onAdjust} onClose={onColorClose} />}
        {cell && !colorOpen && <CellCard cell={cell} grading={grading} onThreshold={onThreshold} onClose={() => setCell(null)} />}
        <div className="pointer-events-none absolute bottom-2 left-2 z-10 flex max-w-[70%] flex-wrap items-center gap-1.5 text-2xs text-white/85 [&>p]:flex [&>p]:items-center [&>p]:gap-1.5 [&>p]:rounded-md [&>p]:bg-black/65 [&>p]:px-2 [&>p]:py-1">
          {status}
          <p>
            {live.busy && zoomedIn && <span className="spinner h-2.5 w-2.5 border-white/25 border-t-[var(--accent)]" />}
            {draw
              ? L("按住鼠标画一圈，松开完成；Esc 取消", "Hold the button and draw around the area; Esc cancels")
              : !um
                ? L("图像没有标定：请在高级参数里填写 µm/px", "Not calibrated: set µm/px in the advanced parameters")
                : !zoomedIn
                  ? L("放大到细胞级别后，会按当前参数实时检测视野", "Zoom in to the cells to see them detected live")
                  : live.error
                    ? live.error
                    : live.busy
                      ? L("正在检测当前视野…", "Detecting cells in view…")
                      : L("当前视野为实时检测结果 · 点击细胞查看 OD", "Detected live · click a cell for its OD")}
          </p>
        </div>
      </SlideStage>
    </div>
  );
}
