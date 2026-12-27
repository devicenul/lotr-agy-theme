import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

interface PreviewColors {
  sidebar: string;
  background: string;
  primary: string;
  foreground: string;
}

interface ThemeSummary {
  key: string;
  pluginDir: string;
  pluginName: string;
  realmSlug?: string;
  realmName?: string;
  id: string;
  label: string;
  mode: "dark" | "light";
  isLotr: boolean;
  hasWallpapers: boolean;
  swatches: [string, string, string];
  previewColors?: PreviewColors;
}

interface SlotRecord {
  key: string;
  id: string;
  variantId?: string;
  label: string;
  pluginDir: string;
  pluginName: string;
  realmSlug?: string;
  realmName?: string;
  mode: "dark" | "light";
  swatches?: [string, string, string];
  previewColors?: PreviewColors;
}

type OrderMode = "sequential" | "shuffle" | "circadian" | "journey";
type FilterChip = "all" | "dark" | "light" | "selected";

interface RotatorSettings {
  intervalMinutes: number;
  paused: boolean;
  order: OrderMode;
  poolMode: "all" | "custom";
  enabledThemes: string[];
  respectSystemTheme: boolean;
  calmChat?: boolean;
  favorites?: string[];
  updateCheckIntervalHours?: number;
}

interface UpdateTargetStatus {
  installed: boolean;
  installedVersion: string | null;
  latestVersion: string | null;
  updateAvailable: boolean;
  assetAvailable: boolean;
}

interface UpdatePullRecord {
  target: string;
  updated: string[];
  requiresReload: boolean;
  themesUpdated: boolean;
  at: string;
}

interface UpdatesSummary {
  repo: string;
  latestTag: string | null;
  releaseUrl: string | null;
  publishedAt: string | null;
  lastCheckedEpoch: number | null;
  lastCheckedAt: string | null;
  lastError: string | null;
  anyUpdateAvailable: boolean;
  targets: {
    "lotr-themes": UpdateTargetStatus;
    "lotr-theme-rotator": UpdateTargetStatus;
  };
  lastPull: UpdatePullRecord | null;
}

interface RotatorPayload {
  settings: RotatorSettings;
  state: {
    dark: SlotRecord | null;
    light: SlotRecord | null;
    lastRotatedAt: string | null;
    nextRotationAt: string | null;
    nextRotationEpoch: number | null;
    stepCounter: number;
    linkedMode?: boolean;
    paused?: boolean;
    pinnedSlots?: {
      dark: boolean;
      light: boolean;
    };
    historyCount?: number;
    canGoBack?: boolean;
  };
  themes: ThemeSummary[];
  stats: {
    totalDiscovered: number;
    totalDark: number;
    totalLight: number;
    eligibleDark: number;
    eligibleLight: number;
    linkedMode: boolean;
    circadianWindow?: string;
  };
  updates?: UpdatesSummary;
  serverTimeEpoch: number;
}

const PRESET_INTERVALS = [1, 5, 15, 30, 60];
const UPDATE_INTERVAL_OPTIONS: Array<{ hours: number; label: string }> = [
  { hours: 0, label: "Off" },
  { hours: 24, label: "Daily (24h)" },
  { hours: 12, label: "2×/day (12h)" },
];
const ORDER_OPTIONS: Array<{ value: OrderMode; label: string; title: string }> = [
  { value: "shuffle", label: "Shuffle", title: "Fisher-Yates no-repeat bag (favorites get 2× weight)" },
  { value: "sequential", label: "Sequential", title: "Step through enabled themes in order" },
  { value: "circadian", label: "Circadian", title: "Follow local time of day from Dawn to Deep Night" },
  { value: "journey", label: "Journey", title: "Follow the Fellowship route from Bag End to Grey Havens" },
];

let payload: RotatorPayload | null = null;
let hostTheme: "dark" | "light" = "dark";
let lastPayloadFingerprint = "";
let searchQuery = "";
let activeFilter: FilterChip = "all";
let busy = false;
let silentRefreshInFlight = false;
let errorText: string | null = null;
let clockOffsetSec = 0;
let autoRefreshPending = false;

const app = new App({ name: "LotR Theme Rotator", version: "1.6.1" }, {});

const HEADER_ICON_SVG = `<svg class="header-icon" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="20" height="20" aria-hidden="true">
  <defs>
    <radialGradient id="hi-bg" cx="50%" cy="42%" r="65%">
      <stop offset="0%" stop-color="#222738"/>
      <stop offset="65%" stop-color="#131622"/>
      <stop offset="100%" stop-color="#0b0d14"/>
    </radialGradient>
    <linearGradient id="hi-gr" x1="18%" y1="12%" x2="84%" y2="88%">
      <stop offset="0%" stop-color="#fff0b8"/>
      <stop offset="45%" stop-color="#e8b85a"/>
      <stop offset="100%" stop-color="#b57a1c"/>
    </linearGradient>
    <linearGradient id="hi-ga" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#fae29c"/>
      <stop offset="55%" stop-color="#dfb053"/>
      <stop offset="100%" stop-color="#a87018"/>
    </linearGradient>
  </defs>
  <rect x="10" y="10" width="108" height="108" rx="26" fill="url(#hi-bg)" stroke="#e6b45c" stroke-opacity="0.58" stroke-width="2.5"/>
  <circle cx="64" cy="64" r="19" fill="none" stroke="url(#hi-gr)" stroke-width="4.8"/>
  <path d="M64 52.5 L66.9 61.1 L75.5 64 L66.9 66.9 L64 75.5 L61.1 66.9 L52.5 64 L61.1 61.1 Z" fill="url(#hi-gr)"/>
  <path d="M33.2 49.6 A34 34 0 0 1 95.95 52.37" fill="none" stroke="url(#hi-ga)" stroke-width="4.2" stroke-linecap="round"/>
  <polygon points="97.7,57.1 100.3,45.5 88.1,49.9" fill="url(#hi-gr)"/>
  <path d="M94.8 78.4 A34 34 0 0 1 32.05 75.63" fill="none" stroke="url(#hi-ga)" stroke-width="4.2" stroke-linecap="round"/>
  <polygon points="30.3,70.9 27.7,82.5 39.9,78.1" fill="url(#hi-gr)"/>
</svg>`;

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function payloadFingerprint(p: RotatorPayload): string {
  return JSON.stringify({
    settings: p.settings,
    state: p.state,
    stats: p.stats,
    updates: p.updates,
    themesCount: p.themes.length,
    themeKeys: p.themes.map((t) => t.key),
  });
}

