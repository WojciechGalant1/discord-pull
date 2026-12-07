"""Wspólna warstwa HTTP (ponowienia, backoff, Discord REST i pobieranie plików)."""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
import os
import time
from urllib.parse import urlparse

import requests

from config import (
    DISCORD_API,
    MAX_UPLOAD_BYTES,
    MEDIA_TYPES,
    ROLE_ID,
    SUPPRESS_EMBEDS,
    is_d1_quota_message,
)

USER_AGENT_BOT = "DiscordBot (https://github.com/WojciechGalant1/discord-pull, 1.0)"
_DEFAULT_SESSION: requests.Session | None = None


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


def get_http_session() -> requests.Session:
    global _DEFAULT_SESSION
    if _DEFAULT_SESSION is None:
        _DEFAULT_SESSION = requests.Session()
    return _DEFAULT_SESSION


def _retry_delay(response: requests.Response, attempt: int, backoff: float) -> float:
    wait = backoff * (2**attempt)
    if response.status_code == 429:
        hdr = response.headers.get("Retry-After")
        if hdr:
            try:
                return float(hdr) + 0.25
            except ValueError:
                pass
        try:
            return float((response.json() or {}).get("retry_after", wait)) + 0.25
        except Exception:
            pass
    return wait + 0.1


def request_with_retries(
    method: str,
    url: str,
    *,
    session: requests.Session | None = None,
    retries: int = 3,
    retry_statuses: tuple[int, ...] = (429, 500, 502, 503, 504),
    timeout: float = 30,
    backoff: float = 0.5,
    **kwargs,
) -> requests.Response:
    """Wspólne zapytanie HTTP z ponawianiem przy błędach sieci, 429 i wskazanych kodach."""
    sess = session or get_http_session()
    last_exc: Exception | None = None
    response: requests.Response | None = None
    for attempt in range(max(1, retries)):
        try:
            response = sess.request(method, url, timeout=timeout, **kwargs)
            if response.status_code in retry_statuses and attempt + 1 < retries:
                # Dzienny limit zapisów D1 nie zresetuje się po sekundzie — nie ponawiaj 503 d1_quota
                if response.status_code in (429, 503) and is_d1_quota_message(response.text[:400]):
                    return response
                time.sleep(_retry_delay(response, attempt, backoff))
                continue
            return response
        except requests.RequestException as exc:
            last_exc = exc
            if attempt + 1 >= retries:
                raise
            time.sleep(backoff * (2**attempt))
    if response is not None:
        return response
    raise RuntimeError(f"request_with_retries: brak odpowiedzi ({last_exc})")


def discord_headers(token: str | None = None) -> dict[str, str]:
    tok = (token if token is not None else os.environ.get("DISCORD_TOKEN", "")).strip()
    return {
        "Authorization": f"Bot {tok}",
        "User-Agent": USER_AGENT_BOT,
    }


def discord_api(
    method: str,
    path: str,
    *,
    headers: dict | None = None,
    retries: int = 3,
    **kwargs,
) -> requests.Response:
    """Discord REST z automatycznym retry przy HTTP 429 i przejściowych 5xx."""
    kwargs.setdefault("timeout", 30)
    hdrs = headers if headers is not None else discord_headers()
    # Przy uploadzie plików (POST wiadomości) nie ponawiaj automatycznie 5xx, żeby uniknąć duplikatu
    is_message_create = method.upper() == "POST" and path.endswith("/messages")
    retry_codes = (429,) if is_message_create else (429, 500, 502, 503, 504)
    return request_with_retries(
        method,
        DISCORD_API + path,
        headers=hdrs,
        retries=retries,
        retry_statuses=retry_codes,
        backoff=0.75,
        **kwargs,
    )


def post_to_discord(
    channel_id: str,
    content: str,
    files: list[tuple] | None = None,
    embeds: bool = True,
    *,
    role_id: str | None = None,
) -> tuple[bool, str | None, int | None]:
    """Zwraca `(ok, message_id | None, http_status | None)`."""
    rid = ROLE_ID if role_id is None else role_id
    payload: dict = {
        "content": content,
        "allowed_mentions": {"parse": [], "roles": [rid] if rid else []},
    }
    if not embeds:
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
        print(
            f"Bot nie może pisać na kanale {channel_id} (HTTP {r.status_code}): sprawdź, czy kanał istnieje "
            "i czy bot ma uprawnienia Wysyłanie wiadomości i Załączanie plików."
        )
    else:
        print(f"Błąd wysyłki na Discorda: HTTP {r.status_code} - {r.text[:200]}")
    return False, None, r.status_code


def download_file_within_limit(
    url: str,
    headers: dict | None = None,
    *,
    max_bytes: int = MAX_UPLOAD_BYTES,
) -> tuple[bytes, str] | None:
    """Pobiera plik w limicie rozmiaru. Zwraca `(bajty, Content-Type)` albo `None`."""
    req_headers = headers or {}
    sess = get_http_session()
    try:
        head = sess.head(url, headers=req_headers, allow_redirects=True, timeout=10)
        if head.status_code == 200:
            cl = head.headers.get("Content-Length")
            if cl and int(cl) > max_bytes:
                return None

        with sess.get(url, headers=req_headers, stream=True, timeout=25) as r:
            if r.status_code != 200:
                return None
            content_type = (r.headers.get("Content-Type") or "").split(";")[0].strip()
            buf = io.BytesIO()
            total = 0
            for chunk in r.iter_content(chunk_size=65536):
                total += len(chunk)
                if total > max_bytes:
                    return None
                buf.write(chunk)
            return buf.getvalue(), content_type
    except Exception:
        return None


def media_file(url: str, data: bytes, fallback_name: str, *, kind: str = "image") -> tuple[str, bytes, str]:
    """Nazwa + MIME spójne z classify_media (wideo zawsze .mp4 / video/mp4)."""
    if kind == "video":
        return f"{fallback_name}.mp4", data, MEDIA_TYPES[".mp4"]
    name = os.path.basename(urlparse(url).path) or fallback_name
    ext = os.path.splitext(name)[1].lower()
    if ext not in MEDIA_TYPES or ext == ".mp4":
        ext = ".jpg"
        name = f"{fallback_name}{ext}"
    return name, data, MEDIA_TYPES[ext]
