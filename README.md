# WorkshopSync — Steam Workshop Collection Downloader & Mod Sync

**Free & Open-Source SteamCMD GUI for Windows · Owned by Off-Script Studios**

[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6?style=for-the-badge&logo=windows)](https://github.com/zaylaaurora-byte/WorkshopSync/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-34d399?style=for-the-badge)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Support-FFDD00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://buymeacoffee.com/zaylaaurorq)

> **Download entire Steam Workshop collections in one click—automatically configured for Project Zomboid (B41/B42) and any installed Steam game, with an organized Smart Mod Vault, 1-click Clean Switch game profiles, live download telemetry, and multiplayer modpack sync.**

![WorkshopSync Dashboard](docs/screenshot.png)

---

## What It Does

SteamCMD doesn't support downloading a Steam Workshop **collection URL** directly, and raw Workshop downloads drop numeric wrapper folders (`1962761540\mods\...`) that games won't load out of the box.

**WorkshopSync** automates the entire pipeline behind a modern dark dashboard:

1. **Paste, drag & drop, or pick from `Packs ▾`** any Steam Workshop collection link, single mod link, `WSYNC1:...` Discord share code, or `.syncpack` file.
2. **Universal Steam Game Auto-Discovery & Auto-Setup:** Scans your Steam `libraryfolders.vdf` & `appmanifest_*.acf` files across every drive, detects the game's real mods folder, and switches to **Game-Ready (Auto)** automatically.
3. **Smart Mod Vault & Zero-Redownload Local Reuse:** Every mod downloaded via SteamCMD (or imported from existing folders) is cached once in your organized **Mod Vault** (`vault/mods/<app_id>/<item_id>/`). Switching packs or reinstalling missing mods deploys directly from the Vault using fast NTFS hardlinks (or cross-volume copy) with **`In Vault (Instant)`** status—zero re-downloading required.
4. **Clean Switch Game Profiles (`Vault & Profiles` Page):** Playing multiple servers or modpacks for the same game? Enable **Clean Switch** to cleanly swap your game's mods folder to a different collection in seconds—automatically removing old tracked mods (still safely cached in the Vault), backing up untracked manual mods (with 1-click **Restore Backup**), and preserving your **Pinned Manual Mods** (`.workshopsync_keep.json`).
5. **Game-Ready Unwrapping & Installers:**
   - **Project Zomboid (B41 & B42):** Detects `mod.info`, `common/mod.info`, and `42/mod.info` roots (including multi-mod Workshop items), places every mod folder directly at depth 1 in `Zomboid\mods\`, and lets you **Copy PZ Mods Config** (`WorkshopItems=...` / `Mods=...`) or **Save PZ Mod Preset** (`Lua/saved_modlists.txt`) in 1 click.
   - **Paradox Interactive (Stellaris, HOI4, CK3, EU4, Victoria 3):** Automatically generates `<id>.mod` descriptors with `path="mod/<id>"` so the Paradox Launcher sees them immediately (and cleans them cleanly on Clean Switch).
   - **RimWorld, Cities: Skylines, Garry's Mod, Arma 3, L4D2, tModLoader & Any Steam Game:** Smartly unwraps inner `mods/`, `Mods/`, `addons/`, `.vpk`/`.tmod`/`.gma` packages, or cleans folder names.
6. **Fix / Install Existing Folder (`Fix / Install Folder`):** Already have a folder full of numeric Workshop downloads that aren't showing up in-game? Click **Fix / Install Folder** to unwrap and install them all into your game's mods folder in one click, or **Import Folder to Vault** to index them into your reusable Vault library.

---

## Key Features

- **Interactive Install Wizard (`InstallWizardDialog`):** Searchable 3-step setup before installing: pick which old mods in your game folder to **Keep**, **Remove**, or **Pin Forever (`Always Keep`)**, search & **Include/Exclude** items from the incoming collection, and enable 1-click **Auto-Install to Game Folder** (plus automatic Project Zomboid `saved_modlists.txt` preset creation).
- **Parallel SteamCMD Engine (`2x Parallel` default, `1x–4x`) + Smart Auto-Heal:** Runs multiple isolated SteamCMD sandboxes concurrently (`steamcmd_workers/`) for up to 2–4x faster anonymous downloads, and automatically diagnoses & heals locked/partial/corrupted cache states before retrying any failed mod 1-by-1.
- **Smart Mod Vault & Organized Collections Library (`📦 Vault & Profiles`):** Tracks every fetched/downloaded collection in `vault/collections.json`, displays the active game profile (`.workshopsync_active.json`), supports 1-click **Clean Switch & Install** (deploys cached mods instantly, then downloads only missing/outdated items), **Import Folder to Vault**, **Prune Unused Mods**, and configurable Vault storage location in **Settings**.
- **Clean Switch Safety & Pinning (`CleanSwitchConfirmDialog`):** Previews old mods to remove, untracked manual mods to back up, instant Vault installs, and mods needing SteamCMD download before touching your game folder. Pin custom/local mods to `.workshopsync_keep.json` so Clean Switch never moves them, or restore any backup via **Restore Backup**.

- **Autonomous SteamCMD Engine:** Automatically downloads, initializes, and updates Valve's official `steamcmd.exe` under `%LOCALAPPDATA%\WorkshopSync` (or local `steamcmd/` when run from source).
- **Custom Modpack Builder (`+ Add Mods` & `Customize & Share`):** Start from any Steam Workshop collection (or from scratch), add individual mods/collections/share-codes with automatic deduplication, reorder mods (**Move Up / Move Down**) or **Remove from Pack** via right-click, rename/add host notes, and save custom packs locally under **`Packs ▾`**.
- **1-Click Friend Sharing (`WSYNC1:...` Discord Codes & `.syncpack`):** Copy a compact compressed **Discord Share Code** (`WSYNC1:...`) that fits right in Discord chat—even for 200+ mods—or export/drag-and-drop a **`.syncpack`** file so your whole group downloads the exact same customized pack.
- **Live Real-Time Telemetry:** Real-time speed area chart (`MB/s`), per-batch pill-bar chart, live active mod & collection progress, and a scrolling **LIVESTREAM** SteamCMD console.
- **Packs & Recent Collections Memory (`Packs ▾`):** Switch between your saved custom modpacks, `.syncpack` files, and recently fetched collections in one click.
- **Built-In Auto-Updater:** Automatically checks GitHub Releases on launch (toggleable in Settings) with a non-intrusive top-bar `Update v...` pill, 1-click `.exe` self-update & restart for packaged installs, and `git pull` / latest `.exe` download for source installs.
- **Clean Mod Renaming:** Strips noisy `[B42]` / `(Build 41/42)` tags so folders are named cleanly, with automatic collision protection.
- **Per-Mod Open File Location (`📂`):** Click the folder icon on any mod row (or right-click → **Open File Location**) to jump straight to that mod in Windows Explorer.
- **Verify & Mate Sync (`🔍 Verify & Sync`):** Generates a deterministic 6-character **Mate Sync Code** (`SYNC-XXXXXX`), lists any failed/missing/outdated mods with exact reasons, copies a Discord-ready report for friends, and fixes all broken mods in 1 click.
- **Smart Update Detection:** Tracks downloaded `time_updated` timestamps in `.offscript_manifest.json` so re-checking a 200-mod collection only downloads mods that actually updated.

---

## Supported Games (Built-In + Universal Auto-Detection)

| Game | Steam App ID | Game-Ready Strategy | Auto-Detected Mod Path |
| --- | --- | --- | --- |
| **Project Zomboid** (B41 / B42) | `108600` | `pz_mods` (`42/` + `common/` + `mod.info` unwrap) | `%USERPROFILE%\Zomboid\mods` |
| **RimWorld** | `294100` | Smart unwrap (`About/About.xml`) | `...\steamapps\common\RimWorld\Mods` |
| **Cities: Skylines** | `255710` | Smart unwrap | `%LOCALAPPDATA%\Colossal Order\Cities_Skylines\Addons\Mods` |
| **Garry's Mod** | `4000` | Smart unwrap / `.gma` | `...\steamapps\common\GarrysMod\garrysmod\addons` |
| **Arma 3** | `107410` | Smart unwrap | `...\steamapps\common\Arma 3\!Workshop` |
| **Stellaris / HOI4 / CK3 / EU4 / Vic 3** | `281990` / `394360` / ... | `paradox_mod` (auto `.mod` descriptor) | `Documents\Paradox Interactive\<Game>\mod` |
| **Left 4 Dead 2** | `550` | `single_file` (`.vpk`) | `...\steamapps\common\Left 4 Dead 2\left4dead2\addons` |
| **tModLoader (Terraria)** | `1281930` | `single_file` (`.tmod`) | `Documents\My Games\Terraria\tModLoader\Mods` |
| **Barotrauma / Kenshi / Bannerlord / 7D2D / DayZ / XCOM 2** | Built-in | Smart unwrap | Auto-detected from Steam library |
| **Any Installed Steam Game** | Auto-scanned | `appmanifest_*.acf` discovery + smart unwrap | Auto-probed + **+ Save Preset** |

---

## Installation

### Option 1: Windows Installer (Recommended — No Python Required)

1. Download **`WorkshopSync-Setup.exe`** from [**Releases**](https://github.com/zaylaaurora-byte/WorkshopSync/releases) and run it.
2. Installs cleanly per-user to `%LOCALAPPDATA%\WorkshopSync` (no admin prompt needed), adds Desktop & Start Menu shortcuts, registers `.syncpack` file associations, and includes a standard Windows Uninstaller.
3. Or download the portable **`WorkshopSync.exe`** / **`WorkshopSync-Windows.zip`** (extract and run `Install-App.bat`).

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

- **I downloaded mods before, and they aren't showing up in Project Zomboid / my game!**
  Click **`Fix / Install Folder`**, pick your old downloads folder (e.g. `Downloads\WorkshopMods`), pick your game (e.g. `Project Zomboid`), and click **Install / Fix Mods Now**. WorkshopSync unwraps every mod folder directly into `Zomboid\mods\` without re-downloading!
- **Do I need to log into Steam?**
  No for most games—Project Zomboid, RimWorld, Stellaris, and many others allow **anonymous** downloads. For games that restrict anonymous Workshop access (`No subscription` or `Access Denied`), open **Settings** (gear icon), enable **Use Steam Account**, and click **Retry Failed**. Passwords are never saved to disk.
- **How do my friend and I make sure our modpacks match?**
  Load the same collection and click **🔍 Verify & Sync**. Compare your 6-character **Mate Sync Code** (`SYNC-XXXXXX`)—if they match, you have the exact same mods installed and up-to-date.

---

## Free & Open-Source — Support Off-Script Studios

This project is **100% free and open-source** under the [MIT License](LICENSE). If WorkshopSync saved you hours of wrangling SteamCMD or syncing modpacks with friends, consider supporting future updates:

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-buymeacoffee.com%2Fzaylaaurorq-FFDD00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black)](https://buymeacoffee.com/zaylaaurorq)

---

**Owned by Off-Script Studios** · [GitHub](https://github.com/zaylaaurora-byte/WorkshopSync)
