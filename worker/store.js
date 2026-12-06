/** Dostęp do D1 — wzorzec jak daily-tasks / member-verify. */

import trimConfig from "../shared/posted_history.json";

const MAX_HISTORY = trimConfig.max_history;
const MEDIA_PREFIXES = trimConfig.media_key_prefixes;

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

  async getVersion() {
    const v = await this.getMeta("version", 0);
    const n = Number(v);
    return Number.isFinite(n) ? n : 0;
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
    const [sources, posted, rotation, schedule, repository, version] = await Promise.all([
      this.listSources(),
      this.getMeta("posted", []),
      this.getMeta("rotation", { next_index: 0 }),
      this.getMeta("schedule", null),
      this.getMeta("repository", null),
      this.getVersion(),
    ]);
    return {
      sources,
      posted: Array.isArray(posted) ? posted : [],
      rotation: rotation && typeof rotation === "object" ? rotation : { next_index: 0 },
      schedule,
      repository,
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
      await this.setMeta("posted", trimPostedHistory(payload.posted));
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
   * @returns {{ conflict: true, state }} | {{ conflict: false, version, state }}
   */
  async putBotState(payload) {
    const currentVersion = await this.getVersion();
    if (
      payload.expected_version != null &&
      Number(payload.expected_version) !== Number(currentVersion)
    ) {
      return { conflict: true, state: await this.exportState() };
    }

    // posted_add (preferowane) lub posted — zawsze union z istniejącą historią (delta z bota)
    const additions = Array.isArray(payload.posted_add)
      ? payload.posted_add
      : Array.isArray(payload.posted)
        ? payload.posted
        : null;
    if (additions) {
      const existing = await this.getMeta("posted", []);
      const merged = trimPostedHistory([
        ...(Array.isArray(existing) ? existing : []),
        ...additions,
      ]);
      await this.setMeta("posted", merged);
    }
    if (payload.rotation && typeof payload.rotation === "object") {
      await this.setMeta("rotation", payload.rotation);
    }
    if (payload.schedule && typeof payload.schedule === "object") {
      await this.setMeta("schedule", payload.schedule);
    }

    const version = currentVersion + 1;
    await this.setMeta("version", version);
    return { conflict: false, version, state: await this.exportState() };
  }
}
