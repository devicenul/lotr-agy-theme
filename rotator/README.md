# LotR Theme Rotator (`lotr-theme-rotator`)

A companion Antigravity plugin that cycles through your installed Middle-earth (LOTR) UI themes on a schedule (every **5 minutes** by default), paired with an interactive sidecar and sidebar panel so you can tweak the pace or jump between realms anytime.

It automatically discovers themes from the `lotr-themes` uber-bundle and any of the 9 standalone Middle-earth location plugins — Plains of Mordor, The Shire, Bag End Study, Rivendell, Minas Tirith, Lothlórien, Mines of Moria, The Grey Havens, and Isengard — while leaving non-LOTR themes untouched.

## Quick Start

1. Install this plugin into `~/.gemini/config/plugins/lotr-theme-rotator/` and enable **LotR Theme Rotator** in **Plugins**.
2. Select **LotR Theme Rotator** under **Settings > Appearance > Preset** (or click **Apply** on the **LotR Theme Rotator** card in the plugin page).
3. Open **LotR Theme Rotator** from the side pane **`+`** menu, the left sidebar, or by asking the agent `"Open the LotR Theme Rotator panel"`.

## Features

- **Automatic Light & Dark Slot Rotation**: Keeps both `LotR Theme Rotator` (Dark) and `LotR Theme Rotator` (Light) in sync automatically so System Light/Dark mode transitions feel seamless.
- **Custom Pools & Cross-Mode Playlists**: Rotate through every installed Middle-earth theme or hand-pick your favorites. Turn off **"Respect system theme with custom lists"** if you want both slots to travel together through a mixed Light + Dark playlist.
- **Flexible Schedule**: Pick a preset (`1m`, `5m`, `15m`, `30m`, `60m`) or any custom interval (`0.5`–`1440` minutes), switch between **Sequential** and **Shuffle**, pause or resume whenever you like, or jump straight to any realm immediately.
- **Zero Dependencies**: Powered by a pure Python 3 standard-library MCP server.
