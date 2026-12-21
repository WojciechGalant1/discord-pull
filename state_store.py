"""Zarządzanie stanem bota (/state w D1 z OCC lub lokalne JSON) oraz historia wysłanych kluczy."""

from __future__ import annotations

import os
import time
from typing import Iterable

import requests

from config import (
    MAX_HISTORY,
    MEDIA_KEY_PREFIXES,
    ROTATION_FILE,
    SCHEDULE_FILE,
    SOURCES_FILE,
    SOURCES_PER_RUN,
    SOURCE_PREFIXES,
    STATE_FILE,
    is_d1_quota_message,
    read_json,
    source_label,
    write_json_atomic,
)
from http_client import request_with_retries
from media_dedup import EXACT_MEDIA_PREFIXES, PerceptualIndex


def trim_posted_history(history_list: Iterable[str], limit: int = MAX_HISTORY) -> list[str]:
    """Limit ilościowy (bez TTL): najpierw wyrzuca gołe ID postów; klucze mediów zostają dłużej.

    Algorytm zsynchronizowany z worker/store.js `trimPostedHistory` (shared/posted_history.json).
    """
    items = list(dict.fromkeys(history_list))
    if len(items) <= limit:
        return items
    media = [k for k in items if isinstance(k, str) and k.startswith(MEDIA_KEY_PREFIXES)]
    other = [k for k in items if not (isinstance(k, str) and k.startswith(MEDIA_KEY_PREFIXES))]
    media_budget = min(len(media), max(limit // 2, limit - len(other)))
    other_budget = limit - media_budget
    return other[-other_budget:] + media[-media_budget:]


class PostedHistory:
    """Spójna historia wysłanych postów i fingerprintów z szybkim indeksem PerceptualIndex."""

    def __init__(self, initial_items: Iterable[str] = (), *, mark_as_flushed: bool = True) -> None:
        deduped = list(dict.fromkeys(k for k in initial_items if isinstance(k, str) and k))
        self.items: list[str] = deduped
        self.ids: set[str] = set(deduped)
        self.perceptual = PerceptualIndex(deduped)
        self.flushed: set[str] = set(deduped) if mark_as_flushed else set()

    def __contains__(self, key: str) -> bool:
        return key in self.ids

    def mark(self, keys: Iterable[str]) -> None:
        """Dopisuje klucze do historii trwałej (meta.posted / posted.json) oraz indeksów w pamięci."""
        for key in keys:
            if not isinstance(key, str) or not key:
                continue
            if key not in self.ids:
                self.ids.add(key)
                self.items.append(key)
                self.perceptual.add(key)
            elif key not in self.flushed and key not in self.items:
                # Klucz był wczytany tylko z indeksu perceptual D1 — dopisz do delty posted
                self.items.append(key)

    def add_perceptual_only(self, keys: Iterable[str]) -> int:
        """Dodaje klucze dhash:/vhash: z D1 wyłącznie do pamięci (bez pompowania meta.posted)."""
        added = 0
        for key in keys:
            if not isinstance(key, str) or not key:
                continue
            self.perceptual.add(key)
            if key not in self.ids:
                self.ids.add(key)
                added += 1
        return added

    def is_duplicate_media(self, keys: Iterable[str]) -> bool:
        """True gdy dokładny klucz pliku (sha256/url/redgifs) lub perceptual pasuje do historii."""
        key_list = list(keys)
        for k in key_list:
            if isinstance(k, str) and k.startswith(EXACT_MEDIA_PREFIXES) and k in self.ids:
                return True
        return self.perceptual.matches(key_list)

    def pending_delta(self) -> list[str]:
        return list(dict.fromkeys(k for k in self.items if k not in self.flushed))

    def mark_flushed(self, keys: Iterable[str]) -> None:
        self.flushed.update(keys)


class StateStore:
    """Klient stanu bota (/state w Cloudflare Worker + D1 lub lokalne pliki JSON)."""

    def __init__(
        self,
        api_url: str = "",
        secret: str = "",
        *,
        repository: str = "",
        run_interval_minutes: str = "",
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.secret = secret.strip()
        self.repository = repository.strip()
        self.run_interval_minutes = run_interval_minutes.strip()
        self._remote_cache: dict | None = None
        self._session = requests.Session()

    @classmethod
    def from_env(cls) -> "StateStore":
        return cls(
            api_url=os.environ.get("STATE_API_URL", ""),
            secret=os.environ.get("STATE_SECRET", ""),
            repository=os.environ.get("GITHUB_REPOSITORY", ""),
            run_interval_minutes=os.environ.get("RUN_INTERVAL_MINUTES", ""),
        )

    @property
    def is_remote(self) -> bool:
        return bool(self.api_url and self.secret)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.secret}",
            "Content-Type": "application/json",
            "User-Agent": "discord-pull-bot",
        }

    def fetch_remote(self, force: bool = False) -> dict:
        if self._remote_cache is not None and not force:
            return self._remote_cache
        res = request_with_retries(
            "GET",
            f"{self.api_url}/state",
            session=self._session,
            headers=self._headers(),
            timeout=60,
        )
        res.raise_for_status()
        data = res.json()
        if not isinstance(data, dict):
            raise RuntimeError("Nieprawidłowa odpowiedź /state")
        self._remote_cache = data
        return data

    def push_remote(
        self,
        *,
        posted_add: list[str] | None = None,
        rotation: dict | None = None,
        schedule: dict | None = None,
        sources: list | None = None,
        repository: str | None = None,
    ) -> bool:
        """Zapis do D1 z OCC. Zwraca True gdy zapis się powiódł, False przy pominięciu (np. limit D1)."""
        if not any(x is not None for x in (posted_add, rotation, schedule, sources, repository)):
            return True

        for attempt in range(6):
            cache = self.fetch_remote(force=(attempt > 0))
            payload: dict = {"expected_version": cache.get("version", 0)}
            if posted_add is not None:
                payload["posted_add"] = list(posted_add)
            if rotation is not None:
                payload["rotation"] = rotation
            if schedule is not None:
                payload["schedule"] = schedule
            if sources is not None:
                payload["sources"] = sources
            if repository is not None:
                payload["repository"] = repository

            try:
                res = request_with_retries(
                    "PUT",
                    f"{self.api_url}/state",
                    session=self._session,
                    headers=self._headers(),
                    json=payload,
                    timeout=90,
                    retries=3,
                )
            except requests.RequestException as exc:
                if attempt + 1 >= 6:
                    raise
                print(f"Błąd sieci przy zapisie D1 (próba {attempt + 1}/6): {exc}")
                time.sleep(0.5 * (attempt + 1))
                continue

            if res.status_code == 409:
                try:
                    body = res.json()
                except Exception:
                    body = {}
                remote = body.get("state") if isinstance(body, dict) else None
                if not isinstance(remote, dict):
                    self.fetch_remote(force=True)
                else:
                    if not remote.get("posted") and isinstance(self._remote_cache, dict):
                        remote = {**remote, "posted": self._remote_cache.get("posted") or []}
                    self._remote_cache = remote
                print(f"Konflikt wersji stanu D1 (próba {attempt + 1}/6) — ponawiam deltę")
                time.sleep(0.4 * (attempt + 1))
                continue

            if res.status_code >= 400:
                try:
                    err_body = res.json()
                except Exception:
                    err_body = {"text": (res.text or "")[:300]}
                print(f"PUT /state HTTP {res.status_code}: {err_body}")
                if res.status_code in (429, 503) or is_d1_quota_message(err_body):
                    print(
                        "D1 write quota wyczerpany — pomijam zapis /state "
                        "(rotation/schedule/posted dosłane po resecie limitu UTC)."
                    )
                    return False

            res.raise_for_status()
            try:
                data = res.json()
            except Exception:
                data = {}

            if isinstance(data, dict) and isinstance(data.get("state"), dict):
                remote = data["state"]
                if not remote.get("posted") and isinstance(self._remote_cache, dict):
                    remote = {**remote, "posted": list(self._remote_cache.get("posted") or [])}
                if posted_add is not None and isinstance(remote.get("posted"), list):
                    merged = list(dict.fromkeys([*(remote.get("posted") or []), *posted_add]))
                    remote = {**remote, "posted": merged}
                self._remote_cache = remote
            elif self._remote_cache is not None:
                self._remote_cache.update(
                    {k: v for k, v in payload.items() if k not in ("expected_version", "posted_add")}
                )
                if isinstance(data, dict) and "version" in data:
                    self._remote_cache["version"] = data["version"]
            return True

        raise RuntimeError("Nie udało się zapisać stanu D1 po konfliktach wersji (409)")

    def _parse_sources_list(self, raw_sources, owner: str | None = None) -> list[tuple[str, str, str]]:
        if self.repository and owner and owner != self.repository:
            print("Lista źródeł pochodzi z innego repozytorium (kopia z szablonu). Dodaj własne źródła komendą /add.")
            return []
        sources: list[tuple[str, str, str]] = []
        for item in raw_sources or []:
            if not isinstance(item, dict) or item.get("type") not in SOURCE_PREFIXES:
                continue
            source = (item["type"], str(item.get("name") or ""), str(item.get("channel_id") or ""))
            if all(source) and source not in sources:
                sources.append(source)
        return sources

    def load_sources(self) -> list[tuple[str, str, str]]:
        if self.is_remote:
            data = self.fetch_remote()
            return self._parse_sources_list(data.get("sources"), data.get("repository"))
        data = read_json(SOURCES_FILE, {})
        return self._parse_sources_list(data.get("sources"), data.get("repository"))

    def is_reddit_paused(self) -> bool:
        """True gdy tymczasowo wyłączono źródła Reddit (zmienna REDDIT_PAUSED lub /reddit w D1)."""
        env_val = (os.environ.get("REDDIT_PAUSED") or "").strip().lower()
        if env_val in ("1", "true", "yes", "on"):
            return True
        if env_val in ("0", "false", "no", "off"):
            return False
        if self.is_remote:
            return bool(self.fetch_remote().get("reddit_paused"))
        return False

    def state_is_from_other_repo(self) -> bool:
        if not self.repository:
            return False
        if self.is_remote:
            remote = self.fetch_remote()
            owner = remote.get("repository") or (remote.get("rotation") or {}).get("repository")
        else:
            owner = read_json(ROTATION_FILE, {}).get("repository")
        return bool(owner) and owner != self.repository

    def _pending_cache_path(self) -> str:
        cache_dir = os.environ.get("DEDUP_CACHE_DIR") or ".dedup_cache"
        return os.path.join(cache_dir, "pending_posted.json")

    def _load_cached_pending(self) -> list[str]:
        path = self._pending_cache_path()
        if not os.path.isfile(path):
            return []
        try:
            data = read_json(path, [])
            return [k for k in data if isinstance(k, str) and k] if isinstance(data, list) else []
        except Exception:
            return []

    def _save_cached_pending(self, delta: list[str]) -> None:
        path = self._pending_cache_path()
        try:
            if not delta:
                if os.path.isfile(path):
                    os.unlink(path)
                return
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            write_json_atomic(path, delta)
        except Exception as exc:
            print(f"Ostrzeżenie: nie zapisano bufora pending_posted: {exc}")

    def load_posted_history(self, *, fresh: bool = False) -> PostedHistory:
        if fresh:
            return PostedHistory((), mark_as_flushed=True)
        if self.is_remote:
            raw = self.fetch_remote().get("posted") or []
        else:
            raw = read_json(STATE_FILE, [])
        if not isinstance(raw, list):
            raise RuntimeError(f"Historia posted musi być listą (jest {type(raw).__name__})")
        history = PostedHistory(raw, mark_as_flushed=True)
        if self.is_remote:
            cached_pending = self._load_cached_pending()
            if cached_pending:
                history.mark(cached_pending)
                print(f"Wczytano {len(history.pending_delta())} zbuforowanych kluczy z cache po limicie D1")
        return history

    def load_rotation_index(self) -> int:
        if self.is_remote:
            value = (self.fetch_remote().get("rotation") or {}).get("next_index", 0)
        else:
            value = read_json(ROTATION_FILE, {}).get("next_index", 0)
        return value if isinstance(value, int) and value >= 0 else 0

    def rotation_payload(self, index: int) -> dict:
        state: dict = {"next_index": index}
        if self.repository:
            state["repository"] = self.repository
        return state

    def build_schedule(
        self,
        sources: list[tuple[str, str, str]],
        next_index: int,
        *,
        sources_per_run: int = SOURCES_PER_RUN,
    ) -> dict:
        if self.is_remote:
            previous = (self.fetch_remote().get("schedule") or {}).get("interval_minutes")
        else:
            previous = read_json(SCHEDULE_FILE, {}).get("interval_minutes")
        interval = (
            int(self.run_interval_minutes)
            if self.run_interval_minutes.isdigit()
            else previous or 10
        )
        n = len(sources) or 1
        return {
            "last_run": int(time.time()),
            "interval_minutes": interval,
            "sources_per_run": sources_per_run,
            "sources": [
                {
                    "source": source_label(kind, name),
                    "channel_id": str(channel_id),
                    "queue_offset": (i - next_index) % n,
                    "runs_ahead": ((i - next_index) % n) // sources_per_run,
                }
                for i, (kind, name, channel_id) in enumerate(sources)
            ],
        }

    def save_progress(
        self,
        history: PostedHistory,
        index: int | None = None,
        schedule: dict | None = None,
    ) -> None:
        """Zapisuje deltę posted + opcjonalnie rotation i schedule."""
        if self.is_remote:
            delta = history.pending_delta()
            saved = self.push_remote(
                posted_add=delta if delta else None,
                rotation=self.rotation_payload(index) if index is not None else None,
                schedule=schedule,
            )
            if saved:
                if delta:
                    history.mark_flushed(delta)
                self._save_cached_pending([])
            elif delta:
                self._save_cached_pending(delta)
            return

        trimmed = trim_posted_history(history.items)
        write_json_atomic(STATE_FILE, trimmed)
        history.mark_flushed(trimmed)
        if index is not None:
            write_json_atomic(ROTATION_FILE, self.rotation_payload(index))
        if schedule is not None:
            write_json_atomic(SCHEDULE_FILE, schedule)
