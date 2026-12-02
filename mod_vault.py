"""Organized local Mod Vault, NTFS hardlink deployment, Clean Switch profiles, and PZ presets."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime as _dt
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Callable, Sequence

from steam_api import CollectionResult, WorkshopItem, clean_mod_title
from steamcmd_runner import (
    _dir_has_files,
    _find_pz_mod_roots,
    _get_dir_size_bytes,
    _has_generic_mod_marker,
    compute_item_destinations,
    load_manifest,
    parse_pz_mod_ids,
    resolve_installed_paths,
    sanitize_folder_name,
    save_manifest,
)

VAULT_INDEX_FILE = "vault_index.json"
COLLECTIONS_FILE = "collections.json"
ACTIVE_PROFILE_FILE = ".workshopsync_active.json"
KEEP_MODS_FILE = ".workshopsync_keep.json"
PARADOX_APP_IDS: frozenset[str] = frozenset({"281990", "394360", "236850", "1158310", "529340"})

_PKG_EXTS: frozenset[str] = frozenset({".vpk", ".tmod", ".gma"})
_BACKUP_META_FILE = ".backup_meta.json"
_VAULT_LOCK = threading.RLock()


@dataclass
class CleanSwitchResult:
    """Result returned after cleaning a game's mods folder for a profile switch."""

    removed_paths: list[Path] = field(default_factory=list)
    backed_up_paths: list[Path] = field(default_factory=list)
    backup_dir: Path | None = None
    kept_names: list[str] = field(default_factory=list)


@dataclass
class VaultDeployResult:
    """Result returned after deploying a collection from the local Vault."""

    deployed_ids: list[str] = field(default_factory=list)
    missing_ids: list[str] = field(default_factory=list)
    clean_result: CleanSwitchResult | None = None
    pz_mod_ids: list[str] = field(default_factory=list)


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path, default: object) -> object:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, payload: object) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f"{path.name}.tmp"
    raw = json.dumps(payload, indent=2, ensure_ascii=False)
    try:
        tmp_path.write_text(raw, encoding="utf-8")
        tmp_path.replace(path)
    except OSError:
        path.write_text(raw, encoding="utf-8")


def _remove_path_with_retry(target: Path, attempts: int = 5) -> None:
    """Remove a file or directory with brief retries for transient Windows file locks."""
    if not target.exists() and not target.is_symlink():
        return
    last_exc: OSError | None = None
    for attempt in range(attempts):
        try:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink(missing_ok=True)
            return
        except OSError as exc:
            last_exc = exc
            if attempt < attempts - 1:
                time.sleep(0.15)
    if last_exc is not None:
        raise last_exc


