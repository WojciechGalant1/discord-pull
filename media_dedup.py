"""Deduplikacja mediów: URL normalize, sha256, dHash/vHash, klasyfikacja obraz/wideo, PerceptualIndex."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import io
import os
import re
from typing import Iterable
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


@dataclass(frozen=True)
class MediaAnalysis:
    """Wynik jednokrotnej klasyfikacji i fingerprintingu pobranego pliku."""

    kind: str  # 'image' | 'video'
    keys: list[str]
    vhash_frames: list[dict] = field(default_factory=list)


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
        from PIL import Image

        _PILLOW_AVAILABLE = Image is not None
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


def _parse_hex_bits(hex_str: str) -> tuple[int, int] | None:
    if not hex_str:
        return None
    try:
        return len(hex_str), int(hex_str, 16)
    except ValueError:
        return None


def _dhash_parsed(key: str) -> tuple[int, int] | None:
    if not isinstance(key, str) or not key.startswith("dhash:"):
        return None
    return _parse_hex_bits(key[6:])


def dhash_distance(a: str, b: str) -> int | None:
    pa, pb = _dhash_parsed(a), _dhash_parsed(b)
    if pa is None or pb is None or pa[0] != pb[0]:
        return None
    return (pa[1] ^ pb[1]).bit_count()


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


def extract_video_frames_with_ts(
    video_bytes: bytes, positions: tuple[float, ...] = VIDEO_HASH_POSITIONS
) -> list[tuple[bytes | None, int]]:
    """Zwraca listę `(png_bytes | None, timestamp_ms)` z rzeczywistym czasem seeku w ms."""
    ffmpeg = _ffmpeg_bin()
    if not ffmpeg or not video_bytes:
        return [(None, int(i * 1000)) for i in range(len(positions))]
    import subprocess
    import tempfile

    frames: list[tuple[bytes | None, int]] = []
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
            ts_ms = int(round(seek * 1000))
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
                    frames.append((fh.read(), ts_ms))
            except Exception:
                frames.append((None, ts_ms))
    return frames


def video_perceptual_frames(video_bytes: bytes) -> tuple[list[str], list[dict]]:
    """Zwraca `([vhash:...], [{frame_idx, hash, timestamp_ms}, ...])`. Pusto gdy <2 informatywne klatki."""
    parts: list[str] = []
    frame_meta: list[dict] = []
    for idx, (png, ts_ms) in enumerate(extract_video_frames_with_ts(video_bytes)):
        if not png:
            parts.append("")
            continue
        dk = image_dhash_key(png)
        h = dk[6:] if dk else ""
        parts.append(h)
        if h:
            frame_meta.append({"frame_idx": idx, "hash": h, "timestamp_ms": ts_ms})
    if len(frame_meta) >= VIDEO_MIN_FRAME_MATCHES:
        return ["vhash:" + ".".join(parts)], frame_meta
    return [], []


def _parse_vhash_frames(vkey: str) -> list[tuple[int, int]]:
    if not isinstance(vkey, str) or not vkey.startswith("vhash:"):
        return []
    out: list[tuple[int, int]] = []
    for part in vkey[6:].split("."):
        parsed = _parse_hex_bits(part)
        if parsed is not None:
            out.append(parsed)
    return out


def _parsed_vhash_hits(
    mine: list[tuple[int, int]], theirs: list[tuple[int, int]], max_dist: int
) -> int:
    """Ile klatek z `mine` ma odpowiednik w `theirs` (bez wymagania tej samej pozycji)."""
    used: set[int] = set()
    hits = 0
    for a_len, a_bits in mine:
        best_i: int | None = None
        best_dist = max_dist + 1
        for i, (b_len, b_bits) in enumerate(theirs):
            if i in used or a_len != b_len:
                continue
            dist = (a_bits ^ b_bits).bit_count()
            if dist < best_dist:
                best_dist = dist
                best_i = i
        if best_i is not None and best_dist <= max_dist:
            used.add(best_i)
            hits += 1
    return hits


class PerceptualIndex:
    """Wstępnie sparsowany indeks dHash/vHash w pamięci (int XOR bez powtórnego int(..., 16))."""

    def __init__(self, keys: Iterable[str] = ()) -> None:
        self._dhash_raw: set[str] = set()
        self._dhash_by_len: dict[int, set[int]] = {}
        self._vhash_raw: set[str] = set()
        self._vhash_frames: list[list[tuple[int, int]]] = []
        if keys:
            self.update(keys)

    def __len__(self) -> int:
        return len(self._dhash_raw) + len(self._vhash_raw)

    def add(self, key: str) -> None:
        if not isinstance(key, str):
            return
        if key.startswith("dhash:"):
            if key in self._dhash_raw:
                return
            parsed = _dhash_parsed(key)
            if parsed is not None:
                self._dhash_raw.add(key)
                self._dhash_by_len.setdefault(parsed[0], set()).add(parsed[1])
        elif key.startswith("vhash:"):
            if key in self._vhash_raw:
                return
            frames = _parse_vhash_frames(key)
            if frames:
                self._vhash_raw.add(key)
                self._vhash_frames.append(frames)

    def update(self, keys: Iterable[str]) -> None:
        for k in keys:
            self.add(k)

    def has_dhash(self, dhash_key: str, max_dist: int = DHASH_MAX_DISTANCE) -> bool:
        if dhash_key in self._dhash_raw:
            return True
        parsed = _dhash_parsed(dhash_key)
        if parsed is None:
            return False
        candidates = self._dhash_by_len.get(parsed[0])
        if not candidates:
            return False
        target = parsed[1]
        return any((target ^ existing).bit_count() <= max_dist for existing in candidates)

    def has_video(self, vkey: str, max_dist: int = VIDEO_DHASH_MAX_DISTANCE) -> bool:
        if not isinstance(vkey, str) or not vkey.startswith("vhash:"):
            return False
        if vkey in self._vhash_raw:
            return True
        mine = _parse_vhash_frames(vkey)
        if len(mine) < VIDEO_MIN_FRAME_MATCHES:
            return False
        return any(
            _parsed_vhash_hits(mine, theirs, max_dist) >= VIDEO_MIN_FRAME_MATCHES
            for theirs in self._vhash_frames
        )

    def matches(self, keys: Iterable[str]) -> bool:
        key_list = list(keys)
        vkeys = [k for k in key_list if isinstance(k, str) and k.startswith("vhash:")]
        if vkeys:
            return any(self.has_video(k) for k in vkeys)
        dkeys = [k for k in key_list if isinstance(k, str) and k.startswith("dhash:")]
        return any(self.has_dhash(k) for k in dkeys)


def is_known_dhash(
    dhash_key: str, posted_ids: PerceptualIndex | Iterable[str], max_dist: int = DHASH_MAX_DISTANCE
) -> bool:
    """Porównuje obraz ze standalone dhash: tej samej długości."""
    if isinstance(posted_ids, PerceptualIndex):
        return posted_ids.has_dhash(dhash_key, max_dist=max_dist)
    if isinstance(posted_ids, set) and dhash_key in posted_ids:
        return True
    parsed = _dhash_parsed(dhash_key)
    if parsed is None:
        return False
    hex_len, bits = parsed
    for existing in posted_ids:
        ep = _dhash_parsed(existing)
        if ep is not None and ep[0] == hex_len and (bits ^ ep[1]).bit_count() <= max_dist:
            return True
    return False


def video_is_known(vkey: str, posted_ids: PerceptualIndex | Iterable[str]) -> bool:
    """Duplikat wideo gdy ≥ VIDEO_MIN_FRAME_MATCHES klatek pasuje do jednego vhash: (kolejność dowolna)."""
    if isinstance(posted_ids, PerceptualIndex):
        return posted_ids.has_video(vkey)
    if not isinstance(vkey, str) or not vkey.startswith("vhash:"):
        return False
    if isinstance(posted_ids, set) and vkey in posted_ids:
        return True
    mine = _parse_vhash_frames(vkey)
    if len(mine) < VIDEO_MIN_FRAME_MATCHES:
        return False
    for existing in posted_ids:
        if not isinstance(existing, str) or not existing.startswith("vhash:"):
            continue
        theirs = _parse_vhash_frames(existing)
        if _parsed_vhash_hits(mine, theirs, VIDEO_DHASH_MAX_DISTANCE) >= VIDEO_MIN_FRAME_MATCHES:
            return True
    return False


def perceptual_keys_known(keys: list[str], posted_ids: PerceptualIndex | Iterable[str]) -> bool:
    """Wideo → video_is_known. Obraz → dhash vs dhash."""
    if isinstance(posted_ids, PerceptualIndex):
        return posted_ids.matches(keys)
    vkeys = [k for k in keys if isinstance(k, str) and k.startswith("vhash:")]
    if vkeys:
        return any(video_is_known(k, posted_ids) for k in vkeys)
    frames = [k for k in keys if isinstance(k, str) and k.startswith("dhash:")]
    return any(is_known_dhash(k, posted_ids) for k in frames)


def exact_media_keys(keys: Iterable[str]) -> list[str]:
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


def classify_media(data: bytes, *, name: str = "", content_type: str = "") -> str | None:
    """'video' | 'image' | None (odrzuć)."""
    if is_unsupported_video_hint(name=name, content_type=content_type):
        return None
    if looks_like_video_hint(name=name, content_type=content_type) or is_mp4_ftyp(data):
        return "video" if is_valid_upload_video(data, name=name, content_type=content_type) else None
    if openable_image(data):
        return "image"
    return None


def analyze_media(
    data: bytes,
    *,
    name: str = "",
    content_type: str = "",
    source_url: str = "",
) -> MediaAnalysis | None:
    """Jednokrotna walidacja + sha256 + dhash/vhash (+ rzeczywiste timestampy klatek)."""
    kind = classify_media(data, name=name or source_url, content_type=content_type)
    if kind is None:
        return None
    keys: list[str] = [media_hash_key(data)]
    vhash_frames: list[dict] = []
    if kind == "video":
        vkeys, vhash_frames = video_perceptual_frames(data)
        keys.extend(vkeys)
    elif kind == "image":
        dhash = image_dhash_key(data)
        if dhash:
            keys.append(dhash)
    if source_url:
        nk = normalized_media_url(source_url)
        if nk:
            keys.append(f"url:{nk}")
    return MediaAnalysis(kind=kind, keys=keys, vhash_frames=vhash_frames)


def media_fingerprint_keys(
    data: bytes,
    *,
    name: str = "",
    content_type: str = "",
    source_url: str = "",
) -> list[str]:
    """sha256 + dhash/vhash (+ opcjonalnie url:)."""
    analysis = analyze_media(data, name=name, content_type=content_type, source_url=source_url)
    if analysis is not None:
        return analysis.keys
    keys = [media_hash_key(data)]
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
