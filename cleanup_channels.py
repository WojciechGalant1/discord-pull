"""
Jednorazowe czyszczenie kanałów discord-pull:
  - usuwa powtórki tego samego obrazu/wideo (SHA-256, dHash/vhash lub URL)
  - usuwa wiadomości z martwymi linkami Reddit / i.redd.it / v.redd.it / redgifs
  - opcjonalnie --seed-posted: dopisuje sha256/dhash/vhash/url do historii (bez usuwania)

Domyślnie dry-run. Usuwanie:  python cleanup_channels.py --apply
Zakres: wszystkie channel_id z sources.json (wiadomości feed-bot / podanego autora).

Token: DISCORD_TOKEN, albo domyślnie bot z dcInfo/main.py (bulk-roles z Manage Messages).

  python cleanup_channels.py              # raport
  python cleanup_channels.py --apply      # usuwa
  python cleanup_channels.py --seed-posted
  python cleanup_channels.py --max 300
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests

from bot import (
    SOURCES_FILE,
    STATE_FILE,
    image_dhash_key,
    is_known_dhash,
    load_sources,
    media_hash_key,
    normalized_media_url,
    push_remote_state,
    redgifs_id_from_url,
    trim_posted_history,
    use_remote_state,
    video_perceptual_keys,
)

# Autor postów feeda (discord-pull); cleanup często leci innym botem z Manage Messages
FEED_BOT_ID = "1575225909479473416"
API = "https://discord.com/api/v10"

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


def resolve_token() -> str:
    token = (os.environ.get("DISCORD_TOKEN") or "").strip()
    if token:
        return token
    main_py = Path(__file__).resolve().parent / "dcInfo" / "main.py"
    text = main_py.read_text(encoding="utf-8")
    m = re.search(r'TOKEN\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("Brak DISCORD_TOKEN i nie znaleziono TOKEN w dcInfo/main.py")
    return m.group(1)


def api(method: str, path: str, headers: dict, **kwargs) -> requests.Response:
    kwargs.setdefault("timeout", 30)
    for attempt in range(3):
        r = requests.request(method, API + path, headers=headers, **kwargs)
        if r.status_code != 429 or attempt == 2:
            return r
        try:
            wait = float(r.json().get("retry_after", 2.0))
        except Exception:
            wait = 2.0
        time.sleep(wait + 0.5)
    return r


def channel_ids() -> list[str]:
    sources = load_sources()
    ids = sorted({c for *_, c in sources if c})
    if ids:
        return ids
    data = json.load(open(SOURCES_FILE, encoding="utf-8"))
    return sorted({str(s["channel_id"]) for s in data.get("sources", []) if s.get("channel_id")})


def fetch_author_messages(channel_id: str, author_id: str, headers: dict, limit: int) -> list[dict]:
    """Najnowsze → starsze; zwraca listę od najstarszej do najnowszej."""
    out: list[dict] = []
    before = None
    while len(out) < limit:
        batch_size = min(100, limit - len(out))
        params = {"limit": batch_size}
        if before:
            params["before"] = before
        r = api("GET", f"/channels/{channel_id}/messages", headers, params=params)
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
        for key in ("url",):
            if emb.get(key):
                urls.append(emb[key])
        for nested in ("thumbnail", "image", "video"):
            obj = emb.get(nested) or {}
            if obj.get("url"):
                urls.append(obj["url"])
    return list(dict.fromkeys(urls))


def download_bytes(url: str, max_bytes: int = 9_500_000) -> bytes | None:
    try:
        with requests.get(url, stream=True, timeout=25) as r:
            if r.status_code != 200:
                return None
            buf = bytearray()
            for chunk in r.iter_content(65536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    return None
            return bytes(buf)
    except Exception:
        return None


def fingerprint_message(msg: dict) -> set[str]:
    """Klucze dedupu dla wiadomości (sha256 + dhash/vhash + znormalizowane URL)."""
    keys: set[str] = set()
    for att in msg.get("attachments") or []:
        url = att.get("url") or att.get("proxy_url")
        if not url:
            continue
        data = download_bytes(url)
        if data:
            keys.add(media_hash_key(data))
            ctype = (att.get("content_type") or "").lower()
            name = (att.get("filename") or url).lower()
            if "video" in ctype or name.endswith((".mp4", ".mov", ".webm")):
                keys.update(video_perceptual_keys(data))
            else:
                dhash = image_dhash_key(data)
                if dhash:
                    keys.add(dhash)
        nk = normalized_media_url(url)
        if nk:
            keys.add(f"url:{nk}")
        time.sleep(0.05)

    for url in message_urls(msg):
        host = urlparse(url).netloc.lower()
        if "redgifs.com" in host:
            keys.add(f"redgifs:{redgifs_id_from_url(url)}")
        nk = normalized_media_url(url)
        if nk and any(h in host for h in LINK_HOSTS):
            keys.add(f"url:{nk}")
    return keys


def is_duplicate_fingerprint(fps: set[str], seen_keys: set[str]) -> bool:
    if fps & seen_keys:
        return True
    for key in fps:
        if key.startswith(("dhash:", "ahash:")) and is_known_dhash(key, seen_keys):
            return True
        if key.startswith("vhash:"):
            if key in seen_keys:
                return True
            for part in key[6:].split("."):
                if part and is_known_dhash(f"dhash:{part}", seen_keys):
                    return True
    return False


def link_is_broken(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    if not any(h in host for h in LINK_HOSTS):
        return False
    try:
        # HEAD często blokowane — GET z małym timeoutem
        r = requests.get(url, timeout=15, allow_redirects=True, headers={"User-Agent": "discord-pull-cleanup/1.0"})
        if r.status_code in (404, 410, 451):
            return True
        if r.status_code >= 400:
            # Reddit bywa kapryśny; sprawdź treść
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
    urls = [u for u in message_urls(msg) if any(h in urlparse(u).netloc.lower() for h in LINK_HOSTS)]
    if not urls:
        return False
    # Załączniki Discord CDN nie są „broken reddit”
    if msg.get("attachments") and not any("reddit" in urlparse(u).netloc.lower() or "redgifs" in urlparse(u).netloc.lower() for u in urls):
        return False
    # Jeśli wszystkie linki źródłowe są martwe (i nie ma żywego załącznika)
    if msg.get("attachments"):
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
    # Bulk delete: 2–100 wiadomości młodszych niż 14 dni
    young = [m for m in message_ids if snowflake_age_days(m) < 13.5]
    old = [m for m in message_ids if snowflake_age_days(m) >= 13.5]

    i = 0
    while i < len(young):
        chunk = young[i : i + 100]
        i += len(chunk)
        if len(chunk) == 1:
            r = api("DELETE", f"/channels/{channel_id}/messages/{chunk[0]}", headers)
            if r.status_code in (200, 204):
                deleted += 1
            else:
                print(f"  DELETE {chunk[0]} -> {r.status_code} {r.text[:120]}")
        else:
            r = api(
                "POST",
                f"/channels/{channel_id}/messages/bulk-delete",
                headers,
                json={"messages": chunk},
            )
            if r.status_code in (200, 204):
                deleted += len(chunk)
            else:
                print(f"  bulk-delete -> {r.status_code} {r.text[:160]}; fallback single")
                for mid in chunk:
                    r2 = api("DELETE", f"/channels/{channel_id}/messages/{mid}", headers)
                    if r2.status_code in (200, 204):
                        deleted += 1
                    time.sleep(0.35)
        time.sleep(0.6)

    for mid in old:
        r = api("DELETE", f"/channels/{channel_id}/messages/{mid}", headers)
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
    dup_ids: list[str] = []
    broken_ids: list[str] = []

    collected_keys: set[str] = set()
    for msg in messages:
        mid = msg["id"]
        fps = fingerprint_message(msg)
        if is_duplicate_fingerprint(fps, seen_keys):
            dup_ids.append(mid)
            print(f"  DUP  {mid} keys={sorted(fps)[:3]}", flush=True)
            collected_keys |= fps
            continue
        if fps:
            seen_keys |= fps
            collected_keys |= fps

        if check_dead and message_has_broken_reddit_link(msg):
            broken_ids.append(mid)
            print(f"  DEAD {mid} {(msg.get('content') or '')[:80]}", flush=True)

    # uniknij podwójnego usunięcia
    broken_ids = [m for m in broken_ids if m not in set(dup_ids)]
    to_delete = list(dict.fromkeys(dup_ids + broken_ids))
    n = delete_messages(channel_id, to_delete, headers, apply)
    print(f"  do usunięcia: {len(dup_ids)} dup + {len(broken_ids)} dead" + (f" → usunięto {n}" if apply else " (dry-run)"))
    return {
        "channel": channel_id,
        "scanned": len(messages),
        "dup": len(dup_ids),
        "dead": len(broken_ids),
        "deleted": n,
        "keys": collected_keys,
    }


def seed_posted(keys: set[str]) -> int:
    if use_remote_state():
        from bot import fetch_remote_state

        existing = list(fetch_remote_state(force=True).get("posted") or [])
        before = len(existing)
        merged = trim_posted_history(existing + sorted(keys))
        push_remote_state(posted=merged)
        print(f"D1 posted: {before} → {len(merged)} (+{max(0, len(merged) - before)} netto po trim)")
        return max(0, len(merged) - before)

    path = Path(__file__).resolve().parent / STATE_FILE
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(existing, list):
            existing = []
    except Exception:
        existing = []
    before = len(existing)
    merged = trim_posted_history(existing + sorted(keys))
    path.write_text(json.dumps(merged), encoding="utf-8")
    added = len(merged) - before
    print(f"posted.json: {before} → {len(merged)} (+{max(0, added)} netto po trim)")
    return max(0, added)


def main():
    parser = argparse.ArgumentParser(description="Cleanup duplicate / dead discord-pull messages")
    parser.add_argument("--apply", action="store_true", help="Really delete (default is dry-run)")
    parser.add_argument("--seed-posted", action="store_true", help="Write sha256/dhash/vhash/url keys into posted history")
    parser.add_argument("--dups-only", action="store_true", help="Skip dead-link checks (faster for seed/dedup)")
    parser.add_argument("--max", type=int, default=400, help="Max feed-bot messages per channel")
    parser.add_argument("--channel", action="append", help="Only these channel IDs (repeatable)")
    parser.add_argument("--author", default=FEED_BOT_ID, help="Author user id to clean (default: feed-bot)")
    args = parser.parse_args()

    token = resolve_token()
    headers = {
        "Authorization": f"Bot {token}",
        "User-Agent": "DiscordBot (https://github.com/WojciechGalant1/discord-pull, cleanup)",
        "Content-Type": "application/json",
    }
    me = api("GET", "/users/@me", headers)
    me.raise_for_status()
    actor = me.json()
    print(
        f"Actor {actor.get('username')} ({actor['id']}) cleaning author={args.author} | "
        f"{'APPLY' if args.apply else 'DRY-RUN'}"
        f"{' + SEED' if args.seed_posted else ''}"
        f"{' + DUPS-ONLY' if args.dups_only else ''} | max={args.max}",
        flush=True,
    )
    channels = args.channel or channel_ids()
    print(f"Kanały: {len(channels)}", flush=True)

    summary = []
    all_keys: set[str] = set()
    for ch in channels:
        try:
            result = clean_channel(
                ch, args.author, headers, args.max, args.apply, check_dead=not args.dups_only
            )
            summary.append(result)
            all_keys |= result.get("keys") or set()
        except Exception as e:
            print(f"  BŁĄD: {e}", flush=True)
            summary.append({"channel": ch, "error": str(e)})

    if args.seed_posted and all_keys:
        seed_posted(all_keys)

    print("\n=== SUM ===")
    dups = sum(s.get("dup", 0) for s in summary)
    dead = sum(s.get("dead", 0) for s in summary)
    deleted = sum(s.get("deleted", 0) for s in summary)
    print(f"dup={dups} dead={dead} deleted={deleted} media_keys={len(all_keys)}")


if __name__ == "__main__":
    main()
