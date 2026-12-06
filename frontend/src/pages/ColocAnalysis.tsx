import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import {
  ArrowsOutCardinal,
  Check,
  Circle,
  Copy,
  DownloadSimple,
  Export as ExportIcon,
  Eye,
  EyeSlash,
  Info,
  LineSegment,
  LineSegments,
  PencilSimple,
  Polygon,
  Rectangle,
  Sparkle,
  SpinnerGap,
  SunDim,
  Trash,
  WarningCircle,
} from "@phosphor-icons/react";
import { Glass } from "../components/Glass";
import { Shell } from "../components/Shell";
import { ZoomStage } from "../components/ZoomStage";
import {
  CcfChartSvg,
  ColocGroupChartSvg,
  CytofluorogramCanvas,
  IcaChartSvg,
  PrismLineProfileSvg,
  paperReadableColor,
} from "../components/analysis/ColocCharts";
import {
  Advanced,
  GROUP_COLORS,
  ParamCheck,
  ParamNumber,
  ParamSelect,
  PreviewBar,
  SetupBanner,
  StatCell,
  ToolPage,
  fmt,
  useDraftPreview,
} from "../components/analysis/shared";
import { t, type MsgKey } from "../i18n";
import {
  COLOC_DEFAULTS,
  COLOC_PLOT_STYLE_DEFAULTS,
  analysisImageUrl,
  autoColocRois,
  batchColocLines,
  colocSummary,
  exportAnalysis,
  exportColocFigure,
  fetchColocTable,
  getAnalysis,
  getAnalysisResult,
  patchAnalysisResult,
  runAnalysis,
  runCostesRandomization,
  triggerBlobDownload,
  updateAnalysis,
  type AnalysisFile,
  type AnalysisInfo,
  type ChannelBrief,
  type ColocAutoRoiMode,
  type ColocChartKind,
  type ColocFigureFormat,
  type ColocLine,
  type ColocParams,
  type ColocPlotStyle,
  type ColocResult,
  type ColocRoi,
  type ColocSummary,
  type ColocSummaryScope,
  type ColocThresholdMethod,
} from "../lib/api";
import { DEFAULT_LEVELS, autoRange, drawLayers, levelRange, type GrayImage, type Levels } from "../lib/analysisCanvas";
import { detailMessage } from "../lib/format";
import { useApp } from "../store";

type DrawTool = "pan" | "line" | "polyline" | "rect" | "ellipse" | "polygon";
type StudioTab = "profile" | "jacop" | "summary";

interface ChannelView extends Levels {
  visible: boolean;
}

const SUMMARY_METRICS = [
  { value: "pearson_r", label: "Pearson's r" },
  { value: "pearson_r_above", label: "Pearson's r (above)" },
  { value: "pearson_r_below", label: "Pearson's r (below)" },
  { value: "manders_tm1", label: "Manders' tM1" },
  { value: "manders_tm2", label: "Manders' tM2" },
  { value: "kendall_tau", label: "Kendall's τ-b" },
  { value: "spearman_rho", label: "Spearman's ρ" },
  { value: "icq", label: "Li's ICQ" },
  { value: "overlap_r", label: "Overlap R" },
  { value: "manders_m1", label: "Manders' M1" },
  { value: "manders_m2", label: "Manders' M2" },
] as const;

const FIGURE_FORMATS: { value: ColocFigureFormat; label: string }[] = [
  { value: "png", label: "PNG" },
  { value: "jpg", label: "JPG" },
  { value: "tiff", label: "TIFF" },
  { value: "svg", label: "SVG" },
  { value: "pdf", label: "PDF" },
];

/** /analysis/coloc: colocalization analyses and "new". */
export function ColocTool() {
  return <ToolPage type="coloc" />;
}