def _move_path_with_retry(src: Path, dst: Path, attempts: int = 5) -> None:
    """Move a file or directory with brief retries for transient Windows file locks."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_exc: OSError | None = None
    for attempt in range(attempts):
        try:
            if dst.exists() or dst.is_symlink():
                _remove_path_with_retry(dst, attempts=2)
            shutil.move(str(src), str(dst))
            return
        except OSError as exc:
            last_exc = exc
            if attempt < attempts - 1:
                time.sleep(0.15)
    if last_exc is not None:
        raise last_exc


def _link_or_copy_file(src_file: Path, dst_file: Path) -> None:
    """Hardlink `src_file` to `dst_file` on the same volume, falling back to shutil.copy2."""
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    if dst_file.exists() or dst_file.is_symlink():
        try:
            if src_file.resolve() == dst_file.resolve():
                return
        except OSError:
            pass
        dst_file.unlink(missing_ok=True)
    try:
        os.link(src_file, dst_file)
    except OSError:
        shutil.copy2(src_file, dst_file)


def _link_or_copy_tree(src: Path, dst: Path) -> None:
    """Copy a directory tree using NTFS hardlinks on same volume or shutil.copy2 across volumes.

    Vault files are never moved or deleted by this helper.
    """
    src = Path(src)
    dst = Path(dst)
    if not src.is_dir():
        raise FileNotFoundError(f"Source directory does not exist: {src}")

    try:
        if src.resolve() == dst.resolve():
            return
    except OSError:
        pass

    if dst.exists() or dst.is_symlink():
        _remove_path_with_retry(dst)
    dst.mkdir(parents=True, exist_ok=True)

    for root_str, dirnames, filenames in os.walk(src):
        root_path = Path(root_str)
        rel = root_path.relative_to(src)
        target_root = dst if str(rel) == "." else dst / rel
        target_root.mkdir(parents=True, exist_ok=True)
        for dname in dirnames:
            (target_root / dname).mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            _link_or_copy_file(root_path / fname, target_root / fname)


def get_default_vault_dir(data_dir: Path) -> Path:
    """Return the default `vault/` folder inside `data_dir`."""
    return Path(data_dir) / "vault"


def _index_path(vault_dir: Path) -> Path:
    return Path(vault_dir) / VAULT_INDEX_FILE


def _collections_path(vault_dir: Path) -> Path:
    return Path(vault_dir) / COLLECTIONS_FILE


def _load_vault_index(vault_dir: Path) -> dict[str, dict]:
    with _VAULT_LOCK:
        raw = _read_json(_index_path(vault_dir), {})
        if not isinstance(raw, dict):
            return {}
        mods = raw.get("mods")
        if isinstance(mods, dict):
            return {str(k): v for k, v in mods.items() if isinstance(v, dict)}
        return {}


def _save_vault_index(vault_dir: Path, mods: dict[str, dict]) -> None:
    with _VAULT_LOCK:
        _write_json_atomic(_index_path(vault_dir), {"version": 1, "mods": mods})


def _mod_key(app_id: str, item_id: str) -> str:
    return f"{str(app_id).strip()}:{str(item_id).strip()}"


def get_vault_mod_path(vault_dir: Path, app_id: str, item_id: str) -> Path | None:
    """Return the cached mod folder path inside `vault/mods/<app_id>/<item_id>/` if valid."""
    vault_dir = Path(vault_dir)
    eff_id = str(item_id or "").strip()
    if not eff_id:
        return None
    eff_app = str(app_id or "").strip()
    mods_root = vault_dir / "mods"
    if eff_app:
        cand = mods_root / eff_app / eff_id
        return cand if _dir_has_files(cand) else None

    if not mods_root.is_dir():
        return None
    try:
        for app_dir in sorted(mods_root.iterdir(), key=lambda p: p.name):
            if not app_dir.is_dir():
                continue
            cand = app_dir / eff_id
            if _dir_has_files(cand):
                return cand
    except OSError:
        return None
    return None


def store_mod_in_vault(
    vault_dir: Path,
    app_id: str,
    item: WorkshopItem,
    source_path: Path,
) -> Path:
    """Store a raw downloaded or imported Workshop mod folder inside the Vault."""
    vault_dir = Path(vault_dir)
    source_path = Path(source_path)
    if not _dir_has_files(source_path):
        raise FileNotFoundError(f"Cannot store empty or missing mod folder: {source_path}")

    eff_app = str(item.app_id or app_id or "0").strip() or "0"
    item_id = str(item.item_id).strip()
    if not item_id:
        raise ValueError("WorkshopItem.item_id must not be empty.")

    target_dir = vault_dir / "mods" / eff_app / item_id
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    same_loc = False
    try:
        same_loc = source_path.resolve() == target_dir.resolve()
    except OSError:
        pass

    if not same_loc:
        with _VAULT_LOCK:
            tmp_dir = target_dir.parent / f".tmp_{item_id}_{threading.get_ident()}"
            if tmp_dir.exists():
                _remove_path_with_retry(tmp_dir)
            _link_or_copy_tree(source_path, tmp_dir)
            if target_dir.exists():
                _remove_path_with_retry(target_dir)
            _move_path_with_retry(tmp_dir, target_dir)

    disk_bytes = _get_dir_size_bytes(target_dir)
    with _VAULT_LOCK:
        mods = _load_vault_index(vault_dir)
        mods[_mod_key(eff_app, item_id)] = {
            "app_id": eff_app,
            "item_id": item_id,
            "title": str(item.title or f"Workshop Item {item_id}"),
            "clean_name": clean_mod_title(item.title or f"Workshop Item {item_id}"),
            "file_size": int(item.file_size or disk_bytes),
            "time_updated": int(item.time_updated or 0),
            "disk_bytes": disk_bytes,
            "stored_at": _now_iso(),
        }
        _save_vault_index(vault_dir, mods)

    return target_dir


def check_vault_status(
    vault_dir: Path,
    app_id: str,
    items: Sequence[WorkshopItem],
) -> dict[str, tuple[str, Path | None]]:
    """Check whether each item is 'cached', 'update_available', or 'missing' in the Vault."""
    vault_dir = Path(vault_dir)
    mods_index = _load_vault_index(vault_dir)
    statuses: dict[str, tuple[str, Path | None]] = {}

    for item in items:
        eff_app = str(item.app_id or app_id or "").strip()
        mod_path = get_vault_mod_path(vault_dir, eff_app, item.item_id)
        if mod_path is None and eff_app:
            mod_path = get_vault_mod_path(vault_dir, "", item.item_id)
        if mod_path is None:
            statuses[item.item_id] = ("missing", None)
            continue

        resolved_app = mod_path.parent.name
        entry = mods_index.get(_mod_key(resolved_app, item.item_id)) or mods_index.get(
            _mod_key(eff_app, item.item_id), {}
        )
        vault_updated = int(entry.get("time_updated") or 0)
        if vault_updated > 0 and int(item.time_updated or 0) > vault_updated:
            statuses[item.item_id] = ("update_available", mod_path)
        else:
            statuses[item.item_id] = ("cached", mod_path)

    return statuses


def _make_collection_id(result: CollectionResult) -> str:
    src_id = str(result.source_id or "").strip()
    if src_id and src_id.lower() != "custom":
        return src_id
    slug = re.sub(r"[^a-z0-9]+", "-", (result.title or "collection").lower()).strip("-")
    slug = slug[:40] or "collection"
    app_part = str(result.app_id or "0").strip() or "0"
    return f"{app_part}-{slug}"


def _serialize_item(item: WorkshopItem, default_app_id: str) -> dict[str, object]:
    return {
        "item_id": str(item.item_id).strip(),
        "title": str(item.title or f"Workshop Item {item.item_id}"),
        "app_id": str(item.app_id or default_app_id or "").strip(),
        "file_size": max(0, int(item.file_size or 0)),
        "time_updated": max(0, int(item.time_updated or 0)),
        "is_dependency": bool(item.is_dependency),
    }


def _load_collections_raw(vault_dir: Path) -> list[dict]:
    with _VAULT_LOCK:
        raw = _read_json(_collections_path(vault_dir), [])
        if isinstance(raw, dict):
            raw = raw.get("collections", [])
        if not isinstance(raw, list):
            return []
        return [entry for entry in raw if isinstance(entry, dict) and entry.get("collection_id")]


def _save_collections_raw(vault_dir: Path, profiles: list[dict]) -> None:
    with _VAULT_LOCK:
        _write_json_atomic(_collections_path(vault_dir), profiles)


def register_collection_profile(
    vault_dir: Path,
    result: CollectionResult,
    source_url: str = "",
) -> dict:
    """Save or update a CollectionResult profile in `vault/collections.json`."""
    vault_dir = Path(vault_dir)
    collection_id = _make_collection_id(result)
    app_id = str(result.app_id or "").strip()
    seen: set[str] = set()
    items_payload: list[dict[str, object]] = []
    for it in result.items:
        iid = str(it.item_id or "").strip()
        if not iid or iid in seen:
            continue
        seen.add(iid)
        items_payload.append(_serialize_item(it, app_id))

    with _VAULT_LOCK:
        existing = _load_collections_raw(vault_dir)
        prev = next((p for p in existing if p.get("collection_id") == collection_id), None)
        eff_url = str(source_url or "").strip() or (
            str(prev.get("source_url") or "") if prev else ""
        )
        if not eff_url and collection_id.isdigit():
            eff_url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={collection_id}"

        profile: dict[str, object] = {
            "collection_id": collection_id,
            "source_id": str(result.source_id or collection_id).strip(),
            "title": str(result.title or f"Collection {collection_id}").strip(),
            "app_id": app_id,
            "is_collection": bool(result.is_collection),
            "source_url": eff_url,
            "updated_at": _now_iso(),
            "item_count": len(items_payload),
            "items": items_payload,
        }
        filtered = [p for p in existing if p.get("collection_id") != collection_id]
        updated = [profile] + filtered
        _save_collections_raw(vault_dir, updated)
    return profile


def profile_to_collection_result(profile: dict) -> CollectionResult:
    """Convert a stored collection profile dict back into a CollectionResult."""
    app_id = str(profile.get("app_id") or "").strip()
    items: list[WorkshopItem] = []
    for raw in profile.get("items") or []:
        if not isinstance(raw, dict):
            continue
        iid = str(raw.get("item_id") or "").strip()
        if not iid:
            continue
        items.append(
            WorkshopItem(
                item_id=iid,
                title=str(raw.get("title") or f"Workshop Item {iid}"),
                app_id=str(raw.get("app_id") or app_id),
                file_size=max(0, int(raw.get("file_size") or 0)),
                time_updated=max(0, int(raw.get("time_updated") or 0)),
                status="Queued",
                is_dependency=bool(raw.get("is_dependency", False)),
            )
        )
    return CollectionResult(
        source_id=str(profile.get("source_id") or profile.get("collection_id") or ""),
        title=str(profile.get("title") or "Saved Collection"),
        app_id=app_id,
        is_collection=bool(profile.get("is_collection", len(items) > 1)),
        items=items,
    )


def list_collection_profiles(vault_dir: Path) -> list[dict]:
    """Return all saved collection profiles enriched with live Vault cache counts."""
    vault_dir = Path(vault_dir)
    profiles = _load_collections_raw(vault_dir)
    enriched: list[dict] = []
    for profile in profiles:
        res = profile_to_collection_result(profile)
        status_map = check_vault_status(vault_dir, res.app_id, res.items)
        cached_count = sum(1 for st, _p in status_map.values() if st == "cached")
        update_count = sum(1 for st, _p in status_map.values() if st == "update_available")
        missing_count = sum(1 for st, _p in status_map.values() if st == "missing")
        copy_prof = dict(profile)
        copy_prof["item_count"] = len(res.items)
        copy_prof["cached_count"] = cached_count
        copy_prof["update_count"] = update_count
        copy_prof["missing_count"] = missing_count
        enriched.append(copy_prof)
    return enriched


def delete_collection_profile(vault_dir: Path, collection_id: str) -> bool:
    """Delete a saved collection profile from `vault/collections.json` (keeps cached mods)."""
    vault_dir = Path(vault_dir)
    target = str(collection_id or "").strip()
    if not target:
        return False
    with _VAULT_LOCK:
        profiles = _load_collections_raw(vault_dir)
        remaining = [p for p in profiles if str(p.get("collection_id")) != target]
        if len(remaining) == len(profiles):
            return False
        _save_collections_raw(vault_dir, remaining)
        return True


def _iter_vault_mod_dirs(vault_dir: Path) -> list[tuple[str, str, Path]]:
    """Enumerate all valid `(app_id, item_id, path)` directories in `vault/mods/`."""
    mods_root = Path(vault_dir) / "mods"
    if not mods_root.is_dir():
        return []
    found: list[tuple[str, str, Path]] = []
    try:
        app_dirs = sorted((p for p in mods_root.iterdir() if p.is_dir()), key=lambda p: p.name)
    except OSError:
        return []
    for app_dir in app_dirs:
        if app_dir.name.startswith("."):
            continue
        try:
            item_dirs = sorted((p for p in app_dir.iterdir() if p.is_dir()), key=lambda p: p.name)
        except OSError:
            continue
        for item_dir in item_dirs:
            if item_dir.name.startswith("."):
                continue
            if _dir_has_files(item_dir):
                found.append((app_dir.name, item_dir.name, item_dir))
    return found


def _referenced_mod_keys(vault_dir: Path) -> tuple[set[tuple[str, str]], set[str]]:
    profiles = _load_collections_raw(vault_dir)
    app_item_refs: set[tuple[str, str]] = set()
    item_only_refs: set[str] = set()
    for profile in profiles:
        prof_app = str(profile.get("app_id") or "").strip()
        for raw in profile.get("items") or []:
            if not isinstance(raw, dict):
                continue
            iid = str(raw.get("item_id") or "").strip()
            aid = str(raw.get("app_id") or prof_app or "").strip()
            if iid:
                item_only_refs.add(iid)
                if aid:
                    app_item_refs.add((aid, iid))
    return app_item_refs, item_only_refs


def vault_stats(vault_dir: Path) -> dict[str, object]:
    """Compute cached mod counts, total disk bytes, collection count, and unused stats."""
    vault_dir = Path(vault_dir)
    mod_entries = _iter_vault_mod_dirs(vault_dir)
    app_item_refs, item_only_refs = _referenced_mod_keys(vault_dir)
    profiles = _load_collections_raw(vault_dir)

    total_bytes = 0
    unused_count = 0
    unused_bytes = 0
    apps: dict[str, int] = {}

    for app_id, item_id, mod_dir in mod_entries:
        size = _get_dir_size_bytes(mod_dir)
        total_bytes += size
        apps[app_id] = apps.get(app_id, 0) + 1
        is_used = (app_id, item_id) in app_item_refs or item_id in item_only_refs
        if not is_used:
            unused_count += 1
            unused_bytes += size

    return {
        "mod_count": len(mod_entries),
        "total_bytes": total_bytes,
        "collection_count": len(profiles),
        "unused_count": unused_count,
        "unused_bytes": unused_bytes,
        "apps": apps,
    }


def prune_unused_vault_mods(vault_dir: Path) -> tuple[int, int]:
    """Delete cached mods in the Vault not referenced by any saved collection profile."""
    vault_dir = Path(vault_dir)
    mod_entries = _iter_vault_mod_dirs(vault_dir)
    app_item_refs, item_only_refs = _referenced_mod_keys(vault_dir)

    removed_count = 0
    freed_bytes = 0
    removed_keys: set[str] = set()

    for app_id, item_id, mod_dir in mod_entries:
        is_used = (app_id, item_id) in app_item_refs or item_id in item_only_refs
        if is_used:
            continue
        size = _get_dir_size_bytes(mod_dir)
        try:
            _remove_path_with_retry(mod_dir)
            removed_count += 1
            freed_bytes += size
            removed_keys.add(_mod_key(app_id, item_id))
        except OSError:
            continue

    # Clean up empty app directories under vault/mods
    mods_root = vault_dir / "mods"
    if mods_root.is_dir():
        try:
            for app_dir in list(mods_root.iterdir()):
                if app_dir.is_dir() and not any(app_dir.iterdir()):
                    app_dir.rmdir()
        except OSError:
            pass

    # Prune deleted/stale entries from vault_index.json
    with _VAULT_LOCK:
        mods_index = _load_vault_index(vault_dir)
        if mods_index:
            live_keys = {_mod_key(aid, iid) for aid, iid, _p in _iter_vault_mod_dirs(vault_dir)}
            cleaned_index = {
                k: v for k, v in mods_index.items() if k in live_keys and k not in removed_keys
            }
            if len(cleaned_index) != len(mods_index):
                _save_vault_index(vault_dir, cleaned_index)

    return removed_count, freed_bytes


def _infer_workshop_id_from_dir(entry: Path) -> str:
    if entry.name.isdigit():
        return entry.name
    if entry.name.endswith("]") and "[" in entry.name:
        cand = entry.name.rsplit("[", 1)[-1].rstrip("]").strip()
        if cand.isdigit():
            return cand

    # RimWorld About/PublishedFileId.txt
    pub_id = entry / "About" / "PublishedFileId.txt"
    if pub_id.is_file():
        try:
            txt = pub_id.read_text(encoding="utf-8", errors="replace").strip()
            if txt.isdigit():
                return txt
        except OSError:
            pass

    # Paradox descriptor.mod remote_file_id="..."
    desc_mod = entry / "descriptor.mod"
    if desc_mod.is_file():
        try:
            txt = desc_mod.read_text(encoding="utf-8", errors="replace")
            m = re.search(r'remote_file_id\s*=\s*"(\d+)"', txt)
            if m:
                return m.group(1)
        except OSError:
            pass

    return ""


def import_existing_mods_to_vault(
    vault_dir: Path,
    source_dir: Path,
    app_id: str,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, object]:
    """Scan an existing downloads/game folder and import identifiable Workshop mods into the Vault."""
    vault_dir = Path(vault_dir)
    source_dir = Path(source_dir)
    eff_app = str(app_id or "").strip() or "0"
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory does not exist: {source_dir}")

    scanned = 0
    imported = 0
    skipped = 0
    errors: list[str] = []
    imported_ids: list[str] = []
    seen_ids: set[str] = set()

    # 1. Import entries tracked in .offscript_manifest.json if present
    manifest = load_manifest(source_dir)
    manifest_handled_paths: set[str] = set()
    for item_id, meta in manifest.items():
        iid = str(item_id).strip()
        if not iid.isdigit():
            continue
        raw_paths = meta.get("paths") or []
        existing_dirs: list[Path] = []
        for raw_rel in raw_paths:
            if not isinstance(raw_rel, str) or not raw_rel.strip():
                continue
            p = Path(raw_rel)
            if not p.is_absolute():
                p = source_dir / p
            if p.is_dir() and _dir_has_files(p):
                existing_dirs.append(p)
                try:
                    manifest_handled_paths.add(str(p.resolve()).lower())
                except OSError:
                    pass
        if not existing_dirs:
            continue

        scanned += 1
        item_app = str(meta.get("app_id") or eff_app).strip() or eff_app
        item_obj = WorkshopItem(
            item_id=iid,
            title=str(meta.get("title") or f"Workshop Item {iid}"),
            app_id=item_app,
            time_updated=int(meta.get("time_updated") or 0),
        )
        if progress_cb:
            progress_cb(f"Importing from manifest: {item_obj.title} ({iid})")

        try:
            if len(existing_dirs) == 1:
                store_mod_in_vault(vault_dir, item_app, item_obj, existing_dirs[0])
            else:
                # Multi-folder unwrapped mod (e.g. Project Zomboid): preserve subfolders under a staging dir
                stage = vault_dir / "mods" / item_app / f".import_stage_{iid}"
                if stage.exists():
                    _remove_path_with_retry(stage)
                stage.mkdir(parents=True, exist_ok=True)
                try:
                    for p in existing_dirs:
                        _link_or_copy_tree(p, stage / p.name)
                    store_mod_in_vault(vault_dir, item_app, item_obj, stage)
                finally:
                    _remove_path_with_retry(stage)
            imported += 1
            seen_ids.add(iid)
            imported_ids.append(iid)
        except OSError as exc:
            errors.append(f"{iid}: {exc}")

    # 2. Scan steamapps/workshop/content/<app_id>/<item_id> if present
    steam_ws_root = source_dir / "steamapps" / "workshop" / "content"
    if steam_ws_root.is_dir():
        app_dirs = (
            [steam_ws_root / eff_app]
            if (steam_ws_root / eff_app).is_dir()
            else [p for p in steam_ws_root.iterdir() if p.is_dir()]
        )
        for app_sub in app_dirs:
            if not app_sub.is_dir():
                continue
            sub_app = app_sub.name if app_sub.name.isdigit() else eff_app
            for item_dir in sorted(app_sub.iterdir(), key=lambda p: p.name):
                if not item_dir.is_dir() or not item_dir.name.isdigit():
                    continue
                iid = item_dir.name
                if iid in seen_ids or not _dir_has_files(item_dir):
                    continue
                scanned += 1
                if progress_cb:
                    progress_cb(f"Importing Steam content {iid}...")
                try:
                    item_obj = WorkshopItem(item_id=iid, title=f"Workshop Item {iid}", app_id=sub_app)
                    store_mod_in_vault(vault_dir, sub_app, item_obj, item_dir)
                    imported += 1
                    seen_ids.add(iid)
                    imported_ids.append(iid)
                except OSError as exc:
                    errors.append(f"{iid}: {exc}")

    # 3. Scan top-level folders in source_dir
    for entry in sorted(source_dir.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name.startswith("_"):
            continue
        if entry.name == "steamapps":
            continue
        try:
            if str(entry.resolve()).lower() in manifest_handled_paths:
                continue
        except OSError:
            pass
        if not _dir_has_files(entry):
            continue

        scanned += 1
        iid = _infer_workshop_id_from_dir(entry)
        if not iid:
            skipped += 1
            continue
        if iid in seen_ids:
            continue

        if progress_cb:
            progress_cb(f"Importing ({scanned}): {entry.name}")

        clean_title = entry.name
        if clean_title.endswith(f"[{iid}]"):
            clean_title = clean_title[: -(len(iid) + 2)].strip()
        if not clean_title or clean_title.isdigit():
            clean_title = f"Workshop Item {iid}"

        try:
            item_obj = WorkshopItem(item_id=iid, title=clean_title, app_id=eff_app)
            store_mod_in_vault(vault_dir, eff_app, item_obj, entry)
            imported += 1
            seen_ids.add(iid)
            imported_ids.append(iid)
        except OSError as exc:
            errors.append(f"{entry.name}: {exc}")

    return {
        "scanned": scanned,
        "imported": imported,
        "skipped": skipped,
        "errors": errors,
        "imported_ids": imported_ids,
    }


def _to_relative_str(path: str | Path, base_dir: Path) -> str:
    p = Path(path)
    try:
        return str(p.relative_to(base_dir))
    except ValueError:
        return str(p)


def read_active_game_profile(dest_dir: Path) -> dict | None:
    """Read `.workshopsync_active.json` from `dest_dir`, returning None if absent or invalid."""
    path = Path(dest_dir) / ACTIVE_PROFILE_FILE
    raw = _read_json(path, None)
    return raw if isinstance(raw, dict) else None


def write_active_game_profile(
    dest_dir: Path,
    collection_id: str,
    title: str,
    app_id: str,
    deployed_paths: Sequence[str | Path],
    item_ids: Sequence[str],
    pz_mod_ids: Sequence[str] = (),
) -> Path:
    """Write `.workshopsync_active.json` inside `dest_dir` to track the active game profile."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    rel_paths = list(
        dict.fromkeys(
            _to_relative_str(p, dest_dir)
            for p in deployed_paths
            if str(p).strip()
        )
    )
    clean_item_ids = list(dict.fromkeys(str(i).strip() for i in item_ids if str(i).strip()))
    clean_pz_ids = list(dict.fromkeys(str(m).strip() for m in pz_mod_ids if str(m).strip()))
    payload = {
        "collection_id": str(collection_id or "").strip(),
        "title": str(title or "Active Profile").strip(),
        "app_id": str(app_id or "").strip(),
        "activated_at": _now_iso(),
        "deployed_paths": rel_paths,
        "item_ids": clean_item_ids,
        "pz_mod_ids": clean_pz_ids,
    }
    out_path = dest_dir / ACTIVE_PROFILE_FILE
    _write_json_atomic(out_path, payload)
    return out_path


