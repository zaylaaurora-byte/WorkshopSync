"""Built-in, custom, and auto-discovered Steam game mod folder profiles."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

_LIBRARY_PATH_RE = re.compile(r'"path"\s+"([^"]+)"')
_ACF_APPID_RE = re.compile(r'"appid"\s+"(\d+)"')
_ACF_NAME_RE = re.compile(r'"name"\s+"([^"]+)"')
_ACF_INSTALLDIR_RE = re.compile(r'"installdir"\s+"([^"]+)"')


@dataclass(frozen=True)
class GamePreset:
    """Describes a Steam game's mod directory, layout, and install strategy."""

    app_id: str
    name: str
    default_layout: str
    strategy: str = "unwrap_or_clean"
    unwrap_subdirs: tuple[str, ...] = ()
    relative_steam_mod_dir: str = ""
    user_path_candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class InstalledSteamGame:
    """Represents a Steam game auto-discovered via local appmanifest_*.acf files."""

    app_id: str
    name: str
    install_dir: Path
    workshop_content_dir: Path
    guessed_mod_dir: Path | None


GAME_PRESETS: dict[str, GamePreset] = {
    "108600": GamePreset(
        app_id="108600",
        name="Project Zomboid",
        default_layout="game_native",
        strategy="pz_mods",
        unwrap_subdirs=("mods",),
        user_path_candidates=("~/Zomboid/mods",),
    ),
    "294100": GamePreset(
        app_id="294100",
        name="RimWorld",
        default_layout="game_native",
        strategy="rimworld",
        relative_steam_mod_dir="steamapps/common/RimWorld/Mods",
    ),
    "255710": GamePreset(
        app_id="255710",
        name="Cities: Skylines",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        unwrap_subdirs=("Files",),
        user_path_candidates=("%LOCALAPPDATA%/Colossal Order/Cities_Skylines/Addons/Mods",),
    ),
    "4000": GamePreset(
        app_id="4000",
        name="Garry's Mod",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        relative_steam_mod_dir="steamapps/common/GarrysMod/garrysmod/addons",
    ),
    "107410": GamePreset(
        app_id="107410",
        name="Arma 3",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        relative_steam_mod_dir="steamapps/common/Arma 3/!Workshop",
    ),
    "281990": GamePreset(
        app_id="281990",
        name="Stellaris",
        default_layout="game_native",
        strategy="paradox_mod",
        user_path_candidates=("~/Documents/Paradox Interactive/Stellaris/mod",),
    ),
    "394360": GamePreset(
        app_id="394360",
        name="Hearts of Iron IV",
        default_layout="game_native",
        strategy="paradox_mod",
        user_path_candidates=("~/Documents/Paradox Interactive/Hearts of Iron IV/mod",),
    ),
    "236850": GamePreset(
        app_id="236850",
        name="Europa Universalis IV",
        default_layout="game_native",
        strategy="paradox_mod",
        user_path_candidates=("~/Documents/Paradox Interactive/Europa Universalis IV/mod",),
    ),
    "1158310": GamePreset(
        app_id="1158310",
        name="Crusader Kings III",
        default_layout="game_native",
        strategy="paradox_mod",
        user_path_candidates=("~/Documents/Paradox Interactive/Crusader Kings III/mod",),
    ),
    "529340": GamePreset(
        app_id="529340",
        name="Victoria 3",
        default_layout="game_native",
        strategy="paradox_mod",
        user_path_candidates=("~/Documents/Paradox Interactive/Victoria 3/mod",),
    ),
    "550": GamePreset(
        app_id="550",
        name="Left 4 Dead 2",
        default_layout="game_native",
        strategy="single_file",
        relative_steam_mod_dir="steamapps/common/Left 4 Dead 2/left4dead2/addons",
    ),
    "1281930": GamePreset(
        app_id="1281930",
        name="tModLoader (Terraria)",
        default_layout="game_native",
        strategy="single_file",
        user_path_candidates=("~/Documents/My Games/Terraria/tModLoader/Mods",),
    ),
    "431960": GamePreset(
        app_id="431960",
        name="Wallpaper Engine",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        relative_steam_mod_dir="steamapps/common/wallpaper_engine/projects/myprojects",
    ),
    "602960": GamePreset(
        app_id="602960",
        name="Barotrauma",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        relative_steam_mod_dir="steamapps/common/Barotrauma/LocalMods",
    ),
    "233860": GamePreset(
        app_id="233860",
        name="Kenshi",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        relative_steam_mod_dir="steamapps/common/Kenshi/mods",
    ),
    "261550": GamePreset(
        app_id="261550",
        name="Mount & Blade II: Bannerlord",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        relative_steam_mod_dir="steamapps/common/Mount & Blade II Bannerlord/Modules",
    ),
    "251570": GamePreset(
        app_id="251570",
        name="7 Days to Die",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        relative_steam_mod_dir="steamapps/common/7 Days To Die/Mods",
    ),
    "221100": GamePreset(
        app_id="221100",
        name="DayZ",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        relative_steam_mod_dir="steamapps/common/DayZ/!Workshop",
    ),
    "268500": GamePreset(
        app_id="268500",
        name="XCOM 2",
        default_layout="game_native",
        strategy="unwrap_or_clean",
        relative_steam_mod_dir="steamapps/common/XCOM 2/XComGame/Mods",
    ),
}

