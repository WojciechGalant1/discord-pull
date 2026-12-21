"""Klient API /v1/fp/* (trwały indeks dedupu w Cloudflare D1) oraz lokalny cache perceptual."""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any
from urllib.parse import quote
import uuid

import requests

from http_client import request_with_retries
from media_dedup import exact_media_keys

ALGO_DHASH = "dhash16-v1"
ALGO_VHASH = "vhash-frames-v1"
# Przybliżone timestampy awaryjne (gdy przekazywany jest sam string vhash: bez metadanych ffprobe)
VIDEO_FALLBACK_POS_MS = (1000, 5000, 9000)


def get_dedup_backend() -> str:
    """Obsługiwane tryby: 'json' (domyślny) oraz 'd1'."""
    raw = (os.environ.get("DEDUP_BACKEND") or "json").strip().lower()
    return "d1" if raw == "d1" else "json"


def dedup_enabled() -> bool:
    return get_dedup_backend() == "d1"


def new_operation_id() -> str:
    return str(uuid.uuid4())


def new_lease_owner() -> str:
    return str(uuid.uuid4())


def keys_from_fingerprint_list(keys: list[str]) -> list[dict]:
    """Zamienia sha256:/url:/redgifs: na obiekty exact_keys."""
    out: list[dict] = []
    for k in exact_media_keys(keys):
        if k.startswith("sha256:"):
            out.append({"type": "sha256", "value": k[7:], "key_strength": "strong", "algo": ""})
        elif k.startswith("url:"):
            out.append({"type": "url", "value": k[4:], "key_strength": "weak", "algo": ""})
        elif k.startswith("redgifs:"):
            out.append({"type": "redgifs", "value": k[8:].lower(), "key_strength": "strong", "algo": ""})
    return out


def perceptual_payload(
    keys: list[str], vhash_frames: list[dict] | None = None
) -> tuple[list[dict], list[dict]]:
    """Buduje listy perceptual (dhash) i vhash_frames do zapisu w D1."""
    perc: list[dict] = []
    frames: list[dict] = []
    for k in keys:
        if k.startswith("dhash:"):
            perc.append({"type": "dhash", "value": k[6:], "algo": ALGO_DHASH})

    if vhash_frames:
        for f in vhash_frames:
            h = str(f.get("hash") or "")
            if not h:
                continue
            idx = int(f["frame_idx"])
            frames.append(
                {
                    "frame_idx": idx,
                    "hash": h,
                    "algo": str(f.get("algo") or ALGO_VHASH),
                    "timestamp_ms": int(f.get("timestamp_ms", idx * 1000)),
                }
            )
        return perc, frames

    for k in keys:
        if k.startswith("vhash:"):
            # Zachowaj oryginalny indeks klatki (0/1/2), nawet jeśli jedna z klatek była pusta
            for i, h in enumerate(k[6:].split(".")):
                if not h:
                    continue
                frames.append(
                    {
                        "frame_idx": i,
                        "hash": h,
                        "algo": ALGO_VHASH,
                        "timestamp_ms": VIDEO_FALLBACK_POS_MS[i]
                        if i < len(VIDEO_FALLBACK_POS_MS)
                        else i * 1000,
                    }
                )
    return perc, frames


