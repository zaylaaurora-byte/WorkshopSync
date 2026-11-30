"""Autonomous SteamCMD downloader, bootstrapper, live progress monitor, and retry engine."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

from steam_api import WorkshopItem, clean_mod_title, format_bytes

STEAMCMD_ZIP_URL = "https://steamcdn-a.akamaihd.net/client/installer/steamcmd.zip"
MANIFEST_FILENAME = ".offscript_manifest.json"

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
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _move_mod_directory(src: Path, dst: Path) -> None:
    """Move downloaded mod directory `src` into `dst` with brief Windows file-lock retries."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_exc: OSError | None = None
    for attempt in range(5):
        try:
            if dst.exists():
                if dst.is_dir():
                    shutil.rmtree(dst)
                else:
                    dst.unlink()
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


def _move_game_native_mod(
    staged_mod: Path,
    dest_dir: Path,
    fallback_dst: Path,
    unwrap_subdirs: Sequence[str],
) -> list[Path]:
    """Unwrap native mod subfolders (e.g. Project Zomboid's `mods/*`) into `dest_dir`."""
    unwrapped_sources: list[Path] = []
    for sub_name in unwrap_subdirs:
        sub_dir = staged_mod / sub_name
        if sub_dir.is_dir():
            children = [p for p in sub_dir.iterdir() if p.is_dir()]
            if children:
                unwrapped_sources.extend(children)

    if not unwrapped_sources:
        _move_mod_directory(staged_mod, fallback_dst)
        return [fallback_dst]

    installed_paths: list[Path] = []
    for child in unwrapped_sources:
        target = dest_dir / sanitize_folder_name(child.name, max_len=120)
        _move_mod_directory(child, target)
        installed_paths.append(target)

    # Clean leftover wrapper directory in staging
    shutil.rmtree(staged_mod, ignore_errors=True)
    return installed_paths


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
    ) -> DownloadSummary:
        """Download all given Workshop items in batches with live telemetry and retries."""
        self.reset_cancel()
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)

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

        manifest = load_manifest(dest_dir)
        effective_unwrap = tuple(unwrap_subdirs) or (("mods",) if app_id == "108600" else ())

        pending_ids: list[str] = []
        skipped_count = 0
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
            elif needs_update and skip_existing:
                pending_ids.append(item.item_id)
                self.on_item_status(item.item_id, "Queued (update)")
            else:
                pending_ids.append(item.item_id)
                self.on_item_status(item.item_id, "Queued")

        completed_count = skipped_count
        session_start = time.monotonic()
        session_completed_bytes = 0
        failed_ids_live: set[str] = set()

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
                )
            )

        prep_msg = f"Prepared {len(pending_ids)} mod(s) ({skipped_count} skipped)..."
        self.on_progress(completed_count, total, prep_msg)
        _emit_telemetry(done=completed_count, status_text=prep_msg)

        if not pending_ids:
            ready_msg = f"All {total} mods already present."
            self.on_progress(total, total, ready_msg)
            _emit_telemetry(done=total, status_text=ready_msg)
            return DownloadSummary(
                total=total,
                downloaded=0,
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

        # Choose a space-safe staging directory so SteamCMD's force_install_dir never chokes.
        created_staging_dir: Path | None = None
        direct_steam_mode = False
        if layout == "steam":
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
            local_staging = dest_dir / "_steamcmd_staging"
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

        downloaded_count = 0
        needs_steam_login = False
        last_errors: dict[str, str] = {}
        effective_retries = max(1, int(max_retries))
        effective_batch = max(1, int(batch_size))

        try:
            for attempt in range(1, effective_retries + 1):
                if not pending_ids or self._cancel_event.is_set():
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

                    self._run_process(
                        [str(exe_path), "+runscript", str(script_path)],
                        line_cb=_handle_line,
                        tail_console_log=True,
                        poll_cb=_poll_live_disk_progress,
                    )

                    # Finalize batch on disk and move staging -> final destination.
                    manifest_dirty = False
                    for fid in batch:
                        staged_mod = _staging_item_path(fid)
                        final_mod = dest_map[fid]
                        item_obj = item_by_id[fid]
                        if direct_steam_mode:
                            if _dir_has_files(final_mod):
                                if fid not in batch_live_done:
                                    session_completed_bytes += _get_dir_size_bytes(final_mod)
                                downloaded_count += 1
                                completed_count += 1
                                try:
                                    rel = str(final_mod.relative_to(dest_dir))
                                except ValueError:
                                    rel = str(final_mod)
                                manifest[fid] = {
                                    "title": item_obj.title,
                                    "clean_name": clean_mod_title(item_obj.title),
                                    "app_id": item_obj.app_id or app_id,
                                    "time_updated": item_obj.time_updated,
                                    "layout": layout,
                                    "paths": [rel],
                                }
                                manifest_dirty = True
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
                                    if fid not in batch_live_done:
                                        session_completed_bytes += _get_dir_size_bytes(staged_mod)
                                    if layout == "game_native" and effective_unwrap:
                                        installed_paths = _move_game_native_mod(
                                            staged_mod,
                                            dest_dir,
                                            final_mod,
                                            effective_unwrap,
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
                                    manifest[fid] = {
                                        "title": item_obj.title,
                                        "clean_name": clean_mod_title(item_obj.title),
                                        "app_id": item_obj.app_id or app_id,
                                        "time_updated": item_obj.time_updated,
                                        "layout": layout,
                                        "paths": rel_paths,
                                    }
                                    manifest_dirty = True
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

                    if manifest_dirty:
                        save_manifest(dest_dir, manifest)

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
                for fid in pending_ids:
                    self.on_item_status(fid, "Done")
                final_msg = f"Complete! {total}/{total} mods ready."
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
            )
        finally:
            try:
                if script_path.exists():
                    script_path.unlink(missing_ok=True)
            except OSError:
                pass
            if created_staging_dir is not None and created_staging_dir.exists():
                shutil.rmtree(created_staging_dir, ignore_errors=True)
