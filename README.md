# WorkshopSync — Steam Workshop Collection Downloader & Mod Sync

**Free & Open-Source SteamCMD GUI for Windows · Owned by Off-Script Studios**

[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6?style=for-the-badge&logo=windows)](https://github.com/zaylaaurora-byte/WorkshopSync/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-34d399?style=for-the-badge)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Support-FFDD00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://buymeacoffee.com/zaylaaurorq)

> **Download entire Steam Workshop collections in one click—no manual SteamCMD commands, no cryptic numeric mod folders, live download telemetry, and instant multiplayer modpack verification.**

![WorkshopSync Dashboard](docs/screenshot.png)

---

## What It Does

SteamCMD doesn't support downloading a Steam Workshop **collection URL** directly—normally you have to look up every mod ID one by one, type `workshop_download_item` commands manually, rename folders, and babysit timeouts.

**WorkshopSync** automates the entire pipeline behind a modern dark dashboard:

1. **Paste or drag & drop** any Steam Workshop collection link, single mod link, or list of mod IDs.
2. **Auto-installs SteamCMD** on your first download (zero manual setup).
3. **Downloads in smart batches with auto-retry** while streaming live `MB/s` speeds, byte progress, active collection name, and real-time logs.
4. **Cleans & installs mods directly** into your game's mod directory—including unwrapping `mods/*` folders automatically for games like **Project Zomboid (Build 41 / Build 42)**.

---

## Key Features

- **Autonomous SteamCMD Engine:** Automatically downloads, initializes, and updates Valve's official `steamcmd.exe` under `%LOCALAPPDATA%\WorkshopSync` (or local `steamcmd/` when run from source).
- **Live Real-Time Telemetry:** Real-time speed area chart (`MB/s`), per-batch pill-bar chart, live active mod & collection progress, and a scrolling **LIVESTREAM** SteamCMD console.
- **Clean Mod Renaming:** Strips noisy `[B42]` / `(Build 41/42)` tags so folders are named cleanly (e.g., `Project RV Interior` instead of `3543229299`), with automatic collision protection.
- **Game-Native Auto-Unwrap & 1-Click Game Presets:** Scans your Steam `libraryfolders.vdf` and Windows paths to detect installed games and offer a 1-click **`⚡ Use <Game> Mods Folder`** button.
- **Per-Mod Open File Location (`📂`):** Click the folder icon on any mod row (or right-click → **Open File Location**) to jump straight to that mod in Windows Explorer.
- **Verify & Mate Sync (`🔍 Verify & Sync`):** Generates a deterministic 6-character **Mate Sync Code** (`SYNC-XXXXXX`), lists any failed/missing/outdated mods with exact reasons, copies a Discord-ready report for friends, and fixes all broken mods in 1 click.
- **Smart Update Detection:** Tracks downloaded `time_updated` timestamps in `.offscript_manifest.json` so re-checking a 200-mod collection only downloads mods that actually updated.
- **Selective Queue & Server Export:** Check/uncheck individual mods, filter by `ALL | ACTIVE | DONE | FAILED`, or click **Export List** for dedicated server `WorkshopItems=...` configs.

---

## Supported Games (Auto-Detected Presets)

| Game | Steam App ID | Default Naming / Install Mode | Auto-Detected Mod Path |
| --- | --- | --- | --- |
| **Project Zomboid** (B41 / B42) | `108600` | Game-Native (`mods/*` unwrap) | `%USERPROFILE%\Zomboid\mods` |
| **RimWorld** | `294100` | Clean Name | `...\steamapps\common\RimWorld\Mods` |
| **Cities: Skylines** | `255710` | Clean Name | `%LOCALAPPDATA%\Colossal Order\Cities_Skylines\Addons\Mods` |
| **Garry's Mod** | `4000` | Clean Name | `...\steamapps\common\GarrysMod\garrysmod\addons` |
| **Arma 3** | `107410` | Clean Name | `...\steamapps\common\Arma 3\!Workshop` |
| **Stellaris** | `281990` | Workshop ID | `Documents\Paradox Interactive\Stellaris\mod` |
| **Hearts of Iron IV** | `394360` | Workshop ID | `Documents\Paradox Interactive\Hearts of Iron IV\mod` |
| **Left 4 Dead 2** | `550` | Clean Name | `...\steamapps\common\Left 4 Dead 2\left4dead2\addons` |
| **tModLoader (Terraria)** | `1281930` | Clean Name | `Documents\My Games\Terraria\tModLoader\Mods` |
| **Wallpaper Engine** | `431960` | Clean Name | `...\steamapps\common\wallpaper_engine\projects\myprojects` |
| **Any Other Steam Game** | Any | Custom Preset | Save any folder once via **+ Save Preset** |

---

## Installation

### Option 1: 1-Click Install (Recommended — No Python Required)

1. Download **`WorkshopSync-Windows.zip`** (or `WorkshopSync.exe`) from [**Releases**](https://github.com/zaylaaurora-byte/WorkshopSync/releases).
2. Extract the zip and double-click **`Install-App.bat`**.
3. It installs cleanly to `%LOCALAPPDATA%\WorkshopSync` (no admin prompt required), creates Desktop & Start Menu shortcuts, and launches WorkshopSync.

### Option 2: Auto-Install From Source (Auto-Installs Prerequisites)

```bat
git clone https://github.com/zaylaaurora-byte/WorkshopSync.git
cd WorkshopSync
Setup-From-Source.bat
```

`Setup-From-Source.bat` automatically checks for Python 3 (installing it via `winget` if missing), installs `PySide6` from `requirements.txt`, creates a Desktop shortcut, and launches WorkshopSync.

### Build Standalone `.exe` Yourself

```bat
pip install -r requirements.txt pyinstaller pillow
build_exe.bat
```

---

## FAQ & Troubleshooting

- **Do I need to log into Steam?**
  No for most games—Project Zomboid, RimWorld, Stellaris, and many others allow **anonymous** downloads. For games that restrict anonymous Workshop access (`No subscription` or `Access Denied`), open **Settings** (gear icon), enable **Use Steam Account**, and click **Retry Failed**. Passwords are never saved to disk.
- **How do my friend and I make sure our modpacks match?**
  Load the same collection and click **🔍 Verify & Sync**. Compare your 6-character **Mate Sync Code** (`SYNC-XXXXXX`)—if they match, you have the exact same mods installed and up-to-date. If any mod failed, click **Copy Report for Mate** or **Fix & Sync Issues**.
- **Where are SteamCMD files stored?**
  Inside `steamcmd/` next to the script (or `%LOCALAPPDATA%\WorkshopSync\steamcmd` when using the standalone `.exe`).

---

## Free & Open-Source — Support Off-Script Studios

This project is **100% free and open-source** under the [MIT License](LICENSE). If WorkshopSync saved you hours of wrangling SteamCMD or syncing modpacks with friends, consider supporting future updates:

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-buymeacoffee.com%2Fzaylaaurorq-FFDD00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://buymeacoffee.com/zaylaaurorq)

---

**Owned by Off-Script Studios** · [GitHub](https://github.com/zaylaaurora-byte/WorkshopSync)
