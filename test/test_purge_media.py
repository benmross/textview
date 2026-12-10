import base64
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import purge_media  # noqa: E402
import purge_registry  # noqa: E402

MARKER = b"PURGE-TEST-MARKER-"
SCHEMA = """
CREATE TABLE messages (id INTEGER PRIMARY KEY, dedup_key TEXT UNIQUE, body TEXT,
  subject TEXT, status TEXT);
CREATE TABLE media (id INTEGER PRIMARY KEY, encoded_sha256 TEXT NOT NULL UNIQUE,
  content_sha256 TEXT NOT NULL UNIQUE, byte_size INTEGER NOT NULL, data BLOB NOT NULL);
CREATE TABLE message_parts (id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL,
  sequence INTEGER, content_type TEXT, filename TEXT, content_location TEXT,
  text_content TEXT, media_id INTEGER, metadata_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE source_parts (id INTEGER PRIMARY KEY, media_id INTEGER);
CREATE TABLE sticker_events (id INTEGER PRIMARY KEY, part_id INTEGER, media_id INTEGER);
CREATE TABLE backups (id INTEGER PRIMARY KEY, filename TEXT, file_size INTEGER,
  file_sha256 TEXT);
"""


def payload(seed: bytes, size: int = 70000) -> bytes:
    return (MARKER + seed) * (size // (len(MARKER) + len(seed)))


def make_database(path: Path, deleted: bytes, kept: bytes) -> None:
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    for media_id, data in ((1, deleted), (2, kept)):
        digest = hashlib.sha256(data).hexdigest()
        db.execute("INSERT INTO media VALUES(?,?,?,?,?)",
                   (media_id, digest, digest, len(data), data))
    db.execute("INSERT INTO messages VALUES(1,'only-photo',NULL,NULL,NULL)")
    db.execute("INSERT INTO messages VALUES(2,'captioned','look',NULL,NULL)")
    db.execute("INSERT INTO messages VALUES(3,'kept',NULL,NULL,NULL)")
    db.execute("INSERT INTO message_parts(id,message_id,content_type,filename,media_id) "
               "VALUES(1,1,'image/jpeg','a.jpg',1)")
    db.execute("INSERT INTO message_parts(id,message_id,content_type,filename,media_id) "
               "VALUES(2,2,'image/jpeg','a.jpg',1)")
    db.execute("INSERT INTO message_parts(id,message_id,content_type,filename,media_id) "
               "VALUES(3,3,'image/jpeg','b.jpg',2)")
    db.execute("INSERT INTO source_parts VALUES(1,1)")
    db.execute("INSERT INTO sticker_events VALUES(1,1,1)")
    db.commit()
    db.close()


def targets_for(*items: bytes) -> purge_media.Targets:
    return purge_media.Targets({
        hashlib.sha256(item).hexdigest(): {"byte_size": len(item)} for item in items
    })


class PurgeMediaTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.previous = os.environ.get("TEXTVIEW_PURGE_REGISTRY")
        os.environ["TEXTVIEW_PURGE_REGISTRY"] = str(self.root / "purged-media.json")

    def tearDown(self):
        if self.previous is None:
            os.environ.pop("TEXTVIEW_PURGE_REGISTRY", None)
        else:
            os.environ["TEXTVIEW_PURGE_REGISTRY"] = self.previous
        self.directory.cleanup()

    def test_database_purge_removes_bytes_and_hides_empty_messages(self):
        deleted, kept = payload(b"deleted"), payload(b"kept")
        path = self.root / "messages.db"
        make_database(path, deleted, kept)
        targets = targets_for(deleted)
        with sqlite3.connect(path) as db:
            purge_media.collect_identities(db, targets)
        counts = purge_media.purge_database(path, targets, "2026-01-01T00:00:00+00:00")
        self.assertEqual(counts["media_rows"], 1)
        self.assertEqual(counts["parts"], 2)
        self.assertEqual(counts["messages_hidden"], 1)
        db = sqlite3.connect(path)
        self.assertEqual(db.execute("SELECT id FROM media").fetchall(), [(2,)])
        self.assertEqual(
            db.execute("SELECT id FROM message_parts WHERE media_id IS NULL ORDER BY id").fetchall(),
            [(1,), (2,)])
        self.assertEqual(db.execute("SELECT part_id FROM purged_parts ORDER BY 1").fetchall(),
                         [(1,), (2,)])
        self.assertEqual(db.execute("SELECT count(*) FROM sticker_events").fetchone()[0], 0)
        self.assertIsNone(db.execute("SELECT media_id FROM source_parts").fetchone()[0])
        statuses = dict(db.execute("SELECT id,coalesce(status,'') FROM messages"))
        self.assertEqual(statuses, {1: "hidden", 2: "", 3: ""})
        db.close()
        # secure_delete and the free-page scrub leave no copy in the file.
        raw = path.read_bytes() + (path.with_name("messages.db-wal").read_bytes()
                                   if path.with_name("messages.db-wal").exists() else b"")
        self.assertNotIn(MARKER + b"deleted", raw)
        self.assertIn(MARKER + b"kept", raw)

    def test_reapply_matches_parts_by_identity_when_bytes_are_gone(self):
        deleted, kept = payload(b"deleted"), payload(b"kept")
        live, rebuilt = self.root / "live.db", self.root / "rebuilt.db"
        make_database(live, deleted, kept)
        targets = targets_for(deleted)
        with sqlite3.connect(live) as db:
            purge_media.collect_identities(db, targets)
        make_database(rebuilt, deleted, kept)
        with sqlite3.connect(rebuilt) as db:
            db.execute("DELETE FROM media WHERE id=1")
            db.execute("UPDATE message_parts SET media_id=NULL WHERE media_id=1")
        counts = purge_media.purge_database(rebuilt, targets, "2026-01-01T00:00:00+00:00")
        self.assertEqual(counts["parts"], 2)
        self.assertEqual(counts["messages_hidden"], 1)

    def test_xml_payloads_are_emptied_and_other_parts_kept(self):
        deleted, kept = payload(b"deleted", 3000), payload(b"kept", 3000)
        xml = (b'<?xml version="1.0"?><smses count="2">'
               b'<mms><parts><part seq="0" ct="image/jpeg" data="'
               + base64.b64encode(deleted) + b'" /></parts></mms>'
               b'<mms><parts><part seq="0" ct="image/jpeg" data="'
               + base64.b64encode(kept) + b'" /></parts></mms></smses>')
        path = self.root / "sms.xml"
        path.write_bytes(xml)
        result = purge_media.purge_xml(path, targets_for(deleted))
        self.assertEqual(result["payloads"], 1)
        rewritten = path.read_bytes()
        self.assertIn(b'data=""', rewritten)
        self.assertIn(base64.b64encode(kept), rewritten)
        self.assertNotIn(base64.b64encode(deleted), rewritten)
        self.assertEqual(result["sha256"], hashlib.sha256(rewritten).hexdigest())
        self.assertIsNone(purge_media.purge_xml(path, targets_for(deleted)))

    def test_bluebubbles_blobs_keep_their_indexes(self):
        deleted, kept = payload(b"deleted", 2000), payload(b"kept", 2000)
        document = json.dumps({"atts": [{"bytes_id": 0}, {"bytes_id": 1}]}).encode()
        container = struct.pack(">I", len(document)) + document
        for blob in (deleted, kept):
            container += struct.pack(">I", len(blob)) + blob
        path = self.root / "export.json"
        path.write_bytes(container)
        result = purge_media.purge_bluebubbles(path, targets_for(deleted))
        self.assertEqual(result["blobs"], 1)
        data = path.read_bytes()
        offset = 4 + len(document)
        self.assertEqual(struct.unpack(">I", data[offset:offset + 4])[0], 0)
        self.assertEqual(data[offset + 8:], kept)

    def test_mirror_scrub_deletes_by_content_and_writes_rsync_excludes(self):
        deleted, kept = payload(b"deleted", 900), payload(b"kept", 900)
        work = self.root / "work"
        folder = work / "Attachments" / "ab" / "[x]"
        folder.mkdir(parents=True)
        (folder / "IMG 1.jpg").write_bytes(deleted)
        (folder / "IMG 2.jpg").write_bytes(kept)
        registry = purge_registry.load_registry()
        removed = purge_media.scrub_mirror(targets_for(deleted), registry, work)
        self.assertEqual(removed, ["Attachments/ab/[x]/IMG 1.jpg"])
        self.assertTrue((folder / "IMG 2.jpg").exists())
        purge_registry.save_registry(registry)
        excludes = (self.root / "purged-rsync-excludes-Attachments.txt").read_text()
        self.assertEqual(excludes, "/ab/\\[x\\]/IMG 1.jpg\n")

    def test_registry_hashes_include_every_encoding(self):
        registry = {"media": {"c" * 64: {"encoded_sha256": ["e" * 64]}}}
        self.assertEqual(purge_registry.purged_hashes(registry), {"c" * 64, "e" * 64})


if __name__ == "__main__":
    unittest.main()
