import { isSupportedName } from "./format";
import type {
  AccessCode,
  AccessUser,
  BatchApplyRequest,
  CodeKind,
  CropRequest,
  DedupeGroupPreview,
  DedupeJob,
  DupeLensConfig,
  DupeLensEngine,
  DupeLensTestResult,
  FileDetail,
  FileSummary,
  JobInfo,
  LutSetting,
  MeasureResult,
  NucleusParams,
  NucleusResult,
  PerformanceValues,
  PerformanceView,
  ProjectInfo,
  RenderModeSetting,
  SlideExportFormat,
  SlideInfo,
} from "./types";

export class ApiError extends Error {
  readonly code?: string;
  readonly status: number;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

let onUnauthorized: (() => void) | null = null;

/** Called whenever the server reports that the session is gone (logged out, code expired…). */
export function setUnauthorizedHandler(handler: (() => void) | null) {
  onUnauthorized = handler;
}

export async function parseError(res: Response): Promise<Error> {
  if (res.status === 401 && !res.url.includes("/api/auth/")) onUnauthorized?.();
  try {
    const body = (await res.json()) as { detail?: unknown };
    const detail = body.detail;
    if (typeof detail === "string") return new ApiError(detail, res.status);
    if (detail && typeof detail === "object") {
      const record = detail as { code?: unknown; message?: unknown };
      return new ApiError(
        typeof record.message === "string" ? record.message : res.statusText,
        res.status,
        typeof record.code === "string" ? record.code : undefined,
      );
    }
    return new ApiError(res.statusText, res.status);
  } catch {
    return new ApiError(`${res.status} ${res.statusText}`, res.status);
  }
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) throw await parseError(res);
  return res.json() as Promise<T>;
}

const JSON_HEADERS = { "Content-Type": "application/json" };

