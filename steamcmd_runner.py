"""Autonomous SteamCMD downloader, bootstrapper, live progress monitor, and retry engine."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from steam_api import WorkshopItem, clean_mod_title, format_bytes

STEAMCMD_ZIP_URL = "https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip"
MANIFEST_FILENAME = ".offscript_manifest.json"
_MANIFEST_LOCK = threading.RLock()

_FORBIDDEN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

_RE_DOWNLOADING = re.compile(r"Downloading item (\d+)")
_RE_SUCCESS = re.compile(r"Success\.\s*Downloaded item (\d+)")
_RE_TIMEOUT = re.compile(r"ERROR!\s*Timeout downloading item (\d+)")
_RE_FAIL_REASON = re.compile(r"ERROR!\s*Download item (\d+)\s+failed\s*\(([^)]+)\)")
_RE_FAIL_GENERIC = re.compile(r"ERROR!\s*Download item (\d+)\s+failed")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class DownloadSummary:
    """Summary returned after a download or retry run completes."""

    total: int
    downloaded: int
    skipped: int
    failed_ids: list[str] = field(default_factory=list)
    failed_reasons: dict[str, str] = field(default_factory=dict)
    cancelled: bool = False
    needs_steam_login: bool = False
    auto_healed: int = 0


@dataclass
class LiveTelemetry:
    """Real-time transfer and progress telemetry emitted during SteamCMD downloads."""

    done: int
    total: int
    skipped: int
    failed: int
    active_id: str | None
    active_title: str
    active_bytes: int
    active_expected_bytes: int
    speed_bps: float
    total_downloaded_bytes: int
    elapsed_sec: float
    batch_num: int
    total_batches: int
    attempt: int
    max_retries: int
    status_text: str
    active_workers: int = 1
    worker_summaries: tuple[str, ...] = ()


def get_runtime_data_dir() -> Path:
    """Return writable data directory for SteamCMD & settings (safe when frozen to .exe)."""
    if getattr(sys, "frozen", False):
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WorkshopSync"
        base.mkdir(parents=True, exist_ok=True)
        return base
    return Path(__file__).resolve().parent


def sanitize_folder_name(name: str, max_len: int = 80) -> str:
    """Sanitize a mod title for safe use in a Windows folder name."""
    cleaned = _FORBIDDEN_CHARS_RE.sub("", name or "")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip().rstrip(". ")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(". ")
    if not cleaned:
        return "WorkshopMod"
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def get_space_safe_path(path: Path) -> Path | None:
    """Ensure `path` exists and return a space-free path if possible (8.3 on Windows)."""
    path.mkdir(parents=True, exist_ok=True)
    path_str = str(path)
    if " " not in path_str:
        return path

    if os.name == "nt":
        try:
            get_short = ctypes.windll.kernel32.GetShortPathNameW  # type: ignore[attr-defined]
            buf_size = get_short(path_str, None, 0)
            if buf_size > 0:
                buf = ctypes.create_unicode_buffer(buf_size)
                if get_short(path_str, buf, buf_size) > 0:
                    candidate = buf.value
                    if candidate and " " not in candidate:
                        return Path(candidate)
        except Exception:
            pass
    return None


def _get_dir_size_bytes(path: Path) -> int:
    """Return total byte size of all files under `path`, ignoring transient OS errors."""
    if not path.exists():
        return 0
    total = 0
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _tail_new_lines(
    file_path: Path,
    offset: int,
    include_partial: bool = False,
) -> tuple[list[str], int]:
    """Read newly appended complete lines from `file_path` starting at `offset`."""
    if not file_path.is_file():
        return [], offset
    try:
        file_size = file_path.stat().st_size
    except OSError:
        return [], offset

    if file_size < offset:
        offset = 0
    if file_size == offset:
        return [], offset

    try:
        with open(file_path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return [], offset

    if not chunk:
        return [], offset

    if include_partial:
        consumed = chunk
        new_offset = offset + len(chunk)
    else:
        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            return [], offset
        consumed = chunk[: last_nl + 1]
        new_offset = offset + len(consumed)

    text = consumed.decode("utf-8", errors="replace")
    lines = [line.rstrip("\r") for line in text.splitlines() if line.strip()]
    return lines, new_offset


def parse_steamcmd_line(line: str) -> tuple[str, str, str] | None:
    """Parse a line of SteamCMD output into (event_type, item_id, detail)."""
    if match := _RE_DOWNLOADING.search(line):
        return ("downloading", match.group(1), "")
    if match := _RE_SUCCESS.search(line):
        return ("downloaded", match.group(1), "")
    if match := _RE_TIMEOUT.search(line):
        return ("timeout", match.group(1), "Timeout")
    if match := _RE_FAIL_REASON.search(line):
        return ("error", match.group(1), match.group(2).strip())
    if match := _RE_FAIL_GENERIC.search(line):
        return ("error", match.group(1), "Download failed")
    return None


def _format_login_arg(value: str) -> str:
    cleaned = value.replace('"', "")
    if any(ch.isspace() for ch in cleaned):
        return f'"{cleaned}"'
    return cleaned


def build_runscript(
    staging_dir: Path,
    app_id: str,
    item_ids: Sequence[str | tuple[str, str]],
    username: str = "anonymous",
    password: str = "",
    validate: bool = False,
) -> str:
    """Build a SteamCMD +runscript command file with force_install_dir before login."""
    clean_user = (username or "").strip() or "anonymous"
    lines = [
        "@ShutdownOnFailedCommand 0",
        "@NoPromptForPassword 1",
        f"force_install_dir {staging_dir}",
    ]
    if clean_user.lower() == "anonymous":
        lines.append("login anonymous")
    elif password:
        lines.append(f"login {_format_login_arg(clean_user)} {_format_login_arg(password)}")
    else:
        lines.append(f"login {_format_login_arg(clean_user)}")

    suffix = " validate" if validate else ""
    for entry in item_ids:
        if isinstance(entry, tuple):
            entry_app_id, entry_item_id = entry
        else:
            entry_app_id, entry_item_id = app_id, entry
        lines.append(f"workshop_download_item {entry_app_id} {entry_item_id}{suffix}")
    lines.append("quit")
    return "\n".join(lines) + "\n"


def _dir_has_files(path: Path) -> bool:
    """Return True only if `path` is a directory containing at least one non-empty file."""
    if not path.is_dir():
        return False
    stack: list[Path] = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            if entry.stat(follow_symlinks=False).st_size > 0:
                                return True
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return False


def prune_empty_dirs(dest_dir: Path) -> int:
    """Remove empty or 0-byte mod folders inside `dest_dir` and return count removed."""
    dest_dir = Path(dest_dir)
    if not dest_dir.is_dir():
        return 0
    removed = 0
    try:
        children = list(dest_dir.iterdir())
    except OSError:
        return 0
    for child in children:
        if not child.is_dir() or child.name.startswith(".") or child.name.startswith("_"):
            continue
        if not _dir_has_files(child):
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
    return removed


def _move_mod_directory(src: Path, dst: Path) -> None:
    """Move downloaded mod directory `src` into `dst` with brief Windows file-lock retries."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_exc: OSError | None = None
    for attempt in range(5):
        try:
            if dst.exists() or dst.is_symlink():
                _make_writable_and_remove(dst)
            shutil.move(str(src), str(dst))
            return
        except OSError as exc:
            last_exc = exc
            if attempt < 4:
                time.sleep(0.25)
    if last_exc is not None:
        raise last_exc


