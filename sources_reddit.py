"""Pobieranie i publikacja postów z Reddita (przez archiwum Arctic Shift): subreddity i użytkownicy."""

from __future__ import annotations

import html
import random
import time
from typing import Container
from urllib.parse import urlparse

import requests

from config import (
    ARCTIC_SHIFT_URL,
    FALLBACK_POST_TRIES,
    TOP_DAY_LIMIT,
    USER_HISTORY_PAGES,
    message_header,
)
from http_client import SendResult, request_with_retries
from media_dedup import normalized_media_url, redgifs_id_from_url
from publisher import Publisher
from sources_redgifs import RedGifsClient


def arctic_shift_search(params: dict, label: str) -> list[dict] | None:
    """Pobiera posty z Arctic Shift (jedna warstwa retry: 3 próby, dłuższy backoff przy 422/429)."""
    try:
        res = request_with_retries(
            "GET",
            ARCTIC_SHIFT_URL,
            params=params,
            timeout=30,
            retries=3,
            retry_statuses=(422, 429, 500, 502, 503, 504),
            backoff=2.5,
        )
    except requests.RequestException as exc:
        print(f"Błąd sieci Arctic Shift dla {label}: {exc}")
        return None

    if res.status_code != 200:
        print(f"Błąd Arctic Shift HTTP {res.status_code} dla {label}")
        return None

    try:
        payload = res.json()
    except Exception:
        print(f"Błąd Arctic Shift: nieprawidłowy JSON dla {label}")
        return None
    return [p for p in payload.get("data", []) if isinstance(p, dict) and p.get("id")]


def fetch_top_day_posts(sub_name: str) -> list[dict] | None:
    """Posty z ostatnich 24h posortowane po score (odpowiednik top/?t=day)."""
    seen_posts: dict[str, dict] = {}
    params: dict = {"subreddit": sub_name, "after": "24h", "sort": "desc", "limit": 100}
    for page in range(5):
        batch = arctic_shift_search(params, f"r/{sub_name}")
        if batch is None:
            if page == 0:
                return None
            break
        for post in batch:
            seen_posts[post["id"]] = post
        if len(batch) < 100 or not batch[-1].get("created_utc"):
            break
        params["before"] = batch[-1]["created_utc"]

    return sorted(
        seen_posts.values(),
        key=lambda p: (p.get("score") or 0, p.get("created_utc") or 0),
        reverse=True,
    )


def fetch_older_posts(sub_name: str, posted: Container[str]) -> list[dict] | None:
    """Starsze posty do fallbacku (kilka okien czasowych). None = błąd API."""
    windows = (
        2,
        random.randint(14, 120),
        random.randint(121, 400),
        random.randint(400, 2000),
    )
    saw_success = False
    collected: list[dict] = []
    seen_ids: set[str] = set()
    for before_days in windows:
        params = {"subreddit": sub_name, "sort": "desc", "limit": 100, "before": f"{before_days}d"}
        posts = arctic_shift_search(params, f"r/{sub_name}")
        if posts is None:
            continue
        saw_success = True
        for p in posts:
            if not is_valid_media_post(p) or is_posted(p, posted):
                continue
            pid = p.get("id")
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            collected.append(p)
        if len(collected) >= FALLBACK_POST_TRIES:
            break
    if collected:
        return collected
    return [] if saw_success else None


def unwrap_post_source(post_data: dict) -> dict:
    crossposts = post_data.get("crosspost_parent_list")
    if isinstance(crossposts, list) and crossposts and isinstance(crossposts[0], dict):
        return crossposts[0]
    return post_data


def post_url(source: dict) -> str:
    return html.unescape((source.get("url_overridden_by_dest") or source.get("url") or "").strip())


def extract_gallery_urls(source: dict) -> list[str]:
    metadata = source.get("media_metadata")
    if not isinstance(metadata, dict) or not metadata:
        return []

    gallery_items = (source.get("gallery_data") or {}).get("items") or []
    ordered_ids = [
        item["media_id"]
        for item in gallery_items
        if isinstance(item, dict) and not item.get("is_deleted") and item.get("media_id") in metadata
    ]
    if not ordered_ids:
        ordered_ids = list(metadata.keys())

    urls: list[str] = []
    for media_id in ordered_ids:
        meta = metadata.get(media_id) or {}
        if meta.get("status") != "valid":
            continue
        best = meta.get("s") or {}
        media_url = best.get("gif") or best.get("mp4") or best.get("u")
        if media_url:
            urls.append(html.unescape(media_url))
    return list(dict.fromkeys(urls))