function send(url: string, method: string, body?: unknown) {
  return fetch(url, {
    method,
    headers: body === undefined ? undefined : JSON_HEADERS,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

export interface ServerSettings {
  version: string;
  max_upload_bytes: number;
  ttl_hours: number;
  render_mode: RenderModeSetting;
  raster_max_pixels: number;
  /** Browsers keep previews locally (IndexedDB), up to `local_cache_bytes`. */
  local_cache: boolean;
  /** ...and download every prepared preview of the workspace in the background. */
  local_cache_auto: boolean;
  local_cache_bytes: number;
  /** The signed-in user may rebuild caches from the file tree. */
  cache_rebuild: boolean;
  dupelens_configured: boolean;
  dupelens_engine: string;
}

export async function serverSettings(): Promise<ServerSettings> {
  return json<ServerSettings>(await fetch("/api/settings"));
}

let cachedSettings: Promise<ServerSettings> | null = null;
let resolvedSettings: ServerSettings | null = null;

export function peekClientSettings(): ServerSettings | null {
  return resolvedSettings;
}

/** Server settings, fetched once per page load (refreshed after an admin changes them). */
export function clientSettings(refresh = false): Promise<ServerSettings> {
  if (!cachedSettings || refresh) {
    cachedSettings = serverSettings().then((next) => {
      resolvedSettings = next;
      return next;
    });
    cachedSettings.catch(() => {
      cachedSettings = null;
    });
  }
  return cachedSettings;
}

export async function getPerformance(): Promise<PerformanceView> {
  return json(await fetch("/api/admin/performance"));
}

export async function updatePerformance(values: Partial<PerformanceValues>): Promise<PerformanceView> {
  const view = await json<PerformanceView>(await send("/api/admin/performance", "PUT", values));
  void clientSettings(true).catch(() => undefined);
  return view;
}

export async function resetPerformance(): Promise<PerformanceView> {
  const view = await json<PerformanceView>(await send("/api/admin/performance/reset", "POST"));
  void clientSettings(true).catch(() => undefined);
  return view;
}

export async function applyRecommendedPerformance(): Promise<PerformanceView> {
  const view = await json<PerformanceView>(await send("/api/admin/performance/recommended", "POST"));
  void clientSettings(true).catch(() => undefined);
  return view;
}

export async function me() {
  return json<{ authenticated: boolean; user: AccessUser | null }>(await fetch("/api/auth/me"));
}

export async function login(code: string) {
  return json<{ authenticated: true; user: AccessUser }>(await send("/api/auth/login", "POST", { code }));
}

export async function logout() {
  return json(await send("/api/auth/logout", "POST"));
}

export async function listCodes() {
  return json<{ codes: AccessCode[]; ttl_hours: number }>(await fetch("/api/admin/codes"));
}

export async function createCode(body: { label: string; kind: CodeKind; expires_at: number | null }) {
  return json<AccessCode>(await send("/api/admin/codes", "POST", body));
}

export async function updateCode(
  id: string,
  body: Partial<{ label: string; kind: CodeKind; expires_at: number | null; disabled: boolean }>,
) {
  return json<AccessCode>(await send(`/api/admin/codes/${id}`, "PATCH", body));
}

export async function regenerateCode(id: string) {
  return json<AccessCode>(await send(`/api/admin/codes/${id}/regenerate`, "POST"));
}

export async function deleteCode(id: string) {
  return json(await send(`/api/admin/codes/${id}`, "DELETE"));
}

export async function adminWorkspace(codeId: string): Promise<{ files: FileSummary[]; folders: string[] }> {
  return json(await fetch(`/api/admin/workspaces/${codeId}`));
}

export async function adminTransfer(body: {
  source: string;
  target: string;
  file_ids: string[];
  folders: string[];
  target_folder: string;
  mode: "copy" | "move";
  conflict: "skip" | "replace";
}) {
  return json<{ copied: number; moved: number; skipped: number; replaced: number }>(
    await send("/api/admin/transfer", "POST", body),
  );
}

let workspaceEtag: string | null = null;

export function resetWorkspaceEtag() {
  workspaceEtag = null;
}

export async function listWorkspaceIfChanged(): Promise<{ files: FileSummary[]; folders: string[] } | null> {
  const headers: Record<string, string> = {};
  if (workspaceEtag) headers["If-None-Match"] = workspaceEtag;
  const res = await fetch("/api/files", { headers });
  if (res.status === 304) return null;
  if (!res.ok) throw await parseError(res);
  const nextTag = res.headers.get("ETag");
  if (nextTag) workspaceEtag = nextTag;
  return res.json() as Promise<{ files: FileSummary[]; folders: string[] }>;
}

export async function listWorkspace(): Promise<{ files: FileSummary[]; folders: string[] }> {
  const res = await fetch("/api/files");
  if (!res.ok) throw await parseError(res);
  const nextTag = res.headers.get("ETag");
  if (nextTag) workspaceEtag = nextTag;
  return res.json() as Promise<{ files: FileSummary[]; folders: string[] }>;
}

export async function createFolder(path: string) {
  return json<{ path: string }>(await send("/api/folders", "POST", { path }));
}

export async function renameFolder(path: string, newPath: string) {
  return json<{ path: string }>(await send("/api/folders/rename", "POST", { path, new_path: newPath }));
}

export async function deleteFolder(path: string) {
  return json<{ path: string; removed_files: string[] }>(await send("/api/folders/delete", "POST", { path }));
}

export async function updateFile(id: string, body: { name?: string; folder?: string }) {
  return json<FileDetail>(await send(`/api/files/${id}`, "PATCH", body));
}

export async function cropFile(id: string, body: CropRequest): Promise<FileSummary> {
  return json<FileSummary>(await send(`/api/files/${id}/crop`, "POST", body));
}

export async function resetFile(id: string): Promise<FileSummary> {
  return json<FileSummary>(await send(`/api/files/${id}/reset`, "POST"));
}

export async function detectNuclei(id: string, body?: Partial<NucleusParams>): Promise<NucleusResult> {
  return json<NucleusResult>(await send(`/api/files/${id}/nuclei`, "POST", body ?? {}));
}

export async function batchApply(body: BatchApplyRequest): Promise<{ files: FileSummary[]; mode: "inplace" | "new"; count: number }> {
  return json<{ files: FileSummary[]; mode: "inplace" | "new"; count: number }>(
    await send("/api/files/batch-apply", "POST", body),
  );
}

export async function listProjects(): Promise<ProjectInfo[]> {
  const data = await json<{ projects: ProjectInfo[] }>(await fetch("/api/projects"));
  return data.projects;
}

export async function createProject(body: {
  name: string;
  description?: string;
  file_ids?: string[];
  settings?: Record<string, unknown>;
}): Promise<ProjectInfo> {
  return json<ProjectInfo>(await send("/api/projects", "POST", body));
}

export async function getProject(id: string): Promise<ProjectInfo> {
  return json<ProjectInfo>(await fetch(`/api/projects/${id}`));
}

export async function updateProject(
  id: string,
  body: Partial<{
    name: string;
    description: string;
    file_ids: string[];
    settings: Record<string, unknown>;
  }>,
): Promise<ProjectInfo> {
  return json<ProjectInfo>(await send(`/api/projects/${id}`, "PATCH", body));
}

export async function deleteProject(id: string): Promise<{ id: string; status: string }> {
  return json<{ id: string; status: string }>(await send(`/api/projects/${id}`, "DELETE"));
}

export async function getFile(id: string): Promise<FileDetail> {
  return json<FileDetail>(await fetch(`/api/files/${id}`));
}

export async function deleteFile(id: string) {
  return json(await fetch(`/api/files/${id}`, { method: "DELETE" }));
}

/** Prepare the previews of these files / everything below these folders again (in the background). */
export async function rebuildCache(body: { file_ids?: string[]; folders?: string[] }) {
  return json<{ count: number }>(await send("/api/cache/rebuild", "POST", body));
}

export async function fetchPlane(id: string, t = 0, z = 0, p = 0, signal?: AbortSignal): Promise<ArrayBuffer> {
  const res = await fetch(`/api/files/${id}/plane?t=${t}&z=${z}&p=${p}`, { signal });
  if (!res.ok) throw await parseError(res);
  return res.arrayBuffer();
}

export async function autoscale(id: string, t = 0, z = 0, p = 0) {
  return json<{ channels: { index: number; name: string; min: number; max: number; color: number[] }[] }>(
    await fetch(`/api/files/${id}/autoscale?t=${t}&z=${z}&p=${p}`),
  );
}

export async function measure(
  id: string,
  body: {
    tool: string;
    points: number[][];
    t?: number;
    z?: number;
    p?: number;
  },
): Promise<MeasureResult> {
  const res = await fetch(`/api/files/${id}/measure`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return json(res);
}

export async function slideInfo(id: string): Promise<SlideInfo> {
  return json(await fetch(`/api/files/${id}/slide`));
}

/** URL of a label / macro / thumbnail image that accompanies a whole slide. */
export function slideAssociatedUrl(id: string, name: string): string {
  return `/api/files/${id}/slide/associated/${encodeURIComponent(name)}`;
}

export async function startSlideExport(
  id: string,
  body: {
    format: SlideExportFormat;
    region: number[] | null;
    level: number;
    channels: number[];
    luts: LutSetting[];
    t: number;
    z: number;
    scale_bar: boolean;
    /** Post-composite saturation (colour-adjusted RGB slides; 1 = neutral). */
    saturation?: number;
    scale_bar_um?: number;
    jpeg_quality?: number;
    use_file_lut?: boolean;
  },
): Promise<{ id: string; width: number; height: number }> {
  return json(
    await fetch(`/api/files/${id}/slide/export`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  );
}

export async function startExport(body: Record<string, unknown>): Promise<JobInfo & { file_count: number }> {
  return json(await fetch("/api/export", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }));
}

export async function listJobs(): Promise<JobInfo[]> {
  const data = await json<{ jobs: JobInfo[] }>(await fetch("/api/jobs"));
  return data.jobs;
}

export async function getJob(id: string): Promise<JobInfo> {
  return json(await fetch(`/api/jobs/${id}`));
}

export interface MoveUndo {
  files: { id: string; folder: string; name: string }[];
  folders_removed: string[];
  folders_added: string[];
}

export interface MoveResult {
  moved: number;
  skipped: number;
  renamed: number;
  replaced: number;
  undo: MoveUndo;
}

export type MoveConflict = "skip" | "replace" | "rename";

export async function moveItems(body: {
  file_ids: string[];
  folders: string[];
  target_folder: string;
  conflict?: MoveConflict;
}): Promise<MoveResult> {
  return json<MoveResult>(await send("/api/items/move", "POST", body));
}

export interface OrganizeGroup {
  source: string;
  label: string;
  target: string;
  count: number;
  file_ids: string[];
  names: string[];
}

export interface OrganizeResult {
  groups: OrganizeGroup[];
  files: number;
  unchanged: number;
  regroup: boolean;
  folders_to_prune: string[];
  moved?: number;
  pruned?: string[];
  undo?: MoveUndo;
}

export async function organizeByMagnification(body: {
  folder: string;
  recursive?: boolean;
  apply?: boolean;
  unknown_label?: string;
  file_ids?: string[];
  since?: number;
  regroup?: boolean;
}): Promise<OrganizeResult> {
  return json(await send("/api/organize/magnification", "POST", body));
}

export interface MergeChannelMember {
  file_id: string;
  file_name: string;
  key: string;
  name: string;
  color: number[];
  emission_nm: number | null;
}

export interface MergeChannelGroup {
  id: string;
  name: string;
  output_name: string;
  folder: string;
  match_reason: "metadata_group_id" | "filename_and_channel" | "prefix_and_metadata" | string;
  width: number | null;
  height: number | null;
  size_bytes: number;
  file_ids: string[];
  channels: MergeChannelMember[];
}

export interface MergeChannelsResult {
  groups: MergeChannelGroup[];
  group_count: number;
  source_file_count: number;
  skipped_count: number;
  created?: FileSummary[];
  created_count?: number;
  source_count?: number;
  source_action?: "archive" | "keep" | "delete";
  undo?: MoveUndo | null;
}

export async function mergeChannels(body: {
  folder?: string;
  file_ids?: string[];
  recursive?: boolean;
  apply?: boolean;
  group_ids?: string[];
  source_action?: "archive" | "keep" | "delete";
  archive_folder?: string;
}): Promise<MergeChannelsResult> {
  return json(await send("/api/organize/merge-channels", "POST", body));
}

export async function undoMove(undo: MoveUndo): Promise<{ restored: number; skipped: number }> {
  return json(await send("/api/items/undo-move", "POST", undo));
}

export function thumbUrl(file: { id: string; prepared_at?: number | null }): string {
  return `/api/files/${file.id}/thumb?v=${file.prepared_at ?? 0}`;
}

export async function deleteJob(id: string): Promise<void> {
  const res = await fetch(`/api/jobs/${id}`, { method: "DELETE" });
  // Already gone (deleted in another tab, or purged): that is what the user wanted.
  if (!res.ok && res.status !== 404) throw await parseError(res);
}

export async function clearJobs(body: { scope: "finished" | "all"; job_ids?: string[] }): Promise<string[]> {
  const data = await json<{ deleted: string[] }>(await send("/api/jobs/clear", "POST", body));
  return data.deleted;
}

export function fileDownloadUrl(id: string) {
  return `/api/files/${id}/download`;
}

export function jobDownloadUrl(id: string) {
  return `/api/jobs/${id}/download`;
}

export async function uploadFile(
  file: File,
  folder: string,
  onProgress?: (ratio: number) => void,
  companions?: File[],
): Promise<FileDetail> {
  if (!isSupportedName(file.name)) {
    throw new Error("not_nd2");
  }
  const chunkLimit = 32 * 1024 * 1024;
  const chunkSize = 8 * 1024 * 1024;
  if (!companions && file.size <= chunkLimit) {
    const fd = new FormData();
    fd.append("file", file, file.name);
    const res = await new Promise<Response>((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", `/api/files?${new URLSearchParams({ folder })}`);
      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable && onProgress) onProgress(ev.loaded / ev.total);
      };
      xhr.onload = () =>
        resolve(
          new Response(xhr.response, {
            status: xhr.status,
            headers: { "Content-Type": "application/json" },
          }),
        );
      xhr.onerror = () => reject(new Error("network"));
      xhr.responseType = "text";
      xhr.send(fd);
    });
    return json(res);
  }
  const parts = [file, ...(companions ?? [])];
  const size = parts.reduce((sum, part) => sum + part.size, 0);
  const members = companions && parts.map(({ name, size }) => ({ name, size }));
  const init = await json<{ upload_id: string }>(
    await fetch("/api/uploads/init", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename: file.name, size, folder, members }),
    }),
  );
  let sent = 0;
  for (const [member, part] of parts.entries()) {
    for (let offset = 0; offset < part.size; offset += chunkSize) {
      const blob = part.slice(offset, offset + chunkSize);
      const fd = new FormData();
      fd.append("file", blob, part.name);
      const res = await fetch(`/api/uploads/${init.upload_id}/chunk?offset=${offset}&member=${member}`, {
        method: "PUT",
        body: fd,
      });
      if (!res.ok) throw await parseError(res);
      sent += blob.size;
      onProgress?.(sent / size);
    }
  }
  return json(
    await fetch(`/api/uploads/${init.upload_id}/complete`, { method: "POST" }),
  );
}

