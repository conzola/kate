"""Music lookup, download and PCM decoding for the Kate hosts.

`play_music` only resolves a request and starts a background download. The
host then decides where the sound goes:

* `Final/main.py` keeps the old behaviour and opens the YouTube page in the
  PC browser (the tool does that itself when the audio target is "pc").
* `ESP/on-pc/server.py` sets the target to "esp32", takes the queued job and
  streams the decoded PCM into the same WAV response that carries TTS. The
  sketch already knows how to play that stream, so the ESP32 needs no music
  decoder, no extra RAM and no second audio path.

yt-dlp fetches the best audio track; PyAV (the FFmpeg libraries as a Python
wheel) resamples it to 24 kHz mono 16-bit PCM. Downloads are cached by video
id, so the second "play Bohemian Rhapsody" starts immediately.
"""
from __future__ import annotations

import html
import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import requests

ROOT = Path(__file__).resolve().parent.parent
MUSIC_CACHE = ROOT / "music_cache"
MAX_MUSIC_SECONDS = 20 * 60          # skip hour-long "mixes" when a shorter match exists
DOWNLOAD_TIMEOUT = 120.0             # the server gives a download this long before it gives up

BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}

_DOWNLOAD_LOCK = threading.Lock()


class MusicError(RuntimeError):
    """A music request that cannot be searched, downloaded or decoded."""


@dataclass
class MusicRequest:
    query: str
    title: str
    video_id: str
    duration: float = 0.0
    webpage_url: str = ""

    def __post_init__(self) -> None:
        if not self.webpage_url and self.video_id:
            self.webpage_url = f"https://www.youtube.com/watch?v={self.video_id}"


def available() -> tuple[bool, str]:
    """Return (ok, reason) for the two optional playback dependencies."""
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        return False, "Music playback needs yt-dlp. Install it with pip install yt-dlp."
    try:
        import av  # noqa: F401
    except ImportError:
        return False, "Music playback needs PyAV. Install it with pip install av."
    return True, ""


