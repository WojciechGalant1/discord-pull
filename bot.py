import html
import io
import json
import os
import random
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import requests

from media_dedup import (
    DHASH_MAX_DISTANCE,
    DHASH_SIZE,
    EXACT_MEDIA_PREFIXES,
    MIN_HASH_BITS,
    VIDEO_DHASH_MAX_DISTANCE,
    VIDEO_HASH_POSITIONS,
    VIDEO_HINT_EXTS,
    VIDEO_MIN_FRAME_MATCHES,
    UNSUPPORTED_VIDEO_EXTS,
    classify_media,
    exact_media_keys,
    image_dhash_key,
    is_known_dhash,
    is_unsupported_video_hint,
    is_valid_upload_video,
    is_video_media,
    media_fingerprint_keys,
    media_hash_key,
    normalized_media_url,
    openable_image,
    perceptual_keys_known,
    pillow_available,
    redgifs_id_from_url,
    video_perceptual_keys,
)

@dataclass(frozen=True)
class SendResult:
    """Wynik wysyłki posta/mediów — partial gallery nie oznacza całego posta."""

    success: bool  # przynajmniej jedna paczka poszła na Discorda
    complete: bool  # wszystkie media wysłane lub świadomie pominięte (dup/martwe)

    def __bool__(self) -> bool:
        return self.success

    @staticmethod
    def empty() -> "SendResult":
        return SendResult(False, False)

STATE_FILE = "posted.json"
ROTATION_FILE = "rotation.json"
SCHEDULE_FILE = "schedule.json"
SOURCES_FILE = "sources.json"
_SHARED_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shared")


def _load_posted_history_config() -> dict:
    """Wspólne limity z shared/posted_history.json (te same co worker/store.js)."""
    path = os.path.join(_SHARED_DIR, "posted_history.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


_POSTED_CFG = _load_posted_history_config()
# ID posta + url/redgifs/sha256/dhash/vhash; przycinanie chroni klucze mediów (patrz trim_posted_history)
MAX_HISTORY = int(_POSTED_CFG["max_history"])
MEDIA_KEY_PREFIXES = tuple(_POSTED_CFG["media_key_prefixes"])
SOURCES_PER_RUN = 5  # Ile kolejnych źródeł z kolejki obsłużyć w jednym przebiegu
TOP_DAY_LIMIT = 5  # Ile najlepszych postów z TOP dnia (top/?t=day) sprawdzać w każdym przebiegu
# Ile starszych postów próbować, gdy media z pierwszego fallbacku są martwe (404 i.redd.it itd.)
FALLBACK_POST_TRIES = 5
MAX_UPLOAD_BYTES = int(9.5 * 1024 * 1024)  # Bezpieczny limit załącznika na serwerze bez boostów (10 MiB)
ARCTIC_SHIFT_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
REDGIFS_TOP_MAX_PAGE = 40  # Głębsze strony order=top (≈ szersze „okno” katalogu niszy)
REDGIFS_TOP_EXTRA_PAGES = 3  # Ile dodatkowych losowych stron top poza stroną 1
USER_HISTORY_PAGES = 5  # Ile stron (po 100 postów) historii użytkownika Reddita przeszukać w fallbacku
MAX_FILES_PER_MESSAGE = 10  # Limit załączników w jednej wiadomości Discorda
SUPPRESS_EMBEDS = 1 << 2  # Flaga wiadomości Discorda: bez podglądów linków (załączniki zostają)
MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
}
ROLE_ID = ""  # Pusty tekst wyłącza oznaczanie roli w postach
SOURCE_PREFIXES = {"reddit": "r/", "user": "u/", "redgifs": "redgifs/"}