export async function projectionUrl(
  id: string,
  axis: string,
  mode: string,
  t = 0,
  z = 0,
  p = 0,
) {
  const res = await fetch(
    `/api/files/${id}/projection?axis=${axis}&mode=${mode}&t=${t}&z=${z}&p=${p}`,
  );
  if (!res.ok) throw await parseError(res);
  return URL.createObjectURL(await res.blob());
}

// --- analyses (comet assay, EdU, colocalization) ----------------------------------------

export type AnalysisType = "comet" | "edu" | "coloc" | "ihc";
export type TailDirection = "right" | "left" | "up" | "down";
export type HeadMode = "auto" | "profile" | "brightest";
export type CometThresholdMethod = "huang" | "otsu" | "li" | "triangle" | "manual";

export interface CometParams {
  channel: number | null;
  tail: TailDirection;
  background_correction: boolean;
  head_mode: HeadMode;
  min_area: number;
  threshold_method: CometThresholdMethod;
  threshold_offset: number;
  threshold_value: number;
  median_radius: number;
  rolling_ball_factor: number;
  opening_iterations: number;
  max_area: number;
  exclude_edge: boolean;
  convexity_min: number;
  symmetry_max: number;
  centerline_max: number;
  outlier_centerline: number;
  outlier_area_sigma: number;
}

export const COMET_DEFAULTS: CometParams = {
  channel: null,
  tail: "right",
  background_correction: true,
  head_mode: "auto",
  min_area: 400,
  threshold_method: "huang",
  threshold_offset: 0,
  threshold_value: 30,
  median_radius: 10,
  rolling_ball_factor: 0.3,
  opening_iterations: 3,
  max_area: 0,
  exclude_edge: true,
  convexity_min: 0.85,
  symmetry_max: 0.5,
  centerline_max: 0.2,
  outlier_centerline: 0.15,
  outlier_area_sigma: 2,
};

export type EduKind = "auto" | "green" | "red" | "farred";
export type EduCountMode = "nucleus" | "independent";
export type SegMethod = "otsu" | "li" | "triangle" | "manual";
export type EduMethod = "li" | "log-otsu" | "otsu" | "manual";

export interface EduParams {
  nucleus_channel: number | null;
  edu_channel: number | null;
  edu_kind: EduKind;
  count_mode: EduCountMode;
  smooth_sigma: number;
  background_radius: number;
  nucleus_method: SegMethod;
  nucleus_factor: number;
  nucleus_threshold: number;
  split_touching: boolean;
  split_strength: number;
  min_area: number;
  max_area: number;
  exclude_border: boolean;
  edu_method: EduMethod;
  edu_threshold: number;
  edu_scope: "analysis" | "image";
  edu_seg_method: SegMethod;
  edu_seg_factor: number;
  edu_seg_threshold: number;
}

export const EDU_DEFAULTS: EduParams = {
  nucleus_channel: null,
  edu_channel: null,
  edu_kind: "auto",
  count_mode: "nucleus",
  smooth_sigma: 1.5,
  background_radius: 0,
  nucleus_method: "otsu",
  nucleus_factor: 1,
  nucleus_threshold: 0,
  split_touching: true,
  split_strength: 2,
  min_area: 0,
  max_area: 0,
  exclude_border: false,
  edu_method: "li",
  edu_threshold: 0,
  edu_scope: "analysis",
  edu_seg_method: "otsu",
  edu_seg_factor: 1,
  edu_seg_threshold: 0,
};

/** EdU parameters that only reclassify nuclei (no new segmentation). */
export const EDU_CLASSIFY_KEYS = ["count_mode", "edu_method", "edu_threshold", "edu_scope"] as const;

// --- IHC (brightfield H-DAB) -------------------------------------------------------------------

