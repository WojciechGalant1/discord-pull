import hashlib
import html
import io
import json
import os
import random
import re
import time
from urllib.parse import urlparse

import requests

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
# Difference-hash obrazów (16×16 → 256 bit). Lepszy niż ahash przy lekkim kadrowaniu.
DHASH_SIZE = 16
DHASH_MAX_DISTANCE = 10
# Odrzuć prawie płaskie hashe (czerń, jednolite tło) — główne źródło FP.
MIN_HASH_BITS = 32  # z 256; za mało / za dużo jedynek → brak dhash
# Wideo: wyłącznie vhash (klatki pozycyjnie vs jeden film). ≥2 informatywne klatki; próg ciaśniejszy.
VIDEO_HASH_POSITIONS = (0.1, 0.5, 0.9)
VIDEO_DHASH_MAX_DISTANCE = 8
VIDEO_MIN_FRAME_MATCHES = 2
# Przy pominiętym duplikacie zapisujemy tylko dokładne klucze (bez dryfu progu dhash).
EXACT_MEDIA_PREFIXES = ("url:", "sha256:", "redgifs:")
SOURCES_PER_RUN = 5  # Ile kolejnych źródeł z kolejki obsłużyć w jednym przebiegu
TOP_DAY_LIMIT = 5  # Ile najlepszych postów z TOP dnia (top/?t=day) sprawdzać w każdym przebiegu
MAX_UPLOAD_BYTES = int(9.5 * 1024 * 1024)  # Bezpieczny limit załącznika na serwerze bez boostów (10 MiB)
ARCTIC_SHIFT_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
REDGIFS_TOP_MAX_PAGE = 10  # Z ilu pierwszych stron (po 40 filmów) najpopularniejszych losować fallback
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


def use_remote_state() -> bool:
    return bool(STATE_API_URL and STATE_SECRET)


def _state_headers() -> dict:
    return {
        "Authorization": f"Bearer {STATE_SECRET}",
        "Content-Type": "application/json",
        "User-Agent": "discord-pull-bot",
    }


def fetch_remote_state(force: bool = False) -> dict:
    global _REMOTE_STATE_CACHE
    if _REMOTE_STATE_CACHE is not None and not force:
        return _REMOTE_STATE_CACHE
    res = requests.get(f"{STATE_API_URL}/state", headers=_state_headers(), timeout=60)
    res.raise_for_status()
    data = res.json()
    if not isinstance(data, dict):
        raise RuntimeError("Nieprawidłowa odpowiedź /state")
    _REMOTE_STATE_CACHE = data
    return data


