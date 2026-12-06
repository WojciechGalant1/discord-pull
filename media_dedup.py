"""Deduplikacja mediów: URL normalize, sha256, dHash/vHash, klasyfikacja obraz/wideo."""

from __future__ import annotations

import hashlib
import io
import os
import re
from urllib.parse import urlparse

# Difference-hash obrazów (16×16 → 256 bit).
DHASH_SIZE = 16
DHASH_MAX_DISTANCE = 10
# Odrzuć prawie płaskie hashe (czerń, jednolite tło) — główne źródło FP.
MIN_HASH_BITS = 32  # z 256
# Wideo: wyłącznie vhash (klatki pozycyjnie vs jeden film).
VIDEO_HASH_POSITIONS = (0.1, 0.5, 0.9)
VIDEO_DHASH_MAX_DISTANCE = 8
VIDEO_MIN_FRAME_MATCHES = 2
# Przy pominiętym duplikacie — tylko dokładne klucze (bez dryfu progu dhash).
EXACT_MEDIA_PREFIXES = ("url:", "sha256:", "redgifs:")
# Wysyłamy / fingerprintujemy jako wideo wyłącznie MP4.
VIDEO_HINT_EXTS = (".mp4", ".gifv")
UNSUPPORTED_VIDEO_EXTS = (".webm", ".mov", ".mkv", ".avi")

_PILLOW_AVAILABLE: bool | None = None
_PILLOW_WARNED = False


