import { useEffect, useState, type ReactNode } from "react";
import { Navigate, NavLink, useParams } from "react-router-dom";
import { Check, CheckCircle, CopySimple, Database, Gauge, IdentificationCard, Key, Palette, PlugsConnected, SlidersHorizontal, SpinnerGap, WarningCircle } from "@phosphor-icons/react";
import { AdminCodes } from "../components/AdminCodes";
import { AdminPerformance } from "../components/AdminPerformance";
import { Glass } from "../components/Glass";
import { Shell } from "../components/Shell";
import { t, type MsgKey } from "../i18n";
import { clientSettings, getDupeLensConfig, testDupeLens, type ServerSettings } from "../lib/api";
import {
  CHANNEL_COLOR_ROLES,
  NATIVE_ROLE_COLORS,
  hexToRgb,
  rgbToHex,
  type ChannelColorRole,
  type DisplayColorPreset,
} from "../lib/channelColors";
import { detailMessage, formatBytes, formatDateTime } from "../lib/format";
import { clearLocal, subscribe, usage } from "../lib/previewCache";
import type { DupeLensConfig, DupeLensTestResult, Lang } from "../lib/types";
import { useApp } from "../store";

type Section = "general" | "codes" | "performance";

const SECTIONS: { key: Section; path: string; label: MsgKey; Icon: typeof Gauge; admin?: boolean }[] = [
  { key: "general", path: "/settings", label: "settingsGeneral", Icon: SlidersHorizontal },
  { key: "codes", path: "/settings/codes", label: "adminTitle", Icon: Key, admin: true },
  { key: "performance", path: "/settings/performance", label: "perfTitle", Icon: Gauge, admin: true },
];

const segmented = (active: boolean) =>
  `h-8 rounded-lg text-sm transition-colors ${active ? "bg-[var(--text)] text-[var(--bg)]" : "text-[var(--text-dim)] hover:text-[var(--text)]"}`;

function Card({ icon, title, children }: { icon: ReactNode; title: string; children: ReactNode }) {
  return (
    <Glass as="section" shape="card" className="p-5 sm:p-6">
      <div className="flex items-start gap-3">
        <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]">{icon}</span>
        <div className="min-w-0 flex-1">
          <h2 className="text-md font-semibold">{title}</h2>
          {children}
        </div>
      </div>
    </Glass>
  );
}

function Rows({ rows, mono = false }: { rows: [string, string][]; mono?: boolean }) {
  return (
    <dl className={`mt-3 grid gap-2 rounded-xl bg-[var(--bg)]/50 p-3 text-sm ${mono ? "font-mono text-xs tabular-nums" : ""}`}>
      {rows.map(([k, v]) => (
        <div key={k} className="flex items-center justify-between gap-4">
          <dt className="text-[var(--text-dim)]">{k}</dt>
          <dd className="truncate text-right font-mono text-xs tabular-nums">{v}</dd>
        </div>
      ))}
    </dl>
  );
}