def load_manifest(dest_dir: Path) -> dict[str, dict]:
    """Load `.offscript_manifest.json` from `dest_dir`, returning an empty dict on error."""
    manifest_path = Path(dest_dir) / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def save_manifest(dest_dir: Path, manifest: dict[str, dict]) -> None:
    """Persist `.offscript_manifest.json` atomically inside `dest_dir`."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = dest_dir / MANIFEST_FILENAME
    tmp_path = dest_dir / f"{MANIFEST_FILENAME}.tmp"
    try:
        tmp_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        tmp_path.replace(manifest_path)
    except OSError:
        try:
            manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        except OSError:
            pass


def compute_item_destinations(
    dest_dir: Path,
    app_id: str,
    items: Sequence[WorkshopItem],
    layout: str,
) -> dict[str, Path]:
    """Compute final destination folder per item, resolving clean_name collisions."""
    dest_dir = Path(dest_dir)
    if layout in ("clean_name", "game_native"):
        cleaned_names = {
            it.item_id: sanitize_folder_name(clean_mod_title(it.title)) for it in items
        }
        counts: dict[str, int] = {}
        for cname in cleaned_names.values():
            key = cname.lower()
            counts[key] = counts.get(key, 0) + 1
        result: dict[str, Path] = {}
        for it in items:
            cname = cleaned_names[it.item_id]
            if counts.get(cname.lower(), 0) > 1:
                result[it.item_id] = dest_dir / f"{cname} [{it.item_id}]"
            else:
                result[it.item_id] = dest_dir / cname
        return result

    return {
        it.item_id: SteamCMDRunner.item_destination(dest_dir, app_id, it, layout)
        for it in items
    }


def resolve_installed_paths(
    dest_dir: Path,
    app_id: str,
    item: WorkshopItem,
    layout: str,
    manifest: dict[str, dict] | None = None,
    dest_override: Path | None = None,
) -> list[Path]:
    """Return existing installed folder path(s) for `item` on disk."""
    dest_dir = Path(dest_dir)
    manifest_map = manifest if manifest is not None else load_manifest(dest_dir)
    entry = manifest_map.get(item.item_id)
    found: list[Path] = []
    if entry and isinstance(entry.get("paths"), list):
        for raw_rel in entry["paths"]:
            if not isinstance(raw_rel, str) or not raw_rel.strip():
                continue
            cand = Path(raw_rel)
            if not cand.is_absolute():
                cand = dest_dir / cand
            if _dir_has_files(cand):
                found.append(cand)
    if found:
        return found

    # Fallback checks: target layout path, clean_name, name_id, id, steam
    candidates: list[Path] = []
    if dest_override is not None:
        candidates.append(dest_override)
    for lay in (layout, "clean_name", "name_id", "id", "steam"):
        candidates.append(SteamCMDRunner.item_destination(dest_dir, app_id, item, lay))

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand).lower()
        if key in seen:
            continue
        seen.add(key)
        if _dir_has_files(cand):
            return [cand]
    return []


def check_items_local_status(
    dest_dir: Path,
    app_id: str,
    items: Sequence[WorkshopItem],
    layout: str,
) -> dict[str, tuple[str, list[Path]]]:
    """Check whether each item is installed, has an update available, or is missing."""
    dest_dir = Path(dest_dir)
    manifest = load_manifest(dest_dir)
    dest_map = compute_item_destinations(dest_dir, app_id, items, layout)
    results: dict[str, tuple[str, list[Path]]] = {}

    for it in items:
        paths = resolve_installed_paths(
            dest_dir,
            app_id,
            it,
            layout,
            manifest=manifest,
            dest_override=dest_map.get(it.item_id),
        )
        if not paths:
            empty_cands: list[Path] = []
            entry = manifest.get(it.item_id)
            if entry and isinstance(entry.get("paths"), list):
                for raw_rel in entry["paths"]:
                    if isinstance(raw_rel, str) and raw_rel.strip():
                        p = Path(raw_rel)
                        if not p.is_absolute():
                            p = dest_dir / p
                        if p.is_dir() and not _dir_has_files(p):
                            empty_cands.append(p)
            if not empty_cands:
                for cand in (
                    dest_map.get(it.item_id),
                    SteamCMDRunner.item_destination(dest_dir, app_id, it, layout),
                    SteamCMDRunner.item_destination(dest_dir, app_id, it, "id"),
                ):
                    if cand is not None and cand.is_dir() and not _dir_has_files(cand):
                        empty_cands.append(cand)
                        break
            if empty_cands:
                results[it.item_id] = ("empty_corrupted", empty_cands)
            else:
                results[it.item_id] = ("missing", [])
            continue
        entry = manifest.get(it.item_id, {})
        local_updated = int(entry.get("time_updated") or 0)
        if local_updated > 0 and it.time_updated > local_updated:
            results[it.item_id] = ("update_available", paths)
        else:
            results[it.item_id] = ("installed", paths)
    return results


def compute_sync_code(
    items: Sequence[WorkshopItem],
    status_map: dict[str, tuple[str, list[Path]]],
) -> str:
    """Compute a deterministic 6-char Mate Sync Code representing collection state."""
    if not items:
        return "SYNC-EMPTY"
    parts = sorted(
        f"{it.item_id}:{status_map.get(it.item_id, ('missing', []))[0]}"
        for it in items
    )
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    return f"SYNC-{digest[:6].upper()}"


def delete_installed_mod(dest_dir: Path, item_id: str, paths: Sequence[Path]) -> None:
    """Delete installed mod folder(s) and remove `item_id` from the local manifest."""
    dest_dir = Path(dest_dir)
    for path in paths:
        if path.exists():
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=False)
            else:
                path.unlink(missing_ok=True)
    manifest = load_manifest(dest_dir)
    if item_id in manifest:
        manifest.pop(item_id, None)
        save_manifest(dest_dir, manifest)


def audit_installed_dependencies(dest_dir: Path, app_id: str) -> list[dict[str, object]]:
    """Audit locally installed mods in `dest_dir` for missing declared dependencies."""
    dest_dir = Path(dest_dir)
    if not dest_dir.is_dir():
        return []

    missing: list[dict[str, object]] = []

    if str(app_id).strip() == "108600":
        installed_ids: set[str] = set()
        required_map: dict[str, tuple[str, list[str]]] = {}  # norm_id -> (raw_id, [required_by])

        try:
            info_files = list(dest_dir.rglob("mod.info"))
        except OSError:
            info_files = []

        parsed_entries: list[tuple[str, list[str], list[str]]] = []
        for info_file in info_files:
            try:
                rel_parts = info_file.relative_to(dest_dir).parts
            except ValueError:
                rel_parts = ()
            mod_label = rel_parts[0] if rel_parts else info_file.parent.name
            ids_here: list[str] = []
            reqs_here: list[str] = []
            try:
                lines = info_file.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                stripped = line.strip()
                low = stripped.lower()
                if low.startswith("id="):
                    val = stripped.split("=", 1)[1].strip().lstrip("\\/")
                    if val:
                        ids_here.append(val)
                        installed_ids.add(val.lower())
                elif low.startswith("require="):
                    raw_reqs = stripped.split("=", 1)[1]
                    for tok in re.split(r"[,;]+", raw_reqs):
                        req_val = tok.strip().lstrip("\\/")
                        if req_val:
                            reqs_here.append(req_val)
            parsed_entries.append((mod_label, ids_here, reqs_here))

        for mod_label, _ids, reqs in parsed_entries:
            for req_raw in reqs:
                norm = req_raw.lower()
                if norm not in installed_ids:
                    if norm not in required_map:
                        required_map[norm] = (req_raw, [mod_label])
                    elif mod_label not in required_map[norm][1]:
                        required_map[norm][1].append(mod_label)

        for _norm, (raw_req, req_by) in sorted(required_map.items()):
            missing.append(
                {
                    "dep_id": raw_req,
                    "required_by": req_by,
                    "workshop_id": "",
                    "search_url": (
                        "https://steamcommunity.com/workshop/browse/?appid=108600&searchtext="
                        + urllib.parse.quote(raw_req)
                    ),
                }
            )
        return missing

    if str(app_id).strip() == "294100":
        installed_pkgs: set[str] = set()
        pending_deps: dict[str, tuple[str, str, list[str]]] = {}  # pkg_low -> (display, ws_id, [req_by])

        try:
            about_files = [p / "About" / "About.xml" for p in dest_dir.iterdir() if p.is_dir()]
        except OSError:
            about_files = []

        parsed_xmls: list[tuple[str, list[tuple[str, str, str]]]] = []
        for about_xml in about_files:
            if not about_xml.is_file():
                continue
            try:
                tree = ET.parse(about_xml)
                root = tree.getroot()
            except Exception:
                continue
            mod_name = (root.findtext("name") or about_xml.parent.parent.name).strip()
            pkg_id = (root.findtext("packageId") or "").strip()
            if pkg_id:
                installed_pkgs.add(pkg_id.lower())
            deps_here: list[tuple[str, str, str]] = []
            deps_el = root.find("modDependencies")
            if deps_el is not None:
                for li in deps_el.findall("li"):
                    dep_pkg = (li.findtext("packageId") or "").strip()
                    disp = (li.findtext("displayName") or dep_pkg).strip()
                    ws_url = (li.findtext("steamWorkshopUrl") or "").strip()
                    m_ws = re.search(r"[?&]id=(\d+)", ws_url)
                    ws_id = m_ws.group(1) if m_ws else ""
                    if dep_pkg:
                        deps_here.append((dep_pkg, disp, ws_id))
            parsed_xmls.append((mod_name, deps_here))

        for mod_name, deps_here in parsed_xmls:
            for dep_pkg, disp, ws_id in deps_here:
                low = dep_pkg.lower()
                if low not in installed_pkgs:
                    if low not in pending_deps:
                        pending_deps[low] = (disp or dep_pkg, ws_id, [mod_name])
                    else:
                        old_disp, old_ws, req_by = pending_deps[low]
                        if mod_name not in req_by:
                            req_by.append(mod_name)
                        if not old_ws and ws_id:
                            pending_deps[low] = (old_disp, ws_id, req_by)

        for _low, (disp, ws_id, req_by) in sorted(pending_deps.items()):
            url = (
                f"https://steamcommunity.com/sharedfiles/filedetails/?id={ws_id}"
                if ws_id
                else "https://steamcommunity.com/workshop/browse/?appid=294100&searchtext="
                + urllib.parse.quote(disp)
            )
            missing.append(
                {
                    "dep_id": disp,
                    "required_by": req_by,
                    "workshop_id": ws_id,
                    "search_url": url,
                }
            )
        return missing

    return missing


def _copy_mod_directory(src: Path, dst: Path) -> None:
    """Copy mod directory `src` into `dst`, replacing any prior `dst` cleanly."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() == dst.resolve():
        return
    if dst.exists():
        if dst.is_dir():
            shutil.rmtree(dst)
        else:
            dst.unlink()
    shutil.copytree(str(src), str(dst))


def _transfer_mod_directory(src: Path, dst: Path, copy_only: bool = False) -> None:
    if copy_only:
        _copy_mod_directory(src, dst)
    else:
        _move_mod_directory(src, dst)


def _is_pz_mod_root(directory: Path) -> bool:
    """Return True if `directory` is a Project Zomboid B41 or B42 mod folder."""
    if not directory.is_dir():
        return False
    if (directory / "mod.info").is_file():
        return True
    try:
        for child in directory.iterdir():
            if not child.is_dir():
                continue
            low = child.name.lower()
            if (low == "common" or low.startswith("42")) and (child / "mod.info").is_file():
                return True
    except OSError:
        pass
    return False


def _find_pz_mod_roots(root: Path, max_depth: int = 4) -> list[Path]:
    """Recursively locate Project Zomboid mod roots without splitting 42/ or common/."""
    found: list[Path] = []
    seen: set[str] = set()

    def _walk(cur: Path, depth: int) -> None:
        if depth > max_depth or not cur.is_dir():
            return
        if depth > 0 and _is_pz_mod_root(cur):
            key = str(cur).lower()
            if key not in seen:
                seen.add(key)
                found.append(cur)
            return
        try:
            children = sorted((p for p in cur.iterdir() if p.is_dir()), key=lambda p: p.name.lower())
        except OSError:
            return
        for child in children:
            _walk(child, depth + 1)

    if _is_pz_mod_root(root):
        return [root]
    _walk(root, 0)
    return found


def parse_pz_mod_ids(mod_root: Path) -> list[str]:
    """Extract `id=...` values from `mod.info` files inside a PZ mod root."""
    ids: list[str] = []
    seen: set[str] = set()
    candidates = [mod_root / "mod.info"]
    try:
        for child in mod_root.iterdir():
            if child.is_dir() and (child.name.lower() == "common" or child.name.startswith("42")):
                candidates.append(child / "mod.info")
    except OSError:
        pass

    for info_file in candidates:
        if not info_file.is_file():
            continue
        try:
            for line in info_file.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("id="):
                    mod_id = stripped.split("=", 1)[1].strip()
                    if mod_id and mod_id not in seen:
                        seen.add(mod_id)
                        ids.append(mod_id)
        except OSError:
            continue
    return ids


