import { DatabaseSync } from "node:sqlite";

// The same schema is created by tools/purge_media.py; either side may run first.
const SCHEMA = `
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
);`;

const REFRESH_MS = 2000;

// The only database TextView's web process writes. It records which
// attachments the owner asked to delete; the purge job does the deleting.
export class PurgeQueue {
  #db;
  #hashes = new Set();
  #loadedAt = 0;

  constructor(path) {
    this.#db = new DatabaseSync(path);
    this.#db.exec("PRAGMA journal_mode=WAL; PRAGMA busy_timeout=10000");
    this.#db.exec(SCHEMA);
  }

  hashes() {
    if (Date.now() - this.#loadedAt > REFRESH_MS) {
      this.#hashes = new Set(
        this.#db.prepare("SELECT content_sha256 FROM requests").all()
          .map((row) => row.content_sha256),
      );
      this.#loadedAt = Date.now();
    }
    return this.#hashes;
  }

  add(items) {
    const insert = this.#db.prepare(
      `INSERT INTO requests(content_sha256,byte_size,requested_at,status)
       VALUES(?,?,?,'pending')
       ON CONFLICT(content_sha256) DO UPDATE SET
         status=CASE WHEN status='failed' THEN 'pending' ELSE status END`,
    );
    const now = new Date().toISOString().replace(/\.\d+Z$/, "+00:00");
    this.#db.exec("BEGIN IMMEDIATE");
    try {
      for (const item of items) insert.run(item.content_sha256, item.byte_size, now);
      this.#db.exec("COMMIT");
    } catch (error) {
      this.#db.exec("ROLLBACK");
      throw error;
    }
    this.#loadedAt = 0;
  }

  status() {
    const counts = { pending: 0, running: 0, done: 0, failed: 0 };
    for (const row of this.#db.prepare(
      "SELECT status,count(*) n FROM requests GROUP BY status"
    ).all()) counts[row.status] = row.n;
    const active = this.#db.prepare(
      "SELECT phase FROM requests WHERE status='running' AND phase IS NOT NULL LIMIT 1"
    ).get();
    const failed = this.#db.prepare(
      "SELECT error,finished_at FROM requests WHERE status='failed' ORDER BY id DESC LIMIT 1"
    ).get();
    const finished = this.#db.prepare(
      "SELECT finished_at,report_json FROM requests WHERE status='done' ORDER BY finished_at DESC LIMIT 1"
    ).get();
    let lastReport = null;
    if (finished?.report_json) {
      try {
        lastReport = summarize(JSON.parse(finished.report_json));
        lastReport.finished_at = finished.finished_at;
      } catch {
        lastReport = null;
      }
    }
    return {
      counts,
      phase: active?.phase || null,
      last_error: failed?.error || null,
      last_report: lastReport,
    };
  }

  close() {
    try {
      this.#db.close();
    } catch {
      // Closing during shutdown is best effort.
    }
  }
}

// Counts only: the report's paths stay on the server.
function summarize(report) {
  const databases = Object.values(report.databases || {});
  const archive = report.source_archive || {};
  const sweep = report.sweep || {};
  const sum = (values) => values.reduce((total, value) => total + (value || 0), 0);
  return {
    attachments: report.attachments || 0,
    databases: databases.length,
    bytes_removed: databases[0]?.bytes || 0,
    derivatives: report.derivatives_deleted || 0,
    mirror_files: (report.mirror_deleted || []).length,
    archive_files: (archive.files_deleted || []).length,
    backup_payloads: sum(Object.values(archive.xml || {})) +
      sum(Object.values(archive.bluebubbles || {})),
    other_copies_deleted: (sweep.deleted || []).length,
    left_in_photo_library: (sweep.left_in_managed_library || []).length,
    outside_this_machine: report.outside_this_machine || [],
  };
}
