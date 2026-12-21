/** Dostęp do D1 — wzorzec jak daily-tasks / member-verify. */

import trimConfig from "../shared/posted_history.json";

const MAX_HISTORY = trimConfig.max_history;
const MEDIA_PREFIXES = trimConfig.media_key_prefixes;
/** D1 bind limit ~2MB — trzymaj `posted` pod limitem, w chunkach. */
const POSTED_MAX_BYTES = 1_500_000;
const POSTED_CHUNK_BYTES = 400_000;

function uniqueKeys(items) {
  const out = [];
  const seen = new Set();
  for (const item of items || []) {
    if (typeof item !== "string" || seen.has(item)) continue;
    seen.add(item);
    out.push(item);
  }
  return out;
}

function isMediaKey(key) {
  return typeof key === "string" && MEDIA_PREFIXES.some((p) => key.startsWith(p));
}

/**
 * Jak bot.trim_posted_history — chroni klucze mediów.
 * Limity: shared/posted_history.json (wspólne z Pythonem).
 */
export function trimPostedHistory(historyList, limit = MAX_HISTORY) {
  const items = uniqueKeys(historyList);
  if (items.length <= limit) return items;
  const media = items.filter(isMediaKey);
  const other = items.filter((k) => !isMediaKey(k));
  const mediaBudget = Math.min(media.length, Math.max(Math.floor(limit / 2), limit - other.length));
  const otherBudget = limit - mediaBudget;
  return other.slice(-otherBudget).concat(media.slice(-mediaBudget));
}

export class Store {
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

  async getMeta(key, fallback = null) {
    const row = await this.first("SELECT value FROM meta WHERE key = ?", key);
    if (!row) return fallback;
    try {
      return JSON.parse(row.value);
    } catch {
      return fallback;
    }
  }

  setMeta(key, value) {
    return this.run(
      "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
      key,
      JSON.stringify(value),
    );
  }

  async deleteMeta(key) {
    return this.run("DELETE FROM meta WHERE key = ?", key);
  }

  /**
   * Przytnij listę tak, by JSON zmieścił się w limicie bajtów D1 (najpierw max_history).
   */
  fitPostedBudget(historyList, maxBytes = POSTED_MAX_BYTES) {
    let items = trimPostedHistory(historyList);
    let encoded = JSON.stringify(items);
    while (encoded.length > maxBytes && items.length > 500) {
      const nextLimit = Math.max(500, Math.floor(items.length * 0.85));
      items = trimPostedHistory(items, nextLimit);
      encoded = JSON.stringify(items);
    }
    return items;
  }

  async getPosted() {
    const meta = await this.getMeta("posted_meta", null);
    if (meta && typeof meta === "object" && Number(meta.chunks) > 0) {
      const parts = [];
      for (let i = 0; i < Number(meta.chunks); i += 1) {
        const chunk = await this.getMeta(`posted_${i}`, []);
        if (Array.isArray(chunk)) parts.push(...chunk);
      }
      return uniqueKeys(parts);
    }
    const legacy = await this.getMeta("posted", []);
    return Array.isArray(legacy) ? uniqueKeys(legacy) : [];
  }

  async setPosted(historyList) {
    const items = this.fitPostedBudget(historyList);
    const chunks = [];
    let cur = [];
    let curSize = 2;
    for (const key of items) {
      const add = JSON.stringify(key).length + (cur.length ? 1 : 0);
      if (cur.length && curSize + add > POSTED_CHUNK_BYTES) {
        chunks.push(cur);
        cur = [];
        curSize = 2;
      }
      cur.push(key);
      curSize += add;
    }
    if (cur.length) chunks.push(cur);

    // Pobierz surowe chunki jednym SELECT-em i zapisz wyłącznie zmienione wiersze (oszczędza limit zapisów D1)
    const existingRows = await this.all(
      "SELECT key, value FROM meta WHERE key = 'posted' OR key LIKE 'posted_%'",
    );
    const rawByKey = new Map(existingRows.map((r) => [r.key, r.value]));
    let prevChunks = 0;
    if (rawByKey.has("posted_meta")) {
      try {
        prevChunks = Number(JSON.parse(rawByKey.get("posted_meta"))?.chunks) || 0;
      } catch {
        prevChunks = 0;
      }
    }

    for (let i = 0; i < chunks.length; i += 1) {
      const key = `posted_${i}`;
      const encoded = JSON.stringify(chunks[i]);
      if (rawByKey.get(key) !== encoded) {
        await this.run(
          "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
          key,
          encoded,
        );
      }
    }
    for (let i = chunks.length; i < prevChunks; i += 1) {
      await this.deleteMeta(`posted_${i}`);
    }
    const metaEncoded = JSON.stringify({ chunks: chunks.length, count: items.length });
    if (rawByKey.get("posted_meta") !== metaEncoded) {
      await this.run(
        "INSERT INTO meta (key, value) VALUES ('posted_meta', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        metaEncoded,
      );
    }
    if (rawByKey.has("posted")) {
      await this.deleteMeta("posted");
    }
    return items;
  }

  async getVersion() {
    const v = await this.getMeta("version", 0);
    const n = Number(v);
    return Number.isFinite(n) ? n : 0;
  }

