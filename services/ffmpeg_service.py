"""Low-RAM async FFmpeg service for extracting audio from video files."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# Allow only one FFmpeg extraction process at a time to stay within 256 MB RAM.
_FFMPEG_SEMAPHORE = asyncio.Semaphore(1)


async def _run_ffmpeg(args: list[str]) -> tuple[int, str]:
    """Run an FFmpeg command and return (returncode, stderr_tail)."""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    details = stderr.decode("utf-8", errors="replace").strip()
    tail = "\n".join(details.splitlines()[-5:]) if details else "unknown ffmpeg error"
    return process.returncode or 0, tail


async def extract_audio(input_path: Path, output_path: Path) -> Path:
    """Extract audio from a video file using stream copy first, then MP3 fallback.

    1. Tries ``-vn -threads 1 -c:a copy`` into ``.m4a`` (fast, near-zero RAM/CPU).
    2. Falls back to ``-vn -threads 1 -q:a 4`` into ``.mp3`` if stream copy fails.

    Returns the path of the created audio file.
    """
    if not input_path.exists():
        raise FileNotFoundError(f"Input media file not found: {input_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    m4a_path = output_path.with_suffix(".m4a")
    mp3_path = output_path.with_suffix(".mp3")

    async with _FFMPEG_SEMAPHORE:
        # Attempt 1: direct stream copy to .m4a (no re-encoding)
        rc, copy_err = await _run_ffmpeg(
            [
                "-i",
                str(input_path),
                "-vn",
                "-threads",
                "1",
                "-c:a",
                "copy",
                str(m4a_path),
            ]
        )
        if rc == 0 and m4a_path.exists() and m4a_path.stat().st_size > 0:
            return m4a_path

        m4a_path.unlink(missing_ok=True)
        logger.info(
            "FFmpeg stream copy to .m4a failed (%s); falling back to MP3 re-encode.",
            copy_err,
        )

        # Attempt 2: fallback single-threaded VBR MP3 encode
        rc, mp3_err = await _run_ffmpeg(
            [
                "-i",
                str(input_path),
                "-vn",
                "-threads",
                "1",
                "-q:a",
                "4",
                str(mp3_path),
            ]
        )
        if rc == 0 and mp3_path.exists() and mp3_path.stat().st_size > 0:
            return mp3_path

        mp3_path.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed (exit {rc}): {mp3_err}")
