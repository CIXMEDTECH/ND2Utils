import { create } from "zustand";
import type { AccessUser, FileDetail, FileSummary, JobInfo, Lang, TextSize, Theme } from "./lib/types";
import {
  loadDisplayColors,
  saveDisplayColors,
  SCREEN_PRESET_OVERRIDES,
  type ChannelColorRole,
  type DisplayColorPreset,
  type DisplayColorSettings,
} from "./lib/channelColors";
import { readPref, writePref } from "./lib/storage";
import { clearJobs, deleteJob, listJobs, listWorkspaceIfChanged, logout as apiLogout, me, resetWorkspaceEtag, setUnauthorizedHandler } from "./lib/api";
import { configure as configureCache, signedOut as clearCache } from "./lib/previewCache";

function systemDark(): boolean {
  return window.matchMedia?.("(prefers-color-scheme: dark)").matches ?? false;
}

function applyTextSize(size: TextSize) {
  if (size === "normal") delete document.documentElement.dataset.textSize;
  else document.documentElement.dataset.textSize = size;
}

function applyTheme(theme: Theme) {
  const dark = theme === "dark" || (theme === "system" && systemDark());
  document.documentElement.classList.toggle("dark", dark);
}

export interface LockedChannelsState {
  byIndex: boolean[];
  byName: Record<string, boolean>;
}

export interface AppState {
  lang: Lang;
  theme: Theme;
  /** Interface text size (scales the rem-based type scale). */
  textSize: TextSize;
  /** false until /api/auth/me has answered. */
  authChecked: boolean;
  user: AccessUser | null;
  /** True when the server ended the session (code expired, disabled, …) rather than the user signing out. */
  sessionExpired: boolean;
  files: FileSummary[];
  folders: string[];
  /** Folder that uploads go into and that is highlighted in the tree. */
  currentFolder: string;
  /**
   * Ask the file tree to expand the path to a folder (new folder, upload target …).
   * Only explicit requests open folders, so a folder the user collapsed stays collapsed.
   */
  revealRequest: { path: string; seq: number } | null;
  selectedId: string | null;
  detail: FileDetail | null;
  jobs: JobInfo[];
  checked: Record<string, boolean>;
  /** Folders ticked in the tree / folder view (moved, exported or deleted with the files). */
  checkedFolders: Record<string, boolean>;
  /** The folder shown in the centre as a file-manager view; null while a file is previewed. */
  folderView: string | null;
  /** Items cut with Ctrl/⌘+X, pasted with Ctrl/⌘+V. */
  clipboard: { file_ids: string[]; folders: string[] } | null;
  /** When enabled, channel visibility is preserved when switching between images. */
  channelLocked: boolean;
  lockedChannels: LockedChannelsState;
  displayColors: DisplayColorSettings;
  setDisplayColorPreset: (preset: DisplayColorPreset) => void;
  setDisplayColorOverride: (role: ChannelColorRole, rgb: [number, number, number]) => void;
  clearDisplayColorOverride: (role: ChannelColorRole) => void;
  resetDisplayColors: () => void;
  setLang: (lang: Lang) => void;
  setTheme: (theme: Theme) => void;
  setTextSize: (size: TextSize) => void;
  checkAuth: () => Promise<void>;
  setUser: (user: AccessUser | null) => void;
  signOut: () => Promise<void>;
  refreshFiles: () => Promise<void>;
  refreshJobs: () => Promise<void>;
  /** Drop export records right away (the server call runs in the background). */
  removeJobs: (ids: string[]) => Promise<void>;
  setCurrentFolder: (folder: string) => void;
  reveal: (folder: string) => void;
  select: (id: string | null) => void;
  setDetail: (d: FileDetail | null) => void;
  toggleChecked: (id: string, value?: boolean) => void;
  setChecked: (ids: string[], value: boolean) => void;
  toggleFolderChecked: (path: string, value?: boolean) => void;
  clearSelection: () => void;
  checkAll: (value: boolean) => void;
  openFolderView: (path: string | null) => void;
  setClipboard: (items: { file_ids: string[]; folders: string[] } | null) => void;
  toggleChannelLock: (channels?: { name: string }[], currentVisible?: boolean[]) => void;
  updateLockedChannels: (channels: { name: string }[], visible: boolean[]) => void;
  resolveVisibleChannels: (channels: { name: string }[]) => boolean[];
}

