"""
Czyszczenie, audyt i seedowanie historii kanałów discord-pull:
  - analiza per załącznik (ochrona galerii: nie usuwa wiadomości, jeśli choć 1 załącznik jest unikalny)
  - --exact-only: usuwa wyłącznie pewne duplikaty 1:1 (sha256, redgifs, kanoniczny url), bez ryzyka FP perceptual
  - --seed-posted: zapisuje do D1 pełny indeks (publications + exact + perceptual + vhash_frame) bez dryfu A≈B≈C
  - --reconcile (włączone też przy --seed-posted): domyka operacje `uncertain` po stopce `-# op:<nonce>`
  - --backfill / --incremental: kursory D1 (`seed_cursors` i `publications`) do skanowania głębokiej historii lub tylko nowości

Domyślnie dry-run (nic nie usuwa).Przykłady:
  python cleanup_channels.py                                  # raport (dry-run)
  python cleanup_channels.py --seed-posted --dups-only        # pełny seed D1 + reconcile bez usuwania
  python cleanup_channels.py --seed-posted --backfill         # wznawiany backfill starszej historii do D1
  python cleanup_channels.py --seed-posted --incremental      # szybki przyrostowy seed + reconcile nowych postów
  python cleanup_channels.py --apply --exact-only             # bezpieczne usuwanie tylko duplikatów 1:1
  python cleanup_channels.py --audit --audit-out audit_pairs.csv
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlparse

import requests

from config import SOURCES_FILE, STATE_FILE, load_dev_vars, read_json, write_json_atomic
from dedup_client import (
    DedupClient,
    create_dedup_client,
    keys_from_fingerprint_list,
    perceptual_payload,
)
from http_client import discord_api, download_file_within_limit
from media_dedup import (
    PerceptualIndex,
    analyze_media,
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
DISCORD_EPOCH_MS = 1_420_070_400_000

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
OP_NONCE_RE = re.compile(r"-#\s*op:([0-9a-f]{16,32})\b", re.I)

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


@dataclass
class AttachmentScan:
    """Fingerprinty pojedynczego załącznika (osobny media_id w D1 dla każdego elementu galerii)."""

    exact_keys: list[str] = field(default_factory=list)
    perceptual_keys: list[str] = field(default_factory=list)
    vhash_frames: list[dict] = field(default_factory=list)
    unreadable: bool = False

    @property
    def all_keys(self) -> set[str]:
        return set(self.exact_keys) | set(self.perceptual_keys)


@dataclass
class MessageScan:
    """Wynik analizy całej wiadomości Discorda."""

    message_id: str
    published_at_ms: int
    discord_nonce: str | None
    items: list[AttachmentScan]
    extra_link_keys: list[str]
    unreadable_attachments: int
    seed_status: str  # 'complete' | 'partial' | 'unavailable'

    @property
    def all_keys(self) -> set[str]:
        out: set[str] = set(self.extra_link_keys)
        for item in self.items:
            out |= item.all_keys
        return out


def _is_source_host(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return any(h in host for h in LINK_HOSTS)


def snowflake_timestamp_ms(message_id: str) -> int:
    try:
        return (int(message_id) >> 22) + DISCORD_EPOCH_MS
    except (TypeError, ValueError):
        return int(time.time() * 1000)


def snowflake_age_days(message_id: str) -> float:
    created = datetime.fromtimestamp(snowflake_timestamp_ms(message_id) / 1000, tz=timezone.utc)
    return (datetime.now(timezone.utc) - created).total_seconds() / 86400


def extract_discord_nonce(content: str | None) -> str | None:
    if not content:
        return None
    m = OP_NONCE_RE.search(content)
    return m.group(1).lower() if m else None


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


def fetch_channel_guild_id(channel_id: str, headers: dict) -> str:
    try:
        r = discord_api("GET", f"/channels/{channel_id}", headers=headers)
        if r.status_code == 200:
            gid = str((r.json() or {}).get("guild_id") or "").strip()
            if gid:
                return gid
    except Exception:
        pass
    return "@me"


def fetch_author_messages_paged(
    channel_id: str,
    author_id: str,
    headers: dict,
    limit: int,
    *,
    start_before: str | None = None,
    stop_at_or_before: str | None = None,
) -> tuple[list[dict], str | None, bool]:
    """Pobiera wiadomości autora (zwraca od najstarszej do najnowszej + najstarszy widziany ID + czy początek kanału)."""
    out: list[dict] = []
    before = start_before
    oldest_raw_id: str | None = None
    reached_start = False
    stop_int = int(stop_at_or_before) if stop_at_or_before and stop_at_or_before.isdigit() else None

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
            reached_start = True
            break

        hit_stop = False
        for m in batch:
            mid = str(m.get("id") or "")
            if stop_int is not None and mid.isdigit() and int(mid) <= stop_int:
                hit_stop = True
                break
            oldest_raw_id = mid or oldest_raw_id
            if (m.get("author") or {}).get("id") == author_id:
                out.append(m)

        if hit_stop:
            break
        before = batch[-1]["id"]
        oldest_raw_id = before
        if len(batch) < batch_size:
            reached_start = True
            break
        time.sleep(0.35)

    out.reverse()
    return out, oldest_raw_id, reached_start


def fetch_author_messages(channel_id: str, author_id: str, headers: dict, limit: int) -> list[dict]:
    """Kompatybilny wrapper zwracający listę od najstarszej do najnowszej."""
    msgs, _oldest, _start = fetch_author_messages_paged(channel_id, author_id, headers, limit)
    return msgs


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


def analyze_discord_message(msg: dict) -> MessageScan:
    """Analizuje wiadomość per załącznik (pomija URL-e cdn.discordapp.com, zachowuje timestampy vhash)."""
    mid = str(msg.get("id") or "")
    published_at = snowflake_timestamp_ms(mid)
    nonce = extract_discord_nonce(msg.get("content"))

    link_keys_set: set[str] = set()
    for url in message_urls(msg):
        host = urlparse(url).netloc.lower()
        if "redgifs.com" in host:
            rg_id = redgifs_id_from_url(url)
            if rg_id:
                link_keys_set.add(f"redgifs:{rg_id}")
        if _is_source_host(url):
            nk = normalized_media_url(url)
            if nk:
                link_keys_set.add(f"url:{nk}")
    link_keys = sorted(link_keys_set)

    attachments = msg.get("attachments") or []
    items: list[AttachmentScan] = []
    unreadable = 0

    for att in attachments:
        url = att.get("url") or att.get("proxy_url")
        if not url:
            unreadable += 1
            continue
        src_url = url if _is_source_host(url) else ""
        downloaded = download_file_within_limit(url)
        if downloaded:
            data, dl_ctype = downloaded
            name = att.get("filename") or url
            ctype = att.get("content_type") or dl_ctype or ""
            analysis = analyze_media(data, name=name, content_type=ctype, source_url=src_url)
            if analysis is not None:
                att_keys = analysis.keys
                vframes = analysis.vhash_frames
            else:
                att_keys = media_fingerprint_keys(
                    data, name=name, content_type=ctype, source_url=src_url
                )
                vframes = []
            items.append(
                AttachmentScan(
                    exact_keys=exact_media_keys(att_keys),
                    perceptual_keys=[
                        k for k in att_keys if k.startswith(("dhash:", "vhash:"))
                    ],
                    vhash_frames=vframes,
                )
            )
        else:
            unreadable += 1
            if src_url:
                nk = normalized_media_url(src_url)
                if nk:
                    items.append(AttachmentScan(exact_keys=[f"url:{nk}"], unreadable=True))
        time.sleep(0.05)

    readable_items = [it for it in items if not it.unreadable]
    extra_links: list[str] = []
    if len(readable_items) == 1 and unreadable == 0 and link_keys:
        # Pojedynczy plik + link źródłowy (np. RedGifs) → wspólny media_id
        merged = list(dict.fromkeys([*readable_items[0].exact_keys, *link_keys]))
        readable_items[0].exact_keys = merged
    elif not items and link_keys:
        items.append(AttachmentScan(exact_keys=link_keys))
    else:
        # Galeria wielozałącznikowa: nie sklejaj linków posta z konkretnym zdjęciem
        extra_links = link_keys

    if not attachments:
        seed_status = "complete" if link_keys else "unavailable"
    elif unreadable == 0 and len(readable_items) == len(attachments):
        seed_status = "complete"
    elif readable_items or link_keys:
        seed_status = "partial"
    else:
        seed_status = "unavailable"

    return MessageScan(
        message_id=mid,
        published_at_ms=published_at,
        discord_nonce=nonce,
        items=items,
        extra_link_keys=extra_links,
        unreadable_attachments=unreadable,
        seed_status=seed_status,
    )


def fingerprint_message(msg: dict) -> set[str]:
    """Zbiór wszystkich kluczy wiadomości (kompatybilny helper dla audytu i testów)."""
    return analyze_discord_message(msg).all_keys


def evaluate_message_duplication(
    scan: MessageScan,
    seen_exact: set[str],
    seen_perceptual: PerceptualIndex,
    *,
    exact_only: bool = False,
) -> tuple[bool, list[tuple[AttachmentScan, bool]]]:
    """Ocenia duplikację każdego załącznika osobno przed aktualizacją stanu `seen`.

    Zwraca `(message_is_deletable_dup, [(item, item_is_any_dup), ...])`.
    Wiadomość z wieloma załącznikami (galeria) jest oznaczana do usunięcia WYŁĄCZNIE wtedy,
    gdy udało się odczytać wszystkie jej załączniki i KAŻDY z nich jest już duplikatem.
    """
    if not scan.items:
        return False, []

    deletable_flags: list[bool] = []
    evaluated: list[tuple[AttachmentScan, bool]] = []

    for item in scan.items:
        if item.unreadable:
            deletable_flags.append(False)
            evaluated.append((item, False))
            continue
        exact_hit = bool(set(item.exact_keys) & seen_exact)
        perc_hit = bool(item.perceptual_keys) and seen_perceptual.matches(item.perceptual_keys)
        any_dup = exact_hit or perc_hit
        deletable_hit = exact_hit if exact_only else any_dup
        deletable_flags.append(deletable_hit)
        evaluated.append((item, any_dup))

    msg_is_dup = (
        scan.unreadable_attachments == 0
        and bool(deletable_flags)
        and all(deletable_flags)
    )
    return msg_is_dup, evaluated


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
    """True gdy wiadomość bez załączników opiera się wyłącznie na martwym linku źródłowym."""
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


def _build_d1_seed_entry(
    channel_id: str,
    scan: MessageScan,
    evaluated: list[tuple[AttachmentScan, bool]],
    *,
    include_publication: bool,
) -> dict | None:
    media_items: list[dict] = []
    for item, is_any_dup in evaluated:
        if item.unreadable and not item.exact_keys:
            continue
        exact_objs = keys_from_fingerprint_list(item.exact_keys)
        # Zasada 2.3: perceptual/vhash zapisujemy wyłącznie dla kanonicznych (nieduplikatów)
        canonical = (not is_any_dup) and (not item.unreadable)
        perc, frames = (
            perceptual_payload(item.perceptual_keys, vhash_frames=item.vhash_frames)
            if canonical
            else ([], [])
        )
        if exact_objs or perc or frames:
            media_items.append(
                {
                    "exact_keys": exact_objs,
                    "canonical": canonical,
                    "perceptual": perc,
                    "vhash_frames": frames,
                }
            )

    for link_key in scan.extra_link_keys:
        exact_objs = keys_from_fingerprint_list([link_key])
        if exact_objs:
            media_items.append({"exact_keys": exact_objs, "canonical": False})

    if not media_items and not include_publication:
        return None

    return {
        "channel_id": channel_id if include_publication else "",
        "message_id": scan.message_id if include_publication else "",
        "published_at": scan.published_at_ms,
        "seed_status": scan.seed_status,
        "source_label": "discord-seed",
        "media_items": media_items,
    }


def clean_channel(
    channel_id: str,
    author_id: str,
    headers: dict,
    limit: int,
    apply: bool,
    *,
    check_dead: bool = True,
    exact_only: bool = False,
    seen_exact: set[str] | None = None,
    seen_perceptual: PerceptualIndex | None = None,
    start_before: str | None = None,
    stop_at_or_before: str | None = None,
) -> dict:
    print(f"\n#{channel_id}", flush=True)
    messages, oldest_raw_id, reached_start = fetch_author_messages_paged(
        channel_id,
        author_id,
        headers,
        limit,
        start_before=start_before,
        stop_at_or_before=stop_at_or_before,
    )
    print(f"  wiadomości feed-bot: {len(messages)}", flush=True)

    local_exact = seen_exact if seen_exact is not None else set()
    local_perc = seen_perceptual if seen_perceptual is not None else PerceptualIndex()

    dup_ids: list[str] = []
    broken_ids: list[str] = []
    posted_seed_keys: set[str] = set()
    d1_seed_messages: list[dict] = []
    reconcile_items: list[dict] = []

    for msg in messages:
        mid = msg["id"]
        scan = analyze_discord_message(msg)
        msg_is_dup, evaluated = evaluate_message_duplication(
            scan, local_exact, local_perc, exact_only=exact_only
        )

        # Aktualizacja stanu `seen` i kluczy do seeda:
        # - elementy unikalne: exact + perceptual (pełna ochrona przed przyszłymi re-uploadami)
        # - elementy będące duplikatami: WYŁĄCZNIE exact (brak dryfu łańcuchowego A≈B≈C)
        for item, item_is_any_dup in evaluated:
            local_exact.update(item.exact_keys)
            posted_seed_keys.update(item.exact_keys)
            if not item_is_any_dup and not item.unreadable:
                local_perc.update(item.perceptual_keys)
                posted_seed_keys.update(item.perceptual_keys)
        local_exact.update(scan.extra_link_keys)
        posted_seed_keys.update(scan.extra_link_keys)

        is_dead = False
        if msg_is_dup:
            dup_ids.append(mid)
            print(f"  DUP  {mid} items={len(scan.items)} keys={sorted(scan.all_keys)[:3]}", flush=True)
        elif check_dead and message_has_broken_reddit_link(msg):
            is_dead = True
            broken_ids.append(mid)
            print(f"  DEAD {mid} {(msg.get('content') or '')[:80]}", flush=True)

        will_be_deleted = apply and (msg_is_dup or is_dead)
        seed_entry = _build_d1_seed_entry(
            channel_id,
            scan,
            evaluated,
            include_publication=not will_be_deleted,
        )
        if seed_entry is not None:
            d1_seed_messages.append(seed_entry)

        if scan.discord_nonce and not will_be_deleted:
            first_perc: list[dict] = []
            first_frames: list[dict] = []
            if len(evaluated) == 1 and not evaluated[0][0].unreadable:
                first_perc, first_frames = perceptual_payload(
                    evaluated[0][0].perceptual_keys, vhash_frames=evaluated[0][0].vhash_frames
                )
            reconcile_items.append(
                {
                    "channel_id": channel_id,
                    "discord_message_id": mid,
                    "discord_nonce": scan.discord_nonce,
                    "perceptual": first_perc,
                    "vhash_frames": first_frames,
                }
            )

    dup_set = set(dup_ids)
    broken_ids = [m for m in broken_ids if m not in dup_set]
    to_delete = list(dict.fromkeys(dup_ids + broken_ids))
    n = delete_messages(channel_id, to_delete, headers, apply)
    print(
        f"  do usunięcia: {len(dup_ids)} dup + {len(broken_ids)} dead"
        + (f" → usunięto {n}" if apply else " (dry-run)")
    )
    next_before = "0" if reached_start else oldest_raw_id
    return {
        "channel": channel_id,
        "scanned": len(messages),
        "dup": len(dup_ids),
        "dead": len(broken_ids),
        "deleted": n,
        "keys": posted_seed_keys,
        "d1_seed_messages": d1_seed_messages,
        "reconcile_items": reconcile_items,
        "next_before": next_before,
    }


def seed_posted(state: StateStore, keys: set[str]) -> int:
    if state.is_remote:
        existing = list(state.fetch_remote(force=True).get("posted") or [])
        before = len(existing)
        existing_set = set(existing)
        delta = [k for k in sorted(keys) if k not in existing_set]
        if delta:
            state.push_remote(posted_add=delta)
        print(f"D1 meta.posted: +{len(delta)} nowych kluczy (było {before})")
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


def sync_d1_seed_and_reconcile(
    client: DedupClient,
    *,
    seed_entries: list[dict],
    reconcile_entries: list[dict],
    do_seed: bool,
    do_reconcile: bool,
) -> None:
    if do_reconcile and reconcile_entries:
        total_rec = 0
        for i in range(0, len(reconcile_entries), 100):
            res = client.reconcile_published(reconcile_entries[i : i + 100])
            if res.get("ok"):
                total_rec += int(res.get("reconciled") or 0)
            else:
                print(f"  Ostrzeżenie reconcile D1: {res}", flush=True)
        print(
            f"D1 reconcile op:<nonce>: sprawdzono={len(reconcile_entries)} domknięto_uncertain={total_rec}",
            flush=True,
        )

    if do_seed and seed_entries:
        total_exact = 0
        total_perc = 0
        total_conflicts = 0
        chunk_size = 50
        for i in range(0, len(seed_entries), chunk_size):
            part = seed_entries[i : i + chunk_size]
            res = client.seed_messages(part)
            if not res.get("ok"):
                # Fallback dla starszego Workera sprzed wdrożenia /v1/fp/seed
                if res.get("error") == "not_found":
                    groups = [
                        [f"{k['type']}:{k['value']}" for k in item.get("exact_keys", [])]
                        for m in part
                        for item in m.get("media_items", [])
                        if item.get("exact_keys")
                    ]
                    legacy = client.migrate_posted(groups=groups)
                    print(f"  D1 legacy migrate fallback: {legacy}", flush=True)
                    continue
                print(f"  Błąd D1 seed ({i}-{i + len(part)}): {res}", flush=True)
                continue
            total_exact += int(res.get("exact_inserted") or 0)
            total_perc += int(res.get("perc_attempted") or 0)
            total_conflicts += int(res.get("conflicts") or 0)
        print(
            f"D1 seed (/v1/fp/seed): wiadomości={len(seed_entries)} "
            f"nowe_exact={total_exact} perceptual/klatki={total_perc} konflikty={total_conflicts}",
            flush=True,
        )


def write_audit_csv(path: str, rows: list[dict]) -> None:
    fields = [
        "channel_id",
        "message_a",
        "message_b",
        "url_a",
        "url_b",
        "kind",
        "distance",
        "key_a",
        "key_b",
        "label",
    ]
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in fields})
    print(f"audit CSV: {path} ({len(rows)} pairs)", flush=True)


def audit_channel(channel_id: str, author_id: str, headers: dict, limit: int) -> list[dict]:
    """Pary exact / near-dup bez usuwania — z bezpośrednimi linkami do wiadomości Discorda."""
    guild_id = fetch_channel_guild_id(channel_id, headers)
    messages = fetch_author_messages(channel_id, author_id, headers, limit)
    entries: list[tuple[str, set[str]]] = []
    for msg in messages:
        fps = fingerprint_message(msg)
        if fps:
            entries.append((msg["id"], fps))
        time.sleep(0.05)

    def msg_link(mid: str) -> str:
        return f"https://discord.com/channels/{guild_id}/{channel_id}/{mid}"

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
                        "url_a": msg_link(ida),
                        "url_b": msg_link(idb),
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
                        "url_a": msg_link(ida),
                        "url_b": msg_link(idb),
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
                        "url_a": msg_link(ida),
                        "url_b": msg_link(idb),
                        "kind": "vhash",
                        "distance": "",
                        "key_a": va[:48],
                        "key_b": vb[0][:48],
                        "label": "",
                    }
                )
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Cleanup, audit & D1 seed for discord-pull channels")
    parser.add_argument("--apply", action="store_true", help="Really delete duplicates/dead links (default is dry-run)")
    parser.add_argument(
        "--exact-only",
        action="store_true",
        help="Only treat 1:1 exact matches (sha256/redgifs/url) as duplicates for deletion — zero visual FP risk",
    )
    parser.add_argument(
        "--cross-channel",
        action="store_true",
        help="Share duplicate detection across all scanned channels (default: per-channel deletion)",
    )
    parser.add_argument(
        "--seed-posted",
        action="store_true",
        help="Seed publications, exact & canonical perceptual/vhash fingerprints into D1 and posted history",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Reconcile uncertain/publishing D1 operations via `-# op:<nonce>` message footers",
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Resume deep historical backfill using D1 seed_cursors (non-destructive; cannot combine with --apply)",
    )
    parser.add_argument(
        "--reset-cursor",
        action="store_true",
        help="Reset D1 seed_cursors before starting --backfill",
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Only scan messages newer than the latest publication recorded in D1 for each channel",
    )
    parser.add_argument("--audit", action="store_true", help="Write near-dup pairs CSV with Discord links (no delete)")
    parser.add_argument("--audit-out", default="audit_pairs.csv", help="CSV path for --audit")
    parser.add_argument("--dups-only", action="store_true", help="Skip dead-link checks (faster for seed/dedup)")
    parser.add_argument("--max", type=int, default=400, help="Max feed-bot messages per channel")
    parser.add_argument("--channel", action="append", help="Only these channel IDs (repeatable)")
    parser.add_argument("--author", default=FEED_BOT_ID, help="Author user id to clean (default: feed-bot)")
    args = parser.parse_args()

    if args.backfill and args.apply:
        raise SystemExit(
            "Błąd: --backfill skanuje starsze paczki historii w głąb kanału i nie może być łączone z --apply "
            "(starszy oryginał mógłby zostać wzięty za duplikat nowszego wpisu)."
        )
    if args.backfill and args.incremental:
        raise SystemExit("Błąd: wybierz jedno z --backfill albo --incremental.")

    token = resolve_token()
    state = StateStore.from_env()
    dedup = create_dedup_client(require_enabled=False)

    headers = {
        "Authorization": f"Bot {token}",
        "User-Agent": "DiscordBot (https://github.com/WojciechGalant1/discord-pull, cleanup)",
        "Content-Type": "application/json",
    }
    me = discord_api("GET", "/users/@me", headers=headers)
    me.raise_for_status()
    actor = me.json()
    flags_desc = [
        "APPLY" if args.apply else "DRY-RUN",
        *(["EXACT-ONLY"] if args.exact_only else []),
        *(["CROSS-CH"] if args.cross_channel else []),
        *(["SEED"] if args.seed_posted else []),
        *(["RECONCILE"] if (args.reconcile or args.seed_posted) else []),
        *(["BACKFILL"] if args.backfill else []),
        *(["INCREMENTAL"] if args.incremental else []),
        *(["DUPS-ONLY"] if args.dups_only else []),
    ]
    print(
        f"Actor {actor.get('username')} ({actor['id']}) cleaning author={args.author} | "
        f"{' + '.join(flags_desc)} | max={args.max}",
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

    shared_exact: set[str] | None = set() if args.cross_channel else None
    shared_perc: PerceptualIndex | None = PerceptualIndex() if args.cross_channel else None

    summary = []
    all_keys: set[str] = set()
    all_d1_seed: list[dict] = []
    all_reconcile: list[dict] = []

    for ch in channels:
        try:
            start_before: str | None = None
            stop_at: str | None = None

            if dedup and args.reset_cursor:
                dedup.set_seed_cursor(ch, reset=True)

            if dedup and (args.backfill or args.incremental):
                cur = dedup.get_seed_cursor(ch)
                if cur.get("ok"):
                    if args.backfill:
                        b_id = cur.get("before_message_id")
                        if b_id == "0":
                            print(f"\n#{ch}\n  backfill zakończony wcześniej (kursor=0) — pomijam", flush=True)
                            continue
                        start_before = b_id
                        if start_before:
                            print(f"  wznawiam backfill przed message_id={start_before}", flush=True)
                    elif args.incremental:
                        stop_at = cur.get("latest_message_id")
                        if stop_at:
                            print(f"  tryb incremental: tylko nowsze niż message_id={stop_at}", flush=True)

            result = clean_channel(
                ch,
                args.author,
                headers,
                args.max,
                args.apply,
                check_dead=not args.dups_only,
                exact_only=args.exact_only,
                seen_exact=shared_exact,
                seen_perceptual=shared_perc,
                start_before=start_before,
                stop_at_or_before=stop_at,
            )
            summary.append(result)
            all_keys |= result.get("keys") or set()
            all_d1_seed.extend(result.get("d1_seed_messages") or [])
            all_reconcile.extend(result.get("reconcile_items") or [])

            if dedup and args.backfill and result.get("next_before") is not None:
                # Zapisz paczkę kanału do D1 przed przesunięciem kursora, żeby uniknąć luki przy przerwaniu
                if args.seed_posted or args.reconcile:
                    sync_d1_seed_and_reconcile(
                        dedup,
                        seed_entries=result.get("d1_seed_messages") or [],
                        reconcile_entries=result.get("reconcile_items") or [],
                        do_seed=args.seed_posted,
                        do_reconcile=(args.reconcile or args.seed_posted),
                    )
                dedup.set_seed_cursor(ch, result["next_before"])
                print(f"  kursor backfill #{ch} → {result['next_before']}", flush=True)
        except Exception as e:
            print(f"  BŁĄD: {e}", flush=True)
            summary.append({"channel": ch, "error": str(e)})

    if args.seed_posted and all_keys:
        seed_posted(state, all_keys)

    # Dla trybów innych niż backfill (który wysyła do D1 per kanał przed zapisem kursora)
    if dedup and not args.backfill and (args.seed_posted or args.reconcile):
        sync_d1_seed_and_reconcile(
            dedup,
            seed_entries=all_d1_seed,
            reconcile_entries=all_reconcile,
            do_seed=args.seed_posted,
            do_reconcile=(args.reconcile or args.seed_posted),
        )

    print("\n=== SUM ===")
    dups = sum(s.get("dup", 0) for s in summary)
    dead = sum(s.get("dead", 0) for s in summary)
    deleted = sum(s.get("deleted", 0) for s in summary)
    print(f"dup={dups} dead={dead} deleted={deleted} media_keys={len(all_keys)}")


if __name__ == "__main__":
    main()
