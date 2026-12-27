#!/usr/bin/env python3
"""
Stdlib-only uber-bundle builder for Middle-earth Themes (lotr-agy-theme).

Fetches the latest GitHub Release zip from every upstream repo listed in
sources.json, merges all themes/*.json and assets/*.svg into one unified
Antigravity plugin bundle, validates zero collisions / <= 32 themes /
schema / orphaned SVGs / SVG security / <= 512 KiB per SVG / rotator version parity,
and outputs deterministic dist/lotr-themes.zip, dist/lotr-theme-rotator.zip,
plus dist/bundle-manifest.md (for GitHub Release notes).
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SOURCES_FILE = ROOT / "sources.json"
DIST_DIR = ROOT / "dist"
BUNDLE_DIR = DIST_DIR / "lotr-themes"
ZIP_PATH = DIST_DIR / "lotr-themes.zip"
ROTATOR_SRC_DIR = ROOT / "rotator"
ROTATOR_ZIP_PATH = DIST_DIR / "lotr-theme-rotator.zip"
MANIFEST_MD = DIST_DIR / "bundle-manifest.md"
MAX_THEMES = 32
MAX_SVG_BYTES = 512 * 1024
MAX_APP_HTML_BYTES = 10 * 1024 * 1024
DETERMINISTIC_ZIP_DT = (2025, 1, 1, 0, 0, 0)
HTTP_MAX_ATTEMPTS = 3

ROTATOR_REQUIRED_FILES = [
    "plugin.json",
    "mcp_config.json",
    "README.md",
    "themes/rotator-dark.json",
    "themes/rotator-light.json",
    "assets/.gitkeep",
    "assets/logo.svg",
    "server/launch_mcp.mjs",
    "server/rotator_mcp.py",
    "server/updater.py",
    "ui/app.html",
]

EVENT_ATTR_RE = re.compile(r"^on[a-z]+$", re.IGNORECASE)
EXTERNAL_HREF_RE = re.compile(r"^\s*(?:https?:)?//", re.IGNORECASE)
DATA_SVG_RE = re.compile(r"data\s*:\s*image/svg\+xml", re.IGNORECASE)
STYLE_EXTERNAL_URL_RE = re.compile(
    r"url\s*\(\s*['\"]?\s*(?:(?:https?:)?//|javascript:|data\s*:\s*image/svg\+xml)",
    re.IGNORECASE,
)
APP_TS_VERSION_RE = re.compile(r'new\s+App\s*\(\s*\{[^}]*version\s*:\s*"([^"]+)"')


def gh_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "lotr-agy-theme-bundler",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _retry_http(label: str, fn: Any) -> Any:
    last_exc: Exception | None = None
    for attempt in range(1, HTTP_MAX_ATTEMPTS + 1):
        try:
            return fn()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            # Don't retry client 4xx errors other than 429 Too Many Requests
            if 400 <= exc.code < 500 and exc.code != 429:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
        if attempt < HTTP_MAX_ATTEMPTS:
            backoff = 2 ** (attempt - 1)
            print(
                f"WARN: {label} failed (attempt {attempt}/{HTTP_MAX_ATTEMPTS}): {last_exc}; "
                f"retrying in {backoff}s...",
                file=sys.stderr,
            )
            time.sleep(backoff)
    assert last_exc is not None
    raise last_exc


def fetch_json(url: str) -> dict[str, Any]:
    def _do() -> dict[str, Any]:
        req = urllib.request.Request(url, headers=gh_headers())
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    return _retry_http(f"GET {url}", _do)


def download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")

    def _do() -> None:
        req = urllib.request.Request(url, headers=gh_headers())
        with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:
            shutil.copyfileobj(resp, out)
        tmp.replace(dest)

    try:
        _retry_http(f"DOWNLOAD {url}", _do)
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def write_deterministic_zip_entry(zf: zipfile.ZipFile, src_path: Path, arcname: Path | str) -> None:
    """Write a file into a ZipFile with deterministic timestamp and permissions."""
    info = zipfile.ZipInfo(
        filename=str(arcname).replace(os.sep, "/"),
        date_time=DETERMINISTIC_ZIP_DT,
    )
    info.compress_type = zipfile.ZIP_DEFLATED
    mode = 0o755 if info.filename.endswith((".py", ".mjs")) else 0o644
    info.external_attr = mode << 16
    zf.writestr(info, src_path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def validate_svg(label: str, raw: bytes, errors: list[str]) -> None:
    """Validate SVG size, well-formedness, viewBox, and security constraints."""
    if not (0 < len(raw) <= MAX_SVG_BYTES):
        errors.append(f"{label}: size out of bounds ({len(raw)} bytes, max {MAX_SVG_BYTES})")
        return
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"{label}: invalid UTF-8 ({exc})")
        return

    lower = text.lower()
    if "<!doctype" in lower:
        errors.append(f"{label}: disallowed <!DOCTYPE declaration")
    if "<script" in lower:
        errors.append(f"{label}: disallowed <script> tag")
    if "<foreignobject" in lower:
        errors.append(f"{label}: disallowed <foreignObject> tag")
    if "javascript:" in lower:
        errors.append(f"{label}: disallowed javascript: URI")
    if DATA_SVG_RE.search(text):
        errors.append(f"{label}: disallowed data:image/svg+xml URI")

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        errors.append(f"{label}: malformed XML ({exc})")
        return

    if root.tag != "{http://www.w3.org/2000/svg}svg":
        errors.append(f"{label}: unexpected root tag {root.tag!r} (expected SVG)")
    if not root.attrib.get("viewBox"):
        errors.append(f"{label}: missing required viewBox attribute on <svg>")

    for elem in root.iter():
        tag_local = elem.tag.rsplit("}", 1)[-1].lower()
        if tag_local == "script":
            errors.append(f"{label}: disallowed <script> element")
        if tag_local == "foreignobject":
            errors.append(f"{label}: disallowed <foreignObject> element")
        if tag_local == "style" and elem.text and STYLE_EXTERNAL_URL_RE.search(elem.text):
            errors.append(f"{label}: disallowed external or unsafe url() in <style>")
        if tag_local == "mask" and elem.attrib.get("maskUnits") != "userSpaceOnUse":
            mask_id = elem.attrib.get("id", "<unnamed>")
            errors.append(
                f"{label}: <mask id={mask_id!r}> must specify maskUnits='userSpaceOnUse' "
                "(default objectBoundingBox clips animated elements)"
            )
        for attr_name, attr_val in elem.attrib.items():
            attr_local = attr_name.rsplit("}", 1)[-1]
            attr_lower = attr_local.lower()
            if EVENT_ATTR_RE.match(attr_local):
                errors.append(f"{label}: disallowed inline event handler attribute {attr_local!r}")
            if "javascript:" in attr_val.lower():
                errors.append(f"{label}: disallowed javascript: value in attribute {attr_local!r}")
            if DATA_SVG_RE.search(attr_val):
                errors.append(f"{label}: disallowed data:image/svg+xml in attribute {attr_local!r}")
            if STYLE_EXTERNAL_URL_RE.search(attr_val):
                errors.append(f"{label}: disallowed external or unsafe url() in attribute {attr_local!r}")
            if tag_local in ("image", "use", "feimage") and attr_lower == "href":
                if EXTERNAL_HREF_RE.match(attr_val):
                    errors.append(f"{label}: disallowed external <{tag_local} href={attr_val!r}>")


def validate_theme_schema(label: str, data: Any, errors: list[str]) -> None:
    if not isinstance(data, dict):
        errors.append(f"{label}: theme JSON root must be an object")
        return
    for field in ("id", "label"):
        val = data.get(field)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{label}: missing or empty required string field {field!r}")
    mode = data.get("mode")
    if mode not in ("dark", "light"):
        errors.append(f"{label}: invalid or missing 'mode' ({mode!r}; expected 'dark' or 'light')")
    seeds = data.get("seeds")
    if not isinstance(seeds, dict) or not seeds:
        errors.append(f"{label}: missing or empty required object field 'seeds'")
    wallpapers = data.get("wallpapers")
    if not isinstance(wallpapers, dict) or not wallpapers:
        errors.append(f"{label}: missing or empty required object field 'wallpapers'")


def print_error_summary(context: str, errors: list[str]) -> int:
    print(f"\nERROR: {context} failed with {len(errors)} validation error(s):", file=sys.stderr)
    for idx, err in enumerate(errors, 1):
        print(f"  {idx}. {err}", file=sys.stderr)
    return 1


def build_rotator_zip() -> int:
    """Validate and package rotator/ into dist/lotr-theme-rotator.zip."""
    errors: list[str] = []

    if not ROTATOR_SRC_DIR.is_dir():
        return print_error_summary("Rotator build", [f"Companion plugin directory not found: {ROTATOR_SRC_DIR}"])

    DIST_DIR.mkdir(parents=True, exist_ok=True)

    for rel in ROTATOR_REQUIRED_FILES:
        full = ROTATOR_SRC_DIR / rel
        if not full.is_file():
            errors.append(f"Missing required rotator file: {full}")

    if errors:
        return print_error_summary("Rotator build", errors)

    # Validate JSON manifests & theme slots
    plugin_manifest: dict[str, Any] = {}
    for rel in (
        "plugin.json",
        "mcp_config.json",
        "themes/rotator-dark.json",
        "themes/rotator-light.json",
    ):
        try:
            parsed = json.loads((ROTATOR_SRC_DIR / rel).read_text(encoding="utf-8"))
            if rel == "plugin.json" and isinstance(parsed, dict):
                plugin_manifest = parsed
        except Exception as exc:
            errors.append(f"rotator/{rel}: invalid JSON ({exc})")

    # Validate rotator version parity across plugin.json, ui-src/app.ts, and ui-src/package.json
    plugin_version = str(plugin_manifest.get("version") or "").strip()
    if not plugin_version:
        errors.append("rotator/plugin.json: missing 'version'")
    else:
        app_ts_path = ROTATOR_SRC_DIR / "ui-src" / "app.ts"
        if app_ts_path.is_file():
            m = APP_TS_VERSION_RE.search(app_ts_path.read_text(encoding="utf-8"))
            if not m:
                errors.append("rotator/ui-src/app.ts: could not locate App version string")
            elif m.group(1) != plugin_version:
                errors.append(
                    f"Version mismatch: rotator/plugin.json={plugin_version!r} vs "
                    f"rotator/ui-src/app.ts={m.group(1)!r}"
                )
        pkg_json_path = ROTATOR_SRC_DIR / "ui-src" / "package.json"
        if pkg_json_path.is_file():
            try:
                pkg = json.loads(pkg_json_path.read_text(encoding="utf-8"))
                pkg_ver = str(pkg.get("version") or "").strip() if isinstance(pkg, dict) else ""
                if pkg_ver and pkg_ver != plugin_version:
                    errors.append(
                        f"Version mismatch: rotator/plugin.json={plugin_version!r} vs "
                        f"rotator/ui-src/package.json={pkg_ver!r}"
                    )
            except Exception as exc:
                errors.append(f"rotator/ui-src/package.json: invalid JSON ({exc})")

    # Validate Python MCP server & updater syntax
    for py_rel in ("server/rotator_mcp.py", "server/updater.py"):
        try:
            py_src = (ROTATOR_SRC_DIR / py_rel).read_text(encoding="utf-8")
            ast.parse(py_src, filename=py_rel)
        except SyntaxError as exc:
            errors.append(f"rotator/{py_rel}: syntax error ({exc})")

    # Validate logo SVG well-formedness, viewBox, security & size
    logo_bytes = (ROTATOR_SRC_DIR / "assets" / "logo.svg").read_bytes()
    validate_svg("rotator/assets/logo.svg", logo_bytes, errors)

    # Validate bundled MCP App HTML size and non-emptiness
    app_html = (ROTATOR_SRC_DIR / "ui" / "app.html").read_bytes()
    if not (0 < len(app_html) <= MAX_APP_HTML_BYTES):
        errors.append(
            f"rotator/ui/app.html: size out of bounds ({len(app_html)} bytes, max {MAX_APP_HTML_BYTES})"
        )

    if errors:
        return print_error_summary("Rotator build", errors)

    with zipfile.ZipFile(
        ROTATOR_ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as out_zf:
        for rel in sorted(ROTATOR_REQUIRED_FILES):
            src_path = ROTATOR_SRC_DIR / rel
            arcname = Path("lotr-theme-rotator") / rel
            write_deterministic_zip_entry(out_zf, src_path, arcname)

    print(
        f"Packaged companion plugin into {ROTATOR_ZIP_PATH} "
        f"({ROTATOR_ZIP_PATH.stat().st_size / 1024:.1f} KiB)"
    )
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build Middle-earth Antigravity theme bundles.")
    parser.add_argument(
        "--rotator-only",
        action="store_true",
        help="Only validate and package the LotR Theme Rotator companion plugin.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Optional local cache directory for downloaded upstream release zips.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.rotator_only:
        return build_rotator_zip()

    errors: list[str] = []
    raw_sources = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    sources = raw_sources["plugins"]
    companions = raw_sources.get("companions", [])
    cache_dir: Path | None = args.cache_dir.resolve() if args.cache_dir else None
    dist_resolved = DIST_DIR.resolve()
    if cache_dir is not None:
        try:
            cache_dir.relative_to(dist_resolved)
            return print_error_summary(
                "Bundle build",
                [f"--cache-dir ({cache_dir}) must not be inside DIST_DIR ({dist_resolved})"],
            )
        except ValueError:
            pass
    tmp_dir = DIST_DIR / "_downloads"

    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR)
    (BUNDLE_DIR / "themes").mkdir(parents=True, exist_ok=True)
    (BUNDLE_DIR / "assets").mkdir(parents=True, exist_ok=True)
    if cache_dir:
        cache_dir.mkdir(parents=True, exist_ok=True)
    else:
        tmp_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(ROOT / "plugin.json", BUNDLE_DIR / "plugin.json")
    shutil.copy2(ROOT / "README.md", BUNDLE_DIR / "README.md")

    seen_themes: dict[str, str] = {}
    seen_theme_ids: dict[str, str] = {}
    seen_assets: dict[str, str] = {}
    manifest_rows: list[str] = []

    for entry in sources:
        repo = entry["repo"]
        asset_name = entry["asset"]
        rel = fetch_json(f"https://api.github.com/repos/{repo}/releases/latest")
        tag = rel["tag_name"]
        dl_url = None
        for a in rel.get("assets", []):
            if a["name"] == asset_name:
                dl_url = a["browser_download_url"]
                break
        if not dl_url:
            errors.append(f"Asset {asset_name} not found in {repo}@{tag}")
            continue

        download_root = cache_dir if cache_dir else tmp_dir
        zip_file = download_root / f"{repo.replace('/', '_')}_{tag}.zip"
        if cache_dir and zip_file.is_file():
            print(f"Using cached {repo}@{tag} ({zip_file.name})...")
        else:
            print(f"Fetching {repo}@{tag} ({asset_name})...")
            download_file(dl_url, zip_file)

        theme_ids: list[str] = []
        with zipfile.ZipFile(zip_file, "r") as zf:
            for member in zf.namelist():
                if member.endswith("/"):
                    continue
                parts = Path(member).parts
                # Expected layout: <plugin-dir>/themes/<file>.json or <plugin-dir>/assets/<file>.svg
                if len(parts) == 3 and parts[1] == "themes" and parts[2].endswith(".json"):
                    fname = parts[2]
                    if fname in seen_themes:
                        errors.append(f"Duplicate theme file {fname} ({seen_themes[fname]} vs {repo})")
                        continue
                    seen_themes[fname] = repo
                    raw = zf.read(member)
                    try:
                        data = json.loads(raw.decode("utf-8"))
                    except Exception as exc:
                        errors.append(f"{repo}/{fname}: invalid JSON ({exc})")
                        continue
                    validate_theme_schema(f"{repo}/{fname}", data, errors)
                    if not isinstance(data, dict):
                        continue
                    tid = str(data.get("id") or "").strip().lower()
                    if tid:
                        if tid in seen_theme_ids:
                            errors.append(
                                f"Duplicate theme id {tid!r} ({seen_theme_ids[tid]} vs {repo}/{fname})"
                            )
                        else:
                            seen_theme_ids[tid] = f"{repo}/{fname}"
                    theme_ids.append(f"`{data.get('id', fname)}` ({data.get('mode', 'dark')})")
                    (BUNDLE_DIR / "themes" / fname).write_bytes(raw)
                elif len(parts) == 3 and parts[1] == "assets" and parts[2].endswith(".svg"):
                    fname = parts[2]
                    if fname in seen_assets:
                        errors.append(f"Duplicate asset file {fname} ({seen_assets[fname]} vs {repo})")
                        continue
                    seen_assets[fname] = repo
                    raw = zf.read(member)
                    validate_svg(f"{repo}/assets/{fname}", raw, errors)
                    (BUNDLE_DIR / "assets" / fname).write_bytes(raw)

        manifest_rows.append(
            f"| [{repo}](https://github.com/{repo}) | [{tag}](https://github.com/{repo}/releases/tag/{tag}) | {', '.join(sorted(theme_ids))} |"
        )

    total_themes = len(seen_themes)
    total_assets = len(seen_assets)
    if not (1 <= total_themes <= MAX_THEMES):
        errors.append(f"Theme count {total_themes} out of bounds (expected 1..{MAX_THEMES})")

    # Verify every wallpaper src in every bundled theme exists in BUNDLE_DIR and track referenced SVGs
    referenced_assets: set[str] = set()
    for tf in sorted((BUNDLE_DIR / "themes").glob("*.json")):
        try:
            data = json.loads(tf.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"{tf.name}: invalid JSON ({exc})")
            continue
        if not isinstance(data, dict):
            errors.append(f"{tf.name}: theme JSON root must be an object")
            continue
        wallpapers = data.get("wallpapers")
        if not isinstance(wallpapers, dict):
            continue
        for surface, wp in wallpapers.items():
            if not isinstance(wp, dict) or not isinstance(wp.get("src"), str):
                errors.append(f"{tf.name}: wallpaper.{surface} missing string 'src'")
                continue
            target = (BUNDLE_DIR / wp["src"]).resolve()
            try:
                rel_target = target.relative_to(BUNDLE_DIR.resolve())
            except ValueError:
                errors.append(f"{tf.name}: wallpaper.{surface} path escapes bundle dir: {wp['src']}")
                continue
            if not target.is_file():
                errors.append(f"{tf.name}: wallpaper.{surface} missing file: {wp['src']}")
            elif rel_target.parts and rel_target.parts[0] == "assets":
                referenced_assets.add(rel_target.name)

    # Detect orphaned SVGs in BUNDLE_DIR/assets/
    for svg_file in sorted((BUNDLE_DIR / "assets").glob("*.svg")):
        if svg_file.name == "logo.svg":
            continue
        if svg_file.name not in referenced_assets:
            errors.append(f"Orphaned SVG asset not referenced by any theme: assets/{svg_file.name}")

    if errors:
        return print_error_summary("Bundle build", errors)

    # Package deterministic dist/lotr-themes.zip
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as out_zf:
        for path in sorted(BUNDLE_DIR.rglob("*")):
            if path.is_file():
                write_deterministic_zip_entry(out_zf, path, path.relative_to(DIST_DIR))

    rc = build_rotator_zip()
    if rc != 0:
        return rc

    companion_lines = [
        f"- **`lotr-theme-rotator.zip`** (`{ROTATOR_ZIP_PATH.stat().st_size / 1024:.1f} KiB`) — "
        "LotR Theme Rotator with interactive sidecar & sidebar UI (automatically rotates through your installed Middle-earth themes)."
    ]
    for comp in companions:
        repo = comp["repo"]
        asset_name = comp["asset"]
        desc = comp.get("description", "")
        rel = fetch_json(f"https://api.github.com/repos/{repo}/releases/latest")
        tag = rel["tag_name"]
        dl_url = None
        for a in rel.get("assets", []):
            if a["name"] == asset_name:
                dl_url = a["browser_download_url"]
                break
        if not dl_url:
            errors.append(f"Companion asset {asset_name} not found in {repo}@{tag}")
            continue
        out_zip = DIST_DIR / asset_name
        cached_zip = (cache_dir / f"{repo.replace('/', '_')}_{tag}_{asset_name}") if cache_dir else None
        if cached_zip and cached_zip.is_file():
            print(f"Using cached companion {repo}@{tag} ({cached_zip.name})...")
            shutil.copy2(cached_zip, out_zip)
        else:
            print(f"Fetching companion {repo}@{tag} ({asset_name})...")
            download_file(dl_url, out_zip)
            if cached_zip:
                shutil.copy2(out_zip, cached_zip)
        with zipfile.ZipFile(out_zip, "r") as zf:
            names = zf.namelist()
            if not any(n == "plugin.json" or n.endswith("/plugin.json") for n in names):
                errors.append(f"{asset_name} missing plugin.json")
                continue
        companion_lines.append(
            f"- **`{asset_name}`** (`{out_zip.stat().st_size / 1024:.1f} KiB`, from "
            f"[{repo}@{tag}](https://github.com/{repo}/releases/tag/{tag})) — {desc}"
        )

    if errors:
        return print_error_summary("Companion packaging", errors)

    manifest_text = (
        "## Included Upstream Releases\n\n"
        "| Repository | Version | Themes |\n"
        "| --- | --- | --- |\n"
        + "\n".join(manifest_rows)
        + f"\n\n**Total:** {total_themes} themes, {total_assets} animated SVG wallpapers "
        f"(`{ZIP_PATH.stat().st_size / 1024:.1f} KiB` zip).\n\n"
        "## Companion Plugins\n\n"
        + "\n".join(companion_lines)
        + "\n"
    )
    MANIFEST_MD.write_text(manifest_text, encoding="utf-8")
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)

    print(f"Bundled {total_themes} themes + {total_assets} SVGs into {ZIP_PATH} ({ZIP_PATH.stat().st_size / 1024:.1f} KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
