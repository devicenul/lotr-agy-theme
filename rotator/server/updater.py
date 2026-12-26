#!/usr/bin/env python3
"""
Stdlib-only release watcher & safe atomic plugin updater for LotR Theme Rotator.

Watches GitHub Releases for `devicenul/lotr-agy-theme` using conditional ETag
requests (`If-None-Match` -> `304 Not Modified`) and safely downloads, validates,
and atomically swaps `lotr-themes` and/or `lotr-theme-rotator` plugin directories
without touching user configuration or state.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

REPO = "devicenul/lotr-agy-theme"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPO}/releases/latest"

ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024  # 25 MiB hard cap
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB zip-bomb guard
HTTP_MAX_ATTEMPTS = 3
HTTP_TIMEOUT_SECONDS = 30

DEFAULT_CACHE_PATH = (
    Path.home() / ".gemini" / "config" / "lotr-theme-rotator" / "update_cache.json"
)

TARGETS: dict[str, dict[str, str]] = {
    "lotr-themes": {
        "asset": "lotr-themes.zip",
        "dir": "lotr-themes",
    },
    "lotr-theme-rotator": {
        "asset": "lotr-theme-rotator.zip",
        "dir": "lotr-theme-rotator",
    },
}


def utc_iso(ts: float | None = None) -> str:
    if ts is None:
        ts = time.time()
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_semver(version: Any) -> tuple[int, int, int]:
    """Parse a semver string (with optional leading v/V) into (major, minor, patch)."""
    raw = str(version or "").strip().lstrip("vV")
    match = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", raw)
    if not match:
        return (0, 0, 0)
    return (
        int(match.group(1) or 0),
        int(match.group(2) or 0),
        int(match.group(3) or 0),
    )


def format_semver_str(version: Any) -> str | None:
    raw = str(version or "").strip().lstrip("vV")
    if not raw:
        return None
    if parse_semver(raw) == (0, 0, 0) and not raw.startswith("0"):
        return None
    return raw


def is_newer_version(latest: str | None, installed: str | None) -> bool:
    """Return True iff `latest` is a strictly greater semver than `installed`."""
    if not latest or not installed:
        return False
    latest_t = parse_semver(latest)
    if latest_t == (0, 0, 0):
        return False
    return latest_t > parse_semver(installed)


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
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


def validate_release_url(url: Any) -> str | None:
    """Return sanitized GitHub release URL iff it matches ^https://github.com/ on port 443, else None."""
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not re.match(r"^https://github\.com/", cleaned):
        return None
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username or parsed.password:
        return None
    if (parsed.hostname or "").lower() != "github.com":
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port not in (None, 443):
        return None
    return cleaned