export type IhcCompartment = "nucleus" | "cytoplasm" | "membrane" | "cell";
export type IhcDetectChannel = "auto" | "hematoxylin" | "optical_density_sum";

export interface IhcParams {
  analysis_um_per_px: number;
  stain_h: number[];
  stain_dab: number[];
  background: number[] | null;
  /** OD sum above which a pixel is tissue; 0 = set automatically for each image. */
  tissue_od: number;
  tissue_min_area_um2: number;
  /** Leave out black marker pen; `ink_od` = neutral OD above which a spot is pen. */
  exclude_ink: boolean;
  ink_od: number;
  /** Slides: count only cells inside the tissue outline. */
  tissue_only: boolean;
  detect_channel: IhcDetectChannel;
  detect_threshold: number;
  background_radius_um: number;
  smooth_sigma_um: number;
  min_nucleus_um2: number;
  max_nucleus_um2: number;
  split_nuclei: boolean;
  nucleus_boundary: "half_max" | "threshold";
  cell_expansion_um: number;
  membrane_um: number;
  compartment: IhcCompartment;
  /** DAB OD thresholds for 1+, 2+, 3+. */
  thresholds: number[];
  pixel_dab_threshold: number;
  tile_px: number;
  um_per_px_override: number | null;
}

export const IHC_DEFAULTS: IhcParams = {
  analysis_um_per_px: 0.5,
  stain_h: [0.65, 0.704, 0.286],
  stain_dab: [0.268, 0.57, 0.776],
  background: null,
  tissue_od: 0,
  tissue_min_area_um2: 10000,
  exclude_ink: true,
  ink_od: 0.3,
  tissue_only: true,
  detect_channel: "auto",
  detect_threshold: 0.1,
  background_radius_um: 8,
  smooth_sigma_um: 1,
  min_nucleus_um2: 10,
  max_nucleus_um2: 400,
  split_nuclei: true,
  nucleus_boundary: "half_max",
  cell_expansion_um: 5,
  membrane_um: 1,
  compartment: "nucleus",
  thresholds: [0.2, 0.4, 0.6],
  pixel_dab_threshold: 0.2,
  tile_px: 2048,
  um_per_px_override: null,
};

/** Parameters of a saved analysis; settings it does not know yet are off. */
export function savedIhcParams(params: unknown): IhcParams {
  return { ...IHC_DEFAULTS, exclude_ink: false, tissue_only: false, ...(params as Partial<IhcParams>) };
}

/** Only re-score stored cells (no new detection): saved right away. */
export const IHC_SCORING_KEYS = ["thresholds", "pixel_dab_threshold", "compartment", "tile_px"] as const;
/** DAB OD histogram: bin width and bin count (0 … 3 OD). */
export const IHC_BIN = 0.005;

export interface IhcScore {
  n_cells: number;
  n_negative: number;
  n_1plus: number;
  n_2plus: number;
  n_3plus: number;
  pct_1plus: number;
  pct_2plus: number;
  pct_3plus: number;
  positive_pct: number;
  h_score: number;
  mean_intensity_score: number;
  allred_proportion: number;
  allred_intensity: number;
  allred_score: number;
  irs_proportion: number;
  irs: number;
  cells_per_mm2: number | null;
  positive_per_mm2: number | null;
  tissue_area_mm2: number;
  er_pr_category: "negative" | "low positive" | "positive" | "n/a";
  pixel_positive_pct?: number;
  pixel_mean_dab_od?: number;
  pixel_h_score?: number;
}

export interface IhcResultView {
  file_id: string;
  name?: string;
  error: string | null;
  analyzed_at?: number;
  summary?: IhcScore;
  /** DAB OD histogram of the cells, per scoring compartment. */
  hists?: Record<IhcCompartment, number[]>;
  pixel_hist?: number[];
  needs_rerun?: boolean;
  n_detected?: number;
  image_um_per_px?: number;
  width_um?: number;
  height_um?: number;
  tissue_area_mm2?: number;
  background?: number[];
  /** Tissue threshold used (missing in results from before it could be automatic). */
  tissue_od?: number;
  params?: IhcParams;
}

export type IhcCellKey = "x_um" | "y_um" | "nucleus_area_um2" | "cell_area_um2" | "hematoxylin" | IhcCompartment;

export interface IhcPreview {
  region_um: [number, number, number, number];
  image_size_um: [number, number];
  view_um_per_px: number;
  background: number[];
  /** Tissue threshold used. */
  tissue_od: number;
  width: number;
  height: number;
  image: string;
  nuclei: IhcOutline;
  outlines: IhcOutline;
  /** Histogram bin of every cell per compartment (base64 uint16). */
  bins: Record<IhcCompartment, string>;
  /** Measurements of every cell (base64 float32). */
  cells: Record<IhcCellKey, string>;
  hists: Record<IhcCompartment, number[]>;
  pixel_hist: number[];
  tissue_area_mm2: number;
  error: string | null;
}

/** Boundary pixels in reading order: gap to the previous pixel and cell number (base64 uint32). */
export interface IhcOutline {
  gaps: string;
  cells: string;
}

/** Every counted cell: x, y in units of `step_um` and histogram bin (base64 uint16 each). */
export interface IhcCellMap {
  n: number;
  step_um: number;
  x: string;
  y: string;
  bins: string;
}

/** Closed polygons: points of each, and x, y of all points in units of `step_um` (base64 uint16). */
export interface IhcRings {
  sizes: number[];
  points: string;
  step_um: number;
}

/** Tissue and marker pen found on the overview. */
export interface IhcTissue {
  width_um: number;
  height_um: number;
  /** Threshold used, and whether it was set automatically. */
  tissue_od: number;
  auto: boolean;
  /** False: nothing above the threshold, so the whole image is analysed. */
  found: boolean;
  area_mm2: number | null;
  tissue: IhcRings;
  ink_area_mm2: number;
  ink: IhcRings;
  /** x, y, w, h around the middle of the tissue: a first look at the cells. */
  focus_um: [number, number, number, number];
}

/** Drawn by hand, in µm: analyse only here, or leave this out. */
export interface IhcRegion {
  id: string;
  kind: "include" | "exclude";
  points: [number, number][];
}

export const IHC_TISSUE_KEYS = ["tissue_od", "tissue_min_area_um2", "exclude_ink", "ink_od"] as const;
export type IhcTissueParams = Pick<IhcParams, (typeof IHC_TISSUE_KEYS)[number]>;

export interface IhcGroupSummary {
  group: string;
  n: number;
  metrics: Record<string, Stat>;
  values: Record<string, number[]>;
  pooled: IhcScore;
}

export interface IhcSummary {
  type: "ihc";
  groups: IhcGroupSummary[];
  images: (IhcScore & { file_id: string; name: string; group: string; needs_rerun: boolean; low_cell_count: boolean })[];
  total: number;
  min_cells: number;
}

export type TileMode = "magnification" | "um_per_px" | "scale";
export type TileRegion = "tissue" | "all" | "rois";
export type TileFormat = "png" | "jpg" | "tiff";

