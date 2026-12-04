/** Dostęp do D1 — wzorzec jak daily-tasks / member-verify. */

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
    const [sources, posted, rotation, schedule, repository] = await Promise.all([
      this.listSources(),
      this.getMeta("posted", []),
      this.getMeta("rotation", { next_index: 0 }),
      this.getMeta("schedule", null),
      this.getMeta("repository", null),
    ]);
    return {
      sources,
      posted: Array.isArray(posted) ? posted : [],
      rotation: rotation && typeof rotation === "object" ? rotation : { next_index: 0 },
      schedule,
      repository,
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
      await this.setMeta("posted", payload.posted);
    }
    if (payload.rotation && typeof payload.rotation === "object") {
      await this.setMeta("rotation", payload.rotation);
    }
    if (payload.schedule && typeof payload.schedule === "object") {
      await this.setMeta("schedule", payload.schedule);
    }
  }

  async putBotState({ posted, rotation, schedule }) {
    if (Array.isArray(posted)) {
      await this.setMeta("posted", posted);
    }
    if (rotation && typeof rotation === "object") {
      await this.setMeta("rotation", rotation);
    }
    if (schedule && typeof schedule === "object") {
      await this.setMeta("schedule", schedule);
    }
  }
}