_MOD_DIR_PROBE_REL = (
    "Mods",
    "mods",
    "Addons",
    "addons",
    "Mod",
    "mod",
    "Modules",
    "LocalMods",
    "BepInEx/plugins",
)


def _expand_path(raw: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(raw)))


def _read_steam_registry_roots() -> list[Path]:
    if os.name != "nt":
        return []
    import winreg  # type: ignore[import-not-found]

    roots: list[Path] = []
    queries = [
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
    ]
    for hive, subkey, value_name in queries:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, value_name)
                if isinstance(val, str) and val.strip():
                    roots.append(Path(val.strip()))
        except OSError:
            continue
    return roots


def find_steam_libraries() -> list[Path]:
    """Discover all Steam library root folders on this machine via registry & libraryfolders.vdf."""
    seed_roots = _read_steam_registry_roots() + [
        Path(r"C:\Program Files (x86)\Steam"),
        Path(r"C:\Program Files\Steam"),
    ]

    libraries: list[Path] = []
    seen: set[str] = set()

    def _add_lib(path: Path) -> None:
        try:
            resolved = str(path.resolve())
        except OSError:
            resolved = str(path)
        key = resolved.lower()
        if key not in seen and path.is_dir():
            seen.add(key)
            libraries.append(path)

    for root in seed_roots:
        if not root.is_dir():
            continue
        _add_lib(root)
        vdf_path = root / "steamapps" / "libraryfolders.vdf"
        if vdf_path.is_file():
            try:
                text = vdf_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for match in _LIBRARY_PATH_RE.findall(text):
                lib_path = Path(match.replace("\\\\", "\\"))
                _add_lib(lib_path)

    return libraries


def _guess_mod_dir_for_game(name: str, install_dir: Path) -> Path | None:
    if install_dir.is_dir():
        for rel in _MOD_DIR_PROBE_REL:
            cand = install_dir / rel
            if cand.is_dir():
                return cand
    safe_name = re.sub(r'[<>:"/\\|?*]', "", name).strip()
    if safe_name:
        for base in (
            Path.home() / "Documents" / "My Games" / safe_name,
            Path.home() / "Documents" / safe_name,
        ):
            for sub in ("Mods", "mods", "Addons", "mod"):
                cand = base / sub
                if cand.is_dir():
                    return cand
    if install_dir.is_dir():
        return install_dir / "Mods"
    return None


