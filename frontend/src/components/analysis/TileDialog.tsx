import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { SpinnerGap } from "@phosphor-icons/react";
import { Modal } from "../Modal";
import { useApp } from "../../store";
import { detailMessage } from "../../lib/format";
import { loadAdjust } from "../../lib/colorAdjust";
import { colorMap } from "../../lib/imageAdjust";
import { TILE_DEFAULTS, exportIhcTiles, planIhcTiles, type TileColors, type TileParams, type TilePlan, type TileTarget } from "../../lib/api";

const STORE_KEY = "nd2utils.ihcTiles";
const MAGS = [4, 10, 20, 40];

function loadTiles(): TileParams {
  try {
    const raw = JSON.parse(localStorage.getItem(STORE_KEY) ?? "null");
    return raw ? { ...TILE_DEFAULTS, ...raw, rois: [] } : TILE_DEFAULTS;
  } catch {
    return TILE_DEFAULTS;
  }
}

function Seg<T extends string>({ value, options, onChange }: { value: T; options: [T, string][]; onChange: (v: T) => void }) {
  return (
    <div className="inline-flex rounded-xl border border-[var(--line-strong)] p-0.5">
      {options.map(([v, label]) => (
        <button
          key={v}
          type="button"
          onClick={() => onChange(v)}
          className={`rounded-lg px-2 py-1 text-xs ${v === value ? "bg-[var(--accent)] text-white" : "text-[var(--text-dim)] hover:text-[var(--text)]"}`}
        >
          {label}
        </button>
      ))}
    </div>
  );
}

function Num({ label, value, step = 1, min, max, onChange }: { label: string; value: number; step?: number; min?: number; max?: number; onChange: (v: number) => void }) {
  const [text, setText] = useState(String(value));
  useEffect(() => setText(String(value)), [value]);
  return (
    <label className="grid gap-1 text-xs text-[var(--text-dim)]">
      {label}
      <input
        type="number"
        value={text}
        step={step}
        min={min}
        max={max}
        onChange={(e) => {
          setText(e.target.value);
          const n = Number(e.target.value);
          if (e.target.value !== "" && Number.isFinite(n)) onChange(n);
        }}
        className="min-h-8 rounded-lg border border-[var(--line-strong)] bg-[var(--bg)] px-2 font-mono text-sm text-[var(--text)]"
      />
    </label>
  );
}

