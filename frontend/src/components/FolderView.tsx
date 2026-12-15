import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CaretRight,
  Folder,
  HardDrives,
  ImageSquare,
  ListBullets,
  SpinnerGap,
  SquaresFour,
  WarningCircle,
} from "@phosphor-icons/react";
import { t } from "../i18n";
import { thumbUrl } from "../lib/api";
import { formatBytes, rgbCss } from "../lib/format";
import { canDropInto, endDrag, isInternalDrag, performMove, readDrop, selectionFor, startDrag } from "../lib/moves";
import { readPref, writePref } from "../lib/storage";
import { buildTree, type FolderNode } from "../lib/tree";
import type { FileSummary, Lang } from "../lib/types";
import { fromDataTransfer, useUploads } from "../lib/uploads";
import { useApp } from "../store";
import type { TreeTarget } from "./FileTree";

type Mode = "list" | "grid";
type SortKey = "name" | "acquired" | "size";
const MODE_KEY = "nd2utils.folderViewMode";
const LIST_ROW_H = 41;
const LIST_OVERSCAN = 12;
const GRID_OVERSCAN_ROWS = 2;

function findNode(root: FolderNode, path: string): FolderNode | null {
  if (!path) return root;
  let node: FolderNode | undefined = root;
  for (const part of path.split("/")) {
    node = node?.folders.find((f) => f.name === part);
    if (!node) return null;
  }
  return node ?? null;
}

function optics(file: FileSummary): string {
  const mag = file.magnification ? `${Number(file.magnification.toPrecision(3))}x` : "";
  const zoom = file.zoom && Math.abs(file.zoom - 1) > 0.05 ? ` · zoom ${Number(file.zoom.toFixed(2))}` : "";
  return mag ? mag + zoom : "–";
}

const Thumb = memo(function Thumb({ file }: { file: FileSummary }) {
  const [failed, setFailed] = useState(false);
  if (file.prepare === "pending") {
    return (
      <span className="flex h-full w-full items-center justify-center text-white/50">
        <SpinnerGap size={20} className="animate-spin" />
      </span>
    );
  }
  if (failed || file.prepare === "error") {
    return (
      <span className="flex h-full w-full items-center justify-center text-white/40">
        <ImageSquare size={26} weight="duotone" />
      </span>
    );
  }
  return <img src={thumbUrl(file)} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} className="h-full w-full object-contain" />;
});

const FolderListRow = memo(function FolderListRow({
  folder,
  checked,
  dropActive,
  lang,
  dragHandlers,
  onClick,
  onOpen,
  onMenu,
}: {
  folder: FolderNode;
  checked: boolean;
  dropActive: boolean;
  lang: Lang;
  dragHandlers: {
    onDragOver: (event: React.DragEvent) => void;
    onDragLeave: (event: React.DragEvent) => void;
    onDrop: (event: React.DragEvent) => void;
  };
  onClick: (folder: string, event: React.MouseEvent) => void;
  onOpen: (folder: string) => void;
  onMenu: (event: React.MouseEvent, target: TreeTarget) => void;
}) {
  return (
    <tr
      draggable
      onDragStart={(event) => startDrag(event, selectionFor({ folder: folder.path }), folder.name)}
      onDragEnd={endDrag}
      {...dragHandlers}
      onClick={(event) => onClick(folder.path, event)}
      onDoubleClick={() => onOpen(folder.path)}
      onContextMenu={(event) => onMenu(event, { type: "folder", path: folder.path })}
      className={`h-[41px] cursor-default border-b border-[var(--line)]/60 ${dropActive ? "bg-[var(--accent-soft)]" : checked ? "bg-[color-mix(in_srgb,var(--accent-soft)_60%,transparent)]" : "hover:bg-[var(--bg-elev)]"}`}
    >
      <td className="px-3 py-2" onClick={(event) => event.stopPropagation()}>
        <input
          type="checkbox"
          checked={checked}
          onChange={(event) => useApp.getState().toggleFolderChecked(folder.path, event.target.checked)}
          aria-label={`${t(lang, "selectFolder")} ${folder.name}`}
        />
      </td>
      <td className="px-3 py-2" colSpan={4}>
        <span className="flex items-center gap-2 font-medium">
          <Folder size={18} weight="duotone" className="shrink-0 text-[var(--accent)]" />
          <span className="truncate">{folder.name}</span>
          <span className="font-mono text-2xs text-[var(--text-dim)]">{folder.total}</span>
        </span>
      </td>
    </tr>
  );
});

