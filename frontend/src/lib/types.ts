export type Lang = "zh" | "en";
export type Theme = "light" | "dark" | "system";
export type TextSize = "normal" | "large" | "xlarge";

export interface ChannelInfo {
  index: number;
  name: string;
  color: number[];
  emission_nm: number | null;
  excitation_nm: number | null;
  modality: string[];
  lut_min: number | null;
  lut_max: number | null;
  lut_gamma: number;
  brightness?: number;
  min_pct?: number;
  max_pct?: number;
  visible?: boolean;
  suggested_min: number;
  suggested_max: number;
}

export interface AxisInfo {
  name: string;
  size: number;
}

export interface FileSummary {
  id: string;
  name: string;
  /** Workspace folder path, "" for the root, e.g. "20260918H2/vector 6h". */
  folder: string;
  /** Source format; missing on files imported before OME-TIFF support (= ND2).
   * "lif": one image of an imported Leica LIF project (named by LAS X, no file extension). */
  format?: "nd2" | "ome-tiff" | "tiff" | "mrxs" | "lif" | null;
  /** Resolution levels [width, height] of (OME-)TIFF slides, finest first. */
  levels?: number[][] | null;
  size_bytes: number;
  status: string;
  error?: string | null;
  version: number[] | null;
  dtype: string | null;
  shape: number[];
  axes: AxisInfo[];
  width: number | null;
  height: number | null;
  channels: ChannelInfo[];
  voxel_um: number[];
  objective: string | null;
  magnification: number | null;
  /** Confocal scan zoom (Nikon / Leica); 1 or missing for camera images. */
  zoom?: number | null;
  /** False when the file carries no pixel size (no scale bar can be drawn). */
  calibrated?: boolean | null;
  na: number | null;
  acquired: string | null;
  instrument: string | null;
  software: string | null;
  bits_significant: number | null;
  is_rgb: boolean;
  created_at: number | null;
  /** Background preparation of the preview after import. */
  prepare?: "pending" | "ready" | "error" | null;
  /** Version of the prepared previews (changes when the cache is rebuilt). */
  prepared_at?: number | null;
  /** True when created by cropping another image in the workspace. */
  cropped?: boolean | null;
  /** True when modified by in-place or studio channel/crop edits. */
  edited?: boolean | null;
  /** EVOS / vendor metadata group ID linking split channels of one field. */
  composite_group_id?: string | null;
  /** True when created by merging split single-channel files into a composite OME-TIFF. */
  merged?: boolean | null;
  merge_sources?: { id: string; name: string; channel: string }[] | null;
  orig_width?: number | null;
  orig_height?: number | null;
  crop?: {
    x: number;
    y: number;
    w: number;
    h: number;
    ratio_label?: string;
    source_id?: string;
    source_name?: string;
  } | null;
}

export interface ChannelEdit {
  index?: number;
  name?: string;
  brightness?: number;
  min_pct?: number;
  max_pct?: number;
  lut_min?: number;
  lut_max?: number;
  gamma?: number;
  visible?: boolean;
  color?: number[];
}

export interface CropRequest {
  x: number;
  y: number;
  w: number;
  h: number;
  ratio_label?: string;
  name?: string;
  folder?: string;
  mode?: "new" | "inplace";
  channel_edits?: ChannelEdit[];
  t?: number;
  z?: number;
  p?: number;
}

export type ThresholdMethod = "Otsu" | "Li" | "Huang" | "Triangle" | "Mean" | "IsoData" | "Moments";

export interface NucleusParams {
  channel_index?: number | null;
  threshold_method: ThresholdMethod;
  smooth_um: number;
  min_area_um2: number;
  max_area_um2: number;
  min_circularity: number;
  watershed: boolean;
  ws_solidity: number;
  exclude_edges: boolean;
  t?: number;
  z?: number;
  p?: number;
}

export interface NucleusRoi {
  id: number;
  cx: number;
  cy: number;
  area_px: number;
  area_um2: number;
  circularity: number;
  solidity: number;
  mean_intensity: number;
  sum_intensity: number;
  touches_edge: boolean;
  bounds: { x: number; y: number; w: number; h: number };
  contour: [number, number][];
}

export interface NucleusResult {
  channel_index: number;
  threshold: number;
  nuclei: NucleusRoi[];
  recommended_center: { x: number; y: number } | null;
  width?: number;
  height?: number;
}

export interface BatchItemApply {
  file_id: string;
  crop?: { x: number; y: number; w: number; h: number; ratio_label?: string } | null;
  channel_edits?: ChannelEdit[];
  name?: string;
}

export interface BatchApplyRequest {
  items?: BatchItemApply[];
  file_ids?: string[];
  mode: "inplace" | "new";
  folder?: string;
  ratio_label?: string;
  unified_channel_edits?: ChannelEdit[];
  auto_nucleus?: boolean;
  nucleus_params?: Partial<NucleusParams>;
  crop_width?: number;
  crop_height?: number;
}

