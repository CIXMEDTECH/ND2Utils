import { readPref, writePref } from "./storage";

export type ChannelColorRole =
  | "blue"
  | "green"
  | "red"
  | "cyan"
  | "magenta"
  | "yellow"
  | "orange"
  | "gray";

export type DisplayColorPreset = "native" | "screen" | "custom";

export interface DisplayColorSettings {
  preset: DisplayColorPreset;
  overrides: Partial<Record<ChannelColorRole, [number, number, number]>>;
}

export const CHANNEL_COLOR_ROLES: readonly ChannelColorRole[] = [
  "blue",
  "green",
  "red",
  "cyan",
  "magenta",
  "yellow",
  "orange",
  "gray",
] as const;

export const NATIVE_ROLE_COLORS: Record<ChannelColorRole, [number, number, number]> = {
  blue: [0, 0, 255],
  green: [0, 255, 0],
  red: [255, 0, 0],
  cyan: [0, 255, 255],
  magenta: [255, 0, 255],
  yellow: [255, 255, 0],
  orange: [255, 140, 0],
  gray: [255, 255, 255],
};

export const SCREEN_PRESET_OVERRIDES: Partial<Record<ChannelColorRole, [number, number, number]>> = {
  blue: [40, 110, 255],
};

export const DEFAULT_DISPLAY_COLORS: DisplayColorSettings = {
  preset: "native",
  overrides: {},
};

const STORAGE_KEY = "nd2utils.displayColors";

const NAME_HINTS: [string[], ChannelColorRole][] = [
  [["dapi", "hoechst", "bfp", "blue", "405", "hoec"], "blue"],
  [["gfp", "egfp", "fitc", "488", "green", "cy2", "edu"], "green"],
  [["rfp", "mcherry", "tritc", "594", "568", "red", "cy3", "texas", "pi"], "red"],
  [["cy5", "647", "farred", "magenta", "cy7"], "magenta"],
  [["cfp", "cyan", "445"], "cyan"],
  [["yfp", "venus", "yellow"], "yellow"],
  [["orange"], "orange"],
];

export function classifyChannelRole(
  color?: readonly number[] | null,
  name?: string | null,
): ChannelColorRole {
  if (color && color.length >= 3) {
    const r = Number(color[0]) || 0;
    const g = Number(color[1]) || 0;
    const b = Number(color[2]) || 0;
    const mx = Math.max(r, g, b);
    const mn = Math.min(r, g, b);
    if (mx - mn < 30) return "gray";
    if (b >= 150 && b > r * 1.4 && b > g * 1.2 && g < 180) return "blue";
    if (g >= 150 && g > r * 1.4 && g > b * 1.4) return "green";
    if (r >= 180 && g >= 80 && g <= 190 && b < 80) return "orange";
    if (r >= 150 && r > g * 1.4 && r > b * 1.4) return "red";
    if (r >= 150 && g >= 150 && b < 100) return "yellow";
    if (r >= 150 && b >= 150 && g < 100) return "magenta";
    if (g >= 150 && b >= 150 && r < 100) return "cyan";
  }
  const lowered = String(name ?? "").toLowerCase();
  for (const [keys, role] of NAME_HINTS) {
    if (keys.some((k) => lowered.includes(k))) return role;
  }
  return "gray";
}

export function resolveDisplayColor(
  fileColor: readonly number[] | null | undefined,
  name: string | null | undefined,
  settings: DisplayColorSettings,
): [number, number, number] {
  const base: [number, number, number] =
    fileColor && fileColor.length >= 3
      ? [Number(fileColor[0]) & 255, Number(fileColor[1]) & 255, Number(fileColor[2]) & 255]
      : [255, 255, 255];
  if (settings.preset === "native") return base;
  const role = classifyChannelRole(base, name);
  const custom = settings.overrides[role];
  if (custom && custom.length >= 3) {
    return [custom[0] & 255, custom[1] & 255, custom[2] & 255];
  }
  return base;
}

export function rgbToHex(rgb: readonly number[]): string {
  const r = (Number(rgb[0]) || 0) & 255;
  const g = (Number(rgb[1]) || 0) & 255;
  const b = (Number(rgb[2]) || 0) & 255;
  return (
    "#" +
    [r, g, b]
      .map((v) => v.toString(16).padStart(2, "0"))
      .join("")
      .toUpperCase()
  );
}

export function hexToRgb(hex: string): [number, number, number] | null {
  const clean = hex.trim().replace(/^#/, "");
  if (!/^[0-9a-fA-F]{6}$/.test(clean)) return null;
  return [
    parseInt(clean.slice(0, 2), 16),
    parseInt(clean.slice(2, 4), 16),
    parseInt(clean.slice(4, 6), 16),
  ];
}

function sanitizeOverrides(raw: unknown): Partial<Record<ChannelColorRole, [number, number, number]>> {
  const out: Partial<Record<ChannelColorRole, [number, number, number]>> = {};
  if (!raw || typeof raw !== "object") return out;
  for (const role of CHANNEL_COLOR_ROLES) {
    const val = (raw as Record<string, unknown>)[role];
    if (Array.isArray(val) && val.length >= 3 && val.slice(0, 3).every((n) => typeof n === "number" && Number.isFinite(n))) {
      out[role] = [Math.round(val[0]) & 255, Math.round(val[1]) & 255, Math.round(val[2]) & 255];
    }
  }
  return out;
}

export function loadDisplayColors(): DisplayColorSettings {
  try {
    const raw = readPref(STORAGE_KEY);
    if (!raw) return { preset: "native", overrides: {} };
    const parsed = JSON.parse(raw) as Partial<DisplayColorSettings>;
    const preset: DisplayColorPreset =
      parsed.preset === "screen" || parsed.preset === "custom" ? parsed.preset : "native";
    const overrides = sanitizeOverrides(parsed.overrides);
    if (preset === "screen") {
      return { preset: "screen", overrides: { ...SCREEN_PRESET_OVERRIDES } };
    }
    if (preset === "native") {
      return { preset: "native", overrides: {} };
    }
    return { preset: "custom", overrides };
  } catch {
    return { preset: "native", overrides: {} };
  }
}

export function saveDisplayColors(settings: DisplayColorSettings): void {
  writePref(STORAGE_KEY, JSON.stringify(settings));
}
