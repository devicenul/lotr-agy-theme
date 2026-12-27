#!/usr/bin/env python3
"""
Zero-dependency Python 3 MCP server for LotR Theme Rotator (lotr-theme-rotator).

Speaks MCP JSON-RPC 2.0 over stdio (newline-delimited JSON), serves the
LotR Theme Rotator MCP App UI at ui://theme-rotator/app.html, discovers installed
Antigravity theme plugins, and rotates rotator-dark.json / rotator-light.json
(with synced local wallpaper assets) on a background timer.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

_SERVER_DIR = str(Path(__file__).resolve().parent)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)
import updater as plugin_updater  # noqa: E402

SERVER_NAME = "lotr-theme-rotator"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
APP_URI = "ui://theme-rotator/app.html"
APP_MIME = "text/html;profile=mcp-app"
ROTATOR_LABEL = "LotR Theme Rotator"
WALLPAPER_SURFACES = ("home", "chat", "chatColumn")
MAX_HISTORY = 20
VALID_ORDERS = ("sequential", "shuffle", "circadian", "journey")
VALID_UPDATE_INTERVAL_HOURS = (0, 12, 24)

SETTINGS_SCHEMA_VERSION = 1
STATE_SCHEMA_VERSION = 1


def _load_plugin_version() -> str:
    manifest_path = Path(__file__).resolve().parent.parent / "plugin.json"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        version = str(data.get("version") or "").strip()
        return version or "1.0.0"
    except Exception:
        return "1.0.0"


SERVER_VERSION = _load_plugin_version()

LOTR_PLUGIN_DIRS = {
    "lotr-themes",
    "mordor-plains",
    "the-shire",
    "rivendell",
    "minas-tirith",
    "lothlorien",
    "moria",
    "grey-havens",
    "isengard",
    "hobbit-hole",
    "edoras",
    "edoras-theme",
    "argonath",
    "argonath-theme",
}

# Canonical realm slug -> display name
REALM_DISPLAY_NAMES: dict[str, str] = {
    "hobbit-hole": "Bag End",
    "shire": "The Shire",
    "rivendell": "Rivendell",
    "moria": "Mines of Moria",
    "lothlorien": "Lothlórien",
    "argonath": "The Argonath",
    "edoras": "Edoras",
    "isengard": "Isengard",
    "minas-tirith": "Minas Tirith",
    "mordor": "Plains of Mordor",
    "grey-havens": "Grey Havens",
}

REALM_ALIASES: dict[str, str] = {
    "hobbit-hole": "hobbit-hole",
    "bag-end": "hobbit-hole",
    "shire": "shire",
    "the-shire": "shire",
    "rivendell": "rivendell",
    "moria": "moria",
    "mines-of-moria": "moria",
    "lothlorien": "lothlorien",
    "argonath": "argonath",
    "argonath-theme": "argonath",
    "the-argonath": "argonath",
    "edoras": "edoras",
    "edoras-theme": "edoras",
    "meduseld": "edoras",
    "rohan": "edoras",
    "isengard": "isengard",
    "minas-tirith": "minas-tirith",
    "mordor": "mordor",
    "mordor-plains": "mordor",
    "grey-havens": "grey-havens",
}

# Fellowship Narrative Route
JOURNEY_ORDER: tuple[str, ...] = (
    "hobbit-hole",
    "shire",
    "rivendell",
    "moria",
    "lothlorien",
    "argonath",
    "edoras",
    "isengard",
    "minas-tirith",
    "mordor",
    "grey-havens",
)

# Circadian (Time-of-Day) windows: (start_hour_inclusive, end_hour_exclusive, name, realms, preferred_mode)
CIRCADIAN_WINDOWS: tuple[tuple[int, int, str, tuple[str, ...], str], ...] = (
    (5, 7, "Dawn", ("grey-havens", "shire"), "light"),
    (7, 11, "Morning", ("shire", "hobbit-hole", "edoras"), "light"),
    (11, 14, "Midday", ("minas-tirith", "edoras", "argonath", "isengard"), "light"),
    (14, 18, "Afternoon", ("rivendell", "lothlorien", "argonath"), "light"),
    (18, 20, "Twilight", ("rivendell", "lothlorien", "argonath", "grey-havens"), "dark"),
    (20, 23, "Night", ("hobbit-hole", "shire", "edoras", "minas-tirith"), "dark"),
    (23, 24, "Deep Night", ("moria", "isengard", "mordor"), "dark"),
    (0, 5, "Deep Night", ("moria", "isengard", "mordor"), "dark"),
)

DEFAULT_SETTINGS: dict[str, Any] = {
    "schemaVersion": SETTINGS_SCHEMA_VERSION,
    "intervalMinutes": 5,
    "paused": False,
    "order": "sequential",
    "poolMode": "all",
    "enabledThemes": [],
    "respectSystemTheme": True,
    "calmChat": False,
    "favorites": [],
    "updateCheckIntervalHours": 12,
}


def _migrate_settings_v0_to_v1(data: dict[str, Any]) -> dict[str, Any]:
    out = dict(data)
    out.setdefault("updateCheckIntervalHours", 12)
    return out


def _migrate_state_v0_to_v1(data: dict[str, Any]) -> dict[str, Any]:
    out = dict(data)
    out.setdefault("history", [])
    out.setdefault("pinnedSlots", {"dark": False, "light": False})
    return out


SETTINGS_MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {
    0: _migrate_settings_v0_to_v1,
}

STATE_MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {
    0: _migrate_state_v0_to_v1,
}


def migrate_config_dict(
    data: dict[str, Any],
    current_version: int,
    migrations: dict[int, Callable[[dict[str, Any]], dict[str, Any]]],
    backup_path: Path | None,
) -> tuple[dict[str, Any], bool]:
    """Migrate a config/state dict to `current_version`.

    - Reads `data.get("schemaVersion", 0)`.
    - If `ver < current_version`: writes `<file>.v<ver>.bak` (when `backup_path` exists),
      applies `migrations[v]` sequentially from `ver` up to `current_version - 1`,
      stamps `"schemaVersion": current_version`, and returns `(migrated, True)`.
    - If `ver > current_version`: preserves all unknown keys untouched without clobbering
      (forward-compatible downgrade safety) and returns `(copy, False)`.
    """
    result = dict(data)
    raw_ver = result.get("schemaVersion", 0)
    if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) and raw_ver >= 0:
        ver = raw_ver
    else:
        ver = 0

    if ver > current_version:
        return result, False
    if ver == current_version:
        return result, False

    if backup_path is not None and backup_path.is_file():
        bak = backup_path.parent / f"{backup_path.name}.v{ver}.bak"
        try:
            shutil.copy2(backup_path, bak)
        except OSError as exc:
            print(
                f"[{SERVER_NAME}] Warning: failed to write migration backup {bak}: {exc}",
                file=sys.stderr,
            )

    for v in range(ver, current_version):
        step = migrations.get(v)
        if step is not None:
            result = step(dict(result))

    result["schemaVersion"] = current_version
    return result, True


def utc_iso(ts: float | None = None) -> str:
    if ts is None:
        ts = time.time()
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_semver(version: Any) -> tuple[int, int, int]:
    """Parse a semver string into a comparable 3-tuple."""
    raw = str(version or "").strip().lstrip("vV")
    match = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", raw)
    if not match:
        return (0, 0, 0)
    return (
        int(match.group(1) or 0),
        int(match.group(2) or 0),
        int(match.group(3) or 0),
    )


def infer_realm_slug(theme_id: str, plugin_dir: str = "") -> str:
    """Derive a canonical realm slug from a theme id or plugin directory name."""
    base = re.sub(r"-(dark|light)$", "", theme_id.strip().lower())
    if base in REALM_ALIASES:
        return REALM_ALIASES[base]
    pdir = plugin_dir.strip().lower()
    if pdir in REALM_ALIASES:
        return REALM_ALIASES[pdir]
    return base or pdir or "other"


def current_circadian_window(hour: int | None = None) -> tuple[str, tuple[str, ...], str]:
    """Return (window_name, realm_slugs, preferred_mode) for the given local hour (0-23)."""
    if hour is None:
        hour = dt.datetime.now().hour
    hour = int(hour) % 24
    for start_h, end_h, name, realms, pref_mode in CIRCADIAN_WINDOWS:
        if start_h <= hour < end_h:
            return name, realms, pref_mode
    return "Deep Night", ("moria", "isengard", "mordor"), "dark"


def strip_jsonc(text: str) -> str:
    """Strip // and /* */ comments and trailing commas from JSONC safely."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    escape = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\n", "\r"):
                i += 1
            continue

        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue

        out.append(ch)
        i += 1

    no_comments = "".join(out)

    # Remove trailing commas before } or ] outside strings.
    cleaned: list[str] = []
    i = 0
    n = len(no_comments)
    in_string = False
    escape = False
    while i < n:
        ch = no_comments[i]
        if in_string:
            cleaned.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            cleaned.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and no_comments[j] in (" ", "\t", "\r", "\n"):
                j += 1
            if j < n and no_comments[j] in ("}", "]"):
                i += 1
                continue
        cleaned.append(ch)
        i += 1

    return "".join(cleaned)


