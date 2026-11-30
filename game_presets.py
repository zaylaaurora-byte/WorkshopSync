"""Built-in & custom game mod folder presets and Steam library auto-detection."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

_LIBRARY_PATH_RE = re.compile(r'"path"\s+"([^"]+)"')


@dataclass(frozen=True)
class GamePreset:
    """Describes a Steam game's mod directory and recommended folder layout."""

    app_id: str
    name: str
    default_layout: str
    unwrap_subdirs: tuple[str, ...] = ()
    relative_steam_mod_dir: str = ""
    user_path_candidates: tuple[str, ...] = ()


GAME_PRESETS: dict[str, GamePreset] = {
    "108600": GamePreset(
        app_id="108600",
        name="Project Zomboid",
        default_layout="game_native",
        unwrap_subdirs=("mods",),
        user_path_candidates=("~/Zomboid/mods",),
    ),
    "294100": GamePreset(
        app_id="294100",
        name="RimWorld",
        default_layout="clean_name",
        relative_steam_mod_dir="steamapps/common/RimWorld/Mods",
    ),
    "255710": GamePreset(
        app_id="255710",
        name="Cities: Skylines",
        default_layout="clean_name",
        user_path_candidates=("%LOCALAPPDATA%/Colossal Order/Cities_Skylines/Addons/Mods",),
    ),
    "4000": GamePreset(
        app_id="4000",
        name="Garry's Mod",
        default_layout="clean_name",
        relative_steam_mod_dir="steamapps/common/GarrysMod/garrysmod/addons",
    ),
    "107410": GamePreset(
        app_id="107410",
        name="Arma 3",
        default_layout="clean_name",
        relative_steam_mod_dir="steamapps/common/Arma 3/!Workshop",
    ),
    "281990": GamePreset(
        app_id="281990",
        name="Stellaris",
        default_layout="id",
        user_path_candidates=("~/Documents/Paradox Interactive/Stellaris/mod",),
    ),
    "394360": GamePreset(
        app_id="394360",
        name="Hearts of Iron IV",
        default_layout="id",
        user_path_candidates=("~/Documents/Paradox Interactive/Hearts of Iron IV/mod",),
    ),
    "550": GamePreset(
        app_id="550",
        name="Left 4 Dead 2",
        default_layout="clean_name",
        relative_steam_mod_dir="steamapps/common/Left 4 Dead 2/left4dead2/addons",
    ),
    "1281930": GamePreset(
        app_id="1281930",
        name="tModLoader (Terraria)",
        default_layout="clean_name",
        user_path_candidates=("~/Documents/My Games/Terraria/tModLoader/Mods",),
    ),
    "431960": GamePreset(
        app_id="431960",
        name="Wallpaper Engine",
        default_layout="clean_name",
        relative_steam_mod_dir="steamapps/common/wallpaper_engine/projects/myprojects",
    ),
}


def _expand_path(raw: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(raw))
    return Path(expanded)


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


def detect_game_mod_dir(
    app_id: str,
    custom_presets: dict[str, dict] | None = None,
) -> tuple[str, Path | None, GamePreset | None]:
    """Detect the local mod installation directory for `app_id`.

    Returns (game_name, detected_path_or_None, preset_or_None).
    """
    app_id = str(app_id).strip()
    if custom_presets and app_id in custom_presets:
        entry = custom_presets[app_id]
        name = str(entry.get("name") or f"App {app_id}")
        layout = str(entry.get("layout") or "clean_name")
        dest_str = str(entry.get("dest_dir") or "").strip()
        unwrap = tuple(entry.get("unwrap_subdirs") or ())
        preset = GamePreset(
            app_id=app_id,
            name=name,
            default_layout=layout,
            unwrap_subdirs=unwrap,
        )
        return name, (Path(dest_str) if dest_str else None), preset

    preset = GAME_PRESETS.get(app_id)
    if preset is None:
        return "", None, None

    # 1. Check user-profile paths (e.g. ~/Zomboid/mods)
    for raw_cand in preset.user_path_candidates:
        cand = _expand_path(raw_cand)
        if cand.is_dir() or cand.parent.is_dir():
            return preset.name, cand, preset

    # 2. Check installed Steam library folders
    if preset.relative_steam_mod_dir:
        rel = Path(preset.relative_steam_mod_dir)
        for lib in find_steam_libraries():
            cand = lib / rel
            # Match either existing mods folder or installed game root (parent / grand-parent)
            if cand.is_dir() or cand.parent.is_dir():
                return preset.name, cand, preset

    return preset.name, None, preset


def list_preset_choices(
    custom_presets: dict[str, dict] | None = None,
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

    return choices