def request_hash_for_claim(
    exact_keys: list[dict], channel_id: str | None, media_id: str | None = None
) -> str:
    keys = sorted(
        [
            {
                "type": k["type"],
                "value": k["value"].lower() if k["type"] == "redgifs" else k["value"],
                "key_strength": k.get("key_strength") or ("weak" if k["type"] == "url" else "strong"),
                "algo": k.get("algo") or "",
            }
            for k in exact_keys
        ],
        key=lambda x: f"{x['type']}:{x['value']}",
    )
    canonical = json.dumps(
        {
            "exact_keys": keys,
            "channel_id": channel_id,
            "media_id": media_id,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class DedupClient:
    def __init__(self, base_url: str, secret: str):
        self.base = base_url.rstrip("/")
        self.secret = secret
        self.session = requests.Session()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.secret}",
            "Content-Type": "application/json",
            "User-Agent": "discord-pull-dedup",
        }

    def _post(self, path: str, body: dict, timeout: int = 60, retries: int = 3) -> dict:
        """POST z ponowieniami przy błędach sieci / 429 / 5xx (idempotentne po operation_id)."""
        try:
            r = request_with_retries(
                "POST",
                f"{self.base}{path}",
                session=self.session,
                headers=self._headers(),
                json=body,
                timeout=timeout,
                retries=retries,
                backoff=1.0,
            )
        except requests.RequestException as exc:
            return {"ok": False, "error": "network", "reason": str(exc)[:200]}

        try:
            data = r.json()
        except Exception:
            data = {"ok": False, "error": "bad_json", "http_status": r.status_code, "text": r.text[:200]}
        if not isinstance(data, dict):
            data = {"ok": False, "error": "bad_json"}
        data.setdefault("http_status", r.status_code)
        return data

    def _get(self, path: str, timeout: int = 30, retries: int = 3) -> dict:
        try:
            r = request_with_retries(
                "GET",
                f"{self.base}{path}",
                session=self.session,
                headers=self._headers(),
                timeout=timeout,
                retries=retries,
                backoff=1.0,
            )
        except requests.RequestException as exc:
            return {"ok": False, "error": "network", "reason": str(exc)[:200]}

        try:
            data = r.json()
        except Exception:
            data = {"ok": False, "error": "bad_json", "http_status": r.status_code}
        if not isinstance(data, dict):
            data = {"ok": False, "error": "bad_json"}
        data.setdefault("http_status", r.status_code)
        return data

    def claim(self, operation_id: str, exact_keys: list[dict], channel_id: str, claimed_by: str) -> dict:
        return self._post(
            "/v1/fp/claim",
            {
                "operation_id": operation_id,
                "exact_keys": exact_keys,
                "channel_id": str(channel_id),
                "claimed_by": claimed_by,
            },
        )

    def release(self, operation_id: str, request_hash: str) -> dict:
        return self._post("/v1/fp/release", {"operation_id": operation_id, "request_hash": request_hash})

    def begin_publish(
        self,
        operation_id: str,
        request_hash: str,
        *,
        discord_nonce: str | None = None,
        lease_owner: str | None = None,
        lease_version: int | None = None,
    ) -> dict:
        return self._post(
            "/v1/fp/begin-publish",
            {
                "operation_id": operation_id,
                "request_hash": request_hash,
                "discord_nonce": discord_nonce,
                "lease_owner": lease_owner,
                "lease_version": lease_version,
            },
        )

    def finalize(
        self,
        *,
        operation_id: str,
        request_hash: str,
        outcome: str,
        channel_id: str | None = None,
        discord_message_id: str | None = None,
        source_label: str = "",
        lease_owner: str | None = None,
        lease_version: int | None = None,
        perceptual: list[dict] | None = None,
        vhash_frames: list[dict] | None = None,
    ) -> dict:
        return self._post(
            "/v1/fp/finalize",
            {
                "operation_id": operation_id,
                "request_hash": request_hash,
                "outcome": outcome,
                "channel_id": channel_id,
                "discord_message_id": discord_message_id,
                "source_label": source_label,
                "lease_owner": lease_owner,
                "lease_version": lease_version,
                "perceptual": perceptual or [],
                "vhash_frames": vhash_frames or [],
            },
        )

    def remember_exact(self, exact_keys: list[dict], media_id: str | None = None) -> dict:
        body: dict[str, Any] = {"exact_keys": exact_keys}
        if media_id:
            body["media_id"] = media_id
        return self._post("/v1/fp/remember-exact", body)

    def acquire_lease(self, channel_id: str, lease_owner: str, ttl_ms: int = 180_000) -> dict:
        return self._post(
            "/v1/fp/lease/acquire",
            {"channel_id": str(channel_id), "lease_owner": lease_owner, "ttl_ms": ttl_ms},
        )

    def release_lease(self, channel_id: str, lease_owner: str, lease_version: int) -> dict:
        return self._post(
            "/v1/fp/lease/release",
            {
                "channel_id": str(channel_id),
                "lease_owner": lease_owner,
                "lease_version": lease_version,
            },
        )

    def decision(self, **kwargs) -> dict:
        return self._post("/v1/fp/decision", kwargs)

    def migrate_posted(
        self, keys: list[str] | None = None, *, groups: list[list[str]] | None = None
    ) -> dict:
        body: dict[str, Any] = {}
        if keys:
            body["keys"] = keys
        if groups:
            body["groups"] = groups
        return self._post("/v1/fp/migrate-posted", body, timeout=120)

    def seed_messages(self, messages: list[dict]) -> dict:
        return self._post("/v1/fp/seed", {"messages": messages}, timeout=120)

    def get_seed_cursor(self, channel_id: str) -> dict:
        return self._get(f"/v1/fp/seed/cursor?channel_id={quote(str(channel_id))}")

    def set_seed_cursor(
        self, channel_id: str, before_message_id: str | None = None, *, reset: bool = False
    ) -> dict:
        return self._post(
            "/v1/fp/seed/cursor",
            {
                "channel_id": str(channel_id),
                "before_message_id": before_message_id,
                "reset": reset,
            },
        )

    def reconcile_published(self, items: list[dict]) -> dict:
        return self._post("/v1/fp/reconcile/published", {"items": items}, timeout=90)

    def expire_pending(self) -> dict:
        return self._post("/v1/fp/expire", {})

    def list_perceptual(self, *, after_id: int | None = None, since: int = 0, limit: int = 10000) -> dict:
        body: dict[str, Any] = {"type": "dhash", "algo": ALGO_DHASH, "limit": limit, "since_updated_at": since}
        if after_id is not None:
            body["after_id"] = after_id
        return self._post("/v1/fp/perceptual/list", body, timeout=90)

    def list_vhash_frames(self, *, after_id: int | None = None, since: int = 0, limit: int = 20000) -> dict:
        body: dict[str, Any] = {"algo": ALGO_VHASH, "limit": limit, "since_created_at": since}
        if after_id is not None:
            body["after_id"] = after_id
        return self._post("/v1/fp/vhash/list", body, timeout=90)


