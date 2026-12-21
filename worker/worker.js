// Cloudflare Worker: Discord commands + cron → GitHub Actions + /state (D1) dla bota.
// Deploy: npx wrangler deploy
// Sekrety: DISCORD_PUBLIC_KEY, GITHUB_TOKEN, STATE_SECRET
// Vars: GITHUB_REPO

import { Store } from "./store.js";
import { handleDedupApi } from "./dedup.js";
import { isD1QuotaError, json } from "./shared.js";

const EPHEMERAL = 64;
const DEFAULT_INTERVAL_MINUTES = 10;
const PREFIXES = { reddit: "r/", user: "u/", redgifs: "redgifs/" };

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (url.pathname === "/state" || url.pathname === "/state/") {
      return handleState(request, env);
    }

    if (url.pathname.startsWith("/v1/fp")) {
      if (!stateAuthorized(request, env)) {
        return json({ error: "unauthorized" }, 401);
      }
      return handleDedupApi(request, env, store(env));
    }

    if (request.method === "GET") {
      return new Response("discord-pull: Worker is running");
    }

    if (request.method !== "POST") {
      return new Response("Method not allowed", { status: 405 });
    }

    try {
      const signature = request.headers.get("X-Signature-Ed25519");
      const timestamp = request.headers.get("X-Signature-Timestamp");
      const body = await request.text();
      if (!signature || !timestamp || !(await isValidSignature(env.DISCORD_PUBLIC_KEY, signature, timestamp + body))) {
        const cleanKey = cleanHex(env.DISCORD_PUBLIC_KEY);
        console.error(
          `Discord interaction 401: sig=${Boolean(signature)} ts=${Boolean(timestamp)} pubKeyHexLen=${cleanKey ? cleanKey.length : 0}`,
        );
        return new Response("invalid request signature", { status: 401 });
      }

      const interaction = JSON.parse(body);
      if (interaction.type === 1) {
        return reply({ type: 1 });
      }
      if (interaction.type === 4) {
        return reply({ type: 8, data: { choices: await autocomplete(env, interaction) } });
      }
      if (interaction.type !== 2) {
        return message("Unknown interaction.");
      }

      // Wszystkie komendy odpowiadają natychmiast (type: 5, <1 ms), zanim Worker wykona zapytania
      // transatlantyckie do bazy D1 w Europie — eliminuje timeout 3 s po stronie Discorda.
      switch (interaction.data.name) {
        case "when":
          return deferred(ctx, interaction, () => whenText(env, interaction));
        case "list":
          return deferred(ctx, interaction, () => listText(env));
        case "add":
          return deferred(ctx, interaction, () => addSource(env, interaction));
        case "remove":
          return deferred(ctx, interaction, () => removeSource(env, interaction));
        case "post":
          return deferred(ctx, interaction, () => postNow(env, interaction));
        case "reddit":
          return deferred(ctx, interaction, () => toggleReddit(env, interaction));
        default:
          return message("Unknown command.");
      }
    } catch (err) {
      console.error("Interaction uncaught error:", String(err?.message || err).slice(0, 200));
      return new Response("internal error", { status: 500 });
    }
  },

  async scheduled(event, env, ctx) {
    const minutes = Number(event.cron.match(/^\*\/(\d+)\s/)?.[1]) || DEFAULT_INTERVAL_MINUTES;
    ctx.waitUntil(dispatchScheduled(env, minutes));
  },
};

function store(env) {
  if (!env.DB) {
    throw new Error("D1 binding DB is missing — configure wrangler.toml / dashboard");
  }
  return new Store(env.DB);
}

// ---------- /state (GitHub Actions ↔ D1) ----------

function stateAuthorized(request, env) {
  const secret = (env.STATE_SECRET || "").trim();
  if (!secret) return false;
  const header = request.headers.get("Authorization") || "";
  const token = header.startsWith("Bearer ") ? header.slice(7).trim() : "";
  return token && token === secret;
}