def load_dev_vars():
    """Wczytaj lokalne .dev.vars do os.environ (nie nadpisuje już ustawionych zmiennych)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dev.vars")
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        pass


load_dev_vars()

DISCORD_API = "https://discord.com/api/v10"
DISCORD_TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
DISCORD_HEADERS = {
    "Authorization": f"Bot {DISCORD_TOKEN}",
    "User-Agent": "DiscordBot (https://github.com/WojciechGalant1/discord-pull, 1.0)",
}
# Przekazywane przez Cloudflare Worker: co ile minut uruchamia bota oraz źródło wybrane w /post
RUN_INTERVAL_MINUTES = os.environ.get("RUN_INTERVAL_MINUTES", "").strip()
ONLY_SOURCE = os.environ.get("ONLY_SOURCE", "").strip()
REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "").strip()
# Hybryda: stan w Cloudflare D1 przez Worker /state (bez commitów do gita)
STATE_API_URL = os.environ.get("STATE_API_URL", "").rstrip("/")
STATE_SECRET = os.environ.get("STATE_SECRET", "").strip()

_REDGIFS_TOKEN = None
_REMOTE_STATE_CACHE: dict | None = None
# Klucze już zsynchronizowane z D1 — save_progress wysyła tylko delty (posted_add)
_POSTED_FLUSHED_KEYS: set[str] | None = None
REDGIFS_CANDIDATE_TRIES = 5


def use_remote_state() -> bool:
    return bool(STATE_API_URL and STATE_SECRET)


def _state_headers() -> dict:
    return {
        "Authorization": f"Bearer {STATE_SECRET}",
        "Content-Type": "application/json",
        "User-Agent": "discord-pull-bot",
    }


def request_with_retries(
    method: str,
    url: str,
    *,
    retries: int = 3,
    retry_statuses: tuple[int, ...] = (429, 500, 502, 503, 504),
    timeout: float = 30,
    **kwargs,
) -> requests.Response:
    """HTTP z ponawianiem przy błędach sieci, 429 i 5xx."""
    last_exc: Exception | None = None
    response: requests.Response | None = None
    for attempt in range(retries):
        try:
            response = requests.request(method, url, timeout=timeout, **kwargs)
            if response.status_code in retry_statuses and attempt + 1 < retries:
                wait = 0.5 * (2**attempt)
                if response.status_code == 429:
                    try:
                        wait = float(response.json().get("retry_after", wait))
                    except Exception:
                        pass
                time.sleep(wait + 0.1)
                continue
            return response
        except requests.RequestException as exc:
            last_exc = exc
            if attempt + 1 >= retries:
                raise
            time.sleep(0.5 * (2**attempt))
    if response is not None:
        return response
    raise RuntimeError(f"request_with_retries: brak odpowiedzi ({last_exc})")


def fetch_remote_state(force: bool = False) -> dict:
    global _REMOTE_STATE_CACHE
    if _REMOTE_STATE_CACHE is not None and not force:
        return _REMOTE_STATE_CACHE
    res = request_with_retries("GET", f"{STATE_API_URL}/state", headers=_state_headers(), timeout=60)
    res.raise_for_status()
    data = res.json()
    if not isinstance(data, dict):
        raise RuntimeError("Nieprawidłowa odpowiedź /state")
    _REMOTE_STATE_CACHE = data
    return data


def push_remote_state(
    *,
    posted=None,
    posted_add=None,
    rotation=None,
    schedule=None,
    sources=None,
    repository=None,
):
    """Zapis do D1 z OCC. `posted_add` = delta nowych kluczy (Worker robi union); przy 409 ponów tę samą deltę."""
    global _REMOTE_STATE_CACHE, _POSTED_FLUSHED_KEYS
    additions = posted_add if posted_add is not None else posted
    if not any(x is not None for x in (additions, rotation, schedule, sources, repository)):
        return

    for attempt in range(6):
        cache = fetch_remote_state(force=(attempt > 0))
        payload = {"expected_version": cache.get("version", 0)}
        if additions is not None:
            payload["posted_add"] = list(additions)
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
                f"{STATE_API_URL}/state",
                headers=_state_headers(),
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
                remote = fetch_remote_state(force=True)
            else:
                # Slim conflict: zachowaj lokalny posted jeśli Worker go nie zwrócił
                if not remote.get("posted") and isinstance(_REMOTE_STATE_CACHE, dict):
                    remote = {
                        **remote,
                        "posted": _REMOTE_STATE_CACHE.get("posted") or [],
                    }
                _REMOTE_STATE_CACHE = remote
            # Ta sama delta — Worker zmerguje z aktualnym stanem
            print(f"Konflikt wersji stanu D1 (próba {attempt + 1}/6) — ponawiam deltę")
            time.sleep(0.4 * (attempt + 1))
            continue
        if res.status_code >= 400:
            try:
                err_body = res.json()
            except Exception:
                err_body = {"text": (res.text or "")[:300]}
            print(f"PUT /state HTTP {res.status_code}: {err_body}")
            err_msg = str(
                (err_body.get("message") if isinstance(err_body, dict) else "")
                or err_body
            )
            if res.status_code in (429, 503) or "d1_quota" in str(err_body) or "write limit" in err_msg.lower():
                print(
                    "D1 write quota wyczerpany — pomijam zapis /state "
                    "(rotation/schedule/posted dośłane po resecie limitu UTC)."
                )
                return
        res.raise_for_status()
        try:
            data = res.json()
        except Exception:
            data = {}
        if isinstance(data, dict) and isinstance(data.get("state"), dict):
            remote = data["state"]
            # Slim OK: posted=[] + posted_count — nie nadpisuj cache pustą listą
            if (not remote.get("posted")) and isinstance(_REMOTE_STATE_CACHE, dict):
                remote = {
                    **remote,
                    "posted": list(_REMOTE_STATE_CACHE.get("posted") or []),
                }
            if additions is not None:
                if _POSTED_FLUSHED_KEYS is None:
                    _POSTED_FLUSHED_KEYS = set(remote.get("posted") or [])
                _POSTED_FLUSHED_KEYS.update(additions)
                if isinstance(remote.get("posted"), list):
                    # Utrzymaj cache posted z delty (Worker mógł zwrócić slim)
                    merged = list(dict.fromkeys([*(remote.get("posted") or []), *additions]))
                    remote = {**remote, "posted": merged}
            _REMOTE_STATE_CACHE = remote
        else:
            if additions is not None:
                if _POSTED_FLUSHED_KEYS is None:
                    _POSTED_FLUSHED_KEYS = set()
                _POSTED_FLUSHED_KEYS.update(additions)
            if _REMOTE_STATE_CACHE is not None:
                _REMOTE_STATE_CACHE.update(
                    {k: v for k, v in payload.items() if k not in ("expected_version", "posted_add")}
                )
                if "version" in data:
                    _REMOTE_STATE_CACHE["version"] = data["version"]
        return
    raise RuntimeError("Nie udało się zapisać stanu D1 po konfliktach wersji (409)")


def source_label(kind: str, name: str) -> str:
    return SOURCE_PREFIXES[kind] + name


def discord_api(method: str, path: str, *, headers: dict | None = None, **kwargs) -> requests.Response:
    """Discord REST z retry przy HTTP 429. `headers=None` → DISCORD_HEADERS bota feeda."""
    kwargs.setdefault("timeout", 30)
    hdrs = headers if headers is not None else DISCORD_HEADERS
    for attempt in range(3):
        r = requests.request(method, DISCORD_API + path, headers=hdrs, **kwargs)
        if r.status_code != 429 or attempt == 2:
            return r
        retry_after = 2.0
        try:
            retry_after = float(r.json().get("retry_after", 2.0))
        except Exception:
            pass
        time.sleep(retry_after + 0.5)
    return r


def read_json(path: str, default):
    """Brak pliku → default. Uszkodzony JSON / błąd IO → wyjątek (nie zaczynaj z pustą historią)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Uszkodzony plik JSON {path}: {e}") from e
    except OSError as e:
        raise RuntimeError(f"Nie można odczytać {path}: {e}") from e


def write_json_atomic(path: str, data) -> None:
    """Zapis JSON przez plik tymczasowy + os.replace (odporność na przerwany zapis)."""
    import tempfile

    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _parse_sources_list(raw_sources, owner=None) -> list:
    if REPOSITORY and owner and owner != REPOSITORY:
        print("Lista źródeł pochodzi z innego repozytorium (kopia z szablonu). Dodaj własne źródła komendą /add.")
        return []
    sources = []
    for item in raw_sources or []:
        if not isinstance(item, dict) or item.get("type") not in SOURCE_PREFIXES:
            continue
        source = (item["type"], str(item.get("name") or ""), str(item.get("channel_id") or ""))
        if all(source) and source not in sources:
            sources.append(source)
    return sources


def load_sources() -> list:
    """Lista źródeł z D1 (/state) albo lokalnego sources.json (dev / cleanup)."""
    if use_remote_state():
        data = fetch_remote_state()
        return _parse_sources_list(data.get("sources"), data.get("repository"))
    data = read_json(SOURCES_FILE, {})
    return _parse_sources_list(data.get("sources"), data.get("repository"))


def build_schedule(sources: list, next_index: int) -> dict:
    if use_remote_state():
        previous = (fetch_remote_state().get("schedule") or {}).get("interval_minutes")
    else:
        previous = read_json(SCHEDULE_FILE, {}).get("interval_minutes")
    interval = int(RUN_INTERVAL_MINUTES) if RUN_INTERVAL_MINUTES.isdigit() else previous or 10
    n = len(sources) or 1
    return {
        "last_run": int(time.time()),
        "interval_minutes": interval,
        "sources_per_run": SOURCES_PER_RUN,
        "sources": [
            {
                "source": source_label(kind, name),
                "channel_id": str(channel_id),
                "queue_offset": (i - next_index) % n,
                "runs_ahead": ((i - next_index) % n) // SOURCES_PER_RUN,
            }
            for i, (kind, name, channel_id) in enumerate(sources)
        ],
    }


def load_posted_history():
    global _POSTED_FLUSHED_KEYS
    if use_remote_state():
        raw = fetch_remote_state().get("posted") or []
    else:
        raw = read_json(STATE_FILE, [])
    if not isinstance(raw, list):
        raise RuntimeError(f"Historia posted musi być listą (jest {type(raw).__name__})")
    items = list(dict.fromkeys(raw))
    _POSTED_FLUSHED_KEYS = set(items)
    return items, set(items)