def _install_paradox_mod(
    staged_mod: Path,
    dest_dir: Path,
    item_id: str,
    copy_only: bool = False,
) -> list[Path]:
    """Install a Paradox Interactive mod folder and generate `<item_id>.mod` descriptor."""
    target_dir = dest_dir / item_id
    _transfer_mod_directory(staged_mod, target_dir, copy_only=copy_only)

    desc_path = target_dir / "descriptor.mod"
    if desc_path.is_file():
        text = desc_path.read_text(encoding="utf-8", errors="replace")
    else:
        text = f'name="Workshop Mod {item_id}"\n'

    lines = [ln for ln in text.splitlines() if not ln.strip().lower().startswith("path=")]
    lines.append(f'path="mod/{item_id}"')
    out_mod = dest_dir / f"{item_id}.mod"
    out_mod.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return [target_dir, out_mod]


_GENERIC_MOD_MARKERS = (
    "About/About.xml",
    "mod.info",
    "SubModule.xml",
    "addon.json",
    "meta.cpp",
    "mod.cpp",
    "manifest.json",
    "info.json",
)


def _has_generic_mod_marker(directory: Path) -> bool:
    for rel in _GENERIC_MOD_MARKERS:
        if (directory / rel).exists():
            return True
    return False


def _move_game_native_mod(
    staged_mod: Path,
    dest_dir: Path,
    fallback_dst: Path,
    unwrap_subdirs: Sequence[str],
    app_id: str = "",
    item_id: str = "",
    strategy: str = "",
    copy_only: bool = False,
) -> list[Path]:
    """Install a mod using game-native structure so the target game recognizes it immediately."""
    eff_strategy = strategy or ("pz_mods" if app_id == "108600" else "unwrap_or_clean")

    # 1. Project Zomboid B41 / B42
    if eff_strategy == "pz_mods" or app_id == "108600":
        pz_roots = _find_pz_mod_roots(staged_mod)
        if pz_roots:
            installed_paths: list[Path] = []
            for mod_root in pz_roots:
                folder_name = (
                    sanitize_folder_name(fallback_dst.name, max_len=120)
                    if mod_root == staged_mod
                    else sanitize_folder_name(mod_root.name, max_len=120)
                )
                target = dest_dir / folder_name
                _transfer_mod_directory(mod_root, target, copy_only=copy_only)
                installed_paths.append(target)
            if not copy_only and staged_mod.exists() and staged_mod not in installed_paths:
                shutil.rmtree(staged_mod, ignore_errors=True)
            return installed_paths

    # 2. Paradox Interactive (Stellaris, HOI4, CK3, EU4, Victoria 3)
    if eff_strategy == "paradox_mod" or app_id in {"281990", "394360", "236850", "1158310", "529340"}:
        effective_id = item_id or fallback_dst.name
        return _install_paradox_mod(staged_mod, dest_dir, effective_id, copy_only=copy_only)

    # 3. Single-file package mods (L4D2 .vpk, tModLoader .tmod, GMod .gma)
    pkg_exts = {".vpk", ".tmod", ".gma"}
    try:
        root_pkgs = [
            p for p in staged_mod.iterdir() if p.is_file() and p.suffix.lower() in pkg_exts
        ]
    except OSError:
        root_pkgs = []
    if eff_strategy == "single_file" or root_pkgs:
        if not root_pkgs:
            # Also check one level down
            try:
                root_pkgs = [
                    p
                    for sub in staged_mod.iterdir()
                    if sub.is_dir()
                    for p in sub.iterdir()
                    if p.is_file() and p.suffix.lower() in pkg_exts
                ]
            except OSError:
                root_pkgs = []
        if root_pkgs:
            dest_dir.mkdir(parents=True, exist_ok=True)
            installed_files: list[Path] = []
            for pkg in root_pkgs:
                dst_file = dest_dir / pkg.name
                if copy_only:
                    shutil.copy2(str(pkg), str(dst_file))
                else:
                    shutil.move(str(pkg), str(dst_file))
                installed_files.append(dst_file)
            if not copy_only:
                shutil.rmtree(staged_mod, ignore_errors=True)
            return installed_files

    # 4. Generic unwrap (RimWorld, Cities: Skylines, Arma 3, Bannerlord, Kenshi, any Steam game)
    unwrapped_sources: list[Path] = []
    probe_subdirs = list(dict.fromkeys([*unwrap_subdirs, "mods", "Mods", "addons", "Addons"]))
    if not _has_generic_mod_marker(staged_mod):
        for sub_name in probe_subdirs:
            sub_dir = staged_mod / sub_name
            if sub_dir.is_dir():
                children = [p for p in sub_dir.iterdir() if p.is_dir()]
                if children:
                    unwrapped_sources.extend(children)
        # If staged_mod contains a single inner folder that holds mod markers, unwrap it
        if not unwrapped_sources:
            try:
                top_dirs = [p for p in staged_mod.iterdir() if p.is_dir()]
                top_files = [p for p in staged_mod.iterdir() if p.is_file()]
                if len(top_dirs) == 1 and not top_files and _has_generic_mod_marker(top_dirs[0]):
                    unwrapped_sources = [top_dirs[0]]
            except OSError:
                pass

    if not unwrapped_sources:
        _transfer_mod_directory(staged_mod, fallback_dst, copy_only=copy_only)
        return [fallback_dst]

    installed_paths = []
    for child in unwrapped_sources:
        target = dest_dir / sanitize_folder_name(child.name, max_len=120)
        _transfer_mod_directory(child, target, copy_only=copy_only)
        installed_paths.append(target)

    if not copy_only:
        shutil.rmtree(staged_mod, ignore_errors=True)
    return installed_paths


