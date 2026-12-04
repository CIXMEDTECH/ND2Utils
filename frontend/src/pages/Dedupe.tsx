import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import {
  ArrowCounterClockwise,
  ArrowLeft,
  Check,
  CheckCircle,
  CopySimple,
  DownloadSimple,
  Eye,
  Folder,
  FolderOpen,
  GearSix,
  ImageSquare,
  ShieldCheck,
  SpinnerGap,
  Trash,
  Warning,
  WarningCircle,
  X,
} from "@phosphor-icons/react";
import { Glass } from "../components/Glass";
import { ConfirmDialog, Modal } from "../components/Modal";
import { MoveToast } from "../components/MoveToast";
import { Shell } from "../components/Shell";
import { t, type MsgKey } from "../i18n";
import {
  applyDedupe,
  cancelDedupeJob,
  clientSettings,
  createDedupeJob,
  dedupeArtifactUrl,
  dedupeReportUrl,
  deleteDedupeJob,
  getDedupeJob,
  getDupeLensEngines,
  listDedupeJobs,
  previewDedupeGroups,
  reviewDedupeFinding,
  thumbUrl,
  undoMove,
  type ServerSettings,
} from "../lib/api";
import { detailMessage, formatBytes, formatDateTime, rgbCss } from "../lib/format";
import { showToast } from "../lib/moves";
import type {
  DedupeCluster,
  DedupeFieldGroup,
  DedupeFileSnapshot,
  DedupeGroupPreview,
  DedupeJob,
  DedupePair,
  DupeLensEngine,
  Lang,
} from "../lib/types";
import { useApp } from "../store";

interface DedupeLaunchState {
  fileIds?: string[];
  folders?: string[];
  name?: string;
}

const ACTIVE_STATUSES = new Set<DedupeJob["status"]>(["queued", "preparing", "uploading", "running"]);

function stageLabel(status: DedupeJob["status"], lang: Lang): string {
  const map: Record<DedupeJob["status"], MsgKey> = {
    queued: "dedupeStageQueued",
    preparing: "dedupeStagePreparing",
    uploading: "dedupeStageUploading",
    running: "dedupeStageRunning",
    done: "dedupeStageDone",
    error: "dedupeStageError",
    cancelled: "dedupeStageCancelled",
  };
  return t(lang, map[status] ?? "dedupeStageQueued");
}

function resolveGroupMap(job: DedupeJob | null): Record<string, DedupeFieldGroup> {
  if (!job) return {};
  if (job.field_groups && Object.keys(job.field_groups).length > 0) return job.field_groups;
  const snapshots = job.file_snapshots ?? {};
  const fallback: Record<string, DedupeFieldGroup> = {};
  for (const [fid, snap] of Object.entries(snapshots)) {
    fallback[fid] = {
      id: fid,
      name: snap.current_name || snap.name,
      folder: snap.current_folder ?? snap.folder,
      file_ids: [fid],
      live_file_ids: snap.exists !== false ? [fid] : [],
      exists: snap.exists !== false,
      channels: (snap.channels ?? []).map((c) => c.name),
      primary_file_id: fid,
      size_bytes: snap.size_bytes,
      width: snap.width,
      height: snap.height,
      cropped: snap.cropped,
      created_at: snap.created_at,
      acquired: snap.acquired,
    };
  }
  return fallback;
}

function groupLiveFileIds(group: DedupeFieldGroup, snapshots: Record<string, DedupeFileSnapshot>): string[] {
  if (group.live_file_ids) return group.live_file_ids;
  return group.file_ids.filter((fid) => snapshots[fid]?.exists !== false);
}

function defaultRemovalGroupSet(job: DedupeJob, includeReview: boolean): Set<string> {
  const out = new Set<string>();
  const groups = resolveGroupMap(job);
  const snapshots = job.file_snapshots ?? {};
  for (const cluster of job.clusters ?? []) {
    if (!includeReview && cluster.max_status !== "high_confidence") continue;
    const memberGroups = cluster.group_ids?.length ? cluster.group_ids : cluster.file_ids;
    const liveGroups = memberGroups.filter((gid) => {
      const grp = groups[gid];
      return grp ? groupLiveFileIds(grp, snapshots).length > 0 : snapshots[gid]?.exists !== false;
    });
    if (liveGroups.length < 2) continue;
    const preferredKeep = cluster.recommended_keep_group || cluster.recommended_keep;
    const keepId = liveGroups.includes(preferredKeep) ? preferredKeep : liveGroups[0];
    for (const gid of liveGroups) {
      if (gid !== keepId) out.add(gid);
    }
  }
  return out;
}

const VISUAL_ORDER = ["overlay", "side_by_side", "difference", "heatmap", "matches", "aligned_a", "aligned_b"];

function sortVisualKeys(visuals: Record<string, string>): string[] {
  const keys = Object.keys(visuals);
  return keys.sort((a, b) => {
    const ia = VISUAL_ORDER.indexOf(a);
    const ib = VISUAL_ORDER.indexOf(b);
    if (ia === -1 && ib === -1) return a.localeCompare(b);
    if (ia === -1) return 1;
    if (ib === -1) return -1;
    return ia - ib;
  });
}

function SnapThumb({ snap }: { snap: DedupeFileSnapshot }) {
  const [failed, setFailed] = useState(false);
  if (failed || snap.exists === false) {
    return (
      <span className="flex h-full w-full items-center justify-center text-[var(--text-dim)]/50">
        <ImageSquare size={22} weight="duotone" />
      </span>
    );
  }
  return (
    <img
      src={thumbUrl({ id: snap.id, prepared_at: snap.prepared_at })}
      alt=""
      loading="lazy"
      decoding="async"
      onError={() => setFailed(true)}
      className="h-full w-full object-contain"
    />
  );
}

// --- /dedupe --------------------------------------------------------------------------------