export interface ProjectInfo {
  id: string;
  name: string;
  description: string;
  file_ids: string[];
  settings: Record<string, unknown>;
  created_at: number;
  updated_at: number;
}

export interface FileDetail extends FileSummary {
  text_info: Record<string, string>;
  experiment: unknown[];
  events: Record<string, unknown>[];
  metadata: Record<string, unknown>;
  app_info: Record<string, unknown>;
  groups: Record<string, unknown>;
  /** Upload of a LIF project: the folder it became and how many images it holds. */
  imported?: { folder: string; count: number } | null;
}

export interface LutSetting {
  min: number;
  max: number;
  gamma: number;
  brightness?: number;
  min_pct?: number;
  max_pct?: number;
  visible: boolean;
  color: number[];
}

export interface JobInfo {
  id: string;
  status: "queued" | "running" | "done" | "error";
  progress: number;
  message: string;
  created_at: number;
  download_name?: string | null;
  error?: string | null;
  format?: string | null;
  file_ids: string[];
  label?: string | null;
}

export type CodeKind = "permanent" | "temporary";
export type CodeStatus = "active" | "expired" | "disabled";

export interface AccessUser {
  id: string;
  label: string;
  role: "admin" | "user";
  kind: CodeKind;
  expires_at: number | null;
  created_at: number | null;
  last_login_at: number | null;
  disabled: boolean;
  status: CodeStatus;
  usage: { files: number; bytes: number };
}

export interface AccessCode extends AccessUser {
  code: string;
}

/** What an export targets: a set of files and/or whole folders (recursive). */
export interface ExportTarget {
  fileIds: string[];
  folders: string[];
  label: string;
}

export type Tool = "pan" | "probe" | "line" | "rect" | "ellipse" | "polygon";

export type PlaneData = Uint8Array | Uint16Array | Float32Array;

export interface PackedPlane {
  width: number;
  height: number;
  dtype: "u8" | "u16" | "f32";
  channels: {
    name: string;
    color: number[];
    suggestedMin: number;
    suggestedMax: number;
    data: PlaneData;
  }[];
}

export interface MeasureResult {
  tool: string;
  area_px: number;
  area_um2: number | null;
  length_px: number;
  length_um: number | null;
  channels: {
    name: string;
    count: number;
    min?: number;
    max?: number;
    mean?: number;
    std?: number;
    sum?: number;
  }[];
  profiles?: {
    name: string;
    distance_px: number;
    distance_um?: number;
    values: number[];
  }[];
}

export interface SlideLevel {
  width: number;
  height: number;
  /** Full-resolution width / level width. */
  downsample: number;
  /** Built by the server (2x2 binning) because the file has no such level. */
  virtual: boolean;
}

export interface AssociatedImage {
  name: string;
  width: number;
  height: number;
}

export interface SlideInfo {
  id: string;
  width: number;
  height: number;
  tile_size: number;
  dtype: string;
  levels: SlideLevel[];
  sizes: { T: number; Z: number; C: number };
  channels: ChannelInfo[];
  autoscale: { index: number; min: number; max: number; gamma: number }[];
  /** Native RGB brightfield slide: channels are R/G/B components, not independent stains. */
  is_rgb?: boolean;
  /** Label / macro / thumbnail images shipped with the slide (OpenSlide associated images). */
  associated: AssociatedImage[];
  um_per_px: number | null;
  magnification: number | null;
  /** Cache version (see FileSummary.prepared_at). */
  version?: number;
}

export type ExportFormat = "ome-tiff" | "tiff" | "png" | "jpeg" | "original";

export type SlideExportFormat = "ome-tiff" | "tiff" | "png" | "jpeg" | "original";

export type RenderModeSetting = "auto" | "browser" | "server";

export interface PerformanceValues {
  render_mode: RenderModeSetting;
  tile_cache_mb: number;
  render_cache_mb: number;
  server_tile_quality: number;
  max_open_files: number;
  prepare_workers: number;
  analysis_workers: number;
  export_workers: number;
  raster_max_mpx: number;
  local_cache: boolean;
  local_cache_auto: boolean;
  local_cache_mb: number;
  cache_rebuild_users: boolean;
}

export interface PerformanceView {
  values: PerformanceValues;
  schema: Record<
    keyof PerformanceValues,
    { type: "int" | "choice" | "bool"; min?: number; max?: number; default: number | string | boolean; choices?: string[] }
  >;
  status: {
    cpu_count: number | null;
    memory_total: number | null;
    memory_available: number | null;
    tile_cache_bytes: number;
    render_cache_bytes: number;
    open_slides: number;
    exports_running: number;
    exports_waiting: number;
    analyses_running?: number;
    recommended?: PerformanceValues;
  };
}