def discover_installed_steam_games(
    libraries: list[Path] | None = None,
) -> dict[str, InstalledSteamGame]:
    """Scan Steam `appmanifest_*.acf` files across all libraries for installed games."""
    libs = libraries if libraries is not None else find_steam_libraries()
    discovered: dict[str, InstalledSteamGame] = {}

    for lib in libs:
        steamapps = lib / "steamapps"
        if not steamapps.is_dir():
            continue
        try:
            manifests = list(steamapps.glob("appmanifest_*.acf"))
        except OSError:
            continue
        for acf in manifests:
            try:
                text = acf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m_id = _ACF_APPID_RE.search(text)
            m_name = _ACF_NAME_RE.search(text)
            m_dir = _ACF_INSTALLDIR_RE.search(text)
            if not (m_id and m_name and m_dir):
                continue
            app_id = m_id.group(1).strip()
            name = m_name.group(1).strip()
            install_dir = steamapps / "common" / m_dir.group(1).strip()
            ws_dir = steamapps / "workshop" / "content" / app_id
            # Skip Steamworks Common Redistributables / Proton / tools noise
            if "redistributables" in name.lower() or app_id == "228980":
                continue
            guessed = _guess_mod_dir_for_game(name, install_dir)
            discovered[app_id] = InstalledSteamGame(
                app_id=app_id,
                name=name,
                install_dir=install_dir,
                workshop_content_dir=ws_dir,
                guessed_mod_dir=guessed,
            )

    return discovered


def detect_game_mod_dir(
    app_id: str,
    custom_presets: dict[str, dict] | None = None,
) -> tuple[str, Path | None, GamePreset | None]:
    """Detect the local mod installation directory for `app_id`.

    Checks custom presets, built-in `GAME_PRESETS`, and all locally installed Steam games.
    """
    app_id = str(app_id).strip()
    if custom_presets and app_id in custom_presets:
        entry = custom_presets[app_id]
        name = str(entry.get("name") or f"App {app_id}")
        layout = str(entry.get("layout") or "game_native")
        strategy = str(entry.get("strategy") or ("pz_mods" if app_id == "108600" else "unwrap_or_clean"))
        dest_str = str(entry.get("dest_dir") or "").strip()
        unwrap = tuple(entry.get("unwrap_subdirs") or ())
        preset = GamePreset(
            app_id=app_id,
            name=name,
            default_layout=layout,
            strategy=strategy,
            unwrap_subdirs=unwrap,
        )
        return name, (Path(dest_str) if dest_str else None), preset

    preset = GAME_PRESETS.get(app_id)
    if preset is not None:
        for raw_cand in preset.user_path_candidates:
            cand = _expand_path(raw_cand)
            if cand.is_dir() or cand.parent.is_dir():
                return preset.name, cand, preset

        if preset.relative_steam_mod_dir:
            rel = Path(preset.relative_steam_mod_dir)
            for lib in find_steam_libraries():
                cand = lib / rel
                if cand.is_dir() or cand.parent.is_dir():
                    return preset.name, cand, preset

        return preset.name, None, preset

    # Universal fallback: check all installed Steam games via appmanifest_*.acf
    installed = discover_installed_steam_games()
    if app_id in installed:
        game = installed[app_id]
        dyn_preset = GamePreset(
            app_id=app_id,
            name=game.name,
            default_layout="game_native",
            strategy="unwrap_or_clean",
        )
        return game.name, game.guessed_mod_dir, dyn_preset

    return "", None, None


def list_preset_choices(
    custom_presets: dict[str, dict] | None = None,
    include_discovered: bool = True,
) -> list[tuple[str, str]]:
    """Return [(preset_id, display_name)] for populating the UI game preset selector."""
    choices: list[tuple[str, str]] = [("custom", "Custom Folder (Manual)")]
    seen: set[str] = set()

    if custom_presets:
        for app_id, entry in custom_presets.items():
            name = str(entry.get("name") or f"App {app_id}")
            choices.append((app_id, f"{name} ({app_id}) [Saved]"))
            seen.add(app_id)

    for app_id, preset in GAME_PRESETS.items():
        if app_id not in seen:
            choices.append((app_id, f"{preset.name} ({app_id})"))
            seen.add(app_id)

    if include_discovered:
        try:
            installed = discover_installed_steam_games()
            for app_id, game in sorted(installed.items(), key=lambda kv: kv[1].name.lower()):
                if app_id not in seen:
                    choices.append((app_id, f"{game.name} ({app_id}) [Detected]"))
                    seen.add(app_id)
        except Exception:
            pass

    return choices
