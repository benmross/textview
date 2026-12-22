#!/usr/bin/env python3
"""Permanently delete attachments from TextView and every store it reads.

The viewer queues a deletion by content hash in `purge-queue.db`. This tool
processes that queue under the same writer lock as the hourly sync and removes
every byte-identical copy it can reach:

1. TextView databases: the live `messages.db` and any rollback or rebuild
   copy (`secure_delete` zeroes the freed pages, and the free list is scrubbed
   so no earlier page image survives inside the file);
2. browser derivatives: thumbnails, previews, audio and sticker conversions;
3. the original source archive: attachment trees, the iPhone backup, base64
   payloads inside SMS Backup & Restore XML, and BlueBubbles container blobs;
4. the local mirror of the Mac's attachment folders, with an rsync exclude so
   the hourly sync does not download the file again;
5. optionally, byte-identical files anywhere else under the sweep roots.
   Files inside a photo library that keeps its own database (Immich marks its
   folders with `.immich`) are reported, not deleted, because removing them
   behind the library's back would corrupt it.

Bytes of deleted files are overwritten before unlinking. Copies on other
devices (the phone, the Mac, cloud services) are outside this machine and are
listed in the report as places to delete by hand.

The deleted hashes and their part identities are written to
`purged-media.json` first, so importers refuse to restore them even if a run
is interrupted. `reapply` repeats the database step on a freshly rebuilt
database.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import datetime as dt
import fcntl
import glob
import hashlib
import json
import mmap
import os
import sqlite3
import struct
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import purge_registry  # noqa: E402
import source_archive  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
QUEUE = Path(os.environ.get("TEXTVIEW_PURGE_QUEUE") or ROOT / "purge-queue.db")
LOCK = ROOT / ".writer.lock"
WORK = ROOT / "imessage-import"
DATA = ROOT / "data"
LIVE_DATABASE = Path(os.environ.get("TEXTVIEW_DATABASE") or ROOT / "messages.db")
LIVE_INDEX = Path(os.environ.get("TEXTVIEW_INDEX") or ROOT / "textview-index.db")
DERIVATIVES = (("thumbnails", ".webp"), ("previews", ".webp"),
               ("stickers", ".webp"), ("audio", ".webm"))
MIRROR_TREES = ("Attachments", "StickerCache")
DEFAULT_DATABASE_COPIES = (
    str(ROOT / "messages*.db*"),
    "/mnt/Backups/textview-rollback/messages.db*",
    "/mnt/Backups/messages.db*",
)
DEFAULT_SWEEP_ROOTS = tuple(
    os.environ.get("TEXTVIEW_SWEEP_ROOTS", "").split(os.pathsep)
    if os.environ.get("TEXTVIEW_SWEEP_ROOTS") else ("/mnt", str(Path.home())))
SWEEP_PRUNE_NAMES = (".git", "node_modules", "__pycache__", ".venv")
OUTSIDE_THIS_MACHINE = (
    "The phone's Messages app (with Messages in iCloud, deleting there also "
    "removes it from the Mac and iCloud)",
    "Any Android phone or SMS Backup & Restore copy uploaded to cloud storage",
    "Cloud photo services the phone backs up to",
)

QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  id INTEGER PRIMARY KEY,
  content_sha256 TEXT NOT NULL UNIQUE,
  byte_size INTEGER,
  requested_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','running','done','failed')),
  phase TEXT,
  started_at TEXT,
  finished_at TEXT,
  error TEXT,
  report_json TEXT
);
"""


def now() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()


def log(message: str) -> None:
    print(f"[{dt.datetime.now():%F %T}] {message}", flush=True)


def sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def overwrite_and_unlink(path: Path) -> None:
    """Zero a file's bytes in place, then remove it."""
    size = path.stat().st_size
    with path.open("r+b") as stream:
        zeros = bytes(min(size, 8 * 1024 * 1024))
        remaining = size
        while remaining:
            step = min(remaining, len(zeros))
            stream.write(zeros[:step])
            remaining -= step
        stream.flush()
        os.fsync(stream.fileno())
    path.unlink()


