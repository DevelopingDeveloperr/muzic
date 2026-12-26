"""Service for fetching plain lyrics from LRCLIB and publishing Telegraph pages."""

from __future__ import annotations

import asyncio
import html
import logging
import re

import httpx
from telegraph.aio import Telegraph

from config import TELEGRAPH_DOMAIN

logger = logging.getLogger(__name__)

LRCLIB_API_BASE = "https://lrclib.net/api"
USER_AGENT = "TelegramMusicBot/1.0 (https://github.com/telegram-music-bot)"
DEFAULT_TELEGRAPH_DOMAINS = (TELEGRAPH_DOMAIN, "graph.org", "telegra.ph")

_NOISE_PATTERNS = re.compile(
    r"\s*[\(\[]"
    r"(?:official\s*(?:music\s*)?video|official\s*audio|music\s*video|lyric(?:s)?\s*video|"
    r"lyrics?|audio|hd|4k|hq|visualizer|mv|remastered(?:\s*\d{4})?|explicit|clean|live)"
    r"[\)\]]",
    re.IGNORECASE,
)

_telegraph_client: Telegraph | None = None
_telegraph_lock = asyncio.Lock()


def _clean_title(title: str) -> str:
    """Strip common YouTube video tags to improve LRCLIB match rates."""
    cleaned = _NOISE_PATTERNS.sub("", title or "")
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _extract_plain_lyrics(data: dict) -> str | None:
    plain = (data.get("plainLyrics") or "").strip()
    return plain or None


async def fetch_lyrics(title: str, artist: str | None = None) -> str | None:
    """Fetch plain lyrics for a track from the LRCLIB API using httpx."""
    clean_title = _clean_title(title)
    if not clean_title:
        return None

    clean_artist = (artist or "").strip()
    if clean_artist.lower() in {"unknown", "extracted audio"}:
        clean_artist = ""

    headers = {"User-Agent": USER_AGENT}
    async with httpx.AsyncClient(timeout=15.0, headers=headers) as client:
        # 1. Exact lookup when artist is known
        if clean_artist:
            try:
                resp = await client.get(
                    f"{LRCLIB_API_BASE}/get",
                    params={
                        "track_name": clean_title,
                        "artist_name": clean_artist,
                    },
                )
                if resp.status_code == 200:
                    lyrics = _extract_plain_lyrics(resp.json())
                    if lyrics:
                        return lyrics
                elif resp.status_code not in (404,):
                    logger.warning("LRCLIB /get returned %s", resp.status_code)
            except httpx.HTTPError as exc:
                logger.warning("LRCLIB /get request failed: %s", exc)

        # 2. Fallback search query
        query = f"{clean_artist} {clean_title}".strip() if clean_artist else clean_title
        try:
            resp = await client.get(
                f"{LRCLIB_API_BASE}/search",
                params={"q": query},
            )
            if resp.status_code == 200:
                items = resp.json()
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            lyrics = _extract_plain_lyrics(item)
                            if lyrics:
                                return lyrics
            else:
                logger.warning("LRCLIB /search returned %s", resp.status_code)
        except httpx.HTTPError as exc:
            logger.warning("LRCLIB /search request failed: %s", exc)

    return None


def _lyrics_to_html(lyrics: str) -> str:
    """Convert plain-text lyrics into clean Telegraph-compatible HTML."""
    paragraphs = re.split(r"\n\s*\n", lyrics.strip())
    html_parts: list[str] = []
    for block in paragraphs:
        escaped_lines = [html.escape(line) for line in block.splitlines()]
        html_parts.append(f"<p>{'<br/>'.join(escaped_lines)}</p>")
    return "".join(html_parts)


def _telegraph_domains() -> list[str]:
    """Return deduplicated Telegraph domains to try in order."""
    seen: list[str] = []
    for d in DEFAULT_TELEGRAPH_DOMAINS:
        if d and d not in seen:
            seen.append(d)
    return seen


async def _create_telegraph_client(domain: str) -> Telegraph:
    """Create a Telegraph client for `domain` with a generous HTTP timeout."""
    client = Telegraph(domain=domain)
    await client._telegraph.session.aclose()
    client._telegraph.session = httpx.AsyncClient(timeout=15.0)
    await client.create_account(
        short_name="MusicBot",
        author_name="Music Bot",
    )
    return client


async def _get_telegraph_client() -> Telegraph:
    """Lazily initialize and reuse a working Telegraph account/client."""
    global _telegraph_client
    async with _telegraph_lock:
        if _telegraph_client is not None:
            return _telegraph_client

        last_err: Exception | None = None
        for domain in _telegraph_domains():
            try:
                _telegraph_client = await _create_telegraph_client(domain)
                logger.info("Initialized Telegraph client on %s", domain)
                return _telegraph_client
            except Exception as exc:
                last_err = exc
                logger.warning("Telegraph domain %s failed: %s", domain, exc)

        raise RuntimeError(f"All Telegraph domains failed: {last_err}")


async def publish_lyrics_page(
    title: str,
    lyrics: str,
    author_name: str = "Music Bot",
) -> str:
    """Publish plain lyrics to Telegraph and return the Instant View URL."""
    global _telegraph_client
    safe_title = (title or "Lyrics").strip()[:256]
    html_content = _lyrics_to_html(lyrics)

    try:
        client = await _get_telegraph_client()
        response = await client.create_page(
            title=safe_title,
            html_content=html_content,
            author_name=author_name,
        )
        return str(response["url"])
    except httpx.HTTPError as exc:
        logger.warning("Telegraph publish failed (%s); resetting client and retrying.", exc)
        async with _telegraph_lock:
            if _telegraph_client is not None:
                await _telegraph_client._telegraph.session.aclose()
                _telegraph_client = None

        last_err: Exception = exc
        for domain in _telegraph_domains():
            try:
                client = await _create_telegraph_client(domain)
                async with _telegraph_lock:
                    _telegraph_client = client
                response = await client.create_page(
                    title=safe_title,
                    html_content=html_content,
                    author_name=author_name,
                )
                return str(response["url"])
            except httpx.HTTPError as retry_exc:
                last_err = retry_exc
                logger.warning("Telegraph retry on %s failed: %s", domain, retry_exc)

        raise last_err
