import { useState } from "react";
import { ArrowLeft, ArrowRight } from "@phosphor-icons/react";
import { t } from "../i18n";
import { slideAssociatedUrl } from "../lib/api";
import type { AssociatedImage } from "../lib/types";
import { useApp } from "../store";

/** Label / macro / thumbnail images shipped with a MIRAX slide (not part of the pyramid). */
export function SlideAssociated({ id, images }: { id: string; images: AssociatedImage[] }) {
  const lang = useApp((s) => s.lang);
  const [selected, setSelected] = useState(0);
  const nameOf = (name: string) =>
    name === "label"
      ? t(lang, "slideImageLabel")
      : name === "macro"
        ? t(lang, "slideImageMacro")
        : name === "thumbnail"
          ? t(lang, "slideImageThumbnail")
          : name;
  if (!images.length) return <p className="py-3 text-sm text-[var(--text-dim)]">{t(lang, "slideNoAssociated")}</p>;
  const current = images[Math.min(selected, images.length - 1)];
  return (
    <div className="grid gap-2">
      <p className="text-xs leading-5 text-[var(--text-dim)]">{t(lang, "slideLabelHint")}</p>
      <div className="flex flex-wrap gap-1">
        {images.map((image, i) => (
          <button
            key={image.name}
            type="button"
            onClick={() => setSelected(i)}
            aria-pressed={i === selected}
            className={`rounded-lg px-2 py-1 text-xs ${i === selected ? "bg-[var(--accent)] text-white" : "bg-[var(--bg)] text-[var(--text-dim)] hover:text-[var(--text)]"}`}
          >
            {nameOf(image.name)}
          </button>
        ))}
      </div>
      <div className="overflow-hidden rounded-xl border border-[var(--line)] bg-black/5">
        <img src={slideAssociatedUrl(id, current.name)} alt={nameOf(current.name)} className="mx-auto max-h-72 w-auto max-w-full object-contain" />
      </div>
      <div className="flex items-center justify-between gap-2 text-xs text-[var(--text-dim)]">
        <span className="font-mono">
          {current.width} × {current.height} px
        </span>
        <span className="inline-flex items-center gap-1">
          <button
            type="button"
            onClick={() => setSelected((i) => (i - 1 + images.length) % images.length)}
            aria-label={t(lang, "slidePrevImage")}
            title={t(lang, "slidePrevImage")}
            className="rounded-md p-1 hover:bg-[var(--bg)]"
          >
            <ArrowLeft size={13} />
          </button>
          <button
            type="button"
            onClick={() => setSelected((i) => (i + 1) % images.length)}
            aria-label={t(lang, "slideNextImage")}
            title={t(lang, "slideNextImage")}
            className="rounded-md p-1 hover:bg-[var(--bg)]"
          >
            <ArrowRight size={13} />
          </button>
        </span>
      </div>
    </div>
  );
}