async function handleState(request, env) {
  if (!stateAuthorized(request, env)) {
    return json({ error: "unauthorized" }, 401);
  }

  const db = store(env);

  try {
    if (request.method === "GET") {
      const state = await db.exportState();
      return json(state);
    }

    if (request.method === "PUT") {
      const body = await request.json().catch(() => null);
      if (!body || typeof body !== "object") {
        return json({ error: "invalid json" }, 400);
      }
      // Pełny import (migracja) — bez OCC; zapis bota — merge posted + expected_version
      if (Array.isArray(body.sources) || body.repository != null) {
        const result = await db.importState(body);
        // Slim: nie zwracaj pełnego posted (może być > limitu odpowiedzi)
        const state = await db.exportStateSlim();
        return json({ ok: true, version: result.version, state });
      }
      const result = await db.putBotState(body);
      if (result.conflict) {
        return json({ error: "version_conflict", state: result.state }, 409);
      }
      return json({
        ok: true,
        version: result.version,
        posted_count: result.posted_count,
        state: result.state,
      });
    }

    return json({ error: "method not allowed" }, 405);
  } catch (err) {
    const msg = String(err?.message || err).slice(0, 300);
    console.error("handleState error:", msg);
    const quota = isD1QuotaError(err);
    return json(
      { error: quota ? "d1_quota" : "state_failed", message: msg },
      quota ? 503 : 500,
    );
  }
}

// ---------- Discord ----------

function cleanHex(raw) {
  const s = String(raw || "")
    .trim()
    .replace(/^["']|["']$/g, "")
    .replace(/^0x/i, "")
    .trim();
  return /^[0-9a-f]+$/i.test(s) && s.length % 2 === 0 ? s : null;
}

async function isValidSignature(publicKey, signature, payload) {
  try {
    const pubHex = cleanHex(publicKey);
    const sigHex = cleanHex(signature);
    if (!pubHex || pubHex.length !== 64 || !sigHex || sigHex.length !== 128) {
      return false;
    }
    const key = await crypto.subtle.importKey("raw", fromHex(pubHex), { name: "Ed25519" }, false, ["verify"]);
    return await crypto.subtle.verify("Ed25519", key, fromHex(sigHex), new TextEncoder().encode(payload));
  } catch {
    return false;
  }
}

function fromHex(hex) {
  return new Uint8Array(hex.match(/../g).map((byte) => parseInt(byte, 16)));
}

function reply(data) {
  return new Response(JSON.stringify(data), { headers: { "Content-Type": "application/json" } });
}

function message(content) {
  return reply({ type: 4, data: { content: truncate(content), flags: EPHEMERAL, allowed_mentions: { parse: [] } } });
}

function deferred(ctx, interaction, work) {
  ctx.waitUntil(
    (async () => {
      const content = await safely(work);
      const res = await fetch(
        `https://discord.com/api/v10/webhooks/${interaction.application_id}/${interaction.token}/messages/@original`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content: truncate(content), allowed_mentions: { parse: [] } }),
          signal: AbortSignal.timeout(15_000),
        },
      );
      if (!res.ok) {
        console.error("Discord webhook PATCH @original failed:", res.status, (await res.text()).slice(0, 200));
      }
    })(),
  );
  return reply({ type: 5, data: { flags: EPHEMERAL } });
}

async function safely(work) {
  try {
    return await work();
  } catch (error) {
    console.error("Interaction handler error:", error?.message || error);
    return `Something went wrong: ${error.message}`;
  }
}

function truncate(content) {
  return content.length > 2000 ? content.slice(0, content.lastIndexOf("\n", 1990)) + "\n…" : content;
}

function option(interaction, name) {
  return interaction.data.options?.find((item) => item.name === name)?.value;
}

// ---------- GitHub (tylko dispatch Actions) ----------

async function resolveGithubRepo(env) {
  const configured = String(env.GITHUB_REPO || "").trim();
  if (configured) return configured;
  const fromDb = await store(env).getMeta("repository", null);
  if (typeof fromDb === "string" && fromDb.trim()) return fromDb.trim();
  throw new Error("GITHUB_REPO is not configured in Worker vars");
}