def display_title(title: str) -> str:
    """A short, speakable title: drop '(Official Video)' and similar noise."""
    original = " ".join((title or "").split())
    if not original:
        return "music"
    text = re.sub(
        r"[\(\[][^\)\]]*\b(?:official|video|audio|lyrics?|lyric|remaster(?:ed)?|hd|hq|4k|mv|m/v|visuali[sz]er)\b[^\)\]]*[\)\]]",
        " ",
        original,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"\s*[-–—]\s*(?:official|lyrics?|audio|video|music video|visuali[sz]er).*$",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\s+", " ", text).strip(" -–—")
    return text or original


def _decode_title(raw: str) -> str:
    try:
        return json.loads(f'"{raw}"')
    except (TypeError, ValueError):
        return html.unescape(raw)


def _parse_length(text: str) -> float:
    parts = text.strip().split(":")
    if not all(part.isdigit() for part in parts):
        return 0.0
    values = [int(part) for part in parts]
    if len(values) == 2:
        return values[0] * 60 + values[1]
    if len(values) == 3:
        return values[0] * 3600 + values[1] * 60 + values[2]
    return 0.0


def _youtube_html_search(query: str) -> MusicRequest | None:
    """Fast search using the same page the browser sees (about one second)."""
    try:
        response = requests.get(
            "https://www.youtube.com/results",
            params={"search_query": query},
            headers=BROWSER_HEADERS,
            timeout=10,
        )
        response.raise_for_status()
    except requests.RequestException:
        return None
    page = response.text
    fallback = None
    for match in re.finditer(r'"videoRenderer":\{"videoId":"([\w-]{11})"', page):
        block = page[match.start():match.start() + 5000]
        if '"isLive":true' in block[:1500] or '"isLiveNow":true' in block[:1500]:
            continue
        title_match = re.search(r'"title":\{"runs":\[\{"text":"((?:\\.|[^"\\])*)"', block)
        title = _decode_title(title_match.group(1)) if title_match else query
        length_match = re.search(r'"lengthText":\{"simpleText":"([\d:]+)"', block)
        duration = _parse_length(length_match.group(1)) if length_match else 0.0
        request = MusicRequest(query=query, title=title, video_id=match.group(1), duration=duration)
        if fallback is None:
            fallback = request
        if not duration or duration <= MAX_MUSIC_SECONDS:
            return request
    return fallback


def _ytdlp_search(query: str) -> MusicRequest | None:
    try:
        import yt_dlp
    except ImportError as exc:
        raise MusicError("Music playback needs yt-dlp. Install it with pip install yt-dlp.") from exc
    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "format": "bestaudio[abr<=96]/bestaudio/best",
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(f"ytsearch1:{query}", download=False)
    except Exception as exc:
        raise MusicError(f"I could not search YouTube for {query}") from exc
    entries = (info.get("entries") or []) if isinstance(info, dict) else []
    if not entries:
        return None
    entry = entries[0]
    video_id = str(entry.get("id") or "")
    if not video_id:
        return None
    return MusicRequest(
        query=query,
        title=str(entry.get("title") or query),
        video_id=video_id,
        duration=float(entry.get("duration") or 0.0),
        webpage_url=str(entry.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"),
    )


def search_music(query: str) -> MusicRequest:
    """Find the best YouTube match for a song, artist or genre."""
    query = " ".join((query or "").split())
    if not query:
        raise MusicError("Tell me what song, artist or genre to play")
    found = _youtube_html_search(query)
    if found is not None:
        return found
    found = _ytdlp_search(query)
    if found is None:
        raise MusicError(f"I could not find {query} on YouTube")
    return found


def _cached_file(cache_dir: Path, video_id: str) -> Path | None:
    for path in cache_dir.glob(f"{video_id}.*"):
        if path.suffix.lower() in {".part", ".ytdl", ".json", ".temp"}:
            continue
        try:
            if path.is_file() and path.stat().st_size > 1024:
                return path
        except OSError:
            continue
    return None


def download_music(request: MusicRequest, cache_dir: Path = MUSIC_CACHE) -> Path:
    """Download the audio track once; return the cached file on later calls."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = _cached_file(cache_dir, request.video_id)
    if cached is not None:
        return cached

    with _DOWNLOAD_LOCK:
        cached = _cached_file(cache_dir, request.video_id)
        if cached is not None:
            return cached
        try:
            import yt_dlp
        except ImportError as exc:
            raise MusicError("Music playback needs yt-dlp. Install it with pip install yt-dlp.") from exc

        options = {
            "format": "bestaudio[abr<=96]/bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "overwrites": False,
            "continuedl": True,
            "socket_timeout": 20,
            "retries": 3,
            "fragment_retries": 3,
            "concurrent_fragment_downloads": 4,
            "outtmpl": str(cache_dir / "%(id)s.%(ext)s"),
            "restrictfilenames": True,
            "windowsfilenames": True,
        }
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([request.webpage_url or f"https://www.youtube.com/watch?v={request.video_id}"])
        except Exception as exc:
            raise MusicError(f"I could not download {display_title(request.title)}") from exc

        cached = _cached_file(cache_dir, request.video_id)
        if cached is None:
            raise MusicError(f"I could not save {display_title(request.title)}")
        return cached


def pcm_chunks(path: Path, rate: int = 24000, chunk_samples: int = 4096) -> Iterator[bytes]:
    """Yield 16-bit mono PCM at `rate` from any file PyAV can decode."""
    try:
        import av
        import numpy as np
    except ImportError as exc:
        raise MusicError("Music playback needs PyAV. Install it with pip install av.") from exc

    container = av.open(str(path))
    try:
        stream = next((item for item in container.streams if item.type == "audio"), None)
        if stream is None:
            raise MusicError("That file has no audio track")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
        pending = bytearray()
        chunk_bytes = max(2, int(chunk_samples) * 2)

        def drain(frames) -> Iterator[bytes]:
            nonlocal pending
            for frame in frames:
                samples = frame.to_ndarray().reshape(-1)
                if samples.dtype != np.int16:
                    samples = samples.astype(np.int16)
                pending.extend(samples.astype("<i2", copy=False).tobytes())
                while len(pending) >= chunk_bytes:
                    yield bytes(pending[:chunk_bytes])
                    del pending[:chunk_bytes]

        for frame in container.decode(stream):
            yield from drain(resampler.resample(frame))
        yield from drain(resampler.resample(None))
        if pending:
            yield bytes(pending)
    finally:
        container.close()


class MusicJob:
    """A search result plus the background download the host waits on."""

    def __init__(self, request: MusicRequest, cache_dir: Path = MUSIC_CACHE):
        self.request = request
        self.cache_dir = Path(cache_dir)
        self.done = threading.Event()
        self.path: Path | None = None
        self.error: Exception | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "MusicJob":
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name=f"kate-music-{self.request.video_id}", daemon=True
            )
            self._thread.start()
        return self

    def _run(self) -> None:
        try:
            self.path = download_music(self.request, self.cache_dir)
        except Exception as exc:          # kept for the host to speak about
            self.error = exc
        finally:
            self.done.set()

    def wait(self, timeout: float | None = None) -> Path | None:
        self.done.wait(timeout)
        return self.path