function computeProgressPct(): number {
  if (!payload || payload.settings.paused) return 0;
  const nextEpoch = payload.state.nextRotationEpoch;
  if (!nextEpoch) return 0;
  const intervalSec = Math.max(1, payload.settings.intervalMinutes * 60);
  const nowSec = Date.now() / 1000 + clockOffsetSec;
  const rem = Math.max(0, nextEpoch - nowSec);
  // If snoozed past intervalSec, clamp smoothly between 0% and 100%
  const elapsed = Math.max(0, intervalSec - rem);
  return Math.max(0, Math.min(100, (elapsed / intervalSec) * 100));
}

function formatCountdown(): string {
  if (!payload) return "—";
  if (payload.settings.paused) return "Paused";
  const nextEpoch = payload.state.nextRotationEpoch;
  if (!nextEpoch) return "Scheduled";
  const nowSec = Date.now() / 1000 + clockOffsetSec;
  const rem = Math.max(0, Math.ceil(nextEpoch - nowSec));
  if (rem === 0) return "Rotating…";
  const hrs = Math.floor(rem / 3600);
  const mins = Math.floor((rem % 3600) / 60);
  const secs = rem % 60;
  if (hrs > 0) {
    return `Next in ${hrs}h ${String(mins).padStart(2, "0")}m`;
  }
  return `Next in ${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function updateLiveCountdownDom(): void {
  const textEl = document.getElementById("countdown-text");
  if (textEl) {
    textEl.textContent = formatCountdown();
  }
  const fillEl = document.getElementById("countdown-progress-fill");
  if (fillEl) {
    fillEl.style.width = `${computeProgressPct().toFixed(2)}%`;
  }
}

function isValidPayload(raw: unknown): raw is RotatorPayload {
  if (!raw || typeof raw !== "object") return false;
  const candidate = raw as Partial<RotatorPayload>;
  return Boolean(
    candidate.settings &&
      typeof candidate.settings === "object" &&
      candidate.state &&
      typeof candidate.state === "object" &&
      Array.isArray(candidate.themes)
  );
}

function syncUiTheme(): void {
  let effectiveMode: "dark" | "light" = hostTheme;
  if (payload) {
    const slot = !payload.settings.respectSystemTheme
      ? (payload.state.dark ?? payload.state.light)
      : (hostTheme === "light" ? payload.state.light : payload.state.dark);
    if (slot?.mode === "light" || slot?.mode === "dark") {
      effectiveMode = slot.mode;
    }
  }
  applyDocumentTheme(effectiveMode);
  document.documentElement.dataset.theme = effectiveMode;
  if (effectiveMode !== hostTheme) {
    document.documentElement.dataset.themeOverride = "true";
  } else {
    delete document.documentElement.dataset.themeOverride;
  }
}

function ingestPayload(raw: unknown, forceRender = true): void {
  if (!isValidPayload(raw)) return;
  const candidate = raw;
  if (typeof candidate.serverTimeEpoch === "number") {
    clockOffsetSec = candidate.serverTimeEpoch - Date.now() / 1000;
  }
  const fp = payloadFingerprint(candidate);
  const changed = fp !== lastPayloadFingerprint;
  payload = candidate;
  lastPayloadFingerprint = fp;
  errorText = null;
  autoRefreshPending = false;
  syncUiTheme();
  if (forceRender || changed) {
    render();
  } else {
    updateLiveCountdownDom();
  }
}

async function callTool(name: string, args: Record<string, unknown> = {}): Promise<void> {
  if (busy) return;
  busy = true;
  errorText = null;
  updateBusyState();
  try {
    const res = await app.callServerTool({ name, arguments: args });
    if (res && res.isError) {
      const msg =
        Array.isArray(res.content) && res.content[0] && "text" in res.content[0]
          ? String(res.content[0].text)
          : "Action failed";
      errorText = msg;
    } else if (res && res.structuredContent) {
      ingestPayload(res.structuredContent, true);
    }
  } catch (err) {
    errorText = err instanceof Error ? err.message : String(err);
  } finally {
    busy = false;
    render();
  }
}

async function refreshStateSilently(): Promise<void> {
  if (busy || silentRefreshInFlight) return;
  silentRefreshInFlight = true;
  try {
    const res = await app.callServerTool({ name: "app_get_state", arguments: {} });
    if (res && !res.isError && res.structuredContent) {
      // Avoid disrupting active typing in numeric input unless payload changed
      const activeTag = document.activeElement?.tagName;
      const isEditingNumber =
        activeTag === "INPUT" && (document.activeElement as HTMLInputElement).type === "number";
      if (isEditingNumber) {
        if (isValidPayload(res.structuredContent)) {
          const candidate = res.structuredContent;
          if (typeof candidate.serverTimeEpoch === "number") {
            clockOffsetSec = candidate.serverTimeEpoch - Date.now() / 1000;
          }
          payload = candidate;
          lastPayloadFingerprint = payloadFingerprint(candidate);
          updateLiveCountdownDom();
        }
      } else {
        ingestPayload(res.structuredContent, false);
      }
    }
  } catch {
    // Silent background sync failure is non-fatal
  } finally {
    silentRefreshInFlight = false;
  }
}

function updateBusyState(): void {
  const buttons = document.querySelectorAll<HTMLButtonElement>("button[data-busy-disable]");
  buttons.forEach((btn) => {
    btn.disabled = busy;
  });
}

const SAFE_COLOR_RE = /^#[0-9a-fA-F]{3,8}$|^rgba?\([0-9.,\s%]+\)$/;

function sanitizeColor(value: string | undefined, fallback: string): string {
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (SAFE_COLOR_RE.test(trimmed)) {
      return trimmed;
    }
  }
  return fallback;
}

function getPreviewColors(
  previewColors?: PreviewColors,
  swatches?: [string, string, string]
): PreviewColors {
  const defaultBg = "#1e1e24";
  const defaultPrimary = "#d9a441";
  const defaultFg = "#e5e7eb";
  if (previewColors) {
    const bg = sanitizeColor(previewColors.background, defaultBg);
    return {
      sidebar: sanitizeColor(previewColors.sidebar, bg),
      background: bg,
      primary: sanitizeColor(previewColors.primary, defaultPrimary),
      foreground: sanitizeColor(previewColors.foreground, defaultFg),
    };
  }
  const bg = sanitizeColor(swatches?.[0], defaultBg);
  const primary = sanitizeColor(swatches?.[1], defaultPrimary);
  const fg = sanitizeColor(swatches?.[2], defaultFg);
  return {
    sidebar: bg,
    background: bg,
    primary,
    foreground: fg,
  };
}

function renderIdeThumb(
  previewColors?: PreviewColors,
  swatches?: [string, string, string],
  label?: string
): string {
  const c = getPreviewColors(previewColors, swatches);
  const titleAttr = label ? ` title="${escapeHtml(label)} palette preview"` : "";
  return `<span class="ide-thumb" aria-hidden="true"${titleAttr} style="background:${escapeHtml(
    c.background
  )}"><span class="ide-thumb-sidebar" style="background:${escapeHtml(
    c.sidebar
  )}"></span><span class="ide-thumb-editor"><span class="ide-thumb-line primary" style="background:${escapeHtml(
    c.primary
  )}"></span><span class="ide-thumb-line fg" style="background:${escapeHtml(
    c.foreground
  )}"></span></span></span>`;
}