export interface DupeLensConfig {
  configured: boolean;
  url_configured: boolean;
  code_configured: boolean;
  default_engine: string;
  timeout_seconds: number;
  url?: string;
  code_hint?: string;
}

export interface DupeLensEngine {
  id: string;
  name: string;
  version: string;
  quota_units?: number | null;
  available: boolean;
  description?: string;
}

export interface DupeLensTestResult {
  ok: boolean;
  configured: boolean;
  latency_ms?: number;
  status_code?: number;
  error_code?: string;
  error?: string;
  authenticated?: boolean;
  is_admin?: boolean;
  label?: string;
  max_groups?: number;
  max_images_per_group?: number;
  task_quota?: number | null;
  tasks_remaining?: number | null;
  quota_exhausted?: boolean;
  default_engine?: string;
  default_engine_available?: boolean;
  engines?: DupeLensEngine[];
}

export interface DedupeFileSnapshot {
  id: string;
  name: string;
  folder: string;
  size_bytes: number;
  width: number | null;
  height: number | null;
  channels: ChannelInfo[];
  acquired: string | null;
  created_at: number | null;
  cropped: boolean;
  prepared_at: number | null;
  format?: string | null;
  exists?: boolean;
  current_folder?: string | null;
  current_name?: string | null;
}

export interface DedupeReview {
  decision: "confirmed" | "excluded" | "uncertain";
  note?: string;
  updated_at?: number;
}

export interface DedupePairEngineEntry {
  engine_id: string;
  status: "high_confidence" | "needs_review";
  score: number;
  evidence_insufficient: boolean;
  reason?: string | null;
  finding_id: string;
  overlap_fraction?: number | null;
  used_channels: string[];
  visuals: Record<string, string>;
  review?: DedupeReview | null;
}

export interface DedupeFieldGroup {
  id: string;
  name: string;
  folder: string;
  file_ids: string[];
  file_channels?: Record<string, string>;
  channels: string[];
  primary_file_id: string;
  size_bytes: number;
  width: number | null;
  height: number | null;
  cropped: boolean;
  created_at: number | null;
  acquired: string | null;
  live_file_ids?: string[];
  exists?: boolean;
  current_folder?: string | null;
}

export interface DedupeGroupPreview {
  file_count: number;
  group_count: number;
  multi_file_groups: number;
  groups: {
    id: string;
    name: string;
    folder: string;
    file_count: number;
    channels: string[];
  }[];
}

export interface DedupePair {
  id: string;
  group_a_id?: string;
  group_b_id?: string;
  file_a_id: string;
  file_b_id: string;
  status: "high_confidence" | "needs_review";
  score: number;
  evidence_insufficient: boolean;
  reason?: string | null;
  finding_id: string;
  engine_id: string;
  overlap_fraction?: number | null;
  used_channels: string[];
  visuals: Record<string, string>;
  review?: DedupeReview | null;
  all_engines?: DedupePairEngineEntry[];
}

export interface DedupeCluster {
  id: string;
  group_ids?: string[];
  recommended_keep_group?: string;
  file_ids: string[];
  recommended_keep: string;
  max_status: "high_confidence" | "needs_review";
  max_score: number;
  pair_ids: string[];
}

export interface DedupeSummary {
  total_files: number;
  total_groups?: number;
  duplicate_pairs: number;
  high_confidence_pairs: number;
  needs_review_pairs: number;
  cluster_count: number;
  high_confidence_cluster_count: number;
  redundant_groups?: number;
  redundant_count: number;
  total_redundant_count: number;
}

export interface DedupeHistoryEntry {
  id: string;
  action: "move" | "delete";
  target_folder?: string | null;
  file_ids: string[];
  skipped_file_ids: string[];
  count: number;
  undo?: {
    files: { id: string; folder: string; name: string }[];
    folders_added: string[];
    folders_removed: string[];
  } | null;
  applied_at: number;
}

export interface DedupeJob {
  id: string;
  name: string;
  status: "queued" | "preparing" | "uploading" | "running" | "done" | "error" | "cancelled";
  stage: string;
  progress: number;
  message: string;
  error?: string | null;
  error_code?: string | null;
  file_ids: string[];
  file_count: number;
  group_count?: number;
  auto_group?: boolean;
  field_groups?: Record<string, DedupeFieldGroup>;
  file_snapshots?: Record<string, DedupeFileSnapshot>;
  engine_ids: string[];
  upload_mode: "channels" | "composite";
  remote_analysis_id?: string | null;
  remote_status?: string | null;
  quota_reserved?: number | null;
  tasks_remaining?: number | null;
  warnings: string[];
  pairs?: DedupePair[];
  clusters?: DedupeCluster[];
  summary: DedupeSummary;
  dedupe_history?: DedupeHistoryEntry[];
  created_at: number;
  updated_at: number;
  finished_at?: number | null;
}