export function TileDialog({
  open,
  onClose,
  target,
  fileIds,
  colorIds,
  overviewUrl,
  imageSize,
}: {
  open: boolean;
  onClose: () => void;
  target: TileTarget;
  /** Analysis only: subset of images to export (default all). */
  fileIds?: string[] | null;
  /** Images whose saved colour adjustment can be drawn into the tiles. */
  colorIds?: string[];
  overviewUrl?: string | null;
  imageSize?: [number, number] | null;
}) {
  const lang = useApp((s) => s.lang);
  const zh = String(lang).startsWith("zh");
  const L = (a: string, b: string) => (zh ? a : b);
  const navigate = useNavigate();
  const [tiles, setTiles] = useState<TileParams>(loadTiles);
  const [plan, setPlan] = useState<TilePlan | null>(null);
  const [planning, setPlanning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const set = <K extends keyof TileParams>(k: K, v: TileParams[K]) => setTiles((p) => ({ ...p, [k]: v }));
  const targetKey = JSON.stringify(target);
  // Read when the dialog opens: the adjustment is changed beside the image, not here.
  const colorKey = open ? (colorIds ?? []).join() : "";
  const colors = useMemo(() => {
    const out: TileColors = {};
    for (const id of colorKey ? colorKey.split(",") : []) {
      const map = colorMap(loadAdjust(id));
      if (map) out[id] = map;
    }
    return Object.keys(out).length ? out : null;
  }, [colorKey]);
  const [withColors, setWithColors] = useState(true);

  useEffect(() => {
    if (!open) return;
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify({ ...tiles, rois: [] }));
    } catch {
      /* ignore */
    }
    const ctrl = new AbortController();
    setPlanning(true);
    setError(null);
    const h = window.setTimeout(() => {
      planIhcTiles(target, tiles, ctrl.signal)
        .then((p) => !ctrl.signal.aborted && setPlan(p))
        .catch((err) => !ctrl.signal.aborted && setError(detailMessage(err, lang)))
        .finally(() => !ctrl.signal.aborted && setPlanning(false));
    }, 400);
    return () => {
      window.clearTimeout(h);
      ctrl.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, tiles, targetKey]);

  const doExport = async () => {
    setExporting(true);
    setError(null);
    try {
      await exportIhcTiles(target, tiles, fileIds, withColors ? colors : null);
      onClose();
      navigate("/jobs");
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setExporting(false);
    }
  };

  return (
    <Modal open={open} onClose={onClose} title={L("导出小图", "Export tiles")} width={640}>
      <div className="grid gap-3 text-sm">
        <div className="grid gap-1.5">
          <Seg
            value={tiles.mode}
            onChange={(v) => set("mode", v)}
            options={[
              ["magnification", L("物镜倍数", "Magnification")],
              ["um_per_px", "µm/px"],
              ["scale", L("缩放比例", "Scale")],
            ]}
          />
          {tiles.mode === "magnification" && (
            <div className="flex flex-wrap items-end gap-1.5">
              {MAGS.map((m) => (
                <button
                  key={m}
                  type="button"
                  onClick={() => set("magnification", m)}
                  className={`min-h-8 rounded-lg border px-2.5 text-xs ${tiles.magnification === m ? "border-[var(--accent)] text-[var(--accent)]" : "border-[var(--line-strong)]"}`}
                >
                  {m}×
                </button>
              ))}
              <div className="w-24">
                <Num label={L("自定义", "Custom")} value={tiles.magnification} step={0.5} min={0.1} onChange={(v) => set("magnification", v)} />
              </div>
            </div>
          )}
          {tiles.mode === "um_per_px" && <Num label="µm/px" value={tiles.um_per_px} step={0.05} min={0.01} onChange={(v) => set("um_per_px", v)} />}
          {tiles.mode === "scale" && <Num label={L("相对原图比例", "Scale vs. original")} value={tiles.scale} step={0.05} min={0.01} max={1} onChange={(v) => set("scale", v)} />}
        </div>

        <div className="grid grid-cols-[auto_1fr_1fr_1fr] items-end gap-2">
          <Seg value={tiles.size_unit} onChange={(v) => set("size_unit", v)} options={[["px", "px"], ["um", "µm"]]} />
          <Num label={L("宽", "Width")} value={tiles.tile_w} min={16} onChange={(v) => set("tile_w", v)} />
          <Num label={L("高", "Height")} value={tiles.tile_h} min={16} onChange={(v) => set("tile_h", v)} />
          <Num label={L("重叠", "Overlap")} value={tiles.overlap} min={0} onChange={(v) => set("overlap", v)} />
        </div>

        <div className="flex flex-wrap items-end gap-3">
          <Seg
            value={tiles.region}
            onChange={(v) => set("region", v)}
            options={[
              ["tissue", L("仅组织", "Tissue")],
              ["all", L("全片", "Whole image")],
            ]}
          />
          {tiles.region === "tissue" && (
            <div className="w-32">
              <Num label={L("最小组织占比", "Min. tissue")} value={tiles.min_tissue} step={0.05} min={0} max={1} onChange={(v) => set("min_tissue", v)} />
            </div>
          )}
          <div className="w-28">
            <Num label={L("最多张数", "Max tiles")} value={tiles.max_tiles} min={1} onChange={(v) => set("max_tiles", v)} />
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-3 text-xs">
          <label className="inline-flex items-center gap-1.5">
            <input type="checkbox" checked={tiles.scale_bar} onChange={(e) => set("scale_bar", e.target.checked)} />
            {L("比例尺", "Scale bar")}
          </label>
          {tiles.scale_bar && (
            <div className="w-28">
              <Num label={L("长度 µm（0=自动）", "Length µm (0=auto)")} value={tiles.scale_bar_um ?? 0} min={0} onChange={(v) => set("scale_bar_um", v > 0 ? v : null)} />
            </div>
          )}
          {target.analysisId && (
            <label className="inline-flex items-center gap-1.5">
              <input type="checkbox" checked={tiles.overlay} onChange={(e) => set("overlay", e.target.checked)} />
              {L("叠加细胞分级", "Cell overlay")}
            </label>
          )}
          {colors && (
            <label className="inline-flex items-center gap-1.5" title={L("用于配图；测量染色请用原始颜色", "For figures; use the original colours to measure staining")}>
              <input type="checkbox" checked={withColors} onChange={(e) => setWithColors(e.target.checked)} />
              {L("应用调色", "Apply colour adjustment")}
            </label>
          )}
          <label className="inline-flex items-center gap-1.5">
            <input type="checkbox" checked={tiles.allow_upsample} onChange={(e) => set("allow_upsample", e.target.checked)} />
            {L("允许放大插值", "Allow upsampling")}
          </label>
          <Seg value={tiles.format} onChange={(v) => set("format", v)} options={[["png", "PNG"], ["jpg", "JPG"], ["tiff", "TIFF"]]} />
        </div>

        <TileOverview plan={plan} overviewUrl={overviewUrl} imageSize={imageSize} />
        <PlanLine plan={plan} busy={planning} zh={zh} />
        {error && <p className="text-xs text-[var(--danger)]">{error}</p>}

        <div className="flex justify-end gap-2">
          <button type="button" onClick={onClose} className="min-h-9 rounded-xl px-3 text-sm text-[var(--text-dim)] hover:bg-[var(--bg)]">
            {L("取消", "Cancel")}
          </button>
          <button type="button" disabled={exporting || !plan || plan.tile_count === 0} onClick={() => void doExport()} className="primary-action min-h-9 px-3 disabled:opacity-50">
            {L("导出 ZIP", "Export ZIP")}
          </button>
        </div>
      </div>
    </Modal>
  );
}