/** What this browser keeps of the workspace previews (see lib/previewCache). */
function LocalCache({ lang, info }: { lang: Lang; info: ServerSettings }) {
  const [stored, setStored] = useState<{ count: number; bytes: number } | null>(null);
  const [cleared, setCleared] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const update = () =>
      void usage().then((next) => {
        if (!cancelled) setStored(next);
      });
    update();
    const unsubscribe = subscribe(update);
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, []);

  return (
    <div className="mt-5 border-t border-[var(--line)] pt-4">
      <h3 className="text-sm font-medium">{t(lang, "localCacheTitle")}</h3>
      <p className="mt-1 text-sm leading-5 text-[var(--text-dim)]">
        {info.local_cache
          ? `${t(lang, "localCacheOn")}${info.local_cache_auto ? ` ${t(lang, "localCacheAutoOn")}` : ""}`
          : t(lang, "localCacheOff")}
      </p>
      {info.local_cache && (
        <>
          <Rows
            mono
            rows={[
              [t(lang, "localCacheStored"), stored ? `${stored.count} ${t(lang, "nFiles")} · ${formatBytes(stored.bytes, lang)}` : "…"],
              [t(lang, "localCacheLimit"), formatBytes(info.local_cache_bytes, lang)],
            ]}
          />
          <div className="mt-3 flex items-center gap-3">
            <button
              type="button"
              disabled={!stored?.count}
              onClick={() =>
                void clearLocal().then(() => {
                  setCleared(true);
                  window.setTimeout(() => setCleared(false), 2000);
                })
              }
              className="inline-flex h-8 items-center rounded-lg border border-[var(--line)] px-3 text-sm transition-colors hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-40"
            >
              {t(lang, "localCacheClear")}
            </button>
            {cleared && (
              <span className="inline-flex items-center gap-1 text-xs text-[var(--accent)]" aria-live="polite">
                <Check size={13} weight="bold" /> {t(lang, "localCacheCleared")}
              </span>
            )}
          </div>
        </>
      )}
    </div>
  );
}