export interface TileParams {
  mode: TileMode;
  magnification: number;
  um_per_px: number;
  scale: number;
  size_unit: "px" | "um";
  tile_w: number;
  tile_h: number;
  overlap: number;
  region: TileRegion;
  /** [x, y, w, h] in µm (px when the image is uncalibrated). */
  rois: number[][];
  min_tissue: number;
  max_tiles: number;
  scale_bar: boolean;
  scale_bar_um: number | null;
  overlay: boolean;
  format: TileFormat;
  jpeg_quality: number;
  allow_upsample: boolean;
}

export const TILE_DEFAULTS: TileParams = {
  mode: "magnification",
  magnification: 20,
  um_per_px: 0.5,
  scale: 0.5,
  size_unit: "px",
  tile_w: 1024,
  tile_h: 1024,
  overlap: 0,
  region: "tissue",
  rois: [],
  min_tissue: 0.5,
  max_tiles: 500,
  scale_bar: true,
  scale_bar_um: null,
  overlay: false,
  format: "png",
  jpeg_quality: 92,
  allow_upsample: false,
};

export interface TilePlan {
  tile_count: number;
  candidates: number;
  dropped: number;
  width: number;
  height: number;
  factor: number;
  um_per_px: number | null;
  magnification: number | null;
  capped: boolean;
  field_um: [number, number] | null;
  scale_bar_um: number | null;
  units: "um" | "px";
  /** [x, y, w, h, tissue fraction] in `units`. */
  tiles: [number, number, number, number, number][];
}

export type ColocThresholdMethod = "bisection" | "costes" | "otsu" | "li" | "triangle" | "percentile" | "manual";
export type ColocProfileScale = "raw" | "8bit" | "normalized";
export type ColocDistanceUnit = "auto" | "um" | "px";
export type ColocFigureFormat = "png" | "jpg" | "tiff" | "svg" | "pdf";
export type ColocChartKind = "line_profile" | "cytofluorogram" | "ica" | "ccf" | "group_summary" | "composite";
export type ColocTableKind = "line_profile" | "group_column" | "summary" | "ccf" | "cytofluorogram";

export interface ColocParams {
  channel_a: number | null;
  channel_b: number | null;
  profile_channels: number[] | null;
  background_subtract: boolean;
  background_radius: number;
  threshold_method: ColocThresholdMethod;
  threshold_a: number;
  threshold_b: number;
  threshold_percentile: number;
  zero_zero_exclude: boolean;
  compute_ccf: boolean;
  ccf_max_shift: number;
  compute_costes_rand: boolean;
  costes_rand_iterations: number;
  psf_px: number;
  costes_block_size: number;
  cyto_bins: number;
  line_width: number;
  profile_scale: ColocProfileScale;
  um_per_px_override: number | null;
}

export const COLOC_DEFAULTS: ColocParams = {
  channel_a: null,
  channel_b: null,
  profile_channels: null,
  background_subtract: false,
  background_radius: 0,
  threshold_method: "bisection",
  threshold_a: 0,
  threshold_b: 0,
  threshold_percentile: 50,
  zero_zero_exclude: false,
  compute_ccf: true,
  ccf_max_shift: 20,
  compute_costes_rand: false,
  costes_rand_iterations: 100,
  psf_px: 3,
  costes_block_size: 0,
  cyto_bins: 128,
  line_width: 1,
  profile_scale: "raw",
  um_per_px_override: null,
};

export interface ColocMetrics {
  pearson_r: number | null;
  pearson_r_above: number | null;
  pearson_r_below: number | null;
  r2: number | null;
  spearman_rho: number | null;
  kendall_tau: number | null;
  overlap_r: number | null;
  k1: number | null;
  k2: number | null;
  manders_m1: number | null;
  manders_m2: number | null;
  manders_tm1: number | null;
  manders_tm2: number | null;
  icq: number | null;
  coloc_pixels?: number;
  coloc_area_pct: number | null;
  a_above_pct?: number | null;
  b_above_pct?: number | null;
  ols_slope: number | null;
  ols_intercept: number | null;
  tls_slope: number | null;
  tls_intercept: number | null;
}

export interface ColocThresholds {
  method_requested: string;
  method_used: string;
  ta: number | null;
  tb: number | null;
  costes_converged: boolean | null;
  r_below: number | null;
}

export interface ColocCytofluorogram {
  bins: number;
  a_min: number;
  a_max: number;
  b_min: number;
  b_max: number;
  max_count: number;
  cells: [number, number, number][];
}

export interface ColocIca {
  icq: number | null;
  a_norm: number[];
  b_norm: number[];
  pdm_norm: number[];
}

export interface ColocCcf {
  shifts_px: number[];
  shifts_um: number[] | null;
  r_values: (number | null)[];
  peak_dx_px: number;
  peak_dx_um: number | null;
  peak_r: number | null;
}

export interface ColocRandomization {
  r_obs: number | null;
  r_rand_mean?: number | null;
  r_rand_sd?: number | null;
  costes_p?: number | null;
  p_value: number | null;
  jacop_pct?: number | null;
  iterations: number;
  block_size: number;
  psf_px?: number;
  hist_edges?: number[];
  hist_counts?: number[];
  error?: string;
}

export interface ColocWarning {
  code: "y_intercept_high" | "negative_correlation" | "threshold_not_converged" | "saturated_pixels" | "zero_heavy_background" | string;
  severity: "warning" | "info";
  ratio?: number;
  intercept?: number;
  pct?: number;
  pct_a?: number;
  pct_b?: number;
  fallback?: string;
}

export interface ColocRegionResult {
  id?: string;
  name?: string;
  pixel_count: number;
  error?: string;
  metrics: ColocMetrics;
  thresholds?: ColocThresholds;
  warnings?: ColocWarning[];
  cytofluorogram?: ColocCytofluorogram;
  ica?: ColocIca;
  ccf?: ColocCcf | null;
  randomization?: ColocRandomization | null;
}

export interface ColocLine {
  id: string;
  name: string;
  points: number[][];
  line_width: number;
  scale: ColocProfileScale;
  smooth?: number;
  channels: number[] | null;
}

export type ColocAutoRoiMode = "cell_expand" | "nucleus" | "cytoplasm" | "signal";
export type ColocSummaryScope = "global" | "roi";

export interface ColocRoi {
  id: string;
  name: string;
  type: "rect" | "ellipse" | "polygon";
  points: number[][];
  holes?: number[][][];
  source?: "auto" | "manual";
  mode?: ColocAutoRoiMode;
}

export interface ColocLineProfile {
  id: string;
  name: string;
  n: number;
  length_px: number;
  length_um: number | null;
  line_width: number;
  scale: ColocProfileScale;
  smooth?: number;
  distances_px: number[];
  distances_um: number[] | null;
  channels: { index: number; name: string; color: number[]; values: number[]; min: number; max: number; mean: number }[];
  metrics: Record<string, number | null>;
}

