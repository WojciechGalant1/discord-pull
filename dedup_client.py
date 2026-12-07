"""Klient API /v1/fp/* (trwały indeks dedupu w D1)."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from typing import Any
from urllib.parse import quote

import requests

from media_dedup import exact_media_keys

ALGO_DHASH = "dhash16-v1"
ALGO_VHASH = "vhash-frames-v1"


def get_dedup_backend() -> str:
    """Aktualna wartość z os.environ (po load_dev_vars / $env)."""
    return (os.environ.get("DEDUP_BACKEND") or "json").strip().lower() or "json"


def dedup_enabled() -> bool:
    return get_dedup_backend() in ("d1", "shadow")


def use_d1_decisions() -> bool:
    """True gdy decyzje D1 faktycznie blokują wysyłkę."""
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


def perceptual_payload(keys: list[str]) -> tuple[list[dict], list[dict]]:
    perc: list[dict] = []
    frames: list[dict] = []
    for k in keys:
        if k.startswith("dhash:"):
            perc.append({"type": "dhash", "value": k[6:], "algo": ALGO_DHASH})
        elif k.startswith("vhash:"):
            parts = [p for p in k[6:].split(".") if p]
            for i, h in enumerate(parts):
                frames.append(
                    {
                        "frame_idx": i,
                        "hash": h,
                        "algo": ALGO_VHASH,
                        "timestamp_ms": int(VIDEO_POS_MS[i]) if i < len(VIDEO_POS_MS) else i * 1000,
                    }
                )
    return perc, frames


# Pozycje klatek ~10/50/90% — timestamp przybliżony gdy brak duration
VIDEO_POS_MS = (100, 500, 900)


def request_hash_for_claim(exact_keys: list[dict], channel_id: str | None, media_id: str | None = None) -> str:
    keys = sorted(
        [
            {
                "type": k["type"],
                "value": k["value"],
                "key_strength": k.get("key_strength") or ("weak" if k["type"] == "url" else "strong"),
                "algo": k.get("algo") or "",
            }
            for k in exact_keys
        ],
        key=lambda x: f"{x['type']}:{x['value']}",
    )
    canonical = json.dumps(
        {"exact_keys": keys, "channel_id": channel_id, "media_id": media_id},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    # Worker hashes UTF-8 JSON with same field order — mirror hashClaimPayload structure
    # Worker uses JSON.stringify which keeps object key insertion order from our built object.
    # Rebuild like worker:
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

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.secret}",
            "Content-Type": "application/json",
            "User-Agent": "discord-pull-dedup",
        }

    def _post(self, path: str, body: dict, timeout: int = 60) -> dict:
        r = self.session.post(f"{self.base}{path}", headers=self._headers(), json=body, timeout=timeout)
        try:
            data = r.json()
        except Exception:
            data = {"ok": False, "error": "bad_json", "http_status": r.status_code, "text": r.text[:200]}
        if not isinstance(data, dict):
            data = {"ok": False, "error": "bad_json"}
        data.setdefault("http_status", r.status_code)
        return data

    def _get(self, path: str, timeout: int = 30) -> dict:
        r = self.session.get(f"{self.base}{path}", headers=self._headers(), timeout=timeout)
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

    def begin_publish(self, operation_id: str, request_hash: str, discord_nonce: str | None = None) -> dict:
        return self._post(
            "/v1/fp/begin-publish",
            {
                "operation_id": operation_id,
                "request_hash": request_hash,
                "discord_nonce": discord_nonce,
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

    def lookup_exact(self, type_: str, value: str) -> dict:
        return self._get(f"/v1/fp/exact?type={quote(type_)}&value={quote(value)}")

    def migrate_posted(self, keys: list[str]) -> dict:
        return self._post("/v1/fp/migrate-posted", {"keys": keys}, timeout=120)

    def expire_pending(self) -> dict:
        return self._post("/v1/fp/expire", {})


_CLIENT: DedupClient | None = None


def get_dedup_client() -> DedupClient | None:
    global _CLIENT
    if not dedup_enabled():
        return None
    base = (os.environ.get("STATE_API_URL") or "").rstrip("/")
    secret = (os.environ.get("STATE_SECRET") or "").strip()
    if not base or not secret:
        return None
    if _CLIENT is None:
        _CLIENT = DedupClient(base, secret)
    return _CLIENT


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
