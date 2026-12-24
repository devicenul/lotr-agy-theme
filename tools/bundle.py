#!/usr/bin/env python3
"""
Stdlib-only uber-bundle builder for Middle-earth Themes (lotr-agy-theme).

Fetches the latest GitHub Release zip from every upstream repo listed in
sources.json, merges all themes/*.json and assets/*.svg into one unified
Antigravity plugin bundle, validates zero collisions / <= 32 themes /
XML well-formedness / <= 512 KiB per SVG, and outputs dist/lotr-themes.zip
plus dist/bundle-manifest.md (for GitHub Release notes).
"""
import ast
import json
import os
import shutil
import sys
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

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

ROTATOR_REQUIRED_FILES = [
    "plugin.json",
    "mcp_config.json",
    "README.md",
    "themes/rotator-dark.json",
    "themes/rotator-light.json",
    "assets/.gitkeep",
    "assets/logo.svg",
    "server/rotator_mcp.py",
    "ui/app.html",
]


def gh_headers() -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "lotr-agy-theme-bundler",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers=gh_headers())
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers=gh_headers())
    with urllib.request.urlopen(req, timeout=60) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)


def build_rotator_zip() -> int:
    """Validate and package rotator/ into dist/lotr-theme-rotator.zip."""
    if not ROTATOR_SRC_DIR.is_dir():
        print(f"ERROR: Companion plugin directory not found: {ROTATOR_SRC_DIR}", file=sys.stderr)
        return 1

    DIST_DIR.mkdir(parents=True, exist_ok=True)

    for rel in ROTATOR_REQUIRED_FILES:
        full = ROTATOR_SRC_DIR / rel
        if not full.is_file():
            print(f"ERROR: Missing required rotator file: {full}", file=sys.stderr)
            return 1

    # Validate JSON manifests & theme slots
    for rel in (
        "plugin.json",
        "mcp_config.json",
        "themes/rotator-dark.json",
        "themes/rotator-light.json",
    ):
        json.loads((ROTATOR_SRC_DIR / rel).read_text(encoding="utf-8"))

    # Validate Python MCP server syntax
    server_src = (ROTATOR_SRC_DIR / "server" / "rotator_mcp.py").read_text(encoding="utf-8")
    ast.parse(server_src, filename="rotator_mcp.py")

    # Validate logo SVG well-formedness & size
    logo_bytes = (ROTATOR_SRC_DIR / "assets" / "logo.svg").read_bytes()
    assert 0 < len(logo_bytes) <= MAX_SVG_BYTES, (
        f"rotator/assets/logo.svg size out of bounds: {len(logo_bytes)}"
    )
    logo_text = logo_bytes.decode("utf-8")
    assert "<!DOCTYPE" not in logo_text and "<script" not in logo_text.lower()
    logo_root = ET.fromstring(logo_text)
    assert logo_root.tag == "{http://www.w3.org/2000/svg}svg"

    # Validate bundled MCP App HTML size and non-emptiness
    app_html = (ROTATOR_SRC_DIR / "ui" / "app.html").read_bytes()
    assert 0 < len(app_html) <= MAX_APP_HTML_BYTES, (
        f"rotator/ui/app.html size out of bounds: {len(app_html)}"
    )

    with zipfile.ZipFile(
        ROTATOR_ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as out_zf:
        for rel in ROTATOR_REQUIRED_FILES:
            src_path = ROTATOR_SRC_DIR / rel
            arcname = Path("lotr-theme-rotator") / rel
            out_zf.write(src_path, arcname)

    print(
        f"Packaged companion plugin into {ROTATOR_ZIP_PATH} "
        f"({ROTATOR_ZIP_PATH.stat().st_size / 1024:.1f} KiB)"
    )
    return 0


def main() -> int:
    if "--rotator-only" in sys.argv[1:]:
        return build_rotator_zip()

    raw_sources = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))
    sources = raw_sources["plugins"]
    companions = raw_sources.get("companions", [])
    tmp_dir = DIST_DIR / "_downloads"

    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR)
    (BUNDLE_DIR / "themes").mkdir(parents=True, exist_ok=True)
    (BUNDLE_DIR / "assets").mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(ROOT / "plugin.json", BUNDLE_DIR / "plugin.json")
    shutil.copy2(ROOT / "README.md", BUNDLE_DIR / "README.md")

    seen_themes = {}
    seen_assets = {}
    manifest_rows = []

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
            print(f"ERROR: Asset {asset_name} not found in {repo}@{tag}", file=sys.stderr)
            return 1

        zip_file = tmp_dir / f"{repo.replace('/', '_')}_{tag}.zip"
        print(f"Fetching {repo}@{tag} ({asset_name})...")
        download_file(dl_url, zip_file)

        theme_ids = []
        with zipfile.ZipFile(zip_file, "r") as zf:
            for member in zf.namelist():
                if member.endswith("/"):
                    continue
                parts = Path(member).parts
                # Expected layout: <plugin-dir>/themes/<file>.json or <plugin-dir>/assets/<file>.svg
                if len(parts) == 3 and parts[1] == "themes" and parts[2].endswith(".json"):
                    fname = parts[2]
                    if fname in seen_themes:
                        print(f"ERROR: Duplicate theme file {fname} ({seen_themes[fname]} vs {repo})", file=sys.stderr)
                        return 1
                    seen_themes[fname] = repo
                    raw = zf.read(member)
                    data = json.loads(raw.decode("utf-8"))
                    theme_ids.append(f"`{data.get('id', fname)}` ({data.get('mode', 'dark')})")
                    (BUNDLE_DIR / "themes" / fname).write_bytes(raw)
                elif len(parts) == 3 and parts[1] == "assets" and parts[2].endswith(".svg"):
                    fname = parts[2]
                    if fname in seen_assets:
                        print(f"ERROR: Duplicate asset file {fname} ({seen_assets[fname]} vs {repo})", file=sys.stderr)
                        return 1
                    seen_assets[fname] = repo
                    raw = zf.read(member)
                    assert len(raw) <= MAX_SVG_BYTES, f"{fname} exceeds 512 KiB cap: {len(raw)}"
                    text = raw.decode("utf-8")
                    assert "<!DOCTYPE" not in text and "<script" not in text.lower()
                    root = ET.fromstring(text)
                    assert root.tag == "{http://www.w3.org/2000/svg}svg"
                    (BUNDLE_DIR / "assets" / fname).write_bytes(raw)

        manifest_rows.append(
            f"| [{repo}](https://github.com/{repo}) | [{tag}](https://github.com/{repo}/releases/tag/{tag}) | {', '.join(sorted(theme_ids))} |"
        )

    total_themes = len(seen_themes)
    total_assets = len(seen_assets)
    assert 1 <= total_themes <= MAX_THEMES, f"Theme count {total_themes} out of bounds (1..{MAX_THEMES})"

    # Verify every wallpaper src in every bundled theme exists in BUNDLE_DIR
    for tf in sorted((BUNDLE_DIR / "themes").glob("*.json")):
        data = json.loads(tf.read_text(encoding="utf-8"))
        for surface, wp in data.get("wallpapers", {}).items():
            target = BUNDLE_DIR / wp["src"]
            assert target.is_file(), f"{tf.name} wallpaper.{surface} missing: {wp['src']}"

    # Package dist/lotr-themes.zip
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as out_zf:
        for path in sorted(BUNDLE_DIR.rglob("*")):
            if path.is_file():
                out_zf.write(path, path.relative_to(DIST_DIR))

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
            print(f"ERROR: Companion asset {asset_name} not found in {repo}@{tag}", file=sys.stderr)
            return 1
        out_zip = DIST_DIR / asset_name
        print(f"Fetching companion {repo}@{tag} ({asset_name})...")
        download_file(dl_url, out_zip)
        with zipfile.ZipFile(out_zip, "r") as zf:
            names = zf.namelist()
            assert any(n == "plugin.json" or n.endswith("/plugin.json") for n in names), (
                f"{asset_name} missing plugin.json"
            )
        companion_lines.append(
            f"- **`{asset_name}`** (`{out_zip.stat().st_size / 1024:.1f} KiB`, from "
            f"[{repo}@{tag}](https://github.com/{repo}/releases/tag/{tag})) — {desc}"
        )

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
    shutil.rmtree(tmp_dir)

    print(f"Bundled {total_themes} themes + {total_assets} SVGs into {ZIP_PATH} ({ZIP_PATH.stat().st_size / 1024:.1f} KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