function renderSlotCard(
  mode: "dark" | "light" | "linked",
  slot: SlotRecord | null,
  pinned: boolean
): string {
  const title =
    mode === "linked"
      ? "Active Theme · Linked Mixed Pool"
      : mode === "dark"
      ? "Dark Slot"
      : "Light Slot";
  const label = slot ? escapeHtml(slot.label) : "None";
  const realm = slot ? escapeHtml(slot.realmName || slot.pluginName) : "No eligible theme";
  const pinSlotTarget = mode === "linked" ? "both" : mode;
  const rotateSlotTarget = mode === "linked" ? "both" : mode;
  const modePill =
    mode === "linked" && slot
      ? `<span class="mode-badge ${slot.mode}">${slot.mode === "dark" ? "Dark" : "Light"}</span>`
      : "";

  return `
    <div class="slot-box ${mode === "linked" ? "slot-linked" : ""} ${pinned ? "is-pinned" : ""}">
      <div class="slot-info">
        <div class="slot-tag">
          <span>${title}</span>
          ${modePill}
          ${pinned ? `<span class="pin-badge">Pinned</span>` : ""}
        </div>
        <div class="slot-name" title="${label}">${label}</div>
        <div class="slot-plugin" title="${realm}">${realm}</div>
      </div>
      <div class="slot-right">
        ${renderIdeThumb(slot?.previewColors, slot?.swatches, slot?.label)}
        <button
          class="ghost small icon-btn ${pinned ? "pinned-active" : ""}"
          data-busy-disable
          data-action="toggle-pin"
          data-slot="${pinSlotTarget}"
          data-pinned="${pinned ? "true" : "false"}"
          aria-label="${pinned ? `Unpin ${title}` : `Pin ${title} to skip auto-rotation`}"
          aria-pressed="${pinned ? "true" : "false"}"
          title="${pinned ? "Unpin slot" : "Pin slot (skip auto-rotation)"}"
          ${busy ? "disabled" : ""}
        >📌</button>
        <button
          class="ghost small icon-btn"
          data-busy-disable
          data-action="rotate-slot"
          data-slot="${rotateSlotTarget}"
          aria-label="Rotate ${title}"
          title="Rotate ${title}"
          ${busy ? "disabled" : ""}
        >↻</button>
      </div>
    </div>
  `;
}

function getFilteredThemes(
  themes: ThemeSummary[],
  isCustom: boolean,
  enabledSet: Set<string>
): ThemeSummary[] {
  const q = searchQuery.trim().toLowerCase();
  return themes.filter((t) => {
    if (activeFilter === "dark" && t.mode !== "dark") return false;
    if (activeFilter === "light" && t.mode !== "light") return false;
    if (activeFilter === "selected") {
      const isSelected = !isCustom || enabledSet.has(t.key);
      if (!isSelected) return false;
    }
    if (!q) return true;
    const realm = (t.realmName || t.pluginName).toLowerCase();
    return (
      t.label.toLowerCase().includes(q) ||
      t.pluginName.toLowerCase().includes(q) ||
      realm.includes(q) ||
      t.mode.includes(q)
    );
  });
}