export interface ColocPlotStyle {
  title: string;
  x_label: string;
  y_label: string;
  x_min: number | null;
  x_max: number | null;
  x_step: number | null;
  y_min: number | null;
  y_max: number | null;
  y_step: number | null;
  line_width: number;
  spine_width: number;
  tick_length: number;
  font_size: number;
  width_in: number;
  height_in: number;
  dpi: number;
  legend_pos: "outside right" | "upper right" | "upper left" | "none";
  font_family: "sans" | "serif";
  distance_unit: ColocDistanceUnit;
  show_stats: boolean;
  transparent: boolean;
  channel_labels: Record<string, string>;
  channel_colors: Record<string, string>;
}

export const COLOC_PLOT_STYLE_DEFAULTS: ColocPlotStyle = {
  title: "",
  x_label: "",
  y_label: "",
  x_min: null,
  x_max: null,
  x_step: null,
  y_min: null,
  y_max: null,
  y_step: null,
  line_width: 1.8,
  spine_width: 2.0,
  tick_length: 6.0,
  font_size: 12.0,
  width_in: 6.2,
  height_in: 4.2,
  dpi: 300,
  legend_pos: "outside right",
  font_family: "sans",
  distance_unit: "auto",
  show_stats: false,
  transparent: false,
  channel_labels: {},
  channel_colors: {},
};

export interface ColocResult {
  file_id: string;
  name: string;
  width: number;
  height: number;
  um_per_px: number | null;
  file_um_per_px?: number | null;
  channels: ChannelBrief[];
  channel_a: number;
  channel_b: number;
  profile_channels: number[];
  global: ColocRegionResult;
  roi_results: Record<string, ColocRegionResult>;
  line_profiles: Record<string, ColocLineProfile>;
  lines: ColocLine[];
  rois: ColocRoi[];
  plot_style: Partial<ColocPlotStyle>;
  suggested_psf_px?: number | null;
  error: string | null;
  analyzed_at: number | null;
  params?: ColocParams;
  preview?: boolean;
}

export interface ColocSummary {
  type: "coloc";
  scope?: ColocSummaryScope;
  total: number;
  image_total?: number;
  roi_total?: number;
  groups: { group: string; n: number; image_n?: number; metrics: Record<string, Stat>; values: Record<string, number[]> }[];
}

export interface ChannelBrief {
  index: number;
  name: string;
  color: number[];
}

export interface EduCounts {
  nuclei: number;
  positive: number;
  independent: number;
  excluded: number;
  ratio: number | null;
  ratio_independent: number | null;
}

export interface AnalysisFile {
  file_id: string;
  name: string;
  file_name?: string;
  folder: string;
  group: string;
  width: number | null;
  height: number | null;
  channels: ChannelBrief[];
  /** Has a tile pyramid: shown in the slide viewer. */
  is_slide?: boolean;
  override: Record<string, unknown> | null;
  analyzed?: boolean;
  error?: string | null;
  /** Comet: valid/outlier/invalid/deleted; EdU: see EduCounts. */
  counts?: { valid: number; outlier: number; invalid: number; deleted: number } & Partial<EduCounts>;
  analyzed_at?: number;
  // EdU
  partner?: { file_id: string; name: string; channels: ChannelBrief[] } | null;
  threshold?: number | null;
  // Coloc
  coloc?: { pearson_r: number | null; manders_tm1: number | null; manders_tm2: number | null; icq: number | null; overlap_r: number | null };
  line_count?: number;
  roi_count?: number;
  roi_mean_pearson_r?: number | null;
  // IHC
  ihc?: IhcScore;
  needs_rerun?: boolean;
}

export interface AnalysisInfo {
  id: string;
  type: AnalysisType;
  name: string;
  params: CometParams | EduParams | ColocParams | IhcParams;
  status: "idle" | "queued" | "running" | "done";
  progress: number;
  created_at: number;
  updated_at: number;
  file_count: number;
  files: AnalysisFile[] | null;
  // EdU
  unpaired?: { file_id: string; name: string; reason: "no_nucleus" | "no_edu" }[];
  pooled_thresholds?: Record<string, number | null>;
}

export interface Comet {
  key: number;
  num?: number;
  status: "valid" | "outlier" | "invalid";
  reasons: string[];
  outline: number[][];
  hull?: number[][];
  head?: { cx: number; cy: number; r: number } | null;
  metrics?: Record<string, number>;
  profiles?: { comet: number[]; head: number[]; tail: number[] };
  /** Added by hand: where (a click or an outline), found again at every run. */
  manual?: boolean;
  seed?: { point?: number[]; polygon?: number[][] };
}

export interface CometResult {
  file_id: string;
  name: string;
  width: number;
  height: number;
  channel: number;
  threshold?: number;
  comets: Comet[];
  deleted: number[];
  um_per_px: number | null;
  error: string | null;
  analyzed_at: number | null;
  params?: CometParams;
  preview?: boolean;
}

export interface EduNucleus {
  key: number;
  /** Flat [x0, y0, x1, y1, …] in image pixels. */
  outline: number[];
  cx: number;
  cy: number;
  area: number;
  dapi: number;
  edu: number;
}

export interface EduObject {
  key: number;
  outline: number[];
  cx: number;
  cy: number;
  area: number;
  mean: number;
}

export interface EduChannelMeta {
  file_id: string;
  file: string;
  channel: number;
  channel_name: string;
  color: number[];
}

export interface EduResult {
  file_id: string;
  name: string;
  width: number;
  height: number;
  nuclei: EduNucleus[];
  edu_objects: EduObject[];
  marks: Record<string, "positive" | "negative" | "excluded">;
  edu_deleted: number[];
  auto_thresholds: Record<string, number | null>;
  nucleus_level: number;
  edu_seg_level: number;
  diameter: number;
  median_area: number;
  background_radius: number;
  nucleus?: EduChannelMeta;
  edu?: EduChannelMeta;
  um_per_px: number | null;
  error: string | null;
  analyzed_at: number | null;
  params?: EduParams;
  preview?: boolean;
}

export interface Stat {
  n: number;
  mean: number | null;
  sd: number | null;
  sem: number | null;
  median: number | null;
  min: number | null;
  max: number | null;
}

export interface AnalysisSummary {
  total: number;
  include_outliers: boolean;
  groups: { group: string; metrics: Record<string, Stat>; values: Record<string, number[]> }[];
}

export interface EduGroupSummary {
  group: string;
  fields: number;
  nuclei: number;
  positive: number;
  independent: number;
  pooled_percent: number | null;
  pooled_percent_independent: number | null;
  percent: Stat;
  percent_independent: Stat;
  values: number[];
  values_independent: number[];
  names: string[];
}

export interface EduSummary {
  type: "edu";
  count_mode: EduCountMode;
  groups: EduGroupSummary[];
  threshold: number | null;
  pooled: Record<string, number | null>;
  total: number;
}

export interface PairingResult {
  fields: { file_id: string; name: string; folder: string; nucleus: string; edu: string | null }[];
  unpaired: { file_id: string; name: string; reason: "no_nucleus" | "no_edu" }[];
}

