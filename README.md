# Middle-earth Themes (`lotr-agy-theme`)

One plugin to rule them all — an automated Antigravity UI theme bundle that pulls the latest GitHub Releases from all **9 Middle-earth theme repos** (**16 Light & Dark themes** total) and repackages them into a single, ready-to-install zip.

## Included Locations

| Location | Modes | Upstream Repo |
| --- | --- | --- |
| **Plains of Mordor** | Dark only *(one does not simply...)* | [devicenul/mordor-agy-theme](https://github.com/devicenul/mordor-agy-theme) |
| **The Shire** | Light & Dark | [devicenul/shire-theme-agy](https://github.com/devicenul/shire-theme-agy) |
| **Rivendell** | Light & Dark | [devicenul/rivendell-agy-theme](https://github.com/devicenul/rivendell-agy-theme) |
| **Minas Tirith** | Light & Dark | [devicenul/minas-tirith-agy-theme](https://github.com/devicenul/minas-tirith-agy-theme) |
| **Lothlórien** | Light & Dark | [devicenul/lothlorien-agy-theme](https://github.com/devicenul/lothlorien-agy-theme) |
| **Mines of Moria** | Dark only *(3 miles underground)* | [devicenul/moria-agy-theme](https://github.com/devicenul/moria-agy-theme) |
| **The Grey Havens** | Light & Dark | [devicenul/grey-havens-agy-theme](https://github.com/devicenul/grey-havens-agy-theme) |
| **Isengard** | Light & Dark | [devicenul/isengard-agy-theme](https://github.com/devicenul/isengard-agy-theme) |
| **Bag End Study** | Light & Dark | [devicenul/hobbit-hole-agy-theme](https://github.com/devicenul/hobbit-hole-agy-theme) |

## How to Install

1. Download `lotr-themes.zip` from the [Releases](https://github.com/devicenul/lotr-agy-theme/releases) page.
2. Unzip it into your Antigravity plugins folder so you end up with `~/.gemini/config/plugins/lotr-themes/`.
3. Open **Plugins** in Antigravity, enable **Middle-earth Themes**, and pick any location under **Themes** or **Settings > Appearance > Preset**!

*(Tip: Install either this uber bundle OR individual standalone plugins — installing both isn't needed since Antigravity deduplicates presets by label and mode.)*

## How the Automated Bundler Works

This repo stores **zero duplicated artwork**. Instead, `tools/bundle.py` reads `sources.json`, fetches the latest release `.zip` from each upstream repo, merges every `themes/*.json` and `assets/*.svg` into one unified `lotr-themes/` plugin, validates zero filename/ID collisions, XML well-formedness, and the `<= 512 KiB` SVG cap, and outputs `dist/lotr-themes.zip` plus a versioned manifest for release notes.

Build locally anytime with stdlib Python 3:

```bash
python3 -B tools/bundle.py
```