class Targets:
    """Content hashes to delete, with the sizes used to skip non-candidates."""

    def __init__(self, entries: dict[str, dict]):
        self.entries = entries
        self.content = set(entries)
        self.encoded = {
            encoded for entry in entries.values()
            for encoded in entry.get("encoded_sha256", [])
        }
        self.sizes = {
            int(entry["byte_size"]) for entry in entries.values()
            if entry.get("byte_size")
        }

    def __bool__(self) -> bool:
        return bool(self.content)

    def file_matches(self, path: Path, size: int | None = None) -> str | None:
        size = path.stat().st_size if size is None else size
        if size not in self.sizes:
            return None
        digest = sha256_path(path)
        return digest if digest in self.content else None

    def bytes_match(self, data: bytes) -> str | None:
        if len(data) not in self.sizes:
            return None
        digest = hashlib.sha256(data).hexdigest()
        return digest if digest in self.content else None


@contextlib.contextmanager
def writer_lock():
    LOCK.touch(exist_ok=True)
    with LOCK.open("r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# ---------------------------------------------------------------- databases

def is_textview_database(path: Path) -> bool:
    if not path.is_file() or path.name.endswith(("-wal", "-shm", "-journal")):
        return False
    with path.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\x00":
            return False
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            names = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:
        return False
    return {"media", "message_parts", "messages"} <= names


def database_copies(extra: list[str]) -> list[Path]:
    patterns = list(DEFAULT_DATABASE_COPIES)
    env = os.environ.get("TEXTVIEW_DATABASE_COPIES")
    if env:
        patterns.extend(env.split(os.pathsep))
    patterns.extend(extra)
    found: list[Path] = []
    for pattern in patterns:
        for name in sorted(glob.glob(pattern)):
            path = Path(name).resolve()
            if path != LIVE_DATABASE.resolve() and path not in found and is_textview_database(path):
                found.append(path)
    return found


def collect_identities(db: sqlite3.Connection, targets: Targets) -> None:
    """Record each target's encodings and rebuild-stable part identities."""
    for content_hash, entry in targets.entries.items():
        row = db.execute(
            "SELECT id,encoded_sha256,byte_size FROM media WHERE content_sha256=?",
            (content_hash,),
        ).fetchone()
        if not row:
            continue
        media_id, encoded, size = row
        entry.setdefault("byte_size", size)
        encodings = set(entry.get("encoded_sha256", []))
        encodings.add(encoded)
        entry["encoded_sha256"] = sorted(encodings)
        parts = {json.dumps(item, sort_keys=True) for item in entry.get("parts", [])}
        for dedup_key, filename, content_type, location in db.execute(
            """SELECT m.dedup_key,p.filename,p.content_type,p.content_location
               FROM message_parts p JOIN messages m ON m.id=p.message_id
               WHERE p.media_id=?""",
            (media_id,),
        ):
            parts.add(json.dumps({
                "dedup_key": dedup_key, "filename": filename,
                "content_type": content_type, "content_location": location,
            }, sort_keys=True))
        entry["parts"] = [json.loads(item) for item in sorted(parts)]


BATCH_BYTES = 256 * 1024 * 1024


def scrub_free_pages(db: sqlite3.Connection) -> int:
    """Overwrite every free page with zeros so no deleted page image survives.

    Free pages are claimed by zero-filled rows, then released again under
    secure_delete. Work proceeds in bounded steps with a checkpoint between
    them so the WAL never grows by more than one step.
    """
    free = db.execute("PRAGMA freelist_count").fetchone()[0]
    if not free:
        return 0
    page = db.execute("PRAGMA page_size").fetchone()[0]
    remaining = free * page
    db.execute("CREATE TABLE IF NOT EXISTS textview_scrub(b BLOB)")
    db.commit()
    while remaining > 0:
        step = min(remaining, BATCH_BYTES)
        db.execute("INSERT INTO textview_scrub VALUES(zeroblob(?))", (step,))
        db.commit()
        checkpoint(db)
        remaining -= step
    for (rowid,) in db.execute("SELECT rowid FROM textview_scrub").fetchall():
        db.execute("DELETE FROM textview_scrub WHERE rowid=?", (rowid,))
        db.commit()
        checkpoint(db)
    db.execute("DROP TABLE textview_scrub")
    db.commit()
    return free


def checkpoint(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        return
    for _ in range(30):
        busy, _log, _checkpointed = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not busy:
            return
        time.sleep(2)
    raise RuntimeError("could not checkpoint the WAL; a reader held it for a minute")


def purge_database(path: Path, targets: Targets, stamp: str) -> dict:
    db = sqlite3.connect(path, timeout=120)
    try:
        db.execute("PRAGMA busy_timeout=120000")
        db.execute("PRAGMA secure_delete=ON")
        purge_registry.ensure_schema(db)
        db.execute("CREATE TEMP TABLE IF NOT EXISTS t_hash(h TEXT PRIMARY KEY)")
        db.execute("DELETE FROM t_hash")
        db.executemany("INSERT INTO t_hash VALUES(?)", [(h,) for h in targets.content])
        db.execute("CREATE TEMP TABLE IF NOT EXISTS t_media(id INTEGER PRIMARY KEY, h TEXT)")
        db.execute("DELETE FROM t_media")
        db.execute("INSERT INTO t_media SELECT id,content_sha256 FROM media "
                   "WHERE content_sha256 IN (SELECT h FROM t_hash)")
        db.execute("CREATE TEMP TABLE IF NOT EXISTS t_part(id INTEGER PRIMARY KEY, "
                   "message_id INTEGER, h TEXT)")
        db.execute("DELETE FROM t_part")
        db.execute("INSERT OR IGNORE INTO t_part SELECT p.id,p.message_id,t.h FROM message_parts p "
                   "JOIN t_media t ON t.id=p.media_id")
        # A rebuilt database cannot hold the bytes any more, but its parts
        # still describe them. Match those by rebuild-stable identity.
        for content_hash, entry in targets.entries.items():
            for part in entry.get("parts", []):
                db.execute(
                    """INSERT OR IGNORE INTO t_part
                       SELECT p.id,p.message_id,? FROM message_parts p
                       JOIN messages m ON m.id=p.message_id
                       WHERE m.dedup_key=? AND p.media_id IS NULL
                         AND ifnull(p.filename,'')=ifnull(?,'')
                         AND ifnull(p.content_type,'')=ifnull(?,'')""",
                    (content_hash, part.get("dedup_key"), part.get("filename"),
                     part.get("content_type")),
                )
        counts = {
            "media_rows": db.execute("SELECT count(*) FROM t_media").fetchone()[0],
            "bytes": db.execute("SELECT coalesce(sum(byte_size),0) FROM media "
                                "WHERE id IN (SELECT id FROM t_media)").fetchone()[0],
            "parts": db.execute("SELECT count(*) FROM t_part").fetchone()[0],
        }
        db.execute("INSERT OR IGNORE INTO purged_parts(part_id,content_sha256,purged_at) "
                   "SELECT id,h,? FROM t_part", (stamp,))
        db.execute("UPDATE message_parts SET media_id=NULL WHERE id IN (SELECT id FROM t_part)")
        db.execute("UPDATE source_parts SET media_id=NULL WHERE media_id IN (SELECT id FROM t_media)")
        has_stickers = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sticker_events'"
        ).fetchone()
        if has_stickers:
            db.execute("DELETE FROM sticker_events WHERE media_id IN (SELECT id FROM t_media) "
                       "OR part_id IN (SELECT id FROM t_part)")
        db.commit()
        # Bytes leave in bounded batches, each checkpointed, so deleting
        # gigabytes of video never needs gigabytes of free space for the WAL.
        checkpoint(db)
        batch, batch_bytes = [], 0
        for media_id, size in db.execute(
            "SELECT id,byte_size FROM media WHERE id IN (SELECT id FROM t_media)"
        ).fetchall():
            batch.append((media_id,))
            batch_bytes += size or 0
            if batch_bytes >= BATCH_BYTES:
                db.executemany("DELETE FROM media WHERE id=?", batch)
                db.commit()
                checkpoint(db)
                batch, batch_bytes = [], 0
        db.executemany("DELETE FROM media WHERE id=?", batch)
        for content_hash, entry in targets.entries.items():
            db.execute("INSERT OR IGNORE INTO media_purges(content_sha256,byte_size,purged_at) "
                       "VALUES(?,?,?)", (content_hash, entry.get("byte_size"), stamp))
        # A message whose only content was a deleted attachment becomes a
        # hidden source record, not an empty bubble.
        counts["messages_hidden"] = db.execute(
            """UPDATE messages SET status='hidden'
               WHERE id IN (SELECT message_id FROM t_part)
                 AND coalesce(status,'')!='hidden'
                 AND trim(coalesce(body,''))='' AND trim(coalesce(subject,''))=''
                 AND NOT EXISTS (
                   SELECT 1 FROM message_parts p WHERE p.message_id=messages.id
                     AND p.id NOT IN (SELECT part_id FROM purged_parts)
                     AND (p.media_id IS NOT NULL
                       OR trim(coalesce(p.text_content,''))!=''
                       OR (trim(coalesce(p.filename,''))!=''
                         AND lower(coalesce(p.content_type,''))
                             NOT IN ('application/smil','text/smil'))))"""
        ).rowcount
        db.commit()
        counts["free_pages_scrubbed"] = scrub_free_pages(db)
        checkpoint(db)
        return counts
    finally:
        db.close()


def update_source_hashes(paths: list[Path], changed: dict[str, tuple[int, str]]) -> None:
    """Keep each database's record of a rewritten source file accurate."""
    if not changed:
        return
    for path in paths:
        with contextlib.closing(sqlite3.connect(path, timeout=120)) as db:
            for filename, (size, digest) in changed.items():
                db.execute("UPDATE backups SET file_size=?,file_sha256=? WHERE filename=?",
                           (size, digest, filename))
            db.commit()


# ---------------------------------------------------------- derived files

def purge_derivatives(targets: Targets) -> int:
    removed = 0
    lock_path = DATA / ".derivatives.lock"
    if not DATA.is_dir():
        return 0
    lock_path.touch(exist_ok=True)
    with lock_path.open("r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        for content_hash in targets.content:
            for directory, suffix in DERIVATIVES:
                path = DATA / directory / f"{content_hash}{suffix}"
                if path.is_file():
                    overwrite_and_unlink(path)
                    removed += 1
    return removed


def scrub_mirror(targets: Targets, registry: dict, work: Path = WORK) -> list[str]:
    """Delete targets from the local Mac mirror and stop rsync restoring them."""
    removed = []
    for tree in MIRROR_TREES:
        root = work / tree
        if not root.is_dir():
            continue
        for directory, _dirs, files in os.walk(root):
            for name in files:
                path = Path(directory) / name
                try:
                    if path.is_symlink() or not targets.file_matches(path):
                        continue
                except OSError:
                    continue
                relative = path.relative_to(root).as_posix()
                overwrite_and_unlink(path)
                registry["mac_paths"].append(f"{tree}/{relative}")
                removed.append(f"{tree}/{relative}")
    return removed


# ------------------------------------------------------------ source files

def b64_decoded_length(mm, start: int, end: int) -> int:
    length = end - start
    pad = (1 if length and mm[end - 1] == ord("=") else 0) + (
        1 if length > 1 and mm[end - 2] == ord("=") else 0)
    return length * 3 // 4 - pad


def rewrite_without(path: Path, spans: list[tuple[int, int]], replacement=None) -> tuple[int, str]:
    """Write `path` with each span replaced, overwrite the old bytes, swap in."""
    pending = path.with_name(path.name + ".purging")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source, pending.open("wb") as output:
        position = 0
        for start, end in spans:
            source.seek(position)
            remaining = start - position
            while remaining:
                chunk = source.read(min(remaining, 64 * 1024 * 1024))
                if not chunk:
                    raise RuntimeError(f"{path} ended early while rewriting")
                output.write(chunk)
                digest.update(chunk)
                size += len(chunk)
                remaining -= len(chunk)
            if replacement:
                filler = replacement(start, end)
                output.write(filler)
                digest.update(filler)
                size += len(filler)
            position = end
        source.seek(position)
        for chunk in iter(lambda: source.read(64 * 1024 * 1024), b""):
            output.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        output.flush()
        os.fsync(output.fileno())
    # Zero the removed spans in the original before it is replaced, so its
    # freed disk blocks do not keep the attachment.
    with path.open("r+b") as original:
        for start, end in spans:
            original.seek(start)
            remaining = end - start
            while remaining:
                step = min(remaining, 8 * 1024 * 1024)
                original.write(b"A" * step)
                remaining -= step
        original.flush()
        os.fsync(original.fileno())
    os.replace(pending, path)
    return size, digest.hexdigest()


def purge_xml(path: Path, targets: Targets) -> dict | None:
    """Empty every SMS Backup & Restore part whose payload is a target."""
    spans: list[tuple[int, int]] = []
    encodings: dict[str, set[str]] = {}
    marker = b' data="'
    with path.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        position = 0
        while True:
            found = mm.find(marker, position)
            if found < 0:
                break
            start = found + len(marker)
            end = mm.find(b'"', start)
            if end < 0:
                break
            position = end + 1
            if end - start < 8 or b64_decoded_length(mm, start, end) not in targets.sizes:
                continue
            encoded = mm[start:end]
            encoded_hash = hashlib.sha256(encoded).hexdigest()
            content_hash = None
            try:
                content_hash = targets.bytes_match(base64.b64decode(encoded, validate=False))
            except (binascii.Error, ValueError):
                pass
            if content_hash is None and encoded_hash in targets.encoded:
                content_hash = next(h for h, e in targets.entries.items()
                                    if encoded_hash in e.get("encoded_sha256", []))
            if content_hash:
                spans.append((start, end))
                encodings.setdefault(content_hash, set()).add(encoded_hash)
    if not spans:
        return None
    size, digest = rewrite_without(path, spans)
    return {"payloads": len(spans), "size": size, "sha256": digest,
            "encodings": {k: sorted(v) for k, v in encodings.items()}}


def purge_bluebubbles(path: Path, targets: Targets) -> dict | None:
    """Replace matching container blobs with empty ones, keeping blob indexes."""
    spans: list[tuple[int, int]] = []
    with path.open("rb") as stream:
        header = stream.read(4)
        if len(header) != 4:
            return None
        stream.seek(4 + struct.unpack(">I", header)[0])
        while True:
            offset = stream.tell()
            length_bytes = stream.read(4)
            if len(length_bytes) < 4:
                break
            length = struct.unpack(">I", length_bytes)[0]
            if length in targets.sizes:
                if targets.bytes_match(stream.read(length)):
                    spans.append((offset, offset + 4 + length))
                    continue
                stream.seek(offset + 4 + length)
            else:
                stream.seek(length, os.SEEK_CUR)
    if not spans:
        return None
    size, digest = rewrite_without(path, spans, replacement=lambda _s, _e: b"\x00\x00\x00\x00")
    return {"blobs": len(spans), "size": size, "sha256": digest}


def purge_source_archive(archive: Path, targets: Targets, registry: dict) -> tuple[dict, dict]:
    source_archive.require_archive(archive)
    report = {"files_deleted": [], "xml": {}, "bluebubbles": {}}
    changed: dict[str, tuple[int, str]] = {}
    cache = source_archive.load_checksum_cache(archive)
    primary = {relative for relative, _kind in source_archive.PRIMARY_SOURCES}
    for path in source_archive.data_files(archive):
        relative = path.relative_to(archive).as_posix()
        if relative in primary or path.is_symlink():
            continue
        try:
            if targets.file_matches(path):
                overwrite_and_unlink(path)
                cache.pop(relative, None)
                report["files_deleted"].append(relative)
        except OSError as error:
            report.setdefault("errors", []).append(f"{relative}: {error}")
    for relative, kind in source_archive.PRIMARY_SOURCES:
        path = archive / relative
        if not path.is_file():
            continue
        result = None
        if kind == "sms-backup-restore-xml":
            log(f"scanning {relative}")
            result = purge_xml(path, targets)
            if result:
                report["xml"][relative] = result["payloads"]
                for content_hash, encoded in result["encodings"].items():
                    entry = registry["media"].setdefault(content_hash, {})
                    entry["encoded_sha256"] = sorted(set(entry.get("encoded_sha256", [])) | set(encoded))
        elif kind == "bluebubbles-length-prefixed-container":
            log(f"scanning {relative}")
            result = purge_bluebubbles(path, targets)
            if result:
                report["bluebubbles"][relative] = result["blobs"]
        if result:
            stat = path.stat()
            cache[relative] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                               "sha256": result["sha256"]}
            changed[path.name] = (result["size"], result["sha256"])
    documentation = archive / "documentation"
    if documentation.is_dir():
        source_archive.atomic_text(
            documentation / ".checksum-cache.json",
            json.dumps(cache, indent=2, sort_keys=True) + "\n",
        )
    source_archive.refresh_metadata(archive, 2)
    return report, changed


# ------------------------------------------------------------------ sweep

def managed_library(path: Path, cache: dict[Path, bool]) -> bool:
    """True inside a library such as Immich that tracks files in its own DB."""
    for parent in path.parents:
        if parent in cache:
            return cache[parent]
        if (parent / ".immich").exists():
            cache[parent] = True
            return True
    cache[path.parent] = False
    return False


def sweep(targets: Targets, roots: list[str], skip: list[Path]) -> dict:
    report = {"deleted": [], "left_in_managed_library": [], "errors": []}
    sizes = sorted(targets.sizes)
    if not sizes:
        return report
    library_cache: dict[Path, bool] = {}
    for root in roots:
        if not Path(root).is_dir():
            continue
        for offset in range(0, len(sizes), 150):
            group = sizes[offset:offset + 150]
            command = ["find", root, "-xdev", "("]
            for index, name in enumerate(SWEEP_PRUNE_NAMES):
                command += (["-o"] if index else []) + ["-name", name]
            for path in skip:
                command += ["-o", "-path", str(path)]
            command += [")", "-prune", "-o", "-type", "f", "("]
            for index, size in enumerate(group):
                command += (["-o"] if index else []) + ["-size", f"{size}c"]
            command += [")", "-print0"]
            log(f"sweeping {root} for {len(group)} file size(s)")
            result = subprocess.run(command, capture_output=True, check=False)
            for raw in result.stdout.split(b"\0"):
                if not raw:
                    continue
                path = Path(os.fsdecode(raw))
                try:
                    if not targets.file_matches(path):
                        continue
                    if managed_library(path, library_cache):
                        report["left_in_managed_library"].append(str(path))
                        continue
                    overwrite_and_unlink(path)
                    report["deleted"].append(str(path))
                except OSError as error:
                    report["errors"].append(f"{path}: {error}")
    return report


# -------------------------------------------------------------- the index

def rebuild_index() -> None:
    staged = LIVE_INDEX.with_name("textview-index.pending.db")
    environment = dict(os.environ, TEXTVIEW_DATABASE=str(LIVE_DATABASE),
                       TEXTVIEW_INDEX=str(staged))
    subprocess.run([sys.executable, str(ROOT / "tools/build_app_index.py")],
                   env=environment, check=True)
    os.replace(staged, LIVE_INDEX)


# --------------------------------------------------------------- commands

def open_queue() -> sqlite3.Connection:
    db = sqlite3.connect(QUEUE, timeout=60)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(QUEUE_SCHEMA)
    db.row_factory = sqlite3.Row
    return db


def set_phase(queue: sqlite3.Connection, ids: list[int], phase: str) -> None:
    log(phase)
    queue.executemany("UPDATE requests SET phase=? WHERE id=?", [(phase, i) for i in ids])
    queue.commit()


def run(args) -> int:
    # Keep going until the queue is empty: a deletion requested while this
    # job is running cannot start a second copy of the systemd unit.
    while True:
        result = run_batch(args)
        if result is not None:
            return result


def run_batch(args) -> int | None:
    """Process one batch. Returns an exit status, or None to look again."""
    queue = open_queue()
    with writer_lock():
        rows = queue.execute(
            "SELECT * FROM requests WHERE status IN ('pending','failed','running') ORDER BY id"
        ).fetchall()
        if not rows:
            log("nothing queued")
            return 0
        ids = [row["id"] for row in rows]
        queue.executemany(
            "UPDATE requests SET status='running',started_at=?,error=NULL WHERE id=?",
            [(now(), i) for i in ids])
        queue.commit()
        phase = lambda text: set_phase(queue, ids, text)  # noqa: E731
        try:
            report, targets = purge(rows, args, phase)
        except Exception as error:  # recorded for the viewer, then reported
            fail_batch(queue, ids, error)
            return 1
    # The sweep only deletes files outside TextView, so it runs without the
    # writer lock and never delays the hourly sync.
    if args.sweep:
        try:
            phase("Looking for other copies on this machine's drives")
            skip = [Path(args.archive), ROOT]
            report["sweep"] = sweep(targets, args.sweep_root or list(DEFAULT_SWEEP_ROOTS), skip)
        except Exception as error:
            fail_batch(queue, ids, error)
            return 1
    text = json.dumps(report, sort_keys=True)
    queue.executemany(
        "UPDATE requests SET status='done',finished_at=?,phase=NULL,report_json=? WHERE id=?",
        [(now(), text, i) for i in ids])
    queue.commit()
    log(f"purged {len(ids)} attachment(s)")
    print(json.dumps(report, indent=2))
    return None


def fail_batch(queue: sqlite3.Connection, ids: list[int], error: Exception) -> None:
    queue.executemany(
        "UPDATE requests SET status='failed',finished_at=?,error=?,phase=NULL WHERE id=?",
        [(now(), f"{type(error).__name__}: {error}", i) for i in ids])
    queue.commit()
    traceback.print_exc()


def purge(rows, args, phase) -> dict:
    stamp = now()
    registry = purge_registry.load_registry()
    entries = {}
    for row in rows:
        entry = dict(registry["media"].get(row["content_sha256"], {}))
        if row["byte_size"]:
            entry.setdefault("byte_size", row["byte_size"])
        entry.setdefault("requested_at", row["requested_at"])
        entries[row["content_sha256"]] = entry
    targets = Targets(entries)
    copies = database_copies(args.database_copy)

    phase("Recording what is being deleted")
    with contextlib.closing(sqlite3.connect(f"file:{LIVE_DATABASE}?mode=ro", uri=True)) as db:
        collect_identities(db, targets)
    for path in copies:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            collect_identities(db, targets)
    for content_hash, entry in targets.entries.items():
        entry["purged_at"] = stamp
        registry["media"][content_hash] = entry
    purge_registry.save_registry(registry)
    targets = Targets(targets.entries)

    report: dict = {"purged_at": stamp, "attachments": len(targets.content)}
    phase("Removing it from TextView's database")
    report["databases"] = {str(LIVE_DATABASE): purge_database(LIVE_DATABASE, targets, stamp)}
    for path in copies:
        phase(f"Removing it from {path.name}")
        report["databases"][str(path)] = purge_database(path, targets, stamp)

    phase("Removing previews and thumbnails")
    report["derivatives_deleted"] = purge_derivatives(targets)
    report["mirror_deleted"] = scrub_mirror(targets, registry)
    purge_registry.save_registry(registry)

    phase("Publishing the updated index")
    rebuild_index()

    archive = Path(args.archive)
    if archive.is_dir() and not args.skip_source_archive:
        phase("Removing it from the original backups (this reads every backup file)")
        archive_report, changed = purge_source_archive(archive, targets, registry)
        purge_registry.save_registry(registry)
        update_source_hashes([LIVE_DATABASE, *copies], changed)
        report["source_archive"] = archive_report
    else:
        report["source_archive"] = {"skipped": str(archive)}

    report["outside_this_machine"] = list(OUTSIDE_THIS_MACHINE)
    return report, targets


def reapply(args) -> int:
    registry = purge_registry.load_registry()
    if not registry["media"]:
        log("no purged media recorded")
        return 0
    targets = Targets(registry["media"])
    counts = purge_database(Path(args.db), targets, now())
    print(json.dumps(counts, indent=2))
    return 0


def mirror(args) -> int:
    registry = purge_registry.load_registry()
    if not registry["media"]:
        return 0
    targets = Targets(registry["media"])
    removed = scrub_mirror(targets, registry, Path(args.work))
    if removed:
        purge_registry.save_registry(registry)
        log(f"removed {len(removed)} deleted attachment(s) the Mac still has; "
            "they are now excluded from future syncs")
    return 0


def status(_args) -> int:
    queue = open_queue()
    for row in queue.execute("SELECT status,count(*) n FROM requests GROUP BY status"):
        print(f"{row['status']}: {row['n']}")
    failed = queue.execute(
        "SELECT error FROM requests WHERE status='failed' ORDER BY id DESC LIMIT 1").fetchone()
    if failed:
        print(f"last error: {failed['error']}")
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = result.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="process every queued deletion")
    run_parser.add_argument("--archive", default=os.environ.get(
        "MESSAGE_SOURCE_ARCHIVE", str(source_archive.DEFAULT_ARCHIVE)))
    run_parser.add_argument("--skip-source-archive", action="store_true")
    run_parser.add_argument("--database-copy", action="append", default=[],
                            help="another TextView database (glob) to purge")
    run_parser.add_argument("--no-sweep", dest="sweep", action="store_false",
                            help="do not search other folders for identical copies")
    run_parser.add_argument("--sweep-root", action="append",
                            help="folder to search for identical copies (repeatable)")
    reapply_parser = commands.add_parser("reapply", help="apply recorded deletions to a database")
    reapply_parser.add_argument("--db", required=True)
    mirror_parser = commands.add_parser("scrub-mirror",
                                        help="remove recorded deletions from the Mac mirror")
    mirror_parser.add_argument("--work", default=str(WORK))
    commands.add_parser("status", help="summarize the deletion queue")
    return result


def main() -> int:
    args = parser().parse_args()
    return {"run": run, "reapply": reapply, "scrub-mirror": mirror,
            "status": status}[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