def normalized_media_url(url: str) -> str:
    """Ujednolica URL mediów do porównywania duplikatów (bez query/fragmentu)."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    if not host or not path:
        return ""
    if host in ("preview.redd.it", "external-preview.redd.it", "i.redd.it"):
        host = "i.redd.it"
    if host in ("i.imgur.com", "imgur.com") and path.lower().endswith(".gifv"):
        path = path[:-5] + ".mp4"
    return f"{host}{path}"


def media_hash_key(data: bytes) -> str:
    """Klucz dokładnej treści pliku — ten sam obraz/wideo pod innym URL-em ma ten sam hash."""
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def pillow_available() -> bool:
    """False gdy brak Pillow; jedno ostrzeżenie w logu (dedup perceptual wyłączony)."""
    global _PILLOW_AVAILABLE, _PILLOW_WARNED
    if _PILLOW_AVAILABLE is not None:
        return _PILLOW_AVAILABLE
    try:
        from PIL import Image  # noqa: F401

        _PILLOW_AVAILABLE = True
    except ImportError:
        _PILLOW_AVAILABLE = False
        if not _PILLOW_WARNED:
            print("Ostrzeżenie: brak Pillow — deduplikacja dHash/vHash wyłączona")
            _PILLOW_WARNED = True
    return _PILLOW_AVAILABLE


def openable_image(data: bytes) -> bool:
    """True gdy bajty to obraz otwieralny przez Pillow. Bez Pillow: True (nie blokuj wysyłki)."""
    if not data or not pillow_available():
        return bool(data)
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(data))
        img.load()
        return True
    except Exception:
        return False


def image_dhash_key(data: bytes) -> str | None:
    """Perceptual difference-hash. None dla nieinformatywnych obrazów / błędu."""
    if not pillow_available():
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in getattr(img, "info", {})):
            img = img.convert("RGBA")
            bg = Image.new("RGBA", img.size, (128, 128, 128, 255))
            img = Image.alpha_composite(bg, img)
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
    """Porównuje obraz tylko ze standalone dhash: tej samej długości."""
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
    """Klatki PNG w kolejności `positions`; None = nieudane wyciągnięcie."""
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
    """Jeden klucz vhash:. Pusto gdy <2 informatywne klatki."""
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


def _frame_distance(a: str, b: str) -> int | None:
    if not a or not b or len(a) != len(b):
        return None
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count()
    except ValueError:
        return None


def _vhash_frame_hits(mine: list[str], theirs: list[str], max_dist: int) -> int:
    """Ile klatek z `mine` ma odpowiednik w `theirs` (bez wymagania tej samej pozycji).

    Re-upload / inny wycinek tego samego filmu ma inne 10%/50%/90%, więc zip po indeksie
    przepuszczał duplikaty między niszami RedGifs na ten sam kanał.
    """
    used: set[int] = set()
    hits = 0
    for a in mine:
        if not a:
            continue
        best_i: int | None = None
        best_dist = max_dist + 1
        for i, b in enumerate(theirs):
            if i in used:
                continue
            dist = _frame_distance(a, b)
            if dist is not None and dist < best_dist:
                best_dist = dist
                best_i = i
        if best_i is not None and best_dist <= max_dist:
            used.add(best_i)
            hits += 1
    return hits


def video_is_known(vkey: str, posted_ids: set) -> bool:
    """Duplikat wideo gdy ≥ VIDEO_MIN_FRAME_MATCHES klatek pasuje do jednego vhash: (kolejność dowolna)."""
    if not isinstance(vkey, str) or not vkey.startswith("vhash:"):
        return False
    if vkey in posted_ids:
        return True
    mine = [p for p in vkey[6:].split(".") if p]
    if len(mine) < VIDEO_MIN_FRAME_MATCHES:
        return False
    for existing in posted_ids:
        if not isinstance(existing, str) or not existing.startswith("vhash:"):
            continue
        theirs = [p for p in existing[6:].split(".") if p]
        if _vhash_frame_hits(mine, theirs, VIDEO_DHASH_MAX_DISTANCE) >= VIDEO_MIN_FRAME_MATCHES:
            return True
    return False


def perceptual_keys_known(keys: list[str], posted_ids: set) -> bool:
    """Wideo → video_is_known. Obraz → dhash vs dhash."""
    vkeys = [k for k in keys if isinstance(k, str) and k.startswith("vhash:")]
    if vkeys:
        return any(video_is_known(k, posted_ids) for k in vkeys)
    frames = [k for k in keys if isinstance(k, str) and k.startswith("dhash:")]
    return any(is_known_dhash(k, posted_ids) for k in frames)


def exact_media_keys(keys: list[str]) -> list[str]:
    """Klucze dokładne przy pominiętym duplikacie (bez dhash/vhash)."""
    return [k for k in keys if isinstance(k, str) and k.startswith(EXACT_MEDIA_PREFIXES)]


def media_path_ext(name: str) -> str:
    path = urlparse(name).path.lower() if "://" in (name or "") else (name or "").lower()
    return os.path.splitext(path)[1]


def is_unsupported_video_hint(*, name: str = "", content_type: str = "") -> bool:
    ctype = (content_type or "").lower()
    if any(x in ctype for x in ("video/webm", "video/quicktime", "video/x-matroska", "video/x-msvideo")):
        return True
    return media_path_ext(name) in UNSUPPORTED_VIDEO_EXTS


def looks_like_video_hint(*, name: str = "", content_type: str = "") -> bool:
    """Wskazówka z URL/Content-Type — nie wystarcza do akceptacji pliku."""
    if is_unsupported_video_hint(name=name, content_type=content_type):
        return True
    ctype = (content_type or "").lower()
    if ctype.startswith("video/") or "mp4" in ctype:
        return True
    return media_path_ext(name) in VIDEO_HINT_EXTS


def is_mp4_ftyp(data: bytes) -> bool:
    return bool(data) and len(data) > 8 and data[4:8] == b"ftyp"


def ffprobe_has_video_stream(data: bytes) -> bool:
    """Ostateczna walidacja przez ffprobe (gdy dostępny)."""
    probe = _ffprobe_bin()
    if not probe or not data:
        return False
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile(prefix="discord-pull-probe-", suffix=".bin", delete=False) as tmp:
        tmp.write(data)
        path = tmp.name
    try:
        out = subprocess.check_output(
            [
                probe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                path,
            ],
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        return b"video" in out.lower()
    except Exception:
        return False
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def is_valid_upload_video(data: bytes, *, name: str = "", content_type: str = "") -> bool:
    """True tylko dla prawdziwego wideo nadającego się do wysyłki jako MP4."""
    if not data or is_unsupported_video_hint(name=name, content_type=content_type):
        return False
    if is_mp4_ftyp(data):
        return True
    if looks_like_video_hint(name=name, content_type=content_type) and not is_unsupported_video_hint(
        name=name, content_type=content_type
    ):
        return ffprobe_has_video_stream(data)
    return False


def is_video_media(data: bytes, *, name: str = "", content_type: str = "") -> bool:
    """Walidowane wideo (nie samo rozszerzenie URL)."""
    return is_valid_upload_video(data, name=name, content_type=content_type)


def classify_media(data: bytes, *, name: str = "", content_type: str = "") -> str | None:
    """'video' | 'image' | None (odrzuć)."""
    if is_unsupported_video_hint(name=name, content_type=content_type):
        return None
    if looks_like_video_hint(name=name, content_type=content_type) or is_mp4_ftyp(data):
        return "video" if is_valid_upload_video(data, name=name, content_type=content_type) else None
    if openable_image(data):
        return "image"
    return None


def media_fingerprint_keys(
    data: bytes,
    *,
    name: str = "",
    content_type: str = "",
    source_url: str = "",
) -> list[str]:
    """sha256 + dhash/vhash (+ opcjonalnie url:)."""
    keys: list[str] = [media_hash_key(data)]
    kind = classify_media(data, name=name or source_url, content_type=content_type)
    if kind == "video":
        keys.extend(video_perceptual_keys(data))
    elif kind == "image":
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