def create_dedup_client(*, require_enabled: bool = True) -> DedupClient | None:
    """Tworzy klienta D1 dedup gdy skonfigurowano STATE_API_URL/STATE_SECRET.

    `require_enabled=False` pozwala narzędziom administracyjnym (cleanup/seed) pisać do D1
    nawet wtedy, gdy w lokalnej powłoce nie ustawiono DEDUP_BACKEND=d1.
    """
    if require_enabled and not dedup_enabled():
        return None
    base = (os.environ.get("STATE_API_URL") or "").rstrip("/")
    secret = (os.environ.get("STATE_SECRET") or "").strip()
    if not base or not secret:
        return None
    return DedupClient(base, secret)


def classify_discord_error(status_code: int | None, *, after_send: bool) -> str:
    """Zwraca hard_fail | ambiguous | retry."""
    if status_code is None:
        return "ambiguous"
    if status_code in (400, 401, 403, 404):
        return "hard_fail"
    if status_code == 429:
        return "retry"
    if status_code >= 500:
        return "ambiguous"
    if after_send and status_code != 200:
        return "ambiguous"
    return "hard_fail"


# ---------------------------------------------------------------------------
# Indeks perceptual z D1 (dhash obrazów + klatki vhash wideo)
# ---------------------------------------------------------------------------

_CACHE_VERSION = 1


def _cache_path() -> str:
    d = os.environ.get("DEDUP_CACHE_DIR") or ".dedup_cache"
    return os.path.join(d, "perceptual_index.json")


def _load_cache() -> dict:
    try:
        with open(_cache_path(), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("version") == _CACHE_VERSION:
            data.setdefault("dhash", {})
            data.setdefault("vhash", {})
            return data
    except Exception:
        pass
    return {"version": _CACHE_VERSION, "dhash_after": 0, "vhash_after": 0, "dhash": {}, "vhash": {}}


def _save_cache(cache: dict) -> None:
    path = _cache_path()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception as exc:
        print(f"Ostrzeżenie: nie zapisano cache perceptual: {exc}")


def _sync_rows(fetch, cursor_key: str, cache: dict, on_row, *, page_limit: int) -> bool:
    """Pobiera przyrost; True gdy Worker obsługuje kursor rowid (cache można zapisać)."""
    after = int(cache.get(cursor_key) or 0)
    since = 0
    rowid_mode = True
    for _ in range(200):
        res = (
            fetch(after_id=after, since=since, limit=page_limit)
            if rowid_mode
            else fetch(since=since, limit=page_limit)
        )
        if not res.get("ok"):
            raise RuntimeError(f"D1 list error: {res.get('error')} {res.get('reason') or ''}".strip())
        rows = res.get("rows") or []
        if res.get("cursor") != "rowid":
            if rowid_mode:
                rowid_mode = False
                after = 0
        for r in rows:
            on_row(r)
        if not rows:
            break
        if rowid_mode:
            after = max(int(r.get("rid") or 0) for r in rows)
            cache[cursor_key] = after
        else:
            ts_field = "updated_at" if "updated_at" in rows[0] else "created_at"
            new_since = max(int(r.get(ts_field) or 0) for r in rows)
            if new_since <= since:
                break
            since = new_since
        if len(rows) < page_limit:
            break
    return rowid_mode


_PERC_PAGE_LIMIT = 10000
_VHASH_PAGE_LIMIT = 20000


def load_perceptual_index(client: DedupClient) -> set[str]:
    """Zwraca klucze dhash:/vhash: wszystkich opublikowanych mediów z D1."""
    cache = _load_cache()
    dhash: dict[str, list[str]] = cache["dhash"]
    vhash: dict[str, dict[str, str]] = cache["vhash"]

    def on_dhash(r: dict) -> None:
        mid, val = str(r.get("media_id") or ""), str(r.get("value") or "")
        if mid and val:
            lst = dhash.setdefault(mid, [])
            if val not in lst:
                lst.append(val)

    def on_frame(r: dict) -> None:
        mid, h = str(r.get("media_id") or ""), str(r.get("hash") or "")
        if mid and h:
            vhash.setdefault(mid, {})[str(r.get("frame_idx"))] = h

    rowid_ok = _sync_rows(
        client.list_perceptual, "dhash_after", cache, on_dhash, page_limit=_PERC_PAGE_LIMIT
    )
    rowid_ok = (
        _sync_rows(
            client.list_vhash_frames, "vhash_after", cache, on_frame, page_limit=_VHASH_PAGE_LIMIT
        )
        and rowid_ok
    )
    if rowid_ok:
        _save_cache(cache)

    keys: set[str] = set()
    for vals in dhash.values():
        for v in vals:
            keys.add(v if v.startswith("dhash:") else f"dhash:{v}")
    for frames in vhash.values():
        ordered = [frames[k] for k in sorted(frames, key=lambda x: int(x) if str(x).isdigit() else 0)]
        if ordered:
            keys.add("vhash:" + ".".join(ordered))
    return keys