const savedLang = (readPref("nd2utils.lang") as Lang | null) ?? "zh";
const savedTheme = (readPref("nd2utils.theme") as Theme | null) ?? "system";
const savedTextSize: TextSize = (() => {
  const raw = readPref("nd2utils.textSize");
  return raw === "large" || raw === "xlarge" ? raw : "normal";
})();
const savedChannelLocked = readPref("nd2utils.channelLocked") === "1";
const savedDisplayColors = loadDisplayColors();
const savedLockedChannels: LockedChannelsState = (() => {
  try {
    const raw = readPref("nd2utils.lockedChannels");
    if (!raw) return { byIndex: [], byName: {} };
    const parsed = JSON.parse(raw) as Partial<LockedChannelsState>;
    return {
      byIndex: Array.isArray(parsed.byIndex) ? parsed.byIndex.map(Boolean) : [],
      byName: parsed.byName && typeof parsed.byName === "object" ? parsed.byName : {},
    };
  } catch {
    return { byIndex: [], byName: {} };
  }
})();
applyTheme(savedTheme);
applyTextSize(savedTextSize);

const emptyWorkspace = {
  files: [],
  folders: [],
  currentFolder: "",
  revealRequest: null,
  selectedId: null,
  detail: null,
  jobs: [],
  checked: {},
  checkedFolders: {},
  folderView: null,
  clipboard: null,
};

function sameChannels(a: FileSummary["channels"], b: FileSummary["channels"]): boolean {
  if (a === b) return true;
  if (!a || !b || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    const ca = a[i];
    const cb = b[i];
    if (
      ca.index !== cb.index ||
      ca.name !== cb.name ||
      ca.visible !== cb.visible ||
      ca.brightness !== cb.brightness ||
      ca.min_pct !== cb.min_pct ||
      ca.max_pct !== cb.max_pct ||
      ca.lut_gamma !== cb.lut_gamma ||
      ca.lut_min !== cb.lut_min ||
      ca.lut_max !== cb.lut_max ||
      ca.color?.[0] !== cb.color?.[0] ||
      ca.color?.[1] !== cb.color?.[1] ||
      ca.color?.[2] !== cb.color?.[2]
    ) {
      return false;
    }
  }
  return true;
}

function sameFile(a: FileSummary, b: FileSummary): boolean {
  if (a === b) return true;
  return (
    a.id === b.id &&
    a.name === b.name &&
    a.folder === b.folder &&
    a.status === b.status &&
    a.prepare === b.prepare &&
    a.prepared_at === b.prepared_at &&
    a.width === b.width &&
    a.height === b.height &&
    a.size_bytes === b.size_bytes &&
    a.cropped === b.cropped &&
    a.edited === b.edited &&
    a.magnification === b.magnification &&
    a.zoom === b.zoom &&
    a.calibrated === b.calibrated &&
    a.acquired === b.acquired &&
    a.crop?.x === b.crop?.x &&
    a.crop?.y === b.crop?.y &&
    a.crop?.w === b.crop?.w &&
    a.crop?.h === b.crop?.h &&
    sameChannels(a.channels, b.channels)
  );
}

function sameList(a: readonly string[], b: readonly string[]): boolean {
  return a.length === b.length && a.every((v, i) => v === b[i]);
}

/** `next`, reusing the objects of `prev` for files whose content did not change. */
function shareFiles(prev: FileSummary[], next: FileSummary[]): FileSummary[] {
  const byId = new Map(prev.map((f) => [f.id, f]));
  let changed = prev.length !== next.length;
  const out = next.map((file, i) => {
    const old = byId.get(file.id);
    if (old && sameFile(old, file)) {
      if (prev[i] !== old) changed = true;
      return old;
    }
    changed = true;
    return file;
  });
  return changed ? out : prev;
}