def push_remote_state(*, posted=None, rotation=None, schedule=None, sources=None, repository=None):
    """Zapis do D1 z OCC (expected_version). Przy 409: merge posted i ponów."""
    global _REMOTE_STATE_CACHE
    if not any(x is not None for x in (posted, rotation, schedule, sources, repository)):
        return

    working_posted = posted
    for attempt in range(6):
        cache = fetch_remote_state(force=(attempt > 0))
        payload = {"expected_version": cache.get("version", 0)}
        if working_posted is not None:
            payload["posted"] = working_posted
        if rotation is not None:
            payload["rotation"] = rotation
        if schedule is not None:
            payload["schedule"] = schedule
        if sources is not None:
            payload["sources"] = sources
        if repository is not None:
            payload["repository"] = repository

        res = requests.put(f"{STATE_API_URL}/state", headers=_state_headers(), json=payload, timeout=90)
        if res.status_code == 409:
            try:
                body = res.json()
            except Exception:
                body = {}
            remote = body.get("state") if isinstance(body, dict) else None
            if not isinstance(remote, dict):
                remote = fetch_remote_state(force=True)
            else:
                _REMOTE_STATE_CACHE = remote
            if working_posted is not None:
                working_posted = trim_posted_history(
                    list(remote.get("posted") or []) + list(working_posted)
                )
            print(f"Konflikt wersji stanu D1 (próba {attempt + 1}/6) — merge i ponawiam")
            time.sleep(0.4 * (attempt + 1))
            continue
        res.raise_for_status()
        try:
            data = res.json()
        except Exception:
            data = {}
        if isinstance(data, dict) and isinstance(data.get("state"), dict):
            _REMOTE_STATE_CACHE = data["state"]
        elif _REMOTE_STATE_CACHE is not None:
            _REMOTE_STATE_CACHE.update({k: v for k, v in payload.items() if k != "expected_version"})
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
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        print(f"Ostrzeżenie: nie udało się wczytać {path}: {e}")
        return default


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
    if use_remote_state():
        items = list(dict.fromkeys(fetch_remote_state().get("posted") or []))
    else:
        items = list(dict.fromkeys(read_json(STATE_FILE, [])))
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
        push_remote_state(posted=trimmed)
        return
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f)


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
    with open(ROTATION_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def save_progress(history_list, index: int | None = None, schedule: dict | None = None):
    """Jeden zapis posted (+ opcjonalnie rotation/schedule) — mniej round-tripów do /state."""
    trimmed = trim_posted_history(history_list)
    if use_remote_state():
        payload = {"posted": trimmed}
        if index is not None:
            payload["rotation"] = rotation_payload(index)
        if schedule is not None:
            payload["schedule"] = schedule
        push_remote_state(**payload)
        return
    save_posted_history(history_list)
    if index is not None:
        save_rotation_index(index)
    if schedule is not None:
        with open(SCHEDULE_FILE, "w", encoding="utf-8") as f:
            json.dump(schedule, f)


def arctic_shift_search(params: dict, label: str) -> list | None:
    """Pobiera posty z Arctic Shift.

    Zwraca:
      - list (może być pusta) — SUCCESS / EMPTY
      - None — ERROR (HTTP / timeout po stronie API)
    """
    for attempt in range(2):
        res = requests.get(ARCTIC_SHIFT_URL, params=params, timeout=30)
        # 422 to zwykle chwilowy limit czasu po stronie archiwum ("Timeout. Maybe slow down a bit")
        if res.status_code == 422 and attempt == 0:
            time.sleep(3)
            continue
        if res.status_code != 200:
            print(f"Błąd Arctic Shift HTTP {res.status_code} dla {label}")
            return None
        return [p for p in res.json().get("data", []) if isinstance(p, dict) and p.get("id")]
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
    """Starsze posty do fallbacku.

    Zwraca listę (może być pusta) albo None przy błędzie API (nie mylić z brakiem wyników).
    """
    # Najpierw >2 dni wstecz; jeśli wszystko już było — losowe okno z ostatniego roku
    saw_success = False
    for before_days in (2, random.randint(14, 300)):
        params = {"subreddit": sub_name, "sort": "desc", "limit": 100, "before": f"{before_days}d"}
        posts = arctic_shift_search(params, f"r/{sub_name}")
        if posts is None:
            continue
        saw_success = True
        unseen = [p for p in posts if is_valid_media_post(p) and not is_posted(p, posted_ids)]
        if unseen:
            return unseen
    return [] if saw_success else None


def unwrap_post_source(post_data: dict) -> dict:
    crossposts = post_data.get("crosspost_parent_list")
    if isinstance(crossposts, list) and crossposts and isinstance(crossposts[0], dict):
        return crossposts[0]
    return post_data


def post_url(source: dict) -> str:
    return html.unescape((source.get("url_overridden_by_dest") or source.get("url") or "").strip())


def normalized_media_url(url: str) -> str:
    """Ujednolica URL mediów do porównywania duplikatów (bez query/fragmentu)."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    if not host or not path:
        return ""
    # Ten sam plik bywa serwowany z preview.* i i.redd.it
    if host in ("preview.redd.it", "external-preview.redd.it", "i.redd.it"):
        host = "i.redd.it"
    if host in ("i.imgur.com", "imgur.com") and path.lower().endswith(".gifv"):
        path = path[:-5] + ".mp4"
    return f"{host}{path}"


def media_hash_key(data: bytes) -> str:
    """Klucz dokładnej treści pliku — ten sam obraz/wideo pod innym URL-em ma ten sam hash."""
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def image_dhash_key(data: bytes) -> str | None:
    """Perceptual difference-hash — ten sam obraz po reuploadzie / lekkim kadrze / innej kompresji.

    Zwraca None dla nieinformatywnych obrazów (za mało / za dużo gradientu) oraz przy błędzie.
    """
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
        img = ImageOps.exif_transpose(img)
        # Przezroczystość → szare tło (sam convert("L") robi z alphy czerń → fałszywe trafienia)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in getattr(img, "info", {})):
            img = img.convert("RGBA")
            bg = Image.new("RGBA", img.size, (128, 128, 128, 255))
            img = Image.alpha_composite(bg, img)
        # (size+1) × size: porównanie sąsiednich pikseli w poziomie
        img = img.convert("L").resize((DHASH_SIZE + 1, DHASH_SIZE), Image.Resampling.LANCZOS)
        pixels = list(img.getdata())
        bits = 0
        bit_i = 0
        for y in range(DHASH_SIZE):
            row = y * (DHASH_SIZE + 1)
            for x in range(DHASH_SIZE):
                if pixels[row + x] > pixels[row + x + 1]:
                    bits |= 1 << bit_i
                bit_i += 1
        total_bits = DHASH_SIZE * DHASH_SIZE
        ones = bits.bit_count()
        if ones < MIN_HASH_BITS or ones > total_bits - MIN_HASH_BITS:
            return None
        width = (total_bits + 3) // 4
        return f"dhash:{bits:0{width}x}"
    except Exception:
        return None


def _dhash_bits(key: str) -> int | None:
    """Tylko dhash: (ahash: ma inną długość — nie mieszamy w XOR)."""
    if not isinstance(key, str) or not key.startswith("dhash:"):
        return None
    try:
        return int(key[6:], 16)
    except ValueError:
        return None


def dhash_distance(a: str, b: str) -> int | None:
    if not (isinstance(a, str) and isinstance(b, str)):
        return None
    if not (a.startswith("dhash:") and b.startswith("dhash:")):
        return None
    if len(a) != len(b):
        return None
    x, y = _dhash_bits(a), _dhash_bits(b)
    if x is None or y is None:
        return None
    return (x ^ y).bit_count()


def is_known_dhash(dhash_key: str, posted_ids: set, max_dist: int = DHASH_MAX_DISTANCE) -> bool:
    """Porównuje obraz tylko ze standalone dhash: tej samej długości (bez ahash i bez składowych vhash)."""
    if dhash_key in posted_ids:
        return True
    for existing in posted_ids:
        if not isinstance(existing, str) or not existing.startswith("dhash:"):
            continue
        dist = dhash_distance(dhash_key, existing)
        if dist is not None and dist <= max_dist:
            return True
    return False


def _ffmpeg_bin() -> str | None:
    import shutil

    return shutil.which("ffmpeg")


def _ffprobe_bin() -> str | None:
    import shutil

    return shutil.which("ffprobe")


def _video_duration_seconds(path: str) -> float | None:
    probe = _ffprobe_bin()
    if not probe:
        return None
    try:
        import subprocess

        out = subprocess.check_output(
            [
                probe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        return float(out.decode().strip())
    except Exception:
        return None


def extract_video_frame_pngs(
    video_bytes: bytes, positions: tuple[float, ...] = VIDEO_HASH_POSITIONS
) -> list[bytes | None]:
    """Klatki PNG w kolejności `positions`; None = nieudane wyciągnięcie (zachowuje indeks pozycji)."""
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg or not video_bytes:
        return [None] * len(positions)
    import subprocess
    import tempfile

    frames: list[bytes | None] = []
    with tempfile.TemporaryDirectory(prefix="discord-pull-vhash-") as tmp:
        src = os.path.join(tmp, "in.mp4")
        with open(src, "wb") as f:
            f.write(video_bytes)
        duration = _video_duration_seconds(src) or 0.0
        for i, pos in enumerate(positions):
            if duration > 0.5:
                # Unikaj -ss na samym końcu (często pusta / nieudana klatka)
                seek = min(max(0.0, duration * pos), max(0.0, duration - 0.25))
            else:
                seek = float(i)
            out = os.path.join(tmp, f"f{i}.png")
            try:
                subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-ss",
                        f"{seek:.3f}",
                        "-i",
                        src,
                        "-frames:v",
                        "1",
                        "-f",
                        "image2",
                        out,
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=45,
                )
                with open(out, "rb") as fh:
                    frames.append(fh.read())
            except Exception:
                frames.append(None)
    return frames


def video_perceptual_keys(video_bytes: bytes) -> list[str]:
    """Jeden klucz vhash: (pozycje oddzielone kropką). Pusto gdy <2 informatywne klatki."""
    parts: list[str] = []
    for png in extract_video_frame_pngs(video_bytes):
        if not png:
            parts.append("")
            continue
        dk = image_dhash_key(png)
        parts.append(dk[6:] if dk else "")
    if sum(1 for p in parts if p) >= 2:
        return ["vhash:" + ".".join(parts)]
    return []


def video_is_known(vkey: str, posted_ids: set) -> bool:
    """Duplikat wideo tylko gdy ≥ VIDEO_MIN_FRAME_MATCHES pozycji pasuje do *jednego* vhash:."""
    if not isinstance(vkey, str) or not vkey.startswith("vhash:"):
        return False
    if vkey in posted_ids:
        return True
    mine = vkey[6:].split(".")
    for existing in posted_ids:
        if not isinstance(existing, str) or not existing.startswith("vhash:"):
            continue
        theirs = existing[6:].split(".")
        hits = 0
        for a, b in zip(mine, theirs):
            if not a or not b or len(a) != len(b):
                continue
            try:
                dist = (int(a, 16) ^ int(b, 16)).bit_count()
            except ValueError:
                continue
            if dist <= VIDEO_DHASH_MAX_DISTANCE:
                hits += 1
        if hits >= VIDEO_MIN_FRAME_MATCHES:
            return True
    return False


def perceptual_keys_known(keys: list[str], posted_ids: set) -> bool:
    """Wideo → video_is_known. Obraz → dhash vs dhash. Bez vhash / <2 klatek → False (zostaje sha256)."""
    vkeys = [k for k in keys if isinstance(k, str) and k.startswith("vhash:")]
    if vkeys:
        return any(video_is_known(k, posted_ids) for k in vkeys)
    frames = [k for k in keys if isinstance(k, str) and k.startswith("dhash:")]
    return any(is_known_dhash(k, posted_ids) for k in frames)


def exact_media_keys(keys: list[str]) -> list[str]:
    """Klucze dokładne do zapisu przy pominiętym duplikacie (bez dhash/vhash — bez dryfu progu)."""
    return [k for k in keys if isinstance(k, str) and k.startswith(EXACT_MEDIA_PREFIXES)]


VIDEO_NAME_SUFFIXES = (".mp4", ".mov", ".webm", ".gifv")


def is_video_media(data: bytes, *, name: str = "", content_type: str = "") -> bool:
    """Heurystyka: Content-Type / rozszerzenie / magiczna liczba ftyp (mp4)."""
    ctype = (content_type or "").lower()
    if "video" in ctype:
        return True
    path = urlparse(name).path.lower() if "://" in name else (name or "").lower()
    if path.endswith(VIDEO_NAME_SUFFIXES):
        return True
    return len(data) > 32 and data[4:8] == b"ftyp"


def media_fingerprint_keys(
    data: bytes,
    *,
    name: str = "",
    content_type: str = "",
    source_url: str = "",
) -> list[str]:
    """sha256 + dhash/vhash (+ opcjonalnie url:) — wspólne dla send_media i cleanup."""
    keys: list[str] = [media_hash_key(data)]
    if is_video_media(data, name=name or source_url, content_type=content_type):
        keys.extend(video_perceptual_keys(data))
    else:
        dhash = image_dhash_key(data)
        if dhash:
            keys.append(dhash)
    if source_url:
        nk = normalized_media_url(source_url)
        if nk:
            keys.append(f"url:{nk}")
    return keys


def redgifs_id_from_url(url: str) -> str:
    match = re.search(r"redgifs\.com/(?:watch|ifr)/([A-Za-z0-9_-]+)", url, re.IGNORECASE)
    if match:
        return match.group(1).lower()
    return urlparse(url).path.rstrip("/").split("/")[-1].split(".")[0].lower()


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


def download_file_within_limit(url: str, headers: dict | None = None) -> bytes | None:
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
            buf = io.BytesIO()
            total = 0
            for chunk in r.iter_content(chunk_size=65536):
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    return None
                buf.write(chunk)
            return buf.getvalue()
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
    """Niewysłane z order=top. None = błąd API; [] = sukces, ale nic nowego."""
    gifs, pages = fetch_redgifs_niche(niche, "top", 1)
    if gifs is None:
        return None
    unseen = [g for g in gifs if _redgifs_key(g) not in posted_ids]
    if unseen or pages < 2:
        return unseen
    gifs, _ = fetch_redgifs_niche(niche, "top", random.randint(2, min(pages, REDGIFS_TOP_MAX_PAGE)))
    if gifs is None:
        return None
    return [g for g in gifs if _redgifs_key(g) not in posted_ids]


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
            video_bytes = download_file_within_limit(mp4_url, headers=dl_headers)
            if video_bytes:
                return video_bytes
    return None


def message_header() -> str:
    """Opcjonalny ping roli; media idą jako załączniki (bez tytułu posta)."""
    if ROLE_ID:
        return f"<@&{ROLE_ID}>"
    return ""


def post_to_discord(channel_id: str, content: str, files: list[tuple] | None = None, embeds: bool = True) -> bool:
    # Tytuły postów pochodzą od obcych osób, więc pingować wolno wyłącznie skonfigurowaną rolę (bez @everyone itp.)
    payload = {
        "content": content,
        "allowed_mentions": {"parse": [], "roles": [ROLE_ID] if ROLE_ID else []},
    }
    if not embeds:
        # Linki w opisach (np. reklamy twórców na RedGifs) dokładałyby podgląd jako drugi obrazek lub film
        payload["flags"] = SUPPRESS_EMBEDS
    path = f"/channels/{channel_id}/messages"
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

    if r.status_code == 200:
        return True
    if r.status_code in (403, 404):
        print(f"Bot nie może pisać na kanale {channel_id} (HTTP {r.status_code}): sprawdź, czy kanał istnieje "
              "i czy bot ma uprawnienia Wysyłanie wiadomości i Załączanie plików.")
    else:
        print(f"Błąd wysyłki na Discorda: HTTP {r.status_code} - {r.text[:200]}")
    return False


def media_file(url: str, data: bytes, fallback_name: str) -> tuple:
    name = os.path.basename(urlparse(url).path) or fallback_name
    ext = os.path.splitext(name)[1].lower()
    if ext not in MEDIA_TYPES:
        ext = ".mp4" if "format=mp4" in url else ".jpg"
        name = f"{fallback_name}{ext}"
    return name, data, MEDIA_TYPES[ext]


def send_media(
    channel_id: str,
    header: str,
    urls: list[str],
    name_prefix: str,
    posted_ids: set,
    posted_history: list,
) -> bool:
    """Wysyła nowe media wyłącznie jako załączniki (bez fallbacku do surowego linku Reddit)."""
    # Każdy element: (discord_file, keys) — klucze oznaczamy dopiero po udanej paczce
    items: list[tuple] = []
    for i, url in enumerate(urls):
        media_key = normalized_media_url(url)
        url_key = f"url:{media_key}" if media_key else ""
        if url_key and url_key in posted_ids:
            continue
        data = download_file_within_limit(url)
        if not data:
            print(f"Pominięto niedostępne media: {url[:120]}")
            continue
        keys = media_fingerprint_keys(data, name=url, source_url=url)
        hash_key = next(k for k in keys if k.startswith("sha256:"))
        perceptual_keys = [k for k in keys if k.startswith(("dhash:", "vhash:"))]
        if hash_key in posted_ids or perceptual_keys_known(perceptual_keys, posted_ids):
            mark_posted(exact_media_keys(keys), posted_ids, posted_history)
            label = (perceptual_keys[0] if perceptual_keys else hash_key)[:48]
            print(f"Pominięto duplikat obrazu/pliku: {label}…")
            continue
        items.append((media_file(url, data, f"{name_prefix}_{i + 1}"), keys))

    if not items:
        return False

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
    for idx, batch in enumerate(batches):
        files = [file for file, _keys in batch]
        ok = post_to_discord(channel_id, header if idx == 0 else "", files=files, embeds=False)
        if ok:
            any_ok = True
            batch_keys = [k for _file, keys in batch for k in keys]
            mark_posted(batch_keys, posted_ids, posted_history)
        else:
            print(f"Nieudana paczka załączników {idx + 1}/{len(batches)} — tych mediów nie oznaczam jako wysłane")
        time.sleep(1)
    return any_ok


def send_redgifs(
    channel_id: str,
    gif_id: str,
    header: str,
    posted_ids: set,
    posted_history: list,
    urls: dict | None = None,
) -> bool:
    gif_id = (gif_id or "").strip().lower()
    if not gif_id:
        return False
    gif_key = f"redgifs:{gif_id}"
    if gif_key in posted_ids:
        return False

    video_bytes = resolve_redgifs_mp4(gif_id, urls)
    if not video_bytes:
        print(f"Pominięto RedGifs bez pliku mp4: {gif_id}")
        return False

    content_keys = media_fingerprint_keys(
        video_bytes, name=f"{gif_id}.mp4", content_type="video/mp4"
    )
    perceptual_keys = [k for k in content_keys if k.startswith(("dhash:", "vhash:"))]
    hash_key = next(k for k in content_keys if k.startswith("sha256:"))
    if hash_key in posted_ids or perceptual_keys_known(perceptual_keys, posted_ids):
        mark_posted([gif_key, *exact_media_keys(content_keys)], posted_ids, posted_history)
        print(f"Pominięto duplikat wideo RedGifs: {gif_id}")
        return False
    ok = post_to_discord(channel_id, header, files=[(f"{gif_id}.mp4", video_bytes, "video/mp4")], embeds=False)
    if ok:
        mark_posted([gif_key, *content_keys], posted_ids, posted_history)
    else:
        print(f"Upload RedGifs nieudany (nie oznaczam — spróbuje ponownie): {gif_id}")
    return ok


def send_post(channel_id: str, post_data: dict, posted_ids: set, posted_history: list) -> bool:
    header = message_header()

    source = unwrap_post_source(post_data)
    raw_url = post_url(source)
    path_lower = urlparse(raw_url).path.lower()

    post_id = post_data.get("id", "post")

    # 1. Galeria Reddita -> zdjęcia z i.redd.it jako załączniki
    if source.get("is_gallery") or source.get("media_metadata") or "reddit.com/gallery/" in raw_url:
        gallery_urls = extract_gallery_urls(source)
        if not gallery_urls:
            return False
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
        return False

    # 5. Inne hosty: tylko jeśli da się pobrać plik (żadnych gołych martwych linków)
    host = urlparse(raw_url).netloc.lower()
    if any(x in host for x in ("redd.it", "reddit.com", "imgur.com", "redgifs.com")):
        return send_media(channel_id, header, [raw_url], post_id, posted_ids, posted_history)
    return False


def send_reddit_posts(channel_id: str, posts: list, posted_ids: set, posted_history: list, label: str, kind: str) -> int:
    sent = 0
    for post in posts:
        # Ten sam materiał mógł już pójść (crosspost, ten sam URL/plik)
        if is_posted(post, posted_ids):
            continue
        if send_post(channel_id, post, posted_ids, posted_history):
            mark_posted(post_keys(post), posted_ids, posted_history)
            sent += 1
            print(f"Wysłano {kind} ({post['id']}, score={post.get('score', '?')}) z {label}")
            time.sleep(1.5)
    return sent


def process_subreddit(sub_name: str, channel_id: str, posted_ids: set, posted_history: list):
    label = f"r/{sub_name}"
    top_day_posts = fetch_top_day_posts(sub_name)
    if top_day_posts is None:
        print(f"Nie udało się pobrać postów dla {label}")
        return

    # Sprawdź TOP_DAY_LIMIT najlepszych postów z dzisiaj (top/?t=day) zawierających media
    media_top_day = [p for p in top_day_posts if is_valid_media_post(p)][:TOP_DAY_LIMIT]
    if send_reddit_posts(channel_id, list(reversed(media_top_day)), posted_ids, posted_history, label, "post z TOP dnia"):
        return

    # Fallback: jeśli w TOP dnia nie pojawił się żaden nowy (niewysłany) post, wyślij 1 starszy post z roku
    time.sleep(1)
    unseen_old = fetch_older_posts(sub_name, posted_ids)
    if unseen_old is None:
        print(f"Błąd API przy pobieraniu starszych postów dla {label} — pomijam fallback")
        return
    if not unseen_old:
        print(f"Brak nowych i starszych postów dla {label} (sprawdź nazwę subreddita)")
        return
    send_reddit_posts(channel_id, [random.choice(unseen_old)], posted_ids, posted_history, label, "starszy post (fallback)")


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


def process_redgifs_niche(niche: str, channel_id: str, posted_ids: set, posted_history: list):
    gifs, _ = fetch_redgifs_niche(niche)
    if gifs is None:
        print(f"Nie udało się pobrać filmów z niszy RedGifs {niche}")
        return

    # Jedna wiadomość na wizytę niszy (jak Reddit fallback) — mniej duplikatów przy podwójnym cronie
    unseen = [g for g in gifs if _redgifs_key(g) not in posted_ids]
    hot = [g for g in gifs[:TOP_DAY_LIMIT] if _redgifs_key(g) not in posted_ids]
    if hot:
        gif = hot[0]
    elif unseen:
        gif = random.choice(unseen)
    else:
        top_unseen = fetch_redgifs_top_unseen(niche, posted_ids)
        if top_unseen is None:
            print(f"Błąd API RedGifs (top) dla niszy {niche} — pomijam fallback")
            return
        if not top_unseen:
            print(f"Brak nowych filmów w niszy RedGifs {niche}, także wśród najpopularniejszych")
            return
        gif = random.choice(top_unseen)
        print(f"Brak nowych filmów w \"hot\" – wysyłam film z najpopularniejszych (fallback) w niszy {niche}")

    header = message_header()
    if send_redgifs(channel_id, gif["id"], header, posted_ids, posted_history, gif.get("urls")):
        print(f"Wysłano film {gif['id']} z niszy RedGifs {niche}")
        time.sleep(1.5)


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

    sources = load_sources()
    if not sources:
        print("Brak źródeł. Dodaj je na Discordzie komendą /add, np. /add source:r/NazwaSubreddita")
        return

    fresh_state = state_is_from_other_repo()
    if fresh_state:
        print("Stan pochodzi z innego repozytorium (kopia z szablonu). Zaczynam od zera.")
        posted_history, posted_ids = [], set()
    else:
        posted_history, posted_ids = load_posted_history()

    # /post: tylko wybrane źródło, bez przesuwania kolejki
    if ONLY_SOURCE:
        chosen = [s for s in sources if source_label(s[0], s[1]).lower() == ONLY_SOURCE.lower()]
        if not chosen:
            print(f"Źródła {ONLY_SOURCE} nie ma na liście.")
        for source in chosen:
            print(f"Na żądanie (/post): {ONLY_SOURCE} → kanał {source[2]}")
            process_source(source, posted_ids, posted_history)
        save_progress(posted_history)
        return

    index = 0 if fresh_state else load_rotation_index() % len(sources)
    for _ in range(min(SOURCES_PER_RUN, len(sources))):
        print(f"Kolejka: {source_label(*sources[index][:2])} ({index + 1}/{len(sources)})")
        process_source(sources[index], posted_ids, posted_history)

        # Zapis po każdym źródle, żeby przerwany przebieg nie zgubił tego, co już wysłano
        index = (index + 1) % len(sources)
        save_progress(posted_history, index)

    save_progress(posted_history, index, build_schedule(sources, index))


if __name__ == "__main__":
    main()
