import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Export as ExportIcon, GridFour, SpinnerGap, Stop, WarningCircle, X } from "@phosphor-icons/react";
import { ColorAdjustPanel } from "../components/ColorAdjustPanel";
import { Glass } from "../components/Glass";
import { Shell } from "../components/Shell";
import { ZoomStage } from "../components/ZoomStage";
import { TileDialog } from "../components/analysis/TileDialog";
import { Advanced, GROUP_COLORS, ParamCheck, ParamNumber, ParamSelect, PreviewBar, SetupBanner, StatCell, ToolPage, fmt, sameParams } from "../components/analysis/shared";
import { t } from "../i18n";
import {
  IHC_BIN,
  IHC_DEFAULTS,
  IHC_SCORING_KEYS,
  IHC_TISSUE_KEYS,
  analysisImageUrl,
  exportAnalysis,
  getAnalysis,
  getAnalysisResult,
  ihcCellMap,
  ihcSummary,
  ihcTissue,
  patchAnalysisResult,
  previewAnalysis,
  runAnalysis,
  savedIhcParams,
  stopAnalysis,
  updateAnalysis,
  type AnalysisFile,
  type AnalysisInfo,
  type IhcParams,
  type IhcPreview,
  type IhcResultView,
  type IhcScore,
  type IhcSummary,
  type IhcTissue,
  type IhcTissueParams,
} from "../lib/api";
import { isNeutral, loadAdjust, saveAdjust, type ColorAdjust } from "../lib/colorAdjust";
import { detailMessage } from "../lib/format";
import { IMAGE_INFO, ImageHistogram, drawAdjusted, usePixels, type Pixels } from "../lib/imageAdjust";
import { CLASS_COLORS, INK_COLOR, TISSUE_COLOR, detectionKey, mapLayer, outlineLayer, scoreIhc, tissueLayer, type CellLayer } from "../lib/ihc";
import { useApp } from "../store";

const CLASS_LABELS = ["0", "1+", "2+", "3+"];
const REGION_SIZES = [250, 500, 1000];
const LOW_CELLS = 500;

const pct = (v: number | null | undefined, digits = 1) => (v === null || v === undefined || !Number.isFinite(v) ? "–" : `${v.toFixed(digits)}%`);

function pickScoring(p: IhcParams): Partial<IhcParams> {
  const out: Record<string, unknown> = {};
  for (const k of IHC_SCORING_KEYS) out[k] = p[k];
  return out as Partial<IhcParams>;
}

/** /analysis/ihc: IHC analyses and "new". */
export function IhcTool() {
  return <ToolPage type="ihc" />;
}

// --- DAB histogram -----------------------------------------------------------------------------

function DabHistogram({ hist, thresholds, onThresholds }: { hist: number[]; thresholds: number[]; onThresholds: (next: number[]) => void }) {
  const maxOd = 1.2;
  const W = 300;
  const H = 80;
  const bins = hist.slice(0, Math.round(maxOd / IHC_BIN));
  const peak = Math.max(1, ...bins.map((v) => Math.sqrt(v)));
  const x = (od: number) => (od / maxOd) * W;
  const dragged = useRef<number | null>(null);
  const odAt = (e: React.PointerEvent<SVGSVGElement>) => {
    const r = e.currentTarget.getBoundingClientRect();
    return Math.max(0, ((e.clientX - r.left) / r.width) * maxOd);
  };
  function move(i: number, od: number) {
    const lo = i > 0 ? thresholds[i - 1] + 0.01 : 0.01;
    const hi = i < thresholds.length - 1 ? thresholds[i + 1] - 0.01 : 3;
    const next = [...thresholds];
    next[i] = Number(Math.min(hi, Math.max(lo, od)).toFixed(3));
    if (next[i] !== thresholds[i]) onThresholds(next);
  }
  const release = () => {
    dragged.current = null;
  };
  return (
    <svg
      viewBox={`0 0 ${W} ${H + 12}`}
      className="w-full cursor-ew-resize touch-none select-none"
      onPointerDown={(e) => {
        const od = odAt(e);
        let i = 0;
        thresholds.forEach((v, j) => {
          if (Math.abs(v - od) < Math.abs(thresholds[i] - od)) i = j;
        });
        e.currentTarget.setPointerCapture(e.pointerId);
        dragged.current = i;
        move(i, od);
      }}
      onPointerMove={(e) => dragged.current !== null && move(dragged.current, odAt(e))}
      onPointerUp={release}
      onPointerCancel={release}
    >
      {bins.map((v, i) => {
        const h = (Math.sqrt(v) / peak) * H;
        const od = i * IHC_BIN;
        const cls = thresholds.filter((th) => od >= th).length;
        return <rect key={i} x={x(od)} y={H - h} width={Math.max(0.6, x(IHC_BIN))} height={h} fill={CLASS_COLORS[Math.min(cls, 3)]} opacity={0.85} />;
      })}
      {thresholds.map((th, i) => (
        <line key={i} x1={x(th)} x2={x(th)} y1={0} y2={H} stroke="currentColor" strokeDasharray="3 2" strokeWidth={1} />
      ))}
      {[0, 0.3, 0.6, 0.9, 1.2].map((v) => (
        <text key={v} x={x(v)} y={H + 10} fontSize={8} textAnchor={v === 0 ? "start" : v === maxOd ? "end" : "middle"} fill="var(--text-dim)">
          {v}
        </text>
      ))}
    </svg>
  );
}

// --- cells over the image --------------------------------------------------------------------------

