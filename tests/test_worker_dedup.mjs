/**
 * Automatyczne testy integracyjne Workera (DedupStore + realny schema.sql na node:sqlite).
 * Zastępują dawną ręczną checklistę tests/test_dedup_state_machine.md.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { fileURLToPath } from "node:url";

import { DedupStore } from "../worker/dedup.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SCHEMA_SQL = fs.readFileSync(path.join(__dirname, "..", "schema.sql"), "utf8");

class BoundStmt {
  constructor(db, sql, args = []) {
    this.db = db;
    this.sql = sql;
    this.args = args;
  }

  bind(...args) {
    return new BoundStmt(this.db, this.sql, args.map((v) => (v === undefined ? null : v)));
  }

  async first() {
    const stmt = this.db.prepare(this.sql);
    const row = stmt.get(...this.args);
    return row ?? null;
  }

  async all() {
    const stmt = this.db.prepare(this.sql);
    return { results: stmt.all(...this.args) };
  }

  async run() {
    const stmt = this.db.prepare(this.sql);
    const info = stmt.run(...this.args);
    return { success: true, meta: { changes: Number(info.changes || 0) } };
  }
}

class MockD1 {
  constructor() {
    this.sqlite = new DatabaseSync(":memory:");
    this.sqlite.exec(SCHEMA_SQL);
    this.writes = 0;
  }

  prepare(sql) {
    const isWrite = /^\s*(INSERT|UPDATE|DELETE)\b/i.test(sql);
    const db = this.sqlite;
    const self = this;
    if (!isWrite) return new BoundStmt(db, sql);
    return {
      bind(...args) {
        const inner = new BoundStmt(db, sql, args.map((v) => (v === undefined ? null : v)));
        const origRun = inner.run.bind(inner);
        inner.run = async () => {
          const res = await origRun();
          self.writes += res.meta.changes;
          return res;
        };
        return inner;
      },
    };
  }

  async batch(stmts) {
    this.sqlite.exec("BEGIN IMMEDIATE");
    try {
      const out = [];
      for (const s of stmts) {
        out.push(await s.run());
      }
      this.sqlite.exec("COMMIT");
      return out;
    } catch (err) {
      this.sqlite.exec("ROLLBACK");
      throw err;
    }
  }
}

function makeStore() {
  const d1 = new MockD1();
  return { d1, store: new DedupStore(d1) };
}

async function runTests() {
  // 1. Dwa claimy tego samego sha256 -> tylko pierwszy ok, drugi claim_conflict
  {
    const { store } = makeStore();
    const keys = [{ type: "sha256", value: "abc123", key_strength: "strong" }];
    const c1 = await store.claim({ operation_id: "op-1", exact_keys: keys, channel_id: "ch1", claimed_by: "t1" });
    assert.equal(c1.ok, true);
    assert.equal(c1.status, "pending");

    const c2 = await store.claim({ operation_id: "op-2", exact_keys: keys, channel_id: "ch1", claimed_by: "t2" });
    assert.equal(c2.ok, false);
    assert.equal(c2.error, "claim_conflict");
    assert.equal(c2.held_by, "op-1");
  }

  // 2 & 3. Idempotencja: ten sam operation_id + ten sam payload -> ok; inny payload -> idempotency_conflict
  {
    const { store } = makeStore();
    const keys = [{ type: "sha256", value: "same", key_strength: "strong" }];
    const c1 = await store.claim({ operation_id: "op-idem", exact_keys: keys, channel_id: "ch1" });
    assert.equal(c1.ok, true);

    const retry = await store.claim({ operation_id: "op-idem", exact_keys: keys, channel_id: "ch1" });
    assert.equal(retry.ok, true);
    assert.equal(retry.idempotent, true);
    assert.equal(retry.media_id, c1.media_id);

    const conflict = await store.claim({
      operation_id: "op-idem",
      exact_keys: keys,
      channel_id: "other-channel",
    });
    assert.equal(conflict.ok, false);
    assert.equal(conflict.error, "idempotency_conflict");
  }

  // 4. Perceptual skip: release usuwa tymczasowy klucz, rememberExact zapisuje bez perceptual i 0 zapisów przy powtórce; url: też blokuje
  {
    const { d1, store } = makeStore();
    const keys = [
      { type: "sha256", value: "h1" },
      { type: "url", value: "i.redd.it/pic.jpg" },
    ];
    const c1 = await store.claim({ operation_id: "op-perc", exact_keys: keys, channel_id: "ch1" });
    assert.equal(c1.ok, true);

    const rel = await store.release({ operation_id: "op-perc", request_hash: c1.request_hash });
    assert.equal(rel.ok, true);

    const rem1 = await store.rememberExact({ exact_keys: keys, media_id: c1.media_id });
    assert.equal(rem1.ok, true);
    assert.equal(rem1.inserted, 2);

    const writesBefore = d1.writes;
    const rem2 = await store.rememberExact({ exact_keys: keys, media_id: c1.media_id });
    assert.equal(rem2.ok, true);
    assert.equal(rem2.inserted, 0);
    assert.equal(d1.writes, writesBefore, "Powtórny rememberExact nie może generować zapisów D1");

    // Inny sha256, ale ten sam kanoniczny URL -> exact_exists
    const cUrl = await store.claim({
      operation_id: "op-url-dup",
      exact_keys: [
        { type: "sha256", value: "reencoded-bytes" },
        { type: "url", value: "i.redd.it/pic.jpg" },
      ],
      channel_id: "ch1",
    });
    assert.equal(cUrl.ok, false);
    assert.equal(cUrl.error, "exact_exists");
  }

  // 5. finalize uncertain -> klucze nadal zablokowane, świeży expirePendingClaims ich nie zwalnia
  {
    const { store } = makeStore();
    const keys = [{ type: "redgifs", value: "SomeClipId" }];
    const c1 = await store.claim({ operation_id: "op-unc", exact_keys: keys, channel_id: "ch1" });
    assert.equal(c1.ok, true);

    const bp = await store.beginPublish({ operation_id: "op-unc", request_hash: c1.request_hash });
    assert.equal(bp.ok, true);

    const fin = await store.finalizePublish({
      operation_id: "op-unc",
      request_hash: c1.request_hash,
      outcome: "uncertain",
      channel_id: "ch1",
    });
    assert.equal(fin.ok, true);
    assert.equal(fin.status, "uncertain");

    const exp = await store.expirePendingClaims();
    assert.equal(exp.expired, 0);

    const c2 = await store.claim({ operation_id: "op-unc-2", exact_keys: keys, channel_id: "ch1" });
    assert.equal(c2.ok, false);
    assert.equal(c2.error, "claim_conflict");
    assert.equal(c2.held_status, "uncertain");
  }

  // 6. Channel lease i fencing na beginPublish oraz finalizePublish
  {
    const { store } = makeStore();
    const l1 = await store.acquireLease({ channel_id: "ch1", lease_owner: "owner-a", ttl_ms: 60_000 });
    assert.equal(l1.ok, true);
    assert.equal(l1.lease_version, 1);

    const l2 = await store.acquireLease({ channel_id: "ch1", lease_owner: "owner-b", ttl_ms: 60_000 });
    assert.equal(l2.ok, false);
    assert.equal(l2.error, "lease_held");

    const c1 = await store.claim({
      operation_id: "op-lease",
      exact_keys: [{ type: "sha256", value: "lease-sha" }],
      channel_id: "ch1",
    });
    assert.equal(c1.ok, true);

    // Zły lease_version przy beginPublish -> stale_lease
    const badBp = await store.beginPublish({
      operation_id: "op-lease",
      request_hash: c1.request_hash,
      lease_owner: "owner-b",
      lease_version: 99,
    });
    assert.equal(badBp.ok, false);
    assert.equal(badBp.error, "stale_lease");

    const goodBp = await store.beginPublish({
      operation_id: "op-lease",
      request_hash: c1.request_hash,
      lease_owner: "owner-a",
      lease_version: 1,
    });
    assert.equal(goodBp.ok, true);

    // Symulacja przejęcia wygasłego lease przez owner-b (wersja rośnie na 2)
    await store.run("UPDATE channel_leases SET lease_until = 0 WHERE channel_id = 'ch1'");
    const takeover = await store.acquireLease({ channel_id: "ch1", lease_owner: "owner-b", ttl_ms: 60_000 });
    assert.equal(takeover.ok, true);
    assert.equal(takeover.lease_version, 2);

    const staleFin = await store.finalizePublish({
      operation_id: "op-lease",
      request_hash: c1.request_hash,
      outcome: "published",
      channel_id: "ch1",
      discord_message_id: "msg-1",
      lease_owner: "owner-a",
      lease_version: 1,
    });
    assert.equal(staleFin.ok, false);
    assert.equal(staleFin.error, "stale_lease");
  }

  // 7. migratePostedKeys: grupowanie kluczy pod jednym media_id, brak duplikatów i osieroconych media przy ponownym uruchomieniu
  {
    const { d1, store } = makeStore();
    const m1 = await store.migratePostedKeys({
      groups: [["sha256:vid1", "redgifs:ClipOne", "url:i.redd.it/a.jpg"]],
    });
    assert.equal(m1.ok, true);
    assert.equal(m1.inserted, 3);

    const mediaCount1 = (await store.first("SELECT COUNT(*) AS n FROM media")).n;
    assert.equal(mediaCount1, 1);

    const writesBefore = d1.writes;
    const m2 = await store.migratePostedKeys(["sha256:vid1", "redgifs:clipone"]);
    assert.equal(m2.inserted, 0);
    assert.equal(d1.writes, writesBefore, "Ponowna migracja znanych kluczy nie może pisać do D1");
    assert.equal((await store.first("SELECT COUNT(*) AS n FROM media")).n, 1);

    // Nowy klucz w grupie z już istniejącym sha256:vid1 podpina się do tego samego media_id (brak identity_conflict)
    const m3 = await store.migratePostedKeys({
      groups: [["sha256:vid1", "redgifs:ReuploadTwo"]],
    });
    assert.equal(m3.inserted, 1);
    assert.equal((await store.first("SELECT COUNT(*) AS n FROM media")).n, 1);

    const claimAfter = await store.claim({
      operation_id: "op-after-mig",
      exact_keys: [
        { type: "sha256", value: "vid1" },
        { type: "redgifs", value: "reuploadtwo" },
      ],
      channel_id: "ch1",
    });
    assert.equal(claimAfter.ok, false);
    assert.equal(claimAfter.error, "exact_exists");
  }

  // 8. seedMessages + seed_cursors + reconcile po discord_nonce
  {
    const { d1, store } = makeStore();
    const seedPayload = {
      messages: [
        {
          channel_id: "ch-seed",
          message_id: "1000000000000000099",
          published_at: 1700000000000,
          seed_status: "complete",
          media_items: [
            {
              exact_keys: [{ type: "sha256", value: "canon-sha" }],
              canonical: true,
              perceptual: [{ type: "dhash", value: "f".repeat(64), algo: "dhash16-v1" }],
              vhash_frames: [{ frame_idx: 0, hash: "a".repeat(64), timestamp_ms: 1200, algo: "vhash-frames-v1" }],
            },
            {
              exact_keys: [{ type: "sha256", value: "dup-sha" }],
              canonical: false,
              perceptual: [{ type: "dhash", value: "e".repeat(64), algo: "dhash16-v1" }],
            },
          ],
        },
      ],
    };

    const s1 = await store.seedMessages(seedPayload);
    assert.equal(s1.ok, true);
    assert.equal(s1.exact_inserted, 2);
    // Tylko element canonical=true zapisuje perceptual i vhash_frame (brak dryfu A≈B≈C)
    assert.equal((await store.first("SELECT COUNT(*) AS n FROM perceptual_fingerprints")).n, 1);
    assert.equal((await store.first("SELECT COUNT(*) AS n FROM vhash_frame")).n, 1);
    assert.equal((await store.first("SELECT COUNT(*) AS n FROM publications")).n, 1);

    // Ponowne uruchomienie tego samego seeda -> 0 zapisów D1!
    const writesBefore = d1.writes;
    const s2 = await store.seedMessages(seedPayload);
    assert.equal(s2.ok, true);
    assert.equal(s2.exact_inserted, 0);
    assert.equal(d1.writes, writesBefore, "Powtórny seed tych samych wiadomości nie może generować zapisów D1");

    // Kursor backfillu + latest_message_id z publications
    await store.setSeedCursor({ channel_id: "ch-seed", before_message_id: "999999999999999999" });
    const cur = await store.getSeedCursor("ch-seed");
    assert.equal(cur.ok, true);
    assert.equal(cur.before_message_id, "999999999999999999");
    assert.equal(cur.latest_message_id, "1000000000000000099");

    await store.setSeedCursor({ channel_id: "ch-seed", reset: true });
    assert.equal((await store.getSeedCursor("ch-seed")).before_message_id, null);

    // Reconcile operacji uncertain po stopce discord_nonce (-# op:<nonce>)
    const cUnc = await store.claim({
      operation_id: "op-rec-1",
      exact_keys: [{ type: "sha256", value: "unc-sha" }],
      channel_id: "ch-seed",
    });
    await store.beginPublish({
      operation_id: "op-rec-1",
      request_hash: cUnc.request_hash,
      discord_nonce: "deadbeef12345678",
    });
    await store.finalizePublish({
      operation_id: "op-rec-1",
      request_hash: cUnc.request_hash,
      outcome: "uncertain",
      channel_id: "ch-seed",
    });

    const rec = await store.reconcileMarkPublished({
      items: [
        {
          channel_id: "ch-seed",
          discord_message_id: "2000000000000000001",
          discord_nonce: "deadbeef12345678",
          perceptual: [{ type: "dhash", value: "c".repeat(64), algo: "dhash16-v1" }],
        },
      ],
    });
    assert.equal(rec.ok, true);
    assert.equal(rec.reconciled, 1);

    const opAfter = await store.first("SELECT status, discord_message_id FROM operations WHERE operation_id = 'op-rec-1'");
    assert.equal(opAfter.status, "published");
    assert.equal(opAfter.discord_message_id, "2000000000000000001");

    const recIdem = await store.reconcileMarkPublished({
      items: [
        {
          channel_id: "ch-seed",
          discord_message_id: "2000000000000000001",
          discord_nonce: "deadbeef12345678",
        },
      ],
    });
    assert.equal(recIdem.reconciled, 0);
    assert.equal(recIdem.already_published, 1);
  }

  console.log("worker dedup tests: ALL PASSED");
}

await runTests();
