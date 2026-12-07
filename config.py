"""Konfiguracja bota, stałe domenowe oraz bezpieczny odczyt/zapis lokalnych plików JSON."""

from __future__ import annotations

import json
import os
import tempfile

STATE_FILE = "posted.json"
ROTATION_FILE = "rotation.json"
SCHEDULE_FILE = "schedule.json"
SOURCES_FILE = "sources.json"

_ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
_SHARED_DIR = os.path.join(_ROOT_DIR, "shared")


def _load_posted_history_config() -> dict:
    """Wspólne limity z shared/posted_history.json (te same co worker/store.js)."""
    path = os.path.join(_SHARED_DIR, "posted_history.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


_POSTED_CFG = _load_posted_history_config()
MAX_HISTORY = int(_POSTED_CFG["max_history"])
MEDIA_KEY_PREFIXES = tuple(_POSTED_CFG["media_key_prefixes"])

# --- Ustawienia kolejki i limitów ---
SOURCES_PER_RUN = 5  # Ile kolejnych źródeł z kolejki obsłużyć w jednym przebiegu
TOP_DAY_LIMIT = 5  # Ile najlepszych postów z TOP dnia sprawdzać w każdym przebiegu
FALLBACK_POST_TRIES = 5  # Ile starszych postów próbować przy martwych mediach
REDGIFS_CANDIDATE_TRIES = 5
MAX_UPLOAD_BYTES = int(9.5 * 1024 * 1024)  # Bezpieczny limit załącznika bez boostów (10 MiB)

ARCTIC_SHIFT_URL = "https://arctic-shift.photon-reddit.com/api/posts/search"
REDGIFS_TOP_MAX_PAGE = 40
REDGIFS_TOP_EXTRA_PAGES = 3
USER_HISTORY_PAGES = 5

MAX_FILES_PER_MESSAGE = 10
SUPPRESS_EMBEDS = 1 << 2
DISCORD_API = "https://discord.com/api/v10"
ROLE_ID = ""  # Pusty tekst wyłącza oznaczanie roli w postach

MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
}

SOURCE_PREFIXES = {"reddit": "r/", "user": "u/", "redgifs": "redgifs/"}


def load_dev_vars(path: str | None = None) -> None:
    """Wczytuje lokalne .dev.vars do os.environ (nie nadpisuje już ustawionych zmiennych)."""
    target = path or os.path.join(_ROOT_DIR, ".dev.vars")
    if not os.path.isfile(target):
        return
    try:
        with open(target, encoding="utf-8") as f:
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


def source_label(kind: str, name: str) -> str:
    return SOURCE_PREFIXES[kind] + name


def message_header(role_id: str | None = None) -> str:
    """Opcjonalny ping roli; media idą jako załączniki (bez tytułu posta)."""
    rid = ROLE_ID if role_id is None else role_id
    return f"<@&{rid}>" if rid else ""


def is_d1_quota_message(value: object) -> bool:
    """Wykrywa przekroczenie dziennego limitu zapisów darmowego planu Cloudflare D1."""
    if isinstance(value, dict):
        if value.get("error") == "d1_quota":
            return True
        text = f"{value.get('error') or ''} {value.get('reason') or ''} {value.get('message') or ''}"
    else:
        text = str(value or "")
    lowered = text.lower()
    return any(marker in lowered for marker in ("d1_quota", "daily row write limit", "write limit", "exceeded d1"))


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
