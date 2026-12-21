/**
 * Trwały indeks dedupu: claim / lease / publish / release / migrate.
 * Kontrakt API: /v1/fp/*
 */

import { isD1QuotaError, json } from "./shared.js";

const PENDING_EXPIRE_MS = 10 * 60 * 1000;
const PUBLISHING_EXPIRE_MS = 15 * 60 * 1000;
const UNCERTAIN_EXPIRE_MS = 30 * 60 * 1000;
const LEASE_DEFAULT_MS = 3 * 60 * 1000;
const DECISIONS_TTL_MS = 180 * 24 * 60 * 60 * 1000;
const EXACT_QUERY_CHUNK = 40; // 2 bindy na klucz → 80 parametrów (< limit 100 w D1)
const EXACT_TYPES = new Set(["sha256", "url", "redgifs"]);

function nowMs() {
  return Date.now();
}

function strengthForType(type) {
  return type === "url" ? "weak" : "strong";
}

function normalizeKeyObject(typeRaw, valueRaw, keyStrengthRaw, algoRaw = "") {
  const type = String(typeRaw || "").trim();
  let value = String(valueRaw || "").trim();
  if (!type || !value) return null;
  if (type === "redgifs") value = value.toLowerCase();
  return {
    type,
    value,
    key_strength: keyStrengthRaw === "weak" || type === "url" ? "weak" : strengthForType(type),
    algo: String(algoRaw || ""),
  };
}

function normalizeExactKeys(keys) {
  const out = [];
  const seen = new Set();
  for (const k of keys || []) {
    if (!k || typeof k !== "object") continue;
    const norm = normalizeKeyObject(k.type, k.value, k.key_strength, k.algo);
    if (!norm) continue;
    const id = `${norm.type}:${norm.value}`;
    if (seen.has(id)) continue;
    seen.add(id);
    out.push(norm);
  }
  return out.sort((a, b) => `${a.type}:${a.value}`.localeCompare(`${b.type}:${b.value}`));
}

