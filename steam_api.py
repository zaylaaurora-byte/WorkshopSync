"""Pure-stdlib Steam Web API client for resolving Workshop collections and items."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

STEAM_API_BASE = "https://api.steampowered.com"
_URL_ID_RE = re.compile(r"[?&]id=(\d+)")
_BARE_ID_RE = re.compile(r"\b(\d{6,})\b")


@dataclass
class WorkshopItem:
    """Represents a single Steam Workshop item."""

    item_id: str
    title: str
    app_id: str
    file_size: int = 0
    time_updated: int = 0
    status: str = "Queued"
    is_dependency: bool = False


@dataclass
class CollectionResult:
    """Resolved result from a pasted collection URL, item URL, or ID list."""

    source_id: str
    title: str
    app_id: str
    is_collection: bool
    items: list[WorkshopItem] = field(default_factory=list)


def extract_workshop_ids(text: str) -> list[str]:
    """Extract unique Steam Workshop IDs from URLs or bare numeric IDs."""
    if not text or not text.strip():
        return []

    found: list[str] = []
    seen: set[str] = set()

    def _add(item_id: str) -> None:
        if item_id not in seen:
            seen.add(item_id)
            found.append(item_id)

    for token in re.split(r"[\s,;]+", text.strip()):
        if not token:
            continue
        url_matches = _URL_ID_RE.findall(token)
        if url_matches:
            for m in url_matches:
                _add(m)
            continue
        if token.isdigit() and len(token) >= 6:
            _add(token)
            continue
        for m in _BARE_ID_RE.findall(token):
            _add(m)

    return found


def post_steam_api(endpoint: str, payload: dict[str, object], timeout: int = 30) -> dict:
    """Send a form-encoded POST request to the Steam Web API and return parsed JSON."""
    url = f"{STEAM_API_BASE}/{endpoint.lstrip('/')}"
    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            "User-Agent": "SteamWorkshopDownloader/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Steam API HTTP {exc.code} on {endpoint}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", str(exc))
        raise RuntimeError(f"Network error contacting Steam API: {reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON returned by Steam API ({endpoint})") from exc


def get_collection_children(
    collection_id: str,
    seen: set[str] | None = None,
) -> tuple[bool, list[str]]:
    """Resolve a Workshop collection recursively.

    Returns (is_collection, item_ids). If the ID is a single item rather than
    a collection (Steam returns result != 1 / no children), returns (False, [collection_id]).
    """
    visited = seen if seen is not None else set()
    if collection_id in visited:
        return True, []
    visited.add(collection_id)

    data = post_steam_api(
        "ISteamRemoteStorage/GetCollectionDetails/v1/",
        {"collectioncount": 1, "publishedfileids[0]": collection_id},
    )
    details_list = data.get("response", {}).get("collectiondetails", [])
    if not details_list:
        return False, [collection_id]

    col_detail = details_list[0]
    if col_detail.get("result") != 1 or "children" not in col_detail:
        return False, [collection_id]

    item_ids: list[str] = []
    dedup: set[str] = set()
    for child in col_detail.get("children", []):
        fid = str(child.get("publishedfileid", "")).strip()
        if not fid:
            continue
        if child.get("filetype") == 2:
            _, nested = get_collection_children(fid, visited)
            for nid in nested:
                if nid not in dedup:
                    dedup.add(nid)
                    item_ids.append(nid)
        else:
            if fid not in dedup:
                dedup.add(fid)
                item_ids.append(fid)

    return True, item_ids


def fetch_item_details(
    item_ids: list[str],
    chunk_size: int = 50,
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, dict]:
    """Fetch title, consumer_app_id, and file_size for items in batches."""
    results: dict[str, dict] = {}
    unique_ids = list(dict.fromkeys(str(i) for i in item_ids if str(i).strip()))
    total = len(unique_ids)

    for start in range(0, total, chunk_size):
        chunk = unique_ids[start : start + chunk_size]
        if progress_cb:
            progress_cb(
                f"Fetching mod details ({min(start + len(chunk), total)}/{total})..."
            )
        payload: dict[str, object] = {"itemcount": len(chunk)}
        for idx, item_id in enumerate(chunk):
            payload[f"publishedfileids[{idx}]"] = item_id

        data = post_steam_api("ISteamRemoteStorage/GetPublishedFileDetails/v1/", payload)
        for entry in data.get("response", {}).get("publishedfiledetails", []):
            fid = str(entry.get("publishedfileid", "")).strip()
            if fid:
                results[fid] = entry

    return results


def _safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def fetch_workshop_dependencies(
    item_ids: list[str],
    api_key: str = "",
    progress_cb: Callable[[str], None] | None = None,
) -> dict[str, list[str]]:
    """Resolve required Steam Workshop dependencies (via Steam Web API key or polite HTML fallback)."""
    deps: dict[str, list[str]] = {}
    unique_ids = list(dict.fromkeys(str(i) for i in item_ids if str(i).strip()))
    if not unique_ids:
        return deps

    clean_key = (api_key or "").strip()
    if clean_key:
        for start in range(0, len(unique_ids), 50):
            chunk = unique_ids[start : start + 50]
            if progress_cb:
                progress_cb(
                    f"Checking mod dependencies ({min(start + len(chunk), len(unique_ids))}/{len(unique_ids)})..."
                )
            params: dict[str, object] = {
                "key": clean_key,
                "includechildren": "true",
            }
            for idx, fid in enumerate(chunk):
                params[f"publishedfileids[{idx}]"] = fid
            url = (
                f"{STEAM_API_BASE}/IPublishedFileService/GetDetails/v1/?"
                + urllib.parse.urlencode(params)
            )
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "WorkshopSync/1.1"},
                )
                with urllib.request.urlopen(req, timeout=25) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                for entry in data.get("response", {}).get("publishedfiledetails", []):
                    parent_id = str(entry.get("publishedfileid") or "").strip()
                    children = entry.get("children") or []
                    if parent_id and children:
                        req_ids = [
                            str(ch.get("publishedfileid") or "").strip()
                            for ch in children
                            if str(ch.get("publishedfileid") or "").strip()
                            and str(ch.get("publishedfileid") or "").strip() != parent_id
                        ]
                        if req_ids:
                            deps[parent_id] = list(dict.fromkeys(req_ids))
            except Exception:
                break
        return deps

    # Without an API key, politely inspect up to 8 items via Workshop HTML (stopping immediately on 429)
    if len(unique_ids) > 8:
        return deps

    for idx, fid in enumerate(unique_ids, start=1):
        if progress_cb:
            progress_cb(f"Checking required items ({idx}/{len(unique_ids)})...")
        url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={fid}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                html = resp.read().decode("utf-8", errors="replace")
            pos = html.find('id="RequiredItems"')
            if pos == -1:
                continue
            snippet = html[pos : pos + 4000]
            end_pos = snippet.find('class="panel"')
            if end_pos != -1:
                snippet = snippet[:end_pos]
            found = [
                x
                for x in dict.fromkeys(re.findall(r"filedetails/\?id=(\d+)", snippet))
                if x != fid
            ]
            if found:
                deps[fid] = found
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 429:
                break
        except Exception:
            continue
    return deps


def resolve_input(
    text: str,
    progress_cb: Callable[[str], None] | None = None,
    api_key: str = "",
    include_dependencies: bool = True,
) -> CollectionResult:
    """Resolve pasted Steam Workshop URL(s) or ID(s) into a CollectionResult."""
    source_ids = extract_workshop_ids(text)
    if not source_ids:
        raise ValueError(
            "No Steam Workshop ID found. Paste a collection URL, mod URL, or numeric ID."
        )

    if progress_cb:
        progress_cb("Checking Steam Workshop collection details...")

    # Single pasted URL/ID may be either a collection or a single mod.
    # Multiple pasted URLs/IDs are resolved each (collections expanded, items kept).
    all_item_ids: list[str] = []
    seen_items: set[str] = set()
    seen_collections: set[str] = set()
    any_collection = False

    for src_id in source_ids:
        is_col, child_ids = get_collection_children(src_id, seen_collections)
        if is_col:
            any_collection = True
        for cid in child_ids:
            if cid not in seen_items:
                seen_items.add(cid)
                all_item_ids.append(cid)

    if not all_item_ids:
        raise RuntimeError("This collection has no downloadable items (it may be empty or private).")

    dep_ids: list[str] = []
    if include_dependencies:
        deps_map = fetch_workshop_dependencies(
            all_item_ids, api_key=api_key, progress_cb=progress_cb
        )
        for req_list in deps_map.values():
            for dep_id in req_list:
                if dep_id not in seen_items:
                    seen_items.add(dep_id)
                    dep_ids.append(dep_id)

    # Fetch metadata for root IDs + collection items + discovered dependency items
    ids_to_fetch = list(dict.fromkeys(source_ids + all_item_ids + dep_ids))
    details_map = fetch_item_details(ids_to_fetch, progress_cb=progress_cb)

    primary_id = source_ids[0]
    root_info = details_map.get(primary_id, {})
    root_app_id = str(root_info.get("consumer_app_id") or "").strip()
    if root_app_id == "0":
        root_app_id = ""

    items: list[WorkshopItem] = []
    fallback_app_id = ""
    dep_id_set = set(dep_ids)
    for item_id in [*all_item_ids, *dep_ids]:
        info = details_map.get(item_id, {})
        item_app = str(info.get("consumer_app_id") or "").strip()
        if item_app == "0":
            item_app = ""
        if not fallback_app_id and item_app:
            fallback_app_id = item_app

        title = str(info.get("title") or "").strip() or f"Workshop Item {item_id}"
        file_size = _safe_int(info.get("file_size"), 0)
        time_updated = _safe_int(info.get("time_updated"), 0)
        items.append(
            WorkshopItem(
                item_id=item_id,
                title=title,
                app_id=item_app or root_app_id,
                file_size=file_size,
                time_updated=time_updated,
                is_dependency=(item_id in dep_id_set),
            )
        )

    resolved_app_id = root_app_id or fallback_app_id
    if not resolved_app_id:
        raise RuntimeError(
            "Could not determine Steam App ID. The collection or item may be private or deleted."
        )

    for item in items:
        if not item.app_id:
            item.app_id = resolved_app_id

    if len(source_ids) == 1:
        collection_title = (
            str(root_info.get("title") or "").strip()
            or f"Workshop {'Collection' if any_collection else 'Item'} {primary_id}"
        )
    else:
        collection_title = f"Custom Batch ({len(items)} mods)"

    return CollectionResult(
        source_id=primary_id,
        title=collection_title,
        app_id=resolved_app_id,
        is_collection=any_collection or len(items) > 1,
        items=items,
    )


def resolve_share_code_data(
    decoded: dict,
    progress_cb: Callable[[str], None] | None = None,
    api_key: str = "",
    include_dependencies: bool = False,
) -> CollectionResult:
    """Resolve a decoded WSYNC1 share-code dict into a full CollectionResult via Steam API."""
    ordered_ids = [str(x).strip() for x in (decoded.get("ids") or []) if str(x).strip().isdigit()]
    if not ordered_ids:
        raise ValueError("Share code contains no valid mod IDs.")

    if progress_cb:
        progress_cb(f"Resolving shared modpack ({len(ordered_ids)} mods)...")

    dep_ids: list[str] = []
    seen = set(ordered_ids)
    if include_dependencies:
        deps_map = fetch_workshop_dependencies(
            ordered_ids, api_key=api_key, progress_cb=progress_cb
        )
        for req_list in deps_map.values():
            for dep_id in req_list:
                if dep_id not in seen:
                    seen.add(dep_id)
                    dep_ids.append(dep_id)

    ids_to_fetch = list(dict.fromkeys([*ordered_ids, *dep_ids]))
    details_map = fetch_item_details(ids_to_fetch, progress_cb=progress_cb)

    declared_app = str(decoded.get("a") or "").strip()
    if declared_app == "0":
        declared_app = ""

    items: list[WorkshopItem] = []
    fallback_app = declared_app
    dep_set = set(dep_ids)
    for item_id in [*ordered_ids, *dep_ids]:
        info = details_map.get(item_id, {})
        item_app = str(info.get("consumer_app_id") or "").strip()
        if item_app == "0":
            item_app = ""
        if not fallback_app and item_app:
            fallback_app = item_app

        title = str(info.get("title") or "").strip() or f"Workshop Item {item_id}"
        file_size = _safe_int(info.get("file_size"), 0)
        time_updated = _safe_int(info.get("time_updated"), 0)
        items.append(
            WorkshopItem(
                item_id=item_id,
                title=title,
                app_id=item_app or declared_app,
                file_size=file_size,
                time_updated=time_updated,
                is_dependency=(item_id in dep_set),
            )
        )

    resolved_app = declared_app or fallback_app
    if not resolved_app:
        raise RuntimeError(
            "Could not determine Steam App ID for this shared modpack."
        )
    for item in items:
        if not item.app_id:
            item.app_id = resolved_app

    pack_title = str(decoded.get("n") or "").strip() or f"Shared Modpack ({len(items)} mods)"
    source_id = str(decoded.get("src") or "").strip() or f"share-{ordered_ids[0]}"
    return CollectionResult(
        source_id=source_id,
        title=pack_title,
        app_id=resolved_app,
        is_collection=True,
        items=items,
    )


_TAG_BRACKET_RE = re.compile(
    r"""
    (?:\s*[\[\(]\s*
        (?:
            b(?:uild)?\s*\d+(?:\.\d+)*(?:\s*[/,&+-]\s*(?:b(?:uild)?\s*)?\d+(?:\.\d+)*)*
            | \d+\.\d+(?:\.\d+)*
            | v\d+(?:\.\d+)*[a-z]?
            | updated(?:\s+for\s+[^\]\)]+)?
            | wip | mp | sp | coop | beta | alpha | legacy | fixed | patch | hotfix
            | \d{4}
        )
    \s*[\]\)]\s*)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def clean_mod_title(title: str) -> str:
    """Strip noisy version/build tags like '[B42]' or '(Build 41/42)' from mod titles."""
    raw = (title or "").strip()
    if not raw:
        return ""
    cleaned = _TAG_BRACKET_RE.sub(" ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.strip(" -:|")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if sum(1 for ch in cleaned if ch.isalnum()) < 2:
        return raw
    return cleaned


def format_bytes(num_bytes: int) -> str:
    """Format byte counts into human-readable units."""
    if num_bytes <= 0:
        return "—"
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(num_bytes)
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def format_speed(bytes_per_sec: float) -> str:
    """Format transfer speed in bytes/sec into a clean human-readable rate."""
    if bytes_per_sec <= 0:
        return "0.0 MB/s"
    if bytes_per_sec < 1024.0:
        return f"{int(bytes_per_sec)} B/s"
    if bytes_per_sec < 1024.0 * 1024.0:
        return f"{bytes_per_sec / 1024.0:.0f} KB/s"
    return f"{bytes_per_sec / (1024.0 * 1024.0):.1f} MB/s"