function formatLastChecked(epoch: number | null | undefined): string {
  if (!epoch || !Number.isFinite(epoch)) return "Never checked";
  const nowSec = Date.now() / 1000 + clockOffsetSec;
  const diff = Math.max(0, Math.floor(nowSec - epoch));
  if (diff < 60) return "Checked just now";
  if (diff < 3600) return `Checked ${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `Checked ${Math.floor(diff / 3600)}h ago`;
  return `Checked ${Math.floor(diff / 86400)}d ago`;
}

function renderUpdatesCard(
  settings: RotatorSettings,
  updates: UpdatesSummary | undefined
): string {
  const intervalHours =
    typeof settings.updateCheckIntervalHours === "number"
      ? settings.updateCheckIntervalHours
      : 12;

  const themesTarget = updates?.targets?.["lotr-themes"];
  const rotatorTarget = updates?.targets?.["lotr-theme-rotator"];
  const anyUpdate = Boolean(updates?.anyUpdateAvailable);
  const latestVer =
    updates?.latestTag?.replace(/^v/i, "") ||
    themesTarget?.latestVersion ||
    rotatorTarget?.latestVersion ||
    null;

  const pullTarget =
    themesTarget?.updateAvailable && rotatorTarget?.updateAvailable
      ? "all"
      : themesTarget?.updateAvailable
      ? "lotr-themes"
      : rotatorTarget?.updateAvailable
      ? "lotr-theme-rotator"
      : "all";

  const safeReleaseUrl =
    updates?.releaseUrl && /^https:\/\/github\.com\//i.test(updates.releaseUrl)
      ? updates.releaseUrl
      : null;

  const renderTargetRow = (label: string, t: UpdateTargetStatus | undefined): string => {
    const verText = t?.installed
      ? t.installedVersion
        ? `v${escapeHtml(t.installedVersion.replace(/^v/i, ""))}`
        : "Installed"
      : "Not installed";
    let badgeHtml = `<span class="update-status-muted">Up to date</span>`;
    if (!t?.installed) {
      badgeHtml = `<span class="update-status-muted">—</span>`;
    } else if (t.updateAvailable && t.latestVersion) {
      badgeHtml = `<span class="update-pill">v${escapeHtml(t.latestVersion)} available</span>`;
    } else if (!updates?.lastCheckedEpoch) {
      badgeHtml = `<span class="update-status-muted">Unchecked</span>`;
    }
    return `
      <div class="update-target-row">
        <span class="update-target-name">${escapeHtml(label)}</span>
        <span class="update-target-ver">${verText}</span>
        ${badgeHtml}
      </div>
    `;
  };

  let postPullHtml = "";
  if (updates?.lastPull && updates.lastPull.updated.length > 0) {
    const notes: string[] = [];
    if (updates.lastPull.themesUpdated) {
      notes.push("Middle-earth themes updated — new themes are discovered immediately.");
    }
    if (updates.lastPull.requiresReload) {
      notes.push("Rotator updated — reload Antigravity to activate the new server & UI.");
    }
    if (notes.length > 0) {
      postPullHtml = `<div class="update-notice" role="status">${escapeHtml(notes.join(" "))}</div>`;
    }
  }

  const errorHtml = updates?.lastError
    ? `<div class="update-error" title="${escapeHtml(updates.lastError)}">Check error: ${escapeHtml(
        updates.lastError
      )}</div>`
    : "";

  return `
    <section class="card updates-card">
      <div class="card-header">
        <h2 class="card-title">Updates</h2>
        <div class="segmented" role="group" aria-label="Automatic update check interval">
          ${UPDATE_INTERVAL_OPTIONS.map(
            (opt) => `
              <button
                class="${intervalHours === opt.hours ? "active" : ""}"
                data-busy-disable
                data-action="set-update-interval"
                data-hours="${opt.hours}"
                aria-pressed="${intervalHours === opt.hours ? "true" : "false"}"
                ${busy ? "disabled" : ""}
              >${opt.label}</button>
            `
          ).join("")}
        </div>
      </div>

      <div class="update-targets">
        ${renderTargetRow("lotr-themes", themesTarget)}
        ${renderTargetRow("lotr-theme-rotator", rotatorTarget)}
      </div>

      <div class="update-actions-row">
        <div class="update-actions-left">
          <button
            class="small"
            data-busy-disable
            data-action="check-updates"
            aria-label="Check GitHub Releases for updates now"
            ${busy ? "disabled" : ""}
          >Check Now</button>
          ${
            anyUpdate && latestVer
              ? `
            <span class="update-pill">v${escapeHtml(latestVer)} available</span>
            <button
              class="primary small"
              data-busy-disable
              data-action="pull-update"
              data-target="${escapeHtml(pullTarget)}"
              aria-label="Download and install update"
              ${busy ? "disabled" : ""}
            >Pull Update</button>
            ${
              safeReleaseUrl
                ? `<a class="release-notes-link" href="${escapeHtml(
                    safeReleaseUrl
                  )}" target="_blank" rel="noopener noreferrer">Release notes ↗</a>`
                : ""
            }
          `
              : ""
          }
        </div>
        <span class="card-meta">${escapeHtml(formatLastChecked(updates?.lastCheckedEpoch))}</span>
      </div>

      ${postPullHtml}
      ${errorHtml}
    </section>
  `;
}