function DupeLensCard({ lang, isAdmin }: { lang: Lang; isAdmin: boolean }) {
  const [cfg, setCfg] = useState<DupeLensConfig | null>(null);
  const [cfgError, setCfgError] = useState<string | null>(null);
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState<DupeLensTestResult | null>(null);

  useEffect(() => {
    let cancelled = false;
    void getDupeLensConfig()
      .then((next) => {
        if (!cancelled) setCfg(next);
      })
      .catch((err) => {
        if (!cancelled) setCfgError(detailMessage(err, lang));
      });
    return () => {
      cancelled = true;
    };
  }, [lang]);

  async function runTest() {
    setTesting(true);
    setResult(null);
    try {
      const next = await testDupeLens();
      setResult(next);
    } catch (err) {
      setResult({ ok: false, configured: Boolean(cfg?.configured), error: detailMessage(err, lang) });
    } finally {
      setTesting(false);
    }
  }

  const rows: [string, string][] = cfg
    ? [
        [t(lang, "dupelensStatus"), t(lang, cfg.configured ? "dupelensConfigured" : "dupelensNotConfigured")],
        ...(isAdmin && cfg.url ? [[t(lang, "dupelensUrlLabel"), cfg.url] as [string, string]] : []),
        ...(isAdmin && cfg.code_hint ? [[t(lang, "dupelensCodeLabel"), cfg.code_hint] as [string, string]] : []),
        [t(lang, "dupelensDefaultEngine"), cfg.default_engine],
        [t(lang, "dupelensTimeout"), `${cfg.timeout_seconds} s`],
      ]
    : [];

  return (
    <Card icon={<CopySimple size={18} weight="duotone" />} title={t(lang, "dupelensTitle")}>
      <p className="mt-1 text-sm leading-5 text-[var(--text-dim)]">{t(lang, "dupelensHint")}</p>
      {cfg ? (
        <>
          <Rows mono rows={rows} />
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <button
              type="button"
              disabled={testing}
              onClick={() => void runTest()}
              className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-[var(--line)] px-3 text-sm transition-colors hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50"
            >
              {testing ? <SpinnerGap size={14} className="animate-spin" /> : <PlugsConnected size={14} />}
              {t(lang, testing ? "dupelensTesting" : "dupelensTestBtn")}
            </button>
            {result && (
              <span
                className={`inline-flex items-center gap-1.5 text-xs font-medium ${result.ok ? "text-emerald-600 dark:text-emerald-400" : "text-[var(--danger)]"}`}
                aria-live="polite"
              >
                {result.ok ? <CheckCircle size={14} weight="fill" /> : <WarningCircle size={14} weight="fill" />}
                {t(lang, result.ok ? "dupelensTestOk" : "dupelensTestFail")}
                {result.latency_ms !== undefined ? ` (${result.latency_ms} ms)` : ""}
              </span>
            )}
          </div>

          {result && !result.ok && (
            <p role="alert" className="mt-3 rounded-xl border border-[color-mix(in_srgb,var(--danger)_30%,var(--line))] bg-[color-mix(in_srgb,var(--danger)_7%,var(--bg))] px-3 py-2 text-xs leading-5 text-[var(--danger)]">
              {result.status_code ? `HTTP ${result.status_code} · ` : ""}
              {result.error || (result.error_code ? detailMessage({ code: result.error_code }, lang) : t(lang, "dupelensErrGeneric"))}
            </p>
          )}

          {result && result.ok && (
            <div className="mt-3 grid gap-2 rounded-xl border border-[var(--line)] bg-[var(--bg)]/50 p-3 text-xs">
              <div className="grid gap-1.5 font-mono">
                {result.label && (
                  <div className="flex items-center justify-between gap-4">
                    <span className="text-[var(--text-dim)]">{t(lang, "dupelensAuthLabel")}</span>
                    <span>{result.label}</span>
                  </div>
                )}
                <div className="flex items-center justify-between gap-4">
                  <span className="text-[var(--text-dim)]">{t(lang, "dupelensQuota")}</span>
                  <span className={result.quota_exhausted ? "font-semibold text-amber-600 dark:text-amber-400" : ""}>
                    {result.quota_exhausted
                      ? t(lang, "dupelensQuotaExhausted")
                      : result.tasks_remaining != null
                        ? `${result.tasks_remaining}${result.task_quota != null ? ` / ${result.task_quota}` : ""}`
                        : t(lang, "dupelensQuotaUnlimited")}
                  </span>
                </div>
                <div className="flex items-center justify-between gap-4">
                  <span className="text-[var(--text-dim)]">{t(lang, "dupelensLimits")}</span>
                  <span>
                    {result.max_groups ?? 100} {t(lang, "dupelensLimitsValue")} {result.max_images_per_group ?? 8} {t(lang, "dupelensImagesUnit")}
                  </span>
                </div>
              </div>

              {result.default_engine_available === false && (
                <p className="mt-1 flex items-center gap-1.5 rounded-lg bg-[color-mix(in_srgb,#f59e0b_14%,transparent)] px-2.5 py-1.5 text-amber-700 dark:text-amber-300">
                  <WarningCircle size={14} className="shrink-0" />
                  <span>
                    {t(lang, "dupelensEngineUnavailableWarn")}: <code className="font-mono">{result.default_engine}</code>
                  </span>
                </p>
              )}

              {result.engines && result.engines.length > 0 && (
                <div className="mt-1 border-t border-[var(--line)] pt-2">
                  <p className="mb-1.5 text-[var(--text-dim)]">{t(lang, "dupelensEnginesAvailable")}</p>
                  <ul className="grid gap-1">
                    {result.engines.map((eng) => (
                      <li key={eng.id} className="flex items-center justify-between gap-2 rounded-lg bg-[var(--bg)] px-2.5 py-1.5 font-mono">
                        <span className="truncate">
                          <span className="font-semibold text-[var(--text)]">{eng.id}</span>
                          {eng.version ? <span className="ml-1.5 text-[var(--text-dim)]">v{eng.version}</span> : null}
                        </span>
                        <span className="flex shrink-0 items-center gap-2 text-[var(--text-dim)]">
                          {eng.quota_units != null && <span>{eng.quota_units} {t(lang, "dupelensQuotaUnits")}</span>}
                          <span className={eng.available ? "text-emerald-600 dark:text-emerald-400" : "text-[var(--danger)]"}>
                            {t(lang, eng.available ? "dupelensAvailable" : "dupelensUnavailable")}
                          </span>
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </>
      ) : cfgError ? (
        <p className="mt-3 text-sm text-[var(--danger)]">{cfgError}</p>
      ) : (
        <div className="mt-3 grid gap-2" aria-hidden>
          <span className="h-9 animate-pulse rounded-xl bg-[var(--bg)]/50" />
        </div>
      )}
    </Card>
  );
}

const ROLE_LABEL_KEYS: Record<ChannelColorRole, MsgKey> = {
  blue: "channelRoleBlue",
  green: "channelRoleGreen",
  red: "channelRoleRed",
  cyan: "channelRoleCyan",
  magenta: "channelRoleMagenta",
  yellow: "channelRoleYellow",
  orange: "channelRoleOrange",
  gray: "channelRoleGray",
};

function ChannelColorsCard({ lang }: { lang: Lang }) {
  const displayColors = useApp((s) => s.displayColors);
  const setPreset = useApp((s) => s.setDisplayColorPreset);
  const setOverride = useApp((s) => s.setDisplayColorOverride);
  const clearOverride = useApp((s) => s.clearDisplayColorOverride);
  const reset = useApp((s) => s.resetDisplayColors);

  const presets: { key: DisplayColorPreset; label: MsgKey }[] = [
    { key: "native", label: "displayColorPresetNative" },
    { key: "screen", label: "displayColorPresetScreen" },
    { key: "custom", label: "displayColorPresetCustom" },
  ];

  return (
    <Card icon={<Palette size={18} weight="duotone" />} title={t(lang, "displayColorsTitle")}>
      <div className="mt-1 flex flex-wrap items-start justify-between gap-2">
        <p className="text-sm leading-5 text-[var(--text-dim)]">{t(lang, "displayColorsHint")}</p>
        {displayColors.preset !== "native" && (
          <button
            type="button"
            onClick={reset}
            className="inline-flex h-7 shrink-0 items-center rounded-lg border border-[var(--line)] px-2.5 text-xs text-[var(--text-dim)] transition-colors hover:border-[var(--accent)] hover:text-[var(--accent)]"
          >
            {t(lang, "displayColorsReset")}
          </button>
        )}
      </div>

      <div className="mt-4 grid gap-3 sm:grid-cols-[5rem_minmax(0,1fr)] sm:items-center">
        <span className="text-sm text-[var(--text-dim)]">{t(lang, "displayColorPresetLabel")}</span>
        <div className="grid grid-cols-3 gap-1 rounded-xl bg-[var(--bg)]/50 p-1">
          {presets.map(({ key, label }) => (
            <button
              key={key}
              type="button"
              aria-pressed={displayColors.preset === key}
              onClick={() => setPreset(key)}
              className={segmented(displayColors.preset === key)}
            >
              {t(lang, label)}
            </button>
          ))}
        </div>
      </div>

      <div className="mt-4 grid grid-cols-1 gap-2 sm:grid-cols-2">
        {CHANNEL_COLOR_ROLES.map((role) => {
          const overridden = displayColors.preset !== "native" ? displayColors.overrides[role] : undefined;
          const activeRgb = overridden ?? NATIVE_ROLE_COLORS[role];
          const hex = rgbToHex(activeRgb);
          return (
            <div
              key={role}
              className="flex items-center justify-between gap-2 rounded-xl border border-[var(--line)] bg-[var(--bg)]/50 px-3 py-2"
            >
              <div className="flex min-w-0 items-center gap-2.5">
                <label className="relative flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center overflow-hidden rounded-lg border border-[var(--line-strong)]">
                  <span className="h-full w-full" style={{ background: hex }} />
                  <input
                    type="color"
                    value={hex}
                    aria-label={t(lang, ROLE_LABEL_KEYS[role])}
                    onChange={(event) => {
                      const nextRgb = hexToRgb(event.target.value);
                      if (nextRgb) setOverride(role, nextRgb);
                    }}
                    className="absolute inset-0 h-full w-full cursor-pointer opacity-0"
                  />
                </label>
                <span className="truncate text-sm">{t(lang, ROLE_LABEL_KEYS[role])}</span>
              </div>
              <div className="flex shrink-0 items-center gap-2">
                <span className="font-mono text-2xs tabular-nums text-[var(--text-dim)]">{hex}</span>
                {overridden && (
                  <button
                    type="button"
                    onClick={() => clearOverride(role)}
                    className="rounded-md px-1.5 py-0.5 text-2xs text-[var(--accent)] hover:bg-[var(--accent-soft)]"
                  >
                    {t(lang, "reset")}
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </Card>
  );
}

function General({ info, error }: { info: ServerSettings | null; error: string | null }) {
  const lang = useApp((s) => s.lang);
  const theme = useApp((s) => s.theme);
  const setLang = useApp((s) => s.setLang);
  const setTheme = useApp((s) => s.setTheme);
  const textSize = useApp((s) => s.textSize);
  const setTextSize = useApp((s) => s.setTextSize);
  const user = useApp((s) => s.user);

  return (
    <div className="grid gap-4">
      {user && (
        <Card icon={<IdentificationCard size={18} weight="duotone" />} title={t(lang, "accountTitle")}>
          <Rows
            rows={[
              [t(lang, "codeLabel"), user.label || "—"],
              [t(lang, "codeKind"), `${t(lang, user.role === "admin" ? "roleAdmin" : "roleUser")} · ${t(lang, user.kind === "permanent" ? "kindPermanent" : "kindTemporary")}`],
              [t(lang, "expiresAt"), user.expires_at ? formatDateTime(user.expires_at, lang) : t(lang, "expiresNever")],
              [t(lang, "usage"), `${user.usage.files} ${t(lang, "nFiles")} · ${formatBytes(user.usage.bytes, lang)}`],
            ]}
          />
          <p className="mt-3 text-sm leading-5 text-[var(--text-dim)]">
            {user.kind === "permanent"
              ? t(lang, "permanentNote")
              : `${t(lang, "temporaryNote")} ${info?.ttl_hours ?? "…"} ${t(lang, "temporaryNoteTail")}`}
          </p>
        </Card>
      )}

      <Card icon={<Palette size={18} weight="duotone" />} title={t(lang, "settingsDisplay")}>
        <p className="mt-1 text-sm leading-5 text-[var(--text-dim)]">{t(lang, "settingsIntro")}</p>
        <div className="mt-4 grid gap-3 sm:grid-cols-[5rem_minmax(0,1fr)] sm:items-center">
          <span className="text-sm text-[var(--text-dim)]">{t(lang, "settingsLang")}</span>
          <div className="grid grid-cols-2 gap-1 rounded-xl bg-[var(--bg)]/50 p-1">
            {(["zh", "en"] as const).map((key) => (
              <button key={key} type="button" aria-pressed={lang === key} onClick={() => setLang(key)} className={segmented(lang === key)}>
                {key === "zh" ? "中文" : "English"}
              </button>
            ))}
          </div>
          <span className="text-sm text-[var(--text-dim)]">{t(lang, "settingsTheme")}</span>
          <div className="grid grid-cols-3 gap-1 rounded-xl bg-[var(--bg)]/50 p-1">
            {(["light", "dark", "system"] as const).map((key) => (
              <button key={key} type="button" aria-pressed={theme === key} onClick={() => setTheme(key)} className={segmented(theme === key)}>
                {t(lang, key === "light" ? "themeLight" : key === "dark" ? "themeDark" : "themeSystem")}
              </button>
            ))}
          </div>
          <span className="text-sm text-[var(--text-dim)]">{t(lang, "settingsTextSize")}</span>
          <div className="grid grid-cols-3 gap-1 rounded-xl bg-[var(--bg)]/50 p-1">
            {(["normal", "large", "xlarge"] as const).map((key) => (
              <button key={key} type="button" aria-pressed={textSize === key} onClick={() => setTextSize(key)} className={segmented(textSize === key)}>
                {t(lang, key === "normal" ? "textSizeNormal" : key === "large" ? "textSizeLarge" : "textSizeXLarge")}
              </button>
            ))}
          </div>
        </div>
      </Card>

      <ChannelColorsCard lang={lang} />

      <DupeLensCard lang={lang} isAdmin={user?.role === "admin"} />

      <Card icon={<Database size={18} weight="duotone" />} title={t(lang, "settingsStorage")}>
        <p className="mt-1 text-sm leading-5 text-[var(--text-dim)]">{t(lang, "settingsStorageHint")}</p>
        {info ? (
          <>
            <Rows
              mono
              rows={[
                [t(lang, "maxUpload"), formatBytes(info.max_upload_bytes, lang)],
                [t(lang, "retention"), `${info.ttl_hours} ${t(lang, "hours")}`],
              ]}
            />
            <LocalCache lang={lang} info={info} />
          </>
        ) : !error ? (
          <div className="mt-3 grid gap-2" aria-hidden>
            <span className="h-9 animate-pulse rounded-xl bg-[var(--bg)]/50" />
            <span className="h-9 animate-pulse rounded-xl bg-[var(--bg)]/50" />
          </div>
        ) : null}
      </Card>
    </div>
  );
}

export function Settings() {
  const lang = useApp((s) => s.lang);
  const isAdmin = useApp((s) => s.user?.role === "admin");
  const { section: param } = useParams();
  const [info, setInfo] = useState<ServerSettings | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    void clientSettings()
      .then((next) => {
        if (!cancelled) setInfo(next);
      })
      .catch((err) => {
        if (!cancelled) setError(detailMessage(err, lang));
      });
    return () => {
      cancelled = true;
    };
  }, [lang]);

  const sections = SECTIONS.filter((s) => !s.admin || isAdmin);
  const current = sections.find((s) => s.key === param);
  if (param && !current) return <Navigate to="/settings" replace />;
  const section: Section = current?.key ?? "general";

  return (
    <Shell dense>
      <main className={`mx-auto px-5 py-10 sm:py-14 ${sections.length > 1 ? "max-w-5xl" : "max-w-2xl"}`}>
        <div className="border-b border-[var(--line)] pb-6">
          <p className="font-mono text-2xs uppercase tracking-[0.16em] text-[var(--accent)]">{t(lang, "settingsEyebrow")}</p>
          <h1 className="mt-2 text-3xl font-semibold tracking-[-0.04em]">{t(lang, "settings")}</h1>
        </div>

        <div className={`mt-7 ${sections.length > 1 ? "grid gap-6 md:grid-cols-[13rem_minmax(0,1fr)]" : ""}`}>
          {sections.length > 1 && (
            <nav aria-label={t(lang, "settings")} className="md:sticky md:top-24 md:self-start">
              <ul className="flex gap-1 overflow-x-auto md:flex-col">
                {sections.map(({ key, path, label, Icon }) => (
                  <li key={key} className="shrink-0">
                    <NavLink
                      to={path}
                      end
                      className={({ isActive }) =>
                        `flex h-9 items-center gap-2 rounded-lg px-3 text-sm transition-colors ${
                          isActive ? "bg-[var(--text)] text-[var(--bg)]" : "text-[var(--text-dim)] hover:bg-[var(--bg-elev)] hover:text-[var(--text)]"
                        }`
                      }
                    >
                      <Icon size={15} />
                      {t(lang, label)}
                    </NavLink>
                  </li>
                ))}
              </ul>
            </nav>
          )}

          <div className="min-w-0">
            {section === "general" && <General info={info} error={error} />}
            {section === "codes" && <AdminCodes />}
            {section === "performance" && <AdminPerformance />}
            {error && (
              <p role="alert" className="mt-5 text-sm text-[var(--danger)]">
                {error}
              </p>
            )}
          </div>
        </div>

        <p className="mx-auto mt-10 max-w-lg text-center text-xs leading-5 text-[var(--text-dim)]">{t(lang, "legal")}</p>
      </main>
    </Shell>
  );
}
