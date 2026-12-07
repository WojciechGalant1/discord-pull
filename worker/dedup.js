/**
 * Trwały indeks dedupu: claim / lease / publish / release / migrate.
 * Kontrakt API: /v1/fp/*
 */

const PENDING_EXPIRE_MS = 10 * 60 * 1000;
const PUBLISHING_EXPIRE_MS = 15 * 60 * 1000;
const UNCERTAIN_EXPIRE_MS = 30 * 60 * 1000;
const LEASE_DEFAULT_MS = 3 * 60 * 1000;
const DECISIONS_TTL_MS = 180 * 24 * 60 * 60 * 1000;

function nowMs() {
  return Date.now();
}

function strengthForType(type) {
  if (type === "url") return "weak";
  return "strong";
}

function normalizeExactKeys(keys) {
  const out = [];
  const seen = new Set();
  for (const k of keys || []) {
    if (!k || typeof k !== "object") continue;
    const type = String(k.type || "").trim();
    const value = String(k.value || "").trim();
    if (!type || !value) continue;
    const id = `${type}:${value}`;
    if (seen.has(id)) continue;
    seen.add(id);
    out.push({
      type,
      value,
      key_strength: k.key_strength === "weak" || type === "url" ? "weak" : strengthForType(type),
      algo: String(k.algo || ""),
    });
  }
  return out.sort((a, b) => `${a.type}:${a.value}`.localeCompare(`${b.type}:${b.value}`));
}

