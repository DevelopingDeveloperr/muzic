"""Service wrapper around yt-dlp for searching, metadata lookup, and audio download."""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yt_dlp

from config import DOWNLOAD_DIR

MAX_ID_BYTES = 48
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024

# Limit concurrent yt-dlp downloads to protect RAM and disk on small hosts.
_DOWNLOAD_SEMAPHORE = asyncio.Semaphore(1)

_EXPLICIT_LANG_QUERY_RE = re.compile(
    r"\b(?:hindi|punjabi|bollywood|tamil|telugu|bengali|bangla|malayalam|kannada|"
    r"marathi|gujarati|bhojpuri|urdu|korean|kpop|k-pop|japanese|jpop|j-pop|anime|"
    r"spanish|espanol|español|latin|reggaeton|french|german|italian|portuguese|"
    r"brazilian|russian|arabic|turkish|persian|farsi|indonesian|thai|vietnamese|"
    r"tagalog|mandarin|cantonese|chinese|nepali|sinhala|swahili)\b",
    re.IGNORECASE,
)
_FOREIGN_EDITION_RE = re.compile(
    r"\b(?:hindi|punjabi|bollywood|tamil|telugu|bengali|malayalam|kannada|"
    r"spanish|espanol|español|sub\s*esp(?:añol|anol)?|letras?|traducci[oó]n|"
    r"tradu[cç][aã]o|traduzida|traduction|lirik|terjemahan|viet\s*sub|indo\s*sub|"
    r"thaisub|russian|arabic|turkish|urdu|persian|korean|japanese|chinese)\b",
    re.IGNORECASE,
)


def _has_non_latin_letters(text: str) -> bool:
    """Return True if text contains letters outside basic Latin / Latin Extended."""
    for ch in text:
        if ch.isalpha() and ord(ch) > 0x024F:
            return True
    return False


def _rank_search_results(
    query: str,
    entries_with_lang: list[tuple[dict[str, Any], str]],
) -> list[dict[str, Any]]:
    """Lightly prefer English/Latin results when the query is in English.

    Respects explicit non-English queries and never filters out results.
    """
    if _has_non_latin_letters(query) or _EXPLICIT_LANG_QUERY_RE.search(query):
        return [track for track, _ in entries_with_lang]

    def _score(item: tuple[dict[str, Any], str]) -> int:
        track, lang = item
        if lang.lower().startswith("en"):
            return 0
        combined = f"{track.get('artist', '')} {track.get('title', '')}"
        if lang and not lang.lower().startswith("en"):
            return 2 if _has_non_latin_letters(combined) else 1
        if _has_non_latin_letters(combined):
            return 2
        if _FOREIGN_EDITION_RE.search(combined):
            return 1
        return 0

    ranked = sorted(entries_with_lang, key=_score)
    return [track for track, _ in ranked]


def format_duration(seconds: int | None) -> str:
    """Format duration in seconds as M:SS or H:MM:SS."""
    total = max(0, int(seconds or 0))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_count(value: int | None) -> str:
    """Format numeric counts compactly (e.g., 3.0M, 132k, 0)."""
    count = max(0, int(value or 0))
    if count >= 1_000_000_000:
        return f"{count / 1_000_000_000:.1f}B"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{round(count / 1_000)}k"
    return str(count)


def _split_artist_title(
    raw_title: str,
    raw_artist: str | None,
    raw_channel: str | None,
) -> tuple[str, str]:
    """Extract clean (artist, title) strings from yt-dlp metadata."""
    title = (raw_title or "").strip()
    artist = (raw_artist or "").strip()
    channel = (raw_channel or "").strip()

    if channel.endswith(" - Topic"):
        channel = channel[: -len(" - Topic")].strip()

    if artist:
        return artist, title

    if " - " in title:
        left, right = title.split(" - ", 1)
        left, right = left.strip(), right.strip()
        if left and right:
            return left, right

    return channel or "Unknown", title


def _safe_song_id(raw_id: str, fallback_url: str = "") -> str:
    """Ensure song_id fits safely within Telegram's 64-byte callback_data limit."""
    candidate = (raw_id or "").strip()
    if candidate and len(candidate.encode("utf-8")) <= MAX_ID_BYTES:
        return candidate
    seed = candidate or fallback_url
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _normalize_entry(entry: dict[str, Any], fallback_url: str = "") -> dict[str, Any]:
    """Normalize a raw yt-dlp info dict into a consistent track dictionary."""
    raw_id = str(entry.get("id") or "")
    raw_url = str(entry.get("webpage_url") or entry.get("url") or fallback_url or "")
    if raw_id and not raw_url.startswith("http"):
        raw_url = f"https://www.youtube.com/watch?v={raw_id}"

    song_id = _safe_song_id(raw_id, raw_url)
    artist, title = _split_artist_title(
        raw_title=str(entry.get("title") or "Untitled"),
        raw_artist=entry.get("artist") or entry.get("creator"),
        raw_channel=entry.get("channel") or entry.get("uploader"),
    )

    return {
        "song_id": song_id,
        "title": title,
        "artist": artist,
        "duration": int(entry.get("duration") or 0),
        "views": int(entry.get("view_count") or 0),
        "likes": int(entry.get("like_count") or 0),
        "url": raw_url,
    }