function render(): void {
  const root = document.getElementById("app");
  if (!root) return;

  if (!payload) {
    root.innerHTML = `<div class="loading-state">Loading LotR Theme Rotator…</div>`;
    return;
  }

  // Capture scroll position and search focus before DOM replacement
  const prevGroupsEl = root.querySelector<HTMLElement>(".plugin-groups");
  const prevScrollTop = prevGroupsEl ? prevGroupsEl.scrollTop : 0;

  const activeInputEl = document.activeElement as HTMLInputElement | null;
  const preserveSearchFocus = activeInputEl?.id === "theme-search";
  const searchSelStart = preserveSearchFocus ? activeInputEl?.selectionStart ?? null : null;
  const searchSelEnd = preserveSearchFocus ? activeInputEl?.selectionEnd ?? null : null;

  const { settings, state, themes, stats } = payload;
  const enabledSet = new Set(settings.enabledThemes);
  const favoritesSet = new Set(settings.favorites || []);
  const isCustom = settings.poolMode === "custom";
  const activeKeys = new Set<string>();
  if (state.dark?.key) activeKeys.add(state.dark.key);
  if (state.light?.key) activeKeys.add(state.light.key);

  const pinnedDark = Boolean(state.pinnedSlots?.dark);
  const pinnedLight = Boolean(state.pinnedSlots?.light);
  const canGoBack = Boolean(state.canGoBack);

  const filteredThemes = getFilteredThemes(themes, isCustom, enabledSet);
  const isFiltered = searchQuery.trim().length > 0 || activeFilter !== "all";

  // Empty-pool warning banner
  let emptyPoolWarning = "";
  if (isCustom) {
    if (stats.linkedMode && stats.eligibleDark === 0) {
      emptyPoolWarning =
        "Your custom pool is empty — select at least one theme below to resume rotation.";
    } else if (!stats.linkedMode && stats.eligibleDark === 0 && stats.eligibleLight === 0) {
      emptyPoolWarning =
        "Your custom pool is empty — select at least one theme below to resume rotation.";
    } else if (!stats.linkedMode && stats.eligibleDark === 0) {
      emptyPoolWarning =
        "No Dark themes are selected in your custom pool — the Dark slot will not rotate.";
    } else if (!stats.linkedMode && stats.eligibleLight === 0) {
      emptyPoolWarning =
        "No Light themes are selected in your custom pool — the Light slot will not rotate.";
    }
  }

  // Group filtered themes by canonical realmName (consistent regardless of bundle vs standalone)
  const groups = new Map<string, ThemeSummary[]>();
  for (const t of filteredThemes) {
    const groupTitle = t.realmName || t.pluginName;
    const list = groups.get(groupTitle) || [];
    list.push(t);
    groups.set(groupTitle, list);
  }

  const groupsHtml =
    groups.size === 0
      ? `<div class="empty-state">${
          themes.length === 0
            ? "No Middle-earth theme plugins installed yet."
            : "No themes match your filter."
        }</div>`
      : Array.from(groups.entries())
          .map(([groupName, items]) => {
            const rows = items
              .map((t) => {
                const checked = !isCustom || enabledSet.has(t.key);
                const isActive = activeKeys.has(t.key);
                const isFav = favoritesSet.has(t.key);
                const dimmed = isCustom && !checked;
                return `
                  <div class="theme-row ${isActive ? "is-active" : ""} ${dimmed ? "dimmed" : ""}">
                    <label class="theme-left">
                      <input type="checkbox" data-action="toggle-theme" data-key="${escapeHtml(
                        t.key
                      )}" aria-label="Include ${escapeHtml(t.label)} in rotation pool" ${
                  checked ? "checked" : ""
                } ${busy ? "disabled" : ""} />
                      <span class="theme-name" title="${escapeHtml(t.label)}">${escapeHtml(
                  t.label
                )}</span>
                      <span class="mode-badge ${t.mode}">${
                  t.mode === "dark" ? "Dark" : "Light"
                }</span>
                    </label>
                    <div class="theme-right">
                      ${renderIdeThumb(t.previewColors, t.swatches, t.label)}
                      <button
                        class="ghost small fav-btn ${isFav ? "is-fav" : ""}"
                        data-busy-disable
                        data-action="toggle-favorite"
                        data-key="${escapeHtml(t.key)}"
                        aria-label="${
                          isFav ? "Remove favorite" : "Favorite (2× shuffle weight)"
                        } ${escapeHtml(t.label)}"
                        aria-pressed="${isFav ? "true" : "false"}"
                        title="${
                          isFav
                            ? "Favorited (2× shuffle weight) — click to remove"
                            : "Favorite theme (2× weight in Shuffle mode)"
                        }"
                        ${busy ? "disabled" : ""}
                      >${isFav ? "★" : "☆"}</button>
                      <button
                        class="small"
                        data-busy-disable
                        data-action="preview-theme"
                        data-key="${escapeHtml(t.key)}"
                        aria-label="Apply ${escapeHtml(t.label)} now"
                        ${busy ? "disabled" : ""}
                      >Apply</button>
                    </div>
                  </div>
                `;
              })
              .join("");

            return `
              <div class="plugin-group">
                <div class="plugin-group-header">
                  <span>${escapeHtml(groupName)}</span>
                  <span>${items.length}</span>
                </div>
                ${rows}
              </div>
            `;
          })
          .join("");

  const orderHint =
    settings.order === "circadian"
      ? `<span class="order-hint">Window: <strong>${escapeHtml(
          stats.circadianWindow || "Auto"
        )}</strong></span>`
      : settings.order === "journey"
      ? `<span class="order-hint">Route: Bag End → Grey Havens</span>`
      : settings.order === "shuffle" && favoritesSet.size > 0
      ? `<span class="order-hint">${favoritesSet.size} ★ weighted 2×</span>`
      : "";

  const progressPct = computeProgressPct();

  const filterChips: Array<{ id: FilterChip; label: string }> = [
    { id: "all", label: `All (${themes.length})` },
    { id: "dark", label: `Dark (${stats.totalDark})` },
    { id: "light", label: `Light (${stats.totalLight})` },
    {
      id: "selected",
      label: `Selected (${isCustom ? settings.enabledThemes.length : themes.length})`,
    },
  ];

  root.innerHTML = `
    <header class="header">
      <div class="header-title-group">
        <h1 class="header-title">
          ${HEADER_ICON_SVG}
          LotR Theme Rotator
          <span id="countdown-pill" class="countdown-pill ${settings.paused ? "paused" : "active"}">
            <span class="dot"></span>
            <span id="countdown-text">${escapeHtml(formatCountdown())}</span>
          </span>
        </h1>
      </div>
      <div class="header-actions">
        <button
          data-busy-disable
          data-action="rotate-previous"
          aria-label="Restore previous theme"
          title="Restore previous theme (←)"
          ${busy || !canGoBack ? "disabled" : ""}
        >← Prev</button>
        <button
          data-busy-disable
          data-action="snooze"
          aria-label="Snooze next rotation by 15 minutes"
          title="Push next rotation back 15 minutes"
          ${busy || settings.paused ? "disabled" : ""}
        >+15m</button>
        <button
          data-busy-disable
          data-action="toggle-pause"
          aria-label="${settings.paused ? "Resume automatic rotation" : "Pause automatic rotation"}"
          aria-pressed="${settings.paused ? "true" : "false"}"
          title="${settings.paused ? "Resume (Space)" : "Pause (Space)"}"
          ${busy ? "disabled" : ""}
        >
          ${settings.paused ? "▶ Resume" : "⏸ Pause"}
        </button>
        <button
          class="primary"
          data-busy-disable
          data-action="rotate-now"
          aria-label="Rotate to next theme now"
          title="Rotate now (R or →)"
          ${busy ? "disabled" : ""}
        >
          ↻ Rotate
        </button>
      </div>
    </header>

    <div class="countdown-progress-track ${settings.paused ? "paused" : ""}" aria-hidden="true">
      <div id="countdown-progress-fill" class="countdown-progress-fill" style="width:${progressPct.toFixed(
        2
      )}%"></div>
    </div>

    ${errorText ? `<div class="error-banner" role="alert">${escapeHtml(errorText)}</div>` : ""}
    ${
      emptyPoolWarning
        ? `<div class="warning-banner" role="status">⚠ ${escapeHtml(emptyPoolWarning)}</div>`
        : ""
    }

    <section class="card">
      <div class="card-header">
        <h2 class="card-title">${stats.linkedMode ? "Active Theme" : "Active Slots"}</h2>
        <span class="card-meta">${
          stats.linkedMode
            ? `Linked mixed pool (${stats.eligibleDark})`
            : `${stats.eligibleDark} dark · ${stats.eligibleLight} light in pool`
        }</span>
      </div>
      ${
        stats.linkedMode
          ? `<div class="slots-grid single">${renderSlotCard(
              "linked",
              state.dark || state.light,
              pinnedDark || pinnedLight
            )}</div>`
          : `<div class="slots-grid">
              ${renderSlotCard("dark", state.dark, pinnedDark)}
              ${renderSlotCard("light", state.light, pinnedLight)}
            </div>`
      }
    </section>

    <section class="card">
      <div class="card-header">
        <h2 class="card-title">Schedule &amp; Order</h2>
        ${orderHint}
      </div>
      <div class="controls-row">
        <div class="preset-group">
          ${PRESET_INTERVALS.map(
            (m) => `
              <button
                class="preset-btn small ${settings.intervalMinutes === m ? "active" : ""}"
                data-busy-disable
                data-action="set-interval"
                data-minutes="${m}"
                aria-pressed="${settings.intervalMinutes === m ? "true" : "false"}"
                ${busy ? "disabled" : ""}
              >${m}m</button>
            `
          ).join("")}
          <label class="custom-interval" title="Custom interval in minutes (0.5–1440)">
            <input id="custom-interval-input" type="number" min="0.5" max="1440" step="0.5" aria-label="Custom interval in minutes" value="${
              settings.intervalMinutes
            }" />
            <span>min</span>
          </label>
        </div>

        <div class="segmented" role="group" aria-label="Rotation order">
          ${ORDER_OPTIONS.map(
            (opt) => `
              <button
                class="${settings.order === opt.value ? "active" : ""}"
                data-busy-disable
                data-action="set-order"
                data-order="${opt.value}"
                aria-pressed="${settings.order === opt.value ? "true" : "false"}"
                title="${escapeHtml(opt.title)}"
                ${busy ? "disabled" : ""}
              >${opt.label}</button>
            `
          ).join("")}
        </div>

        <div class="toggle-row">
          <div class="toggle-copy">
            <span class="toggle-label">Calm Chat mode</span>
            <span class="toggle-desc">Hide hero &amp; accent animations on Chat wallpapers for minimal distraction (off by default).</span>
          </div>
          <label class="switch">
            <input type="checkbox" data-action="toggle-calm-chat" aria-label="Calm Chat mode" ${
              settings.calmChat ? "checked" : ""
            } ${busy ? "disabled" : ""} />
            <span class="slider"></span>
          </label>
        </div>
      </div>
    </section>

    <section class="card">
      <div class="card-header">
        <h2 class="card-title">Theme Pool</h2>
        <div class="segmented" role="group" aria-label="Theme pool mode">
          <button
            class="${!isCustom ? "active" : ""}"
            data-busy-disable
            data-action="set-pool-mode"
            data-mode="all"
            aria-pressed="${!isCustom ? "true" : "false"}"
            ${busy ? "disabled" : ""}
          >All Middle-earth (${stats.totalDiscovered})</button>
          <button
            class="${isCustom ? "active" : ""}"
            data-busy-disable
            data-action="set-pool-mode"
            data-mode="custom"
            aria-pressed="${isCustom ? "true" : "false"}"
            ${busy ? "disabled" : ""}
          >Custom (${settings.enabledThemes.length})</button>
        </div>
      </div>

      ${
        isCustom
          ? `
        <div class="toggle-row highlighted">
          <div class="toggle-copy">
            <span class="toggle-label">Respect system theme with custom lists</span>
            <span class="toggle-desc">When off, both Light &amp; Dark slots rotate together through your mixed playlist.</span>
          </div>
          <label class="switch">
            <input type="checkbox" data-action="toggle-respect-system" aria-label="Respect system theme with custom lists" ${
              settings.respectSystemTheme ? "checked" : ""
            } ${busy ? "disabled" : ""} />
            <span class="slider"></span>
          </label>
        </div>
      `
          : ""
      }

      <div class="pool-toolbar">
        <input id="theme-search" class="search-input" type="search" aria-label="Filter Middle-earth themes" placeholder="Filter themes… (/ to focus)" value="${escapeHtml(
          searchQuery
        )}" />
        <button class="small" data-busy-disable data-action="select-visible" ${
          busy || filteredThemes.length === 0 ? "disabled" : ""
        }>${isFiltered ? "Select Visible" : "Select All"}</button>
        <button class="small" data-busy-disable data-action="clear-visible" ${
          busy || filteredThemes.length === 0 ? "disabled" : ""
        }>${isFiltered ? "Clear Visible" : "Select None"}</button>
      </div>

      <div class="filter-chips" role="group" aria-label="Filter themes by mode">
        ${filterChips
          .map(
            (chip) => `
              <button
                class="chip-btn ${activeFilter === chip.id ? "active" : ""}"
                data-action="set-filter"
                data-filter="${chip.id}"
                aria-pressed="${activeFilter === chip.id ? "true" : "false"}"
              >${chip.label}</button>
            `
          )
          .join("")}
      </div>

      <div class="plugin-groups">
        ${groupsHtml}
      </div>
    </section>

    ${renderUpdatesCard(settings, payload.updates)}

    <div class="hint-footer">
      Select <strong>LotR Theme Rotator</strong> under <strong>Settings &gt; Appearance &gt; Preset</strong>.
      Shortcuts: <kbd>Space</kbd> pause · <kbd>R</kbd>/<kbd>→</kbd> next · <kbd>←</kbd> prev · <kbd>/</kbd> search
    </div>
  `;

  bindEvents();

  // Restore scroll position in .plugin-groups
  const newGroupsEl = root.querySelector<HTMLElement>(".plugin-groups");
  if (newGroupsEl && prevScrollTop > 0) {
    newGroupsEl.scrollTop = prevScrollTop;
  }

  // Restore search input focus & selection
  if (preserveSearchFocus) {
    const newSearch = document.getElementById("theme-search") as HTMLInputElement | null;
    if (newSearch) {
      newSearch.focus();
      if (searchSelStart !== null && searchSelEnd !== null) {
        newSearch.setSelectionRange(searchSelStart, searchSelEnd);
      }
    }
  }
}