export async function listAnalyses(): Promise<AnalysisInfo[]> {
  return (await json<{ analyses: AnalysisInfo[] }>(await fetch("/api/analyses"))).analyses;
}

export async function createAnalysis(body: {
  name?: string;
  type?: AnalysisType;
  file_ids?: string[];
  folders?: string[];
  params?: Partial<CometParams> | Partial<EduParams> | Partial<ColocParams> | Partial<IhcParams>;
  run?: boolean;
}): Promise<AnalysisInfo> {
  return json(await send("/api/analyses", "POST", body));
}

export async function pairAnalysisFiles(body: { file_ids?: string[]; folders?: string[]; edu_kind?: EduKind }): Promise<PairingResult> {
  return json(await send("/api/analyses/pairing", "POST", body));
}

export async function getAnalysis(id: string): Promise<AnalysisInfo> {
  return json(await fetch(`/api/analyses/${id}`));
}

export async function updateAnalysis(
  id: string,
  body: Partial<{ name: string; params: Partial<CometParams> | Partial<EduParams> | Partial<ColocParams> | Partial<IhcParams>; groups: Record<string, string>; file_ids: string[] }>,
): Promise<AnalysisInfo> {
  return json(await send(`/api/analyses/${id}`, "PATCH", body));
}

export async function deleteAnalysis(id: string): Promise<void> {
  await json(await send(`/api/analyses/${id}`, "DELETE"));
}

export async function runAnalysis(id: string, fileIds?: string[]): Promise<{ queued: number }> {
  return json(await send(`/api/analyses/${id}/run`, "POST", { file_ids: fileIds ?? null }));
}

/** Stop a running analysis; images already finished keep their results. */
export async function stopAnalysis(id: string): Promise<{ stopping: boolean }> {
  return json(await send(`/api/analyses/${id}/stop`, "POST", {}));
}

export async function getAnalysisResult<T = CometResult>(id: string, fileId: string): Promise<T | null> {
  const res = await fetch(`/api/analyses/${id}/results/${fileId}`);
  if (res.status === 202) return null;
  return json(res);
}

export const getCometResult = (id: string, fileId: string) => getAnalysisResult<CometResult>(id, fileId);

/** One image analysed with draft parameters; nothing is stored. */
export async function previewAnalysis<T = CometResult>(id: string, fileId: string, params: Record<string, unknown>, signal?: AbortSignal): Promise<T> {
  return json(
    await fetch(`/api/analyses/${id}/preview`, {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({ file_id: fileId, params }),
      signal,
    }),
  );
}

export async function patchAnalysisResult<R = ColocResult>(
  id: string,
  fileId: string,
  body: {
    deleted?: number[];
    params?: Record<string, unknown>;
    reset_params?: boolean;
    /** False: store the parameters without analysing the image again. */
    run?: boolean;
    marks?: Record<string, "positive" | "negative" | "excluded">;
    edu_deleted?: number[];
    lines?: ColocLine[];
    rois?: ColocRoi[];
    plot_style?: Partial<ColocPlotStyle>;
    /** Comet: find and add the comet at a point or inside an outline (image px). */
    add_comet?: { point: [number, number] } | { polygon: [number, number][] };
  },
): Promise<{ result?: R; queued?: number; added?: number; replaced?: number[] }> {
  return json(await send(`/api/analyses/${id}/results/${fileId}`, "PATCH", body));
}

export const patchCometResult = patchAnalysisResult;

export async function analysisSummary(id: string, includeOutliers: boolean): Promise<AnalysisSummary> {
  return json(await fetch(`/api/analyses/${id}/summary?include_outliers=${includeOutliers}`));
}

export async function eduSummary(id: string): Promise<EduSummary> {
  return json(await fetch(`/api/analyses/${id}/summary`));
}

export async function colocSummary(id: string, scope?: ColocSummaryScope): Promise<ColocSummary> {
  const qs = scope ? `?scope=${encodeURIComponent(scope)}` : "";
  return json(await fetch(`/api/analyses/${id}/summary${qs}`));
}

function filenameFromDisposition(header: string | null, fallback: string): string {
  if (!header) return fallback;
  const star = /filename\*=UTF-8''([^;]+)/i.exec(header);
  if (star) {
    try {
      return decodeURIComponent(star[1]);
    } catch {
      // ignore decode error
    }
  }
  const plain = /filename="([^"]+)"/i.exec(header);
  return plain ? plain[1] : fallback;
}