def parse_jsonc_file(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(strip_jsonc(raw))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        print(f"[{SERVER_NAME}] Failed to parse {path}: {exc}", file=sys.stderr)
        return None


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _dedupe_str_list(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in items:
        if isinstance(item, str) and item and item not in seen:
            seen.add(item)
            cleaned.append(item)
    return cleaned


def sanitize_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    s = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return s

    # Preserve unknown keys (forward-compatible downgrade safety) and future schemaVersion
    for k, v in raw.items():
        if k not in DEFAULT_SETTINGS:
            s[k] = v

    raw_ver = raw.get("schemaVersion")
    if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) and raw_ver >= 0:
        s["schemaVersion"] = raw_ver

    if "intervalMinutes" in raw:
        try:
            val = float(raw["intervalMinutes"])
            val = max(0.5, min(1440.0, val))
            s["intervalMinutes"] = int(val) if val.is_integer() else round(val, 2)
        except (TypeError, ValueError):
            pass

    if "paused" in raw and isinstance(raw["paused"], bool):
        s["paused"] = raw["paused"]

    if raw.get("order") in VALID_ORDERS:
        s["order"] = raw["order"]

    if raw.get("poolMode") in ("all", "custom"):
        s["poolMode"] = raw["poolMode"]

    if "enabledThemes" in raw:
        s["enabledThemes"] = _dedupe_str_list(raw["enabledThemes"])

    if "respectSystemTheme" in raw and isinstance(raw["respectSystemTheme"], bool):
        s["respectSystemTheme"] = raw["respectSystemTheme"]

    if "calmChat" in raw and isinstance(raw["calmChat"], bool):
        s["calmChat"] = raw["calmChat"]

    if "favorites" in raw:
        s["favorites"] = _dedupe_str_list(raw["favorites"])

    if "updateCheckIntervalHours" in raw:
        raw_hours = raw["updateCheckIntervalHours"]
        if (
            isinstance(raw_hours, int)
            and not isinstance(raw_hours, bool)
            and raw_hours in VALID_UPDATE_INTERVAL_HOURS
        ):
            s["updateCheckIntervalHours"] = raw_hours

    return s


class ThemeRotatorEngine:
    def __init__(
        self,
        plugin_root: Path,
        data_dir: Path,
        *,
        update_cache_path: Path | None = None,
    ) -> None:
        self.plugin_root = plugin_root.resolve()
        self.plugins_root = self.plugin_root.parent
        self.data_dir = data_dir.resolve()
        self.settings_path = self.data_dir / "settings.json"
        self.state_path = self.data_dir / "state.json"
        self.themes_dir = self.plugin_root / "themes"
        self.assets_dir = self.plugin_root / "assets"
        self.lock = threading.RLock()
        self._cond = threading.Condition(self.lock)
        self._stopped = False
        self._timer_thread: threading.Thread | None = None
        self._update_check_lock = threading.Lock()
        self._update_check_in_flight = False

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.themes_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)

        self.updater = plugin_updater.PluginUpdater(
            plugins_dir=self.plugins_root,
            cache_path=update_cache_path,
        )

        self.settings: dict[str, Any] = self._load_settings()
        self.state: dict[str, Any] = self._load_state()
        self._startup_sync()

    def _load_settings(self) -> dict[str, Any]:
        if self.settings_path.is_file():
            raw = parse_jsonc_file(self.settings_path)
            if isinstance(raw, dict):
                migrated, did_migrate = migrate_config_dict(
                    raw,
                    SETTINGS_SCHEMA_VERSION,
                    SETTINGS_MIGRATIONS,
                    self.settings_path,
                )
                settings = sanitize_settings(migrated)
                if did_migrate:
                    atomic_write_json(self.settings_path, settings)
                return settings
            return sanitize_settings(None)
        settings = dict(DEFAULT_SETTINGS)
        atomic_write_json(self.settings_path, settings)
        return settings

    def _load_state(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "schemaVersion": STATE_SCHEMA_VERSION,
            "dark": None,
            "light": None,
            "lastRotatedAt": None,
            "nextRotationAt": None,
            "nextRotationEpoch": None,
            "stepCounter": 0,
            "shuffleQueues": {"dark": [], "light": [], "linked": []},
            "history": [],
            "pinnedSlots": {"dark": False, "light": False},
            "linkedMode": False,
            "paused": False,
        }
        did_migrate = False
        if self.state_path.is_file():
            raw = parse_jsonc_file(self.state_path)
            if isinstance(raw, dict):
                migrated, did_migrate = migrate_config_dict(
                    raw,
                    STATE_SCHEMA_VERSION,
                    STATE_MIGRATIONS,
                    self.state_path,
                )
                base.update(migrated)
        if not isinstance(base.get("stepCounter"), int):
            base["stepCounter"] = 0
        sq = base.get("shuffleQueues")
        if not isinstance(sq, dict):
            sq = {}
        base["shuffleQueues"] = {
            bucket: [k for k in sq.get(bucket, []) if isinstance(k, str)]
            for bucket in ("dark", "light", "linked")
        }
        raw_history = base.get("history")
        if not isinstance(raw_history, list):
            raw_history = []
        cleaned_history: list[dict[str, Any]] = []
        for entry in raw_history[-MAX_HISTORY:]:
            if isinstance(entry, dict) and (entry.get("dark") or entry.get("light")):
                cleaned_history.append(
                    {
                        "dark": entry.get("dark") if isinstance(entry.get("dark"), str) else None,
                        "light": entry.get("light") if isinstance(entry.get("light"), str) else None,
                        "at": entry.get("at") if isinstance(entry.get("at"), str) else None,
                    }
                )
        base["history"] = cleaned_history

        raw_pinned = base.get("pinnedSlots")
        if not isinstance(raw_pinned, dict):
            raw_pinned = {}
        base["pinnedSlots"] = {
            "dark": bool(raw_pinned.get("dark", False)),
            "light": bool(raw_pinned.get("light", False)),
        }
        base["linkedMode"] = self._is_linked_mode()
        base["paused"] = bool(self.settings.get("paused", False))
        if did_migrate:
            atomic_write_json(self.state_path, base)
        return base

    def _save_settings(self) -> None:
        atomic_write_json(self.settings_path, self.settings)

    def _save_state(self) -> None:
        self.state["linkedMode"] = self._is_linked_mode()
        self.state["paused"] = bool(self.settings.get("paused", False))
        atomic_write_json(self.state_path, self.state)

    def discover_themes(self) -> list[dict[str, Any]]:
        """Scan sibling plugin directories under plugins_root for themes/*.json.

        Deduplication precedence is deterministic:
        1. Standalone realm plugins override the unified `lotr-themes` bundle.
        2. Among plugins with the same precedence, higher semver wins.
        3. Tie-breaker: directory name ascending.
        """
        discovered: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        if not self.plugins_root.is_dir():
            return discovered

        # Collect candidate plugin entries first so we can sort by deterministic precedence.
        candidates: list[tuple[int, tuple[int, int, int], str, Path, Path, dict[str, Any], str]] = []
        for entry in self.plugins_root.iterdir():
            if (
                entry.name.startswith(".")
                or ".new." in entry.name
                or ".bak." in entry.name
            ):
                continue
            if not entry.is_dir():
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if resolved == self.plugin_root or entry.name == SERVER_NAME:
                continue

            themes_subdir = entry / "themes"
            if not themes_subdir.is_dir():
                continue

            plugin_manifest = parse_jsonc_file(entry / "plugin.json") or {}
            if plugin_manifest.get("name") == SERVER_NAME:
                continue

            plugin_name = str(
                plugin_manifest.get("displayName")
                or plugin_manifest.get("name")
                or entry.name
            )
            manifest_name = str(plugin_manifest.get("name") or "").strip().lower()
            lower_name = plugin_name.lower()
            is_lotr = (
                entry.name.lower() in LOTR_PLUGIN_DIRS
                or manifest_name in LOTR_PLUGIN_DIRS
                or "middle-earth" in lower_name
                or "lotr" in lower_name
            )
            if not is_lotr:
                continue

            is_bundle = 1 if (entry.name.lower() == "lotr-themes" or manifest_name == "lotr-themes") else 0
            semver = parse_semver(plugin_manifest.get("version"))
            candidates.append(
                (
                    is_bundle,
                    (-semver[0], -semver[1], -semver[2]),
                    entry.name.lower(),
                    entry,
                    resolved,
                    plugin_manifest,
                    plugin_name,
                )
            )

        candidates.sort(key=lambda item: (item[0], item[1], item[2]))

        for _is_bundle, _neg_ver, _lower_dir, entry, resolved, _manifest, plugin_name in candidates:
            themes_subdir = entry / "themes"
            for tf in sorted(themes_subdir.glob("*.json"), key=lambda p: p.name.lower()):
                data = parse_jsonc_file(tf)
                if not data:
                    continue
                theme_id = str(data.get("id") or tf.stem).strip() or tf.stem
                raw_mode = str(data.get("mode") or "dark").strip().lower()
                mode = "light" if raw_mode == "light" else "dark"
                dedupe_key = f"{theme_id.lower()}::{mode}"
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)
                key = f"{entry.name}/{theme_id}"

                label = str(data.get("label") or theme_id).strip() or theme_id
                realm_slug = infer_realm_slug(theme_id, entry.name)
                realm_name = REALM_DISPLAY_NAMES.get(realm_slug, plugin_name)

                seeds = data.get("seeds") if isinstance(data.get("seeds"), dict) else {}
                syntax = data.get("syntax") if isinstance(data.get("syntax"), dict) else {}
                wallpapers = (
                    data.get("wallpapers") if isinstance(data.get("wallpapers"), dict) else {}
                )

                default_bg = "#f5f5f5" if mode == "light" else "#121216"
                default_sidebar = "#eae7df" if mode == "light" else "#181920"
                default_fg = "#1c1c1e" if mode == "light" else "#e8e8ec"
                default_primary = "#3b82f6"

                bg_color = str(seeds.get("background") or default_bg)
                sidebar_color = str(
                    seeds.get("sidebar")
                    or seeds.get("card")
                    or seeds.get("surface")
                    or default_sidebar
                )
                primary_color = str(seeds.get("primary") or default_primary)
                fg_color = str(seeds.get("foreground") or default_fg)

                swatches = [bg_color, primary_color, fg_color]
                preview_colors = {
                    "sidebar": sidebar_color,
                    "background": bg_color,
                    "primary": primary_color,
                    "foreground": fg_color,
                }

                discovered.append(
                    {
                        "key": key,
                        "pluginDir": entry.name,
                        "pluginName": plugin_name,
                        "realmSlug": realm_slug,
                        "realmName": realm_name,
                        "id": theme_id,
                        "label": label,
                        "mode": mode,
                        "isLotr": True,
                        "hasWallpapers": bool(wallpapers),
                        "swatches": swatches,
                        "previewColors": preview_colors,
                        "seeds": seeds,
                        "syntax": syntax,
                        "wallpapers": wallpapers,
                        "sourceDir": resolved,
                    }
                )

        # Consistent sorting by Realm (Fellowship order, then alphabetical) regardless of install method
        journey_idx = {slug: i for i, slug in enumerate(JOURNEY_ORDER)}
        discovered.sort(
            key=lambda t: (
                journey_idx.get(t["realmSlug"], len(JOURNEY_ORDER)),
                t["realmName"].lower(),
                0 if t["mode"] == "dark" else 1,
                t["label"].lower(),
            )
        )
        return discovered

    def _theme_summary(self, theme: dict[str, Any]) -> dict[str, Any]:
        return {
            "key": theme["key"],
            "pluginDir": theme["pluginDir"],
            "pluginName": theme["pluginName"],
            "realmSlug": theme["realmSlug"],
            "realmName": theme["realmName"],
            "id": theme["id"],
            "label": theme["label"],
            "mode": theme["mode"],
            "isLotr": theme["isLotr"],
            "hasWallpapers": theme["hasWallpapers"],
            "swatches": theme["swatches"],
            "previewColors": theme["previewColors"],
        }

    def _slot_record(self, theme: dict[str, Any]) -> dict[str, Any]:
        theme_id = str(theme["id"])
        mode = str(theme["mode"])
        if re.search(r"-(dark|light)$", theme_id, re.IGNORECASE):
            variant_id = theme_id
        else:
            variant_id = f"{theme['realmSlug']}-{mode}"
        return {
            "key": theme["key"],
            "id": theme_id,
            "variantId": variant_id,
            "label": theme["label"],
            "pluginDir": theme["pluginDir"],
            "pluginName": theme["pluginName"],
            "realmSlug": theme["realmSlug"],
            "realmName": theme["realmName"],
            "mode": mode,
            "swatches": theme["swatches"],
            "previewColors": theme["previewColors"],
        }

    def _is_linked_mode(self) -> bool:
        return (
            self.settings["poolMode"] == "custom"
            and not self.settings["respectSystemTheme"]
        )

    def _reconcile_key_list(
        self, raw_keys: list[str], themes: list[dict[str, Any]]
    ) -> list[str]:
        if not themes or not raw_keys:
            return list(raw_keys)
        by_key = {t["key"]: t["key"] for t in themes}
        by_id = {t["id"].lower(): t["key"] for t in themes}
        reconciled: list[str] = []
        seen: set[str] = set()
        for raw_key in raw_keys:
            resolved: str | None = None
            if raw_key in by_key:
                resolved = raw_key
            else:
                theme_id = raw_key.split("/", 1)[-1].lower()
                if theme_id in by_id:
                    resolved = by_id[theme_id]
            if resolved and resolved not in seen:
                seen.add(resolved)
                reconciled.append(resolved)
        return reconciled

    def _reconcile_enabled_themes(self, themes: list[dict[str, Any]]) -> bool:
        """Migrate stale <old-plugin>/<id> keys to current discovered keys and drop dead/non-LOTR keys."""
        if not themes:
            return False
        changed = False
        if self.settings.get("enabledThemes"):
            reconciled = self._reconcile_key_list(self.settings["enabledThemes"], themes)
            if reconciled != self.settings["enabledThemes"]:
                self.settings["enabledThemes"] = reconciled
                changed = True
        if self.settings.get("favorites"):
            reconciled_favs = self._reconcile_key_list(self.settings["favorites"], themes)
            if reconciled_favs != self.settings["favorites"]:
                self.settings["favorites"] = reconciled_favs
                changed = True
        if changed:
            self._save_settings()
        return changed

    def _eligible_pools(
        self, themes: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Return (dark_pool, light_pool, combined_pool)."""
        self._reconcile_enabled_themes(themes)
        if self.settings["poolMode"] == "custom":
            enabled = set(self.settings["enabledThemes"])
            filtered = [t for t in themes if t["key"] in enabled]
        else:
            filtered = list(themes)

        dark_pool = [t for t in filtered if t["mode"] == "dark"]
        light_pool = [t for t in filtered if t["mode"] == "light"]
        return dark_pool, light_pool, filtered

    def _build_shuffle_bag(
        self, pool: list[dict[str, Any]], current_key: str | None
    ) -> list[str]:
        """Build a Fisher-Yates shuffle bag where favorited themes get 2x weight."""
        favorites = set(self.settings.get("favorites") or [])
        bag: list[str] = []
        for item in pool:
            bag.append(item["key"])
            if item["key"] in favorites:
                bag.append(item["key"])
        random.shuffle(bag)
        if len(bag) >= 2 and bag[0] == current_key:
            for idx in range(1, len(bag)):
                if bag[idx] != current_key:
                    bag[0], bag[idx] = bag[idx], bag[0]
                    break
        # Avoid immediate back-to-back duplicates from 2x favorite entries when possible
        if len(pool) >= 2:
            for i in range(1, len(bag)):
                if bag[i] == bag[i - 1]:
                    for j in range(i + 1, len(bag)):
                        if bag[j] != bag[i - 1]:
                            bag[i], bag[j] = bag[j], bag[i]
                            break
        return bag

    def _reconcile_shuffle_queues(
        self,
        themes: list[dict[str, Any]],
        prev_pools: dict[str, set[str]],
        prev_favorites: set[str],
    ) -> None:
        """Preserve existing shuffle queues when toggling individual themes or favorites:
        prune removed keys, splice only newly added keys (not already-played ones),
        and apply +1/-1 favorite weight deltas cleanly."""
        dark_pool, light_pool, combined_pool = self._eligible_pools(themes)
        queues = self.state.setdefault(
            "shuffleQueues", {"dark": [], "light": [], "linked": []}
        )
        new_favorites = set(self.settings.get("favorites") or [])
        added_favs = new_favorites - prev_favorites
        removed_favs = prev_favorites - new_favorites

        bucket_pools = {
            "dark": (dark_pool, (self.state.get("dark") or {}).get("key")),
            "light": (light_pool, (self.state.get("light") or {}).get("key")),
            "linked": (
                combined_pool,
                (self.state.get("dark") or {}).get("key")
                or (self.state.get("light") or {}).get("key"),
            ),
        }
        for bucket, (pool, cur_key) in bucket_pools.items():
            valid_keys = {t["key"] for t in pool}
            prev_keys = prev_pools.get(bucket, set())
            existing = [k for k in queues.get(bucket, []) if k in valid_keys]
            if not existing:
                queues[bucket] = []
                continue

            # 1. Splice only newly added pool keys (never re-splice already-played keys)
            added_keys = valid_keys - prev_keys
            for k in sorted(added_keys):
                desired = 2 if k in new_favorites else 1
                if k == cur_key:
                    desired = max(0, desired - 1)
                for _ in range(desired):
                    min_idx = 1 if (k == cur_key and existing) else 0
                    insert_at = random.randint(min_idx, len(existing))
                    existing.insert(insert_at, k)

            # 2. Apply favorite weight deltas to keys that remained in the pool
            kept_keys = valid_keys & prev_keys
            for k in sorted(added_favs & kept_keys):
                if existing.count(k) < 2:
                    min_idx = 1 if (k == cur_key and existing) else 0
                    insert_at = random.randint(min_idx, len(existing))
                    existing.insert(insert_at, k)

            for k in sorted(removed_favs & kept_keys):
                if existing.count(k) > 1:
                    for idx in range(len(existing) - 1, -1, -1):
                        if existing[idx] == k:
                            existing.pop(idx)
                            break

            queues[bucket] = existing

    def _pick_circadian(
        self,
        pool: list[dict[str, Any]],
        current_key: str | None,
        bucket: str,
        hour: int | None = None,
    ) -> dict[str, Any] | None:
        _win_name, pref_realms, pref_mode = current_circadian_window(hour)
        realm_rank = {slug: i for i, slug in enumerate(pref_realms)}

        # Intersect with enabled pool
        if bucket == "linked":
            matched = [
                t for t in pool
                if t["realmSlug"] in realm_rank and t["mode"] == pref_mode
            ]
            if not matched:
                matched = [t for t in pool if t["realmSlug"] in realm_rank]
            if not matched:
                matched = [t for t in pool if t["mode"] == pref_mode]
        else:
            matched = [t for t in pool if t["realmSlug"] in realm_rank]

        if not matched:
            matched = list(pool)

        matched.sort(
            key=lambda t: (
                realm_rank.get(t["realmSlug"], len(pref_realms)),
                0 if t["mode"] == pref_mode else 1,
                t["label"].lower(),
            )
        )
        if len(matched) == 1:
            return matched[0]
        if current_key:
            for idx, item in enumerate(matched):
                if item["key"] == current_key:
                    return matched[(idx + 1) % len(matched)]
        return matched[0]

    def _pick_journey(
        self, pool: list[dict[str, Any]], current_key: str | None
    ) -> dict[str, Any] | None:
        journey_rank = {slug: i for i, slug in enumerate(JOURNEY_ORDER)}
        ordered = sorted(
            pool,
            key=lambda t: (
                journey_rank.get(t["realmSlug"], len(JOURNEY_ORDER)),
                0 if t["mode"] == "light" else 1,
                t["label"].lower(),
            ),
        )
        if len(ordered) == 1:
            return ordered[0]
        if current_key:
            for idx, item in enumerate(ordered):
                if item["key"] == current_key:
                    return ordered[(idx + 1) % len(ordered)]
        return ordered[0]

    def _pick_next(
        self,
        pool: list[dict[str, Any]],
        current_key: str | None,
        bucket: str,
        *,
        hour: int | None = None,
    ) -> dict[str, Any] | None:
        if not pool:
            return None
        if len(pool) == 1:
            return pool[0]

        order = self.settings["order"]

        if order == "circadian":
            return self._pick_circadian(pool, current_key, bucket, hour=hour)

        if order == "journey":
            return self._pick_journey(pool, current_key)

        if order == "shuffle":
            by_key = {t["key"]: t for t in pool}
            queues = self.state.setdefault(
                "shuffleQueues", {"dark": [], "light": [], "linked": []}
            )
            queue = [k for k in queues.get(bucket, []) if k in by_key]
            # Drop leading entries identical to current_key if other themes remain
            while queue and queue[0] == current_key and any(k != current_key for k in queue):
                queue.pop(0)
            if not queue or (len(queue) == 1 and queue[0] == current_key):
                queue = self._build_shuffle_bag(pool, current_key)
            chosen_key = queue.pop(0)
            queues[bucket] = queue
            return by_key[chosen_key]

        # Sequential: alphabetical by label, then mode
        ordered = sorted(
            pool,
            key=lambda t: (
                t["label"].lower(),
                0 if t["mode"] == "dark" else 1,
                t["key"].lower(),
            ),
        )
        if current_key:
            for idx, item in enumerate(ordered):
                if item["key"] == current_key:
                    return ordered[(idx + 1) % len(ordered)]
        return ordered[0]

    def _push_history(self) -> None:
        dark_key = (self.state.get("dark") or {}).get("key")
        light_key = (self.state.get("light") or {}).get("key")
        if not dark_key and not light_key:
            return
        history = self.state.setdefault("history", [])
        if history:
            last = history[-1]
            if last.get("dark") == dark_key and last.get("light") == light_key:
                return
        history.append({"dark": dark_key, "light": light_key, "at": utc_iso()})
        if len(history) > MAX_HISTORY:
            del history[:-MAX_HISTORY]

    # Fallback WCAG AA palettes used only when a single-mode realm (e.g. Mordor/Moria)
    # is applied to an opposite-mode slot in linkedMode (respectSystemTheme: false).
    _FALLBACK_SLOT_SEEDS: dict[str, dict[str, str]] = {
        "dark": {
            "background": "#121318",
            "foreground": "#e8e4dc",
            "primary": "#d9984a",
            "primaryForeground": "#140e06",
            "codeForeground": "#f0cf86",
            "sidebar": "#181a21",
            "card": "#1e2029",
            "homeGlow": "#d9984a26",
            "border": "#c9c2b41f",
            "cardBorder": "#c9c2b42b",
            "link": "#88bfe6",
            "success": "#78cc92",
            "warning": "#f2bc52",
            "error": "#f07268",
            "sidebarStrong": "#0e1015",
            "cardStrong": "#262934",
            "borderStrong": "#d9d2c445",
            "cardBorderStrong": "#e5ded054",
        },
        "light": {
            "background": "#eee8dc",
            "foreground": "#241d16",
            "primary": "#8c4a1c",
            "primaryForeground": "#fbf8f2",
            "codeForeground": "#6e430e",
            "sidebar": "#dcd3c1",
            "card": "#faf7f1",
            "homeGlow": "#c7964224",
            "border": "#42342438",
            "cardBorder": "#4234244a",
            "link": "#1b5878",
            "success": "#28633d",
            "warning": "#8a5005",
            "error": "#a62e24",
            "sidebarStrong": "#cfc4ae",
            "cardStrong": "#f2ece1",
            "borderStrong": "#3426185e",
            "cardBorderStrong": "#34261870",
        },
    }

    def _resolve_slot_palette(
        self, slot_mode: str, theme: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Return (seeds, syntax) whose polarity always matches slot_mode.

        Antigravity derives text/chrome polarity from slot `mode` while applying
        extra seeds (`sidebar`, `card`) verbatim. Placing Light seeds into a
        `"mode": "dark"` slot produces white text on a beige sidebar / white
        composer. During cross-mode rotation, borrow the same realm's
        matching-mode sibling palette (or a clean WCAG AA fallback) while
        keeping the chosen theme's wallpapers.
        """
        if theme.get("mode") == slot_mode:
            return (theme.get("seeds") or {}, theme.get("syntax"))

        realm_slug = theme.get("realmSlug")
        plugin_dir = theme.get("pluginDir")
        if realm_slug:
            candidates = [
                t
                for t in self.discover_themes()
                if t.get("realmSlug") == realm_slug and t.get("mode") == slot_mode
            ]
            if candidates:
                same_plugin = next(
                    (t for t in candidates if t.get("pluginDir") == plugin_dir),
                    candidates[0],
                )
                return (same_plugin.get("seeds") or {}, same_plugin.get("syntax"))

        return (dict(self._FALLBACK_SLOT_SEEDS[slot_mode]), None)

    def _apply_theme_to_slot(self, slot_mode: str, theme: dict[str, Any]) -> None:
        """Atomically copy new theme wallpapers, write themes/rotator-<mode>.json,
        and only then remove stale wallpaper files from earlier steps."""
        if slot_mode not in ("dark", "light"):
            raise ValueError(f"Invalid slot_mode: {slot_mode}")

        self.state["stepCounter"] = int(self.state.get("stepCounter", 0)) + 1
        step = self.state["stepCounter"]

        prefix = f"slot-{slot_mode}-"
        new_files: set[str] = set()
        synced_wallpapers: dict[str, Any] = {}
        source_dir: Path = theme["sourceDir"]
        raw_wallpapers = theme.get("wallpapers") or {}

        # Step 1: Copy new step assets first so the active theme JSON never points to missing files
        for surface in WALLPAPER_SURFACES:
            wp = raw_wallpapers.get(surface)
            if not isinstance(wp, dict):
                continue
            rel_src = wp.get("src")
            if not isinstance(rel_src, str) or not rel_src.strip():
                continue
            src_path = (source_dir / rel_src).resolve()
            # Ensure the source asset is strictly inside the source plugin dir
            try:
                src_path.relative_to(source_dir)
            except ValueError:
                continue
            if not src_path.is_file():
                continue

            ext = src_path.suffix.lower() or ".svg"
            dest_name = f"slot-{slot_mode}-{surface}-{step}{ext}"
            dest_path = self.assets_dir / dest_name
            if (
                surface in ("chat", "chatColumn")
                and ext == ".svg"
                and self.settings.get("calmChat", False)
            ):
                svg_text = src_path.read_text(encoding="utf-8")
                calm_style = (
                    '<style id="lotr-calm-chat-override">'
                    ".calm-hide{display:none!important;}"
                    ".calm-only{display:inline!important;}"
                    "</style>"
                )
                close_idx = svg_text.lower().rfind("</svg>")
                if close_idx != -1:
                    svg_text = svg_text[:close_idx] + calm_style + svg_text[close_idx:]
                dest_path.write_text(svg_text, encoding="utf-8")
            else:
                shutil.copyfile(src_path, dest_path)
            new_files.add(dest_name)

            entry: dict[str, Any] = {"src": f"assets/{dest_name}"}
            if wp.get("rendering") in ("auto", "pixelated"):
                entry["rendering"] = wp["rendering"]
            if isinstance(wp.get("opacity"), (int, float)):
                op = float(wp["opacity"])
                # When placing a dark chat wallpaper into a light slot, cap opacity so dark prose stays readable
                if surface == "chat" and slot_mode == "light" and theme.get("mode") == "dark":
                    op = min(op, 0.42)
                entry["opacity"] = op
            synced_wallpapers[surface] = entry

        slot_seeds, slot_syntax = self._resolve_slot_palette(slot_mode, theme)
        slot_payload: dict[str, Any] = {
            "id": f"rotator-{slot_mode}",
            "label": ROTATOR_LABEL,
            "mode": slot_mode,
            "seeds": slot_seeds,
        }
        if slot_syntax:
            slot_payload["syntax"] = slot_syntax
        if synced_wallpapers:
            slot_payload["wallpapers"] = synced_wallpapers

        # Step 2: Atomically replace rotator-<mode>.json
        atomic_write_json(self.themes_dir / f"rotator-{slot_mode}.json", slot_payload)
        self.state[slot_mode] = self._slot_record(theme)

        # Step 3: Clean up stale wallpaper assets from earlier steps
        for existing in self.assets_dir.iterdir():
            if (
                existing.is_file()
                and existing.name.startswith(prefix)
                and existing.name not in new_files
            ):
                try:
                    existing.unlink()
                except OSError:
                    pass

    def _schedule_next(self, now: float | None = None) -> None:
        if now is None:
            now = time.time()
        if self.settings["paused"]:
            self.state["nextRotationEpoch"] = None
            self.state["nextRotationAt"] = None
        else:
            nxt = now + float(self.settings["intervalMinutes"]) * 60.0
            self.state["nextRotationEpoch"] = nxt
            self.state["nextRotationAt"] = utc_iso(nxt)

    def _startup_sync(self) -> None:
        with self._cond:
            dark_file = self.themes_dir / "rotator-dark.json"
            light_file = self.themes_dir / "rotator-light.json"
            dark_data = parse_jsonc_file(dark_file) if dark_file.is_file() else None
            light_data = parse_jsonc_file(light_file) if light_file.is_file() else None

            needs_dark = (
                not dark_data
                or not dark_data.get("wallpapers")
                or not self.state.get("dark")
            )
            needs_light = (
                not light_data
                or not light_data.get("wallpapers")
                or not self.state.get("light")
            )
            if needs_dark or needs_light:
                themes = self.discover_themes()
                if themes:
                    slot = (
                        "both"
                        if (needs_dark and needs_light)
                        else ("dark" if needs_dark else "light")
                    )
                    self._rotate_locked(
                        slot=slot,
                        themes=themes,
                        record_history=False,
                        respect_pins=False,
                        force_apply=True,
                    )
                    return

            if not self.settings["paused"] and not self.state.get("nextRotationEpoch"):
                self._schedule_next()
            self._save_state()

    def _rotate_locked(
        self,
        slot: str = "both",
        themes: list[dict[str, Any]] | None = None,
        *,
        record_history: bool = True,
        respect_pins: bool = True,
        force_apply: bool = False,
    ) -> dict[str, Any]:
        if themes is None:
            themes = self.discover_themes()

        dark_pool, light_pool, combined_pool = self._eligible_pools(themes)
        now = time.time()
        rotated_any = False
        pinned = self.state.get("pinnedSlots") or {"dark": False, "light": False}
        dark_pinned = respect_pins and bool(pinned.get("dark"))
        light_pinned = respect_pins and bool(pinned.get("light"))

        if self._is_linked_mode():
            if not (dark_pinned or light_pinned):
                cur_dark_key = (self.state.get("dark") or {}).get("key")
                cur_light_key = (self.state.get("light") or {}).get("key")
                current_key = cur_dark_key or cur_light_key
                chosen = self._pick_next(combined_pool, current_key, "linked")
                if chosen:
                    apply_dark = force_apply or chosen["key"] != cur_dark_key
                    apply_light = force_apply or chosen["key"] != cur_light_key
                    if (apply_dark or apply_light) and record_history:
                        self._push_history()
                    if apply_dark:
                        self._apply_theme_to_slot("dark", chosen)
                        rotated_any = True
                    if apply_light:
                        self._apply_theme_to_slot("light", chosen)
                        rotated_any = True
        else:
            chosen_dark = None
            chosen_light = None

            if slot in ("both", "dark") and not dark_pinned:
                current_dark = (self.state.get("dark") or {}).get("key")
                cand_dark = self._pick_next(dark_pool, current_dark, "dark")
                if cand_dark and (force_apply or cand_dark["key"] != current_dark):
                    chosen_dark = cand_dark

            if slot in ("both", "light") and not light_pinned:
                current_light = (self.state.get("light") or {}).get("key")
                cand_light = self._pick_next(light_pool, current_light, "light")
                if cand_light and (force_apply or cand_light["key"] != current_light):
                    chosen_light = cand_light

            if (chosen_dark or chosen_light) and record_history:
                self._push_history()

            if chosen_dark:
                self._apply_theme_to_slot("dark", chosen_dark)
                rotated_any = True
            if chosen_light:
                self._apply_theme_to_slot("light", chosen_light)
                rotated_any = True

        if rotated_any:
            self.state["lastRotatedAt"] = utc_iso(now)
        self._schedule_next(now)
        self._save_state()
        self._cond.notify_all()
        return self.get_payload(themes=themes)

    def rotate_now(self, slot: str = "both", force: bool = False) -> dict[str, Any]:
        if slot not in ("both", "dark", "light"):
            slot = "both"
        with self._cond:
            if force or slot != "both":
                respect_pins = False
            else:
                pinned = self.state.get("pinnedSlots") or {"dark": False, "light": False}
                if self._is_linked_mode():
                    # In linked mode there is only one active slot; manual rotate overrides its pin
                    respect_pins = not (bool(pinned.get("dark")) or bool(pinned.get("light")))
                else:
                    # In dual-slot mode, respect individual pins unless both slots are pinned
                    respect_pins = not (bool(pinned.get("dark")) and bool(pinned.get("light")))
            return self._rotate_locked(slot=slot, respect_pins=respect_pins)

    def rotate_previous(self) -> dict[str, Any]:
        with self._cond:
            themes = self.discover_themes()
            by_key = {t["key"]: t for t in themes}
            by_id = {t["id"].lower(): t for t in themes}
            history = self.state.setdefault("history", [])
            initial_len = len(history)
            pinned = self.state.get("pinnedSlots") or {"dark": False, "light": False}
            dark_pinned = bool(pinned.get("dark"))
            light_pinned = bool(pinned.get("light"))
            cur_dark_key = (self.state.get("dark") or {}).get("key")
            cur_light_key = (self.state.get("light") or {}).get("key")

            # If all active slots are pinned, avoid draining history without applying anything
            if self._is_linked_mode() and (dark_pinned or light_pinned):
                return self.get_payload(themes=themes)
            if not self._is_linked_mode() and dark_pinned and light_pinned:
                return self.get_payload(themes=themes)

            def _resolve(key: str | None) -> dict[str, Any] | None:
                if not key:
                    return None
                if key in by_key:
                    return by_key[key]
                tid = key.split("/", 1)[-1].lower()
                return by_id.get(tid)

            restored = False
            while history and not restored:
                entry = history.pop()
                dark_theme = _resolve(entry.get("dark"))
                light_theme = _resolve(entry.get("light"))
                if self._is_linked_mode():
                    target = dark_theme or light_theme
                    if target:
                        if target["key"] != cur_dark_key:
                            self._apply_theme_to_slot("dark", target)
                            restored = True
                        if target["key"] != cur_light_key:
                            self._apply_theme_to_slot("light", target)
                            restored = True
                else:
                    if dark_theme and dark_theme["mode"] != "dark":
                        dark_theme = None
                    if light_theme and light_theme["mode"] != "light":
                        light_theme = None
                    if dark_theme and not dark_pinned and dark_theme["key"] != cur_dark_key:
                        self._apply_theme_to_slot("dark", dark_theme)
                        restored = True
                    if light_theme and not light_pinned and light_theme["key"] != cur_light_key:
                        self._apply_theme_to_slot("light", light_theme)
                        restored = True

            popped = len(history) != initial_len
            if restored:
                now = time.time()
                self.state["lastRotatedAt"] = utc_iso(now)
                self._schedule_next(now)
                self._save_state()
                self._cond.notify_all()
            elif popped:
                self._save_state()
                self._cond.notify_all()
            return self.get_payload(themes=themes)

    def snooze(self, minutes: float = 15.0) -> dict[str, Any]:
        with self._cond:
            try:
                mins = max(1.0, min(240.0, float(minutes)))
            except (TypeError, ValueError):
                mins = 15.0
            now = time.time()
            cur_next = self.state.get("nextRotationEpoch")
            base = cur_next if isinstance(cur_next, (int, float)) and cur_next > now else now
            nxt = base + mins * 60.0
            if self.settings.get("paused"):
                # Keep paused state if paused, or unpause? Push timer forward without unpausing if paused,
                # otherwise update active nextRotationEpoch.
                pass
            else:
                self.state["nextRotationEpoch"] = nxt
                self.state["nextRotationAt"] = utc_iso(nxt)
                self._save_state()
                self._cond.notify_all()
            return self.get_payload()

    def pin_slot(self, slot: str = "both", pinned: bool = True) -> dict[str, Any]:
        with self._cond:
            pins = self.state.setdefault("pinnedSlots", {"dark": False, "light": False})
            if self._is_linked_mode() or slot == "both":
                pins["dark"] = bool(pinned)
                pins["light"] = bool(pinned)
            elif slot in ("dark", "light"):
                pins[slot] = bool(pinned)
            self._save_state()
            self._cond.notify_all()
            return self.get_payload()

    def preview_theme(self, theme_key: str, slot: str = "auto") -> dict[str, Any]:
        with self._cond:
            themes = self.discover_themes()
            target = next((t for t in themes if t["key"] == theme_key), None)
            if not target:
                raise ValueError(f"Theme not found: {theme_key}")

            self._push_history()
            now = time.time()
            if slot == "both" or (slot == "auto" and self._is_linked_mode()):
                self._apply_theme_to_slot("dark", target)
                self._apply_theme_to_slot("light", target)
            elif slot in ("dark", "light"):
                self._apply_theme_to_slot(slot, target)
            else:
                self._apply_theme_to_slot(target["mode"], target)

            self.state["lastRotatedAt"] = utc_iso(now)
            self._schedule_next(now)
            self._save_state()
            self._cond.notify_all()
            return self.get_payload(themes=themes)

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._cond:
            old_interval = self.settings["intervalMinutes"]
            old_paused = self.settings["paused"]
            old_linked = self._is_linked_mode()
            old_calm_chat = bool(self.settings.get("calmChat", False))

            themes = self.discover_themes()
            old_dark, old_light, old_combined = self._eligible_pools(themes)
            prev_pools = {
                "dark": {t["key"] for t in old_dark},
                "light": {t["key"] for t in old_light},
                "linked": {t["key"] for t in old_combined},
            }
            prev_favorites = set(self.settings.get("favorites") or [])

            merged = dict(self.settings)
            for k in DEFAULT_SETTINGS:
                if k == "schemaVersion":
                    continue
                if k in patch and patch[k] is not None:
                    merged[k] = patch[k]
            self.settings = sanitize_settings(merged)
            self._save_settings()

            self._reconcile_enabled_themes(themes)

            now = time.time()
            state_dirty = False
            if self.settings["paused"] != old_paused or self.settings["intervalMinutes"] != old_interval:
                self._schedule_next(now)
                state_dirty = True
            elif not self.settings["paused"] and not self.state.get("nextRotationEpoch"):
                self._schedule_next(now)
                state_dirty = True

            # Reset shuffle queues only when order / poolMode / respectSystemTheme changes;
            # preserve queues (prune removed, splice newly added, adjust favorite weights) otherwise.
            if any(k in patch for k in ("order", "poolMode", "respectSystemTheme")):
                self.state["shuffleQueues"] = {"dark": [], "light": [], "linked": []}
                state_dirty = True
            elif any(k in patch for k in ("enabledThemes", "favorites")):
                self._reconcile_shuffle_queues(themes, prev_pools, prev_favorites)
                state_dirty = True

            # If toggling into/out of linked mode, align slots cleanly if needed
            slots_reapplied = False
            if self._is_linked_mode() != old_linked and themes:
                dark_pool, light_pool, combined_pool = self._eligible_pools(themes)
                if self._is_linked_mode() and combined_pool:
                    cur_key = (self.state.get("dark") or {}).get("key")
                    match = next((t for t in combined_pool if t["key"] == cur_key), combined_pool[0])
                    self._apply_theme_to_slot("dark", match)
                    self._apply_theme_to_slot("light", match)
                    state_dirty = True
                    slots_reapplied = True
                elif not self._is_linked_mode():
                    cur_dark = (self.state.get("dark") or {}).get("key")
                    if dark_pool and not any(t["key"] == cur_dark for t in dark_pool):
                        self._apply_theme_to_slot("dark", dark_pool[0])
                    cur_light = (self.state.get("light") or {}).get("key")
                    if light_pool and not any(t["key"] == cur_light for t in light_pool):
                        self._apply_theme_to_slot("light", light_pool[0])
                    state_dirty = True
                    slots_reapplied = True

            # If toggling Calm Chat mode, immediately re-apply active slots so chat wallpapers refresh
            if bool(self.settings.get("calmChat", False)) != old_calm_chat and not slots_reapplied and themes:
                by_key = {t["key"]: t for t in themes}
                for slot_name in ("dark", "light"):
                    cur_key = (self.state.get(slot_name) or {}).get("key")
                    if cur_key and cur_key in by_key:
                        self._apply_theme_to_slot(slot_name, by_key[cur_key])
                        state_dirty = True

            if state_dirty or self.state.get("linkedMode") != self._is_linked_mode() or self.state.get("paused") != self.settings["paused"]:
                self._save_state()

            self._cond.notify_all()
            return self.get_payload(themes=themes)

    def get_payload(self, themes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        with self._cond:
            if themes is None:
                themes = self.discover_themes()
            dark_pool, light_pool, combined_pool = self._eligible_pools(themes)
            summaries = [self._theme_summary(t) for t in themes]
            win_name, _win_realms, _win_mode = current_circadian_window()
            history = self.state.get("history") or []
            pinned = self.state.get("pinnedSlots") or {"dark": False, "light": False}
            return {
                "settings": dict(self.settings),
                "state": {
                    "dark": self.state.get("dark"),
                    "light": self.state.get("light"),
                    "lastRotatedAt": self.state.get("lastRotatedAt"),
                    "nextRotationAt": self.state.get("nextRotationAt"),
                    "nextRotationEpoch": self.state.get("nextRotationEpoch"),
                    "stepCounter": self.state.get("stepCounter", 0),
                    "linkedMode": self._is_linked_mode(),
                    "paused": bool(self.settings.get("paused", False)),
                    "pinnedSlots": {
                        "dark": bool(pinned.get("dark", False)),
                        "light": bool(pinned.get("light", False)),
                    },
                    "historyCount": len(history),
                    "canGoBack": len(history) > 0,
                },
                "themes": summaries,
                "stats": {
                    "totalDiscovered": len(themes),
                    "totalDark": sum(1 for t in themes if t["mode"] == "dark"),
                    "totalLight": sum(1 for t in themes if t["mode"] == "light"),
                    "eligibleDark": len(combined_pool) if self._is_linked_mode() else len(dark_pool),
                    "eligibleLight": len(combined_pool) if self._is_linked_mode() else len(light_pool),
                    "linkedMode": self._is_linked_mode(),
                    "circadianWindow": win_name,
                },
                "updates": self.updater.get_status(),
                "serverTimeEpoch": time.time(),
            }

    def check_for_updates(self, force: bool = False) -> dict[str, Any]:
        with self._cond:
            interval_h = int(self.settings.get("updateCheckIntervalHours", 12))
        self.updater.check_for_updates(force=force, min_interval_hours=interval_h)
        return self.get_payload()

    def _reapply_active_slots_locked(
        self, themes: list[dict[str, Any]] | None = None
    ) -> None:
        """Re-apply currently active Dark/Light slots after a rotator plugin directory swap
        so wallpapers and rotator-*.json are immediately restored instead of blank placeholders."""
        self.themes_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        if themes is None:
            themes = self.discover_themes()
        if not themes:
            return
        by_key = {t["key"]: t for t in themes}
        by_id = {t["id"].lower(): t for t in themes}

        def _resolve(slot_info: Any) -> dict[str, Any] | None:
            if not isinstance(slot_info, dict):
                return None
            key = slot_info.get("key")
            if isinstance(key, str) and key in by_key:
                return by_key[key]
            tid = slot_info.get("id")
            if isinstance(tid, str) and tid.lower() in by_id:
                return by_id[tid.lower()]
            if isinstance(key, str):
                fallback_id = key.split("/", 1)[-1].lower()
                return by_id.get(fallback_id)
            return None

        reapplied_dark = False
        reapplied_light = False
        dark_theme = _resolve(self.state.get("dark"))
        if dark_theme is not None:
            self._apply_theme_to_slot("dark", dark_theme)
            reapplied_dark = True
        light_theme = _resolve(self.state.get("light"))
        if light_theme is not None:
            self._apply_theme_to_slot("light", light_theme)
            reapplied_light = True

        if not reapplied_dark or not reapplied_light:
            missing_slot = (
                "both"
                if (not reapplied_dark and not reapplied_light)
                else ("dark" if not reapplied_dark else "light")
            )
            self._rotate_locked(
                slot=missing_slot,
                themes=themes,
                record_history=False,
                respect_pins=False,
                force_apply=True,
            )
        else:
            self._save_state()
            self._cond.notify_all()

    def pull_plugin_update(self, target: str = "all") -> dict[str, Any]:
        pull_res = self.updater.pull_update(target=target, swap_lock=self._cond)
        if "lotr-theme-rotator" in (pull_res.get("updated") or []):
            with self._cond:
                self._reapply_active_slots_locked()
        return self.get_payload()

    def _maybe_trigger_background_update_check(self) -> None:
        if self._stopped:
            return
        with self._cond:
            interval_h = int(self.settings.get("updateCheckIntervalHours", 12))
        if interval_h <= 0:
            return
        if not self.updater.is_check_due(interval_h):
            return
        with self._update_check_lock:
            if self._update_check_in_flight:
                return
            self._update_check_in_flight = True

        def _worker() -> None:
            try:
                self.updater.check_for_updates(force=False, min_interval_hours=interval_h)
            except Exception as exc:
                print(
                    f"[{SERVER_NAME}] Background update check error: {exc}",
                    file=sys.stderr,
                )
            finally:
                with self._update_check_lock:
                    self._update_check_in_flight = False

        threading.Thread(
            target=_worker, name="rotator-update-check", daemon=True
        ).start()

    def _seconds_until_update_check(self) -> float | None:
        interval_h = int(self.settings.get("updateCheckIntervalHours", 12))
        if interval_h <= 0:
            return None
        cache = self.updater.load_cache()
        last_checked = cache.get("lastCheckedEpoch")
        if not isinstance(last_checked, (int, float)):
            return 0.0
        rem = (float(last_checked) + interval_h * 3600.0) - time.time()
        return max(0.0, rem)

    def format_update_status_text(self, payload: dict[str, Any]) -> str:
        upd = payload.get("updates") or {}
        repo = upd.get("repo") or plugin_updater.REPO
        latest = upd.get("latestTag") or "unknown"
        err = upd.get("lastError")
        lines = [f"LotR Plugin Updates ({repo}) — Latest release: {latest}"]
        if err:
            lines.append(f"• Last error: {err}")
        targets = upd.get("targets") or {}
        for name in ("lotr-themes", "lotr-theme-rotator"):
            info = targets.get(name) or {}
            if not info.get("installed"):
                lines.append(f"• {name}: not installed")
            else:
                inst = info.get("installedVersion") or "unknown"
                if info.get("updateAvailable"):
                    lines.append(
                        f"• {name}: v{inst} → v{info.get('latestVersion') or latest} (update available)"
                    )
                else:
                    lines.append(f"• {name}: v{inst} (up to date)")
        if upd.get("releaseUrl"):
            lines.append(f"• Release: {upd['releaseUrl']}")
        return "\n".join(lines)

    def format_pull_result_text(self, payload: dict[str, Any]) -> str:
        upd = payload.get("updates") or {}
        last_pull = upd.get("lastPull") or {}
        results = last_pull.get("results") or []
        if not results:
            return "LotR Plugin Update — No plugin updates were applied."
        parts = [f"{r['target']} v{r.get('version') or '?'}" for r in results]
        lines = [f"LotR Plugin Update — Updated: {', '.join(parts)}"]
        if last_pull.get("themesUpdated"):
            lines.append("• Theme pack updated and immediately available.")
        if last_pull.get("requiresReload"):
            lines.append(
                "• Active rotator slots were restored. Reload plugins/window to activate the new rotator server code."
            )
        return "\n".join(lines)

    def format_summary_text(self, payload: dict[str, Any]) -> str:
        st = payload["state"]
        cfg = payload["settings"]
        stats = payload["stats"]
        dark_label = (st.get("dark") or {}).get("label") or "None"
        light_label = (st.get("light") or {}).get("label") or "None"
        order_desc = cfg["order"]
        if order_desc == "circadian":
            order_desc = f"circadian · {stats.get('circadianWindow', '')}"
        status = "Paused" if cfg["paused"] else f"Every {cfg['intervalMinutes']}m ({order_desc})"
        pool_desc = (
            "All installed themes"
            if cfg["poolMode"] == "all"
            else f"Custom ({len(cfg['enabledThemes'])} selected, "
            + ("respecting system theme)" if cfg["respectSystemTheme"] else "mixed Light/Dark)")
        )
        return (
            f"LotR Theme Rotator — {status}\n"
            f"• Active Dark slot: {dark_label}\n"
            f"• Active Light slot: {light_label}\n"
            f"• Pool: {pool_desc} ({stats['totalDiscovered']} themes discovered)\n"
            f"• Next rotation: {st.get('nextRotationAt') or 'Paused'}"
        )

    def start_background_timer(self) -> None:
        if self._timer_thread and self._timer_thread.is_alive():
            return
        self._timer_thread = threading.Thread(
            target=self._timer_loop, name="rotator-timer", daemon=True
        )
        self._timer_thread.start()

    def stop(self) -> None:
        thread: threading.Thread | None = None
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
            thread = self._timer_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _timer_loop(self) -> None:
        # Lazy non-blocking startup check (runs in its own daemon thread if due)
        self._maybe_trigger_background_update_check()
        with self._cond:
            while not self._stopped:
                self._maybe_trigger_background_update_check()
                update_wait = self._seconds_until_update_check()
                if update_wait is not None and update_wait <= 0.0:
                    # Check was just triggered in background; don't busy-spin
                    update_wait = 60.0

                if self.settings.get("paused"):
                    self._cond.wait(timeout=update_wait)
                    continue
                nxt = self.state.get("nextRotationEpoch")
                if not isinstance(nxt, (int, float)):
                    self._cond.wait(timeout=update_wait)
                    continue
                delay = nxt - time.time()
                if delay > 0:
                    wait_sec = min(delay, update_wait) if update_wait is not None else delay
                    self._cond.wait(timeout=wait_sec)
                    continue
                try:
                    self._rotate_locked(slot="both")
                except Exception as exc:
                    print(f"[{SERVER_NAME}] Background rotation error: {exc}", file=sys.stderr)
                    self._cond.wait(timeout=5.0)


class StdioMCPServer:
    def __init__(self, engine: ThemeRotatorEngine) -> None:
        self.engine = engine
        self._write_lock = threading.Lock()

    def _send(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def _send_result(self, req_id: Any, result: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _send_error(self, req_id: Any, code: int, message: str) -> None:
        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": code, "message": message},
            }
        )

    def _read_app_html(self) -> str:
        override = os.environ.get("ROTATOR_APP_HTML")
        html_path = Path(override) if override else (self.engine.plugin_root / "ui" / "app.html")
        if not html_path.is_file():
            raise FileNotFoundError(f"UI HTML not found at {html_path}")
        return html_path.read_text(encoding="utf-8")

    def _tools_list(self) -> list[dict[str, Any]]:
        settings_props = {
            "intervalMinutes": {
                "type": "number",
                "description": "Rotation interval in minutes (0.5 to 1440).",
                "minimum": 0.5,
                "maximum": 1440,
            },
            "paused": {
                "type": "boolean",
                "description": "Pause or resume automatic rotation.",
            },
            "order": {
                "type": "string",
                "enum": list(VALID_ORDERS),
                "description": "Rotation order: sequential, shuffle, circadian (time-of-day), or journey (Fellowship route).",
            },
            "poolMode": {
                "type": "string",
                "enum": ["all", "custom"],
                "description": "Rotate through all installed themes or a custom selection.",
            },
            "respectSystemTheme": {
                "type": "boolean",
                "description": "When using a custom pool, keep Dark/Light slots strictly matched to system mode (true) or allow both slots to mix Light & Dark themes (false).",
            },
            "calmChat": {
                "type": "boolean",
                "description": "When true, hides hero/accent animations on Chat wallpapers for minimal distraction (default: false).",
            },
            "enabledThemes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of enabled theme keys (<pluginDir>/<id>) for custom pool mode.",
            },
            "favorites": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of favorited theme keys (<pluginDir>/<id>) that receive 2x weight in shuffle mode.",
            },
            "updateCheckIntervalHours": {
                "type": "integer",
                "enum": list(VALID_UPDATE_INTERVAL_HOURS),
                "description": "Automatic GitHub release check frequency in hours: 0 (Off), 12 (2x/day), or 24 (Daily).",
            },
        }

        return [
            {
                "name": "open_theme_rotator",
                "title": "LotR Theme Rotator",
                "description": "Open the interactive LotR Theme Rotator control panel to view active Light/Dark slots, configure rotation schedule, or pick custom themes.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "_meta": {
                    "ui": {"resourceUri": APP_URI},
                    "com.google.antigravity/ui": {
                        "entrypoints": [
                            {"type": "aux_pane", "title": "LotR Theme Rotator"},
                            {"type": "global", "title": "LotR Theme Rotator"},
                        ]
                    },
                },
            },
            {
                "name": "rotate_theme_now",
                "title": "Rotate Theme Now",
                "description": "Immediately advance the LotR Theme Rotator to the next theme in the pool.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "slot": {
                            "type": "string",
                            "enum": ["both", "dark", "light"],
                            "description": "Which theme slot to rotate (default: both).",
                        },
                        "force": {
                            "type": "boolean",
                            "description": "If true, rotate targeted slot(s) even when pinned.",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "rotate_theme_previous",
                "title": "Previous Theme",
                "description": "Restore the previously active Middle-earth theme from the rotator history stack.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            {
                "name": "configure_rotator",
                "title": "Configure LotR Theme Rotator",
                "description": "Update LotR Theme Rotator settings (interval, pause/resume, order mode, pool mode, respect system theme, calm chat mode, custom theme list, favorites, or update check frequency).",
                "inputSchema": {
                    "type": "object",
                    "properties": settings_props,
                    "additionalProperties": False,
                },
            },
            {
                "name": "check_for_updates",
                "title": "Check for Plugin Updates",
                "description": "Check GitHub Releases (devicenul/lotr-agy-theme) for newer versions of lotr-themes and lotr-theme-rotator.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "force": {
                            "type": "boolean",
                            "description": "If true, bypass the local interval cache and query GitHub Releases (still honoring ETag 304).",
                        }
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pull_plugin_update",
                "title": "Pull Plugin Update",
                "description": "Safely download, validate, and atomically update lotr-themes, lotr-theme-rotator, or both from the latest GitHub Release.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "enum": ["lotr-themes", "lotr-theme-rotator", "all"],
                            "description": "Which plugin target to update (default: all).",
                        }
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "app_get_state",
                "title": "Get Rotator State",
                "description": "Fetch current LotR Theme Rotator state, settings, and discovered themes.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_update_settings",
                "title": "Update Rotator Settings",
                "description": "Persist LotR Theme Rotator settings from the UI.",
                "inputSchema": {
                    "type": "object",
                    "properties": settings_props,
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_rotate_now",
                "title": "Rotate Now (App)",
                "description": "Immediately rotate themes from the UI.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "slot": {
                            "type": "string",
                            "enum": ["both", "dark", "light"],
                        },
                        "force": {
                            "type": "boolean",
                        },
                    },
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_rotate_previous",
                "title": "Previous Theme (App)",
                "description": "Restore the previously active theme from the history stack.",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_snooze",
                "title": "Snooze Rotation",
                "description": "Push the next scheduled rotation forward by the given number of minutes without pausing.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "minutes": {
                            "type": "number",
                            "minimum": 1,
                            "maximum": 240,
                            "description": "Minutes to snooze (default: 15).",
                        }
                    },
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_pin_slot",
                "title": "Pin or Unpin Slot",
                "description": "Lock a theme slot so automatic rotations skip it.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "slot": {
                            "type": "string",
                            "enum": ["both", "dark", "light"],
                        },
                        "pinned": {
                            "type": "boolean",
                        },
                    },
                    "required": ["slot", "pinned"],
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_preview_theme",
                "title": "Apply Specific Theme",
                "description": "Immediately apply a specific theme key (<pluginDir>/<id>) to its matching slot (or both slots when custom mixed mode is active).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "themeKey": {
                            "type": "string",
                            "description": "Theme key in the form <pluginDir>/<id>.",
                        },
                        "slot": {
                            "type": "string",
                            "enum": ["auto", "dark", "light", "both"],
                        },
                    },
                    "required": ["themeKey"],
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_check_updates",
                "title": "Check for Updates (App)",
                "description": "Check GitHub Releases for newer versions of lotr-themes and lotr-theme-rotator.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "force": {
                            "type": "boolean",
                        }
                    },
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_pull_update",
                "title": "Pull Update (App)",
                "description": "Download, validate, and atomically apply a plugin update from the UI.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "enum": ["lotr-themes", "lotr-theme-rotator", "all"],
                        }
                    },
                    "additionalProperties": False,
                },
                "_meta": {"ui": {"visibility": ["app"]}},
            },
        ]

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(args, dict):
            args = {}

        if name in ("open_theme_rotator", "app_get_state"):
            payload = self.engine.get_payload()
        elif name in ("rotate_theme_now", "app_rotate_now"):
            slot = str(args.get("slot") or "both")
            force = bool(args.get("force", False))
            payload = self.engine.rotate_now(slot=slot, force=force)
        elif name in ("rotate_theme_previous", "app_rotate_previous"):
            payload = self.engine.rotate_previous()
        elif name == "app_snooze":
            minutes = args.get("minutes", 15)
            payload = self.engine.snooze(minutes=minutes)
        elif name == "app_pin_slot":
            slot = str(args.get("slot") or "both")
            pinned = bool(args.get("pinned", True))
            payload = self.engine.pin_slot(slot=slot, pinned=pinned)
        elif name in ("configure_rotator", "app_update_settings"):
            payload = self.engine.update_settings(args)
        elif name == "app_preview_theme":
            theme_key = str(args.get("themeKey") or "")
            slot = str(args.get("slot") or "auto")
            payload = self.engine.preview_theme(theme_key=theme_key, slot=slot)
        elif name in ("check_for_updates", "app_check_updates"):
            force = bool(args.get("force", name == "app_check_updates"))
            payload = self.engine.check_for_updates(force=force)
        elif name in ("pull_plugin_update", "app_pull_update"):
            target = str(args.get("target") or "all")
            payload = self.engine.pull_plugin_update(target=target)
        else:
            return {
                "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
                "isError": True,
            }

        if name in ("check_for_updates", "app_check_updates"):
            summary = self.engine.format_update_status_text(payload)
        elif name in ("pull_plugin_update", "app_pull_update"):
            summary = self.engine.format_pull_result_text(payload)
        else:
            summary = self.engine.format_summary_text(payload)

        return {
            "content": [{"type": "text", "text": summary}],
            "structuredContent": payload,
        }

    def handle_request(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id and expect no reply.
        if req_id is None:
            return

        try:
            if method == "initialize":
                client_proto = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
                self._send_result(
                    req_id,
                    {
                        "protocolVersion": client_proto,
                        "serverInfo": {
                            "name": SERVER_NAME,
                            "version": SERVER_VERSION,
                        },
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"listChanged": False},
                        },
                    },
                )
            elif method == "ping":
                self._send_result(req_id, {})
            elif method == "tools/list":
                self._send_result(req_id, {"tools": self._tools_list()})
            elif method == "tools/call":
                tool_name = str(params.get("name") or "")
                tool_args = params.get("arguments") or {}
                try:
                    result = self._call_tool(tool_name, tool_args)
                except Exception as exc:
                    result = {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    }
                self._send_result(req_id, result)
            elif method == "resources/list":
                self._send_result(
                    req_id,
                    {
                        "resources": [
                            {
                                "uri": APP_URI,
                                "name": "LotR Theme Rotator UI",
                                "description": "Interactive LotR Theme Rotator control panel",
                                "mimeType": APP_MIME,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                )
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                if uri != APP_URI:
                    self._send_error(req_id, -32002, f"Unknown resource URI: {uri}")
                    return
                html = self._read_app_html()
                self._send_result(
                    req_id,
                    {
                        "contents": [
                            {
                                "uri": APP_URI,
                                "mimeType": APP_MIME,
                                "text": html,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                )
            else:
                self._send_error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            self._send_error(req_id, -32603, f"Internal error: {exc}")

    def serve_forever(self) -> None:
        self.engine.start_background_timer()
        try:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    self._send_error(None, -32700, f"Parse error: {exc}")
                    continue
                if isinstance(msg, dict):
                    self.handle_request(msg)
        finally:
            self.engine.stop()


def main() -> int:
    default_root = Path(__file__).resolve().parent.parent
    default_data = Path.home() / ".gemini" / "antigravity" / "plugin_data" / SERVER_NAME

    parser = argparse.ArgumentParser(description="LotR Theme Rotator MCP Server")
    parser.add_argument("--plugin-root", default=str(default_root))
    parser.add_argument("--data-dir", default=str(default_data))
    args = parser.parse_args()

    # Handle unexpanded template fallback just in case
    plugin_root = Path(
        str(default_root) if "${" in args.plugin_root else args.plugin_root
    )
    data_dir = Path(
        str(default_data) if "${" in args.data_dir else args.data_dir
    )

    engine = ThemeRotatorEngine(plugin_root=plugin_root, data_dir=data_dir)
    server = StdioMCPServer(engine)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