const FileListRow = memo(function FileListRow({
  file,
  checked,
  lang,
  onClick,
  onOpen,
  onMenu,
}: {
  file: FileSummary;
  checked: boolean;
  lang: Lang;
  onClick: (file: FileSummary, event: React.MouseEvent) => void;
  onOpen: (id: string) => void;
  onMenu: (event: React.MouseEvent, target: TreeTarget) => void;
}) {
  return (
    <tr
      draggable
      onDragStart={(event) => startDrag(event, selectionFor({ file: file.id }), file.name)}
      onDragEnd={endDrag}
      onClick={(event) => onClick(file, event)}
      onDoubleClick={() => onOpen(file.id)}
      onContextMenu={(event) => onMenu(event, { type: "file", file })}
      className={`h-[41px] cursor-default border-b border-[var(--line)]/60 ${checked ? "bg-[color-mix(in_srgb,var(--accent-soft)_60%,transparent)]" : "hover:bg-[var(--bg-elev)]"}`}
    >
      <td className="px-3 py-2" onClick={(event) => event.stopPropagation()}>
        <input
          type="checkbox"
          checked={checked}
          onChange={(event) => useApp.getState().toggleChecked(file.id, event.target.checked)}
          aria-label={`${t(lang, "selectFile")} ${file.name}`}
        />
      </td>
      <td className="px-3 py-2">
        <span className="flex min-w-0 items-center gap-2">
          <span className="flex shrink-0 gap-0.5" aria-hidden>
            {!file.is_rgb && file.channels?.map((channel) => (
              <span key={channel.index} className="h-2 w-2 rounded-full" style={{ background: rgbCss(channel.color) }} />
            ))}
          </span>
          <span className="truncate">{file.name}</span>
          {file.prepare === "pending" && <SpinnerGap size={13} className="shrink-0 animate-spin text-[var(--text-dim)]" />}
          {file.prepare === "error" && <WarningCircle size={13} className="shrink-0 text-[var(--danger)]" />}
        </span>
      </td>
      <td className="hidden truncate whitespace-nowrap px-3 py-2 font-mono text-xs md:table-cell">{optics(file)}</td>
      <td className="hidden truncate whitespace-nowrap px-3 py-2 font-mono text-xs text-[var(--text-dim)] lg:table-cell">
        {file.width ?? "–"}×{file.height ?? "–"} · {formatBytes(file.size_bytes, lang)}
      </td>
      <td className="hidden truncate whitespace-nowrap px-3 py-2 font-mono text-xs text-[var(--text-dim)] xl:table-cell">{file.acquired ?? "–"}</td>
    </tr>
  );
});