function parseRawExactKey(raw) {
  if (typeof raw !== "string" || !raw.includes(":")) return null;
  const idx = raw.indexOf(":");
  const type = raw.slice(0, idx).trim();
  if (!EXACT_TYPES.has(type)) return null;
  return normalizeKeyObject(type, raw.slice(idx + 1));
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

  /**
   * Pobiera wszystkie istniejące wiersze exact_fingerprints wraz ze stanem holda i publikacji
   * w jednym zapytaniu na paczkę (zamiast 3 pętli N+1 SELECT).
   */
  async _fetchExactRows(keys) {
    const map = new Map();
    if (!keys.length) return map;

    for (let i = 0; i < keys.length; i += EXACT_QUERY_CHUNK) {
      const part = keys.slice(i, i + EXACT_QUERY_CHUNK);
      const clauses = part.map(() => "(ef.type = ? AND ef.value = ?)").join(" OR ");
      const binds = [];
      for (const k of part) {
        binds.push(k.type, k.value);
      }
      const rows = await this.all(
        `SELECT ef.type, ef.value, ef.media_id, ef.key_strength, ef.claim_operation_id,
                op.status AS hold_status, op.updated_at AS hold_updated_at,
                EXISTS(SELECT 1 FROM publications p WHERE p.media_id = ef.media_id LIMIT 1) AS has_pub,
                EXISTS(SELECT 1 FROM operations o2 WHERE o2.media_id = ef.media_id AND o2.status = 'published' LIMIT 1) AS has_op_pub
         FROM exact_fingerprints ef
         LEFT JOIN operations op ON op.operation_id = ef.claim_operation_id
         WHERE ${clauses}`,
        ...binds,
      );
      for (const r of rows) {
        map.set(`${r.type}:${r.value}`, r);
      }
    }
    return map;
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

    const rowMap = await this._fetchExactRows(keys);
    const mediaIds = new Set();
    const conflicts = [];
    const releasedStaleOps = new Set();

    for (const k of keys) {
      const keyId = `${k.type}:${k.value}`;
      const row = rowMap.get(keyId);
      if (!row) continue;

      if (row.claim_operation_id && row.claim_operation_id !== operationId) {
        const holdStatus = releasedStaleOps.has(row.claim_operation_id) ? "released" : row.hold_status;
        if (holdStatus === "pending" || holdStatus === "publishing" || holdStatus === "uncertain") {
          const op = { status: holdStatus, updated_at: row.hold_updated_at };
          if (this._isStaleHold(op)) {
            await this._releaseClaimKeys(row.claim_operation_id, { deleteOwn: holdStatus === "pending" });
            await this.run(
              "UPDATE operations SET status = 'released', updated_at = ? WHERE operation_id = ?",
              nowMs(),
              row.claim_operation_id,
            );
            releasedStaleOps.add(row.claim_operation_id);
            if (holdStatus === "pending") {
              const still = await this.first(
                "SELECT media_id FROM exact_fingerprints WHERE type = ? AND value = ?",
                k.type,
                k.value,
              );
              if (!still) {
                rowMap.delete(keyId);
                continue;
              }
            }
            row.claim_operation_id = null;
            row.hold_status = "released";
          } else {
            return {
              ok: false,
              error: "claim_conflict",
              status: 409,
              reason: "key_held",
              type: k.type,
              value: k.value,
              held_by: row.claim_operation_id,
              held_status: holdStatus,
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

    // Klucz już znany (opublikowany / zapamiętany / zmigrowany) → skip (bez zakładania claimu).
    for (const k of keys) {
      const row = rowMap.get(`${k.type}:${k.value}`);
      if (!row) continue;
      const terminalOrNoHold =
        !row.claim_operation_id ||
        !row.hold_status ||
        row.hold_status === "published" ||
        row.hold_status === "released";
      if ((row.has_pub || row.has_op_pub || !row.claim_operation_id) && terminalOrNoHold) {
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

    const mediaId = mediaIds.size === 1 ? [...mediaIds][0] : String(body.media_id || crypto.randomUUID());
    const t = nowMs();

    const stmts = [
      this.db
        .prepare(
          `INSERT INTO media (media_id, created_at, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(media_id) DO UPDATE SET updated_at = excluded.updated_at`,
        )
        .bind(mediaId, t, t),
      this.db
        .prepare(
          `INSERT INTO operations (
            operation_id, media_id, request_hash, channel_id, status, claimed_by,
            created_at, updated_at
          ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)`,
        )
        .bind(operationId, mediaId, requestHash, channelId, claimedBy, t, t),
    ];

    for (const k of keys) {
      stmts.push(
        this.db
          .prepare(
            `INSERT INTO exact_fingerprints (
              media_id, type, value, key_strength, algo, claim_operation_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(type, value) DO UPDATE SET
              claim_operation_id = excluded.claim_operation_id,
              media_id = excluded.media_id,
              updated_at = excluded.updated_at
            WHERE exact_fingerprints.claim_operation_id IS NULL
               OR exact_fingerprints.claim_operation_id = excluded.claim_operation_id`,
          )
          .bind(mediaId, k.type, k.value, k.key_strength, k.algo, operationId, t, t),
      );
    }

    try {
      await this.db.batch(stmts);
    } catch (err) {
      const reason = String(err?.message || err).slice(0, 240);
      if (isD1QuotaError(err)) {
        return { ok: false, error: "d1_quota", status: 503, reason };
      }
      return {
        ok: false,
        error: "claim_conflict",
        status: 409,
        reason,
      };
    }

    // Weryfikacja atomowości all-or-nothing jednym zapytaniem
    const afterMap = await this._fetchExactRows(keys);
    for (const k of keys) {
      const row = afterMap.get(`${k.type}:${k.value}`);
      if (!row || row.media_id !== mediaId || row.claim_operation_id !== operationId) {
        await this._releaseClaimKeys(operationId, { deleteOwn: true });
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

  /**
   * Weryfikuje fencing token dla kanału.
   * requireActive=true (przed wysyłką): lease musi istnieć, nie być wygasły i należeć do ownera/wersji.
   * requireActive=false (po wysyłce): odrzuca tylko gdy inny proces przejął już lease (wyższy lease_version).
   */
  async _checkLeaseFencing(channelId, leaseOwner, leaseVersion, { requireActive = false } = {}) {
    if (leaseOwner == null || leaseVersion == null || !channelId) {
      return { ok: true };
    }
    const lease = await this.first("SELECT * FROM channel_leases WHERE channel_id = ?", String(channelId));
    if (!lease) {
      return requireActive ? { ok: false, error: "stale_lease", status: 409 } : { ok: true };
    }
    if (lease.lease_owner !== String(leaseOwner) || Number(lease.lease_version) !== Number(leaseVersion)) {
      return { ok: false, error: "stale_lease", status: 409 };
    }
    if (requireActive && Number(lease.lease_until) < nowMs()) {
      return { ok: false, error: "stale_lease", status: 409 };
    }
    return { ok: true };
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
    if (op.status !== "pending" && op.status !== "publishing") {
      return { ok: false, error: "invalid_transition", status: 409, from: op.status };
    }

    const t = nowMs();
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
    const leaseOwner = body.lease_owner != null ? String(body.lease_owner) : null;
    const leaseVersion = body.lease_version != null ? Number(body.lease_version) : null;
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

    const fence = await this._checkLeaseFencing(op.channel_id, leaseOwner, leaseVersion, { requireActive: true });
    if (!fence.ok) return fence;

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

    const canPublishFrom = op.status === "publishing" || op.status === "uncertain" || op.status === "pending";
    if (!(outcome === "published" ? canPublishFrom : op.status === "publishing")) {
      if (outcome === "hard_fail" && op.status === "pending") {
        return this.release({ operation_id: operationId, request_hash: requestHash || op.request_hash });
      }
      return { ok: false, error: "invalid_transition", status: 409, from: op.status, outcome };
    }

    const ch = channelId || op.channel_id;
    if (outcome === "published") {
      const fence = await this._checkLeaseFencing(ch, leaseOwner, leaseVersion, { requireActive: false });
      if (!fence.ok) return fence;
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
      return { ok: true, status: "uncertain", media_id: mediaId, operation_id: operationId };
    }

    if (!messageId || !ch) {
      return { ok: false, error: "invalid_request", status: 400, hint: "discord_message_id and channel_id required" };
    }

    const stmts = [
      this.db
        .prepare(
          `UPDATE operations SET status = 'published', discord_message_id = ?, channel_id = ?, updated_at = ?
           WHERE operation_id = ?`,
        )
        .bind(messageId, ch, t, operationId),
      this.db
        .prepare(
          `INSERT INTO publications (channel_id, message_id, media_id, operation_id, published_at, source_label)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(channel_id, message_id) DO UPDATE SET
             media_id = excluded.media_id,
             operation_id = excluded.operation_id,
             published_at = excluded.published_at`,
        )
        .bind(ch, messageId, mediaId, operationId, t, sourceLabel),
      this.db
        .prepare(
          "UPDATE exact_fingerprints SET claim_operation_id = NULL, updated_at = ? WHERE claim_operation_id = ?",
        )
        .bind(t, operationId),
      this.db.prepare("UPDATE media SET updated_at = ? WHERE media_id = ?").bind(t, mediaId),
    ];

    for (const p of perceptual) {
      const type = String(p.type || "");
      const value = String(p.value || "");
      const algo = String(p.algo || "dhash16-v1");
      if (!type || !value) continue;
      stmts.push(
        this.db
          .prepare(
            `INSERT INTO perceptual_fingerprints (media_id, type, value, algo, created_at, updated_at)
             VALUES (?, ?, ?, ?, ?, ?)`,
          )
          .bind(mediaId, type, value, algo, t, t),
      );
    }
    for (const f of frames) {
      const idx = Number(f.frame_idx);
      const hash = String(f.hash || "");
      const algo = String(f.algo || "vhash-frames-v1");
      const ts = Number(f.timestamp_ms ?? idx * 1000);
      if (!hash || !Number.isFinite(idx)) continue;
      stmts.push(
        this.db
          .prepare(
            `INSERT INTO vhash_frame (media_id, frame_idx, hash, algo, timestamp_ms, created_at)
             VALUES (?, ?, ?, ?, ?, ?)
             ON CONFLICT(media_id, algo, frame_idx) DO UPDATE SET hash = excluded.hash, timestamp_ms = excluded.timestamp_ms`,
          )
          .bind(mediaId, idx, hash, algo, ts, t),
      );
    }

    await this.db.batch(stmts);
    return { ok: true, status: "published", media_id: mediaId, operation_id: operationId };
  }

  async rememberExact(body) {
    /** Soft-skip path: dopisuje wyłącznie brakujące klucze exact (0 zapisów D1, gdy wszystkie już są). */
    const keys = normalizeExactKeys(body.exact_keys);
    if (!keys.length) return { ok: false, error: "invalid_request", status: 400 };

    const existingMap = await this._fetchExactRows(keys);
    const mediaIds = new Set();
    for (const row of existingMap.values()) {
      mediaIds.add(row.media_id);
    }
    if (mediaIds.size > 1) {
      return { ok: false, error: "identity_conflict", status: 409, media_ids: [...mediaIds] };
    }

    let mediaId = body.media_id ? String(body.media_id) : null;
    if (mediaIds.size === 1) {
      const existingMediaId = [...mediaIds][0];
      if (mediaId && mediaId !== existingMediaId) {
        return { ok: false, error: "identity_conflict", status: 409, media_ids: [mediaId, existingMediaId] };
      }
      mediaId = existingMediaId;
    }
    if (!mediaId) mediaId = crypto.randomUUID();

    const missing = keys.filter((k) => !existingMap.has(`${k.type}:${k.value}`));
    if (!missing.length) {
      return { ok: true, media_id: mediaId, inserted: 0 };
    }

    const t = nowMs();
    const stmts = [
      this.db
        .prepare("INSERT OR IGNORE INTO media (media_id, created_at, updated_at) VALUES (?, ?, ?)")
        .bind(mediaId, t, t),
    ];
    for (const k of missing) {
      stmts.push(
        this.db
          .prepare(
            `INSERT INTO exact_fingerprints (
              media_id, type, value, key_strength, algo, claim_operation_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
            ON CONFLICT(type, value) DO NOTHING`,
          )
          .bind(mediaId, k.type, k.value, k.key_strength, k.algo, t, t),
      );
    }
    await this.db.batch(stmts);
    return { ok: true, media_id: mediaId, inserted: missing.length };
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
    const channelId = String(body.channel_id || "").trim();
    const owner = String(body.lease_owner || "").trim();
    const ttlMs = Number(body.ttl_ms) > 0 ? Number(body.ttl_ms) : LEASE_DEFAULT_MS;
    if (!channelId || !owner) return { ok: false, error: "invalid_request", status: 400 };

    const t = nowMs();
    const until = t + ttlMs;
    const row = await this.first("SELECT * FROM channel_leases WHERE channel_id = ?", channelId);
    if (!row || row.lease_owner !== owner || row.lease_until < t) {
      return { ok: false, error: "stale_lease", status: 409 };
    }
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
    const norm = normalizeKeyObject(type, value);
    if (!norm) return { ok: true, hit: false, row: null };
    const row = await this.first(
      "SELECT media_id, key_strength, claim_operation_id FROM exact_fingerprints WHERE type = ? AND value = ?",
      norm.type,
      norm.value,
    );
    return { ok: true, hit: !!row, row: row || null };
  }

  async listPerceptual(body) {
    const type = String(body.type || "dhash");
    const algo = String(body.algo || "dhash16-v1");
    const limit = Math.min(Number(body.limit) || 5000, 20000);
    if (body.after_id != null) {
      const rows = await this.all(
        `SELECT fingerprint_id AS rid, media_id, type, value, algo FROM perceptual_fingerprints
         WHERE type = ? AND algo = ? AND fingerprint_id > ?
         ORDER BY fingerprint_id ASC LIMIT ?`,
        type,
        algo,
        Number(body.after_id) || 0,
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
      // +algo wyłącza użycie indeksu vhash_by_algo_hash, wymuszając range scan wyłącznie po rowid > ?
      const rows = await this.all(
        `SELECT rowid AS rid, media_id, frame_idx, hash FROM vhash_frame
         WHERE rowid > ? AND +algo = ?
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

  /**
   * Migracja kluczy exact do D1.
   * Przyjmuje tablicę kluczy (legacy) albo obiekt { keys?: string[], groups?: string[][] }.
   * Grupa (np. z jednej wiadomości Discorda) dostaje wspólny media_id (lub istniejący media_id,
   * jeśli jeden z kluczy już jest w bazie). Już istniejące klucze nie generują żadnych zapisów
   * ani osieroconych wierszy w tabeli `media`.
   */
  async migratePostedKeys(input) {
    const rawGroups = [];
    if (Array.isArray(input)) {
      for (const k of input) rawGroups.push([k]);
    } else if (input && typeof input === "object") {
      if (Array.isArray(input.groups)) {
        for (const g of input.groups) {
          if (Array.isArray(g) && g.length) rawGroups.push(g);
        }
      }
      const flat = Array.isArray(input.keys) ? input.keys : Array.isArray(input.posted) ? input.posted : [];
      for (const k of flat) rawGroups.push([k]);
    }

    const parsedGroups = [];
    const uniqueKeysMap = new Map();
    for (const rawGroup of rawGroups) {
      const group = [];
      const seenInGroup = new Set();
      for (const raw of rawGroup) {
        const parsed = parseRawExactKey(raw);
        if (!parsed) continue;
        const id = `${parsed.type}:${parsed.value}`;
        if (seenInGroup.has(id)) continue;
        seenInGroup.add(id);
        group.push(parsed);
        if (!uniqueKeysMap.has(id)) uniqueKeysMap.set(id, parsed);
      }
      if (group.length) parsedGroups.push(group);
    }

    if (!parsedGroups.length) {
      return { ok: true, attempted: 0, inserted: 0, conflicts: 0 };
    }

    const existingMap = await this._fetchExactRows([...uniqueKeysMap.values()]);
    const knownMediaByKey = new Map();
    for (const [id, row] of existingMap.entries()) {
      knownMediaByKey.set(id, row.media_id);
    }

    const t = nowMs();
    let attempted = 0;
    let inserted = 0;
    let conflicts = 0;
    const batch = [];
    const flush = async () => {
      if (!batch.length) return;
      await this.db.batch(batch.splice(0, batch.length));
    };

    for (const group of parsedGroups) {
      attempted += group.length;
      const existingMediaIds = new Set();
      const missing = [];
      for (const k of group) {
        const id = `${k.type}:${k.value}`;
        const existingMedia = knownMediaByKey.get(id);
        if (existingMedia) {
          existingMediaIds.add(existingMedia);
        } else {
          missing.push(k);
        }
      }

      if (!missing.length) continue;
      if (existingMediaIds.size > 1) {
        // Nie łącz automatycznie sprzecznych media_id (zgodnie z pkt 4.3 planu)
        conflicts += 1;
        continue;
      }

      let mediaId;
      if (existingMediaIds.size === 1) {
        mediaId = [...existingMediaIds][0];
      } else {
        mediaId = crypto.randomUUID();
        batch.push(
          this.db
            .prepare("INSERT OR IGNORE INTO media (media_id, created_at, updated_at) VALUES (?, ?, ?)")
            .bind(mediaId, t, t),
        );
      }

      for (const k of missing) {
        const id = `${k.type}:${k.value}`;
        knownMediaByKey.set(id, mediaId);
        batch.push(
          this.db
            .prepare(
              `INSERT INTO exact_fingerprints (
                media_id, type, value, key_strength, algo, claim_operation_id, created_at, updated_at
              ) VALUES (?, ?, ?, ?, '', NULL, ?, ?)
              ON CONFLICT(type, value) DO NOTHING`,
            )
            .bind(mediaId, k.type, k.value, k.key_strength, t, t),
        );
        inserted += 1;
      }

      if (batch.length >= 40) await flush();
    }
    await flush();
    return { ok: true, attempted, inserted, conflicts };
  }

  async getSeedCursor(channelId) {
    const ch = String(channelId || "").trim();
    if (!ch) return { ok: false, error: "invalid_request", status: 400 };
    const [cursorRow, pubRow] = await Promise.all([
      this.first("SELECT before_message_id, updated_at FROM seed_cursors WHERE channel_id = ?", ch),
      this.first(
        `SELECT message_id FROM publications WHERE channel_id = ?
         ORDER BY LENGTH(message_id) DESC, message_id DESC LIMIT 1`,
        ch,
      ),
    ]);
    return {
      ok: true,
      channel_id: ch,
      before_message_id: cursorRow ? cursorRow.before_message_id : null,
      updated_at: cursorRow ? cursorRow.updated_at : null,
      latest_message_id: pubRow ? pubRow.message_id : null,
    };
  }

  async setSeedCursor(body) {
    const ch = String(body.channel_id || "").trim();
    if (!ch) return { ok: false, error: "invalid_request", status: 400 };
    if (body.reset || body.before_message_id == null) {
      await this.run("DELETE FROM seed_cursors WHERE channel_id = ?", ch);
      return { ok: true, channel_id: ch, before_message_id: null };
    }
    const beforeId = String(body.before_message_id).trim();
    const t = nowMs();
    await this.run(
      `INSERT INTO seed_cursors (channel_id, before_message_id, updated_at)
       VALUES (?, ?, ?)
       ON CONFLICT(channel_id) DO UPDATE SET
         before_message_id = excluded.before_message_id,
         updated_at = excluded.updated_at`,
      ch,
      beforeId,
      t,
    );
    return { ok: true, channel_id: ch, before_message_id: beforeId };
  }

  /**
   * Pełne seedowanie historii z Discorda (publications + exact + perceptual + vhash_frame).
   * Dla elementów z canonical=false zapisywane są wyłącznie klucze exact (ochrona przed dryfem A≈B≈C).
   * Idempotentne: ponowne uruchomienie na tych samych wiadomościach nie dubluje wierszy w D1.
   */
  async seedMessages(body) {
    const messages = Array.isArray(body.messages) ? body.messages : [];
    if (!messages.length) {
      return { ok: true, messages: 0, exact_inserted: 0, perc_attempted: 0, conflicts: 0 };
    }

    const uniqueExactMap = new Map();
    const normalizedMsgs = [];
    for (const rawMsg of messages) {
      if (!rawMsg || typeof rawMsg !== "object") continue;
      const channelId = String(rawMsg.channel_id || "").trim();
      const messageId = String(rawMsg.message_id || "").trim();
      const publishedAt = Number(rawMsg.published_at) || nowMs();
      const seedStatus = ["complete", "partial", "unavailable"].includes(rawMsg.seed_status)
        ? rawMsg.seed_status
        : "complete";
      const sourceLabel = String(rawMsg.source_label || "discord-seed");
      const mediaItems = [];

      for (const item of rawMsg.media_items || []) {
        if (!item || typeof item !== "object") continue;
        const exactKeys = normalizeExactKeys(item.exact_keys);
        for (const k of exactKeys) {
          const id = `${k.type}:${k.value}`;
          if (!uniqueExactMap.has(id)) uniqueExactMap.set(id, k);
        }
        mediaItems.push({
          exactKeys,
          canonical: Boolean(item.canonical),
          perceptual: Array.isArray(item.perceptual) ? item.perceptual : [],
          vhashFrames: Array.isArray(item.vhash_frames) ? item.vhash_frames : [],
        });
      }

      normalizedMsgs.push({
        channelId,
        messageId,
        publishedAt,
        seedStatus,
        sourceLabel,
        mediaItems,
      });
    }

    const existingMap = await this._fetchExactRows([...uniqueExactMap.values()]);
    const knownMediaByKey = new Map();
    for (const [id, row] of existingMap.entries()) {
      knownMediaByKey.set(id, row.media_id);
    }

    const t = nowMs();
    let exactInserted = 0;
    let percAttempted = 0;
    let conflicts = 0;
    const batch = [];
    const flush = async () => {
      if (!batch.length) return;
      await this.db.batch(batch.splice(0, batch.length));
    };

    for (const msg of normalizedMsgs) {
      let primaryMediaId = null;

      for (const item of msg.mediaItems) {
        const existingMediaIds = new Set();
        const missingExact = [];
        for (const k of item.exactKeys) {
          const id = `${k.type}:${k.value}`;
          const existingMedia = knownMediaByKey.get(id);
          if (existingMedia) {
            existingMediaIds.add(existingMedia);
          } else {
            missingExact.push(k);
          }
        }

        if (existingMediaIds.size > 1) {
          conflicts += 1;
          continue;
        }

        let mediaId = null;
        if (existingMediaIds.size === 1) {
          mediaId = [...existingMediaIds][0];
        } else if (item.exactKeys.length || (item.canonical && (item.perceptual.length || item.vhashFrames.length))) {
          mediaId = crypto.randomUUID();
          batch.push(
            this.db
              .prepare("INSERT OR IGNORE INTO media (media_id, created_at, updated_at) VALUES (?, ?, ?)")
              .bind(mediaId, msg.publishedAt, t),
          );
        }
        if (!mediaId) continue;
        if (!primaryMediaId) primaryMediaId = mediaId;

        for (const k of missingExact) {
          knownMediaByKey.set(`${k.type}:${k.value}`, mediaId);
          batch.push(
            this.db
              .prepare(
                `INSERT INTO exact_fingerprints (
                  media_id, type, value, key_strength, algo, claim_operation_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
                ON CONFLICT(type, value) DO NOTHING`,
              )
              .bind(mediaId, k.type, k.value, k.key_strength, k.algo, msg.publishedAt, t),
          );
          exactInserted += 1;
        }

        if (item.canonical) {
          for (const p of item.perceptual) {
            const type = String(p.type || "");
            const value = String(p.value || "");
            const algo = String(p.algo || "dhash16-v1");
            if (!type || !value) continue;
            batch.push(
              this.db
                .prepare(
                  `INSERT INTO perceptual_fingerprints (media_id, type, value, algo, created_at, updated_at)
                   SELECT ?, ?, ?, ?, ?, ?
                   WHERE NOT EXISTS (
                     SELECT 1 FROM perceptual_fingerprints
                     WHERE media_id = ? AND type = ? AND algo = ? AND value = ?
                   )`,
                )
                .bind(mediaId, type, value, algo, msg.publishedAt, t, mediaId, type, algo, value),
            );
            percAttempted += 1;
          }

          for (const f of item.vhashFrames) {
            const idx = Number(f.frame_idx);
            const hash = String(f.hash || "");
            const algo = String(f.algo || "vhash-frames-v1");
            const ts = Number(f.timestamp_ms ?? idx * 1000);
            if (!hash || !Number.isFinite(idx)) continue;
            batch.push(
              this.db
                .prepare(
                  `INSERT INTO vhash_frame (media_id, frame_idx, hash, algo, timestamp_ms, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(media_id, algo, frame_idx) DO NOTHING`,
                )
                .bind(mediaId, idx, hash, algo, ts, msg.publishedAt),
            );
            percAttempted += 1;
          }
        }

        if (batch.length >= 35) await flush();
      }

      if (msg.channelId && msg.messageId) {
        batch.push(
          this.db
            .prepare(
              `INSERT INTO publications (
                channel_id, message_id, media_id, published_at, source_label, seed_status, seeded_at
              ) VALUES (?, ?, ?, ?, ?, ?, ?)
              ON CONFLICT(channel_id, message_id) DO NOTHING`,
            )
            .bind(
              msg.channelId,
              msg.messageId,
              primaryMediaId,
              msg.publishedAt,
              msg.sourceLabel,
              msg.seedStatus,
              t,
            ),
        );
      }
      if (batch.length >= 35) await flush();
    }

    await flush();
    return {
      ok: true,
      messages: normalizedMsgs.length,
      exact_inserted: exactInserted,
      perc_attempted: percAttempted,
      conflicts,
    };
  }

  async _reconcileSingle(item) {
    const operationId = String(item.operation_id || "").trim();
    const discordNonce = String(item.discord_nonce || "").trim();
    const messageId = String(item.discord_message_id || "").trim();
    const channelId = String(item.channel_id || "").trim();
    if ((!operationId && !discordNonce) || !messageId || !channelId) {
      return { ok: false, error: "invalid_request", status: 400 };
    }
    const op = operationId
      ? await this.first("SELECT * FROM operations WHERE operation_id = ?", operationId)
      : await this.first(
          "SELECT * FROM operations WHERE discord_nonce = ? AND channel_id = ?",
          discordNonce,
          channelId,
        );
    if (!op) return { ok: false, error: "not_found", status: 404 };
    if (op.status === "published") {
      return { ok: true, idempotent: true, status: "published", operation_id: op.operation_id };
    }
    if (op.status !== "uncertain" && op.status !== "publishing") {
      return { ok: false, error: "invalid_transition", status: 409, from: op.status };
    }
    return this.finalizePublish({
      operation_id: op.operation_id,
      request_hash: op.request_hash,
      outcome: "published",
      discord_message_id: messageId,
      channel_id: channelId,
      source_label: item.source_label || "",
      perceptual: item.perceptual,
      vhash_frames: item.vhash_frames,
    });
  }

  async reconcileMarkPublished(body) {
    if (Array.isArray(body.items)) {
      let reconciled = 0;
      let alreadyPublished = 0;
      for (const item of body.items) {
        if (!item || typeof item !== "object") continue;
        const res = await this._reconcileSingle(item);
        if (res.ok && res.idempotent) {
          alreadyPublished += 1;
        } else if (res.ok) {
          reconciled += 1;
        }
      }
      return { ok: true, checked: body.items.length, reconciled, already_published: alreadyPublished };
    }
    return this._reconcileSingle(body);
  }
}

export async function handleDedupApi(request, env, store) {
  const url = new URL(request.url);
  const path = url.pathname.replace(/\/+$/, "");
  const dedup = new DedupStore(store.db);

  try {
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
      "POST /v1/fp/migrate-posted": () => dedup.migratePostedKeys(body),
      "POST /v1/fp/seed": () => dedup.seedMessages(body),
      "POST /v1/fp/seed/cursor": () => dedup.setSeedCursor(body),
      "POST /v1/fp/reconcile/published": () => dedup.reconcileMarkPublished(body),
    };

    if (request.method === "GET" && path === "/v1/fp/seed/cursor") {
      const ch = url.searchParams.get("channel_id") || "";
      const result = await dedup.getSeedCursor(ch);
      const { status: _s, ...rest } = result;
      return json(rest, result.ok === false ? result.status || 400 : 200);
    }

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
    const status =
      result.status && Number.isFinite(result.status) ? result.status : result.ok === false ? 400 : 200;
    const { status: _s, ...rest } = result;
    return json(rest, result.ok === false && status >= 400 ? status : 200);
  } catch (err) {
    const reason = String(err?.message || err).slice(0, 260);
    console.error("handleDedupApi error:", path, reason);
    const quota = isD1QuotaError(err);
    return json(
      { ok: false, error: quota ? "d1_quota" : "dedup_failed", reason },
      quota ? 503 : 500,
    );
  }
}
