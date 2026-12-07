"""
Jednorazowe czyszczenie kanałów discord-pull:
  - usuwa powtórki tego samego obrazu/wideo (SHA-256, dHash/vhash lub URL)
  - usuwa wiadomości z martwymi linkami Reddit / i.redd.it / v.redd.it / redgifs
  - opcjonalnie --seed-posted: dopisuje sha256/dhash/vhash/url do historii (bez usuwania)

Domyślnie dry-run. Usuwanie:  python cleanup_channels.py --apply
Zakres: wszystkie channel_id z D1 (/state) albo sources.json (wiadomości feed-bot / podanego autora).

Token: DISCORD_TOKEN / .dev.vars, albo ../dcInfo/main.py (TOKEN=).

  python cleanup_channels.py              # raport
  python cleanup_channels.py --apply      # usuwa
  python cleanup_channels.py --seed-posted
  python cleanup_channels.py --max 300
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlparse

import requests

from config import SOURCES_FILE, STATE_FILE, load_dev_vars, read_json, write_json_atomic
from dedup_client import create_dedup_client
from http_client import discord_api, download_file_within_limit
from media_dedup import (
    PerceptualIndex,
    dhash_distance,
    exact_media_keys,
    media_fingerprint_keys,
    normalized_media_url,
    redgifs_id_from_url,
    video_is_known,
)
from state_store import StateStore, trim_posted_history

# Autor postów feeda (discord-pull); cleanup często leci innym botem z Manage Messages
FEED_BOT_ID = "1575225909479473416"

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
REDDIT_HOSTS = (
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "i.redd.it",
    "preview.redd.it",
    "external-preview.redd.it",
    "v.redd.it",
    "redd.it",
)
LINK_HOSTS = REDDIT_HOSTS + ("redgifs.com", "www.redgifs.com", "i.imgur.com", "imgur.com")


def _is_source_host(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return any(h in host for h in LINK_HOSTS)


def resolve_token() -> str:
    load_dev_vars()
    token = (os.environ.get("DISCORD_TOKEN") or "").strip()
    if token:
        return token

    root = Path(__file__).resolve().parent
    for candidate in (root / "dcInfo" / "main.py", root.parent / "dcInfo" / "main.py"):
        if not candidate.is_file():
            continue
        text = candidate.read_text(encoding="utf-8")
        m = re.search(r'TOKEN\s*=\s*"([^"]+)"', text)
        if m:
            return m.group(1)

    raise SystemExit(
        "Brak DISCORD_TOKEN. Ustaw w środowisku, np.\n"
        '  $env:DISCORD_TOKEN = "TOKEN"\n'
        "albo dopisz DISCORD_TOKEN=... do .dev.vars\n"
        "albo TOKEN= w ../dcInfo/main.py"
    )


def channel_ids(state: StateStore) -> list[str]:
    sources = state.load_sources()
    ids = sorted({c for *_, c in sources if c})
    if ids:
        return ids
    data = read_json(SOURCES_FILE, {})
    return sorted({str(s["channel_id"]) for s in data.get("sources", []) if s.get("channel_id")})


def fetch_author_messages(channel_id: str, author_id: str, headers: dict, limit: int) -> list[dict]:
    """Najnowsze → starsze; zwraca listę od najstarszej do najnowszej."""
    out: list[dict] = []
    before = None
    while len(out) < limit:
        batch_size = min(100, limit - len(out))
        params: dict = {"limit": batch_size}
        if before:
            params["before"] = before
        r = discord_api("GET", f"/channels/{channel_id}/messages", headers=headers, params=params)
        if r.status_code == 403:
            print(f"  brak dostępu do kanału {channel_id}")
            break
        if r.status_code == 404:
            print(f"  kanał {channel_id} nie istnieje")
            break
        r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        for m in batch:
            if (m.get("author") or {}).get("id") == author_id:
                out.append(m)
        before = batch[-1]["id"]
        if len(batch) < batch_size:
            break
        time.sleep(0.35)
    out.reverse()
    return out


def message_urls(msg: dict) -> list[str]:
    urls = URL_RE.findall(msg.get("content") or "")
    for att in msg.get("attachments") or []:
        if att.get("url"):
            urls.append(att["url"])
        if att.get("proxy_url"):
            urls.append(att["proxy_url"])
    for emb in msg.get("embeds") or []:
        if emb.get("url"):
            urls.append(emb["url"])
        for nested in ("thumbnail", "image", "video"):
            obj = emb.get(nested) or {}
            if obj.get("url"):
                urls.append(obj["url"])
    return list(dict.fromkeys(urls))


def fingerprint_message(msg: dict) -> set[str]:
    """Klucze dedupu dla wiadomości — pomija efemeryczne URL-e cdn.discordapp.com."""
    keys: set[str] = set()
    for att in msg.get("attachments") or []:
        url = att.get("url") or att.get("proxy_url")
        if not url:
            continue
        # Nie zapisuj url:cdn.discordapp.com/... — nigdy nie wystąpią w źródłach Reddit/RedGifs
        src_url = url if _is_source_host(url) else ""
        downloaded = download_file_within_limit(url)
        if downloaded:
            data, dl_ctype = downloaded
            keys.update(
                media_fingerprint_keys(
                    data,
                    name=att.get("filename") or url,
                    content_type=att.get("content_type") or dl_ctype or "",
                    source_url=src_url,
                )
            )
        elif src_url:
            nk = normalized_media_url(src_url)
            if nk:
                keys.add(f"url:{nk}")
        time.sleep(0.05)

    for url in message_urls(msg):
        host = urlparse(url).netloc.lower()
        if "redgifs.com" in host:
            keys.add(f"redgifs:{redgifs_id_from_url(url)}")
        if _is_source_host(url):
            nk = normalized_media_url(url)
            if nk:
                keys.add(f"url:{nk}")
    return keys


def is_duplicate_fingerprint(
    fps: set[str], seen_keys: set[str], seen_perceptual: PerceptualIndex
) -> bool:
    if fps & seen_keys:
        return True
    return seen_perceptual.matches(fps)


def link_is_broken(url: str) -> bool:
    if not _is_source_host(url):
        return False
    host = urlparse(url).netloc.lower()
    try:
        r = requests.get(
            url, timeout=15, allow_redirects=True, headers={"User-Agent": "discord-pull-cleanup/1.0"}
        )
        if r.status_code in (404, 410, 451):
            return True
        if r.status_code >= 400:
            text = (r.text or "")[:8000].lower()
            markers = (
                "page not found",
                "removed by moderator",
                "this post has been removed",
                "does not exist",
                "not found",
            )
            return any(m in text for m in markers)
        text = (r.text or "")[:8000].lower()
        if "reddit.com" in host and any(
            m in text for m in ("removed by moderator", "this post was removed", "post not found")
        ):
            return True
        return False
    except requests.RequestException:
        return True


def message_has_broken_reddit_link(msg: dict) -> bool:
    """True gdy wiadomość opiera się na linku Reddit/RedGifs i ten link jest martwy."""
    if msg.get("attachments"):
        return False
    urls = [u for u in message_urls(msg) if _is_source_host(u)]
    if not urls:
        return False
    broken = 0
    for url in urls:
        if link_is_broken(url):
            broken += 1
        time.sleep(0.15)
    return broken > 0 and broken == len(urls)


def snowflake_age_days(message_id: str) -> float:
    ts = (int(message_id) >> 22) + 1_420_070_400_000
    created = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
    return (datetime.now(timezone.utc) - created).total_seconds() / 86400


def delete_messages(channel_id: str, message_ids: list[str], headers: dict, apply: bool) -> int:
    if not message_ids:
        return 0
    if not apply:
        return len(message_ids)

    deleted = 0
    young = [m for m in message_ids if snowflake_age_days(m) < 13.5]
    old = [m for m in message_ids if snowflake_age_days(m) >= 13.5]

    i = 0
    while i < len(young):
        chunk = young[i : i + 100]
        i += len(chunk)
        if len(chunk) == 1:
            r = discord_api("DELETE", f"/channels/{channel_id}/messages/{chunk[0]}", headers=headers)
            if r.status_code in (200, 204):
                deleted += 1
            else:
                print(f"  DELETE {chunk[0]} -> {r.status_code} {r.text[:120]}")
        else:
            r = discord_api(
                "POST",
                f"/channels/{channel_id}/messages/bulk-delete",
                headers=headers,
                json={"messages": chunk},
            )
            if r.status_code in (200, 204):
                deleted += len(chunk)
            else:
                print(f"  bulk-delete -> {r.status_code} {r.text[:160]}; fallback single")
                for mid in chunk:
                    r2 = discord_api(
                        "DELETE", f"/channels/{channel_id}/messages/{mid}", headers=headers
                    )
                    if r2.status_code in (200, 204):
                        deleted += 1
                    time.sleep(0.35)
        time.sleep(0.6)

    for mid in old:
        r = discord_api("DELETE", f"/channels/{channel_id}/messages/{mid}", headers=headers)
        if r.status_code in (200, 204):
            deleted += 1
        else:
            print(f"  DELETE old {mid} -> {r.status_code} {r.text[:120]}")
        time.sleep(0.4)

    return deleted


def clean_channel(
    channel_id: str,
    author_id: str,
    headers: dict,
    limit: int,
    apply: bool,
    check_dead: bool = True,
) -> dict:
    print(f"\n#{channel_id}", flush=True)
    messages = fetch_author_messages(channel_id, author_id, headers, limit)
    print(f"  wiadomości feed-bot: {len(messages)}", flush=True)

    seen_keys: set[str] = set()
    seen_perceptual = PerceptualIndex()
    dup_ids: list[str] = []
    broken_ids: list[str] = []
    collected_keys: set[str] = set()
    exact_groups: list[list[str]] = []

    for msg in messages:
        mid = msg["id"]
        fps = fingerprint_message(msg)
        msg_exact = exact_media_keys(sorted(fps))
        if msg_exact:
            exact_groups.append(msg_exact)

        if is_duplicate_fingerprint(fps, seen_keys, seen_perceptual):
            dup_ids.append(mid)
            print(f"  DUP  {mid} keys={sorted(fps)[:3]}", flush=True)
            collected_keys |= fps
            continue
        if fps:
            seen_keys |= fps
            seen_perceptual.update(fps)
            collected_keys |= fps

        if check_dead and message_has_broken_reddit_link(msg):
            broken_ids.append(mid)
            print(f"  DEAD {mid} {(msg.get('content') or '')[:80]}", flush=True)

    dup_set = set(dup_ids)
    broken_ids = [m for m in broken_ids if m not in dup_set]
    to_delete = list(dict.fromkeys(dup_ids + broken_ids))
    n = delete_messages(channel_id, to_delete, headers, apply)
    print(
        f"  do usunięcia: {len(dup_ids)} dup + {len(broken_ids)} dead"
        + (f" → usunięto {n}" if apply else " (dry-run)")
    )
    return {
        "channel": channel_id,
        "scanned": len(messages),
        "dup": len(dup_ids),
        "dead": len(broken_ids),
        "deleted": n,
        "keys": collected_keys,
        "exact_groups": exact_groups,
    }


def seed_posted(state: StateStore, keys: set[str]) -> int:
    if state.is_remote:
        existing = list(state.fetch_remote(force=True).get("posted") or [])
        before = len(existing)
        existing_set = set(existing)
        delta = [k for k in sorted(keys) if k not in existing_set]
        if delta:
            state.push_remote(posted_add=delta)
        print(f"D1 posted: +{len(delta)} nowych kluczy (było {before})")
        return len(delta)

    path = Path(__file__).resolve().parent / STATE_FILE
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(existing, list):
            existing = []
    except Exception:
        existing = []
    before = len(existing)
    merged = trim_posted_history(existing + sorted(keys))
    write_json_atomic(str(path), merged)
    added = len(merged) - before
    print(f"posted.json: {before} → {len(merged)} (+{max(0, added)} netto po trim)")
    return max(0, added)


def write_audit_csv(path: str, rows: list[dict]) -> None:
    fields = ["channel_id", "message_a", "message_b", "kind", "distance", "key_a", "key_b", "label"]
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in fields})
    print(f"audit CSV: {path} ({len(rows)} pairs)", flush=True)


def audit_channel(channel_id: str, author_id: str, headers: dict, limit: int) -> list[dict]:
    """Pary exact / near-dup bez usuwania — do ręcznego etykietowania."""
    messages = fetch_author_messages(channel_id, author_id, headers, limit)
    entries: list[tuple[str, set[str]]] = []
    for msg in messages:
        fps = fingerprint_message(msg)
        if fps:
            entries.append((msg["id"], fps))
        time.sleep(0.05)

    rows: list[dict] = []
    for i, (ida, fa) in enumerate(entries):
        for idb, fb in entries[i + 1 :]:
            if fa & fb:
                shared = sorted(fa & fb)[0]
                rows.append(
                    {
                        "channel_id": channel_id,
                        "message_a": ida,
                        "message_b": idb,
                        "kind": "exact",
                        "distance": 0,
                        "key_a": shared,
                        "key_b": shared,
                        "label": "",
                    }
                )
                continue
            da = [k for k in fa if k.startswith("dhash:")]
            db = [k for k in fb if k.startswith("dhash:")]
            best = None
            for a in da:
                for b in db:
                    dist = dhash_distance(a, b)
                    if dist is None:
                        continue
                    if best is None or dist < best[0]:
                        best = (dist, a, b)
            if best and best[0] <= 15:
                rows.append(
                    {
                        "channel_id": channel_id,
                        "message_a": ida,
                        "message_b": idb,
                        "kind": "dhash",
                        "distance": best[0],
                        "key_a": best[1],
                        "key_b": best[2],
                        "label": "",
                    }
                )
            va = next((k for k in fa if k.startswith("vhash:")), None)
            vb = [k for k in fb if k.startswith("vhash:")]
            if va and vb and video_is_known(va, set(vb)):
                rows.append(
                    {
                        "channel_id": channel_id,
                        "message_a": ida,
                        "message_b": idb,
                        "kind": "vhash",
                        "distance": "",
                        "key_a": va[:48],
                        "key_b": vb[0][:48],
                        "label": "",
                    }
                )
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Cleanup duplicate / dead discord-pull messages")
    parser.add_argument("--apply", action="store_true", help="Really delete (default is dry-run)")
    parser.add_argument("--seed-posted", action="store_true", help="Write sha256/dhash/vhash/url keys into posted history")
    parser.add_argument("--audit", action="store_true", help="Write near-dup pairs CSV (no delete)")
    parser.add_argument("--audit-out", default="audit_pairs.csv", help="CSV path for --audit")
    parser.add_argument("--dups-only", action="store_true", help="Skip dead-link checks (faster for seed/dedup)")
    parser.add_argument("--max", type=int, default=400, help="Max feed-bot messages per channel")
    parser.add_argument("--channel", action="append", help="Only these channel IDs (repeatable)")
    parser.add_argument("--author", default=FEED_BOT_ID, help="Author user id to clean (default: feed-bot)")
    args = parser.parse_args()

    token = resolve_token()
    state = StateStore.from_env()
    headers = {
        "Authorization": f"Bot {token}",
        "User-Agent": "DiscordBot (https://github.com/WojciechGalant1/discord-pull, cleanup)",
        "Content-Type": "application/json",
    }
    me = discord_api("GET", "/users/@me", headers=headers)
    me.raise_for_status()
    actor = me.json()
    print(
        f"Actor {actor.get('username')} ({actor['id']}) cleaning author={args.author} | "
        f"{'APPLY' if args.apply else 'DRY-RUN'}"
        f"{' + SEED' if args.seed_posted else ''}"
        f"{' + DUPS-ONLY' if args.dups_only else ''} | max={args.max}",
        flush=True,
    )
    channels = args.channel or channel_ids(state)
    print(f"Kanały: {len(channels)}", flush=True)

    if args.audit:
        audit_rows: list[dict] = []
        for ch in channels:
            try:
                audit_rows.extend(audit_channel(ch, args.author, headers, args.max))
            except Exception as e:
                print(f"  BŁĄD audit #{ch}: {e}", flush=True)
        write_audit_csv(args.audit_out, audit_rows)
        return

    summary = []
    all_keys: set[str] = set()
    all_exact_groups: list[list[str]] = []
    for ch in channels:
        try:
            result = clean_channel(
                ch, args.author, headers, args.max, args.apply, check_dead=not args.dups_only
            )
            summary.append(result)
            all_keys |= result.get("keys") or set()
            all_exact_groups.extend(result.get("exact_groups") or [])
        except Exception as e:
            print(f"  BŁĄD: {e}", flush=True)
            summary.append({"channel": ch, "error": str(e)})

    if args.seed_posted and all_keys:
        seed_posted(state, all_keys)
        try:
            client = create_dedup_client()
            if client and all_exact_groups:
                print(f"D1 migrate seed message groups: {len(all_exact_groups)}", flush=True)
                for i in range(0, len(all_exact_groups), 250):
                    print(client.migrate_posted(groups=all_exact_groups[i : i + 250]), flush=True)
        except Exception as e:
            print(f"D1 seed migrate skipped: {e}", flush=True)

    print("\n=== SUM ===")
    dups = sum(s.get("dup", 0) for s in summary)
    dead = sum(s.get("dead", 0) for s in summary)
    deleted = sum(s.get("deleted", 0) for s in summary)
    print(f"dup={dups} dead={dead} deleted={deleted} media_keys={len(all_keys)}")


if __name__ == "__main__":
    main()
