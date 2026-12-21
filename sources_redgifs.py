"""Pobieranie i publikacja materiałów z API RedGifs (nisze oraz linki z Reddita)."""

from __future__ import annotations

import random
import time

import requests

from config import (
    REDGIFS_CANDIDATE_TRIES,
    REDGIFS_TOP_EXTRA_PAGES,
    REDGIFS_TOP_MAX_PAGE,
    TOP_DAY_LIMIT,
    message_header,
)
from http_client import download_file_within_limit, get_http_session, request_with_retries
from media_dedup import is_valid_upload_video
from publisher import Publisher
from state_store import PostedHistory


def redgifs_key(gif: dict) -> str:
    return f"redgifs:{(gif.get('id') or '').strip().lower()}"


class RedGifsClient:
    """Klient API v2 RedGifs z odświeżaniem tymczasowego tokenu Bearer."""

    def __init__(self) -> None:
        self._token: str | None = None
        self._session = get_http_session()

    def get_token(self) -> str | None:
        if self._token:
            return self._token
        try:
            res = request_with_retries(
                "GET",
                "https://api.redgifs.com/v2/auth/temporary",
                session=self._session,
                timeout=10,
                retries=2,
            )
            if res.status_code == 200:
                self._token = (res.json() or {}).get("token")
        except requests.RequestException:
            pass
        except Exception:
            pass
        return self._token

    def api_get(self, path: str, params: dict | None = None) -> dict | None:
        for attempt in range(2):
            token = self.get_token()
            if not token:
                return None
            try:
                res = request_with_retries(
                    "GET",
                    f"https://api.redgifs.com/v2/{path}",
                    session=self._session,
                    headers={"Authorization": f"Bearer {token}"},
                    params=params,
                    timeout=15,
                    retries=2,
                )
            except requests.RequestException as exc:
                print(f"Błąd sieci RedGifs dla {path}: {exc}")
                return None
            if res.status_code == 401 and attempt == 0:
                self._token = None
                continue
            if res.status_code != 200:
                print(f"Błąd RedGifs HTTP {res.status_code} dla {path}")
                return None
            try:
                return res.json()
            except Exception:
                return None
        return None

    def fetch_niche(
        self, niche: str, order: str = "hot", page: int = 1
    ) -> tuple[list[dict] | None, int]:
        """Zwraca `(filmy, liczba_stron)` dla niszy, taga (`tag:...`) lub użytkownika (`user:...`), albo `(None, 0)`."""
        if niche.startswith("tag:"):
            tag = niche[4:]
            api_order = "top7" if order == "hot" else ("top28" if order == "top" else order)
            data = self.api_get(
                "gifs/search",
                {"tags": tag, "order": api_order, "count": 40, "page": page, "type": "g"},
            )
        elif niche.startswith("user:"):
            username = niche[5:]
            api_order = "new" if order == "hot" else order
            data = self.api_get(
                f"users/{username}/search",
                {"order": api_order, "count": 40, "page": page, "type": "g"},
            )
        else:
            data = self.api_get(f"niches/{niche}/gifs", {"order": order, "count": 40, "page": page})
        if data is None:
            return None, 0
        gifs = [
            gif
            for gif in data.get("gifs", [])
            if isinstance(gif, dict)
            and gif.get("id")
            and not gif.get("promoted")
            and gif.get("published", True)
        ]
        return gifs, data.get("pages") or 1

    def fetch_top_unseen(self, niche: str, history: PostedHistory) -> list[dict] | None:
        """Niewysłane z order=top — strona 1 + kilka losowych głębszych stron."""
        gifs, pages = self.fetch_niche(niche, "top", 1)
        if gifs is None:
            return None

        by_id: dict[str, dict] = {}
        for g in gifs:
            key = redgifs_key(g)
            if key not in history:
                by_id[key] = g

        max_page = min(pages, REDGIFS_TOP_MAX_PAGE)
        if max_page >= 2:
            extra = random.sample(
                range(2, max_page + 1),
                k=min(REDGIFS_TOP_EXTRA_PAGES, max_page - 1),
            )
            for page in extra:
                more, _ = self.fetch_niche(niche, "top", page)
                if more is None:
                    continue
                for g in more:
                    key = redgifs_key(g)
                    if key not in history and key not in by_id:
                        by_id[key] = g

        return list(by_id.values())

    def resolve_mp4(self, gif_id: str, urls: dict | None = None) -> bytes | None:
        if urls is None:
            data = self.api_get(f"gifs/{gif_id}")
            if data is None:
                return None
            urls = (data.get("gif") or {}).get("urls") or {}

        dl_headers = {"Referer": "https://www.redgifs.com/"}
        for quality in ("hd", "sd"):
            mp4_url = urls.get(quality)
            if not mp4_url:
                continue
            downloaded = download_file_within_limit(mp4_url, headers=dl_headers)
            if not downloaded:
                continue
            video_bytes, ctype = downloaded
            if is_valid_upload_video(video_bytes, name=mp4_url, content_type=ctype or "video/mp4"):
                return video_bytes
        return None

    def _try_send_candidates(
        self, niche: str, channel_id: str, candidates: list[dict], publisher: Publisher
    ) -> bool:
        header = message_header(publisher.role_id)
        for gif in candidates[:REDGIFS_CANDIDATE_TRIES]:
            if publisher.quota_exhausted:
                return False
            if publisher.send_redgifs(
                channel_id, gif["id"], header, self.resolve_mp4, gif.get("urls")
            ):
                print(f"Wysłano film {gif['id']} z niszy RedGifs {niche}")
                time.sleep(1.5)
                return True
        return False

    def process_niche(self, niche: str, channel_id: str, publisher: Publisher) -> None:
        gifs, _ = self.fetch_niche(niche)
        if gifs is None:
            print(f"Nie udało się pobrać filmów z niszy RedGifs {niche}")
            return

        history = publisher.history
        unseen = [g for g in gifs if redgifs_key(g) not in history]
        hot = [g for g in gifs[:TOP_DAY_LIMIT] if redgifs_key(g) not in history]
        candidates: list[dict] = []
        for pool in (hot, unseen):
            for gif in pool:
                if gif not in candidates:
                    candidates.append(gif)

        if candidates and self._try_send_candidates(niche, channel_id, candidates, publisher):
            return
        if publisher.quota_exhausted:
            return

        print(f'Brak udanej wysyłki z "hot" w niszy {niche} — fallback order=top (szerszy katalog)')
        top_unseen = self.fetch_top_unseen(niche, history)
        if top_unseen is None:
            print(f"Błąd API RedGifs (top) dla niszy {niche} — pomijam fallback")
            return
        if not top_unseen:
            print(f"Brak nowych filmów w niszy RedGifs {niche}, także wśród najpopularniejszych")
            return
        random.shuffle(top_unseen)
        if self._try_send_candidates(niche, channel_id, top_unseen, publisher):
            return
        print(
            f"Nie udało się wysłać filmu z niszy RedGifs {niche} "
            f"(hot + top, do {REDGIFS_CANDIDATE_TRIES} prób na pulę)"
        )