function bindEvents(): void {
  const root = document.getElementById("app");
  if (!root || !payload) return;

  root.querySelectorAll<HTMLElement>("[data-action]").forEach((el) => {
    const action = el.dataset.action;

    if (el.tagName === "INPUT" && (el as HTMLInputElement).type === "checkbox") {
      el.addEventListener("change", () => {
        if (!payload) return;
        const checked = (el as HTMLInputElement).checked;
        if (action === "toggle-respect-system") {
          void callTool("app_update_settings", { respectSystemTheme: checked });
        } else if (action === "toggle-calm-chat") {
          void callTool("app_update_settings", { calmChat: checked });
        } else if (action === "toggle-theme") {
          const key = el.dataset.key || "";
          const baseList =
            payload.settings.poolMode === "custom"
              ? new Set(payload.settings.enabledThemes)
              : new Set(payload.themes.map((t) => t.key));
          if (checked) {
            baseList.add(key);
          } else {
            baseList.delete(key);
          }
          void callTool("app_update_settings", {
            poolMode: "custom",
            enabledThemes: Array.from(baseList),
          });
        }
      });
      return;
    }

    el.addEventListener("click", () => {
      if (!payload) return;
      if (action === "toggle-pause") {
        void callTool("app_update_settings", { paused: !payload.settings.paused });
      } else if (action === "rotate-now") {
        void callTool("app_rotate_now", { slot: "both" });
      } else if (action === "rotate-previous") {
        void callTool("app_rotate_previous", {});
      } else if (action === "snooze") {
        void callTool("app_snooze", { minutes: 15 });
      } else if (action === "toggle-pin") {
        const slot = el.dataset.slot || "both";
        const currentlyPinned = el.dataset.pinned === "true";
        void callTool("app_pin_slot", { slot, pinned: !currentlyPinned });
      } else if (action === "rotate-slot") {
        const slot = el.dataset.slot || "both";
        void callTool("app_rotate_now", { slot, force: true });
      } else if (action === "set-interval") {
        const minutes = Number(el.dataset.minutes || 5);
        void callTool("app_update_settings", { intervalMinutes: minutes });
      } else if (action === "set-order") {
        const order = el.dataset.order || "sequential";
        void callTool("app_update_settings", { order });
      } else if (action === "set-pool-mode") {
        const mode = el.dataset.mode || "all";
        if (mode === "custom" && payload.settings.enabledThemes.length === 0) {
          void callTool("app_update_settings", {
            poolMode: "custom",
            enabledThemes: payload.themes.map((t) => t.key),
          });
        } else {
          void callTool("app_update_settings", { poolMode: mode });
        }
      } else if (action === "set-filter") {
        const nextFilter = (el.dataset.filter || "all") as FilterChip;
        if (nextFilter !== activeFilter) {
          activeFilter = nextFilter;
          render();
        }
      } else if (action === "select-visible") {
        const isCustom = payload.settings.poolMode === "custom";
        const enabledSet = new Set(payload.settings.enabledThemes);
        const visible = getFilteredThemes(payload.themes, isCustom, enabledSet);
        const nextSet = isCustom ? new Set(payload.settings.enabledThemes) : new Set<string>();
        for (const t of visible) nextSet.add(t.key);
        void callTool("app_update_settings", {
          poolMode: "custom",
          enabledThemes: Array.from(nextSet),
        });
      } else if (action === "clear-visible") {
        const isCustom = payload.settings.poolMode === "custom";
        const enabledSet = new Set(payload.settings.enabledThemes);
        const visible = getFilteredThemes(payload.themes, isCustom, enabledSet);
        const visibleKeys = new Set(visible.map((t) => t.key));
        const base = isCustom
          ? payload.settings.enabledThemes
          : payload.themes.map((t) => t.key);
        const remaining = base.filter((k) => !visibleKeys.has(k));
        void callTool("app_update_settings", {
          poolMode: "custom",
          enabledThemes: remaining,
        });
      } else if (action === "toggle-favorite") {
        const key = el.dataset.key || "";
        if (!key) return;
        const favs = new Set(payload.settings.favorites || []);
        if (favs.has(key)) {
          favs.delete(key);
        } else {
          favs.add(key);
        }
        void callTool("app_update_settings", { favorites: Array.from(favs) });
      } else if (action === "preview-theme") {
        const key = el.dataset.key || "";
        if (key) {
          void callTool("app_preview_theme", { themeKey: key, slot: "auto" });
        }
      } else if (action === "set-update-interval") {
        const hours = Number(el.dataset.hours ?? 12);
        if (hours === 0 || hours === 12 || hours === 24) {
          void callTool("app_update_settings", { updateCheckIntervalHours: hours });
        }
      } else if (action === "check-updates") {
        void callTool("app_check_updates", { force: true });
      } else if (action === "pull-update") {
        const target = el.dataset.target || "all";
        void callTool("app_pull_update", { target });
      }
    });
  });

  const searchInput = document.getElementById("theme-search") as HTMLInputElement | null;
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      searchQuery = searchInput.value;
      render();
    });
  }

  const intervalInput = document.getElementById("custom-interval-input") as HTMLInputElement | null;
  if (intervalInput) {
    const commitInterval = () => {
      if (!payload) return;
      const val = parseFloat(intervalInput.value);
      if (Number.isFinite(val)) {
        const clamped = Math.max(0.5, Math.min(1440, val));
        if (clamped !== payload.settings.intervalMinutes) {
          void callTool("app_update_settings", { intervalMinutes: clamped });
        }
      }
    };
    intervalInput.addEventListener("change", commitInterval);
    intervalInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        commitInterval();
      }
    });
  }
}