const FolderGridCard = memo(function FolderGridCard({
  folder,
  checked,
  dropActive,
  dragHandlers,
  onClick,
  onOpen,
  onMenu,
}: {
  folder: FolderNode;
  checked: boolean;
  dropActive: boolean;
  dragHandlers: {
    onDragOver: (event: React.DragEvent) => void;
    onDragLeave: (event: React.DragEvent) => void;
    onDrop: (event: React.DragEvent) => void;
  };
  onClick: (folder: string, event: React.MouseEvent) => void;
  onOpen: (folder: string) => void;
  onMenu: (event: React.MouseEvent, target: TreeTarget) => void;
}) {
  return (
    <button
      type="button"
      draggable
      onDragStart={(event) => startDrag(event, selectionFor({ folder: folder.path }), folder.name)}
      onDragEnd={endDrag}
      {...dragHandlers}
      onClick={(event) => onClick(folder.path, event)}
      onDoubleClick={() => onOpen(folder.path)}
      onContextMenu={(event) => onMenu(event, { type: "folder", path: folder.path })}
      className={`flex flex-col items-center justify-center gap-2 rounded-xl border p-3 text-sm ${dropActive ? "border-[var(--accent)] bg-[var(--accent-soft)]" : checked ? "border-[var(--accent)]" : "border-[var(--line)] hover:border-[var(--line-strong)]"}`}
    >
      <Folder size={56} weight="duotone" className="text-[var(--accent)]" />
      <span className="w-full truncate text-center font-medium">{folder.name}</span>
      <span className="font-mono text-2xs text-[var(--text-dim)]">{folder.total}</span>
    </button>
  );
});

const FileGridCard = memo(function FileGridCard({
  file,
  checked,
  onClick,
  onOpen,
  onMenu,
}: {
  file: FileSummary;
  checked: boolean;
  onClick: (file: FileSummary, event: React.MouseEvent) => void;
  onOpen: (id: string) => void;
  onMenu: (event: React.MouseEvent, target: TreeTarget) => void;
}) {
  return (
    <button
      type="button"
      draggable
      onDragStart={(event) => startDrag(event, selectionFor({ file: file.id }), file.name)}
      onDragEnd={endDrag}
      onClick={(event) => onClick(file, event)}
      onDoubleClick={() => onOpen(file.id)}
      onContextMenu={(event) => onMenu(event, { type: "file", file })}
      className={`flex flex-col gap-1.5 rounded-xl border p-1.5 text-left text-sm ${checked ? "border-[var(--accent)] bg-[var(--accent-soft)]" : "border-[var(--line)] hover:border-[var(--line-strong)]"}`}
    >
      <span className="aspect-square w-full overflow-hidden rounded-lg bg-[var(--well)]">
        <Thumb file={file} />
      </span>
      <span className="truncate px-1">{file.name}</span>
      <span className="truncate px-1 font-mono text-2xs text-[var(--text-dim)]">{optics(file)}</span>
    </button>
  );
});

