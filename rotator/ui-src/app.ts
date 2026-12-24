import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

interface ThemeSummary {
  key: string;
  pluginDir: string;
  pluginName: string;
  id: string;
  label: string;
  mode: "dark" | "light";
  isLotr: boolean;
  hasWallpapers: boolean;
  swatches: [string, string, string];
}

interface SlotRecord {
  key: string;
  id: string;
  label: string;
  pluginDir: string;
  pluginName: string;
  mode: "dark" | "light";
  swatches?: [string, string, string];
}

interface RotatorSettings {
  intervalMinutes: number;
  paused: boolean;
  order: "sequential" | "shuffle";
  poolMode: "all" | "custom";
  enabledThemes: string[];
  respectSystemTheme: boolean;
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
  };
  themes: ThemeSummary[];
  stats: {
    totalDiscovered: number;
    totalDark: number;
    totalLight: number;
    eligibleDark: number;
    eligibleLight: number;
    linkedMode: boolean;
  };
  serverTimeEpoch: number;
}

const PRESET_INTERVALS = [1, 5, 15, 30, 60];

let payload: RotatorPayload | null = null;
let searchQuery = "";
let busy = false;
let errorText: string | null = null;
let clockOffsetSec = 0;
let autoRefreshPending = false;

const app = new App({ name: "LotR Theme Rotator", version: "1.0.0" }, {});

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

function ingestPayload(raw: unknown): void {
  if (!raw || typeof raw !== "object") return;
  const candidate = raw as RotatorPayload;
  if (!candidate.settings || !candidate.state || !Array.isArray(candidate.themes)) {
    return;
  }
  payload = candidate;
  if (typeof candidate.serverTimeEpoch === "number") {
    clockOffsetSec = candidate.serverTimeEpoch - Date.now() / 1000;
  }
  errorText = null;
  autoRefreshPending = false;
  render();
}

async function callTool(name: string, args: Record<string, unknown> = {}): Promise<void> {
  if (busy) return;
  busy = true;
  errorText = null;
  updateBusyState();
  try {
    const res = await app.callServerTool({ name, arguments: args });
    if (res && res.isError) {
      const msg = Array.isArray(res.content) && res.content[0] && "text" in res.content[0]
        ? String(res.content[0].text)
        : "Action failed";
      errorText = msg;
    } else if (res && res.structuredContent) {
      ingestPayload(res.structuredContent);
    }
  } catch (err) {
    errorText = err instanceof Error ? err.message : String(err);
  } finally {
    busy = false;
    render();
  }
}

function updateBusyState(): void {
  const buttons = document.querySelectorAll<HTMLButtonElement>("button[data-busy-disable]");
  buttons.forEach((btn) => {
    btn.disabled = busy;
  });
}

function renderSwatches(swatches?: [string, string, string]): string {
  const colors = swatches && swatches.length === 3 ? swatches : ["#1e1e24", "#d9a441", "#e5e7eb"];
  return `<span class="swatches">${colors
    .map((c) => `<span class="swatch" style="background:${escapeHtml(c)}"></span>`)
    .join("")}</span>`;
}

function renderSlotCard(mode: "dark" | "light", slot: SlotRecord | null, linked: boolean): string {
  const title = mode === "dark" ? "Dark Slot" : "Light Slot";
  const label = slot ? escapeHtml(slot.label) : "None";
  const plugin = slot ? escapeHtml(slot.pluginName) : "No eligible theme";
  const linkedTag = linked ? ` · Linked` : "";
  return `
    <div class="slot-box">
      <div class="slot-info">
        <div class="slot-tag">${title}${linkedTag}</div>
        <div class="slot-name" title="${label}">${label}</div>
        <div class="slot-plugin" title="${plugin}">${plugin}</div>
      </div>
      <div class="slot-right">
        ${renderSwatches(slot?.swatches)}
        <button class="ghost small" data-busy-disable data-action="rotate-slot" data-slot="${mode}" title="Rotate ${title}" ${busy ? "disabled" : ""}>↻</button>
      </div>
    </div>
  `;
}

