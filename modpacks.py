"""Custom modpack builder, local storage, Discord share codes, and .syncpack I/O."""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
import datetime as _dt
import json
from pathlib import Path
import re
import zlib

from steam_api import CollectionResult, WorkshopItem

SYNC_CODE_PREFIX = "WSYNC1:"
SYNCPACK_FORMAT = "workshopsync.syncpack.v1"
_MAX_DECOMPRESSED_BYTES = 2 * 1024 * 1024

_SHARE_CODE_RE = re.compile(r"WSYNC1:[A-Za-z0-9_-]+")


@dataclass
class CustomModpack:
    """User-customized Steam Workshop modpack with metadata and ordered items."""

    pack_id: str
    title: str
    app_id: str
    author: str = ""
    notes: str = ""
    source_id: str = ""
    updated_at: str = ""
    items: list[WorkshopItem] = field(default_factory=list)

    def to_collection_result(self) -> CollectionResult:
        """Convert this custom pack into a CollectionResult for the main queue UI."""
        cloned = [
            WorkshopItem(
                item_id=str(it.item_id),
                title=it.title or f"Workshop Item {it.item_id}",
                app_id=str(it.app_id or self.app_id),
                file_size=int(it.file_size or 0),
                time_updated=int(it.time_updated or 0),
                status="Queued",
                is_dependency=bool(it.is_dependency),
            )
            for it in self.items
            if str(it.item_id).isdigit()
        ]
        return CollectionResult(
            source_id=self.source_id or self.pack_id,
            title=self.title or "Custom Modpack",
            app_id=str(self.app_id or ""),
            is_collection=True,
            items=cloned,
        )


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def make_pack_id(title: str) -> str:
    """Create a stable URL/file-safe identifier slug from a pack title."""
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    slug = slug[:36] or "custom-pack"
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%H%M%S")
    return f"{slug}-{stamp}"


def extract_share_code(text: str) -> str | None:
    """Find a WSYNC1:... share code anywhere inside pasted text (Discord, chat, etc.)."""
    if not text:
        return None
    match = _SHARE_CODE_RE.search(text.strip())
    return match.group(0) if match else None


def is_share_code(text: str) -> bool:
    """Return True if the text contains a WSYNC1:... share code."""
    return extract_share_code(text) is not None