def read_kept_mod_names(dest_dir: Path) -> list[str]:
    """Read pinned/kept mod folder/file names from `.workshopsync_keep.json`."""
    path = Path(dest_dir) / KEEP_MODS_FILE
    raw = _read_json(path, {})
    items: object = raw.get("kept", []) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    seen: set[str] = set()
    kept: list[str] = []
    for entry in items:
        name = str(entry or "").strip()
        if not name:
            continue
        low = name.lower()
        if low not in seen:
            seen.add(low)
            kept.append(name)
    return kept


def set_kept_mod_names(dest_dir: Path, names: Sequence[str]) -> list[str]:
    """Persist pinned/kept mod folder/file names to `.workshopsync_keep.json`."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    cleaned: list[str] = []
    for entry in names:
        name = str(entry or "").strip()
        if not name:
            continue
        low = name.lower()
        if low not in seen:
            seen.add(low)
            cleaned.append(name)
    _write_json_atomic(dest_dir / KEEP_MODS_FILE, {"kept": cleaned})
    return cleaned


def _resolve_dest_rel(dest_dir: Path, raw_path: str) -> Path:
    p = Path(raw_path)
    if not p.is_absolute():
        p = dest_dir / p
    return p


def _expand_kept_set(kept_names: Sequence[str], is_paradox: bool) -> set[str]:
    kept_lower = {n.lower() for n in kept_names}
    if is_paradox:
        extra: set[str] = set()
        for name in kept_lower:
            if name.endswith(".mod"):
                extra.add(name[:-4])
            else:
                extra.add(f"{name}.mod")
        kept_lower |= extra
    return kept_lower


def _is_mod_entry(entry: Path, is_paradox: bool) -> bool:
    if entry.name.startswith(".") or entry.name.startswith("_"):
        return False
    if entry.is_dir():
        return True
    suffix = entry.suffix.lower()
    if suffix in _PKG_EXTS:
        return True
    if is_paradox and suffix == ".mod":
        return True
    return False


def _read_pz_mod_display_name(mod_folder: Path) -> str:
    """Read `name=` from Project Zomboid's `mod.info` if present."""
    for rel in ("mod.info", "42/mod.info", "common/mod.info"):
        info_path = mod_folder / rel
        if info_path.is_file():
            try:
                for line in info_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if stripped.lower().startswith("name="):
                        val = stripped.split("=", 1)[1].strip()
                        if val:
                            return val
            except OSError:
                pass
    return ""