function TileOverview({ plan, overviewUrl, imageSize }: { plan: TilePlan | null; overviewUrl?: string | null; imageSize?: [number, number] | null }) {
  const extent = useMemo<[number, number] | null>(() => {
    if (imageSize) return imageSize;
    if (!plan?.tiles.length) return null;
    let w = 0;
    let h = 0;
    for (const [x, y, tw, th] of plan.tiles) {
      w = Math.max(w, x + tw);
      h = Math.max(h, y + th);
    }
    return [w, h];
  }, [plan, imageSize]);
  if (!extent || !plan) return null;
  const [W, H] = extent;
  return (
    <div className="relative max-h-64 overflow-hidden rounded-xl border border-[var(--line)] bg-black/5">
      <svg viewBox={`0 0 ${W} ${H}`} className="block max-h-64 w-full" preserveAspectRatio="xMidYMid meet">
        {overviewUrl && <image href={overviewUrl} x={0} y={0} width={W} height={H} preserveAspectRatio="none" />}
        {plan.tiles.map(([x, y, w, h], i) => (
          <rect key={i} x={x} y={y} width={w} height={h} fill="rgba(59,130,246,0.12)" stroke="#3b82f6" strokeWidth={Math.max(W, H) / 600} />
        ))}
      </svg>
    </div>
  );
}

function PlanLine({ plan, busy, zh }: { plan: TilePlan | null; busy: boolean; zh: boolean }) {
  if (!plan) return busy ? <SpinnerGap size={14} className="animate-spin" /> : null;
  return (
    <div className="grid gap-0.5 font-mono text-xs text-[var(--text-dim)]">
      <p className="flex items-center gap-1.5">
        {busy && <SpinnerGap size={12} className="animate-spin" />}
        {plan.tile_count} {zh ? "张" : "tiles"} · {plan.width}×{plan.height} px
        {plan.um_per_px != null && ` · ${plan.um_per_px.toFixed(3)} µm/px`}
        {plan.magnification != null && ` · ≈${plan.magnification.toFixed(1)}×`}
        {plan.field_um && ` · ${plan.field_um[0].toFixed(0)}×${plan.field_um[1].toFixed(0)} µm`}
        {plan.scale_bar_um != null && ` · ${zh ? "比例尺" : "bar"} ${plan.scale_bar_um} µm`}
      </p>
      {plan.capped && <p className="text-[var(--danger)]">{zh ? `已达上限，候选 ${plan.candidates} 张` : `Capped; ${plan.candidates} candidates`}</p>}
      {plan.dropped > 0 && <p>{zh ? `${plan.dropped} 张组织不足已跳过` : `${plan.dropped} skipped (low tissue)`}</p>}
    </div>
  );
}