/** File-manager view of one workspace folder (centre pane when a folder is opened). */
export function FolderView({ path, onMenu }: { path: string; onMenu: (target: TreeTarget, x: number, y: number) => void }) {
  const lang = useApp((s) => s.lang);
  const files = useApp((s) => s.files);
  const folders = useApp((s) => s.folders);
  const checked = useApp((s) => s.checked);
  const checkedFolders = useApp((s) => s.checkedFolders);
  const [mode, setMode] = useState<Mode>(() => (readPref(MODE_KEY) === "grid" ? "grid" : "list"));
  const [sort, setSort] = useState<SortKey>("name");
  const [dropTarget, setDropTarget] = useState<string | null>(null);
  const anchor = useRef<string | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const [scrollBox, setScrollBox] = useState({ top: 0, width: 800, height: 600 });

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    let raf = 0;
    const sync = () => {
      raf = 0;
      const top = el.scrollTop;
      const width = el.clientWidth || 800;
      const height = el.clientHeight || 600;
      setScrollBox((prev) => (prev.top === top && prev.width === width && prev.height === height ? prev : { top, width, height }));
    };
    const onScroll = () => {
      if (!raf) raf = window.requestAnimationFrame(sync);
    };
    sync();
    el.addEventListener("scroll", onScroll, { passive: true });
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(onScroll) : null;
    ro?.observe(el);
    return () => {
      el.removeEventListener("scroll", onScroll);
      ro?.disconnect();
      if (raf) window.cancelAnimationFrame(raf);
    };
  }, [mode, path]);

  const node = useMemo(() => findNode(buildTree(folders, files), path), [files, folders, path]);
  const subfolders = node?.folders ?? [];
  const items = useMemo(() => {
    const list = [...(node?.files ?? [])];
    if (sort === "acquired") list.sort((a, b) => (b.acquired ?? "").localeCompare(a.acquired ?? ""));
    if (sort === "size") list.sort((a, b) => (b.width ?? 0) * (b.height ?? 0) - (a.width ?? 0) * (a.height ?? 0));
    return list;
  }, [node, sort]);

  const app = () => useApp.getState();
  const crumbs = path ? path.split("/") : [];

  function setMode2(next: Mode) {
    setMode(next);
    writePref(MODE_KEY, next);
  }

  const itemsRef = useRef(items);
  itemsRef.current = items;
  const onMenuRef = useRef(onMenu);
  onMenuRef.current = onMenu;

  const clickFile = useCallback((file: FileSummary, event: React.MouseEvent) => {
    const curItems = itemsRef.current;
    if (event.shiftKey && anchor.current) {
      const from = curItems.findIndex((f) => f.id === anchor.current);
      const to = curItems.findIndex((f) => f.id === file.id);
      if (from >= 0 && to >= 0) {
        const [a, b] = from < to ? [from, to] : [to, from];
        app().setChecked(curItems.slice(a, b + 1).map((f) => f.id), true);
        return;
      }
    }
    anchor.current = file.id;
    if (event.metaKey || event.ctrlKey) {
      app().toggleChecked(file.id);
      return;
    }
    app().clearSelection();
    app().setChecked([file.id], true);
  }, []);

  const clickFolder = useCallback((folder: string, event: React.MouseEvent) => {
    if (event.metaKey || event.ctrlKey) {
      app().toggleFolderChecked(folder);
      return;
    }
    app().clearSelection();
    app().toggleFolderChecked(folder, true);
  }, []);

  const openFile = useCallback((id: string) => app().select(id), []);
  const openFolder = useCallback((folder: string) => app().openFolderView(folder), []);
  const menu = useCallback((event: React.MouseEvent, target: TreeTarget) => {
    event.preventDefault();
    event.stopPropagation();
    onMenuRef.current(target, event.clientX, event.clientY);
  }, []);

  function dragProps(target: string) {
    return {
      onDragOver: (event: React.DragEvent) => {
        const internal = isInternalDrag(event);
        if (!internal && !event.dataTransfer.types.includes("Files")) return;
        if (internal && !canDropInto(target)) return;
        event.preventDefault();
        event.stopPropagation();
        event.dataTransfer.dropEffect = internal ? "move" : "copy";
        setDropTarget((prev) => (prev === target ? prev : target));
      },
      onDragLeave: (event: React.DragEvent) => {
        if (!(event.currentTarget as HTMLElement).contains(event.relatedTarget as Node)) setDropTarget(null);
      },
      onDrop: (event: React.DragEvent) => {
        event.preventDefault();
        event.stopPropagation();
        setDropTarget(null);
        if (isInternalDrag(event)) {
          const moving = readDrop(event);
          endDrag();
          if (moving) void performMove(moving, target);
          return;
        }
        if (useUploads.getState().progress) return;
        const list = fromDataTransfer(event.dataTransfer);
        void list.then((pending) => useUploads.getState().upload(pending, target));
      },
    };
  }

  type ViewEntry = { kind: "folder"; folder: FolderNode } | { kind: "file"; file: FileSummary };
  const combinedRows = useMemo<ViewEntry[]>(
    () => [
      ...subfolders.map((folder) => ({ kind: "folder" as const, folder })),
      ...items.map((file) => ({ kind: "file" as const, file })),
    ],
    [subfolders, items],
  );

  // List virtualization
  const listStart = Math.max(0, Math.floor(Math.max(0, scrollBox.top - 36) / LIST_ROW_H) - LIST_OVERSCAN);
  const listEnd = Math.min(combinedRows.length, Math.ceil((scrollBox.top + scrollBox.height) / LIST_ROW_H) + LIST_OVERSCAN);
  const listTopPad = listStart * LIST_ROW_H;
  const listBottomPad = Math.max(0, (combinedRows.length - listEnd) * LIST_ROW_H);

  // Grid virtualization
  const gridCols = Math.max(1, Math.floor((scrollBox.width - 32 + 12) / (168 + 12)));
  const cardWidth = Math.max(120, (scrollBox.width - 32 - (gridCols - 1) * 12) / gridCols);
  const gridRowHeight = Math.round(cardWidth + 56 + 12);
  const totalGridRows = Math.ceil(combinedRows.length / gridCols);
  const gridStartRow = Math.max(0, Math.floor(Math.max(0, scrollBox.top - 16) / gridRowHeight) - GRID_OVERSCAN_ROWS);
  const gridEndRow = Math.min(totalGridRows, Math.ceil((scrollBox.top + scrollBox.height) / gridRowHeight) + GRID_OVERSCAN_ROWS);
  const gridTopPad = gridStartRow * gridRowHeight;
  const gridBottomPad = Math.max(0, (totalGridRows - gridEndRow) * gridRowHeight);

  const head = "px-3 py-2 text-left text-xs font-medium text-[var(--text-dim)]";
  const empty = !subfolders.length && !items.length;

  return (
    <div className="flex h-full min-h-[450px] flex-col bg-[var(--bg)]" {...dragProps(path)}>
      <div className="flex min-h-12 flex-wrap items-center gap-2 border-b border-[var(--line)] bg-[var(--bg-elev)] px-4 py-2">
        <nav className="flex min-w-0 flex-1 flex-wrap items-center gap-1 text-sm" aria-label="breadcrumb">
          <button type="button" onClick={() => app().openFolderView("")} className="inline-flex items-center gap-1.5 rounded-md px-1.5 py-1 hover:bg-[var(--bg)]">
            <HardDrives size={16} weight="duotone" className="text-[var(--accent)]" />
            {t(lang, "workspaceRoot")}
          </button>
          {crumbs.map((part, i) => {
            const target = crumbs.slice(0, i + 1).join("/");
            return (
              <span key={target} className="inline-flex min-w-0 items-center gap-1">
                <CaretRight size={11} className="shrink-0 text-[var(--text-dim)]" />
                <button
                  type="button"
                  onClick={() => app().openFolderView(target)}
                  {...dragProps(target)}
                  className={`truncate rounded-md px-1.5 py-1 hover:bg-[var(--bg)] ${i === crumbs.length - 1 ? "font-semibold" : ""} ${dropTarget === target ? "bg-[var(--accent-soft)]" : ""}`}
                >
                  {part}
                </button>
              </span>
            );
          })}
        </nav>
        <span className="font-mono text-xs text-[var(--text-dim)]">
          {items.length} {t(lang, "nFiles")}
          {subfolders.length ? ` · ${subfolders.length} ${t(lang, "subfolders")}` : ""}
        </span>
        <div className="flex gap-0.5 rounded-lg bg-[var(--bg)] p-0.5">
          {(["list", "grid"] as const).map((key) => (
            <button
              key={key}
              type="button"
              onClick={() => setMode2(key)}
              aria-pressed={mode === key}
              title={t(lang, key === "list" ? "viewList" : "viewGrid")}
              className={`flex h-7 w-8 items-center justify-center rounded-md ${mode === key ? "bg-[var(--bg-elev)] text-[var(--accent)] shadow-sm" : "text-[var(--text-dim)] hover:text-[var(--text)]"}`}
            >
              {key === "list" ? <ListBullets size={16} /> : <SquaresFour size={16} />}
            </button>
          ))}
        </div>
      </div>

      <div ref={scrollRef} className={`min-h-0 flex-1 overflow-auto ${dropTarget === path ? "ring-2 ring-inset ring-[var(--accent)]" : ""}`}>
        {empty ? (
          <p className="mx-auto mt-16 max-w-sm px-6 text-center text-sm leading-6 text-[var(--text-dim)]">{t(lang, "folderEmpty")}</p>
        ) : mode === "list" ? (
          <table className="w-full table-fixed border-collapse text-sm">
            <thead className="sticky top-0 z-[1] bg-[var(--bg)]">
              <tr className="border-b border-[var(--line)]">
                <th className={`${head} w-10`} />
                <th className={head}>
                  <button type="button" onClick={() => setSort("name")} className={sort === "name" ? "text-[var(--text)]" : ""}>
                    {t(lang, "colName")}
                  </button>
                </th>
                <th className={`${head} hidden w-36 md:table-cell`}>{t(lang, "colOptics")}</th>
                <th className={`${head} hidden w-48 lg:table-cell`}>
                  <button type="button" onClick={() => setSort("size")} className={sort === "size" ? "text-[var(--text)]" : ""}>
                    {t(lang, "colSize")}
                  </button>
                </th>
                <th className={`${head} hidden w-56 xl:table-cell`}>
                  <button type="button" onClick={() => setSort("acquired")} className={sort === "acquired" ? "text-[var(--text)]" : ""}>
                    {t(lang, "colAcquired")}
                  </button>
                </th>
              </tr>
            </thead>
            <tbody>
              {listTopPad > 0 && (
                <tr aria-hidden>
                  <td colSpan={5} style={{ height: listTopPad, padding: 0, border: 0 }} />
                </tr>
              )}
              {combinedRows.slice(listStart, listEnd).map((entry) =>
                entry.kind === "folder" ? (
                  <FolderListRow
                    key={`d:${entry.folder.path}`}
                    folder={entry.folder}
                    checked={Boolean(checkedFolders[entry.folder.path])}
                    dropActive={dropTarget === entry.folder.path}
                    lang={lang}
                    dragHandlers={dragProps(entry.folder.path)}
                    onClick={clickFolder}
                    onOpen={openFolder}
                    onMenu={menu}
                  />
                ) : (
                  <FileListRow
                    key={entry.file.id}
                    file={entry.file}
                    checked={Boolean(checked[entry.file.id])}
                    lang={lang}
                    onClick={clickFile}
                    onOpen={openFile}
                    onMenu={menu}
                  />
                ),
              )}
              {listBottomPad > 0 && (
                <tr aria-hidden>
                  <td colSpan={5} style={{ height: listBottomPad, padding: 0, border: 0 }} />
                </tr>
              )}
            </tbody>
          </table>
        ) : (
          <div className="p-4">
            {gridTopPad > 0 && <div aria-hidden style={{ height: gridTopPad }} />}
            <div className="grid gap-3" style={{ gridTemplateColumns: `repeat(${gridCols}, minmax(0, 1fr))` }}>
              {combinedRows.slice(gridStartRow * gridCols, gridEndRow * gridCols).map((entry) =>
                entry.kind === "folder" ? (
                  <FolderGridCard
                    key={`d:${entry.folder.path}`}
                    folder={entry.folder}
                    checked={Boolean(checkedFolders[entry.folder.path])}
                    dropActive={dropTarget === entry.folder.path}
                    dragHandlers={dragProps(entry.folder.path)}
                    onClick={clickFolder}
                    onOpen={openFolder}
                    onMenu={menu}
                  />
                ) : (
                  <FileGridCard
                    key={entry.file.id}
                    file={entry.file}
                    checked={Boolean(checked[entry.file.id])}
                    onClick={clickFile}
                    onOpen={openFile}
                    onMenu={menu}
                  />
                ),
              )}
            </div>
            {gridBottomPad > 0 && <div aria-hidden style={{ height: gridBottomPad }} />}
          </div>
        )}
      </div>
    </div>
  );
}
