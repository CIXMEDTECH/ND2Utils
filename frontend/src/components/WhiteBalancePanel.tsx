import { useState } from "react";
import { SlidersHorizontal } from "@phosphor-icons/react";
import { t } from "../i18n";
import type { ChannelDisplay } from "../lib/slide";
import { useApp } from "../store";

const BANDS: { key: "R" | "G" | "B"; index: number; className: string }[] = [
  { key: "R", index: 0, className: "text-red-500" },
  { key: "G", index: 1, className: "text-green-500" },
  { key: "B", index: 2, className: "text-blue-500" },
];

function GainSlider({ value, onChange, label, accent }: { value: number; onChange: (v: number) => void; label: string; accent: string }) {
  return (
    <label className="grid grid-cols-[1.2rem_minmax(0,1fr)_2.8rem] items-center gap-2 text-xs">
      <span className={`font-mono font-semibold ${accent}`}>{label}</span>
      <input
        type="range"
        min={0}
        max={2}
        step={0.01}
        value={value}
        onChange={(event) => onChange(Number(event.target.value))}
        className="stage-zoom-slider"
      />
      <span className="text-right font-mono tabular-nums">{value.toFixed(2)}</span>
    </label>
  );
}

/** White balance (per-channel gain) and brightness for native RGB whole-slide images. */
export function WhiteBalancePanel({
  display,
  onChange,
}: {
  display: ChannelDisplay[];
  onChange: (next: ChannelDisplay[]) => void;
}) {
  const lang = useApp((s) => s.lang);
  const [open, setOpen] = useState(false);
  const gains = display.slice(0, 3).map((d) => d.gain ?? 1);
  const brightness = display[0]?.brightness ?? 1;
  const patchGain = (index: number, value: number) =>
    onChange(display.map((d, i) => (i === index ? { ...d, gain: value } : d)));
  const patchBrightness = (value: number) => onChange(display.map((d) => ({ ...d, brightness: value })));
  return (
    <div className="rounded-xl border border-[var(--line)]">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full items-center gap-2 px-2.5 py-2 text-sm font-medium text-[var(--text-dim)] hover:text-[var(--text)]"
      >
        <SlidersHorizontal size={13} />
        {t(lang, "whiteBalance")}
        <span className="ml-auto font-mono text-2xs">
          {gains.map((v) => v.toFixed(2)).join(" / ")}
        </span>
      </button>
      {open && (
        <div className="grid gap-2 border-t border-[var(--line)] px-2.5 py-2.5">
          <p className="text-2xs leading-4 text-[var(--text-dim)]">{t(lang, "whiteBalanceHint")}</p>
          {BANDS.map(({ key, index, className }) => (
            <GainSlider
              key={key}
              label={key}
              accent={className}
              value={gains[index] ?? 1}
              onChange={(v) => patchGain(index, v)}
            />
          ))}
          <GainSlider
            label={t(lang, "brightness").slice(0, 1)}
            accent="text-[var(--text)]"
            value={brightness}
            onChange={patchBrightness}
          />
          <button
            type="button"
            onClick={() => onChange(display.map((d) => ({ ...d, gain: 1, brightness: 1 })))}
            className="justify-self-start rounded-md px-1.5 py-0.5 text-xs text-[var(--accent)] hover:bg-[var(--accent-soft)]"
          >
            {t(lang, "balanceReset")}
          </button>
        </div>
      )}
    </div>
  );
}