export async function sha256Hex(text) {
  const data = new TextEncoder().encode(text);
  const buf = await crypto.subtle.digest("SHA-256", data);
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function hashClaimPayload(payload) {
  const keys = normalizeExactKeys(payload.exact_keys);
  const canonical = JSON.stringify({
    exact_keys: keys,
    channel_id: payload.channel_id != null ? String(payload.channel_id) : null,
    media_id: payload.media_id != null ? String(payload.media_id) : null,
  });
  return sha256Hex(canonical);
}

function isD1QuotaError(err) {
  const msg = String(err?.message || err || "");
  return /daily row write limit|free tier|exceeded D1/i.test(msg);
}

export class DedupStore {
  constructor(db) {
    this.db = db;
  }

  first(sql, ...args) {
    return this.db.prepare(sql).bind(...args).first();
  }

  async all(sql, ...args) {
    return (await this.db.prepare(sql).bind(...args).all()).results;
  }

  run(sql, ...args) {
    return this.db.prepare(sql).bind(...args).run();
  }

  async claim(body) {
    const operationId = String(body.operation_id || "").trim();
    const claimedBy = String(body.claimed_by || "").trim() || "unknown";
    const channelId = body.channel_id != null ? String(body.channel_id) : null;
    const keys = normalizeExactKeys(body.exact_keys);
    if (!operationId || !keys.length) {
      return { ok: false, error: "invalid_request", status: 400 };
    }

    const requestHash = await hashClaimPayload({
      exact_keys: keys,
      channel_id: channelId,
      media_id: body.media_id || null,
    });

    const existing = await this.first("SELECT * FROM operations WHERE operation_id = ?", operationId);
    if (existing) {
      if (existing.request_hash !== requestHash) {
        return { ok: false, error: "idempotency_conflict", status: 409, operation: existing };
      }
      return {
        ok: true,
        idempotent: true,
        status: existing.status,
        media_id: existing.media_id,
        operation_id: operationId,
        request_hash: existing.request_hash,
      };
    }

    // Resolve media_ids pointed by existing exact keys
    const mediaIds = new Set();
    const conflicts = [];
    for (const k of keys) {
      const row = await this.first(
        "SELECT media_id, claim_operation_id FROM exact_fingerprints WHERE type = ? AND value = ?",
        k.type,
        k.value,
      );
      if (!row) continue;
      if (row.claim_operation_id && row.claim_operation_id !== operationId) {
        const op = await this.first(
          "SELECT status, updated_at FROM operations WHERE operation_id = ?",
          row.claim_operation_id,
        );
        if (op && (op.status === "pending" || op.status === "publishing" || op.status === "uncertain")) {
          if (this._isStaleHold(op)) {
            // Crash / killed Action left a hold — release and treat key as known fingerprint.
            // Stale `pending` nigdy nie zaczął wysyłki → usuń klucze, które sam utworzył.
            await this._releaseClaimKeys(row.claim_operation_id, { deleteOwn: op.status === "pending" });
            await this.run(
              "UPDATE operations SET status = 'released', updated_at = ? WHERE operation_id = ?",
              nowMs(),
              row.claim_operation_id,
            );
            const still = await this.first(
              "SELECT media_id FROM exact_fingerprints WHERE type = ? AND value = ?",
              k.type,
              k.value,
            );
            if (!still) continue; // klucz porzuconego pending usunięty — nie wskazuje na żadne media
          } else {
            return {
              ok: false,
              error: "claim_conflict",
              status: 409,
              reason: "key_held",
              type: k.type,
              value: k.value,
              held_by: row.claim_operation_id,
              held_status: op.status,
            };
          }
        }
      }
      mediaIds.add(row.media_id);
      conflicts.push({ type: k.type, value: k.value, media_id: row.media_id });
    }

    if (mediaIds.size > 1) {
      await this.recordDecision({
        operation_id: operationId,
        decision: "identity_conflict",
        decision_tier: "exact",
        reject_reason: "exact_keys_map_to_multiple_media",
        channel_id: channelId,
      });
      return {
        ok: false,
        error: "identity_conflict",
        status: 409,
        media_ids: [...mediaIds],
        keys: conflicts,
      };
    }

    // Key already known (published / remembered / migrated) → skip (no claim).
    // Dotyczy też kluczy url: (i.redd.it / v.redd.it / imgur — kanoniczne, bez query).
    // Wcześniej tylko strong blokował, więc ten sam URL z innymi bajtami (preview.redd.it
    // przekodowany, inny wariant DASH) dostawał istniejący media_id i szedł ponownie.
    for (const k of keys) {
      const row = await this.first(
        "SELECT media_id, claim_operation_id FROM exact_fingerprints WHERE type = ? AND value = ?",
        k.type,
        k.value,
      );
      if (!row) continue;
      const pub = await this.first(
        "SELECT 1 AS x FROM publications WHERE media_id = ? LIMIT 1",
        row.media_id,
      );
      const opPub = await this.first(
        "SELECT 1 AS x FROM operations WHERE media_id = ? AND status = 'published' LIMIT 1",
        row.media_id,
      );
      if (pub || opPub || !row.claim_operation_id) {
        // Fingerprint exists without active foreign claim → treat as known published/remembered
        if (!row.claim_operation_id || (await this._opTerminalOrPublished(row.claim_operation_id))) {
          return {
            ok: false,
            error: "exact_exists",
            status: 409,
            media_id: row.media_id,
            type: k.type,
            value: k.value,
          };
        }
      }
    }

    let mediaId = mediaIds.size === 1 ? [...mediaIds][0] : String(body.media_id || crypto.randomUUID());
    const t = nowMs();

    const stmts = [];
    const mediaRow = await this.first("SELECT media_id FROM media WHERE media_id = ?", mediaId);
    if (!mediaRow) {
      stmts.push(
        this.db.prepare(
          "INSERT INTO media (media_id, created_at, updated_at) VALUES (?, ?, ?)",
        ).bind(mediaId, t, t),
      );
    } else {
      stmts.push(
        this.db.prepare("UPDATE media SET updated_at = ? WHERE media_id = ?").bind(t, mediaId),
      );
    }

    stmts.push(
      this.db.prepare(
        `INSERT INTO operations (
          operation_id, media_id, request_hash, channel_id, status, claimed_by,
          created_at, updated_at
        ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)`,
      ).bind(operationId, mediaId, requestHash, channelId, claimedBy, t, t),
    );

    for (const k of keys) {
      stmts.push(
        this.db.prepare(
          `INSERT INTO exact_fingerprints (
            media_id, type, value, key_strength, algo, claim_operation_id, created_at, updated_at
          ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
          ON CONFLICT(type, value) DO UPDATE SET
            claim_operation_id = excluded.claim_operation_id,
            media_id = excluded.media_id,
            updated_at = excluded.updated_at
          WHERE exact_fingerprints.claim_operation_id IS NULL
             OR exact_fingerprints.claim_operation_id = excluded.claim_operation_id`,
        ).bind(mediaId, k.type, k.value, k.key_strength, k.algo, operationId, t, t),
      );
    }

    try {
      await this.db.batch(stmts);
    } catch (err) {
      const reason = String(err?.message || err).slice(0, 240);
      if (isD1QuotaError(err)) {
        return { ok: false, error: "d1_quota", status: 503, reason };
      }
      // Race: another claim took a key / transient D1 write error
      return {
        ok: false,
        error: "claim_conflict",
        status: 409,
        reason,
      };
    }

    // Verify all keys belong to this operation
    for (const k of keys) {
      const row = await this.first(
        "SELECT media_id, claim_operation_id FROM exact_fingerprints WHERE type = ? AND value = ?",
        k.type,
        k.value,
      );
      if (!row || row.media_id !== mediaId) {
        await this._releaseClaimKeys(operationId);
        await this.run(
          "UPDATE operations SET status = 'released', updated_at = ? WHERE operation_id = ?",
          t,
          operationId,
        );
        return { ok: false, error: "claim_conflict", status: 409, reason: "post_verify_failed" };
      }
    }

    return {
      ok: true,
      idempotent: false,
      status: "pending",
      media_id: mediaId,
      operation_id: operationId,
      request_hash: requestHash,
    };
  }

  async _opTerminalOrPublished(operationId) {
    if (!operationId) return true;
    const op = await this.first("SELECT status FROM operations WHERE operation_id = ?", operationId);
    if (!op) return true;
    return op.status === "published" || op.status === "released";
  }

  _isStaleHold(op) {
    if (!op) return true;
    const age = nowMs() - Number(op.updated_at || 0);
    if (op.status === "pending") return age > PENDING_EXPIRE_MS;
    if (op.status === "publishing") return age > PUBLISHING_EXPIRE_MS;
    if (op.status === "uncertain") return age > UNCERTAIN_EXPIRE_MS;
    return true;
  }

  /**
   * Zdejmuje hold z kluczy operacji. deleteOwn=true (release / hard_fail / stale pending):
   * dodatkowo usuwa wiersze, które ta operacja sama wstawiła (created_at == operations.created_at),
   * żeby nieudana wysyłka nie blokowała materiału na zawsze jako "exact_exists".
   * Klucze istniejące wcześniej (inne media / migracja) zostają.
   */
  async _releaseClaimKeys(operationId, { deleteOwn = false } = {}) {
    if (deleteOwn) {
      const op = await this.first("SELECT created_at FROM operations WHERE operation_id = ?", operationId);
      if (op && op.created_at != null) {
        await this.run(
          "DELETE FROM exact_fingerprints WHERE claim_operation_id = ? AND created_at = ?",
          operationId,
          op.created_at,
        );
      }
    }
    return this.run(
      "UPDATE exact_fingerprints SET claim_operation_id = NULL, updated_at = ? WHERE claim_operation_id = ?",
      nowMs(),
      operationId,
    );
  }

  async release(body) {
    const operationId = String(body.operation_id || "").trim();
    const requestHash = String(body.request_hash || "").trim();
    if (!operationId) return { ok: false, error: "invalid_request", status: 400 };

    const op = await this.first("SELECT * FROM operations WHERE operation_id = ?", operationId);
    if (!op) return { ok: false, error: "not_found", status: 404 };
    if (requestHash && op.request_hash !== requestHash) {
      return { ok: false, error: "idempotency_conflict", status: 409 };
    }
    if (op.status === "released") {
      return { ok: true, idempotent: true, status: "released" };
    }
    if (op.status === "published") {
      return { ok: false, error: "invalid_transition", status: 409, from: op.status };
    }
    if (op.status === "uncertain") {
      return { ok: false, error: "invalid_transition", status: 409, from: "uncertain", hint: "use reconcile" };
    }
    // pending or publishing (hard fail path)
    if (op.status !== "pending" && op.status !== "publishing") {
      return { ok: false, error: "invalid_transition", status: 409, from: op.status };
    }

    const t = nowMs();
    // pending: nic nie poszło; publishing: release woła bot tylko przy pewnym hard_fail
    await this._releaseClaimKeys(operationId, { deleteOwn: true });
    await this.run(
      "UPDATE operations SET status = 'released', updated_at = ? WHERE operation_id = ?",
      t,
      operationId,
    );
    return { ok: true, status: "released", operation_id: operationId };
  }

  async beginPublish(body) {
    const operationId = String(body.operation_id || "").trim();
    const requestHash = String(body.request_hash || "").trim();
    const discordNonce = body.discord_nonce != null ? String(body.discord_nonce) : null;
    if (!operationId) return { ok: false, error: "invalid_request", status: 400 };

    const op = await this.first("SELECT * FROM operations WHERE operation_id = ?", operationId);
    if (!op) return { ok: false, error: "not_found", status: 404 };
    if (requestHash && op.request_hash !== requestHash) {
      return { ok: false, error: "idempotency_conflict", status: 409 };
    }
    if (op.status === "publishing" || op.status === "published" || op.status === "uncertain") {
      return { ok: true, idempotent: true, status: op.status, media_id: op.media_id };
    }
    if (op.status !== "pending") {
      return { ok: false, error: "invalid_transition", status: 409, from: op.status };
    }

    const t = nowMs();
    await this.run(
      `UPDATE operations SET status = 'publishing', discord_nonce = COALESCE(?, discord_nonce),
       send_started_at = ?, updated_at = ? WHERE operation_id = ? AND status = 'pending'`,
      discordNonce,
      t,
      t,
      operationId,
    );
    const after = await this.first("SELECT status FROM operations WHERE operation_id = ?", operationId);
    if (after?.status !== "publishing") {
      return { ok: false, error: "invalid_transition", status: 409, from: after?.status };
    }
    return { ok: true, status: "publishing", media_id: op.media_id, operation_id: operationId };
  }

  async finalizePublish(body) {
    const operationId = String(body.operation_id || "").trim();
    const requestHash = String(body.request_hash || "").trim();
    const outcome = String(body.outcome || "").trim(); // published | uncertain | hard_fail
    const messageId = body.discord_message_id != null ? String(body.discord_message_id) : null;
    const channelId = body.channel_id != null ? String(body.channel_id) : null;
    const sourceLabel = String(body.source_label || "");
    const leaseOwner = body.lease_owner != null ? String(body.lease_owner) : null;
    const leaseVersion = body.lease_version != null ? Number(body.lease_version) : null;
    const perceptual = Array.isArray(body.perceptual) ? body.perceptual : [];
    const frames = Array.isArray(body.vhash_frames) ? body.vhash_frames : [];

    if (!operationId || !outcome) return { ok: false, error: "invalid_request", status: 400 };

    const op = await this.first("SELECT * FROM operations WHERE operation_id = ?", operationId);
    if (!op) return { ok: false, error: "not_found", status: 404 };
    if (requestHash && op.request_hash !== requestHash) {
      return { ok: false, error: "idempotency_conflict", status: 409 };
    }

    if (outcome === "published" && op.status === "published") {
      return { ok: true, idempotent: true, status: "published", media_id: op.media_id };
    }
    if (outcome === "uncertain" && op.status === "uncertain") {
      return { ok: true, idempotent: true, status: "uncertain", media_id: op.media_id };
    }

    // Discord potwierdził wiadomość → published także z pending (begin-publish mógł zginąć w sieci)
    // i z uncertain. Odrzucenie zostawiłoby operację bez fingerprintów perceptual.
    const canPublishFrom = op.status === "publishing" || op.status === "uncertain" || op.status === "pending";
    if (!(outcome === "published" ? canPublishFrom : op.status === "publishing")) {
      if (outcome === "hard_fail" && op.status === "pending") {
        return this.release({ operation_id: operationId, request_hash: requestHash || op.request_hash });
      }
      return { ok: false, error: "invalid_transition", status: 409, from: op.status, outcome };
    }

    // Fencing: if lease fields provided, verify
    const ch = channelId || op.channel_id;
    if (leaseOwner != null && leaseVersion != null && ch) {
      const lease = await this.first("SELECT * FROM channel_leases WHERE channel_id = ?", ch);
      if (
        lease &&
        (lease.lease_owner !== leaseOwner || Number(lease.lease_version) !== Number(leaseVersion))
      ) {
        // Stale owner: if Discord may have accepted, force uncertain instead of published
        if (outcome === "published") {
          return { ok: false, error: "stale_lease", status: 409 };
        }
      }
    }

    const t = nowMs();
    const mediaId = op.media_id;

    if (outcome === "hard_fail") {
      await this._releaseClaimKeys(operationId, { deleteOwn: true });
      await this.run(
        "UPDATE operations SET status = 'released', updated_at = ? WHERE operation_id = ?",
        t,
        operationId,
      );
      return { ok: true, status: "released", operation_id: operationId };
    }

    if (outcome === "uncertain") {
      await this.run(
        `UPDATE operations SET status = 'uncertain', updated_at = ?,
         next_reconcile_at = ?, reconcile_attempts = reconcile_attempts
         WHERE operation_id = ?`,
        t,
        t + 5 * 60 * 1000,
        operationId,
      );
      // Keep claim keys held so others cannot republish
      return { ok: true, status: "uncertain", media_id: mediaId, operation_id: operationId };
    }

    // published
    if (!messageId || !ch) {
      return { ok: false, error: "invalid_request", status: 400, hint: "discord_message_id and channel_id required" };
    }

    const stmts = [
      this.db.prepare(
        `UPDATE operations SET status = 'published', discord_message_id = ?, channel_id = ?, updated_at = ?
         WHERE operation_id = ?`,
      ).bind(messageId, ch, t, operationId),
      this.db.prepare(
        `INSERT INTO publications (channel_id, message_id, media_id, operation_id, published_at, source_label)
         VALUES (?, ?, ?, ?, ?, ?)
         ON CONFLICT(channel_id, message_id) DO UPDATE SET
           media_id = excluded.media_id,
           operation_id = excluded.operation_id,
           published_at = excluded.published_at`,
      ).bind(ch, messageId, mediaId, operationId, t, sourceLabel),
      this.db.prepare(
        "UPDATE exact_fingerprints SET claim_operation_id = NULL, updated_at = ? WHERE claim_operation_id = ?",
      ).bind(t, operationId),
      this.db.prepare("UPDATE media SET updated_at = ? WHERE media_id = ?").bind(t, mediaId),
    ];

    for (const p of perceptual) {
      const type = String(p.type || "");
      const value = String(p.value || "");
      const algo = String(p.algo || "dhash16-v1");
      if (!type || !value) continue;
      stmts.push(
        this.db.prepare(
          `INSERT INTO perceptual_fingerprints (media_id, type, value, algo, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)`,
        ).bind(mediaId, type, value, algo, t, t),
      );
    }
    for (const f of frames) {
      const idx = Number(f.frame_idx);
      const hash = String(f.hash || "");
      const algo = String(f.algo || "vhash-frames-v1");
      const ts = Number(f.timestamp_ms ?? idx * 1000);
      if (!hash || !Number.isFinite(idx)) continue;
      stmts.push(
        this.db.prepare(
          `INSERT INTO vhash_frame (media_id, frame_idx, hash, algo, timestamp_ms, created_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(media_id, algo, frame_idx) DO UPDATE SET hash = excluded.hash, timestamp_ms = excluded.timestamp_ms`,
        ).bind(mediaId, idx, hash, algo, ts, t),
      );
    }

    await this.db.batch(stmts);
    return { ok: true, status: "published", media_id: mediaId, operation_id: operationId };
  }

  async rememberExact(body) {
    /** Soft-skip path: store exact keys under media without active claim. */
    const keys = normalizeExactKeys(body.exact_keys);
    if (!keys.length) return { ok: false, error: "invalid_request", status: 400 };
    const t = nowMs();
    let mediaId = body.media_id ? String(body.media_id) : null;

    const mediaIds = new Set();
    for (const k of keys) {
      const row = await this.first(
        "SELECT media_id FROM exact_fingerprints WHERE type = ? AND value = ?",
        k.type,
        k.value,
      );
      if (row) mediaIds.add(row.media_id);
    }
    if (mediaIds.size > 1) {
      return { ok: false, error: "identity_conflict", status: 409, media_ids: [...mediaIds] };
    }
    if (mediaIds.size === 1) mediaId = [...mediaIds][0];
    if (!mediaId) mediaId = crypto.randomUUID();

    const stmts = [];
    const exists = await this.first("SELECT 1 AS x FROM media WHERE media_id = ?", mediaId);
    if (!exists) {
      stmts.push(
        this.db.prepare("INSERT INTO media (media_id, created_at, updated_at) VALUES (?, ?, ?)").bind(
          mediaId,
          t,
          t,
        ),
      );
    }
    for (const k of keys) {
      stmts.push(
        this.db.prepare(
          `INSERT INTO exact_fingerprints (
            media_id, type, value, key_strength, algo, claim_operation_id, created_at, updated_at
          ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
          ON CONFLICT(type, value) DO UPDATE SET updated_at = excluded.updated_at`,
        ).bind(mediaId, k.type, k.value, k.key_strength, k.algo, t, t),
      );
    }
    await this.db.batch(stmts);
    return { ok: true, media_id: mediaId };
  }

  async acquireLease(body) {
    const channelId = String(body.channel_id || "").trim();
    const owner = String(body.lease_owner || "").trim();
    const ttlMs = Number(body.ttl_ms) > 0 ? Number(body.ttl_ms) : LEASE_DEFAULT_MS;
    if (!channelId || !owner) return { ok: false, error: "invalid_request", status: 400 };
    const t = nowMs();
    const until = t + ttlMs;
    const row = await this.first("SELECT * FROM channel_leases WHERE channel_id = ?", channelId);

    if (!row || row.lease_until < t) {
      const version = row ? Number(row.lease_version) + 1 : 1;
      await this.run(
        `INSERT INTO channel_leases (channel_id, lease_owner, lease_until, lease_version)
         VALUES (?, ?, ?, ?)
         ON CONFLICT(channel_id) DO UPDATE SET
           lease_owner = excluded.lease_owner,
           lease_until = excluded.lease_until,
           lease_version = excluded.lease_version`,
        channelId,
        owner,
        until,
        version,
      );
      return { ok: true, channel_id: channelId, lease_owner: owner, lease_until: until, lease_version: version };
    }

    if (row.lease_owner === owner) {
      // renew
      await this.run(
        "UPDATE channel_leases SET lease_until = ? WHERE channel_id = ? AND lease_owner = ?",
        until,
        channelId,
        owner,
      );
      return {
        ok: true,
        renewed: true,
        channel_id: channelId,
        lease_owner: owner,
        lease_until: until,
        lease_version: Number(row.lease_version),
      };
    }

    return {
      ok: false,
      error: "lease_held",
      status: 409,
      lease_owner: row.lease_owner,
      lease_until: row.lease_until,
      lease_version: Number(row.lease_version),
    };
  }

  async renewLease(body) {
    return this.acquireLease(body);
  }

  async releaseLease(body) {
    const channelId = String(body.channel_id || "").trim();
    const owner = String(body.lease_owner || "").trim();
    const version = Number(body.lease_version);
    if (!channelId || !owner || !Number.isFinite(version)) {
      return { ok: false, error: "invalid_request", status: 400 };
    }
    const result = await this.run(
      `DELETE FROM channel_leases WHERE channel_id = ? AND lease_owner = ? AND lease_version = ?`,
      channelId,
      owner,
      version,
    );
    return { ok: true, released: (result.meta?.changes || 0) > 0 };
  }

  async lookupExact(type, value) {
    const row = await this.first(
      "SELECT media_id, key_strength, claim_operation_id FROM exact_fingerprints WHERE type = ? AND value = ?",
      type,
      value,
    );
    return { ok: true, hit: !!row, row: row || null };
  }

  async listPerceptual(body) {
    const type = String(body.type || "dhash");
    const algo = String(body.algo || "dhash16-v1");
    const limit = Math.min(Number(body.limit) || 5000, 20000);
    if (body.after_id != null) {
      // Kursor po rowid (fingerprint_id) — przyrostowo, bez gubienia wierszy o tym samym updated_at
      const rows = await this.all(
        `SELECT fingerprint_id AS rid, media_id, type, value, algo FROM perceptual_fingerprints
         WHERE fingerprint_id > ? AND type = ? AND algo = ?
         ORDER BY fingerprint_id ASC LIMIT ?`,
        Number(body.after_id) || 0,
        type,
        algo,
        limit,
      );
      return { ok: true, rows, cursor: "rowid" };
    }
    const since = Number(body.since_updated_at) || 0;
    const rows = await this.all(
      `SELECT media_id, type, value, algo, updated_at FROM perceptual_fingerprints
       WHERE type = ? AND algo = ? AND updated_at > ?
       ORDER BY updated_at ASC LIMIT ?`,
      type,
      algo,
      since,
      limit,
    );
    return { ok: true, rows };
  }

  async listVhashFrames(body) {
    const algo = String(body.algo || "vhash-frames-v1");
    const limit = Math.min(Number(body.limit) || 20000, 50000);
    if (body.after_id != null) {
      const rows = await this.all(
        `SELECT rowid AS rid, media_id, frame_idx, hash FROM vhash_frame
         WHERE rowid > ? AND algo = ?
         ORDER BY rowid ASC LIMIT ?`,
        Number(body.after_id) || 0,
        algo,
        limit,
      );
      return { ok: true, rows, cursor: "rowid" };
    }
    const since = Number(body.since_created_at) || 0;
    const rows = await this.all(
      `SELECT media_id, frame_idx, hash, algo, timestamp_ms, created_at FROM vhash_frame
       WHERE algo = ? AND created_at > ?
       ORDER BY created_at ASC LIMIT ?`,
      algo,
      since,
      limit,
    );
    return { ok: true, rows };
  }

  async recordDecision(d) {
    const t = nowMs();
    await this.run(
      `INSERT INTO decisions (
        operation_id, media_id, channel_id, algo_version, decision_tier, decision,
        reject_reason, nearest_type, nearest_value, distance, candidate_count, processing_ms, created_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
      d.operation_id || null,
      d.media_id || null,
      d.channel_id || null,
      d.algo_version || null,
      d.decision_tier || null,
      d.decision,
      d.reject_reason || null,
      d.nearest_type || null,
      d.nearest_value || null,
      d.distance ?? null,
      d.candidate_count ?? null,
      d.processing_ms ?? null,
      t,
    );
    // TTL prune occasionally
    if (Math.random() < 0.02) {
      await this.run("DELETE FROM decisions WHERE created_at < ?", t - DECISIONS_TTL_MS);
    }
    return { ok: true };
  }

  async expirePendingClaims() {
    const t = nowMs();
    const rows = await this.all(
      `SELECT operation_id, status, updated_at FROM operations
       WHERE status IN ('pending', 'publishing', 'uncertain')`,
    );
    let n = 0;
    for (const row of rows) {
      if (!this._isStaleHold(row)) continue;
      // publishing/uncertain mogły trafić na Discorda → klucze zostają (blokują), tylko bez holda
      await this._releaseClaimKeys(row.operation_id, { deleteOwn: row.status === "pending" });
      await this.run(
        "UPDATE operations SET status = 'released', updated_at = ? WHERE operation_id = ?",
        t,
        row.operation_id,
      );
      n += 1;
    }
    return { ok: true, expired: n };
  }

  async migratePostedKeys(keys) {
    const list = Array.isArray(keys) ? keys : [];
    const t = nowMs();
    let inserted = 0;
    const batch = [];
    const flush = async () => {
      if (!batch.length) return;
      await this.db.batch(batch.splice(0, batch.length));
    };

    for (const raw of list) {
      if (typeof raw !== "string" || !raw.includes(":")) continue;
      const idx = raw.indexOf(":");
      const type = raw.slice(0, idx);
      const value = raw.slice(idx + 1);
      if (!type || !value) continue;
      if (!["sha256", "url", "redgifs"].includes(type)) continue;

      const mediaId = crypto.randomUUID();
      batch.push(
        this.db.prepare("INSERT OR IGNORE INTO media (media_id, created_at, updated_at) VALUES (?, ?, ?)").bind(
          mediaId,
          t,
          t,
        ),
      );
      batch.push(
        this.db.prepare(
          `INSERT OR IGNORE INTO exact_fingerprints (
            media_id, type, value, key_strength, algo, claim_operation_id, created_at, updated_at
          ) VALUES (?, ?, ?, ?, '', NULL, ?, ?)`,
        ).bind(mediaId, type, value, type === "url" ? "weak" : "strong", t, t),
      );
      inserted += 1;
      if (batch.length >= 40) await flush();
    }
    await flush();
    return { ok: true, attempted: inserted };
  }

  async reconcileMarkPublished(body) {
    const operationId = String(body.operation_id || "").trim();
    const messageId = String(body.discord_message_id || "").trim();
    const channelId = String(body.channel_id || "").trim();
    if (!operationId || !messageId || !channelId) {
      return { ok: false, error: "invalid_request", status: 400 };
    }
    const op = await this.first("SELECT * FROM operations WHERE operation_id = ?", operationId);
    if (!op) return { ok: false, error: "not_found", status: 404 };
    if (op.status !== "uncertain" && op.status !== "publishing") {
      return { ok: false, error: "invalid_transition", status: 409, from: op.status };
    }
    return this.finalizePublish({
      operation_id: operationId,
      request_hash: op.request_hash,
      outcome: "published",
      discord_message_id: messageId,
      channel_id: channelId,
      source_label: body.source_label || "",
    });
  }
}

export async function handleDedupApi(request, env, store) {
  const url = new URL(request.url);
  const path = url.pathname.replace(/\/+$/, "");
  const dedup = new DedupStore(store.db);

  if (request.method === "POST" && path === "/v1/fp/expire") {
    return json(await dedup.expirePendingClaims());
  }

  let body = {};
  if (request.method !== "GET") {
    body = await request.json().catch(() => null);
    if (!body || typeof body !== "object") {
      return json({ ok: false, error: "invalid json" }, 400);
    }
  }

  const map = {
    "POST /v1/fp/claim": () => dedup.claim(body),
    "POST /v1/fp/release": () => dedup.release(body),
    "POST /v1/fp/begin-publish": () => dedup.beginPublish(body),
    "POST /v1/fp/finalize": () => dedup.finalizePublish(body),
    "POST /v1/fp/remember-exact": () => dedup.rememberExact(body),
    "POST /v1/fp/lease/acquire": () => dedup.acquireLease(body),
    "POST /v1/fp/lease/renew": () => dedup.renewLease(body),
    "POST /v1/fp/lease/release": () => dedup.releaseLease(body),
    "POST /v1/fp/decision": () => dedup.recordDecision(body),
    "POST /v1/fp/perceptual/list": () => dedup.listPerceptual(body),
    "POST /v1/fp/vhash/list": () => dedup.listVhashFrames(body),
    "POST /v1/fp/migrate-posted": () => dedup.migratePostedKeys(body.keys || body.posted || []),
    "POST /v1/fp/reconcile/published": () => dedup.reconcileMarkPublished(body),
  };

  if (request.method === "GET" && path.startsWith("/v1/fp/exact")) {
    const type = url.searchParams.get("type") || "";
    const value = url.searchParams.get("value") || "";
    const result = await dedup.lookupExact(type, value);
    return json(result);
  }

  const key = `${request.method} ${path}`;
  const handler = map[key];
  if (!handler) {
    return json({ ok: false, error: "not_found", path }, 404);
  }
  const result = await handler();
  const status = result.status && Number.isFinite(result.status) ? result.status : result.ok === false ? 400 : 200;
  const { status: _s, ...rest } = result;
  return json(rest, result.ok === false && status >= 400 ? status : 200);
}

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}