def trim_posted_history(history_list, limit: int = MAX_HISTORY) -> list:
    """Limit ilościowy (bez TTL): najpierw wyrzuca gołe ID postów; klucze mediów zostają dłużej.

    Algorytm musi być zsynchronizowany z worker/store.js `trimPostedHistory`
    (limity: shared/posted_history.json).
    """
    items = list(dict.fromkeys(history_list))
    if len(items) <= limit:
        return items
    media = [k for k in items if isinstance(k, str) and k.startswith(MEDIA_KEY_PREFIXES)]
    other = [k for k in items if not (isinstance(k, str) and k.startswith(MEDIA_KEY_PREFIXES))]
    media_budget = min(len(media), max(limit // 2, limit - len(other)))
    other_budget = limit - media_budget
    return other[-other_budget:] + media[-media_budget:]


def save_posted_history(history_list):
    trimmed = trim_posted_history(history_list)
    if use_remote_state():
        flushed = _POSTED_FLUSHED_KEYS if _POSTED_FLUSHED_KEYS is not None else set()
        delta = [k for k in trimmed if k not in flushed]
        if delta:
            push_remote_state(posted_add=list(dict.fromkeys(delta)))
        return
    write_json_atomic(STATE_FILE, trimmed)


def state_is_from_other_repo() -> bool:
    """Stan skopiowany razem z szablonem należy do innego repozytorium i nie może blokować wysyłki."""
    if not REPOSITORY:
        return False
    if use_remote_state():
        owner = fetch_remote_state().get("repository")
        if owner is None:
            owner = (fetch_remote_state().get("rotation") or {}).get("repository")
    else:
        owner = read_json(ROTATION_FILE, {}).get("repository")
    return bool(owner) and owner != REPOSITORY


def load_rotation_index():
    if use_remote_state():
        value = (fetch_remote_state().get("rotation") or {}).get("next_index", 0)
    else:
        value = read_json(ROTATION_FILE, {}).get("next_index", 0)
    return value if isinstance(value, int) and value >= 0 else 0


def rotation_payload(index: int) -> dict:
    state = {"next_index": index}
    if REPOSITORY:
        state["repository"] = REPOSITORY
    return state


def save_rotation_index(index):
    state = rotation_payload(index)
    if use_remote_state():
        push_remote_state(rotation=state)
        return
    write_json_atomic(ROTATION_FILE, state)


def save_progress(history_list, index: int | None = None, schedule: dict | None = None):
    """Zapis posted jako delta (posted_add) + opcjonalnie rotation/schedule."""
    if use_remote_state():
        flushed = _POSTED_FLUSHED_KEYS if _POSTED_FLUSHED_KEYS is not None else set()
        delta = list(dict.fromkeys(k for k in history_list if k not in flushed))
        # Również przy DEDUP_BACKEND=d1: meta.posted to jedyne miejsce z ID postów Reddita
        # (crossposty, galerie) i siatka bezpieczeństwa, gdy claim D1 zawiedzie (quota / błąd
        # sieci → wysyłka bez zapisu w exact_fingerprints). Koszt: kilka zapisów wiersza na run.
        push_remote_state(
            posted_add=delta if delta else None,
            rotation=rotation_payload(index) if index is not None else None,
            schedule=schedule,
        )
        return
    save_posted_history(history_list)
    if index is not None:
        save_rotation_index(index)
    if schedule is not None:
        write_json_atomic(SCHEDULE_FILE, schedule)


def arctic_shift_search(params: dict, label: str) -> list | None:
    """Pobiera posty z Arctic Shift.

    Zwraca:
      - list (może być pusta) — SUCCESS / EMPTY
      - None — ERROR (HTTP / timeout / sieć)
    """
    for attempt in range(3):
        try:
            res = request_with_retries(
                "GET",
                ARCTIC_SHIFT_URL,
                params=params,
                timeout=30,
                retries=2,
                # 422 Arctic Shift = chwilowy timeout archiwum — też ponów
                retry_statuses=(422, 429, 500, 502, 503, 504),
            )
        except requests.RequestException as exc:
            print(f"Błąd sieci Arctic Shift dla {label}: {exc}")
            return None
        if res.status_code != 200:
            if attempt + 1 < 3 and res.status_code in (422, 429, 500, 502, 503, 504):
                # 422 u Arctic Shift = często "Timeout. Maybe slow down" — dłuższy backoff
                wait = 5 + attempt * 5 if res.status_code == 422 else 2 + attempt
                print(f"Arctic Shift HTTP {res.status_code} dla {label} — ponawiam za {wait}s")
                time.sleep(wait)
                continue
            print(f"Błąd Arctic Shift HTTP {res.status_code} dla {label}")
            return None
        try:
            payload = res.json()
        except Exception:
            print(f"Błąd Arctic Shift: nieprawidłowy JSON dla {label}")
            return None
        return [p for p in payload.get("data", []) if isinstance(p, dict) and p.get("id")]
    return None


def fetch_top_day_posts(sub_name: str):
    """Posty z ostatnich 24h posortowane po score (odpowiednik top/?t=day); Arctic Shift nie sortuje po score."""
    seen_posts = {}
    params = {"subreddit": sub_name, "after": "24h", "sort": "desc", "limit": 100}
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


def fetch_older_posts(sub_name: str, posted_ids: set) -> list | None:
    """Starsze posty do fallbacku (kilka okien czasowych + głębsze losowanie).

    Zwraca listę (może być pusta) albo None przy błędzie API (nie mylić z brakiem wyników).
    """
    # Okna: >2 dni, potem 2 różne losowe z ~roku, na końcu bardzo stare (all-time-ish)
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
            if not is_valid_media_post(p) or is_posted(p, posted_ids):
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


def post_keys(post_data: dict) -> list[str]:
    """Klucze tego samego materiału: ID posta, ID oryginału crossposta i adres mediów (ten sam plik w kilku subredditach)."""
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

    # Galeria może wracać wielokrotnie pod innymi ID postów; dodaj klucze każdego elementu
    for gallery_url in extract_gallery_urls(source):
        gallery_key = normalized_media_url(gallery_url)
        if gallery_key:
            keys.append(f"url:{gallery_key}")

    # Dla natywnego wideo Reddita użyj końcowego fallback_url (jeśli jest)
    rv = ((source.get("secure_media") or source.get("media") or {}).get("reddit_video")) or {}
    fallback_url = html.unescape((rv.get("fallback_url") or "").strip())
    fallback_key = normalized_media_url(fallback_url)
    if fallback_key:
        keys.append(f"url:{fallback_key}")

    if "redgifs.com" in host:
        # Ten sam prefiks co w niszach RedGifs, więc film z Reddita nie wróci też z niszy
        keys.append(f"redgifs:{redgifs_id_from_url(url)}")
    return list(dict.fromkeys(keys))


def is_posted(post_data: dict, posted_ids: set) -> bool:
    """True gdy post jest w pełni obsłużony.

    Galeria (>1 URL): dopiero gdy oznaczono ID posta/crossposta albo *wszystkie* url: mediów
    (częściowa wysyłka nie blokuje dopięcia brakujących zdjęć).
    """
    source = unwrap_post_source(post_data)
    gallery = extract_gallery_urls(source)
    if len(gallery) > 1:
        post_id = post_data.get("id")
        if post_id and post_id in posted_ids:
            return True
        parent = post_data.get("crosspost_parent") or ""
        if parent.startswith("t3_") and parent[3:] in posted_ids:
            return True
        if source.get("id") and source["id"] != post_id and source["id"] in posted_ids:
            return True
        url_keys = [f"url:{nk}" for u in gallery if (nk := normalized_media_url(u))]
        return bool(url_keys) and all(k in posted_ids for k in url_keys)
    return any(key in posted_ids for key in post_keys(post_data))


def mark_posted(keys: list[str], posted_ids: set, posted_history: list):
    for key in keys:
        if key not in posted_ids:
            posted_ids.add(key)
            posted_history.append(key)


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

    # Odrzuć zwykłe linki do komentarzy na Reddicie bez obrazu/wideo
    parsed = urlparse(url)
    if "reddit.com" in parsed.netloc.lower() and "/comments/" in parsed.path.lower():
        return False

    return True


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

    urls = []
    for media_id in ordered_ids:
        meta = metadata.get(media_id) or {}
        if meta.get("status") != "valid":
            continue
        best = meta.get("s") or {}
        media_url = best.get("gif") or best.get("mp4") or best.get("u")
        if media_url:
            urls.append(html.unescape(media_url))
    return list(dict.fromkeys(urls))


def get_redgifs_token() -> str | None:
    global _REDGIFS_TOKEN
    if _REDGIFS_TOKEN:
        return _REDGIFS_TOKEN
    try:
        res = requests.get("https://api.redgifs.com/v2/auth/temporary", timeout=10)
        if res.status_code == 200:
            _REDGIFS_TOKEN = res.json().get("token")
    except Exception:
        pass
    return _REDGIFS_TOKEN


def download_file_within_limit(
    url: str, headers: dict | None = None
) -> tuple[bytes, str] | None:
    """Pobiera plik. Zwraca (bajty, Content-Type) albo None."""
    req_headers = headers or {}
    try:
        head = requests.head(url, headers=req_headers, allow_redirects=True, timeout=10)
        if head.status_code == 200:
            cl = head.headers.get("Content-Length")
            if cl and int(cl) > MAX_UPLOAD_BYTES:
                return None

        with requests.get(url, headers=req_headers, stream=True, timeout=25) as r:
            if r.status_code != 200:
                return None
            content_type = (r.headers.get("Content-Type") or "").split(";")[0].strip()
            buf = io.BytesIO()
            total = 0
            for chunk in r.iter_content(chunk_size=65536):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    return None
                buf.write(chunk)
            return buf.getvalue(), content_type
    except Exception:
        return None


def redgifs_api_get(path: str, params: dict | None = None) -> dict | None:
    global _REDGIFS_TOKEN
    for attempt in range(2):
        token = get_redgifs_token()
        if not token:
            return None
        res = requests.get(
            f"https://api.redgifs.com/v2/{path}",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=15,
        )
        if res.status_code == 401 and attempt == 0:
            _REDGIFS_TOKEN = None
            continue
        if res.status_code != 200:
            print(f"Błąd RedGifs HTTP {res.status_code} dla {path}")
            return None
        return res.json()
    return None


def fetch_redgifs_niche(niche: str, order: str = "hot", page: int = 1):
    """Zwraca (filmy, liczba_stron) albo (None, 0) przy błędzie."""
    data = redgifs_api_get(f"niches/{niche}/gifs", {"order": order, "count": 40, "page": page})
    if data is None:
        return None, 0
    gifs = [
        gif
        for gif in data.get("gifs", [])
        if isinstance(gif, dict) and gif.get("id") and not gif.get("promoted") and gif.get("published", True)
    ]
    return gifs, data.get("pages") or 1


def _redgifs_key(gif: dict) -> str:
    return f"redgifs:{(gif.get('id') or '').strip().lower()}"


def fetch_redgifs_top_unseen(niche: str, posted_ids: set) -> list | None:
    """Niewysłane z order=top — strona 1 + kilka losowych głębszych (odpowiednik szerszego okna).

    None = błąd API na pierwszej stronie; [] = sukces, ale nic nowego.
    """
    gifs, pages = fetch_redgifs_niche(niche, "top", 1)
    if gifs is None:
        return None

    by_id: dict[str, dict] = {}
    for g in gifs:
        key = _redgifs_key(g)
        if key not in posted_ids:
            by_id[key] = g

    max_page = min(pages, REDGIFS_TOP_MAX_PAGE)
    if max_page >= 2:
        extra = random.sample(
            range(2, max_page + 1),
            k=min(REDGIFS_TOP_EXTRA_PAGES, max_page - 1),
        )
        for page in extra:
            more, _ = fetch_redgifs_niche(niche, "top", page)
            if more is None:
                continue
            for g in more:
                key = _redgifs_key(g)
                if key not in posted_ids and key not in by_id:
                    by_id[key] = g

    return list(by_id.values())


def resolve_redgifs_mp4(gif_id: str, urls: dict | None = None) -> bytes | None:
    if urls is None:
        data = redgifs_api_get(f"gifs/{gif_id}")
        if data is None:
            return None
        urls = (data.get("gif") or {}).get("urls") or {}

    dl_headers = {"Referer": "https://www.redgifs.com/"}
    for quality in ("hd", "sd"):
        mp4_url = urls.get(quality)
        if mp4_url:
            downloaded = download_file_within_limit(mp4_url, headers=dl_headers)
            if not downloaded:
                continue
            video_bytes, ctype = downloaded
            if is_valid_upload_video(video_bytes, name=mp4_url, content_type=ctype or "video/mp4"):
                return video_bytes
    return None


def message_header() -> str:
    """Opcjonalny ping roli; media idą jako załączniki (bez tytułu posta)."""
    if ROLE_ID:
        return f"<@&{ROLE_ID}>"
    return ""


def post_to_discord(
    channel_id: str,
    content: str,
    files: list[tuple] | None = None,
    embeds: bool = True,
) -> tuple[bool, str | None, int | None]:
    """Zwraca (ok, message_id|None, http_status|None)."""
    # Tytuły postów pochodzą od obcych osób, więc pingować wolno wyłącznie skonfigurowaną rolę (bez @everyone itp.)
    payload = {
        "content": content,
        "allowed_mentions": {"parse": [], "roles": [ROLE_ID] if ROLE_ID else []},
    }
    if not embeds:
        # Linki w opisach (np. reklamy twórców na RedGifs) dokładałyby podgląd jako drugi obrazek lub film
        payload["flags"] = SUPPRESS_EMBEDS
    path = f"/channels/{channel_id}/messages"
    try:
        if files:
            r = discord_api(
                "POST",
                path,
                data={"payload_json": json.dumps(payload)},
                files={f"files[{i}]": file for i, file in enumerate(files)},
                timeout=60,
            )
        else:
            r = discord_api("POST", path, json=payload)
    except requests.RequestException as err:
        print(f"Błąd sieci przy wysyłce na Discorda: {err}")
        return False, None, None

    if r.status_code == 200:
        try:
            mid = str((r.json() or {}).get("id") or "") or None
        except Exception:
            mid = None
        return True, mid, 200
    if r.status_code in (403, 404):
        print(f"Bot nie może pisać na kanale {channel_id} (HTTP {r.status_code}): sprawdź, czy kanał istnieje "
              "i czy bot ma uprawnienia Wysyłanie wiadomości i Załączanie plików.")
    else:
        print(f"Błąd wysyłki na Discorda: HTTP {r.status_code} - {r.text[:200]}")
    return False, None, r.status_code


def media_file(url: str, data: bytes, fallback_name: str, *, kind: str = "image") -> tuple:
    """Nazwa + MIME spójne z classify_media (wideo zawsze .mp4 / video/mp4)."""
    if kind == "video":
        return f"{fallback_name}.mp4", data, MEDIA_TYPES[".mp4"]
    name = os.path.basename(urlparse(url).path) or fallback_name
    ext = os.path.splitext(name)[1].lower()
    if ext not in MEDIA_TYPES or ext == ".mp4":
        ext = ".jpg"
        name = f"{fallback_name}{ext}"
    return name, data, MEDIA_TYPES[ext]


def _json_dup_skip(keys: list[str], posted_ids: set) -> bool:
    hash_key = next((k for k in keys if k.startswith("sha256:")), None)
    perceptual_keys = [k for k in keys if k.startswith(("dhash:", "vhash:"))]
    if hash_key and hash_key in posted_ids:
        return True
    return perceptual_keys_known(perceptual_keys, posted_ids)


def _publish_files_dedup(
    channel_id: str,
    header: str,
    files: list[tuple],
    keys: list[str],
    posted_ids: set,
    posted_history: list,
    *,
    source_label: str = "",
    extra_exact: list[str] | None = None,
) -> SendResult:
    """Jedna paczka plików: opcjonalnie claim D1 → lease → send → finalize."""
    from dedup_client import (
        classify_discord_error,
        get_dedup_client,
        keys_from_fingerprint_list,
        new_lease_owner,
        new_operation_id,
        perceptual_payload,
        request_hash_for_claim,
        use_d1_decisions,
    )

    all_keys = list(dict.fromkeys([*(extra_exact or []), *keys]))
    json_skip = _json_dup_skip(all_keys, posted_ids)
    client = get_dedup_client()

    if json_skip and not use_d1_decisions():
        mark_posted(exact_media_keys(all_keys), posted_ids, posted_history)
        print(f"Pominięto duplikat (json): {(exact_media_keys(all_keys) or all_keys)[0][:48]}…")
        return SendResult(success=False, complete=True)

    if not client:
        if json_skip:
            mark_posted(exact_media_keys(all_keys), posted_ids, posted_history)
            return SendResult(success=False, complete=True)
        ok, _mid, _st = post_to_discord(channel_id, header, files=files, embeds=False)
        if ok:
            mark_posted(all_keys, posted_ids, posted_history)
            return SendResult(success=True, complete=True)
        return SendResult(success=False, complete=False)

    exact = keys_from_fingerprint_list(all_keys)
    if not exact:
        ok, mid, st = post_to_discord(channel_id, header, files=files, embeds=False)
        if ok:
            mark_posted(all_keys, posted_ids, posted_history)
            return SendResult(success=True, complete=True)
        kind = classify_discord_error(st, after_send=True)
        return SendResult(success=False, complete=(kind == "hard_fail"))

    op_id = new_operation_id()
    claim = client.claim(op_id, exact, str(channel_id), claimed_by=f"bot:{os.environ.get('GITHUB_RUN_ID', 'local')}")
    # Jednorazowy retry po expire — stare shadow/publishing holdy wyglądały jak claim_conflict
    if (
        not claim.get("ok")
        and claim.get("error") == "claim_conflict"
        and "write limit" not in str(claim.get("reason") or "").lower()
    ):
        try:
            exp = client.expire_pending()
            if exp.get("expired"):
                print(f"D1 expire before retry: {exp}")
            op_id = new_operation_id()
            claim = client.claim(
                op_id, exact, str(channel_id), claimed_by=f"bot:{os.environ.get('GITHUB_RUN_ID', 'local')}"
            )
        except Exception as exc:
            print(f"D1 expire/retry failed: {exc}")
    req_hash = claim.get("request_hash") or request_hash_for_claim(exact, str(channel_id), None)

    d1_blocks = False
    transient_conflict = False
    if not claim.get("ok"):
        err = claim.get("error")
        reason = str(claim.get("reason") or "")
        if err == "d1_quota" or "write limit" in reason.lower():
            # Free-tier D1 — nie blokuj feeda; zejdź na JSON jak przy zwykłym błędzie claim
            print(f"D1 quota / write limit — fallback json: {reason[:120]}")
            err = "d1_quota"
        if err in ("exact_exists", "identity_conflict"):
            d1_blocks = True
            client.decision(
                operation_id=op_id,
                decision="skip",
                decision_tier="exact",
                reject_reason=err,
                channel_id=str(channel_id),
            )
            client.remember_exact(exact, media_id=claim.get("media_id"))
            print(f"D1 skip ({err}): {exact[0]['type']}:{exact[0]['value'][:32]}…")
        elif err == "claim_conflict":
            # Aktywny hold innego runu — nie mark_posted (inaczej media nigdy nie wróci)
            transient_conflict = True
            print(
                f"D1 claim_conflict (transient): {exact[0]['type']}:{exact[0]['value'][:32]}… "
                f"held={claim.get('held_by')} status={claim.get('held_status')} reason={reason[:80]}"
            )
        elif err == "d1_quota":
            pass  # fallback json poniżej (claim.ok == False)
        else:
            print(f"D1 claim error: {claim} — fallback json")

    if use_d1_decisions() and transient_conflict:
        return SendResult(success=False, complete=True)
    if use_d1_decisions() and d1_blocks:
        mark_posted(exact_media_keys(all_keys), posted_ids, posted_history)
        return SendResult(success=False, complete=True)
    if (not use_d1_decisions()) and json_skip:
        if claim.get("ok"):
            client.release(op_id, req_hash)
        mark_posted(exact_media_keys(all_keys), posted_ids, posted_history)
        if d1_blocks != json_skip:
            print(f"shadow divergence: json_skip={json_skip} d1_blocks={d1_blocks}")
        return SendResult(success=False, complete=True)
    if not use_d1_decisions() and transient_conflict:
        # W shadow nie blokuj wysyłki na chwilowy hold
        pass
    elif not use_d1_decisions() and d1_blocks and not json_skip:
        print("shadow: D1 would skip but json allows — publishing (shadow)")
        if claim.get("ok"):
            client.release(op_id, req_hash)
        # fall through to json publish without D1 claim
        ok, mid, st = post_to_discord(channel_id, header, files=files, embeds=False)
        if ok:
            mark_posted(all_keys, posted_ids, posted_history)
            return SendResult(success=True, complete=True)
        return SendResult(success=False, complete=False)

    if not claim.get("ok"):
        # claim failed for non-block reason — publish via json path
        ok, mid, st = post_to_discord(channel_id, header, files=files, embeds=False)
        if ok:
            mark_posted(all_keys, posted_ids, posted_history)
            return SendResult(success=True, complete=True)
        return SendResult(success=False, complete=False)

    media_id = claim.get("media_id")
    owner = new_lease_owner()
    lease = client.acquire_lease(str(channel_id), owner)
    lease_version = lease.get("lease_version") if lease.get("ok") else None

    # Perceptual vs local posted_ids (and D1 would use cache later); keep json check for strong match
    perceptual_keys = [k for k in all_keys if k.startswith(("dhash:", "vhash:"))]
    if perceptual_keys_known(perceptual_keys, posted_ids):
        client.release(op_id, req_hash)
        client.remember_exact(exact, media_id=media_id)
        client.decision(
            operation_id=op_id,
            media_id=media_id,
            decision="skip",
            decision_tier="perceptual",
            reject_reason="perceptual_match",
            channel_id=str(channel_id),
        )
        mark_posted(exact_media_keys(all_keys), posted_ids, posted_history)
        if lease.get("ok") and lease_version is not None:
            client.release_lease(str(channel_id), owner, int(lease_version))
        print("Pominięto duplikat perceptual — release claim, exact only")
        return SendResult(success=False, complete=True)

    nonce = op_id.replace("-", "")[:32]
    bp = client.begin_publish(op_id, req_hash, discord_nonce=nonce)
    if not bp.get("ok"):
        # Bez przejścia do `publishing` nie wysyłamy — inaczej operacja zostałaby `pending`
        # z wiadomością na Discordzie, a expire potraktowałby ją jak porzuconą.
        print(f"D1 begin-publish nieudany ({bp.get('error')}) — release, spróbujemy później")
        client.release(op_id, req_hash)
        if lease.get("ok") and lease_version is not None:
            client.release_lease(str(channel_id), owner, int(lease_version))
        return SendResult(success=False, complete=False)
    # Marker operation w treści (niewidoczny dla oka: zero-width nie — użyj krótkiego komentarza na końcu headera)
    content = header
    if content:
        content = f"{content}\n-# op:{nonce}"
    else:
        content = f"-# op:{nonce}"

    ok, message_id, status = post_to_discord(channel_id, content, files=files, embeds=False)
    perc, frames = perceptual_payload(all_keys)

    if ok and message_id:
        fin = client.finalize(
            operation_id=op_id,
            request_hash=req_hash,
            outcome="published",
            channel_id=str(channel_id),
            discord_message_id=message_id,
            source_label=source_label,
            lease_owner=owner if lease.get("ok") else None,
            lease_version=int(lease_version) if lease_version is not None else None,
            perceptual=perc,
            vhash_frames=frames,
        )
        if not fin.get("ok"):
            # Klucze exact zostają w D1 (hold → po wygaśnięciu blokują jako exact_exists),
            # perceptual trafia przynajmniej do meta.posted przez mark_posted poniżej.
            print(f"Ostrzeżenie: D1 finalize published nieudany: {fin.get('error')} (op {op_id})")
        mark_posted(all_keys, posted_ids, posted_history)
        if lease.get("ok") and lease_version is not None:
            client.release_lease(str(channel_id), owner, int(lease_version))
        return SendResult(success=True, complete=True)

    kind = classify_discord_error(status, after_send=True)
    if kind == "ambiguous" or (not ok and status is None):
        client.finalize(
            operation_id=op_id,
            request_hash=req_hash,
            outcome="uncertain",
            channel_id=str(channel_id),
            lease_owner=owner if lease.get("ok") else None,
            lease_version=int(lease_version) if lease_version is not None else None,
        )
        print(f"Discord ambiguous — operation {op_id} → uncertain (no republish yet)")
        if lease.get("ok") and lease_version is not None:
            client.release_lease(str(channel_id), owner, int(lease_version))
        return SendResult(success=False, complete=False)

    client.finalize(
        operation_id=op_id,
        request_hash=req_hash,
        outcome="hard_fail",
        channel_id=str(channel_id),
    )
    if lease.get("ok") and lease_version is not None:
        client.release_lease(str(channel_id), owner, int(lease_version))
    print(f"Upload nieudany (hard_fail) — claim released")
    return SendResult(success=False, complete=False)


def send_media(
    channel_id: str,
    header: str,
    urls: list[str],
    name_prefix: str,
    posted_ids: set,
    posted_history: list,
) -> SendResult:
    """Wysyła media jako załączniki. complete=False przy nieudanej paczce (galeria częściowa)."""
    if not urls:
        return SendResult.empty()

    # Każdy element: (discord_file, keys) — klucze oznaczamy dopiero po udanej paczce
    items: list[tuple] = []
    soft_skips = 0  # już w historii / duplikat
    hard_fails = 0  # 404, śmieci zamiast pliku, nieobsługiwany format
    for i, url in enumerate(urls):
        media_key = normalized_media_url(url)
        url_key = f"url:{media_key}" if media_key else ""
        if url_key and url_key in posted_ids:
            soft_skips += 1
            continue
        downloaded = download_file_within_limit(url)
        if not downloaded:
            print(f"Pominięto niedostępne media: {url[:120]}")
            hard_fails += 1
            # Martwy URL (typowe usunięte i.redd.it) — nie pobieraj w kółko przy kolejnych wizytach
            if url_key:
                mark_posted([url_key], posted_ids, posted_history)
            continue
        data, content_type = downloaded
        if is_unsupported_video_hint(name=url, content_type=content_type):
            print(f"Pominięto nieobsługiwany format wideo (tylko MP4): {url[:120]}")
            hard_fails += 1
            if url_key:
                mark_posted([url_key], posted_ids, posted_history)
            continue
        kind = classify_media(data, name=url, content_type=content_type)
        if kind is None:
            print(f"Pominięto nieprawidłowe media (HTML/placeholder/uszkodzony): {url[:120]}")
            hard_fails += 1
            if url_key:
                mark_posted([url_key], posted_ids, posted_history)
            continue
        keys = media_fingerprint_keys(data, name=url, content_type=content_type, source_url=url)
        if _json_dup_skip(keys, posted_ids):
            # Soft-skip: tylko exact (bez dryfu perceptual)
            mark_posted(exact_media_keys(keys), posted_ids, posted_history)
            from dedup_client import get_dedup_client, keys_from_fingerprint_list

            client = get_dedup_client()
            if client:
                client.remember_exact(keys_from_fingerprint_list(keys))
            label = next((k for k in keys if k.startswith(("dhash:", "vhash:", "sha256:"))), keys[0])[:48]
            print(f"Pominięto duplikat obrazu/pliku: {label}…")
            soft_skips += 1
            continue
        items.append((media_file(url, data, f"{name_prefix}_{i + 1}", kind=kind), keys))

    if not items:
        # Same duplikaty → zamknij post. Same martwe media → NIE zamykaj ID posta
        # (spróbujemy innego kandydata); url: już oznaczone, żeby nie młócić CDN.
        if hard_fails and not soft_skips:
            return SendResult(success=False, complete=False)
        if hard_fails:
            return SendResult(success=False, complete=False)
        return SendResult(success=False, complete=True)

    batches: list[list[tuple]] = []
    current: list[tuple] = []
    size = 0
    for item in items:
        file = item[0]
        if current and (len(current) == MAX_FILES_PER_MESSAGE or size + len(file[1]) > MAX_UPLOAD_BYTES):
            batches.append(current)
            current, size = [], 0
        current.append(item)
        size += len(file[1])
    if current:
        batches.append(current)

    any_ok = False
    all_batches_ok = True
    for idx, batch in enumerate(batches):
        files = [file for file, _keys in batch]
        batch_keys = [k for _file, keys in batch for k in keys]
        result = _publish_files_dedup(
            channel_id,
            header if idx == 0 else "",
            files,
            batch_keys,
            posted_ids,
            posted_history,
        )
        if result.success:
            any_ok = True
        else:
            if not result.complete:
                all_batches_ok = False
                print(f"Nieudana paczka załączników {idx + 1}/{len(batches)}")
        time.sleep(1)
    return SendResult(success=any_ok, complete=all_batches_ok)


def send_redgifs(
    channel_id: str,
    gif_id: str,
    header: str,
    posted_ids: set,
    posted_history: list,
    urls: dict | None = None,
) -> SendResult:
    gif_id = (gif_id or "").strip().lower()
    if not gif_id:
        return SendResult.empty()
    gif_key = f"redgifs:{gif_id}"
    if gif_key in posted_ids:
        return SendResult(success=False, complete=True)

    video_bytes = resolve_redgifs_mp4(gif_id, urls)
    if not video_bytes:
        # Brak hd/sd mp4 (usunięty / tylko gif) — oznacz, żeby nie wracać przy kolejnych wizytach
        mark_posted([gif_key], posted_ids, posted_history)
        print(f"Pominięto RedGifs bez pliku mp4: {gif_id}")
        return SendResult(success=False, complete=True)

    content_keys = media_fingerprint_keys(
        video_bytes, name=f"{gif_id}.mp4", content_type="video/mp4"
    )
    if _json_dup_skip([gif_key, *content_keys], posted_ids):
        mark_posted([gif_key, *exact_media_keys(content_keys)], posted_ids, posted_history)
        from dedup_client import get_dedup_client, keys_from_fingerprint_list

        client = get_dedup_client()
        if client:
            client.remember_exact(keys_from_fingerprint_list([gif_key, *content_keys]))
        print(f"Pominięto duplikat wideo RedGifs: {gif_id}")
        return SendResult(success=False, complete=True)

    return _publish_files_dedup(
        channel_id,
        header,
        [(f"{gif_id}.mp4", video_bytes, "video/mp4")],
        content_keys,
        posted_ids,
        posted_history,
        source_label=f"redgifs:{gif_id}",
        extra_exact=[gif_key],
    )


def send_post(channel_id: str, post_data: dict, posted_ids: set, posted_history: list) -> SendResult:
    header = message_header()

    source = unwrap_post_source(post_data)
    raw_url = post_url(source)
    path_lower = urlparse(raw_url).path.lower()

    post_id = post_data.get("id", "post")

    # 1. Galeria Reddita -> zdjęcia z i.redd.it jako załączniki
    if source.get("is_gallery") or source.get("media_metadata") or "reddit.com/gallery/" in raw_url:
        gallery_urls = extract_gallery_urls(source)
        if not gallery_urls:
            return SendResult.empty()
        return send_media(channel_id, header, gallery_urls, post_id, posted_ids, posted_history)

    # 2. Bezpośredni obrazek / GIF (i.redd.it, imgur itp.)
    if path_lower.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
        return send_media(channel_id, header, [raw_url], post_id, posted_ids, posted_history)

    if path_lower.endswith(".gifv"):
        return send_media(channel_id, header, [raw_url[:-5] + ".mp4"], post_id, posted_ids, posted_history)

    # 3. RedGifs -> tylko natywny .mp4 (bez gołego linku watch)
    if "redgifs.com/" in raw_url.lower():
        return send_redgifs(channel_id, redgifs_id_from_url(raw_url), header, posted_ids, posted_history)

    # 4. Natywne wideo Reddita (v.redd.it)
    if source.get("is_video") or "v.redd.it/" in raw_url.lower():
        rv = ((source.get("secure_media") or source.get("media") or {}).get("reddit_video")) or {}
        fallback_url = html.unescape(rv.get("fallback_url") or "")
        if fallback_url:
            return send_media(channel_id, header, [fallback_url], post_id, posted_ids, posted_history)
        return SendResult.empty()

    # 5. Inne hosty: tylko jeśli da się pobrać plik (żadnych gołych martwych linków)
    host = urlparse(raw_url).netloc.lower()
    if any(x in host for x in ("redd.it", "reddit.com", "imgur.com", "redgifs.com")):
        return send_media(channel_id, header, [raw_url], post_id, posted_ids, posted_history)
    return SendResult.empty()


def send_reddit_posts(channel_id: str, posts: list, posted_ids: set, posted_history: list, label: str, kind: str) -> int:
    sent = 0
    for post in posts:
        # Ten sam materiał mógł już pójść (crosspost, ten sam URL/plik)
        if is_posted(post, posted_ids):
            continue
        result = send_post(channel_id, post, posted_ids, posted_history)
        if result.complete:
            mark_posted(post_keys(post), posted_ids, posted_history)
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
        elif result.complete:
            # Same duplikaty / nic nowego — post zamknięty bez nowej wiadomości
            pass
    return sent


def process_subreddit(sub_name: str, channel_id: str, posted_ids: set, posted_history: list):
    label = f"r/{sub_name}"
    top_day_posts = fetch_top_day_posts(sub_name)
    if top_day_posts is None:
        # 422/5xx na TOP dnia — nie rezygnuj z całej wizyty; spróbuj starszego okna
        print(f"Nie udało się pobrać TOP dnia dla {label} — przechodzę do fallbacku starszych postów")
    else:
        # Sprawdź TOP_DAY_LIMIT najlepszych postów z dzisiaj (top/?t=day) zawierających media
        media_top_day = [p for p in top_day_posts if is_valid_media_post(p)][:TOP_DAY_LIMIT]
        if send_reddit_posts(
            channel_id, list(reversed(media_top_day)), posted_ids, posted_history, label, "post z TOP dnia"
        ):
            return

    # Fallback: starsze posty — kilka kandydatów (martwe i.redd.it nie marnują całej wizyty)
    time.sleep(1)
    unseen_old = fetch_older_posts(sub_name, posted_ids)
    if unseen_old is None:
        print(f"Błąd API przy pobieraniu starszych postów dla {label} — pomijam fallback")
        return
    if not unseen_old:
        print(f"Brak nowych i starszych postów dla {label} (sprawdź nazwę subreddita)")
        return
    random.shuffle(unseen_old)
    candidates = unseen_old[:FALLBACK_POST_TRIES]
    if send_reddit_posts(
        channel_id, candidates, posted_ids, posted_history, label, "starszy post (fallback)"
    ):
        return
    print(
        f"Fallback {label}: sprawdzono {len(candidates)} starszych postów — nic nie wysłano "
        f"(martwe media / duplikaty)"
    )


def process_user(author: str, channel_id: str, posted_ids: set, posted_history: list):
    label = f"u/{author}"
    params = {"author": author, "sort": "desc", "limit": 100}
    posts = arctic_shift_search(params, label)
    if posts is None:
        print(f"Nie udało się pobrać postów użytkownika {label}")
        return

    # Najpierw posty z ostatnich 24h, od najstarszego
    cutoff = time.time() - 24 * 3600
    fresh = [p for p in posts if (p.get("created_utc") or 0) >= cutoff and is_valid_media_post(p)][:TOP_DAY_LIMIT]
    if send_reddit_posts(channel_id, list(reversed(fresh)), posted_ids, posted_history, label, "nowy post"):
        return

    # Fallback: najnowszy jeszcze niewysłany post, szukając coraz dalej w historii użytkownika
    for _ in range(USER_HISTORY_PAGES):
        unseen = [p for p in posts if is_valid_media_post(p) and not is_posted(p, posted_ids)]
        if unseen:
            send_reddit_posts(channel_id, unseen[:1], posted_ids, posted_history, label, "starszy post (fallback)")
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


def _try_send_redgifs_candidates(
    niche: str,
    channel_id: str,
    candidates: list[dict],
    posted_ids: set,
    posted_history: list,
) -> bool:
    header = message_header()
    for gif in candidates[:REDGIFS_CANDIDATE_TRIES]:
        if send_redgifs(channel_id, gif["id"], header, posted_ids, posted_history, gif.get("urls")):
            print(f"Wysłano film {gif['id']} z niszy RedGifs {niche}")
            time.sleep(1.5)
            return True
    return False


def process_redgifs_niche(niche: str, channel_id: str, posted_ids: set, posted_history: list):
    gifs, _ = fetch_redgifs_niche(niche)
    if gifs is None:
        print(f"Nie udało się pobrać filmów z niszy RedGifs {niche}")
        return

    # hot → niewysłane z hot; przy braku / nieudanej wysyłce → głębszy order=top (wiele stron)
    unseen = [g for g in gifs if _redgifs_key(g) not in posted_ids]
    hot = [g for g in gifs[:TOP_DAY_LIMIT] if _redgifs_key(g) not in posted_ids]
    candidates: list[dict] = []
    for pool in (hot, unseen):
        for gif in pool:
            if gif not in candidates:
                candidates.append(gif)

    if candidates and _try_send_redgifs_candidates(
        niche, channel_id, candidates, posted_ids, posted_history
    ):
        return

    print(f"Brak udanej wysyłki z \"hot\" w niszy {niche} — fallback order=top (szerszy katalog)")
    top_unseen = fetch_redgifs_top_unseen(niche, posted_ids)
    if top_unseen is None:
        print(f"Błąd API RedGifs (top) dla niszy {niche} — pomijam fallback")
        return
    if not top_unseen:
        print(f"Brak nowych filmów w niszy RedGifs {niche}, także wśród najpopularniejszych")
        return
    random.shuffle(top_unseen)
    if _try_send_redgifs_candidates(niche, channel_id, top_unseen, posted_ids, posted_history):
        return
    print(
        f"Nie udało się wysłać filmu z niszy RedGifs {niche} "
        f"(hot + top, do {REDGIFS_CANDIDATE_TRIES} prób na pulę)"
    )


PROCESSORS = {"reddit": process_subreddit, "user": process_user, "redgifs": process_redgifs_niche}


def process_source(source: tuple, posted_ids: set, posted_history: list):
    kind, name, channel_id = source
    try:
        PROCESSORS[kind](name, channel_id, posted_ids, posted_history)
    except Exception as e:
        print(f"Błąd dla {source_label(kind, name)}: {e}")


def main():
    if not DISCORD_TOKEN:
        raise RuntimeError("Brak sekretu DISCORD_TOKEN z tokenem bota Discorda.")
    if use_remote_state():
        print(f"Stan: zdalny D1 przez {STATE_API_URL}/state")
        fetch_remote_state(force=True)
    else:
        print("Stan: lokalne pliki JSON (brak STATE_API_URL / STATE_SECRET)")

    from dedup_client import get_dedup_backend, get_dedup_client

    print(f"DEDUP_BACKEND={get_dedup_backend()}")
    dedup = get_dedup_client()
    if dedup:
        try:
            exp = dedup.expire_pending()
            print(f"D1 expire pending claims: {exp}")
        except Exception as err:
            print(f"D1 expire skipped: {err}")

    sources = load_sources()
    if not sources:
        print("Brak źródeł. Dodaj je na Discordzie komendą /add, np. /add source:r/NazwaSubreddita")
        return

    fresh_state = state_is_from_other_repo()
    if fresh_state:
        print("Stan pochodzi z innego repozytorium (kopia z szablonu). Zaczynam od zera.")
        global _POSTED_FLUSHED_KEYS
        _POSTED_FLUSHED_KEYS = set()
        posted_history, posted_ids = [], set()
    else:
        posted_history, posted_ids = load_posted_history()

    if dedup:
        # Fingerprinty perceptual opublikowanych mediów z D1 → do porównań (tylko w pamięci,
        # nie trafiają do posted_history). Bez tego re-uploady z nowym ID / innymi bajtami
        # nie były wykrywane przy DEDUP_BACKEND=d1.
        from dedup_client import load_perceptual_index

        try:
            t0 = time.time()
            perc_keys = load_perceptual_index(dedup)
            before = len(posted_ids)
            posted_ids |= perc_keys
            print(
                f"D1 indeks perceptual: {len(perc_keys)} kluczy (+{len(posted_ids) - before} nowych) "
                f"w {time.time() - t0:.1f}s"
            )
        except Exception as err:
            print(f"Ostrzeżenie: nie wczytano indeksu perceptual z D1: {err}")

    # /post: tylko wybrane źródło, bez przesuwania kolejki
    if ONLY_SOURCE:
        chosen = [s for s in sources if source_label(s[0], s[1]).lower() == ONLY_SOURCE.lower()]
        if not chosen:
            print(f"Źródła {ONLY_SOURCE} nie ma na liście.")
        index = 0 if fresh_state else load_rotation_index() % len(sources)
        for source in chosen:
            print(f"Na żądanie (/post): {ONLY_SOURCE} → kanał {source[2]}")
            process_source(source, posted_ids, posted_history)
        # Odśwież last_run w schedule — inaczej /when krzyczy mimo udanego /post
        save_progress(posted_history, schedule=build_schedule(sources, index))
        return

    index = 0 if fresh_state else load_rotation_index() % len(sources)
    for _ in range(min(SOURCES_PER_RUN, len(sources))):
        print(f"Kolejka: {source_label(*sources[index][:2])} ({index + 1}/{len(sources)})")
        process_source(sources[index], posted_ids, posted_history)

        # Zapis po każdym źródle (+ schedule/last_run), żeby przerwany run nie zostawiał
        # /when z komunikatem „bot nie działał od X dni” mimo wysłanych postów.
        index = (index + 1) % len(sources)
        save_progress(posted_history, index, build_schedule(sources, index))


if __name__ == "__main__":
    main()