def post_keys(post_data: dict) -> list[str]:
    """Klucze tego samego materiału: ID posta, oryginał crossposta i kanoniczny URL mediów."""
    keys = [post_data["id"]]
    parent = post_data.get("crosspost_parent") or ""
    if parent.startswith("t3_"):
        keys.append(parent[3:])
    source = unwrap_post_source(post_data)
    if source.get("id"):
        keys.append(source["id"])

    url = post_url(source)
    host = urlparse(url).netloc.lower()
    media_key = normalized_media_url(url)
    if media_key:
        keys.append(f"url:{media_key}")

    for gallery_url in extract_gallery_urls(source):
        gallery_key = normalized_media_url(gallery_url)
        if gallery_key:
            keys.append(f"url:{gallery_key}")

    rv = ((source.get("secure_media") or source.get("media") or {}).get("reddit_video")) or {}
    fallback_url = html.unescape((rv.get("fallback_url") or "").strip())
    fallback_key = normalized_media_url(fallback_url)
    if fallback_key:
        keys.append(f"url:{fallback_key}")

    if "redgifs.com" in host:
        keys.append(f"redgifs:{redgifs_id_from_url(url)}")
    return list(dict.fromkeys(keys))


def is_posted(post_data: dict, posted: Container[str]) -> bool:
    """True gdy post jest w pełni obsłużony (częściowa galeria nie blokuje dopięcia zdjęć)."""
    source = unwrap_post_source(post_data)
    gallery = extract_gallery_urls(source)
    if len(gallery) > 1:
        post_id = post_data.get("id")
        if post_id and post_id in posted:
            return True
        parent = post_data.get("crosspost_parent") or ""
        if parent.startswith("t3_") and parent[3:] in posted:
            return True
        if source.get("id") and source["id"] != post_id and source["id"] in posted:
            return True
        url_keys = [f"url:{nk}" for u in gallery if (nk := normalized_media_url(u))]
        return bool(url_keys) and all(k in posted for k in url_keys)
    return any(key in posted for key in post_keys(post_data))


def is_valid_media_post(post_data: dict) -> bool:
    if not post_data or not post_data.get("id"):
        return False
    if post_data.get("removed_by_category"):
        return False

    title = (post_data.get("title") or "").strip()
    if title.lower() in ("[ removed by moderator ]", "[removed]", "[deleted]"):
        return False

    source = unwrap_post_source(post_data)
    if source.get("removed_by_category") or source.get("is_self"):
        return False

    url = post_url(source)
    if not url or "/removed_by_moderator/" in url:
        return False

    if source.get("is_gallery") or source.get("media_metadata") or "reddit.com/gallery/" in url:
        return bool(extract_gallery_urls(source))

    if source.get("is_video") or "v.redd.it/" in url or "redgifs.com/" in url:
        return True

    parsed = urlparse(url)
    if "reddit.com" in parsed.netloc.lower() and "/comments/" in parsed.path.lower():
        return False

    return True


def send_post(
    channel_id: str,
    post_data: dict,
    publisher: Publisher,
    redgifs: RedGifsClient,
    *,
    label: str = "",
) -> SendResult:
    header = message_header(publisher.role_id)
    source = unwrap_post_source(post_data)
    raw_url = post_url(source)
    path_lower = urlparse(raw_url).path.lower()
    post_id = post_data.get("id", "post")

    if source.get("is_gallery") or source.get("media_metadata") or "reddit.com/gallery/" in raw_url:
        gallery_urls = extract_gallery_urls(source)
        if not gallery_urls:
            return SendResult.empty()
        return publisher.send_media(
            channel_id, header, gallery_urls, post_id, source_label=label
        )

    if path_lower.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
        return publisher.send_media(channel_id, header, [raw_url], post_id, source_label=label)

    if path_lower.endswith(".gifv"):
        return publisher.send_media(
            channel_id, header, [raw_url[:-5] + ".mp4"], post_id, source_label=label
        )

    if "redgifs.com/" in raw_url.lower():
        return publisher.send_redgifs(
            channel_id, redgifs_id_from_url(raw_url), header, redgifs.resolve_mp4
        )

    if source.get("is_video") or "v.redd.it/" in raw_url.lower():
        rv = ((source.get("secure_media") or source.get("media") or {}).get("reddit_video")) or {}
        fallback_url = html.unescape(rv.get("fallback_url") or "")
        if fallback_url:
            return publisher.send_media(
                channel_id, header, [fallback_url], post_id, source_label=label
            )
        return SendResult.empty()

    host = urlparse(raw_url).netloc.lower()
    if any(x in host for x in ("redd.it", "reddit.com", "imgur.com", "redgifs.com")):
        return publisher.send_media(channel_id, header, [raw_url], post_id, source_label=label)
    return SendResult.empty()


