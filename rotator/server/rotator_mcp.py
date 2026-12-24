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
from typing import Any

SERVER_NAME = "lotr-theme-rotator"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
APP_URI = "ui://theme-rotator/app.html"
APP_MIME = "text/html;profile=mcp-app"
ROTATOR_LABEL = "LotR Theme Rotator"
WALLPAPER_SURFACES = ("home", "chat", "chatColumn")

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
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "intervalMinutes": 5,
    "paused": False,
    "order": "sequential",
    "poolMode": "all",
    "enabledThemes": [],
    "respectSystemTheme": True,
}


def utc_iso(ts: float | None = None) -> str:
    if ts is None:
        ts = time.time()
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def sanitize_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    s = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return s

    if "intervalMinutes" in raw:
        try:
            val = float(raw["intervalMinutes"])
            val = max(0.5, min(1440.0, val))
            s["intervalMinutes"] = int(val) if val.is_integer() else round(val, 2)
        except (TypeError, ValueError):
            pass

    if "paused" in raw and isinstance(raw["paused"], bool):
        s["paused"] = raw["paused"]

    if raw.get("order") in ("sequential", "shuffle"):
        s["order"] = raw["order"]

    if raw.get("poolMode") in ("all", "custom"):
        s["poolMode"] = raw["poolMode"]

    if "enabledThemes" in raw and isinstance(raw["enabledThemes"], list):
        seen: set[str] = set()
        cleaned: list[str] = []
        for item in raw["enabledThemes"]:
            if isinstance(item, str) and item and item not in seen:
                seen.add(item)
                cleaned.append(item)
        s["enabledThemes"] = cleaned

    if "respectSystemTheme" in raw and isinstance(raw["respectSystemTheme"], bool):
        s["respectSystemTheme"] = raw["respectSystemTheme"]

    return s