async function github(env, path, init = {}) {
  const repo = await resolveGithubRepo(env);
  return fetch(`https://api.github.com/repos/${repo}/${path}`, {
    signal: AbortSignal.timeout(12_000),
    ...init,
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "discord-pull-worker",
      ...init.headers,
    },
  });
}

async function dispatchWorkflow(env, inputs) {
  const res = await github(env, "actions/workflows/run.yml/dispatches", {
    method: "POST",
    body: JSON.stringify({ ref: "main", inputs }),
  });
  if (!res.ok) {
    throw new Error(`could not start the bot (GitHub HTTP ${res.status})`);
  }
}

async function feedAlreadyBusy(env) {
  const res = await github(env, "actions/workflows/run.yml/runs?per_page=5&event=workflow_dispatch");
  if (!res.ok) return false;
  const runs = (await res.json()).workflow_runs || [];
  return runs.some(
    (run) =>
      run.status === "queued" ||
      run.status === "in_progress" ||
      run.status === "waiting" ||
      run.status === "pending",
  );
}

async function dispatchScheduled(env, minutes) {
  try {
    if (await feedAlreadyBusy(env)) {
      console.log("skip cron dispatch: feed workflow already queued/running");
      return;
    }
    await dispatchWorkflow(env, { interval_minutes: String(minutes) });
  } catch (err) {
    console.error("dispatchScheduled error:", String(err?.message || err).slice(0, 200));
  }
}

// ---------- Źródła ----------

function label(source) {
  return PREFIXES[source.type] + source.name;
}

