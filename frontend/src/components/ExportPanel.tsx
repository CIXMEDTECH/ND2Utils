import { useEffect, useState } from "react";
import { ArrowRight, WarningCircle } from "@phosphor-icons/react";
import { useNavigate } from "react-router-dom";
import { t } from "../i18n";
import { startExport } from "../lib/api";
import { detailMessage } from "../lib/format";
import type { ChannelEdit, ExportFormat, LutSetting } from "../lib/types";
import { useApp } from "../store";
import { Guide } from "./Guide";

export function ExportPanel({
  fileIds,
  originalFileIds,
  folders = [],
  fileCount,
  originalFileCount,
  originalOnly = false,
  coords,
  luts,
  visible,
  cropsByFile,
  channelEditsByFile,
  scaleBarUm,
}: {
  fileIds: string[];
  /** All selected file IDs (including slides), used when exporting original files as-is. */
  originalFileIds?: string[];
  /** Workspace folders to export recursively (resolved on the server). */
  folders?: string[];
  /** Number of non-slide files the export covers, when it differs from fileIds.length (folders). */
  fileCount?: number;
  /** Total number of files including slides, used when exporting original files as-is. */
  originalFileCount?: number;
  /** True when the selection only contains slide files (only original export is supported here). */
  originalOnly?: boolean;
  coords?: { t: number; z: number; p: number };
  luts?: LutSetting[];
  visible?: boolean[];
  cropsByFile?: Record<string, { x: number; y: number; w: number; h: number; ratio_label?: string }>;
  channelEditsByFile?: Record<string, ChannelEdit[]>;
  /** One scale bar length for every exported image (Studio projects of one magnification). */
  scaleBarUm?: number | null;
}) {
  const lang = useApp((s) => s.lang);
  const displayColors = useApp((s) => s.displayColors);
  const nav = useNavigate();
  const refreshJobs = useApp((s) => s.refreshJobs);
  const [format, setFormat] = useState<ExportFormat>(originalOnly ? "original" : "ome-tiff");
  const [scope, setScope] = useState<"current" | "all">("current");
  const [channelsMode, setChannelsMode] = useState<"composite" | "split" | "both">("composite");
  const [useFileLut, setUseFileLut] = useState(true);
  const [scaleBar, setScaleBar] = useState(true);
  const [separateScaleBar, setSeparateScaleBar] = useState(true);
  const [flatStructure, setFlatStructure] = useState(false);
  const [includeMetadata, setIncludeMetadata] = useState(true);
  const [jpegQuality, setJpegQuality] = useState(90);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (originalOnly) setFormat("original");
  }, [originalOnly]);

  const isOriginal = format === "original";
  const display = format === "png" || format === "jpeg" || format === "tiff";
  const activeFileIds = isOriginal ? (originalFileIds ?? fileIds) : fileIds;
  const count = isOriginal
    ? (originalFileCount ?? (originalFileIds ? originalFileIds.length : (fileCount ?? fileIds.length)))
    : (fileCount ?? fileIds.length);

  async function run() {
    if (!count || busy) return;
    setBusy(true);
    setError(null);
    try {
      await startExport(
        isOriginal
          ? {
              file_ids: activeFileIds,
              folders,
              format: "original",
              flat_structure: flatStructure,
              include_metadata: false,
              scale_bar: false,
              separate_scale_bar: false,
            }
          : {
              file_ids: activeFileIds,
              folders,
              format,
              scope,
              channels_mode: channelsMode,
              // OME-TIFF packages also contain viewable 8-bit companions; they get the scale bar too.
              scale_bar: scaleBar,
              scale_bar_um: scaleBarUm ?? undefined,
              separate_scale_bar: separateScaleBar,
              flat_structure: flatStructure,
              include_metadata: includeMetadata,
              use_file_lut: useFileLut,
              display_color_overrides:
                !useFileLut && Object.keys(displayColors.overrides).length > 0 ? displayColors.overrides : undefined,
              burn_lut: false,
              jpeg_quality: jpegQuality,
              coords: coords ?? { t: 0, z: 0, p: 0 },
              luts: luts ? Object.fromEntries(luts.map((lut, index) => [String(index), lut])) : undefined,
              visible: visible ?? luts?.map((lut) => lut.visible),
              crops_by_file: cropsByFile,
              channel_edits_by_file: channelEditsByFile,
            },
      );
      await refreshJobs();
      nav("/jobs");
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusy(false);
    }
  }

  const selectClass = "h-10 rounded-xl border border-[var(--line)] bg-[var(--bg)] px-3 text-base text-[var(--text)] transition-colors hover:border-[var(--line-strong)] focus:border-[var(--accent)]";

  return (
    <div className="flex flex-col gap-4">
      <label className="grid gap-1.5 text-xs font-medium text-[var(--text-dim)]">
        {t(lang, "format")}
        <select value={format} onChange={(event) => setFormat(event.target.value as ExportFormat)} className={selectClass}>
          <option value="ome-tiff" disabled={originalOnly}>OME-TIFF</option>
          <option value="tiff" disabled={originalOnly}>TIFF</option>
          <option value="png" disabled={originalOnly}>PNG</option>
          <option value="jpeg" disabled={originalOnly}>JPEG</option>
          <option value="original">{t(lang, "originalFile")}</option>
        </select>
      </label>

      <Guide
        title="export"
        body={
          isOriginal
            ? "originalHint"
            : format === "ome-tiff"
              ? "omeHint"
              : format === "tiff"
                ? "tiffHint"
                : "displayWarn"
        }
      />

      {!isOriginal && (
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-1">
          <label className="grid gap-1.5 text-xs font-medium text-[var(--text-dim)]">
            {t(lang, "scope")}
            <select value={scope} onChange={(event) => setScope(event.target.value as typeof scope)} className={selectClass}>
              <option value="current">{t(lang, "currentPlane")}</option>
              <option value="all">{t(lang, "allPlanes")}</option>
            </select>
          </label>
          <label className="grid gap-1.5 text-xs font-medium text-[var(--text-dim)]">
            {t(lang, "chMode")}
            <select value={channelsMode} onChange={(event) => setChannelsMode(event.target.value as typeof channelsMode)} className={selectClass}>
              <option value="composite">{t(lang, display ? "composite" : "multiChannelFile")}</option>
              <option value="split">{t(lang, "splitCh")}</option>
              <option value="both">{t(lang, "both")}</option>
            </select>
          </label>
        </div>
      )}

      {(!isOriginal || count > 1 || folders.length > 0) && (
        <div className="grid gap-2 rounded-xl bg-[var(--bg)] p-3">
          {!isOriginal && (
            <>
              <label className="flex cursor-pointer items-start gap-2.5 text-sm leading-5">
                <input type="checkbox" checked={useFileLut} onChange={(event) => setUseFileLut(event.target.checked)} className="mt-0.5" />
                <span>
                  <span className="block">{t(lang, "exportUseFileLut")}</span>
                  <span className="mt-0.5 block text-xs leading-4 text-[var(--text-dim)]">{t(lang, "exportUseFileLutHint")}</span>
                </span>
              </label>
              <label className="flex cursor-pointer items-start gap-2.5 text-sm leading-5">
                <input type="checkbox" checked={includeMetadata} onChange={(event) => setIncludeMetadata(event.target.checked)} className="mt-0.5" />
                {t(lang, "includeMeta")}
              </label>
              <label className="flex cursor-pointer items-start gap-2.5 text-sm leading-5">
                <input type="checkbox" checked={scaleBar} onChange={(event) => setScaleBar(event.target.checked)} className="mt-0.5" />
                {t(lang, "scaleBar")}
              </label>
              <label className="flex cursor-pointer items-start gap-2.5 text-sm leading-5">
                <input type="checkbox" checked={separateScaleBar} onChange={(event) => setSeparateScaleBar(event.target.checked)} className="mt-0.5" />
                {t(lang, "separateScaleBar")}
              </label>
            </>
          )}
          <label className="flex cursor-pointer items-start gap-2.5 text-sm leading-5">
            <input type="checkbox" checked={flatStructure} onChange={(event) => setFlatStructure(event.target.checked)} className="mt-0.5" />
            {t(lang, "flatStructure")}
          </label>
        </div>
      )}

      {format === "jpeg" && (
        <label className="grid gap-2 overflow-hidden text-xs font-medium text-[var(--text-dim)]">
          <span className="flex items-center justify-between">
            {t(lang, "jpegQ")}
            <span className="font-mono tabular-nums text-[var(--text)]">{jpegQuality}</span>
          </span>
          <input type="range" min={60} max={98} value={jpegQuality} onChange={(event) => setJpegQuality(Number(event.target.value))} />
        </label>
      )}

      {error && (
        <p role="alert" className="flex items-start gap-1.5 text-sm leading-5 text-[var(--danger)]">
          <WarningCircle size={15} className="mt-0.5 shrink-0" />
          {error}
        </p>
      )}

      <button
        type="button"
        disabled={busy || !count}
        onClick={() => void run()}
        className="group inline-flex min-h-11 items-center justify-between rounded-xl bg-[var(--accent)] px-4 text-base font-semibold text-white shadow-[0_10px_24px_var(--accent-glow)] transition-all duration-200 hover:-translate-y-0.5 hover:bg-[var(--accent-strong)] hover:shadow-[0_14px_30px_var(--accent-glow)] active:scale-[0.98] disabled:translate-y-0 disabled:opacity-40"
      >
        <span className="inline-flex items-center gap-2">
          {busy && (
            <span className="spinner h-3.5 w-3.5 rounded-full border border-white/35 border-t-white" />
          )}
          {busy ? t(lang, "jobRunning") : t(lang, "startExport")}
        </span>
        <span className="inline-flex items-center gap-2 font-mono text-2xs font-normal text-white/72">
          {count} {t(lang, "nFiles")}
          <ArrowRight size={13} className="transition-transform duration-300 group-hover:translate-x-0.5" />
        </span>
      </button>
    </div>
  );
}