  /** Stan bez pełnej listy posted (PUT response / conflict) — unika ogromnego JSON. */
  async exportStateSlim(postedCount = null) {
    const [sources, rotation, schedule, repository, redditPaused, version, count] = await Promise.all([
      this.listSources(),
      this.getMeta("rotation", { next_index: 0 }),
      this.getMeta("schedule", null),
      this.getMeta("repository", null),
      this.getMeta("reddit_paused", false),
      this.getVersion(),
      postedCount != null ? Promise.resolve(postedCount) : this.getPosted().then((p) => p.length),
    ]);
    return {
      sources,
      posted: [],
      posted_count: count,
      rotation: rotation && typeof rotation === "object" ? rotation : { next_index: 0 },
      schedule,
      repository,
      reddit_paused: Boolean(redditPaused),
      version,
    };
  }

  async listSources() {
    const rows = await this.all(
      "SELECT type, name, channel_id, channel_name FROM sources ORDER BY id",
    );
    return rows.map((r) => ({
      type: r.type,
      name: r.name,
      channel_id: String(r.channel_id),
      channel_name: r.channel_name || "",
    }));
  }

  async addSource(source) {
    try {
      await this.run(
        `INSERT INTO sources (type, name, channel_id, channel_name) VALUES (?, ?, ?, ?)`,
        source.type,
        source.name,
        String(source.channel_id),
        source.channel_name || "",
      );
      return true;
    } catch (error) {
      if (String(error?.message || error).includes("UNIQUE")) return false;
      throw error;
    }
  }

  async removeSource(type, name, channelId) {
    if (channelId) {
      const result = await this.run(
        "DELETE FROM sources WHERE type = ? AND lower(name) = lower(?) AND channel_id = ?",
        type,
        name,
        String(channelId),
      );
      return result.meta.changes > 0;
    }
    const result = await this.run(
      "DELETE FROM sources WHERE type = ? AND lower(name) = lower(?)",
      type,
      name,
    );
    return result.meta.changes > 0;
  }

  async exportState() {
    const [sources, posted, rotation, schedule, repository, redditPaused, version] = await Promise.all([
      this.listSources(),
      this.getPosted(),
      this.getMeta("rotation", { next_index: 0 }),
      this.getMeta("schedule", null),
      this.getMeta("repository", null),
      this.getMeta("reddit_paused", false),
      this.getVersion(),
    ]);
    return {
      sources,
      posted: Array.isArray(posted) ? posted : [],
      posted_count: Array.isArray(posted) ? posted.length : 0,
      rotation: rotation && typeof rotation === "object" ? rotation : { next_index: 0 },
      schedule,
      repository,
      reddit_paused: Boolean(redditPaused),
      version,
    };
  }

  async importState(payload) {
    if (payload.repository != null) {
      await this.setMeta("repository", payload.repository);
    }
    if (Array.isArray(payload.sources)) {
      await this.run("DELETE FROM sources");
      for (const source of payload.sources) {
        if (!source?.type || !source?.name || !source?.channel_id) continue;
        await this.addSource(source);
      }
    }
    if (Array.isArray(payload.posted)) {
      await this.setPosted(payload.posted);
    }
    if (payload.rotation && typeof payload.rotation === "object") {
      await this.setMeta("rotation", payload.rotation);
    }
    if (payload.schedule && typeof payload.schedule === "object") {
      await this.setMeta("schedule", payload.schedule);
    }
    const version = (await this.getVersion()) + 1;
    await this.setMeta("version", version);
    return { version };
  }

  /**
   * Zapis z bota: merge posted (union) + OCC na expected_version.
   * Odpowiedź bez pełnej listy posted (slim) — seed rozsadził monolityczny JSON w meta.
   * @returns {{ conflict: true, state }} | {{ conflict: false, version, state, posted_count }}
   */
  async putBotState(payload) {
    const currentVersion = await this.getVersion();
    if (
      payload.expected_version != null &&
      Number(payload.expected_version) !== Number(currentVersion)
    ) {
      return { conflict: true, state: await this.exportStateSlim() };
    }

    // posted_add (preferowane) lub posted — zawsze union z istniejącą historią (delta z bota)
    const additions = Array.isArray(payload.posted_add)
      ? payload.posted_add
      : Array.isArray(payload.posted)
        ? payload.posted
        : null;
    let postedCount = null;
    if (additions && additions.length) {
      const existing = await this.getPosted();
      const existingList = Array.isArray(existing) ? existing : [];
      const existingSet = new Set(existingList);
      const hasNew = additions.some((k) => typeof k === "string" && k && !existingSet.has(k));
      if (hasNew) {
        const merged = await this.setPosted([...existingList, ...additions]);
        postedCount = merged.length;
      } else {
        postedCount = existingList.length;
      }
    }
    if (payload.rotation && typeof payload.rotation === "object") {
      await this.setMeta("rotation", payload.rotation);
    }
    if (payload.schedule && typeof payload.schedule === "object") {
      await this.setMeta("schedule", payload.schedule);
    }

    const version = currentVersion + 1;
    await this.setMeta("version", version);
    const state = await this.exportStateSlim(postedCount);
    return { conflict: false, version, posted_count: state.posted_count, state };
  }
}