def install_existing_folder_to_game(
    source_dir: Path,
    dest_dir: Path,
    app_id: str,
    strategy: str = "",
    unwrap_subdirs: Sequence[str] = (),
    copy_mode: bool = True,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, object]:
    """Scan an existing downloads folder and install/unwrap every mod into `dest_dir` ready for the game."""
    source_dir = Path(source_dir)
    dest_dir = Path(dest_dir)
    if not source_dir.is_dir():
        raise RuntimeError(f"Source folder does not exist: {source_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)

    same_dir = source_dir.resolve() == dest_dir.resolve()
    effective_copy = False if same_dir else copy_mode
    eff_strategy = strategy or ("pz_mods" if app_id == "108600" else "unwrap_or_clean")

    entries = sorted((p for p in source_dir.iterdir() if p.is_dir()), key=lambda p: p.name.lower())
    manifest = load_manifest(dest_dir)
    scanned = 0
    installed_folders = 0
    skipped = 0
    errors: list[str] = []

    for idx, entry in enumerate(entries, start=1):
        if entry.name.startswith("_") or entry.name.startswith("."):
            continue
        scanned += 1
        if progress_cb:
            progress_cb(f"Processing ({idx}/{len(entries)}): {entry.name}")

        # If repairing in-place inside dest_dir, leave already-valid mod roots untouched
        if same_dir:
            if (eff_strategy == "pz_mods" and _is_pz_mod_root(entry)) or (
                eff_strategy != "pz_mods" and _has_generic_mod_marker(entry)
            ):
                skipped += 1
                continue

        # Extract trailing [ID] or numeric folder name for manifest tracking
        item_id = entry.name if entry.name.isdigit() else ""
        if not item_id and entry.name.endswith("]") and "[" in entry.name:
            cand = entry.name.rsplit("[", 1)[-1].rstrip("]").strip()
            if cand.isdigit():
                item_id = cand

        fallback_name = sanitize_folder_name(clean_mod_title(entry.name)) or entry.name
        fallback_dst = dest_dir / fallback_name

        try:
            paths = _move_game_native_mod(
                entry,
                dest_dir,
                fallback_dst,
                unwrap_subdirs=unwrap_subdirs,
                app_id=app_id,
                item_id=item_id or entry.name,
                strategy=eff_strategy,
                copy_only=effective_copy,
            )
            installed_folders += len(paths)
            if item_id:
                rel_paths: list[str] = []
                for p in paths:
                    try:
                        rel_paths.append(str(p.relative_to(dest_dir)))
                    except ValueError:
                        rel_paths.append(str(p))
                existing_meta = manifest.get(item_id, {})
                manifest[item_id] = {
                    "title": existing_meta.get("title") or entry.name,
                    "clean_name": existing_meta.get("clean_name") or fallback_name,
                    "app_id": app_id,
                    "time_updated": existing_meta.get("time_updated", 0),
                    "layout": "game_native",
                    "paths": rel_paths,
                }
        except OSError as exc:
            errors.append(f"{entry.name}: {exc}")

    if manifest:
        save_manifest(dest_dir, manifest)

    return {
        "scanned": scanned,
        "installed_folders": installed_folders,
        "skipped": skipped,
        "errors": errors,
    }


def find_local_cached_mod(
    search_dirs: Sequence[Path],
    dest_dir: Path,
    app_id: str,
    item: WorkshopItem,
    manifest_cache: dict[str, dict[str, dict]] | None = None,
) -> Path | None:
    """Locate an already-downloaded copy of `item` in prior download or Steam folders."""
    try:
        dest_resolved = str(Path(dest_dir).resolve()).lower()
    except OSError:
        dest_resolved = str(dest_dir).lower()

    effective_app_id = item.app_id or app_id
    clean_title = sanitize_folder_name(clean_mod_title(item.title))
    name_with_id = f"{clean_title} [{item.item_id}]"
    seen_dirs: set[str] = {dest_resolved}

    for raw_dir in search_dirs:
        sdir = Path(raw_dir)
        if not sdir.is_dir():
            continue
        try:
            key = str(sdir.resolve()).lower()
        except OSError:
            key = str(sdir).lower()
        if key in seen_dirs:
            continue
        seen_dirs.add(key)

        if manifest_cache is not None:
            if key not in manifest_cache:
                manifest_cache[key] = load_manifest(sdir)
            s_manifest = manifest_cache[key]
        else:
            s_manifest = load_manifest(sdir)

        m_entry = s_manifest.get(item.item_id)
        if m_entry:
            local_updated = int(m_entry.get("time_updated") or 0)
            if local_updated > 0 and item.time_updated > local_updated:
                continue
            for raw_rel in m_entry.get("paths") or []:
                if not isinstance(raw_rel, str) or not raw_rel.strip():
                    continue
                cand = Path(raw_rel)
                if not cand.is_absolute():
                    cand = sdir / cand
                if _dir_has_files(cand):
                    # Only reuse single-folder cached entries via manifest if not already unwrapped multi-root
                    if len(m_entry.get("paths") or []) == 1:
                        return cand

        candidates = [
            sdir / item.item_id,
            sdir / "steamapps" / "workshop" / "content" / effective_app_id / item.item_id,
            sdir / clean_title,
            sdir / name_with_id,
        ]
        for cand in candidates:
            if _dir_has_files(cand):
                return cand
    return None


def _make_writable_and_remove(path: Path) -> None:
    """Clear read-only attributes on Windows and remove a file or directory tree safely."""
    target = Path(path)
    if not target.exists() and not target.is_symlink():
        return

    def _on_rm_error(func: Callable, err_path: str, _exc_info: object) -> None:
        try:
            os.chmod(err_path, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(err_path)

    for attempt in range(3):
        try:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, onerror=_on_rm_error)
            else:
                try:
                    os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
                target.unlink(missing_ok=True)
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(0.25 * (attempt + 1))


def _merge_save_manifest(dest_dir: Path, updates: dict[str, dict]) -> dict[str, dict]:
    """Thread-safe merge of `updates` into `<dest_dir>/.offscript_manifest.json`."""
    with _MANIFEST_LOCK:
        merged = load_manifest(dest_dir)
        merged.update(updates)
        save_manifest(dest_dir, merged)
        return merged


def heal_failed_item_state(
    staging_dir: Path,
    steamcmd_dir: Path,
    app_id: str,
    item_id: str,
    reason: str = "",
) -> list[str]:
    """Diagnose and clean partial downloads, locks, or corrupt SteamCMD cache before retry."""
    actions: list[str] = []
    staging_dir = Path(staging_dir)
    steamcmd_dir = Path(steamcmd_dir)
    eff_app = str(app_id or "").strip()
    eff_id = str(item_id or "").strip()

    ws_root = staging_dir / "steamapps" / "workshop"
    candidates = [
        ws_root / "content" / eff_app / eff_id,
        ws_root / "downloads" / eff_app / eff_id,
        ws_root / "temp" / eff_app / eff_id,
    ]
    for cand in candidates:
        try:
            if cand.exists():
                _make_writable_and_remove(cand)
                actions.append(f"cleared partial {cand.parent.name}/{eff_id}")
        except OSError:
            pass

    acf_file = ws_root / f"appworkshop_{eff_app}.acf"
    try:
        if acf_file.is_file():
            acf_file.unlink(missing_ok=True)
            actions.append(f"reset appworkshop_{eff_app}.acf")
    except OSError:
        pass

    low_reason = (reason or "").lower()
    if any(
        tok in low_reason
        for tok in ("timeout", "fail", "corrupt", "missing", "error", "disk", "move", "empty", "crash")
    ) or not low_reason:
        for cache_name in ("appcache", "depotcache"):
            cdir = steamcmd_dir / cache_name
            try:
                if cdir.is_dir():
                    _make_writable_and_remove(cdir)
                    actions.append(f"cleared steamcmd/{cache_name}")
            except OSError:
                pass

    return actions


def prepare_steamcmd_worker_dir(
    primary_steamcmd_dir: Path,
    worker_index: int,
    force_reseed: bool = False,
) -> Path:
    """Provision an isolated SteamCMD sandbox directory for concurrent worker `worker_index`."""
    primary = Path(primary_steamcmd_dir)
    worker_dir = primary.parent / "steamcmd_workers" / f"worker_{int(worker_index)}"
    worker_dir.mkdir(parents=True, exist_ok=True)

    if force_reseed:
        for stale in ("appcache", "depotcache", "logs"):
            p = worker_dir / stale
            if p.exists():
                try:
                    _make_writable_and_remove(p)
                except OSError:
                    pass

    static_files = (
        "steamcmd.exe",
        "steamclient.dll",
        "steamclient64.dll",
        "tier0_s.dll",
        "tier0_s64.dll",
        "vstdlib_s.dll",
        "vstdlib_s64.dll",
        "crashhandler.dll",
        "steamerrorreporter.exe",
    )
    static_dirs = ("package", "public", "steam", "linux32")

    for fname in static_files:
        src = primary / fname
        dst = worker_dir / fname
        if src.is_file() and (force_reseed or not dst.exists()):
            shutil.copy2(src, dst)

    for dname in static_dirs:
        src_d = primary / dname
        dst_d = worker_dir / dname
        if src_d.is_dir() and (force_reseed or not dst_d.exists()):
            if dst_d.exists():
                try:
                    _make_writable_and_remove(dst_d)
                except OSError:
                    pass
            shutil.copytree(src_d, dst_d, dirs_exist_ok=True)

    exe = worker_dir / "steamcmd.exe"
    if not exe.is_file():
        raise FileNotFoundError(
            f"SteamCMD executable missing when preparing worker {worker_index}: {exe}"
        )
    return worker_dir


class SteamCMDRunner:
    """Manages downloading SteamCMD, bootstrapping it, and running workshop batches."""

    def __init__(
        self,
        steamcmd_dir: Path,
        on_log: Callable[[str], None] | None = None,
        on_item_status: Callable[[str, str], None] | None = None,
        on_progress: Callable[[int, int, str], None] | None = None,
        on_telemetry: Callable[[LiveTelemetry], None] | None = None,
    ) -> None:
        self.steamcmd_dir = Path(steamcmd_dir)
        self.on_log = on_log or (lambda _msg: None)
        self.on_item_status = on_item_status or (lambda _id, _status: None)
        self.on_progress = on_progress or (lambda _done, _total, _msg: None)
        self.on_telemetry = on_telemetry or (lambda _tel: None)

        self._cancel_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._active_proc: subprocess.Popen[str] | None = None
        self._children_lock = threading.Lock()
        self._active_children: list[SteamCMDRunner] = []

    def reset_cancel(self) -> None:
        self._cancel_event.clear()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def cancel(self) -> None:
        """Signal cancellation and terminate any active SteamCMD subprocess tree."""
        self._cancel_event.set()
        with self._proc_lock:
            proc = self._active_proc
        if proc and proc.poll() is None:
            self._terminate_process_tree(proc)
        with self._children_lock:
            children = list(self._active_children)
        for child in children:
            child.cancel()

    def _terminate_process_tree(self, proc: subprocess.Popen[str]) -> None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=_CREATE_NO_WINDOW,
                    check=False,
                )
                return
            except Exception:
                pass
        try:
            proc.terminate()
        except Exception:
            pass

    def _is_bootstrapped(self) -> bool:
        return (self.steamcmd_dir / "steamclient.dll").is_file() or (
            self.steamcmd_dir / "package"
        ).is_dir()

    def _run_process(
        self,
        args: list[str],
        line_cb: Callable[[str], None] | None = None,
        tail_console_log: bool = False,
        poll_cb: Callable[[], None] | None = None,
    ) -> int:
        console_log_path = self.steamcmd_dir / "logs" / "console_log.txt"
        log_offset = 0
        if tail_console_log and console_log_path.is_file():
            try:
                log_offset = console_log_path.stat().st_size
            except OSError:
                log_offset = 0

        proc = subprocess.Popen(
            args,
            cwd=str(self.steamcmd_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=_CREATE_NO_WINDOW,
        )
        with self._proc_lock:
            self._active_proc = proc

        stop_monitor = threading.Event()
        log_lines_emitted = 0
        stdout_fallback_lines: list[str] = []

        def _emit_line(line: str) -> None:
            self.on_log(line)
            if line_cb:
                line_cb(line)

        def _monitor_loop() -> None:
            nonlocal log_offset, log_lines_emitted
            while not stop_monitor.is_set():
                if self._cancel_event.is_set() and proc.poll() is None:
                    self._terminate_process_tree(proc)
                    break
                lines, log_offset = _tail_new_lines(console_log_path, log_offset)
                for line in lines:
                    log_lines_emitted += 1
                    _emit_line(line)
                if poll_cb and not self._cancel_event.is_set():
                    poll_cb()
                stop_monitor.wait(0.25)

        monitor_thread: threading.Thread | None = None
        if tail_console_log:
            monitor_thread = threading.Thread(target=_monitor_loop, daemon=True)
            monitor_thread.start()

        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip("\r\n")
                    if line:
                        if tail_console_log:
                            stdout_fallback_lines.append(line)
                        else:
                            _emit_line(line)
                    if self._cancel_event.is_set() and proc.poll() is None:
                        self._terminate_process_tree(proc)
                        break

            exit_code = proc.wait()

            if tail_console_log:
                stop_monitor.set()
                if monitor_thread is not None:
                    monitor_thread.join(timeout=2.0)
                final_lines, log_offset = _tail_new_lines(
                    console_log_path, log_offset, include_partial=True
                )
                for line in final_lines:
                    log_lines_emitted += 1
                    _emit_line(line)
                if log_lines_emitted == 0 and stdout_fallback_lines:
                    for line in stdout_fallback_lines:
                        _emit_line(line)

            return exit_code
        finally:
            stop_monitor.set()
            if monitor_thread is not None and monitor_thread.is_alive():
                monitor_thread.join(timeout=1.0)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            with self._proc_lock:
                if self._active_proc is proc:
                    self._active_proc = None

    def ensure_steamcmd(self) -> Path:
        """Ensure steamcmd.exe is downloaded, extracted, and self-updated."""
        self.steamcmd_dir.mkdir(parents=True, exist_ok=True)
        exe_path = self.steamcmd_dir / "steamcmd.exe"

        if not exe_path.is_file():
            zip_path = self.steamcmd_dir / "steamcmd.zip"
            self.on_log(f"Downloading SteamCMD from {STEAMCMD_ZIP_URL}...")
            self.on_progress(0, 1, "Downloading SteamCMD (~1 MB)...")
            try:
                req = urllib.request.Request(
                    STEAMCMD_ZIP_URL,
                    headers={"User-Agent": "SteamWorkshopDownloader/1.0"},
                )
                with urllib.request.urlopen(req, timeout=60) as resp, open(zip_path, "wb") as out:
                    shutil.copyfileobj(resp, out)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise RuntimeError(f"Failed to download SteamCMD: {exc}") from exc

            self.on_log(f"Extracting SteamCMD to {self.steamcmd_dir}...")
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(self.steamcmd_dir)
            finally:
                if zip_path.exists():
                    zip_path.unlink(missing_ok=True)

            if not exe_path.is_file():
                raise RuntimeError("steamcmd.exe was not found after extracting steamcmd.zip")

        if self._cancel_event.is_set():
            return exe_path

        if not self._is_bootstrapped():
            self.on_log("Initializing SteamCMD (first-time self-update)...")
            self.on_progress(0, 1, "Initializing SteamCMD (first-time update)...")
            code = self._run_process([str(exe_path), "+quit"], tail_console_log=False)
            if not self._cancel_event.is_set() and not self._is_bootstrapped():
                raise RuntimeError(
                    f"SteamCMD self-update failed (exit code {code}) before completing setup."
                )

        return exe_path

    @staticmethod
    def item_destination(
        dest_dir: Path,
        app_id: str,
        item: WorkshopItem,
        layout: str,
    ) -> Path:
        """Compute the final output directory for an item based on the selected layout."""
        effective_app_id = item.app_id or app_id
        if layout in ("clean_name", "game_native"):
            return dest_dir / sanitize_folder_name(clean_mod_title(item.title))
        if layout in ("name", "name_id"):
            folder = f"{sanitize_folder_name(clean_mod_title(item.title))} [{item.item_id}]"
            return dest_dir / folder
        if layout == "steam":
            return dest_dir / "steamapps" / "workshop" / "content" / effective_app_id / item.item_id
        return dest_dir / item.item_id

    def _deploy_cached_source_to_dest(
        self,
        cached_src: Path,
        dest_dir: Path,
        target: Path,
        app_id: str,
        item: WorkshopItem,
        layout: str,
        effective_unwrap: Sequence[str],
        effective_strategy: str,
        manifest: dict[str, dict],
    ) -> list[Path]:
        if layout == "game_native":
            installed_paths = _move_game_native_mod(
                cached_src,
                dest_dir,
                target,
                effective_unwrap,
                app_id=item.app_id or app_id,
                item_id=item.item_id,
                strategy=effective_strategy,
                copy_only=True,
            )
        else:
            _copy_mod_directory(cached_src, target)
            installed_paths = [target]
        rel_paths: list[str] = []
        for p in installed_paths:
            try:
                rel_paths.append(str(p.relative_to(dest_dir)))
            except ValueError:
                rel_paths.append(str(p))
        manifest[item.item_id] = {
            "title": item.title,
            "clean_name": clean_mod_title(item.title),
            "app_id": item.app_id or app_id,
            "time_updated": item.time_updated,
            "layout": layout,
            "paths": rel_paths,
        }
        return installed_paths

    def download_items(
        self,
        app_id: str,
        items: list[WorkshopItem],
        dest_dir: Path,
        layout: str = "clean_name",
        skip_existing: bool = True,
        batch_size: int = 25,
        max_retries: int = 3,
        username: str = "anonymous",
        password: str = "",
        unwrap_subdirs: Sequence[str] = (),
        update_outdated: bool = True,
        all_items_for_collision: Sequence[WorkshopItem] | None = None,
        strategy: str = "",
        local_search_dirs: Sequence[Path] = (),
        vault_dir: Path | None = None,
        parallel_workers: int = 2,
        _skip_recovery: bool = False,
    ) -> DownloadSummary:
        """Download all given Workshop items in batches with live telemetry, Vault reuse, and retries."""
        self.reset_cancel()
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        vault_path = Path(vault_dir) if vault_dir else None
        vault_status_map: dict[str, tuple[str, Path | None]] = {}
        store_vault_fn = None
        if vault_path is not None:
            from mod_vault import check_vault_status, store_mod_in_vault

            store_vault_fn = store_mod_in_vault
            if skip_existing:
                vault_status_map = check_vault_status(vault_path, app_id, items)

        total = len(items)
        if total == 0:
            return DownloadSummary(total=0, downloaded=0, skipped=0)

        collision_pool = list(all_items_for_collision) if all_items_for_collision else items
        full_dest_map = compute_item_destinations(dest_dir, app_id, collision_pool, layout)
        item_by_id = {item.item_id: item for item in items}
        dest_map = {
            item.item_id: full_dest_map.get(
                item.item_id, self.item_destination(dest_dir, app_id, item, layout)
            )
            for item in items
        }

        with _MANIFEST_LOCK:
            manifest = load_manifest(dest_dir)
        effective_unwrap = tuple(unwrap_subdirs) or (("mods",) if app_id == "108600" else ())
        effective_strategy = strategy or ("pz_mods" if app_id == "108600" else "unwrap_or_clean")

        pending_ids: list[str] = []
        skipped_count = 0
        downloaded_count = 0
        reused_count = 0
        session_completed_bytes = 0
        session_start = time.monotonic()
        failed_ids_live: set[str] = set()
        manifest_cache: dict[str, dict[str, dict]] = {}
        pre_manifest_dirty = False

        for item in items:
            target = dest_map[item.item_id]
            existing_paths = resolve_installed_paths(
                dest_dir,
                app_id,
                item,
                layout,
                manifest=manifest,
                dest_override=target,
            )
            entry = manifest.get(item.item_id, {})
            local_updated = int(entry.get("time_updated") or 0)
            needs_update = (
                update_outdated
                and local_updated > 0
                and item.time_updated > local_updated
            )
            if skip_existing and existing_paths and not needs_update:
                skipped_count += 1
                self.on_item_status(item.item_id, "Installed")
                continue

            if skip_existing and vault_path is not None and not self._cancel_event.is_set():
                v_status, v_path = vault_status_map.get(item.item_id, ("missing", None))
                if v_path is not None and (v_status == "cached" or not update_outdated):
                    try:
                        self._deploy_cached_source_to_dest(
                            v_path,
                            dest_dir,
                            target,
                            app_id,
                            item,
                            layout,
                            effective_unwrap,
                            effective_strategy,
                            manifest,
                        )
                        pre_manifest_dirty = True
                        reused_count += 1
                        downloaded_count += 1
                        session_completed_bytes += _get_dir_size_bytes(v_path)
                        self.on_log(f"Installed {item.item_id} from Vault ({v_path})")
                        self.on_item_status(item.item_id, "Installed (Vault)")
                        self.on_progress(
                            skipped_count + reused_count,
                            total,
                            f"Installed from Vault {skipped_count + reused_count}/{total} — {clean_mod_title(item.title)}",
                        )
                        continue
                    except OSError as exc:
                        self.on_log(f"Vault deploy failed for {item.item_id} ({exc}), checking fallback...")

            if skip_existing and local_search_dirs and not self._cancel_event.is_set():
                cached_src = find_local_cached_mod(
                    local_search_dirs,
                    dest_dir,
                    app_id,
                    item,
                    manifest_cache=manifest_cache,
                )
                if cached_src is not None:
                    try:
                        if store_vault_fn is not None and vault_path is not None:
                            try:
                                store_vault_fn(vault_path, item.app_id or app_id, item, cached_src)
                            except Exception as exc:
                                self.on_log(f"Vault store skipped for {item.item_id}: {exc}")
                        self._deploy_cached_source_to_dest(
                            cached_src,
                            dest_dir,
                            target,
                            app_id,
                            item,
                            layout,
                            effective_unwrap,
                            effective_strategy,
                            manifest,
                        )
                        pre_manifest_dirty = True
                        reused_count += 1
                        downloaded_count += 1
                        session_completed_bytes += _get_dir_size_bytes(cached_src)
                        self.on_log(f"Reused local copy of {item.item_id} from {cached_src}")
                        self.on_item_status(item.item_id, "Installed (reused)")
                        self.on_progress(
                            skipped_count + reused_count,
                            total,
                            f"Reused local mod {skipped_count + reused_count}/{total} — {clean_mod_title(item.title)}",
                        )
                        continue
                    except OSError as exc:
                        self.on_log(f"Local reuse failed for {item.item_id} ({exc}), queuing download...")

            if needs_update and skip_existing:
                pending_ids.append(item.item_id)
                self.on_item_status(item.item_id, "Queued (update)")
            else:
                pending_ids.append(item.item_id)
                self.on_item_status(item.item_id, "Queued")

        if pre_manifest_dirty:
            _merge_save_manifest(dest_dir, manifest)

        completed_count = skipped_count + reused_count

        def _emit_telemetry(
            *,
            done: int,
            active_id: str | None = None,
            active_title: str = "",
            active_bytes: int = 0,
            active_expected: int = 0,
            speed_bps: float = 0.0,
            total_dl_bytes: int | None = None,
            batch_num: int = 0,
            total_batches: int = 0,
            attempt: int = 0,
            total_attempts: int = max(1, int(max_retries)),
            status_text: str = "",
            active_workers: int = 1,
            worker_summaries: tuple[str, ...] = (),
        ) -> None:
            self.on_telemetry(
                LiveTelemetry(
                    done=done,
                    total=total,
                    skipped=skipped_count,
                    failed=len(failed_ids_live),
                    active_id=active_id,
                    active_title=active_title,
                    active_bytes=active_bytes,
                    active_expected_bytes=active_expected,
                    speed_bps=speed_bps,
                    total_downloaded_bytes=(
                        total_dl_bytes if total_dl_bytes is not None else session_completed_bytes
                    ),
                    elapsed_sec=time.monotonic() - session_start,
                    batch_num=batch_num,
                    total_batches=total_batches,
                    attempt=attempt,
                    max_retries=total_attempts,
                    status_text=status_text,
                    active_workers=active_workers,
                    worker_summaries=worker_summaries,
                )
            )

        prep_msg = (
            f"Prepared {len(pending_ids)} mod(s) "
            f"({skipped_count} installed, {reused_count} reused locally)..."
        )
        self.on_progress(completed_count, total, prep_msg)
        _emit_telemetry(done=completed_count, status_text=prep_msg)

        if not pending_ids:
            ready_msg = (
                f"Complete! All {total} mod(s) installed from local cache."
                if reused_count > 0
                else f"All {total} mods already present."
            )
            self.on_progress(total, total, ready_msg)
            _emit_telemetry(done=total, status_text=ready_msg)
            return DownloadSummary(
                total=total,
                downloaded=downloaded_count,
                skipped=skipped_count,
                failed_ids=[],
                cancelled=False,
                needs_steam_login=False,
            )

        exe_path = self.ensure_steamcmd()
        if self._cancel_event.is_set():
            for fid in pending_ids:
                self.on_item_status(fid, "Stopped")
            return DownloadSummary(
                total=total,
                downloaded=0,
                skipped=skipped_count,
                failed_ids=pending_ids,
                cancelled=True,
            )

        # Choose a space-safe per-worker staging directory so concurrent sandboxes never collide.
        created_staging_dir: Path | None = None
        direct_steam_mode = False
        safe_tag = re.sub(r"[^A-Za-z0-9_]", "", self.steamcmd_dir.name) or "main"
        is_worker_sandbox = self.steamcmd_dir.name.startswith("worker_")
        if layout == "steam" and not is_worker_sandbox:
            safe_dest = get_space_safe_path(dest_dir)
            if safe_dest is not None:
                staging_dir = safe_dest
                direct_steam_mode = True
            else:
                fallback_staging = self.steamcmd_dir / "staging"
                if fallback_staging.exists():
                    shutil.rmtree(fallback_staging, ignore_errors=True)
                staging_dir = get_space_safe_path(fallback_staging)
                if staging_dir is None:
                    raise RuntimeError("Could not find a space-free staging path for SteamCMD.")
                created_staging_dir = fallback_staging
        else:
            local_staging = dest_dir / f"_steamcmd_staging_{safe_tag}_{threading.get_ident()}"
            if local_staging.exists():
                shutil.rmtree(local_staging, ignore_errors=True)
            safe_local = get_space_safe_path(local_staging)
            if safe_local is not None:
                staging_dir = safe_local
                created_staging_dir = local_staging
            else:
                fallback_staging = self.steamcmd_dir / "staging"
                if fallback_staging.exists():
                    shutil.rmtree(fallback_staging, ignore_errors=True)
                safe_fallback = get_space_safe_path(fallback_staging)
                if safe_fallback is None:
                    raise RuntimeError("Could not find a space-free staging path for SteamCMD.")
                staging_dir = safe_fallback
                created_staging_dir = fallback_staging

        script_path = self.steamcmd_dir / "batch_script.txt"
        safe_script = get_space_safe_path(self.steamcmd_dir)
        if safe_script is not None:
            script_path = safe_script / "batch_script.txt"

        needs_steam_login = False
        last_errors: dict[str, str] = {}
        effective_retries = max(1, int(max_retries))
        effective_batch = max(1, int(batch_size))
        effective_workers = max(1, min(4, int(parallel_workers)))
        clean_user = (username or "anonymous").strip().lower()
        if clean_user not in ("", "anonymous") and effective_workers > 1:
            self.on_log(
                "Using 1 SteamCMD worker for Steam account login (prevents duplicate session disconnect)."
            )
            effective_workers = 1

        ran_parallel = False
        try:
            if effective_workers > 1 and len(pending_ids) > 1 and not _skip_recovery:
                par_dl, pending_ids, last_errors, needs_steam_login, done_delta = (
                    self._run_parallel_workers(
                        app_id=app_id,
                        pending_ids=pending_ids,
                        item_by_id=item_by_id,
                        dest_dir=dest_dir,
                        layout=layout,
                        batch_size=effective_batch,
                        max_retries=effective_retries,
                        username=username,
                        password=password,
                        unwrap_subdirs=unwrap_subdirs,
                        update_outdated=update_outdated,
                        collision_pool=collision_pool,
                        strategy=effective_strategy,
                        vault_path=vault_path,
                        worker_count=effective_workers,
                        total=total,
                        base_completed=completed_count,
                        skipped_count=skipped_count,
                        base_dl_bytes=session_completed_bytes,
                        session_start=session_start,
                    )
                )
                downloaded_count += par_dl
                completed_count += done_delta
                failed_ids_live = set(pending_ids)
                ran_parallel = True

            for attempt in range(1, effective_retries + 1):
                if ran_parallel or not pending_ids or self._cancel_event.is_set():
                    break

                validate = attempt > 1
                self.on_log(
                    f"\n=== Attempt {attempt}/{effective_retries}: {len(pending_ids)} mod(s) ==="
                )

                next_pending: list[str] = []
                total_batches = (len(pending_ids) + effective_batch - 1) // effective_batch

                for start in range(0, len(pending_ids), effective_batch):
                    if self._cancel_event.is_set():
                        next_pending.extend(pending_ids[start:])
                        break

                    batch = pending_ids[start : start + effective_batch]
                    batch_num = (start // effective_batch) + 1
                    batch_msg = (
                        f"Attempt {attempt}/{effective_retries} — "
                        f"Batch {batch_num}/{total_batches} ({completed_count}/{total} ready)"
                    )
                    self.on_progress(completed_count, total, batch_msg)
                    _emit_telemetry(
                        done=completed_count,
                        batch_num=batch_num,
                        total_batches=total_batches,
                        attempt=attempt,
                        status_text=batch_msg,
                    )

                    for fid in batch:
                        status_label = "Retrying..." if attempt > 1 else "Queued"
                        self.on_item_status(fid, status_label)

                    batch_script_entries = [
                        (item_by_id[fid].app_id or app_id, fid) for fid in batch
                    ]
                    script_text = build_runscript(
                        staging_dir=staging_dir,
                        app_id=app_id,
                        item_ids=batch_script_entries,
                        username=username,
                        password=password,
                        validate=validate,
                    )
                    script_path.write_text(script_text, encoding="utf-8")

                    batch_live_done: set[str] = set()
                    batch_app_ids = {item_by_id[fid].app_id or app_id for fid in batch}
                    active_item_id: str | None = None
                    active_start_time = time.monotonic()
                    last_poll_emit = 0.0
                    prev_sample_bytes = 0
                    prev_sample_time = time.monotonic()
                    smoothed_speed = 0.0
                    batch_active_bytes_acc = 0

                    def _staging_item_path(fid: str) -> Path:
                        item_app = item_by_id[fid].app_id or app_id
                        return staging_dir / "steamapps" / "workshop" / "content" / item_app / fid

                    def _active_download_bytes() -> int:
                        total_b = 0
                        ws_root = staging_dir / "steamapps" / "workshop"
                        for aid in batch_app_ids:
                            total_b += _get_dir_size_bytes(ws_root / "downloads" / aid)
                            total_b += _get_dir_size_bytes(ws_root / "temp" / aid)
                        return total_b

                    def _mark_item_live_done(fid: str) -> None:
                        nonlocal session_completed_bytes, active_item_id, smoothed_speed
                        if fid in batch_live_done:
                            return
                        batch_live_done.add(fid)
                        failed_ids_live.discard(fid)
                        item_obj = item_by_id[fid]
                        staged_size = _get_dir_size_bytes(_staging_item_path(fid))
                        session_completed_bytes += staged_size or item_obj.file_size
                        if active_item_id == fid:
                            active_item_id = None
                        self.on_item_status(fid, "Done")
                        done_now = completed_count + len(batch_live_done)
                        msg = f"Downloaded {done_now}/{total} — {item_obj.title}"
                        self.on_progress(done_now, total, msg)
                        _emit_telemetry(
                            done=done_now,
                            speed_bps=smoothed_speed,
                            batch_num=batch_num,
                            total_batches=total_batches,
                            attempt=attempt,
                            status_text=msg,
                        )

                    def _handle_line(line: str) -> None:
                        nonlocal active_item_id, active_start_time, prev_sample_bytes
                        nonlocal prev_sample_time, needs_steam_login
                        parsed = parse_steamcmd_line(line)
                        if not parsed:
                            return
                        kind, item_id, detail = parsed
                        if item_id not in item_by_id:
                            return
                        item_obj = item_by_id[item_id]

                        if kind == "downloading":
                            active_item_id = item_id
                            active_start_time = time.monotonic()
                            prev_sample_bytes = _active_download_bytes()
                            prev_sample_time = active_start_time
                            self.on_item_status(item_id, "Downloading...")
                            done_now = completed_count + len(batch_live_done)
                            msg = f"Downloading ({done_now}/{total}) — {item_obj.title}"
                            self.on_progress(done_now, total, msg)
                            _emit_telemetry(
                                done=done_now,
                                active_id=item_id,
                                active_title=item_obj.title,
                                active_bytes=0,
                                active_expected=item_obj.file_size,
                                speed_bps=smoothed_speed,
                                batch_num=batch_num,
                                total_batches=total_batches,
                                attempt=attempt,
                                status_text=msg,
                            )
                        elif kind == "downloaded":
                            _mark_item_live_done(item_id)
                        elif kind == "timeout":
                            last_errors[item_id] = detail
                            if active_item_id == item_id:
                                active_item_id = None
                            self.on_item_status(item_id, "Timeout (will retry)")
                        elif kind == "error":
                            last_errors[item_id] = detail
                            failed_ids_live.add(item_id)
                            if active_item_id == item_id:
                                active_item_id = None
                            lower_detail = detail.lower()
                            if (
                                (username or "anonymous").strip().lower() == "anonymous"
                                and (
                                    "no subscription" in lower_detail
                                    or "access denied" in lower_detail
                                )
                            ):
                                needs_steam_login = True
                            self.on_item_status(item_id, f"Failed: {detail}")

                    def _poll_live_disk_progress() -> None:
                        nonlocal last_poll_emit, prev_sample_bytes, prev_sample_time
                        nonlocal smoothed_speed, batch_active_bytes_acc
                        now = time.monotonic()
                        if now - last_poll_emit < 0.40:
                            return
                        last_poll_emit = now

                        # Detect completed items on disk even before console_log flushes.
                        for fid in batch:
                            if fid not in batch_live_done and _dir_has_files(_staging_item_path(fid)):
                                _mark_item_live_done(fid)

                        if active_item_id is None or active_item_id in batch_live_done:
                            return

                        cur_bytes = _active_download_bytes()
                        dt = now - prev_sample_time
                        if dt >= 0.35:
                            delta = max(0, cur_bytes - prev_sample_bytes)
                            inst_speed = delta / dt
                            smoothed_speed = (
                                inst_speed
                                if smoothed_speed <= 0
                                else (0.55 * smoothed_speed + 0.45 * inst_speed)
                            )
                            prev_sample_bytes = cur_bytes
                            prev_sample_time = now

                        batch_active_bytes_acc = cur_bytes
                        active_obj = item_by_id[active_item_id]
                        expected = active_obj.file_size
                        elapsed_mod = int(max(0.0, now - active_start_time))

                        if expected > 0 and cur_bytes > 0:
                            pct = min(99, int((cur_bytes / expected) * 100))
                            item_status = (
                                f"Downloading... {format_bytes(cur_bytes)} / "
                                f"{format_bytes(expected)} ({pct}%)"
                            )
                            prog_msg = (
                                f"Downloading ({completed_count + len(batch_live_done)}/{total}) — "
                                f"{active_obj.title} ({pct}%)"
                            )
                        elif cur_bytes > 0:
                            item_status = f"Downloading... {format_bytes(cur_bytes)}"
                            prog_msg = (
                                f"Downloading ({completed_count + len(batch_live_done)}/{total}) — "
                                f"{active_obj.title} ({format_bytes(cur_bytes)})"
                            )
                        else:
                            item_status = f"Downloading... ({elapsed_mod}s)"
                            prog_msg = (
                                f"Downloading ({completed_count + len(batch_live_done)}/{total}) — "
                                f"{active_obj.title} ({elapsed_mod}s)"
                            )

                        done_now = completed_count + len(batch_live_done)
                        self.on_item_status(active_item_id, item_status)
                        self.on_progress(done_now, total, prog_msg)
                        _emit_telemetry(
                            done=done_now,
                            active_id=active_item_id,
                            active_title=active_obj.title,
                            active_bytes=cur_bytes,
                            active_expected=expected,
                            speed_bps=smoothed_speed,
                            total_dl_bytes=session_completed_bytes + batch_active_bytes_acc,
                            batch_num=batch_num,
                            total_batches=total_batches,
                            attempt=attempt,
                            status_text=prog_msg,
                        )

                    try:
                        self._run_process(
                            [str(exe_path), "+runscript", str(script_path)],
                            line_cb=_handle_line,
                            tail_console_log=True,
                            poll_cb=_poll_live_disk_progress,
                        )
                    except Exception as exc:
                        err_msg = f"SteamCMD process error: {exc}"
                        self.on_log(f"ERROR in batch {batch_num}: {err_msg}")
                        for fid in batch:
                            last_errors[fid] = err_msg

                    # Finalize batch on disk and move staging -> final destination.
                    batch_manifest_updates: dict[str, dict] = {}
                    for fid in batch:
                        staged_mod = _staging_item_path(fid)
                        final_mod = dest_map[fid]
                        item_obj = item_by_id[fid]
                        if direct_steam_mode:
                            if _dir_has_files(final_mod):
                                if store_vault_fn is not None and vault_path is not None:
                                    try:
                                        store_vault_fn(
                                            vault_path,
                                            item_obj.app_id or app_id,
                                            item_obj,
                                            final_mod,
                                        )
                                    except Exception as exc:
                                        self.on_log(f"Vault store failed for {fid}: {exc}")
                                if fid not in batch_live_done:
                                    session_completed_bytes += _get_dir_size_bytes(final_mod)
                                downloaded_count += 1
                                completed_count += 1
                                try:
                                    rel = str(final_mod.relative_to(dest_dir))
                                except ValueError:
                                    rel = str(final_mod)
                                batch_manifest_updates[fid] = {
                                    "title": item_obj.title,
                                    "clean_name": clean_mod_title(item_obj.title),
                                    "app_id": item_obj.app_id or app_id,
                                    "time_updated": item_obj.time_updated,
                                    "layout": layout,
                                    "paths": [rel],
                                }
                                self.on_item_status(fid, "Done")
                            else:
                                next_pending.append(fid)
                                if self._cancel_event.is_set():
                                    self.on_item_status(fid, "Stopped")
                                elif fid not in last_errors:
                                    self.on_item_status(fid, "Missing (will retry)")
                        else:
                            if _dir_has_files(staged_mod):
                                try:
                                    if store_vault_fn is not None and vault_path is not None:
                                        try:
                                            store_vault_fn(
                                                vault_path,
                                                item_obj.app_id or app_id,
                                                item_obj,
                                                staged_mod,
                                            )
                                        except Exception as exc:
                                            self.on_log(f"Vault store failed for {fid}: {exc}")
                                    if fid not in batch_live_done:
                                        session_completed_bytes += _get_dir_size_bytes(staged_mod)
                                    if layout == "game_native":
                                        installed_paths = _move_game_native_mod(
                                            staged_mod,
                                            dest_dir,
                                            final_mod,
                                            effective_unwrap,
                                            app_id=item_obj.app_id or app_id,
                                            item_id=fid,
                                            strategy=effective_strategy,
                                        )
                                    else:
                                        _move_mod_directory(staged_mod, final_mod)
                                        installed_paths = [final_mod]
                                    rel_paths: list[str] = []
                                    for p in installed_paths:
                                        try:
                                            rel_paths.append(str(p.relative_to(dest_dir)))
                                        except ValueError:
                                            rel_paths.append(str(p))
                                    batch_manifest_updates[fid] = {
                                        "title": item_obj.title,
                                        "clean_name": clean_mod_title(item_obj.title),
                                        "app_id": item_obj.app_id or app_id,
                                        "time_updated": item_obj.time_updated,
                                        "layout": layout,
                                        "paths": rel_paths,
                                    }
                                    downloaded_count += 1
                                    completed_count += 1
                                    self.on_item_status(fid, "Done")
                                except OSError as exc:
                                    msg = f"Move error: {exc}"
                                    last_errors[fid] = msg
                                    next_pending.append(fid)
                                    self.on_log(f"ERROR moving {fid}: {exc}")
                                    self.on_item_status(fid, f"Failed: {msg}")
                            else:
                                next_pending.append(fid)
                                if self._cancel_event.is_set():
                                    self.on_item_status(fid, "Stopped")
                                elif fid not in last_errors:
                                    self.on_item_status(fid, "Missing (will retry)")

                    if batch_manifest_updates:
                        _merge_save_manifest(dest_dir, batch_manifest_updates)

                    ready_msg = f"{completed_count}/{total} mods ready"
                    self.on_progress(completed_count, total, ready_msg)
                    _emit_telemetry(
                        done=completed_count,
                        batch_num=batch_num,
                        total_batches=total_batches,
                        attempt=attempt,
                        status_text=ready_msg,
                    )

                pending_ids = next_pending
                failed_ids_live = set(pending_ids)

            auto_healed_count = 0
            if (
                not _skip_recovery
                and pending_ids
                and not self._cancel_event.is_set()
                and not needs_steam_login
            ):
                recoverable_ids = [
                    fid
                    for fid in pending_ids
                    if "no subscription" not in last_errors.get(fid, "").lower()
                    and "access denied" not in last_errors.get(fid, "").lower()
                ]
                if recoverable_ids:
                    self.on_log(
                        f"\n=== Smart Auto-Heal: Diagnosing & retrying {len(recoverable_ids)} failed mod(s) ==="
                    )
                    recovered_set: set[str] = set()
                    for idx_r, fid in enumerate(recoverable_ids, start=1):
                        if self._cancel_event.is_set():
                            break
                        item_obj = item_by_id[fid]
                        reason = last_errors.get(fid, "Download failed")
                        self.on_item_status(fid, "Auto-fixing & retrying...")
                        self.on_progress(
                            completed_count,
                            total,
                            f"Smart Auto-Heal ({idx_r}/{len(recoverable_ids)}) — {clean_mod_title(item_obj.title)}",
                        )
                        try:
                            repairs = heal_failed_item_state(
                                staging_dir,
                                self.steamcmd_dir,
                                item_obj.app_id or app_id,
                                fid,
                                reason=reason,
                            )
                            if repairs:
                                self.on_log(
                                    f"Auto-Heal [{fid}] repaired: {', '.join(repairs)}"
                                )
                            time.sleep(1.0)
                            rec_summary = self.download_items(
                                app_id=app_id,
                                items=[item_obj],
                                dest_dir=dest_dir,
                                layout=layout,
                                skip_existing=skip_existing,
                                batch_size=1,
                                max_retries=2,
                                username=username,
                                password=password,
                                unwrap_subdirs=effective_unwrap,
                                update_outdated=update_outdated,
                                all_items_for_collision=collision_pool,
                                strategy=effective_strategy,
                                local_search_dirs=(),
                                vault_dir=vault_path,
                                parallel_workers=1,
                                _skip_recovery=True,
                            )
                            if rec_summary.needs_steam_login:
                                needs_steam_login = True
                            if fid not in rec_summary.failed_ids and not rec_summary.cancelled:
                                recovered_set.add(fid)
                                auto_healed_count += 1
                                downloaded_count += 1
                                completed_count += 1
                                last_errors.pop(fid, None)
                                failed_ids_live.discard(fid)
                                self.on_item_status(fid, "Done (Auto-Fixed)")
                            elif fid in rec_summary.failed_reasons:
                                last_errors[fid] = rec_summary.failed_reasons[fid]
                        except Exception as exc:
                            last_errors[fid] = f"Auto-heal error: {exc}"
                            self.on_log(f"Auto-Heal failed for {fid}: {exc}")

                    if recovered_set:
                        pending_ids = [fid for fid in pending_ids if fid not in recovered_set]
                        failed_ids_live = set(pending_ids)

            cancelled = self._cancel_event.is_set()
            if cancelled:
                for fid in pending_ids:
                    if fid in last_errors:
                        self.on_item_status(fid, f"Stopped ({last_errors[fid]})")
                    else:
                        self.on_item_status(fid, "Stopped")
                final_msg = "Stopped by user."
                self.on_progress(completed_count, total, final_msg)
                _emit_telemetry(done=completed_count, status_text=final_msg)
            elif not pending_ids:
                heal_note = f" ({auto_healed_count} auto-fixed)" if auto_healed_count else ""
                final_msg = f"Complete! {total}/{total} mods ready{heal_note}."
                self.on_progress(total, total, final_msg)
                _emit_telemetry(done=total, status_text=final_msg)
            else:
                for fid in pending_ids:
                    reason = last_errors.get(fid, "Download failed")
                    self.on_item_status(fid, f"Failed: {reason}")
                final_msg = f"Finished with {len(pending_ids)} failed mod(s)."
                self.on_progress(completed_count, total, final_msg)
                _emit_telemetry(done=completed_count, status_text=final_msg)

            failed_reasons = (
                {}
                if cancelled
                else {fid: last_errors.get(fid, "Download failed") for fid in pending_ids}
            )
            return DownloadSummary(
                total=total,
                downloaded=downloaded_count,
                skipped=skipped_count,
                failed_ids=pending_ids,
                failed_reasons=failed_reasons,
                cancelled=cancelled,
                needs_steam_login=needs_steam_login,
                auto_healed=auto_healed_count,
            )
        finally:
            try:
                if script_path.exists():
                    script_path.unlink(missing_ok=True)
            except OSError:
                pass
            if created_staging_dir is not None and created_staging_dir.exists():
                try:
                    _make_writable_and_remove(created_staging_dir)
                except OSError:
                    shutil.rmtree(created_staging_dir, ignore_errors=True)

    def _run_parallel_workers(
        self,
        *,
        app_id: str,
        pending_ids: list[str],
        item_by_id: dict[str, WorkshopItem],
        dest_dir: Path,
        layout: str,
        batch_size: int,
        max_retries: int,
        username: str,
        password: str,
        unwrap_subdirs: Sequence[str],
        update_outdated: bool,
        collision_pool: Sequence[WorkshopItem],
        strategy: str,
        vault_path: Path | None,
        worker_count: int,
        total: int,
        base_completed: int,
        skipped_count: int,
        base_dl_bytes: int,
        session_start: float,
    ) -> tuple[int, list[str], dict[str, str], bool, int]:
        """Run isolated concurrent SteamCMD sandboxes and return aggregated results."""
        self.ensure_steamcmd()
        sorted_ids = sorted(
            pending_ids,
            key=lambda fid: int(item_by_id[fid].file_size or 0),
            reverse=True,
        )
        micro_batch = max(1, min(int(batch_size), 8))
        batches = [
            sorted_ids[i : i + micro_batch] for i in range(0, len(sorted_ids), micro_batch)
        ]
        n_workers = min(max(1, worker_count), len(batches))
        work_queue: queue.Queue[list[str]] = queue.Queue()
        for b in batches:
            work_queue.put(b)

        self.on_log(
            f"\n=== Parallel SteamCMD Engine: {n_workers} workers across {len(batches)} micro-batches ({len(pending_ids)} mods) ==="
        )

        state_lock = threading.Lock()
        done_ids: set[str] = set()
        failed_ids_set: set[str] = set()
        agg_errors: dict[str, str] = {}
        needs_login_flag = False
        worker_telemetry: dict[int, dict[str, object]] = {}
        last_agg_emit = 0.0

        def _emit_aggregated(force: bool = False) -> None:
            nonlocal last_agg_emit
            now = time.monotonic()
            if not force and (now - last_agg_emit) < 0.35:
                return
            last_agg_emit = now
            with state_lock:
                total_speed = sum(float(w.get("speed", 0.0)) for w in worker_telemetry.values())
                total_dl = base_dl_bytes + sum(int(w.get("bytes", 0)) for w in worker_telemetry.values())
                summaries: list[str] = []
                primary_id: str | None = None
                primary_title = ""
                primary_bytes = 0
                primary_exp = 0
                for wid in sorted(worker_telemetry):
                    w = worker_telemetry[wid]
                    st_line = str(w.get("summary") or "").strip()
                    if st_line:
                        summaries.append(st_line)
                    if primary_id is None and w.get("active_id"):
                        primary_id = str(w["active_id"])
                        primary_title = str(w.get("active_title") or "")
                        primary_bytes = int(w.get("active_bytes") or 0)
                        primary_exp = int(w.get("active_expected") or 0)
                done_now = base_completed + len(done_ids)
                fail_now = len(failed_ids_set)
                msg = (
                    f"Parallel ({n_workers}x): {done_now}/{total} mods ready"
                    + (f" — {summaries[0]}" if summaries else "")
                )
            self.on_telemetry(
                LiveTelemetry(
                    done=done_now,
                    total=total,
                    skipped=skipped_count,
                    failed=fail_now,
                    active_id=primary_id,
                    active_title=primary_title or f"{n_workers} Parallel Workers Active",
                    active_bytes=primary_bytes,
                    active_expected_bytes=primary_exp,
                    speed_bps=total_speed,
                    total_downloaded_bytes=total_dl,
                    elapsed_sec=now - session_start,
                    batch_num=max(1, len(batches) - work_queue.qsize()),
                    total_batches=len(batches),
                    attempt=1,
                    max_retries=max_retries,
                    status_text=msg,
                    active_workers=n_workers,
                    worker_summaries=tuple(summaries[:n_workers]),
                )
            )

        def _worker_thread(worker_idx: int) -> None:
            nonlocal needs_login_flag
            child_runner: SteamCMDRunner | None = None
            try:
                worker_dir = prepare_steamcmd_worker_dir(self.steamcmd_dir, worker_idx)
            except Exception as exc:
                self.on_log(f"[W{worker_idx}] Sandbox prep failed ({exc}); retrying with clean seed...")
                try:
                    worker_dir = prepare_steamcmd_worker_dir(
                        self.steamcmd_dir, worker_idx, force_reseed=True
                    )
                except Exception as exc2:
                    worker_dir = self.steamcmd_dir
                    self.on_log(f"[W{worker_idx}] Fallback to primary SteamCMD dir: {exc2}")

            def _c_log(line: str) -> None:
                self.on_log(f"[W{worker_idx}] {line}")

            def _c_status(fid: str, status: str) -> None:
                with state_lock:
                    if status == "Done":
                        done_ids.add(fid)
                        failed_ids_set.discard(fid)
                    elif status.lower().startswith("failed") or status.lower().startswith("retry"):
                        failed_ids_set.add(fid)
                self.on_item_status(fid, status)

            def _c_prog(_d: int, _t: int, msg: str) -> None:
                with state_lock:
                    done_now = base_completed + len(done_ids)
                self.on_progress(done_now, total, f"[W{worker_idx}] {msg}")

            def _c_tel(tel: LiveTelemetry) -> None:
                short_title = (
                    clean_mod_title(tel.active_title) or tel.active_title or "Working..."
                )
                pct_str = ""
                if tel.active_expected_bytes > 0 and tel.active_bytes > 0:
                    pct = min(99, int((tel.active_bytes / tel.active_expected_bytes) * 100))
                    pct_str = f" ({pct}%)"
                summary_str = (
                    f"W{worker_idx}: {short_title[:28]}{pct_str}"
                    if tel.active_id
                    else f"W{worker_idx}: Syncing..."
                )
                with state_lock:
                    worker_telemetry[worker_idx] = {
                        "speed": tel.speed_bps,
                        "bytes": tel.total_downloaded_bytes,
                        "active_id": tel.active_id,
                        "active_title": tel.active_title,
                        "active_bytes": tel.active_bytes,
                        "active_expected": tel.active_expected_bytes,
                        "summary": summary_str,
                    }
                _emit_aggregated(force=False)

            child_runner = SteamCMDRunner(
                steamcmd_dir=worker_dir,
                on_log=_c_log,
                on_item_status=_c_status,
                on_progress=_c_prog,
                on_telemetry=_c_tel,
            )
            with self._children_lock:
                self._active_children.append(child_runner)

            try:
                while not self._cancel_event.is_set():
                    try:
                        chunk_ids = work_queue.get_nowait()
                    except queue.Empty:
                        break
                    chunk_items = [item_by_id[fid] for fid in chunk_ids if fid in item_by_id]
                    try:
                        sub = child_runner.download_items(
                            app_id=app_id,
                            items=chunk_items,
                            dest_dir=dest_dir,
                            layout=layout,
                            skip_existing=True,
                            batch_size=len(chunk_items),
                            max_retries=1,
                            username=username,
                            password=password,
                            unwrap_subdirs=unwrap_subdirs,
                            update_outdated=update_outdated,
                            all_items_for_collision=collision_pool,
                            strategy=strategy,
                            local_search_dirs=(),
                            vault_dir=vault_path,
                            parallel_workers=1,
                            _skip_recovery=True,
                        )
                        with state_lock:
                            if sub.needs_steam_login:
                                needs_login_flag = True
                            failed_set = set(sub.failed_ids)
                            for fid in chunk_ids:
                                if fid not in failed_set and not sub.cancelled:
                                    done_ids.add(fid)
                                    failed_ids_set.discard(fid)
                                elif fid in failed_set:
                                    failed_ids_set.add(fid)
                                    agg_errors[fid] = sub.failed_reasons.get(fid, "Download failed")
                    except Exception as exc:
                        err = f"Worker {worker_idx} error: {exc}"
                        self.on_log(f"[W{worker_idx}] {err}")
                        with state_lock:
                            for fid in chunk_ids:
                                if fid not in done_ids:
                                    failed_ids_set.add(fid)
                                    agg_errors[fid] = err
                    finally:
                        with state_lock:
                            if worker_idx in worker_telemetry:
                                worker_telemetry[worker_idx]["summary"] = f"W{worker_idx}: Idle"
                                worker_telemetry[worker_idx]["speed"] = 0.0
                        work_queue.task_done()
                        _emit_aggregated(force=True)
            finally:
                with self._children_lock:
                    if child_runner in self._active_children:
                        self._active_children.remove(child_runner)

        threads = [
            threading.Thread(target=_worker_thread, args=(idx + 1,), daemon=True)
            for idx in range(n_workers)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        remaining = [fid for fid in pending_ids if fid not in done_ids]
        for fid in remaining:
            if fid not in agg_errors and not self._cancel_event.is_set():
                agg_errors[fid] = "Download incomplete"
        return len(done_ids), remaining, agg_errors, needs_login_flag, len(done_ids)