function parseSource(text) {
  const value = text.trim();
  let match = value.match(/redgifs\.com\/niches\/([A-Za-z0-9_-]+)/i);
  if (match) return { type: "redgifs", name: match[1].toLowerCase() };
  match = value.match(/redgifs\.com\/users\/([A-Za-z0-9_-]+)/i);
  if (match) return { type: "redgifs", name: `user:${match[1].toLowerCase()}` };
  match = value.match(/redgifs\.com\/gifs\/([^/?#]+)/i);
  if (match) return { type: "redgifs", name: `tag:${decodeURIComponent(match[1]).toLowerCase()}` };
  match = value.match(/reddit\.com\/r\/([A-Za-z0-9_]+)/i);
  if (match) return { type: "reddit", name: match[1] };
  match = value.match(/reddit\.com\/(?:u|user)\/([A-Za-z0-9_-]+)/i);
  if (match) return { type: "user", name: match[1] };
  match = value.replace(/^\//, "").match(/^redgifs[/:]user[/:]([A-Za-z0-9_-]+)\/?$/i);
  if (match) return { type: "redgifs", name: `user:${match[1].toLowerCase()}` };
  match = value.replace(/^\//, "").match(/^redgifs[/:]tag[/:]([^/\s]+)\/?$/i);
  if (match) return { type: "redgifs", name: `tag:${match[1].toLowerCase()}` };
  match = value.match(/^tag:([^\s]+)$/i);
  if (match) return { type: "redgifs", name: `tag:${match[1].toLowerCase()}` };
  match = value.replace(/^\//, "").match(/^(r|u|user|redgifs)[/:]([A-Za-z0-9_-]+)\/?$/i);
  if (!match) return null;
  const prefix = match[1].toLowerCase();
  if (prefix === "redgifs") return { type: "redgifs", name: match[2].toLowerCase() };
  return { type: prefix === "r" ? "reddit" : "user", name: match[2] };
}

async function sourceExists(source) {
  try {
    if (source.type === "redgifs") {
      const auth = await fetch("https://api.redgifs.com/v2/auth/temporary", {
        signal: AbortSignal.timeout(8_000),
      });
      const { token } = await auth.json();
      const apiUrl = source.name.startsWith("tag:")
        ? `https://api.redgifs.com/v2/gifs/search?tags=${encodeURIComponent(source.name.slice(4))}&order=top7&count=1&type=g`
        : source.name.startsWith("user:")
          ? `https://api.redgifs.com/v2/users/${encodeURIComponent(source.name.slice(5))}/search?order=new&count=1&type=g`
          : `https://api.redgifs.com/v2/niches/${encodeURIComponent(source.name)}/gifs?count=1`;
      const res = await fetch(apiUrl, {
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(8_000),
      });
      if (res.status === 404) return false;
      return res.ok ? ((await res.json()).gifs || []).length > 0 : null;
    }
    const field = source.type === "reddit" ? "subreddit" : "author";
    const res = await fetch(
      `https://arctic-shift.photon-reddit.com/api/posts/search?${field}=${encodeURIComponent(source.name)}&limit=1`,
      { signal: AbortSignal.timeout(10_000) },
    );
    return res.ok ? ((await res.json()).data || []).length > 0 : null;
  } catch {
    return null;
  }
}

function sameSource(a, b) {
  return a.type === b.type && a.name.toLowerCase() === b.name.toLowerCase();
}

async function loadSources(env) {
  return store(env).listSources();
}

async function addSource(env, interaction) {
  const source = parseSource(option(interaction, "source") || "");
  if (!source) {
    return "Unknown source. Use `r/subreddit`, `u/username`, `redgifs/niche`, `redgifs/tag:name`, `redgifs/user:name` or a full link.";
  }
  const channelId = option(interaction, "channel") || interaction.channel_id;
  const channelName =
    interaction.data.resolved?.channels?.[channelId]?.name ||
    (channelId === interaction.channel_id ? interaction.channel?.name : "") ||
    "";

  if ((await sourceExists(source)) === false) {
    return `Found no posts for \`${label(source)}\`. Check the name.`;
  }

  const db = store(env);
  const existing = await db.listSources();
  if (existing.some((item) => sameSource(item, source) && item.channel_id === String(channelId))) {
    return `\`${label(source)}\` already posts in <#${channelId}>.`;
  }
  await db.addSource({ ...source, channel_id: channelId, channel_name: channelName });
  return `Added \`${label(source)}\` → <#${channelId}>. It will post when its turn comes (see /when), or right away with /post.`;
}

async function removeSource(env, interaction) {
  const [text, channelId] = (option(interaction, "source") || "").split("|");
  const source = parseSource(text);
  if (!source) {
    return "Unknown source. Pick one from the list.";
  }
  const removed = await store(env).removeSource(source.type, source.name, channelId || null);
  if (!removed) {
    return `\`${label(source)}\` is not on the list.`;
  }
  return `Removed \`${label(source)}\`${channelId ? ` from <#${channelId}>` : ""}.`;
}

async function toggleReddit(env, interaction) {
  const db = store(env);
  const enabled = option(interaction, "enabled");
  if (typeof enabled !== "boolean") {
    const paused = Boolean(await db.getMeta("reddit_paused", false));
    return paused
      ? "⏸️ Reddit sources (`r/…`, `u/…`) are currently **paused**. Use `/reddit enabled:True` to resume."
      : "▶️ Reddit sources (`r/…`, `u/…`) are currently **enabled**. Use `/reddit enabled:False` to pause.";
  }
  const paused = !enabled;
  await db.setMeta("reddit_paused", paused);
  return paused
    ? "⏸️ Reddit sources (`r/…`, `u/…`) are now **paused**. Only RedGifs sources will run until you resume with `/reddit enabled:True`."
    : "▶️ Reddit sources (`r/…`, `u/…`) are now **enabled**.";
}

async function postNow(env, interaction) {
  const source = parseSource(option(interaction, "source") || "");
  const sources = await loadSources(env);
  if (!source || !sources.some((item) => sameSource(item, source))) {
    return "This source is not on the list. Add it first with /add.";
  }
  const match = sources.find((item) => sameSource(item, source));
  if (match.type !== "redgifs" && (await store(env).getMeta("reddit_paused", false))) {
    return "⏸️ Reddit sources are currently paused. Re-enable them first with `/reddit enabled:True`.";
  }
  const name = label(match);
  await dispatchWorkflow(env, { source: name });
  return `Started \`${name}\`. New posts should appear in about 1–2 minutes (later if a scheduled run is in progress).`;
}

async function autocomplete(env, interaction) {
  const typed = (interaction.data.options?.find((item) => item.focused)?.value || "").toLowerCase();
  let sources = [];
  try {
    sources = await loadSources(env);
  } catch {
    return [];
  }
  const matching = sources.filter((source) => label(source).toLowerCase().includes(typed));

  if (interaction.data.name === "remove") {
    return matching.slice(0, 25).map((source) => ({
      name: `${label(source)} → #${source.channel_name || source.channel_id}`.slice(0, 100),
      value: `${label(source)}|${source.channel_id}`,
    }));
  }
  const names = [...new Set(matching.map(label))];
  return names.slice(0, 25).map((name) => ({ name, value: name }));
}

// ---------- /list i /when ----------

async function listText(env) {
  const db = store(env);
  const [sources, redditPaused] = await Promise.all([
    db.listSources(),
    db.getMeta("reddit_paused", false),
  ]);
  if (!sources.length) {
    return "No sources yet. Add one with /add.";
  }
  const header = redditPaused
    ? [`**Sources (${sources.length})** — ⏸️ Reddit paused (\`/reddit enabled:True\` to resume):`]
    : [`**Sources (${sources.length}):**`];
  return [...header, ...sources.map((source) => `\`${label(source)}\` → <#${source.channel_id}>`)].join("\n");
}

async function whenText(env, interaction) {
  const db = store(env);
  const schedule = await db.getMeta("schedule", null);
  if (!schedule) {
    return "No schedule yet. It appears after the bot's first run.";
  }

  const now = Math.floor(Date.now() / 1000);
  const interval = (schedule.interval_minutes || DEFAULT_INTERVAL_MINUTES) * 60;
  const perRun = schedule.sources_per_run || 5;
  const secondsPerSource = 45;
  const currentTick = Math.floor(now / interval) * interval;
  const base = (schedule.last_run < currentTick ? currentTick : currentTick + interval) + 60;

  const channelId = String(option(interaction, "channel") || interaction.channel_id || "");
  const forChannel = (schedule.sources || []).filter((source) => String(source.channel_id) === channelId);
  const scoped = forChannel.length > 0;
  const sources = [...(scoped ? forChannel : schedule.sources || [])].sort((a, b) => {
    const ao = a.queue_offset ?? a.runs_ahead * perRun;
    const bo = b.queue_offset ?? b.runs_ahead * perRun;
    return ao - bo || String(a.source).localeCompare(String(b.source));
  });

  if (!sources.length) {
    return scoped
      ? `No scheduled sources for <#${channelId}>. Add one with /add, or wait for the next bot run.`
      : "No sources in the schedule yet.";
  }

  const lines = [
    scoped
      ? `**Next posts in <#${channelId}>** (${sources.length} source${sources.length === 1 ? "" : "s"}):`
      : "**Next posts (all sources):**",
  ];
  for (const source of sources) {
    const offset = source.queue_offset ?? source.runs_ahead * perRun;
    const at = base + Math.floor(offset / perRun) * interval + (offset % perRun) * secondsPerSource;
    const when = at <= now ? "**now**" : `<t:${at}:R>`;
    const clock = at <= now ? "" : ` · <t:${at}:t>`;
    lines.push(
      scoped
        ? `\`${source.source}\` — ${when}${clock}`
        : `\`${source.source}\` → <#${source.channel_id}> — ${when}${clock}`,
    );
  }
  lines.push("", `Last bot run: <t:${schedule.last_run}:R>. Times are approximate.`);
  if (now - schedule.last_run > 3 * interval) {
    lines.push("⚠️ The bot has not run for a while. Check the Actions tab on GitHub.");
  }
  return lines.join("\n");
}