class ThemeRotatorEngine:
    def __init__(self, plugin_root: Path, data_dir: Path) -> None:
        self.plugin_root = plugin_root.resolve()
        self.plugins_root = self.plugin_root.parent
        self.data_dir = data_dir.resolve()
        self.settings_path = self.data_dir / "settings.json"
        self.state_path = self.data_dir / "state.json"
        self.themes_dir = self.plugin_root / "themes"
        self.assets_dir = self.plugin_root / "assets"
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self._timer_thread: threading.Thread | None = None

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.themes_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)

        self.settings: dict[str, Any] = self._load_settings()
        self.state: dict[str, Any] = self._load_state()
        self._startup_sync()

    def _load_settings(self) -> dict[str, Any]:
        if self.settings_path.is_file():
            raw = parse_jsonc_file(self.settings_path)
            return sanitize_settings(raw)
        settings = dict(DEFAULT_SETTINGS)
        atomic_write_json(self.settings_path, settings)
        return settings

    def _load_state(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "dark": None,
            "light": None,
            "lastRotatedAt": None,
            "nextRotationAt": None,
            "nextRotationEpoch": None,
            "stepCounter": 0,
            "shuffleQueues": {"dark": [], "light": [], "linked": []},
        }
        if self.state_path.is_file():
            raw = parse_jsonc_file(self.state_path)
            if isinstance(raw, dict):
                base.update(raw)
        if not isinstance(base.get("stepCounter"), int):
            base["stepCounter"] = 0
        sq = base.get("shuffleQueues")
        if not isinstance(sq, dict):
            sq = {}
        base["shuffleQueues"] = {
            bucket: [k for k in sq.get(bucket, []) if isinstance(k, str)]
            for bucket in ("dark", "light", "linked")
        }
        return base

    def _save_settings(self) -> None:
        atomic_write_json(self.settings_path, self.settings)

    def _save_state(self) -> None:
        atomic_write_json(self.state_path, self.state)

    def discover_themes(self) -> list[dict[str, Any]]:
        """Scan sibling plugin directories under plugins_root for themes/*.json."""
        discovered: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        if not self.plugins_root.is_dir():
            return discovered

        for entry in sorted(self.plugins_root.iterdir(), key=lambda p: p.name.lower()):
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

                seeds = data.get("seeds") if isinstance(data.get("seeds"), dict) else {}
                syntax = data.get("syntax") if isinstance(data.get("syntax"), dict) else {}
                wallpapers = (
                    data.get("wallpapers") if isinstance(data.get("wallpapers"), dict) else {}
                )

                default_bg = "#f5f5f5" if mode == "light" else "#121216"
                default_fg = "#1c1c1e" if mode == "light" else "#e8e8ec"
                default_primary = "#3b82f6"
                swatches = [
                    str(seeds.get("background") or default_bg),
                    str(seeds.get("primary") or default_primary),
                    str(seeds.get("foreground") or default_fg),
                ]

                discovered.append(
                    {
                        "key": key,
                        "pluginDir": entry.name,
                        "pluginName": plugin_name,
                        "id": theme_id,
                        "label": label,
                        "mode": mode,
                        "isLotr": is_lotr,
                        "hasWallpapers": bool(wallpapers),
                        "swatches": swatches,
                        "seeds": seeds,
                        "syntax": syntax,
                        "wallpapers": wallpapers,
                        "sourceDir": resolved,
                    }
                )

        discovered.sort(key=lambda t: (t["pluginName"].lower(), t["label"].lower(), t["mode"]))
        return discovered

    def _theme_summary(self, theme: dict[str, Any]) -> dict[str, Any]:
        return {
            "key": theme["key"],
            "pluginDir": theme["pluginDir"],
            "pluginName": theme["pluginName"],
            "id": theme["id"],
            "label": theme["label"],
            "mode": theme["mode"],
            "isLotr": theme["isLotr"],
            "hasWallpapers": theme["hasWallpapers"],
            "swatches": theme["swatches"],
        }

    def _slot_record(self, theme: dict[str, Any]) -> dict[str, Any]:
        return {
            "key": theme["key"],
            "id": theme["id"],
            "label": theme["label"],
            "pluginDir": theme["pluginDir"],
            "pluginName": theme["pluginName"],
            "mode": theme["mode"],
            "swatches": theme["swatches"],
        }

    def _is_linked_mode(self) -> bool:
        return (
            self.settings["poolMode"] == "custom"
            and not self.settings["respectSystemTheme"]
        )

    def _reconcile_enabled_themes(self, themes: list[dict[str, Any]]) -> bool:
        """Migrate stale <old-plugin>/<id> keys to current discovered keys and drop dead/non-LOTR keys."""
        if not themes or not self.settings.get("enabledThemes"):
            return False
        by_key = {t["key"]: t["key"] for t in themes}
        by_id = {t["id"].lower(): t["key"] for t in themes}
        reconciled: list[str] = []
        seen: set[str] = set()
        for raw_key in self.settings["enabledThemes"]:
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
        if reconciled != self.settings["enabledThemes"]:
            self.settings["enabledThemes"] = reconciled
            self._save_settings()
            return True
        return False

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

    def _pick_next(
        self, pool: list[dict[str, Any]], current_key: str | None, bucket: str
    ) -> dict[str, Any] | None:
        if not pool:
            return None
        if len(pool) == 1:
            return pool[0]

        if self.settings["order"] == "shuffle":
            by_key = {t["key"]: t for t in pool}
            queues = self.state.setdefault(
                "shuffleQueues", {"dark": [], "light": [], "linked": []}
            )
            queue = [k for k in queues.get(bucket, []) if k in by_key and k != current_key]
            if not queue:
                # Refill Fisher-Yates shuffle bag so every theme plays once before repeating.
                queue = list(by_key.keys())
                random.shuffle(queue)
                if len(queue) >= 2 and queue[0] == current_key:
                    swap_idx = random.randint(1, len(queue) - 1)
                    queue[0], queue[swap_idx] = queue[swap_idx], queue[0]
            chosen_key = queue.pop(0)
            queues[bucket] = queue
            return by_key[chosen_key]

        # Sequential
        if current_key:
            for idx, item in enumerate(pool):
                if item["key"] == current_key:
                    return pool[(idx + 1) % len(pool)]
        return pool[0]

    def _apply_theme_to_slot(self, slot_mode: str, theme: dict[str, Any]) -> None:
        """Copy theme wallpapers into assets/ and atomically write themes/rotator-<mode>.json."""
        assert slot_mode in ("dark", "light")
        self.state["stepCounter"] = int(self.state.get("stepCounter", 0)) + 1
        step = self.state["stepCounter"]

        # Remove previous synced wallpaper assets for this slot
        prefix = f"slot-{slot_mode}-"
        for existing in self.assets_dir.iterdir():
            if existing.is_file() and existing.name.startswith(prefix):
                try:
                    existing.unlink()
                except OSError:
                    pass

        synced_wallpapers: dict[str, Any] = {}
        source_dir: Path = theme["sourceDir"]
        raw_wallpapers = theme.get("wallpapers") or {}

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
            shutil.copyfile(src_path, dest_path)

            entry: dict[str, Any] = {"src": f"assets/{dest_name}"}
            if wp.get("rendering") in ("auto", "pixelated"):
                entry["rendering"] = wp["rendering"]
            if isinstance(wp.get("opacity"), (int, float)):
                entry["opacity"] = wp["opacity"]
            synced_wallpapers[surface] = entry

        slot_payload: dict[str, Any] = {
            "id": f"rotator-{slot_mode}",
            "label": ROTATOR_LABEL,
            "mode": slot_mode,
            "seeds": theme.get("seeds") or {},
        }
        if theme.get("syntax"):
            slot_payload["syntax"] = theme["syntax"]
        if synced_wallpapers:
            slot_payload["wallpapers"] = synced_wallpapers

        atomic_write_json(self.themes_dir / f"rotator-{slot_mode}.json", slot_payload)
        self.state[slot_mode] = self._slot_record(theme)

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
        with self.lock:
            dark_file = self.themes_dir / "rotator-dark.json"
            dark_data = parse_jsonc_file(dark_file) if dark_file.is_file() else None
            needs_sync = (
                not dark_data
                or not dark_data.get("wallpapers")
                or not self.state.get("dark")
            )
            if needs_sync:
                themes = self.discover_themes()
                if themes:
                    self._rotate_locked(slot="both", themes=themes)
                    return

            if not self.settings["paused"] and not self.state.get("nextRotationEpoch"):
                self._schedule_next()
                self._save_state()

    def _rotate_locked(
        self, slot: str = "both", themes: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        if themes is None:
            themes = self.discover_themes()

        dark_pool, light_pool, combined_pool = self._eligible_pools(themes)
        now = time.time()
        rotated_any = False

        if self._is_linked_mode():
            current_key = (
                (self.state.get("dark") or {}).get("key")
                or (self.state.get("light") or {}).get("key")
            )
            chosen = self._pick_next(combined_pool, current_key, "linked")
            if chosen:
                self._apply_theme_to_slot("dark", chosen)
                self._apply_theme_to_slot("light", chosen)
                rotated_any = True
        else:
            if slot in ("both", "dark"):
                current_dark = (self.state.get("dark") or {}).get("key")
                chosen_dark = self._pick_next(dark_pool, current_dark, "dark")
                if chosen_dark:
                    self._apply_theme_to_slot("dark", chosen_dark)
                    rotated_any = True

            if slot in ("both", "light"):
                current_light = (self.state.get("light") or {}).get("key")
                chosen_light = self._pick_next(light_pool, current_light, "light")
                if chosen_light:
                    self._apply_theme_to_slot("light", chosen_light)
                    rotated_any = True

        if rotated_any:
            self.state["lastRotatedAt"] = utc_iso(now)
        self._schedule_next(now)
        self._save_state()
        return self.get_payload(themes=themes)

    def rotate_now(self, slot: str = "both") -> dict[str, Any]:
        if slot not in ("both", "dark", "light"):
            slot = "both"
        with self.lock:
            return self._rotate_locked(slot=slot)

    def preview_theme(self, theme_key: str, slot: str = "auto") -> dict[str, Any]:
        with self.lock:
            themes = self.discover_themes()
            target = next((t for t in themes if t["key"] == theme_key), None)
            if not target:
                raise ValueError(f"Theme not found: {theme_key}")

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
            return self.get_payload(themes=themes)

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            old_interval = self.settings["intervalMinutes"]
            old_paused = self.settings["paused"]
            old_linked = self._is_linked_mode()

            merged = dict(self.settings)
            for k in DEFAULT_SETTINGS:
                if k in patch and patch[k] is not None:
                    merged[k] = patch[k]
            self.settings = sanitize_settings(merged)
            self._save_settings()

            now = time.time()
            if self.settings["paused"] != old_paused or self.settings["intervalMinutes"] != old_interval:
                self._schedule_next(now)
                self._save_state()
            elif not self.settings["paused"] and not self.state.get("nextRotationEpoch"):
                self._schedule_next(now)
                self._save_state()

            # Reset shuffle queues when pool or order settings change
            if any(k in patch for k in ("order", "poolMode", "enabledThemes", "respectSystemTheme")):
                self.state["shuffleQueues"] = {"dark": [], "light": [], "linked": []}
                self._save_state()

            # If toggling into/out of linked mode, align slots cleanly if needed
            themes = self.discover_themes()
            self._reconcile_enabled_themes(themes)
            if self._is_linked_mode() != old_linked and themes:
                dark_pool, light_pool, combined_pool = self._eligible_pools(themes)
                if self._is_linked_mode() and combined_pool:
                    cur_key = (self.state.get("dark") or {}).get("key")
                    match = next((t for t in combined_pool if t["key"] == cur_key), combined_pool[0])
                    self._apply_theme_to_slot("dark", match)
                    self._apply_theme_to_slot("light", match)
                    self._save_state()
                elif not self._is_linked_mode():
                    cur_dark = (self.state.get("dark") or {}).get("key")
                    if dark_pool and not any(t["key"] == cur_dark for t in dark_pool):
                        self._apply_theme_to_slot("dark", dark_pool[0])
                    cur_light = (self.state.get("light") or {}).get("key")
                    if light_pool and not any(t["key"] == cur_light for t in light_pool):
                        self._apply_theme_to_slot("light", light_pool[0])
                    self._save_state()

            return self.get_payload(themes=themes)

    def get_payload(self, themes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        with self.lock:
            if themes is None:
                themes = self.discover_themes()
            dark_pool, light_pool, combined_pool = self._eligible_pools(themes)
            summaries = [self._theme_summary(t) for t in themes]
            return {
                "settings": dict(self.settings),
                "state": {
                    "dark": self.state.get("dark"),
                    "light": self.state.get("light"),
                    "lastRotatedAt": self.state.get("lastRotatedAt"),
                    "nextRotationAt": self.state.get("nextRotationAt"),
                    "nextRotationEpoch": self.state.get("nextRotationEpoch"),
                    "stepCounter": self.state.get("stepCounter", 0),
                },
                "themes": summaries,
                "stats": {
                    "totalDiscovered": len(themes),
                    "totalDark": sum(1 for t in themes if t["mode"] == "dark"),
                    "totalLight": sum(1 for t in themes if t["mode"] == "light"),
                    "eligibleDark": len(combined_pool) if self._is_linked_mode() else len(dark_pool),
                    "eligibleLight": len(combined_pool) if self._is_linked_mode() else len(light_pool),
                    "linkedMode": self._is_linked_mode(),
                },
                "serverTimeEpoch": time.time(),
            }

    def format_summary_text(self, payload: dict[str, Any]) -> str:
        st = payload["state"]
        cfg = payload["settings"]
        stats = payload["stats"]
        dark_label = (st.get("dark") or {}).get("label") or "None"
        light_label = (st.get("light") or {}).get("label") or "None"
        status = "Paused" if cfg["paused"] else f"Every {cfg['intervalMinutes']}m ({cfg['order']})"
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
        self.stop_event.set()

    def _timer_loop(self) -> None:
        while not self.stop_event.wait(5.0):
            try:
                with self.lock:
                    if self.settings.get("paused"):
                        continue
                    nxt = self.state.get("nextRotationEpoch")
                    if isinstance(nxt, (int, float)) and time.time() >= nxt:
                        self._rotate_locked(slot="both")
            except Exception as exc:
                print(f"[{SERVER_NAME}] Background rotation error: {exc}", file=sys.stderr)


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
                "enum": ["sequential", "shuffle"],
                "description": "Rotation order: sequential or shuffle.",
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
            "enabledThemes": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of enabled theme keys (<pluginDir>/<id>) for custom pool mode.",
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
                        }
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "configure_rotator",
                "title": "Configure LotR Theme Rotator",
                "description": "Update LotR Theme Rotator settings (interval, pause/resume, sequential/shuffle order, pool mode, respect system theme, or custom theme list).",
                "inputSchema": {
                    "type": "object",
                    "properties": settings_props,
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
                        }
                    },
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
        ]

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(args, dict):
            args = {}

        if name in ("open_theme_rotator", "app_get_state"):
            payload = self.engine.get_payload()
        elif name in ("rotate_theme_now", "app_rotate_now"):
            slot = str(args.get("slot") or "both")
            payload = self.engine.rotate_now(slot=slot)
        elif name in ("configure_rotator", "app_update_settings"):
            payload = self.engine.update_settings(args)
        elif name == "app_preview_theme":
            theme_key = str(args.get("themeKey") or "")
            slot = str(args.get("slot") or "auto")
            payload = self.engine.preview_theme(theme_key=theme_key, slot=slot)
        else:
            return {
                "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
                "isError": True,
            }

        return {
            "content": [{"type": "text", "text": self.engine.format_summary_text(payload)}],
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
