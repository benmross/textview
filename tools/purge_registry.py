"""The record of attachments the owner deliberately deleted.

`tools/purge_media.py` removes an attachment's bytes from every TextView
database, derivative cache and source store it can reach. This module holds
the parts that every importer must also honour, so that an hourly sync or a
full rebuild never brings deleted content back:

- `purged-media.json` (the registry) lists each deleted attachment by content
  hash, the source encodings it was seen under, and a rebuild-stable identity
  for each message part that carried it. It holds hashes and part metadata,
  never the bytes, and is not disposable: without it a later sync from a
  device that still has the file would restore it.
- `purged_parts` and `media_purges` are the in-database form of the same
  facts, so the viewer can omit a deleted part instead of showing it as an
  unavailable attachment.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_purges (
  content_sha256 TEXT PRIMARY KEY,
  byte_size INTEGER,
  purged_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS purged_parts (
  part_id INTEGER PRIMARY KEY REFERENCES message_parts(id) ON DELETE CASCADE,
  content_sha256 TEXT NOT NULL,
  purged_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS purged_parts_hash_idx ON purged_parts(content_sha256);
"""


def registry_path() -> Path:
    return Path(os.environ.get("TEXTVIEW_PURGE_REGISTRY") or ROOT / "purged-media.json")


def load_registry(path: Path | None = None) -> dict:
    path = path or registry_path()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "media": {}, "mac_paths": []}
    value.setdefault("version", 1)
    value.setdefault("media", {})
    value.setdefault("mac_paths", [])
    return value


def rsync_literal(path: str) -> str:
    """Escape rsync's wildcard characters so a filename matches only itself."""
    return "".join("\\" + char if char in "\\[]*?" else char for char in path)


def save_registry(registry: dict, path: Path | None = None) -> None:
    path = path or registry_path()
    registry["mac_paths"] = sorted(set(registry.get("mac_paths", [])))
    fd, temporary = tempfile.mkstemp(prefix=".purged-media.", dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(registry, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    # One rsync exclude list per mirrored Mac folder, anchored at its root,
    # so the hourly sync never downloads a deleted attachment again.
    for tree in ("Attachments", "StickerCache"):
        prefix = tree + "/"
        lines = "".join(
            "/" + rsync_literal(item[len(prefix):]) + "\n"
            for item in registry["mac_paths"] if item.startswith(prefix)
        )
        path.with_name(f"purged-rsync-excludes-{tree}.txt").write_text(lines, encoding="utf-8")


def purged_hashes(registry: dict | None = None) -> set[str]:
    """Every content and encoded hash an importer must refuse to store."""
    registry = registry if registry is not None else load_registry()
    hashes: set[str] = set()
    for content_hash, entry in registry.get("media", {}).items():
        hashes.add(content_hash)
        hashes.update(entry.get("encoded_sha256", []))
    return hashes


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


def purged_part_ids(db: sqlite3.Connection) -> set[int]:
    exists = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='purged_parts'"
    ).fetchone()
    if not exists:
        return set()
    return {row[0] for row in db.execute("SELECT part_id FROM purged_parts")}