def _search_sync(query: str, limit: int) -> list[dict[str, Any]]:
    """Run a synchronous flat yt-dlp search and normalize results."""
    ydl_opts: dict[str, Any] = {
        "extract_flat": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
    }

    search_term = f"ytsearch{limit}:{query}"
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(search_term, download=False)

    entries = (info or {}).get("entries") or []
    entries_with_lang: list[tuple[dict[str, Any], str]] = []

    for entry in entries:
        if not entry or not entry.get("id") or not entry.get("title"):
            continue
        lang = str(entry.get("language") or "")
        entries_with_lang.append((_normalize_entry(entry), lang))

    return _rank_search_results(query, entries_with_lang)


def _extract_info_sync(url: str) -> dict[str, Any]:
    """Fetch metadata for a URL without downloading."""
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise ValueError("Could not extract track metadata from URL.")

    if "entries" in info:
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise ValueError("No playable entries found at URL.")
        info = entries[0]

    return _normalize_entry(info, fallback_url=url)


def _download_sync(
    url: str,
    output_dir: Path,
    preferred_codec: str,
    preferred_quality: str,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Download audio from a URL and convert to mp3/m4a via FFmpeg."""
    output_dir.mkdir(parents=True, exist_ok=True)
    prefix = uuid.uuid4().hex[:8]
    outtmpl = str(output_dir / f"{prefix}_%(id)s.%(ext)s")

    def _progress_hook(data: dict[str, Any]) -> None:
        if not progress_callback:
            return
        status = data.get("status")
        if status == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            downloaded = data.get("downloaded_bytes") or 0
            progress_callback(
                {
                    "stage": "downloading",
                    "downloaded": int(downloaded),
                    "total": int(total),
                    "speed": float(data.get("speed") or 0.0),
                    "eta": data.get("eta"),
                }
            )
        elif status == "finished":
            progress_callback({"stage": "converting"})

    ydl_opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "socket_timeout": 20,
        "progress_hooks": [_progress_hook],
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": preferred_codec,
                "preferredquality": preferred_quality,
            }
        ],
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                raise ValueError("yt-dlp returned no media info.")
            if "entries" in info:
                entries = [e for e in (info.get("entries") or []) if e]
                if not entries:
                    raise ValueError("No playable entries found at URL.")
                info = entries[0]

            expected_path = Path(ydl.prepare_filename(info)).with_suffix(
                f".{preferred_codec}"
            )

        audio_path: Path | None = expected_path if expected_path.exists() else None
        if audio_path is None:
            requested = info.get("requested_downloads") or []
            for item in requested:
                fp = item.get("filepath")
                if fp and Path(fp).exists():
                    audio_path = Path(fp)
                    break

        if audio_path is None:
            matches = sorted(output_dir.glob(f"{prefix}_*"))
            if matches:
                audio_path = matches[0]

        if audio_path is None or not audio_path.exists():
            raise FileNotFoundError("Downloaded audio file was not found.")

        return audio_path, _normalize_entry(info, fallback_url=url)
    except Exception:
        for leftover in output_dir.glob(f"{prefix}_*"):
            leftover.unlink(missing_ok=True)
        raise


async def search_tracks(query: str, limit: int = 30) -> list[dict[str, Any]]:
    """Search up to `limit` tracks asynchronously using yt-dlp (extract_flat=True)."""
    cleaned = query.strip()
    if not cleaned:
        return []
    return await asyncio.to_thread(_search_sync, cleaned, limit)


async def extract_track_info(url: str) -> dict[str, Any]:
    """Fetch normalized metadata for a URL without downloading."""
    return await asyncio.to_thread(_extract_info_sync, url.strip())


async def download_audio(
    url: str,
    output_dir: Path = DOWNLOAD_DIR,
    preferred_codec: str = "mp3",
    preferred_quality: str = "192",
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Download audio from a URL and convert to mp3/m4a via FFmpeg into output_dir."""
    async with _DOWNLOAD_SEMAPHORE:
        return await asyncio.to_thread(
            _download_sync,
            url.strip(),
            output_dir,
            preferred_codec,
            preferred_quality,
            progress_callback,
        )
