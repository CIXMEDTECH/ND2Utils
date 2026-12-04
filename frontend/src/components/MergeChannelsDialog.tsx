import { useEffect, useState } from "react";
import { Check, Folder, SpinnerGap, Stack, Warning } from "@phosphor-icons/react";
import { t, type MsgKey } from "../i18n";
import { mergeChannels, type MergeChannelsResult } from "../lib/api";
import { detailMessage, formatBytes, rgbCss } from "../lib/format";
import { showToast } from "../lib/moves";
import { useApp } from "../store";
import { Modal } from "./Modal";

export type MergeTarget = {
  folder?: string;
  fileIds?: string[];
  label?: string;
} | null;

type SourceAction = "archive" | "keep" | "delete";

function matchReasonKey(reason: string): MsgKey {
  if (reason === "metadata_group_id") return "mergeChannelsMatchMeta";
  if (reason === "prefix_and_metadata") return "mergeChannelsMatchPrefix";
  return "mergeChannelsMatchName";
}

export function MergeChannelsDialog({ target, onClose }: { target: MergeTarget; onClose: () => void }) {
  const lang = useApp((s) => s.lang);
  const [recursive, setRecursive] = useState(true);
  const [sourceAction, setSourceAction] = useState<SourceAction>("archive");
  const [plan, setPlan] = useState<MergeChannelsResult | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!target) return;
    let cancelled = false;
    setPlan(null);
    setError(null);
    void mergeChannels({
      folder: target.folder ?? "",
      file_ids: target.fileIds,
      recursive,
      apply: false,
    })
      .then((res) => {
        if (cancelled) return;
        setPlan(res);
        setSelectedIds(new Set(res.groups.map((g) => g.id)));
      })
      .catch((err) => {
        if (!cancelled) setError(detailMessage(err, lang));
      });
    return () => {
      cancelled = true;
    };
  }, [lang, recursive, target]);

  async function apply() {
    if (!target || busy || selectedIds.size === 0) return;
    setBusy(true);
    setError(null);
    try {
      const res = await mergeChannels({
        folder: target.folder ?? "",
        file_ids: target.fileIds,
        recursive,
        apply: true,
        group_ids: [...selectedIds],
        source_action: sourceAction,
      });
      const app = useApp.getState();
      await app.refreshFiles();
      if (res.created && res.created.length > 0) {
        app.select(res.created[0].id);
        if (res.created[0].folder) app.reveal(res.created[0].folder);
      }
      showToast(
        `${t(lang, "mergeChannelsDoneToast")} ${res.created_count ?? 0} ${t(lang, "nFiles")}`,
        res.undo ?? null,
      );
      onClose();
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setBusy(false);
    }
  }

  const groups = plan?.groups ?? null;
  const subtitle = target?.label ? `/${target.label}` : target?.folder ? `/${target.folder}` : undefined;

  return (
    <Modal open={Boolean(target)} title={t(lang, "mergeChannelsTitle")} subtitle={subtitle} onClose={onClose} width={660}>
      <p className="text-sm leading-6 text-[var(--text-dim)]">{t(lang, "mergeChannelsIntro")}</p>

      {target && !target.fileIds?.length && (
        <label className="mt-3 inline-flex cursor-pointer items-center gap-2 text-sm">
          <input type="checkbox" checked={recursive} onChange={(e) => setRecursive(e.target.checked)} />
          {t(lang, "mergeChannelsIncludeSub")}
        </label>
      )}

      <div className="mt-3 max-h-[38vh] overflow-auto rounded-xl border border-[var(--line)]">
        {error ? (
          <p className="p-4 text-sm text-[var(--danger)]">{error}</p>
        ) : groups === null ? (
          <p className="flex items-center gap-2 p-4 text-sm text-[var(--text-dim)]">
            <SpinnerGap size={16} className="animate-spin" />…
          </p>
        ) : groups.length === 0 ? (
          <p className="p-4 text-sm text-[var(--text-dim)]">{t(lang, "mergeChannelsNothing")}</p>
        ) : (
          <ul className="divide-y divide-[var(--line)]">
            {groups.map((grp) => {
              const checked = selectedIds.has(grp.id);
              return (
                <li key={grp.id} className="px-3 py-2.5 hover:bg-[var(--bg)]/40">
                  <label className="flex cursor-pointer items-start gap-2.5">
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={(e) =>
                        setSelectedIds((prev) => {
                          const next = new Set(prev);
                          if (e.target.checked) next.add(grp.id);
                          else next.delete(grp.id);
                          return next;
                        })
                      }
                      className="mt-1"
                    />
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <Stack size={15} weight="duotone" className="shrink-0 text-[var(--accent)]" />
                        <span className="truncate font-mono text-xs font-semibold text-[var(--text)]">{grp.output_name}</span>
                        <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-2xs font-medium text-[var(--accent)]">
                          {t(lang, matchReasonKey(grp.match_reason))}
                        </span>
                        {grp.folder && (
                          <span className="inline-flex items-center gap-1 font-mono text-2xs text-[var(--text-dim)]">
                            <Folder size={12} />/{grp.folder}
                          </span>
                        )}
                        <span className="ml-auto font-mono text-2xs text-[var(--text-dim)]">
                          {grp.width ?? "–"}×{grp.height ?? "–"} · {formatBytes(grp.size_bytes, lang)}
                        </span>
                      </div>
                      <div className="mt-1.5 flex flex-wrap gap-1.5">
                        {grp.channels.map((ch) => (
                          <span
                            key={ch.file_id}
                            className="inline-flex items-center gap-1.5 rounded-md border border-[var(--line)] bg-[var(--bg)] px-2 py-0.5 font-mono text-2xs"
                            title={ch.file_name}
                          >
                            <span className="h-2 w-2 rounded-full" style={{ background: rgbCss(ch.color) }} />
                            <span className="font-semibold">{ch.name}</span>
                            <span className="max-w-[14rem] truncate text-[var(--text-dim)]">{ch.file_name}</span>
                          </span>
                        ))}
                      </div>
                    </div>
                  </label>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {plan && plan.skipped_count > 0 && (
        <p className="mt-2 text-xs text-[var(--text-dim)]">
          {plan.skipped_count} {t(lang, "mergeChannelsSkipped")}
        </p>
      )}

      {groups && groups.length > 0 && (
        <div className="mt-4 grid gap-2 rounded-xl border border-[var(--line)] bg-[var(--bg)]/40 p-3">
          <span className="text-xs font-medium text-[var(--text-dim)]">{t(lang, "mergeChannelsSourceAction")}</span>
          <div className="grid gap-1.5 sm:grid-cols-3">
            {(
              [
                ["archive", "mergeChannelsActionArchive"],
                ["keep", "mergeChannelsActionKeep"],
                ["delete", "mergeChannelsActionDelete"],
              ] as const
            ).map(([action, labelKey]) => (
              <label
                key={action}
                className={`flex cursor-pointer items-center gap-2 rounded-lg border px-2.5 py-1.5 text-xs transition-colors ${
                  sourceAction === action
                    ? action === "delete"
                      ? "border-[var(--danger)] bg-[color-mix(in_srgb,var(--danger)_10%,transparent)] text-[var(--danger)]"
                      : "border-[var(--accent)] bg-[var(--accent-soft)]/60 text-[var(--text)]"
                    : "border-[var(--line)] bg-[var(--bg)] text-[var(--text-dim)]"
                }`}
              >
                <input
                  type="radio"
                  name="merge_source_action"
                  checked={sourceAction === action}
                  onChange={() => setSourceAction(action)}
                />
                <span>{t(lang, labelKey)}</span>
              </label>
            ))}
          </div>
          {sourceAction === "delete" && (
            <p className="flex items-center gap-1.5 text-xs text-[var(--danger)]">
              <Warning size={14} className="shrink-0" />
              {t(lang, "mergeChannelsDeleteWarn")}
            </p>
          )}
        </div>
      )}

      <div className="mt-4 flex justify-end gap-2">
        <button type="button" onClick={onClose} className="h-9 rounded-lg px-3 text-sm text-[var(--text-dim)] hover:bg-[var(--bg)]">
          {t(lang, "cancel")}
        </button>
        <button
          type="button"
          disabled={busy || selectedIds.size === 0}
          onClick={() => void apply()}
          className="primary-action min-h-9 gap-1.5 px-4 disabled:opacity-45"
        >
          {busy ? <SpinnerGap size={15} className="animate-spin" /> : <Check size={15} weight="bold" />}
          {t(lang, busy ? "mergeChannelsApplying" : "mergeChannelsApply")} ({selectedIds.size})
        </button>
      </div>
    </Modal>
  );
}