def send_reddit_posts(
    channel_id: str,
    posts: list[dict],
    publisher: Publisher,
    redgifs: RedGifsClient,
    label: str,
    kind: str,
) -> int:
    sent = 0
    history = publisher.history
    for post in posts:
        if publisher.quota_exhausted:
            break
        if is_posted(post, history):
            continue
        result = send_post(channel_id, post, publisher, redgifs, label=label)
        if result.complete:
            history.mark(post_keys(post))
        if result.success:
            sent += 1
            if result.complete:
                print(f"Wysłano {kind} ({post['id']}, score={post.get('score', '?')}) z {label}")
            else:
                print(
                    f"Częściowo wysłano {kind} ({post['id']}) z {label} — "
                    f"brakujące media przy następnym uruchomieniu"
                )
            time.sleep(1.5)
    return sent


def process_subreddit(
    sub_name: str, channel_id: str, publisher: Publisher, redgifs: RedGifsClient
) -> None:
    label = f"r/{sub_name}"
    top_day_posts = fetch_top_day_posts(sub_name)
    if top_day_posts is None:
        print(f"Nie udało się pobrać TOP dnia dla {label} — przechodzę do fallbacku starszych postów")
    else:
        media_top_day = [p for p in top_day_posts if is_valid_media_post(p)][:TOP_DAY_LIMIT]
        if send_reddit_posts(
            channel_id, list(reversed(media_top_day)), publisher, redgifs, label, "post z TOP dnia"
        ):
            return
    if publisher.quota_exhausted:
        return

    time.sleep(1)
    unseen_old = fetch_older_posts(sub_name, publisher.history)
    if unseen_old is None:
        print(f"Błąd API przy pobieraniu starszych postów dla {label} — pomijam fallback")
        return
    if not unseen_old:
        print(f"Brak nowych i starszych postów dla {label} (sprawdź nazwę subreddita)")
        return
    random.shuffle(unseen_old)
    candidates = unseen_old[:FALLBACK_POST_TRIES]
    if send_reddit_posts(
        channel_id, candidates, publisher, redgifs, label, "starszy post (fallback)"
    ):
        return
    print(
        f"Fallback {label}: sprawdzono {len(candidates)} starszych postów — nic nie wysłano "
        f"(martwe media / duplikaty)"
    )


def process_user(
    author: str, channel_id: str, publisher: Publisher, redgifs: RedGifsClient
) -> None:
    label = f"u/{author}"
    params: dict = {"author": author, "sort": "desc", "limit": 100}
    posts = arctic_shift_search(params, label)
    if posts is None:
        print(f"Nie udało się pobrać postów użytkownika {label}")
        return

    cutoff = time.time() - 24 * 3600
    fresh = [
        p for p in posts if (p.get("created_utc") or 0) >= cutoff and is_valid_media_post(p)
    ][:TOP_DAY_LIMIT]
    if send_reddit_posts(channel_id, list(reversed(fresh)), publisher, redgifs, label, "nowy post"):
        return
    if publisher.quota_exhausted:
        return

    history = publisher.history
    for _ in range(USER_HISTORY_PAGES):
        unseen = [p for p in posts if is_valid_media_post(p) and not is_posted(p, history)]
        if unseen:
            send_reddit_posts(
                channel_id, unseen[:1], publisher, redgifs, label, "starszy post (fallback)"
            )
            return
        if len(posts) < 100 or not posts[-1].get("created_utc"):
            break
        params["before"] = posts[-1]["created_utc"]
        posts = arctic_shift_search(params, label)
        if posts is None:
            print(f"Błąd API przy dalszej historii {label} — przerywam fallback")
            return
        if not posts:
            break
    print(f"Brak niewysłanych postów z mediami dla {label} (sprawdź nazwę użytkownika)")