def scan_installed_game_mods(
    dest_dir: Path,
    app_id: str = "",
) -> list[dict[str, object]]:
    """Scan `dest_dir` and return installed mod entries with friendly names, IDs, sizes, and pin/tracked flags."""
    dest_dir = Path(dest_dir)
    if not dest_dir.is_dir():
        return []

    is_paradox = str(app_id or "").strip() in PARADOX_APP_IDS
    kept_lower = _expand_kept_set(read_kept_mod_names(dest_dir), is_paradox)
    manifest = load_manifest(dest_dir)
    active = read_active_game_profile(dest_dir)

    path_to_meta: dict[str, tuple[str, str]] = {}
    tracked_top: set[str] = set()
    for iid, entry in manifest.items():
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("clean_name") or entry.get("title") or "").strip()
        for raw_rel in entry.get("paths") or []:
            if isinstance(raw_rel, str) and raw_rel.strip():
                p = _resolve_dest_rel(dest_dir, raw_rel)
                try:
                    rel_parts = p.relative_to(dest_dir).parts
                except ValueError:
                    rel_parts = ()
                if rel_parts:
                    top_low = rel_parts[0].lower()
                    tracked_top.add(top_low)
                    path_to_meta.setdefault(top_low, (str(iid), title))

    if active and isinstance(active.get("deployed_paths"), list):
        for raw_rel in active["deployed_paths"]:
            if isinstance(raw_rel, str) and raw_rel.strip():
                p = _resolve_dest_rel(dest_dir, raw_rel)
                try:
                    rel_parts = p.relative_to(dest_dir).parts
                except ValueError:
                    rel_parts = ()
                if rel_parts:
                    tracked_top.add(rel_parts[0].lower())

    try:
        entries = sorted(dest_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    dir_names_lower = {p.name.lower() for p in entries if p.is_dir()}
    results: list[dict[str, object]] = []
    for entry in entries:
        if not _is_mod_entry(entry, is_paradox):
            continue
        if is_paradox and entry.is_file() and entry.suffix.lower() == ".mod":
            if entry.stem.lower() in dir_names_lower:
                continue

        low_name = entry.name.lower()
        iid, manifest_title = path_to_meta.get(low_name, ("", ""))
        if not iid:
            iid = _infer_workshop_id_from_dir(entry) if entry.is_dir() else (
                entry.stem if entry.stem.isdigit() else ""
            )

        pz_name = _read_pz_mod_display_name(entry) if entry.is_dir() else ""
        display_name = pz_name or manifest_title or entry.name
        size_bytes = _get_dir_size_bytes(entry) if entry.is_dir() else entry.stat().st_size

        results.append(
            {
                "folder_name": entry.name,
                "display_name": display_name,
                "workshop_id": iid,
                "size_bytes": int(size_bytes),
                "is_pinned": low_name in kept_lower,
                "is_tracked": low_name in tracked_top,
                "path": entry,
            }
        )

    results.sort(key=lambda r: (str(r["display_name"]).lower(), str(r["folder_name"]).lower()))
    return results


def _plan_clean_switch(
    dest_dir: Path,
    app_id: str,
    extra_keep_names: Sequence[str] = (),
) -> tuple[list[Path], list[Path], list[str]]:
    """Classify existing entries in `dest_dir` into `(remove_paths, backup_paths, kept_names)`."""
    dest_dir = Path(dest_dir)
    kept_names = list(dict.fromkeys([*read_kept_mod_names(dest_dir), *(str(x).strip() for x in extra_keep_names if str(x).strip())]))
    if not dest_dir.is_dir():
        return [], [], kept_names

    is_paradox = str(app_id or "").strip() in PARADOX_APP_IDS
    kept_lower = _expand_kept_set(kept_names, is_paradox)

    manifest = load_manifest(dest_dir)
    active = read_active_game_profile(dest_dir)

    tracked_paths: list[Path] = []
    tracked_keys: set[str] = set()
    tracked_top_names: set[str] = set()

    def _add_tracked(cand: Path) -> None:
        if not cand.exists() and not cand.is_symlink():
            return
        try:
            rel_parts = cand.relative_to(dest_dir).parts
        except ValueError:
            rel_parts = ()
        top_name = rel_parts[0] if rel_parts else cand.name
        if top_name.lower() in kept_lower or cand.name.lower() in kept_lower:
            return
        try:
            key = str(cand.resolve()).lower()
        except OSError:
            key = str(cand).lower()
        if key in tracked_keys:
            return
        tracked_keys.add(key)
        tracked_paths.append(cand)
        if rel_parts:
            tracked_top_names.add(rel_parts[0].lower())
        if is_paradox and cand.parent == dest_dir:
            if cand.is_dir():
                _add_tracked(dest_dir / f"{cand.name}.mod")
            elif cand.suffix.lower() == ".mod":
                _add_tracked(dest_dir / cand.stem)

    for entry in manifest.values():
        for raw_rel in entry.get("paths") or []:
            if isinstance(raw_rel, str) and raw_rel.strip():
                _add_tracked(_resolve_dest_rel(dest_dir, raw_rel))

    if active and isinstance(active.get("deployed_paths"), list):
        for raw_rel in active["deployed_paths"]:
            if isinstance(raw_rel, str) and raw_rel.strip():
                _add_tracked(_resolve_dest_rel(dest_dir, raw_rel))

    backup_paths: list[Path] = []
    backup_keys: set[str] = set()
    try:
        entries = sorted(dest_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        entries = []

    for entry in entries:
        if not _is_mod_entry(entry, is_paradox):
            continue
        if entry.name.lower() in kept_lower:
            continue
        if entry.name.lower() in tracked_top_names:
            continue
        try:
            key = str(entry.resolve()).lower()
        except OSError:
            key = str(entry).lower()
        if key in tracked_keys or key in backup_keys:
            continue
        backup_keys.add(key)
        backup_paths.append(entry)
        if is_paradox:
            if entry.is_dir():
                comp = dest_dir / f"{entry.name}.mod"
            elif entry.suffix.lower() == ".mod":
                comp = dest_dir / entry.stem
            else:
                comp = None
            if comp is not None and comp.exists() and comp.name.lower() not in kept_lower:
                try:
                    ckey = str(comp.resolve()).lower()
                except OSError:
                    ckey = str(comp).lower()
                if ckey not in tracked_keys and ckey not in backup_keys:
                    backup_keys.add(ckey)
                    backup_paths.append(comp)

    return tracked_paths, backup_paths, kept_names


def preview_clean_switch(
    dest_dir: Path,
    app_id: str,
    target_items: Sequence[WorkshopItem],
    vault_dir: Path,
    extra_keep_names: Sequence[str] = (),
) -> dict[str, object]:
    """Dry-run preview of a Clean Switch showing removals, backups, Vault hits, and downloads."""
    dest_dir = Path(dest_dir)
    vault_dir = Path(vault_dir)
    remove_paths, backup_paths, kept_names = _plan_clean_switch(
        dest_dir, app_id, extra_keep_names=extra_keep_names
    )
    v_status = check_vault_status(vault_dir, app_id, target_items)
    vault_cached_ids = [it.item_id for it in target_items if v_status.get(it.item_id, ("missing", None))[0] == "cached"]
    download_ids = [it.item_id for it in target_items if v_status.get(it.item_id, ("missing", None))[0] != "cached"]
    return {
        "remove_paths": remove_paths,
        "backup_paths": backup_paths,
        "kept_names": kept_names,
        "vault_cached_ids": vault_cached_ids,
        "download_ids": download_ids,
    }


def clean_game_mods_folder(
    dest_dir: Path,
    app_id: str,
    vault_dir: Path,
    backup_untracked: bool = True,
    extra_keep_names: Sequence[str] = (),
) -> CleanSwitchResult:
    """Remove tracked mods from `dest_dir` and optionally back up untracked manual mods to Vault."""
    dest_dir = Path(dest_dir)
    vault_dir = Path(vault_dir)
    eff_app = str(app_id or "").strip() or "0"
    remove_paths, untracked_paths, kept_names = _plan_clean_switch(
        dest_dir, eff_app, extra_keep_names=extra_keep_names
    )

    if not dest_dir.is_dir():
        return CleanSwitchResult(kept_names=kept_names)

    removed_paths: list[Path] = []
    backed_up_paths: list[Path] = []
    backup_dir: Path | None = None

    if untracked_paths:
        if backup_untracked:
            stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
            backups_app_root = vault_dir / "backups" / eff_app
            candidate_dir = backups_app_root / stamp
            suffix_idx = 1
            while candidate_dir.exists():
                candidate_dir = backups_app_root / f"{stamp}_{suffix_idx}"
                suffix_idx += 1
            candidate_dir.mkdir(parents=True, exist_ok=True)
            backup_dir = candidate_dir

            backed_names: list[str] = []
            for src_entry in untracked_paths:
                if not src_entry.exists():
                    continue
                dst_entry = candidate_dir / src_entry.name
                _move_path_with_retry(src_entry, dst_entry)
                backed_up_paths.append(dst_entry)
                backed_names.append(src_entry.name)

            _write_json_atomic(
                candidate_dir / _BACKUP_META_FILE,
                {
                    "app_id": eff_app,
                    "dest_dir": str(dest_dir),
                    "created_at": _now_iso(),
                    "items": backed_names,
                },
            )
        else:
            for src_entry in untracked_paths:
                if src_entry.exists():
                    _remove_path_with_retry(src_entry)
                    removed_paths.append(src_entry)

    for target in remove_paths:
        if target.exists() or target.is_symlink():
            _remove_path_with_retry(target)
            removed_paths.append(target)

    # Prune now-empty steamapps folders if layout="steam" was cleaned
    steamapps_dir = dest_dir / "steamapps"
    if steamapps_dir.is_dir() and not _dir_has_files(steamapps_dir):
        _remove_path_with_retry(steamapps_dir)

    # Update .offscript_manifest.json to remove deleted items while preserving kept ones
    manifest = load_manifest(dest_dir)
    if manifest:
        updated_manifest: dict[str, dict] = {}
        for iid, meta in manifest.items():
            raw_paths = meta.get("paths") or []
            remaining = [
                raw_rel
                for raw_rel in raw_paths
                if isinstance(raw_rel, str) and _resolve_dest_rel(dest_dir, raw_rel).exists()
            ]
            if remaining:
                new_meta = dict(meta)
                new_meta["paths"] = remaining
                updated_manifest[iid] = new_meta
        save_manifest(dest_dir, updated_manifest)

    # Clear active profile file if paths were removed (new deploy will rewrite it)
    active_file = dest_dir / ACTIVE_PROFILE_FILE
    if active_file.is_file():
        active_file.unlink(missing_ok=True)

    return CleanSwitchResult(
        removed_paths=removed_paths,
        backed_up_paths=backed_up_paths,
        backup_dir=backup_dir,
        kept_names=kept_names,
    )


def list_backups(vault_dir: Path, app_id: str = "") -> list[dict[str, object]]:
    """List Clean Switch backups stored under `vault/backups/`, newest first."""
    backups_root = Path(vault_dir) / "backups"
    if not backups_root.is_dir():
        return []

    eff_app = str(app_id or "").strip()
    if eff_app:
        app_dirs = [backups_root / eff_app] if (backups_root / eff_app).is_dir() else []
    else:
        app_dirs = [p for p in backups_root.iterdir() if p.is_dir()]

    entries: list[dict[str, object]] = []
    for adir in app_dirs:
        try:
            sub_backups = [p for p in adir.iterdir() if p.is_dir()]
        except OSError:
            continue
        for bdir in sub_backups:
            meta = _read_json(bdir / _BACKUP_META_FILE, {})
            if not isinstance(meta, dict):
                meta = {}
            item_names = [
                p.name
                for p in sorted(bdir.iterdir(), key=lambda x: x.name.lower())
                if not p.name.startswith(".")
            ]
            entries.append(
                {
                    "backup_dir": bdir,
                    "name": bdir.name,
                    "app_id": str(meta.get("app_id") or adir.name),
                    "created_at": str(meta.get("created_at") or ""),
                    "items": item_names,
                    "item_count": len(item_names),
                    "total_bytes": _get_dir_size_bytes(bdir),
                }
            )

    entries.sort(key=lambda d: (str(d.get("created_at") or ""), str(d.get("name") or "")), reverse=True)
    return entries


def restore_backup(backup_dir: Path, dest_dir: Path) -> list[Path]:
    """Restore backed-up mods from `backup_dir` back into `dest_dir`."""
    backup_dir = Path(backup_dir)
    dest_dir = Path(dest_dir)
    if not backup_dir.is_dir():
        raise FileNotFoundError(f"Backup directory does not exist: {backup_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)

    restored: list[Path] = []
    for entry in sorted(backup_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith("."):
            continue
        dst = dest_dir / entry.name
        if entry.is_dir():
            _link_or_copy_tree(entry, dst)
        else:
            _link_or_copy_file(entry, dst)
        restored.append(dst)
    return restored


def _deploy_paradox_from_vault(vault_mod: Path, dest_dir: Path, item_id: str) -> list[Path]:
    target_dir = dest_dir / item_id
    _link_or_copy_tree(vault_mod, target_dir)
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


def _deploy_single_mod_from_vault(
    vault_mod: Path,
    dest_dir: Path,
    fallback_dst: Path,
    layout: str,
    unwrap_subdirs: Sequence[str],
    app_id: str,
    item_id: str,
    strategy: str,
) -> list[Path]:
    if layout != "game_native":
        _link_or_copy_tree(vault_mod, fallback_dst)
        return [fallback_dst]

    eff_strategy = strategy or ("pz_mods" if app_id == "108600" else "unwrap_or_clean")

    # 1. Project Zomboid B41 / B42
    if eff_strategy == "pz_mods" or app_id == "108600":
        pz_roots = _find_pz_mod_roots(vault_mod)
        if pz_roots:
            installed_paths: list[Path] = []
            for mod_root in pz_roots:
                folder_name = (
                    sanitize_folder_name(fallback_dst.name, max_len=120)
                    if mod_root == vault_mod
                    else sanitize_folder_name(mod_root.name, max_len=120)
                )
                target = dest_dir / folder_name
                _link_or_copy_tree(mod_root, target)
                installed_paths.append(target)
            return installed_paths

    # 2. Paradox Interactive
    if eff_strategy == "paradox_mod" or app_id in PARADOX_APP_IDS:
        return _deploy_paradox_from_vault(vault_mod, dest_dir, item_id or fallback_dst.name)

    # 3. Single-file package mods (.vpk, .tmod, .gma)
    try:
        root_pkgs = [p for p in vault_mod.iterdir() if p.is_file() and p.suffix.lower() in _PKG_EXTS]
    except OSError:
        root_pkgs = []
    if eff_strategy == "single_file" or root_pkgs:
        if not root_pkgs:
            try:
                root_pkgs = [
                    p
                    for sub in vault_mod.iterdir()
                    if sub.is_dir()
                    for p in sub.iterdir()
                    if p.is_file() and p.suffix.lower() in _PKG_EXTS
                ]
            except OSError:
                root_pkgs = []
        if root_pkgs:
            dest_dir.mkdir(parents=True, exist_ok=True)
            installed_files: list[Path] = []
            for pkg in root_pkgs:
                dst_file = dest_dir / pkg.name
                _link_or_copy_file(pkg, dst_file)
                installed_files.append(dst_file)
            return installed_files

    # 4. Generic unwrap
    unwrapped_sources: list[Path] = []
    probe_subdirs = list(dict.fromkeys([*unwrap_subdirs, "mods", "Mods", "addons", "Addons"]))
    if not _has_generic_mod_marker(vault_mod):
        for sub_name in probe_subdirs:
            sub_dir = vault_mod / sub_name
            if sub_dir.is_dir():
                children = [p for p in sub_dir.iterdir() if p.is_dir()]
                if children:
                    unwrapped_sources.extend(children)
        if not unwrapped_sources:
            try:
                top_dirs = [p for p in vault_mod.iterdir() if p.is_dir()]
                top_files = [p for p in vault_mod.iterdir() if p.is_file()]
                if len(top_dirs) == 1 and not top_files and _has_generic_mod_marker(top_dirs[0]):
                    unwrapped_sources = [top_dirs[0]]
            except OSError:
                pass

    if not unwrapped_sources:
        _link_or_copy_tree(vault_mod, fallback_dst)
        return [fallback_dst]

    installed_paths = []
    for child in unwrapped_sources:
        target = dest_dir / sanitize_folder_name(child.name, max_len=120)
        _link_or_copy_tree(child, target)
        installed_paths.append(target)
    return installed_paths


def deploy_collection_from_vault(
    vault_dir: Path,
    dest_dir: Path,
    result: CollectionResult,
    layout: str = "game_native",
    unwrap_subdirs: Sequence[str] = (),
    strategy: str = "",
    clean_switch: bool = True,
    backup_untracked: bool = True,
    extra_keep_names: Sequence[str] = (),
    progress_cb: Callable[[str], None] | None = None,
) -> VaultDeployResult:
    """Switch game mods folder cleanly and deploy all cached mods in `result` from the Vault."""
    vault_dir = Path(vault_dir)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    app_id = str(result.app_id or "").strip()
    effective_unwrap = tuple(unwrap_subdirs) or (("mods",) if app_id == "108600" else ())
    effective_strategy = strategy or ("pz_mods" if app_id == "108600" else "unwrap_or_clean")

    clean_result: CleanSwitchResult | None = None
    if clean_switch:
        if progress_cb:
            progress_cb("Running Clean Switch on game mods folder...")
        clean_result = clean_game_mods_folder(
            dest_dir,
            app_id,
            vault_dir,
            backup_untracked=backup_untracked,
            extra_keep_names=extra_keep_names,
        )

    dest_map = compute_item_destinations(dest_dir, app_id, result.items, layout)
    vault_status = check_vault_status(vault_dir, app_id, result.items)
    manifest = load_manifest(dest_dir)

    deployed_ids: list[str] = []
    missing_ids: list[str] = []
    all_deployed_paths: list[Path] = []
    pz_mod_ids: list[str] = []
    seen_pz: set[str] = set()

    total = len(result.items)
    for idx, item in enumerate(result.items, start=1):
        status, vault_mod = vault_status.get(item.item_id, ("missing", None))
        if status != "cached" or vault_mod is None:
            missing_ids.append(item.item_id)
            continue

        if progress_cb:
            progress_cb(f"Deploying from Vault ({idx}/{total}): {clean_mod_title(item.title)}")

        fallback_dst = dest_map[item.item_id]
        installed_paths = _deploy_single_mod_from_vault(
            vault_mod,
            dest_dir,
            fallback_dst,
            layout=layout,
            unwrap_subdirs=effective_unwrap,
            app_id=item.app_id or app_id,
            item_id=item.item_id,
            strategy=effective_strategy,
        )
        rel_paths = [_to_relative_str(p, dest_dir) for p in installed_paths]
        manifest[item.item_id] = {
            "title": item.title,
            "clean_name": clean_mod_title(item.title),
            "app_id": item.app_id or app_id,
            "time_updated": int(item.time_updated or 0),
            "layout": layout,
            "paths": rel_paths,
        }
        deployed_ids.append(item.item_id)
        all_deployed_paths.extend(installed_paths)

        if (item.app_id or app_id) == "108600":
            for ipath in installed_paths:
                for mid in parse_pz_mod_ids(ipath):
                    if mid not in seen_pz:
                        seen_pz.add(mid)
                        pz_mod_ids.append(mid)

    if manifest or deployed_ids:
        save_manifest(dest_dir, manifest)

    # Include any already-present/kept PZ mods if needed? Keep active profile scoped to deployed mods
    profile_id = _make_collection_id(result)
    write_active_game_profile(
        dest_dir,
        collection_id=profile_id,
        title=result.title,
        app_id=app_id,
        deployed_paths=all_deployed_paths,
        item_ids=deployed_ids,
        pz_mod_ids=pz_mod_ids,
    )
    register_collection_profile(vault_dir, result)

    return VaultDeployResult(
        deployed_ids=deployed_ids,
        missing_ids=missing_ids,
        clean_result=clean_result,
        pz_mod_ids=pz_mod_ids,
    )


def export_pz_modlist_preset(
    dest_dir: Path,
    collection_title: str,
    pz_mod_ids: Sequence[str] | None = None,
    zomboid_lua_dir: Path | None = None,
) -> Path:
    """Write or update Project Zomboid's `saved_modlists.txt` preset (<SafeTitle>:<mod1>;<mod2>;...)."""
    dest_dir = Path(dest_dir)
    if zomboid_lua_dir is not None:
        lua_dir = Path(zomboid_lua_dir)
    elif dest_dir.name.lower() in ("mods", "mod"):
        lua_dir = dest_dir.parent / "Lua"
    else:
        lua_dir = Path.home() / "Zomboid" / "Lua"

    mod_ids: list[str] = []
    seen: set[str] = set()
    if pz_mod_ids is not None:
        for mid in pz_mod_ids:
            clean_id = str(mid or "").strip()
            if clean_id and clean_id not in seen:
                seen.add(clean_id)
                mod_ids.append(clean_id)
    elif dest_dir.is_dir():
        for folder in sorted((p for p in dest_dir.iterdir() if p.is_dir()), key=lambda p: p.name.lower()):
            if folder.name.startswith(".") or folder.name.startswith("_"):
                continue
            for mid in parse_pz_mod_ids(folder):
                if mid not in seen:
                    seen.add(mid)
                    mod_ids.append(mid)

    safe_title = re.sub(r"[:;\r\n]+", " ", collection_title or "")
    safe_title = re.sub(r"\s+", " ", safe_title).strip() or "WorkshopSyncPack"
    preset_line = f"{safe_title}:{';'.join(mod_ids)}"
    if mod_ids:
        preset_line += ";"

    lua_dir.mkdir(parents=True, exist_ok=True)
    out_file = lua_dir / "saved_modlists.txt"

    existing_lines: list[str] = []
    if out_file.is_file():
        try:
            existing_lines = out_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            existing_lines = []

    prefix = f"{safe_title}:"
    updated_lines: list[str] = []
    replaced = False
    for line in existing_lines:
        if line.startswith(prefix):
            if not replaced:
                updated_lines.append(preset_line)
                replaced = True
        elif line.strip():
            updated_lines.append(line)
    if not replaced:
        updated_lines.append(preset_line)

    out_file.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")
    return out_file
