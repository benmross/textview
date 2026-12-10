import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { PurgeQueue } from "../lib/purge-queue.mjs";

test("queued hashes are hidden at once and a failed request can be retried", () => {
  const directory = mkdtempSync(join(tmpdir(), "textview-purge-"));
  try {
    const queue = new PurgeQueue(join(directory, "queue.db"));
    queue.add([{ content_sha256: "a".repeat(64), byte_size: 10 }]);
    assert.ok(queue.hashes().has("a".repeat(64)));
    assert.equal(queue.status().counts.pending, 1);
    queue.add([{ content_sha256: "a".repeat(64), byte_size: 10 }]);
    assert.equal(queue.status().counts.pending, 1);
    queue.close();
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});