export function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function exportColocFigure(
  id: string,
  body: {
    chart: ColocChartKind;
    format: ColocFigureFormat;
    file_id?: string | null;
    line_id?: string | null;
    roi_id?: string | null;
    metric?: string;
    style?: Partial<ColocPlotStyle>;
    scope?: ColocSummaryScope;
  },
): Promise<string> {
  const res = await fetch(`/api/analyses/${id}/coloc/figure`, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
  if (!res.ok) throw await parseError(res);
  const fname = filenameFromDisposition(res.headers.get("content-disposition"), `coloc_${body.chart}.${body.format}`);
  triggerBlobDownload(await res.blob(), fname);
  return fname;
}

export async function fetchColocTable(
  id: string,
  body: {
    kind: ColocTableKind;
    file_id?: string | null;
    line_id?: string | null;
    roi_id?: string | null;
    metric?: string;
    format?: "csv" | "tsv";
    distance_unit?: ColocDistanceUnit;
    scope?: ColocSummaryScope;
  },
): Promise<{ text: string; blob: Blob; filename: string }> {
  const res = await fetch(`/api/analyses/${id}/coloc/table`, {
    method: "POST",
    headers: JSON_HEADERS,
    body: JSON.stringify(body),
  });
  if (!res.ok) throw await parseError(res);
  const ext = body.format ?? "csv";
  const fname = filenameFromDisposition(res.headers.get("content-disposition"), `coloc_${body.kind}.${ext}`);
  const blob = await res.blob();
  const text = await blob.text();
  return { text, blob, filename: fname };
}

export async function runCostesRandomization(
  id: string,
  body: { file_id: string; roi_id?: string | null; iterations?: number; psf_px?: number; block_size?: number },
): Promise<ColocRandomization> {
  return json(await send(`/api/analyses/${id}/coloc/randomization`, "POST", body));
}

export async function batchColocLines(
  id: string,
  body: {
    mode: "auto_per_image" | "copy_to_all" | "clear";
    file_ids?: string[] | null;
    source_file_id?: string | null;
    line_id?: string | null;
    selected_file_id?: string | null;
    length_um?: number | null;
    length_px?: number | null;
    angle_deg?: number;
    line_width?: number;
    scale?: ColocProfileScale;
    smooth?: number;
    replace?: boolean;
  },
): Promise<{ updated: number; selected_result?: ColocResult | null }> {
  return json(await send(`/api/analyses/${id}/coloc/batch-lines`, "POST", body));
}

export async function autoColocRois(
  id: string,
  body: {
    mode: ColocAutoRoiMode | "clear_auto" | "clear_all";
    seed_channel?: number | null;
    threshold_method?: "otsu" | "li" | "triangle";
    threshold_factor?: number;
    expand_px?: number;
    split_touching?: boolean;
    split_strength?: number;
    min_area?: number;
    max_area?: number;
    exclude_border?: boolean;
    double_positive_only?: boolean;
    max_cells?: number;
    replace?: "auto" | "all" | "append";
    file_ids?: string[] | null;
    selected_file_id?: string | null;
  },
): Promise<{
  updated: number;
  total_rois: number;
  per_file?: Record<string, number>;
  errors?: Record<string, string>;
  selected_result?: ColocResult | null;
  meta?: {
    mode: string;
    seed_channel: number | null;
    detected: number;
    kept: number;
    expand_px: number;
    diameter: number;
  } | null;
}> {
  return json(await send(`/api/analyses/${id}/coloc/auto-rois`, "POST", body));
}

export async function exportAnalysis(id: string): Promise<{ id: string }> {
  return json(await send(`/api/analyses/${id}/export`, "POST"));
}

export async function ihcCellMap(id: string, fileId: string, compartment: IhcCompartment, signal?: AbortSignal): Promise<IhcCellMap> {
  return json(await fetch(`/api/analyses/${id}/ihc/cell-map/${fileId}?compartment=${compartment}`, { signal }));
}

export async function ihcTissue(id: string, fileId: string, p: IhcTissueParams, signal?: AbortSignal): Promise<IhcTissue> {
  const query = new URLSearchParams(IHC_TISSUE_KEYS.map((k) => [k, String(p[k])]));
  return json(await fetch(`/api/analyses/${id}/ihc/tissue/${fileId}?${query}`, { signal }));
}

export async function ihcRegions(id: string, fileId: string): Promise<IhcRegion[]> {
  return (await json<{ regions: IhcRegion[] }>(await fetch(`/api/analyses/${id}/ihc/regions/${fileId}`))).regions;
}

export async function setIhcRegions(id: string, fileId: string, regions: IhcRegion[]): Promise<IhcRegion[]> {
  return (await json<{ regions: IhcRegion[] }>(await send(`/api/analyses/${id}/ihc/regions/${fileId}`, "PUT", { regions }))).regions;
}

export async function ihcSummary(id: string): Promise<IhcSummary> {
  return json(await fetch(`/api/analyses/${id}/summary`));
}

/** Tiles of an image in an IHC analysis (`analysisId`) or of any slide/image file. */
export type TileTarget = { analysisId: string; fileId: string; params?: undefined } | { analysisId?: undefined; fileId: string; params?: Partial<IhcParams> };

export async function planIhcTiles(target: TileTarget, tiles: TileParams, signal?: AbortSignal): Promise<TilePlan> {
  const url = target.analysisId ? `/api/analyses/${target.analysisId}/ihc/tiles/plan` : `/api/files/${target.fileId}/ihc/tiles/plan`;
  const body = target.analysisId ? { file_id: target.fileId, tiles } : { tiles, params: target.params ?? null };
  return json(await fetch(url, { method: "POST", headers: JSON_HEADERS, body: JSON.stringify(body), signal }));
}

/** Colour adjustment to draw into the exported tiles, per file id. */
export type TileColors = Record<string, { levels: [number, number, number][]; saturation: number }>;

/** Queues a ZIP export job; `fileIds` (analysis only) = subset of its images, default all. */
export async function exportIhcTiles(target: TileTarget, tiles: TileParams, fileIds?: string[] | null, colors: TileColors | null = null): Promise<{ id: string }> {
  if (target.analysisId) return json(await send(`/api/analyses/${target.analysisId}/ihc/tiles/export`, "POST", { file_ids: fileIds ?? null, tiles, colors }));
  return json(await send(`/api/files/${target.fileId}/ihc/tiles/export`, "POST", { tiles, params: target.params ?? null, colors }));
}

export function analysisImageUrl(
  id: string,
  fileId: string,
  version: number | null | undefined,
  opts: { role?: "nucleus" | "edu" | "overlay"; channel?: number | null } = {},
): string {
  const extra = `${opts.role ? `&role=${opts.role}` : ""}${opts.channel !== undefined && opts.channel !== null ? `&channel=${opts.channel}` : ""}`;
  return `/api/analyses/${id}/image/${fileId}?v=${version ?? 0}${extra}`;
}

export async function getDupeLensConfig(): Promise<DupeLensConfig> {
  return json(await fetch("/api/dupelens/config"));
}

export async function testDupeLens(): Promise<DupeLensTestResult> {
  return json(await send("/api/dupelens/test", "POST"));
}

export async function getDupeLensEngines(): Promise<{ engines: DupeLensEngine[]; default_engine: string }> {
  return json(await fetch("/api/dupelens/engines"));
}

export async function listDedupeJobs(): Promise<DedupeJob[]> {
  return (await json<{ jobs: DedupeJob[] }>(await fetch("/api/dedupe"))).jobs;
}

export async function previewDedupeGroups(body: {
  file_ids?: string[];
  folders?: string[];
  auto_group?: boolean;
}): Promise<DedupeGroupPreview> {
  return json(await send("/api/dedupe/preview", "POST", body));
}

export async function createDedupeJob(body: {
  name?: string;
  file_ids?: string[];
  folders?: string[];
  engine_ids?: string[];
  upload_mode?: "channels" | "composite";
  auto_group?: boolean;
}): Promise<DedupeJob> {
  return json(await send("/api/dedupe", "POST", body));
}

export async function getDedupeJob(id: string): Promise<DedupeJob> {
  return json(await fetch(`/api/dedupe/${encodeURIComponent(id)}`));
}

export async function cancelDedupeJob(id: string): Promise<DedupeJob> {
  return json(await send(`/api/dedupe/${encodeURIComponent(id)}/cancel`, "POST"));
}

export async function deleteDedupeJob(id: string): Promise<void> {
  await json(await send(`/api/dedupe/${encodeURIComponent(id)}`, "DELETE"));
}

export function dedupeArtifactUrl(jobId: string, artifactPath: string): string {
  return `/api/dedupe/${encodeURIComponent(jobId)}/artifact?path=${encodeURIComponent(artifactPath)}`;
}

export function dedupeReportUrl(jobId: string): string {
  return `/api/dedupe/${encodeURIComponent(jobId)}/report`;
}

export async function reviewDedupeFinding(
  jobId: string,
  findingId: string,
  body: { decision: "confirmed" | "excluded" | "uncertain"; note?: string },
): Promise<DedupeJob> {
  return json(await send(`/api/dedupe/${encodeURIComponent(jobId)}/findings/${encodeURIComponent(findingId)}/review`, "POST", body));
}

export async function applyDedupe(
  jobId: string,
  body: { remove_file_ids?: string[]; remove_group_ids?: string[]; action: "move" | "delete"; target_folder?: string },
): Promise<{
  action: "move" | "delete";
  count: number;
  target_folder: string | null;
  skipped_file_ids: string[];
  undo?: MoveUndo | null;
  job: DedupeJob;
}> {
  return json(await send(`/api/dedupe/${encodeURIComponent(jobId)}/apply`, "POST", body));
}