def _normalize_ids(item_ids: list[str | int]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in item_ids:
        val = str(raw).strip()
        if val.isdigit() and val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


def encode_share_code(
    title: str,
    app_id: str,
    item_ids: list[str | int],
    *,
    author: str = "",
    notes: str = "",
    source_id: str = "",
) -> str:
    """Compress modpack metadata and ordered numeric IDs into a Discord-friendly WSYNC1: code."""
    cleaned_ids = _normalize_ids(item_ids)
    if not cleaned_ids:
        raise ValueError("Cannot create a share code with 0 mod IDs.")

    payload: dict[str, object] = {
        "v": 1,
        "n": (title or "Custom Modpack").strip()[:80],
        "a": str(app_id or "").strip(),
        "ids": [int(i) for i in cleaned_ids],
    }
    if author.strip():
        payload["by"] = author.strip()[:48]
    if notes.strip():
        payload["note"] = notes.strip()[:240]
    if source_id and str(source_id).strip().isdigit():
        payload["src"] = str(source_id).strip()

    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = zlib.compress(raw_json, level=9)
    token = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
    return f"{SYNC_CODE_PREFIX}{token}"


def decode_share_code(text: str) -> dict:
    """Decode and strictly validate a WSYNC1:... share code into normalized pack metadata."""
    token_full = extract_share_code(text)
    if not token_full:
        raise ValueError("No WSYNC1 share code found in text.")

    token = token_full[len(SYNC_CODE_PREFIX):]
    padding = "=" * (-len(token) % 4)
    try:
        compressed = base64.urlsafe_b64decode(token + padding)
    except Exception as exc:
        raise ValueError(f"Invalid share code encoding: {exc}") from exc

    decomp = zlib.decompressobj()
    try:
        raw_json = decomp.decompress(compressed, _MAX_DECOMPRESSED_BYTES)
        if decomp.unconsumed_tail:
            raise ValueError("Share code exceeds maximum allowed size.")
        data = json.loads(raw_json.decode("utf-8"))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Corrupt share code payload: {exc}") from exc

    if not isinstance(data, dict) or data.get("v") != 1:
        raise ValueError("Unsupported or invalid share code version.")

    raw_ids = data.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError("Share code does not contain any mod IDs.")

    ids = _normalize_ids(raw_ids)
    if not ids:
        raise ValueError("Share code contains no valid numeric Steam Workshop IDs.")

    return {
        "v": 1,
        "n": str(data.get("n") or "Shared Modpack").strip()[:80],
        "a": str(data.get("a") or "").strip(),
        "ids": ids,
        "by": str(data.get("by") or "").strip()[:48],
        "note": str(data.get("note") or "").strip()[:240],
        "src": str(data.get("src") or "").strip(),
    }


def export_syncpack(pack: CustomModpack, dest_path: Path) -> Path:
    """Write a complete .syncpack JSON file preserving titles, sizes, timestamps, and order."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "format": SYNCPACK_FORMAT,
        "exported_at": _now_iso(),
        "pack_id": pack.pack_id or make_pack_id(pack.title),
        "title": (pack.title or "Custom Modpack").strip(),
        "app_id": str(pack.app_id or "").strip(),
        "author": (pack.author or "").strip(),
        "notes": (pack.notes or "").strip(),
        "source_id": str(pack.source_id or "").strip(),
        "items": [
            {
                "item_id": str(it.item_id),
                "title": it.title or f"Workshop Item {it.item_id}",
                "app_id": str(it.app_id or pack.app_id or ""),
                "file_size": int(it.file_size or 0),
                "time_updated": int(it.time_updated or 0),
                "is_dependency": bool(it.is_dependency),
            }
            for it in pack.items
            if str(it.item_id).isdigit()
        ],
    }
    dest.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return dest


def import_syncpack(file_path: Path) -> CustomModpack:
    """Read and validate a .syncpack JSON file into a CustomModpack."""
    src = Path(file_path)
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Could not read .syncpack file: {exc}") from exc

    if not isinstance(data, dict) or data.get("format") != SYNCPACK_FORMAT:
        raise ValueError("Not a valid WorkshopSync .syncpack file.")

    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise ValueError(".syncpack file is missing an items list.")

    seen: set[str] = set()
    items: list[WorkshopItem] = []
    pack_app = str(data.get("app_id") or "").strip()
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        item_id = str(entry.get("item_id") or "").strip()
        if not item_id.isdigit() or item_id in seen:
            continue
        seen.add(item_id)
        item_app = str(entry.get("app_id") or pack_app or "").strip()
        if not pack_app and item_app:
            pack_app = item_app
        items.append(
            WorkshopItem(
                item_id=item_id,
                title=str(entry.get("title") or f"Workshop Item {item_id}"),
                app_id=item_app,
                file_size=max(0, int(entry.get("file_size") or 0)),
                time_updated=max(0, int(entry.get("time_updated") or 0)),
                status="Queued",
                is_dependency=bool(entry.get("is_dependency", False)),
            )
        )

    title = str(data.get("title") or src.stem or "Imported Modpack").strip()
    return CustomModpack(
        pack_id=str(data.get("pack_id") or make_pack_id(title)),
        title=title,
        app_id=pack_app,
        author=str(data.get("author") or "").strip(),
        notes=str(data.get("notes") or "").strip(),
        source_id=str(data.get("source_id") or "").strip(),
        updated_at=str(data.get("exported_at") or _now_iso()),
        items=items,
    )


def _packs_file(data_dir: Path) -> Path:
    return Path(data_dir) / "custom_packs.json"


def load_saved_packs(data_dir: Path) -> list[CustomModpack]:
    """Load saved custom modpacks from custom_packs.json in data_dir."""
    path = _packs_file(data_dir)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []

    packs: list[CustomModpack] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        pack_app = str(entry.get("app_id") or "").strip()
        items: list[WorkshopItem] = []
        seen: set[str] = set()
        for it in entry.get("items") or []:
            if not isinstance(it, dict):
                continue
            iid = str(it.get("item_id") or "").strip()
            if not iid.isdigit() or iid in seen:
                continue
            seen.add(iid)
            items.append(
                WorkshopItem(
                    item_id=iid,
                    title=str(it.get("title") or f"Workshop Item {iid}"),
                    app_id=str(it.get("app_id") or pack_app or ""),
                    file_size=max(0, int(it.get("file_size") or 0)),
                    time_updated=max(0, int(it.get("time_updated") or 0)),
                    status="Queued",
                    is_dependency=bool(it.get("is_dependency", False)),
                )
            )
        title = str(entry.get("title") or "Custom Modpack").strip()
        packs.append(
            CustomModpack(
                pack_id=str(entry.get("pack_id") or make_pack_id(title)),
                title=title,
                app_id=pack_app,
                author=str(entry.get("author") or "").strip(),
                notes=str(entry.get("notes") or "").strip(),
                source_id=str(entry.get("source_id") or "").strip(),
                updated_at=str(entry.get("updated_at") or ""),
                items=items,
            )
        )
    return packs


def _write_saved_packs(data_dir: Path, packs: list[CustomModpack]) -> None:
    path = _packs_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = []
    for p in packs:
        d = asdict(p)
        serialized.append(d)
    path.write_text(json.dumps(serialized, indent=2, ensure_ascii=False), encoding="utf-8")


def save_custom_pack(data_dir: Path, pack: CustomModpack) -> list[CustomModpack]:
    """Insert or update a CustomModpack in custom_packs.json (most-recent first)."""
    if not pack.pack_id:
        pack.pack_id = make_pack_id(pack.title)
    pack.updated_at = _now_iso()

    packs = load_saved_packs(data_dir)
    filtered = [p for p in packs if p.pack_id != pack.pack_id]
    updated = [pack] + filtered
    updated = updated[:40]
    _write_saved_packs(data_dir, updated)
    return updated


def delete_saved_pack(data_dir: Path, pack_id: str) -> list[CustomModpack]:
    """Delete a saved custom modpack by pack_id and persist the remaining list."""
    packs = [p for p in load_saved_packs(data_dir) if p.pack_id != pack_id]
    _write_saved_packs(data_dir, packs)
    return packs
