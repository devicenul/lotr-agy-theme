#!/usr/bin/env python3
"""
Stdlib-only uber-bundle builder for Middle-earth Themes (lotr-agy-theme).

Fetches the latest GitHub Release zip from every upstream repo listed in
sources.json, merges all themes/*.json and assets/*.svg into one unified
Antigravity plugin bundle, validates zero collisions / <= 32 themes /
XML well-formedness / <= 512 KiB per SVG, and outputs dist/lotr-themes.zip
plus dist/bundle-manifest.md (for GitHub Release notes).
"""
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
MANIFEST_MD = DIST_DIR / "bundle-manifest.md"
MAX_THEMES = 32
MAX_SVG_BYTES = 512 * 1024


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


def main() -> int:
    sources = json.loads(SOURCES_FILE.read_text(encoding="utf-8"))["plugins"]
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

    manifest_text = (
        "## Included Upstream Releases\n\n"
        "| Repository | Version | Themes |\n"
        "| --- | --- | --- |\n"
        + "\n".join(manifest_rows)
        + f"\n\n**Total:** {total_themes} themes, {total_assets} animated SVG wallpapers "
        f"(`{ZIP_PATH.stat().st_size / 1024:.1f} KiB` zip).\n"
    )
    MANIFEST_MD.write_text(manifest_text, encoding="utf-8")
    shutil.rmtree(tmp_dir)

    print(f"Bundled {total_themes} themes + {total_assets} SVGs into {ZIP_PATH} ({ZIP_PATH.stat().st_size / 1024:.1f} KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