export const useApp = create<AppState>((set, get) => ({
  lang: savedLang === "en" ? "en" : "zh",
  theme: savedTheme,
  textSize: savedTextSize,
  authChecked: false,
  user: null,
  sessionExpired: false,
  channelLocked: savedChannelLocked,
  lockedChannels: savedLockedChannels,
  displayColors: savedDisplayColors,
  setDisplayColorPreset: (preset) => {
    const cur = get().displayColors;
    const next: DisplayColorSettings =
      preset === "native"
        ? { preset: "native", overrides: {} }
        : preset === "screen"
          ? { preset: "screen", overrides: { ...SCREEN_PRESET_OVERRIDES } }
          : {
              preset: "custom",
              overrides:
                cur.preset === "screen" && Object.keys(cur.overrides).length === 0
                  ? { ...SCREEN_PRESET_OVERRIDES }
                  : { ...cur.overrides },
            };
    saveDisplayColors(next);
    set({ displayColors: next });
  },
  setDisplayColorOverride: (role, rgb) => {
    const cur = get().displayColors;
    const next: DisplayColorSettings = {
      preset: "custom",
      overrides: {
        ...cur.overrides,
        [role]: [rgb[0] & 255, rgb[1] & 255, rgb[2] & 255],
      },
    };
    saveDisplayColors(next);
    set({ displayColors: next });
  },
  clearDisplayColorOverride: (role) => {
    const cur = get().displayColors;
    const nextOverrides = { ...cur.overrides };
    delete nextOverrides[role];
    const next: DisplayColorSettings =
      Object.keys(nextOverrides).length === 0
        ? { preset: "native", overrides: {} }
        : { preset: "custom", overrides: nextOverrides };
    saveDisplayColors(next);
    set({ displayColors: next });
  },
  resetDisplayColors: () => {
    const next: DisplayColorSettings = { preset: "native", overrides: {} };
    saveDisplayColors(next);
    set({ displayColors: next });
  },
  ...emptyWorkspace,
  setLang: (lang) => {
    writePref("nd2utils.lang", lang);
    document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
    set({ lang });
  },
  setTheme: (theme) => {
    writePref("nd2utils.theme", theme);
    applyTheme(theme);
    set({ theme });
  },
  setTextSize: (textSize) => {
    writePref("nd2utils.textSize", textSize);
    applyTextSize(textSize);
    set({ textSize });
  },
  checkAuth: async () => {
    try {
      const res = await me();
      get().setUser(res.user);
    } finally {
      set({ authChecked: true });
    }
  },
  setUser: (user) => {
    // A different code means a different workspace: never show the previous one's data.
    if (user?.id !== get().user?.id) {
      resetWorkspaceEtag();
      set({ ...emptyWorkspace });
      void configureCache(user?.id ?? null, true);
    }
    set({ user, authChecked: true, sessionExpired: false });
  },
  signOut: async () => {
    try {
      await apiLogout();
    } finally {
      resetWorkspaceEtag();
      get().setUser(null);
      // Shared lab computers: no previews of this workspace stay behind.
      await clearCache();
    }
  },
  refreshFiles: async () => {
    const fresh = await listWorkspaceIfChanged();
    if (!fresh) return;
    const prev = get();
    // Keep the objects of unchanged files (and the arrays when nothing changed at all), so a
    // poll during an import re-renders only what actually changed.
    const files = shareFiles(prev.files, fresh.files);
    const folders = sameList(prev.folders, fresh.folders) ? prev.folders : fresh.folders;
    const { selectedId, checked: currentChecked, currentFolder } = prev;
    const still = files.some((f) => f.id === selectedId);
    const checkedIds = files.filter((f) => currentChecked[f.id]).map((f) => f.id);
    const checkedSame = checkedIds.length === Object.values(currentChecked).filter(Boolean).length;
    const nextFolder = currentFolder && !folders.includes(currentFolder) ? "" : currentFolder;
    const folderSet = new Set(folders);
    const staleFolders = Object.keys(prev.checkedFolders).filter((f) => !folderSet.has(f));
    if (staleFolders.length) {
      set({ checkedFolders: Object.fromEntries(Object.keys(prev.checkedFolders).filter((f) => folderSet.has(f)).map((f) => [f, true])) });
    }
    if (prev.folderView && !folderSet.has(prev.folderView) && prev.folderView !== "") set({ folderView: null });
    const nextSelected = still ? selectedId : files[0]?.id ?? null;
    if (files === prev.files && folders === prev.folders && checkedSame && nextFolder === currentFolder && nextSelected === selectedId) {
      return;
    }
    set({
      files,
      folders,
      currentFolder: nextFolder,
      selectedId: nextSelected,
      checked: checkedSame ? currentChecked : Object.fromEntries(checkedIds.map((id) => [id, true])),
    });
  },
  refreshJobs: async () => {
    set({ jobs: await listJobs() });
  },
  removeJobs: async (ids) => {
    if (!ids.length) return;
    const gone = new Set(ids);
    set({ jobs: get().jobs.filter((job) => !gone.has(job.id)) });
    try {
      if (ids.length === 1) await deleteJob(ids[0]);
      else await clearJobs({ scope: "all", job_ids: ids });
    } finally {
      // Re-sync: a failed delete brings the record back.
      await get().refreshJobs().catch(() => undefined);
    }
  },
  setCurrentFolder: (folder) => set({ currentFolder: folder }),
  reveal: (folder) => set({ revealRequest: { path: folder, seq: (get().revealRequest?.seq ?? 0) + 1 } }),
  select: (id) => set({ selectedId: id, detail: id === get().selectedId ? get().detail : null, folderView: null }),
  setDetail: (d) => set({ detail: d }),
  toggleChecked: (id, value) => {
    const cur = get().checked;
    const next = { ...cur, [id]: value ?? !cur[id] };
    set({ checked: next });
  },
  setChecked: (ids, value) => {
    const next = { ...get().checked };
    for (const id of ids) {
      if (value) next[id] = true;
      else delete next[id];
    }
    set({ checked: next });
  },
  toggleFolderChecked: (path, value) => {
    const cur = get().checkedFolders;
    const on = value ?? !cur[path];
    const next = { ...cur };
    if (on) next[path] = true;
    else delete next[path];
    set({ checkedFolders: next });
  },
  clearSelection: () => set({ checked: {}, checkedFolders: {} }),
  checkAll: (value) => {
    const checked: Record<string, boolean> = {};
    for (const f of get().files) checked[f.id] = value;
    set({ checked, checkedFolders: value ? get().checkedFolders : {} });
  },
  openFolderView: (path) => set(path === null ? { folderView: null } : { folderView: path, currentFolder: path }),
  setClipboard: (clipboard) => set({ clipboard }),
  toggleChannelLock: (channels, currentVisible) => {
    const nextLocked = !get().channelLocked;
    writePref("nd2utils.channelLocked", nextLocked ? "1" : "0");
    if (nextLocked && channels && currentVisible) {
      const byIndex = channels.map((_, i) => currentVisible[i] ?? true);
      const byName: Record<string, boolean> = { ...get().lockedChannels.byName };
      channels.forEach((ch, i) => {
        if (ch.name) byName[ch.name] = currentVisible[i] ?? true;
      });
      const lockedChannels = { byIndex, byName };
      writePref("nd2utils.lockedChannels", JSON.stringify(lockedChannels));
      set({ channelLocked: true, lockedChannels });
    } else {
      set({ channelLocked: nextLocked });
    }
  },
  updateLockedChannels: (channels, visible) => {
    const byIndex = channels.map((_, i) => visible[i] ?? true);
    const byName: Record<string, boolean> = { ...get().lockedChannels.byName };
    channels.forEach((ch, i) => {
      if (ch.name) byName[ch.name] = visible[i] ?? true;
    });
    const lockedChannels = { byIndex, byName };
    writePref("nd2utils.lockedChannels", JSON.stringify(lockedChannels));
    set({ lockedChannels });
  },
  resolveVisibleChannels: (channels) => {
    if (!get().channelLocked) {
      return channels.map(() => true);
    }
    const { byIndex, byName } = get().lockedChannels;
    if (byIndex.length === 0 && Object.keys(byName).length === 0) {
      return channels.map(() => true);
    }
    return channels.map((ch, i) => {
      if (i < byIndex.length) return byIndex[i];
      if (ch.name && ch.name in byName) return byName[ch.name];
      return true;
    });
  },
}));

setUnauthorizedHandler(() => {
  if (!useApp.getState().user) return;
  useApp.getState().setUser(null);
  useApp.setState({ sessionExpired: true });
});

window.matchMedia?.("(prefers-color-scheme: dark)").addEventListener("change", () => {
  if (useApp.getState().theme === "system") applyTheme("system");
});
