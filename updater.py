"""GitHub Releases auto-updater and Windows self-replace helpers for WorkshopSync."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable
import urllib.error
import urllib.request

APP_VERSION = "2.0.1"
GITHUB_REPO = "zaylaaurora-byte/WorkshopSync"
RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases"


@dataclass
class UpdateInfo:
    """Metadata describing the latest available GitHub release."""

    current_version: str
    latest_version: str
    is_available: bool
    release_name: str
    release_notes: str
    html_url: str
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    published_at: str = ""


def parse_version(version_str: str) -> tuple[int, ...]:
    """Parse a semantic version string (e.g. 'v1.2.0' or '1.2.1-beta') into integer parts."""
    cleaned = (version_str or "").strip()
    if cleaned.lower().startswith("v"):
        cleaned = cleaned[1:]
    core = re.split(r"[-+]", cleaned, maxsplit=1)[0].strip()
    if not core:
        return (0, 0, 0)
    parts: list[int] = []
    for seg in core.split("."):
        match = re.match(r"(\d+)", seg.strip())
        if not match:
            return (0, 0, 0)
        parts.append(int(match.group(1)))
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    """Return True if latest semantic version is strictly greater than current."""
    lat_t = parse_version(latest)
    cur_t = parse_version(current)
    max_len = max(len(lat_t), len(cur_t))
    lat_padded = lat_t + (0,) * (max_len - len(lat_t))
    cur_padded = cur_t + (0,) * (max_len - len(cur_t))
    return lat_padded > cur_padded


def is_frozen_exe() -> bool:
    """Return True when running from a PyInstaller-frozen executable."""
    return bool(getattr(sys, "frozen", False))


def _pick_release_asset(assets: list[dict]) -> tuple[str, str, int]:
    """Select preferred Windows asset: portable WorkshopSync.exe first, else WorkshopSync-Windows.zip."""
    portable_exe: tuple[str, str, int] | None = None
    fallback_exe: tuple[str, str, int] | None = None
    zip_candidate: tuple[str, str, int] | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        size = int(asset.get("size") or 0)
        if not name or not url:
            continue
        low = name.lower()
        if low == "workshopsync.exe":
            portable_exe = (name, url, size)
        elif low.endswith(".exe") and "setup" not in low:
            if fallback_exe is None:
                fallback_exe = (name, url, size)
        elif low == "workshopsync-windows.zip" or (low.endswith(".zip") and zip_candidate is None):
            zip_candidate = (name, url, size)
    return portable_exe or fallback_exe or zip_candidate or ("", "", 0)


def check_for_update(
    current_version: str = APP_VERSION,
    repo: str = GITHUB_REPO,
    timeout: float = 10.0,
) -> UpdateInfo:
    """Query GitHub Releases latest endpoint and compare against current_version."""
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"WorkshopSync/{current_version}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise RuntimeError(f"GitHub update check returned HTTP {code}.") from exc
    except Exception as exc:
        raise RuntimeError(f"Could not reach GitHub Releases: {exc}") from exc

    if not isinstance(data, dict):
        raise RuntimeError("Invalid GitHub Releases API response.")

    tag = str(data.get("tag_name") or "").strip()
    latest_ver = tag[1:] if tag.lower().startswith("v") else tag
    if not latest_ver:
        latest_ver = current_version

    assets = data.get("assets") if isinstance(data.get("assets"), list) else []
    asset_name, asset_url, asset_size = _pick_release_asset(assets)
    html_url = str(data.get("html_url") or f"https://github.com/{repo}/releases")

    return UpdateInfo(
        current_version=current_version,
        latest_version=latest_ver,
        is_available=is_newer_version(latest_ver, current_version),
        release_name=str(data.get("name") or f"v{latest_ver}").strip(),
        release_notes=str(data.get("body") or "").strip(),
        html_url=html_url,
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=asset_size,
        published_at=str(data.get("published_at") or "").strip(),
    )


def download_update_asset(
    info: UpdateInfo,
    dest_dir: Path,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    timeout: float = 30.0,
) -> Path:
    """Stream-download the release asset to dest_dir, validate size & MZ header, and return path."""
    if not info.asset_url or not info.asset_name:
        raise RuntimeError("No downloadable asset found on this release.")

    out_dir = Path(dest_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final_path = out_dir / info.asset_name
    part_path = out_dir / f"{info.asset_name}.part"
    if part_path.exists():
        part_path.unlink(missing_ok=True)

    req = urllib.request.Request(
        info.asset_url,
        headers={"User-Agent": f"WorkshopSync/{info.current_version}"},
    )
    downloaded = 0
    total = int(info.asset_size or 0)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if total <= 0:
                hdr_len = resp.headers.get("Content-Length")
                if hdr_len and hdr_len.isdigit():
                    total = int(hdr_len)
            with part_path.open("wb") as fh:
                while True:
                    if cancel_check and cancel_check():
                        raise RuntimeError("Update download cancelled.")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    fh.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total)

        if downloaded <= 0:
            raise RuntimeError("Downloaded update file was empty.")
        if info.asset_size > 0 and downloaded != info.asset_size:
            raise RuntimeError(
                f"Incomplete download ({downloaded} of {info.asset_size} bytes)."
            )
        if info.asset_name.lower().endswith(".exe"):
            with part_path.open("rb") as fh:
                magic = fh.read(2)
            if magic != b"MZ":
                raise RuntimeError("Downloaded executable failed PE header validation.")

        part_path.replace(final_path)
        return final_path
    except Exception:
        part_path.unlink(missing_ok=True)
        raise


def create_windows_updater_script(
    new_exe: Path,
    target_exe: Path,
    script_dir: Path,
    wait_pid: int = 0,
) -> Path:
    """Create a detached batch helper that waits for target_exe to unlock, replaces it, and relaunches."""
    out_dir = Path(script_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    script_path = out_dir / "apply_update.bat"

    src_str = str(Path(new_exe))
    dst_str = str(Path(target_exe))
    bak_str = f"{dst_str}.bak"

    lines = [
        "@echo off",
        "setlocal",
        f'set "SRC={src_str}"',
        f'set "DST={dst_str}"',
        f'set "BAK={bak_str}"',
        "set /a TRIES=0",
        ":waitloop",
        "if exist \"%DST%\" (",
        "    if exist \"%BAK%\" del /f /q \"%BAK%\" >nul 2>&1",
        "    move /y \"%DST%\" \"%BAK%\" >nul 2>&1",
        "    if errorlevel 1 (",
        "        set /a TRIES+=1",
        "        if %TRIES% GEQ 30 goto fail",
        "        ping -n 2 127.0.0.1 >nul",
        "        goto waitloop",
        "    )",
        ")",
        "move /y \"%SRC%\" \"%DST%\" >nul 2>&1",
        "if errorlevel 1 (",
        "    if exist \"%BAK%\" move /y \"%BAK%\" \"%DST%\" >nul 2>&1",
        "    goto fail",
        ")",
        "if exist \"%BAK%\" del /f /q \"%BAK%\" >nul 2>&1",
        'start "" "%DST%"',
        'del "%~f0" >nul 2>&1',
        "exit /b 0",
        ":fail",
        'if exist "%DST%" start "" "%DST%"',
        'del "%~f0" >nul 2>&1',
        "exit /b 1",
    ]
    script_path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return script_path


def launch_windows_self_update(
    new_exe: Path,
    target_exe: Path,
    script_dir: Path,
    wait_pid: int = 0,
) -> Path:
    """Write apply_update.bat and spawn it detached so the running EXE can exit cleanly."""
    script_path = create_windows_updater_script(
        new_exe=new_exe,
        target_exe=target_exe,
        script_dir=script_dir,
        wait_pid=wait_pid,
    )
    creation_flags = 0
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        creation_flags |= subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
    if hasattr(subprocess, "DETACHED_PROCESS"):
        creation_flags |= subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
    subprocess.Popen(
        ["cmd.exe", "/c", str(script_path)],
        creationflags=creation_flags,
        close_fds=True,
    )
    return script_path


def run_git_pull_update(repo_dir: Path) -> tuple[bool, str]:
    """Run git pull --ff-only for source checkouts."""
    target = Path(repo_dir)
    if not (target / ".git").exists():
        return False, "Not a git repository checkout."
    try:
        proc = subprocess.run(
            ["git", "pull", "--ff-only"],
            cwd=str(target),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return proc.returncode == 0, out or ("Updated cleanly." if proc.returncode == 0 else "git pull failed.")
    except Exception as exc:
        return False, str(exc)