def validate_download_url(url: str) -> str:
    """Enforce strict HTTPS allowlist (default port 443 only) for release asset downloads."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Download URL must be a non-empty string")
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Disallowed URL scheme {parsed.scheme!r}; only https is permitted")
    if parsed.username or parsed.password:
        raise ValueError("Credentials in download URL are not permitted")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in download URL: {exc}") from exc
    if port not in (None, 443):
        raise ValueError(f"Disallowed port {port!r} in download URL; only 443 is permitted")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_DOWNLOAD_HOSTS:
        raise ValueError(
            f"Disallowed download host {host!r}; allowed: {sorted(ALLOWED_DOWNLOAD_HOSTS)}"
        )
    return url.strip()


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect target against the strict HTTPS allowlist."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        validate_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_download_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_AllowlistedRedirectHandler())


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return stat.S_ISLNK(mode)


def _validate_zip_member_name(name: str, expected_root: str) -> list[str]:
    """Validate a zip member path against Zip-Slip and return its relative parts under expected_root."""
    if not name or "\x00" in name:
        raise ValueError(f"Invalid zip entry name: {name!r}")
    if name.startswith(("/", "\\")):
        raise ValueError(f"Absolute path rejected in zip: {name!r}")
    # Reject Windows drive letters like C:...
    if re.match(r"^[A-Za-z]:", name):
        raise ValueError(f"Drive-qualified path rejected in zip: {name!r}")

    normalized = name.replace("\\", "/")
    raw_parts = [p for p in normalized.split("/") if p != ""]
    if not raw_parts:
        raise ValueError(f"Empty path in zip: {name!r}")
    for part in raw_parts:
        if part in (".", ".."):
            raise ValueError(f"Path traversal rejected in zip: {name!r}")

    if raw_parts[0] != expected_root:
        raise ValueError(
            f"Unexpected top-level entry {raw_parts[0]!r} in zip (expected {expected_root!r})"
        )
    return raw_parts[1:]


def validate_and_extract_zip(zip_path: Path, target: str, dest_dir: Path) -> dict[str, Any]:
    """Validate a plugin release zip (no Zip-Slip, no symlinks, valid <target>/plugin.json)
    and extract its contents into `dest_dir` (stripping the leading `<target>/` prefix).

    Returns the parsed `plugin.json` dict.
    """
    if target not in TARGETS:
        raise ValueError(f"Unknown target: {target!r}")

    manifest_member = f"{target}/plugin.json"
    manifest_data: dict[str, Any] | None = None
    total_uncompressed = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("Zip archive is empty")

        validated_entries: list[tuple[zipfile.ZipInfo, list[str]]] = []
        for info in infos:
            if _is_zip_symlink(info):
                raise ValueError(f"Symlink entry rejected in zip: {info.filename!r}")
            rel_parts = _validate_zip_member_name(info.filename, target)
            if not info.is_dir():
                total_uncompressed += max(0, info.file_size)
                if total_uncompressed > MAX_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        f"Zip uncompressed size exceeds {MAX_UNCOMPRESSED_BYTES} bytes"
                    )
            validated_entries.append((info, rel_parts))

        # Verify <target>/plugin.json exists and parses cleanly before extracting anything
        if manifest_member not in zf.namelist():
            raise ValueError(f"Missing required manifest {manifest_member!r} in zip")
        try:
            raw_manifest = zf.read(manifest_member).decode("utf-8")
            parsed = json.loads(raw_manifest)
        except Exception as exc:
            raise ValueError(f"Invalid {manifest_member}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"{manifest_member} must be a JSON object")
        if not str(parsed.get("version") or "").strip():
            raise ValueError(f"{manifest_member} missing non-empty 'version'")
        manifest_data = parsed

        # Extract cleanly into dest_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_resolved = dest_dir.resolve()
        for info, rel_parts in validated_entries:
            if not rel_parts:
                continue
            out_path = dest_dir.joinpath(*rel_parts)
            # Double-check resolved containment
            try:
                out_path.resolve().relative_to(dest_resolved)
            except ValueError as exc:
                raise ValueError(f"Extracted path escapes destination: {info.filename!r}") from exc

            if info.is_dir():
                out_path.mkdir(parents=True, exist_ok=True)
                continue

            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_fh, out_path.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
            # Preserve executable bit for scripts if set, otherwise 0o644
            unix_mode = (info.external_attr >> 16) & 0o777
            if unix_mode & 0o111:
                os.chmod(out_path, 0o755)
            else:
                os.chmod(out_path, 0o644)

    assert manifest_data is not None
    return manifest_data


def _remove_path_no_follow(path: Path, *, ignore_errors: bool = False) -> None:
    """Remove a file, symlink (without following it), or directory tree."""
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path, ignore_errors=ignore_errors)
    except OSError:
        if not ignore_errors:
            raise


def atomic_swap_directory(
    target_dir: Path,
    new_dir: Path,
    bak_dir: Path,
    *,
    replace_fn: Any = os.replace,
) -> None:
    """Atomically replace `target_dir` with `new_dir` via a backup path, with auto-rollback.

    Never follows symlinks via `.resolve()`, and handles both live and broken symlinks cleanly.

    Steps:
      1. If `target_dir` exists (or is a symlink): `replace_fn(target_dir, bak_dir)`
      2. `replace_fn(new_dir, target_dir)`
      3. On failure in step 2: roll back `bak_dir` -> `target_dir` and re-raise.
      4. On success: remove `bak_dir`.
    """
    if new_dir.is_symlink():
        raise ValueError(f"Staging directory must not be a symlink: {new_dir}")

    had_existing = target_dir.exists() or target_dir.is_symlink()
    moved_to_bak = False
    try:
        if had_existing:
            if bak_dir.exists() or bak_dir.is_symlink():
                _remove_path_no_follow(bak_dir)
            replace_fn(target_dir, bak_dir)
            moved_to_bak = True
        replace_fn(new_dir, target_dir)
    except Exception:
        if (
            moved_to_bak
            and (bak_dir.exists() or bak_dir.is_symlink())
            and not (target_dir.exists() or target_dir.is_symlink())
        ):
            try:
                os.replace(bak_dir, target_dir)
            except OSError as rb_exc:
                print(
                    f"[lotr-theme-rotator] Rollback failed for {target_dir}: {rb_exc}",
                    file=sys.stderr,
                )
        if new_dir.exists() or new_dir.is_symlink():
            _remove_path_no_follow(new_dir, ignore_errors=True)
        raise
    else:
        if moved_to_bak and (bak_dir.exists() or bak_dir.is_symlink()):
            _remove_path_no_follow(bak_dir, ignore_errors=True)


class PluginUpdater:
    """Release watcher and safe atomic updater for `lotr-themes` and `lotr-theme-rotator`."""

    def __init__(
        self,
        plugins_dir: Path,
        cache_path: Path | None = None,
        *,
        release_api_url: str = LATEST_RELEASE_URL,
        retry_backoff_base: float = 1.0,
        urlopen_fn: Any = None,
    ) -> None:
        self.plugins_dir = Path(plugins_dir).resolve()
        self.cache_path = (
            Path(cache_path).resolve() if cache_path is not None else DEFAULT_CACHE_PATH
        )
        self.release_api_url = release_api_url
        self.retry_backoff_base = float(retry_backoff_base)
        self._urlopen_fn = urlopen_fn
        self._lock = threading.RLock()
        self._check_lock = threading.RLock()
        self._pull_lock = threading.RLock()
        self._last_pull: dict[str, Any] | None = None

    def _empty_cache(self) -> dict[str, Any]:
        return {
            "etag": None,
            "latestTag": None,
            "releaseUrl": None,
            "publishedAt": None,
            "assets": {},
            "lastCheckedEpoch": None,
            "lastError": None,
        }

    def load_cache(self) -> dict[str, Any]:
        with self._lock:
            cache = self._empty_cache()
            if self.cache_path.is_file():
                try:
                    raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        for key in cache:
                            if key in raw:
                                cache[key] = raw[key]
                        if not isinstance(cache.get("assets"), dict):
                            cache["assets"] = {}
                        cache["releaseUrl"] = validate_release_url(cache.get("releaseUrl"))
                except Exception:
                    pass
            return cache

    def save_cache(self, cache: dict[str, Any]) -> None:
        with self._lock:
            atomic_write_json(self.cache_path, cache)

    def get_installed_version(self, target: str) -> tuple[bool, str | None]:
        spec = TARGETS.get(target)
        if not spec:
            return False, None
        plugin_dir = self.plugins_dir / spec["dir"]
        manifest = plugin_dir / "plugin.json"
        if not manifest.is_file():
            return False, None
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                ver = str(data.get("version") or "").strip() or None
                return True, ver
        except Exception:
            pass
        return True, None

    def is_check_due(self, interval_hours: int | float, now: float | None = None) -> bool:
        if interval_hours <= 0:
            return False
        if now is None:
            now = time.time()
        cache = self.load_cache()
        last_checked = cache.get("lastCheckedEpoch")
        if not isinstance(last_checked, (int, float)):
            return True
        return (now - float(last_checked)) >= float(interval_hours) * 3600.0

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            cache = self.load_cache()
            latest_tag = cache.get("latestTag")
            latest_ver = format_semver_str(latest_tag) if latest_tag else None
            assets = cache.get("assets") if isinstance(cache.get("assets"), dict) else {}

            targets_status: dict[str, Any] = {}
            any_update = False
            for target, spec in TARGETS.items():
                installed, installed_ver = self.get_installed_version(target)
                asset_info = assets.get(spec["asset"])
                asset_available = bool(
                    isinstance(asset_info, dict) and asset_info.get("url")
                )
                update_avail = bool(
                    installed
                    and installed_ver
                    and latest_ver
                    and asset_available
                    and is_newer_version(latest_ver, installed_ver)
                )
                if update_avail:
                    any_update = True
                targets_status[target] = {
                    "installed": installed,
                    "installedVersion": installed_ver,
                    "latestVersion": latest_ver,
                    "updateAvailable": update_avail,
                    "assetAvailable": asset_available,
                }

            last_checked = cache.get("lastCheckedEpoch")
            return {
                "repo": REPO,
                "latestTag": latest_tag,
                "releaseUrl": cache.get("releaseUrl"),
                "publishedAt": cache.get("publishedAt"),
                "lastCheckedEpoch": last_checked,
                "lastCheckedAt": (
                    utc_iso(float(last_checked))
                    if isinstance(last_checked, (int, float))
                    else None
                ),
                "lastError": cache.get("lastError"),
                "anyUpdateAvailable": any_update,
                "targets": targets_status,
                "lastPull": dict(self._last_pull) if self._last_pull else None,
            }

    def check_for_updates(
        self,
        *,
        force: bool = False,
        min_interval_hours: int | float = 12,
    ) -> dict[str, Any]:
        """Check GitHub Releases for a newer version using conditional ETag requests."""
        with self._check_lock:
            now = time.time()
            cache = self.load_cache()
            if not force and not self.is_check_due(min_interval_hours, now=now):
                status = self.get_status()
                status["notModified"] = False
                status["fromCache"] = True
                return status

            headers = {
                "Accept": "application/vnd.github+json",
                "User-Agent": "lotr-theme-rotator-updater",
            }
            if cache.get("etag"):
                headers["If-None-Match"] = str(cache["etag"])

            req = urllib.request.Request(self.release_api_url, headers=headers)
            open_fn = self._urlopen_fn or urllib.request.urlopen

            not_modified = False
            try:
                with open_fn(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                    resp_headers = getattr(resp, "headers", None)
                    etag = resp_headers.get("ETag") if resp_headers is not None else None
                    raw_body = resp.read().decode("utf-8")
                    data = json.loads(raw_body)
                    if not isinstance(data, dict):
                        raise ValueError("Unexpected GitHub release payload")

                    assets_map: dict[str, dict[str, Any]] = {}
                    target_asset_names = {spec["asset"] for spec in TARGETS.values()}
                    for asset in data.get("assets") or []:
                        if not isinstance(asset, dict):
                            continue
                        name = str(asset.get("name") or "")
                        dl_url = str(asset.get("browser_download_url") or "")
                        if name in target_asset_names and dl_url:
                            assets_map[name] = {
                                "name": name,
                                "url": dl_url,
                                "size": asset.get("size"),
                            }

                    cache["etag"] = etag or cache.get("etag")
                    cache["latestTag"] = data.get("tag_name")
                    cache["releaseUrl"] = validate_release_url(data.get("html_url"))
                    cache["publishedAt"] = data.get("published_at")
                    cache["assets"] = assets_map
                    cache["lastCheckedEpoch"] = now
                    cache["lastError"] = None
                    self.save_cache(cache)
            except urllib.error.HTTPError as exc:
                if exc.code == 304:
                    not_modified = True
                    cache["lastCheckedEpoch"] = now
                    cache["lastError"] = None
                    self.save_cache(cache)
                else:
                    cache["lastCheckedEpoch"] = now
                    cache["lastError"] = f"HTTP {exc.code}: {exc.reason}"
                    self.save_cache(cache)
            except Exception as exc:
                cache["lastCheckedEpoch"] = now
                cache["lastError"] = str(exc)
                self.save_cache(cache)

            status = self.get_status()
            status["notModified"] = not_modified
            status["fromCache"] = False
            return status

    def _download_asset(self, url: str, dest_zip: Path) -> int:
        """Download a release asset with strict HTTPS allowlist, 3x retry, and 25 MiB cap."""
        safe_url = validate_download_url(url)
        opener = _build_download_opener() if self._urlopen_fn is None else None
        last_exc: Exception | None = None

        for attempt in range(1, HTTP_MAX_ATTEMPTS + 1):
            part_path = dest_zip.with_suffix(dest_zip.suffix + ".part")
            try:
                req = urllib.request.Request(
                    safe_url,
                    headers={
                        "User-Agent": "lotr-theme-rotator-updater",
                        "Accept": "application/octet-stream",
                    },
                )
                resp_ctx = (
                    self._urlopen_fn(req, timeout=HTTP_TIMEOUT_SECONDS)
                    if self._urlopen_fn is not None
                    else opener.open(req, timeout=HTTP_TIMEOUT_SECONDS)  # type: ignore[union-attr]
                )
                with resp_ctx as resp:
                    # Also validate final URL if urlopen_fn was mocked or redirected
                    final_url = getattr(resp, "geturl", lambda: safe_url)()
                    if isinstance(final_url, str) and final_url:
                        validate_download_url(final_url)

                    resp_headers = getattr(resp, "headers", None)
                    if resp_headers is not None:
                        cl = resp_headers.get("Content-Length")
                        if cl is not None:
                            try:
                                if int(cl) > MAX_DOWNLOAD_BYTES:
                                    raise ValueError(
                                        f"Asset size {int(cl)} exceeds {MAX_DOWNLOAD_BYTES} byte limit"
                                    )
                            except ValueError as ve:
                                if "exceeds" in str(ve):
                                    raise

                    total = 0
                    with part_path.open("wb") as out_fh:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > MAX_DOWNLOAD_BYTES:
                                raise ValueError(
                                    f"Download exceeded {MAX_DOWNLOAD_BYTES} byte limit"
                                )
                            out_fh.write(chunk)
                    os.replace(part_path, dest_zip)
                    return total
            except ValueError:
                if part_path.exists():
                    try:
                        part_path.unlink()
                    except OSError:
                        pass
                raise
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if part_path.exists():
                    try:
                        part_path.unlink()
                    except OSError:
                        pass
                if 400 <= exc.code < 500 and exc.code != 429:
                    raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if part_path.exists():
                    try:
                        part_path.unlink()
                    except OSError:
                        pass

            if attempt < HTTP_MAX_ATTEMPTS and self.retry_backoff_base > 0:
                time.sleep(self.retry_backoff_base * (2 ** (attempt - 1)))

        assert last_exc is not None
        raise last_exc

    def _pull_single_target(
        self,
        target: str,
        asset_url: str,
        *,
        swap_lock: Any = None,
    ) -> dict[str, Any]:
        spec = TARGETS[target]
        target_dir = self.plugins_dir / spec["dir"]
        pid = os.getpid()
        nonce = secrets.token_hex(4)
        new_dir = self.plugins_dir / f".{spec['dir']}.new.{pid}.{nonce}"
        bak_dir = self.plugins_dir / f".{spec['dir']}.bak.{pid}.{nonce}"

        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix=f".lotr-update-{target}-"))
        try:
            zip_path = staging_dir / spec["asset"]
            size_bytes = self._download_asset(asset_url, zip_path)

            if new_dir.exists() or new_dir.is_symlink():
                _remove_path_no_follow(new_dir)
            manifest = validate_and_extract_zip(zip_path, target, new_dir)

            lock_ctx = swap_lock if swap_lock is not None else contextlib.nullcontext()
            with lock_ctx:
                atomic_swap_directory(target_dir, new_dir, bak_dir)
            return {
                "target": target,
                "version": str(manifest.get("version") or ""),
                "bytes": size_bytes,
                "path": str(target_dir),
            }
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)
            if new_dir.exists() or new_dir.is_symlink():
                _remove_path_no_follow(new_dir, ignore_errors=True)

    def pull_update(
        self,
        target: str = "all",
        *,
        force_refresh: bool = False,
        swap_lock: Any = None,
    ) -> dict[str, Any]:
        """Download, validate, and atomically install updates for target plugin(s)."""
        if target not in ("lotr-themes", "lotr-theme-rotator", "all"):
            raise ValueError(
                f"Invalid update target {target!r}; expected 'lotr-themes', 'lotr-theme-rotator', or 'all'"
            )

        with self._pull_lock:
            cache = self.load_cache()
            if force_refresh or not cache.get("assets"):
                self.check_for_updates(force=True)
                cache = self.load_cache()

            assets = cache.get("assets") if isinstance(cache.get("assets"), dict) else {}
            status_before = self.get_status()

            if target == "all":
                targets_to_pull = [
                    t
                    for t in ("lotr-themes", "lotr-theme-rotator")
                    if status_before["targets"][t]["updateAvailable"]
                ]
                # If none flagged as newer, pull whichever targets are installed & have assets
                if not targets_to_pull:
                    targets_to_pull = [
                        t
                        for t in ("lotr-themes", "lotr-theme-rotator")
                        if status_before["targets"][t]["installed"]
                        and status_before["targets"][t]["assetAvailable"]
                    ]
            else:
                targets_to_pull = [target]

            results: list[dict[str, Any]] = []
            for t in targets_to_pull:
                asset_name = TARGETS[t]["asset"]
                asset_info = assets.get(asset_name)
                asset_url = (
                    asset_info.get("url") if isinstance(asset_info, dict) else None
                )
                if not asset_url:
                    raise ValueError(
                        f"Release asset {asset_name!r} not found in latest release metadata"
                    )
                results.append(
                    self._pull_single_target(t, str(asset_url), swap_lock=swap_lock)
                )

            updated_names = [r["target"] for r in results]
            pull_record = {
                "target": target,
                "updated": updated_names,
                "requiresReload": "lotr-theme-rotator" in updated_names,
                "themesUpdated": "lotr-themes" in updated_names,
                "results": results,
                "at": utc_iso(),
            }
            with self._lock:
                self._last_pull = pull_record

            return {
                **pull_record,
                "status": self.get_status(),
            }