function render(): void {
  const root = document.getElementById("app");
  if (!root) return;

  if (!payload) {
    root.innerHTML = `<div class="loading-state">Loading LotR Theme Rotator…</div>`;
    return;
  }

  const { settings, state, themes, stats } = payload;
  const enabledSet = new Set(settings.enabledThemes);
  const isCustom = settings.poolMode === "custom";
  const activeKeys = new Set<string>();
  if (state.dark?.key) activeKeys.add(state.dark.key);
  if (state.light?.key) activeKeys.add(state.light.key);

  const q = searchQuery.trim().toLowerCase();
  const filteredThemes = q
    ? themes.filter(
        (t) =>
          t.label.toLowerCase().includes(q) ||
          t.pluginName.toLowerCase().includes(q) ||
          t.mode.includes(q)
      )
    : themes;

  // Group filtered themes by pluginName
  const groups = new Map<string, ThemeSummary[]>();
  for (const t of filteredThemes) {
    const list = groups.get(t.pluginName) || [];
    list.push(t);
    groups.set(t.pluginName, list);
  }

  const groupsHtml =
    groups.size === 0
      ? `<div class="empty-state">${
          themes.length === 0
            ? "No Middle-earth theme plugins installed yet."
            : "No themes match your filter."
        }</div>`
      : Array.from(groups.entries())
          .map(([pluginName, items]) => {
            const rows = items
              .map((t) => {
                const checked = !isCustom || enabledSet.has(t.key);
                const isActive = activeKeys.has(t.key);
                const dimmed = isCustom && !checked;
                return `
                  <div class="theme-row ${isActive ? "is-active" : ""} ${dimmed ? "dimmed" : ""}">
                    <label class="theme-left">
                      <input type="checkbox" data-action="toggle-theme" data-key="${escapeHtml(t.key)}" ${
                  checked ? "checked" : ""
                } ${busy ? "disabled" : ""} />
                      <span class="theme-name" title="${escapeHtml(t.label)}">${escapeHtml(t.label)}</span>
                      <span class="mode-badge ${t.mode}">${t.mode === "dark" ? "Dark" : "Light"}</span>
                    </label>
                    <div class="theme-right">
                      ${renderSwatches(t.swatches)}
                      <button class="small" data-busy-disable data-action="preview-theme" data-key="${escapeHtml(t.key)}" ${
                  busy ? "disabled" : ""
                }>Apply</button>
                    </div>
                  </div>
                `;
              })
              .join("");

            return `
              <div class="plugin-group">
                <div class="plugin-group-header">
                  <span>${escapeHtml(pluginName)}</span>
                  <span>${items.length}</span>
                </div>
                ${rows}
              </div>
            `;
          })
          .join("");

  const activeInputEl = document.activeElement as HTMLInputElement | null;
  const preserveSearchFocus = activeInputEl?.id === "theme-search";
  const searchSelStart = preserveSearchFocus ? activeInputEl?.selectionStart ?? null : null;
  const searchSelEnd = preserveSearchFocus ? activeInputEl?.selectionEnd ?? null : null;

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
        <button data-busy-disable data-action="toggle-pause" ${busy ? "disabled" : ""}>
          ${settings.paused ? "▶ Resume" : "⏸ Pause"}
        </button>
        <button class="primary" data-busy-disable data-action="rotate-now" ${busy ? "disabled" : ""}>
          ↻ Rotate Now
        </button>
      </div>
    </header>

    ${errorText ? `<div class="error-banner">${escapeHtml(errorText)}</div>` : ""}

    <section class="card">
      <div class="card-header">
        <h2 class="card-title">Active Slots</h2>
        <span class="card-meta">${
          stats.linkedMode
            ? `Linked mixed pool (${stats.eligibleDark})`
            : `${stats.eligibleDark} dark · ${stats.eligibleLight} light in pool`
        }</span>
      </div>
      <div class="slots-grid">
        ${renderSlotCard("dark", state.dark, stats.linkedMode)}
        ${renderSlotCard("light", state.light, stats.linkedMode)}
      </div>
    </section>

    <section class="card">
      <div class="card-header">
        <h2 class="card-title">Schedule &amp; Order</h2>
      </div>
      <div class="controls-row">
        <div class="preset-group">
          ${PRESET_INTERVALS.map(
            (m) => `
              <button class="preset-btn small ${
                settings.intervalMinutes === m ? "active" : ""
              }" data-busy-disable data-action="set-interval" data-minutes="${m}" ${
              busy ? "disabled" : ""
            }>${m}m</button>
            `
          ).join("")}
          <label class="custom-interval" title="Custom interval in minutes (0.5–1440)">
            <input id="custom-interval-input" type="number" min="0.5" max="1440" step="0.5" value="${
              settings.intervalMinutes
            }" />
            <span>min</span>
          </label>
        </div>

        <div class="segmented" role="group" aria-label="Rotation order">
          <button class="${settings.order === "sequential" ? "active" : ""}" data-busy-disable data-action="set-order" data-order="sequential" ${
    busy ? "disabled" : ""
  }>Sequential</button>
          <button class="${settings.order === "shuffle" ? "active" : ""}" data-busy-disable data-action="set-order" data-order="shuffle" ${
    busy ? "disabled" : ""
  }>Shuffle</button>
        </div>
      </div>
    </section>

    <section class="card">
      <div class="card-header">
        <h2 class="card-title">Theme Pool</h2>
        <div class="segmented" role="group" aria-label="Theme pool mode">
          <button class="${!isCustom ? "active" : ""}" data-busy-disable data-action="set-pool-mode" data-mode="all" ${
    busy ? "disabled" : ""
  }>All Middle-earth (${stats.totalDiscovered})</button>
          <button class="${isCustom ? "active" : ""}" data-busy-disable data-action="set-pool-mode" data-mode="custom" ${
    busy ? "disabled" : ""
  }>Custom (${settings.enabledThemes.length})</button>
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
            <input type="checkbox" data-action="toggle-respect-system" ${
              settings.respectSystemTheme ? "checked" : ""
            } ${busy ? "disabled" : ""} />
            <span class="slider"></span>
          </label>
        </div>
      `
          : ""
      }

      <div class="pool-toolbar">
        <input id="theme-search" class="search-input" type="search" placeholder="Filter Middle-earth themes…" value="${escapeHtml(
          searchQuery
        )}" />
        <button class="small" data-busy-disable data-action="select-all" ${busy ? "disabled" : ""}>Select All</button>
        <button class="small" data-busy-disable data-action="select-none" ${busy ? "disabled" : ""}>Select None</button>
      </div>

      <div class="plugin-groups">
        ${groupsHtml}
      </div>
    </section>

    <div class="hint-footer">
      Select <strong>LotR Theme Rotator</strong> under <strong>Settings &gt; Appearance &gt; Preset</strong> to display rotated themes.
    </div>
  `;

  bindEvents();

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
      } else if (action === "rotate-slot") {
        const slot = el.dataset.slot || "both";
        void callTool("app_rotate_now", { slot });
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
      } else if (action === "select-all") {
        void callTool("app_update_settings", {
          poolMode: "custom",
          enabledThemes: payload.themes.map((t) => t.key),
        });
      } else if (action === "select-none") {
        void callTool("app_update_settings", {
          poolMode: "custom",
          enabledThemes: [],
        });
      } else if (action === "preview-theme") {
        const key = el.dataset.key || "";
        if (key) {
          void callTool("app_preview_theme", { themeKey: key, slot: "auto" });
        }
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

// Live 1-second countdown ticker & automatic refresh when timer expires
setInterval(() => {
  const el = document.getElementById("countdown-text");
  if (el) {
    el.textContent = formatCountdown();
  }
  if (payload && !payload.settings.paused && payload.state.nextRotationEpoch) {
    const nowSec = Date.now() / 1000 + clockOffsetSec;
    if (nowSec >= payload.state.nextRotationEpoch + 2 && !autoRefreshPending && !busy) {
      autoRefreshPending = true;
      void callTool("app_get_state");
    }
  }
}, 1000);

// Register MCP App handlers BEFORE connect()
app.ontoolinput = () => {
  if (!payload) render();
};

app.ontoolresult = (result) => {
  if (result && result.structuredContent) {
    ingestPayload(result.structuredContent);
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function init(): Promise<void> {
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);

  // If ontoolresult hasn't already populated payload, fetch it directly.
  if (!payload) {
    void callTool("app_get_state");
  }
}

void init();