// Keyboard shortcuts (guarded when typing in inputs)
document.addEventListener("keydown", (ev) => {
  if (!payload || ev.metaKey || ev.ctrlKey || ev.altKey) return;
  const target = ev.target as HTMLElement | null;
  const tag = target?.tagName;
  const isTyping =
    tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || Boolean(target?.isContentEditable);

  if (ev.key === "Escape") {
    if (target && target.id === "custom-interval-input") {
      ev.preventDefault();
      target.blur();
      return;
    }
    if (searchQuery || activeFilter !== "all") {
      ev.preventDefault();
      searchQuery = "";
      activeFilter = "all";
      render();
    } else if (target && target.id === "theme-search") {
      target.blur();
    }
    return;
  }

  if (isTyping) return;

  if (ev.key === "/") {
    const searchEl = document.getElementById("theme-search") as HTMLInputElement | null;
    if (searchEl) {
      ev.preventDefault();
      searchEl.focus();
      searchEl.select();
    }
  } else if (ev.key === " ") {
    const isInteractive =
      tag === "BUTTON" ||
      tag === "A" ||
      Boolean(target?.closest('button, a, [role="button"]'));
    if (isInteractive) return;
    ev.preventDefault();
    void callTool("app_update_settings", { paused: !payload.settings.paused });
  } else if (ev.key === "r" || ev.key === "R" || ev.key === "ArrowRight") {
    ev.preventDefault();
    void callTool("app_rotate_now", { slot: "both" });
  } else if (ev.key === "ArrowLeft") {
    if (payload.state.canGoBack) {
      ev.preventDefault();
      void callTool("app_rotate_previous", {});
    }
  }
});