export function DedupeHub() {
  const lang = useApp((s) => s.lang);
  const files = useApp((s) => s.files);
  const folders = useApp((s) => s.folders);
  const refreshFiles = useApp((s) => s.refreshFiles);
  const location = useLocation();
  const nav = useNavigate();

  const launch = (location.state as DedupeLaunchState | null) ?? null;
  const [serverInfo, setServerInfo] = useState<ServerSettings | null>(null);
  const [engines, setEngines] = useState<DupeLensEngine[]>([]);
  const [jobs, setJobs] = useState<DedupeJob[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [name, setName] = useState(() => launch?.name ?? "");
  const [pickedFolders, setPickedFolders] = useState<Set<string>>(() => new Set(launch?.folders ?? []));
  const [preselectedIds, setPreselectedIds] = useState<string[]>(() => launch?.fileIds ?? []);
  const [autoGroup, setAutoGroup] = useState(true);
  const [groupPreview, setGroupPreview] = useState<DedupeGroupPreview | null>(null);
  const [selectedEngines, setSelectedEngines] = useState<string[]>([]);
  const [uploadMode, setUploadMode] = useState<"channels" | "composite">("channels");
  const [submitting, setSubmitting] = useState(false);

  const loadJobs = useCallback(() => {
    void listDedupeJobs()
      .then(setJobs)
      .catch((err) => setError(detailMessage(err, lang)));
  }, [lang]);

  useEffect(() => {
    if (!files.length) void refreshFiles().catch(() => undefined);
  }, [files.length, refreshFiles]);

  useEffect(() => {
    loadJobs();
  }, [loadJobs]);

  useEffect(() => {
    const hasActive = Boolean(jobs?.some((j) => ACTIVE_STATUSES.has(j.status)));
    if (!hasActive) return;
    const handle = window.setInterval(loadJobs, 2000);
    return () => window.clearInterval(handle);
  }, [jobs, loadJobs]);

  useEffect(() => {
    let cancelled = false;
    void clientSettings()
      .then((s) => {
        if (cancelled) return;
        setServerInfo(s);
        setSelectedEngines((prev) => (prev.length ? prev : [s.dupelens_engine || "dupelens-scientific"]));
        if (s.dupelens_configured) {
          void getDupeLensEngines()
            .then((res) => {
              if (cancelled) return;
              setEngines(res.engines);
              const def = res.default_engine || s.dupelens_engine;
              if (res.engines.some((e) => e.id === def && e.available)) {
                setSelectedEngines([def]);
              } else if (res.engines.find((e) => e.available)) {
                setSelectedEngines([res.engines.find((e) => e.available)!.id]);
              }
            })
            .catch(() => undefined);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  const folderCounts = useMemo(() => {
    const map = new Map<string, number>();
    const allFolders = ["", ...folders.filter((f) => f !== "")];
    for (const folder of allFolders) {
      const count = files.filter((f) => !folder || f.folder === folder || f.folder.startsWith(`${folder}/`)).length;
      if (count > 0) map.set(folder, count);
    }
    return map;
  }, [files, folders]);

  const selectableFolders = useMemo(() => {
    const list: string[] = [];
    if (files.some((f) => !f.folder)) list.push("");
    for (const f of folders) {
      if (f && (folderCounts.get(f) ?? 0) > 0) list.push(f);
    }
    return list;
  }, [files, folderCounts, folders]);

  const resolvedSelectedCount = useMemo(() => {
    if (preselectedIds.length > 0) {
      const folderSet = [...pickedFolders];
      const ids = new Set(preselectedIds);
      for (const f of files) {
        if (folderSet.some((dir) => !dir || f.folder === dir || f.folder.startsWith(`${dir}/`))) {
          ids.add(f.id);
        }
      }
      return ids.size;
    }
    const folderList = [...pickedFolders];
    if (!folderList.length) return 0;
    return files.filter((f) => folderList.some((dir) => !dir || f.folder === dir || f.folder.startsWith(`${dir}/`))).length;
  }, [files, pickedFolders, preselectedIds]);

  const selectionKey = `${preselectedIds.join(",")}|${[...pickedFolders].sort().join(",")}|${autoGroup}|${files.length}`;
  useEffect(() => {
    if (resolvedSelectedCount === 0) {
      setGroupPreview(null);
      return;
    }
    let cancelled = false;
    const handle = window.setTimeout(() => {
      void previewDedupeGroups({
        file_ids: preselectedIds,
        folders: [...pickedFolders],
        auto_group: autoGroup,
      })
        .then((res) => {
          if (!cancelled) setGroupPreview(res);
        })
        .catch(() => undefined);
    }, 180);
    return () => {
      cancelled = true;
      window.clearTimeout(handle);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectionKey]);

  const configured = serverInfo?.dupelens_configured ?? true;
  const effectiveGroupCount = groupPreview ? groupPreview.group_count : resolvedSelectedCount;

  async function startScan() {
    if (submitting || !configured || effectiveGroupCount < 2) return;
    setSubmitting(true);
    setError(null);
    try {
      const folderArr = [...pickedFolders];
      const fallbackName =
        name.trim() ||
        (folderArr.length ? folderArr.map((f) => f.split("/").pop() || t(lang, "workspaceRoot")).join(" · ") : `${resolvedSelectedCount} ${t(lang, "nFiles")}`);
      const job = await createDedupeJob({
        name: fallbackName,
        file_ids: preselectedIds,
        folders: folderArr,
        engine_ids: selectedEngines,
        upload_mode: uploadMode,
        auto_group: autoGroup,
      });
      nav(`/dedupe/${job.id}`);
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Shell dense>
      <main className="mx-auto max-w-5xl px-5 py-10 sm:py-14">
        <div className="border-b border-[var(--line)] pb-6">
          <p className="font-mono text-2xs uppercase tracking-[0.16em] text-[var(--accent)]">{t(lang, "dedupeEyebrow")}</p>
          <h1 className="mt-2 text-3xl font-semibold tracking-[-0.04em]">{t(lang, "dedupeTitle")}</h1>
          <p className="mt-2 max-w-2xl text-sm leading-6 text-[var(--text-dim)]">{t(lang, "dedupeIntro")}</p>
        </div>

        {serverInfo && !serverInfo.dupelens_configured && (
          <Glass shape="card" className="mt-6 flex flex-wrap items-center justify-between gap-4 border border-amber-500/30 bg-[color-mix(in_srgb,#f59e0b_8%,transparent)] p-4">
            <div className="flex items-start gap-3">
              <WarningCircle size={20} weight="fill" className="mt-0.5 shrink-0 text-amber-500" />
              <p className="text-sm leading-6">{t(lang, "dedupeUnconfiguredBanner")}</p>
            </div>
            <Link
              to="/settings"
              className="inline-flex h-9 items-center gap-1.5 rounded-xl bg-[var(--text)] px-3.5 text-sm font-medium text-[var(--bg)] transition-opacity hover:opacity-90"
            >
              <GearSix size={15} />
              {t(lang, "dedupeGoSettings")}
            </Link>
          </Glass>
        )}

        <div className="mt-7 grid gap-6 lg:grid-cols-[minmax(0,1.05fr)_minmax(0,0.95fr)]">
          {/* New scan form */}
          <Glass as="section" shape="card" className="p-5 sm:p-6">
            <div className="flex items-center gap-2.5">
              <span className="flex h-9 w-9 items-center justify-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]">
                <CopySimple size={18} weight="duotone" />
              </span>
              <h2 className="text-md font-semibold">{t(lang, "dedupeNewScan")}</h2>
            </div>

            <div className="mt-5 grid gap-4">
              <label className="grid gap-1.5 text-sm">
                <span className="text-[var(--text-dim)]">{t(lang, "dedupeScanName")}</span>
                <input
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder={t(lang, "dedupeScanNamePlaceholder")}
                  className="h-9 rounded-xl border border-[var(--line)] bg-[var(--bg)] px-3 text-sm focus:border-[var(--accent)] focus:outline-none"
                />
              </label>

              <div>
                <div className="flex items-center justify-between gap-2 text-sm">
                  <span className="text-[var(--text-dim)]">{t(lang, "dedupeSourceMode")}</span>
                  <div className="flex items-center gap-2 text-xs">
                    {preselectedIds.length > 0 ? (
                      <button
                        type="button"
                        onClick={() => setPreselectedIds([])}
                        className="text-[var(--accent)] hover:underline"
                      >
                        {t(lang, "dedupeClearPreselected")}
                      </button>
                    ) : (
                      <>
                        <button
                          type="button"
                          onClick={() => setPickedFolders(new Set(selectableFolders))}
                          className="text-[var(--accent)] hover:underline"
                        >
                          {t(lang, "dedupeSelectAllFolders")}
                        </button>
                        {pickedFolders.size > 0 && (
                          <button
                            type="button"
                            onClick={() => setPickedFolders(new Set())}
                            className="text-[var(--text-dim)] hover:text-[var(--text)]"
                          >
                            {t(lang, "dedupeClearFolders")}
                          </button>
                        )}
                      </>
                    )}
                  </div>
                </div>

                {preselectedIds.length > 0 && (
                  <div className="mt-2 rounded-xl border border-[var(--accent)]/30 bg-[var(--accent-soft)]/50 px-3 py-2 text-xs">
                    <span className="font-medium text-[var(--accent)]">
                      {t(lang, "dedupeSelectedFiles")}: {preselectedIds.length} {t(lang, "nFiles")}
                    </span>
                  </div>
                )}

                <div className="mt-2 max-h-52 overflow-auto rounded-xl border border-[var(--line)] bg-[var(--bg)]/40 p-1.5">
                  {selectableFolders.length === 0 ? (
                    <p className="p-3 text-sm text-[var(--text-dim)]">{t(lang, "emptyFiles")}</p>
                  ) : (
                    selectableFolders.map((folder) => {
                      const checked = pickedFolders.has(folder);
                      const count = folderCounts.get(folder) ?? 0;
                      return (
                        <label key={folder || "__root__"} className="flex cursor-pointer items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-sm hover:bg-[var(--bg-elev)]">
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={(e) =>
                              setPickedFolders((prev) => {
                                const next = new Set(prev);
                                if (e.target.checked) next.add(folder);
                                else next.delete(folder);
                                return next;
                              })
                            }
                          />
                          <Folder size={16} weight="duotone" className="shrink-0 text-[var(--accent)]" />
                          <span className="min-w-0 flex-1 truncate">{folder ? `/${folder}` : t(lang, "workspaceRoot")}</span>
                          <span className="font-mono text-xs text-[var(--text-dim)]">{count}</span>
                        </label>
                      );
                    })
                  )}
                </div>

                <label className="mt-2.5 flex cursor-pointer items-start gap-2 rounded-xl border border-[var(--line)] bg-[var(--bg)]/40 px-3 py-2 text-xs leading-5">
                  <input
                    type="checkbox"
                    checked={autoGroup}
                    onChange={(e) => setAutoGroup(e.target.checked)}
                    className="mt-0.5"
                  />
                  <span>{t(lang, "dedupeAutoGroup")}</span>
                </label>
              </div>

              <div>
                <span className="text-sm text-[var(--text-dim)]">{t(lang, "dedupeUploadMode")}</span>
                <div className="mt-1.5 grid gap-1.5">
                  {(
                    [
                      ["channels", "dedupeModeChannels"],
                      ["composite", "dedupeModeComposite"],
                    ] as const
                  ).map(([mode, labelKey]) => (
                    <label
                      key={mode}
                      className={`flex cursor-pointer items-center gap-2.5 rounded-xl border px-3 py-2 text-xs transition-colors ${
                        uploadMode === mode
                          ? "border-[var(--accent)] bg-[var(--accent-soft)]/50 text-[var(--text)]"
                          : "border-[var(--line)] bg-[var(--bg)]/40 text-[var(--text-dim)] hover:text-[var(--text)]"
                      }`}
                    >
                      <input
                        type="radio"
                        name="upload_mode"
                        checked={uploadMode === mode}
                        onChange={() => setUploadMode(mode)}
                      />
                      <span>{t(lang, labelKey)}</span>
                    </label>
                  ))}
                </div>
              </div>

              {engines.length > 0 && (
                <div>
                  <span className="text-sm text-[var(--text-dim)]">{t(lang, "dedupeEngines")}</span>
                  <div className="mt-1.5 flex flex-wrap gap-2">
                    {engines.map((eng) => {
                      const active = selectedEngines.includes(eng.id);
                      return (
                        <button
                          key={eng.id}
                          type="button"
                          disabled={!eng.available}
                          onClick={() =>
                            setSelectedEngines((prev) => {
                              if (prev.includes(eng.id)) {
                                return prev.length > 1 ? prev.filter((x) => x !== eng.id) : prev;
                              }
                              return [...prev, eng.id];
                            })
                          }
                          aria-pressed={active}
                          className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-mono text-xs transition-colors disabled:opacity-40 ${
                            active
                              ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                              : "border-[var(--line)] bg-[var(--bg)] text-[var(--text-dim)] hover:text-[var(--text)]"
                          }`}
                        >
                          {active && <Check size={12} weight="bold" />}
                          <span>{eng.id}</span>
                          {eng.quota_units != null && <span className="opacity-70">({eng.quota_units})</span>}
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              {error && (
                <p role="alert" className="rounded-xl bg-[color-mix(in_srgb,var(--danger)_10%,transparent)] px-3 py-2 text-sm text-[var(--danger)]">
                  {error}
                </p>
              )}

              <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--line)] pt-4">
                <div className="grid gap-0.5 font-mono text-xs text-[var(--text-dim)]">
                  <span>
                    {t(lang, "dedupeSelectedCount")}: <strong className="text-[var(--text)]">{resolvedSelectedCount}</strong>
                    {resolvedSelectedCount > 0 && (
                      <>
                        {" · "}
                        {t(lang, "dedupeGroupCount")}:{" "}
                        <strong className="text-[var(--accent)]">
                          {effectiveGroupCount} {t(lang, "dedupeGroupUnit")}
                        </strong>
                      </>
                    )}
                  </span>
                  {groupPreview && groupPreview.multi_file_groups > 0 && (
                    <span className="text-2xs text-emerald-600 dark:text-emerald-400">
                      {groupPreview.multi_file_groups} {t(lang, "dedupeMultiFileGroupsHint")}
                    </span>
                  )}
                  {resolvedSelectedCount > 0 && effectiveGroupCount < 2 && (
                    <span className="text-2xs text-amber-600 dark:text-amber-400">{t(lang, "dedupeNeedTwoGroups")}</span>
                  )}
                </div>
                <button
                  type="button"
                  disabled={submitting || !configured || effectiveGroupCount < 2}
                  onClick={() => void startScan()}
                  className="primary-action min-h-10 gap-2 px-5 disabled:opacity-45"
                >
                  {submitting ? <SpinnerGap size={16} className="animate-spin" /> : <CopySimple size={16} />}
                  {t(lang, submitting ? "dedupeStarting" : "dedupeStartScan")}
                </button>
              </div>
            </div>
          </Glass>

          {/* Recent scans */}
          <section>
            <h2 className="text-sm font-semibold text-[var(--text-dim)]">{t(lang, "dedupeHistory")}</h2>
            {jobs === null ? (
              <div className="mt-3 grid gap-3">
                <div className="h-20 animate-pulse rounded-2xl bg-[var(--bg-elev)]" />
                <div className="h-20 animate-pulse rounded-2xl bg-[var(--bg-elev)]" />
              </div>
            ) : jobs.length === 0 ? (
              <Glass shape="card" className="mt-3 p-6 text-center text-sm leading-6 text-[var(--text-dim)]">
                {t(lang, "dedupeNoJobs")}
              </Glass>
            ) : (
              <ul className="mt-3 grid gap-3">
                {jobs.map((job) => {
                  const active = ACTIVE_STATUSES.has(job.status);
                  const grpCount = job.group_count ?? job.summary.total_groups ?? job.file_count;
                  return (
                    <li key={job.id}>
                      <Glass shape="card" className="flex items-start gap-3 p-4">
                        <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]">
                          {active ? <SpinnerGap size={19} className="animate-spin" /> : <CopySimple size={19} weight="duotone" />}
                        </span>
                        <Link to={`/dedupe/${job.id}`} className="min-w-0 flex-1">
                          <div className="flex items-center gap-2">
                            <p className="truncate font-semibold">{job.name}</p>
                            <span
                              className={`shrink-0 rounded-md px-1.5 py-0.5 text-2xs font-medium ${
                                job.status === "done"
                                  ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                                  : job.status === "error"
                                    ? "bg-[color-mix(in_srgb,var(--danger)_14%,transparent)] text-[var(--danger)]"
                                    : active
                                      ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                                      : "bg-[var(--line)]/60 text-[var(--text-dim)]"
                              }`}
                            >
                              {stageLabel(job.status, lang)}
                            </span>
                          </div>
                          <p className="mt-1 text-xs text-[var(--text-dim)]">
                            {job.file_count} {t(lang, "nFiles")}
                            {grpCount !== job.file_count ? ` (${grpCount} ${t(lang, "dedupeGroupUnit")})` : ""}
                            {job.status === "done" && (
                              <>
                                {" · "}
                                {job.summary.cluster_count} {t(lang, "dedupeSummaryClusters")}
                                {job.summary.high_confidence_pairs > 0 ? ` (${job.summary.high_confidence_pairs} ${t(lang, "dedupeHighConfidence")})` : ""}
                              </>
                            )}
                            {" · "}
                            {formatDateTime(job.updated_at, lang)}
                          </p>
                          {active && (
                            <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-[var(--line)]">
                              <div className="h-full bg-[var(--accent)] transition-[width] duration-300" style={{ width: `${Math.round(job.progress * 100)}%` }} />
                            </div>
                          )}
                          {job.status === "error" && job.error && (
                            <p className="mt-1 truncate text-xs text-[var(--danger)]">{job.error}</p>
                          )}
                        </Link>
                        <button
                          type="button"
                          onClick={() => void deleteDedupeJob(job.id).then(loadJobs)}
                          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[var(--text-dim)] hover:bg-[color-mix(in_srgb,var(--danger)_10%,transparent)] hover:text-[var(--danger)]"
                          title={t(lang, "delete")}
                          aria-label={t(lang, "delete")}
                        >
                          <Trash size={16} />
                        </button>
                      </Glass>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>
        </div>
      </main>
    </Shell>
  );
}

// --- /dedupe/:jobId -------------------------------------------------------------------------

export function DedupeDetail() {
  const { jobId = "" } = useParams();
  const lang = useApp((s) => s.lang);
  const refreshFiles = useApp((s) => s.refreshFiles);
  const nav = useNavigate();

  const [job, setJob] = useState<DedupeJob | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [includeReview, setIncludeReview] = useState(false);
  const [removeGroupIds, setRemoveGroupIds] = useState<Set<string>>(() => new Set());
  const [selectionInitJob, setSelectionInitJob] = useState<string | null>(null);
  const [targetFolder, setTargetFolder] = useState("_duplicates");
  const [applying, setApplying] = useState(false);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);

  const [inspectPair, setInspectPair] = useState<DedupePair | null>(null);
  const [activeVisual, setActiveVisual] = useState<string>("");
  const [reviewing, setReviewing] = useState(false);
  const [undoingId, setUndoingId] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const next = await getDedupeJob(jobId);
      setJob(next);
      setError(null);
      if (next.status === "done" && selectionInitJob !== next.id) {
        setRemoveGroupIds(defaultRemovalGroupSet(next, includeReview));
        setSelectionInitJob(next.id);
      }
    } catch (err) {
      setError(detailMessage(err, lang));
    }
  }, [includeReview, jobId, lang, selectionInitJob]);

  useEffect(() => {
    setSelectionInitJob(null);
    void load();
  }, [jobId]); // eslint-disable-line react-hooks/exhaustive-deps

  const active = Boolean(job && ACTIVE_STATUSES.has(job.status));
  useEffect(() => {
    if (!active) return;
    const handle = window.setInterval(() => void load(), 1500);
    return () => window.clearInterval(handle);
  }, [active, load]);

  function resetSelection(nextIncludeReview: boolean, currentJob: DedupeJob | null = job) {
    setIncludeReview(nextIncludeReview);
    if (currentJob) setRemoveGroupIds(defaultRemovalGroupSet(currentJob, nextIncludeReview));
  }

  const snapshots = job?.file_snapshots ?? {};
  const groupsMap = useMemo(() => resolveGroupMap(job), [job]);
  const clusters: DedupeCluster[] = job?.clusters ?? [];
  const pairsById = useMemo(() => new Map((job?.pairs ?? []).map((p) => [p.id, p])), [job?.pairs]);

  const liveRemoveGroupIds = useMemo(
    () =>
      [...removeGroupIds].filter((gid) => {
        const grp = groupsMap[gid];
        return grp ? groupLiveFileIds(grp, snapshots).length > 0 : snapshots[gid]?.exists !== false;
      }),
    [groupsMap, removeGroupIds, snapshots],
  );

  const liveRemoveFileIds = useMemo(() => {
    const out: string[] = [];
    const seen = new Set<string>();
    for (const gid of liveRemoveGroupIds) {
      const grp = groupsMap[gid];
      const fids = grp ? groupLiveFileIds(grp, snapshots) : [gid];
      for (const fid of fids) {
        if (!seen.has(fid) && snapshots[fid]?.exists !== false) {
          seen.add(fid);
          out.push(fid);
        }
      }
    }
    return out;
  }, [groupsMap, liveRemoveGroupIds, snapshots]);

  const removeBytes = useMemo(
    () => liveRemoveFileIds.reduce((sum, id) => sum + (snapshots[id]?.size_bytes ?? 0), 0),
    [liveRemoveFileIds, snapshots],
  );

  function toggleRemoveGroup(groupId: string) {
    setRemoveGroupIds((prev) => {
      const next = new Set(prev);
      if (next.has(groupId)) next.delete(groupId);
      else next.add(groupId);
      return next;
    });
  }

  function keepOnlyInCluster(cluster: DedupeCluster, keepGroupId: string) {
    const memberGroups = cluster.group_ids?.length ? cluster.group_ids : cluster.file_ids;
    setRemoveGroupIds((prev) => {
      const next = new Set(prev);
      for (const gid of memberGroups) {
        const grp = groupsMap[gid];
        const alive = grp ? groupLiveFileIds(grp, snapshots).length > 0 : snapshots[gid]?.exists !== false;
        if (!alive) continue;
        if (gid === keepGroupId) next.delete(gid);
        else next.add(gid);
      }
      return next;
    });
  }

  async function handleMoveDedupe() {
    if (!job || !liveRemoveFileIds.length || applying) return;
    setApplying(true);
    setError(null);
    try {
      const res = await applyDedupe(job.id, {
        remove_group_ids: liveRemoveGroupIds,
        remove_file_ids: liveRemoveFileIds,
        action: "move",
        target_folder: targetFolder.trim() || "_duplicates",
      });
      setJob(res.job);
      setRemoveGroupIds(defaultRemovalGroupSet(res.job, includeReview));
      await refreshFiles();
      showToast(
        `${t(lang, "dedupeMoveDoneToast")} ${res.count} ${t(lang, "nFiles")} → /${res.target_folder || "_duplicates"}`,
        res.undo ?? null,
      );
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setApplying(false);
    }
  }

  async function handleDeleteDedupe() {
    if (!job || !liveRemoveFileIds.length) return;
    setApplying(true);
    setError(null);
    try {
      const res = await applyDedupe(job.id, {
        remove_group_ids: liveRemoveGroupIds,
        remove_file_ids: liveRemoveFileIds,
        action: "delete",
      });
      setJob(res.job);
      setRemoveGroupIds(defaultRemovalGroupSet(res.job, includeReview));
      await refreshFiles();
      showToast(`${t(lang, "dedupeDeleteDoneToast")} (${res.count})`, null);
    } catch (err) {
      setError(detailMessage(err, lang));
      throw err;
    } finally {
      setApplying(false);
    }
  }

  async function handleReview(pair: DedupePair, decision: "confirmed" | "excluded" | "uncertain") {
    if (!job || reviewing) return;
    setReviewing(true);
    try {
      const updated = await reviewDedupeFinding(job.id, pair.finding_id, { decision });
      setJob(updated);
      setRemoveGroupIds(defaultRemovalGroupSet(updated, includeReview));
      const nextPair = updated.pairs?.find((p) => p.id === pair.id) ?? null;
      if (decision === "excluded") setInspectPair(null);
      else if (nextPair) setInspectPair(nextPair);
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setReviewing(false);
    }
  }

  async function handleUndoHistory(entryId: string, undo: NonNullable<DedupeJob["dedupe_history"]>[number]["undo"]) {
    if (!undo || undoingId) return;
    setUndoingId(entryId);
    try {
      await undoMove(undo);
      await refreshFiles();
      await load();
      showToast(t(lang, "dedupeUndone"), null);
    } catch (err) {
      setError(detailMessage(err, lang));
    } finally {
      setUndoingId(null);
    }
  }

  function openInspect(pair: DedupePair) {
    setInspectPair(pair);
    const keys = sortVisualKeys(pair.visuals ?? {});
    setActiveVisual(keys[0] ?? "");
  }

  const totalGroups = job?.group_count ?? job?.summary.total_groups ?? job?.file_count ?? 0;

  return (
    <Shell dense>
      <main className="mx-auto max-w-6xl px-5 py-8 sm:py-12">
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-[var(--line)] pb-5">
          <div className="min-w-0">
            <button
              type="button"
              onClick={() => nav("/dedupe")}
              className="inline-flex items-center gap-1.5 text-xs font-medium text-[var(--accent)] hover:underline"
            >
              <ArrowLeft size={13} />
              {t(lang, "dedupeBack")}
            </button>
            <h1 className="mt-2 truncate text-2xl font-semibold tracking-[-0.03em] sm:text-3xl">
              {job?.name ?? t(lang, "dedupeTitle")}
            </h1>
            {job && (
              <p className="mt-1 font-mono text-xs text-[var(--text-dim)]">
                {stageLabel(job.status, lang)} · {job.file_count} {t(lang, "nFiles")}
                {totalGroups !== job.file_count ? ` (${totalGroups} ${t(lang, "dedupeGroupUnit")})` : ""} · {job.engine_ids.join(", ")}
              </p>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {active && job && (
              <button
                type="button"
                onClick={() => void cancelDedupeJob(job.id).then(setJob)}
                className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-[var(--line)] px-3 text-sm text-[var(--text-dim)] hover:border-[var(--danger)] hover:text-[var(--danger)]"
              >
                <X size={14} />
                {t(lang, "dedupeCancel")}
              </button>
            )}
            {job?.status === "done" && job.remote_analysis_id && (
              <a
                href={dedupeReportUrl(job.id)}
                className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--bg)] px-3.5 text-sm font-medium text-[var(--text)] transition-colors hover:border-[var(--accent)] hover:text-[var(--accent)]"
              >
                <DownloadSimple size={15} />
                {t(lang, "dedupeDownloadReport")}
              </a>
            )}
          </div>
        </div>

        {error && (
          <p role="alert" className="mt-5 flex items-center gap-2 rounded-xl border border-[color-mix(in_srgb,var(--danger)_30%,var(--line))] bg-[color-mix(in_srgb,var(--danger)_8%,transparent)] px-4 py-3 text-sm text-[var(--danger)]">
            <WarningCircle size={17} className="shrink-0" />
            <span>{error}</span>
          </p>
        )}

        {!job && !error && (
          <div className="mt-8 flex items-center gap-2 text-sm text-[var(--text-dim)]">
            <SpinnerGap size={16} className="animate-spin" />
            {t(lang, "loadingPage")}
          </div>
        )}

        {job && active && (
          <Glass shape="card" className="mt-6 p-6">
            <div className="flex items-center justify-between gap-4">
              <div className="flex items-center gap-3">
                <SpinnerGap size={20} className="animate-spin text-[var(--accent)]" />
                <div>
                  <p className="font-medium">{stageLabel(job.status, lang)}</p>
                  <p className="text-xs text-[var(--text-dim)]">{job.message}</p>
                </div>
              </div>
              <span className="font-mono text-sm font-semibold tabular-nums text-[var(--accent)]">
                {Math.round(job.progress * 100)}%
              </span>
            </div>
            <div className="mt-4 h-2 overflow-hidden rounded-full bg-[var(--line)]">
              <div
                className="h-full bg-[var(--accent)] transition-[width] duration-300"
                style={{ width: `${Math.max(4, Math.round(job.progress * 100))}%` }}
              />
            </div>
          </Glass>
        )}

        {job && job.status === "error" && (
          <Glass shape="card" className="mt-6 border border-[color-mix(in_srgb,var(--danger)_30%,var(--line))] p-5">
            <div className="flex items-start gap-3 text-[var(--danger)]">
              <WarningCircle size={20} weight="fill" className="mt-0.5 shrink-0" />
              <div>
                <p className="font-semibold">{t(lang, "dedupeStageError")}</p>
                <p className="mt-1 text-sm text-[var(--text-dim)]">
                  {job.error || (job.error_code ? detailMessage({ code: job.error_code }, lang) : t(lang, "dupelensErrGeneric"))}
                </p>
              </div>
            </div>
          </Glass>
        )}

        {job && job.status === "done" && (
          <>
            {/* Summary cards */}
            <div className="mt-6 grid grid-cols-2 gap-3 sm:grid-cols-4">
              <Glass shape="card" className="p-4">
                <p className="text-xs text-[var(--text-dim)]">{t(lang, "dedupeSummaryFiles")}</p>
                <p className="mt-1 font-mono text-2xl font-semibold tabular-nums">
                  {job.summary.total_files}
                  {totalGroups !== job.summary.total_files && (
                    <span className="ml-1.5 text-xs font-normal text-[var(--text-dim)]">
                      / {totalGroups} {t(lang, "dedupeGroupUnit")}
                    </span>
                  )}
                </p>
              </Glass>
              <Glass shape="card" className="p-4">
                <p className="text-xs text-[var(--text-dim)]">{t(lang, "dedupeSummaryClusters")}</p>
                <p className="mt-1 font-mono text-2xl font-semibold tabular-nums">{job.summary.cluster_count}</p>
              </Glass>
              <Glass shape="card" className="p-4">
                <p className="text-xs text-[var(--text-dim)]">{t(lang, "dedupeSummaryHigh")}</p>
                <p className={`mt-1 font-mono text-2xl font-semibold tabular-nums ${job.summary.high_confidence_pairs > 0 ? "text-amber-600 dark:text-amber-400" : ""}`}>
                  {job.summary.high_confidence_pairs}
                </p>
              </Glass>
              <Glass shape="card" className="p-4">
                <p className="text-xs text-[var(--text-dim)]">{t(lang, "dedupeSummaryReview")}</p>
                <p className="mt-1 font-mono text-2xl font-semibold tabular-nums">{job.summary.needs_review_pairs}</p>
              </Glass>
            </div>

            {job.warnings && job.warnings.length > 0 && (
              <div className="mt-4 rounded-xl border border-amber-500/30 bg-[color-mix(in_srgb,#f59e0b_8%,transparent)] px-4 py-2.5 text-xs leading-5 text-amber-800 dark:text-amber-200">
                {job.warnings.map((w, i) => (
                  <p key={i}>{w}</p>
                ))}
              </div>
            )}

            {clusters.length === 0 ? (
              <Glass shape="card" className="mt-6 p-10 text-center">
                <ShieldCheck size={36} weight="duotone" className="mx-auto text-emerald-500" />
                <h2 className="mt-3 text-lg font-semibold">{t(lang, "dedupeNoDuplicatesTitle")}</h2>
                <p className="mx-auto mt-1 max-w-md text-sm text-[var(--text-dim)]">{t(lang, "dedupeNoDuplicatesBody")}</p>
              </Glass>
            ) : (
              <>
                {/* Sticky One-Click Dedupe Bar */}
                <Glass shape="card" className="sticky top-16 z-20 mt-6 border border-[var(--accent)]/25 p-4 shadow-lg">
                  <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
                    <div className="flex flex-wrap items-center gap-3">
                      <span className="font-semibold">{t(lang, "dedupeOneClickTitle")}</span>
                      <span className="rounded-lg bg-[var(--accent-soft)] px-2.5 py-1 font-mono text-xs font-semibold text-[var(--accent)]">
                        {t(lang, "dedupeMarkedCount")}: {liveRemoveFileIds.length} {t(lang, "nFiles")}
                        {liveRemoveGroupIds.length !== liveRemoveFileIds.length ? ` (${liveRemoveGroupIds.length} ${t(lang, "dedupeGroupUnit")})` : ""}
                        {removeBytes > 0 ? ` · ${formatBytes(removeBytes, lang)}` : ""}
                      </span>
                      <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-[var(--text-dim)]">
                        <input
                          type="checkbox"
                          checked={includeReview}
                          onChange={(e) => resetSelection(e.target.checked)}
                        />
                        {t(lang, "dedupeIncludeReview")}
                      </label>
                      <button
                        type="button"
                        onClick={() => resetSelection(includeReview)}
                        className="text-xs text-[var(--accent)] hover:underline"
                      >
                        {t(lang, "dedupeResetRecommend")}
                      </button>
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                      <label className="inline-flex items-center gap-1.5 rounded-xl border border-[var(--line)] bg-[var(--bg)] px-2.5 py-1 text-xs">
                        <FolderOpen size={14} className="text-[var(--text-dim)]" />
                        <span className="text-[var(--text-dim)]">{t(lang, "dedupeTargetFolder")}</span>
                        <input
                          value={targetFolder}
                          onChange={(e) => setTargetFolder(e.target.value)}
                          className="w-28 bg-transparent font-mono text-xs text-[var(--text)] focus:outline-none"
                        />
                      </label>
                      <button
                        type="button"
                        disabled={applying || liveRemoveFileIds.length === 0}
                        onClick={() => void handleMoveDedupe()}
                        className="primary-action min-h-9 gap-1.5 px-4 text-sm disabled:opacity-45"
                      >
                        {applying ? <SpinnerGap size={15} className="animate-spin" /> : <Check size={15} weight="bold" />}
                        {t(lang, applying ? "dedupeApplying" : "dedupeOneClickMove")}
                      </button>
                      <button
                        type="button"
                        disabled={applying || liveRemoveFileIds.length === 0}
                        onClick={() => setConfirmDeleteOpen(true)}
                        className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-[color-mix(in_srgb,var(--danger)_35%,var(--line))] px-3 text-sm font-medium text-[var(--danger)] transition-colors hover:bg-[color-mix(in_srgb,var(--danger)_10%,transparent)] disabled:opacity-45"
                      >
                        <Trash size={15} />
                        {t(lang, "dedupeOneClickDelete")}
                      </button>
                    </div>
                  </div>
                </Glass>

                {/* Clusters */}
                <div className="mt-6 grid gap-5">
                  {clusters.map((cluster, idx) => {
                    const clusterPairs = cluster.pair_ids
                      .map((pid) => pairsById.get(pid))
                      .filter((p): p is DedupePair => Boolean(p));
                    const memberGroups = cluster.group_ids?.length ? cluster.group_ids : cluster.file_ids;
                    const liveGroups = memberGroups.filter((gid) => {
                      const grp = groupsMap[gid];
                      return grp ? groupLiveFileIds(grp, snapshots).length > 0 : snapshots[gid]?.exists !== false;
                    });
                    const allLiveMarked = liveGroups.length > 0 && liveGroups.every((gid) => removeGroupIds.has(gid));
                    const recommendedGroup = cluster.recommended_keep_group || cluster.recommended_keep;

                    return (
                      <Glass key={cluster.id} shape="card" className="p-4 sm:p-5">
                        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--line)] pb-3">
                          <div className="flex items-center gap-2.5">
                            <span className="font-mono text-xs text-[var(--text-dim)]">#{idx + 1}</span>
                            <span
                              className={`rounded-md px-2 py-0.5 text-xs font-medium ${
                                cluster.max_status === "high_confidence"
                                  ? "bg-amber-500/15 text-amber-700 dark:text-amber-300"
                                  : "bg-sky-500/15 text-sky-700 dark:text-sky-300"
                              }`}
                            >
                              {t(lang, cluster.max_status === "high_confidence" ? "dedupeHighConfidence" : "dedupeNeedsReview")}
                            </span>
                            <span className="font-mono text-xs text-[var(--text-dim)]">
                              {memberGroups.length} {t(lang, "dedupeGroupUnit")} · {t(lang, "dedupeScore")} {(cluster.max_score * 100).toFixed(1)}%
                            </span>
                          </div>
                        </div>

                        {allLiveMarked && (
                          <p className="mt-3 flex items-center gap-2 rounded-xl bg-[color-mix(in_srgb,var(--danger)_10%,transparent)] px-3 py-2 text-xs text-[var(--danger)]">
                            <Warning size={15} className="shrink-0" />
                            {t(lang, "dedupeAllRemovedWarn")}
                          </p>
                        )}

                        <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                          {memberGroups.map((gid) => {
                            const grp = groupsMap[gid];
                            const primaryFid = grp?.primary_file_id || gid;
                            const snap = snapshots[primaryFid];
                            if (!snap) return null;
                            const liveFids = grp ? groupLiveFileIds(grp, snapshots) : snap.exists !== false ? [primaryFid] : [];
                            const exists = liveFids.length > 0;
                            const markedRemove = exists && removeGroupIds.has(gid);
                            const isRecommended = gid === recommendedGroup;
                            const memberSnaps = (grp?.file_ids ?? [primaryFid])
                              .map((fid) => snapshots[fid])
                              .filter((s): s is DedupeFileSnapshot => Boolean(s));
                            const totalBytes = grp?.size_bytes ?? snap.size_bytes;
                            const displayName = grp && grp.file_ids.length > 1 ? grp.name : snap.current_name || snap.name;
                            const displayFolder = grp?.current_folder ?? snap.current_folder ?? snap.folder;

                            return (
                              <div
                                key={gid}
                                className={`flex flex-col rounded-xl border p-3 transition-colors ${
                                  !exists
                                    ? "border-[var(--line)] bg-[var(--bg)]/30 opacity-60"
                                    : markedRemove
                                      ? "border-[color-mix(in_srgb,var(--danger)_40%,var(--line))] bg-[color-mix(in_srgb,var(--danger)_5%,var(--bg))]"
                                      : "border-emerald-500/35 bg-emerald-500/[0.04]"
                                }`}
                              >
                                <div className="flex items-start gap-3">
                                  <div className="h-16 w-16 shrink-0 overflow-hidden rounded-lg bg-black/80">
                                    <SnapThumb snap={snap} />
                                  </div>
                                  <div className="min-w-0 flex-1">
                                    <div className="flex flex-wrap items-center gap-1.5">
                                      {!exists ? (
                                        <span className="rounded bg-[var(--line)] px-1.5 py-0.5 text-2xs text-[var(--text-dim)]">
                                          {t(lang, "dedupeRemovedBadge")}
                                        </span>
                                      ) : markedRemove ? (
                                        <span className="rounded bg-[color-mix(in_srgb,var(--danger)_16%,transparent)] px-1.5 py-0.5 text-2xs font-medium text-[var(--danger)]">
                                          {t(lang, "dedupeRemoveBadge")}
                                        </span>
                                      ) : (
                                        <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-2xs font-medium text-emerald-700 dark:text-emerald-300">
                                          {t(lang, isRecommended ? "dedupeKeepBadge" : "dedupeKeepingBadge")}
                                        </span>
                                      )}
                                      {memberSnaps.flatMap((s) => s.channels ?? []).slice(0, 6).length ? (
                                        <span className="flex gap-0.5" aria-hidden>
                                          {memberSnaps
                                            .flatMap((s) => s.channels ?? [])
                                            .slice(0, 6)
                                            .map((ch, ci) => (
                                              <span key={ci} className="h-2 w-2 rounded-full" style={{ background: rgbCss(ch.color) }} />
                                            ))}
                                        </span>
                                      ) : null}
                                    </div>
                                    <p className="mt-1 truncate text-sm font-medium" title={displayName}>
                                      {displayName}
                                    </p>
                                    <p className="truncate font-mono text-2xs text-[var(--text-dim)]">/{displayFolder}</p>
                                    <p className="mt-0.5 font-mono text-2xs text-[var(--text-dim)]">
                                      {snap.width ?? "–"}×{snap.height ?? "–"} · {formatBytes(totalBytes, lang)}
                                    </p>
                                  </div>
                                </div>

                                {grp && grp.file_ids.length > 1 && (
                                  <div className="mt-2 rounded-lg bg-[var(--bg)]/60 px-2.5 py-1.5 text-2xs text-[var(--text-dim)]">
                                    <p className="font-mono font-medium text-[var(--text)]">
                                      {grp.file_ids.length} {t(lang, "dedupeChannelFilesCount")} ({grp.channels.join(" · ")})
                                    </p>
                                    <p className="mt-0.5 truncate font-mono" title={memberSnaps.map((s) => s.current_name || s.name).join(", ")}>
                                      {memberSnaps.map((s) => s.current_name || s.name).join(", ")}
                                    </p>
                                  </div>
                                )}

                                {exists && (
                                  <div className="mt-3 flex items-center gap-2 border-t border-[var(--line)]/70 pt-2 text-xs">
                                    <button
                                      type="button"
                                      onClick={() => keepOnlyInCluster(cluster, gid)}
                                      className="rounded-md px-2 py-1 text-emerald-700 hover:bg-emerald-500/10 dark:text-emerald-300"
                                    >
                                      {t(lang, "dedupeMarkKeep")}
                                    </button>
                                    <button
                                      type="button"
                                      onClick={() => toggleRemoveGroup(gid)}
                                      className={`ml-auto rounded-md px-2 py-1 ${
                                        markedRemove
                                          ? "text-[var(--text-dim)] hover:bg-[var(--bg)]"
                                          : "text-[var(--danger)] hover:bg-[color-mix(in_srgb,var(--danger)_10%,transparent)]"
                                      }`}
                                    >
                                      {t(lang, markedRemove ? "dedupeUnmarkRemove" : "dedupeMarkRemove")}
                                    </button>
                                  </div>
                                )}
                              </div>
                            );
                          })}
                        </div>

                        {clusterPairs.length > 0 && (
                          <div className="mt-4 divide-y divide-[var(--line)] rounded-xl border border-[var(--line)] bg-[var(--bg)]/40">
                            {clusterPairs.map((pair) => {
                              const ga = groupsMap[pair.group_a_id || pair.file_a_id];
                              const gb = groupsMap[pair.group_b_id || pair.file_b_id];
                              const nameA = ga?.name ?? snapshots[pair.file_a_id]?.name ?? pair.file_a_id;
                              const nameB = gb?.name ?? snapshots[pair.file_b_id]?.name ?? pair.file_b_id;
                              return (
                                <div key={pair.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs">
                                  <div className="min-w-0 flex-1">
                                    <span className="font-medium">{nameA}</span>
                                    <span className="mx-1.5 text-[var(--text-dim)]">↔</span>
                                    <span className="font-medium">{nameB}</span>
                                    <span className="ml-2 font-mono text-[var(--text-dim)]">
                                      {t(lang, "dedupeScore")} {(pair.score * 100).toFixed(1)}%
                                      {pair.overlap_fraction != null ? ` · ${t(lang, "dedupeOverlap")} ${(pair.overlap_fraction * 100).toFixed(1)}%` : ""}
                                      {pair.used_channels.length ? ` · ${pair.used_channels.join(", ")}` : ""}
                                    </span>
                                    {pair.review?.decision && (
                                      <span className="ml-2 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-2xs text-[var(--accent)]">
                                        {t(
                                          lang,
                                          pair.review.decision === "confirmed"
                                            ? "dedupeDecisionConfirmed"
                                            : pair.review.decision === "excluded"
                                              ? "dedupeDecisionExcluded"
                                              : "dedupeDecisionUncertain",
                                        )}
                                      </span>
                                    )}
                                  </div>
                                  <button
                                    type="button"
                                    onClick={() => openInspect(pair)}
                                    className="inline-flex h-7 items-center gap-1 rounded-lg border border-[var(--line)] bg-[var(--bg-elev)] px-2.5 font-medium text-[var(--text)] transition-colors hover:border-[var(--accent)] hover:text-[var(--accent)]"
                                  >
                                    <Eye size={13} />
                                    {t(lang, "dedupeInspectEvidence")}
                                  </button>
                                </div>
                              );
                            })}
                          </div>
                        )}
                      </Glass>
                    );
                  })}
                </div>
              </>
            )}

            {/* Dedupe action history */}
            {job.dedupe_history && job.dedupe_history.length > 0 && (
              <Glass as="section" shape="card" className="mt-8 p-5">
                <h2 className="text-sm font-semibold">{t(lang, "dedupeAppliedHistory")}</h2>
                <ul className="mt-3 divide-y divide-[var(--line)]">
                  {job.dedupe_history.map((entry) => (
                    <li key={entry.id} className="flex flex-wrap items-center justify-between gap-2 py-2.5 text-sm">
                      <div>
                        <span className="font-medium">
                          {entry.action === "move"
                            ? `${t(lang, "dedupeMovedTo")} /${entry.target_folder || "_duplicates"}`
                            : t(lang, "dedupeDeletedCount")}
                        </span>
                        <span className="ml-2 font-mono text-xs text-[var(--text-dim)]">
                          {entry.count} {t(lang, "nFiles")} · {formatDateTime(entry.applied_at, lang)}
                        </span>
                      </div>
                      {entry.action === "move" && entry.undo && (
                        <button
                          type="button"
                          disabled={undoingId === entry.id}
                          onClick={() => void handleUndoHistory(entry.id, entry.undo)}
                          className="inline-flex h-8 items-center gap-1 rounded-lg border border-[var(--line)] px-2.5 text-xs hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50"
                        >
                          <ArrowCounterClockwise size={13} />
                          {t(lang, "dedupeUndoMove")}
                        </button>
                      )}
                    </li>
                  ))}
                </ul>
              </Glass>
            )}
          </>
        )}
      </main>

      {/* Evidence viewer modal */}
      <Modal
        open={Boolean(inspectPair)}
        title={t(lang, "dedupeEvidenceTitle")}
        subtitle={
          inspectPair && (
            <span className="font-mono text-xs">
              {(groupsMap[inspectPair.group_a_id || inspectPair.file_a_id]?.name ??
                snapshots[inspectPair.file_a_id]?.name ??
                inspectPair.file_a_id)}{" "}
              ↔{" "}
              {(groupsMap[inspectPair.group_b_id || inspectPair.file_b_id]?.name ??
                snapshots[inspectPair.file_b_id]?.name ??
                inspectPair.file_b_id)}{" "}
              · {t(lang, "dedupeScore")} {(inspectPair.score * 100).toFixed(1)}%
            </span>
          )
        }
        onClose={() => setInspectPair(null)}
        width={820}
      >
        {inspectPair && job && (
          <div className="grid gap-4">
            {sortVisualKeys(inspectPair.visuals ?? {}).length > 0 ? (
              <>
                <div className="flex flex-wrap gap-1 rounded-xl bg-[var(--bg)] p-1">
                  {sortVisualKeys(inspectPair.visuals ?? {}).map((key) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setActiveVisual(key)}
                      className={`h-8 rounded-lg px-3 font-mono text-xs transition-colors ${
                        activeVisual === key
                          ? "bg-[var(--text)] text-[var(--bg)]"
                          : "text-[var(--text-dim)] hover:text-[var(--text)]"
                      }`}
                    >
                      {key}
                    </button>
                  ))}
                </div>
                {activeVisual && inspectPair.visuals[activeVisual] && (
                  <div className="overflow-hidden rounded-xl border border-[var(--line)] bg-black/90 p-2">
                    <img
                      src={dedupeArtifactUrl(job.id, inspectPair.visuals[activeVisual])}
                      alt={activeVisual}
                      className="mx-auto max-h-[54vh] w-auto object-contain"
                    />
                  </div>
                )}
              </>
            ) : (
              <p className="rounded-xl border border-[var(--line)] p-6 text-center text-sm text-[var(--text-dim)]">
                {t(lang, "dedupeNoVisuals")}
              </p>
            )}

            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--line)] pt-3">
              <div className="font-mono text-xs text-[var(--text-dim)]">
                {inspectPair.overlap_fraction != null && `${t(lang, "dedupeOverlap")}: ${(inspectPair.overlap_fraction * 100).toFixed(1)}%`}
                {inspectPair.used_channels.length > 0 && ` · ${t(lang, "dedupeChannelsUsed")}: ${inspectPair.used_channels.join(", ")}`}
              </div>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  disabled={reviewing}
                  onClick={() => void handleReview(inspectPair, "confirmed")}
                  className="inline-flex h-8 items-center gap-1 rounded-lg bg-emerald-600 px-3 text-xs font-medium text-white hover:bg-emerald-700 disabled:opacity-50"
                >
                  <CheckCircle size={14} />
                  {t(lang, "dedupeReviewConfirmed")}
                </button>
                <button
                  type="button"
                  disabled={reviewing}
                  onClick={() => void handleReview(inspectPair, "excluded")}
                  className="inline-flex h-8 items-center gap-1 rounded-lg border border-[var(--line)] px-3 text-xs text-[var(--text)] hover:border-[var(--danger)] hover:text-[var(--danger)] disabled:opacity-50"
                >
                  <X size={14} />
                  {t(lang, "dedupeReviewExcluded")}
                </button>
                <button
                  type="button"
                  disabled={reviewing}
                  onClick={() => void handleReview(inspectPair, "uncertain")}
                  className="inline-flex h-8 items-center gap-1 rounded-lg border border-[var(--line)] px-3 text-xs text-[var(--text-dim)] hover:text-[var(--text)] disabled:opacity-50"
                >
                  {t(lang, "dedupeReviewUncertain")}
                </button>
              </div>
            </div>
          </div>
        )}
      </Modal>

      <ConfirmDialog
        open={confirmDeleteOpen}
        title={t(lang, "dedupeDeleteConfirmTitle")}
        body={
          <>
            <p>{t(lang, "dedupeDeleteConfirmBody")}</p>
            <p className="mt-2 font-mono text-xs font-semibold text-[var(--text)]">
              {liveRemoveFileIds.length} {t(lang, "nFiles")} · {formatBytes(removeBytes, lang)}
            </p>
            <ul className="mt-2 max-h-36 overflow-auto rounded-lg border border-[var(--line)] bg-[var(--bg)] p-2 font-mono text-2xs">
              {liveRemoveFileIds.slice(0, 20).map((fid) => (
                <li key={fid} className="truncate">
                  /{snapshots[fid]?.current_folder ?? snapshots[fid]?.folder}/{snapshots[fid]?.current_name ?? snapshots[fid]?.name}
                </li>
              ))}
              {liveRemoveFileIds.length > 20 && <li>… (+{liveRemoveFileIds.length - 20})</li>}
            </ul>
          </>
        }
        confirmLabel={t(lang, "confirmDelete")}
        onConfirm={handleDeleteDedupe}
        onClose={() => setConfirmDeleteOpen(false)}
      />

      <MoveToast />
    </Shell>
  );
}
