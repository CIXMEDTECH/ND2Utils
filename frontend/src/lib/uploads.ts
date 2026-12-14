import { create } from "zustand";
import { t } from "../i18n";
import { useApp } from "../store";
import { ApiError, organizeByMagnification, uploadFile } from "./api";
import { readPref, writePref } from "./storage";
import { detailMessage, isSupportedName, joinPath } from "./format";

/** A file to upload plus its folder relative to the drop target ("" = directly into the target). */
export interface PendingUpload {
  file: File;
  dir: string;
  companions?: File[];
}

interface UploadState {
  progress: { label: string; ratio: number | null } | null;
  error: string | null;
  clearError: () => void;
  /** Uploads into `target` (a workspace folder). Resolves to the id of the last uploaded file, if any. */
  upload: (items: PendingUpload[], target: string) => Promise<string | null>;
}

/** Match by full relative directory so repeated basenames in different experiments stay separate. */
export function groupUploads(items: PendingUpload[]): PendingUpload[] {
  const companions = new Map<string, File[]>();
  for (const { file, dir } of items) {
    if (!/\.(dat|ini)$/i.test(file.name) || file.name.startsWith(".")) continue;
    const group = companions.get(dir) ?? [];
    group.push(file);
    companions.set(dir, group);
  }
  return items.filter(({ file }) => isSupportedName(file.name)).map((item) => {
    if (!/\.mrxs$/i.test(item.file.name)) return item;
    const path = joinPath(item.dir, item.file.name.slice(0, -5));
    return { ...item, companions: companions.get(path) ?? [] };
  });
}

export function fromFileList(list: FileList | File[]): PendingUpload[] {
  // Folder pickers (webkitdirectory) report "Folder/sub/file.nd2" in webkitRelativePath.
  return [...list].map((file) => {
    const rel = file.webkitRelativePath || "";
    const dir = rel.includes("/") ? rel.slice(0, rel.lastIndexOf("/")) : "";
    return { file, dir };
  });
}

function readEntries(reader: FileSystemDirectoryReader): Promise<FileSystemEntry[]> {
  return new Promise((resolve, reject) => reader.readEntries(resolve, reject));
}

function entryFile(entry: FileSystemFileEntry): Promise<File> {
  return new Promise((resolve, reject) => entry.file(resolve, reject));
}

async function walk(entry: FileSystemEntry, dir: string, out: PendingUpload[]) {
  if (entry.isFile) {
    out.push({ file: await entryFile(entry as FileSystemFileEntry), dir });
    return;
  }
  if (!entry.isDirectory) return;
  const reader = (entry as FileSystemDirectoryEntry).createReader();
  const sub = joinPath(dir, entry.name);
  // readEntries returns results in batches until it returns an empty array.
  for (let batch = await readEntries(reader); batch.length; batch = await readEntries(reader)) {
    for (const child of batch) await walk(child, sub, out);
  }
}

/**
 * Collect dropped files and folders. Must be called synchronously inside the drop handler:
 * the entries are grabbed before the first await, after which the DataTransfer is emptied.
 */
export function fromDataTransfer(dt: DataTransfer): Promise<PendingUpload[]> {
  const entries = [...dt.items]
    .filter((item) => item.kind === "file")
    .map((item) => item.webkitGetAsEntry?.())
    .filter((entry): entry is FileSystemEntry => Boolean(entry));
  const files = [...dt.files];
  return (async () => {
    if (!entries.length) return files.map((file) => ({ file, dir: "" }));
    const out: PendingUpload[] = [];
    for (const entry of entries) await walk(entry, "", out);
    return out;
  })();
}

const SORT_KEY = "nd2utils.sortAfterUpload";

/** "Sort by magnification after import" (remembered per browser). */
export function sortAfterUpload(): boolean {
  return readPref(SORT_KEY) === "1";
}

export function setSortAfterUpload(value: boolean) {
  writePref(SORT_KEY, value ? "1" : "0");
}

export const useUploads = create<UploadState>((set, get) => ({
  progress: null,
  error: null,
  clearError: () => set({ error: null }),
  upload: async (items, target) => {
    if (get().progress) return null;
    const lang = useApp.getState().lang;
    const files = groupUploads(items);
    if (!files.length) {
      set({ error: t(lang, "notNd2") });
      return null;
    }
    set({ error: null });
    const startedAt = Date.now() / 1000 - 2;
    let lastId: string | null = null;
    let firstError: string | null = null;
    let aborted = false;
    const CHUNK_THRESHOLD = 32 * 1024 * 1024;
    const smallItems = files.filter((item) => !item.companions && item.file.size <= CHUNK_THRESHOLD);
    const largeItems = files.filter((item) => item.companions || item.file.size > CHUNK_THRESHOLD);
    const perFileRatio = new Float64Array(files.length);
    let completed = 0;
    let lastReport = 0;
    const reportProgress = (activeName: string, force = false) => {
      const now = performance.now();
      if (!force && now - lastReport < 250) return;
      lastReport = now;
      let sum = 0;
      for (let k = 0; k < perFileRatio.length; k++) sum += perFileRatio[k];
      set({
        progress: {
          label: `${t(lang, "uploading")} ${activeName} (${Math.min(completed + 1, files.length)}/${files.length})`,
          ratio: sum / files.length,
        },
      });
    };

    const runOne = async (item: PendingUpload, idx: number) => {
      if (aborted) return;
      reportProgress(item.file.name, true);
      try {
        if (item.companions && !item.companions.some((file) => /^slidedat\.ini$/i.test(file.name))) {
          throw new ApiError(t(lang, "missingMrxs"), 400, "missing_mrxs");
        }
        const rec = await uploadFile(item.file, joinPath(target, item.dir), (ratio) => {
          perFileRatio[idx] = ratio;
          reportProgress(item.file.name);
        }, item.companions);
        perFileRatio[idx] = 1;
        completed += 1;
        lastId = rec.id;
        reportProgress(item.file.name, true);
      } catch (err) {
        perFileRatio[idx] = 1;
        completed += 1;
        firstError ??= `${item.file.name}: ${detailMessage(err, lang)}`;
        if ((err as { status?: number }).status === 401) aborted = true;
      }
    };

    // Small/medium files upload 3 in parallel; large chunked files run sequentially to keep memory/IO steady.
    if (smallItems.length) {
      let cursor = 0;
      const concurrency = Math.min(3, smallItems.length);
      await Promise.all(
        Array.from({ length: concurrency }, async () => {
          while (!aborted) {
            const pos = cursor++;
            if (pos >= smallItems.length) break;
            await runOne(smallItems[pos], pos);
          }
        }),
      );
    }
    for (let j = 0; j < largeItems.length && !aborted; j += 1) {
      await runOne(largeItems[j], smallItems.length + j);
    }
    try {
      set({ progress: { label: t(lang, "indexing"), ratio: null } });
      const app = useApp.getState();
      if (lastId && sortAfterUpload()) {
        await organizeByMagnification({ folder: target, recursive: true, apply: true, since: startedAt, unknown_label: t(lang, "unknownMag") }).catch(
          () => undefined,
        );
      }
      await app.refreshFiles();
      if (lastId) {
        app.select(lastId);
        app.reveal(useApp.getState().files.find((f) => f.id === lastId)?.folder ?? target);
      }
    } catch (err) {
      firstError ??= detailMessage(err, lang);
    } finally {
      set({ progress: null, error: firstError });
    }
    return lastId;
  },
}));