// Sync with external/agent changes on focus/visibility and lightweight 10s check when visible
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") {
    void refreshStateSilently();
  }
});

window.addEventListener("focus", () => {
  void refreshStateSilently();
});

const syncTimerId = window.setInterval(() => {
  if (document.visibilityState === "visible") {
    void refreshStateSilently();
  }
}, 10000);

// Live 1-second countdown ticker & automatic refresh when timer expires
const tickTimerId = window.setInterval(() => {
  updateLiveCountdownDom();
  if (payload && !payload.settings.paused && payload.state.nextRotationEpoch) {
    const nowSec = Date.now() / 1000 + clockOffsetSec;
    if (nowSec >= payload.state.nextRotationEpoch + 1.5 && !autoRefreshPending && !busy) {
      autoRefreshPending = true;
      void refreshStateSilently();
    }
  }
}, 1000);

window.addEventListener("pagehide", () => {
  window.clearInterval(syncTimerId);
  window.clearInterval(tickTimerId);
});

// Register MCP App handlers BEFORE connect()
app.ontoolinput = () => {
  if (!payload) render();
};

app.ontoolresult = (result) => {
  if (result && result.structuredContent) {
    ingestPayload(result.structuredContent, true);
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx?.theme) {
    hostTheme = ctx.theme === "light" ? "light" : "dark";
  }
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  syncUiTheme();
};

async function init(): Promise<void> {
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) {
    hostTheme = ctx.theme === "light" ? "light" : "dark";
  }
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  syncUiTheme();

  // If ontoolresult hasn't already populated payload, fetch it directly.
  if (!payload) {
    void callTool("app_get_state");
  }
}

void init();