/** Cells coloured by class, on the pixel grid of the image below. Redrawn when a threshold moves. */
function CellCanvas({ layer, scoring }: { layer: CellLayer; scoring: Pick<IhcParams, "compartment" | "thresholds"> }) {
  const ref = useRef<HTMLCanvasElement>(null);
  const { compartment, thresholds } = scoring;
  const key = thresholds.join();
  useLayoutEffect(() => {
    if (ref.current) layer.draw(ref.current, { compartment, thresholds });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [layer, compartment, key]);
  return <canvas ref={ref} width={layer.width} height={layer.height} className="absolute inset-0 h-full w-full" />;
}

/** The image with the colour adjustment, over the original. */
function AdjustedImage({ pixels, adjust }: { pixels: Pixels; adjust: ColorAdjust }) {
  const ref = useRef<HTMLCanvasElement>(null);
  useLayoutEffect(() => {
    if (ref.current) drawAdjusted(ref.current, pixels.image, adjust);
  }, [pixels, adjust]);
  return <canvas ref={ref} width={pixels.image.width} height={pixels.image.height} className="absolute inset-0 h-full w-full" />;
}

// --- preview -------------------------------------------------------------------------------------

/** Live preview of one region (µm) with the draft parameters. Runs when the detection parameters
 * differ from the saved ones, the image has no result yet, or the preview tab is open. */
function useIhcPreview({
  analysisId,
  fileId,
  draft,
  saved,
  hasResult,
  region,
  force,
  enabled,
}: {
  analysisId: string;
  fileId: string | null;
  draft: IhcParams | null;
  saved: IhcParams | null;
  hasResult: boolean;
  region: number[] | null;
  force: boolean;
  enabled: boolean;
}) {
  const lang = useApp((s) => s.lang);
  const [preview, setPreview] = useState<{ key: string; result: IhcPreview } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const dirty = Boolean(draft) && !sameParams(draft, saved, IHC_SCORING_KEYS);
  const wanted = enabled && Boolean(fileId) && Boolean(draft) && (dirty || !hasResult || force);
  // Grading thresholds are applied in the browser: only detection parameters need a new preview.
  const key = `${fileId}:${draft ? detectionKey(draft) : ""}:${JSON.stringify(region)}`;

  useEffect(() => {
    setError(null);
    if (!wanted || !fileId || !draft) {
      setBusy(false);
      return;
    }
    const ctrl = new AbortController();
    setBusy(true);
    const handle = window.setTimeout(() => {
      const body: Record<string, unknown> = { ...draft };
      if (region) body.region = region;
      void previewAnalysis<IhcPreview>(analysisId, fileId, body, ctrl.signal)
        .then((result) => {
          if (ctrl.signal.aborted) return;
          if (result.error) setError(result.error);
          else setPreview({ key, result });
        })
        .catch((err) => !ctrl.signal.aborted && setError(detailMessage(err, lang)))
        .finally(() => !ctrl.signal.aborted && setBusy(false));
    }, 250);
    return () => {
      window.clearTimeout(handle);
      ctrl.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [analysisId, key, wanted]);

  const current = wanted && preview && preview.key === key ? preview.result : null;
  const stale = !current && preview && preview.key.startsWith(`${fileId}:`) ? preview.result : null;
  return { preview: current ?? stale, fresh: Boolean(current), busy, error, dirty, active: wanted };
}

// --- score card ----------------------------------------------------------------------------------

function ScoreCard({ s, zh, regionOnly }: { s: IhcScore; zh: boolean; regionOnly: boolean }) {
  const L = (a: string, b: string) => (zh ? a : b);
  const counts = [s.n_negative, s.n_1plus, s.n_2plus, s.n_3plus];
  const category: Record<IhcScore["er_pr_category"], string> = {
    negative: L("阴性 (<1%)", "Negative (<1%)"),
    "low positive": L("低表达阳性 (1–10%)", "Low positive (1–10%)"),
    positive: L("阳性 (>10%)", "Positive (>10%)"),
    "n/a": "–",
  };
  const rows: [string, string, string?][] = [
    [L("阳性细胞比例", "Positive cells"), pct(s.positive_pct), L("(1+ + 2+ + 3+) / 全部细胞", "(1+ + 2+ + 3+) / all cells")],
    ["H-score", `${fmt(s.h_score, 0)} / 300`, "1×%1+ + 2×%2+ + 3×%3+ (McCarty 1986)"],
    ["Allred", `${fmt(s.allred_score, 0)} (PS ${fmt(s.allred_proportion, 0)} + IS ${fmt(s.allred_intensity, 0)})`, "Allred 1998, 0–8"],
    ["IRS", `${fmt(s.irs, 0)} (PS ${fmt(s.irs_proportion, 0)})`, "Remmele & Stegner 1987, 0–12"],
    [L("平均强度评分", "Mean intensity"), fmt(s.mean_intensity_score, 2)],
    [L("ER/PR 判读", "ER/PR category"), category[s.er_pr_category] ?? "–", "ASCO/CAP 2020"],
    [L("细胞密度", "Cell density"), s.cells_per_mm2 == null ? "–" : `${fmt(s.cells_per_mm2, 0)} /mm²`],
    [L("阳性细胞密度", "Positive density"), s.positive_per_mm2 == null ? "–" : `${fmt(s.positive_per_mm2, 0)} /mm²`],
    [L("组织面积", "Tissue area"), `${fmt(s.tissue_area_mm2, 3)} mm²`],
  ];
  if (s.pixel_positive_pct != null) rows.push([L("DAB 阳性面积", "DAB+ area"), pct(s.pixel_positive_pct), L("像素水平", "pixel level")]);
  if (s.pixel_h_score != null) rows.push([L("像素 H-score", "Pixel H-score"), fmt(s.pixel_h_score, 0)]);
  const total = Math.max(1, s.n_cells);
  return (
    <div className="grid gap-2">
      <div className="flex items-baseline justify-between text-sm">
        <span className="font-semibold">
          {s.n_cells.toLocaleString()} {L("个细胞", "cells")}
        </span>
        {regionOnly && <span className="text-2xs text-[var(--accent)]">{L("仅预览区域", "preview region only")}</span>}
      </div>
      <div className="flex h-2.5 overflow-hidden rounded-full bg-[var(--line)]">
        {counts.map((n, i) => (
          <div key={i} style={{ width: `${(100 * n) / total}%`, background: CLASS_COLORS[i] }} title={`${CLASS_LABELS[i]}: ${n}`} />
        ))}
      </div>
      <div className="grid grid-cols-4 gap-1 font-mono text-2xs">
        {counts.map((n, i) => (
          <span key={i} className="flex items-center gap-1">
            <span className="h-2 w-2 rounded-sm" style={{ background: CLASS_COLORS[i] }} />
            {CLASS_LABELS[i]} {pct((100 * n) / total, 1)}
          </span>
        ))}
      </div>
      {s.n_cells < LOW_CELLS && (
        <p className="flex items-start gap-1.5 rounded-lg bg-[color-mix(in_srgb,var(--warning,#f59e0b)_14%,transparent)] px-2 py-1.5 text-2xs leading-4">
          <WarningCircle size={13} className="mt-0.5 shrink-0" />
          {L(`细胞数 < ${LOW_CELLS}（Ki-67 IKWG 建议至少计数 500 个肿瘤细胞）`, `Fewer than ${LOW_CELLS} cells (Ki-67 IKWG recommends ≥ 500 tumour cells)`)}
        </p>
      )}
      <dl className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-3 gap-y-1 text-xs">
        {rows.map(([k, v, hint]) => (
          <div key={k} className="contents" title={hint}>
            <dt className="text-[var(--text-dim)]">{k}</dt>
            <dd className="text-right font-mono tabular-nums">{v}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

// --- detail page ---------------------------------------------------------------------------------

export function IhcDetail() {
  const { analysisId = "" } = useParams();
  const lang = useApp((s) => s.lang);
  const refreshJobs = useApp((s) => s.refreshJobs);
  const zh = String(lang).startsWith("zh");
  const L = (a: string, b: string) => (zh ? a : b);
  const nav = useNavigate();
  const [info, setInfo] = useState<AnalysisInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [stored, setStored] = useState<IhcResultView | null>(null);
  const [cellLayer, setCellLayer] = useState<{ fileId: string; layer: CellLayer } | null>(null);
  const [stopping, setStopping] = useState(false);
  const [summary, setSummary] = useState<IhcSummary | null>(null);
  const [draft, setDraft] = useState<IhcParams | null>(null);
  const [exporting, setExporting] = useState(false);
  const [tab, setTab] = useState<"overview" | "preview">("overview");
  const [showOverlay, setShowOverlay] = useState(true);
  const [showTissue, setShowTissue] = useState(true);
  const [tissue, setTissue] = useState<{ fileId: string; info: IhcTissue } | null>(null);
  const [findingTissue, setFindingTissue] = useState(false);
  const [colorOpen, setColorOpen] = useState(false);
  const [colorEdit, setColorEdit] = useState<{ id: string; value: ColorAdjust } | null>(null);
  const stageRef = useRef<HTMLElement>(null);
  const [region, setRegion] = useState<number[] | null>(null);
  const [regionSize, setRegionSize] = useState(500);
  const [tilesOpen, setTilesOpen] = useState(false);
  const [tilesAll, setTilesAll] = useState(false);

  const busy = info?.status === "running" || info?.status === "queued";
  const files = useMemo(() => info?.files ?? [], [info]);
  const selected = files.find((f) => f.file_id === selectedId) ?? null;
  const saved = useMemo(() => (info ? savedIhcParams(info.params) : null), [info]);
  const neverRun = files.length > 0 && !busy && files.every((f) => !f.analyzed);

  const load = useCallback(async () => {
    try {
      const next = await getAnalysis(analysisId);
      if (next.type !== "ihc") {
        nav(`/analysis/${next.type}/${analysisId}`, { replace: true });
        return;
      }
      setInfo(next);
      setDraft((d) => d ?? savedIhcParams(next.params));
      setSelectedId((id) => (id && next.files?.some((f) => f.file_id === id) ? id : (next.files?.[0]?.file_id ?? null)));
    } catch (err) {
      setError(detailMessage(err, lang));
    }
  }, [analysisId, lang, nav]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (!busy) return;
    const handle = window.setInterval(() => void load(), 1000);
    return () => window.clearInterval(handle);
  }, [busy, load]);

  // New image: back to the overview and the default preview region.
  useEffect(() => {
    setRegion(null);
    setTab("overview");
  }, [selectedId]);

  useEffect(() => {
    if (!busy) setStopping(false);
  }, [busy]);

  // Keyed by the time of the analysis, not by `updated_at`: that changes with every progress step
  // and every saved threshold, neither of which changes the detected cells.
  const analyzedAt = selected?.analyzed ? (selected.analyzed_at ?? 0) : null;
  useEffect(() => {
    if (!selectedId || analyzedAt === null) {
      setStored(null);
      return;
    }
    let cancelled = false;
    void getAnalysisResult<IhcResultView>(analysisId, selectedId)
      .then((res) => !cancelled && setStored(res))
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [analysisId, selectedId, analyzedAt]);
  const result = stored?.file_id === selectedId ? stored : null;

  // Thresholds and compartment only re-score the stored cells: saved right away.
  const scoringKey = draft ? JSON.stringify(pickScoring(draft)) : "";
  useEffect(() => {
    if (!draft || !saved || sameParams(pickScoring(draft), pickScoring(saved))) return;
    const handle = window.setTimeout(() => {
      void updateAnalysis(analysisId, { params: pickScoring(draft) })
        .then((next) => setInfo(next))
        .catch((err) => setError(detailMessage(err, lang)));
    }, 450);
    return () => window.clearTimeout(handle);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scoringKey]);

  const statsVersion = `${JSON.stringify(info?.params)}:${files.map((f) => `${f.file_id}:${f.analyzed_at ?? 0}:${f.group}:${JSON.stringify(f.override ?? null)}`).join("|")}`;
  useEffect(() => {
    if (!info) return;
    void ihcSummary(analysisId)
      .then(setSummary)
      .catch(() => undefined);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [analysisId, statsVersion]);

  const pv = useIhcPreview({
    analysisId,
    fileId: selectedId,
    draft,
    saved,
    hasResult: Boolean(selected?.analyzed),
    region,
    force: tab === "preview",
    enabled: true, // also while the analysis runs, so the next parameters can be tuned meanwhile
  });
  // No result yet: start with the preview.
  useEffect(() => {
    if (selectedId && analyzedAt === null && !busy) setTab("preview");
  }, [selectedId, analyzedAt, busy]);

  const imageSizeUm: [number, number] | null =
    result?.width_um && result?.height_um ? [result.width_um, result.height_um] : (pv.preview?.image_size_um ?? null);
  const overviewUrl = selected ? analysisImageUrl(analysisId, selected.file_id, 0) : null;
  const stageSrc = tab === "overview" ? overviewUrl : (pv.preview?.image ?? null);
  const regionPreview = tab === "preview" || !selected?.analyzed;
  // Parameters set for this image alone also decide how its stored cells are graded.
  const scoring = useMemo(() => (draft ? (regionPreview ? draft : { ...draft, ...(selected?.override as Partial<IhcParams> | null) }) : null), [draft, regionPreview, selected?.override]);
  const measured = regionPreview && pv.preview ? pv.preview : result;
  const score = useMemo(() => (measured && scoring ? scoreIhc(measured, scoring) : null), [measured, scoring]) ?? selected?.ihc;
  const previewScore = useMemo(() => (pv.preview && draft ? scoreIhc(pv.preview, draft) : null), [pv.preview, draft]);
  const hist = (scoring && measured?.hists?.[scoring.compartment]) ?? null;

  const compartment = scoring?.compartment ?? "nucleus";
  useEffect(() => {
    if (!selectedId || analyzedAt === null || tab !== "overview" || !showOverlay) return;
    const ctrl = new AbortController();
    void ihcCellMap(analysisId, selectedId, compartment, ctrl.signal)
      .then((map) => setCellLayer({ fileId: selectedId, layer: mapLayer(map) }))
      .catch(() => undefined);
    return () => ctrl.abort();
  }, [analysisId, selectedId, analyzedAt, compartment, tab, showOverlay]);
  const previewLayer = useMemo(() => (pv.preview ? outlineLayer(pv.preview) : null), [pv.preview]);
  // Tissue outline for the parameters being edited, or those set for this image alone.
  const tissueParams = useMemo(() => {
    if (!draft || !saved) return null;
    const own = (selected?.override ?? {}) as Partial<IhcParams>;
    return Object.fromEntries(IHC_TISSUE_KEYS.map((k) => [k, draft[k] === saved[k] ? (own[k] ?? draft[k]) : draft[k]])) as unknown as IhcTissueParams;
  }, [draft, saved, selected?.override]);
  const tissueKey = JSON.stringify(tissueParams);
  useEffect(() => {
    if (!selectedId || !tissueParams || tab !== "overview") return;
    const ctrl = new AbortController();
    setFindingTissue(true);
    const handle = window.setTimeout(() => {
      void ihcTissue(analysisId, selectedId, tissueParams, ctrl.signal)
        .then((next) => setTissue({ fileId: selectedId, info: next }))
        .catch(() => undefined)
        .finally(() => !ctrl.signal.aborted && setFindingTissue(false));
    }, 200);
    return () => {
      window.clearTimeout(handle);
      ctrl.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [analysisId, selectedId, tissueKey, tab]);
  const tissueInfo = tissue?.fileId === selectedId ? tissue.info : null;
  const tissueOutline = useMemo(() => (tissueInfo && (tissueInfo.found || tissueInfo.ink) ? tissueLayer(tissueInfo) : null), [tissueInfo]);
  const autoTissueOd = tissueInfo?.auto ? tissueInfo.tissue_od : draft?.tissue_od === 0 ? pv.preview?.tissue_od : undefined;

  // Colour adjustment: the one of the slide viewer, remembered per image. Display only.
  const adjust = useMemo(() => (!selectedId ? null : colorEdit?.id === selectedId ? colorEdit.value : loadAdjust(selectedId)), [colorEdit, selectedId]);
  const adjusted = Boolean(adjust && !isNeutral(adjust));
  const pixels = usePixels(adjusted || colorOpen ? stageSrc : null);
  const histogram = useMemo(() => (pixels ? new ImageHistogram(pixels.image, () => stageRef.current) : null), [pixels]);
  const onView = useCallback(() => histogram?.notify(), [histogram]);
  const changeAdjust = (value: ColorAdjust) => {
    if (!selectedId) return;
    setColorEdit({ id: selectedId, value });
    saveAdjust(selectedId, value);
  };

  const layer = !showOverlay ? null : tab === "preview" ? previewLayer : analyzedAt !== null && cellLayer?.fileId === selectedId ? cellLayer.layer : null;

  function onOverviewTap(target: Element, e: React.PointerEvent) {
    if (!imageSizeUm) return;
    let el: Element | null = target;
    let img: HTMLImageElement | null = null;
    while (el && !img) {
      img = el instanceof HTMLImageElement ? el : el.querySelector("img");
      el = el.parentElement;
    }
    if (!img) return;
    const r = img.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const fx = (e.clientX - r.left) / r.width;
    const fy = (e.clientY - r.top) / r.height;
    if (fx < 0 || fx > 1 || fy < 0 || fy > 1) return;
    setRegion([fx * imageSizeUm[0] - regionSize / 2, fy * imageSizeUm[1] - regionSize / 2, regionSize, regionSize]);
    setTab("preview");
  }

  async function applyAll() {
    if (!draft) return;
    await updateAnalysis(analysisId, { params: draft });
    await runAnalysis(analysisId);
    setTab("overview");
    void load();
  }

  async function stop() {
    setStopping(true);
    try {
      await stopAnalysis(analysisId);
    } catch (err) {
      setStopping(false);
      setError(detailMessage(err, lang));
    }
    void load();
  }

  async function applyImage() {
    if (!draft || !selectedId) return;
    await patchAnalysisResult(analysisId, selectedId, { params: { ...draft } });
    setTab("overview");
    void load();
  }

  async function setGroup(file: AnalysisFile, group: string) {
    if (!group.trim() || group === file.group) return;
    await updateAnalysis(analysisId, { groups: { [file.file_id]: group.trim() } });
    void load();
  }

  async function startExport() {
    setExporting(true);
    try {
      await exportAnalysis(analysisId);
      await refreshJobs();
      nav("/jobs");
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setExporting(false);
    }
  }

  const grouped = useMemo(() => {
    const out = new Map<string, AnalysisFile[]>();
    for (const f of files) out.set(f.group, [...(out.get(f.group) ?? []), f]);
    return [...out.entries()];
  }, [files]);
  const groupNames = grouped.map(([g]) => g);
  const set = (patch: Partial<IhcParams>) => setDraft((d) => (d ? { ...d, ...patch } : d));
  const setThreshold = (i: number, v: number) =>
    setDraft((d) => {
      if (!d) return d;
      const next = [...d.thresholds];
      const lo = i > 0 ? next[i - 1] + 0.01 : 0.01;
      const hi = i < next.length - 1 ? next[i + 1] - 0.01 : 3;
      next[i] = Number(Math.min(hi, Math.max(lo, v)).toFixed(3));
      return { ...d, thresholds: next };
    });
  const toolBtn = (active: boolean) => `rounded-md px-2 py-0.5 text-xs ${active ? "bg-sky-400 text-slate-950" : "hover:bg-white/10"}`;

  const toolbar = (
    <div className="flex flex-wrap items-center gap-1">
      <button type="button" onClick={() => setTab("overview")} className={toolBtn(tab === "overview")}>
        {L("全片", "Overview")}
      </button>
      <button type="button" onClick={() => setTab("preview")} className={toolBtn(tab === "preview")}>
        {L("区域预览", "Region preview")}
      </button>
      <span className="mx-1 h-4 w-px bg-white/20" />
      <button type="button" onClick={() => setShowOverlay((v) => !v)} className={toolBtn(showOverlay)} aria-pressed={showOverlay}>
        {L("细胞分级", "Cell classes")}
      </button>
      {tab === "overview" && (
        <button type="button" onClick={() => setShowTissue((v) => !v)} className={toolBtn(showTissue)} aria-pressed={showTissue} title={L("显示识别到的组织范围", "Show the detected tissue")}>
          {L("组织范围", "Tissue")}
        </button>
      )}
      <button
        type="button"
        onClick={() => setColorOpen((v) => !v)}
        className={toolBtn(colorOpen)}
        aria-expanded={colorOpen}
        title={L("调整显示颜色，不影响分析结果", "Adjust the displayed colours; results do not change")}
      >
        {t(lang, "colorAdjust")}
        {adjusted && <span className="ml-1 inline-block h-1.5 w-1.5 rounded-full bg-amber-400 align-middle" title={L("已调整", "Adjusted")} />}
      </button>
      {showOverlay && (
        <span className="ml-1 inline-flex items-center gap-1.5 text-2xs">
          {CLASS_LABELS.map((c, i) => (
            <span key={c} className="inline-flex items-center gap-0.5">
              <span className="h-2 w-2 rounded-full" style={{ background: CLASS_COLORS[i] }} />
              {c}
            </span>
          ))}
        </span>
      )}
    </div>
  );

  return (
    <Shell dense>
      <div className="grid min-h-[calc(100dvh-3.35rem)] grid-cols-1 lg:h-[calc(100dvh-3.35rem)] lg:min-h-0 lg:grid-cols-[290px_minmax(0,1fr)_380px]">
        {/* images */}
        <Glass as="aside" shape="panel" className="flex min-h-0 flex-col border-b lg:border-b-0 lg:border-r">
          <div className="border-b border-[var(--line)] px-3 py-3">
            <nav className="flex items-center gap-1 text-xs text-[var(--text-dim)]">
              <Link to="/analysis" className="hover:text-[var(--text)]">
                {t(lang, "analysisTitle")}
              </Link>
              <span>/</span>
              <Link to="/analysis/ihc" className="hover:text-[var(--text)]">
                {t(lang, "ihcAssay")}
              </Link>
            </nav>
            <input
              key={info?.name}
              defaultValue={info?.name ?? ""}
              onBlur={(e) => e.target.value.trim() && e.target.value !== info?.name && void updateAnalysis(analysisId, { name: e.target.value }).then(load)}
              className="mt-1.5 w-full rounded-md bg-transparent px-1 py-0.5 text-md font-semibold hover:bg-[var(--bg)] focus:bg-[var(--bg)] focus:outline-none"
              aria-label={t(lang, "analysisName")}
            />
            <p className="px-1 text-xs text-[var(--text-dim)]">
              {t(lang, "ihcAssay")} · {files.length} {L("张图像", "images")}
            </p>
            {busy && (
              <div className="mt-2 px-1">
                <p className="flex items-center gap-1.5 text-xs text-[var(--accent)]">
                  <SpinnerGap size={12} className="animate-spin" /> {t(lang, "analyzing")} {Math.round((info?.progress ?? 0) * 100)}%
                  <button
                    type="button"
                    disabled={stopping}
                    onClick={() => void stop()}
                    title={L("停止分析；已完成的图像会保留结果", "Stop; images already finished keep their results")}
                    className="ml-auto inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[var(--text-dim)] hover:bg-[var(--bg)] hover:text-[var(--danger)] disabled:opacity-50"
                  >
                    <Stop size={12} weight="fill" />
                    {stopping ? L("正在停止…", "Stopping…") : L("停止", "Stop")}
                  </button>
                </p>
                <div className="mt-1 h-1 overflow-hidden rounded-full bg-[var(--line)]">
                  <div className="h-full bg-[var(--accent)] transition-[width]" style={{ width: `${Math.max(3, (info?.progress ?? 0) * 100)}%` }} />
                </div>
              </div>
            )}
          </div>
          <div className="min-h-0 flex-1 overflow-auto py-1">
            {grouped.map(([group, list], gi) => (
              <section key={group}>
                <h3 className="flex items-center gap-1.5 px-3 pb-1 pt-2.5 text-xs font-semibold text-[var(--text-dim)]">
                  <span className="h-2 w-2 rounded-full" style={{ background: GROUP_COLORS[gi % GROUP_COLORS.length] }} />
                  <span className="truncate">{group}</span>
                </h3>
                <ul>
                  {list.map((f) => (
                    <li key={f.file_id}>
                      <button
                        type="button"
                        onClick={() => setSelectedId(f.file_id)}
                        className={`flex w-full items-center gap-2 px-3 py-1.5 text-left text-sm ${f.file_id === selectedId ? "bg-[var(--accent-soft)] text-[var(--accent)]" : "hover:bg-[var(--bg)]"}`}
                        title={f.file_name}
                      >
                        <span className="min-w-0 flex-1 truncate">{f.name}</span>
                        {f.error ? (
                          <WarningCircle size={14} className="shrink-0 text-[var(--danger)]" />
                        ) : f.ihc ? (
                          <span className={`shrink-0 font-mono text-2xs ${f.needs_rerun ? "text-[var(--danger)]" : "text-[var(--text-dim)]"}`} title={f.needs_rerun ? L("参数已改，需重新分析", "Parameters changed: re-run needed") : undefined}>
                            H {fmt(f.ihc.h_score, 0)} · {pct(f.ihc.positive_pct, 0)}
                          </span>
                        ) : busy ? (
                          <SpinnerGap size={13} className="shrink-0 animate-spin text-[var(--text-dim)]" />
                        ) : (
                          <span className="shrink-0 text-2xs text-[var(--text-dim)]">{t(lang, "notAnalyzed")}</span>
                        )}
                      </button>
                    </li>
                  ))}
                </ul>
              </section>
            ))}
          </div>
          <p className="border-t border-[var(--line)] px-3 py-2 text-xs leading-4 text-[var(--text-dim)]">
            {L("在全片图上点击可选择预览区域；调参时只计算该区域。", "Click the overview to pick the preview region; tuning only computes that region.")}
          </p>
        </Glass>

        {/* image */}
        <main ref={stageRef} className="relative flex min-h-[460px] flex-col bg-[var(--well)]">
          {error && <p className="m-3 rounded-lg bg-black/60 p-2 text-sm text-[var(--danger)]">{error}</p>}
          {tab === "overview" && result?.error ? (
            <p className="m-auto max-w-md p-6 text-center text-sm text-white/70">
              {t(lang, "analysisFailed")}: {result.error}
            </p>
          ) : tab === "preview" && pv.error && !pv.preview ? (
            <p className="m-auto max-w-md p-6 text-center text-sm text-white/70">{pv.error}</p>
          ) : (
            <ZoomStage
              key={`${tab}:${selectedId}`}
              src={stageSrc}
              alt={selected?.name ?? ""}
              mediaLoading={tab === "preview" && pv.busy}
              onTap={tab === "overview" ? onOverviewTap : undefined}
              onView={onView}
              mediaOverlay={
                <>
                  {adjusted && adjust && pixels && <AdjustedImage pixels={pixels} adjust={adjust} />}
                  {tab === "overview" && showTissue && tissueOutline && scoring && <CellCanvas layer={tissueOutline} scoring={scoring} />}
                  {layer && scoring && <CellCanvas layer={layer} scoring={scoring} />}
                </>
              }
              toolbarExtra={toolbar}
            >
              {colorOpen && adjust && (
                <div className="absolute left-3 top-3 max-h-[calc(100%-1.5rem)] w-72 overflow-auto rounded-xl border border-[var(--line)] bg-[var(--bg-elev)] p-3 text-[var(--text)] shadow-xl">
                  <p className="mb-2 flex items-center justify-between text-sm font-medium">
                    {t(lang, "colorAdjust")}
                    <button type="button" onClick={() => setColorOpen(false)} aria-label={L("关闭", "Close")} className="rounded-md p-1 text-[var(--text-dim)] hover:bg-[var(--bg)] hover:text-[var(--text)]">
                      <X size={13} />
                    </button>
                  </p>
                  <ColorAdjustPanel info={IMAGE_INFO} viewer={histogram} adjust={adjust} onChange={changeAdjust} />
                  <p className="mt-1.5 text-2xs leading-4 text-[var(--text-dim)]">
                    {L("细胞检测和评分始终使用原始颜色。设置与全片查看器共用。", "Cells are always detected and scored on the original colours. Shared with the slide viewer.")}
                  </p>
                </div>
              )}
            </ZoomStage>
          )}
          {tab === "overview" && showTissue && !result?.error && (tissueInfo || findingTissue) && (
            <p className="pointer-events-none absolute bottom-2 left-2 flex items-center gap-1.5 rounded-md bg-black/60 px-2 py-1 text-2xs text-white/80">
              {findingTissue ? <SpinnerGap size={11} className="animate-spin" /> : <span className="h-2 w-2 rounded-sm border-2" style={{ borderColor: TISSUE_COLOR }} />}
              {!tissueInfo
                ? L("正在识别组织…", "Finding the tissue…")
                : tissueInfo.found
                  ? `${L("组织", "Tissue")} ${tissueInfo.area_mm2 == null ? "" : `${fmt(tissueInfo.area_mm2, 2)} mm² · `}${L("阈值", "threshold")} ${fmt(tissueInfo.tissue_od, 3)} OD${tissueInfo.auto ? L("（自动）", " (auto)") : ""}`
                  : L("未识别到组织，将分析整张图像", "No tissue found: the whole image will be analysed")}
              {tissueInfo && tissueInfo.ink_area_mm2 > 0 && (
                <>
                  <span className="ml-1.5 h-2 w-2 rounded-sm" style={{ background: INK_COLOR }} />
                  {L("已排除记号笔", "Pen left out")} {fmt(tissueInfo.ink_area_mm2, 2)} mm²
                </>
              )}
            </p>
          )}
          {tab === "preview" && pv.preview && (
            <p className="pointer-events-none absolute bottom-2 left-2 rounded-md bg-black/60 px-2 py-1 font-mono text-2xs text-white/80">
              {L("区域", "Region")} x {fmt(pv.preview.region_um[0], 0)} · y {fmt(pv.preview.region_um[1], 0)} · {fmt(pv.preview.region_um[2], 0)}×{fmt(pv.preview.region_um[3], 0)} µm ·{" "}
              {fmt(pv.preview.view_um_per_px, 3)} µm/px
            </p>
          )}
        </main>

        {/* parameters + scores */}
        <Glass as="aside" shape="panel" className="flex min-h-0 flex-col overflow-auto border-t lg:border-l lg:border-t-0">
          {selected && (
            <section className="grid gap-2 border-b border-[var(--line)] p-4">
              <h2 className="flex items-center justify-between text-sm font-semibold">
                <span className="truncate">{selected.name}</span>
                {pv.busy && regionPreview && <SpinnerGap size={13} className="animate-spin text-[var(--accent)]" />}
              </h2>
              {score ? (
                <ScoreCard s={score} zh={zh} regionOnly={regionPreview && Boolean(pv.preview)} />
              ) : (
                <p className="text-xs text-[var(--text-dim)]">{busy ? t(lang, "analyzing") : t(lang, "notAnalyzedYet")}</p>
              )}
              <div className="mt-1 flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setTilesOpen(true)}
                  className="inline-flex min-h-8 flex-1 items-center justify-center gap-1.5 rounded-xl border border-[var(--line-strong)] bg-[var(--bg)] px-2 text-sm hover:border-[var(--accent)] hover:text-[var(--accent)]"
                >
                  <GridFour size={15} />
                  {L("导出小图（带比例尺）", "Export tiles (scale bar)")}
                </button>
                <label className="inline-flex items-center gap-1 text-xs text-[var(--text-dim)]">
                  <input type="checkbox" checked={tilesAll} onChange={(e) => setTilesAll(e.target.checked)} />
                  {L("全部图像", "All images")}
                </label>
              </div>
            </section>
          )}

          <section className="grid gap-3 border-b border-[var(--line)] p-4">
            <h2 className="text-sm font-semibold">{t(lang, "analysisParams")}</h2>
            {neverRun && <SetupBanner count={files.length} unit={L("张图像", "images")} busy={busy} onStart={() => void applyAll()} />}
            {draft && (
              <>
                <div className="grid gap-2 rounded-xl bg-[var(--bg)] p-2.5">
                  <p className="text-sm font-medium">{L("阳性分级（DAB OD）", "Grading (DAB OD)")}</p>
                  {hist && hist.length > 0 && <DabHistogram hist={hist} thresholds={draft.thresholds} onThresholds={(next) => set({ thresholds: next })} />}
                  <ParamSelect
                    label={L("评分区室", "Scoring compartment")}
                    value={draft.compartment}
                    onChange={(v) => set({ compartment: v })}
                    hint={L("核标志物（Ki-67、ER、PR、p53）选细胞核；HER2 等膜标志物选细胞膜。", "Nuclear markers (Ki-67, ER, PR, p53): nucleus; membrane markers (HER2): membrane.")}
                    options={[
                      { value: "nucleus", label: L("细胞核", "Nucleus") },
                      { value: "cytoplasm", label: L("细胞质", "Cytoplasm") },
                      { value: "membrane", label: L("细胞膜", "Membrane") },
                      { value: "cell", label: L("整个细胞", "Whole cell") },
                    ]}
                  />
                  {["1+", "2+", "3+"].map((lbl, i) => (
                    <ParamNumber key={lbl} label={`${L("阈值", "Threshold")} ${lbl}`} value={draft.thresholds[i] ?? 0} min={0.01} max={3} step={0.01} unit="OD" onChange={(v) => setThreshold(i, v)} />
                  ))}
                  <p className="text-2xs leading-4 text-[var(--text-dim)]">
                    {L("分级只对已检测细胞重新评分，立即生效。阈值需按抗体、染色流程和扫描仪校准（如对照病理医师判读）。", "Grading re-scores the stored cells instantly. Thresholds must be validated per antibody, protocol and scanner (e.g. against pathologist scoring).")}
                  </p>
                </div>

                <p className="pt-1 text-sm font-medium">{L("组织识别", "Tissue detection")}</p>
                <ParamNumber
                  label={`${L("组织 OD 阈值", "Tissue OD threshold")}${draft.tissue_od === 0 && autoTissueOd ? ` · ${fmt(autoTissueOd, 3)}` : ""}`}
                  value={draft.tissue_od}
                  min={0}
                  max={2}
                  step={0.01}
                  unit="OD"
                  zeroLabel={L("自动", "auto")}
                  onChange={(v) => set({ tissue_od: v })}
                  hint={L("留空：按每张图像自动计算。调低可包含更浅的组织，全片图上的绿线会随之更新。", "Empty: set automatically for each image. Lower it to include paler tissue; the green outline on the overview follows.")}
                />
                <ParamNumber label={L("最小组织面积", "Min. tissue area")} value={draft.tissue_min_area_um2} min={0} step={1000} unit="µm²" onChange={(v) => set({ tissue_min_area_um2: v })} />
                <ParamCheck label={L("排除记号笔（黑色）", "Leave out marker pen (black)")} checked={draft.exclude_ink} onChange={(v) => set({ exclude_ink: v })} />
                {draft.exclude_ink && (
                  <ParamNumber
                    label={L("记号笔 OD 阈值", "Pen OD threshold")}
                    value={draft.ink_od}
                    min={0.1}
                    max={2}
                    step={0.05}
                    unit="OD"
                    onChange={(v) => set({ ink_od: v })}
                    hint={L("全片图上的紫色斜纹是被排除的区域。调低可排除更淡的笔迹；如果误标了深染组织或褶皱，请调高。", "Purple stripes on the overview show what is left out. Lower it for fainter pen; raise it if dark tissue or folds are marked.")}
                  />
                )}

                <p className="pt-1 text-sm font-medium">{L("细胞检测", "Cell detection")}</p>
                <ParamSelect
                  label={L("检测通道", "Detection channel")}
                  value={draft.detect_channel}
                  onChange={(v) => set({ detect_channel: v })}
                  hint={L("自动：核阳性标志物用 OD 总和，否则用苏木精。", "Auto: OD sum for nuclear markers, otherwise hematoxylin.")}
                  options={[
                    { value: "auto", label: L("自动", "Auto") },
                    { value: "hematoxylin", label: L("苏木精 OD", "Hematoxylin OD") },
                    { value: "optical_density_sum", label: L("OD 总和", "OD sum") },
                  ]}
                />
                <ParamNumber label={L("核检测阈值", "Nucleus threshold")} value={draft.detect_threshold} min={0.01} max={2} step={0.01} unit="OD" onChange={(v) => set({ detect_threshold: v })} />
                <ParamNumber label={L("最小核面积", "Min. nucleus area")} value={draft.min_nucleus_um2} min={1} step={1} unit="µm²" onChange={(v) => set({ min_nucleus_um2: v })} />
                <ParamNumber label={L("最大核面积", "Max. nucleus area")} value={draft.max_nucleus_um2} min={10} step={10} unit="µm²" onChange={(v) => set({ max_nucleus_um2: v })} />
                <ParamNumber
                  label={L("细胞扩展", "Cell expansion")}
                  value={draft.cell_expansion_um}
                  min={0}
                  max={30}
                  step={0.5}
                  unit="µm"
                  onChange={(v) => set({ cell_expansion_um: v })}
                  hint={L("由细胞核向外扩展得到胞质/细胞范围。", "Nuclei are grown by this distance to get the cell.")}
                />
                <ParamCheck label={L("分割粘连细胞核", "Split touching nuclei")} checked={draft.split_nuclei} onChange={(v) => set({ split_nuclei: v })} />
                <ParamNumber
                  label={L("分析分辨率", "Analysis resolution")}
                  value={draft.analysis_um_per_px}
                  min={0.1}
                  max={4}
                  step={0.05}
                  unit="µm/px"
                  onChange={(v) => set({ analysis_um_per_px: v })}
                  hint={L("0.5 µm/px ≈ 20× 物镜，与 QuPath 默认一致。", "0.5 µm/px ≈ 20× objective (QuPath default).")}
                />
                <Advanced onReset={() => setDraft((d) => (d ? { ...IHC_DEFAULTS, ...pickScoring(d) } : d))}>
                  <ParamNumber label={L("背景半径", "Background radius")} value={draft.background_radius_um} min={0} max={100} step={1} unit="µm" onChange={(v) => set({ background_radius_um: v })} />
                  <ParamNumber label={L("平滑 σ", "Smoothing σ")} value={draft.smooth_sigma_um} min={0} max={10} step={0.25} unit="µm" onChange={(v) => set({ smooth_sigma_um: v })} />
                  <ParamSelect
                    label={L("核边界", "Nucleus boundary")}
                    value={draft.nucleus_boundary}
                    onChange={(v) => set({ nucleus_boundary: v })}
                    options={[
                      { value: "half_max", label: L("半峰值", "Half max") },
                      { value: "threshold", label: L("检测阈值", "Threshold") },
                    ]}
                  />
                  <ParamNumber label={L("细胞膜厚度", "Membrane width")} value={draft.membrane_um} min={0.25} max={5} step={0.25} unit="µm" onChange={(v) => set({ membrane_um: v })} />
                  <ParamNumber label={L("像素 DAB 阈值", "Pixel DAB threshold")} value={draft.pixel_dab_threshold} min={0.01} max={3} step={0.01} unit="OD" onChange={(v) => set({ pixel_dab_threshold: v })} />
                  <ParamNumber label={L("分块大小", "Tile size")} value={draft.tile_px} min={512} max={8192} step={256} unit="px" onChange={(v) => set({ tile_px: v })} />
                  <ParamNumber
                    label={L("图像 µm/px", "Image µm/px")}
                    value={draft.um_per_px_override ?? 0}
                    min={0}
                    step={0.01}
                    zeroLabel={result?.image_um_per_px ? `${L("自动", "auto")} ${fmt(result.image_um_per_px, 3)}` : L("自动", "auto")}
                    onChange={(v) => set({ um_per_px_override: v > 0 ? v : null })}
                    hint={L("文件缺少标定时手动填写。", "Set when the file has no calibration.")}
                  />
                  {result?.background && (
                    <p className="text-2xs text-[var(--text-dim)]">
                      {L("背景 RGB", "Background RGB")}: {result.background.map((v) => Math.round(v)).join(", ")} · H [{draft.stain_h.map((v) => v.toFixed(3)).join(", ")}] · DAB [
                      {draft.stain_dab.map((v) => v.toFixed(3)).join(", ")}]
                    </p>
                  )}
                </Advanced>
                <div className="flex items-center justify-between gap-2 text-xs text-[var(--text-dim)]">
                  {L("预览区域大小", "Preview region")}
                  <span className="inline-flex gap-0.5 rounded-lg bg-[var(--bg)] p-0.5">
                    {REGION_SIZES.map((s) => (
                      <button
                        key={s}
                        type="button"
                        onClick={() => {
                          setRegionSize(s);
                          setRegion((r) => (r ? [r[0] + r[2] / 2 - s / 2, r[1] + r[3] / 2 - s / 2, s, s] : r));
                        }}
                        className={`rounded-md px-1.5 py-0.5 font-mono ${regionSize === s ? "bg-[var(--bg-elev)] text-[var(--accent)] shadow-sm" : ""}`}
                      >
                        {s} µm
                      </button>
                    ))}
                  </span>
                </div>
                <PreviewBar
                  state={pv}
                  summary={previewScore ? `${previewScore.n_cells} · H ${fmt(previewScore.h_score, 0)} · ${pct(previewScore.positive_pct)}` : undefined}
                  busyAnalysis={busy}
                  canApplyImage={Boolean(selected)}
                  applyAllLabel={neverRun ? t(lang, "startAnalysisN") : t(lang, "applyAllAndRun")}
                  onApplyAll={() => void applyAll()}
                  onApplyImage={() => void applyImage()}
                  onDiscard={() => saved && setDraft((d) => ({ ...saved, ...(d ? pickScoring(d) : {}) }))}
                />
                {selected?.override && (
                  <p className="flex items-center justify-between gap-2 rounded-lg bg-[var(--accent-soft)] px-2.5 py-1.5 text-xs text-[var(--accent)]">
                    {t(lang, "imageHasOverride")}
                    <button type="button" onClick={() => void patchAnalysisResult(analysisId, selected.file_id, { reset_params: true }).then(load)} className="underline">
                      {t(lang, "useAnalysisParams")}
                    </button>
                  </p>
                )}
              </>
            )}
          </section>

          {selected && (
            <section className="border-b border-[var(--line)] p-4">
              <label className="grid gap-1 text-sm text-[var(--text-dim)]">
                {t(lang, "imageGroup")}
                <input
                  key={`${selected.file_id}:${selected.group}`}
                  defaultValue={selected.group}
                  list="ihc-groups"
                  onBlur={(e) => void setGroup(selected, e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && (e.target as HTMLInputElement).blur()}
                  className="h-9 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2.5 text-[var(--text)]"
                />
                <datalist id="ihc-groups">
                  {groupNames.map((g) => (
                    <option key={g} value={g} />
                  ))}
                </datalist>
              </label>
              <p className="mt-2 truncate text-xs text-[var(--text-dim)]">
                {selected.file_name}
                {selected.width && selected.height ? ` · ${selected.width}×${selected.height} px` : ""}
                {result?.image_um_per_px ? ` · ${fmt(result.image_um_per_px, 3)} µm/px` : ""}
              </p>
            </section>
          )}

          <section className="p-4">
            <h2 className="text-sm font-semibold">{t(lang, "groupStats")}</h2>
            {summary && summary.total > 0 ? (
              <>
                <div className="mt-2 overflow-x-auto">
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="border-b border-[var(--line)] text-xs text-[var(--text-dim)]">
                        <th className="px-2 py-1 text-left font-medium">{t(lang, "group")}</th>
                        <th className="px-2 py-1 text-right font-medium">n</th>
                        <th className="px-2 py-1 text-right font-medium">H-score</th>
                        <th className="px-2 py-1 text-right font-medium">{L("阳性 %", "Pos. %")}</th>
                        <th className="px-2 py-1 text-right font-medium" title={L("合并所有细胞计算", "All cells pooled")}>
                          {L("合并 H", "Pooled H")}
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {summary.groups.map((g, gi) => (
                        <tr key={g.group} className="border-b border-[var(--line)]/60">
                          <td className="max-w-[6rem] truncate px-2 py-1.5" title={g.group}>
                            <span className="mr-1.5 inline-block h-2 w-2 rounded-full" style={{ background: GROUP_COLORS[gi % GROUP_COLORS.length] }} />
                            {g.group}
                          </td>
                          <td className="px-2 py-1.5 text-right font-mono text-xs">{g.n}</td>
                          <StatCell stat={g.metrics.h_score} digits={0} />
                          <StatCell stat={g.metrics.positive_pct} digits={1} suffix="%" />
                          <td className="px-2 py-1.5 text-right font-mono text-xs">{fmt(g.pooled?.h_score, 0)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <p className="mt-1 text-2xs leading-4 text-[var(--text-dim)]">
                  {L("均值 ± SD 以图像为单位；", "Mean ± SD per image; ")}
                  {summary.images.some((im) => im.low_cell_count) && L(`有图像细胞数 < ${summary.min_cells}；`, `some images have < ${summary.min_cells} cells; `)}
                  {summary.images.some((im) => im.needs_rerun) && L("部分图像需重新分析。", "some images need a re-run.")}
                </p>
              </>
            ) : (
              <p className="mt-3 text-xs text-[var(--text-dim)]">{busy ? t(lang, "analyzing") : t(lang, "notAnalyzedYet")}</p>
            )}
            <button type="button" disabled={exporting || busy || neverRun} onClick={() => void startExport()} className="primary-action mt-4 w-full min-h-10 disabled:opacity-50">
              <ExportIcon size={16} className="shrink-0" />
              {t(lang, "exportAnalysis")}
            </button>
          </section>
        </Glass>
      </div>
      {selected && (
        <TileDialog
          open={tilesOpen}
          onClose={() => setTilesOpen(false)}
          target={{ analysisId, fileId: selected.file_id }}
          fileIds={tilesAll ? null : [selected.file_id]}
          colorIds={tilesAll ? files.map((f) => f.file_id) : [selected.file_id]}
          overviewUrl={overviewUrl}
          imageSize={selected.width && selected.height ? [selected.width, selected.height] : null}
        />
      )}
    </Shell>
  );
}