/** Decode multiple 8-bit grayscale channel PNGs in parallel without violating hook rules. */
function useMultiGrayImages(urls: string[]): (GrayImage | null)[] {
  const key = urls.join("|");
  const [loaded, setLoaded] = useState<{ key: string; list: (GrayImage | null)[] }>({ key: "", list: [] });

  useEffect(() => {
    if (!urls.length) {
      setLoaded({ key, list: [] });
      return;
    }
    let cancelled = false;
    const out: (GrayImage | null)[] = new Array(urls.length).fill(null);

    urls.forEach((url, idx) => {
      if (!url) return;
      const img = new Image();
      img.onload = () => {
        if (cancelled) return;
        const w = img.naturalWidth;
        const h = img.naturalHeight;
        const scratch = document.createElement("canvas");
        scratch.width = w;
        scratch.height = h;
        const ctx = scratch.getContext("2d", { willReadFrequently: true });
        if (!ctx) return;
        ctx.drawImage(img, 0, 0);
        const rgba = ctx.getImageData(0, 0, w, h).data;
        const data = new Uint8Array(w * h);
        const hist = new Uint32Array(256);
        for (let i = 0, j = 0; i < data.length; i++, j += 4) {
          data[i] = rgba[j];
          hist[rgba[j]] += 1;
        }
        out[idx] = { data, w, h, hist, auto: autoRange(hist, data.length) };
        setLoaded({ key, list: [...out] });
      };
      img.src = url;
    });

    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  return loaded.key === key ? loaded.list : urls.map(() => null);
}

function isBrightfield(ch: ChannelBrief): boolean {
  const n = ch.name.toLowerCase().replace(/[^a-z0-9]/g, "");
  return ["bf", "brightfield", "tl", "phase", "dic", "trans", "ph"].some((k) => n === k || n.includes(k));
}

function isNuclearChannel(ch: ChannelBrief): boolean {
  const n = ch.name.toLowerCase().replace(/[^a-z0-9]/g, "");
  if (["dapi", "hoechst", "h33342", "h33258", "bfp", "nuclei", "nucleus", "nuc"].some((k) => n === k || n.includes(k))) {
    return true;
  }
  const col = ch.color ?? [];
  return col.length >= 3 && col[2] > col[0] && col[2] > col[1] && col[2] > 100;
}

function nextId(prefix: string): string {
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
}

function clampNum(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

function constrainLineEnd(
  start: [number, number],
  rawCur: [number, number],
  fixedPx: number | null,
  lockH: boolean,
  w: number,
  h: number,
): [number, number] {
  const dx = rawCur[0] - start[0];
  const dy = lockH ? 0 : rawCur[1] - start[1];
  const dist = Math.hypot(dx, dy);
  if (fixedPx && fixedPx > 0) {
    const ux = dist > 1e-4 ? dx / dist : 1;
    const uy = dist > 1e-4 ? dy / dist : 0;
    return [
      Number(clampNum(start[0] + ux * fixedPx, 0, Math.max(0, w - 1)).toFixed(1)),
      Number(clampNum(start[1] + uy * fixedPx, 0, Math.max(0, h - 1)).toFixed(1)),
    ];
  }
  if (lockH) {
    return [Number(clampNum(rawCur[0], 0, Math.max(0, w - 1)).toFixed(1)), Number(start[1].toFixed(1))];
  }
  return rawCur;
}

function translatePointsInBounds(
  origPoints: [number, number][],
  dx: number,
  dy: number,
  w: number,
  h: number,
): [number, number][] {
  if (!origPoints.length) return origPoints;
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  for (const [px, py] of origPoints) {
    if (px < minX) minX = px;
    if (px > maxX) maxX = px;
    if (py < minY) minY = py;
    if (py > maxY) maxY = py;
  }
  const maxW = Math.max(0, w - 1);
  const maxH = Math.max(0, h - 1);
  const clampedDx = clampNum(dx, -minX, maxW - maxX);
  const clampedDy = clampNum(dy, -minY, maxH - maxY);
  return origPoints.map(([px, py]) => [Number((px + clampedDx).toFixed(1)), Number((py + clampedDy).toFixed(1))]);
}

export function ColocDetail() {
  const { analysisId = "" } = useParams();
  const lang = useApp((s) => s.lang);
  const refreshJobs = useApp((s) => s.refreshJobs);
  const nav = useNavigate();

  const [info, setInfo] = useState<AnalysisInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [result, setResult] = useState<ColocResult | null>(null);
  const [summary, setSummary] = useState<ColocSummary | null>(null);
  const [draft, setDraft] = useState<ColocParams | null>(null);

  const [tab, setTab] = useState<StudioTab>("profile");
  const [drawTool, setDrawTool] = useState<DrawTool>("pan");
  const [activeLineId, setActiveLineId] = useState<string | null>(null);
  const [activeRoiId, setActiveRoiId] = useState<string | null>(null);
  const [showColocMask, setShowColocMask] = useState(false);

  const [channelViews, setChannelViews] = useState<Record<number, ChannelView>>({});
  const [plotStyle, setPlotStyle] = useState<ColocPlotStyle>(COLOC_PLOT_STYLE_DEFAULTS);
  const [styleOpen, setStyleOpen] = useState(false);
  const [figFormat, setFigFormat] = useState<ColocFigureFormat>("png");
  const [groupMetric, setGroupMetric] = useState<string>("pearson_r");
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [copiedMsg, setCopiedMsg] = useState<string | null>(null);
  const [icaOpen, setIcaOpen] = useState(false);
  const [ccfOpen, setCcfOpen] = useState(true);
  const [guideOpen, setGuideOpen] = useState(false);
  const [renamingGroup, setRenamingGroup] = useState<string | null>(null);
  const [groupDraftName, setGroupDraftName] = useState("");

  // Interactive drawing & fixed-length controls
  const [dragShape, setDragShape] = useState<{ start: [number, number]; cur: [number, number] } | null>(null);
  const [polyPts, setPolyPts] = useState<[number, number][]>([]);
  const [dragEndpoint, setDragEndpoint] = useState<{ lineId: string; idx: number; pt: [number, number] } | null>(null);
  const [dragLineMove, setDragLineMove] = useState<{
    lineId: string;
    origin: [number, number];
    origPoints: [number, number][];
    curPoints: [number, number][];
  } | null>(null);
  const [fixedLenEnabled, setFixedLenEnabled] = useState(false);
  const [fixedLenValue, setFixedLenValue] = useState("10");
  const [fixedLenUnit, setFixedLenUnit] = useState<"um" | "px">("um");
  const [lockHorizontal, setLockHorizontal] = useState(false);

  // Auto single-cell ROI segmentation & group summary scope
  const [autoRoiMode, setAutoRoiMode] = useState<ColocAutoRoiMode>("cell_expand");
  const [autoSeedChannel, setAutoSeedChannel] = useState<number | null>(null);
  const [autoExpandPx, setAutoExpandPx] = useState<number>(0);
  const [autoThreshMethod, setAutoThreshMethod] = useState<"otsu" | "li" | "triangle">("otsu");
  const [autoThreshFactor, setAutoThreshFactor] = useState<number>(1.0);
  const [autoSplitTouching, setAutoSplitTouching] = useState<boolean>(true);
  const [autoExcludeBorder, setAutoExcludeBorder] = useState<boolean>(true);
  const [autoDoublePosOnly, setAutoDoublePosOnly] = useState<boolean>(false);
  const [autoRoiAdvOpen, setAutoRoiAdvOpen] = useState<boolean>(false);
  const [summaryScope, setSummaryScope] = useState<ColocSummaryScope>("global");
  const [summaryRev, setSummaryRev] = useState(0);
  const autoModeTouchedRef = useRef(false);

  const canvasRef = useRef<HTMLCanvasElement>(null);
  const svgOverlayRef = useRef<SVGSVGElement>(null);
  const selectedIdRef = useRef<string | null>(selectedId);
  selectedIdRef.current = selectedId;

  const busy = info?.status === "running" || info?.status === "queued";
  const files = useMemo(() => info?.files ?? [], [info]);
  const selected = files.find((f) => f.file_id === selectedId) ?? null;
  const saved = useMemo(() => (info ? { ...COLOC_DEFAULTS, ...(info.params as ColocParams) } : null), [info]);
  const neverRun = files.length > 0 && !busy && files.every((f) => !f.analyzed);

  const load = useCallback(async () => {
    try {
      const next = await getAnalysis(analysisId);
      if (next.type !== "coloc") {
        nav(`/analysis/${next.type}/${analysisId}`, { replace: true });
        return;
      }
      setInfo(next);
      setDraft((d) => d ?? { ...COLOC_DEFAULTS, ...(next.params as ColocParams) });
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

  const selectedVersion = selected?.analyzed_at;
  useEffect(() => {
    setResult(null);
    setActiveLineId(null);
    setActiveRoiId(null);
    setPolyPts([]);
    setDragShape(null);
    setDragEndpoint(null);
    setDragLineMove(null);
    if (!selectedId) return;
    let cancelled = false;
    void getAnalysisResult<ColocResult>(analysisId, selectedId)
      .then((res) => {
        if (cancelled) return;
        setResult(res);
        if (res) {
          setPlotStyle({ ...COLOC_PLOT_STYLE_DEFAULTS, ...(res.plot_style ?? {}) });
          setActiveLineId((cur) => (cur && res.lines?.some((l) => l.id === cur) ? cur : (res.lines?.[0]?.id ?? null)));
          setActiveRoiId((cur) => (cur && res.rois?.some((r) => r.id === cur) ? cur : null));
        }
      })
      .catch((err) => !cancelled && setError(detailMessage(err, lang)));
    return () => {
      cancelled = true;
    };
  }, [analysisId, selectedId, selectedVersion, lang]);

  const doneKey = files.map((f) => `${f.file_id}:${f.analyzed_at ?? 0}:${f.roi_count ?? 0}`).join(",");
  useEffect(() => {
    if (!files.some((f) => f.analyzed)) {
      setSummary(null);
      return;
    }
    void colocSummary(analysisId, summaryScope)
      .then(setSummary)
      .catch(() => undefined);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [analysisId, doneKey, summaryScope, summaryRev]);

  const ownResult = result && result.file_id === selectedId ? result : null;
  const preview = useDraftPreview<ColocResult>({
    analysisId,
    fileId: selectedId,
    draft,
    saved,
    hasResult: Boolean(selected?.analyzed || ownResult),
    enabled: Boolean(selected),
  });
  const ownPreview =
    preview.active && preview.preview && (!preview.preview.file_id || preview.preview.file_id === selectedId)
      ? preview.preview
      : null;
  const shown = ownPreview ?? ownResult;
  const isPreview = Boolean(ownPreview);
  const umPerPx = shown?.um_per_px ?? null;
  const displayUseUm = plotStyle.distance_unit !== "px" && Boolean(umPerPx && umPerPx > 0);
  const effectiveLenUnit: "um" | "px" = fixedLenUnit === "um" && umPerPx && umPerPx > 0 ? "um" : "px";
  const fixedLenNum = Number(fixedLenValue);
  const fixedLenPx =
    fixedLenEnabled && Number.isFinite(fixedLenNum) && fixedLenNum > 0
      ? effectiveLenUnit === "um" && umPerPx && umPerPx > 0
        ? fixedLenNum / umPerPx
        : fixedLenNum
      : null;

  const channels = useMemo<ChannelBrief[]>(() => {
    if (shown?.channels?.length) return shown.channels;
    return selected?.channels ?? [];
  }, [shown, selected]);

  const channelUrls = useMemo(() => {
    if (!selected) return [];
    return channels.map((ch) => analysisImageUrl(analysisId, selected.file_id, selected.analyzed_at, { channel: ch.index }));
  }, [analysisId, selected, channels]);

  const grays = useMultiGrayImages(channelUrls);
  const ready = grays.length > 0 && grays.some(Boolean);

  // Initialize visibility for newly seen channels (hide brightfield by default)
  useEffect(() => {
    setChannelViews((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const ch of channels) {
        if (!next[ch.index]) {
          next[ch.index] = { ...DEFAULT_LEVELS, visible: !isBrightfield(ch) };
          changed = true;
        }
      }
      return changed ? next : prev;
    });
    if (!autoModeTouchedRef.current && channels.length > 0) {
      setAutoRoiMode(channels.some(isNuclearChannel) ? "cell_expand" : "signal");
    }
  }, [channels]);

  const currentRegion = useMemo(() => {
    if (!shown) return null;
    if (activeRoiId && shown.roi_results?.[activeRoiId]) return shown.roi_results[activeRoiId];
    return shown.global;
  }, [shown, activeRoiId]);

  // Draw multi-channel composite + optional colocalization mask on canvas
  useLayoutEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !ready) return;
    const layers = channels
      .map((ch, idx) => {
        const gray = grays[idx];
        if (!gray) return null;
        const v = channelViews[ch.index] ?? { ...DEFAULT_LEVELS, visible: !isBrightfield(ch) };
        const col = ch.color?.length >= 3 && Math.max(...ch.color) > 0 ? ch.color.slice(0, 3) : [255, 255, 255];
        return { gray, color: col, levels: v, visible: v.visible };
      })
      .filter((x): x is NonNullable<typeof x> => Boolean(x));

    if (!layers.length) return;
    drawLayers(canvas, layers);

    if (showColocMask && shown && currentRegion?.thresholds && currentRegion.cytofluorogram) {
      const ca = shown.channel_a;
      const cb = shown.channel_b;
      const gA = grays[ca];
      const gB = grays[cb];
      const ta = currentRegion.thresholds.ta;
      const tb = currentRegion.thresholds.tb;
      const { a_min, a_max, b_min, b_max } = currentRegion.cytofluorogram;
      if (gA && gB && ta !== null && tb !== null && gA.w === canvas.width && gA.h === canvas.height) {
        const ta8 = ((ta - a_min) / Math.max(1e-6, a_max - a_min)) * 255;
        const tb8 = ((tb - b_min) / Math.max(1e-6, b_max - b_min)) * 255;
        const ctx = canvas.getContext("2d");
        if (ctx) {
          const imgData = ctx.getImageData(0, 0, canvas.width, canvas.height);
          const px = imgData.data;
          const dA = gA.data;
          const dB = gB.data;
          for (let i = 0, j = 0; i < dA.length; i++, j += 4) {
            if (dA[i] > ta8 && dB[i] > tb8) {
              px[j] = 255;
              px[j + 1] = 255;
              px[j + 2] = 255;
            }
          }
          ctx.putImageData(imgData, 0, 0);
        }
      }
    }
  }, [ready, channels, grays, channelViews, showColocMask, shown, currentRegion]);

  // --- persistence helpers --------------------------------------------------------------------

  async function saveAnnotations(patch: { lines?: ColocLine[]; rois?: ColocRoi[]; plot_style?: Partial<ColocPlotStyle> }) {
    const targetId = selectedId;
    if (!targetId) return;
    try {
      setError(null);
      const resp = await patchAnalysisResult(analysisId, targetId, patch);
      if (resp.result && selectedIdRef.current === targetId) {
        setResult(resp.result);
        setPlotStyle({ ...COLOC_PLOT_STYLE_DEFAULTS, ...(resp.result.plot_style ?? {}) });
      }
      if (preview.active) preview.refresh();
      if (patch.rois !== undefined) setSummaryRev((v) => v + 1);
      await load();
    } catch (err) {
      setError(detailMessage(err, lang));
    }
  }

  async function handleAutoRois(target: "this" | "all") {
    if (target === "this" && !selectedId) return;
    const targetId = selectedId;
    setBusyAction(`auto-roi:${target}`);
    setError(null);
    try {
      const resp = await autoColocRois(analysisId, {
        mode: autoRoiMode,
        seed_channel: autoSeedChannel,
        threshold_method: autoThreshMethod,
        threshold_factor: autoThreshFactor,
        expand_px: autoExpandPx,
        split_touching: autoSplitTouching,
        exclude_border: autoExcludeBorder,
        double_positive_only: autoDoublePosOnly,
        replace: "auto",
        file_ids: target === "this" && targetId ? [targetId] : null,
        selected_file_id: targetId,
      });
      if (resp.selected_result && selectedIdRef.current === targetId) {
        setResult(resp.selected_result);
        setActiveRoiId(resp.selected_result.rois?.[0]?.id ?? null);
      }
      if (resp.total_rois > 0) {
        setSummaryScope("roi");
      }
      setTab("jacop");
      if (preview.active) preview.refresh();
      setSummaryRev((v) => v + 1);
      await load();
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleClearAutoRois(mode: "clear_auto" | "clear_all", target: "this" | "all") {
    if (target === "this" && !selectedId) return;
    const targetId = selectedId;
    setBusyAction(`clear-roi:${mode}:${target}`);
    setError(null);
    try {
      const resp = await autoColocRois(analysisId, {
        mode,
        file_ids: target === "this" && targetId ? [targetId] : null,
        selected_file_id: targetId,
      });
      if (resp.selected_result && selectedIdRef.current === targetId) {
        setResult(resp.selected_result);
        const stillExists = resp.selected_result.rois?.some((r) => r.id === activeRoiId);
        if (!stillExists) setActiveRoiId(null);
      }
      if (preview.active) preview.refresh();
      setSummaryRev((v) => v + 1);
      await load();
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusyAction(null);
    }
  }

  async function applyAll() {
    if (!draft) return;
    setError(null);
    await updateAnalysis(analysisId, { params: draft });
    await runAnalysis(analysisId);
    await load();
  }

  async function applyImage() {
    if (!selectedId || !draft) return;
    setError(null);
    await patchAnalysisResult(analysisId, selectedId, { params: draft as unknown as Record<string, unknown> });
    await load();
  }

  // --- interactive image coordinate drawing ---------------------------------------------------

  const imgW = shown?.width ?? selected?.width ?? grays.find(Boolean)?.w ?? 512;
  const imgH = shown?.height ?? selected?.height ?? grays.find(Boolean)?.h ?? 512;

  function clientToImage(clientX: number, clientY: number): [number, number] | null {
    const svg = svgOverlayRef.current;
    if (!svg) return null;
    const rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    const x = Math.max(0, Math.min(imgW - 1, ((clientX - rect.left) / rect.width) * imgW));
    const y = Math.max(0, Math.min(imgH - 1, ((clientY - rect.top) / rect.height) * imgH));
    return [Number(x.toFixed(1)), Number(y.toFixed(1))];
  }

  const savedLines = useMemo(() => shown?.lines ?? [], [shown]);
  const savedRois = useMemo(() => shown?.rois ?? [], [shown]);

  const activeLine = useMemo(() => savedLines.find((l) => l.id === activeLineId) ?? savedLines[0] ?? null, [savedLines, activeLineId]);
  const activeProfile = useMemo(() => {
    if (!shown || !activeLine) return null;
    return shown.line_profiles?.[activeLine.id] ?? null;
  }, [shown, activeLine]);

  function commitLine(points: [number, number][]) {
    if (points.length < 2) return;
    const line: ColocLine = {
      id: nextId("line"),
      name: `L${savedLines.length + 1}`,
      points,
      line_width: draft?.line_width ?? 3,
      scale: draft?.profile_scale ?? "raw",
      smooth: 1.0,
      channels: draft?.profile_channels ?? null,
    };
    const next = [...savedLines, line];
    setActiveLineId(line.id);
    setTab("profile");
    setDrawTool("pan");
    void saveAnnotations({ lines: next });
  }

  function formatSegmentLen(pts: number[][]): string {
    if (pts.length < 2) return "";
    let px = 0;
    for (let i = 1; i < pts.length; i += 1) {
      px += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]);
    }
    if (displayUseUm && umPerPx && umPerPx > 0) return `${(px * umPerPx).toFixed(1)} µm`;
    return `${Math.round(px)} px`;
  }

  function applyFixedLengthToActiveLine(overrideLenPx?: number) {
    if (!activeLine || activeLine.points.length < 2) return;
    const targetPx = overrideLenPx ?? fixedLenPx;
    if (!targetPx || targetPx <= 0) return;
    const pts = activeLine.points as [number, number][];
    const p0 = pts[0];
    const p1 = pts[pts.length - 1];
    const midX = (p0[0] + p1[0]) / 2;
    const midY = (p0[1] + p1[1]) / 2;
    const dx = p1[0] - p0[0];
    const dy = lockHorizontal ? 0 : p1[1] - p0[1];
    const dist = Math.hypot(dx, dy);
    const ux = dist > 1e-4 ? dx / dist : 1;
    const uy = dist > 1e-4 ? dy / dist : 0;
    const maxX = Math.max(0, imgW - 1);
    const maxY = Math.max(0, imgH - 1);
    const spanX = Math.abs(ux) > 1e-6 ? maxX / Math.abs(ux) : Infinity;
    const spanY = Math.abs(uy) > 1e-6 ? maxY / Math.abs(uy) : Infinity;
    const clampedPx = Math.min(targetPx, spanX, spanY);
    const half = clampedPx / 2;
    const raw: [number, number][] = [
      [midX - ux * half, midY - uy * half],
      [midX + ux * half, midY + uy * half],
    ];
    const fitPts = translatePointsInBounds(raw, 0, 0, imgW, imgH);
    const nextLines = savedLines.map((l) => (l.id === activeLine.id ? { ...l, points: fitPts } : l));
    void saveAnnotations({ lines: nextLines });
  }

  async function handleAutoLineThis() {
    if (!selectedId) return;
    const targetId = selectedId;
    setBusyAction("auto-this");
    setError(null);
    try {
      const lenNum = Number(fixedLenValue);
      const lenValid = fixedLenEnabled && Number.isFinite(lenNum) && lenNum > 0;
      const resp = await batchColocLines(analysisId, {
        mode: "auto_per_image",
        file_ids: [targetId],
        selected_file_id: targetId,
        length_um: lenValid && effectiveLenUnit === "um" ? lenNum : null,
        length_px: lenValid && effectiveLenUnit === "px" ? lenNum : null,
        angle_deg: 0,
        line_width: activeLine?.line_width ?? draft?.line_width ?? 3,
        scale: activeLine?.scale ?? draft?.profile_scale ?? "raw",
        smooth: activeLine?.smooth ?? 1.0,
        replace: savedLines.length === 0,
      });
      if (resp.selected_result && selectedIdRef.current === targetId) {
        setResult(resp.selected_result);
        const added = resp.selected_result.lines?.at(-1);
        if (added) setActiveLineId(added.id);
      }
      setTab("profile");
      if (preview.active) preview.refresh();
      await load();
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleBatchLines(mode: "auto_per_image" | "copy_to_all") {
    if (!selectedId) return;
    const targetId = selectedId;
    setBusyAction(`batch:${mode}`);
    setError(null);
    try {
      const lenNum = Number(fixedLenValue);
      const lenValid = fixedLenEnabled && Number.isFinite(lenNum) && lenNum > 0;
      const resp = await batchColocLines(analysisId, {
        mode,
        source_file_id: mode === "copy_to_all" ? targetId : null,
        line_id: mode === "copy_to_all" ? (activeLine?.id ?? null) : null,
        selected_file_id: targetId,
        length_um: lenValid && effectiveLenUnit === "um" ? lenNum : null,
        length_px: lenValid && effectiveLenUnit === "px" ? lenNum : null,
        angle_deg: 0,
        line_width: activeLine?.line_width ?? draft?.line_width ?? 3,
        scale: activeLine?.scale ?? draft?.profile_scale ?? "raw",
        smooth: activeLine?.smooth ?? 1.0,
        replace: true,
      });
      if (resp.selected_result && selectedIdRef.current === targetId) {
        setResult(resp.selected_result);
        setActiveLineId(resp.selected_result.lines?.[0]?.id ?? null);
      }
      setTab("profile");
      if (preview.active) preview.refresh();
      await load();
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusyAction(null);
    }
  }

  function commitRoi(type: "rect" | "ellipse" | "polygon", points: [number, number][]) {
    if ((type === "polygon" && points.length < 3) || (type !== "polygon" && points.length < 2)) return;
    const roi: ColocRoi = {
      id: nextId("roi"),
      name: `ROI ${savedRois.length + 1}`,
      type,
      points,
    };
    const next = [...savedRois, roi];
    setActiveRoiId(roi.id);
    setTab("jacop");
    setDrawTool("pan");
    void saveAnnotations({ rois: next });
  }

  function onOverlayPointerDown(e: React.PointerEvent<SVGSVGElement>) {
    if (drawTool === "pan" || e.button !== 0) return;
    e.stopPropagation();
    const pt = clientToImage(e.clientX, e.clientY);
    if (!pt) return;
    if (drawTool === "polyline" || drawTool === "polygon") {
      setPolyPts((prev) => [...prev, pt]);
      return;
    }
    e.currentTarget.setPointerCapture(e.pointerId);
    const initEnd =
      drawTool === "line" ? constrainLineEnd(pt, [pt[0] + 1, pt[1]], fixedLenPx, lockHorizontal, imgW, imgH) : pt;
    setDragShape({ start: pt, cur: fixedLenPx && drawTool === "line" ? initEnd : pt });
  }

  function onOverlayPointerMove(e: React.PointerEvent<SVGSVGElement>) {
    if (dragLineMove) {
      e.stopPropagation();
      const pt = clientToImage(e.clientX, e.clientY);
      if (pt) {
        const curPoints = translatePointsInBounds(
          dragLineMove.origPoints,
          pt[0] - dragLineMove.origin[0],
          pt[1] - dragLineMove.origin[1],
          imgW,
          imgH,
        );
        setDragLineMove({ ...dragLineMove, curPoints });
      }
      return;
    }
    if (dragEndpoint) {
      e.stopPropagation();
      const pt = clientToImage(e.clientX, e.clientY);
      if (pt) {
        const targetLine = savedLines.find((l) => l.id === dragEndpoint.lineId);
        let constrained = pt;
        if (targetLine && targetLine.points.length === 2) {
          const anchorIdx = dragEndpoint.idx === 0 ? 1 : 0;
          const anchor = targetLine.points[anchorIdx] as [number, number];
          constrained = constrainLineEnd(anchor, pt, fixedLenPx, lockHorizontal, imgW, imgH);
        }
        setDragEndpoint({ ...dragEndpoint, pt: constrained });
      }
      return;
    }
    if (!dragShape) return;
    e.stopPropagation();
    const pt = clientToImage(e.clientX, e.clientY);
    if (pt) {
      const nextCur =
        drawTool === "line" ? constrainLineEnd(dragShape.start, pt, fixedLenPx, lockHorizontal, imgW, imgH) : pt;
      setDragShape({ ...dragShape, cur: nextCur });
    }
  }

  function onOverlayPointerUp(e: React.PointerEvent<SVGSVGElement>) {
    if (dragLineMove) {
      e.stopPropagation();
      const { lineId, curPoints } = dragLineMove;
      setDragLineMove(null);
      const nextLines = savedLines.map((l) => (l.id === lineId ? { ...l, points: curPoints } : l));
      void saveAnnotations({ lines: nextLines });
      return;
    }
    if (dragEndpoint) {
      e.stopPropagation();
      const targetLine = savedLines.find((l) => l.id === dragEndpoint.lineId);
      const finalPt = dragEndpoint.pt;
      setDragEndpoint(null);
      if (targetLine) {
        const pts = targetLine.points.map((p, idx) => (idx === dragEndpoint.idx ? finalPt : p));
        const nextLines = savedLines.map((l) => (l.id === targetLine.id ? { ...l, points: pts } : l));
        void saveAnnotations({ lines: nextLines });
      }
      return;
    }
    if (!dragShape) return;
    e.stopPropagation();
    const { start, cur } = dragShape;
    setDragShape(null);
    if (Math.hypot(cur[0] - start[0], cur[1] - start[1]) < 3) return;
    if (drawTool === "line") commitLine([start, cur]);
    else if (drawTool === "rect") commitRoi("rect", [start, cur]);
    else if (drawTool === "ellipse") commitRoi("ellipse", [start, cur]);
  }

  function finishPoly() {
    if (drawTool === "polyline" && polyPts.length >= 2) commitLine(polyPts);
    else if (drawTool === "polygon" && polyPts.length >= 3) commitRoi("polygon", polyPts);
    setPolyPts([]);
  }

  // --- exports & clipboard --------------------------------------------------------------------

  function showCopied(label: string) {
    setCopiedMsg(label);
    window.setTimeout(() => setCopiedMsg((cur) => (cur === label ? null : cur)), 2000);
  }

  async function handleExportFigure(chart: ColocChartKind, customFmt?: ColocFigureFormat) {
    const useFmt = customFmt ?? figFormat;
    setBusyAction(`fig:${chart}`);
    setError(null);
    try {
      await exportColocFigure(analysisId, {
        chart,
        format: useFmt,
        file_id: selectedId,
        line_id: activeLine?.id ?? null,
        roi_id: activeRoiId,
        metric: groupMetric,
        style: plotStyle,
        scope: summaryScope,
      });
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleTable(
    kind: "line_profile" | "group_column" | "summary" | "ccf" | "cytofluorogram",
    mode: "copy" | "download",
    key: string,
  ) {
    setBusyAction(`tbl:${key}`);
    setError(null);
    try {
      const { text, blob, filename } = await fetchColocTable(analysisId, {
        kind,
        file_id: selectedId,
        line_id: activeLine?.id ?? null,
        roi_id: activeRoiId,
        metric: groupMetric,
        format: mode === "copy" ? "tsv" : "csv",
        distance_unit: plotStyle.distance_unit,
        scope: summaryScope,
      });
      if (mode === "copy") {
        await navigator.clipboard.writeText(text);
        showCopied(key);
      } else {
        triggerBlobDownload(blob, filename);
      }
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleRandomization() {
    if (!selectedId) return;
    setBusyAction("rand");
    setError(null);
    try {
      await runCostesRandomization(analysisId, {
        file_id: selectedId,
        roi_id: activeRoiId,
        iterations: draft?.costes_rand_iterations ?? 100,
        psf_px: draft?.psf_px ?? 3,
      });
      const updated = await getAnalysisResult<ColocResult>(analysisId, selectedId);
      if (updated) setResult(updated);
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleExportZip() {
    setBusyAction("zip");
    try {
      await exportAnalysis(analysisId);
      await refreshJobs();
      nav("/jobs");
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusyAction(null);
    }
  }

  async function commitGroupRename(oldGroup: string) {
    const nextName = groupDraftName.trim();
    setRenamingGroup(null);
    if (!nextName || nextName === oldGroup) return;
    const map: Record<string, string> = {};
    for (const f of files) {
      if (f.group === oldGroup) map[f.file_id] = nextName;
    }
    await updateAnalysis(analysisId, { groups: map });
    await load();
  }

  // --- derived helpers ------------------------------------------------------------------------

  const grouped = useMemo(() => {
    const out = new Map<string, AnalysisFile[]>();
    for (const f of files) out.set(f.group, [...(out.get(f.group) ?? []), f]);
    return [...out.entries()];
  }, [files]);

  const setParam = (patch: Partial<ColocParams>) => setDraft((d) => (d ? { ...d, ...patch } : d));
  const setStyle = (patch: Partial<ColocPlotStyle>) => setPlotStyle((s) => ({ ...s, ...patch }));

  const chAIdx = shown?.channel_a ?? draft?.channel_a ?? 0;
  const chBIdx = shown?.channel_b ?? draft?.channel_b ?? Math.min(1, Math.max(0, channels.length - 1));
  const chAMeta = channels.find((c) => c.index === chAIdx) ?? { index: chAIdx, name: `C${chAIdx + 1}`, color: [0, 255, 0] };
  const chBMeta = channels.find((c) => c.index === chBIdx) ?? { index: chBIdx, name: `C${chBIdx + 1}`, color: [255, 0, 0] };

  const m = currentRegion?.metrics;
  const thr = currentRegion?.thresholds;

  const icqStatus = (icq: number | null | undefined) => {
    if (icq === null || icq === undefined) return null;
    if (icq > 0.05) return t(lang, "colocIcqDependent");
    if (icq < -0.05) return t(lang, "colocIcqSegregated");
    return t(lang, "colocIcqRandom");
  };

  const tabBtn = (active: boolean) =>
    `flex-1 rounded-lg px-2 py-1.5 text-xs font-medium transition-colors ${active ? "bg-[var(--bg-elev)] text-[var(--accent)] shadow-sm" : "text-[var(--text-dim)] hover:text-[var(--text)]"}`;

  const toolBtn = (active: boolean) =>
    `inline-flex h-7 items-center gap-1 rounded-lg px-2 text-xs transition-colors ${active ? "bg-sky-400 text-slate-950 font-medium" : "hover:bg-white/10"}`;

  const displayPanel = (ch: ChannelBrief, idx: number) => {
    const v = channelViews[ch.index] ?? { ...DEFAULT_LEVELS, visible: !isBrightfield(ch) };
    const gray = grays[idx];
    const auto = gray ? levelRange(gray, { ...v, mode: "auto" }) : [0, 255];
    const black = v.mode === "auto" ? auto[0] : v.black;
    const white = v.mode === "auto" ? auto[1] : v.white;
    const col = ch.color?.length >= 3 && Math.max(...ch.color) > 0 ? ch.color.slice(0, 3) : [255, 255, 255];
    const patch = (p: Partial<ChannelView>) =>
      setChannelViews((prev) => ({ ...prev, [ch.index]: { ...v, black, white, ...p, mode: "manual" } }));
    return (
      <div key={ch.index} className="grid gap-1">
        <div className="flex items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => setChannelViews((prev) => ({ ...prev, [ch.index]: { ...v, visible: !v.visible } }))}
            className="inline-flex items-center gap-1.5"
            aria-pressed={v.visible}
          >
            {v.visible ? <Eye size={13} /> : <EyeSlash size={13} />}
            <span className="h-2.5 w-2.5 rounded-sm" style={{ background: `rgb(${col.join(",")})` }} />
            <span className="max-w-[6.5rem] truncate">{ch.name}</span>
          </button>
          <button
            type="button"
            onClick={() => setChannelViews((prev) => ({ ...prev, [ch.index]: { ...v, mode: "auto" } }))}
            className={`rounded-md px-1.5 py-0.5 ${v.mode === "auto" ? "bg-sky-400 text-slate-950" : "hover:bg-white/10"}`}
          >
            {t(lang, "autoContrast")}
          </button>
        </div>
        {(
          [
            ["blackPoint", black, 0, 254, (n: number) => patch({ black: Math.min(n, white - 1) })],
            ["whitePoint", white, 1, 255, (n: number) => patch({ white: Math.max(n, black + 1) })],
          ] as const
        ).map(([lbl, value, min, max, onChange]) => (
          <label key={lbl} className="grid grid-cols-[2.4rem_minmax(0,1fr)_1.8rem] items-center gap-1.5">
            <span className="text-white/60">{t(lang, lbl)}</span>
            <input type="range" min={min} max={max} value={value} onChange={(e) => onChange(Number(e.target.value))} className="stage-zoom-slider" />
            <span className="text-right font-mono tabular-nums">{value}</span>
          </label>
        ))}
      </div>
    );
  };

  return (
    <Shell dense>
      <div className="grid min-h-[calc(100dvh-3.35rem)] grid-cols-1 lg:h-[calc(100dvh-3.35rem)] lg:min-h-0 lg:grid-cols-[256px_minmax(0,1fr)_470px]">
        {/* Left sidebar: images & groups */}
        <Glass as="aside" shape="panel" className="flex min-h-0 flex-col border-b lg:border-b-0 lg:border-r">
          <div className="border-b border-[var(--line)] px-3 py-3">
            <nav className="flex items-center gap-1 text-xs text-[var(--text-dim)]">
              <Link to="/analysis" className="hover:text-[var(--text)]">
                {t(lang, "analysisTitle")}
              </Link>
              <span>/</span>
              <Link to="/analysis/coloc" className="hover:text-[var(--text)]">
                {t(lang, "colocAssay")}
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
              {t(lang, "colocAssay")} · {files.length} {t(lang, "nFiles")}
            </p>
            {busy && (
              <div className="mt-2 px-1">
                <p className="flex items-center gap-1.5 text-xs text-[var(--accent)]">
                  <SpinnerGap size={12} className="animate-spin" /> {t(lang, "analyzing")} {Math.round((info?.progress ?? 0) * 100)}%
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
                <div className="flex items-center gap-1.5 px-3 pb-1 pt-2.5 text-xs font-semibold text-[var(--text-dim)]">
                  <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: GROUP_COLORS[gi % GROUP_COLORS.length] }} />
                  {renamingGroup === group ? (
                    <input
                      autoFocus
                      value={groupDraftName}
                      onChange={(e) => setGroupDraftName(e.target.value)}
                      onBlur={() => void commitGroupRename(group)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") void commitGroupRename(group);
                        if (e.key === "Escape") setRenamingGroup(null);
                      }}
                      className="h-6 min-w-0 flex-1 rounded border border-[var(--accent)] bg-[var(--bg)] px-1.5 text-xs text-[var(--text)]"
                    />
                  ) : (
                    <>
                      <span className="min-w-0 flex-1 truncate">{group}</span>
                      <button
                        type="button"
                        title={t(lang, "colocRenameGroup")}
                        onClick={() => {
                          setRenamingGroup(group);
                          setGroupDraftName(group);
                        }}
                        className="rounded p-0.5 hover:bg-[var(--bg)] hover:text-[var(--text)]"
                      >
                        <PencilSimple size={12} />
                      </button>
                    </>
                  )}
                </div>
                <ul>
                  {list.map((f) => (
                    <li key={f.file_id}>
                      <button
                        type="button"
                        onClick={() => setSelectedId(f.file_id)}
                        className={`flex w-full items-center gap-2 px-3 py-1.5 text-left text-sm ${
                          f.file_id === selectedId ? "bg-[var(--accent-soft)] text-[var(--accent)]" : "hover:bg-[var(--bg)]"
                        }`}
                      >
                        <span className="min-w-0 flex-1 truncate">{f.name}</span>
                        {f.error ? (
                          <WarningCircle size={14} className="shrink-0 text-[var(--danger)]" />
                        ) : f.coloc ? (
                          <span
                            className="shrink-0 font-mono text-2xs text-[var(--text-dim)]"
                            title={
                              (f.roi_count ?? 0) > 0 && f.roi_mean_pearson_r != null
                                ? `Whole r=${fmt(f.coloc.pearson_r, 3)} · Cell mean r=${fmt(f.roi_mean_pearson_r, 3)}`
                                : undefined
                            }
                          >
                            {(f.roi_count ?? 0) > 0 && f.roi_mean_pearson_r != null
                              ? `r̄=${fmt(f.roi_mean_pearson_r, 2)}`
                              : `r=${fmt(f.coloc.pearson_r, 2)}`}
                            {(f.line_count ?? 0) > 0 ? ` · ${f.line_count}L` : ""}
                            {(f.roi_count ?? 0) > 0 ? ` · ${f.roi_count}R` : ""}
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
          <p className="border-t border-[var(--line)] px-3 py-2 text-xs leading-4 text-[var(--text-dim)]">{t(lang, "colocDrawHint")}</p>
        </Glass>

        {/* Center stage: multi-channel canvas + interactive drawing */}
        <main className="relative flex min-h-[460px] flex-col bg-[var(--well)]">
          {error && <p className="m-3 rounded-lg bg-black/75 px-3 py-2 text-xs text-red-400">{error}</p>}
          <ZoomStage
            src={null}
            alt={selected?.name ?? ""}
            mediaReady={ready}
            mediaLoading={Boolean(selected) && !ready}
            toolbarExtra={
              <div className="flex flex-wrap items-center gap-1">
                {(
                  [
                    ["pan", ArrowsOutCardinal, "colocToolPan"],
                    ["line", LineSegment, "colocToolLine"],
                    ["polyline", LineSegments, "colocToolPolyline"],
                    ["rect", Rectangle, "colocToolRect"],
                    ["ellipse", Circle, "colocToolEllipse"],
                    ["polygon", Polygon, "colocToolPolygon"],
                  ] as const
                ).map(([toolKey, Icon, labelKey]) => (
                  <button
                    key={toolKey}
                    type="button"
                    onClick={() => {
                      setPolyPts([]);
                      setDragShape(null);
                      setDrawTool(toolKey);
                    }}
                    className={toolBtn(drawTool === toolKey)}
                    title={t(lang, labelKey)}
                  >
                    <Icon size={13} />
                    <span className="hidden sm:inline">{t(lang, labelKey)}</span>
                  </button>
                ))}
                {(drawTool === "polyline" || drawTool === "polygon") && polyPts.length >= 2 && (
                  <>
                    <button type="button" onClick={finishPoly} className="rounded-lg bg-emerald-500 px-2 py-1 text-xs font-medium text-slate-950">
                      {t(lang, "colocFinishPoly")} ({polyPts.length})
                    </button>
                    <button type="button" onClick={() => setPolyPts([])} className="rounded-lg bg-white/15 px-2 py-1 text-xs text-white">
                      {t(lang, "colocCancelPoly")}
                    </button>
                  </>
                )}
                <span className="mx-0.5 h-4 w-px bg-white/15" />
                <button
                  type="button"
                  onClick={() => setShowColocMask((v) => !v)}
                  className={toolBtn(showColocMask)}
                  aria-pressed={showColocMask}
                >
                  <Sparkle size={13} />
                  <span>{t(lang, "colocMaskOverlay")}</span>
                </button>
              </div>
            }
            media={<canvas ref={canvasRef} role="img" aria-label={selected?.name ?? ""} className="block max-h-none max-w-none" />}
            mediaOverlay={
              ready ? (
                <svg
                  ref={svgOverlayRef}
                  viewBox={`0 0 ${imgW} ${imgH}`}
                  data-no-pan={drawTool !== "pan" ? "true" : undefined}
                  onPointerDown={onOverlayPointerDown}
                  onPointerMove={onOverlayPointerMove}
                  onPointerUp={onOverlayPointerUp}
                  onDoubleClick={(e) => {
                    if (drawTool === "polyline" || drawTool === "polygon") {
                      e.stopPropagation();
                      finishPoly();
                    }
                  }}
                  className={`absolute inset-0 h-full w-full ${drawTool !== "pan" ? "pointer-events-auto cursor-crosshair" : "pointer-events-none"}`}
                >
                  {drawTool !== "pan" && <rect x={0} y={0} width={imgW} height={imgH} fill="transparent" />}
                  {/* Saved ROIs */}
                  {savedRois.map((roi) => {
                    const active = roi.id === activeRoiId;
                    const stroke = active ? "#38bdf8" : "rgba(56,189,248,0.58)";
                    const fill = active ? "rgba(56,189,248,0.18)" : "rgba(56,189,248,0.06)";
                    const baseSw = Math.max(1.5, imgW / 450);
                    const sw = active ? baseSw * 1.4 : baseSw;
                    const labelFs = savedRois.length > 15 ? Math.max(9, imgW / 75) : Math.max(11, imgW / 55);
                    const roiR = shown?.roi_results?.[roi.id]?.metrics?.pearson_r;
                    const selectProps =
                      drawTool === "pan"
                        ? {
                            "data-no-pan": "true" as const,
                            className: "pointer-events-auto cursor-pointer",
                            onClick: (e: React.MouseEvent<SVGGElement>) => {
                              e.stopPropagation();
                              setActiveRoiId(roi.id);
                              setTab("jacop");
                            },
                          }
                        : {};
                    if (roi.type === "rect" && roi.points.length >= 2) {
                      const x = Math.min(roi.points[0][0], roi.points[1][0]);
                      const y = Math.min(roi.points[0][1], roi.points[1][1]);
                      const rw = Math.abs(roi.points[1][0] - roi.points[0][0]);
                      const rh = Math.abs(roi.points[1][1] - roi.points[0][1]);
                      return (
                        <g key={roi.id} {...selectProps}>
                          <title>{`${roi.name}${roiR !== null && roiR !== undefined ? ` (r=${fmt(roiR, 3)})` : ""}`}</title>
                          <rect x={x} y={y} width={rw} height={rh} fill={fill} stroke={stroke} strokeWidth={sw} />
                          <text x={x + 4} y={Math.max(14, y - 4)} fontSize={labelFs} fill="#38bdf8" fontWeight={700}>
                            {roi.name}
                          </text>
                        </g>
                      );
                    }
                    if (roi.type === "ellipse" && roi.points.length >= 2) {
                      const cx = (roi.points[0][0] + roi.points[1][0]) / 2;
                      const cy = (roi.points[0][1] + roi.points[1][1]) / 2;
                      const rx = Math.abs(roi.points[1][0] - roi.points[0][0]) / 2;
                      const ry = Math.abs(roi.points[1][1] - roi.points[0][1]) / 2;
                      return (
                        <g key={roi.id} {...selectProps}>
                          <title>{`${roi.name}${roiR !== null && roiR !== undefined ? ` (r=${fmt(roiR, 3)})` : ""}`}</title>
                          <ellipse cx={cx} cy={cy} rx={rx} ry={ry} fill={fill} stroke={stroke} strokeWidth={sw} />
                          <text x={cx - rx + 4} y={Math.max(14, cy - ry - 4)} fontSize={labelFs} fill="#38bdf8" fontWeight={700}>
                            {roi.name}
                          </text>
                        </g>
                      );
                    }
                    if (roi.type === "polygon" && roi.points.length >= 3) {
                      const ringPath = (pts: number[][]) =>
                        `M${pts.map((p) => `${p[0]},${p[1]}`).join(" L")} Z`;
                      const hasHoles = Boolean(roi.holes && roi.holes.length > 0);
                      const pathD = hasHoles
                        ? [ringPath(roi.points), ...(roi.holes ?? []).filter((h) => h.length >= 3).map(ringPath)].join(" ")
                        : "";
                      const ptsStr = roi.points.map((p) => `${p[0]},${p[1]}`).join(" ");
                      return (
                        <g key={roi.id} {...selectProps}>
                          <title>{`${roi.name}${roiR !== null && roiR !== undefined ? ` (r=${fmt(roiR, 3)})` : ""}`}</title>
                          {hasHoles ? (
                            <path d={pathD} fill={fill} fillRule="evenodd" stroke={stroke} strokeWidth={sw} />
                          ) : (
                            <polygon points={ptsStr} fill={fill} stroke={stroke} strokeWidth={sw} />
                          )}
                          <text x={roi.points[0][0] + 4} y={Math.max(14, roi.points[0][1] - 4)} fontSize={labelFs} fill="#38bdf8" fontWeight={700}>
                            {roi.name}
                          </text>
                        </g>
                      );
                    }
                    return null;
                  })}

                  {/* Saved Lines + whole-line drag + draggable endpoints */}
                  {savedLines.map((line) => {
                    const active = line.id === activeLine?.id;
                    const pts =
                      dragLineMove && dragLineMove.lineId === line.id
                        ? dragLineMove.curPoints
                        : line.points.map((p, idx) =>
                            dragEndpoint && dragEndpoint.lineId === line.id && dragEndpoint.idx === idx ? dragEndpoint.pt : (p as [number, number]),
                          );
                    const sw = Math.max(1.8, imgW / 400);
                    const ptsStr = pts.map((p) => `${p[0]},${p[1]}`).join(" ");
                    const isMovingThis =
                      (dragLineMove && dragLineMove.lineId === line.id) || (dragEndpoint && dragEndpoint.lineId === line.id);
                    const lenLabel = formatSegmentLen(pts);
                    return (
                      <g key={line.id}>
                        <polyline points={ptsStr} fill="none" stroke={active ? "#facc15" : "rgba(250,204,21,0.7)"} strokeWidth={sw} />
                        {drawTool === "pan" && (
                          <polyline
                            points={ptsStr}
                            fill="none"
                            stroke="transparent"
                            strokeWidth={Math.max(12, imgW / 48)}
                            data-no-pan="true"
                            className="pointer-events-auto cursor-move"
                            onPointerDown={(e) => {
                              if (e.button !== 0) return;
                              e.stopPropagation();
                              const pt = clientToImage(e.clientX, e.clientY);
                              if (!pt) return;
                              setActiveLineId(line.id);
                              svgOverlayRef.current?.setPointerCapture(e.pointerId);
                              const orig = line.points.map((p) => [p[0], p[1]] as [number, number]);
                              setDragLineMove({ lineId: line.id, origin: pt, origPoints: orig, curPoints: orig });
                            }}
                          />
                        )}
                        {pts[0] && (
                          <text x={pts[0][0] + 5} y={Math.max(14, pts[0][1] - 5)} fontSize={Math.max(12, imgW / 50)} fill="#facc15" fontWeight={700}>
                            {line.name}
                            {isMovingThis && lenLabel ? ` (${lenLabel})` : ""}
                          </text>
                        )}
                        {drawTool === "pan" &&
                          active &&
                          pts.map((p, idx) => (
                            <circle
                              key={idx}
                              cx={p[0]}
                              cy={p[1]}
                              r={Math.max(4, imgW / 160)}
                              fill="#facc15"
                              stroke="#000000"
                              strokeWidth={Math.max(1, imgW / 600)}
                              data-no-pan="true"
                              className="pointer-events-auto cursor-grab"
                              onPointerDown={(e) => {
                                e.stopPropagation();
                                svgOverlayRef.current?.setPointerCapture(e.pointerId);
                                setDragEndpoint({ lineId: line.id, idx, pt: [p[0], p[1]] });
                              }}
                            />
                          ))}
                      </g>
                    );
                  })}

                  {/* In-progress drag preview */}
                  {dragShape && (
                    <g pointerEvents="none">
                      {drawTool === "line" && (
                        <>
                          <line
                            x1={dragShape.start[0]}
                            y1={dragShape.start[1]}
                            x2={dragShape.cur[0]}
                            y2={dragShape.cur[1]}
                            stroke="#facc15"
                            strokeWidth={Math.max(2, imgW / 380)}
                            strokeDasharray="4 3"
                          />
                          <text
                            x={dragShape.cur[0] + 6}
                            y={Math.max(14, dragShape.cur[1] - 6)}
                            fontSize={Math.max(11, imgW / 52)}
                            fill="#facc15"
                            fontWeight={700}
                          >
                            {formatSegmentLen([dragShape.start, dragShape.cur])}
                          </text>
                        </>
                      )}
                      {drawTool === "rect" && (
                        <rect
                          x={Math.min(dragShape.start[0], dragShape.cur[0])}
                          y={Math.min(dragShape.start[1], dragShape.cur[1])}
                          width={Math.abs(dragShape.cur[0] - dragShape.start[0])}
                          height={Math.abs(dragShape.cur[1] - dragShape.start[1])}
                          fill="rgba(56,189,248,0.12)"
                          stroke="#38bdf8"
                          strokeWidth={Math.max(1.5, imgW / 420)}
                          strokeDasharray="4 3"
                        />
                      )}
                      {drawTool === "ellipse" && (
                        <ellipse
                          cx={(dragShape.start[0] + dragShape.cur[0]) / 2}
                          cy={(dragShape.start[1] + dragShape.cur[1]) / 2}
                          rx={Math.abs(dragShape.cur[0] - dragShape.start[0]) / 2}
                          ry={Math.abs(dragShape.cur[1] - dragShape.start[1]) / 2}
                          fill="rgba(56,189,248,0.12)"
                          stroke="#38bdf8"
                          strokeWidth={Math.max(1.5, imgW / 420)}
                          strokeDasharray="4 3"
                        />
                      )}
                    </g>
                  )}

                  {/* In-progress polyline / polygon */}
                  {polyPts.length > 0 && (
                    <g pointerEvents="none">
                      <polyline
                        points={polyPts.map((p) => `${p[0]},${p[1]}`).join(" ")}
                        fill="none"
                        stroke={drawTool === "polygon" ? "#38bdf8" : "#facc15"}
                        strokeWidth={Math.max(1.8, imgW / 400)}
                        strokeDasharray="4 3"
                      />
                      {polyPts.map((p, i) => (
                        <circle key={i} cx={p[0]} cy={p[1]} r={Math.max(3, imgW / 180)} fill="#ffffff" />
                      ))}
                    </g>
                  )}
                </svg>
              ) : null
            }
          >
            {/* Top-left metrics badge */}
            {m && (
              <div className="absolute left-3 top-3 z-20 flex flex-wrap items-center gap-2.5 rounded-xl bg-black/65 px-2.5 py-1.5 text-xs text-white/90 backdrop-blur">
                {isPreview && <span className="rounded-md bg-sky-400 px-1.5 py-0.5 font-medium text-slate-950">{t(lang, "previewBadge")}</span>}
                {activeRoiId && currentRegion?.name && (
                  <button
                    type="button"
                    onClick={() => setActiveRoiId(null)}
                    title={t(lang, "colocWholeImage")}
                    className="rounded-md bg-sky-500/25 px-1.5 py-0.5 font-medium text-sky-300 hover:bg-sky-500/40"
                  >
                    {currentRegion.name} ×
                  </button>
                )}
                <span>
                  r <b className="font-mono text-white">{fmt(m.pearson_r, 3)}</b>
                </span>
                <span>
                  tM1 <b className="font-mono text-white">{fmt(m.manders_tm1, 3)}</b>
                </span>
                <span>
                  tM2 <b className="font-mono text-white">{fmt(m.manders_tm2, 3)}</b>
                </span>
                <span>
                  ICQ <b className="font-mono text-white">{fmt(m.icq, 3)}</b>
                </span>
              </div>
            )}

            {/* Top-right channel display popover */}
            {channels.length > 0 && (
              <div className="absolute right-3 top-3 z-20 grid max-h-[75%] w-56 gap-2 overflow-auto rounded-xl bg-black/70 px-3 py-2.5 text-xs text-white/85 backdrop-blur">
                <div className="flex items-center justify-between gap-2">
                  <span className="inline-flex items-center gap-1 font-medium">
                    <SunDim size={14} /> {t(lang, "displayAdjust")}
                  </span>
                </div>
                {channels.map((ch, i) => displayPanel(ch, i))}
              </div>
            )}
          </ZoomStage>
        </main>

        {/* Right studio */}
        <Glass as="aside" shape="panel" className="flex min-h-0 flex-col border-t lg:border-l lg:border-t-0">
          <div className="grid grid-cols-3 gap-1 border-b border-[var(--line)] bg-[var(--bg)] p-1.5">
            <button type="button" onClick={() => setTab("profile")} className={tabBtn(tab === "profile")}>
              {t(lang, "colocTabProfile")}
            </button>
            <button type="button" onClick={() => setTab("jacop")} className={tabBtn(tab === "jacop")}>
              {t(lang, "colocTabJacop")}
            </button>
            <button type="button" onClick={() => setTab("summary")} className={tabBtn(tab === "summary")}>
              {t(lang, "colocTabSummary")}
            </button>
          </div>

          <div className="min-h-0 flex-1 overflow-auto p-4">
            {neverRun && (
              <div className="mb-3">
                <SetupBanner count={files.length} unit={t(lang, "nFiles")} busy={busy} onStart={() => void applyAll()} />
              </div>
            )}

            {/* TAB 1: Line Profile & Direct Prism Figure Export */}
            {tab === "profile" && (
              <div className="grid gap-3">
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => setDrawTool("line")}
                    className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium ${
                      drawTool === "line"
                        ? "border-sky-400 bg-sky-400 text-slate-950"
                        : "border-[var(--line-strong)] bg-[var(--bg)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                    }`}
                  >
                    <LineSegment size={13} />
                    {t(lang, "colocDrawNewLine")}
                  </button>
                  <button
                    type="button"
                    disabled={busyAction !== null || !selectedId}
                    onClick={() => void handleAutoLineThis()}
                    className="inline-flex items-center gap-1 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2.5 py-1 text-xs text-[var(--text-dim)] hover:border-[var(--accent)] hover:text-[var(--text)] disabled:opacity-50"
                  >
                    <Sparkle size={13} />
                    {t(lang, "colocAutoLineThis")}
                  </button>
                </div>

                {/* Distance unit & pixel-size calibration */}
                <div className="grid gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--bg)] p-2.5 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[var(--text-dim)]">
                      {t(lang, "colocCalibration")}:{" "}
                      <b className="font-mono text-[var(--text)]">
                        {umPerPx && umPerPx > 0 ? `${Number(umPerPx.toFixed(4))} µm/px` : t(lang, "colocUncalibrated")}
                      </b>
                    </span>
                    <label className="inline-flex items-center gap-1.5 text-[var(--text-dim)]">
                      <span>{t(lang, "colocDistanceUnit")}</span>
                      <select
                        value={plotStyle.distance_unit}
                        onChange={(e) => {
                          const unit = e.target.value as ColocPlotStyle["distance_unit"];
                          setStyle({ distance_unit: unit });
                          if (unit === "px") setFixedLenUnit("px");
                          else if (unit === "um" && umPerPx && umPerPx > 0) setFixedLenUnit("um");
                        }}
                        className="h-7 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-1.5 text-xs text-[var(--text)]"
                      >
                        <option value="auto">{t(lang, "colocUnitAuto")}</option>
                        <option value="um">{t(lang, "colocUnitUm")}</option>
                        <option value="px">{t(lang, "colocUnitPx")}</option>
                      </select>
                    </label>
                  </div>
                  {draft && (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-[11px] text-[var(--text-dim)]">{t(lang, "colocManualUmPlaceholder")}:</span>
                      <input
                        type="number"
                        min={0.001}
                        step={0.01}
                        value={draft.um_per_px_override ?? ""}
                        placeholder={shown?.file_um_per_px ? String(Number(shown.file_um_per_px.toFixed(4))) : "0.1625"}
                        onChange={(e) => {
                          const raw = e.target.value.trim();
                          setParam({ um_per_px_override: raw === "" ? null : Number(raw) });
                        }}
                        className="h-7 w-24 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2 font-mono text-xs text-[var(--text)]"
                        aria-label={t(lang, "colocManualUmPlaceholder")}
                      />
                      {(draft.um_per_px_override ?? null) !== (saved?.um_per_px_override ?? null) && (
                        <>
                          <button
                            type="button"
                            disabled={busy || !selectedId}
                            onClick={() => void applyImage()}
                            className="rounded-lg border border-[var(--line-strong)] bg-[var(--bg-elev)] px-2 py-0.5 text-[11px] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                          >
                            {t(lang, "colocApplyCalibrationThis")}
                          </button>
                          {files.length > 1 && (
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() => void applyAll()}
                              className="rounded-lg border border-[var(--accent)] bg-[var(--accent-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent)]"
                            >
                              {t(lang, "colocApplyCalibrationAll")}
                            </button>
                          )}
                        </>
                      )}
                    </div>
                  )}
                  {plotStyle.distance_unit === "um" && (!umPerPx || umPerPx <= 0) && (
                    <p className="text-[11px] leading-4 text-amber-600 dark:text-amber-300">{t(lang, "colocNeedCalibrationHint")}</p>
                  )}
                </div>

                {/* Fixed-length & horizontal constraint controls */}
                <div className="grid gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--bg)] p-2.5 text-xs">
                  <div className="flex flex-wrap items-center gap-2">
                    <label className="inline-flex items-center gap-1.5 font-medium text-[var(--text)]">
                      <input
                        type="checkbox"
                        checked={fixedLenEnabled}
                        onChange={(e) => setFixedLenEnabled(e.target.checked)}
                      />
                      {t(lang, "colocFixedLength")}
                    </label>
                    <input
                      type="number"
                      min={0.5}
                      step={effectiveLenUnit === "um" ? 0.5 : 5}
                      value={fixedLenValue}
                      onChange={(e) => setFixedLenValue(e.target.value)}
                      className="h-7 w-16 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-1.5 font-mono text-xs text-[var(--text)]"
                      aria-label={t(lang, "colocFixedLength")}
                    />
                    <select
                      value={effectiveLenUnit}
                      onChange={(e) => setFixedLenUnit(e.target.value as "um" | "px")}
                      className="h-7 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-1.5 text-xs text-[var(--text)]"
                    >
                      {umPerPx && umPerPx > 0 && <option value="um">µm</option>}
                      <option value="px">px</option>
                    </select>
                    <label className="inline-flex items-center gap-1 text-[var(--text-dim)]">
                      <input
                        type="checkbox"
                        checked={lockHorizontal}
                        onChange={(e) => setLockHorizontal(e.target.checked)}
                      />
                      {t(lang, "colocLockHorizontal")}
                    </label>
                    {activeLine && activeLine.points.length === 2 && fixedLenEnabled && fixedLenPx && (
                      <button
                        type="button"
                        onClick={() => applyFixedLengthToActiveLine()}
                        className="ml-auto rounded-lg border border-[var(--accent)] bg-[var(--accent-soft)] px-2 py-0.5 text-[11px] font-medium text-[var(--accent)] hover:opacity-90"
                      >
                        {t(lang, "colocApplyLength")}
                      </button>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-1">
                    {(effectiveLenUnit === "um" ? [3, 5, 10, 15, 20] : [50, 100, 150, 200]).map((preset) => (
                      <button
                        key={preset}
                        type="button"
                        onClick={() => {
                          setFixedLenEnabled(true);
                          setFixedLenValue(String(preset));
                          if (activeLine && activeLine.points.length === 2) {
                            const pxVal = effectiveLenUnit === "um" && umPerPx && umPerPx > 0 ? preset / umPerPx : preset;
                            applyFixedLengthToActiveLine(pxVal);
                          }
                        }}
                        className={`rounded-md border px-1.5 py-0.5 font-mono text-[11px] ${
                          fixedLenEnabled && Number(fixedLenValue) === preset
                            ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                            : "border-[var(--line)] bg-[var(--bg-elev)] text-[var(--text-dim)] hover:text-[var(--text)]"
                        }`}
                      >
                        {preset} {effectiveLenUnit === "um" ? "µm" : "px"}
                      </button>
                    ))}
                  </div>
                </div>

                {/* Multi-image line actions */}
                {files.length > 1 && (
                  <div className="grid gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--bg)] p-2.5 text-xs">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <button
                        type="button"
                        disabled={busyAction !== null}
                        onClick={() => void handleBatchLines("auto_per_image")}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--line-strong)] bg-[var(--bg-elev)] px-2 py-1 text-xs font-medium hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50"
                      >
                        <Sparkle size={13} />
                        {t(lang, "colocAutoLineAll")}
                      </button>
                      <button
                        type="button"
                        disabled={busyAction !== null || !activeLine}
                        onClick={() => void handleBatchLines("copy_to_all")}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2 py-1 text-xs text-[var(--text-dim)] hover:border-[var(--accent)] hover:text-[var(--text)] disabled:opacity-50"
                      >
                        <Copy size={13} />
                        {t(lang, "colocCopyLineAll")}
                      </button>
                    </div>
                    <p className="text-[11px] leading-4 text-[var(--text-dim)]">{t(lang, "colocBatchLinesHint")}</p>
                  </div>
                )}

                {savedLines.length > 0 ? (
                  <>
                    <div className="flex flex-wrap items-center gap-1.5">
                      {savedLines.map((ln) => (
                        <div
                          key={ln.id}
                          className={`inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-xs ${
                            ln.id === activeLine?.id
                              ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                              : "border-[var(--line)] bg-[var(--bg)] text-[var(--text-dim)]"
                          }`}
                        >
                          <button type="button" onClick={() => setActiveLineId(ln.id)} className="font-medium">
                            {ln.name} ({formatSegmentLen(ln.points)})
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              const next = savedLines.filter((x) => x.id !== ln.id);
                              setActiveLineId(next[0]?.id ?? null);
                              void saveAnnotations({ lines: next });
                            }}
                            className="hover:text-[var(--danger)]"
                            aria-label={t(lang, "delete")}
                          >
                            <Trash size={12} />
                          </button>
                        </div>
                      ))}
                    </div>

                    {activeLine && (
                      <div className="grid gap-1.5 rounded-xl bg-[var(--bg)] p-2.5 text-xs">
                        <div className="grid grid-cols-3 gap-2">
                          <label className="grid gap-1 text-[var(--text-dim)]" title={t(lang, "colocLineWidthHint")}>
                            <span>{t(lang, "colocLineWidth")}</span>
                            <select
                              value={activeLine.line_width}
                              onChange={(e) => {
                                const lw = Number(e.target.value);
                                const next = savedLines.map((l) => (l.id === activeLine.id ? { ...l, line_width: lw } : l));
                                void saveAnnotations({ lines: next });
                              }}
                              className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-1.5 text-[var(--text)]"
                            >
                              {[1, 2, 3, 5, 7, 10, 15, 21].map((n) => (
                                <option key={n} value={n}>
                                  {n} px
                                </option>
                              ))}
                            </select>
                          </label>
                          <label className="grid gap-1 text-[var(--text-dim)]" title={t(lang, "colocScaleHint")}>
                            <span>{t(lang, "colocIntensityScale")}</span>
                            <select
                              value={activeLine.scale}
                              onChange={(e) => {
                                const sc = e.target.value as ColocLine["scale"];
                                const next = savedLines.map((l) => (l.id === activeLine.id ? { ...l, scale: sc } : l));
                                void saveAnnotations({ lines: next });
                              }}
                              className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-1.5 text-[var(--text)]"
                            >
                              <option value="raw">{t(lang, "colocScaleRaw")}</option>
                              <option value="8bit">{t(lang, "colocScale8bit")}</option>
                              <option value="normalized">{t(lang, "colocScaleNorm")}</option>
                            </select>
                          </label>
                          <label className="grid gap-1 text-[var(--text-dim)]">
                            <span>{t(lang, "colocSmooth")}</span>
                            <select
                              value={activeLine.smooth ?? 0}
                              onChange={(e) => {
                                const sm = Number(e.target.value);
                                const next = savedLines.map((l) => (l.id === activeLine.id ? { ...l, smooth: sm } : l));
                                void saveAnnotations({ lines: next });
                              }}
                              className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-1.5 text-[var(--text)]"
                            >
                              {[0, 0.8, 1.2, 2.0, 3.0].map((v) => (
                                <option key={v} value={v}>
                                  {v === 0 ? "0" : `σ=${v}`}
                                </option>
                              ))}
                            </select>
                          </label>
                        </div>
                        <p className="text-[11px] leading-4 text-[var(--text-dim)]">{t(lang, "colocDragMoveHint")}</p>
                      </div>
                    )}

                    {activeProfile && <PrismLineProfileSvg profile={activeProfile} style={plotStyle} />}

                    {/* Channel selection, label & color customization */}
                    {activeLine && (
                      <div className="grid gap-1.5 rounded-xl border border-[var(--line)] p-2.5">
                        <p className="text-xs font-semibold text-[var(--text-dim)]">{t(lang, "colocChannelLabelsColors")}</p>
                        {channels.map((ch) => {
                          const selectedChs = activeLine.channels ?? shown?.profile_channels ?? channels.map((c) => c.index);
                          const checked = selectedChs.includes(ch.index);
                          const colHex = plotStyle.channel_colors[String(ch.index)] || paperReadableColor(ch.color);
                          const lblVal = plotStyle.channel_labels[String(ch.index)] ?? ch.name;
                          return (
                            <div key={ch.index} className="flex items-center gap-2 text-xs">
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={(e) => {
                                  const nextSet = new Set(selectedChs);
                                  if (e.target.checked) nextSet.add(ch.index);
                                  else if (nextSet.size > 1) nextSet.delete(ch.index);
                                  const nextLines = savedLines.map((l) =>
                                    l.id === activeLine.id ? { ...l, channels: [...nextSet].sort((a, b) => a - b) } : l,
                                  );
                                  void saveAnnotations({ lines: nextLines });
                                }}
                              />
                              <input
                                type="color"
                                value={colHex}
                                onChange={(e) =>
                                  setStyle({ channel_colors: { ...plotStyle.channel_colors, [String(ch.index)]: e.target.value } })
                                }
                                className="h-6 w-7 cursor-pointer rounded border border-[var(--line)] bg-transparent p-0"
                              />
                              <input
                                type="text"
                                value={lblVal}
                                onChange={(e) =>
                                  setStyle({ channel_labels: { ...plotStyle.channel_labels, [String(ch.index)]: e.target.value } })
                                }
                                className="h-7 min-w-0 flex-1 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 text-xs"
                              />
                            </div>
                          );
                        })}
                      </div>
                    )}

                    {/* Collapsible Prism figure styling */}
                    <div className="rounded-xl border border-[var(--line)]">
                      <button
                        type="button"
                        onClick={() => setStyleOpen((o) => !o)}
                        className="flex w-full items-center justify-between px-3 py-2 text-xs font-semibold text-[var(--text-dim)] hover:text-[var(--text)]"
                      >
                        <span>{t(lang, "colocFigureStyle")}</span>
                        <span>{styleOpen ? "−" : "+"}</span>
                      </button>
                      {styleOpen && (
                        <div className="grid gap-2 border-t border-[var(--line)] p-3 text-xs">
                          <label className="grid gap-1 text-[var(--text-dim)]">
                            {t(lang, "colocChartTitle")}
                            <input
                              value={plotStyle.title}
                              placeholder={selected?.group && selected.group !== "/" ? selected.group : selected?.name}
                              onChange={(e) => setStyle({ title: e.target.value })}
                              className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 text-[var(--text)]"
                            />
                          </label>
                          <div className="grid grid-cols-2 gap-2">
                            <label className="grid gap-1 text-[var(--text-dim)]">
                              {t(lang, "colocXLabel")}
                              <input
                                value={plotStyle.x_label}
                                placeholder="Distance (µm)"
                                onChange={(e) => setStyle({ x_label: e.target.value })}
                                className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 text-[var(--text)]"
                              />
                            </label>
                            <label className="grid gap-1 text-[var(--text-dim)]">
                              {t(lang, "colocYLabel")}
                              <input
                                value={plotStyle.y_label}
                                placeholder="Fluorescence intensity"
                                onChange={(e) => setStyle({ y_label: e.target.value })}
                                className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 text-[var(--text)]"
                              />
                            </label>
                          </div>
                          <div className="grid grid-cols-3 gap-2">
                            <label className="grid gap-1 text-[var(--text-dim)]">
                              {t(lang, "colocYMin")}
                              <input
                                type="number"
                                value={plotStyle.y_min ?? ""}
                                placeholder="0"
                                onChange={(e) => setStyle({ y_min: e.target.value === "" ? null : Number(e.target.value) })}
                                className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 font-mono text-[var(--text)]"
                              />
                            </label>
                            <label className="grid gap-1 text-[var(--text-dim)]">
                              {t(lang, "colocYMax")}
                              <input
                                type="number"
                                value={plotStyle.y_max ?? ""}
                                placeholder="auto"
                                onChange={(e) => setStyle({ y_max: e.target.value === "" ? null : Number(e.target.value) })}
                                className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 font-mono text-[var(--text)]"
                              />
                            </label>
                            <label className="grid gap-1 text-[var(--text-dim)]">
                              {t(lang, "colocYStep")}
                              <input
                                type="number"
                                value={plotStyle.y_step ?? ""}
                                placeholder="auto"
                                onChange={(e) => setStyle({ y_step: e.target.value === "" ? null : Number(e.target.value) })}
                                className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 font-mono text-[var(--text)]"
                              />
                            </label>
                          </div>
                          <div className="grid grid-cols-3 gap-2">
                            <label className="grid gap-1 text-[var(--text-dim)]">
                              {t(lang, "colocPlotLineWidth")}
                              <input
                                type="number"
                                step={0.2}
                                min={0.5}
                                max={6}
                                value={plotStyle.line_width}
                                onChange={(e) => setStyle({ line_width: Number(e.target.value) || 1.8 })}
                                className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 font-mono text-[var(--text)]"
                              />
                            </label>
                            <label className="grid gap-1 text-[var(--text-dim)]">
                              {t(lang, "colocFontSize")}
                              <input
                                type="number"
                                min={7}
                                max={24}
                                value={plotStyle.font_size}
                                onChange={(e) => setStyle({ font_size: Number(e.target.value) || 12 })}
                                className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 font-mono text-[var(--text)]"
                              />
                            </label>
                            <label className="grid gap-1 text-[var(--text-dim)]">
                              {t(lang, "colocDpi")}
                              <select
                                value={plotStyle.dpi}
                                onChange={(e) => setStyle({ dpi: Number(e.target.value) })}
                                className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 font-mono text-[var(--text)]"
                              >
                                <option value={150}>150</option>
                                <option value={300}>300</option>
                                <option value={600}>600</option>
                              </select>
                            </label>
                          </div>
                          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                            <select
                              value={plotStyle.legend_pos}
                              onChange={(e) => setStyle({ legend_pos: e.target.value as ColocPlotStyle["legend_pos"] })}
                              className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 text-xs text-[var(--text)]"
                            >
                              <option value="outside right">{t(lang, "colocLegendOutside")}</option>
                              <option value="upper right">{t(lang, "colocLegendUpperRight")}</option>
                              <option value="upper left">{t(lang, "colocLegendUpperLeft")}</option>
                              <option value="none">{t(lang, "colocLegendNone")}</option>
                            </select>
                            <select
                              value={plotStyle.font_family}
                              onChange={(e) => setStyle({ font_family: e.target.value as ColocPlotStyle["font_family"] })}
                              aria-label={t(lang, "colocFontFamily")}
                              className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 text-xs text-[var(--text)]"
                            >
                              <option value="sans">{t(lang, "colocFontSans")}</option>
                              <option value="serif">{t(lang, "colocFontSerif")}</option>
                            </select>
                            <label className="inline-flex items-center gap-1.5">
                              <input type="checkbox" checked={plotStyle.show_stats} onChange={(e) => setStyle({ show_stats: e.target.checked })} />
                              {t(lang, "colocShowStats")}
                            </label>
                            <label className="inline-flex items-center gap-1.5">
                              <input type="checkbox" checked={plotStyle.transparent} onChange={(e) => setStyle({ transparent: e.target.checked })} />
                              {t(lang, "colocTransparentBg")}
                            </label>
                          </div>
                        </div>
                      )}
                    </div>

                    {/* Direct Figure & Prism Table Export Bar */}
                    <div className="grid gap-2 rounded-xl bg-[var(--bg)] p-2.5">
                      <div className="flex items-center gap-1.5">
                        <select
                          value={figFormat}
                          onChange={(e) => setFigFormat(e.target.value as ColocFigureFormat)}
                          className="h-9 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2 font-mono text-xs"
                        >
                          {FIGURE_FORMATS.map((f) => (
                            <option key={f.value} value={f.value}>
                              {f.label}
                            </option>
                          ))}
                        </select>
                        <button
                          type="button"
                          disabled={busyAction !== null}
                          onClick={() => void handleExportFigure("line_profile")}
                          className="primary-action flex-1 min-h-9 px-3 text-xs"
                        >
                          <DownloadSimple size={15} />
                          {t(lang, "colocExportFigure")}
                        </button>
                        <button
                          type="button"
                          disabled={busyAction !== null}
                          onClick={() => void handleExportFigure("composite")}
                          className="inline-flex min-h-9 items-center gap-1 rounded-xl border border-[var(--line-strong)] bg-[var(--bg-elev)] px-2.5 text-xs font-medium hover:border-[var(--accent)] hover:text-[var(--accent)]"
                        >
                          {t(lang, "colocExportComposite")}
                        </button>
                      </div>
                      <div className="grid grid-cols-2 gap-1.5">
                        <button
                          type="button"
                          disabled={busyAction !== null}
                          onClick={() => void handleTable("line_profile", "copy", "lp-copy")}
                          className="inline-flex min-h-8 items-center justify-center gap-1.5 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2 text-xs hover:border-[var(--accent)]"
                        >
                          {copiedMsg === "lp-copy" ? <Check size={14} className="text-emerald-500" /> : <Copy size={14} />}
                          {copiedMsg === "lp-copy" ? t(lang, "copied") : t(lang, "colocCopyPrism")}
                        </button>
                        <button
                          type="button"
                          disabled={busyAction !== null}
                          onClick={() => void handleTable("line_profile", "download", "lp-csv")}
                          className="inline-flex min-h-8 items-center justify-center gap-1.5 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2 text-xs hover:border-[var(--accent)]"
                        >
                          <ExportIcon size={14} />
                          {t(lang, "colocExportCsv")}
                        </button>
                      </div>
                      <p className="text-[11px] leading-4 text-[var(--text-dim)]">{t(lang, "colocPrismTip")}</p>
                    </div>

                    {/* Line-level correlation metrics */}
                    {activeProfile?.metrics && Object.keys(activeProfile.metrics).length > 0 && (
                      <div className="grid grid-cols-3 gap-1.5 text-xs">
                        {[
                          ["Pearson r", activeProfile.metrics.pearson_r],
                          ["R²", activeProfile.metrics.r2],
                          ["Spearman ρ", activeProfile.metrics.spearman_rho],
                          ["Manders M1", activeProfile.metrics.manders_m1],
                          ["Manders M2", activeProfile.metrics.manders_m2],
                          ["Li's ICQ", activeProfile.metrics.icq],
                        ].map(([k, val]) => (
                          <div key={String(k)} className="rounded-lg bg-[var(--bg)] px-2.5 py-1.5">
                            <p className="text-2xs text-[var(--text-dim)]">{k}</p>
                            <p className="font-mono font-semibold">{fmt(val as number | null, 3)}</p>
                          </div>
                        ))}
                      </div>
                    )}
                  </>
                ) : (
                  <div className="rounded-xl border border-dashed border-[var(--line-strong)] p-5 text-center text-xs leading-6 text-[var(--text-dim)]">
                    <LineSegment size={26} className="mx-auto mb-2 text-[var(--accent)]" />
                    <p>{t(lang, "colocNoLineEmpty")}</p>
                  </div>
                )}
              </div>
            )}

            {/* TAB 2: Fiji Coloc 2 Metrics, Thresholds & Scatter Plots */}
            {tab === "jacop" && draft && (
              <div className="grid gap-3">
                {/* Collapsible Coloc 2 Guide */}
                <div className="rounded-xl border border-[var(--line)] bg-[var(--bg)]">
                  <button
                    type="button"
                    onClick={() => setGuideOpen((o) => !o)}
                    className="flex w-full items-center justify-between gap-2 px-3 py-2 text-xs font-medium text-[var(--text-dim)] hover:text-[var(--text)]"
                  >
                    <span className="inline-flex items-center gap-1.5">
                      <Info size={14} className="text-[var(--accent)]" />
                      {t(lang, "colocGuideTitle")}
                    </span>
                    <span>{guideOpen ? "−" : "+"}</span>
                  </button>
                  {guideOpen && (
                    <p className="border-t border-[var(--line)] px-3 py-2 text-xs leading-5 text-[var(--text-dim)]">
                      {t(lang, "colocGuideBody")}
                    </p>
                  )}
                </div>

                {/* Parameters + live preview */}
                <div className="grid gap-2">
                  <div className="grid grid-cols-2 gap-2">
                    <ParamSelect
                      label={t(lang, "colocChannelA")}
                      value={draft.channel_a === null ? "" : String(draft.channel_a)}
                      onChange={(v) => setParam({ channel_a: v === "" ? null : Number(v) })}
                      hint={t(lang, "colocChannelAHint")}
                      options={[
                        { value: "", label: t(lang, "channelAutoShort") },
                        ...channels.map((c) => ({ value: String(c.index), label: c.name })),
                      ]}
                    />
                    <ParamSelect
                      label={t(lang, "colocChannelB")}
                      value={draft.channel_b === null ? "" : String(draft.channel_b)}
                      onChange={(v) => setParam({ channel_b: v === "" ? null : Number(v) })}
                      hint={t(lang, "colocChannelBHint")}
                      options={[
                        { value: "", label: t(lang, "channelAutoShort") },
                        ...channels.map((c) => ({ value: String(c.index), label: c.name })),
                      ]}
                    />
                  </div>
                  <ParamSelect
                    label={t(lang, "colocThreshMethod")}
                    value={draft.threshold_method}
                    onChange={(v) => setParam({ threshold_method: v as ColocThresholdMethod })}
                    hint={t(lang, "colocThreshMethodHint")}
                    options={[
                      { value: "bisection", label: t(lang, "colocThreshBisection") },
                      { value: "costes", label: t(lang, "colocThreshCostes") },
                      { value: "otsu", label: "Otsu" },
                      { value: "li", label: "Li" },
                      { value: "triangle", label: "Triangle" },
                      { value: "percentile", label: t(lang, "colocThreshPercentile") },
                      { value: "manual", label: t(lang, "manual") },
                    ]}
                  />
                  {draft.threshold_method === "percentile" && (
                    <ParamNumber
                      label={t(lang, "colocThreshPercentile")}
                      value={draft.threshold_percentile}
                      min={0}
                      max={99.9}
                      step={5}
                      unit="%"
                      onChange={(v) => setParam({ threshold_percentile: v })}
                    />
                  )}
                  {draft.threshold_method === "manual" && (
                    <div className="grid grid-cols-2 gap-2">
                      <ParamNumber label={t(lang, "colocThreshA")} value={draft.threshold_a} min={0} onChange={(v) => setParam({ threshold_a: v })} />
                      <ParamNumber label={t(lang, "colocThreshB")} value={draft.threshold_b} min={0} onChange={(v) => setParam({ threshold_b: v })} />
                    </div>
                  )}
                  <Advanced onReset={() => setDraft({ ...COLOC_DEFAULTS })}>
                    <ParamNumber
                      label={t(lang, "colocPsfLabel")}
                      value={draft.psf_px}
                      min={1}
                      max={50}
                      step={0.5}
                      unit="px"
                      hint={
                        shown?.suggested_psf_px
                          ? `${t(lang, "colocPsfHint")} (${t(lang, "colocPsfAuto")}: ${shown.suggested_psf_px} px)`
                          : t(lang, "colocPsfHint")
                      }
                      onChange={(v) => setParam({ psf_px: v })}
                    />
                    <ParamNumber
                      label={t(lang, "colocRandIterLabel")}
                      value={draft.costes_rand_iterations}
                      min={10}
                      max={2000}
                      step={20}
                      hint={t(lang, "colocRandIterHint")}
                      onChange={(v) => setParam({ costes_rand_iterations: v })}
                    />
                    <ParamCheck
                      label={t(lang, "colocBgSubtract")}
                      checked={draft.background_subtract}
                      onChange={(v) => setParam({ background_subtract: v })}
                      hint={t(lang, "colocBgSubtractHint")}
                    />
                    {draft.background_subtract && (
                      <ParamNumber
                        label={t(lang, "backgroundRadius")}
                        value={draft.background_radius}
                        min={0}
                        max={2000}
                        step={5}
                        unit="px"
                        zeroLabel={t(lang, "autoShort")}
                        onChange={(v) => setParam({ background_radius: v })}
                      />
                    )}
                    <ParamCheck
                      label={t(lang, "colocZeroZero")}
                      checked={draft.zero_zero_exclude}
                      onChange={(v) => setParam({ zero_zero_exclude: v })}
                      hint={t(lang, "colocZeroZeroHint")}
                    />
                    <ParamNumber label={t(lang, "colocCcfShift")} value={draft.ccf_max_shift} min={5} max={100} step={5} unit="px" onChange={(v) => setParam({ ccf_max_shift: v })} />
                  </Advanced>

                  <PreviewBar
                    state={preview}
                    summary={m ? `r=${fmt(m.pearson_r, 3)}` : undefined}
                    busyAnalysis={busy}
                    canApplyImage={Boolean(selectedId)}
                    applyAllLabel={neverRun ? t(lang, "startAnalysisN") : t(lang, "applyAllAndRun")}
                    onApplyAll={() => void applyAll()}
                    onApplyImage={() => void applyImage()}
                    onDiscard={() => saved && setDraft(saved)}
                  />
                </div>

                {/* Auto Single-Cell ROI segmentation */}
                <div className="grid gap-2 rounded-xl border border-[var(--line)] bg-[var(--bg)] p-2.5 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1.5 font-semibold text-[var(--text)]">
                      <Sparkle size={14} className="text-[var(--accent)]" />
                      {t(lang, "colocAutoRoiTitle")}
                    </span>
                    {savedRois.some((r) => r.source === "auto") && (
                      <span className="rounded-md bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[11px] font-medium text-[var(--accent)]">
                        {savedRois.filter((r) => r.source === "auto").length} cells
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] leading-4 text-[var(--text-dim)]">{t(lang, "colocAutoRoiHint")}</p>
                  <div className="grid gap-2">
                    <label className="grid gap-1 text-[var(--text-dim)]">
                      <span>{t(lang, "colocAutoRoiMode")}</span>
                      <select
                        value={autoRoiMode}
                        onChange={(e) => {
                          autoModeTouchedRef.current = true;
                          setAutoRoiMode(e.target.value as ColocAutoRoiMode);
                        }}
                        className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2 text-xs text-[var(--text)]"
                      >
                        <option value="cell_expand">{t(lang, "colocModeCellExpand")}</option>
                        <option value="nucleus">{t(lang, "colocModeNucleus")}</option>
                        <option value="cytoplasm">{t(lang, "colocModeCytoplasm")}</option>
                        <option value="signal">{t(lang, "colocModeSignal")}</option>
                      </select>
                    </label>
                    <div className={`grid gap-2 ${autoRoiMode === "cell_expand" || autoRoiMode === "cytoplasm" ? "grid-cols-2" : "grid-cols-1"}`}>
                      <label className="grid gap-1 text-[var(--text-dim)]">
                        <span>{t(lang, "colocSeedChannel")}</span>
                        <select
                          value={autoSeedChannel === null ? "" : String(autoSeedChannel)}
                          onChange={(e) => setAutoSeedChannel(e.target.value === "" ? null : Number(e.target.value))}
                          className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2 text-xs text-[var(--text)]"
                        >
                          <option value="">{t(lang, "colocSeedAuto")}</option>
                          {channels.map((c) => (
                            <option key={c.index} value={String(c.index)}>
                              {c.name}
                            </option>
                          ))}
                        </select>
                      </label>
                      {(autoRoiMode === "cell_expand" || autoRoiMode === "cytoplasm") && (
                        <label className="grid gap-1 text-[var(--text-dim)]">
                          <span>{t(lang, "colocExpandPx")}</span>
                          <input
                            type="number"
                            min={0}
                            max={300}
                            step={2}
                            value={autoExpandPx}
                            placeholder={t(lang, "autoShort")}
                            onChange={(e) => setAutoExpandPx(Math.max(0, Math.min(300, Number(e.target.value) || 0)))}
                            className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2 font-mono text-xs text-[var(--text)]"
                          />
                        </label>
                      )}
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <button
                      type="button"
                      disabled={busyAction !== null || !selectedId}
                      onClick={() => void handleAutoRois("this")}
                      className="inline-flex items-center gap-1 rounded-lg border border-[var(--line-strong)] bg-[var(--bg-elev)] px-2.5 py-1 text-xs font-medium hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50"
                    >
                      {busyAction === "auto-roi:this" ? <SpinnerGap size={13} className="animate-spin" /> : <Sparkle size={13} />}
                      {t(lang, "colocAutoRoiThis")}
                    </button>
                    {files.length > 1 && (
                      <button
                        type="button"
                        disabled={busyAction !== null}
                        onClick={() => void handleAutoRois("all")}
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--accent)] bg-[var(--accent-soft)] px-2.5 py-1 text-xs font-medium text-[var(--accent)] hover:opacity-90 disabled:opacity-50"
                      >
                        {busyAction === "auto-roi:all" ? <SpinnerGap size={13} className="animate-spin" /> : <Sparkle size={13} />}
                        {t(lang, "colocAutoRoiAll")}
                      </button>
                    )}
                    {savedRois.some((r) => r.source === "auto") && (
                      <button
                        type="button"
                        disabled={busyAction !== null}
                        onClick={() => void handleClearAutoRois("clear_auto", "this")}
                        className="ml-auto rounded-lg border border-[var(--line)] px-2 py-1 text-[11px] text-[var(--text-dim)] hover:border-[var(--danger)] hover:text-[var(--danger)] disabled:opacity-50"
                      >
                        {t(lang, "colocClearAutoRois")}
                      </button>
                    )}
                  </div>
                  <button
                    type="button"
                    onClick={() => setAutoRoiAdvOpen((o) => !o)}
                    className="flex items-center justify-between text-left text-[11px] text-[var(--text-dim)] hover:text-[var(--text)]"
                  >
                    <span>{t(lang, "colocAutoRoiAdv")}</span>
                    <span>{autoRoiAdvOpen ? "−" : "+"}</span>
                  </button>
                  {autoRoiAdvOpen && (
                    <div className="grid gap-2 border-t border-[var(--line)] pt-2">
                      <div className="grid grid-cols-2 gap-2">
                        <label className="grid gap-1 text-[var(--text-dim)]">
                          <span>{t(lang, "colocThreshMethod")}</span>
                          <select
                            value={autoThreshMethod}
                            onChange={(e) => setAutoThreshMethod(e.target.value as "otsu" | "li" | "triangle")}
                            className="h-7 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-1.5 text-xs text-[var(--text)]"
                          >
                            <option value="otsu">Otsu</option>
                            <option value="li">Li</option>
                            <option value="triangle">Triangle</option>
                          </select>
                        </label>
                        <label className="grid gap-1 text-[var(--text-dim)]">
                          <span>{t(lang, "colocThreshFactor")}</span>
                          <input
                            type="number"
                            min={0.2}
                            max={5}
                            step={0.1}
                            value={autoThreshFactor}
                            onChange={(e) => setAutoThreshFactor(Math.max(0.2, Math.min(5, Number(e.target.value) || 1)))}
                            className="h-7 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2 font-mono text-xs text-[var(--text)]"
                          />
                        </label>
                      </div>
                      <label className="inline-flex items-center gap-1.5 text-[var(--text)]">
                        <input type="checkbox" checked={autoSplitTouching} onChange={(e) => setAutoSplitTouching(e.target.checked)} />
                        {t(lang, "colocSplitTouching")}
                      </label>
                      <label className="inline-flex items-center gap-1.5 text-[var(--text)]">
                        <input type="checkbox" checked={autoExcludeBorder} onChange={(e) => setAutoExcludeBorder(e.target.checked)} />
                        {t(lang, "colocExcludeBorder")}
                      </label>
                      <label className="inline-flex items-center gap-1.5 text-[var(--text)]" title={t(lang, "colocDoublePositiveHint")}>
                        <input type="checkbox" checked={autoDoublePosOnly} onChange={(e) => setAutoDoublePosOnly(e.target.checked)} />
                        {t(lang, "colocDoublePositiveOnly")}
                      </label>
                    </div>
                  )}
                </div>

                {/* ROI scope selector */}
                {savedRois.length > 0 && (() => {
                  const roiRs = savedRois
                    .map((r) => shown?.roi_results?.[r.id]?.metrics?.pearson_r)
                    .filter((v): v is number => v !== null && v !== undefined && Number.isFinite(v));
                  const meanR = roiRs.length ? roiRs.reduce((acc, v) => acc + v, 0) / roiRs.length : null;
                  const sdR =
                    roiRs.length > 1 && meanR !== null
                      ? Math.sqrt(roiRs.reduce((acc, v) => acc + (v - meanR) ** 2, 0) / (roiRs.length - 1))
                      : null;
                  return (
                    <div className="grid gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--bg)] p-2.5">
                      <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                        <span className="text-[var(--text-dim)]">
                          {t(lang, "colocRegionScope")} ({savedRois.length})
                          {meanR !== null && (
                            <span className="ml-2 font-mono text-[var(--text)]">
                              {t(lang, "colocRoiStatsSummary")} = {fmt(meanR, 3)}
                              {sdR !== null ? ` ± ${fmt(sdR, 3)}` : ""}
                            </span>
                          )}
                        </span>
                        <button
                          type="button"
                          disabled={busyAction !== null}
                          onClick={() => void handleClearAutoRois("clear_all", "this")}
                          className="text-[11px] text-[var(--text-dim)] hover:text-[var(--danger)]"
                        >
                          {t(lang, "colocClearAllRois")}
                        </button>
                      </div>
                      <div className="flex max-h-36 flex-wrap items-center gap-1.5 overflow-y-auto">
                        <button
                          type="button"
                          onClick={() => setActiveRoiId(null)}
                          className={`rounded-lg border px-2 py-1 text-xs ${!activeRoiId ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]" : "border-[var(--line)] bg-[var(--bg-elev)]"}`}
                        >
                          {t(lang, "colocWholeImage")}
                        </button>
                        {savedRois.map((roi) => {
                          const rr = shown?.roi_results?.[roi.id]?.metrics?.pearson_r;
                          return (
                            <div
                              key={roi.id}
                              className={`inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-xs ${
                                roi.id === activeRoiId
                                  ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                                  : "border-[var(--line)] bg-[var(--bg-elev)]"
                              }`}
                            >
                              <button type="button" onClick={() => setActiveRoiId(roi.id)} className="inline-flex items-center gap-1">
                                <span>{roi.name}</span>
                                {rr !== null && rr !== undefined && (
                                  <span className="font-mono text-[10px] opacity-75">({fmt(rr, 2)})</span>
                                )}
                              </button>
                              <button
                                type="button"
                                onClick={() => {
                                  const next = savedRois.filter((r) => r.id !== roi.id);
                                  if (activeRoiId === roi.id) setActiveRoiId(null);
                                  void saveAnnotations({ rois: next });
                                }}
                                className="hover:text-[var(--danger)]"
                                aria-label={t(lang, "delete")}
                              >
                                <Trash size={11} />
                              </button>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  );
                })()}

                {/* Coloc 2 Diagnostic Warnings */}
                {(currentRegion?.warnings?.length ?? 0) > 0 && (
                  <div className="grid gap-1.5">
                    {currentRegion?.warnings?.map((w, wi) => {
                      const msgKey: MsgKey | null =
                        w.code === "y_intercept_high"
                          ? "colocWarnYIntercept"
                          : w.code === "negative_correlation"
                            ? "colocWarnNegCorr"
                            : w.code === "threshold_not_converged"
                              ? "colocWarnNotConverged"
                              : w.code === "saturated_pixels"
                                ? "colocWarnSaturated"
                                : w.code === "zero_heavy_background"
                                  ? "colocWarnZeroHeavy"
                                  : null;
                      if (!msgKey) return null;
                      const isWarn = w.severity === "warning";
                      return (
                        <div
                          key={`${w.code}-${wi}`}
                          className={`flex items-start gap-2 rounded-xl px-3 py-2 text-xs leading-4 ${
                            isWarn
                              ? "bg-[color-mix(in_srgb,#f59e0b_14%,transparent)] text-amber-700 dark:text-amber-300"
                              : "bg-[var(--bg)] text-[var(--text-dim)]"
                          }`}
                        >
                          {isWarn ? <WarningCircle size={14} className="mt-0.5 shrink-0" /> : <Info size={14} className="mt-0.5 shrink-0 text-[var(--accent)]" />}
                          <span>{t(lang, msgKey)}</span>
                        </div>
                      );
                    })}
                  </div>
                )}

                {/* Coefficients grid */}
                {m && (
                  <div className="grid gap-2">
                    <div className="flex flex-wrap items-center justify-between gap-1">
                      <h3 className="text-xs font-semibold text-[var(--text-dim)]">{t(lang, "colocCoefficients")}</h3>
                      {thr && (
                        <span className="font-mono text-2xs text-[var(--text-dim)]">
                          {thr.method_used} · T1={fmt(thr.ta, 1)} · T2={fmt(thr.tb, 1)}
                          {m.tls_slope !== null ? ` · m=${fmt(m.tls_slope, 2)}` : ""}
                          {m.tls_intercept !== null ? ` · b=${fmt(m.tls_intercept, 1)}` : ""}
                        </span>
                      )}
                    </div>
                    <div className="grid grid-cols-3 gap-1.5 text-xs">
                      {(
                        [
                          ["Pearson's r", m.pearson_r, 4, t(lang, "colocHintPearson")],
                          ["r (below thr)", m.pearson_r_below, 4, t(lang, "colocHintPearsonBelow")],
                          ["r (above thr)", m.pearson_r_above, 4, t(lang, "colocHintPearsonAbove")],
                          ["Spearman ρ", m.spearman_rho, 4, t(lang, "colocHintSpearman")],
                          ["Kendall τ-b", m.kendall_tau, 4, t(lang, "colocHintKendall")],
                          ["R²", m.r2, 4, t(lang, "colocHintPearson")],
                          ["Manders M1", m.manders_m1, 4, t(lang, "colocHintM1M2")],
                          ["Manders M2", m.manders_m2, 4, t(lang, "colocHintM1M2")],
                          ["Coloc Area", `${fmt(m.coloc_area_pct, 2)}%`, -1, undefined],
                          ["tM1", m.manders_tm1, 4, t(lang, "colocHintTm1")],
                          ["tM2", m.manders_tm2, 4, t(lang, "colocHintTm2")],
                          ["Li's ICQ", m.icq, 4, t(lang, "colocHintIcq")],
                        ] as [string, number | string | null, number, string | undefined][]
                      ).map(([label, val, digits, hint]) => (
                        <div key={label} title={hint} className="rounded-lg bg-[var(--bg)] px-2.5 py-1.5">
                          <p className="text-2xs text-[var(--text-dim)]">{label}</p>
                          <p className="font-mono font-semibold">
                            {digits === -1 ? String(val) : fmt(val as number | null, digits)}
                          </p>
                          {label === "Li's ICQ" && icqStatus(m.icq) && (
                            <p className="text-[10px] text-[var(--accent)]">{icqStatus(m.icq)}</p>
                          )}
                        </div>
                      ))}
                    </div>

                    {/* Coloc 2 Costes Significance Test */}
                    <div className="flex items-center justify-between gap-2 rounded-xl bg-[var(--bg)] px-3 py-2 text-xs" title={t(lang, "colocHintCostesP")}>
                      <div className="min-w-0">
                        <p className="font-medium">{t(lang, "colocRandomization")}</p>
                        {currentRegion?.randomization && !currentRegion.randomization.error ? (
                          <p className="font-mono text-2xs text-[var(--text-dim)]">
                            Costes P = {fmt(currentRegion.randomization.costes_p ?? (1 - (currentRegion.randomization.p_value ?? 1)), 2)} · PSF {currentRegion.randomization.psf_px ?? currentRegion.randomization.block_size} px · r_rand ={" "}
                            {fmt(currentRegion.randomization.r_rand_mean, 3)} ± {fmt(currentRegion.randomization.r_rand_sd, 3)} (
                            {(currentRegion.randomization.costes_p ?? 0) >= 0.95 ? t(lang, "colocSignificant") : t(lang, "colocNotSignificant")})
                          </p>
                        ) : currentRegion?.randomization?.error ? (
                          <p className="text-2xs text-[var(--danger)]">{currentRegion.randomization.error}</p>
                        ) : (
                          <p className="text-2xs text-[var(--text-dim)]">{t(lang, "colocHintCostesP")}</p>
                        )}
                      </div>
                      <button
                        type="button"
                        disabled={busyAction === "rand"}
                        onClick={() => void handleRandomization()}
                        className="shrink-0 rounded-lg border border-[var(--line-strong)] bg-[var(--bg-elev)] px-2.5 py-1 text-xs font-medium hover:border-[var(--accent)] hover:text-[var(--accent)]"
                      >
                        {busyAction === "rand" ? "…" : t(lang, "colocRunRandomization")}
                      </button>
                    </div>
                  </div>
                )}

                {/* Cytofluorogram + Direct Export */}
                {currentRegion?.cytofluorogram && (
                  <div className="grid gap-2">
                    <div className="flex items-center justify-between gap-2">
                      <h3 className="text-xs font-semibold text-[var(--text-dim)]">{t(lang, "colocCytofluorogram")}</h3>
                      <div className="flex items-center gap-1">
                        <select
                          value={figFormat}
                          onChange={(e) => setFigFormat(e.target.value as ColocFigureFormat)}
                          className="h-7 rounded-md border border-[var(--line)] bg-[var(--bg)] px-1.5 font-mono text-[11px]"
                        >
                          {FIGURE_FORMATS.map((f) => (
                            <option key={f.value} value={f.value}>
                              {f.label}
                            </option>
                          ))}
                        </select>
                        <button
                          type="button"
                          disabled={busyAction !== null}
                          onClick={() => void handleExportFigure("cytofluorogram")}
                          className="h-7 rounded-md bg-[var(--accent)] px-2 text-[11px] font-medium text-white"
                        >
                          {t(lang, "colocExportFigure")}
                        </button>
                        <button
                          type="button"
                          disabled={busyAction !== null}
                          onClick={() => void handleTable("cytofluorogram", "download", "cyto-csv")}
                          className="h-7 rounded-md border border-[var(--line)] px-2 text-[11px]"
                        >
                          CSV
                        </button>
                      </div>
                    </div>
                    <CytofluorogramCanvas region={currentRegion} chA={chAMeta} chB={chBMeta} />
                  </div>
                )}

                {/* Collapsible ICA & CCF */}
                {currentRegion?.ica && (
                  <div className="rounded-xl border border-[var(--line)]">
                    <div className="flex items-center justify-between px-3 py-2">
                      <button type="button" onClick={() => setIcaOpen((v) => !v)} className="text-xs font-semibold text-[var(--text-dim)]">
                        {t(lang, "colocIcaTitle")} {icaOpen ? "−" : "+"}
                      </button>
                      <button
                        type="button"
                        onClick={() => void handleExportFigure("ica")}
                        className="rounded border border-[var(--line)] px-2 py-0.5 text-[11px] hover:border-[var(--accent)]"
                      >
                        {t(lang, "colocExportFigure")} ({figFormat.toUpperCase()})
                      </button>
                    </div>
                    {icaOpen && (
                      <div className="border-t border-[var(--line)] p-2">
                        <IcaChartSvg region={currentRegion} chA={chAMeta} chB={chBMeta} />
                      </div>
                    )}
                  </div>
                )}

                {currentRegion?.ccf && (
                  <div className="rounded-xl border border-[var(--line)]">
                    <div className="flex items-center justify-between gap-2 px-3 py-2">
                      <button type="button" onClick={() => setCcfOpen((v) => !v)} className="text-xs font-semibold text-[var(--text-dim)]">
                        {t(lang, "colocCcfTitle")} {ccfOpen ? "−" : "+"}
                      </button>
                      <div className="flex items-center gap-1">
                        <button
                          type="button"
                          onClick={() => void handleExportFigure("ccf")}
                          className="rounded border border-[var(--line)] px-2 py-0.5 text-[11px] hover:border-[var(--accent)]"
                        >
                          {t(lang, "colocExportFigure")} ({figFormat.toUpperCase()})
                        </button>
                        <button
                          type="button"
                          onClick={() => void handleTable("ccf", "download", "ccf-csv")}
                          className="rounded border border-[var(--line)] px-2 py-0.5 text-[11px]"
                        >
                          CSV
                        </button>
                      </div>
                    </div>
                    {ccfOpen && (
                      <div className="border-t border-[var(--line)] p-2">
                        <CcfChartSvg region={currentRegion} distanceUnit={plotStyle.distance_unit} />
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* TAB 3: Group Summary & Batch Export */}
            {tab === "summary" && (
              <div className="grid gap-3">
                {/* Summary scope toggle: per FOV vs per single cell (ROI) */}
                <div className="grid grid-cols-2 gap-1 rounded-xl border border-[var(--line)] bg-[var(--bg)] p-1 text-xs">
                  <button
                    type="button"
                    onClick={() => setSummaryScope("global")}
                    className={`rounded-lg px-2 py-1.5 font-medium transition-colors ${
                      summaryScope === "global" ? "bg-[var(--bg-elev)] text-[var(--accent)] shadow-sm" : "text-[var(--text-dim)] hover:text-[var(--text)]"
                    }`}
                  >
                    {t(lang, "colocScopeGlobal")}
                    {summary?.image_total !== undefined ? ` (${summary.image_total})` : ""}
                  </button>
                  <button
                    type="button"
                    onClick={() => setSummaryScope("roi")}
                    className={`rounded-lg px-2 py-1.5 font-medium transition-colors ${
                      summaryScope === "roi" ? "bg-[var(--bg-elev)] text-[var(--accent)] shadow-sm" : "text-[var(--text-dim)] hover:text-[var(--text)]"
                    }`}
                  >
                    {t(lang, "colocScopeRoi")}
                    {summary?.roi_total !== undefined ? ` (${summary.roi_total})` : ""}
                  </button>
                </div>

                <div className="flex items-center justify-between gap-2">
                  <label className="flex items-center gap-2 text-xs text-[var(--text-dim)]">
                    <span>{t(lang, "colocGroupMetric")}</span>
                    <select
                      value={groupMetric}
                      onChange={(e) => setGroupMetric(e.target.value)}
                      className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-2 text-xs text-[var(--text)]"
                    >
                      {SUMMARY_METRICS.map((item) => (
                        <option key={item.value} value={item.value}>
                          {item.label}
                        </option>
                      ))}
                    </select>
                  </label>
                  <div className="flex items-center gap-1">
                    <select
                      value={figFormat}
                      onChange={(e) => setFigFormat(e.target.value as ColocFigureFormat)}
                      className="h-8 rounded-lg border border-[var(--line)] bg-[var(--bg)] px-1.5 font-mono text-xs"
                    >
                      {FIGURE_FORMATS.map((f) => (
                        <option key={f.value} value={f.value}>
                          {f.label}
                        </option>
                      ))}
                    </select>
                    <button
                      type="button"
                      disabled={!summary?.total || busyAction !== null}
                      onClick={() => void handleExportFigure("group_summary")}
                      className="h-8 rounded-lg bg-[var(--accent)] px-2.5 text-xs font-medium text-white disabled:opacity-40"
                    >
                      {t(lang, "colocExportFigure")}
                    </button>
                  </div>
                </div>

                {summary && summary.total > 0 && summary.groups.length > 0 ? (
                  <>
                    <ColocGroupChartSvg
                      summary={summary}
                      metric={groupMetric}
                      label={SUMMARY_METRICS.find((x) => x.value === groupMetric)?.label ?? groupMetric}
                    />
                    <div className="overflow-auto rounded-xl border border-[var(--line)]">
                      <table className="w-full text-xs">
                        <thead className="border-b border-[var(--line)] text-[var(--text-dim)]">
                          <tr>
                            <th className="px-2 py-1.5 text-left font-medium">{t(lang, "group")}</th>
                            <th className="px-2 py-1.5 text-right font-medium">{summaryScope === "roi" ? "cells" : "n"}</th>
                            <th className="px-2 py-1.5 text-right font-medium">Pearson r</th>
                            <th className="px-2 py-1.5 text-right font-medium">tM1</th>
                            <th className="px-2 py-1.5 text-right font-medium">tM2</th>
                            <th className="px-2 py-1.5 text-right font-medium">ICQ</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-[var(--line)]">
                          {summary.groups.map((g) => (
                            <tr key={g.group}>
                              <td className="max-w-[7rem] truncate px-2 py-1.5 font-medium">{g.group}</td>
                              <td
                                className="px-2 py-1.5 text-right font-mono"
                                title={summaryScope === "roi" && g.image_n !== undefined ? `${g.image_n} FOVs` : undefined}
                              >
                                {g.n}
                              </td>
                              <StatCell stat={g.metrics.pearson_r} digits={3} />
                              <StatCell stat={g.metrics.manders_tm1} digits={3} />
                              <StatCell stat={g.metrics.manders_tm2} digits={3} />
                              <StatCell stat={g.metrics.icq} digits={3} />
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </>
                ) : summaryScope === "roi" && (summary?.image_total ?? 0) > 0 ? (
                  <div className="rounded-xl border border-dashed border-[var(--line-strong)] p-4 text-center text-xs leading-5 text-[var(--text-dim)]">
                    <p>{t(lang, "colocNoRoiSummaryHint")}</p>
                  </div>
                ) : (
                  <p className="text-xs text-[var(--text-dim)]">{t(lang, "notAnalyzedYet")}</p>
                )}

                <div className="grid grid-cols-2 gap-2 pt-1">
                  <button
                    type="button"
                    disabled={!summary?.total || busyAction !== null}
                    onClick={() => void handleTable("group_column", "copy", "grp-copy")}
                    className="inline-flex min-h-9 items-center justify-center gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--bg)] px-2.5 text-xs font-medium hover:border-[var(--accent)] disabled:opacity-40"
                  >
                    {copiedMsg === "grp-copy" ? <Check size={14} className="text-emerald-500" /> : <Copy size={14} />}
                    {copiedMsg === "grp-copy" ? t(lang, "copied") : t(lang, "colocCopyPrismGroup")}
                  </button>
                  <button
                    type="button"
                    disabled={!summary?.groups.length || busyAction !== null}
                    onClick={() => void handleTable("summary", "download", "sum-csv")}
                    className="inline-flex min-h-9 items-center justify-center gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--bg)] px-2.5 text-xs font-medium hover:border-[var(--accent)] disabled:opacity-40"
                  >
                    <ExportIcon size={14} />
                    {t(lang, "colocExportSummaryCsv")}
                  </button>
                </div>

                <button
                  type="button"
                  disabled={!summary?.total || busyAction === "zip"}
                  onClick={() => void handleExportZip()}
                  className="primary-action min-h-9 w-full disabled:opacity-50"
                >
                  <ExportIcon size={16} />
                  {t(lang, "exportAnalysis")}
                </button>
              </div>
            )}
          </div>
        </Glass>
      </div>
    </Shell>
  );
}
